"""A streamed run stays out of its consumer's context (1.115.0).

``astream()`` is an async generator: it runs in the context of whoever reads it.
It used to hold its root span, run identity, ``@idempotent`` store and
``RunContext`` across every ``yield``, so they were in force in the reader's own
code, and after ``break`` they stayed: the next run in the same task believed it
was a sub-agent of the stopped one. Its time limit was ignored, its spans joined
the stopped run's trace, it wrote no run-end checkpoint, and an ``@idempotent``
charge was answered from the stopped run's results.

The sweep compares *every* context variable, not a list of known ones, for each
kind of stream, stopped after each of its events, with tracing on and off. A new
stream, or a new variable a run sets, is covered by it.

Real ``Agent`` / ``Swarm`` / ``Supervisor``, real SQLite checkpointer, real OTel
spans in a private ``local.db``; the model is the SDK's offline ``FunctionModel``.
The same promises on real models: ``tests/e2e/test_stream_scope_live.py``.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.trace import get_current_span

from fastaiagent import (
    Agent,
    AgentMemory,
    FunctionTool,
    RunContext,
    SQLiteCheckpointer,
    Supervisor,
    Swarm,
    Worker,
    idempotent,
)
from fastaiagent._internal.config import reset_config
from fastaiagent._internal.errors import AgentTimeoutError
from fastaiagent.agent.agent import AgentConfig
from fastaiagent.agent.context import get_active_run_context
from fastaiagent.agent.middleware import AgentMiddleware
from fastaiagent.chain.interrupt import _agent_path, _execution_id
from fastaiagent.llm.stream import HandoffEvent, StreamDone, StreamEvent, TextDelta
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import TraceStore, trace_context
from fastaiagent.trace.otel import reset as reset_tracer


@pytest.fixture(autouse=True)
def _private_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.setenv("FASTAIAGENT_TRACE_ENABLED", "1")
    reset_config()
    reset_tracer()
    yield
    reset_tracer()
    reset_config()


@pytest.fixture
def store(tmp_path: Path) -> SQLiteCheckpointer:
    cp = SQLiteCheckpointer(db_path=str(tmp_path / "cp.db"))
    cp.setup()
    return cp


class _Watch(AgentMiddleware):
    """Records which run each streamed event was filtered under."""

    def __init__(self) -> None:
        self.seen: list[tuple[str | None, Any]] = []

    async def on_stream_event(self, ctx: Any, event: StreamEvent) -> StreamEvent | None:
        self.seen.append((_execution_id.get(), get_active_run_context()))
        return event


def _say(text: str, *, delay_ms: int = 0) -> FunctionModel:
    return FunctionModel(lambda _m: text, delay_ms=delay_ms)


def _tool_then_say(tool: str, args: dict[str, Any], text: str) -> FunctionModel:
    """Calls ``tool`` on its first turn and answers on every later one."""
    turns = {"n": 0}

    def reply(_messages: Any) -> Any:
        turns["n"] += 1
        return ("on it", [{"name": tool, "arguments": args}]) if turns["n"] == 1 else text

    return FunctionModel(reply)


def _echo() -> FunctionTool:
    def echo(text: str) -> str:
        """Repeat the text."""
        return text

    return FunctionTool(name="echo", fn=echo)


def _agent(store: SQLiteCheckpointer, **kwargs: Any) -> Agent:
    return Agent(
        name="a",
        llm=_tool_then_say("echo", {"text": "x"}, "done"),
        tools=[_echo()],
        checkpointer=store,
        memory=AgentMemory(),
        middleware=[_Watch()],
        **kwargs,
    )


def _swarm(store: SQLiteCheckpointer) -> Swarm:
    return Swarm(
        name="s",
        agents=[
            Agent(name="front", llm=_tool_then_say("handoff_to_back", {"reason": "yours"}, "-")),
            Agent(name="back", llm=_say("done")),
        ],
        entrypoint="front",
        handoffs={"front": ["back"]},
        checkpointer=store,
    )


def _supervisor(store: SQLiteCheckpointer) -> Supervisor:
    return Supervisor(
        name="lead",
        llm=_tool_then_say("delegate_to_w", {"task": "go"}, "done"),
        workers=[Worker(agent=Agent(name="w", llm=_say("worked")), description="works")],
        checkpointer=store,
    )


def _routed(store: SQLiteCheckpointer) -> Supervisor:
    answer = {"type": "choice", "name": "worker", "choice": "w", "confidence": 0.9}
    return Supervisor(
        name="router",
        llm=_say("-"),
        workers=[
            Worker(agent=Agent(name="w", llm=_say("worked")), description="works"),
            Worker(agent=Agent(name="idle", llm=_say("idle")), description="does nothing"),
        ],
        routing="decisions",
        router_llm=FunctionModel(lambda _m: "-", decide_fn=lambda _i, _q: {"answers": [answer]}),
        fallback_worker="idle",
        checkpointer=store,
    )


Stream = AsyncGenerator[StreamEvent, None]

#: Every public ``astream`` that runs an agent. ``trace=False`` is the caller's own switch.
STREAMS: dict[str, Callable[[SQLiteCheckpointer], Stream]] = {
    "agent": lambda cp: _agent(cp).astream("hi", context=RunContext(state="user-a")),
    "agent-trace-false": lambda cp: _agent(cp).astream(
        "hi", context=RunContext(state="user-a"), trace=False
    ),
    "swarm": lambda cp: _swarm(cp).astream("hi", context=RunContext(state="user-a")),
    "supervisor": lambda cp: _supervisor(cp).astream("hi", context=RunContext(state="user-a")),
    "supervisor-routed": lambda cp: _routed(cp).astream("hi", context=RunContext(state="user-a")),
}


ROOTS = {
    "agent": "agent.a",
    "swarm": "swarm.s",
    "supervisor": "supervisor.lead",
    "supervisor-routed": "supervisor.router",
}


def _snapshot() -> dict[str, Any]:
    return {var.name: value for var, value in contextvars.copy_context().items()}


def _changed(before: dict[str, Any]) -> set[str]:
    now = _snapshot()
    return {
        name
        for name in before.keys() | now.keys()
        if before.get(name) is not now.get(name)
        # OTel keeps its (empty) Context object after a detach; compare the span.
        and not (name == "current_context" and not before.get(name) and not now.get(name))
    }


async def _count_events(make: Callable[[], Stream]) -> int:
    return len([event async for event in make()])


@pytest.mark.parametrize("tracing", ["tracing-on", "tracing-off"])
@pytest.mark.parametrize("kind", list(STREAMS))
async def test_a_stream_is_never_in_force_in_the_readers_code(
    kind: str,
    tracing: str,
    store: SQLiteCheckpointer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("FASTAIAGENT_TRACE_ENABLED", "1" if tracing == "tracing-on" else "0")
    reset_config()
    reset_tracer()
    caplog.set_level(logging.WARNING)
    errors: list[Any] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, info: errors.append(info))
    total = await _count_events(lambda: STREAMS[kind](store))
    assert total >= 3

    async def stop_after(n: int) -> None:
        before = _snapshot()
        seen = 0
        async for _event in STREAMS[kind](store):
            assert _changed(before) == set(), f"in force after event {seen}"
            seen += 1
            if seen == n:
                break
        await asyncio.sleep(0.01)  # Python closes the abandoned generator here
        assert _changed(before) == set(), f"left behind after stopping at event {n}"

    for n in range(1, total + 1):
        await asyncio.create_task(stop_after(n))

    assert errors == []
    assert [r.getMessage() for r in caplog.records if "context" in r.getMessage().lower()] == []


async def _leave(kind: str, store: SQLiteCheckpointer) -> None:
    """Read one event and stop. The stream is not kept in a variable: Python closes
    an abandoned generator once nothing refers to it."""
    async for _event in STREAMS[kind](store):
        break
    await asyncio.sleep(0.01)


def _traces() -> dict[str, list[str]]:
    """``{root name: [span names]}`` of every stored trace."""
    traces = TraceStore()
    return {
        t.name: [s.name for s in traces.get_trace(t.trace_id).spans] for t in traces.list_traces()
    }


@pytest.mark.parametrize("kind", list(STREAMS))
async def test_the_next_run_keeps_its_time_limit(kind: str, store: SQLiteCheckpointer) -> None:
    await _leave(kind, store)
    slow = Agent(
        name="slow",
        llm=_say("late", delay_ms=1500),
        config=AgentConfig(timeout_seconds=0.1),
    )
    with pytest.raises(AgentTimeoutError):
        await slow.arun("go")


@pytest.mark.parametrize("kind", list(ROOTS))
async def test_the_next_run_is_its_own_trace(kind: str, store: SQLiteCheckpointer) -> None:
    await _leave(kind, store)
    await Agent(name="next", llm=_say("ok")).arun("go")
    traces = _traces()
    assert len(traces) == 2
    assert "agent.next" in traces
    assert all("agent.next" not in names for root, names in traces.items() if root != "agent.next")


@pytest.mark.parametrize("kind", list(STREAMS))
async def test_the_next_run_writes_its_run_end(kind: str, store: SQLiteCheckpointer) -> None:
    await _leave(kind, store)
    await Agent(name="next", llm=_say("ok"), checkpointer=store).arun("go", execution_id="next-1")
    assert [c.node_id for c in store.list("next-1")][-1] == "run_end"


@pytest.mark.parametrize("kind", list(STREAMS))
async def test_the_next_runs_charge_is_made(kind: str, store: SQLiteCheckpointer) -> None:
    """``@idempotent`` answers from the results of its own run, never another's."""
    charged: list[int] = []

    @idempotent
    def charge(amount: int) -> str:
        """Charge the customer."""
        charged.append(amount)
        return f"receipt {len(charged)}"

    def billing() -> Agent:
        return Agent(
            name="billing",
            llm=_tool_then_say("charge", {"amount": 5}, "charged"),
            tools=[FunctionTool(name="charge", fn=charge)],
            checkpointer=store,
        )

    async for _event in billing().astream("charge 5"):
        if charged:
            break
    await _leave(kind, store)
    await billing().arun("charge 5")
    assert charged == [5, 5]


