"""Deleting a trace deletes what belongs to it (1.115.0).

Deleting in the Local UI left the trace's image in ``local.db`` and, with
``FASTAIAGENT_TRACE_FULL_IMAGES=1``, the original beside it: both still opened.
``traces purge`` left its notes and favorites, and once the spans were gone
``purge --attachments`` answered "No matching traces" and left the images for good.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

IMAGE, OTHER = b"\x89PNG passport 123", b"\x89PNG invoice 456"
NOW = datetime.now(timezone.utc)
OLD, NEW = (NOW - timedelta(days=90)).isoformat(), NOW.isoformat()
TABLES = ("spans", "trace_attachments", "trace_notes", "trace_favorites", "guardrail_events")


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config

    db_path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.setenv("COLUMNS", "300")
    reset_config()
    fa.config.trace_full_images = True
    yield db_path
    reset_config()


def _trace(path: Path, tid: str, when: str = OLD, image: bytes | None = IMAGE, **kw: Any) -> None:
    """A trace with everything that can belong to one. ``spans=False``: a run in progress."""
    from fastaiagent.trace.attachments import save_attachment
    from fastaiagent.ui.db import init_local_db

    db = init_local_db(path)
    if kw.get("spans", True):
        db.execute(
            "INSERT INTO spans (span_id, trace_id, parent_span_id, name, start_time, end_time, "
            "status, attributes, events, project_id) "
            "VALUES (?, ?, NULL, 'agent.a', ?, ?, 'OK', '{}', '[]', ?)",
            (f"s-{tid}", tid, when, when, kw.get("project", "")),
        )
        db.execute("INSERT INTO trace_notes VALUES (?, 'customer Jane', ?)", (tid, when))
        db.execute("INSERT INTO trace_favorites VALUES (?, ?)", (tid, when))
        db.execute(
            "INSERT INTO guardrail_events (event_id, trace_id, guardrail_name, guardrail_type, "
            "position, outcome, metadata, timestamp) "
            "VALUES (?, ?, 'g', 'code', 'output', 'passed', '{}', ?)",
            (f"e-{tid}", tid, when),
        )
    if image is not None:
        save_attachment(db=db, trace_id=tid, span_id=f"s-{tid}", data=image, media_type="image/png")
        db.execute("UPDATE trace_attachments SET created_at = ? WHERE trace_id = ?", (when, tid))
        age = datetime.fromisoformat(when).timestamp()
        os.utime(path.parent / "attachments" / _sha(image), (age, age))
    db.close()


def _left(path: Path, tid: str) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            t
            for t in TABLES
            if conn.execute(f"SELECT 1 FROM {t} WHERE trace_id = ?", (tid,)).fetchone()
        }


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _files(path: Path) -> set[str]:
    folder = path.parent / "attachments"
    names = {p.name for p in folder.iterdir()} if folder.is_dir() else set()
    known = {_sha(IMAGE): "IMAGE", _sha(OTHER): "OTHER"}
    return {known.get(n, n) for n in names}


def _purge(*args: str, answer: str | None = None) -> str:
    from fastaiagent.cli.main import app

    args = args if answer else (*args, "-y")
    res = CliRunner().invoke(app, ["traces", "purge", *args], input=answer)
    assert res.exit_code == 0, res.output
    return " ".join(res.output.split())


def _client(path: Path, **kw: Any) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    return TestClient(build_app(db_path=str(path), no_auth=True, **kw))


# ---- the Local UI -----------------------------------------------------------


@pytest.mark.parametrize("bulk", [False, True], ids=["one", "bulk"])
def test_the_ui_deletes_the_images_too(path: Path, bulk: bool) -> None:
    _trace(path, "gone")
    _trace(path, "stays", image=OTHER)
    client = _client(path)
    with sqlite3.connect(path) as conn:
        aid = conn.execute(
            "SELECT attachment_id FROM trace_attachments WHERE trace_id = 'gone'"
        ).fetchone()[0]
    url = f"/api/traces/gone/spans/s-gone/attachments/{aid}?full=1"
    assert client.get(url).content == IMAGE

    if bulk:
        r = client.post("/api/traces/bulk-delete", json={"trace_ids": ["gone", "never-was"]})
        assert r.json() == {"deleted": 1, "requested": 2}
    else:
        assert client.delete("/api/traces/gone").json() == {"deleted": 1}

    assert _left(path, "gone") == set()
    assert client.get(url).status_code == 404
    assert _left(path, "stays") == set(TABLES)
    assert _files(path) == {"OTHER"}


def test_an_image_two_traces_share_stays_until_the_last_one_goes(path: Path) -> None:
    _trace(path, "a")
    _trace(path, "b")
    client = _client(path)
    client.delete("/api/traces/a")
    assert _files(path) == {"IMAGE"}
    client.delete("/api/traces/b")
    assert _files(path) == set()


def test_the_ui_leaves_another_projects_images(path: Path) -> None:
    _trace(path, "theirs", project="other")
    client = _client(path, project_id="mine")
    assert client.delete("/api/traces/theirs").status_code == 404
    r = client.post("/api/traces/bulk-delete", json={"trace_ids": ["theirs"]})
    assert r.json()["deleted"] == 0
    assert _left(path, "theirs") == set(TABLES)
    assert _files(path) == {"IMAGE"}


def test_a_bulk_delete_of_more_traces_than_one_query_takes(path: Path) -> None:
    from fastaiagent.trace.attachments import delete_attachments_of
    from fastaiagent.ui.db import init_local_db

    ids = [f"t{i}" for i in range(1201)]
    db = init_local_db(path)
    db.executemany(
        "INSERT INTO trace_attachments (attachment_id, trace_id, span_id, media_type, size_bytes, "
        "metadata_json, created_at) VALUES (?, ?, 's', 'image/png', 1, '{}', ?)",
        [(f"a-{t}", t, OLD) for t in [*ids, "other"]],
    )
    assert delete_attachments_of(db, ids) == 1201
    assert [r["trace_id"] for r in db.fetchall("SELECT trace_id FROM trace_attachments")] == [
        "other"
    ]
    db.close()


# ---- traces purge -----------------------------------------------------------


def test_purge_with_attachments_leaves_nothing(path: Path) -> None:
    _trace(path, "a", NEW)
    out = _purge("--attachments")
    assert out.endswith("Deleted 1 traces plus their attachments.")
    assert _left(path, "a") == set()
    assert _files(path) == set()


def test_purge_keeps_the_images_and_says_how_to_delete_them(path: Path) -> None:
    _trace(path, "a")
    out = _purge()
    assert _left(path, "a") == {"trace_attachments"}
    assert "Deleted 1 traces." in out
    assert "Kept 1 attachment(s) of deleted traces." in out
    assert out.endswith("fastaiagent traces purge --attachments")

    assert "Deleted what deleted traces left behind." in _purge("--attachments")
    assert _left(path, "a") == set()
    assert _files(path) == set()
    assert _purge("--attachments") == "No matching traces."


def test_a_dated_purge_touches_only_old_traces_and_its_advice_does_too(path: Path) -> None:
    """The advice repeats the days: a bare ``purge --attachments`` deletes every trace."""
    _trace(path, "old")
    _trace(path, "new", NEW, OTHER)
    out = _purge("--older-than-days", "30")
    assert _left(path, "old") == {"trace_attachments"}
    advice = out.partition("fastaiagent traces purge ")[2]
    assert advice == "--older-than-days 30 --attachments"

    _purge(*advice.split())
    assert _left(path, "old") == set()
    assert _left(path, "new") == set(TABLES)
    assert _files(path) == {"OTHER"}


def test_nothing_is_said_about_images_when_there_are_none(path: Path) -> None:
    _trace(path, "a", image=None)
    assert _purge().endswith("Deleted 1 traces.")
    assert _left(path, "a") == set()


@pytest.mark.parametrize("dated", [True, False])
def test_images_of_a_run_in_progress_stay(path: Path, dated: bool) -> None:
    """A run saves its images before its first span exists."""
    if dated:
        _trace(path, "old")
    _trace(path, "running", NEW, OTHER, spans=False)
    out = _purge(*(["--older-than-days", "30"] if dated else []), "--attachments")
    assert _left(path, "old") == set()
    assert _left(path, "running") == {"trace_attachments"}
    assert _files(path) == {"OTHER"}
    assert "Kept 1 attachment(s) saved in the last hour" in out


def test_notes_an_earlier_purge_left_behind_go(path: Path) -> None:
    _trace(path, "old", image=None)
    _trace(path, "recent", NEW, None)
    with sqlite3.connect(path) as conn:  # what purge did until 1.115.0
        conn.execute("DELETE FROM spans")
        conn.execute("DELETE FROM guardrail_events")
    assert "Deleted what deleted traces left behind." in _purge("--older-than-days", "30")
    assert _left(path, "old") == set()
    assert _left(path, "recent") == {"trace_notes", "trace_favorites"}
    _purge()
    assert _left(path, "recent") == set()


def test_the_question_names_what_goes_and_no_means_no(path: Path) -> None:
    from fastaiagent.cli.main import app

    _trace(path, "a")
    res = CliRunner().invoke(app, ["traces", "purge", "--attachments"], input="n\n")
    assert res.exit_code == 1
    assert "Delete 1 traces plus their attachments from" in " ".join(res.output.split())
    assert _left(path, "a") == set(TABLES)
    _purge()
    assert "Delete what deleted traces left behind from" in _purge("--attachments", answer="y\n")
    assert _files(path) == set()


@pytest.mark.parametrize("args", [(), ("--attachments",), ("--older-than-days", "30")])
def test_a_file_without_the_newer_tables_still_purges(path: Path, args: tuple[str, ...]) -> None:
    _trace(path, "a", image=None)
    with sqlite3.connect(path) as conn:
        for table in ("trace_attachments", "trace_notes", "trace_favorites"):
            conn.execute(f"DROP TABLE {table}")
    assert "Deleted 1 traces" in _purge(*args)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == 0
