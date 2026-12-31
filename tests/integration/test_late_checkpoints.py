"""The last checkpoints of a run reach the plane without another run (1.115.0).

A checkpoint written while an earlier one was being sent was skipped until the next
checkpoint. A run that pauses for an approval writes two within milliseconds, and the
second is the pause: the plane showed the run as still going, and approving it on another
machine failed with "no pending interrupt". A chain ending in quick steps looked unfinished.
``disconnect()`` skipped them too when the plane was slow, and a program that just ended
left them behind.

What must not change: a checkpoint is sent once, a plane that is down is not asked over and
over, a program does not hang when it ends, and nothing is lost.

Real SQLite and Postgres (``PG_TEST_DSN``, see ``conftest.py``), the real sender and a real
HTTP server. On real models and a real plane: ``tests/e2e/test_late_checkpoints_live.py``.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent._internal.config import reset_config
from fastaiagent.chain.checkpoint import Checkpoint
from fastaiagent.checkpointers import SQLiteCheckpointer, platform_replica
from fastaiagent.testing import FunctionModel
from tests.test_refused_queues import _Plane

PG_DSN = os.environ.get("PG_TEST_DSN")
ROOT = str(Path(__file__).parents[2])


class _SlowPlane(_Plane):
    """Takes ``delay`` seconds for each request with checkpoints."""

    delay = 0.0

    def __init__(self) -> None:
        super().__init__()
        self.closing = threading.Event()

    def close(self) -> None:
        self.closing.set()
        super().close()

    def _answer(self, raw: bytes) -> tuple[int, bytes]:
        if b'"checkpoints"' not in raw:  # what connect() itself sends, and approval events
            return 201, b"{}"
        self.closing.wait(self.delay)
        return super()._answer(raw)


@pytest.fixture
def plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_SlowPlane]:
    server = _SlowPlane()
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.setattr(platform_replica, "_BACKOFF_BASE", 0.0)
    # Nothing of an earlier test's checkpointers that are not collected yet.
    monkeypatch.setattr(platform_replica, "_REGISTRY", weakref.WeakSet())
    fa.disconnect()
    reset_config()
    _connect(server)
    yield server
    fa.disconnect()
    server.close()
    reset_config()


def _connect(plane: _SlowPlane, **options: Any) -> None:
    options = {"export_traces": False, "auto_register": False, **options}
    fa.connect(api_key="k", target=plane.url, **options)


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "sqlite":
        sqlite = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
        sqlite.setup()
        yield sqlite
        sqlite.close()
        return
    if not PG_DSN:
        pytest.skip("PG_TEST_DSN not set")
    from fastaiagent.checkpointers.postgres import PostgresCheckpointer

    schema = f"fastaiagent_t_{uuid.uuid4().hex[:8]}"
    postgres = PostgresCheckpointer(PG_DSN, schema=schema)
    postgres.setup()
    yield postgres
    with postgres._get_pool().connection() as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    postgres.close()


# ── what runs ──────────────────────────────────────────────────────────────


def _model(messages: list[Any]) -> Any:
    if str(messages[-1].content) == "refunded":
        return "done"
    return "", [{"name": "refund", "arguments": {"order_id": "42"}}]


def _agent(store: Any, *, pauses: bool) -> fa.Agent:
    def refund(order_id: str) -> str:
        """Refund an order."""
        if pauses:
            fa.interrupt("approve", {"order_id": order_id})
        return "refunded"

    return fa.Agent(
        name="late-agent",
        llm=FunctionModel(_model),
        tools=[fa.FunctionTool(name="refund", fn=refund)],
        checkpointer=store,
    )


async def _streamed(agent: fa.Agent, run: str) -> None:
    async for _ in agent.astream("Refund order 42", execution_id=run):
        pass


def _paused(store: Any, run: str) -> None:
    result = _agent(store, pauses=True).run("Refund order 42", execution_id=run)
    assert result.status == "paused"


def _paused_async(store: Any, run: str) -> None:
    agent = _agent(store, pauses=True)
    asyncio.run(agent.arun("Refund order 42", execution_id=run))


def _paused_stream(store: Any, run: str) -> None:
    asyncio.run(_streamed(_agent(store, pauses=True), run))


def _finished(store: Any, run: str) -> None:
    result = _agent(store, pauses=False).run("Refund order 42", execution_id=run)
    assert result.status == "completed"


def _chain(store: Any, run: str) -> None:
    chain = fa.Chain("late-chain", checkpoint_enabled=True, checkpointer=store)
    for name in ("a", "b", "c"):
        chain.add_node(name, tool=fa.FunctionTool(name=name, fn=lambda text="": {"ok": True}))
    chain.connect("a", "b")
    chain.connect("b", "c")
    assert chain.execute({"text": "x"}, execution_id=run).status == "completed"


RUNS: dict[str, Callable[[Any, str], None]] = {
    "paused": _paused,
    "paused-arun": _paused_async,
    "paused-astream": _paused_stream,
    "finished": _finished,
    "chain": _chain,
}
every_run = pytest.mark.parametrize("kind", RUNS)


def _until(done: Callable[[], bool], seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def _all_there(plane: _SlowPlane, store: Any, run: str) -> None:
    """The plane has each checkpoint of ``run``, got it once, and the newest is the newest."""
    here = store.list(run)
    assert len(here) >= 2
    assert {c.checkpoint_id for c in here} == set(plane.stored)
    assert set(Counter(i for post in plane.posts for i in post).values()) == {1}
    assert store.fetch_unsynced(10) == []
    newest = platform_replica.fetch_latest_from_plane(run)
    if newest is not None:  # not after disconnect()
        assert newest.status == here[-1].status and newest.step_type == here[-1].step_type


# ── the program goes on, and nothing else runs ─────────────────────────────


@every_run
@pytest.mark.parametrize("delay", [0.0, 0.1])
def test_the_last_checkpoints_are_sent(
    kind: str, delay: float, plane: _SlowPlane, store: Any
) -> None:
    plane.delay = delay
    RUNS[kind](store, "r")
    _until(lambda: store.fetch_unsynced(10) == [])
    _all_there(plane, store, "r")


def test_a_pause_can_be_approved_on_another_machine(plane: _SlowPlane, tmp_path: Path) -> None:
    here = SQLiteCheckpointer(db_path=str(tmp_path / "here.db"))
    plane.delay = 0.05
    _paused(here, "r")
    _until(lambda: here.fetch_unsynced(10) == [])
    there = SQLiteCheckpointer(db_path=str(tmp_path / "there.db"))
    agent = _agent(there, pauses=True)
    assert agent.resume("r", resume_value=fa.Resume(approved=True)).status == "completed"


def test_many_writers_lose_none_and_send_none_twice(plane: _SlowPlane, store: Any) -> None:
    plane.delay = 0.005

    def write(run: int) -> None:
        for i in range(15):
            store.put(
                Checkpoint(
                    checkpoint_id=f"{run}-{i}", execution_id=str(run), chain_name="c", node_id="n"
                )
            )

    threads = [threading.Thread(target=write, args=(run,)) for run in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    _until(lambda: store.fetch_unsynced(1) == [])
    assert len(plane.stored) == 8 * 15
    assert set(Counter(i for post in plane.posts for i in post).values()) == {1}


# ── disconnect() ───────────────────────────────────────────────────────────


@every_run
def test_disconnect_sends_the_rest(kind: str, plane: _SlowPlane, store: Any) -> None:
    plane.delay = 0.2
    RUNS[kind](store, "r")
    fa.disconnect()
    _all_there(plane, store, "r")


def test_disconnect_after_an_outage_sends_what_waits(plane: _SlowPlane, store: Any) -> None:
    plane.down = 503
    _paused(store, "r")
    _settled(store)
    plane.down = None
    fa.disconnect()
    assert {c.checkpoint_id for c in store.list("r")} == set(plane.stored)


def _settled(store: Any) -> None:
    """Every drain a write started has ended."""
    for thread in threading.enumerate():
        if "_drain_guarded" in thread.name:
            thread.join(10)
    with platform_replica._lock_for(store):
        pass


@pytest.mark.parametrize("code", [503, 401])
def test_disconnect_does_not_ask_a_plane_again_that_just_did_not_take_it(
    code: int, plane: _SlowPlane, tmp_path: Path
) -> None:
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    plane.down, plane.delay = code, 1.0  # still asking when disconnect() comes
    store.put(Checkpoint(checkpoint_id="a", execution_id="r", chain_name="c", node_id="n"))
    _until(lambda: bool(plane.posts) or platform_replica._lock_for(store).locked())
    fa.disconnect()
    assert plane.posts == [["a"]] * (3 if code == 503 else 1)
    assert [row["checkpoint_id"] for row in store.fetch_unsynced(10)] == ["a"]


def test_a_plane_that_is_down_is_not_asked_over_and_over(plane: _SlowPlane, store: Any) -> None:
    """Thirty requests to send while one try is running do not add thirty tries."""
    plane.down, plane.delay = 401, 0.1
    store.put(Checkpoint(checkpoint_id="a", execution_id="r", chain_name="c", node_id="n"))
    _until(lambda: platform_replica._lock_for(store).locked())
    for _ in range(30):
        platform_replica.kick(store)
    _settled(store)
    assert len(plane.posts) <= 2
    plane.down = None
    store.put(Checkpoint(checkpoint_id="b", execution_id="r", chain_name="c", node_id="n"))
    _until(lambda: set(plane.stored) == {"a", "b"})


@pytest.mark.parametrize("option", ["export_checkpoints", "api_key"])
def test_nothing_is_sent_when_it_must_not_be(
    option: str, plane: _SlowPlane, tmp_path: Path
) -> None:
    fa.disconnect()
    if option == "export_checkpoints":
        _connect(plane, export_checkpoints=False)
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    _paused(store, "r")
    platform_replica._drain_at_exit()
    fa.disconnect()
    platform_replica._drain_at_exit()
    assert not any(post for post in plane.posts if set(post) & set(_ids(store)))
    assert len(store.fetch_unsynced(10)) == len(_ids(store))


def _ids(store: Any) -> list[str]:
    return [c.checkpoint_id for c in store.list("r")]


# ── a program that just ends ───────────────────────────────────────────────

PROGRAM = """
import sys, time
import fastaiagent as fa
from fastaiagent.checkpointers import SQLiteCheckpointer, platform_replica
from tests.integration.test_late_checkpoints import RUNS
url, backend, where, kind, wait, count = sys.argv[1:]
platform_replica._EXIT_SECONDS = float(wait)
fa.connect(api_key="k", target=url, export_traces=False, auto_register=False)
if backend == "sqlite":
    stores = [SQLiteCheckpointer(db_path=f"{where}{i or ''}") for i in range(int(count))]
