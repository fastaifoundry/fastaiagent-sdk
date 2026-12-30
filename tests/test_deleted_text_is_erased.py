"""What is deleted cannot be read in the file either (1.115.0).

SQLite marks a deleted row's space as free and leaves its bytes. After ``traces purge`` a
prompt was still in ``local.db``, and after ``traces scrub-secrets`` so was the key it had
removed, while the docs advise both before sharing a project folder. These tests read the
raw files, as a person who receives the folder could.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fastaiagent._internal.storage import SQLiteHelper

NOW = datetime.now(timezone.utc)
OLD, NEW = (NOW - timedelta(days=90)).isoformat(), NOW.isoformat()
KEY = "sk-old-0123456789abcdefOLDkeyDoNotKeep"
GUARDRAILS = json.dumps([{"name": "j", "config": {"llm": {"model": "m", "api_key": KEY}}}])


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from fastaiagent._internal.config import reset_config
    from fastaiagent.ui.db import init_local_db

    db_path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.setenv("COLUMNS", "300")
    reset_config()
    init_local_db(db_path).close()
    yield db_path
    reset_config()


def _marks(tid: str) -> dict[str, bytes]:
    """What identifies a trace in the raw file. The word is matched without its first
    letters, because the search index shortens words that start alike."""
    return {
        "sentence": f"the passport of {tid} is 123".encode(),
        "word": f"surname{tid}".encode(),
        "image": f"JFIF-{tid}-bytes".encode(),
        "note": f"note on {tid}".encode(),
    }


def _trace(path: Path, tid: str, when: str = OLD, *, size: int = 0, **attrs: Any) -> None:
    text = f"the passport of {tid} is 123 {'pad ' * size}xq{tid}surname{tid} the end"
    with SQLiteHelper(path) as db:
        db.execute(
            "INSERT INTO spans (span_id, trace_id, parent_span_id, name, start_time, end_time, "
            "status, attributes, events, synced) "
            "VALUES (?, ?, NULL, 'agent.a', ?, ?, 'OK', ?, '[]', 1)",
            (f"s-{tid}", tid, when, when, json.dumps({"agent.input": text, **attrs})),
        )
        db.execute(
            "INSERT INTO trace_attachments (attachment_id, trace_id, span_id, media_type, "
            "size_bytes, full_data, metadata_json, created_at) "
            "VALUES (?, ?, 's', 'image/png', 1, ?, '{}', ?)",
            (f"a-{tid}", tid, f"JFIF-{tid}-bytes".encode() * (1 + size), when),
        )
        db.execute("INSERT INTO trace_notes VALUES (?, ?, ?)", (tid, f"note on {tid}", when))


def _raw(path: Path, needle: bytes) -> int:
    return sum(p.read_bytes().count(needle) for p in path.parent.glob("local.db*"))


def _found(path: Path, tid: str) -> set[str]:
    return {name for name, needle in _marks(tid).items() if _raw(path, needle)}


def _cli(*args: str, answer: str | None = None) -> str:
    from fastaiagent.cli.main import app

    res = CliRunner().invoke(app, ["traces", *args], input=answer)
    assert res.exit_code == (1 if answer else 0), res.output
    return " ".join(res.output.split())


def _client(path: Path) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    return TestClient(build_app(db_path=str(path), no_auth=True))


def _search(path: Path, word: str) -> int:
    with SQLiteHelper(path) as db:
        return len(db.fetchall("SELECT 1 FROM span_fts WHERE span_fts MATCH ?", (word,)))


def _by_an_older_sdk(path: Path, *statements: str) -> None:
    """Run these as an SDK before 1.115.0 did: nothing is overwritten."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA secure_delete=OFF")
    for sql in statements:
        conn.execute(sql)
    conn.commit()
    conn.close()


# ---- each way to delete -----------------------------------------------------


@pytest.mark.parametrize("size", [0, 20_000], ids=["short", "long"])
@pytest.mark.parametrize("bulk", [False, True], ids=["one", "bulk"])
def test_deleting_in_the_ui_with_an_agent_connected(path: Path, bulk: bool, size: int) -> None:
    """The other connection keeps the ``-wal`` file, which holds the text as well."""
    _trace(path, "gone", size=size)
    _trace(path, "stays", size=size)
    with SQLiteHelper(path) as agent:
        assert agent.fetchone("SELECT COUNT(*) AS n FROM spans") == {"n": 2}
        assert _found(path, "gone") == set(_marks("gone"))
        client = _client(path)
        if bulk:
            r = client.post("/api/traces/bulk-delete", json={"trace_ids": ["gone"]})
        else:
            r = client.delete("/api/traces/gone")
        assert r.json()["deleted"] == 1
        assert _found(path, "gone") == set()
        assert _found(path, "stays") == set(_marks("stays"))
    assert _search(path, "xqstayssurnamestays") == 1


@pytest.mark.parametrize("args", [(), ("--older-than-days", "30")], ids=["all", "dated"])
def test_purge(path: Path, args: tuple[str, ...]) -> None:
    for i in range(20):
        _trace(path, f"old{i}x", size=300)
    if args:
        _trace(path, "new", NEW)
    before = path.stat().st_size
    out = _cli("purge", *args, "--attachments", "-y")
    assert "not fully cleaned" not in out
    assert [_found(path, f"old{i}x") for i in range(20)] == [set()] * 20
    assert path.stat().st_size < before
    if args:
        assert _found(path, "new") == set(_marks("new"))
        assert _search(path, "xqnewsurnamenew") == 1


