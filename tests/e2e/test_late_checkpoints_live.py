"""Live gate for the 1.115.0 fix: the plane has the last checkpoints of a run.

Real models and a real plane. A run pauses for an approval on one machine and is approved on
another, which gets it from the plane. And a program that ends without ``disconnect()``
leaves nothing behind. Every other case: ``tests/integration/test_late_checkpoints.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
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

SETUP = """
import os
import fastaiagent as fa

def llm(vendor, model):
    options = {"reasoning": "none"} if vendor == "openai" else {}
    return fa.LLMClient(provider=vendor, model=model, **options)

def connect():
    key, target = os.environ["FASTAIAGENT_API_KEY"], os.environ["FASTAIAGENT_TARGET"]
    fa.connect(api_key=key, target=target, export_traces=False, auto_register=False)

def agent(vendor, model, db, done):
    def refund(order_id: str) -> str:
        '''Refund an order.'''
        answer = fa.interrupt("approve the refund", {"order_id": order_id})
        done.append(answer.approved)
        return "refunded" if answer.approved else "denied"
    return fa.Agent(
        name="sdk-late-agent",
        system_prompt="Call the refund tool once, then answer in one short sentence.",
        llm=llm(vendor, model),
        tools=[fa.FunctionTool(name="refund", fn=refund)],
        checkpointer=fa.SQLiteCheckpointer(db_path=db),
    )

def chain(vendor, model, db):
    c = fa.Chain("sdk-late-chain", checkpoint_enabled=True,
                 checkpointer=fa.SQLiteCheckpointer(db_path=db))
    c.add_node("ask", agent=fa.Agent(name="sdk-late-ask", system_prompt="Answer in one word.",
                                     llm=llm(vendor, model)))
    for name in ("clean", "save"):
        c.add_node(name, tool=fa.FunctionTool(name=name, fn=lambda text="": {"ok": True}))
    c.connect("ask", "clean")
    c.connect("clean", "save")
    return c
"""
PROGRAM = (
    SETUP
    + """
import sys
kind, vendor, model, db, run = sys.argv[1:]
connect()
if kind == "pause":
    print(agent(vendor, model, db, []).run("Refund order 42.", execution_id=run).status)
else:
    print(chain(vendor, model, db).execute({"input": "Say ok"}, execution_id=run).status)
"""
)


@pytest.fixture(autouse=True)
def _connected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    fa.disconnect()
    reset_config()
    scope: dict[str, Any] = {}
    exec(SETUP, scope)
    scope["connect"]()
    yield scope
    fa.disconnect()
    reset_config()


def _newest(run: str) -> tuple[str, str] | int:
    for _ in range(10):
        answer = httpx.get(
            f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/checkpoints/{run}/latest",
            headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]},
            timeout=20,
        )
        if answer.status_code != 429:  # the key's rate limit, shared with the SDK's own calls
            break
        time.sleep(1.5)
    if answer.status_code != 200:
        return answer.status_code
    return answer.json()["step_type"], answer.json()["status"]


def _run_id() -> str:
    return f"sdk-late-{uuid.uuid4().hex[:8]}"


def _until_newest(run: str, expected: tuple[str, str]) -> None:
    end = time.monotonic() + 10
    while (newest := _newest(run)) != expected:
        assert time.monotonic() < end, newest
        time.sleep(0.5)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_pause_is_approved_on_another_machine(
    provider: tuple[str, str], tmp_path: Path, _connected: dict[str, Any]
) -> None:
    import fastaiagent as fa

    if provider[0] == "anthropic":
        require_anthropic()
    make, run, done = _connected["agent"], _run_id(), []
    here = make(*provider, str(tmp_path / "here.db"), [])
    assert here.run("Refund order 42.", execution_id=run).status == "paused"
    # The first machine does nothing more, and is not disconnected.
    _until_newest(run, ("hitl_pause", "interrupted"))

    there = make(*provider, str(tmp_path / "there.db"), done)
    result = there.resume(run, resume_value=fa.Resume(approved=True, metadata={"approver": "sam"}))
    assert result.status == "completed", result
    assert done == [True]
    _until_newest(run, ("run_end", "completed"))


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    ("kind", "newest"),
    [("pause", ("hitl_pause", "interrupted")), ("chain", ("run_end", "completed"))],
    ids=["pause", "chain"],
)
def test_a_program_that_just_ends_leaves_nothing_behind(
    kind: str, newest: tuple[str, str], provider: tuple[str, str], tmp_path: Path
) -> None:
    if provider[0] == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    run, db = _run_id(), tmp_path / "program.db"
    ended = subprocess.run(
        [sys.executable, "-c", PROGRAM, kind, *provider, str(db), run],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(fa.__file__).parent.parent)},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert ended.returncode == 0, ended.stderr
    assert ended.stdout.split()[-1] == ("paused" if kind == "pause" else "completed")
    assert _newest(run) == newest
    assert fa.SQLiteCheckpointer(db_path=str(db)).fetch_unsynced(10) == []
