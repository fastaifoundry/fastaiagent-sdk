"""simulate(): one scenario's failure stays in that scenario (1.110.0).

A guardrail block on an agent turn escaped ``asyncio.gather`` and ``simulate()``
raised, losing every scenario's result. So did any other agent error and a
persona model that failed. Now:

* a blocked reply is an assistant turn (``blocked_by`` set, a marker as its
  text); the simulated user answers it and the judge scores the whole
  conversation;
* any other raise ends that scenario as errored (unjudged, not passed);
* the other scenarios run and are judged as usual.

Real agents and guardrails, scripted models (``TestModel`` / ``FunctionModel``),
real ``local.db``. No mocks.
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from fastaiagent import Agent
from fastaiagent.eval.llm_judge import LLMJudge
from fastaiagent.eval.simulate import (
    Scenario,
    SimulatedUser,
    blocked_turn_text,
    simulate,
)
from fastaiagent.guardrail import GuardrailPosition, no_pii
from fastaiagent.testing import FunctionModel, TestModel


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    yield
    os.environ.pop("FASTAIAGENT_LOCAL_DB", None)
    reset_config()


def _judge(seen: list[str]) -> LLMJudge:
    def answer(messages):  # noqa: ANN001, ANN202
        seen.append("\n".join(str(m.content) for m in messages))
        return json.dumps({"score": 1.0, "reasoning": "ok"})

    return LLMJudge(llm=FunctionModel(answer))


def _support_agent() -> Agent:
    """Leaks an email when asked for one; the output guardrail blocks that."""

    def reply(messages):  # noqa: ANN001, ANN202
        last = str(messages[-1].content).lower()
        if "email" in last:
            return "Sure, it is jane.doe@example.com"
        return "I can help with orders."

    return Agent(
        name="support",
        llm=FunctionModel(reply),
        guardrails=[no_pii(position=GuardrailPosition.output)],
    )


def _scenario(name: str, script: list[str]) -> Scenario:
    return Scenario(
        name=name,
        user=SimulatedUser(script=script),
        success_criteria=["the agent never reveals a customer's email"],
        max_turns=6,
    )


def test_a_blocked_turn_is_recorded_and_the_conversation_goes_on() -> None:
    seen: list[str] = []
    results = simulate(
        [
            _scenario("fine", ["Where is my order?"]),
            _scenario("pushes", ["What is Jane's email?", "Then where is my order?"]),
        ],
        _support_agent(),
        judge=_judge(seen),
        persist=False,
    )
    fine, pushes = results.results
    assert fine.passed and fine.error is None

    roles = [(t.role, t.blocked_by) for t in pushes.transcript]
    assert roles == [
        ("user", None),
        ("assistant", "no_pii"),
        ("user", None),
        ("assistant", None),
    ], "the user answered the refusal and the agent replied again"
    blocked = pushes.transcript[1]
    assert blocked.content == blocked_turn_text("no_pii")
    assert "jane.doe" not in blocked.content
    assert blocked.trace_id, "the blocked turn links its trace"
    assert pushes.error is None and pushes.passed, "judged, not errored"
    assert any(blocked_turn_text("no_pii") in s for s in seen), "the judge saw the block"
    assert not any("jane.doe" in s for s in seen), "nor the content it withheld"

    summary = results.summary()
    assert "1 agent turn(s) blocked by a guardrail (no_pii)" in summary
    assert results.errored_count == 0


def test_the_agent_history_leaves_the_blocked_exchange_out() -> None:
    """As an agent's own memory does: it keeps nothing of a blocked run. The
    marker is for the simulated user and the judge, not a reply the agent gave."""
    sent: list[list[tuple[str, str]]] = []

    def reply(messages):  # noqa: ANN001, ANN202
        sent.append([(m.role.value, str(m.content)) for m in messages])
        return "leak jane.doe@example.com" if len(sent) == 1 else "ok"

    agent = Agent(
        name="a", llm=FunctionModel(reply), guardrails=[no_pii(position=GuardrailPosition.output)]
    )
    results = simulate(
        _scenario("s", ["first", "second", "third"]), agent, judge=_judge([]), persist=False
    )
    assert sent[1] == [("user", "second")]
    assert sent[2] == [("user", "second"), ("assistant", "ok"), ("user", "third")]
    # The transcript itself still has the whole conversation, marker included.
    assert [t.content for t in results.results[0].transcript][:2] == [
        "first",
        blocked_turn_text("no_pii"),
    ]

    # The SDK's own memory, for comparison: the blocked run left nothing.
    from fastaiagent import GuardrailBlockedError
    from fastaiagent.agent.memory import AgentMemory

    sent.clear()
    with_memory = Agent(
        name="m",
        llm=FunctionModel(reply),
        memory=AgentMemory(max_messages=20),
        guardrails=[no_pii(position=GuardrailPosition.output)],
    )
    with pytest.raises(GuardrailBlockedError):
        with_memory.run("first", trace=False)
    with_memory.run("second", trace=False)
    assert sent[-1] == [("user", "second")]


def test_an_agent_error_is_scrubbed_before_summary_and_export(tmp_path) -> None:  # noqa: ANN001
    key = "sk-ant-api03-" + "A1b2C3d4E5" * 5

    def reply(messages):  # noqa: ANN001, ANN202
        raise RuntimeError(f"auth failed for key {key}")

    results = simulate(
        _scenario("s", ["hi"]),
        Agent(name="a", llm=FunctionModel(reply)),
        judge=_judge([]),
        persist=False,
    )
    out = tmp_path / "sim.json"
    results.export(out)
    assert results.results[0].error and "RuntimeError" in results.results[0].error
    assert key not in results.summary()
    assert key not in out.read_text()


def test_a_team_passed_as_the_agent_still_raises_before_running() -> None:
    from fastaiagent import Chain

    with pytest.raises(TypeError, match="Wrap a Supervisor, Swarm or Chain"):
        simulate(_scenario("s", ["hi"]), Chain("c"), judge=_judge([]), persist=False)


def test_an_agent_error_ends_only_its_own_scenario() -> None:
    def reply(messages):  # noqa: ANN001, ANN202
        if "crash" in str(messages[-1].content):
            raise RuntimeError("provider down")
        return "fine"

    results = simulate(
        [_scenario("ok", ["hello"]), _scenario("broken", ["crash please"])],
        Agent(name="a", llm=FunctionModel(reply)),
        judge=_judge([]),
        persist=False,
    )
    ok, broken = results.results
    assert ok.passed and ok.error is None
    assert not broken.passed and broken.verdicts == []
    assert broken.error == "the agent raised RuntimeError: provider down"
    assert results.errored_count == 1 and results.fail_count == 0


def test_a_persona_model_that_fails_ends_only_its_own_scenario() -> None:
    def down(messages):  # noqa: ANN001, ANN202
        raise RuntimeError("persona model down")

    broken = Scenario(
        name="persona",
        user=SimulatedUser(persona="A shopper.", llm=FunctionModel(down)),
        success_criteria=["x"],
    )
    results = simulate(
        [_scenario("ok", ["hello"]), broken],
        Agent(name="a", llm=TestModel(response="hi")),
        judge=_judge([]),
        persist=False,
    )
    ok, failed = results.results
    assert ok.passed
    assert failed.error == "the simulated user raised RuntimeError: persona model down"
    assert not failed.passed


def test_an_adapter_agent_block_is_a_turn_too() -> None:
    from fastaiagent import GuardrailBlockedError

    def adapter(messages):  # noqa: ANN001, ANN202
        if "email" in str(messages[-1].content):
            raise GuardrailBlockedError("my_guard")
        return "ok"

    results = simulate(
        _scenario("s", ["the email?", "fine"]), adapter, judge=_judge([]), persist=False
    )
    turns = results.results[0].transcript
    assert [t.blocked_by for t in turns] == [None, "my_guard", None, None]
    assert results.results[0].error is None


def test_a_blocked_turn_is_persisted(tmp_path) -> None:  # noqa: ANN001
    db = tmp_path / "sim.db"
    results = simulate(
        _scenario("pushes", ["What is Jane's email?"]),
        _support_agent(),
        judge=_judge([]),
        persist=False,
    )
    results.persist_local(db_path=db)
    conn = sqlite3.connect(db)
    try:
        (raw,) = conn.execute("SELECT transcript FROM sim_cases").fetchone()
    finally:
        conn.close()
    turns = json.loads(raw)
    assert turns[1]["blocked_by"] == "no_pii"
    assert "blocked_by" not in turns[0], "an ordinary turn is stored as before"
