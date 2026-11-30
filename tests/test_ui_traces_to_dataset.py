"""Add traces to a dataset from the Local UI (1.108.0).

A run worth keeping could only become an eval case through
``fastaiagent eval curate`` on the command line, or one at a time from the
Playground and Replay. ``POST /api/datasets/{name}/cases/from-traces`` takes
trace ids and appends the rows ``curate_from_traces`` builds, so the trace page
and the trace list can do it and the CLI and the UI write the same row.

Real agents over ``TestModel``, real tracing into a real ``local.db``, a real
FastAPI ``TestClient``, real JSONL files. No mocks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("itsdangerous")

from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent.agent import Agent  # noqa: E402
from fastaiagent.eval import evaluate  # noqa: E402
from fastaiagent.eval.curate import curate_from_traces  # noqa: E402
from fastaiagent.eval.dataset import Dataset  # noqa: E402
from fastaiagent.testing import TestModel  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

URL = "/api/datasets/{name}/cases/from-traces"


def _run(answer: str, question: str = "Where is order A1?") -> str:
    """One real agent run; returns its trace id."""
    result = Agent(name="support", llm=TestModel(response=answer)).run(question)
    assert result.trace_id
    return str(result.trace_id)


def _client(db: Path, **kwargs: Any) -> TestClient:
    app = build_app(db_path=str(db), auth_path=db.parent / "auth.json", no_auth=True, **kwargs)
    return TestClient(app)


def _rows(db: Path, name: str) -> list[dict[str, Any]]:
    path = db.parent / "datasets" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_a_trace_becomes_a_case_with_its_answer_as_expected(project_local_db: Path) -> None:
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        r = c.post(URL.format(name="kept"), json={"trace_ids": [trace_id], "create": True})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "dataset": "kept",
        "added": 1,
        "needs_review": 0,
        "skipped": [],
        "total_cases": 1,
    }
    (row,) = _rows(project_local_db, "kept")
    assert row["input"] == "Where is order A1?"
    assert row["expected_output"] == "It shipped Monday."
    assert row["source_trace_id"] == trace_id
    assert row["agent_name"] == "support"


def test_the_ui_writes_the_row_the_cli_curates(project_local_db: Path) -> None:
    """One code path: what the button appends is what ``eval curate`` emits."""
    trace_id = _run("It shipped Monday.")
    (curated,) = curate_from_traces(
        trace_ids=[trace_id], mark_output_as_expected=True, db_path=project_local_db
    )
    with _client(project_local_db) as c:
        c.post(URL.format(name="kept"), json={"trace_ids": [trace_id], "create": True})
    (row,) = _rows(project_local_db, "kept")
    row.pop("created_at")
    curated.pop("created_at")
    assert row == curated


def test_review_mode_leaves_expected_empty_and_keeps_the_answer(
    project_local_db: Path,
) -> None:
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        r = c.post(
            URL.format(name="triage"),
            json={"trace_ids": [trace_id], "expected": "review", "create": True},
        )
    assert r.json()["needs_review"] == 1
    (row,) = _rows(project_local_db, "triage")
    assert row["expected_output"] == ""
    assert row["needs_review"] is True
    assert row["actual_output"] == "It shipped Monday."


@pytest.mark.parametrize("scorer", ["contains", "exact_match"])
def test_a_case_left_for_review_is_not_scored_against_an_empty_answer(
    project_local_db: Path, scorer: str
) -> None:
    """Found on screen: the review row's ``expected_output`` is ``""`` and
    ``contains`` passed it (every answer contains ""), while ``exact_match``
    failed it. Until someone writes the answer the scorer does not apply."""
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        c.post(
            URL.format(name="triage"),
            json={"trace_ids": [trace_id], "expected": "review", "create": True},
        )
    path = project_local_db.parent / "datasets" / "triage.jsonl"
    agent = Agent(name="support", llm=TestModel(response="It shipped Monday."))
    results = evaluate(agent.run, str(path), scorers=[scorer], persist=False)
    (verdict,) = results.scores[scorer]
    assert verdict.outcome == "skipped", verdict
    assert results.case_counts["case_pass_count"] == 0
    assert results.case_counts["case_fail_count"] == 0

    # Once the answer is written, the same row is scored like any other.
    row = json.loads(path.read_text())
    row.update(expected_output="It shipped Monday.", needs_review=False)
    path.write_text(json.dumps(row) + "\n")
    scored = evaluate(agent.run, str(path), scorers=[scorer], persist=False)
    assert scored.scores[scorer][0].outcome == "passed"


def test_an_empty_expected_on_an_ordinary_row_is_still_an_answer(project_local_db: Path) -> None:
    """Only a row marked for review is treated as having no answer: ``""`` on
    any other row is what the author wrote, and is scored."""
    rows = [{"input": "say nothing", "expected_output": ""}]
    results = evaluate(lambda q: "", rows, ["exact_match"], persist=False)
    assert results.scores["exact_match"][0].outcome == "passed"


def test_adding_the_same_trace_twice_adds_it_once(project_local_db: Path) -> None:
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        c.post(URL.format(name="kept"), json={"trace_ids": [trace_id], "create": True})
        r = c.post(URL.format(name="kept"), json={"trace_ids": [trace_id]})
    body = r.json()
    assert body["added"] == 0 and body["total_cases"] == 1
    assert body["skipped"] == [{"trace_id": trace_id, "reason": "already in this dataset"}]
    assert len(_rows(project_local_db, "kept")) == 1


def test_each_skipped_trace_says_why(project_local_db: Path) -> None:
    good = _run("It shipped Monday.")
    silent = _run("")  # the agent answered nothing: no gold answer to keep
    with _client(project_local_db) as c:
        r = c.post(
            URL.format(name="kept"),
            json={"trace_ids": [good, silent, "no-such-trace"], "create": True},
        )
    body = r.json()
    assert body["added"] == 1
    assert {s["trace_id"]: s["reason"] for s in body["skipped"]} == {
        "no-such-trace": "trace not found",
        silent: "no agent run with an answer to use as the expected output",
    }


def test_several_traces_are_appended_in_the_order_given(project_local_db: Path) -> None:
    first = _run("one", "q1")
    second = _run("two", "q2")
    with _client(project_local_db) as c:
        c.post(URL.format(name="kept"), json={"trace_ids": [second, first], "create": True})
    assert [r["input"] for r in _rows(project_local_db, "kept")] == ["q2", "q1"]


def test_existing_rows_keep_every_field(project_local_db: Path) -> None:
    trace_id = _run("It shipped Monday.")
    path = project_local_db.parent / "datasets" / "kept.jsonl"
    path.parent.mkdir()
    original = {"input": "Hours?", "expected_output": "9-5", "expected_trajectory": ["lookup"]}
    path.write_text(json.dumps(original) + "\n")
    with _client(project_local_db) as c:
        r = c.post(URL.format(name="kept"), json={"trace_ids": [trace_id]})
    assert r.json()["total_cases"] == 2
    assert _rows(project_local_db, "kept")[0] == original


def test_a_missing_dataset_is_created_only_when_asked(project_local_db: Path) -> None:
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        r = c.post(URL.format(name="nope"), json={"trace_ids": [trace_id]})
        assert r.status_code == 404
        assert not (project_local_db.parent / "datasets" / "nope.jsonl").exists()
        bad = c.post(URL.format(name="bad name"), json={"trace_ids": [trace_id], "create": True})
        assert bad.status_code == 400
        empty = c.post(URL.format(name="kept"), json={"trace_ids": [], "create": True})
        assert empty.status_code == 422


def test_a_trace_from_another_project_is_not_found(project_local_db: Path) -> None:
    trace_id = _run("It shipped Monday.")  # written under project "test-proj"
    with _client(project_local_db, project_id="someone-else") as c:
        r = c.post(URL.format(name="kept"), json={"trace_ids": [trace_id], "create": True})
    body = r.json()
    assert body["added"] == 0
    assert body["skipped"] == [{"trace_id": trace_id, "reason": "trace not found"}]


def test_the_dataset_then_evaluates(project_local_db: Path) -> None:
    """The point of it: the kept run is a case the agent can be scored on."""
    trace_id = _run("It shipped Monday.")
    with _client(project_local_db) as c:
        c.post(URL.format(name="kept"), json={"trace_ids": [trace_id], "create": True})
    path = project_local_db.parent / "datasets" / "kept.jsonl"
    assert len(Dataset.from_jsonl(path)) == 1
    agent = Agent(name="support", llm=TestModel(response="It shipped Monday."))
    results = evaluate(agent.run, str(path), scorers=["exact_match"], persist=False)
    assert results.case_counts["case_pass_count"] == 1
