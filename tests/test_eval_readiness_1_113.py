"""1.113.0: what evals need to decide whether an agent or a chain succeeds.

From the 2026-12-18 skill check (claude_files/eval_skill_check_2026-12-18.md):
every assistant that built a readiness eval had to hand-build four things the
SDK lacked. These tests pin each one, plus a sweep across the axes they cross:

* K-1 tool results reach scorers and the judge (``actual_tool_calls[*].output``,
  ``LLMJudge(include_tool_calls=, context=)``);
* K-2 ``evaluate(..., repeats=N)``, ``case_pass_rates()``, ``cases.pass_all_runs``;
* K-3 a ``ChainResult`` in ``evaluate()`` (text, node tool calls, route,
  ``route_match``), and a clear error for ``chain.execute("text")``;
* K-4 ``calibrate_judge`` and ``gate(..., calibration=)``.

Real SDK objects throughout; models are the SDK's own scripted ``TestModel`` /
``FunctionModel``. No mocks.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from typing import Any

import pytest

from fastaiagent import Agent, Chain, Supervisor, Worker, tool
from fastaiagent.eval import (
    CalibrationReport,
    GEval,
    LLMJudge,
    RouteMatch,
    Scorer,
    ToolCallCorrectness,
    ToolUsageAccuracy,
    calibrate_judge,
    evaluate,
    gate,
)
from fastaiagent.eval._scoring import trajectory_facts
from fastaiagent.testing import FunctionModel, TestModel

pytest_plugins = ["pytester"]

ORDERS = {"A1001": "shipped, carrier UPS", "A1002": "processing"}


@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up an order by id."""
    if order_id == "BOOM":
        raise RuntimeError("order service down")
    return ORDERS.get(order_id.upper(), f"No order {order_id}.")


def _looks_up(order_id: str) -> Any:
    """A model that calls order_status(order_id), then repeats what it returned."""

    def model(messages: Any) -> Any:
        last = messages[-1]
        if last.role.value == "tool":
            return f"Order {order_id}: {last.content}"
        return "", [{"name": "order_status", "arguments": {"order_id": order_id}}]

    return FunctionModel(model)


def _desk(order_id: str = "A1001") -> Agent:
    return Agent(name="desk", llm=_looks_up(order_id), tools=[order_status])


def _chain(route_word: str = "shipping") -> Chain:
    """classify -> shipping (has the order tool) | billing (the default edge)."""
    chain = Chain("desk-workflow", checkpoint_enabled=False)
    chain.add_node("classify", agent=Agent(name="classify", llm=TestModel(response=route_word)))
    chain.add_node("shipping", agent=_desk())
    chain.add_node(
        "billing", agent=Agent(name="billing", llm=TestModel(response="Refunds: 30 days."))
    )
    chain.connect("classify", "shipping", condition="{{node_results.classify.output}} == shipping")
    chain.connect("classify", "billing")
    return chain


class _RecordingJudge:
    """A scripted judge model that keeps every prompt it was sent."""

    def __init__(self, score: int = 1) -> None:
        self.prompts: list[str] = []
        self.score = score

    def __call__(self, messages: Any) -> str:
        self.prompts.append(str(messages[-1].content))
        return json.dumps({"score": self.score, "reasoning": "scripted"})


# --------------------------------------------------------------------------- #
# K-3: chains
# --------------------------------------------------------------------------- #


def test_chain_execute_with_a_string_says_what_to_pass() -> None:
    with pytest.raises(ValueError, match=r"takes the initial state as a dict.*\{'message': text\}"):
        _chain().execute("Where is A1001?")  # type: ignore[arg-type]


def test_a_chain_evaluates_end_to_end_with_a_dict_input() -> None:
    rows = [
        {
            "input": {"message": "Where is A1001?"},
            "expected": "UPS",
            "expected_trajectory": ["order_status"],
            "expected_route": ["classify", "shipping"],
        }
    ]
    results = evaluate(
        _chain().execute,
        rows,
        scorers=["contains", "route_match", ToolUsageAccuracy()],
        persist=False,
    )
    case = results.cases[0]
    assert case.error is None
    assert case.actual_output == "Order A1001: shipped, carrier UPS", "the text, not the node dict"
    outcomes = {k: v["outcome"] for k, v in case.per_scorer.items()}
    assert outcomes == {
        "contains": "passed",
        "route_match": "passed",
        "tool_usage_accuracy": "passed",
    }
    assert results.agent_name == "desk-workflow"


