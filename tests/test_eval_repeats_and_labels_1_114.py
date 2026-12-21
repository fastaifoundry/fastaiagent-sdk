"""Repeated runs compared per row, a person's verdicts on cases, and what a judge gets
wrong (1.114.0).

Two runs of one unchanged agent with ``repeats=5`` were compared repeat by repeat, so a
row that passes 4 times in 5 was reported as regressed whenever a different repeat failed.

Real ``evaluate()``, SQLite, FastAPI ``TestClient`` and pytest plugin; models are scripted.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fastaiagent import Agent, tool
from fastaiagent._internal.errors import EvalError
from fastaiagent.cli.main import app as cli
from fastaiagent.eval import (
    DecisionJudge,
    LLMJudge,
    calibrate_judge,
    compare_runs,
    evaluate,
    load_run,
)
from fastaiagent.eval.compare import _is_clear_drop, compare_cases, group_rows
from fastaiagent.eval.platform_export import EvalRunStore
from fastaiagent.eval.results import record_gate_result
from fastaiagent.testing import FunctionModel, TestModel

pytest_plugins = ["pytester"]


def _run(db: Path, name: str, passes: dict[str, str], *, repeats: int = 5) -> str:
    """One stored run where row ``q`` passes on the repeats marked ``1`` in its pattern."""
    seen: dict[str, int] = {}

    def answer(q: str) -> str:
        i = seen.get(q, 0)
        seen[q] = i + 1
        if passes[q][i] == "E":
            raise RuntimeError("provider 503")
        return "yes" if passes[q][i] == "1" else "no"

    results = evaluate(
        answer,
        [{"input": q, "expected": "yes"} for q in passes],
        scorers=["exact_match"],
        repeats=repeats,
        concurrency=1,
        persist=False,
    )
    return results.persist_local(db_path=db, run_name=name)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "local.db"


# --------------------------------------------------------------------------- #
# Comparing repeated runs
# --------------------------------------------------------------------------- #


def test_an_unchanged_agent_does_not_regress(db: Path) -> None:
    """The defect: each row passes 4 in 5, a different repeat failing each time."""
    _run(db, "mon", {"a": "11110", "b": "11111", "c": "00000"})
    _run(db, "tue", {"a": "01111", "b": "11011", "c": "00000"})
    c = compare_runs("mon", "tue", db_path=db)
    assert (c.regressed, c.improved, c.has_regressions) == ([], [], False)
    assert (c.unchanged_pass, c.unchanged_fail) == (0, 2)
    assert [e["a"]["input"] for e in c.shifted] == ["b"]
    assert "passed 5/5 -> 4/5" in "\n".join(c.describe())


def test_a_clear_drop_is_a_regression_and_shows_a_failing_repeat(db: Path) -> None:
    _run(db, "mon", {"a": "11111", "b": "00000"})
    _run(db, "tue", {"a": "10001", "b": "11111"})
    c = compare_runs("mon", "tue", db_path=db)
    assert c.has_regressions and len(c.regressed) == len(c.improved) == 1
    entry = c.regressed[0]
    assert entry["runs_a"] == {"passed": 5, "judged": 5, "total": 5}
    assert entry["runs_b"] == {"passed": 2, "judged": 5, "total": 5}
    assert entry["a"]["actual_output"] == "yes" and entry["b"]["actual_output"] == "no"
    assert [d["changed"] for d in entry["scorer_deltas"]] == [True]


@pytest.mark.parametrize(
    ("before", "after", "clear"),
    [
        ((5, 5), (4, 5), False),
        ((5, 5), (3, 5), False),
        ((5, 5), (2, 5), True),
        ((5, 5), (0, 5), True),
        ((4, 5), (3, 5), False),
        ((2, 2), (0, 2), True),  # every run passed, none does now
        ((1, 1), (0, 5), True),
        ((3, 3), (1, 3), False),
        ((20, 20), (15, 20), True),  # more repeats see a smaller change
    ],
)
def test_what_counts_as_a_clear_drop(before: Any, after: Any, clear: bool) -> None:
    a, b = ({"passed": p, "judged": n, "total": n} for p, n in (before, after))
    assert _is_clear_drop(a, b) is clear


def test_an_errored_repeat_is_not_a_wrong_answer(db: Path) -> None:
    _run(db, "mon", {"a": "11111", "b": "11111"})
    _run(db, "tue", {"a": "1EE11", "b": "EEEEE"})
    c = compare_runs("mon", "tue", db_path=db)
    assert (c.regressed, c.shifted, c.unchanged_pass) == ([], [], 1)
    assert [(e["a"]["input"], e["side"]) for e in c.errored] == [("b", "b")]


def test_a_run_saved_before_1_114_is_read_from_its_ordinals(db: Path) -> None:
    _run(db, "mon", {"a": "11110", "b": "11111"})
    _run(db, "tue", {"a": "01111", "b": "11111"})
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE eval_cases SET row_index = NULL, repeat_index = NULL")
    c = compare_runs("mon", "tue", db_path=db)
    assert (len(c.regressed), len(c.shifted)) == (0, 0)
    assert (c.unchanged_pass, c.unchanged_fail) == (1, 1)


def test_an_old_run_whose_rows_ran_unevenly_is_grouped_by_input() -> None:
    cases = [{"input": q, "ordinal": i} for i, q in enumerate(["a", "b", "a", "a"])]
    assert [len(r) for r in group_rows(cases, 3)] == [3, 1]


def test_duplicate_inputs_stay_separate_rows(db: Path) -> None:
    rows = [{"input": "q", "expected": "yes"}, {"input": "q", "expected": "no"}]
    r = evaluate(lambda q: "yes", rows, scorers=["exact_match"], repeats=2, persist=False)
    r.persist_local(db_path=db, run_name="dup")
    c = compare_runs("dup", "dup", db_path=db)
    assert (c.unchanged_pass, c.unchanged_fail) == (1, 1)


def test_runs_without_repeats_compare_exactly_as_before(db: Path) -> None:
    _run(db, "mon", {"a": "1", "b": "1", "c": "0"}, repeats=1)
    _run(db, "tue", {"a": "0", "b": "1", "c": "1"}, repeats=1)
    c = compare_runs("mon", "tue", db_path=db)
    old = compare_cases(load_run("mon", db_path=db)["cases"], load_run("tue", db_path=db)["cases"])
    assert (c.regressed, c.improved) == (old.regressed, old.improved)
    assert len(c.regressed) == 1 and not c.by_row and "runs_a" not in c.regressed[0]
    assert not any("run-to-run" in line for line in c.describe())


def test_the_cli_counts_rows_and_keeps_its_tolerance_rule(db: Path) -> None:
    _run(db, "mon", {"a": "11111", "b": "11111"})
    _run(db, "tue", {"a": "11110", "b": "11111"})
    args = ["eval", "compare", "mon", "tue", "--db", str(db)]
    strict = CliRunner().invoke(cli, args)
    assert "regressed rows" in strict.output and "within run-to-run variation" in strict.output
    assert strict.exit_code == 1, "the pass rate dropped by more than the tolerance of 0"
    assert "No single row clearly regressed; 1 moved a little" in " ".join(strict.output.split())
    assert "not compared" in strict.output, "score drift is not computed per row: never '0'"
    assert CliRunner().invoke(cli, [*args, "--tolerance", "0.15"]).exit_code == 0


def test_a_pytest_baseline_is_compared_per_row(pytester: pytest.Pytester, tmp_path: Path) -> None:
    db = tmp_path / "local.db"
    pytester.makepyfile(
        f"""
