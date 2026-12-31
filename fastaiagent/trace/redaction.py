"""Opt-in redaction for trace span attributes.

Two redaction modes:

* **Capture-time** (``mode="capture"`` or ``mode="both"``): regex
  patterns are applied to sensitive attribute keys *before* the JSON
  blob is written to SQLite. Downstream OTel exporters added via
  :func:`fastaiagent.trace.otel.add_exporter` also receive redacted
  attributes, since redaction happens in the same processor before
  the batch span exporter sees the span.
* **Read-time** (``mode="read"`` or ``mode="both"``): the UI trace
  endpoints apply redaction on the way out when the caller passes
  ``?redact=true``. Useful for operator screen-shares without
  changing what's stored.

**Defaults to OFF.** No redaction happens until a caller invokes
:func:`set_redaction_policy`. This is intentional per the v1.14
top-3-recommendation decision log:
``claude_files/top3recommendation.md`` §1.5 decision 1.

For a coarser "redact every payload field" knob, see
``FASTAIAGENT_TRACE_PAYLOADS=0`` in ``fastaiagent.trace.span`` — that
drops payload-bearing fields entirely instead of masking them.

Example::

    from fastaiagent.trace.redaction import RedactionPolicy, set_redaction_policy

    set_redaction_policy(RedactionPolicy(
        patterns=[r"sk-[A-Za-z0-9]{32,}", r"\\b\\d{4}-\\d{4}-\\d{4}-\\d{4}\\b"],
        replacement="[REDACTED]",
        mode="capture",
    ))
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal

RedactionMode = Literal["off", "capture", "read", "both"]

#: Why a step failed, when only its OTel status text says so (1.115.0). The name is
#: OpenTelemetry's own, for a store that has no field for that text.
STATUS_TEXT_ATTR = "otel.status_description"

# Span attribute keys whose values may contain sensitive payload content.
#
# This is the AUTHORITATIVE payload registry. It drives two things:
#   1. Redaction — masks these keys' string values (capture/read/export).
#   2. Export payload gate — ``apply_export_policy`` drops these keys entirely
#      when ``FASTAIAGENT_TRACE_PAYLOADS=0`` (egress-gated model, N3).
# Local capture is always full fidelity, so any attribute holding free-text /
# user / model content MUST be listed here or it will egress even when the
# operator opted out. Structural metadata (counts, latencies, ids, types,
# model/provider names, tool schemas) is deliberately absent so it always flows.
# Adding a new payload attribute anywhere in the codebase is a one-line change
# here — keep this in sync.
SENSITIVE_ATTR_KEYS: frozenset[str] = frozenset(
    {
        # GenAI semantic-convention payloads (see ``fastaiagent.trace.span``).
        "gen_ai.request.messages",
        "gen_ai.request.tools",
        "gen_ai.response.content",
        "gen_ai.response.tool_calls",
        # What the model showed of its reasoning (1.91.0, decision B2-4: kept
        # locally, exported only with payloads on).
        "gen_ai.response.reasoning",
        # Decisions API (``LLMClient.adecide``): the evidence the questions were
        # asked about — user content. The questions and the answers alongside it
        # (``fastaiagent.decision.questions`` / ``.answers``) are developer-authored
        # structure and probabilities, exported like guardrail scores.
        "fastaiagent.decision.input",
        # The Playground root's resolved prompt and reply (1.89.0): the span the
        # trace page opens on, so its Input/Output tabs show the call.
        "fastaiagent.playground.input",
        "fastaiagent.playground.output",
        # Foreign-OTel normalization targets. ``trace.normalize`` writes the
        # consolidated prompt/completion text onto these keys for every span
        # captured from LangChain / CrewAI / PydanticAI / OpenLLMetry before it
        # is stored, and the local UI's trace search indexes them
        # (``ui.db._FTS_INPUT_KEYS`` / ``_FTS_OUTPUT_KEYS``). They held prompts
        # and completions in clear and were absent from this registry until
        # 1.67.0, so an integration-captured agent egressed both even with
        # ``FASTAIAGENT_TRACE_PAYLOADS=0``. Local capture is unaffected — the
        # gate is on the export path only — so search still matches them.
        "gen_ai.prompt",
        "gen_ai.completion",
        "gen_ai.response.text",
        "fastaiagent.gen_ai.prompt",
        "fastaiagent.gen_ai.response.text",
        # ``normalize`` only *fills* the canonical keys above; it never removes
        # the foreign ones, so the OpenInference originals it read the text out
        # of are still on the span when it is exported. Gating the copy and
        # shipping the original would have been the same leak with extra steps.
        "input.value",
        "output.value",
        # The current OpenTelemetry GenAI semantic conventions carry the whole
        # conversation on single keys (no index), and Pydantic AI's own
        # instrumentation writes them plus its message dump and final answer.
        # None of these was registered, so a run captured with
        # ``enable_otel_capture()`` egressed prompts, replies and tool results
        # with ``FASTAIAGENT_TRACE_PAYLOADS=0`` (1.95.0 check, 1.96.0 fix).
        # ``gen_ai.tool.definitions`` and ``tool.parameters`` are tool schemas
        # (structure), so they stay clear.
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "pydantic_ai.all_messages",
        "final_result",
        # OpenInference's CrewAI instrumentor: the crew's tasks carry the user's
        # request in each ``description``, and its agents carry role/goal/
        # backstory, the prompt text ``crewai.agent.goal`` already gates below.
        "crew_tasks",
        "crew_agents",
        # The LangChain integration (removed in 1.96.0) wrote the chain's inputs
        # and outputs onto these bare keys. They are generic names, but only a
        # span attribute is ever matched against this registry, and spans it
        # stored before 1.96.0 still hold the full serialized prompt and
        # completion here.
        "input",
        "output",
        # Agent inputs/outputs/system prompt captured by ``Agent._arun_traced``.
        "agent.input",
        "agent.output",
        "agent.system_prompt",
        # The layout of a multimodal input (1.115.0, ``trace._input_parts``):
        # its text parts verbatim, and the paths and URLs its media came from.
        "agent.input.parts",
        "fastaiagent.agent.input",
        "fastaiagent.agent.output",
        # Tool invocation payloads.
        "tool.input",
        "tool.args",
        "tool.output",
        "tool.result",
        # The failure text (``str(exc)`` / ``ToolResult.error``), set by the agent
        # loop and the runner. It routinely quotes the arguments or the upstream
        # response, and it egressed with payloads off until 1.90.0. The sibling
        # ``tool.status`` is structural and stays clear.
        "tool.error",
        # The status text of a failed step. Like an exception message, it can quote
        # the arguments or an upstream response.
        STATUS_TEXT_ATTR,
        # Chain payloads — ``Chain.aexecute`` writes JSON-serialized state.
        "chain.input",
        "chain.output",
        # The free-text reason a resolver gave when resuming a paused run
        # (``Resume.metadata["reason"]``), stamped on the resumed run's root span
        # since 1.89.0. A human's note about the request — payload, not structure.
        # The ``.approved`` / ``.resolver`` / ``.kind`` siblings stay clear.
        "agent.resume.reason",
        "chain.resume.reason",
        # Swarm / Supervisor payloads — the prompt that entered the topology and
        # the model's final answer out of it. Structural siblings
        # (``swarm.name``, ``swarm.agent_count``, ``swarm.handoff_count``,
        # ``supervisor.streamed``, …) are deliberately NOT listed: they carry no
        # user content and a console needs them.
        #
        # These were ungated before 1.67.0 and only ``arun`` stamped them, so
        # the leak was narrow. Adding root spans to ``Swarm.stream``,
        # ``Supervisor.stream`` and ``Swarm.aresume`` in the same release widened
        # it to every streamed and resumed run — a payload-bearing attribute
        # added without the matching registry line is exactly the §2.5 case.
        "swarm.input",
        "swarm.output",
        "supervisor.input",
        "supervisor.output",
        # A guardrail's structured findings. The SDK runtime only ever puts
        # rule-derived values here (see ``guardrail.executor.EXPORTABLE_DETAIL_KEYS``),
        # but a borrowing runtime sets it itself, and a future key could be
        # derived from the payload — so it is gated like one.
        "fastaiagent.guardrail.detail",
        # Retrieval / KB payloads — the query and returned document content can
        # both carry user data and proprietary corpus text. Set by
        # ``fastaiagent.kb._tracing`` and the LangChain retriever integration.
        "retrieval.query",
        "retrieval.doc_ids",
        "retrieval.documents",
        # Research template free-form payloads.
        "fastaiagent.research.brief",
        "fastaiagent.research.findings",
        # Memory observability payloads — recalled snippets / extracted-fact
        # detail can contain PII (FactExtractionBlock extracts facts about the
        # user). ``memory.scope_id`` is the user id on user-tier store spans,
        # often an email address. Numeric ``memory.scores`` is structural and
        # stays clear.
        "memory.query",
        "memory.snippets",
        "memory.detail",
        "memory.scope_id",
        # Framework-integration payloads (crewai / pydantic-ai). Structural
        # fields (names, roles, models, process, counts) are intentionally
        # excluded; only free-text content is listed. The integrations that wrote
        # them were removed in 1.96.0; the keys stay because spans already in a
        # local.db, or in the unsent buffer, still carry them.
        "crewai.agent.backstory",
        "crewai.agent.goal",
        "crewai.agent.output",
        "crewai.crew.inputs",
        "crewai.crew.output",
        "crewai.task.description",
        "crewai.task.output",
        "pydanticai.agent.system_prompt",
        "pydanticai.agent.input",
        "pydanticai.agent.output",
    }
)

#: Payload keys that arrive as an indexed **family** rather than a single name.
#:
#: OpenLLMetry / Traceloop spread one message list across
#: ``gen_ai.prompt.0.content``, ``gen_ai.prompt.1.content``, … and OpenInference
#: does the same with ``llm.input_messages.0.message.content``. There is no
#: bounded set of names to enumerate, so the gate matches on prefix. Everything
#: here is content; the structural siblings (``.role``, ``.name``) are cheap to
#: drop alongside it and not worth a second, finer rule.
SENSITIVE_ATTR_PREFIXES: tuple[str, ...] = (
    "gen_ai.prompt.",
    "gen_ai.completion.",
    "llm.prompts.",
    "llm.completions.",
    "llm.input_messages.",
    "llm.output_messages.",
)


def is_sensitive_attr(key: str) -> bool:
    """Whether ``key`` holds payload content and must not egress with the gate off."""
    return key in SENSITIVE_ATTR_KEYS or key.startswith(SENSITIVE_ATTR_PREFIXES)


# Span *event* attribute keys whose values may contain sensitive payload content.
#
# Separate registry because events are a separate channel: ``SENSITIVE_ATTR_KEYS``
# governs ``span.attributes``, and until 1.62.0 nothing governed ``span.events`` at
# all — so a payload-derived string could leave the machine through an event even
# with ``FASTAIAGENT_TRACE_PAYLOADS=0``.
#
# The concrete case: OTel's ``record_exception`` fires automatically for any
# exception raised inside a span, and ``str(GuardrailBlockedError)`` **is** the
# guardrail's ``result.message``. For an ``llm_judge`` rule that message is the
# judge's entire raw response; for ``groundedness`` it quotes the unsupported
# claims out of the model's answer. Both are model output over customer content.
#
# ``exception.stacktrace`` is listed for the same reason and is not redundant: a
# formatted traceback ends with ``<Type>: <message>``, so it carries the message
# even when the message key is dropped.
#
# ``exception.type`` is deliberately absent — a class name is structural, and
# keeping it means an operator with payloads off can still see *that* a
# ``GuardrailBlockedError`` occurred, and where.
SENSITIVE_EVENT_ATTR_KEYS: frozenset[str] = frozenset(
    {
        "exception.message",
        "exception.stacktrace",
        # The CrewAI integration's ``tool.error`` / ``llm.error`` events, written
        # when a failure arrives as text rather than an exception object. The
        # text is the upstream error, which quotes arguments and responses; it
        # egressed with payloads off until 1.90.0. The event *name* still flows.
        "message",
    }
)


@dataclass(frozen=True)
class RedactionPolicy:
    """Configuration for trace redaction.

    Attributes:
        patterns: Iterable of regex strings. Compiled once on policy
            construction. Matches are replaced with ``replacement``.
        replacement: String to substitute for each match. Defaults to
            ``"[REDACTED]"``.
        apply_to_keys: Iterable of attribute keys to scan. Defaults to
            :data:`SENSITIVE_ATTR_KEYS`. Override to redact additional
            custom attributes, or to narrow the scope. A set that holds all of
            the default keys also covers the indexed families
            (:data:`SENSITIVE_ATTR_PREFIXES`) and error text
            (:data:`SENSITIVE_EVENT_ATTR_KEYS`); a narrower set covers only
            the keys in it (1.115.0).
        mode: One of ``"off"``, ``"capture"``, ``"read"``, ``"both"``.
            Defaults to ``"capture"`` since "off" already implies
            constructing no policy — passing ``mode="off"`` is mostly
            useful for temporarily disabling an installed policy.
    """

    patterns: tuple[str, ...] = ()
    replacement: str = "[REDACTED]"
    apply_to_keys: frozenset[str] = SENSITIVE_ATTR_KEYS
    mode: RedactionMode = "capture"

    _compiled: tuple[re.Pattern[str], ...] = field(
        default=(), init=False, repr=False, compare=False
    )
    _narrowed: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Pre-compile regexes once — ``frozen=True`` blocks normal
        # assignment, so use object.__setattr__ to populate the cache.
        compiled = tuple(re.compile(p) for p in self.patterns)
        object.__setattr__(self, "_compiled", compiled)
        object.__setattr__(self, "_narrowed", not SENSITIVE_ATTR_KEYS <= set(self.apply_to_keys))

    def _covers(self, key: str) -> bool:
        """Whether the span attribute ``key`` is scanned."""
        return key in self.apply_to_keys or (
            not self._narrowed and key.startswith(SENSITIVE_ATTR_PREFIXES)
        )

    def redact_string(self, value: str) -> str:
        """Apply every compiled pattern to ``value`` and return the result."""
        out = value
        for pat in self._compiled:
            out = pat.sub(self.replacement, out)
        return out


# Module-level singleton — ``None`` means "no redaction". Guarded by a lock
# only because read-mode redaction can race with set/get in multi-threaded
# UI servers (the hot path is read-only, so contention is rare).
_policy: RedactionPolicy | None = None
_policy_lock = Lock()


def set_redaction_policy(policy: RedactionPolicy | None) -> None:
    """Install (or remove) the global redaction policy.

    Pass ``None`` to disable redaction entirely. The change takes effect
    immediately for subsequent spans; spans already written to SQLite
    are not modified.
    """
    global _policy
    with _policy_lock:
        _policy = policy


def get_redaction_policy() -> RedactionPolicy | None:
    """Return the installed policy or ``None`` if redaction is disabled."""
    with _policy_lock:
        return _policy


def _walk_and_redact(value: Any, policy: RedactionPolicy) -> Any:
    """Apply ``policy`` to every string nested inside ``value``.

    Walks dicts and lists recursively so JSON-serialized payloads (e.g.
    ``gen_ai.request.messages`` is a JSON string of a list-of-dicts that
    may itself be re-parsed into a dict) get their contents redacted.

    Strings: regex substitution.
    Dicts / lists / tuples: recurse. OTel keeps a list value as a tuple.
    Everything else: pass through unchanged.
    """
    if isinstance(value, str):
        return policy.redact_string(value)
    if isinstance(value, dict):
        return {k: _walk_and_redact(v, policy) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        masked = [_walk_and_redact(v, policy) for v in value]
        return masked if isinstance(value, list) else tuple(masked)
    return value


def redact_attributes(
    attrs: dict[str, Any],
    policy: RedactionPolicy | None = None,
) -> dict[str, Any]:
    """Return a copy of ``attrs`` with sensitive values redacted.

    Non-sensitive keys are left as-is by reference (shallow copy at
    the top level). Sensitive keys' values are deep-walked and
    redacted via :func:`_walk_and_redact`.

    If ``policy`` is ``None``, falls back to the installed module-level
    policy. If that's also ``None``, returns ``attrs`` unchanged
    (zero-overhead path).
    """
    effective = policy or get_redaction_policy()
    if effective is None or effective.mode == "off" or not effective._compiled:
        return attrs

    out: dict[str, Any] = {}
    for key, value in attrs.items():
        if effective._covers(key):
            out[key] = _walk_and_redact(value, effective)
        else:
            out[key] = value
    return out


def redact_events(
    events: list[Any],
    policy: RedactionPolicy,
    keys: frozenset[str] = SENSITIVE_EVENT_ATTR_KEYS,
) -> list[Any]:
    """Return ``events`` with the error text under ``keys`` masked.

    Takes the **dict** event shape written by ``fastaiagent.trace.storage``.
    ``events`` is never mutated, and an entry without attributes is passed
    through untouched.
    """
    if not policy._compiled:
        return events
    out: list[Any] = []
    for event in events:
        attrs = event.get("attributes") if isinstance(event, dict) else None
        if isinstance(attrs, dict):
            masked = {k: _walk_and_redact(v, policy) if k in keys else v for k, v in attrs.items()}
            event = {**event, "attributes": masked}
        out.append(event)
    return out


def _redact_events_for(modes: tuple[str, ...], events: list[Any]) -> list[Any]:
    """:func:`redact_events` when the installed policy's mode is one of ``modes``.

    A policy with a narrowed ``apply_to_keys`` masks error text here only if it
    names the key. Egress masks it regardless (:func:`apply_event_export_policy`).
    """
    policy = get_redaction_policy()
    if policy is None or policy.mode not in modes:
        return events
    keys = SENSITIVE_EVENT_ATTR_KEYS
    return redact_events(
        events, policy, keys & set(policy.apply_to_keys) if policy._narrowed else keys
    )


def _capture_redact_events(events: list[Any]) -> list[Any]:
    """The event side of :func:`_capture_redact` (1.115.0)."""
    return _redact_events_for(("capture", "both"), events)


def _read_redact_events(events: list[Any]) -> list[Any]:
    """The event side of :func:`_read_redact` (1.115.0)."""
    return _redact_events_for(("read", "both"), events)


def _read_redact_fields(rows: Iterable[dict[str, Any]], keys: tuple[str, ...]) -> None:
    """Read-mode masking, in place, of the text under ``keys`` in rows that are not spans.

    By pattern alone: ``apply_to_keys`` names span attributes, and these are
    fields of a guardrail event or an eval case (1.115.0).
    """
    policy = get_redaction_policy()
    if policy is None or policy.mode not in ("read", "both"):
        return
    for row in rows:
        for key in keys:
            if row.get(key) is not None:
                row[key] = _walk_and_redact(row[key], policy)


def _capture_redact(attrs: dict[str, Any]) -> dict[str, Any]:
    """Capture-mode hook used by ``LocalStorageProcessor.on_end``.

    No-op when the installed policy's ``mode`` is not ``"capture"`` or
    ``"both"`` (or when there's no policy at all). Otherwise returns a
    redacted copy.
    """
    policy = get_redaction_policy()
    if policy is None or policy.mode not in ("capture", "both"):
        return attrs
    return redact_attributes(attrs, policy)


def _read_redact(attrs: dict[str, Any]) -> dict[str, Any]:
    """Read-mode hook used by the UI trace endpoints.

    No-op when the installed policy's ``mode`` is not ``"read"`` or
    ``"both"`` (or when there's no policy at all). Otherwise returns a
    redacted copy.
    """
    policy = get_redaction_policy()
    if policy is None or policy.mode not in ("read", "both"):
        return attrs
    return redact_attributes(attrs, policy)


def apply_export_policy(attrs: dict[str, Any]) -> dict[str, Any]:
    """Transform span attributes for EGRESS (control plane + OTel exporters).

    The single "on the way out" filter for the egress-gated privacy model
    (security_audit_2 N3 + N4). Local capture is always full fidelity; this is
    where content is held back from leaving the machine:

    1. **Payload gate** — when ``export_payloads_enabled()`` is False
       (``FASTAIAGENT_TRACE_PAYLOADS=0``), the payload-bearing keys
       (:data:`SENSITIVE_ATTR_KEYS`) are dropped entirely.
    2. **Redaction** — a capture/both-mode :class:`RedactionPolicy`, if
       installed, masks whatever payloads remain. This is what makes redaction
       reach third-party exporters (N4), not just ``local.db``.

    Returns a new dict; ``attrs`` is never mutated. Zero-copy fast path when
    payloads are exported and no policy is installed.
    """
    from fastaiagent.trace.span import export_payloads_enabled

    payloads_ok = export_payloads_enabled()
    policy = get_redaction_policy()
    redacting = policy is not None and policy.mode in ("capture", "both")
    if payloads_ok and not redacting:
        return attrs

    out = dict(attrs)
    if not payloads_ok:
        for key in [k for k in out if is_sensitive_attr(k)]:
            out.pop(key, None)
    if redacting:
        out = redact_attributes(out, policy)
        # Error text is masked here whatever ``apply_to_keys`` holds, like an exception's.
        if policy and STATUS_TEXT_ATTR in out and not policy._covers(STATUS_TEXT_ATTR):
            out[STATUS_TEXT_ATTR] = _walk_and_redact(out[STATUS_TEXT_ATTR], policy)
    return out


def apply_event_export_policy(events: list[Any]) -> list[Any]:
    """Transform span *events* for EGRESS — the sibling of :func:`apply_export_policy`.

    Span attributes were gated from the start; events were not, so a payload-derived
    string could leave the machine through an exception event while
    ``FASTAIAGENT_TRACE_PAYLOADS=0`` was set. The gap was reachable without anyone
    writing an event by hand: OTel records exceptions on the enclosing span
    automatically, and a blocked guardrail raises inside the ``agent.*`` span with
    its own ``result.message`` as the exception text.

    Same two steps as the attribute filter, applied to each event's attributes:
    the payload gate drops :data:`SENSITIVE_EVENT_ATTR_KEYS`, then an installed
    capture/both-mode policy masks what remains.

    Takes and returns the **dict** event shape written by
    ``fastaiagent.trace.storage`` (``{"name", "timestamp", "attributes"}``); the
    OTel exporter path rebuilds real ``Event`` objects and only borrows
    :data:`SENSITIVE_EVENT_ATTR_KEYS`. Returns a new list; ``events`` is never
    mutated, and non-dict entries are passed through untouched.
    """
    from fastaiagent._internal.scrub import scrub_event_dicts
    from fastaiagent.trace.span import export_payloads_enabled

    # Credentials never egress, whatever the payload setting (1.89.0, P9). Rows
    # stored by 1.89.0+ are already clean; this covers older unsent rows.
    events = scrub_event_dicts(events)
    if export_payloads_enabled():
        policy = get_redaction_policy()
        if policy is None or policy.mode not in ("capture", "both"):
            return events
        # Every registered event key, whatever ``policy.apply_to_keys`` holds: that
        # is a list of *span attributes*.
        return redact_events(events, policy)

    out: list[Any] = []
    for event in events:
        if not isinstance(event, dict):
            out.append(event)
            continue
        attrs = event.get("attributes")
        if not isinstance(attrs, dict):
            out.append(event)
            continue
        new_attrs = dict(attrs)
        for key in SENSITIVE_EVENT_ATTR_KEYS:
            new_attrs.pop(key, None)
        out.append({**event, "attributes": new_attrs})
    return out
