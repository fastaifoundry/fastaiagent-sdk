"""Live gate for the 1.115.0 fix: a run whose first step is not in ``local.db``.

Real runs on both models: a process killed inside a tool, and agents run inside an app's own
OpenTelemetry span. Every page, with a scripted model: ``tests/test_run_without_first_step.py``.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]

KILLED = '''
import os, signal, sys
import fastaiagent as fa
from fastaiagent.chain import Chain

kind, vendor, model = sys.argv[1:4]
if len(sys.argv) > 4:
    fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"],
               target=os.environ["FASTAIAGENT_TARGET"], auto_register=False)

def llm():
    extra = {"reasoning": "none"} if vendor == "openai" else {}
    return fa.LLMClient(provider=vendor, model=model, **extra)

def look_up_order(order_id: str) -> str:
    """Look up an order."""
    return f"Order {order_id}: two mugs, arrived broken"

def refund_order(order_id: str) -> str:
    """Refund an order. Call it after look_up_order."""
    os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))

refunds = fa.Agent(
    name="sdk-first-step", llm=llm(),
    system_prompt="Call look_up_order first, then refund_order, one at a time.",
    tools=[fa.FunctionTool(name=f.__name__, fn=f, register=False)
           for f in (look_up_order, refund_order)])
if kind == "agent":
    refunds.run("Refund order 1042")
else:
    chain = Chain("refund-flow")
    chain.add_node("sort", agent=fa.Agent(
        name="sorter", llm=llm(), system_prompt="Repeat the request in one short line."))
    chain.add_node("pay", agent=refunds)
    chain.connect("sort", "pay")
    chain.execute({"input": "Refund order 1042"})
'''


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal import project
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    # One project for this process and the killed one, as in one folder: a program sends
    # only what its own project left behind.
    (tmp_path / ".fastaiagent").mkdir()
    (tmp_path / ".fastaiagent" / "config.toml").write_text('project_id = "first-step"\n')
    monkeypatch.chdir(tmp_path)
    project.reset_for_testing()
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    fa.disconnect()
    otel.reset()
    reset_config()
    project.reset_for_testing()


def _sql(db: Path, query: str, *args: Any) -> list[Any]:
    with sqlite3.connect(db) as conn:
        return conn.execute(query, args).fetchall()


def _kill(db: Path, kind: str, provider: tuple[str, str], *connected: str) -> str:
    if provider[0] == "anthropic":
        require_anthropic()
    done = subprocess.run(
        [sys.executable, "-c", KILLED, kind, *provider, *connected],
        env=os.environ.copy(),
        cwd=db.parent,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert done.returncode == -getattr(signal, "SIGKILL", -signal.SIGTERM), done.stderr
    ((trace_id,),) = _sql(db, "SELECT DISTINCT trace_id FROM spans")
    return str(trace_id)


def _ui(db: Path) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    return TestClient(build_app(db_path=str(db), no_auth=True))


def _names(tree: dict[str, Any]) -> list[str]:
    return [tree["span"]["name"], *(n for child in tree["children"] for n in _names(child))]


def _shown(ui: Any, trace_id: str) -> list[list[str]]:
    body = ui.get(f"/api/traces/{trace_id}/spans").json()
    return [_names(t) for t in (body["tree"], *body["other_trees"])]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("kind", ["agent", "chain"])
def test_a_killed_run(kind: str, provider: tuple[str, str], db: Path) -> None:
    trace_id = _kill(db, kind, provider)
    ui = _ui(db)

    shown = [name for tree in _shown(ui, trace_id) for name in tree]
    saved = [r[0] for r in _sql(db, "SELECT name FROM spans")]
    assert sorted(shown) == sorted(saved) and "tool.look_up_order" in shown
    (row,) = ui.get("/api/traces").json()["rows"]
    assert row["start_missing"] is True and row["name"] == shown[0]
    assert ui.get("/api/traces?status=OK").json()["total"] == 0


@pytest.mark.parametrize("provider", PROVIDERS)
def test_agents_inside_an_apps_own_request(provider: tuple[str, str], db: Path) -> None:
    from opentelemetry.sdk.trace import TracerProvider

    import fastaiagent as fa

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()

    def agent(name: str, model: str) -> Any:
        return fa.Agent(
            name=name,
            system_prompt="Answer in one word.",
            llm=fa.LLMClient(provider=vendor, model=model),
        )

    request = TracerProvider().get_tracer("shop").start_as_current_span
    with request("POST /ticket"):
        good = agent("sorter", model).run("Say hello").trace_id
        agent("writer", model).run("Say goodbye")
    with request("POST /bad"), pytest.raises(Exception, match="(?i)model"):
        agent("broken", "no-such-model-1115").run("Say hello")
    ui = _ui(db)

    assert [tree[0] for tree in _shown(ui, good)] == ["agent.sorter", "agent.writer"]
    ok = ui.get("/api/traces?status=OK").json()["rows"]
    failed = ui.get("/api/traces?status=ERROR").json()["rows"]
    assert [(r["trace_id"], r["start_missing"]) for r in ok] == [(good, False)]
    assert [(r["name"], r["start_missing"]) for r in failed] == [("agent.broken", False)]
    assert ui.get("/api/overview").json()["failing_traces_last_24h"] == 1
    summary = ui.get("/api/analytics").json()["summary"]
    assert (summary["trace_count"], summary["error_count"]) == (2, 1)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_plane_gets_every_saved_step_of_a_killed_run(
    provider: tuple[str, str], db: Path
) -> None:
    """The killed process sent nothing more; the next one that connects sends what is left."""
    require_platform()
    import fastaiagent as fa

    target = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    key = os.environ["FASTAIAGENT_API_KEY"]
    trace_id = _kill(db, "agent", provider, "connected")
    saved = dict(_sql(db, "SELECT span_id, name FROM spans"))
    assert len(saved) == 3

    fa.connect(api_key=key, target=target, auto_register=False)
    fa.disconnect()

    assert _sql(db, "SELECT DISTINCT synced FROM spans") == [(1,)]
    url = f"{target}/public/v1/traces/{trace_id}"
    for _ in range(20):
        answer = httpx.get(url, headers={"X-API-Key": key}, timeout=20)
        if answer.status_code == 200 and len(answer.json().get("spans") or []) == len(saved):
            break
        time.sleep(1)
    assert answer.status_code == 200, answer.text
    assert sorted(s["name"] for s in answer.json()["spans"]) == sorted(saved.values())