import pytest
import fastaiagent._internal.config as cfg
from fastaiagent.eval import case

cfg.get_config().local_db_path = {str(db)!r}
replies = iter(open("replies.txt").read())

@case(input="q", expected="1")
def test_q(evaluate_one):
    evaluate_one(lambda t: next(replies), scorers=["exact_match"], assert_pass=False)
"""
    )
    args = ("--no-header", "--eval-repeats", "5", "--eval-run-name", "main")
    (pytester.path / "replies.txt").write_text("11110")
    pytester.runpytest_subprocess(*args)
    (pytester.path / "replies.txt").write_text("01111")
    out = pytester.runpytest_subprocess(*args, "--eval-baseline", "main").stdout.str()
    assert "regressed=0" in out and "counted per row, over 5 and 5 runs" in out


# --------------------------------------------------------------------------- #
# What a judge gets wrong
# --------------------------------------------------------------------------- #


def _judge(table: dict[str, int], **kwargs: Any) -> LLMJudge:
    def reply(messages: Any) -> str:
        prompt = str(messages[-1].content)
        return json.dumps({"score": next(v for k, v in table.items() if k in prompt)})

    return LLMJudge(llm=FunctionModel(reply), **kwargs)


def test_calibration_says_which_way_the_judge_is_wrong() -> None:
    examples = [
        {"output": "alpha", "passed": True},
        {"output": "bravo", "passed": True},
        {"output": "charlie", "passed": False},
        {"output": "delta", "passed": False},
        {"output": "echo", "passed": False},
    ]
    judge = _judge({"alpha": 1, "bravo": 0, "charlie": 1, "delta": 1, "echo": 0})
    report = calibrate_judge(judge, examples)
    assert (report.wrong_passes, report.wrong_fails, report.ok) == (2, 1, False)
    assert "passed 2 of 3 wrong replies; failed 1 of 2 right replies" in "\n".join(
        report.describe()
    )
    assert report.to_dict()["wrong_passes"] == 2


def test_examples_of_one_kind_only_are_called_out() -> None:
    report = calibrate_judge(_judge({"alpha": 1}), [{"output": "alpha", "passed": True}])
    assert report.ok, "ok keeps its meaning"
    assert "no wrong replies among the examples" in "\n".join(report.describe())


def test_a_decision_judge_can_be_shown_the_tool_results(decisions_stub: Any) -> None:
    judge = DecisionJudge(
        "Every fact is known.",
        llm=decisions_stub.client(),
        include_tool_calls=True,
        context="Refunds: 30 days.",
    )
    blind = judge.score("Where is A1?", "Shipped.")
    assert blind.outcome == "errored" and "no tool-call record" in (blind.reason or "")
    calls = [{"name": "order_status", "arguments": {"id": "A1"}, "output": "shipped"}]
    for j in (judge, judge.with_criteria("Another question.")):
        assert j.score("Where is A1?", "Shipped.", actual_tool_calls=calls).outcome != "errored"
        sent = decisions_stub.requests[-1]["body"]["input"]
        assert 'order_status({"id": "A1"}) -> shipped' in sent and "Refunds: 30 days." in sent
    assert judge.describe()["include_tool_calls"] is True


def test_a_decision_judge_without_the_options_sends_what_it_did(decisions_stub: Any) -> None:
    DecisionJudge("Correct.", llm=decisions_stub.client()).score("q", "a", "e")
    assert decisions_stub.requests[-1]["body"]["input"] == (
        "Input:\nq\n\nExpected output:\ne\n\nActual output:\na"
    )


# --------------------------------------------------------------------------- #
# A person's verdict on a case
# --------------------------------------------------------------------------- #


@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up an order."""
    return "shipped, carrier UPS"


