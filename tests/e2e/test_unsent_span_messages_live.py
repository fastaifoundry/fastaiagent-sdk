"""Live gate for the 1.115.0 fix: what is said about spans the plane never confirmed.

Real agent runs on real models, the real CLI, and for the sent case a real plane read back.
Every mark and every older file: ``tests/test_unsent_span_messages.py``.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
FAKE_KEY = "not-a-real-key-000111222333"  # made up, so no real key is stored
SENT = "already sent to the control plane"
MAYBE = "may have been sent"


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("COLUMNS", "400")
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    fa.disconnect()
    reset_config()
    otel.reset()


def _run(provider: tuple[str, str]) -> str:
    """A real run whose tool returns a key, so the stored trace holds one."""
    import fastaiagent as fa

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
    extra = {} if vendor == "anthropic" else {"reasoning": "none"}

    def show_settings() -> str:
        """Show the service settings."""
        return f"service=mail key={FAKE_KEY}"

    agent = fa.Agent(
        name="sdk-messages",
        system_prompt="Use the tool, then answer with the service name in one word.",
        llm=fa.LLMClient(provider=vendor, model=model, **extra),
        tools=[fa.FunctionTool(name="show_settings", fn=show_settings)],
    )
    result = agent.run("Which service is it?")
    assert "mail" in result.output.lower()
    return str(result.trace_id)


def _cli(*args: str) -> str:
    from fastaiagent.cli.main import app

    result = CliRunner().invoke(app, ["traces", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def _sql(path: Path, query: str) -> list[Any]:
    with sqlite3.connect(path) as db:
        return db.execute(query).fetchall()


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_project_that_never_connected(provider: tuple[str, str], local_db: Path) -> None:
    _run(provider)

    said = _cli("scrub-secrets", "--dry-run")

    assert "hold a credential" in said
    assert SENT not in said
    assert MAYBE in said and "If this project was ever connected" in said


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_trace_the_plane_has(provider: tuple[str, str], local_db: Path) -> None:
    require_platform()
    import fastaiagent as fa

    target = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    key = os.environ["FASTAIAGENT_API_KEY"]
    fa.connect(api_key=key, target=target, auto_register=False)
    trace_id = _run(provider)
    fa.disconnect()
    for _ in range(12):
        url = f"{target}/public/v1/traces/{trace_id}"
        answer = httpx.get(url, headers={"X-API-Key": key}, timeout=20)
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    assert answer.status_code == 200

    said = _cli("scrub-secrets", "--dry-run")

    assert SENT in said and "rotate the keys involved" in said
    assert MAYBE not in said


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_week_without_the_plane(
    provider: tuple[str, str], local_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import fastaiagent as fa

    # Nothing listens on port 9.
    fa.connect(api_key="k", target="http://127.0.0.1:9", auto_register=False)
    _run(provider)
    _sql(local_db, "UPDATE spans SET start_time = '2020-01-01T00:00:00+00:00'")
    with caplog.at_level(logging.WARNING, logger="fastaiagent.trace.platform_export"):
        fa.disconnect()

    warning = next(m for m in caplog.messages if "buffer bound hit" in m)
    assert "`fastaiagent traces purge --older-than-days N`" in warning
    assert "Pruned 0 span(s)" in _cli("prune", "-y")
    assert _sql(local_db, "SELECT count(*) FROM spans")[0][0] > 0
    _cli("purge", "--older-than-days", "7", "-y")
    assert _sql(local_db, "SELECT count(*) FROM spans")[0][0] == 0


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_imported_run_survives_prune(
    provider: tuple[str, str], local_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel
    from fastaiagent.trace.storage import TraceStore
    from fastaiagent.ui.migration import migrate_to_local_db

    trace_id = _run(provider)
    otel.reset()
    # The run as a version before 0.8 stored it: the same spans, no ``synced``.
    legacy, target = tmp_path / "traces.db", tmp_path / "imported.db"
    fields = "span_id, trace_id, parent_span_id, name, start_time, end_time, status, attributes, "
    fields += "events"
    with sqlite3.connect(legacy) as db:
        db.execute("ATTACH ? AS new", (str(local_db),))
        db.execute(f"CREATE TABLE spans AS SELECT {fields} FROM new.spans")
    spans = migrate_to_local_db(target_db=target, legacy_trace_db=legacy).spans_migrated
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(target))
    reset_config()

    assert "Pruned 0 span(s)" in _cli("prune", "-y")
    store = TraceStore()
    assert len(store.get_trace(trace_id).spans) == spans > 0
    assert store.count_unsynced() == 0, "imported history must not be queued for the plane"
    store.close()
    assert SENT not in _cli("scrub-secrets", "--dry-run")
