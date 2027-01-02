"""Swarm — peer-to-peer multi-agent topology.

In a ``Swarm``, each agent can hand off control to any allowed peer (or all
peers by default). Unlike :class:`fastaiagent.agent.Supervisor`, there is no
central LLM making routing decisions — the currently active agent itself
calls a ``handoff_to_<peer>`` tool to pass control. Useful for
research→write→critique loops, triage-then-specialist patterns, and any
workflow where the "who should handle this next" decision belongs to the
specialist rather than a coordinator.

Handoffs are registered via an allowlist (``handoffs`` dict) so agents can
only hand off to pre-declared peers. A cycle guard (``max_handoffs``) caps
the total number of handoffs per run.

Public API::

    from fastaiagent import Agent, Swarm

    researcher = Agent(name="researcher", llm=llm, tools=[search_tool], ...)
    writer     = Agent(name="writer",     llm=llm, ...)
    critic     = Agent(name="critic",     llm=llm, ...)

    swarm = Swarm(
        name="content_team",
        agents=[researcher, writer, critic],
        entrypoint="researcher",
        handoffs={
            "researcher": ["writer"],
            "writer":     ["critic", "researcher"],
            "critic":     ["writer"],
        },
        max_handoffs=8,
    )

    result = swarm.run("Write a 500-word brief on large language models.")

``Swarm`` implements the same ``run`` / ``arun`` / ``astream`` / ``stream``
surface as :class:`fastaiagent.agent.Agent`, so it drops into a
:class:`fastaiagent.chain.Chain` node or wraps inside another ``Swarm``.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from fastaiagent._internal.async_utils import run_sync
from fastaiagent._internal.errors import AgentError, AgentTimeoutError, StopAgent
from fastaiagent._internal.pricing import run_cost, start_run_cost, stop_run_cost
from fastaiagent.agent import run_control
from fastaiagent.agent._stream_scope import open_root_span, scoped
from fastaiagent.agent.agent import Agent, AgentResult, _stream_outcome
from fastaiagent.agent.context import RunContext
from fastaiagent.agent.executor import HANDOFF_STOP_REASON
from fastaiagent.agent.middleware import (
    AgentMiddleware,
    MiddlewareContext,
    ToolCallNext,
    _container_states,
    close_container_state,
    open_container_state,
)
from fastaiagent.chain.checkpoint import Checkpoint, latest_resumable, write_run_end
from fastaiagent.chain.idempotent import bind_cache, unbind_cache
from fastaiagent.chain.interrupt import (
    AlreadyResumed,
    Resume,
    _agent_path,
    _execution_id,
)
from fastaiagent.checkpointers import Checkpointer, SQLiteCheckpointer
from fastaiagent.guardrail.guardrail import (
    GuardrailFiring,
    collected_firings,
    start_firing_collection,
    stop_firing_collection,
)
from fastaiagent.llm.message import AssistantMessage, Message, MessageRole, UserMessage
from fastaiagent.llm.stream import (
    HandoffEvent,
    StreamDone,
    StreamEvent,
    TextDelta,
    ToolCallEnd,
    Usage,
)
from fastaiagent.tool.base import Tool, ToolResult
from fastaiagent.tool.function import FunctionTool

__all__ = ["Swarm", "SwarmError", "SwarmState"]

_HANDOFF_SENTINEL = "__HANDOFF__"


def _input_text(value: Any) -> str:
    """An agent input as memory text (multimodal parts summarised)."""
    from fastaiagent.agent.agent import _input_summary_text
    from fastaiagent.multimodal.types import normalize_input

    return value if isinstance(value, str) else _input_summary_text(normalize_input(value))


def _as_parts(value: Any) -> Any:
    """``value`` with bytes and paths as ``File``, as ``Agent.run`` takes them (1.117.0).

    The swarm saves its input and hands it to the next agent, and neither worked with a
    raw path. The rest stays as given.
    """
    from fastaiagent.multimodal.types import normalize_input

    if isinstance(value, str):
        return value
    parts = normalize_input(value)
    return parts if isinstance(value, list) else parts[0]


async def _bound_to(
    stream: AsyncGenerator[StreamEvent, None],
    shared: dict[int, dict[str, Any]],
    *,
    run: tuple[str, str, Any] | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    """Run ``stream`` with the swarm's middleware state bound around each step.
    A generator runs in its consumer's context, so a value set across a yield
    would leak into whatever the consumer does between events.

    ``run`` (1.93.0): ``(execution_id, agent_path, control)`` of the swarm run,
    bound the same way, so the hop runs nested in it — under its path and its
    stop control, writing no run-end marker of its own."""
    while True:
        states = {**(_container_states.get() or {}), **shared}
        tokens: list[tuple[Any, Any]] = [(_container_states, _container_states.set(states))]
        if run is not None:
            exec_id, path, control = run
            tokens.append((_execution_id, _execution_id.set(exec_id)))
            tokens.append((_agent_path, _agent_path.set(path)))
            tokens.append((run_control._active, run_control.bind(control)))
        try:
            event = await stream.__anext__()
        except StopAsyncIteration:
            return
        finally:
            for var, token in reversed(tokens):
                var.reset(token)
        yield event


class _Hop:
    """One hop of a swarm run: the request the swarm is serving, whether this
    hop ended by handing off, and what its tools returned (1.99.0)."""

    __slots__ = ("findings", "handed_off", "original_input")

    def __init__(self, original_input: Any) -> None:
        self.original_input = original_input
        self.handed_off = False
        self.findings: list[dict[str, str]] = []


#: The most of one tool result a handoff briefing repeats. A briefing lists every
#: finding so far, so one large result (a fetched page) must not crowd out the rest.
_FINDING_CHARS = 4000


def _finding(tool: str, output: Any) -> dict[str, str]:
    text = output if isinstance(output, str) else repr(output)
    if len(text) > _FINDING_CHARS:
        text = f"{text[:_FINDING_CHARS]} [… {len(text) - _FINDING_CHARS} more characters]"
    return {"tool": tool, "result": text}


class _HopMemory:
    """An agent's memory as one swarm hop sees it.

    Reads pass straight through. Writes record the swarm's turn, not the hop's
    mechanics: a hop that hands off writes nothing (its reply is the
    ``__HANDOFF__`` sentinel, or a re-ask of it), and the hop that answers
    records the user's original request rather than the "X handed off to
    you…" text it was given as input. With one memory shared by every agent, a
    swarm run leaves exactly one user message and one answer.
    """

    def __init__(self, base: Any, hop: _Hop) -> None:
        self._base = base
        self._hop = hop

    def get_context(self, query: str = "", max_messages: int | None = None) -> list[Message]:
        return list(self._base.get_context(query=query, max_messages=max_messages))

    @property
    def drops_writes(self) -> bool:
        """True once this hop has handed off: ``add`` stores nothing, so the
        tracing layer records no write."""
        return self._hop.handed_off

    def add(self, message: Message) -> None:
        if self._hop.handed_off:
            return
        if message.role == MessageRole.user and self._hop.original_input is not None:
            message = UserMessage(_input_text(self._hop.original_input))
        self._base.add(message)

    def __bool__(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        # get_context, blocks, messages, save, … — everything else is the base's.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._base, name)


class _ExitAfterHandoff(AgentMiddleware):
    """Internal middleware that stops an agent's tool loop as soon as a
    ``handoff_to_<peer>`` tool executes. Without this, the agent's LLM
    tends to re-call the handoff tool on the next iteration (since the
    sentinel string looks like legitimate tool output), which burns the
    MaxIterations budget. It also marks its hop as handed off, so the hop's
    memory writes are dropped (see :class:`_HopMemory`), and keeps what the
    hop's other tools returned, for the next agent's briefing (1.99.0).
    """

    name = "_exit_after_handoff"

    def __init__(self, hop: _Hop | None = None) -> None:
        self._hop = hop

    async def wrap_tool(
        self,
        ctx: MiddlewareContext,
        tool: Tool,
        args: dict[str, Any],
        call_next: ToolCallNext,
    ) -> ToolResult:
        result = await call_next(tool, args)
        if not tool.name.startswith("handoff_to_"):
            if self._hop is not None and result.error is None:
                self._hop.findings.append(_finding(tool.name, result.output))
            return result
        if self._hop is not None:
            self._hop.handed_off = True
        # StopAgent short-circuits the remaining tool calls in this
        # iteration and the rest of the inner tool loop. Gap 3's
        # executor preserves ``all_tool_calls`` so the swarm outer
        # loop can still see the handoff record.
        raise StopAgent(_HANDOFF_SENTINEL, reason=HANDOFF_STOP_REASON)


class SwarmError(AgentError):
    """Raised when a swarm run violates its structural constraints
    (missing agents, unknown entrypoint, cycle-guard exhausted, etc.).
    """


@dataclass
class SwarmState:
    """Shared state across agents in a swarm run.

    Attributes:
        shared: Free-form blackboard any agent can read/write via a handoff's
            ``context=`` argument. Persists across handoffs within a single run.
        handoff_count: Number of handoffs so far (used by the cycle guard).
        path: Ordered list of agent names visited this run.
        last_reason: Reason string from the most recent handoff call.
        findings: What every hop's tools returned so far, oldest first, as
            ``{"agent", "tool", "result"}`` (1.99.0). Each briefing lists them, so
            an agent sees what earlier agents found and does not redo it.
    """

    shared: dict[str, Any] = field(default_factory=dict)
    handoff_count: int = 0
    path: list[str] = field(default_factory=list)
    last_reason: str = ""
    findings: list[dict[str, str]] = field(default_factory=list)


#: The root span ``Swarm.stream()`` opened around its ``astream()``, with the
#: swarm that opened it — so ``astream`` stamps that span instead of nesting a
#: second ``swarm.<name>`` under it. Only ``stream()`` sets it.
_streaming_root: ContextVar[tuple[Any, Any] | None] = ContextVar(
    "_fastaiagent_swarm_streaming_root", default=None
)


def _handoffs_in(tool_calls: list[dict[str, Any]] | None) -> int:
    """How many of a run's tool calls were handoffs. ``swarm.handoff_count`` was
    ``len(tool_calls)`` until 1.99.0 — every hop's KB searches included."""
    return sum(
        1 for c in tool_calls or [] if str(c.get("tool_name") or "").startswith("handoff_to_")
    )


