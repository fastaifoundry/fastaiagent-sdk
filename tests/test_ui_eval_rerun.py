"""Run a UI-started eval again, and what Compare says about the pair (1.108.0).

The loop a developer wants is: change something, run the same eval, see what
moved. From the Local UI that meant reopening the dataset, re-picking the agent
and re-entering every scorer by hand. A run started from the UI now keeps the
request that produced it (``metadata.run_request``), and
``POST /api/evals/{run_id}/rerun`` repeats it: the dataset file as it is now,
the registered agent as this server loaded it, the same scorers.

Compare also says two things it left unsaid: that a matched case's expected
answer changed between the runs, and that both runs used the same agent
definition.

Real FastAPI ``TestClient``, real agents over ``TestModel``, real files, real
SQLite. No mocks.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("itsdangerous")

from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent.agent import Agent  # noqa: E402
from fastaiagent.eval import evaluate  # noqa: E402
from fastaiagent.testing import TestModel  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

ROWS = [
    {"input": "Where is A1?", "expected_output": "shipped"},
    {"input": "Where is B2?", "expected_output": "shipped"},
]
SCORERS: list[Any] = [
    "contains",
    {"type": "builtin", "name": "regex_match", "params": {"pattern": "shipped"}},
]


def _dataset(db: Path, rows: list[dict[str, Any]] = ROWS) -> Path:
    path = db.parent / "datasets" / "orders.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _client(db: Path, *, prompt: str = "Answer briefly.", agents: bool = True) -> TestClient:
    agent = Agent(
        name="support", system_prompt=prompt, llm=TestModel(response="It shipped Monday.")
    )
    app = build_app(
        db_path=str(db),
        auth_path=db.parent / "auth.json",
        no_auth=True,
        runners=[agent] if agents else None,
    )
    return TestClient(app)


def _first_run(c: TestClient, **body: Any) -> str:
    payload = {"agent_name": "support", "scorers": SCORERS, **body}
    r = c.post("/api/datasets/orders/run-eval", json=payload)
    assert r.status_code == 200, r.text
    return str(r.json()["run_id"])


def _run_row(db: Path, run_id: str) -> dict[str, Any]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM eval_runs WHERE run_id = ?", (run_id,)).fetchone())
    row["metadata"] = json.loads(row["metadata"] or "{}")
    row["scorers"] = json.loads(row["scorers"] or "[]")
    return row


def test_a_ui_run_is_repeated_with_its_dataset_agent_and_scorers(
    project_local_db: Path,
) -> None:
    _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c, run_name="nightly")
        r = c.post(f"/api/evals/{first}/rerun")
    assert r.status_code == 200, r.text
    body = r.json()
    second = body["run_id"]
    assert second != first and body["rerun_of"] == first
    assert body["mode"] == "agent" and body["total_cases"] == 2

    a, b = _run_row(project_local_db, first), _run_row(project_local_db, second)
    for key in ("run_name", "dataset_name", "agent_name", "kind", "scorers"):
        assert a[key] == b[key], key
    assert b["scorers"] == ["contains", "regex_match"]
    assert b["metadata"]["rerun_of"] == first
    assert "rerun_of" not in a["metadata"]
    expected_request = {
        "dataset": "orders",
        "agent_name": "support",
        "mode": "agent",
        "scorers": [
            "contains",
            {"type": "builtin", "name": "regex_match", "params": {"pattern": "shipped"}},
        ],
        "run_name": "nightly",
    }
    assert a["metadata"]["run_request"] == expected_request
    assert b["metadata"]["run_request"] == expected_request


def test_a_rerun_can_itself_be_run_again(project_local_db: Path) -> None:
    _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c)
        second = c.post(f"/api/evals/{first}/rerun").json()["run_id"]
        third = c.post(f"/api/evals/{second}/rerun")
    assert third.status_code == 200, third.text
    assert third.json()["rerun_of"] == second


def test_a_dataset_check_is_repeated_as_a_dataset_check(project_local_db: Path) -> None:
    _dataset(project_local_db)
    with _client(project_local_db) as c:
        r = c.post("/api/datasets/orders/run-eval", json={"mode": "echo", "scorers": ["contains"]})
        again = c.post(f"/api/evals/{r.json()['run_id']}/rerun")
    assert again.status_code == 200, again.text
    assert again.json()["mode"] == "echo" and again.json()["kind"] == "ui-echo"


def test_the_rerun_uses_the_dataset_as_it_is_now(project_local_db: Path) -> None:
    path = _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c)
        extra = {"input": "Where is C3?", "expected_output": "shipped"}
        path.write_text(path.read_text() + json.dumps(extra) + "\n")
        again = c.post(f"/api/evals/{first}/rerun").json()
        cmp = c.get("/api/evals/compare", params={"a": first, "b": again["run_id"]}).json()
    assert again["total_cases"] == 3
    assert [case["input"] for case in cmp["only_in_b"]] == ["Where is C3?"]
    assert cmp["expected_changed"] == 0


def test_compare_counts_cases_whose_expected_answer_changed(project_local_db: Path) -> None:
    path = _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c)
        edited = [{**ROWS[0], "expected_output": "delivered"}, ROWS[1]]
        path.write_text("".join(json.dumps(r) + "\n" for r in edited))
        second = c.post(f"/api/evals/{first}/rerun").json()["run_id"]
        cmp = c.get("/api/evals/compare", params={"a": first, "b": second}).json()
        same = c.get("/api/evals/compare", params={"a": first, "b": first}).json()
    assert cmp["expected_changed"] == 1
    assert cmp["only_in_a"] == [] and cmp["only_in_b"] == []
    assert same["expected_changed"] == 0


def test_compare_says_whether_the_agent_definition_is_the_same(project_local_db: Path) -> None:
    """The server runs the agent it loaded at start. A rerun on the same server
    is the same definition; after a restart with an edited prompt it is not."""
    _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c)
        second = c.post(f"/api/evals/{first}/rerun").json()["run_id"]
        assert c.get("/api/evals/compare", params={"a": first, "b": second}).json()[
            "same_agent_version"
        ]
    with _client(project_local_db, prompt="Answer in one word.") as restarted:
        third = restarted.post(f"/api/evals/{first}/rerun").json()["run_id"]
        cmp = restarted.get("/api/evals/compare", params={"a": first, "b": third}).json()
    assert cmp["same_agent_version"] is False


def test_a_run_from_code_is_refused_with_the_reason(project_local_db: Path) -> None:
    results = evaluate(lambda q: "shipped", ROWS, scorers=["contains"])
    with _client(project_local_db) as c:
        r = c.post(f"/api/evals/{results.run_id}/rerun")
        compare = c.get(
            "/api/evals/compare", params={"a": results.run_id, "b": results.run_id}
        ).json()
    assert r.status_code == 409
    assert "not started from the Local UI" in r.json()["detail"]
    # A plain function has no fingerprint: "the same" cannot be claimed.
    assert compare["same_agent_version"] is False


def test_what_the_request_needs_must_still_be_there(project_local_db: Path) -> None:
    path = _dataset(project_local_db)
    with _client(project_local_db) as c:
        first = _first_run(c)
        assert c.post("/api/evals/no-such-run/rerun").status_code == 404
    with _client(project_local_db, agents=False) as without_agent:
        r = without_agent.post(f"/api/evals/{first}/rerun")
        assert r.status_code == 404 and "not registered" in r.json()["detail"]
    path.unlink()
    with _client(project_local_db) as c:
        r = c.post(f"/api/evals/{first}/rerun")
        assert r.status_code == 404 and "orders" in r.json()["detail"]


def test_a_scorer_spec_cannot_carry_a_key_into_the_saved_request(
    project_local_db: Path,
) -> None:
    _dataset(project_local_db)
    with _client(project_local_db) as c:
        r = c.post(
            "/api/datasets/orders/run-eval",
            json={
                "agent_name": "support",
                "scorers": [{"type": "builtin", "name": "contains", "api_key": "sk-nope"}],
            },
        )
    assert r.status_code == 422
    with sqlite3.connect(project_local_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0] == 0
