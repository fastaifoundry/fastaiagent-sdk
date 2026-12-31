"""What is started in a UI limited to one project is filed under that project (1.115.0).

``build_app(project_id="refund-bot")`` shows one project of a shared database. Started from
another folder, it filed what was started in it under that folder's project instead, and
so did not show it: a rerun, a Playground call, an evaluation or a resumed run was missing
from its list, and its own page answered 404.

Two things must not change. The runs of the program that hosts the UI stay where they are.
And what the UI's process sent to the plane before, it still sends: each sender reads only
its own project's queue, so it is told which of the other project's records are its own. It
must not send the rest of that queue, whose program may be connected to another workspace.

Scripted models here. On real models and a real plane:
``tests/e2e/test_limited_ui_files_its_runs_live.py``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

import fastaiagent as fa
from fastaiagent._internal import project
from fastaiagent.chain.checkpoint import Checkpoint
from fastaiagent.checkpointers import SQLiteCheckpointer, platform_replica
from fastaiagent.client import _connection
from fastaiagent.testing import FunctionModel
from fastaiagent.trace.hitl_export import HitlEventExporter
from fastaiagent.trace.platform_export import PlatformSpanExporter
from fastaiagent.trace.storage import TraceStore
from fastaiagent.ui.server import build_app
from tests._sse_provider import Reply, SSEProvider

UI, HOST = "refund-bot", "console"
ANSWER = {
    "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _chunk(text: str) -> tuple[None, dict[str, Any]]:
    return None, {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


@fa.tool(name="refund", description="Refund an order")
def refund(order_id: str) -> str:
    return "approved" if fa.interrupt("approve", {"order": order_id}).approved else "denied"


def _agent(db: Path) -> fa.Agent:
    def reply(messages: list[Any]) -> Any:
        if "refund" in str(messages[-1].content):
            return "", [{"name": "refund", "arguments": {"order_id": "42"}}]
        return "done"

    return fa.Agent(
        name="helper",
        llm=FunctionModel(reply),
        tools=[refund],
        checkpointer=SQLiteCheckpointer(db_path=str(db)),
    )


def _plain(server: SSEProvider) -> fa.Agent:
    """An agent a replay can rebuild: its model is a real client of ``server``."""
    llm = fa.LLMClient(provider="custom", model="m", base_url=server.url, api_key="stub")
    return fa.Agent(name="plain", llm=llm)


@pytest.fixture
def db(project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A database this process shares, in which its own project is ``console``."""
    monkeypatch.setenv("OPENAI_API_KEY", "stub")  # a rerun reads the key from here
    project.set_project_id(HOST)
    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _q(db: Path, sql: str, *params: Any) -> list[Any]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [row[0] if len(row) == 1 else row for row in conn.execute(sql, params)]
    finally:
        conn.close()


def _as(name: str, run: Any) -> Any:
    """Run ``run()`` as the program of project ``name`` would."""
    project.set_project_id(name)
    try:
        return run()
    finally:
        project.set_project_id(HOST)


def _ui(db: Path, project_id: str | None = UI) -> TestClient:
    app = build_app(db_path=str(db), no_auth=True, project_id=project_id, runners=[_agent(db)])
    return TestClient(app)


def _projects(db: Path, *traces: str) -> set[str]:
    marks = ", ".join("?" * len(traces))
    return set(_q(db, f"SELECT project_id FROM spans WHERE trace_id IN ({marks})", *traces))


def _playground(url: str) -> dict[str, Any]:
    return {
        "provider": "custom",
        "model": "m",
        "prompt_template": "hi",
        "base_url": url,
        "api_key": "stub",
    }


# --- what the UI can start: each returns the trace id, or the eval run's id ---


def _rerun(ui: TestClient, db: Path, server: SSEProvider) -> str:
    server.script(Reply(body=ANSWER))
    trace = _as(UI, lambda: _plain(server).run("hello")).trace_id
    fork = ui.post(f"/api/replay/{trace}/fork", json={"step": 0}).json()["fork_id"]
    answer = ui.post(f"/api/replay/forks/{fork}/rerun", json={})
    assert answer.status_code == 200, answer.text
    new = str(answer.json()["new_trace_id"])
    compared = ui.get(f"/api/replay/forks/{fork}/compare", params={"against": new})
    assert compared.status_code == 200, compared.text
    return new


