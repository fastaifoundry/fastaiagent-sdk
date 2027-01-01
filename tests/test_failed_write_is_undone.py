"""A write to ``local.db`` that fails closes its transaction (1.116.0).

Python opens a transaction before a write and left it open when the write failed. The thread
then went on with an old view of the file, and each later write failed with "database is
locked". The trace sender hit this when ``local.db`` was busy for over 5 seconds: it sent the
same old spans again and again, and never a new one.

Real SQLite, the real sender and a real local HTTP server. On real models:
``tests/e2e/test_failed_write_is_undone_live.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent._internal.storage import SQLiteHelper
from fastaiagent.client import _connection
from fastaiagent.trace import otel, trace_context
from tests.conftest import CaptureServer


def _other_program(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(db, isolation_level=None, check_same_thread=False, timeout=5)


# ── the helper every local store uses ──────────────────────────────────────


@pytest.fixture
def db(tmp_path: Path) -> Iterator[SQLiteHelper]:
    helper = SQLiteHelper(tmp_path / "x.db")
    helper.execute("CREATE TABLE t (n INTEGER PRIMARY KEY)")
    helper._get_conn().execute("PRAGMA busy_timeout=20")  # fail soon, not after 5 s
    yield helper
    helper.close()


def _numbers(db: SQLiteHelper) -> list[int]:
    return [row["n"] for row in db.fetchall("SELECT n FROM t ORDER BY n")]


WRITES: dict[str, Callable[[SQLiteHelper, int], Any]] = {
    "execute": lambda db, n: db.execute("INSERT INTO t VALUES (?)", (n,)),
    "executemany": lambda db, n: db.executemany("INSERT INTO t VALUES (?)", [(n,)]),
}
each_write = pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())


@each_write
def test_a_busy_moment_passes(db: SQLiteHelper, write: Callable[..., Any]) -> None:
    other = _other_program(db.db_path)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        write(db, 1)
    other.execute("COMMIT")

    assert _numbers(db) == []
    other.execute("INSERT INTO t VALUES (2)")
    assert _numbers(db) == [2], "what another program saved since is seen"
    write(db, 1)
    assert _numbers(db) == [1, 2]
    other.close()


@each_write
def test_a_refused_row_does_not_hold_up_others(db: SQLiteHelper, write: Callable[..., Any]) -> None:
    write(db, 1)
    with pytest.raises(sqlite3.IntegrityError):
        write(db, 1)
    other = _other_program(db.db_path)
    other.execute("PRAGMA busy_timeout=20")
    other.execute("INSERT INTO t VALUES (2)")
    other.close()
    assert _numbers(db) == [1, 2]


def test_several_rows_are_saved_together_or_not_at_all(db: SQLiteHelper) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (1,)])
    db.execute("INSERT INTO t VALUES (9)")
    assert _numbers(db) == [9]


def test_inside_exclusive_the_block_decides(db: SQLiteHelper) -> None:
    with db.exclusive():
        db.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO t VALUES (1)")
        db.execute("INSERT INTO t VALUES (2)")
    assert _numbers(db) == [1, 2], "one refused row does not undo the others"


# ── the trace sender ───────────────────────────────────────────────────────


class _Plane(CaptureServer):
    """Does something while it holds a request, before it answers."""

    meanwhile: Callable[[], Any] | None = None

    def _next_response(self) -> tuple[int, bytes, str, dict[str, str]]:
        if self.meanwhile is not None and self.requests[-1]["path"].endswith("/traces/ingest"):
            do, self.meanwhile = self.meanwhile, None
            do()
        return super()._next_response()

    def sent(self) -> list[list[str]]:
        return [[s["name"] for s in r["body"]["spans"]] for r in self.ingest_requests]


@pytest.fixture
def plane(isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Plane]:
    # The sender's own timer stays out of it: the test says when to send.
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "600000")
    fa.disconnect()
    otel.reset()
    server = _Plane()
    server.start()
    fa.connect(api_key="k", target=server.url, auto_register=False, export_checkpoints=False)
    yield server
    fa.disconnect()
    server.stop()
    otel.reset()


def _record(name: str) -> None:
    with trace_context(name):
        pass


def test_the_sender_goes_on_after_a_busy_moment(plane: _Plane, isolated_local_db: Path) -> None:
    sender = _connection._platform_exporter
    assert sender is not None
    sender._get_store()._db._get_conn().execute("PRAGMA busy_timeout=20")
    other = _other_program(isolated_local_db)

    _record("a")
    plane.meanwhile = lambda: other.execute("BEGIN IMMEDIATE")
    sender.export([])  # sent, and could not be marked as sent
    other.execute("COMMIT")
    assert plane.sent() == [["a"]]

    _record("b")
    plane.meanwhile = lambda: _record("c")  # saved while the sender waits for its answer
    sender.export([])
    _record("d")
    sender.export([])
    _record("e")
    sender.export([])

    # "a" goes out twice, and the plane skips what it has. Nothing else does.
    assert plane.sent() == [["a"], ["a", "b"], ["c", "d"], ["e"]]
    assert other.execute("SELECT count(*) FROM spans WHERE synced = 0").fetchone() == (0,)
    other.close()