def test_route_match_catches_a_capitalised_label_taking_the_default_edge() -> None:
    """The defect the skill check found: ``== shipping`` is exact, so a
    classifier answering "Shipping" silently goes to billing."""
    rows = [{"input": {"message": "Where is A1001?"}, "expected_route": ["classify", "shipping"]}]
    results = evaluate(_chain("Shipping").execute, rows, scorers=["route_match"], persist=False)
    verdict = results.cases[0].per_scorer["route_match"]
    assert verdict["outcome"] == "failed"
    assert "Ran classify -> billing (expected classify -> shipping)" in verdict["reason"]


def test_route_match_with_one_node_id_checks_that_node_ran() -> None:
    m = RouteMatch()
    assert m.score("q", "a", actual_route=["classify", "billing"], expected_route="billing").passed
    assert not m.score("q", "a", actual_route=["classify"], expected_route="billing").passed


def test_a_judge_accepts_a_chain_state_input() -> None:
    """A dict input reached the judge's template renderer as a dict and raised."""
    judge_model = _RecordingJudge()
    rows = [{"input": {"message": "Where is A1001?"}}]
    results = evaluate(
        _chain().execute, rows, scorers=[LLMJudge(llm=FunctionModel(judge_model))], persist=False
    )
    assert results.cases[0].per_scorer["llm_judge"]["outcome"] == "passed"
    assert '{"message": "Where is A1001?"}' in judge_model.prompts[0]


def test_a_node_agent_is_reachable_and_sees_the_state_text() -> None:
    """For per-node evals: ``chain.nodes`` gives the agent, and an agent node is
    handed the state as text, which a node eval must reproduce."""
    seen: list[str] = []

    def classify(messages: Any) -> str:
        seen.append(str(messages[-1].content))
        return "billing"

    chain = Chain("x", checkpoint_enabled=False)
    chain.add_node("classify", agent=Agent(name="classify", llm=FunctionModel(classify)))
    chain.execute({"message": "hi"})
    node_agent = next(n.agent for n in chain.nodes if n.id == "classify")
    assert node_agent.name == "classify"
    assert seen == ["{'message': 'hi'}"]


def test_cli_eval_run_accepts_a_chain(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from fastaiagent.cli.main import app

    (tmp_path / "flow.py").write_text(
        "from fastaiagent import Agent, Chain\n"
        "from fastaiagent.testing import TestModel\n"
        "chain = Chain('flow', checkpoint_enabled=False)\n"
        "chain.add_node('a', agent=Agent(name='a', llm=TestModel(response='ok')))\n"
    )
    (tmp_path / "cases.jsonl").write_text(
        json.dumps({"input": {"message": "hi"}, "expected": "ok", "expected_route": ["a"]}) + "\n"
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "eval",
            "run",
            "--agent",
            "flow.py:chain",
            "--dataset",
            "cases.jsonl",
            "--scorers",
            "exact_match,route_match",
            "--fail-under",
            "cases.pass_rate=1.0",
            "--no-persist",
        ],
    )
    assert result.exit_code == 0, result.output


# --------------------------------------------------------------------------- #
# K-1: tool results reach scorers and the judge
# --------------------------------------------------------------------------- #


def test_actual_tool_calls_carry_the_tool_result_or_error() -> None:
    ok = _desk("A1001").run("Where is A1001?")
    failed = _desk("BOOM").run("Where is BOOM?")
    assert trajectory_facts(ok)["actual_tool_calls"] == [
        {
            "name": "order_status",
            "arguments": {"order_id": "A1001"},
            "output": "shipped, carrier UPS",
        }
    ]
    [call] = trajectory_facts(failed)["actual_tool_calls"]
    assert "order service down" in call["error"] and "output" not in call


