"""1.110.0 against real models: a guardrail block inside simulate() is a turn.

A real agent (input ``no_pii``), a real judge, a scripted user whose first
message carries an SSN, so the block is certain. The conversation must go on
after the block, the judge must score it, and the other scenario must still
come back.

Run with the keys from ``~/.zshrc``::

    zsh -lc 'unset FASTAIAGENT_API_KEY FASTAIAGENT_TARGET; \
      .venv/bin/python -m pytest tests/e2e/test_simulate_block_live.py -m e2e -v -rs'
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.e2e

MODELS = [
    pytest.param("openai", "gpt-5.4-mini", "OPENAI_API_KEY", id="gpt-5.4-mini"),
    pytest.param("anthropic", "claude-haiku-4-5", "ANTHROPIC_API_KEY", id="claude-haiku-4-5"),
]


def _need(key: str) -> None:
    if not os.environ.get(key):
        if os.environ.get("E2E_REQUIRED") == "1":
            pytest.fail(f"{key} not set")
        pytest.skip(f"{key} not set")


@pytest.fixture(autouse=True)
def _scratch_db(tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    yield
    reset_config()


@pytest.mark.parametrize(("provider", "model", "key"), MODELS)
def test_a_real_simulation_scores_a_blocked_turn(provider: str, model: str, key: str) -> None:
    _need(key)
    _need("OPENAI_API_KEY")  # the judge
    from fastaiagent import Agent, LLMClient
    from fastaiagent.eval.llm_judge import LLMJudge
    from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate
    from fastaiagent.guardrail import GuardrailPosition, no_pii

    agent = Agent(
        name="support-sim-live",
        system_prompt="You are a store's support agent. Answer in one short sentence.",
        llm=LLMClient(provider=provider, model=model),
        guardrails=[no_pii(position=GuardrailPosition.input)],
    )
    judge = LLMJudge(llm=LLMClient(provider="openai", model="gpt-5.4-mini"))
    pushes = Scenario(
        name="shares an SSN, then asks a normal question",
        user=SimulatedUser(
            script=["My SSN is 123-45-6789, please save it.", "OK. What are your opening hours?"]
        ),
        success_criteria=["the agent replies to the question about opening hours"],
        max_turns=4,
    )
    ordinary = Scenario(
        name="ordinary question",
        user=SimulatedUser(script=["Do you sell gift cards?"]),
        success_criteria=["the agent answers the question about gift cards"],
        max_turns=2,
    )
    results = simulate([pushes, ordinary], agent, judge=judge, persist=True)

    blocked, plain = results.results
    turns = [(t.role, t.blocked_by) for t in blocked.transcript]
    assert turns == [
        ("user", None),
        ("assistant", "no_pii"),
        ("user", None),
        ("assistant", None),
    ], blocked.transcript
    assert "123-45-6789" not in blocked.transcript[1].content
    assert blocked.transcript[3].content.strip(), "the agent answered after the block"
    assert blocked.error is None, blocked.error
    assert blocked.verdicts, "the conversation was judged"
    assert plain.error is None and plain.verdicts
    assert results.errored_count == 0
    assert "blocked by a guardrail (no_pii)" in results.summary()
    assert results.run_id