def _playground_run(ui: TestClient, db: Path, server: SSEProvider) -> str:
    server.script(Reply(body=ANSWER))
    answer = ui.post("/api/playground/run", json=_playground(server.url))
    assert answer.status_code == 200, answer.text
    return str(answer.json()["trace_id"])


def _playground_stream(ui: TestClient, db: Path, server: SSEProvider) -> str:
    server.script(Reply(events=[_chunk("a"), _chunk("b"), (None, "[DONE]")]))
    answer = ui.post("/api/playground/stream", json=_playground(server.url))
    assert "event: done" in answer.text, answer.text
    return str(_q(db, "SELECT DISTINCT trace_id FROM spans")[-1])


def _resume(ui: TestClient, db: Path, server: SSEProvider) -> str:
    paused = _as(UI, lambda: _agent(db).run("refund order 42"))
    assert paused.status == "paused"
    answer = ui.post(f"/api/executions/{paused.execution_id}/resume", json={"approved": True})
    assert answer.status_code == 200, answer.text
    assert set(_q(db, "SELECT project_id FROM checkpoints")) == {UI}
    return str(answer.json()["trace_id"])


def _evaluation(ui: TestClient, **body: Any) -> str:
    if ui.get("/api/datasets/greet").status_code != 200:
        ui.post("/api/datasets", json={"name": "greet"})
        ui.post("/api/datasets/greet/cases", json={"input": "a", "expected_output": "a"})
    body = {"agent_name": "helper", "scorers": ["exact_match"], **body}
    answer = ui.post("/api/datasets/greet/run-eval", json=body)
    assert answer.status_code == 200, answer.text
    return str(answer.json()["run_id"])


STARTED = {
    "rerun": _rerun,
    "playground run": _playground_run,
    "playground stream": _playground_stream,
    "resumed run": _resume,
}


@pytest.fixture
def server() -> Iterator[SSEProvider]:
    provider = SSEProvider().start()
    yield provider
    provider.stop()


# A resumed run in a UI that is not limited: test_a_ui_that_is_not_limited_files_as_before.
@pytest.mark.parametrize(
    ("what", "limited"),
    [*((what, UI) for what in STARTED), *((what, None) for what in list(STARTED)[:3])],
)
def test_a_run_started_in_the_ui_is_shown_there(
    what: str, limited: str | None, db: Path, server: SSEProvider
) -> None:
    ui = _ui(db, limited)
    trace = STARTED[what](ui, db, server)
    assert _projects(db, trace) == {limited or HOST}
    assert ui.get(f"/api/traces/{trace}").status_code == 200
    rows = ui.get("/api/traces", params={"page_size": 100}).json()["rows"]
    assert trace in {row["trace_id"] for row in rows}


def test_an_evaluation_is_shown_and_can_be_run_again(db: Path) -> None:
    ui = _ui(db)
    first = _evaluation(ui)
    answer = ui.post(f"/api/evals/{first}/rerun")
    assert answer.status_code == 200, answer.text
    listed = {row["run_id"] for row in ui.get("/api/evals").json()["rows"]}
    assert listed == {first, answer.json()["run_id"]}
    for table in ("eval_runs", "eval_cases", "spans"):
        assert set(_q(db, f"SELECT project_id FROM {table}")) == {UI}, table


def test_a_ui_that_is_not_limited_files_as_before(db: Path) -> None:
    ui = _ui(db, None)
    paused = _agent(db).run("refund order 42")
    ui.post(f"/api/executions/{paused.execution_id}/resume", json={"approved": True})
    _evaluation(ui)
    for table in ("spans", "checkpoints", "eval_runs"):
        assert set(_q(db, f"SELECT project_id FROM {table}")) == {HOST}, table


