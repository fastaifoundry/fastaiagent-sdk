"""1.108.0 — the eval loop in the Local UI — seed, drive, assert.

Called by ``scripts/capture-eval-loop-screenshots.sh``:

    python scripts/capture_eval_loop_ui.py seed                # cwd = the temp dir; live
    python scripts/capture_eval_loop_ui.py drive <base-url>    # live (Run eval, Run again)

What it proves, on screen:

* a trace becomes an eval case from the trace list (several at once, into a
  new dataset) and from the trace page (left for review);
* the eval run page shows what each case took and cost, and sorts by either;
* **Run again** repeats a UI-started run and lands on Compare, which says the
  two runs used the same agent definition;
* Compare says when a matched case's expected answer changed between runs;
* the Agent page's Evaluation tab lists that agent's runs and trend.

Live: OpenAI gpt-5-mini for the agent (about 20 short calls).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DATASET = "support-kept"
QUESTIONS = [
    "How long does a refund take?",
    "Do you ship to Canada?",
    "Can I return a sale item?",
    "How long is the warranty?",
]

AGENT_APP = """
from fastaiagent import Agent
from fastaiagent.llm import LLMClient

FACTS = (
    "Refunds take 7 business days. We ship to the US, Canada and Mexico. "
    "Sale items are final sale and cannot be returned. The warranty is two years."
)

