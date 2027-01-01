"""Connection management for the FastAIAgent platform."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from fastaiagent._version import __version__

logger = logging.getLogger(__name__)


def _export_checkpoints_env() -> bool:
    """Resolver for ``FASTAIAGENT_EXPORT_CHECKPOINTS`` (registered in ``ENV_FLAGS``).

    Until 1.67.0 this was ``!= "0"``, so the documented ``false``/``no``/``off``
    spellings kept replicating checkpoint state to the plane. Fails closed on an
    unparseable value: a typo in an egress opt-out must not egress.
    """
    from fastaiagent._internal.env import env_flag

    return env_flag("FASTAIAGENT_EXPORT_CHECKPOINTS", default=True, on_unparsed=False)


def _log_egress_posture() -> None:
    """Log the resolved egress posture once per ``connect()``.

    1.67.0 changed how three of these switches parse (see CHANGELOG). A line in
    the log at connect time is how an operator sees that their value was read
    the way they meant it, without having to reason about the parser.
    """
    from fastaiagent.eval.platform_export import eval_export_enabled
    from fastaiagent.trace.otel import tracing_enabled
    from fastaiagent.trace.span import export_payloads_enabled

    logger.info(
        "fastaiagent egress posture: tracing=%s payloads=%s traces=%s "
        "checkpoints=%s evals=%s",
        "on" if tracing_enabled() else "OFF",
        "on" if export_payloads_enabled() else "OFF",
        "on" if _connection._platform_processor is not None else "OFF",
        "on" if _connection.export_checkpoints else "OFF",
        "on" if eval_export_enabled() else "OFF",
    )


class _Connection:
    """Singleton holding platform connection state."""

    def __init__(self) -> None:
        self.api_key: str | None = None
        self.target: str = ""
        self.project: str | None = None
        self.domain_id: str | None = None
        self.project_id: str | None = None
        self.scopes: list[str] = []
        # What the last connect()'s key check found (1.97.0): "verified",
        # "unreachable", or "HTTP <code>" for an answer that is not the plane's.
        # Only ``fastaiagent connect`` reads it, to stop reporting success.
        self.check_result: str | None = None
        self.policy_cache: dict[str, Any] | None = None
        # WS4 governance: client fail mode. Default "open" preserves today's
        # behavior (a missing policy cache => the tool gate is a no-op). "closed"
        # opts in to fail-closed at the gate when governance can't be confirmed.
        self.governance_fail_mode: str = "open"
        # Gap 2 registration: auto-register agents as governed console objects
        # while connected. ON by default so ``connect()`` means "fully
        # connected" — opt out with ``connect(auto_register=False)``.
        self.auto_register: bool = True
        # Optional console origin for deep links, when it differs from the API
        # ``target`` (split-origin dev). Defaults to ``target`` when unset.
        self.console_url: str | None = None
        self._platform_processor: Any = None
        self._platform_exporter: Any = None
        self._hitl_processor: Any = None
        self._eval_processor: Any = None
        # Agent-CI verdict egress posture. None = unset (resolved against
        # FASTAIAGENT_EXPORT_EVALS, then default-on when connected).
        self.export_evals: bool | None = None
        # Replay / Playground egress (1.89.0). None = FASTAIAGENT_EXPORT_EXPERIMENTS.
        self.export_experiments: bool | None = None
        # Checkpoint-state replication to the plane (N7). Resolved to a bool at
        # connect(); default on. Local durability is independent of this.
        self.export_checkpoints: bool = True

    @property
    def is_connected(self) -> bool:
        return self.api_key is not None

    @property
    def headers(self) -> dict[str, str]:
        from fastaiagent._internal.wire import PLANE_WIRE_PROTOCOL, PROTOCOL_HEADER

        return {
            "X-API-Key": self.api_key or "",
            "Content-Type": "application/json",
            "User-Agent": f"fastaiagent-sdk/{__version__}",
            PROTOCOL_HEADER: PLANE_WIRE_PROTOCOL,
        }

    def __repr__(self) -> str:
        # security_review_1.md M8 — never let ``repr(_connection)`` leak
        # the live API key (which lands in tracebacks, REPL output,
        # debug prints, etc.). Show just enough to confirm wiring.
        key = self.api_key or ""
        suffix = key[-4:] if len(key) >= 4 else ""
        redacted = f"***{suffix} (len={len(key)})" if key else "<unset>"
        return (
            f"_Connection(target={self.target!r}, project={self.project!r}, "
            f"api_key={redacted})"
        )


_global_connection = _Connection()


class _ConnectionProxy:
    """Scope-aware stand-in for the process-global connection.

    Reads resolve to the active :func:`fastaiagent.runtime.job_scope`
    connection (when one is set via ContextVar), else the process-global.
    Writes ALWAYS target the process-global — ``connect()`` / ``disconnect()``
    set the tenant; per-job overrides are installed by ``job_scope()`` through
    the ContextVar, not attribute writes.

    This makes every existing ``_connection.<attr>`` read job-scope-aware with
    no read-site changes (so no site can leak). In a background exporter thread
    (no active scope) reads resolve to the global — correct for one tenant per
    runner.
    """

    def _resolve(self) -> _Connection:
        from fastaiagent._internal.scope import scoped_connection

        active = scoped_connection.get()
        return active if active is not None else _global_connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(_global_connection, name, value)

    def __repr__(self) -> str:
        return repr(self._resolve())


_connection: Any = _ConnectionProxy()


def get_connection() -> _Connection:
    """Return the active connection: the ``job_scope()`` override if set, else
    the process-global. Equivalent to reading ``_connection``; provided as an
    explicit accessor for new code."""
    from fastaiagent._internal.scope import scoped_connection

    active = scoped_connection.get()
    return active if active is not None else _global_connection


def _normalize_target(target: str) -> str:
    """Normalize a platform target URL.

    Strips trailing slashes and validates that the caller supplied an
    explicit ``http://`` or ``https://`` scheme. We used to silently
    add a scheme (``http`` for hosts that *looked* local, ``https``
    otherwise), but that hid two real risks (security_review_1.md M10):

    * A typo like ``localhost.attacker.com`` matched
      ``host.endswith(".localhost")`` and got an unencrypted ``http://``
      URL — a network attacker could intercept the API key.
    * Auto-promoting bare hostnames to ``https`` looked safe but masked
      configuration mistakes (the user *thought* they pointed at a
      private gateway and we silently rewrote it).

    Now we refuse silently-rewriting and require the caller to be
    explicit. ``connect()`` callers that only pass ``"localhost:7842"``
    will get a clear ValueError pointing at the fix.
    """
    t = (target or "").strip().rstrip("/")
    if not t:
        return t
    if "://" not in t:
        raise ValueError(
            f"target must include an explicit scheme (got {t!r}). "
            "Use 'http://...' for plain HTTP loopback dev or 'https://...' "
            "for the production platform."
        )
    scheme = t.split("://", 1)[0].lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            f"target scheme must be 'http' or 'https' (got {scheme!r})."
        )
    return t


def connect(
    api_key: str,
    target: str | None = None,
    project: str | None = None,
    *,
    governance_fail_mode: str | None = None,
    auto_register: bool = True,
    console_url: str | None = None,
    export_traces: bool = True,
    export_evals: bool | None = None,
    export_checkpoints: bool | None = None,
    export_experiments: bool | None = None,
) -> None:
    """Connect the SDK to FastAIAgent Platform for observability,
    prompt management, and evaluation services.

    ``export_experiments`` (1.89.0) controls whether replay reruns and
    Playground calls are exported. They are not by default: a rerun is not a
    run of the agent, and counted as one on the plane. ``None`` defers to
    ``FASTAIAGENT_EXPORT_EXPERIMENTS`` (default off); this kwarg wins over it.

    All SDK features work without connect(). This adds platform
    backends alongside local storage.

    The API key carries its own domain and project scope from the
    platform. The ``project`` parameter is an optional override
    for the trace export payload.

    ``target`` is your program address, shown in the console when you create
    an API key. It falls back to ``FASTAIAGENT_TARGET``; with neither, this
    raises ``ValueError``. Until 1.100.0 it defaulted to
    ``https://app.fastaiagent.net``, a host that no longer exists — every
    account now has its own address, so no fixed default can be right.

    ``governance_fail_mode`` (WS4) is an opt-in posture: ``"closed"`` makes a
    governed agent refuse tool calls when governance can't be confirmed (the
    plane was unreachable at connect, so no policy is cached); the default
    ``"open"`` preserves today's fail-open behavior. The resolved mode is
    attested to the plane on enrollment. Falls back to the
    ``FASTAIAGENT_GOVERNANCE_FAIL_MODE`` env var when the argument is omitted.

    ``auto_register`` (Gap 2) makes ``connect()`` mean *fully connected*: every
    agent that exists now is registered as a governed console object, and
    agents created later register themselves on first run. This creates objects
    in your console (best-effort, idempotent by name, non-fatal). Opt out with
    ``auto_register=False`` — then register explicitly via ``agent.push()`` or
    ``fastaiagent push``. ``console_url`` overrides the console origin used for
    deep links when it differs from ``target`` (split-origin dev).

    ``export_traces=False`` connects for *everything but tracing*: policy pull,
    ``Scorer.from_platform``, prompts, governance still work, but no platform
    span exporter is registered and the SDK does not claim OTel's global tracer
    provider. That is the mode for a **foreign runtime** — a LangChain / CrewAI
    / LlamaIndex app that already owns an OTLP exporter and only wants to borrow
    SDK primitives (``run_guardrail``, ``plane_guardrails_for_agent``,
    ``Scorer``). It keeps the "one exporter per process" rule: the borrower
    computes with the primitive and emits with :func:`fastaiagent.emit_guardrail`
    / :func:`fastaiagent.emit_evaluation` on *its own* tracer. Note that OTel's
    global provider is first-wins — if the SDK's provider was already created
    and claimed the global before this call, the claim can't be taken back
    (a foreign runtime that set its provider first is unaffected either way).
    After an earlier ``connect()`` it sends the traces that still wait, then stops
    (1.115.0); until then the earlier call went on sending.
    The default preserves today's behavior.

    ``export_evals`` controls whether Agent-CI verdicts (run aggregates, gate
    outcome, thresholds, git provenance, per-case scorer verdicts + ``trace_id``s)
    are pushed to the plane. **Case inputs and outputs are never sent** — the plane
    joins content via trace ingest. Defaults to on when connected (consistent with
    traces, checkpoints and HITL events); ``FASTAIAGENT_EXPORT_EVALS=0`` sets it
    from the environment, and this kwarg wins over the env.

    Eval export is *egress*, not enforcement, so this flag is final: the plane
    cannot override it. What a connected plane does instead is **mark** agents
    that produce no eval evidence — the enroll call reports this posture so
    "export disabled" stays distinguishable from "not running evals". Preview
    exactly what would leave with ``fastaiagent eval export --dry-run``.

    ``export_checkpoints`` controls whether checkpoint **state** (``state_snapshot``,
    ``node_input``/``node_output``, ``interrupt_context``) is replicated to the
    plane. Defaults on; ``FASTAIAGENT_EXPORT_CHECKPOINTS=0`` sets it from the
    environment, and this kwarg wins. It is **independent** of ``export_traces``.

    Important: this gates *replication only* — your **local** durability
    (SQLite/Postgres) is untouched, so same-machine crash/interrupt **resume
    still works** with it off. What the plane replica additionally provides, and
    what you therefore lose by disabling it, is: **cross-machine / distributed
    runner resume** (a runner picking up an execution started on another host
    reads the plane via ``restore_from_plane``), **disaster recovery** if the
    local store is lost, and **console visibility** of execution state. Keep it
    on if you rely on any of those; set it off only when same-machine local
    durability is sufficient and checkpoint state must not leave the machine.
    """
    import os

    import httpx

    from fastaiagent._internal.errors import PlatformAuthError, PlatformConnectionError

    # Resolve and validate before touching the connection, so a missing or bad
    # target leaves the previous connection as it was.
    resolved_target = _normalize_target(target or os.environ.get("FASTAIAGENT_TARGET") or "")
    if not resolved_target:
        raise ValueError(
            "No target. Pass target= or set FASTAIAGENT_TARGET to your program "
            "address, shown in the console when you create an API key."
        )

    # An earlier connect() left its trace sender running, and it uses the connection of
    # the moment it sends. So ``export_traces=False`` did not stop it, and traces that
    # waited for one plane went to the next (1.115.0). It is stopped only when traces are
    # turned off: a run on another thread may finish a span while this connects.
    if not export_traces:
        _stop_trace_sender()
    elif _connection._platform_processor is not None:
        old = (_connection.api_key, _connection.target, _connection.project)
        if old != (api_key, resolved_target, project):
            _connection._platform_processor.force_flush(timeout_millis=5000)

    _connection.api_key = api_key
    _connection.target = resolved_target
    _connection.project = project
    # WS4 governance fail mode: explicit kwarg > env var > "open" (non-breaking
    # default = today's fail-open behavior). Only the literal "closed" hardens the
    # gate, so a typo can never silently fail-close.
    _mode = (
        governance_fail_mode
        if governance_fail_mode is not None
        else os.environ.get("FASTAIAGENT_GOVERNANCE_FAIL_MODE")
    )
    _normalized_mode = (_mode or "").strip().lower()
    if _normalized_mode and _normalized_mode not in ("open", "closed"):
        # Only the literal "closed" hardens the gate — but until 1.67.0 a typo
        # ("close", "strict") silently resolved to fail-open with no signal at
        # all. The semantics stay; the silence does not.
        logger.warning(
            "FASTAIAGENT_GOVERNANCE_FAIL_MODE=%r is not recognised; using 'open' "
            "(fail-open). Accepted values: open, closed.",
            _mode,
        )
    _connection.governance_fail_mode = "closed" if _normalized_mode == "closed" else "open"
    _connection.auto_register = auto_register
    _connection.console_url = console_url
    # Egress posture for Agent-CI verdicts. None = unset, resolved against
    # FASTAIAGENT_EXPORT_EVALS (then default-on) at each check — see
    # fastaiagent/eval/platform_export.py::eval_export_enabled.
    _connection.export_evals = export_evals
    # Replays and Playground calls: local-only unless opted in (1.89.0). None =
    # unset, resolved against FASTAIAGENT_EXPORT_EXPERIMENTS at each span — see
    # fastaiagent/trace/provenance.py::experiments_exported.
    _connection.export_experiments = export_experiments
    # Checkpoint-state replication to the plane (N7). kwarg > env > default-on.
    # Independent of ``export_traces``: some users want durable state replicated
    # for cross-machine/DR resume but not trace payloads, and vice-versa.
    if export_checkpoints is None:
        export_checkpoints = _export_checkpoints_env()
    _connection.export_checkpoints = export_checkpoints

    # Must happen before anything can touch get_tracer_provider() — OTel's
    # global set is first-wins, so suppression only works pre-creation.
    if not export_traces:
        from fastaiagent.trace.otel import suppress_global_provider

        suppress_global_provider()

    # Lightweight auth check — also captures domain/project from the key
    _connection.check_result = None
    try:
        with httpx.Client(timeout=10, verify=True) as client:
            resp = client.get(
                f"{_connection.target}/public/v1/auth/check",
                headers=_connection.headers,
            )
            if resp.status_code == 401:
                _connection.api_key = None
                _connection.project = None
                raise PlatformAuthError(
                    "Invalid API key. Check your key in the console "
                    "(https://login.fastaiagent.net/ for the hosted plane)."
                )
            if resp.status_code == 403:
                _connection.api_key = None
                _connection.project = None
                raise PlatformAuthError(f"Forbidden: {resp.text}")
            if resp.status_code == 200:
                data = resp.json()
                _connection.domain_id = data.get("domain_id")
                _connection.project_id = data.get("project_id")
                _connection.scopes = data.get("scopes", [])
                _connection.check_result = "verified"
                logger.info(
                    "Connected to platform: domain=%s project=%s scopes=%s",
                    _connection.domain_id,
                    _connection.project_id,
                    _connection.scopes,
                )
            else:
                _connection.check_result = f"HTTP {resp.status_code}"
                logger.warning(
                    "The key check at %s answered HTTP %s; the key is not verified. "
                    "Is the target a FastAIAgent plane?",
                    _connection.target,
                    resp.status_code,
                )
    except httpx.ConnectError:
        # Allow connecting even if platform is unreachable — traces will
        # queue locally and export when the platform becomes available.
        _connection.check_result = "unreachable"
        logger.warning(
            "Could not reach platform at %s. "
            "Connection stored — traces will export when platform is reachable.",
            _connection.target,
        )
    except (PlatformAuthError, PlatformConnectionError):
        raise

    # Pull + cache the governance policy (best-effort). Tool calls gate against
    # this cache (see fastaiagent.governance); on a pull failure we keep the
    # last-known cache rather than clearing it.
    try:
        with httpx.Client(timeout=10, verify=True) as client:
            presp = client.get(
                f"{_connection.target}/public/v1/policy", headers=_connection.headers
            )
        if presp.status_code == 200:
            _connection.policy_cache = presp.json()
            # Rebuild plane-authored guardrails against the fresh policy version.
            from fastaiagent.guardrail.from_policy import clear_cache

            clear_cache()
            logger.info(
                "Cached governance policy: version=%s approval_policies=%d guardrail_rules=%d",
                _connection.policy_cache.get("version"),
                len(_connection.policy_cache.get("approval_policies", []) or []),
                len(_connection.policy_cache.get("guardrail_rules", []) or []),
            )
        elif _connection.check_result == "verified":
            _warn_policy_unavailable(f"HTTP {presp.status_code}", presp.status_code)
    except Exception as exc:
        # An unreachable plane was already reported by the key check above.
        if _connection.check_result == "verified":
            _warn_policy_unavailable(type(exc).__name__, None)
        else:
            logger.debug("Could not pull governance policy (keeping last-known)", exc_info=True)

    # Register platform trace exporter. Skipped by export_traces=False so a
    # foreign runtime keeps exactly one exporter — its own.
    if export_traces and _connection._platform_processor is None:
        try:
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            from fastaiagent.trace.otel import add_span_processor
            from fastaiagent.trace.platform_export import PlatformSpanExporter

            exporter = PlatformSpanExporter()
            processor = BatchSpanProcessor(exporter)
            if add_span_processor(processor):
                _connection._platform_processor = processor
                _connection._platform_exporter = exporter
        except Exception:
            logger.debug("Could not register platform trace exporter", exc_info=True)
    elif not export_traces:
        logger.info(
            "connect(export_traces=False): no platform span exporter registered; "
            "emit guardrail/eval spans on your own tracer "
            "(fastaiagent.emit_guardrail / emit_evaluation)."
        )

    # Register the connected-HITL event exporter. This is secondary/opportunistic
    # insurance — the primary drain trigger is a per-emit daemon thread (see
    # trace/hitl_export.py), because tracing is trace=-gated and a trace=False
    # paused run produces no spans for the processor to flush on. Registering it
    # here still gives a backlog flush on the next traced span + a clean drain on
    # disconnect()'s force_flush.
    try:
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        from fastaiagent.trace.hitl_export import get_hitl_exporter
        from fastaiagent.trace.otel import add_span_processor

        if _connection._hitl_processor is None:  # one, however often connect() is called
            hitl_processor = BatchSpanProcessor(get_hitl_exporter())
            if add_span_processor(hitl_processor):
                _connection._hitl_processor = hitl_processor
    except Exception:
        logger.debug("Could not register HITL event exporter", exc_info=True)

    # Register the Agent-CI verdict exporter (Part D). Same rationale as HITL:
    # the primary drain trigger is a per-gate daemon kick (eval runs aren't
    # span-driven), so this processor is the backlog/flush-on-disconnect path.
    # Skipped entirely when the posture is off — nothing is queued in that case.
    try:
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        from fastaiagent.eval.platform_export import eval_export_enabled, get_eval_exporter
        from fastaiagent.trace.otel import add_span_processor

        if eval_export_enabled() and _connection._eval_processor is None:
            eval_processor = BatchSpanProcessor(get_eval_exporter())
            if add_span_processor(eval_processor):
                _connection._eval_processor = eval_processor
    except Exception:
        logger.debug("Could not register eval run exporter", exc_info=True)

    # Flush any checkpoint backlog written while disconnected (WS2 durability).
    # Checkpoints aren't span-driven, so replication is write-kicked by the
    # checkpointers; this one-shot drain catches a backlog from before connect().
    # Best-effort, on a daemon thread — connect() never blocks on the plane.
    try:
        from fastaiagent.checkpointers import platform_replica

        platform_replica.drain_all_async()
    except Exception:
        logger.debug("Could not kick checkpoint drain on connect", exc_info=True)

    # Gap 2 registration flush — register every agent that already exists so the
    # "define agents → connect() → run" ordering links every trace from the
    # first (the strong path). Synchronous so it completes before the user's
    # next run; but it only does work when agents pre-exist (the intuitive
    # "connect() first" ordering finds an empty registry and is not slowed).
    # Best-effort — never raises into connect(). Returns the pushed agent_ids to
    # feed governance enrollment below (closing the governed_agent_ids gap).
    governed_agent_ids: list[str] = []
    if auto_register:
        try:
            from fastaiagent._platform.push import flush_pending_registrations

            governed_agent_ids = flush_pending_registrations()
            if governed_agent_ids:
                logger.info(
                    "Registered %d agent(s) with the plane on connect.",
                    len(governed_agent_ids),
                )
        except Exception:
            logger.debug("Could not flush agent registrations on connect", exc_info=True)

    # WS4 governance enrollment (fire-and-forget attestation). One-shot best-effort
    # POST to /public/v1/governance/enroll on a daemon thread so connect() never
    # blocks on or raises from the plane — same non-blocking model as the checkpoint
    # drain above. NOT a durable outbox (enrollment is ephemeral attestation): a 4xx
    # is terminal, transient failures are dropped. Runs after the auth-check +
    # policy-pull + registration flush so domain/project/policy_cache/fail_mode and
    # the just-registered governed_agent_ids are populated. An agent pushed after
    # this re-enrolls with the full list (push._reenroll_if_new, 1.98.0).
    try:
        from fastaiagent._platform.push import enroll_governed_async, mark_enrolled

        # From here on, a push that adds an agent re-enrolls with the full list.
        mark_enrolled(governed_agent_ids)
        enroll_governed_async()
    except Exception:
        logger.debug("Could not kick governance enroll on connect", exc_info=True)

    try:
        _log_egress_posture()
    except Exception:  # pragma: no cover — a log line must never fail connect()
        logger.debug("Could not log egress posture", exc_info=True)


def push(agent: Any, *, force: bool = True) -> Any:
    """Register an agent's definition with the plane (Gap 2).

    First-class, explicit registration — the replacement for hand-written
    ``httpx.post(...)`` in user code. Equivalent to ``agent.push()``. Requires
    an active :func:`connect` and an ``agent:write`` scope. Returns a
    :class:`~fastaiagent._platform.push.PushResult`.
    """
    from fastaiagent._platform.push import push_agent

    if agent is None:
        raise ValueError("push() requires an Agent (e.g. fa.push(my_agent)).")
    return push_agent(agent, force=force, best_effort=False)


def _stop_trace_sender() -> None:
    """Send the traces that still wait, then stop the sender ``connect()`` started."""
    processor, exporter = _connection._platform_processor, _connection._platform_exporter
    if processor is None:
        return
    try:
        if exporter is not None:
            exporter.tried = set()
        processor.shutdown()  # sends what it holds first; a flush would also take new spans
        if exporter is not None and _connection.is_connected:
            from fastaiagent._internal.outbox import send_all

            send_all(exporter, exporter.tried)
            exporter.shutdown()
    except Exception:
        logger.debug("Failed to flush/shutdown the platform trace processor", exc_info=True)
    _connection._platform_processor = _connection._platform_exporter = None


def _send_waiting(get_exporter: Callable[[], Any]) -> None:
    from fastaiagent._internal.outbox import send_all

    try:
        send_all(get_exporter())
    except Exception:
        logger.debug("Could not send what waits on disconnect", exc_info=True)


def _start_sending_approvals_and_evals() -> list[threading.Thread]:
    """Send the approval events and eval runs that still wait (1.115.0), beside the
    traces: a plane that hangs is then waited for once, not once for each."""
    from fastaiagent.eval.platform_export import eval_export_enabled, get_eval_exporter
    from fastaiagent.trace.hitl_export import get_hitl_exporter

    exporters: list[Callable[[], Any]] = [get_hitl_exporter]
    if eval_export_enabled():
        exporters.append(get_eval_exporter)
    started = []
    for get_exporter in exporters:
        thread = threading.Thread(target=_send_waiting, args=(get_exporter,), daemon=True)
        try:
            thread.start()
        except RuntimeError:  # called from atexit: Python starts no more threads
            _send_waiting(get_exporter)
        else:
            started.append(thread)
    return started


def disconnect() -> None:
    """Disconnect from platform. Revert to local-only mode.

    First sends every trace, approval event, eval run and checkpoint that still
    waits, also from an outage earlier on. When the plane is down each is tried once
    more and stays in ``local.db`` for the next connected program. Logs a short
    session summary.
    """
    # Session summary (Gap 2 DX) — emitted before teardown, via the logger.
    try:
        from fastaiagent._platform import push as _push

        registered = len(_push._pushed)
        if registered:
            logger.info(
                "Session summary: %d agent(s) registered this session; "
                "flushing pending traces…",
                registered,
            )
    except Exception:
        logger.debug("Could not build session summary on disconnect", exc_info=True)

    others = _start_sending_approvals_and_evals() if _connection.is_connected else []
    _stop_trace_sender()
    for thread in others:
        thread.join()
    # Flush any pending checkpoint replications before tearing the connection
    # down (WS2 durability — non-lossy). Runs while still connected.
    try:
        from fastaiagent.checkpointers import platform_replica

        platform_replica.drain_all_sync()
    except Exception:
        logger.debug("Could not flush checkpoint outbox on disconnect", exc_info=True)
    _connection.api_key = None
    # Stopped once disconnected: their last flush has nothing left to do, and must not
    # wait for a plane that is down a second time.
    for name in ("_hitl_processor", "_eval_processor"):
        processor = getattr(_connection, name)
        if processor is not None:
            try:
                processor.shutdown()
            except Exception:
                logger.debug("Failed to shut down %s on disconnect", name, exc_info=True)
            setattr(_connection, name, None)
    _connection.project = None
    _connection.domain_id = None
    _connection.project_id = None
    _connection.scopes = []
    _connection.policy_cache = None
    try:
        from fastaiagent.guardrail.from_policy import clear_cache

        clear_cache()
    except Exception:
        logger.debug("Could not clear plane-guardrail cache on disconnect", exc_info=True)
    _connection.governance_fail_mode = "open"  # WS4: revert to non-breaking default
    _connection.auto_register = True
    _connection.console_url = None
    _connection.export_evals = None
    _connection.export_experiments = None
    _connection.export_checkpoints = True
    # Clear per-process registration state so a fresh connect() re-registers
    # (e.g. reconnecting to a different plane).
    try:
        from fastaiagent._platform import push as _push

        _push.reset_registration_state()
    except Exception:
        logger.debug("Could not reset registration state on disconnect", exc_info=True)


def _plane_guardrail_rules() -> list[dict[str, Any]]:
    """Guardrail rules distributed by the plane in the cached policy (``[]`` when
    not connected). Consumed by :mod:`fastaiagent.guardrail.from_policy` so a
    connected agent enforces plane-authored guardrails."""
    if _connection.policy_cache is None:
        return []
    return _connection.policy_cache.get("guardrail_rules") or []


def _plane_policy_version() -> str | None:
    """Version hash of the cached policy (changes when a rule is edited on the
    plane), used to key the plane-guardrail cache."""
    if _connection.policy_cache is None:
        return None
    return _connection.policy_cache.get("version")


def refresh_policy() -> str | None:
    """Re-pull the governance policy from the plane and return its version.

    ``connect()`` already pulls once; call this to pick up a guardrail authored on
    the plane after the session started. Plane-authored guardrails are rebuilt on
    the next agent run. No-op (returns ``None``) when not connected.
    """
    if not _connection.is_connected:
        return None
    try:
        import httpx

        with httpx.Client(timeout=10, verify=True) as client:
            presp = client.get(
                f"{_connection.target}/public/v1/policy", headers=_connection.headers
            )
        if presp.status_code == 200:
            _connection.policy_cache = presp.json()
            from fastaiagent.guardrail.from_policy import clear_cache

            clear_cache()
        else:
            _warn_policy_unavailable(f"HTTP {presp.status_code}", presp.status_code)
    except Exception as exc:
        _warn_policy_unavailable(type(exc).__name__, None)
    return _plane_policy_version()


def _warn_policy_unavailable(reason: str, status: int | None) -> None:
    """Say, at WARNING, that the plane's policy could not be pulled.

    It used to be a debug line. A connected agent then enforced no plane-authored
    guardrails and gated no tools, and nothing distinguished that from a plane
    with no rules authored.
    """
    kept = _connection.policy_cache is not None
    hint = " The API key needs the 'policy:read' scope." if status in (401, 403) else ""
    logger.warning(
        "Could not pull the plane's policy from %s (%s). %s%s",
        _connection.target,
        reason,
        "Keeping the last policy pulled: rules authored since then do not apply."
        if kept
        else "No plane-authored guardrails or approval policies apply in this process.",
        hint,
    )