def _encode_handoff(target: str, reason: str) -> str:
    """Serialize a handoff signal as the tool's string return value."""
    return f"{_HANDOFF_SENTINEL}:{target}:{reason}"


def _decode_handoff(tool_output: Any) -> tuple[str, str] | None:
    """Inverse of :func:`_encode_handoff`. Returns (target, reason) or None."""
    if not isinstance(tool_output, str):
        return None
    if not tool_output.startswith(_HANDOFF_SENTINEL + ":"):
        return None
    # Format: __HANDOFF__:<target>:<reason>
    parts = tool_output.split(":", 2)
    if len(parts) < 3:
        return None
    return parts[1], parts[2]


def _build_handoff_input(
    *,
    source: str,
    reason: str,
    original_input: Any,
    state: SwarmState,
) -> Any:
    """Build the input the handoff target receives.

    Wraps the handoff context (who handed off, why, what's in shared state)
    around the *original* user request — so multimodal payloads (Image,
    PDF, File) flow through to the target intact rather than being collapsed to
    a string. Pure text inputs keep the legacy single-string template.

    Since 1.99.0 it also lists what the team's tools found so far
    (``state.findings``). Before, an agent's findings reached the next one
    only if its model copied them into ``reason`` or ``context``; live, tech
    solved its part, billing never saw it, handed back, and tech searched again.
    """
    from fastaiagent.multimodal.types import ContentPart

    found = _findings_text(state.findings)
    handoff_text = (
        f"{source} handed off to you with reason: {reason!r}. "
        f"Current shared state: {state.shared!r}.{found} "
        f"The original request follows — please continue."
    )
    if isinstance(original_input, str):
        return (
            f"{source} handed off to you with reason: {reason!r}. "
            f"Earlier request: {original_input!r}. Current shared state: "
            f"{state.shared!r}.{found} Please continue."
        )
    if isinstance(original_input, ContentPart):  # any one document, whatever its type
        return [handoff_text, original_input]
    if isinstance(original_input, list):
        return [handoff_text, *original_input]
    return f"{source} handed off to you with reason: {reason!r}.{found} Please continue."


def _findings_text(findings: list[dict[str, str]]) -> str:
    """The briefing's "found so far" part; empty when no tool has run yet."""
    if not findings:
        return ""
    lines = "\n".join(f"- {f['agent']} ran {f['tool']}: {f['result']}" for f in findings)
    return (
        "\nWhat the team has found so far (tool results, oldest first) — use these "
        f"rather than running the same tools again:\n{lines}\n"
    )


