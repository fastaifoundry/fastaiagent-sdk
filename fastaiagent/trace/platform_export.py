"""Non-blocking trace export to the FastAIAgent Platform with durable buffering.

``connect()`` wires this exporter into an OTel ``BatchSpanProcessor`` that calls
:meth:`PlatformSpanExporter.export` from a background thread. The data flow is
**local-first, then drain-to-platform**:

* ``LocalStorageProcessor`` (always registered first) writes every span to the
  local SQLite store — the durable source of truth — with ``synced=0`` while
  this exporter is registered. A span recorded offline is written ``synced=2``
  (kept) and never queued: ``connect()`` does not upload earlier history (1.95.0).
* ``export()`` drains a bounded batch of ``synced=0`` rows, POSTs them to
  ``/public/v1/traces/ingest`` with bounded retry, and marks them ``synced=1``
  **only after a confirmed 2xx**. Un-acked spans stay buffered and re-drain on
  the next ``export()`` — no separate reconnect hook.

Because the spans are already in SQLite (the trigger batch included), ``export``
ignores the *content* of its ``spans`` argument and drains the store instead;
the argument just signals "there is work to flush". The platform therefore
receives exactly what the local store holds (same redaction/normalization).

The ``/public/v1/traces/ingest`` wire shape is **frozen** and the server is
idempotent by ``span_id`` (re-sending a stored span returns ``{"ingested": 0}``),
so at-least-once re-send is safe and never double-counts.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

if TYPE_CHECKING:
    from fastaiagent.client import _Connection
    from fastaiagent.trace.storage import TraceStore

logger = logging.getLogger(__name__)


# Process-cumulative meter: total un-acked spans abandoned from the re-send
# queue this process (oldest-first eviction). Surfaced in the warning and
# readable by tests / diagnostics via ``get_abandoned_total()``.
_abandoned_total = 0


def get_abandoned_total() -> int:
    """Total un-acked spans abandoned from the re-send queue this process."""
    return _abandoned_total


# Pauses already announced in this process: one warning per pause, not one per
# export (1.94.0, S7).
_announced_pauses: set[tuple[str, str]] = set()


def _pause_scope(conn: _Connection) -> str:
    """One pause per plane address and project: an API key names one workspace."""
    return f"{conn.target}|{conn.project_id or conn.project}"


def _utc_iso(value: str) -> str | None:
    """``value`` as the ISO form spans are stored with (``+00:00``), or ``None``."""
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def to_wire(span: Any) -> dict[str, Any]:
    """Serialize one stored span for egress, with both content channels filtered.

    Egress filter (N3/N4): ``local.db`` keeps full fidelity, but what leaves the
    machine has payloads stripped when the operator set
    ``FASTAIAGENT_TRACE_PAYLOADS=0``, and any installed redaction policy is
    applied here so the plane never receives raw sensitive values.

    **Both** channels, which is the part that was missing. Span *attributes* were
    filtered from the start; span *events* were not, and OTel records exceptions
    on the enclosing span automatically — so a blocked guardrail raising inside
    ``agent.*`` carried its own ``result.message`` (for ``llm_judge``, the judge's
    whole reply) past the payload gate.

    Split out of ``export`` so the filtering is reachable from a test without a
    live plane.

    What JSON cannot carry is replaced last (1.115.0): one such value made the
    request impossible to build, and the queue stopped there without a word.
    """
    from fastaiagent._internal.serialization import json_sendable
    from fastaiagent.trace.redaction import apply_event_export_policy, apply_export_policy

    item: dict[str, Any] = span.model_dump()
    item["attributes"] = apply_export_policy(item.get("attributes") or {})
    item["events"] = apply_event_export_policy(item.get("events") or [])
    sendable: dict[str, Any] = json_sendable(item)
    return sendable


#: The answers that mean **these spans** are unacceptable, so the same request can
#: only be refused again. Every other 4xx is about the connection (a bad key, no
#: permission, a rate limit, a proxy that does not route the path) and would hold for
#: any span, so those stay queued. 409 is left out, unlike in ``platform_replica``:
#: for a span it means another process sent the same one at the same moment, and the
#: next drain is acknowledged.
_REFUSAL_CODES = frozenset({400, 413, 422})


class _Refused(NamedTuple):
    """The plane refused a batch for what is in it."""

    code: int


class PlatformSpanExporter(SpanExporter):
    """Exports buffered spans to the FastAIAgent Platform with retry + re-send.

    Runs inside the ``BatchSpanProcessor`` background thread, so the retry
    backoff sleeps here never block agent execution. ``export()`` always returns
    ``SUCCESS`` — the durable SQLite buffer (not the OTel processor) owns retry.
    """

    # Retry: transient failures (connection/timeout/5xx) only. ~3 attempts with
    # exponential backoff 0.5s, 1.0s between them. 4xx is not retried.
    _MAX_ATTEMPTS = 3
    _BACKOFF_BASE = 0.5
    _TIMEOUT = 10

    # Drain at most this many un-acked spans per export() call (bounded work in
    # the bg thread; a large backlog drains across successive exports).
    _DRAIN_LIMIT = 500

    # Buffer bound: keep at most this many un-acked spans / this many days. Older
    # / excess spans are abandoned (kept locally, dropped from the re-send queue).
    _MAX_UNSYNCED = 10_000
    _MAX_AGE_DAYS = 7

    # Stop splitting a refused batch after this many spans were refused on their own
    # and none accepted: then the plane, or a proxy, is refusing everything.
    _MAX_REFUSED_ALONE = 3

    def __init__(self) -> None:
        # Lazily opened in the bg thread on first export(); cached thereafter.
        self._store: TraceStore | None = None
        #: The spans the last export() sent or tried to send, for ``disconnect()``.
        self.tried: set[str] = set()

    def waiting(self) -> set[str]:
        """The spans the next :meth:`export` would send."""
        from fastaiagent._internal.project import safe_get_project_id

        return self._get_store().unsynced_ids(self._DRAIN_LIMIT, safe_get_project_id())

    def _get_store(self) -> TraceStore:
        if self._store is None:
            from fastaiagent.trace.storage import TraceStore

            self._store = TraceStore()
        return self._store

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Drain buffered spans from local SQLite and push them to the platform.

        The ``spans`` argument is the flush trigger only — the actual payload is
        drained from the store (the trigger batch is already persisted there).
        """
        from fastaiagent.client import _connection

        if not _connection.is_connected:
            return SpanExportResult.SUCCESS

        try:
            from fastaiagent._internal.project import safe_get_project_id

            store = self._get_store()
            pid = safe_get_project_id()
            scope = _pause_scope(_connection)
            if self._paused(store, scope, pid):
                return SpanExportResult.SUCCESS

            pending = store.fetch_unsynced(limit=self._DRAIN_LIMIT, project_id=pid)
            self.tried = {s.span_id for s in pending}
            if pending:
                # Egress filter (N3/N4): local.db keeps full fidelity, but what
                # leaves the machine has payloads stripped when the operator set
                # FASTAIAGENT_TRACE_PAYLOADS=0, and any installed redaction policy
                # is applied here so the plane never receives raw sensitive values.
                at_limit = self._send(_connection, store, [to_wire(s) for s in pending])
                if at_limit is not None:
                    self._pause(store, scope, pid, at_limit)

            dropped = store.enforce_buffer_bound(
                self._MAX_UNSYNCED, self._MAX_AGE_DAYS, project_id=pid
            )
            if dropped:
                global _abandoned_total
                _abandoned_total += dropped
                logger.warning(
                    "Trace platform buffer bound hit: abandoned %d oldest un-acked "
                    "span(s) from the re-send queue (%d this process). They remain in "
                    "local.db, and `fastaiagent traces prune` keeps them: the plane never "
                    "confirmed them. To reclaim space, `fastaiagent traces purge "
                    "--older-than-days N` deletes every trace that old, for good.",
                    dropped,
                    _abandoned_total,
                )
        except Exception:
            # Never let export crash the bg thread; local SQLite still has the data.
            logger.debug("Platform export drain failed", exc_info=True)

        # Always SUCCESS — the durable buffer owns retry, not the OTel processor.
        return SpanExportResult.SUCCESS

    def _send(
        self, conn: _Connection, store: TraceStore, wire: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Send ``wire`` and take what the plane accepted off the queue. Returns the
        answer that says the workspace is at its trace limit, else ``None``.

        A batch refused for its content is halved until the spans at fault stand
        alone (1.115.0). It used to stay whole at the front of the queue, so one span
        kept every later trace from the plane for up to seven days. The checkpoint
        queue does the same (``platform_replica._isolate_refused_batch``).

        A span refused alone is set aside only once the plane has accepted another
        one: that is the proof that the span is at fault and not the connection. The
        newest half goes first, since the span that blocks is usually the oldest.
        """
        batches = [wire]
        refused: list[tuple[dict[str, Any], int]] = []
        accepted = False
        at_limit: dict[str, Any] | None = None
        while batches:
            batch = batches.pop()
            answer = self._post_with_retry(conn, batch)
            if answer is None:
                break  # unreachable, or a refusal that is not about the spans
            if isinstance(answer, _Refused):
                if len(batch) > 1:
                    half = len(batch) // 2
                    batches += [batch[:half], batch[half:]]
                    continue
                refused.append((batch[0], answer.code))
                if not accepted and len(refused) >= self._MAX_REFUSED_ALONE:
                    break
                continue
            # A 2xx: the batch is done, its rejected traces included — the plane has
            # dropped them; they stay in local.db.
            accepted = True
            store.mark_synced([s["span_id"] for s in batch])
            if answer.get("limit_reached"):
                at_limit = answer
                break
        if refused:
            self._report_refused(refused, set_aside=accepted)
            if accepted:
                store.mark_kept([span["span_id"] for span, _ in refused])
        return at_limit

    @staticmethod
    def _report_refused(refused: list[tuple[dict[str, Any], int]], *, set_aside: bool) -> None:
        """One warning for the spans of this drain. The plane's reply is left out: it
        can quote the content it refused."""
        import json

        listed = ", ".join(
            f"{span['name']!r} (trace {span['trace_id']}, HTTP {code}, "
            f"{len(json.dumps(span, default=str)) / 1024:,.0f} KB)"
            for span, code in refused[:5]
        )
        more = f" and {len(refused) - 5} more" if len(refused) > 5 else ""
        logger.warning(
            "The plane refused %d span(s): %s%s. %s",
            len(refused),
            listed,
            more,
            "They will not be sent again; they stay in local.db."
            if set_aside
            else "It accepted no other span, so they stay queued.",
        )

    def _paused(self, store: TraceStore, scope: str, project_id: str | None) -> bool:
        """Whether export to ``scope`` is paused at the plane's monthly trace limit.

        While paused nothing is sent, and spans recorded meanwhile are marked done
        as they arrive: after the reset only spans from after it are sent, never
        the pause's backlog (S7, D161 — "after it only new spans flow"). The pause
        lives in local.db, so a restarted process stays paused.
        """
        resets_at = store.export_pause(scope)
        if resets_at is None:
            return False
        store.mark_synced_before(resets_at, project_id=project_id)
        if _now_iso() >= resets_at:
            store.clear_export_pause(scope)
            logger.info("Trace limit reset; trace export resumed (%s).", resets_at)
            return False
        self._announce(scope, resets_at)
        return True

    def _pause(
        self, store: TraceStore, scope: str, project_id: str | None, answer: dict[str, Any]
    ) -> None:
        """Pause export until the plane's ``resets_at`` (wire v1.11)."""
        resets_at = _utc_iso(str(answer.get("resets_at") or ""))
        if resets_at is None:
            logger.warning(
                "The plane reported its trace limit reached without a valid resets_at "
                "(%r); trace export is not paused.",
                answer.get("resets_at"),
            )
            return
        store.set_export_pause(scope, resets_at, _now_iso())
        store.mark_synced_before(resets_at, project_id=project_id)
        self._announce(scope, resets_at, answer)

    @staticmethod
    def _announce(scope: str, resets_at: str, answer: dict[str, Any] | None = None) -> None:
        """Warn once per pause in this process."""
        if (scope, resets_at) in _announced_pauses:
            return
        _announced_pauses.add((scope, resets_at))
        detail = ""
        if answer is not None and answer.get("trace_limit") is not None:
            detail = f" (the workspace's monthly limit is {answer['trace_limit']} traces)"
        logger.warning(
            "Trace limit reached; export resumes on %s%s. Traces are still recorded "
            "locally; ones from before the reset are not sent.",
            resets_at[:10],
            detail,
        )

    def _post_with_retry(
        self, conn: _Connection, wire: list[dict[str, Any]]
    ) -> dict[str, Any] | _Refused | None:
        """POST ``wire`` to ``/public/v1/traces/ingest``. Return the plane's answer
        on 2xx (``{}`` when it has no JSON body), ``_Refused`` when it refused the
        spans themselves (:data:`_REFUSAL_CODES`), ``None`` otherwise.

        Retries connection errors, timeouts, and HTTP 5xx with exponential
        backoff. Does **not** retry 4xx: after ``None`` the spans stay buffered and
        the buffer bound eventually ages them out.
        """
        import httpx

        from fastaiagent._internal.http_errors import is_transport_error

        url = f"{conn.target}/public/v1/traces/ingest"
        payload = {"project": conn.project_id or conn.project, "spans": wire}

        for attempt in range(self._MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=self._TIMEOUT, verify=True) as client:
                    resp = client.post(url, json=payload, headers=conn.headers)
                code = resp.status_code
                if 200 <= code < 300:
                    try:
                        answer = resp.json()
                    except ValueError:
                        return {}
                    return answer if isinstance(answer, dict) else {}
                if code in _REFUSAL_CODES:
                    return _Refused(code)
                if 400 <= code < 500:
                    logger.warning(
                        "Platform rejected %d spans with HTTP %d — not retrying; "
                        "left buffered for the bound to age out.",
                        len(wire),
                        code,
                    )
                    return None
                # 5xx → transient; fall through to backoff + retry.
                logger.debug(
                    "Platform export HTTP %d (attempt %d/%d)",
                    code,
                    attempt + 1,
                    self._MAX_ATTEMPTS,
                )
            except Exception as exc:
                # Covers ConnectError, ConnectTimeout, ReadTimeout, PoolTimeout…
                # as httpx or as raw httpcore after a re-import (1.91.0).
                if not is_transport_error(exc):
                    raise
                logger.debug(
                    "Platform export transient error (attempt %d/%d)",
                    attempt + 1,
                    self._MAX_ATTEMPTS,
                    exc_info=True,
                )

            if attempt < self._MAX_ATTEMPTS - 1:
                time.sleep(self._BACKOFF_BASE * (2**attempt))

        return None

    def shutdown(self) -> None:
        if self._store is not None:
            try:
                self._store.close()
            except Exception:
                logger.debug("Failed to close exporter trace store", exc_info=True)
            self._store = None