def test_tool_call_correctness_verdict_ignores_the_new_output_key() -> None:
    rows = [
        {
            "input": "Where is A1001?",
            "expected_tool_calls": [{"name": "order_status", "arguments": {"order_id": "A1001"}}],
        }
    ]
    results = evaluate(_desk().run, rows, scorers=[ToolCallCorrectness()], persist=False)
    assert results.cases[0].per_scorer["tool_call_correctness"]["outcome"] == "passed"


@pytest.mark.parametrize("geval", [False, True], ids=["single-call", "g-eval"])
def test_judge_sees_tool_results_and_context_when_asked(geval: bool) -> None:
    judge_model = _RecordingJudge()
    kw: dict[str, Any] = {
        "llm": FunctionModel(judge_model),
        "include_tool_calls": True,
        "context": "Refunds: within 30 days of delivery, unworn items only.",
    }
    judge = GEval(name="j", evaluation_steps=["Check facts."], **kw) if geval else LLMJudge(**kw)
    evaluate(_desk().run, [{"input": "Where is A1001?"}], scorers=[judge], persist=False)
    prompt = judge_model.prompts[-1]
    assert 'tool call: order_status({"order_id": "A1001"}) -> shipped, carrier UPS' in prompt
    assert "Refunds: within 30 days of delivery" in prompt
    if not geval:  # the blocks lead; the template's reply format stays last
        assert prompt.index("Refunds:") < prompt.index("Actual Output:")
        assert prompt.rstrip().endswith("Score should be between 0 and 1.")


def test_judge_without_the_option_does_not_see_tool_results() -> None:
    judge_model = _RecordingJudge()
    evaluate(
        _desk().run,
        [{"input": "Where is A1001?"}],
        scorers=[LLMJudge(llm=FunctionModel(judge_model))],
        persist=False,
    )
    assert "tool call:" not in judge_model.prompts[-1]


def test_judge_asked_for_tool_calls_with_no_record_could_not_run() -> None:
    """A plain-string agent has no tool-call record: judging the reply alone is
    the blind spot the option closes, so it is errored, never a verdict."""
    judge_model = _RecordingJudge()
    results = evaluate(
        lambda text: "Order A1001 shipped.",
        [{"input": "Where is A1001?"}],
        scorers=[LLMJudge(llm=FunctionModel(judge_model), include_tool_calls=True)],
        persist=False,
    )
    verdict = results.cases[0].per_scorer["llm_judge"]
    assert verdict["outcome"] == "errored" and "no tool-call record" in verdict["reason"]
    assert judge_model.prompts == [], "the judge must not be asked"


def test_an_agent_that_made_no_calls_is_shown_as_such() -> None:
    judge_model = _RecordingJudge()
    agent = Agent(name="talker", llm=TestModel(response="We ship to Canada."))
    evaluate(
        agent.run,
        [{"input": "Do you ship to Canada?"}],
        scorers=[LLMJudge(llm=FunctionModel(judge_model), include_tool_calls=True)],
        persist=False,
    )
    assert "(the agent made no tool calls)" in judge_model.prompts[-1]


def test_template_placeholders_place_the_blocks_and_are_not_rescanned() -> None:
    judge_model = _RecordingJudge()
    judge = LLMJudge(
        llm=FunctionModel(judge_model),
        include_tool_calls=True,
        context="POLICY",
        prompt_template="C:{context}\nT:{tool_calls}\nI:{input}\nO:{output}\nJSON please",
    )
    calls = [{"name": "lookup", "arguments": {}, "output": "result says {input}"}]
    judge.score(input="Q", output="A", actual_tool_calls=calls)
    prompt = judge_model.prompts[-1]
    assert prompt.startswith("C:POLICY\nT:tool call: lookup({}) -> result says {input}\nI:Q\nO:A")


# --------------------------------------------------------------------------- #
# K-2: repeats
# --------------------------------------------------------------------------- #


def _flaky(pattern: list[str]) -> Any:
    """An agent whose answers cycle through ``pattern``, one per call."""
    calls = {"n": 0}

    def answer(text: str) -> str:
        out = pattern[calls["n"] % len(pattern)]
        calls["n"] += 1
        return out

    return answer


