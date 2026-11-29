"""A resumed or forked chain carries on from where the run really was (1.106.0).

Until 1.106.0 a resume restarted at "the node after the last checkpoint" in graph order, which
is only the node the run took when the chain is a straight line:

* a run that routed to branch ``c`` and failed there resumed into branch ``b``, which it had
  never chosen, skipped ``c``, and reported ``completed``;
* after an approval, a sibling branch still waiting to run was never run;
* a fork re-made no routing at all, so changing the state at the fork point could not change
  the branch.

Now a resume or fork walks the run's record from the top (each step's saved result and state
stand in for running it) and goes live where the record ends. The promise, swept over store
(SQLite, Postgres) and over how the run continues:

    a continued run runs exactly the nodes the run would have run next, once each.

No mocks, no model: tool nodes over a real checkpointer, with a log of what ran.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from fastaiagent import Chain, FunctionTool
from fastaiagent._internal.errors import ChainResumeError, ToolExecutionError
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


class Script:
    """What each tool node does, and a log of what ran with what."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.got: dict[str, list[str]] = {}
        self.fail: set[str] = set()
        self.pause: set[str] = set()

    def tool(self, name: str) -> FunctionTool:
        def fn(x: str) -> str:
            self.ran.append(name)
            self.got.setdefault(name, []).append(x)
            if name in self.fail:
                raise RuntimeError(f"{name} is down")
            if name in self.pause:
                decision = interrupt(reason=f"approve {name}", context={})
                return f"{name}:{'yes' if decision.approved else 'no'}"
            return name

        return FunctionTool(name=name, fn=fn)


def _chain(
    store: Checkpointer,
    script: Script,
    edges: list[tuple[str, str, dict[str, Any]]],
    *,
    mapping: dict[str, str] | None = None,
    name: str = "sweep",
) -> Chain:
    chain = Chain(name, checkpointer=store)
    nodes = list(dict.fromkeys(n for s, t, _ in edges for n in (s, t)))
    for node in nodes:
        chain.add_node(
            node,
            tool=script.tool(node),
            type=NodeType.tool,
            input_mapping={"x": (mapping or {}).get(node, "{{input.kind}}")},
        )
    for source, target, kw in edges:
        chain.connect(source, target, **kw)
    return chain


def _resume(chain: Chain, execution_id: str, **kw: Any) -> Any:
    return asyncio.run(chain.aresume(execution_id, **kw))


BRANCH = [
    ("a", "b", {"condition": "{{state.kind}} == refund"}),
    ("a", "c", {}),
]
FAN = [("a", "b", {}), ("a", "c", {}), ("b", "d", {}), ("c", "d", {})]


# ── resume after a failure ───────────────────────────────────────────────────


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_resume_after_a_failure_stays_on_the_branch_the_run_took(store: Checkpointer) -> None:
    """The run is a question, so ``a`` routes to ``c``. ``c`` fails. The resume used to run
    ``b`` (the refund branch) and skip ``c``."""
    script = Script()
    chain = _chain(store, script, BRANCH)
    script.fail = {"c"}
    with pytest.raises(ToolExecutionError):
        chain.execute({"kind": "question"}, execution_id="branch", trace=False)
    assert script.ran == ["a", "c"]

    script.fail, script.ran = set(), []
    result = _resume(chain, "branch")
    assert result.status == "completed"
    assert script.ran == ["c"]
    assert set(result.node_results) == {"c"}  # what this resume ran, as before


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_resume_after_a_failure_in_a_fan_out_runs_the_rest_once(store: Checkpointer) -> None:
    script = Script()
    chain = _chain(store, script, FAN)
    script.fail = {"c"}
    with pytest.raises(ToolExecutionError):
        chain.execute({"kind": "k"}, execution_id="fan-fail", trace=False)
    assert script.ran == ["a", "b", "c"]

    script.fail, script.ran = set(), []
    assert _resume(chain, "fan-fail").status == "completed"
    assert script.ran == ["c", "d"]


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_modified_state_reaches_the_node_that_runs_next(store: Checkpointer) -> None:
    script = Script()
    chain = _chain(store, script, [("a", "c", {})], mapping={"c": "{{state.fix}}"})
    script.fail = {"c"}
    with pytest.raises(ToolExecutionError):
        chain.execute({"kind": "k"}, execution_id="patched", trace=False)

    script.fail = set()
    result = _resume(chain, "patched", modified_state={"fix": "ok"})
    assert result.status == "completed"
    assert script.got["c"][-1] == "ok"


