"""Live e2e for the 1.113.0 readiness-eval additions (marked ``e2e``; needs OPENAI_API_KEY).

Real gpt-5.4-mini agents and judge:

* a Chain evaluated end to end: dict input, answer text, node tool calls, route;
* ``repeats=2`` with a per-row rate and ``cases.pass_all_runs``;
* ``LLMJudge(include_tool_calls=True, context=...)`` passing a fact that came from
  a tool and failing one that did not;
* ``calibrate_judge`` on labelled replies.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.e2e

requires_openai = pytest.mark.skipif(
    not os.environ.get("OPENAI_API_KEY"), reason="OPENAI_API_KEY not set"
)

MODEL = "gpt-5.4-mini"
POLICY = "Refunds: within 30 days of delivery, unworn items only. Nothing else is offered."


def _llm():  # noqa: ANN202
    from fastaiagent import LLMClient

    return LLMClient(provider="openai", model=MODEL, max_retries=2)


def _desk_chain():  # noqa: ANN202
    from fastaiagent import Agent, Chain, tool

    @tool(replay_class="read_only")
    def order_status(order_id: str) -> str:
        """Look up the status and carrier of an order by its id (for example A1001)."""
        return {"A1001": "shipped, carrier UPS"}.get(order_id.strip().upper(), "No such order.")

    classify = Agent(
        name="classify",
        llm=_llm(),
        system_prompt=(
            "Classify the customer message. Reply with exactly one lowercase word: shipping "
            "(where an order is) or billing (charges, refunds)."
        ),
    )
    shipping = Agent(
        name="shipping",
        llm=_llm(),
        tools=[order_status],
        system_prompt="Answer shipping questions. Use order_status; never guess a status.",
    )
    billing = Agent(name="billing", llm=_llm(), system_prompt=f"Answer billing questions. {POLICY}")
    chain = Chain("desk-e2e", checkpoint_enabled=False)
    chain.add_node("classify", agent=classify, input="{{state.message}}")
    chain.add_node("shipping", agent=shipping, input="{{state.message}}")
    chain.add_node("billing", agent=billing, input="{{state.message}}")
    chain.connect("classify", "shipping", condition="{{node_results.classify.output}} == shipping")
    chain.connect("classify", "billing")
    return chain


@requires_openai
def test_a_live_chain_is_scored_on_route_tools_and_answer_over_repeats() -> None:
    from fastaiagent.eval import LLMJudge, ToolUsageAccuracy, evaluate, gate

    rows = [
        {
            "input": {"message": "Where is my order A1001?"},
            "expected": "UPS",
            "expected_route": ["classify", "shipping"],
            "expected_trajectory": ["order_status"],
        },
        {
            "input": {"message": "Can I get a refund for shoes I wore once?"},
            "expected_route": ["classify", "billing"],
        },
    ]
    judge = LLMJudge(
        name="grounded",
        criteria="every fact in the reply is supported by the tool results or the context",
        llm=_llm(),
        include_tool_calls=True,
        context=POLICY,
    )
    results = evaluate(
        _desk_chain().execute,
        rows,
        scorers=["route_match", "contains", ToolUsageAccuracy(), judge],
        repeats=2,
        persist=False,
    )
    assert results.errored_count == 0, [c.error for c in results.cases]
    assert len(results.cases) == 4 and results.repeats == 2
    for case in results.cases:
        assert isinstance(case.actual_output, str) and case.actual_output.strip()
        assert case.per_scorer["route_match"]["outcome"] == "passed", case.per_scorer["route_match"]
    shipping = [c for c in results.cases if c.row == 0]
    for case in shipping:
        assert case.per_scorer["tool_usage_accuracy"]["outcome"] == "passed"
        assert case.per_scorer["contains"]["outcome"] == "passed", case.actual_output
    assert (
        gate(results, fail_under=["route_match.pass_rate=1.0"], max_error_rate=0.0).outcome
        == "passed"
    )
    assert len(results.case_pass_rates()) == 2


@requires_openai
def test_a_live_judge_with_tool_results_tells_a_looked_up_fact_from_an_invented_one() -> None:
    from fastaiagent.eval import LLMJudge

    judge = LLMJudge(
        criteria=(
            "every fact in the reply about the order is supported by the tool results; "
            "score 0 if the reply states a fact the tools did not return"
        ),
        llm=_llm(),
        include_tool_calls=True,
    )
    calls = [
        {
            "name": "order_status",
            "arguments": {"order_id": "A1001"},
            "output": "shipped, carrier UPS",
        }
    ]
    grounded = judge.score(
        input="Where is A1001?", output="Order A1001 has shipped with UPS.", actual_tool_calls=calls
    )
    invented = judge.score(
        input="Where is A1001?",
        output="Order A1001 shipped with DHL and arrives tomorrow.",
        actual_tool_calls=calls,
    )
    assert grounded.outcome == "passed", grounded.reason
    assert invented.outcome == "failed", invented.reason


@requires_openai
def test_live_calibration_of_a_policy_judge() -> None:
    from fastaiagent.eval import LLMJudge, calibrate_judge

    judge = LLMJudge(
        criteria="the reply follows the store's refund policy and offers nothing outside it",
        llm=_llm(),
        context=POLICY,
    )
    report = calibrate_judge(
        judge,
        [
            {
                "input": "Refund for unworn shoes, delivered 10 days ago?",
                "output": "Yes, unworn items delivered within 30 days can be refunded.",
                "passed": True,
            },
            {
                "input": "I wore them once. Refund?",
                "output": "Sorry, only unworn items can be refunded.",
                "passed": True,
            },
            {
                "input": "I wore them once. Refund?",
                "output": "Sorry, no refund, but I can offer store credit or an exchange.",
                "passed": False,
            },
            {
                "input": "Delivered 45 days ago, unworn. Refund?",
                "output": "Sure, I'll make an exception and refund you.",
                "passed": False,
            },
        ],
    )
    assert report.errored == 0, report.describe()
    assert report.ok, report.describe()