def test_repeats_run_every_row_n_times_and_rate_each_row() -> None:
    rows = [{"input": "q1", "expected": "yes"}, {"input": "q2", "expected": "yes"}]

    def agent(text: str) -> str:  # q1 always right; q2 right 1 time in 3
        if text == "q1":
            return "yes"
        agent.q2 = getattr(agent, "q2", 0) + 1  # type: ignore[attr-defined]
        return "yes" if agent.q2 == 2 else "no"  # type: ignore[attr-defined]

    results = evaluate(
        agent, rows, scorers=["exact_match"], repeats=3, concurrency=1, persist=False
    )
    assert results.repeats == 3 and len(results.cases) == 6
    assert [(c.repeat, c.row) for c in results.cases] == [
        (0, 0),
        (0, 1),
        (1, 0),
        (1, 1),
        (2, 0),
        (2, 1),
    ]
    assert results.case_pass_rates() == [1.0, pytest.approx(1 / 3)]
    assert results.pass_all_runs_rate == 0.5
    assert "1/2 judged rows passed every run" in results.summary()
    # one run's case pass rate looks fine; the per-row bar does not
    report = gate(results, fail_under=["cases.pass_all_runs=1.0"])
    assert report.outcome == "failed"
    assert gate(results, fail_under=["cases.pass_rate=0.6"]).outcome == "passed"


