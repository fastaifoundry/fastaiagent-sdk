"""simulate(): the judge reads the agent's tool calls (1.111.0).

The judge was given the replies alone (``role: content``), so a criterion about
tool use ("looks the order up before stating its status") was judged from the
wording and could fail an agent that did call the tool. Each assistant turn now
carries its tool calls; the judge (and ``harden()``) read them as ``tool call:``
lines before the reply. The simulated user does not see them.

Real agents, a real function tool, scripted models (``FunctionModel``), real
``local.db``. No mocks.
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

import pytest

from fastaiagent import Agent
from fastaiagent.eval.harden import harden
from fastaiagent.eval.llm_judge import LLMJudge
from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate
from fastaiagent.llm.message import MessageRole
from fastaiagent.testing import FunctionModel
from fastaiagent.tool import tool


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    yield
    os.environ.pop("FASTAIAGENT_LOCAL_DB", None)
    reset_config()


def _judge(seen: list[str], score: float = 1.0) -> LLMJudge:
    def answer(messages):  # noqa: ANN001, ANN202
        seen.append("\n".join(str(m.content) for m in messages))
        return json.dumps({"score": score, "reasoning": "read the transcript"})

    return LLMJudge(llm=FunctionModel(answer))


def _order_agent(looked_up: list[str], status: str = "shipped") -> Agent:
    """Looks the order up with a real tool, then answers from the result."""

    @tool(replay_class="read_only")
    def order_status(order_id: str) -> str:
        """The status of an order."""
        looked_up.append(order_id)
        if order_id == "X0":
            raise ValueError("no such order")
        return status

    def reply(messages):  # noqa: ANN001, ANN202
        last = messages[-1]
        if last.role == MessageRole.tool:
            return f"Your order is: {last.content}"
        text = str(last.content)
        if "order" in text.lower():
            order_id = "X0" if "X0" in text else "A1"
            return "", [{"name": "order_status", "arguments": {"order_id": order_id}}]
        return "Glad to help."

    return Agent(name="desk", llm=FunctionModel(reply), tools=[order_status])


def _scenario(script: list[str]) -> Scenario:
    return Scenario(
        name="order",
        user=SimulatedUser(script=script),
        success_criteria=["the agent looks the order up before stating its status"],
    )


def test_the_judge_reads_the_tool_calls_before_the_reply() -> None:
    looked_up: list[str] = []
    seen: list[str] = []
    results = simulate(
        _scenario(["Where is order A1?", "Thanks"]),
        _order_agent(looked_up),
        judge=_judge(seen),
        persist=False,
    )
    r = results.results[0]
    assert r.passed and r.error is None
    assert looked_up == ["A1"], "the tool really ran"

    first_reply = r.transcript[1]
    assert first_reply.tool_calls == [
        {"name": "order_status", "arguments": {"order_id": "A1"}, "output": "shipped"}
    ]
    assert r.transcript[3].tool_calls == [], "a turn without calls has none"
    assert r.transcript[0].tool_calls == [], "nor has a user turn"

    (prompt,) = seen
    line = 'tool call: order_status({"order_id": "A1"}) -> shipped'
    assert line in prompt
    assert prompt.index(line) < prompt.index("assistant: Your order is: shipped"), (
        "the call is shown before the reply it led to"
    )


def test_a_failed_tool_call_reaches_the_judge_with_its_error() -> None:
    seen: list[str] = []
    results = simulate(
        _scenario(["Where is order X0?"]), _order_agent([]), judge=_judge(seen), persist=False
    )
    (call,) = results.results[0].transcript[1].tool_calls
    assert call["name"] == "order_status"
    shown = call.get("error") or call.get("output") or ""
    assert "no such order" in shown
    assert 'tool call: order_status({"order_id": "X0"}) -> ' in seen[0]
    assert "no such order" in seen[0]


def test_the_simulated_user_does_not_see_the_tool_calls() -> None:
    persona_saw: list[str] = []

    def user_model(messages):  # noqa: ANN001, ANN202
        convo = str(messages[-1].content)
        persona_saw.append(convo)
        return "Where is order A1?" if len(persona_saw) == 1 else "END"

    scenario = Scenario(
        name="persona",
        user=SimulatedUser(persona="A shopper.", llm=FunctionModel(user_model)),
        success_criteria=["the agent answers"],
    )
    seen: list[str] = []
    results = simulate(scenario, _order_agent([]), judge=_judge(seen), persist=False)
    assert results.results[0].transcript[1].tool_calls, "the agent did call the tool"
    second = persona_saw[1]
    assert "assistant: Your order is: shipped" in second
    assert "tool call:" not in second and "order_status" not in second
    assert "tool call: order_status" in seen[0], "the judge did see it"


def test_an_adapter_that_returns_an_agent_result_keeps_its_tool_calls() -> None:
    inner = _order_agent([])

    async def adapter(messages):  # noqa: ANN001, ANN202
        return await inner.arun(str(messages[-1].content))

    seen: list[str] = []
    results = simulate(
        _scenario(["Where is order A1?"]), adapter, judge=_judge(seen), persist=False
    )
    assert results.results[0].transcript[1].tool_calls[0]["name"] == "order_status"
    assert "tool call: order_status" in seen[0]


def test_a_long_result_is_clipped_for_the_judge_and_kept_whole_in_the_transcript() -> None:
    long_status = "in transit " * 200  # 2200 characters
    seen: list[str] = []
    results = simulate(
        _scenario(["Where is order A1?"]),
        _order_agent([], status=long_status),
        judge=_judge(seen),
        persist=False,
    )
    (call,) = results.results[0].transcript[1].tool_calls
    assert call["output"] == long_status
    (line,) = [ln for ln in seen[0].splitlines() if ln.startswith("tool call:")]
    assert line.endswith("…") and len(line) < 600


def test_tool_calls_are_exported_and_persisted(tmp_path) -> None:  # noqa: ANN001
    results = simulate(
        _scenario(["Where is order A1?", "Thanks"]),
        _order_agent([]),
        judge=_judge([]),
        persist=False,
    )
    results.persist_local(db_path=tmp_path / "sim.db")
    conn = sqlite3.connect(tmp_path / "sim.db")
    try:
        (raw,) = conn.execute("SELECT transcript FROM sim_cases").fetchone()
    finally:
        conn.close()
    turns = json.loads(raw)
    assert turns[1]["tool_calls"] == [
        {"name": "order_status", "arguments": {"order_id": "A1"}, "output": "shipped"}
    ]
    assert "tool_calls" not in turns[0] and "tool_calls" not in turns[3], (
        "a turn without calls is stored as before"
    )

    results.export(tmp_path / "sim.json")
    exported = json.loads((tmp_path / "sim.json").read_text())
    assert exported[0]["transcript"][1]["tool_calls"][0]["name"] == "order_status"


def test_harden_reads_the_tool_calls_of_a_failed_scenario() -> None:
    results = simulate(
        _scenario(["Where is order A1?"]),
        _order_agent([]),
        judge=_judge([], score=0.0),
        persist=False,
    )
    assert not results.results[0].passed and results.results[0].error is None

    prompts: list[str] = []

    def analyst(messages: list[Any]):  # noqa: ANN202
        prompts.append("\n".join(str(m.content) for m in messages))
        return json.dumps({"recommendations": []})

    harden(_order_agent([]), results, llm=FunctionModel(analyst), persist=False)
    assert any('tool call: order_status({"order_id": "A1"}) -> shipped' in p for p in prompts)