async def test_one_run_still_charges_once_across_its_events(store: SQLiteCheckpointer) -> None:
    """The other half: inside one streamed run the store is the same in every step."""
    charged: list[int] = []

    @idempotent
    def charge(amount: int) -> str:
        """Charge the customer."""
        charged.append(amount)
        return "receipt"

    turns = {"n": 0}

    def reply(_messages: Any) -> Any:
        turns["n"] += 1
        call = [{"name": "charge", "arguments": {"amount": 5}}]
        return ("again", call) if turns["n"] < 3 else "charged"

    agent = Agent(
        name="billing",
        llm=FunctionModel(reply),
        tools=[FunctionTool(name="charge", fn=charge)],
        checkpointer=store,
    )
    assert [e async for e in agent.astream("charge 5")]
    assert turns["n"] == 3
    assert charged == [5]


@pytest.mark.parametrize("kind", list(ROOTS))
@pytest.mark.parametrize("how", ["break", "aclosing"])
async def test_a_stream_stopped_early_is_not_a_failed_run(
    kind: str, how: str, store: SQLiteCheckpointer
) -> None:
    if how == "break":
        await _leave(kind, store)
    else:
        async with aclosing(STREAMS[kind](store)) as events:
            async for _event in events:
                break
    traces = TraceStore()
    (trace,) = traces.list_traces()
    spans = traces.get_trace(trace.trace_id).spans
    assert [s.name for s in spans if s.parent_span_id is None] == [ROOTS[kind]]  # ended
    assert {s.name: s.status for s in spans if s.status == "ERROR"} == {}


