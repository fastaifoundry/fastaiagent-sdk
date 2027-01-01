"""A thread that has ended leaves no database open (1.115.0).

Each thread has its own SQLite connection, and it stayed open after the thread had ended. A
server that runs each agent on a new thread kept two more files open per run, and so did a
connected program with checkpoints, which are sent on a new thread each. With 256 open files
allowed, run 63 failed with "unable to open database file", and so did every run after it.

What must not change: a thread that still runs keeps its connection, nothing written is lost,
and a forked child does not touch what its parent has open.

Real SQLite files and a real HTTP server. On real models: ``tests/e2e/test_open_files_live.py``.
"""

from __future__ import annotations

import asyncio
import gc
import os
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent._internal.storage import SQLiteHelper
from fastaiagent.chain.checkpoint import Checkpoint
from fastaiagent.checkpointers import SQLiteCheckpointer
from fastaiagent.testing import TestModel

RUNS = 20


def _open_databases() -> int:
    gc.collect()  # one that nobody holds is closed here
    return sum(isinstance(thing, sqlite3.Connection) for thing in gc.get_objects())


def _on_a_thread(work: Callable[[], Any]) -> None:
    failed: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:
            failed.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert failed == []


async def _streamed(agent: fa.Agent, run: str) -> None:
    async for _ in agent.astream("hi", execution_id=run):
        pass


@pytest.fixture
def connected(capture_server: Any, project_local_db: Path) -> Iterator[Any]:
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    yield capture_server
    fa.disconnect()


# ── what grew ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["run", "astream"])
@pytest.mark.parametrize("checkpoints", [True, False], ids=["checkpoints", "no_checkpoints"])
def test_a_run_on_its_own_thread(
    path: str, checkpoints: bool, project_local_db: Path, tmp_path: Path
) -> None:
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db")) if checkpoints else None
    agent = fa.Agent(name="a", llm=TestModel(response="ok"), checkpointer=store)

    def one(i: int) -> None:
        if path == "run":
            agent.run("hi", execution_id=f"r{i}")
        else:
            asyncio.run(_streamed(agent, f"r{i}"))

    _on_a_thread(lambda: one(0))
    before = _open_databases()
    for i in range(1, RUNS):
        _on_a_thread(lambda i=i: one(i))
    assert _open_databases() <= before + 2

    with SQLiteHelper(project_local_db) as db:
        assert db.fetchone("SELECT COUNT(DISTINCT trace_id) AS n FROM spans") == {"n": RUNS}
    if store is not None:
        assert all(store.get_last(f"r{i}") for i in range(RUNS))


def test_checkpoints_sent_to_the_plane(connected: Any, tmp_path: Path) -> None:
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))

    def one(i: int) -> None:
        row = {"execution_id": "r", "chain_name": "c", "node_id": "n"}
        store.put(Checkpoint(checkpoint_id=f"c{i}", **row))
        end = time.monotonic() + 10
        while store.fetch_unsynced(10):
            assert time.monotonic() < end, "not sent"
            time.sleep(0.005)

    one(0)
    before = _open_databases()
    for i in range(1, RUNS):
        one(i)
    assert _open_databases() <= before + 2


# ── what must not change ───────────────────────────────────────────────────


def test_a_thread_that_still_runs_keeps_its_connection(tmp_path: Path) -> None:
    db = SQLiteHelper(tmp_path / "t.db")
    db.execute("CREATE TABLE t (n INTEGER)")
    others_ended, seen = threading.Event(), []

    def stays() -> None:
        first = db._get_conn()
        ready.set()
        others_ended.wait(10)
        db.execute("INSERT INTO t VALUES (1)")
        seen.append(db._get_conn() is first)

    ready = threading.Event()
    thread = threading.Thread(target=stays)
    thread.start()
    ready.wait(10)
    for _ in range(5):
        _on_a_thread(lambda: db.execute("INSERT INTO t VALUES (2)"))
    others_ended.set()
    thread.join()
    assert seen == [True]
    assert db.fetchone("SELECT COUNT(*) AS n FROM t") == {"n": 6}
    db.close()


def test_many_threads_at_once_lose_nothing(tmp_path: Path) -> None:
    db = SQLiteHelper(tmp_path / "t.db")
    db.execute("CREATE TABLE t (n INTEGER)")

    def starts_others(k: int) -> None:
        for i in range(10):
            _on_a_thread(lambda i=i: db.execute("INSERT INTO t VALUES (?)", (k * 100 + i,)))

    threads = [threading.Thread(target=starts_others, args=(k,)) for k in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert db.fetchone("SELECT COUNT(DISTINCT n) AS n FROM t") == {"n": 80}
    db.close()


def test_a_database_in_memory_outlives_the_thread_that_made_it() -> None:
    """It exists for as long as one connection to it is open."""
    db = SQLiteHelper(":memory:")
    _on_a_thread(lambda: db.execute("CREATE TABLE t (n INTEGER)"))
    for i in range(3):
        _on_a_thread(lambda i=i: db.execute("INSERT INTO t VALUES (?)", (i,)))
    assert db.fetchone("SELECT COUNT(*) AS n FROM t") == {"n": 3}
    db.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_leaves_its_parents_connections_open(tmp_path: Path) -> None:
    """There the parent's threads count as ended, but one may have been in the middle of a
    statement: closing its copy would wait for ever."""
    import warnings

    db = SQLiteHelper(tmp_path / "t.db")
    held: list[sqlite3.Connection] = []
    ready, done = threading.Event(), threading.Event()

    def parents_thread() -> None:
        held.append(db._get_conn())
        ready.set()
        done.wait(30)

    thread = threading.Thread(target=parents_thread)
    thread.start()
    ready.wait(10)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads
        pid = os.fork()
    if pid == 0:  # child
        signal.alarm(20)
        code = 1
        try:
            db.fetchone("SELECT 1 AS n")  # opens this thread's own
            held[0].execute("SELECT 1")  # raises if it was closed
            code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    done.set()
    thread.join()
    assert os.waitstatus_to_exitcode(status) == 0
    db.close()