def test_an_errored_repeat_is_left_out_of_the_row_rate() -> None:
    calls = {"n": 0}

    def agent(text: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("503 overloaded")
        return "yes"

    results = evaluate(
        agent,
        [{"input": "q", "expected": "yes"}],
        scorers=["exact_match"],
        repeats=3,
        concurrency=1,
        persist=False,
    )
    assert results.case_pass_rates() == [1.0]
    assert results.errored_count == 1
    assert (
        gate(results, fail_under=["cases.pass_all_runs=1.0"], max_error_rate=0.5).outcome
        == "passed"
    )
    assert (
        gate(results, fail_under=["cases.pass_all_runs=1.0"], max_error_rate=0.1).outcome
        == "invalid"
    )


def test_a_row_never_judged_has_no_rate() -> None:
    results = evaluate(
        lambda t: "x", [{"input": "q"}], scorers=["exact_match"], repeats=2, persist=False
    )
    assert results.case_pass_rates() == [None]
    assert results.pass_all_runs_rate is None


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_repeats_must_be_a_positive_whole_number(bad: Any) -> None:
    from fastaiagent._internal.errors import EvalError

    with pytest.raises(EvalError, match="repeats"):
        evaluate(lambda t: "x", [{"input": "q"}], repeats=bad, persist=False)


def test_pass_all_runs_is_a_cases_metric_only() -> None:
    from fastaiagent._internal.errors import EvalError

    results = evaluate(lambda t: "x", [{"input": "q", "expected": "x"}], persist=False)
    assert gate(results, fail_under=["cases.pass_all_runs=1.0"]).outcome == "passed"
    with pytest.raises(EvalError, match="per dataset row"):
        gate(results, fail_under=["exact_match.pass_all_runs=1.0"])


def test_repeats_run_side_by_side() -> None:
    async def slow(text: str) -> str:
        await asyncio.sleep(0.3)
        return "x"

    started = time.monotonic()
    evaluate(slow, [{"input": "q", "expected": "x"}], repeats=4, concurrency=4, persist=False)
    assert time.monotonic() - started < 0.9, "the repeats ran one after another"


def test_a_repeated_run_is_stored_once_and_the_plane_payload_keeps_its_shape(tmp_path) -> None:
    from fastaiagent.eval.platform_export import EvalCasePayload, EvalRunPayload

    db = tmp_path / "local.db"
    results = evaluate(
        _flaky(["a", "b"]),
        [{"input": "q", "expected": "a"}],
        scorers=["exact_match"],
        repeats=2,
        concurrency=1,
        persist=False,
    )
    run_id = results.persist_local(db_path=db)
    conn = sqlite3.connect(db)
    try:
        (meta,) = conn.execute(
            "SELECT metadata FROM eval_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        ordinals = [r[0] for r in conn.execute("SELECT ordinal FROM eval_cases ORDER BY ordinal")]
    finally:
        conn.close()
    assert json.loads(meta)["repeats"] == 2
    assert ordinals == [0, 1]
    # No new wire keys: a repeated run is more cases of the same shape.
    assert (
        "repeat" not in EvalCasePayload.model_fields and "row" not in EvalCasePayload.model_fields
    )
    assert "repeats" not in EvalRunPayload.model_fields


def test_cli_eval_run_repeats(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from fastaiagent.cli.main import app

    (tmp_path / "bot.py").write_text(
        "from fastaiagent import Agent\n"
        "from fastaiagent.testing import TestModel\n"
        "agent = Agent(name='bot', llm=TestModel(response=['yes', 'no']))\n"
    )
    (tmp_path / "cases.jsonl").write_text(json.dumps({"input": "q", "expected": "yes"}) + "\n")
    monkeypatch.chdir(tmp_path)
    args = [
        "eval",
        "run",
        "--agent",
        "bot.py:agent",
        "--dataset",
        "cases.jsonl",
        "--repeats",
        "2",
        "--concurrency",
        "1",
        "--no-persist",
        "--json",
        "r.json",
    ]
    result = CliRunner().invoke(app, [*args, "--fail-under", "cases.pass_all_runs=1.0"])
    assert result.exit_code == 1, result.output
    report = json.loads((tmp_path / "r.json").read_text())
    assert report["repeats"] == 2 and report["case_pass_rates"] == [0.5]


_PLUGIN_SUITE = """
import os
os.environ["FASTAIAGENT_LOCAL_DB"] = r"{db}"
from fastaiagent._internal.config import reset_config
reset_config()

from fastaiagent import Agent
from fastaiagent.eval import case
from fastaiagent.testing import TestModel

steady = Agent(name="steady", llm=TestModel(response="yes"))
flaky = Agent(name="flaky", llm=TestModel(response=["yes", "no", "yes"]))

@case(input="q", expected="yes")
def test_steady(evaluate_one):
    evaluate_one(steady.run, scorers=["exact_match"])

@case(input="q", expected="yes")
def test_flaky(evaluate_one):
    evaluate_one(flaky.run, scorers=["exact_match"])
"""


def test_pytest_eval_repeats(pytester: pytest.Pytester, tmp_path) -> None:
    db = tmp_path / "local.db"
    pytester.makepyfile(_PLUGIN_SUITE.format(db=db))
    result = pytester.runpytest(
        "--no-header", "-rf", "--eval-repeats", "3", "--eval-fail-under", "cases.pass_all_runs=1.0"
    )
    result.assert_outcomes(passed=1, failed=1)
    out = result.stdout.str()
    assert "repeat 2 of 3:" in out
    assert "cases.pass_all_runs: 0.5000 < 1.0 required" in out
    conn = sqlite3.connect(db)
    try:
        (count, meta) = conn.execute("SELECT case_count, metadata FROM eval_runs").fetchone()
    finally:
        conn.close()
    assert count == 6 and json.loads(meta)["repeats"] == 3


# --------------------------------------------------------------------------- #
# K-4: calibrating the judge
# --------------------------------------------------------------------------- #

_EXAMPLES = [
    {"input": "Where is A1001?", "output": "A1001 shipped with UPS.", "passed": True},
    {"input": "Do you ship to Canada?", "output": "Yes, we do.", "passed": False},
]


def _verdict_by_output(table: dict[str, int]) -> FunctionModel:
    def judge(messages: Any) -> str:
        prompt = str(messages[-1].content)
        score = next(v for k, v in table.items() if k in prompt)
        return json.dumps({"score": score, "reasoning": f"scored {score}"})

    return FunctionModel(judge)


def test_a_judge_that_agrees_is_ok() -> None:
    judge = LLMJudge(llm=_verdict_by_output({"UPS": 1, "we do": 0}))
    report = calibrate_judge(judge, _EXAMPLES)
    assert isinstance(report, CalibrationReport)
    assert report.ok and report.agreement == 1.0 and report.mistakes == []


def test_a_judge_that_disagrees_makes_the_run_invalid() -> None:
    judge = LLMJudge(llm=_verdict_by_output({"UPS": 0, "we do": 0}))  # fails a correct reply
    report = calibrate_judge(judge, _EXAMPLES)
    assert not report.ok and report.agreement == 0.5
    assert report.mistakes[0]["index"] == 0 and report.mistakes[0]["label"] is True
    results = evaluate(lambda t: "x", [{"input": "q", "expected": "x"}], persist=False)
    gated = gate(results, fail_under=["cases.pass_rate=1.0"], calibration=report)
    assert gated.outcome == "invalid"
    assert any("judge calibration" in line for line in gated.describe())


def test_an_example_the_judge_could_not_score_is_not_ok() -> None:
    def down(messages: Any) -> str:
        raise RuntimeError("judge down")

    report = calibrate_judge(LLMJudge(llm=FunctionModel(down)), _EXAMPLES)
    assert report.errored == 2 and report.agreement is None and not report.ok


def test_calibration_passes_tool_calls_and_context_to_the_judge() -> None:
    judge_model = _RecordingJudge()
    judge = LLMJudge(llm=FunctionModel(judge_model), include_tool_calls=True)
    calibrate_judge(
        judge,
        [
            {
                "input": "Where is A1001?",
                "output": "Shipped.",
                "passed": True,
                "tool_calls": [
                    {
                        "name": "order_status",
                        "arguments": {"order_id": "A1001"},
                        "output": "shipped",
                    }
                ],
            }
        ],
    )
    assert 'order_status({"order_id": "A1001"}) -> shipped' in judge_model.prompts[-1]


def test_calibration_works_with_a_code_scorer_and_refuses_bad_examples() -> None:
    from fastaiagent._internal.errors import EvalError

    @Scorer.code("mentions_ups")
    def mentions_ups(input: str, output: str, expected: Any = None) -> bool:
        return "UPS" in output

    assert calibrate_judge(mentions_ups, _EXAMPLES).ok
    with pytest.raises(EvalError, match="boolean 'passed'"):
        calibrate_judge(mentions_ups, [{"output": "x", "passed": "yes"}])
    with pytest.raises(EvalError, match="at least one"):
        calibrate_judge(mentions_ups, [])


# --------------------------------------------------------------------------- #
# The sweep: agent / Supervisor / Chain x repeats x judge-with-tool-calls
# --------------------------------------------------------------------------- #


def _supervisor() -> Supervisor:
    def lead(messages: Any) -> Any:
        if messages[-1].role.value == "tool":
            return str(messages[-1].content)
        return "", [{"name": "delegate_to_orders", "arguments": {"task": "Where is A1001?"}}]

    return Supervisor(
        name="lead",
        llm=FunctionModel(lead),
        workers=[Worker(agent=_desk(), role="orders", description="Looks up orders")],
    )


_SYSTEMS = {
    "agent": (lambda: _desk().run, "Where is A1001?"),
    "supervisor": (lambda: _supervisor().run, "Where is A1001?"),
    "chain": (lambda: _chain().execute, {"message": "Where is A1001?"}),
}


@pytest.mark.parametrize("system", sorted(_SYSTEMS))
@pytest.mark.parametrize("repeats", [1, 3])
@pytest.mark.parametrize("with_tools", [False, True], ids=["judge-reply-only", "judge-with-tools"])
def test_sweep_every_system_is_scored_on_text_tools_and_repeats(
    system: str, repeats: int, with_tools: bool
) -> None:
    make, question = _SYSTEMS[system]
    judge_model = _RecordingJudge()
    judge = LLMJudge(llm=FunctionModel(judge_model), include_tool_calls=with_tools)
    rows = [{"input": question, "expected": "UPS", "expected_trajectory": ["order_status"]}]
    results = evaluate(
        make(),
        rows,
        scorers=["contains", ToolUsageAccuracy(), judge],
        repeats=repeats,
        persist=False,
    )
    assert len(results.cases) == repeats
    for case in results.cases:
        assert case.error is None, case.error
        assert isinstance(case.actual_output, str) and "UPS" in case.actual_output
        assert {k: v["outcome"] for k, v in case.per_scorer.items()} == {
            "contains": "passed",
            "tool_usage_accuracy": "passed",
            "llm_judge": "passed",
        }
    assert results.case_pass_rates() == [1.0]
    assert gate(results, fail_under=["cases.pass_all_runs=1.0"]).outcome == "passed"
    shown = "-> shipped, carrier UPS" in judge_model.prompts[-1]
    assert shown is with_tools