def _swarm_snapshot(
    *,
    iteration: int,
    current: str,
    current_input: Any,
    original_input: Any,
    state: SwarmState,
    accumulated_tool_calls: list[dict[str, Any]],
    total_tokens: int,
) -> dict[str, Any]:
    """Serialize the swarm loop's hot state into a JSON-safe dict.

    Reuses the Chain-side multimodal walker so ``Image``/``PDF``/``File`` instances
    placed in ``state.shared`` (or in ``current_input`` / ``original_input``
    when the swarm was started with multimodal content) survive the JSON
    round-trip to SQLite and rehydrate on resume.
    """
    from fastaiagent.chain.state import _serialize_for_checkpoint

    return {
        "iteration": iteration,
        "active_agent": current,
        "current_input": _serialize_for_checkpoint(current_input),
        "original_input": _serialize_for_checkpoint(original_input),
        "shared_context": _serialize_for_checkpoint(dict(state.shared)),
        "handoff_count": state.handoff_count,
        "path": list(state.path),
        "last_reason": state.last_reason,
        "findings": list(state.findings),
        "accumulated_tool_calls": list(accumulated_tool_calls),
        "total_tokens": total_tokens,
    }


def _restore_state(snapshot: dict[str, Any]) -> SwarmState:
    """Inverse of :func:`_swarm_snapshot` — rebuild a :class:`SwarmState`."""
    from fastaiagent.chain.state import _hydrate_from_checkpoint

    state = SwarmState()
    state.shared = _hydrate_from_checkpoint(dict(snapshot.get("shared_context", {})))
    state.handoff_count = int(snapshot.get("handoff_count", 0))
    state.path = list(snapshot.get("path", []))
    state.last_reason = str(snapshot.get("last_reason", ""))
    state.findings = [dict(f) for f in snapshot.get("findings", [])]
    return state


def _parse_active_agent(swarm_name: str, agent_path: str | None) -> str | None:
    """Extract the ``<agent>`` segment from a ``swarm:<s>/agent:<a>/...`` path."""
    if not agent_path:
        return None
    prefix = f"swarm:{swarm_name}/agent:"
    if not agent_path.startswith(prefix):
        return None
    rest = agent_path[len(prefix) :]
    return rest.split("/", 1)[0] if rest else None


