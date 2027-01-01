"""A streamed run records the agent it ran, and an old one is refused (1.115.0).

Until 1.115.0 the root span of a ``stream()``/``astream()`` run carried only the
input, so a replay rebuilt a default agent (another model, no prompt, no tools),
and a recorded replay of it still reported a match. The streamed root now gets
the blueprint ``run()`` stamps; a streamed trace recorded before that is refused.

The refusal is checked on a real streamed trace captured with 1.114.0 (a live
gpt-5.4-mini run, ``tests/data/replay_streamed_trace_1_114.json``). The live
proof that a streamed run now replays as itself is in
``tests/e2e/test_replay_audit_live.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent, FunctionTool
from fastaiagent._internal.errors import ReplayError
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import TraceStore, otel
from fastaiagent.trace.replay import Replay
from fastaiagent.trace.storage import TraceData

FIXTURE = Path(__file__).parent / "data" / "replay_streamed_trace_1_114.json"

BLUEPRINT = (
    "agent.config",
    "agent.tools",
    "agent.guardrails",
    "agent.llm.provider",
    "agent.llm.model",
    "agent.llm.config",
    "agent.system_prompt",
)


def _old_streamed_trace() -> TraceData:
    data = json.loads(FIXTURE.read_text())
    data.pop("_comment", None)
    return TraceData(**data)


def test_the_1_114_fixture_is_a_streamed_root_without_a_blueprint() -> None:
    root = _old_streamed_trace().spans[0]
    assert root.name == "agent.shipping"
    assert root.attributes.get("agent.streamed") is True
    assert not any(key in root.attributes for key in BLUEPRINT)


def test_a_streamed_trace_from_before_1_115_is_refused_at_fork() -> None:
    replay = Replay(_old_streamed_trace())
    with pytest.raises(ReplayError, match=r"streamed run.*before 1\.115\.0") as err:
        replay.fork_at(0)
    assert "Run the agent once on 1.115.0 or later" in str(err.value)


def test_a_refused_streamed_trace_can_still_be_read() -> None:
    replay = Replay(_old_streamed_trace())
    assert [s.span_name for s in replay.steps()][0] == "agent.shipping"
    assert replay.summary()


def _lookup_order(order_id: str) -> str:
    """Look an order up in the shipping system."""
    return "status: shipped"


def _responder() -> FunctionModel:
    calls = {"n": 0}

    def respond(messages: Any) -> Any:
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            return "", [{"name": "lookup_order", "arguments": {"order_id": "1042"}}]
        return "Shipped."

    return FunctionModel(respond)


def test_a_streamed_root_carries_the_same_blueprint_as_a_run(isolated_local_db: Path) -> None:
    otel.reset()
    try:
        agent = Agent(
            name="shipping",
            system_prompt="Use lookup_order to answer.",
            llm=_responder(),
            tools=[FunctionTool(name="lookup_order", fn=_lookup_order)],
        )
        ran = agent.run("Where is order 1042?")
        streamed = agent.stream("Where is order 1042?")
        otel.get_tracer_provider().force_flush()
        store = TraceStore.default()
        run_root = store.get_trace(ran.trace_id).spans[0].attributes
        stream_root = store.get_trace(streamed.trace_id).spans[0].attributes
    finally:
        otel.reset()
    assert stream_root.get("agent.streamed") is True
    for key in BLUEPRINT:
        assert stream_root.get(key) == run_root.get(key), key
    assert json.loads(stream_root["agent.tools"])[0]["name"] == "lookup_order"
    assert stream_root["agent.system_prompt"] == "Use lookup_order to answer."
    Replay.load(streamed.trace_id).fork_at(0)  # not refused
