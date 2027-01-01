"""Live gate for the 1.115.0 fix: deleting a trace deletes what belongs to it.

A real model reads a real image, a person adds a note and a favorite, then the trace is
deleted each way there is: the Local UI app, and ``fastaiagent traces purge`` as its own
process. Every rule without a model: ``tests/test_delete_leaves_nothing.py``.
"""

from __future__ import annotations

import io
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
TABLES = ("spans", "trace_attachments", "trace_notes", "trace_favorites")


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.setenv("FASTAIAGENT_TRACE_FULL_IMAGES", "1")
    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    reset_config()
    otel.reset()


def _document() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (400, 120), "white")
    ImageDraw.Draw(image).text((20, 40), "PASSPORT 123", fill="black", font_size=40)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _run(provider: tuple[str, str], client: Any) -> str:
    """One real run on the image, with a note and a favorite. Returns its trace id."""
    import fastaiagent as fa
    from fastaiagent.trace import otel

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        llm = fa.LLMClient(provider=vendor, model=model)
    else:
        llm = fa.LLMClient(provider=vendor, model=model, reasoning="none")
    agent = fa.Agent(name="kyc", system_prompt="Answer in a few words.", llm=llm)
    image = fa.Image.from_bytes(_document(), media_type="image/png")
    result = agent.run(["What number is on this document?", image])
    assert "123" in result.output
    otel.get_tracer_provider().force_flush()
    trace_id = str(result.trace_id)
    assert client.post(f"/api/traces/{trace_id}/notes", json={"note": "Jane"}).status_code == 200
    assert client.post(f"/api/traces/{trace_id}/favorite").status_code == 200
    return trace_id


def _left(path: Path, trace_id: str) -> set[str]:
    with sqlite3.connect(path) as conn:
        query = "SELECT 1 FROM {} WHERE trace_id = ?"
        return {t for t in TABLES if conn.execute(query.format(t), (trace_id,)).fetchone()}


def _files(path: Path) -> int:
    return len(list((path.parent / "attachments").iterdir()))


def _purge(*args: str) -> str:
    code = "from fastaiagent.cli.main import app; app()"
    done = subprocess.run(
        [sys.executable, "-c", code, "traces", "purge", *args, "-y"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return " ".join(done.stdout.split())


def _client(path: Path) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    return TestClient(build_app(db_path=str(path), no_auth=True))


@pytest.mark.parametrize("provider", PROVIDERS)
def test_deleting_in_the_ui_leaves_nothing(provider: tuple[str, str], local_db: Path) -> None:
    client = _client(local_db)
    first, second = _run(provider, client), _run(provider, client)
    assert _left(local_db, first) == set(TABLES)
    assert _files(local_db) == 1, "both runs used the same image"

    assert client.delete(f"/api/traces/{first}").json() == {"deleted": 1}
    assert _left(local_db, first) == set()
    assert _files(local_db) == 1, "the other trace still uses it"
    assert _left(local_db, second) == set(TABLES)

    r = client.post("/api/traces/bulk-delete", json={"trace_ids": [second]})
    assert r.json()["deleted"] == 1
    assert _left(local_db, second) == set()
    assert _files(local_db) == 0


@pytest.mark.parametrize("provider", PROVIDERS)
def test_purge_leaves_nothing_once_asked_for_the_images(
    provider: tuple[str, str], local_db: Path
) -> None:
    client = _client(local_db)
    trace_id = _run(provider, client)

    out = _purge()
    assert _left(local_db, trace_id) == {"trace_attachments"}
    assert "Kept 1 attachment(s) of deleted traces" in out
    assert out.endswith("fastaiagent traces purge --attachments")
    # Saved a moment ago, so it could belong to a run still in progress.
    assert "saved in the last hour" in _purge("--attachments")
    assert _files(local_db) == 1

    fresh = _run(provider, client)
    assert "Deleted 1 traces plus their attachments." in _purge("--attachments")
    assert _left(local_db, fresh) == set()
    assert _left(local_db, trace_id) == set()
    assert _files(local_db) == 0