class Swarm:
    """A set of peer agents that hand off to each other via tool calls.

    Args:
        name: Swarm identifier (shown in traces and ``AgentResult``).
        agents: All agents in the swarm. Each must have a unique ``name``.
        entrypoint: Name of the agent that receives the initial input.
        handoffs: Allowlist mapping ``agent_name -> [allowed_targets]``.
            If ``None``, every agent may hand off to every other agent
            (full mesh).
        max_handoffs: Cycle guard. Raises :class:`SwarmError` if exceeded.
        config: Not used directly — agents' own ``config`` is honored.
    """

    def __init__(
        self,
        name: str,
        agents: Sequence[Agent],
        entrypoint: str,
        handoffs: dict[str, list[str]] | None = None,
        max_handoffs: int = 8,
        checkpointer: Checkpointer | None = None,
        middleware: Sequence[AgentMiddleware] | None = None,
        *,
        timeout_seconds: float | None = None,
    ):
        if not agents:
            raise SwarmError("Swarm requires at least one agent")
        if max_handoffs < 0:
            raise SwarmError("max_handoffs must be >= 0")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise SwarmError("timeout_seconds must be > 0")
        #: The whole swarm run's wall clock, every hop included (1.93.0). Not in
        #: ``to_dict()``: a runtime setting, like the checkpointer.
        self.timeout_seconds = timeout_seconds

        self.name = name
        self.agents: dict[str, Agent] = {}
        for agent in agents:
            if agent.name in self.agents:
                raise SwarmError(f"Duplicate agent name {agent.name!r} in swarm {name!r}")
            self.agents[agent.name] = agent

        if entrypoint not in self.agents:
            raise SwarmError(f"entrypoint {entrypoint!r} not in agents: {list(self.agents)}")
        self.entrypoint = entrypoint

        if handoffs is None:
            handoffs = {src: [dst for dst in self.agents if dst != src] for src in self.agents}
        for src, targets in handoffs.items():
            if src not in self.agents:
                raise SwarmError(f"handoffs key {src!r} not in agents: {list(self.agents)}")
            for dst in targets:
                if dst not in self.agents:
                    raise SwarmError(f"handoffs[{src!r}] references unknown agent {dst!r}")
        self.handoffs = handoffs
        self.max_handoffs = max_handoffs
        self._checkpointer: Checkpointer | None = checkpointer
        # The swarm's own middleware (1.91.0, 1C): every hop, outside each
        # agent's own; one ``ctx.state`` for the whole swarm run.
        self.middleware: list[AgentMiddleware] = list(middleware or [])
        for agent in self.agents.values():
            agent._with_outer_middleware(self.middleware)  # a tool-name clash raises now

    def cancel(self, execution_id: str) -> bool:
        """Stop the swarm run ``execution_id`` if it is in progress in this process
        (1.93.0). ``arun`` stops at once, inside a hop, and returns
        ``status="cancelled"``; ``astream`` ends with
        ``StreamDone(finish_reason="cancelled")``. The run-end checkpoint ends
        ``failed`` with ``run_reason="cancelled"``. ``False`` when no such run is
        in progress. The registry is shared with ``Agent.cancel`` and
        ``Chain.cancel``."""
        return run_control.cancel(execution_id)

    def _run_end_failed(self, exec_id: str, exc: BaseException, reason: str | None) -> None:
        if self._checkpointer is not None:
            write_run_end(
                self._checkpointer,
                execution_id=exec_id,
                chain_name=self.name,
                status="failed",
                error=exc,
                agent_path=f"swarm:{self.name}",
                reason=reason,
            )

    def _cancelled_result(self, exec_id: str, started: float) -> AgentResult:
        return AgentResult(
            output="",
            latency_ms=int((time.monotonic() - started) * 1000),
            execution_id=exec_id,
            status=run_control.CANCELLED,
            stop_reason=run_control.CANCELLED,
        )

    async def _controlled(self, exec_id: str, work: Callable[[], Any]) -> AgentResult:
        """``work()`` as a run ``cancel`` and ``timeout_seconds`` stop, with its
        run-end marker (1.93.0). Before, a swarm run was not cancellable at all
        and a hop's timeout left ``run_reason`` empty."""
        started = time.monotonic()
        try:
            result: AgentResult = await run_control.controlled(
                exec_id, self.name, work, timeout_seconds=self.timeout_seconds
            )
        except run_control._RunCancelled as stopped:
            self._run_end_failed(exec_id, stopped, run_control.CANCELLED)
            return self._cancelled_result(exec_id, started)
        except AlreadyResumed:
            raise  # another resumer won: the run is theirs, not failed
        except BaseException as exc:
            # ``_run_loop`` has no ``try`` of its own — SwarmError and anything a
            # child agent raises escaped uncheckpointed until it got this one.
            reason = run_control.TIMEOUT if isinstance(exc, AgentTimeoutError) else None
            self._run_end_failed(exec_id, exc, reason)
            raise
        self._mark_run_end(exec_id, result)
        return result

    @contextmanager
    def _root_span(
        self, input: Any, execution_id: str | None, *, current: bool = True
    ) -> Iterator[Any]:
        """The ``swarm.<name>`` root span, so every hop's agent span is a
        descendant and the run is one trace. ``arun``, ``astream`` and ``stream``
        share it; ``astream`` opened none before 1.99.0, so a streamed run was one
        unrelated trace per hop. Inside ``stream()`` it is the span ``stream``
        already opened, not a second one. ``current=False`` for ``astream``: see
        ``_stream_scope``."""
        opened = _streaming_root.get()
        if opened is not None and opened[0] is self:
            yield opened[1]
            return
        from fastaiagent.agent.agent import _input_summary_text
        from fastaiagent.multimodal.types import normalize_input

        with open_root_span(f"swarm.{self.name}", current=current) as span:
            span.set_attribute("swarm.name", self.name)
            span.set_attribute("swarm.entrypoint", self.entrypoint)
            span.set_attribute("swarm.agent_count", len(getattr(self, "agents", []) or []))
            # The members' names (1.99.0): the plane matches a trace to an agent
            # by its root span, and a swarm's root names no agent.
            span.set_attribute("swarm.agents", list(self.agents))
            span.set_attribute("fastaiagent.runner.type", "swarm")
            span.set_attribute("fastaiagent.framework", "fastaiagent")
            self._stamp_middleware(span)
            # OTel only accepts primitive attribute values — coerce
            # multimodal lists to a readable text summary the same way
            # ``Agent._arun_traced`` does.
            span.set_attribute(
                "swarm.input",
                input if isinstance(input, str) else _input_summary_text(normalize_input(input)),
            )
            if execution_id:
                span.set_attribute("swarm.execution_id", execution_id)
            yield span

    def _middleware_keys(self) -> list[str]:
        """The keys the swarm's middleware are saved under in a hop's checkpoint
        (the hop pipeline is ``[_ExitAfterHandoff, *swarm, *agent]``)."""
        from fastaiagent.agent.middleware import _MiddlewarePipeline

        return _MiddlewarePipeline([_ExitAfterHandoff(_Hop(None)), *self.middleware])._keys[1:]

    def _stamp_middleware(self, span: Any) -> None:
        if self.middleware:
            span.set_attribute("fastaiagent.middleware", self._middleware_keys())

    def _resumed_middleware_state(self, store: Checkpointer, execution_id: str) -> dict[int, Any]:
        """The swarm middleware's state from the newest checkpoint that has it."""
        if not self.middleware:
            return {}
        keys = self._middleware_keys()
        # Newest by time: ``list`` orders by node_index, and hops restart it.
        rows = sorted(store.list(execution_id, limit=500), key=lambda c: c.created_at or "")
        for cp in reversed(rows):
            saved = (cp.state_snapshot or {}).get("middleware_state") or {}
            if any(k in saved for k in keys):
                return {
                    id(mw): dict(saved.get(key, {}))
                    for mw, key in zip(self.middleware, keys, strict=True)
                }
        return {}

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    def run(
        self,
        input: Any,
        *,
        context: RunContext[Any] | None = None,
        execution_id: str | None = None,
    ) -> AgentResult:
        """Synchronous execution. ``input`` may be a string or any of the
        multimodal shapes ``Agent.run`` accepts (``Image``, ``PDF``, or a
        list of content parts)."""
        return run_sync(self.arun(input, context=context, execution_id=execution_id))

    async def arun(
        self,
        input: Any,
        *,
        context: RunContext[Any] | None = None,
        execution_id: str | None = None,
        **kwargs: Any,
    ) -> AgentResult:
        """Run the swarm until an agent produces a final answer with no handoff.

        Returns the final agent's :class:`AgentResult`, enriched with path
        metadata under ``tool_calls`` so callers can inspect the handoff chain.

        ``execution_id`` (optional) names this run for resume; pair with a
        ``checkpointer`` on the Swarm to get crash- and interrupt-recovery
        via :meth:`resume`.
        """
        from fastaiagent.trace.span import trace_id_of

        # Chosen here so the root span can name the run its checkpoints and
        # any resume of it are filed under (``_arun_swarm`` would otherwise
        # pick it, after the span had nothing to say).
        execution_id = execution_id or str(uuid.uuid4())
        with self._root_span(input, execution_id) as span:
            state_token = open_container_state(self.middleware)
            try:
                result = await self._arun_swarm(
                    input, context=context, execution_id=execution_id, **kwargs
                )
            finally:
                close_container_state(state_token)

            span.set_attribute("swarm.output", result.output)
            span.set_attribute("swarm.handoff_count", _handoffs_in(result.tool_calls))
            # Stamped HERE, at the span, rather than at each of the three
            # ``AgentResult(...)`` sites inside ``_run_loop`` — one place per
            # topology, so a future return site cannot forget. Deliberately NOT
            # propagated up from the child agent's result: that id is the same
            # only by accident of nesting, and there is no child result at all
            # when a swarm returns early.
            result.trace_id = trace_id_of(span)
        return result

    async def _arun_swarm(
        self,
        input: Any,
        *,
        context: RunContext[Any] | None = None,
        execution_id: str | None = None,
        **kwargs: Any,
    ) -> AgentResult:
        exec_id = execution_id or str(uuid.uuid4())
        input = _as_parts(input)

        # Bind execution-scoped ContextVars so child agents inherit and
        # extend ``_agent_path`` with their own segment.
        exec_token = _execution_id.set(exec_id)
        ap_token = _agent_path.set(f"swarm:{self.name}")
        cache_tokens = bind_cache(exec_id, self._checkpointer)

        if self._checkpointer is not None:
            self._checkpointer.setup()

        try:
            state = SwarmState()
            state.path.append(self.entrypoint)
            return await self._controlled(
                exec_id,
                lambda: self._run_loop(
                    exec_id=exec_id,
                    current=self.entrypoint,
                    current_input=input,
                    original_input=input,
                    state=state,
                    accumulated_tool_calls=[],
                    total_tokens=0,
                    start_iter=0,
                    start=time.monotonic(),
                    context=context,
                    kwargs=kwargs,
                ),
            )
        finally:
            unbind_cache(cache_tokens)
            _agent_path.reset(ap_token)
            _execution_id.reset(exec_token)

    def _mark_run_end(self, exec_id: str, result: Any) -> None:
        """Terminal marker for a swarm run that finished (audit D5).

        Written at the ``_arun_swarm`` / ``aresume`` boundary rather than inside
        ``_run_loop``, which has several returns and no ``try`` of its own. A
        ``paused`` result is skipped: the run has not ended, and a row after the
        ``interrupted`` one would hide the pause from ``aresume``'s guard.
        """
        if self._checkpointer is None:
            return
        if getattr(result, "status", None) != "completed":
            return
        write_run_end(
            self._checkpointer,
            execution_id=exec_id,
            chain_name=self.name,
            status="completed",
            agent_path=f"swarm:{self.name}",
        )

    async def _run_loop(
        self,
        *,
        exec_id: str,
        current: str,
        current_input: Any,
        original_input: Any,
        state: SwarmState,
        accumulated_tool_calls: list[dict[str, Any]],
        total_tokens: int,
        start_iter: int,
        start: float,
        context: RunContext[Any] | None,
        kwargs: dict[str, Any],
        skip_first_checkpoint: bool = False,
        first_agent_result: AgentResult | None = None,
    ) -> AgentResult:
        """Core swarm loop, factored so :meth:`aresume` can re-enter it.

        ``first_agent_result`` lets ``aresume`` inject the result of the
        first (resumed) agent without re-running it. Subsequent iterations
        run normally.
        """
        iteration = start_iter
        injected = first_agent_result
        # Cost accumulates across hops alongside tokens. It starts "known" and
        # is narrowed by any hop that could not be priced, so a swarm mixing a
        # priced model with a local one reports ``cost_known=False`` rather than
        # a partial sum that looks like the total.
        total_cost = 0.0
        cost_known = True
        # Each child agent already reports its own firings on its own result —
        # a nested ``start_firing_collection`` shadows the caller's, so the
        # swarm cannot simply read ``collected_firings()`` here. Accumulating
        # the children's lists is how a warn/mask that fired on hop two reaches
        # the caller of ``swarm.run``, the same way ``tool_calls`` does.
        accumulated_firings: list[GuardrailFiring] = []

        while True:
            # Handoff-boundary checkpoint — captures everything needed to
            # resume right before the active agent runs. ``skip_first_checkpoint``
            # lets aresume re-enter without writing a duplicate.
            if self._checkpointer is not None and not (
                skip_first_checkpoint and iteration == start_iter
            ):
                self._checkpointer.put(
                    Checkpoint(
                        checkpoint_id=str(uuid.uuid4()),
                        chain_name=self.name,
                        execution_id=exec_id,
                        node_id=f"handoff:{iteration}",
                        node_index=iteration,
                        step_type="handoff",
                        status="completed",
                        state_snapshot=_swarm_snapshot(
                            iteration=iteration,
                            current=current,
                            current_input=current_input,
                            original_input=original_input,
                            state=state,
                            accumulated_tool_calls=accumulated_tool_calls,
                            total_tokens=total_tokens,
                        ),
                        agent_path=f"swarm:{self.name}",
                    )
                )

            if injected is not None:
                result = injected
                injected = None
            else:
                hop = _Hop(original_input)
                active = self._active_agent(
                    current, state, context=context, original_input=original_input, hop=hop
                )
                # Pass the same execution_id to child agents so all
                # checkpoints land under one umbrella execution.
                result = await active.arun(
                    current_input,
                    context=context,
                    execution_id=exec_id,
                    **kwargs,
                )
                state.findings.extend({"agent": current, **f} for f in hop.findings)

            # Bubble paused state up — the active agent already wrote its
            # interrupted checkpoint with the swarm-prefixed agent_path.
            if result.status == "paused":
                latency = int((time.monotonic() - start) * 1000)
                return AgentResult(
                    output="",
                    tool_calls=accumulated_tool_calls,
                    tokens_used=total_tokens + result.tokens_used,
                    cost=total_cost + result.cost,
                    cost_known=cost_known and result.cost_known,
                    latency_ms=latency,
                    execution_id=exec_id,
                    status="paused",
                    pending_interrupt=result.pending_interrupt,
                    guardrails=accumulated_firings + list(result.guardrails),
                )

            total_tokens += result.tokens_used
            # Cost sums across hops the same way tokens do; a swarm whose second
            # agent runs an unpriced model does not know what the whole run cost.
            total_cost += result.cost
            cost_known = cost_known and result.cost_known
            accumulated_firings.extend(result.guardrails)
            handoff = self._find_handoff(result)
            for call in result.tool_calls:
                call_copy = dict(call)
                call_copy.setdefault("agent", current)
                accumulated_tool_calls.append(call_copy)

            if handoff is None:
                latency = int((time.monotonic() - start) * 1000)
                return AgentResult(
                    output=result.output,
                    tool_calls=accumulated_tool_calls,
                    tokens_used=total_tokens,
                    cost=total_cost,
                    cost_known=cost_known,
                    latency_ms=latency,
                    execution_id=exec_id,
                    status="completed",
                    # A warn/mask firing inside a swarm was invisible to the
                    # caller: ``agent.py`` closed this in 1.64.0 and the swarm's
                    # own return sites dropped the list on the floor.
                    guardrails=accumulated_firings,
                )

            target, reason = handoff
            if target not in self.handoffs.get(current, []):
                raise SwarmError(
                    f"Agent {current!r} tried to hand off to {target!r}, "
                    f"which is not in its allowlist {self.handoffs.get(current, [])}"
                )
            state.handoff_count += 1
            if state.handoff_count > self.max_handoffs:
                raise SwarmError(
                    f"Swarm {self.name!r} exceeded max_handoffs={self.max_handoffs}. "
                    f"Path so far: {' -> '.join(state.path)} -> {target}"
                )
            state.last_reason = reason
            state.path.append(target)
            current_input = _build_handoff_input(
                source=current,
                reason=reason,
                original_input=original_input,
                state=state,
            )
            current = target
            iteration += 1

    def resume(
        self,
        execution_id: str,
        *,
        resume_value: Resume | None = None,
        context: RunContext[Any] | None = None,
        **kwargs: Any,
    ) -> AgentResult:
        """Synchronous resume wrapper around :meth:`aresume`."""
        return run_sync(
            self.aresume(
                execution_id,
                resume_value=resume_value,
                context=context,
                **kwargs,
            )
        )

    async def aresume(
        self,
        execution_id: str,
        *,
        resume_value: Resume | None = None,
        context: RunContext[Any] | None = None,
        **kwargs: Any,
    ) -> AgentResult:
        """Resume a paused or crashed swarm run.

        Determines the active agent from the latest checkpoint's
        ``agent_path``, recovers :class:`SwarmState` from the most recent
        ``handoff:N`` boundary, then either resumes the active agent's own
        interrupted run (when ``resume_value`` is given) or re-runs it
        fresh (crash recovery). After the active agent returns, the swarm
        loop continues normally — handoffs, allowlists, max_handoffs all
        still apply.
        """
        from fastaiagent.trace.otel import get_tracer
        from fastaiagent.trace.span import trace_id_of

        # A resumed swarm is a run, and a run gets a root span. ``aresume`` opened
        # none at all before 1.67.0: the child agent's spans were emitted as
        # orphan roots, the UI rendered N unrelated traces instead of one resumed
        # workflow, and the returned result had no id to name. Opened around the
        # whole method so the restore, the checkpoint walk and every handoff after
        # it are descendants.
        with get_tracer().start_as_current_span(f"swarm.{self.name}") as span:
            span.set_attribute("swarm.name", self.name)
            span.set_attribute("swarm.resumed_execution_id", execution_id)
            span.set_attribute("swarm.agents", list(self.agents))
            span.set_attribute("swarm.execution_id", execution_id)
            span.set_attribute("fastaiagent.runner.type", "swarm")
            span.set_attribute("fastaiagent.framework", "fastaiagent")
            self._stamp_middleware(span)
            # The swarm middleware's state as the run left it: a swarm-level
            # budget keeps counting across the pause or crash.
            seed_store = self._checkpointer or SQLiteCheckpointer()
            seed_store.setup()
            state_token = open_container_state(
                self.middleware, seed=self._resumed_middleware_state(seed_store, execution_id)
            )
            try:
                result = await self._aresume_inner(
                    execution_id,
                    resume_value=resume_value,
                    context=context,
                    **kwargs,
                )
            finally:
                close_container_state(state_token)
            span.set_attribute("swarm.output", result.output)
            result.trace_id = trace_id_of(span)
        return result

    async def _aresume_inner(
        self,
        execution_id: str,
        *,
        resume_value: Resume | None = None,
        context: RunContext[Any] | None = None,
        **kwargs: Any,
    ) -> AgentResult:
        """The resume itself. Split out of :meth:`aresume` only so the root span
        opened there wraps every step of it."""
        from fastaiagent._internal.errors import ChainCheckpointError

        store: Checkpointer = self._checkpointer or SQLiteCheckpointer()
        store.setup()

        # Restore-anywhere (audit D4): when this machine has never seen the run
        # but the plane is holding it, pull it down before deciding there is
        # nothing to resume. No-op when disconnected or already present.
        from fastaiagent.checkpointers.platform_replica import restore_if_missing

        restore_if_missing(store, execution_id)
        # Refuses a finished run and steps past a `failed` tombstone (audit D5).
        latest = latest_resumable(store, execution_id, runner="Swarm execution")
        if latest is None:
            raise ChainCheckpointError(f"No checkpoint found for swarm execution '{execution_id}'")

        # Find the most recent handoff:N boundary to recover SwarmState.
        # Walk the checkpoint list in reverse — handoff rows always carry
        # ``agent_path == swarm:<self.name>``.
        all_cps = store.list(execution_id, limit=500)
        handoff_cp = None
        for cp in reversed(all_cps):
            if cp.node_id.startswith("handoff:") and cp.agent_path == f"swarm:{self.name}":
                handoff_cp = cp
                break
        if handoff_cp is None:
            raise ChainCheckpointError(
                f"Swarm execution '{execution_id}' has no handoff checkpoints — "
                "did this swarm ever run?"
            )

        snapshot = handoff_cp.state_snapshot
        active_name = _parse_active_agent(self.name, latest.agent_path) or str(
            snapshot.get("active_agent", self.entrypoint)
        )
        if active_name not in self.agents:
            raise ChainCheckpointError(
                f"Swarm execution '{execution_id}' references active agent "
                f"{active_name!r}, which is not registered on this Swarm."
            )

        # Reject mismatched resume shapes early.
        if resume_value is None and latest.status == "interrupted":
            raise ChainCheckpointError(
                f"Swarm execution '{execution_id}' is suspended on interrupt(); "
                "pass resume_value=Resume(...) to swarm.resume()."
            )

        from fastaiagent.chain.state import _hydrate_from_checkpoint

        state = _restore_state(snapshot)
        # Rehydrated, never ``str()``-ed (1.99.0): the snapshot stores an
        # Image/PDF as a JSON-safe dict, and stringifying it briefed every agent
        # after the resume with the dict's text — base64 and all — not the photo.
        current_input = _hydrate_from_checkpoint(snapshot.get("current_input", ""))
        original_input = _hydrate_from_checkpoint(
            snapshot.get("original_input", snapshot.get("current_input", ""))
        )
        accumulated = list(snapshot.get("accumulated_tool_calls", []))
        total_tokens = int(snapshot.get("total_tokens", 0))
        iteration = int(snapshot.get("iteration", 0))

        if self._checkpointer is not None:
            self._checkpointer.setup()

        # Bind ContextVars so the resumed agent inherits the swarm prefix.
        exec_token = _execution_id.set(execution_id)
        ap_token = _agent_path.set(f"swarm:{self.name}")
        cache_tokens = bind_cache(execution_id, self._checkpointer)

        async def resume_run() -> AgentResult:
            active_agent = self._active_agent(
                active_name, state, context=context, original_input=original_input
            )
            # Re-run the active agent. ``aresume`` handles interrupt-claim
            # + suspended-tool re-entry; plain ``arun`` is the crash-recovery
            # path (re-issues LLM, re-runs tools).
            if resume_value is not None or latest.status == "interrupted":
                first_result = await active_agent.aresume(
                    execution_id,
                    resume_value=resume_value,
                    context=context,
                    **kwargs,
                )
            else:
                first_result = await active_agent.arun(
                    current_input,
                    context=context,
                    execution_id=execution_id,
                    **kwargs,
                )

            return await self._run_loop(
                exec_id=execution_id,
                current=active_name,
                current_input=current_input,
                original_input=original_input,
                state=state,
                accumulated_tool_calls=accumulated,
                total_tokens=total_tokens,
                start_iter=iteration,
                start=time.monotonic(),
                context=context,
                kwargs=kwargs,
                skip_first_checkpoint=True,
                first_agent_result=first_result,
            )

        try:
            # A resumed run that reaches the end has ended just as much as one
            # that never paused, so it earns the same marker (audit D5); one
            # that is cancelled or fails gets its marker too (1.93.0).
            return await self._controlled(execution_id, resume_run)
        finally:
            unbind_cache(cache_tokens)
            _agent_path.reset(ap_token)
            _execution_id.reset(exec_token)

    async def astream(
        self, input: Any, *, context: RunContext[Any] | None = None, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream events from the currently active agent. Handoffs emit a
        :class:`HandoffEvent` before the target agent starts streaming.
        """
        # One swarm run (1.93.0): one execution id for every hop, the hops nested
        # under ``swarm:<name>`` and under this run's stop control. Before, each
        # hop was its own top-level run: a hop abandoned at its handoff wrote a
        # ``failed`` run-end (``GeneratorExit``), the swarm wrote none, and a
        # ``SwarmError`` was never recorded.
        exec_id = kwargs.pop("execution_id", None) or str(uuid.uuid4())
        parent = run_control.active_control()
        control = run_control.RunControl(
            execution_id=exec_id,
            agent_name=self.name,
            model="",
            timeout_seconds=self.timeout_seconds,
            parent=parent,
        )
        if parent is None:
            run_control.add(control)
        if self._checkpointer is not None:
            self._checkpointer.setup()
        try:
            with self._root_span(input, exec_id, current=False) as span:
                span.set_attribute("swarm.streamed", True)
                handoffs = 0
                hops = self._astream_hops(input, exec_id, control, context, kwargs)
                async with aclosing(scoped(hops, span)) as events:
                    async for event in events:
                        if isinstance(event, HandoffEvent):
                            handoffs += 1
                        yield event
                span.set_attribute("swarm.handoff_count", handoffs)
        except run_control._RunCancelled as stopped:
            if parent is not None:
                raise  # the enclosing run ends it
            self._run_end_failed(exec_id, stopped, run_control.CANCELLED)
            yield StreamDone(finish_reason=run_control.CANCELLED)
            return
        except GeneratorExit:
            raise  # the consumer stopped reading; nothing ended
        except BaseException as exc:
            reason = run_control.TIMEOUT if isinstance(exc, AgentTimeoutError) else None
            self._run_end_failed(exec_id, exc, reason)
            raise
        finally:
            if parent is None:
                run_control.remove(control)
        self._mark_run_end(exec_id, AgentResult(status="completed"))

    async def _astream_hops(
        self,
        input: Any,
        exec_id: str,
        control: Any,
        context: RunContext[Any] | None,
        kwargs: dict[str, Any],
    ) -> AsyncGenerator[StreamEvent, None]:
        input = _as_parts(input)
        state = SwarmState()
        state.path.append(self.entrypoint)
        current = self.entrypoint
        # One state per swarm middleware for the whole streamed run, bound
        # around each step of each hop (never held across a yield) — with the
        # swarm's run identity, so each hop runs nested in it.
        shared_states: dict[int, dict[str, Any]] = {id(mw): {} for mw in self.middleware}
        current_input = input
        swarm_path = f"swarm:{self.name}"

        while True:
            hop = _Hop(input)
            active = self._active_agent(
                current, state, context=context, original_input=input, hop=hop
            )
            handoff_from_stream: tuple[str, str] | None = None

            inner_stream = active.astream(
                current_input, context=context, execution_id=exec_id, **kwargs
            )
            try:
                async for event in _bound_to(
                    inner_stream, shared_states, run=(exec_id, swarm_path, control)
                ):
                    # Detect handoff intent live from the stream — no second
                    # LLM call needed. Break out as soon as it fires so the
                    # active agent's tool loop doesn't keep looping (the
                    # sync-path stop-after-handoff middleware does not fire
                    # in the streaming path in 0.5.0).
                    if isinstance(event, ToolCallEnd) and event.tool_name.startswith("handoff_to_"):
                        target = event.tool_name[len("handoff_to_") :]
                        reason = str(event.arguments.get("reason", "")) if event.arguments else ""
                        handoff_from_stream = (target, reason)
                        ctx_delta = event.arguments.get("context") if event.arguments else None
                        if isinstance(ctx_delta, dict):
                            state.shared.update(ctx_delta)
                        yield event
                        break
                    yield event
            finally:
                await inner_stream.aclose()

            state.findings.extend({"agent": current, **f} for f in hop.findings)
            if handoff_from_stream is None:
                return
            target, reason = handoff_from_stream
            if target not in self.handoffs.get(current, []):
                raise SwarmError(
                    f"Agent {current!r} tried to hand off to {target!r}, "
                    f"not in allowlist {self.handoffs.get(current, [])}"
                )
            state.handoff_count += 1
            if state.handoff_count > self.max_handoffs:
                raise SwarmError(f"Swarm {self.name!r} exceeded max_handoffs={self.max_handoffs}")
            yield HandoffEvent(from_agent=current, to_agent=target, reason=reason)
            state.path.append(target)
            state.last_reason = reason
            current_input = _build_handoff_input(
                source=current,
                reason=reason,
                original_input=input,
                state=state,
            )
            current = target

    def stream(self, input: Any, *, context: RunContext[Any] | None = None) -> AgentResult:
        """Synchronous streaming — collects into an :class:`AgentResult`.

        Opens the ``swarm.<name>`` root span, so a streamed swarm renders as one
        trace and the returned result can name it — the same identity
        :meth:`arun` has always had. ``astream`` runs inside that span rather
        than opening its own.
        """
        from fastaiagent.trace.span import trace_id_of

        async def _collect() -> AgentResult:
            start = time.monotonic()
            text_parts: list[str] = []
            gf_token = start_firing_collection()
            # The streamed swarm's result was assembled field by field and left
            # ``tokens_used`` and ``cost`` at their defaults — the same hole
            # ``Agent.stream`` had until 1.67.0. A ``Usage`` event is the only
            # place a stream reports its token counts, and every hop's child
            # agent yields one through ``astream``.
            streamed_tokens = 0
            rcost_token = start_run_cost()
            exec_id = str(uuid.uuid4())
            try:
                with self._root_span(input, exec_id) as span:
                    # Each hop's ``Agent.astream`` publishes its final reply
                    # here; the last hop to finish is the swarm's answer — what
                    # ``arun`` returns (1.91.0, X14). Joining every delta also
                    # took in what an agent said before handing off.
                    outcome: dict[str, Any] = {}
                    so_token = _stream_outcome.set(outcome)
                    root_token = _streaming_root.set((self, span))
                    try:
                        async for event in self.astream(
                            input, context=context, execution_id=exec_id
                        ):
                            if isinstance(event, TextDelta):
                                text_parts.append(event.text)
                            elif isinstance(event, Usage):
                                streamed_tokens += event.prompt_tokens + event.completion_tokens
                    finally:
                        _streaming_root.reset(root_token)
                        _stream_outcome.reset(so_token)
                    output = str(outcome.get("output", "".join(text_parts)))
                    span.set_attribute("swarm.output", output)
                    span.set_attribute("swarm.tokens_used", streamed_tokens)
                    trace_id = trace_id_of(span)
                latency = int((time.monotonic() - start) * 1000)
                cost, cost_known = run_cost()
                return AgentResult(
                    output=output,
                    tokens_used=streamed_tokens,
                    cost=cost,
                    cost_known=cost_known,
                    latency_ms=latency,
                    trace_id=trace_id,
                    execution_id=exec_id,
                    guardrails=collected_firings(),
                )
            finally:
                stop_run_cost(rcost_token)
                stop_firing_collection(gf_token)

        return run_sync(_collect())

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _active_agent(
        self,
        name: str,
        state: SwarmState,
        context: RunContext[Any] | None = None,
        original_input: Any = None,
        hop: _Hop | None = None,
    ) -> Agent:
        """Return a clone of ``agents[name]`` with handoff tools injected.

        The clone is a copy of the original (``Agent._team_member``: every field,
        ``agent_id`` and prompt lineage included, registering as the original)
        with additional per-run handoff tools. The original agent is left
        untouched so multiple swarms can share the same agent instances without
        cross-contamination. Its memory is seen through a :class:`_HopMemory`
        for this hop, so the run records the user's ``original_input`` once, not
        the hand-off mechanics. ``hop`` collects what its tools return.
        """
        base = self.agents[name]
        hop = hop or _Hop(original_input)
        return base._team_member(
            # ``swarm:<s>/agent:<name>`` is what ``aresume`` parses the active
            # agent out of, whatever label the agent carries on its own.
            agent_path_label=f"agent:{base.name}",
            # Forward the swarm's checkpointer so the cloned agent writes
            # turn / tool / interrupted checkpoints under the same execution
            # with the nested ``swarm:.../agent:...`` path.
            checkpointer=self._checkpointer,
            extra_tools=self._build_handoff_tools(name, state),
            # The internal exit-after-handoff middleware is outermost so the
            # inner tool loop stops as soon as a handoff executes. User-supplied
            # middleware still runs (around the real tool) because ours only
            # short-circuits after the real tool returns.
            outer_middleware=[_ExitAfterHandoff(hop), *self.middleware],
            memory=_HopMemory(base.memory, hop) if base.memory is not None else None,
        )

    def _build_handoff_tools(self, current: str, state: SwarmState) -> list[Tool]:
        """Create one ``handoff_to_<peer>`` FunctionTool per allowed peer."""
        tools: list[Tool] = []
        for peer in self.handoffs.get(current, []):
            peer_agent = self.agents[peer]
            peer_desc = (
                peer_agent.system_prompt[:160] if isinstance(peer_agent.system_prompt, str) else ""
            )

            def _handoff(
                reason: str = "",
                context: dict[str, Any] | None = None,
                _peer: str = peer,
                _state: SwarmState = state,
            ) -> str:
                # Only *record* the context delta on the shared blackboard;
                # the actual routing happens in arun/astream once the tool
                # result reaches it.
                if context:
                    _state.shared.update(context)
                return _encode_handoff(_peer, reason)

            tools.append(
                FunctionTool(
                    name=f"handoff_to_{peer}",
                    fn=_handoff,
                    description=(
                        f"Hand control off to {peer}. Use when {peer} is better "
                        f"suited to proceed. About {peer}: {peer_desc}"
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "reason": {
                                "type": "string",
                                "description": "Why you are handing off to this peer.",
                            },
                            "context": {
                                "type": "object",
                                "description": (
                                    "Optional key/value pairs to stash on the "
                                    "swarm's shared blackboard for the next agent."
                                ),
                            },
                        },
                        "required": ["reason"],
                    },
                )
            )
        return tools

    @staticmethod
    def _find_handoff(result: AgentResult) -> tuple[str, str] | None:
        """Scan a result's tool calls for the most recent handoff sentinel."""
        return Swarm._find_handoff_from_calls(result.tool_calls)

    @staticmethod
    def _find_handoff_from_calls(
        tool_calls: list[dict[str, Any]],
    ) -> tuple[str, str] | None:
        for call in reversed(tool_calls):
            decoded = _decode_handoff(call.get("output"))
            if decoded is not None:
                return decoded
            name = call.get("tool_name") or ""
            if name.startswith("handoff_to_"):
                # Handoff tool was called but output not surfaced; derive from
                # the tool name itself. ``reason`` is unknown here.
                target = name[len("handoff_to_") :]
                return target, ""
        return None

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize the swarm structure. Handoff callables and agent
        instances are captured via their names; rebuilding ``Swarm`` from a
        dict requires the caller to pass the live ``Agent`` instances back
        in (see :meth:`from_dict`)."""
        return {
            "name": self.name,
            "agent_names": list(self.agents),
            "entrypoint": self.entrypoint,
            "handoffs": {k: list(v) for k, v in self.handoffs.items()},
            "max_handoffs": self.max_handoffs,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], agents: Sequence[Agent]) -> Swarm:
        """Restore a swarm from a dict + live agents. Caller supplies the
        reconstructed :class:`Agent` instances; names must match ``data["agent_names"]``.
        """
        expected = set(data.get("agent_names", []))
        got = {a.name for a in agents}
        if expected != got:
            raise SwarmError(f"from_dict: expected agents {sorted(expected)}, got {sorted(got)}")
        return cls(
            name=data["name"],
            agents=list(agents),
            entrypoint=data["entrypoint"],
            handoffs=data.get("handoffs"),
            max_handoffs=data.get("max_handoffs", 8),
        )


# Silence unused-import complaints for AssistantMessage / UserMessage — they
# are retained for type checkers referenced via other modules.
_ = (AssistantMessage, UserMessage)