def _desk(messages: Any) -> Any:
    if messages[-1].role.value == "tool":
        return f"A1: {messages[-1].content}"
    if "A1" in str(messages[-1].content):
        return "", [{"name": "order_status", "arguments": {"order_id": "A1"}}]
    return "Yes, we ship to Canada."


@pytest.fixture
def ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A stored run of a tool-using agent, and the Local UI over it."""
    pytest.importorskip("fastapi")
    pytest.importorskip("itsdangerous")
    from fastapi.testclient import TestClient

    from fastaiagent._internal.config import get_config
    from fastaiagent.trace.otel import reset as reset_tracing
    from fastaiagent.ui.server import build_app

    db = tmp_path / "local.db"
    monkeypatch.setattr(get_config(), "local_db_path", str(db))
    reset_tracing()
    agent = Agent(name="desk", llm=FunctionModel(_desk), tools=[order_status])
    results = evaluate(
        agent.run,
        [{"input": "Where is A1?"}, {"input": "Do you ship to Canada?"}],
        scorers=[_judge({"UPS": 1, "Canada": 1}, name="grounded")],
        run_name="desk",
    )
    client = TestClient(
        build_app(db_path=str(db), auth_path=tmp_path / "auth.json", no_auth=True, runners=None)
    )
    yield client, db, results.run_id
    reset_tracing()


def _label(client: Any, run: str, case: str, passed: bool | None, note: str = "") -> Any:
    return client.put(f"/api/evals/{run}/cases/{case}/label", json={"passed": passed, "note": note})


def test_labels_are_stored_compared_and_cleared(ui: Any) -> None:
    client, _db, run = ui
    page = client.get(f"/api/evals/{run}").json()
    assert page["label_agreement"] is None and page["rows"] is None
    before = page["run"]["case_pass_rate"]
    first, second = page["cases"]
    assert first["tool_calls"] == [
        {
            "name": "order_status",
            "arguments": {"order_id": "A1"},
            "output": "shipped, carrier UPS",
        }
    ]
    assert second["tool_calls"] == []

    assert _label(client, run, first["case_id"], True).status_code == 200
    assert _label(client, run, second["case_id"], False, " invented ").status_code == 200
    page = client.get(f"/api/evals/{run}").json()
    assert page["cases"][1]["human_note"] == "invented"
    assert page["label_agreement"]["overall"] == {
        "judged": 2,
        "agreed": 1,
        "wrong_passes": 1,
        "wrong_fails": 0,
    }
    assert page["run"]["case_pass_rate"] == before, "a label never changes the result"

    _label(client, run, second["case_id"], None, "left over")
    page = client.get(f"/api/evals/{run}").json()
    assert page["label_agreement"]["labelled"] == 1 and page["cases"][1]["human_note"] is None


def test_a_label_needs_a_case_with_a_reply(ui: Any) -> None:
    client, db, run = ui
    case = client.get(f"/api/evals/{run}").json()["cases"][0]["case_id"]
    assert _label(client, run, "nope", True).status_code == 404
    assert _label(client, "other-run", case, True).status_code == 404
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE eval_cases SET error = 'provider 503' WHERE case_id = ?", (case,))
    assert _label(client, run, case, True).status_code == 409


def test_a_labelled_run_calibrates_a_judge_with_its_tool_results(ui: Any) -> None:
    client, db, run = ui
    judge = _judge({"-> shipped, carrier UPS": 1, "Canada": 1}, include_tool_calls=True)
    with pytest.raises(EvalError, match="no case of this run is labelled"):
        calibrate_judge(judge, load_run("desk", db_path=db))
    first, second = client.get(f"/api/evals/{run}").json()["cases"]
    _label(client, run, first["case_id"], True)
    _label(client, run, second["case_id"], False)
    report = calibrate_judge(judge, load_run("desk", db_path=db))
    assert (report.total, report.errored, report.wrong_passes) == (2, 0, 1)

    # The trace is gone: what the tools returned is not known, so not judged.
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM spans")
    report = calibrate_judge(judge, load_run("desk", db_path=db))
    assert report.errored == 2 and not report.ok


def test_tool_results_that_were_not_recorded_are_not_known(ui: Any) -> None:
    client, db, run = ui
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE spans SET attributes = json_remove(attributes, '$.\"tool.result\"') "
            "WHERE name LIKE 'tool.%'"
        )
    cases = client.get(f"/api/evals/{run}").json()["cases"]
    assert [c["tool_calls"] for c in cases] == [None, []]


def test_labels_never_leave_the_machine(ui: Any) -> None:
    client, db, run = ui
    case = client.get(f"/api/evals/{run}").json()["cases"][0]["case_id"]
    _label(client, run, case, False, "SECRET-NOTE")
    record_gate_result(run, gate_outcome="passed", db_path=db)  # only gated runs are exported
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE eval_runs SET synced = 0")
    store = EvalRunStore(db)
    try:
        (payload,) = store.fetch_unsynced(10)
    finally:
        store.close()
    wire = json.dumps(payload.to_wire(), default=str)
    assert "SECRET-NOTE" not in wire and "human_" not in wire


def test_the_run_page_groups_repeats_and_compare_uses_rows(ui: Any) -> None:
    client, db, _run_id = ui
    a = _run(db, "mon", {"a": "11110", "b": "11111"})
    b = _run(db, "tue", {"a": "01111", "b": "11110"})
    page = client.get(f"/api/evals/{b}?outcome=failed").json()
    assert len(page["cases"]) == 2, "the filter narrows the cases"
    assert [(r["passed"], r["judged"], len(r["case_ids"])) for r in page["rows"]] == [
        (4, 5, 5),
        (4, 5, 5),
    ]
    cmp = client.get(f"/api/evals/compare?a={a}&b={b}").json()
    assert cmp["by_row"] and cmp["regressed"] == [] and len(cmp["shifted"]) == 1
    assert cmp["expected_changed"] == 0


def test_a_scripted_agent_still_runs() -> None:
    """The agent path is untouched: nothing above needs a label, a repeat or a judge."""
    r = evaluate(
        Agent(name="x", llm=TestModel("ok")).run,
        [{"input": "q", "expected": "ok"}],
        scorers=["exact_match"],
        persist=False,
    )
    assert r.case_pass_rate == 1.0 and len(r.cases) == 1
