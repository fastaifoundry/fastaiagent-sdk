"""OTel tracer provider setup and management."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from opentelemetry.sdk.trace.export import SpanExporter

_provider: Any = None
# Threads that asked for the provider at once each built their own (1.89.0):
# exporters attach to one, so the others' spans were never exported.
_provider_lock = threading.Lock()

# Whether the SDK's provider should try to become OTel's *global* provider.
# Turned off by ``connect(export_traces=False)`` so a foreign runtime that owns
# its own exporter keeps its global provider — one exporter per process.
_claim_global: bool = True


def suppress_global_provider() -> None:
    """Stop :func:`get_tracer_provider` from calling ``set_tracer_provider``.

    For a process where another framework (LangChain, CrewAI, LlamaIndex…)
    already owns the global tracer provider and its exporter. The SDK still
    creates its own provider for its own spans — it just doesn't try to claim
    the global slot. Call this *before* the provider is first created; OTel's
    global set is first-wins and cannot be undone afterwards.
    """
    global _claim_global
    _claim_global = False


def tracing_enabled() -> bool:
    """Whether the master switch (``FASTAIAGENT_TRACE_ENABLED``) is on.

    Resolver for the registry in :mod:`fastaiagent._internal.env`. Reads the
    cached :class:`~fastaiagent._internal.config.SDKConfig`, so
    ``fa.config.trace_enabled = False`` works as well as the environment
    variable. Never raises — a broken config must not take the runtime with it.
    """
    try:
        from fastaiagent._internal.config import get_config

        return bool(get_config().trace_enabled)
    except Exception:  # pragma: no cover — defensive
        logger.debug("Could not resolve trace_enabled; assuming tracing is on", exc_info=True)
        return True


def get_tracer_provider() -> Any:
    """Get or create the OTel TracerProvider singleton.

    **The master switch lives here.** With ``FASTAIAGENT_TRACE_ENABLED`` off we
    hand back OTel's ``NoOpTracerProvider``, whose tracers mint non-recording
    spans: ``set_attribute`` is a no-op, ``on_end`` never fires, so nothing is
    built, nothing reaches ``local.db``, and there is nothing for any exporter to
    export. Suppressing here rather than in ``trace.storage.on_end`` is the
    difference between "captured then dropped" and "never captured" — it also
    costs nothing at runtime, because the payload is never serialized.

    The no-op provider is deliberately **not** cached in ``_provider``: flipping
    ``fa.config.trace_enabled`` back on (or clearing the config cache in a test)
    then builds the real provider on the next call, with no ``reset()`` needed.
    """
    global _provider
    if _provider is not None:
        return _provider
    if not tracing_enabled():
        from opentelemetry.trace import NoOpTracerProvider

        return NoOpTracerProvider()

    from opentelemetry.sdk.trace import TracerProvider

    from fastaiagent.trace.storage import LocalStorageProcessor

    with _provider_lock:
        if _provider is None:
            provider: Any = TracerProvider()
            provider.add_span_processor(LocalStorageProcessor())
            if _claim_global:
                from opentelemetry import trace as otel_trace

                # Only while the slot is still OTel's default proxy. An app that
                # set its own provider first keeps it (first-wins either way);
                # asking again only logged "Overriding of current TracerProvider
                # is not allowed" (1.96.0).
                if isinstance(otel_trace.get_tracer_provider(), otel_trace.ProxyTracerProvider):
                    otel_trace.set_tracer_provider(provider)
            _provider = provider
    return _provider


def get_tracer(name: str = "fastaiagent") -> Any:
    """Get a tracer instance."""
    return get_tracer_provider().get_tracer(name)


def add_span_processor(processor: Any) -> bool:
    """Attach ``processor`` to the SDK's provider; ``False`` when tracing is off.

    With the master switch off :func:`get_tracer_provider` returns a no-op
    provider that has no ``add_span_processor`` at all, so every registration
    site (the plane exporter, HITL, eval verdicts, ``add_exporter``) has to go
    through here rather than reaching for the provider itself.
    """
    provider = get_tracer_provider()
    attach = getattr(provider, "add_span_processor", None)
    if attach is None:
        logger.debug(
            "Tracing is disabled (FASTAIAGENT_TRACE_ENABLED); span processor not registered."
        )
        return False
    attach(processor)
    return True


def _filtered_status(span: Any) -> Any:
    """Apply the egress payload gate to a span's status description, or ``None``.

    The third channel, and the last one. A span's ``Status`` carries a free-text
    *description*, and for a guardrail span that description **is** the rule's
    failure message (``trace.span``: ``Status(StatusCode.ERROR, message)``) — for
    an ``llm_judge`` rule the judge's raw reply, for ``groundedness`` the claims it
    quoted out of the model's answer.

    ``_rebuild_span`` copies ``status`` by reference, so filtering attributes and
    events still let that text reach a Datadog or Jaeger exporter with
    ``FASTAIAGENT_TRACE_PAYLOADS=0`` set. The SDK→plane path carries ``status`` as a
    bare code string. The text of a failed step with no recorded exception goes there
    as the attribute ``otel.status_description`` (1.115.0), under the attribute gate.

    The **code** is structural and always survives — an operator with payloads off
    still sees that the span errored, and the guardrail attributes still say which
    rule and that it blocked. Only the description is withheld.
    """
    from opentelemetry.trace import Status

    from fastaiagent.trace.redaction import _walk_and_redact, get_redaction_policy
    from fastaiagent.trace.span import export_payloads_enabled

    status = getattr(span, "status", None)
    description = getattr(status, "description", None)
    if status is None or not description:
        return None

    if not export_payloads_enabled():
        return Status(status.status_code)

    # Credentials never egress (1.89.0, P9): the description is ``str(e)`` for a
    # span that recorded an exception, and that can carry a key.
    from fastaiagent._internal.scrub import known_credential_values, scrub_secrets

    clean = scrub_secrets(description, known_credential_values())
    policy = get_redaction_policy()
    if policy is not None and policy.mode in ("capture", "both") and policy._compiled:
        clean = _walk_and_redact(clean, policy)
    if clean != description:
        return Status(status.status_code, clean)
    return None


def _rebuild_span(
    span: Any, attributes: dict[str, Any], events: Any = None, status: Any = None
) -> Any:
    """Return a ``ReadableSpan`` identical to ``span`` but with new attributes/events/status.

    ``ReadableSpan.attributes`` is immutable, so redacting/stripping for export
    means reconstructing the span. All other fields are copied by reference.
    """
    from opentelemetry.sdk.trace import ReadableSpan

    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attributes,
        events=span.events if events is None else events,
        links=span.links,
        kind=span.kind,
        instrumentation_scope=span.instrumentation_scope,
        status=span.status if status is None else status,
        start_time=span.start_time,
        end_time=span.end_time,
    )


def _filtered_events(span: Any) -> Any:
    """Apply the egress payload gate to a span's events, or ``None`` if unchanged.

    The dict-shaped sibling lives in ``redaction.apply_event_export_policy``; OTel
    spans carry real ``Event`` objects, so this rebuilds them while borrowing the
    same key registry. Returning ``None`` keeps the zero-copy fast path — the
    common case is a span with no events at all.
    """
    from opentelemetry.sdk.trace import Event

    from fastaiagent.trace.redaction import (
        SENSITIVE_EVENT_ATTR_KEYS,
        _walk_and_redact,
        get_redaction_policy,
    )
    from fastaiagent.trace.span import export_payloads_enabled

    events = getattr(span, "events", None)
    if not events:
        return None

    from fastaiagent._internal.scrub import known_credential_values, scrub_secrets

    payloads_ok = export_payloads_enabled()
    policy = get_redaction_policy()
    masker = (
        policy
        if (policy is not None and policy.mode in ("capture", "both") and policy._compiled)
        else None
    )

    # Credentials never egress, whatever the payload setting (1.89.0, P9): an
    # exception message can carry a key a provider echoed back, or one user
    # code formatted in. Only computed when a message would actually go out.
    secrets = known_credential_values() if payloads_ok else []

    rebuilt = []
    changed = False
    for event in events:
        attrs = dict(getattr(event, "attributes", None) or {})
        for key in SENSITIVE_EVENT_ATTR_KEYS:
            if key not in attrs:
                continue
            if not payloads_ok:
                attrs.pop(key, None)
                changed = True
                continue
            value = attrs[key]
            if isinstance(value, str):
                clean = scrub_secrets(value, secrets)
                if clean != value:
                    attrs[key] = clean
                    changed = True
            if masker is not None:
                attrs[key] = _walk_and_redact(attrs[key], masker)
                changed = True
        rebuilt.append(Event(name=event.name, attributes=attrs, timestamp=event.timestamp))
    return rebuilt if changed else None


class _EgressFilteredExporter:
    """Wraps a user exporter so spans are payload-filtered/redacted on the way out.

    security_audit_2 N4: previously redaction was applied only to the copy that
    ``LocalStorageProcessor`` writes to SQLite, so exporters registered here
    received raw, unredacted spans — contradicting the documented behavior. This
    runs every span through :func:`apply_export_policy` (payload gate + redaction)
    before delegating, so third-party exporters honor the same egress rules as
    the control-plane exporter.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Any) -> Any:
        from fastaiagent.trace.redaction import apply_export_policy

        filtered = []
        for span in spans:
            try:
                attrs = dict(span.attributes or {})
                # A local-only span (a replay, a Playground call) never leaves
                # the machine, through a third-party exporter either (1.89.0).
                if attrs.get("fastaiagent.export.local_only"):
                    continue
                new_attrs = apply_export_policy(attrs)
                new_events = _filtered_events(span)
                new_status = _filtered_status(span)
                unchanged = new_attrs == attrs and new_events is None and new_status is None
                filtered.append(
                    span if unchanged else _rebuild_span(span, new_attrs, new_events, new_status)
                )
            except Exception:
                # Fail closed: if we can't rebuild a filtered span, drop it from
                # the export batch rather than leak an unfiltered one. It remains
                # in local.db regardless.
                logger.debug("Egress filter failed for a span; dropping it", exc_info=True)
        return self._inner.export(filtered)

    def shutdown(self) -> Any:
        return self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> Any:
        return self._inner.force_flush(timeout_millis)


def add_exporter(exporter: SpanExporter) -> None:
    """Add any OTel-compatible exporter (Datadog, Jaeger, etc.).

    The exporter is wrapped so payloads are stripped/redacted for export per the
    egress-gated privacy model (N3/N4) — see :class:`_EgressFilteredExporter`.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    wrapped = _EgressFilteredExporter(exporter)
    add_span_processor(BatchSpanProcessor(wrapped))


def reset() -> None:
    """Reset the tracer provider (for testing)."""
    global _provider, _claim_global
    with _provider_lock:
        _claim_global = True
        if _provider is not None:
            try:
                _provider.shutdown()
            except Exception:
                logger.debug("Failed to shutdown tracer provider", exc_info=True)
        _provider = None
