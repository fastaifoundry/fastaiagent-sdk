"""A run whose first step is not in ``local.db`` is read for what it is (1.115.0).

Two ways to get one, both made here with real SDK runs on a scripted model:

- the process is killed part-way (or the run is still going): the root ends last, so it is
  the one step that was not written;
- the run is started inside an app's own OpenTelemetry span, which the SDK does not store.

The Local UI showed one of its steps, called a failed run OK, counted no run, and
``traces purge --older-than-days`` never deleted it. On real models:
``tests/e2e/test_run_without_first_step_live.py``. The rules alone: ``test_top_steps.py``.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import fastaiagent as fa  # noqa: E402
from fastaiagent.testing import FunctionModel  # noqa: E402

KILLED = '''
import os, sys
import fastaiagent as fa
from fastaiagent.guardrail import Guardrail, GuardrailPosition, GuardrailType
from fastaiagent.testing import FunctionModel

def look_up(order_id: str) -> str:
    """Look up an order."""
    return "arrived broken"

def refund(order_id: str) -> str:
    """Refund an order."""
    os._exit(9)  # the process ends here: nothing after this is written

def reply(messages):
    done = sum(m.role.value == "tool" for m in messages)
    name = ["look_up", "refund"][done]
    return "", [{"id": f"call_{done}", "name": name, "arguments": {"order_id": "1042"}}]

def refunds(**more):
    return fa.Agent(name="refunds", llm=FunctionModel(reply), **more, tools=[
        fa.FunctionTool(name="look_up", fn=look_up, register=False),
        fa.FunctionTool(name="refund", fn=refund, register=False)])

kind = sys.argv[1]
if kind == "agent":
    refunds().run("refund order 1042")
if kind == "stream":
    list(refunds().stream("refund order 1042"))
if kind == "warned":
    refunds(guardrails=[Guardrail(name="numbers", guardrail_type=GuardrailType.regex,
        position=GuardrailPosition.input, config={"pattern": "[0-9]+"}, action="warn")]
    ).run("refund order 1042")
if kind == "chain":
    from fastaiagent.chain import Chain
    chain = Chain("refund-flow")
    chain.add_node("sort", agent=fa.Agent(name="sorter", llm=FunctionModel(lambda m: "refund")))
    chain.add_node("pay", agent=refunds())
    chain.connect("sort", "pay")
    chain.execute({"input": "refund order 1042"})
'''


@pytest.fixture
def db(isolated_local_db: Path) -> Iterator[Path]:
    from fastaiagent.trace import otel

    otel.reset()
    yield isolated_local_db
    otel.reset()


@pytest.fixture
def ui(db: Path) -> Any:
    from fastaiagent.ui.server import build_app

    return lambda: TestClient(build_app(db_path=str(db), no_auth=True))


@pytest.fixture
def app_span() -> Any:
    """A span of the app's own tracing: the SDK's store never gets it."""
    from opentelemetry.sdk.trace import TracerProvider

    return TracerProvider().get_tracer("shop").start_as_current_span


def _sql(db: Path, query: str, *args: Any) -> list[Any]:
    with sqlite3.connect(db) as conn:
        return conn.execute(query, args).fetchall()


def _kill(db: Path, kind: str) -> str:
    """Run ``kind`` in its own process, end that process in the second tool; its trace id."""
    before = {r[0] for r in _sql(db, "SELECT trace_id FROM spans")} if db.exists() else set()
    done = subprocess.run(
        [sys.executable, "-c", KILLED, kind],
        env={**os.environ, "FASTAIAGENT_LOCAL_DB": str(db)},
        cwd=db.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 9, done.stderr
    (trace_id,) = {r[0] for r in _sql(db, "SELECT trace_id FROM spans")} - before
    assert not _sql(
        db, "SELECT 1 FROM spans WHERE trace_id = ? AND parent_span_id IS NULL", trace_id
    )
    return str(trace_id)


def _says(text: str) -> FunctionModel:
    return FunctionModel(lambda messages: text)


def _down(messages: Any) -> str:
    raise RuntimeError("the model is down")


def _row(client: TestClient, trace_id: str, query: str = "") -> dict[str, Any] | None:
    rows = client.get(f"/api/traces{query}").json()["rows"]
    return next((r for r in rows if r["trace_id"] == trace_id), None)


def _names(tree: dict[str, Any]) -> list[str]:
    return [tree["span"]["name"], *(n for child in tree["children"] for n in _names(child))]


def _shown(client: TestClient, trace_id: str) -> list[list[str]]:
    body = client.get(f"/api/traces/{trace_id}/spans").json()
    return [_names(t) for t in (body["tree"], *body.get("other_trees", []))]


def _saved(db: Path, trace_id: str) -> list[str]:
    return [r[0] for r in _sql(db, "SELECT name FROM spans WHERE trace_id = ?", trace_id)]


# ── A killed run ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["agent", "stream", "chain", "warned"])
def test_a_killed_run_shows_every_step_and_no_green_ok(kind: str, db: Path, ui: Any) -> None:
    trace_id = _kill(db, kind)
    client = ui()

    shown = _shown(client, trace_id)
    assert sorted(n for tree in shown for n in tree) == sorted(_saved(db, trace_id))
    assert len(shown) > 1

    row = _row(client, trace_id)
    page = client.get(f"/api/traces/{trace_id}").json()
    home = client.get("/api/overview").json()
    recent = next(t for t in home["recent_traces"] if t["trace_id"] == trace_id)
    for told in (row, page, recent):
        assert told is not None
        assert told["start_missing"] is True
        assert told["status"] != "ERROR"  # the guardrail of ``warned`` let the run go on
        assert told["name"] == shown[0][0]
    # The filters say what the label says: neither known good nor known bad.
    assert _row(client, trace_id, "?status=OK") is None
    assert _row(client, trace_id, "?status=ERROR") is None
    assert home["failing_traces_last_24h"] == 0


def test_analytics_counts_a_killed_run_without_a_made_up_duration(db: Path, ui: Any) -> None:
    fa.Agent(name="shop", llm=_says("hello")).run("hi")
    _kill(db, "agent")
    summary = ui().get("/api/analytics").json()["summary"]
    assert (summary["trace_count"], summary["error_count"]) == (2, 0)
    (ms,) = _sql(
        db,
        "SELECT (julianday(end_time) - julianday(start_time)) * 86400000 FROM spans "
        "WHERE name = 'agent.shop'",
    )[0]
    assert summary["p99_ms"] == pytest.approx(ms, abs=1)  # the finished run's alone


def test_a_run_still_going_settles_once_it_ends(db: Path, ui: Any) -> None:
    seen: dict[str, Any] = {}

    def look() -> str:
        """Look at the trace list while this run is going."""
        (seen["row"],) = ui().get("/api/traces").json()["rows"]
        return "looked"

    def reply(messages: Any) -> Any:
        if any(m.role.value == "tool" for m in messages):
            return "done"
        return "", [{"id": "call_1", "name": "look", "arguments": {}}]

    tool = fa.FunctionTool(name="look", fn=look, register=False)
    result = fa.Agent(name="shop", llm=FunctionModel(reply), tools=[tool]).run("go")

    assert seen["row"]["trace_id"] == result.trace_id
    assert seen["row"]["start_missing"] is True
    client = ui()
    row = _row(client, result.trace_id)
    assert row is not None
    assert (row["name"], row["start_missing"]) == ("agent.shop", False)
    assert len(_shown(client, result.trace_id)) == 1


# ── A run inside an app's own request span ──────────────────────────────────


def test_two_agents_in_one_request_are_both_shown(db: Path, ui: Any, app_span: Any) -> None:
    with app_span("POST /ticket"):
        trace_id = fa.Agent(name="sorter", llm=_says("refund")).run("a").trace_id
        fa.Agent(name="writer", llm=_says("done")).run("b")
    client = ui()

    assert [tree[0] for tree in _shown(client, trace_id)] == ["agent.sorter", "agent.writer"]
    row = _row(client, trace_id, "?status=OK")
    assert row is not None
    assert (row["name"], row["start_missing"]) == ("agent.sorter", False)
    found = client.get("/api/analytics").json()
    assert found["summary"]["trace_count"] == 1
    assert {a["agent_name"]: a["run_count"] for a in found["top_slowest_agents"]} == {
        "sorter": 1,
        "writer": 1,
    }


def test_a_failed_run_is_an_error_everywhere(db: Path, ui: Any, app_span: Any) -> None:
    from fastaiagent.eval.curate import curate_from_traces
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.trace_export import build_export_payload

    with app_span("POST /ticket"):
        fa.Agent(name="sorter", llm=_says("refund")).run("a")
        with pytest.raises(Exception, match="the model is down"):
            fa.Agent(name="broken", llm=FunctionModel(_down)).run("b")
    ((trace_id,),) = _sql(db, "SELECT DISTINCT trace_id FROM spans")
    client = ui()

    row = _row(client, trace_id, "?status=ERROR")
    assert row is not None and row["status"] == "ERROR"
    assert _row(client, trace_id, "?status=OK") is None
    assert client.get(f"/api/traces/{trace_id}").json()["status"] == "ERROR"
    home = client.get("/api/overview").json()
    assert home["failing_traces_last_24h"] == 1
    assert home["recent_traces"][0]["status"] == "ERROR"
    assert client.get("/api/analytics").json()["summary"]["error_count"] == 1
    store = TraceStore()
    assert [t.status for t in store.list_traces()] == ["ERROR"]
    assert store.get_trace(trace_id).status == "ERROR"
    assert build_export_payload(store._db, trace_id)["trace"]["status"] == "ERROR"
    assert len(curate_from_traces(filter="failed", db_path=db)) > 0


def test_the_other_pages_find_the_run(db: Path, ui: Any, app_span: Any) -> None:
    from fastaiagent.chain import Chain
    from fastaiagent.trace import trace_context

    chain = Chain("refund-flow")
    chain.add_node("sort", agent=fa.Agent(name="sorter", llm=_says("refund")))
    with app_span("POST /flow"):
        chain.execute({"input": "a"})
    with app_span("POST /chat"):
        for _ in range(2):
            with trace_context("turn") as span:
                span.set_attribute("fastaiagent.thread.id", "customer-7")
        for text in ("a", "b"):
            fa.Agent(name="shop", llm=_says("hello")).run(text)
    client = ui()

    flows = client.get("/api/workflows").json()["workflows"]
    assert [(w["workflow_name"], w["run_count"]) for w in flows] == [("refund-flow", 1)]
    assert client.get("/api/workflows/chain/refund-flow").json()["run_count"] == 1
    ((chat,),) = _sql(db, "SELECT DISTINCT trace_id FROM spans WHERE name = 'agent.shop'")
    assert client.get("/api/traces/threads").json()["threads"] == [
        {"thread_id": "customer-7", "trace_ids": [chat]}
    ]
    costs = client.get("/api/analytics/costs?group_by=agent").json()["rows"]
    assert {r["agent"]: r["runs"] for r in costs}["shop"] == 2


def test_a_rerun_reads_the_agent_as_in_any_trace(db: Path, app_span: Any, ui: Any) -> None:
    """Replay looked for the root too: it saw no middleware to refuse for, and no tools."""
    from fastaiagent._internal.errors import ReplayError
    from fastaiagent.agent.middleware import RedactPII
    from fastaiagent.trace.replay import Replay

    def look_up(order_id: str) -> str:
        """Look up an order."""
        return "arrived broken"

    guarded = fa.Agent(
        name="shop",
        llm=_says("hello"),
        tools=[fa.FunctionTool(name="look_up", fn=look_up, register=False)],
        middleware=[RedactPII()],
    )
    with app_span("POST /chat"):
        trace_id = guarded.run("mail jane@example.com").trace_id

    with pytest.raises(ReplayError, match="middleware"):
        Replay.load(trace_id).fork_at(0).rerun()
    replay = ui().get(f"/api/replay/{trace_id}").json()
    assert [t["name"] for t in replay["tools"]] == ["look_up"]


# ── Cleanup by age ──────────────────────────────────────────────────────────


def test_cleanup_by_age_deletes_old_runs_and_only_those(db: Path, app_span: Any) -> None:
    from typer.testing import CliRunner

    from fastaiagent.cli.main import app

    def make() -> set[str]:
        made = {_kill(db, "agent"), _kill(db, "chain")}
        made.add(fa.Agent(name="shop", llm=_says("hello")).run("hi").trace_id)
        with app_span("POST /chat"):
            made.add(fa.Agent(name="shop", llm=_says("hello")).run("hi").trace_id)
        return made

    old = make()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE spans SET start_time = replace(start_time, substr(start_time, 1, 4), '2020')"
        )
    new = make()

    done = CliRunner().invoke(app, ["traces", "purge", "--older-than-days", "30", "-y"])

    assert done.exit_code == 0, done.output
    assert f"Deleted {len(old)} traces" in " ".join(done.output.split())
    assert {r[0] for r in _sql(db, "SELECT trace_id FROM spans")} == new


# ── An ordinary run ─────────────────────────────────────────────────────────


def test_an_ordinary_run_reads_as_before(db: Path, ui: Any) -> None:
    good = fa.Agent(name="shop", llm=_says("hello")).run("hi").trace_id
    with pytest.raises(Exception, match="the model is down"):
        fa.Agent(name="broken", llm=FunctionModel(_down)).run("hi")
    ((bad,),) = _sql(db, "SELECT trace_id FROM spans WHERE name = 'agent.broken'")
    client = ui()

    for trace_id, name, wanted in ((good, "agent.shop", "OK"), (bad, "agent.broken", "ERROR")):
        body = client.get(f"/api/traces/{trace_id}/spans").json()
        assert body["other_trees"] == [] and body["tree"]["span"]["name"] == name
        row = _row(client, trace_id, f"?status={wanted}")
        assert row is not None and row["start_missing"] is False and row["name"] == name
    home = client.get("/api/overview").json()
    assert home["failing_traces_last_24h"] == 1
    assert [t["start_missing"] for t in home["recent_traces"]] == [False, False]
