"""A chain loop keeps its count across resume and fork, on every store (1.106.0).

Every checkpoint has recorded the loop counters since they existed, but ``resume`` and
``fork`` never read them back. A loop that paused on every pass (a human approval inside a
retry loop) got a fresh ``max_iterations`` per resume and never reached its cap; a loop that
failed mid-pass and was resumed ran extra passes; a fork from inside a loop restarted the
count.

The promise, swept over store (SQLite, Postgres) and over how the run continues (resume
after a pause, resume after a failure, fork):

    a loop edge's max_iterations counts every pass of the run, however the run is continued.

No mocks, no model: tool nodes over a real checkpointer, with call counters.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from fastaiagent import Chain, FunctionTool
from fastaiagent._internal.errors import ChainCycleError, ToolExecutionError
from fastaiagent.chain.interrupt import Resume, interrupt
from fastaiagent.chain.node import NodeType
from fastaiagent.checkpointers import SQLiteCheckpointer
from fastaiagent.checkpointers.protocol import Checkpointer

PG_DSN = os.environ.get("PG_TEST_DSN")
STORES = ["sqlite", "postgres"]


@pytest.fixture
def store(request: pytest.FixtureRequest, tmp_path: Any) -> Iterator[Checkpointer]:
    if request.param == "sqlite":
        cp = SQLiteCheckpointer(db_path=str(tmp_path / "cp.db"))
        cp.setup()
        try:
            yield cp
        finally:
            cp.close()
        return
    if not PG_DSN:
        pytest.skip("PG_TEST_DSN not set — skipping Postgres integration tests")
    from fastaiagent.checkpointers.postgres import PostgresCheckpointer

    schema = f"fastaiagent_t_{uuid.uuid4().hex[:8]}"
    pg = PostgresCheckpointer(PG_DSN, schema=schema)
    pg.setup()
    try:
        yield pg
    finally:
        with pg._get_pool().connection() as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()
        pg.close()


# ── an approval inside a retry loop ──────────────────────────────────────────


def _approval_loop(store: Checkpointer, calls: dict[str, int], cap: int) -> Chain:
    """draft -> approve -> publish; approve loops back to draft until a person approves."""

    def draft(topic: str) -> str:
        calls["draft"] += 1
        return f"draft {calls['draft']} on {topic}"

    def approve(text: str) -> str:
        calls["approve"] += 1
        decision = interrupt(reason="review the draft", context={"draft": text})
        return "APPROVED" if decision.approved else "REJECTED"

    def publish(text: str) -> str:
        calls["publish"] += 1
        return "published"

    chain = Chain("approval-loop", checkpointer=store)
    chain.add_node(
        "draft",
        tool=FunctionTool(name="draft", fn=draft),
        type=NodeType.tool,
        input_mapping={"topic": "{{input.topic}}"},
    )
    chain.add_node(
        "approve",
        tool=FunctionTool(name="approve", fn=approve),
        type=NodeType.tool,
        input_mapping={"text": "{{node_results.draft.output}}"},
    )
    chain.add_node(
        "publish",
        tool=FunctionTool(name="publish", fn=publish),
        type=NodeType.tool,
        input_mapping={"text": "{{node_results.draft.output}}"},
    )
    chain.connect("draft", "approve")
    chain.connect("approve", "publish")
    chain.connect(
        "approve",
        "draft",
        max_iterations=cap,
        exit_condition="{{node_results.approve.output}} == APPROVED",
    )
    return chain


@pytest.mark.parametrize("store", STORES, indirect=True)
@pytest.mark.parametrize("cap", [2, 3])
def test_a_loop_that_pauses_every_pass_still_stops_at_its_cap(
    store: Checkpointer, cap: int
) -> None:
    """Every reviewer says no. Before 1.106.0 each resume reset the count, so the loop asked
    for approval forever; now the resume that would start pass ``cap + 1`` raises."""
    calls = {"draft": 0, "approve": 0, "publish": 0}
    chain = _approval_loop(store, calls, cap)

    async def run() -> int:
        result = await chain.aexecute({"topic": "pricing"}, trace=False)
        resumes = 0
        while result.status == "paused":
            assert resumes < cap + 3, "the loop never reached its cap"
            resumes += 1
            result = await chain.aresume(result.execution_id, resume_value=Resume(approved=False))
        return resumes

    with pytest.raises(ChainCycleError, match=rf"max_iterations \({cap}\)"):
        asyncio.run(run())
    assert calls["draft"] == cap
    assert calls["publish"] == 0


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_an_approval_on_a_later_pass_leaves_the_loop_and_publishes_once(
    store: Checkpointer,
) -> None:
    calls = {"draft": 0, "approve": 0, "publish": 0}
    chain = _approval_loop(store, calls, cap=3)

    async def run() -> Any:
        result = await chain.aexecute({"topic": "pricing"}, trace=False)
        result = await chain.aresume(result.execution_id, resume_value=Resume(approved=False))
        assert result.status == "paused"
        return await chain.aresume(result.execution_id, resume_value=Resume(approved=True))

    result = asyncio.run(run())
    assert result.status == "completed"
    assert calls["draft"] == 2
    assert calls["publish"] == 1


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_the_pause_checkpoint_records_the_passes_taken(store: Checkpointer) -> None:
    """What resume reads back: the counter at each pause is the number of passes so far."""
    calls = {"draft": 0, "approve": 0, "publish": 0}
    chain = _approval_loop(store, calls, cap=5)

    async def run() -> list[int]:
        seen = []
        result = await chain.aexecute({"topic": "pricing"}, trace=False)
        for _ in range(3):
            pause = store.get_last(result.execution_id)
            assert pause is not None and pause.status == "interrupted"
            seen.append(pause.iteration_counters.get("cycle_approve_draft", 0))
            result = await chain.aresume(result.execution_id, resume_value=Resume(approved=False))
        return seen

    assert asyncio.run(run()) == [0, 1, 2]


# ── a loop that fails mid-pass, and a fork from inside a loop ─────────────────


def _retry_loop(store: Checkpointer, calls: dict[str, int], *, fail_on_check: int) -> Chain:
    """attempt -> check, check loops back to attempt and never passes (cap 3)."""

    def attempt(task: str) -> str:
        calls["attempt"] += 1
        return f"attempt {calls['attempt']}"

    def check(text: str) -> str:
        calls["check"] += 1
        if calls["check"] == fail_on_check:
            raise RuntimeError("checker unavailable")
        return "FAIL"

    chain = Chain("retry-loop", checkpointer=store)
    chain.add_node(
        "attempt",
        tool=FunctionTool(name="attempt", fn=attempt),
        type=NodeType.tool,
        input_mapping={"task": "{{input.task}}"},
    )
    chain.add_node(
        "check",
        tool=FunctionTool(name="check", fn=check),
        type=NodeType.tool,
        input_mapping={"text": "{{node_results.attempt.output}}"},
    )
    chain.connect("attempt", "check")
    chain.connect(
        "check",
        "attempt",
        max_iterations=3,
        exit_condition="{{node_results.check.output}} == PASS",
    )
    return chain


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_loop_resumed_after_a_failure_keeps_counting(store: Checkpointer) -> None:
    """The checker fails on pass 2. The resume re-runs pass 2's check and the loop stops after
    pass 3, three passes in all; a reset count gave it three more."""
    calls = {"attempt": 0, "check": 0}
    chain = _retry_loop(store, calls, fail_on_check=2)
    execution_id = "retry-after-failure"
    with pytest.raises(ToolExecutionError, match="checker unavailable"):
        chain.execute({"task": "t"}, execution_id=execution_id, trace=False)
    assert calls == {"attempt": 2, "check": 2}

    with pytest.raises(ChainCycleError, match=r"max_iterations \(3\)"):
        asyncio.run(chain.aresume(execution_id))
    assert calls["attempt"] == 3


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_loop_that_fails_at_the_start_of_a_pass_keeps_counting(store: Checkpointer) -> None:
    """``attempt`` fails on pass 2. The last checkpoint is pass 1's ``check``, the last node
    in graph order, so the resume used to restart the whole chain with a fresh count: five
    attempts against a cap of three."""
    calls = {"attempt": 0, "check": 0}
    chain = _retry_loop(store, calls, fail_on_check=-1)
    real_attempt = chain.nodes[0].tool

    def flaky(task: str) -> str:
        if calls["attempt"] == 1 and not flaky.failed:  # type: ignore[attr-defined]
            flaky.failed = True  # type: ignore[attr-defined]
            calls["attempt"] += 1
            raise RuntimeError("attempt service down")
        return real_attempt.fn(task)  # type: ignore[union-attr]

    flaky.failed = False  # type: ignore[attr-defined]
    chain.nodes[0].tool = FunctionTool(name="attempt", fn=flaky)
    with pytest.raises(ToolExecutionError, match="attempt service down"):
        chain.execute({"task": "t"}, execution_id="fails-at-pass-start", trace=False)
    assert calls == {"attempt": 2, "check": 1}

    with pytest.raises(ChainCycleError, match=r"max_iterations \(3\)"):
        asyncio.run(chain.aresume("fails-at-pass-start"))
    # pass 1 is not run again; pass 2's attempt is retried; pass 3 ends at the cap
    assert calls == {"attempt": 4, "check": 3}


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_fork_from_inside_a_loop_continues_its_count(store: Checkpointer) -> None:
    """A fork from pass 2's attempt has one pass behind it, so the branch runs passes 2 and
    3, not three new ones."""
    calls = {"attempt": 0, "check": 0}
    chain = _retry_loop(store, calls, fail_on_check=-1)
    with pytest.raises(ChainCycleError):
        chain.execute({"task": "t"}, execution_id="original", trace=False)
    assert calls == {"attempt": 3, "check": 3}

    attempts = [c for c in store.list("original") if c.node_id == "attempt"]
    second = attempts[1]
    assert second.iteration_counters == {"cycle_check_attempt": 1}

    calls.update(attempt=0, check=0)
    with pytest.raises(ChainCycleError, match=r"max_iterations \(3\)"):
        chain.fork("original", checkpoint_id=second.checkpoint_id)
    assert calls == {"attempt": 1, "check": 2}
