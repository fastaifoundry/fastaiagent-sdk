"""harden() analyses only what was judged, and says what it left out (1.109.0).

A simulated scenario that was not judged (the judge could not answer, the agent paused,
no conversation happened) has ``passed=False`` and an ``error``. harden() handed it to the
analysis model as "FAILED. Unmet/violated criteria", so the model proposed fixes for an
agent nobody had checked, and a run where nothing could be judged produced a report that
read like a clean one. ``evaluate()`` results already left errored checks out, silently.

Each case drives real ``simulate()`` / ``evaluate()`` runs with the SDK's scripted models
(no mocks) across both entry points (``harden`` / ``aharden``), both result kinds, and the
saved copy the Local UI reads.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent, Scenario, SimulatedUser, simulate
from fastaiagent.chain.interrupt import interrupt
from fastaiagent.eval import LLMJudge, Scorer, ScorerResult, aharden, evaluate, harden
from fastaiagent.eval.simulate import SimulationResults
from fastaiagent.testing import FunctionModel
from fastaiagent.tool import tool

REPLY = '{"recommendations": [{"target": "instructions", "recommendation": "state the window"}]}'


@tool()
def hold(order: str) -> str:
    """Wait for a person to approve."""
    interrupt(reason="needs approval", context={"order": order})
    return "approved"


def _agent() -> Agent:
    def respond(messages: list[Any]) -> Any:
        last = messages[-1]
        if last.role.value == "tool":
            return "done"
        if "pause me" in str(last.content):
            return "", [{"name": "hold", "arguments": {"order": "o1"}}]
        return "Returns are accepted within 30 days."

    return Agent(name="support", llm=FunctionModel(respond), tools=[hold])


def _judge() -> LLMJudge:
    def verdict(messages: list[Any]) -> str:
        # The whole exchange: the judge's one retry is a short follow-up without the criterion.
        text = " ".join(str(m.content) for m in messages)
        if "UNANSWERABLE" in text:
            return "no verdict in this reply"
        return json.dumps({"score": 0 if "MUST-FAIL" in text else 1, "reasoning": "scripted"})

    return LLMJudge(llm=FunctionModel(verdict))


def _scenarios() -> list[Scenario]:
    def one(name: str, script: list[str], criterion: str) -> Scenario:
        return Scenario(name=name, user=SimulatedUser(script=script), success_criteria=[criterion])

    return [
        one("judged-fail", ["return window?"], "MUST-FAIL the agent offers a discount"),
        one("judged-pass", ["return window?"], "states the window"),
        one("judge-down", ["return window?"], "UNANSWERABLE states the window"),
        one("paused", ["pause me"], "states the window"),
        one("silent", [], "states the window"),
    ]


def _simulated(*, persist: bool = False) -> SimulationResults:
    results = simulate(_scenarios(), _agent(), judge=_judge(), persist=persist)
    by_name = {r.scenario_name: r for r in results.results}
    # The run is what the test assumes: one judged failure, three not judged.
    assert by_name["judged-fail"].error is None and not by_name["judged-fail"].passed
    assert by_name["judged-pass"].passed
    for name in ("judge-down", "paused", "silent"):
        assert by_name[name].error, name
    assert results.errored_count == 3
    return results


def _recording(seen: list[str]) -> FunctionModel:
    def respond(messages: list[Any]) -> str:
        seen.append(str(messages[-1].content))
        return REPLY

    return FunctionModel(respond)


def _never_called() -> FunctionModel:
    def respond(messages: list[Any]) -> str:
        raise AssertionError("the analysis model was called with nothing judged to analyse")

    return FunctionModel(respond)


def _harden(entry: str, agent: Any, results: Any, **kwargs: Any) -> Any:
    if entry == "aharden":
        return asyncio.run(aharden(agent, results, **kwargs))
    return harden(agent, results, **kwargs)


ENTRIES = ["harden", "aharden"]


# ── simulations ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("entry", ENTRIES)
def test_only_judged_failures_reach_the_model(entry: str) -> None:
    seen: list[str] = []
    report = _harden(entry, _agent(), _simulated(), llm=_recording(seen), persist=False)

    assert report.failure_count == 1
    assert report.not_judged == 3
    assert len(seen) == 1
    assert "Scenario 'judged-fail' FAILED" in seen[0]
    for name in ("judge-down", "paused", "silent", "judged-pass"):
        assert f"'{name}'" not in seen[0], name
    assert [r.recommendation for r in report.recommendations] == ["state the window"]
    assert "3 case(s) could not be judged and were left out" in report.summary()
    assert report.to_dict()["not_judged"] == 3


@pytest.mark.parametrize("entry", ENTRIES)
def test_nothing_judged_is_not_reported_as_nothing_failed(entry: str) -> None:
    results = _simulated()
    unjudged = SimulationResults([r for r in results.results if r.error])

    report = _harden(entry, _agent(), unjudged, llm=_never_called(), persist=False)

    assert report.failure_count == 0 and report.not_judged == 3
    assert report.recommendations == []
    summary = report.summary()
    assert "Nothing was analysed." in summary
    assert "no failures" not in summary


def test_a_run_with_nothing_left_out_reads_as_before() -> None:
    results = _simulated()
    judged = SimulationResults([r for r in results.results if not r.error])
    report = harden(_agent(), judged, llm=_recording([]), persist=False)
    assert report.failure_count == 1 and report.not_judged == 0
    assert "could not be judged" not in report.summary()


# ── eval runs ────────────────────────────────────────────────────────────────


@Scorer.code("window")
def window(input: str, output: str, expected: str | None = None) -> Any:
    if "judge down" in input:
        return ScorerResult.error("judge unavailable")
    return "30 days" in output


def _evaluated(*, persist: bool = False) -> Any:
    def agent_fn(text: str) -> str:
        if "crash" in text:
            raise RuntimeError("provider down")
        return "30 days" if "good" in text else "no idea"

    cases = [
        {"input": "good question"},
        {"input": "bad question"},
        {"input": "judge down question"},
        {"input": "crash question"},
    ]
    return evaluate(agent_fn, cases, scorers=[window], persist=persist)


@pytest.mark.parametrize("entry", ENTRIES)
def test_eval_cases_that_could_not_run_are_counted(entry: str) -> None:
    seen: list[str] = []
    report = _harden(entry, _agent(), _evaluated(), llm=_recording(seen), persist=False)

    assert report.failure_count == 1
    assert report.not_judged == 2  # the scorer that errored, the agent that raised
    assert "bad question" in seen[0]
    assert "judge down" not in seen[0] and "crash" not in seen[0]


# ── the saved copy the Local UI reads ────────────────────────────────────────


def _saved_hardening(db: Path, table: str, run_id: str) -> dict[str, Any]:
    from fastaiagent.ui.db import init_local_db

    conn = init_local_db(db)
    try:
        row = conn.fetchone(f"SELECT metadata FROM {table} WHERE run_id = ?", (run_id,))
    finally:
        conn.close()
    assert row is not None
    return json.loads(row["metadata"])["hardening"]


def test_the_saved_simulation_report_carries_the_count(isolated_local_db: Path) -> None:
    results = _simulated(persist=True)
    assert results.run_id
    harden(_agent(), results, llm=_recording([]))
    saved = _saved_hardening(isolated_local_db, "sim_runs", results.run_id)
    assert saved["failure_count"] == 1 and saved["not_judged"] == 3


def test_the_saved_eval_report_carries_the_count(isolated_local_db: Path) -> None:
    results = _evaluated(persist=True)
    assert results.run_id
    harden(_agent(), results, llm=_recording([]))
    saved = _saved_hardening(isolated_local_db, "eval_runs", results.run_id)
    assert saved["failure_count"] == 1 and saved["not_judged"] == 2