# ── resume after an approval ─────────────────────────────────────────────────


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_an_approval_resume_runs_the_sibling_still_waiting(store: Checkpointer) -> None:
    """``b`` pauses for approval while ``c`` waits. The resume used to run ``b`` and ``d``
    and never ``c``."""
    script = Script()
    chain = _chain(store, script, FAN)
    script.pause = {"b"}
    paused = chain.execute({"kind": "k"}, execution_id="fan-pause", trace=False)
    assert paused.status == "paused" and script.ran == ["a", "b"]

    script.ran = []
    result = _resume(chain, "fan-pause", resume_value=Resume(approved=True))
    assert result.status == "completed"
    assert script.ran == ["b", "c", "d"]
    assert result.node_results["b"]["output"] == "b:yes"


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_two_resumes_in_a_row_follow_the_whole_record(store: Checkpointer) -> None:
    """Both branches pause. The second resume walks the first run and the first resume."""
    script = Script()
    chain = _chain(store, script, FAN)
    script.pause = {"b", "c"}
    assert chain.execute({"kind": "k"}, execution_id="twice", trace=False).status == "paused"

    script.ran = []
    first = _resume(chain, "twice", resume_value=Resume(approved=True))
    assert first.status == "paused" and script.ran == ["b", "c"]

    script.ran = []
    second = _resume(chain, "twice", resume_value=Resume(approved=False))
    assert second.status == "completed"
    assert script.ran == ["c", "d"]
    assert second.node_results["c"]["output"] == "c:no"


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_run_that_paused_on_its_first_node_resumes(store: Checkpointer) -> None:
    script = Script()
    chain = _chain(store, script, FAN)
    script.pause = {"a"}
    assert chain.execute({"kind": "k"}, execution_id="first", trace=False).status == "paused"

    script.ran = []
    result = _resume(chain, "first", resume_value=Resume(approved=True))
    assert result.status == "completed"
    assert script.ran == ["a", "b", "c", "d"]


# ── fork ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_fork_with_changed_state_takes_the_branch_the_change_selects(
    store: Checkpointer,
) -> None:
    """The fork's changes are the state at the fork point, so the routing out of it sees
    them. The original run is left as it was."""
    script = Script()
    chain = _chain(store, script, BRANCH)
    chain.execute({"kind": "question"}, execution_id="orig", trace=False)
    assert script.ran == ["a", "c"]

    (at_a,) = [c for c in store.list("orig") if c.node_id == "a"]
    # Unchanged, the fork takes the run's own branch (it used to run ``b``, next in order).
    script.ran = []
    assert chain.fork("orig", checkpoint_id=at_a.checkpoint_id).status == "completed"
    assert script.ran == ["c"]

    script.ran = []
    forked = chain.fork("orig", checkpoint_id=at_a.checkpoint_id, modified_state={"kind": "refund"})
    assert forked.status == "completed" and forked.execution_id != "orig"
    assert script.ran == ["b"]
    assert [c.node_id for c in store.list("orig") if c.step_type == "node"] == ["a", "c"]


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_fork_with_a_new_input_gives_it_to_the_next_node(store: Checkpointer) -> None:
    """``fork(input=...)`` reaches the node after the fork point as before."""
    script = Script()
    chain = _chain(store, script, [("a", "b", {})], mapping={"b": "{{input.input}}"})
    chain.execute({"input": "first", "kind": "k"}, execution_id="orig-input", trace=False)
    (at_a,) = [c for c in store.list("orig-input") if c.node_id == "a"]
    chain.fork("orig-input", checkpoint_id=at_a.checkpoint_id, input="second")
    assert script.got["b"] == ["first", "second"]


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_fork_that_fails_resumes_across_both_records(store: Checkpointer) -> None:
    """A fork's record starts with its source's steps; its origin row names them."""
    script = Script()
    line = [("a", "b", {}), ("b", "c", {}), ("c", "d", {})]
    chain = _chain(store, script, line)
    chain.execute({"kind": "k"}, execution_id="source", trace=False)
    (at_b,) = [c for c in store.list("source") if c.node_id == "b"]

    script.fail, script.ran = {"c"}, []
    fork_ids_before = set(_executions(store))
    with pytest.raises(ToolExecutionError):
        chain.fork("source", checkpoint_id=at_b.checkpoint_id)
    assert script.ran == ["c"]
    (fork_id,) = set(_executions(store)) - fork_ids_before
    (origin,) = [c for c in store.list(fork_id) if c.step_type == "fork_origin"]
    assert origin.node_input["source_execution_id"] == "source"

    script.fail, script.ran = set(), []
    assert _resume(chain, fork_id).status == "completed"
    assert script.ran == ["c", "d"]


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_fork_from_the_last_step_writes_nothing(store: Checkpointer) -> None:
    script = Script()
    chain = _chain(store, script, [("a", "b", {})])
    chain.execute({"kind": "k"}, execution_id="ends", trace=False)
    (at_b,) = [c for c in store.list("ends") if c.node_id == "b"]
    before = set(_executions(store))
    with pytest.raises(ChainResumeError, match="last node in the chain"):
        chain.fork("ends", checkpoint_id=at_b.checkpoint_id)
    assert set(_executions(store)) == before


