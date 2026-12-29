"""Live gate for the 1.115.0 stream fix: what a stopped stream did to the next run.

Real models. Leaving ``async for event in agent.astream(...)`` early left the stopped
run in force: the next run in the same task ignored its time limit, answered an
``@idempotent`` charge from the stopped run's results (and told the user it was
charged), joined the stopped run's trace, wrote no run-end checkpoint, and the stopped
run itself was recorded as failed. The offline sweep over every stream type is
``tests/test_stream_scope.py``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

OPENAI = ("openai", "gpt-5.4-mini")
ANTHROPIC = ("anthropic", "claude-haiku-5-5")
PROVIDERS = [pytest.param(OPENAI, id="openai"), pytest.param(ANTHROPIC, id="anthropic")]

#: Long enough that a reader who stops at the first words has left most of it unread.
LONG = "Count from one to thirty in words, separated by commas."


@pytest.fixture(autouse=True)
def _private_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    reset_config()
    otel.reset()
    yield
    otel.reset()
    reset_config()


def _agent(provider: tuple[str, str], name: str, **kwargs: Any) -> Any:
    from fastaiagent import Agent, LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        llm = LLMClient(provider=vendor, model=model)
    else:
        llm = LLMClient(provider=vendor, model=model, reasoning="none")
    kwargs.setdefault("system_prompt", "Answer briefly.")
    return Agent(name=name, llm=llm, **kwargs)


async def _stop_at_first_words(provider: tuple[str, str]) -> None:
    from fastaiagent.llm.stream import TextDelta

    async for event in _agent(provider, "chat").astream(LONG):
        if isinstance(event, TextDelta) and event.text:
            break
    await asyncio.sleep(0.2)  # Python closes the abandoned stream here


def _traces() -> dict[str, list[Any]]:
    from fastaiagent.trace import TraceStore

    store = TraceStore()
    return {t.name: store.get_trace(t.trace_id).spans for t in store.list_traces()}


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_the_next_run_keeps_its_time_limit(provider: tuple[str, str]) -> None:
    require_env()
    from fastaiagent._internal.errors import AgentTimeoutError
    from fastaiagent.agent.agent import AgentConfig

    await _stop_at_first_words(provider)
    limited = _agent(provider, "limited", config=AgentConfig(timeout_seconds=0.3))
    started = time.monotonic()
    with pytest.raises(AgentTimeoutError):
        await limited.arun("Write a 400 word story about a parcel.")
    assert time.monotonic() - started < 1.5


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_the_next_runs_charge_is_really_made(
    provider: tuple[str, str], tmp_path: Path
) -> None:
    require_env()
    from fastaiagent import FunctionTool, SQLiteCheckpointer, idempotent

    store = SQLiteCheckpointer(db_path=str(tmp_path / "cp.db"))
    store.setup()
    charged: list[tuple[str, int]] = []

    @idempotent
    def charge(customer: str, amount: int) -> str:
        """Charge a customer an amount in dollars."""
        charged.append((customer, amount))
        return f"charged, receipt number {len(charged)}"

    def billing() -> Any:
        return _agent(
            provider,
            "billing",
            system_prompt="Call charge exactly once, then state the receipt number.",
            tools=[FunctionTool(name="charge", fn=charge)],
            checkpointer=store,
        )

    ask = "Charge customer c1 5 dollars."
    async for _event in billing().astream(ask, execution_id="first"):
        if charged:
            break
    await asyncio.sleep(0.2)
    result = await billing().arun(ask, execution_id="second")

    assert charged == [("c1", 5), ("c1", 5)]
    assert "2" in result.output
    assert [c.node_id for c in store.list("second")][-1] == "run_end"


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_each_run_is_its_own_trace_and_stopping_is_not_failing(
    provider: tuple[str, str],
) -> None:
    require_env()
    await _stop_at_first_words(provider)
    await _agent(provider, "next").arun("Say hi.")

    traces = _traces()
    assert set(traces) == {"agent.chat", "agent.next"}
    assert [s.name for s in traces["agent.next"] if s.name.startswith("agent.")] == ["agent.next"]
    assert [s.name for s in traces["agent.chat"] if s.status == "ERROR"] == []


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_streams_read_in_turn_are_separate_traces(provider: tuple[str, str]) -> None:
    require_env()
    live = [
        _agent(provider, name).astream(f"Say one short sentence about {topic}.").__aiter__()
        for name, topic in (("left", "cats"), ("right", "dogs"))
    ]
    while live:
        for stream in list(live):
            try:
                await stream.__anext__()
            except StopAsyncIteration:
                live.remove(stream)

    traces = _traces()
    assert set(traces) == {"agent.left", "agent.right"}
    for name, spans in traces.items():
        assert [s.name for s in spans if s.name.startswith("agent.")] == [name]
        assert len([s for s in spans if s.name.startswith("llm.")]) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_a_streamed_team_still_nests_and_leaves_nothing(provider: tuple[str, str]) -> None:
    require_env()
    from fastaiagent import Supervisor, Worker

    def team() -> Any:
        lead = _agent(provider, "lead")
        return Supervisor(
            name="desk",
            llm=lead.llm,
            workers=[
                Worker(agent=_agent(provider, "geo"), description="answers geography questions")
            ],
            system_prompt="Delegate every question to the geo worker, then repeat its answer.",
        )

    ask = "What is the capital of France?"
    async for _event in team().astream(ask):
        pass
    whole = _traces()
    assert set(whole) == {"supervisor.desk"}
    assert "agent.geo" in {s.name for s in whole["supervisor.desk"]}

    async for _event in team().astream(ask):
        break
    await asyncio.sleep(0.2)
    await _agent(provider, "next").arun("Say hi.")
    spans = _traces()["agent.next"]
    assert [s.name for s in spans if s.parent_span_id is None] == ["agent.next"]