def test_purge_without_attachments_leaves_only_the_image(path: Path) -> None:
    _trace(path, "gone")
    _cli("purge", "-y")
    assert _found(path, "gone") == {"image"}


def test_prune_overwrites_what_it_deletes(path: Path) -> None:
    """It deletes only what the plane has, and may run on a schedule: no rebuild."""
    _trace(path, "sent", size=300)
    _cli("prune", "-y")
    assert _found(path, "sent") <= {"word", "note"}


def test_a_changed_or_deleted_note(path: Path) -> None:
    _trace(path, "t")
    client = _client(path)
    client.post("/api/traces/t/notes", json={"note": "second"})
    assert "note" not in _found(path, "t")
    client.delete("/api/traces/t/notes")
    assert _raw(path, b"second") == 0


def test_scrub_secrets(path: Path) -> None:
    for i in range(60):  # rows of many sizes: a rewritten row does not always reuse its page
        attrs = {"agent.guardrails": GUARDRAILS, "agent.output": "bye " * (i * 15)}
        _trace(path, f"t{i}", size=i * 40, **attrs)
    assert _raw(path, KEY.encode()) >= 60
    out = _cli("scrub-secrets", "-y")
    assert "Scrubbed 60 span(s)." in out and "not fully cleaned" not in out
    assert _raw(path, KEY.encode()) == 0
    assert _found(path, "t59") == set(_marks("t59"))


# ---- what an older version left behind ---------------------------------------


def test_purge_clears_what_an_older_version_deleted(path: Path) -> None:
    """Also when nothing matches: the traces are already gone from every page."""
    _trace(path, "gone", size=300)
    _by_an_older_sdk(
        path, "DELETE FROM spans", "DELETE FROM trace_attachments", "DELETE FROM trace_notes"
    )
    assert _found(path, "gone"), "the older version left it"
    assert _cli("purge", "-y") == "No matching traces."
    assert _found(path, "gone") == set()


def test_scrub_secrets_clears_what_an_older_scrub_left(path: Path) -> None:
    for i in range(20):
        _trace(path, f"t{i}", size=i * 40, **{"agent.guardrails": GUARDRAILS})
    _by_an_older_sdk(path, "UPDATE spans SET attributes = '{}'")
    assert _raw(path, KEY.encode()), "the older version left it"
    before = {p.name: p.read_bytes() for p in path.parent.glob("local.db*")}
    assert "No credentials found in 20 span(s)." in _cli("scrub-secrets", "--dry-run")
    assert {p.name: p.read_bytes() for p in path.parent.glob("local.db*")} == before
    assert _cli("scrub-secrets").endswith("No credentials found in 20 span(s).")
    assert _raw(path, KEY.encode()) == 0


# ---- when it cannot, and what must not change ----------------------------------


def test_a_file_in_use_is_reported_and_a_second_run_cleans_it(path: Path) -> None:
    _trace(path, "gone")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM spans").fetchone()
    out = _cli("purge", "--attachments", "-y")
    assert "Deleted 1 traces" in out
    assert "The file was not fully cleaned (another program is using it)" in out
    assert _found(path, "gone")
    reader.execute("ROLLBACK")
    reader.close()
    assert _cli("purge", "-y") == "No matching traces."
    assert _found(path, "gone") == set()


def test_no_means_no(path: Path) -> None:
    _trace(path, "t")
    before = path.read_bytes()
    assert "Aborted" in _cli("purge", answer="n\n")
    assert path.read_bytes() == before


def test_a_rebuild_that_fails_says_why(path: Path) -> None:
    with SQLiteHelper(path) as db, db.exclusive():
        assert "VACUUM" in str(db.erase_deleted(rebuild=True))


def test_an_in_memory_database_has_no_file_to_clean() -> None:
    with SQLiteHelper(":memory:") as db:
        assert db.erase_deleted(rebuild=True) is None


def test_a_rebuild_keeps_row_numbers(path: Path) -> None:
    """``TraceStore.list_spans(since=...)`` and the checkpoint sequence sent to the plane are row
    numbers. SQLite does not promise that a rebuild keeps them; for these tables it does."""
    from fastaiagent.checkpointers.sqlite import SQLiteCheckpointer
    from fastaiagent.trace.storage import TraceStore

    SQLiteCheckpointer(path).setup()
    for i in range(12):
        _trace(path, f"t{i}")
    with SQLiteHelper(path) as db:
        columns = [r["name"] for r in db.fetchall("PRAGMA table_info(checkpoints)")]
        marks = ",".join("?" * len(columns))
        for i in range(12):
            db.execute(
                f"INSERT INTO checkpoints VALUES ({marks})", (f"c{i}", *[i] * (len(columns) - 1))
            )
        for table in ("spans", "checkpoints"):
            db.execute(f"DELETE FROM {table} WHERE rowid IN (1, 4, 5, 9)")

        def numbers() -> list[list[int]]:
            query = "SELECT rowid AS n FROM {} ORDER BY rowid"
            return [
                [r["n"] for r in db.fetchall(query.format(t))] for t in ("spans", "checkpoints")
            ]

        before = numbers()
        assert before == [[2, 3, 6, 7, 8, 10, 11, 12]] * 2
        assert db.erase_deleted(rebuild=True) is None
        assert numbers() == before
    store = TraceStore(str(path))
    try:
        assert [r.span.span_id for r in store.list_spans(since=8)] == ["s-t9", "s-t10", "s-t11"]
    finally:
        store.close()