# ── what a record cannot do ──────────────────────────────────────────────────


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_chain_changed_since_the_run_is_refused_not_guessed(store: Checkpointer) -> None:
    script = Script()
    line = [("a", "b", {}), ("b", "c", {})]
    chain = _chain(store, script, line)
    script.fail = {"c"}
    with pytest.raises(ToolExecutionError):
        chain.execute({"kind": "k"}, execution_id="changed", trace=False)

    changed = _chain(store, script, [("a", "x", {}), ("x", "b", {}), ("b", "c", {})])
    script.fail, script.ran = set(), []
    with pytest.raises(ChainResumeError, match=r"record says step 2 ran node 'b'.*now runs 'x'"):
        _resume(changed, "changed")
    assert script.ran == []


@pytest.mark.parametrize("store", STORES, indirect=True)
def test_a_run_recorded_before_1_106_still_resumes(store: Checkpointer) -> None:
    """A record with no saved input (an older SDK wrote it) resumes the old way: at the
    node after the last checkpoint."""
    script = Script()
    chain = _chain(store, script, [("a", "b", {}), ("b", "c", {})])
    script.fail = {"c"}
    with pytest.raises(ToolExecutionError):
        chain.execute({"kind": "k"}, execution_id="old", trace=False)
    _forget_inputs(store, "old")

    script.fail, script.ran = set(), []
    assert _resume(chain, "old").status == "completed"
    assert script.ran == ["c"]


# ── helpers ──────────────────────────────────────────────────────────────────


def _executions(store: Checkpointer) -> list[str]:
    if isinstance(store, SQLiteCheckpointer):
        rows = store._conn().fetchall("SELECT DISTINCT execution_id FROM checkpoints", ())
        return [r["execution_id"] for r in rows]
    with store._get_pool().connection() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(f"SELECT DISTINCT execution_id FROM {store._t_checkpoints}")  # type: ignore[attr-defined]
        return [r[0] for r in cur.fetchall()]


def _forget_inputs(store: Checkpointer, execution_id: str) -> None:
    """Make a record look like one an SDK before 1.106.0 wrote."""
    if isinstance(store, SQLiteCheckpointer):
        store._conn().execute(
            "UPDATE checkpoints SET node_input = '{}' WHERE execution_id = ?", (execution_id,)
        )
        return
    with store._get_pool().connection() as conn, conn.cursor() as cur:  # type: ignore[attr-defined]
        cur.execute(
            f"UPDATE {store._t_checkpoints} SET node_input = '{{}}'::jsonb "  # type: ignore[attr-defined]
            "WHERE execution_id = %s",
            (execution_id,),
        )
        conn.commit()