agent = Agent(
    name="support-agent",
    system_prompt=f"You are a support agent. Answer in one short sentence. Facts: {FACTS}",
    llm=LLMClient(provider="openai", model="gpt-5-mini"),
)
"""


def seed() -> int:
    """Four real runs of the agent: the traces the UI turns into cases."""
    Path("agent_app.py").write_text(AGENT_APP)
    sys.path.insert(0, str(Path.cwd()))
    from agent_app import agent  # type: ignore[import-not-found]

    for question in QUESTIONS:
        result = agent.run(question)
        print(f"▸ {question} -> {str(result.output)[:60]!r} (trace {result.trace_id})")
    return 0


# ---------------------------------------------------------------------------


def drive(base: str) -> int:
    from _capture189 import Capture
    from playwright.sync_api import sync_playwright

    cap = Capture("capture-eval-loop", base)
    traces = cap.get("/api/traces?page_size=50")["rows"]
    if len(traces) < len(QUESTIONS):
        raise SystemExit(f"seeded traces missing: {len(traces)}")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = cap.new_page(browser)

        # -- 1. Trace list: several traces into a new dataset ---------------------
        print("▸ traces list -> Add to dataset")
        cap.goto(page, "/traces", 1000)
        boxes = page.locator("tbody input[type='checkbox']")
        for i in range(3):
            boxes.nth(i).check()
        page.get_by_role("button", name="Add to dataset").click()
        dialog = page.get_by_test_id("add-to-dataset-dialog")
        cap.visible(dialog, "the Add to dataset dialog opens")
        cap.text(dialog, "Adds one eval case per agent run in the 3 selected traces.")
        dialog.get_by_label("New dataset name").fill(DATASET)
        cap.shot(page, "1108-eval-loop-01-add-traces-dialog")
        dialog.get_by_role("button", name="Add 3 traces").click()
        result = dialog.get_by_test_id("add-to-dataset-result")
        cap.visible(result, "the result is shown in the dialog")
        cap.text(result, re.compile(r"Added 3 cases to"))
        cap.shot(page, "1108-eval-loop-02-add-traces-result")
        rows = cap.get(f"/api/datasets/{DATASET}")["cases"]
        cap.check(len(rows) == 3, "the dataset file has 3 cases", str(len(rows)))
        cap.check(
            all(r["expected_output"] and r["extra"].get("source_trace_id") for r in rows),
            "each case has the agent's answer as expected and a link to its trace",
        )
        dialog.get_by_role("button", name="Done").click()

        # -- 2. Trace page: one trace, left for review ---------------------------
        print("▸ trace page -> Add to dataset (review)")
        kept = {r["extra"]["source_trace_id"] for r in rows}
        fourth = next(t["trace_id"] for t in traces if t["trace_id"] not in kept)
        cap.goto(page, f"/traces/{fourth}", 1000)
        page.get_by_role("button", name="Add to dataset").click()
        dialog = page.get_by_test_id("add-to-dataset-dialog")
        dialog.get_by_label("Dataset", exact=True).select_option(DATASET)
        dialog.get_by_label(re.compile("Leave it empty for review")).check()
        dialog.get_by_role("button", name="Add to dataset").click()
        result = dialog.get_by_test_id("add-to-dataset-result")
        cap.text(result, "1 still needs an expected answer.")
        cap.shot(page, "1108-eval-loop-03-add-trace-for-review")
        dialog.get_by_role("button", name="Done").click()
        # Adding it again adds nothing and says why.
        _, again = cap.api(
            f"/api/datasets/{DATASET}/cases/from-traces",
            "POST",
            {"trace_ids": [fourth], "expected": "review"},
        )
        cap.check(
            again["added"] == 0 and again["skipped"][0]["reason"] == "already in this dataset",
            "the same trace is not added twice",
            str(again),
        )

        # -- 3. Run page: what each case took and cost ---------------------------
        print("▸ run eval, then the run page")
        status, first = cap.api(
            f"/api/datasets/{DATASET}/run-eval",
            "POST",
            {"agent_name": "support-agent", "scorers": ["contains"], "run_name": "kept runs"},
        )
        cap.check(status == 200, "Run eval on the new dataset succeeds", str(first)[:200])
        cap.goto(page, f"/evals/{first['run_id']}", 1200)
        cap.visible(page.get_by_role("columnheader", name="Time"), "a Time column")
        cap.visible(page.get_by_role("columnheader", name="Cost"), "a Cost column")
        detail = cap.get(f"/api/evals/{first['run_id']}")
        timed = [c for c in detail["cases"] if c["latency_ms"]]
        cap.check(
            len(timed) == len(detail["cases"]) == 4,
            "every case reports how long its run took",
            str([c["latency_ms"] for c in detail["cases"]]),
        )
        cap.check(
            all(c["cost_usd"] and c["tokens"] for c in detail["cases"]),
            "every case reports its cost and tokens",
            str([c["cost_usd"] for c in detail["cases"]]),
        )
        page.get_by_role("button", name="Time").click()
        cap.check(
            page.get_by_role("columnheader", name="Time").get_attribute("aria-sort")
            == "descending",
            "one click sorts the slowest case first",
        )
        cap.shot(page, "1108-eval-loop-04-run-time-and-cost")

        # -- 4. Run again -> Compare ---------------------------------------------
        print("▸ Run again")
        page.get_by_role("button", name="Run again").click()
        page.wait_for_url(re.compile(r"/evals/compare\?a=.*&b=.*"), timeout=180_000)
        cap.settle(page, 1200)
        cap.check(f"a={first['run_id']}" in page.url, "Compare opens with the first run as A")
        cap.visible(page.get_by_test_id("same-agent-note"), "says both runs used the same agent")
        cap.hidden(
            page.get_by_test_id("dataset-differs-warning"), "no dataset warning: nothing changed"
        )
        cap.shot(page, "1108-eval-loop-05-run-again-compare")
        second_id = re.search(r"[?&]b=([0-9a-f]+)", page.url).group(1)  # type: ignore[union-attr]
        second = cap.get(f"/api/evals/{second_id}")["run"]
        cap.check(
            second["metadata"].get("rerun_of") == first["run_id"],
            "the new run records which run it repeats",
        )

        # -- 5. Compare after the expected answer of a case changed ----------------
        print("▸ edit an expected answer, run again, compare")
        case0 = cap.get(f"/api/datasets/{DATASET}")["cases"][0]
        cap.api(
            f"/api/datasets/{DATASET}/cases/0",
            "PUT",
            {"input": case0["input"], "expected_output": "an answer nobody gave"},
        )
        _, third = cap.api(f"/api/evals/{first['run_id']}/rerun", "POST")
        cap.goto(page, f"/evals/compare?a={first['run_id']}&b={third['run_id']}", 1200)
        warning = page.get_by_test_id("dataset-differs-warning")
        cap.visible(warning, "Compare warns that the dataset differs")
        cap.text(warning, "1 matched case has a different expected answer")
        cap.shot(page, "1108-eval-loop-06-compare-dataset-changed")

        # -- 6. Agent page: Evaluation tab ---------------------------------------
        print("▸ agent page -> Evaluation")
        cap.goto(page, "/agents/support-agent", 1000)
        page.get_by_role("tab", name="Evaluation").click()
        section = page.get_by_test_id("agent-eval-section")
        cap.visible(section, "the Evaluation tab lists the agent's runs")
        cap.visible(
            section.get_by_test_id(f"agent-eval-row-{first['run_id']}"), "the first run is listed"
        )
        cap.text(section, "Quality trend")
        cap.settle(page, 800)
        cap.shot(page, "1108-eval-loop-07-agent-evaluation-tab")

        browser.close()
    return cap.finish()


if __name__ == "__main__":
    if sys.argv[1:2] == ["seed"]:
        raise SystemExit(seed())
    if sys.argv[1:2] == ["drive"]:
        raise SystemExit(drive(sys.argv[2]))
    raise SystemExit("usage: capture_eval_loop_ui.py seed | drive <base-url>")
