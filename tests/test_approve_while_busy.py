"""Approving a paused run waits its turn on a busy ``local.db`` (1.116.0).

The claim of a paused run reads the waiting approval and then deletes it, in one
transaction. SQLite refuses a write at once after a read, without the 5-second busy
timeout, when another connection is writing or has written since. So an approval
failed with "database is locked" when a trace, a checkpoint or another program was
saved at that moment, and the second of two people who approved a run together got
that error in place of ``AlreadyResumed``.

Real ``SQLiteCheckpointer`` and a real second connection. Real models:
``tests/e2e/test_approve_while_busy_live.py``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import (
    Agent,
    AlreadyResumed,
    Chain,
    FunctionTool,
    Resume,
    SQLiteCheckpointer,
    interrupt,
)
from fastaiagent.testing import FunctionModel

#: How long the other program keeps the file's write lock.
HELD = 0.3


def another_program_writes(db: Path) -> None:
    """Take the write lock on ``db`` now, and give it back after :data:`HELD` seconds."""
    other = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    other.execute("PRAGMA busy_timeout=5000")
    other.execute("CREATE TABLE IF NOT EXISTS another_program (n INTEGER)")
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO another_program VALUES (1)")

    def done() -> None:
        other.execute("COMMIT")
        other.close()

    threading.Timer(HELD, done).start()


class _Together(SQLiteCheckpointer):
    """Lets the claims of a run start at the same moment: when all have arrived at ``gate``."""

    gate: threading.Barrier

    def delete_pending_interrupt_atomic(self, execution_id: str) -> Any:
        self.gate.wait(20)
        return super().delete_pending_interrupt_atomic(execution_id)


def _agent(store: SQLiteCheckpointer, done: list[bool]) -> Agent:
    def refund(order: str) -> str:
        """Refund an order."""
        done.append(interrupt("approve the refund", {"order": order}).approved)
        return "refunded"

    def model(messages: list[Any]) -> Any:
        if any(m.role.value == "tool" for m in messages):
            return "Refund done."
        return "", [{"name": "refund", "arguments": {"order": "42"}}]

    return Agent(
        name="busy-agent",
        llm=FunctionModel(model),
        tools=[FunctionTool(name="refund", fn=refund, register=False)],
        checkpointer=store,
    )


def _chain(store: SQLiteCheckpointer, done: list[bool]) -> Chain:
    def refund() -> dict[str, bool]:
        """Refund an order."""
        done.append(interrupt("approve the refund", {}).approved)
        return {"ok": True}

    chain = Chain("busy-chain", checkpoint_enabled=True, checkpointer=store)
    chain.add_node("refund", tool=FunctionTool(name="refund", fn=refund, register=False))
    return chain


def _pause(runner: Any, run: str) -> None:
    if isinstance(runner, Agent):
        result: Any = runner.run("Refund order 42.", execution_id=run)
    else:
        result = runner.execute({"order": "42"}, execution_id=run)
    assert result.status == "paused"


def _at_once(approve: list[Callable[[], Any]]) -> list[Any]:
    """Each call in a thread of its own: its result, or the error it raised."""
    got: list[Any] = [None] * len(approve)

    def one(i: int) -> None:
        try:
            got[i] = approve[i]()
        except Exception as e:  # noqa: BLE001 — the test looks at it
            got[i] = e

    threads = [threading.Thread(target=one, args=(i,)) for i in range(len(approve))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return got


@pytest.mark.parametrize("build", [_agent, _chain], ids=["agent", "chain"])
def test_an_approval_waits_for_another_writer(build: Any, project_local_db: Path) -> None:
    db, done = project_local_db, []
    _pause(build(SQLiteCheckpointer(str(db)), []), "run-1")
    store = _Together(str(db))
    store.gate = threading.Barrier(1, action=lambda: another_program_writes(db))
    started = time.monotonic()
    result = asyncio.run(build(store, done).aresume("run-1", resume_value=Resume(approved=True)))
    assert result.status == "completed"
    assert done == [True]
    assert time.monotonic() - started >= HELD * 0.9, "the other program was not writing"


@pytest.mark.parametrize("build", [_agent, _chain], ids=["agent", "chain"])
def test_the_second_of_two_approvals_is_told_so(build: Any, project_local_db: Path) -> None:
    db, done = project_local_db, []
    _pause(build(SQLiteCheckpointer(str(db)), []), "run-1")
    gate = threading.Barrier(2, action=lambda: another_program_writes(db))

    def approve() -> Any:
        store = _Together(str(db))
        store.gate = gate
        return asyncio.run(build(store, done).aresume("run-1", resume_value=Resume(approved=True)))

    got = _at_once([approve, approve])
    assert sorted(type(g).__name__ for g in got if isinstance(g, Exception)) == ["AlreadyResumed"]
    assert [g.status for g in got if not isinstance(g, Exception)] == ["completed"]
    assert done == [True], "the refund ran once"


def test_claims_at_the_same_moment_have_one_winner(project_local_db: Path) -> None:
    """With nobody else writing: the winner's own delete was what refused the other."""
    db, runs = project_local_db, [f"run-{i}" for i in range(25)]
    for run in runs:
        _pause(_agent(SQLiteCheckpointer(str(db)), []), run)
    gate = threading.Barrier(2)

    def claim_all() -> list[bool]:
        store = _Together(str(db))
        store.gate = gate
        store.setup()
        return [store.delete_pending_interrupt_atomic(run) is not None for run in runs]

    first, second = _at_once([claim_all, claim_all])
    assert not isinstance(first, Exception) and not isinstance(second, Exception), (first, second)
    assert Counter(zip(first, second)).keys() <= {(True, False), (False, True)}


def test_already_resumed_is_what_a_late_approval_gets(project_local_db: Path) -> None:
    db = project_local_db
    agent = _agent(SQLiteCheckpointer(str(db)), [])
    _pause(agent, "run-1")
    assert agent.resume("run-1", resume_value=Resume(approved=True)).status == "completed"
    with pytest.raises(AlreadyResumed):
        agent.resume("run-1", resume_value=Resume(approved=True))
