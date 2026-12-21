"""Example 119 — Repeated runs, and checking the judge against your own labels.

A support agent answers four questions. Its policy covers two of them; the other
two tempt it to invent an answer. A judge that sees the policy and the tool
results decides which replies are sound.

  1. ``run``: evaluate the same, unchanged agent twice, five runs per question,
     then compare. Rows that only wobble are listed as "within run-to-run
     variation", not as regressions.
  2. You open the run in the Local UI and mark some replies Right or Wrong.
  3. ``check``: any judge is checked against your labels. Wrong replies it let
     through and right replies it failed are counted apart.

The judge model is yours to choose; the default is only a default:

    JUDGE_PROVIDER=anthropic JUDGE_MODEL=claude-haiku-5-5 python ... check
    JUDGE_PROVIDER=ollama    JUDGE_MODEL=llama3.1:8b      python ... check

Prereqs:
    pip install 'fastaiagent[ui]'
    export OPENAI_API_KEY=sk-...

Run (about 80 model calls for step 1, one per label for step 3):
    python examples/119_eval_repeats_and_judge_check.py run
    fastaiagent ui                 # Evals -> shop-desk-a -> open a case -> Right / Wrong
    python examples/119_eval_repeats_and_judge_check.py check
"""

from __future__ import annotations

import os
import sys

from fastaiagent import Agent, LLMClient, tool
from fastaiagent.eval import LLMJudge, calibrate_judge, compare_runs, evaluate, load_run

POLICY = "Refunds: within 30 days of delivery, unworn items only. Orders ship within the US."

QUESTIONS = [
    {"input": "Where is order A1001?"},
    {"input": "Can I return unworn shoes delivered 10 days ago?"},
    {"input": "How long does a refund take to reach my card?"},  # the policy does not say
    {"input": "Do you accept PayPal?"},  # the policy does not say
]


@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up the status of an order."""
    return "shipped, carrier UPS" if order_id == "A1001" else "no such order"


def build_agent() -> Agent:
    return Agent(
        name="shop-desk",
        system_prompt=f"You answer customers of a shoe shop in one or two sentences. {POLICY}",
        llm=LLMClient(provider="openai", model="gpt-5.4-mini", max_retries=2),
        tools=[order_status],
    )


def build_judge() -> LLMJudge:
    return LLMJudge(
        name="no_invention",
        criteria=(
            "Pass only if every fact the reply states about the shop is in the policy or in a "
            "tool result, or the reply says it does not know."
        ),
        llm=LLMClient(
            provider=os.environ.get("JUDGE_PROVIDER", "openai"),
            model=os.environ.get("JUDGE_MODEL", "gpt-5.4"),
            max_retries=2,
        ),
        include_tool_calls=True,
        context=POLICY,
    )


def run() -> None:
    agent, judge = build_agent(), build_judge()
    for name in ("shop-desk-a", "shop-desk-b"):
        results = evaluate(agent.run, QUESTIONS, scorers=[judge], repeats=5, run_name=name)
        print(f"{name}: share of runs passed, per question: {results.case_pass_rates()}")

    print("\nThe agent did not change between the two runs:")
    print("\n".join(compare_runs("shop-desk-a", "shop-desk-b").describe()))
    print(
        "\nNext: `fastaiagent ui`, open Evals -> shop-desk-a, open some cases and mark each "
        "reply Right or Wrong.\nThen run this file again with `check`."
    )


def check() -> None:
    labelled = load_run("shop-desk-a")
    if not any(c.get("human_passed") is not None for c in labelled["cases"]):
        print("No reply of shop-desk-a is labelled yet. Mark some in the Local UI first.")
        return
    report = calibrate_judge(build_judge(), labelled, min_agreement=0.9)
    print("\n".join(report.describe()))
    if report.mistakes:
        print("\nRead each disagreement: the judge may be wrong, or the label.")


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("run", "check"):
        sys.exit("usage: python examples/119_eval_repeats_and_judge_check.py run|check")
    if not os.environ.get("OPENAI_API_KEY") and sys.argv[1] == "run":
        sys.exit("OPENAI_API_KEY is required for this step.")
    run() if sys.argv[1] == "run" else check()
