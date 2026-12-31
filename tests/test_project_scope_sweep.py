"""A UI limited to one project never shows or changes another project's data (1.115.0).

``build_app(project_id=...)`` limits a UI on a database that several projects share. The
lists were right, but another project's trace still opened through its export and the replay
page, and its prompt could be read by version, edited and re-pointed. The older leak test
(``tests/e2e/test_project_scoping.py``) called none of those addresses, and one it did call
does not exist: "not found" counted as a pass.

So here every address of the server needs an entry, and its owner must see the data first.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent._internal.storage import SQLiteHelper  # noqa: E402
from fastaiagent.ui.db import init_local_db  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

WHEN = datetime.now(timezone.utc).isoformat()

# (method, address) -> (query or body, status for the owner). ``X`` is the owner's letter.
LIMITED: dict[tuple[str, str], tuple[Any, int]] = {
    ("GET", "/api/overview"): (None, 200),
    ("GET", "/api/traces"): (None, 200),
    ("GET", "/api/traces/threads"): (None, 200),
    ("GET", "/api/traces/compare"): ({"a": "trace-X", "b": "trace-X"}, 200),
    ("GET", "/api/traces/{trace_id}"): (None, 200),
    ("GET", "/api/traces/{trace_id}/spans"): (None, 200),
    ("GET", "/api/traces/{trace_id}/scores"): (None, 200),
    ("GET", "/api/traces/{trace_id}/export"): (
        {"include_attachments": True, "include_checkpoint_state": True},
        200,
    ),
    ("GET", "/api/traces/{trace_id}/spans/{span_id}/attachments"): (None, 200),
    ("GET", "/api/traces/{trace_id}/spans/{span_id}/attachments/{attachment_id}"): (
        {"full": True},
        200,
    ),
    ("GET", "/api/threads/{thread_id}"): (None, 200),
    ("GET", "/api/replay/{trace_id}"): (None, 200),
    ("GET", "/api/evals"): (None, 200),
    ("GET", "/api/evals/trend"): (None, 200),
    ("GET", "/api/evals/compare"): ({"a": "run-X", "b": "run-X"}, 200),
    ("GET", "/api/evals/{run_id}"): (None, 200),
    ("GET", "/api/evals/{run_id}/cases/{case_id}/media/{idx}"): (None, 200),
    ("GET", "/api/simulations"): (None, 200),
    ("GET", "/api/simulations/{run_id}"): (None, 200),
    ("GET", "/api/optimizes"): (None, 200),
    ("GET", "/api/optimizes/{run_id}"): (None, 200),
    ("GET", "/api/prompts"): (None, 200),
    ("GET", "/api/prompts/{slug}"): (None, 200),
    ("GET", "/api/prompts/{slug}/versions"): (None, 200),
    ("GET", "/api/prompts/{slug}/versions/{version}"): (None, 200),
    ("GET", "/api/prompts/{slug}/diff"): ({"a": 1, "b": 1}, 200),
    ("GET", "/api/prompts/{slug}/lineage"): (None, 200),
    ("GET", "/api/guardrail-events"): (None, 200),
    ("GET", "/api/guardrail-events/{event_id}"): (None, 200),
    ("GET", "/api/agents"): (None, 200),
    ("GET", "/api/agents/{name}"): (None, 200),
    ("GET", "/api/agents/{name}/tools"): (None, 200),
    ("GET", "/api/agents/{name}/dependencies"): (None, 200),
    ("GET", "/api/analytics"): ({"hours": 720}, 200),
    ("GET", "/api/analytics/costs"): ({"group_by": "agent", "period": "all"}, 200),
    ("GET", "/api/workflows"): (None, 200),
    ("GET", "/api/workflows/{runner_type}/{name}"): (None, 200),
    ("GET", "/api/executions/{execution_id}"): (None, 200),
    ("GET", "/api/executions/{execution_id}/idempotency-cache"): (None, 200),
    ("GET", "/api/pending-interrupts"): (None, 200),
    ("GET", "/api/filter-presets"): (None, 200),
    ("GET", "/api/learned_memory"): (None, 200),
    ("GET", "/api/learned_memory/scopes"): (None, 200),
    ("GET", "/api/kb/{name}/lineage"): (None, 200),
    # Changes: the last ones delete.
    ("POST", "/api/traces/{trace_id}/notes"): ({"note": "SECRET-X"}, 200),
    ("POST", "/api/traces/{trace_id}/favorite"): ({}, 200),
    ("POST", "/api/replay/{trace_id}/fork"): ({"step": 0}, 200),
    ("PATCH", "/api/guardrail-events/{event_id}/false-positive"): ({"false_positive": True}, 200),
    ("PUT", "/api/evals/{run_id}/cases/{case_id}/label"): ({"passed": True}, 200),
    ("POST", "/api/evals/{run_id}/rerun"): ({}, 409),  # the owner's was not started in the UI
    ("PUT", "/api/prompts/{slug}"): ({"template": "SECRET-X v2"}, 200),
    ("PUT", "/api/prompts/{slug}/aliases/{alias}"): ({"version": 1}, 200),
    ("PATCH", "/api/filter-presets/{preset_id}"): ({"name": "SECRET-X"}, 200),
    ("POST", "/api/executions/{execution_id}/resume"): ({"approved": True}, 503),  # no runner
    ("DELETE", "/api/prompts/{slug}/aliases/{alias}"): (None, 200),
    ("DELETE", "/api/prompts/{slug}"): (None, 200),
    ("DELETE", "/api/filter-presets/{preset_id}"): (None, 204),
    ("DELETE", "/api/traces/{trace_id}/notes"): (None, 200),
    ("DELETE", "/api/traces/{trace_id}"): (None, 200),
}

#: Addresses that need no entry above, and why. Tested on their own where it says so.
NOT_LIMITED = {
    "/api/auth/": "signing in",
    "/api/providers": "settings of this machine",
    "/api/playground/": "takes no stored record",
    "/api/filter-presets": "POST creates one in this project",
    "/api/traces/bulk-delete": "test_lists_of_ids",
    "/api/datasets": "files in the UI's own folder; from-traces is in test_lists_of_ids",
    "/api/kb": "files in the UI's own folder",
    "/api/replay/forks/": "a fork needs an own trace; compare is in test_compare",
    "/api/prompts/fragments/": "fragments are stored without a project",
    "/api/workflows/{runner_type}/{name}/topology": "drawn from a registered runner",
}


def _seed(path: Path, x: str) -> None:
    """One of everything for project ``x``. Every text holds ``SECRET-x``."""
    secret, trace, root = f"SECRET-{x}", f"trace-{x}", f"root-{x}"
    attributes = json.dumps(
        {
            "agent.name": f"agent-{x}",
            "agent.input": secret,
            "agent.output": secret,
            "agent.llm.config": json.dumps({"provider": "openai", "model": f"m-{secret}"}),
            "agent.thread_id": f"thread-{x}",
            "thread.id": f"thread-{x}",
            "fastaiagent.prompt.name": f"prompt-{x}",
            "gen_ai.request.model": f"m-{secret}",
        }
    )
    rows: list[tuple[str, dict[str, Any]]] = [
        ("spans", {"span_id": root, "trace_id": trace, "name": f"agent.agent-{x}"}),
        ("spans", {"span_id": f"wf-{x}", "trace_id": f"wf-{x}", "name": f"chain.chain-{x}"}),
        (
            "spans",
            {
                "span_id": f"kb-{x}",
                "trace_id": trace,
                "name": "retrieval.shared-kb",
                "parent_span_id": root,
            },
        ),
        (
            "trace_attachments",
            {
                "attachment_id": f"att-{x}",
                "trace_id": trace,
                "span_id": root,
                "media_type": "image/png",
                "size_bytes": 1,
                "full_data": secret.encode(),
                "metadata_json": f'{{"name": "{secret}"}}',
            },
        ),
        (
            "checkpoints",
            {
                "id": f"cp-{x}",
                "checkpoint_id": f"cp-{x}",
                "chain_name": f"chain-{x}",
                "execution_id": f"exec-{x}",
                "node_id": "n",
                "node_index": 0,
                "status": "interrupted",
                "state_snapshot": f'{{"k": "{secret}"}}',
                "node_input": "{}",
                "node_output": "{}",
                "iteration": 0,
                "iteration_counters": "{}",
                "interrupt_context": "{}",
                "agent_path": "",
            },
        ),
        (
            "pending_interrupts",
            {
                "execution_id": f"exec-{x}",
                "chain_name": f"chain-{x}",
                "node_id": "n",
                "reason": secret,
                "context": "{}",
                "agent_path": "",
            },
        ),
        (
            "idempotency_cache",
            {"execution_id": f"exec-{x}", "function_key": secret, "result": f'"{secret}"'},
        ),
        ("prompts", {"slug": f"prompt-{x}", "latest_version": "1", "updated_at": WHEN}),
        (
            "prompt_versions",
            {
                "slug": f"prompt-{x}",
                "version": "1",
                "template": secret,
                "variables": "[]",
                "fragments": "[]",
                "metadata": "{}",
                "created_by": "code",
            },
        ),
        (
            "eval_runs",
            {
                "run_id": f"run-{x}",
                "run_name": secret,
                "dataset_name": secret,
                "agent_name": f"agent-{x}",
                "scorers": "[]",
                "finished_at": WHEN,
                "pass_count": 1,
                "fail_count": 0,
                "pass_rate": 1.0,
                "metadata": "{}",
            },
        ),
        (
            "eval_cases",
            {
                "case_id": f"case-{x}",
                "run_id": f"run-{x}",
                "ordinal": 0,
                "input": f'"{secret}"',
                "expected_output": '"a"',
                "actual_output": f'"{secret}"',
                "trace_id": trace,
                "per_scorer": "{}",
            },
        ),
        ("eval_case_media", {"case_id": f"case-{x}", "idx": 0, "thumbnail": secret.encode()}),
        (
            "guardrail_events",
            {
                "event_id": f"event-{x}",
                "trace_id": trace,
                "span_id": root,
                "guardrail_name": secret,
                "guardrail_type": "code",
                "position": "output",
                "outcome": "passed",
                "message": secret,
                "agent_name": f"agent-{x}",
                "metadata": "{}",
            },
        ),
        (
            "sim_runs",
            {
                "run_id": f"sim-{x}",
                "run_name": secret,
                "agent_name": secret,
                "scenario_count": 1,
                "pass_count": 1,
                "fail_count": 0,
                "pass_rate": 1.0,
                "metadata": "{}",
            },
        ),
        (
            "sim_cases",
            {
                "case_id": f"sc-{x}",
                "run_id": f"sim-{x}",
                "ordinal": 0,
                "scenario_name": secret,
                "passed": 1,
                "criteria": "[]",
                "per_criterion": "[]",
                "transcript": f'["{secret}"]',
            },
        ),
        (
            "optimize_runs",
            {"run_id": f"opt-{x}", "run_name": secret, "agent_name": secret, "metadata": "{}"},
        ),
        (
            "optimize_iterations",
            {"iteration_id": f"it-{x}", "run_id": f"opt-{x}", "ordinal": 0, "rationale": secret},
        ),
        ("saved_filters", {"id": f"filter-{x}", "name": secret, "filters": "{}"}),
        (
            "learned_memory",
            {"scope": "user", "scope_id": secret, "fact": secret, "confidence": 1.0, "source": "x"},
        ),
    ]
    with SQLiteHelper(path) as db:
        for table, row in rows:
            row["project_id"] = f"project-{x}"
            known = {r["name"] for r in db.fetchall(f"PRAGMA table_info({table})")}
            for column in ("created_at", "started_at", "start_time", "end_time", "timestamp"):
                if column in known:
                    row.setdefault(column, WHEN)
            if table == "spans":
                row.update(status="OK", attributes=attributes, events="[]")
            assert set(row) <= known, (table, set(row) - known)
            marks = ", ".join("?" * len(row))
            db.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
            )
        db.execute("INSERT INTO prompt_aliases VALUES (?, 'production', '1')", (f"prompt-{x}",))


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The UI may edit prompts only in a database below the folder it runs in.
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / ".fastaiagent"
    folder.mkdir()
    db = folder / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db))
    init_local_db(db).close()
    _seed(db, "A")
    _seed(db, "B")
    return db


def _ui(path: Path, project: str | None) -> TestClient:
    return TestClient(build_app(db_path=str(path), no_auth=True, project_id=project))


def _call(client: TestClient, method: str, address: str, x: str) -> Any:
    extra = LIMITED[(method, address)][0]
    if isinstance(extra, dict):
        extra = {k: v.replace("X", x) if isinstance(v, str) else v for k, v in extra.items()}
    run = "sim" if "simul" in address else "opt" if "optim" in address else "run"
    name = "agent" if "agents" in address else "chain"
    url = address.format(
        trace_id=f"trace-{x}",
        span_id=f"root-{x}",
        attachment_id=f"att-{x}",
        thread_id=f"thread-{x}",
        run_id=f"{run}-{x}",
        case_id=f"case-{x}",
        idx=0,
        slug=f"prompt-{x}",
        version=1,
        alias="production",
        event_id=f"event-{x}",
        name="shared-kb" if "/kb/" in address else f"{name}-{x}",
        runner_type="chain",
        execution_id=f"exec-{x}",
        preset_id=f"filter-{x}",
    )
    if method == "GET":
        return client.get(url, params=extra)
    return client.request(method, url, json=extra)


def _rows_of(path: Path, x: str) -> list[str]:
    """Everything stored for project ``x``, to see that nothing changed."""
    with sqlite3.connect(path) as conn:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%fts%'"
            )
        ]
        found = [f"{t} {r!r}" for t in tables for r in conn.execute(f"SELECT * FROM {t}")]
    return sorted(r for r in found if f"-{x}" in r)


def _addresses() -> set[tuple[str, str]]:
    """From the API description: ``app.routes`` of FastAPI 0.170 no longer names each one."""
    paths = build_app(db_path=":memory:", no_auth=True).openapi()["paths"]
    return {
        (method.upper(), path)
        for path, methods in paths.items()
        if path.startswith("/api")
        for method in methods
    }


def test_every_address_has_an_entry() -> None:
    """A new address needs a case in ``LIMITED``, or a reason in ``NOT_LIMITED``."""
    addresses = _addresses()
    missing = {
        a for a in addresses - set(LIMITED) if not any(a[1].startswith(p) for p in NOT_LIMITED)
    }
    assert not missing
    assert not set(LIMITED) - addresses, "an entry for an address that does not exist"


@pytest.mark.parametrize(("method", "address"), list(LIMITED), ids=lambda v: str(v))
def test_only_the_owner(path: Path, method: str, address: str) -> None:
    before = _rows_of(path, "A")
    other = _call(_ui(path, "project-B"), method, address, "A")
    assert _rows_of(path, "A") == before, "another project's rows changed"
    if "{" in address and "/kb/" not in address and method != "GET":
        assert other.status_code == 404, other.text
    if other.status_code != 404:
        assert other.status_code == 200, other.text
        assert "SECRET-A" not in other.text and "agent-A" not in other.text
        if "{trace_id}" not in address:  # those repeat the id they were asked for
            assert "trace-A" not in other.text and "chain-A" not in other.text

    owner = _call(_ui(path, "project-A"), method, address, "A")
    assert owner.status_code == LIMITED[(method, address)][1], owner.text
    if method == "GET":
        assert "-A" in owner.text, "the owner must see it, or this case checks nothing"
        assert "-B" not in owner.text


def test_compare(path: Path) -> None:
    """The replay comparison takes the second trace as a query."""
    ui = _ui(path, "project-B")
    fork = ui.post("/api/replay/trace-B/fork", json={"step": 0}).json()["fork_id"]
    compare = f"/api/replay/forks/{fork}/compare"
    assert ui.get(compare, params={"against": "trace-A"}).status_code == 404
    assert "SECRET-B" in ui.get(compare, params={"against": "trace-B"}).text


def test_lists_of_ids(path: Path) -> None:
    before = _rows_of(path, "A")
    ui = _ui(path, "project-B")
    ids = {"trace_ids": ["trace-A"]}
    assert ui.post("/api/traces/bulk-delete", json=ids).json() == {"deleted": 0, "requested": 1}
    assert ui.post("/api/datasets", json={"name": "d"}).status_code == 201
    added = ui.post("/api/datasets/d/cases/from-traces", json=ids)
    assert added.json()["added"] == 0 and "SECRET-A" not in added.text
    assert _rows_of(path, "A") == before


def test_a_new_prompt_can_still_be_created(path: Path) -> None:
    ui = _ui(path, "project-B")
    assert ui.put("/api/prompts/brand-new", json={"template": "hi"}).status_code == 200
    assert ui.get("/api/prompts/brand-new").json()["template"] == "hi"


@pytest.mark.parametrize(("method", "address"), list(LIMITED), ids=lambda v: str(v))
def test_a_ui_without_a_project_still_opens_everything(
    path: Path, method: str, address: str
) -> None:
    """``fastaiagent ui`` passes no project."""
    for x in ("A", "B"):
        answer = _call(_ui(path, None), method, address, x)
        assert answer.status_code == LIMITED[(method, address)][1], answer.text
