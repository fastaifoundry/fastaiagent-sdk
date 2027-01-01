"""Live gate for the 1.115.0 fix: what is deleted cannot be read in ``local.db`` either.

Real models answer about a made-up customer while the Local UI is open in its own process.
The run is then deleted in that UI, or with ``fastaiagent traces purge`` as another process,
and the raw files are read. Every rule without a model: ``tests/test_deleted_text_is_erased.py``.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
CLI = [sys.executable, "-c", "from fastaiagent.cli.main import app; app()"]
KEY = "sk-old-0123456789abcdefOLDkeyDoNotKeep"  # made up


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    reset_config()
    otel.reset()


@pytest.fixture
def ui(local_db: Path, tmp_path: Path) -> Iterator[str]:
    """The real ``fastaiagent ui`` in its own process."""
    pytest.importorskip("fastapi")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    folder = tmp_path / "ui"
    folder.mkdir()
    env = {**os.environ, "PYTHONPATH": os.getcwd()}
    args = ["ui", "start", "--no-auth", "--no-open", "--port", str(port)]
    with (tmp_path / "ui.log").open("w") as log:
        server = subprocess.Popen([*CLI, *args], cwd=folder, env=env, stdout=log, stderr=log)
        try:
            url = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    httpx.get(f"{url}/api/auth/status", timeout=2)
                    break
                except httpx.HTTPError:
                    time.sleep(0.2)
            yield url
        finally:
            server.terminate()
            server.wait(10)


def _run(provider: tuple[str, str], surname: str) -> str:
    import fastaiagent as fa
    from fastaiagent.trace import otel

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        llm = fa.LLMClient(provider=vendor, model=model)
    else:
        llm = fa.LLMClient(provider=vendor, model=model, reasoning="none")
    agent = fa.Agent(name="kyc", system_prompt="Answer in a few words.", llm=llm)
    result = agent.run(f"The customer {surname} has passport 77123. What is the passport number?")
    assert "77123" in result.output
    otel.get_tracer_provider().force_flush()
    return str(result.trace_id)


def _raw(path: Path, text: str) -> int:
    files = path.parent.glob("local.db*")
    return sum(p.read_bytes().lower().count(text.lower().encode()) for p in files)


def _cli(*args: str) -> str:
    done = subprocess.run([*CLI, "traces", *args], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "not fully cleaned" not in done.stdout
    return done.stdout


@pytest.mark.parametrize("provider", PROVIDERS)
def test_deleted_in_the_ui(provider: tuple[str, str], local_db: Path, ui: str) -> None:
    gone, stays = _run(provider, "Zkwarren"), _run(provider, "Vmholder")
    assert _raw(local_db, "Zkwarren") and _raw(local_db, "Vmholder")

    assert httpx.delete(f"{ui}/api/traces/{gone}", timeout=30).json() == {"deleted": 1}

    assert _raw(local_db, "The customer Zkwarren") == 0
    assert _raw(local_db, "warren") == 0, "the search index held the name on its own"
    found = httpx.get(f"{ui}/api/traces", params={"q": "Vmholder"}, timeout=30).json()
    assert [row["trace_id"] for row in found["rows"]] == [stays]
    assert httpx.get(f"{ui}/api/traces/{stays}", timeout=30).status_code == 200


@pytest.mark.parametrize("provider", PROVIDERS)
def test_purged_while_an_agent_runs(provider: tuple[str, str], local_db: Path, ui: str) -> None:
    """The purge rewrites the file under a running agent, which must not lose a trace."""
    _run(provider, "Zkwarren")
    with sqlite3.connect(local_db) as conn:
        conn.execute("UPDATE spans SET start_time = '2020-01-01T00:00:00+00:00'")
    ran: list[str] = []
    agent = threading.Thread(target=lambda: ran.extend(_run(provider, "Vmholder") for _ in "123"))
    agent.start()
    while agent.is_alive():
        _cli("purge", "--older-than-days", "30", "--attachments", "-y")
    agent.join()

    assert _raw(local_db, "warren") == 0
    with sqlite3.connect(local_db) as conn:
        kept = {r[0] for r in conn.execute("SELECT DISTINCT trace_id FROM spans")}
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert len(ran) == 3 and kept == set(ran)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_scrubbed_key(provider: tuple[str, str], local_db: Path, ui: str) -> None:
    """A real trace, with a key put where an SDK before 1.89.0 stored it."""
    trace_id = _run(provider, "Vmholder")
    rules = [{"name": "j", "config": {"llm": {"model": "m", "api_key": KEY}}}]
    with sqlite3.connect(local_db) as conn:
        where = "WHERE trace_id = ? AND parent_span_id IS NULL"
        row = conn.execute(f"SELECT attributes FROM spans {where}", (trace_id,)).fetchone()
        attributes = {**json.loads(row[0]), "agent.guardrails": json.dumps(rules)}
        conn.execute(f"UPDATE spans SET attributes = ? {where}", (json.dumps(attributes), trace_id))
    assert _raw(local_db, KEY)

    assert "Scrubbed 1 span(s)" in _cli("scrub-secrets", "-y")

    assert _raw(local_db, KEY) == 0
    page: Any = httpx.get(f"{ui}/api/traces/{trace_id}", timeout=30)
    assert page.status_code == 200 and "Vmholder" in page.text
