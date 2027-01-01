"""Live gate for the 1.115.0 fix: what is started in a UI limited to one project is shown there.

One project's program answers on a real model in its own folder. Another program, in another
folder and connected to a real plane, hosts a UI limited to that project. Everything the UI can
start is started. Every path without a model: ``tests/test_limited_ui_files_its_runs.py``.
"""

from __future__ import annotations

import os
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

AGENT = """
import fastaiagent as fa

@fa.tool(name="refund", description="Refund an order")
def refund(order_id: str) -> str:
    return "refunded" if fa.interrupt("approve", {"order_id": order_id}).approved else "denied"

def make(vendor, model, db):
    options = {"reasoning": "none"} if vendor == "openai" else {}
    return fa.Agent(
        name="sdk-limited-ui",
        system_prompt="For a refund, call the refund tool once. Answer in one short sentence.",
        llm=fa.LLMClient(provider=vendor, model=model, **options),
        tools=[refund],
        checkpointer=fa.SQLiteCheckpointer(db_path=db),
    )
"""
PROGRAM = (
    AGENT
    + """
import sys
agent = make(*sys.argv[1:])
print("TRACE", agent.run("Say hello.").trace_id)
paused = agent.run("Refund order 42.")
print("PAUSED", paused.execution_id if paused.status == "paused" else paused.output)
"""
)


@pytest.fixture
def shared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The project's database; this process runs in ``console`` and is connected."""
    require_env()
    require_platform()
    pytest.importorskip("fastapi")
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent._internal.project import reset_for_testing
    from fastaiagent.trace import otel

    def reset() -> None:
        fa.disconnect()
        reset_config()
        reset_for_testing()
        otel.reset()

    db = tmp_path / "refund-bot" / ".fastaiagent" / "local.db"
    (tmp_path / "refund-bot").mkdir()
    (tmp_path / "console").mkdir()
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    reset()
    monkeypatch.chdir(tmp_path / "console")
    yield db
    reset()


def _program(db: Path, provider: tuple[str, str], root: str) -> dict[str, str]:
    """The project's own program, in its own folder. It is not connected."""
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM, *provider, str(db)],
        cwd=db.parent.parent,
        env={**os.environ, "PYTHONPATH": root},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return dict(line.split(" ", 1) for line in done.stdout.splitlines() if " " in line)


def _q(db: Path, sql: str, *params: Any) -> list[Any]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _plane(path: str) -> httpx.Response:
    for _ in range(10):
        answer = httpx.get(
            f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/{path}",
            headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]},
            timeout=20,
        )
        if answer.status_code != 429:
            break
        time.sleep(1.5)
    return answer


@pytest.mark.parametrize("provider", PROVIDERS)
def test_everything_started_in_the_ui_is_shown_there(
    provider: tuple[str, str], shared: Path
) -> None:
    if provider[0] == "anthropic":
        require_anthropic()
    from fastapi.testclient import TestClient

    import fastaiagent as fa
    from fastaiagent.ui.server import build_app

    root = str(Path(fa.__file__).parent.parent)
    app = _program(shared, provider, root)
    waiting = _q(shared, "SELECT checkpoint_id FROM checkpoints WHERE synced = 0 ORDER BY 1")
    assert waiting, "the other program left checkpoints of its own in the queue"

    scope: dict[str, Any] = {}
    exec(AGENT, scope)
    agent = scope["make"](*provider, str(shared))
    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        auto_register=False,
    )
    ui = TestClient(
        build_app(db_path=str(shared), no_auth=True, project_id="refund-bot", runners=[agent])
    )

    def post(address: str, **body: Any) -> Any:
        answer = ui.post(address, json=body)
        assert answer.status_code in (200, 201), f"{address}: {answer.text[:300]}"
        return answer

    fork = post(f"/api/replay/{app['TRACE']}/fork", step=0).json()["fork_id"]
    rerun = post(f"/api/replay/forks/{fork}/rerun").json()["new_trace_id"]
    compared = ui.get(f"/api/replay/forks/{fork}/compare", params={"against": rerun})
    assert compared.status_code == 200, compared.text
    call = {
        "provider": provider[0],
        "model": provider[1],
        "prompt_template": "Say hi.",
        "parameters": {"max_tokens": 200},
    }
    played = post("/api/playground/run", **call).json()["trace_id"]
    before = {row[0] for row in _q(shared, "SELECT DISTINCT trace_id FROM spans")}
    assert "event: done" in post("/api/playground/stream", **call).text
    after = {row[0] for row in _q(shared, "SELECT DISTINCT trace_id FROM spans")}
    (streamed,) = after - before

    post("/api/datasets", name="greet")
    post("/api/datasets/greet/cases", input="Say hello.", expected_output="hello")
    first = post(
        "/api/datasets/greet/run-eval", agent_name=agent.name, scorers=["exact_match"]
    ).json()["run_id"]
    second = post(f"/api/evals/{first}/rerun").json()["run_id"]
    evaluated = [row[0] for row in _q(shared, "SELECT trace_id FROM eval_cases")]
    assert len(evaluated) == 2 and all(evaluated)

    resumed = post(f"/api/executions/{app['PAUSED']}/resume", approved=True).json()
    assert resumed["result"]["status"] == "completed", resumed
    own = agent.run("Say hello.").trace_id
    fa.disconnect()

    # Shown in the UI ...
    started = [rerun, played, streamed, *evaluated, resumed["trace_id"]]
    rows = ui.get("/api/traces", params={"page_size": 100}).json()["rows"]
    listed = {row["trace_id"] for row in rows}
    assert set(started) <= listed
    assert all(ui.get(f"/api/traces/{trace}").status_code == 200 for trace in started)
    assert {first, second} == {row["run_id"] for row in ui.get("/api/evals").json()["rows"]}
    # ... where the hosting program's own run is not: that one stays in ``console``.
    assert own not in listed
    assert _q(shared, "SELECT DISTINCT project_id FROM spans WHERE trace_id = ?", own) == [
        ("console",)
    ]

    # The plane gets what it got before: the evaluations, the resumed run with its approval
    # and checkpoints, and the program's own run. Not a rerun, nor a Playground call.
    for trace in (*evaluated, resumed["trace_id"], own):
        assert _plane(f"traces/{trace}").status_code == 200, trace
    for trace in (rerun, played, streamed):
        assert _plane(f"traces/{trace}").status_code == 404, trace
    latest = _plane(f"checkpoints/{app['PAUSED']}/latest")
    assert latest.status_code == 200 and latest.json()["step_type"] == "run_end", latest.text
    assert _q(shared, "SELECT synced FROM hitl_events WHERE event_type = 'resolved'") == [(1,)]
    # What the other program left in the queue is still its own to send.
    left = _q(shared, "SELECT checkpoint_id FROM checkpoints WHERE synced = 0 ORDER BY 1")
    assert left == waiting
