"""Every path that saves a run records the same facts about it (1.107.0).

Three facts were each fixed on the path being looked at, and missed on the rest:

* the id on a case's traces is the id its run is saved under (1.89.0, done for
  ``evaluate()`` and the pytest plugin);
* a run a scripted model answered stays local (1.104.0, the same two paths);
* a run has its own start and end times (1.89.0, ``evaluate()`` only).

``fastaiagent eval run --db`` and the Local UI's **Run eval** call
``evaluate(persist=False)`` and save the run themselves. Both saved it under a
new id and without the scripted-model mark, so a connected install offered a
scripted run to the plane; the CLI also dropped the dataset name. The pytest
plugin, ``simulate()`` and ``optimize()`` wrote the save time as both start and
end, and AutoLLM stored ``{"improved": ...}`` where its settings belong.

This file sweeps the paths instead of testing one. A new path that saves an eval
run gets an entry in ``EVAL_PATHS``.

Real CLI, real FastAPI ``TestClient``, real pytest sessions (``pytester``), real
tracing and SQLite, and the HTTP stand-in for the plane
(``tests/_governance_plane.py``). No mocks.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import fastaiagent as fa
from fastaiagent.agent import Agent
from fastaiagent.eval import evaluate
from fastaiagent.eval.llm_judge import LLMJudge
from fastaiagent.testing import TestModel
from tests._governance_plane import GovPlane, reset_connection, serve

pytest_plugins = ["pytester"]

CASES = [{"input": "say hi", "expected_output": "hi"}]
INGEST = "POST /public/v1/eval/runs/ingest"

_TARGET = """
from fastaiagent.agent import Agent
from fastaiagent.testing import TestModel

scripted = Agent(name="greeter", llm=TestModel(response="hi"))

def plain(text):
    return "hi"
"""


# ── the paths ────────────────────────────────────────────────────────────────


def _dataset(db: Path) -> Path:
    """``greet.jsonl`` where the Local UI looks for datasets: beside the db."""
    folder = db.parent / "datasets"
    folder.mkdir(exist_ok=True)
    path = folder / "greet.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in CASES))
    return path


def _agent_fn(scripted: bool) -> Callable[..., Any]:
    if scripted:
        return Agent(name="greeter", llm=TestModel(response="hi")).run
    return lambda text: "hi"


def _via_evaluate(db: Path, scripted: bool) -> str:
    results = evaluate(_agent_fn(scripted), str(_dataset(db)), scorers=["exact_match"])
    assert results.run_id
    return results.run_id


def _via_persist_local(db: Path, scripted: bool) -> str:
    """A caller that saves the run itself, as the CLI and the UI do."""
    results = evaluate(
        _agent_fn(scripted), str(_dataset(db)), scorers=["exact_match"], persist=False
    )
    return results.persist_local()


def _via_cli_db(db: Path, scripted: bool) -> str:
    from fastaiagent.cli.main import app

    target = db.parent / "sweep_target.py"
    target.write_text(_TARGET)
    run_name = f"cli-{uuid.uuid4().hex[:8]}"
    result = CliRunner().invoke(
        app,
        [
            "eval",
            "run",
            "--agent",
            f"{target}:{'scripted' if scripted else 'plain'}",
            "--dataset",
            str(_dataset(db)),
            "--scorers",
            "exact_match",
            "--db",
            str(db),
            "--run-name",
            run_name,
        ],
    )
    assert result.exit_code == 0, result.output
    with sqlite3.connect(db) as conn:
        (run_id,) = conn.execute(
            "SELECT run_id FROM eval_runs WHERE run_name = ?", (run_name,)
        ).fetchone()
    return str(run_id)


def _via_ui_run_eval(db: Path, scripted: bool) -> str:
    """The Datasets page's **Run eval**. With no scripted agent it is a dataset
    check (inputs echoed back): the one UI run no model answers."""
    pytest.importorskip("fastapi")
    pytest.importorskip("itsdangerous")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    _dataset(db)
    agent = Agent(name="greeter", llm=TestModel(response="hi"))
    app = build_app(
        db_path=str(db), auth_path=db.parent / "auth.json", no_auth=True, runners=[agent]
    )
    body: dict[str, Any] = (
        {"agent_name": "greeter", "scorers": ["exact_match"]}
        if scripted
        else {"mode": "echo", "scorers": ["exact_match"]}
    )
    with TestClient(app) as client:
        response = client.post("/api/datasets/greet/run-eval", json=body)
    assert response.status_code == 200, response.text
    return str(response.json()["run_id"])


EVAL_PATHS: dict[str, Callable[[Path, bool], str]] = {
    "evaluate": _via_evaluate,
    "persist_local": _via_persist_local,
    "cli_db": _via_cli_db,
    "ui_run_eval": _via_ui_run_eval,
}


# ── fixtures and readers ─────────────────────────────────────────────────────


@pytest.fixture
def project_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """``isolated_local_db``, but inside a ``.fastaiagent`` folder: the Local UI
    finds a project's datasets beside its db only there."""
    from fastaiagent._internal import instance as _instance
    from fastaiagent._internal import project as _project
    from fastaiagent._internal.config import reset_config

    db_path = tmp_path / ".fastaiagent" / "local.db"
    db_path.parent.mkdir()
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    reset_config()
    _project.set_project_id("test-proj")
    _instance.reset_for_testing()
    try:
        yield db_path
    finally:
        _instance.reset_for_testing()
        _project.reset_for_testing()
        reset_config()