else:
    from fastaiagent.checkpointers.postgres import PostgresCheckpointer
    from tests.integration.test_late_checkpoints import PG_DSN
    stores = [PostgresCheckpointer(PG_DSN, schema=where)]
for store in stores:
    RUNS[kind](store, "r")
print(time.time(), flush=True)
"""


def _program(url: str, store: Any, kind: str, *, wait: float = 10.0, count: int = 1) -> float:
    """Run it to its end. Returns the seconds it took to end after its last line."""
    sqlite = isinstance(store, SQLiteCheckpointer)
    where = store.db_path if sqlite else store.schema.strip('"')
    done = subprocess.run(
        [
            *(sys.executable, "-c", PROGRAM, url, "sqlite" if sqlite else "postgres"),
            *(str(where), kind, str(wait), str(count)),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": ROOT},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0 and "Traceback" not in done.stderr, done.stderr
    return time.time() - float(done.stdout.split()[-1])


@pytest.mark.parametrize("kind", ["paused", "finished", "chain"])
def test_a_program_that_ends_sends_the_rest(kind: str, plane: _SlowPlane, store: Any) -> None:
    plane.delay = 0.1
    _program(plane.url, store, kind)
    _all_there(plane, store, "r")


def test_a_program_that_ends_tries_a_broken_plane_once(plane: _SlowPlane, tmp_path: Path) -> None:
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    store.setup()
    plane.down = 503
    took = _program(plane.url, store, "paused")
    assert took < 5
    assert len(store.fetch_unsynced(10)) == len(_ids(store)) >= 2
    plane.down = None  # the next program sends it
    platform_replica.drain_all_sync()
    assert set(plane.stored) == set(_ids(store))


def test_a_program_that_ends_does_not_hang_with_a_silent_plane(
    plane: _SlowPlane, tmp_path: Path
) -> None:
    """The plane takes the request and does not answer. Four checkpointers wait together,
    not one after the other."""
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    store.setup()
    plane.delay = 60
    took = _program(plane.url, store, "chain", wait=1.0, count=4)
    assert took < 4
    assert len(store.fetch_unsynced(10)) == len(_ids(store))