def test_the_hosts_own_runs_do_not_move(
    db: Path, server: SSEProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before, during and after a request, in another task and in another thread."""
    asked, go = threading.Event(), threading.Event()
    answer_next = server._next

    def held() -> Reply:
        asked.set()
        assert go.wait(10)
        return answer_next()

    server.script(Reply(body=ANSWER))
    trace = _as(UI, lambda: _plain(server).run("hello")).trace_id
    monkeypatch.setattr(server, "_next", held)
    agent, ui, mine = _agent(db), _ui(db), []

    async def main() -> Any:
        fork = ui.post(f"/api/replay/{trace}/fork", json={"step": 0}).json()["fork_id"]
        mine.append((await agent.arun("before")).trace_id)
        request = asyncio.create_task(
            asyncio.to_thread(ui.post, f"/api/replay/forks/{fork}/rerun", json={})
        )
        assert await asyncio.to_thread(asked.wait, 10)
        mine.append((await agent.arun("during")).trace_id)
        mine.append((await asyncio.to_thread(agent.run, "in a thread")).trace_id)
        go.set()
        answer = await request
        mine.append((await agent.arun("after")).trace_id)
        return answer

    answer = asyncio.run(main())
    assert answer.status_code == 200, answer.text
    assert _projects(db, *mine) == {HOST}
    assert _projects(db, answer.json()["new_trace_id"]) == {UI}


def test_two_uis_in_one_program_keep_apart(db: Path, server: SSEProvider) -> None:
    server.script(Reply(body=ANSWER))
    for name in ("weather", UI, "weather"):
        trace = _playground_run(_ui(db, name), db, server)
        assert _projects(db, trace) == {name}


def test_a_job_scope_inside_a_request_wins(db: Path) -> None:
    from fastaiagent._internal.scope import ui_project_id

    token = ui_project_id.set(UI)
    try:
        with fa.job_scope(project="job"):
            assert project.safe_get_project_id() == project.get_project_id() == "job"
        assert project.safe_get_project_id() == project.get_project_id() == UI
    finally:
        ui_project_id.reset(token)
    assert project.safe_get_project_id() == project.get_project_id() == HOST


def test_a_stream_the_reader_left_is_filed_right(db: Path, server: SSEProvider) -> None:
    """A real server, and a real connection that closes after the first piece. Python
    then ends the stream when it gets to it, or at the latest when the server stops:
    outside the request."""
    import httpx
    import uvicorn

    server.script(Reply(events=[_chunk("word ") for _ in range(2000)]))
    app = build_app(db_path=str(db), no_auth=True, project_id=UI)
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    try:
        _until(lambda: web.started)
        port = web.servers[0].sockets[0].getsockname()[1]
        with httpx.stream(
            "POST",
            f"http://127.0.0.1:{port}/api/playground/stream",
            json=_playground(server.url),
        ) as answer:
            next(answer.iter_raw())
    finally:
        web.should_exit = True
        thread.join(20)
    names = dict(_q(db, "SELECT name, project_id FROM spans"))
    assert names["playground.run"] == UI and set(names.values()) == {UI}


# --- what goes to the plane ---


@pytest.fixture
def plane(db: Path, capture_server: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    for exporter in (PlatformSpanExporter, HitlEventExporter):
        monkeypatch.setattr(exporter, "_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(platform_replica, "_BACKOFF_BASE", 0.0)
    # What the other program has waiting: this process must not touch it.
    _as(UI, lambda: _theirs(db))
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    return capture_server


THEIR_SPAN, THEIR_CHECKPOINT = "f" * 16, "their-checkpoint"


def _theirs(db: Path) -> None:
    store = TraceStore(str(db))
    store._db.execute(
        "INSERT INTO spans (span_id, trace_id, name, start_time, end_time, status, attributes, "
        "events, project_id, synced) VALUES (?, 't', 'theirs', '2026-12-31T00:00:00+00:00', "
        "'2026-12-31T00:00:01+00:00', 'OK', '{}', '[]', ?, 0)",
        (THEIR_SPAN, UI),
    )
    SQLiteCheckpointer(db_path=str(db)).put(
        Checkpoint(checkpoint_id=THEIR_CHECKPOINT, chain_name="c", execution_id="e", node_id="n")
    )


def _sent(plane: Any, path: str, items: str, key: str) -> list[str]:
    posts = [r["body"] for r in plane.requests if r["path"].endswith(path) and r["body"]]
    return [item[key] for body in posts for item in body.get(items) or []]


def _until(done: Any, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def _flush() -> None:
    assert _connection._platform_processor is not None
    _connection._platform_processor.force_flush()


def test_an_evaluations_traces_are_still_sent_at_once(db: Path, plane: Any) -> None:
    _evaluation(_ui(db))
    _flush()
    sent = _sent(plane, "/traces/ingest", "spans", "span_id")
    assert sorted(sent) == sorted(
        _q(db, "SELECT span_id FROM spans WHERE span_id != ?", THEIR_SPAN)
    )
    assert _q(db, "SELECT span_id FROM spans WHERE synced = 0") == [THEIR_SPAN]
    assert project._saved_by_ui["spans"] == set()


def test_a_resumed_run_is_still_sent_at_once(db: Path, plane: Any) -> None:
    """Its trace, the approval and its checkpoints, and nothing of the other program."""
    ui = _ui(db)
    paused = _agent(db).run("refund order 42")  # this program's own run ...
    conn = sqlite3.connect(db)
    with conn:  # ... handed to the project the UI shows, all of it sent already
        conn.execute(
            "UPDATE checkpoints SET project_id = ?, synced = 1 WHERE execution_id = ?",
            (UI, paused.execution_id),
        )
    conn.close()
    before = set(_q(db, "SELECT checkpoint_id FROM checkpoints"))
    answer = ui.post(f"/api/executions/{paused.execution_id}/resume", json={"approved": True})
    assert answer.status_code == 200, answer.text
    _flush()
    trace = answer.json()["trace_id"]
    new = set(_q(db, "SELECT checkpoint_id FROM checkpoints")) - before
    assert new

    def waiting() -> list[Any]:
        return [
            *_q(db, "SELECT span_id FROM spans WHERE synced = 0"),
            *_q(db, "SELECT event_id FROM hitl_events WHERE synced = 0"),
            *_q(db, "SELECT checkpoint_id FROM checkpoints WHERE synced = 0"),
        ]

    def sent_all() -> bool:
        platform_replica.drain_all_sync()
        return waiting() == [THEIR_SPAN, THEIR_CHECKPOINT]

    _until(sent_all)
    assert trace in _sent(plane, "/traces/ingest", "spans", "trace_id")
    assert "resolved" in _sent(plane, "/hitl/events", "events", "event_type")
    assert new <= set(_sent(plane, "/checkpoints/ingest", "checkpoints", "checkpoint_id"))
    assert _q(db, "SELECT DISTINCT project_id FROM hitl_events WHERE event_type = 'resolved'") == [
        UI
    ]
    assert all(ids == set() for ids in project._saved_by_ui.values()), project._saved_by_ui


def test_what_an_outage_held_back_is_sent_later(db: Path, plane: Any) -> None:
    plane.set_status_sequence([503] * 50)
    _evaluation(_ui(db))
    _flush()
    held = set(_q(db, "SELECT span_id FROM spans WHERE synced = 0")) - {THEIR_SPAN}
    assert held
    plane.requests.clear()
    plane.set_status_sequence([])
    fa.disconnect()
    assert set(_sent(plane, "/traces/ingest", "spans", "span_id")) == held
    assert _q(db, "SELECT span_id FROM spans WHERE synced = 0") == [THEIR_SPAN]


def test_a_paused_export_holds_the_uis_spans_too(db: Path, plane: Any) -> None:
    """At the plane's trace limit nothing recorded meanwhile is sent after the reset."""
    from fastaiagent.trace.platform_export import _pause_scope

    store = TraceStore(str(db))
    store.set_export_pause(_pause_scope(_connection), "2999-01-01T00:00:00+00:00", "now")
    _evaluation(_ui(db))
    _flush()
    assert _sent(plane, "/traces/ingest", "spans", "span_id") == []
    assert _q(db, "SELECT span_id FROM spans WHERE synced = 0") == [THEIR_SPAN]


def test_a_playground_call_is_still_not_sent(db: Path, plane: Any, server: SSEProvider) -> None:
    server.script(Reply(body=ANSWER))
    _playground_run(_ui(db), db, server)
    _flush()
    assert _sent(plane, "/traces/ingest", "spans", "span_id") == []
    assert project._saved_by_ui["spans"] == set()


def test_more_waiting_records_than_sqlite_takes_parameters(db: Path) -> None:
    store = TraceStore(str(db))
    _as(UI, lambda: _theirs(db))
    project._saved_by_ui["spans"].update({f"{i:016x}" for i in range(40_000)} | {THEIR_SPAN})
    assert store.unsynced_ids(10, HOST) == {THEIR_SPAN}
    assert [s.span_id for s in store.fetch_unsynced(10, HOST)] == [THEIR_SPAN]