@pytest.fixture
def traced(project_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from fastaiagent.trace import otel

    monkeypatch.delenv("FASTAIAGENT_TRACE_ENABLED", raising=False)
    otel.reset()
    yield project_db
    otel.reset()


@pytest.fixture
def plane(project_db: Path) -> Iterator[tuple[GovPlane, Path]]:
    """Connected, with eval export on (the default once connected)."""
    with serve() as (state, url):
        fa.connect(api_key="fa_k_sweep", target=url)
        try:
            from fastaiagent.eval.platform_export import eval_export_enabled

            assert eval_export_enabled()
            yield state, project_db
        finally:
            from fastaiagent.eval.platform_export import get_eval_exporter

            get_eval_exporter().shutdown()
            reset_connection()


def _row(db: Path, table: str, run_id: str) -> dict[str, Any]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(f"SELECT * FROM {table} WHERE run_id = ?", (run_id,)).fetchone()
    assert row is not None, f"no {table} row for {run_id}"
    return dict(row)


def _meta(db: Path, run_id: str) -> dict[str, Any]:
    meta: dict[str, Any] = json.loads(_row(db, "eval_runs", run_id)["metadata"] or "{}")
    return meta


def _run_ids_on_case_traces(db: Path, run_id: str) -> set[str]:
    with sqlite3.connect(db) as conn:
        trace_ids = [
            t
            for (t,) in conn.execute("SELECT trace_id FROM eval_cases WHERE run_id = ?", (run_id,))
        ]
        assert trace_ids and all(trace_ids), "the case has no agent trace to check"
        marks = ",".join("?" * len(trace_ids))
        spans = conn.execute(
            f"SELECT attributes FROM spans WHERE trace_id IN ({marks})", trace_ids
        ).fetchall()
    assert spans, "no spans were recorded for the case's trace"
    stamped = {json.loads(a or "{}").get("fastaiagent.eval.run_id") for (a,) in spans}
    return {s for s in stamped if s}


# ── the id on the traces is the id of the run ────────────────────────────────


@pytest.mark.parametrize("path", list(EVAL_PATHS))
def test_the_saved_run_has_the_id_on_its_traces(traced: Path, path: str) -> None:
    run_id = EVAL_PATHS[path](traced, True)
    assert _run_ids_on_case_traces(traced, run_id) == {run_id}


def test_saving_one_result_twice_still_gives_two_runs(traced: Path) -> None:
    """Only the first save takes the id on the traces; a second is a new run,
    as it always was, not a primary-key error."""
    results = evaluate(_agent_fn(True), CASES, scorers=["exact_match"], persist=False)
    first = results.persist_local()
    second = results.persist_local()
    assert first != second
    assert _run_ids_on_case_traces(traced, first) == {first}
    assert _row(traced, "eval_runs", second)["run_id"] == second


# ── the dataset file is named ────────────────────────────────────────────────


@pytest.mark.parametrize("path", list(EVAL_PATHS))
def test_the_run_names_its_dataset_file(project_db: Path, path: str) -> None:
    run_id = EVAL_PATHS[path](project_db, True)
    assert _row(project_db, "eval_runs", run_id)["dataset_name"] == "greet.jsonl"


# ── a scripted run stays local ───────────────────────────────────────────────


@pytest.mark.parametrize("path", list(EVAL_PATHS))
def test_a_scripted_run_stays_local(plane: Any, path: str) -> None:
    state, db = plane
    run_id = EVAL_PATHS[path](db, True)
    assert _meta(db, run_id).get("scripted_models") is True
    assert _row(db, "eval_runs", run_id)["synced"] == 1  # handled: never queued
    time.sleep(0.5)
    assert INGEST not in state.paths


@pytest.mark.parametrize("path", list(EVAL_PATHS))
def test_a_run_no_script_answered_is_not_marked(plane: Any, path: str) -> None:
    """The other half: the mark must not spread to runs a script never touched.
    The CLI records a verdict, which offers the run at once; the rest queue it."""
    state, db = plane
    run_id = EVAL_PATHS[path](db, False)
    assert "scripted_models" not in _meta(db, run_id)
    if path == "cli_db":
        deadline = time.monotonic() + 10
        while INGEST not in state.paths and time.monotonic() < deadline:
            time.sleep(0.05)
        assert INGEST in state.paths
    else:
        assert _row(db, "eval_runs", run_id)["synced"] == 0


# ── a run has its own start and end ──────────────────────────────────────────

_SUITE = """
import os
os.environ["FASTAIAGENT_LOCAL_DB"] = r"{db}"
from fastaiagent._internal.config import reset_config
reset_config()

from fastaiagent.agent import Agent
from fastaiagent.eval import case
from fastaiagent.testing import TestModel

@case(input="hello", expected="hi")
def test_a(evaluate_one):
    evaluate_one(Agent(name="g", llm=TestModel(response="hi", delay_ms=40)).run,
                 scorers=["exact_match"])
"""


def test_a_pytest_session_run_has_its_own_times(pytester: pytest.Pytester, tmp_path: Path) -> None:
    db = tmp_path / "plugin.db"
    pytester.makepyfile(_SUITE.format(db=db))
    assert pytester.runpytest("--no-header", "-p", "no:randomly").ret == 0
    os.environ.pop("FASTAIAGENT_LOCAL_DB", None)
    with sqlite3.connect(db) as conn:
        started, finished = conn.execute(
            "SELECT started_at, finished_at FROM eval_runs ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert started < finished, "both were the save time"


def test_a_simulation_run_has_its_own_times(isolated_local_db: Path) -> None:
    from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate

    agent = Agent(name="bot", llm=TestModel(response="reply", delay_ms=40))
    judge = LLMJudge(llm=TestModel(response=json.dumps({"score": 1.0, "reasoning": "ok"})))
    scenario = Scenario(name="s1", user=SimulatedUser(script=["hi"]), success_criteria=["ok"])
    results = simulate(scenario, agent, judge=judge)
    assert results.run_id
    row = _row(isolated_local_db, "sim_runs", results.run_id)
    assert row["started_at"] < row["finished_at"], "both were the save time"


def _autollm_run(config: Any) -> Any:
    from fastaiagent.optimize import optimize

    agent = Agent(name="triage", system_prompt="Answer.", llm=TestModel(response="ok", delay_ms=5))
    cases = [{"input": f"question {i}", "expected_output": "ok"} for i in range(16)]
    report = optimize(agent, cases, ["exact_match"], config=config)
    assert report.run_id
    return report


def test_an_autollm_run_has_its_own_times(isolated_local_db: Path) -> None:
    from fastaiagent.optimize import OptimizeConfig

    report = _autollm_run(OptimizeConfig(levers=("fewshot",), max_iterations=1, patience=1))
    row = _row(isolated_local_db, "optimize_runs", report.run_id)
    assert row["started_at"] < row["finished_at"], "both were the save time"


# ── an AutoLLM run records the settings it ran with ──────────────────────────


def test_an_autollm_run_records_its_settings(isolated_local_db: Path) -> None:
    from fastaiagent.optimize import OptimizeConfig

    config = OptimizeConfig(
        levers=("fewshot",), max_iterations=1, patience=1, seed=7, candidates_per_iteration=2
    )
    report = _autollm_run(config)
    saved = json.loads(_row(isolated_local_db, "optimize_runs", report.run_id)["config"])
    assert saved["max_iterations"] == 1
    assert saved["patience"] == 1
    assert saved["seed"] == 7
    assert saved["candidates_per_iteration"] == 2
    assert saved["levers"] == ["fewshot"]
    assert saved["splits"] == [0.5, 0.25, 0.25]
    # What the column held before, kept for anything that reads it.
    assert saved["improved"] is report.improved
    # The few-shot lever calls no proposer, so none is named.
    assert "proposer_model" not in saved


def test_an_autollm_run_names_the_proposer_the_instructions_lever_used(
    isolated_local_db: Path,
) -> None:
    from fastaiagent.optimize import OptimizeConfig, optimize

    agent = Agent(name="triage", system_prompt="Answer.", llm=TestModel(response="ok"))
    cases = [{"input": f"question {i}", "expected_output": "ok"} for i in range(16)]
    report = optimize(
        agent,
        cases,
        ["exact_match"],
        config=OptimizeConfig(max_iterations=1, patience=1),
        proposer_llm=TestModel(response="not a rewrite", model="proposer-x"),
    )
    assert report.run_id
    saved = json.loads(_row(isolated_local_db, "optimize_runs", report.run_id)["config"])
    assert saved["levers"] == ["instructions"]
    assert saved["proposer_model"] == "proposer-x"


def test_every_autollm_setting_is_described() -> None:
    """``describe()`` names each field by hand, so a new one is not saved until
    someone decides it may be. This is where that decision gets made."""
    from dataclasses import fields

    from fastaiagent.optimize import OptimizeConfig

    assert set(OptimizeConfig().describe()) == {f.name for f in fields(OptimizeConfig)}


def test_saved_autollm_settings_describe_a_judge_without_its_key() -> None:
    from fastaiagent.llm import LLMClient
    from fastaiagent.optimize import OptimizeConfig

    secret = "sk-proj-SHOULDNEVERBESTORED0123456789"
    judge = LLMJudge(
        name="tone",
        criteria="polite",
        llm=LLMClient(provider="openai", model="gpt-4o-mini", api_key=secret),
    )
    described = OptimizeConfig(selection_judge=judge, audit_judge=judge).describe()
    assert described["selection_judge"]["model"] == "gpt-4o-mini"
    assert described["audit_judge"]["criteria"] == "polite"
    assert secret not in json.dumps(described)