async def test_a_stream_that_fails_is_a_failed_run() -> None:
    def boom(_messages: Any) -> Any:
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError, match="model down"):
        async for _event in Agent(name="a", llm=FunctionModel(boom)).astream("hi"):
            pass
    (root,) = TraceStore().list_traces()
    assert root.status == "ERROR"


async def test_streams_read_in_turn_are_separate_traces(store: SQLiteCheckpointer) -> None:
    live = [
        Agent(name=name, llm=_tool_then_say("echo", {"text": name}, "done"), tools=[_echo()])
        .astream("hi")
        .__aiter__()
        for name in ("left", "right")
    ]
    while live:
        for stream in list(live):
            try:
                await stream.__anext__()
            except StopAsyncIteration:
                live.remove(stream)
    traces = _traces()
    assert set(traces) == {"agent.left", "agent.right"}
    assert sorted(len(names) for names in traces.values()) == [4, 4]  # root, two turns, one tool
    assert "agent.right" not in traces["agent.left"]


async def test_the_readers_own_spans_are_its_own() -> None:
    async for event in Agent(name="a", llm=_say("hi")).astream("hi"):
        if isinstance(event, TextDelta):
            assert not get_current_span().get_span_context().is_valid
            with trace_context("save-token"):
                pass
    traces = _traces()
    assert traces["save-token"] == ["save-token"]
    assert "save-token" not in traces["agent.a"]


