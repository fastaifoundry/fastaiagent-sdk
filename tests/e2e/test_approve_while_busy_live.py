"""Live gate for the 1.116.0 fix: an approval waits its turn on a busy ``local.db``.

Real models. A run pauses for an approval, and two people approve it at the same moment while
another program is saving to the same file. One approval carries the run on, the other is told
that it came second. Both failed with "database is locked". Every other case:
``tests/test_approve_while_busy.py``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


def _another_program_writes(db: Path) -> None:
    """Take the write lock on ``db`` now, and give it back a moment later."""
    other = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    other.execute("PRAGMA busy_timeout=5000")
    other.execute("CREATE TABLE IF NOT EXISTS another_program (n INTEGER)")
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO another_program VALUES (1)")

    def done() -> None:
        other.execute("COMMIT")
        other.close()

    threading.Timer(0.3, done).start()


def _runner(kind: str, provider: tuple[str, str], store: Any, done: list[bool]) -> Any:
    import fastaiagent as fa

    def refund(order_id: str = "42") -> str:
        """Refund an order."""
        done.append(fa.interrupt("approve the refund", {"order_id": order_id}).approved)
        return "Refunded 20 dollars."

    extra: dict[str, Any] = {"reasoning": "none"} if provider[0] == "openai" else {}
    llm = fa.LLMClient(provider=provider[0], model=provider[1], **extra)
    tool = fa.FunctionTool(name="refund", fn=refund, register=False)
    if kind == "agent":
        return fa.Agent(
            name="busy-agent",
            system_prompt="Call the refund tool once, then answer in one short sentence.",
            llm=llm,
            tools=[tool],
            checkpointer=store,
        )
    chain = fa.Chain("busy-chain", checkpoint_enabled=True, checkpointer=store)
    chain.add_node("refund", tool=tool)
    writer = fa.Agent(
        name="busy-writer", system_prompt="Tell the customer in one short sentence.", llm=llm
    )
    chain.add_node("tell", agent=writer)
    chain.connect("refund", "tell")
    return chain


@pytest.mark.parametrize("kind", ["agent", "chain"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_two_people_approve_at_once_while_the_file_is_busy(
    provider: tuple[str, str], kind: str, project_local_db: Path
) -> None:
    require_env()
    if provider[0] == "anthropic":
        require_anthropic()

    import fastaiagent as fa

    db, run = project_local_db, f"busy-{kind}"
    first = _runner(kind, provider, fa.SQLiteCheckpointer(str(db)), [])
    if kind == "agent":
        paused = first.run("Refund order 42.", execution_id=run)
    else:
        paused = first.execute({"input": "Order 42 was refunded."}, execution_id=run)
    assert paused.status == "paused"

    gate = threading.Barrier(2, action=lambda: _another_program_writes(db))

    class Together(fa.SQLiteCheckpointer):
        def delete_pending_interrupt_atomic(self, execution_id: str) -> Any:
            gate.wait(20)
            return super().delete_pending_interrupt_atomic(execution_id)

    done: list[bool] = []
    got: list[Any] = []

    def approve() -> None:
        try:
            runner = _runner(kind, provider, Together(str(db)), done)
            got.append(asyncio.run(runner.aresume(run, resume_value=fa.Resume(approved=True))))
        except Exception as e:  # noqa: BLE001 — looked at below
            got.append(e)

    people = [threading.Thread(target=approve) for _ in range(2)]
    for p in people:
        p.start()
    for p in people:
        p.join(90)

    errors = [g for g in got if isinstance(g, Exception)]
    assert [type(e) for e in errors] == [fa.AlreadyResumed], got
    (result,) = [g for g in got if not isinstance(g, Exception)]
    assert result.status == "completed"
    assert done == [True], "the refund ran once"
    if kind == "agent":
        assert result.output