async def test_a_span_around_the_stream_keeps_everything_together() -> None:
    with trace_context("request"):
        async for event in Agent(name="a", llm=_say("hi")).astream("hi"):
            if isinstance(event, TextDelta):
                with trace_context("save-token"):
                    pass
    traces = _traces()
    assert set(traces) == {"request"}
    assert {"request", "agent.a", "save-token"} <= set(traces["request"])


async def test_an_agent_run_while_reading_is_its_own_run(store: SQLiteCheckpointer) -> None:
    async for event in Agent(name="outer", llm=_say("hi")).astream("hi"):
        if isinstance(event, TextDelta):
            assert _agent_path.get() is None
            other = Agent(name="other", llm=_say("ok"), checkpointer=store)
            await other.arun("go", execution_id="other-1")
    assert [c.node_id for c in store.list("other-1")][-1] == "run_end"
    assert set(_traces()) == {"agent.outer", "agent.other"}


async def test_the_run_itself_sees_its_own_context_in_every_step() -> None:
    """Tools, stream hooks and memory run under the streamed run, whatever the reader does."""
    in_tool: list[tuple[str | None, Any]] = []

    def look() -> str:
        """Record the run this tool is called under."""
        in_tool.append((_execution_id.get(), get_active_run_context()))
        return "ok"

    watch = _Watch()
    context = RunContext(state="user-a")
    agent = Agent(
        name="a",
        llm=_tool_then_say("look", {}, "done"),
        tools=[FunctionTool(name="look", fn=look)],
        middleware=[watch],
    )
    async for _event in agent.astream("hi", context=context, execution_id="run-1"):
        _execution_id.set("reader")  # the reader's own value is neither used nor lost
    assert in_tool == [("run-1", context)]
    assert set(watch.seen) == {("run-1", context)}
    assert _execution_id.get() == "reader"


@pytest.mark.parametrize(
    ("make", "root", "inside"),
    [
        (_swarm, "swarm.s", {"agent.front", "agent.back"}),
        (_supervisor, "supervisor.lead", {"agent.lead", "agent.w"}),
        (_routed, "supervisor.router", {"agent.w"}),
    ],
    ids=["swarm", "supervisor", "supervisor-routed"],
)
async def test_a_teams_agents_still_nest_under_it(
    make: Callable[[SQLiteCheckpointer], Any],
    root: str,
    inside: set[str],
    store: SQLiteCheckpointer,
) -> None:
    events = [e async for e in make(store).astream("hi")]
    assert isinstance(events[-1], StreamDone)
    if make is _swarm:
        assert any(isinstance(e, HandoffEvent) for e in events)
    traces = _traces()
    assert set(traces) == {root}
    assert inside <= set(traces[root])


def test_the_sync_stream_is_unchanged(store: SQLiteCheckpointer) -> None:
    for make in (_agent, _swarm, _supervisor, _routed):
        result = make(store).stream("hi")
        assert result.trace_id
        names = [s.name for s in TraceStore().get_trace(result.trace_id).spans]
        assert len([n for n in names if n.startswith(("swarm.", "supervisor."))]) <= 1
    assert len(TraceStore().list_traces()) == 4
