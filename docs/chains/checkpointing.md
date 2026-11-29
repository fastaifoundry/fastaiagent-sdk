# Checkpointing

Chains automatically checkpoint state after each node. If execution fails, you can resume from the last successful checkpoint instead of restarting from scratch.

Checkpointing is built on a `Checkpointer` protocol with pluggable backends. The default is `SQLiteCheckpointer`, which writes to the unified `local.db`.

> **Durability covers more than crash recovery.** This page documents the
> Chain-level checkpoint API. For suspending HITL via `interrupt()`,
> resume entry points (Python / HTTP / CLI), the `/approvals` UI,
> Postgres for production, and the `@idempotent` decorator that makes
> resumed nodes safe to re-run, see the
> [Durability section](../durability/index.md).

## How It Works

```python
from fastaiagent import Chain

# Enable checkpointing (on by default)
chain = Chain("my-pipeline")
chain.add_node("step1", agent=agent1)
chain.add_node("step2", agent=agent2)
chain.add_node("step3", agent=agent3)
chain.connect("step1", "step2")
chain.connect("step2", "step3")

# First run — step2 might fail
try:
    result = chain.execute({"input": "data"})
except Exception as e:
    print(f"Failed: {e}")
```

After each node completes, the chain state is saved to a checkpoint. The `execution_id` returned in `ChainResult` identifies the run for resume.

## Resuming from a Checkpoint

```python
# Resume from where it failed
result = await chain.resume(
    execution_id="<saved-execution-id>",
    modified_state={"retry_count": 1},  # Optional: patch state before resuming
)
```

The chain carries on from where the run really was, merges in your modified state, and runs the nodes the run would have run next.

The nodes that already ran keep their results: `{{node_results.<node>.output}}` in a later node's `input_mapping` or an edge `condition` resolves on a resumed run (and on a `fork` / `afork`, up to the fork point) exactly as it would have in the original run. Before 1.95.0 a resumed or forked run started with an empty `node_results`, so such a template rendered empty and the run finished `completed` with the wrong result, or routed down the wrong branch.

### Where a resume carries on

A resume walks the chain from the top again, following the run's record. For each step the run
already finished, it takes the step's saved result and state instead of running the node, and
routes from them the way the run did. Where the record ends it runs nodes for real. So a resumed
run:

- stays on the branch the run took;
- runs a branch that was still waiting when the run paused or failed (in a fan-out, the sibling
  of the node that paused);
- carries on a loop at the pass where it stopped, with the pass count it had (see
  [Cyclic Workflows](cyclic-workflows.md#a-loop-across-a-pause-a-failure-or-a-fork));
- runs each node it still has to run once, and no node the run already finished.

`modified_state` is applied to the state the first node to run is given. `result.node_results`
holds only the nodes this resume ran.

[`examples/118_chain_resume_where_it_was.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/118_chain_resume_where_it_was.py)
runs both cases offline: a support ticket that failed on the answer branch resumes there (it
used to resume into the refund branch), and an approval resumes with the CRM update that was
waiting behind it (it used to be skipped).

A fork (`chain.fork(execution_id, checkpoint_id=...)`) walks the source run's record up to the
step you fork from, under a new `execution_id`. Its `modified_state` / `input` changes are the
state at that step, so the routing out of it sees them: change what a condition reads and the
branch can take the other path. A fork from the last step raises `ChainResumeError` and writes
nothing. A resume of a fork walks the source's steps and then the fork's own.

The record must match the chain. If you changed the chain's nodes or edges since the run, a
resume or fork stops with `ChainResumeError` (`its record says step 2 ran node 'b', but the chain
now runs 'x' there`) instead of guessing. Fork it from an earlier step, or start a new run.

A run recorded before 1.106.0 has no saved input to walk with, and resumes the old way: at the
node after the last checkpoint, in graph order. So does a run whose record is incomplete because
only its latest checkpoint was restored from the platform onto a new machine.

!!! warning "Changed in 1.106.0"

    Before 1.106.0 a resume or fork restarted at "the node after the last checkpoint" in graph
    order. That is only the node the run took when the chain is a straight line. A run that had
    routed to one branch and failed there resumed into another branch; a sibling waiting after an
    approval never ran; a loop that failed at the start of a pass restarted with a fresh count.
    Each was reported `completed`.

## Custom Checkpoint Backend

The default `SQLiteCheckpointer` is right for local development and
single-process production deployments. For multi-process or distributed
deployments — e.g. an HTTP worker pool that any of N replicas could
serve a `chain.resume(...)` request from — use `PostgresCheckpointer`.

```python
from fastaiagent import Chain, SQLiteCheckpointer
from fastaiagent.checkpointers.postgres import PostgresCheckpointer

# Local development / single-process production:
chain = Chain("flow", checkpointer=SQLiteCheckpointer(db_path="/path/to/local.db"))

# Multi-process production — any worker can resume any execution:
chain = Chain("flow", checkpointer=PostgresCheckpointer(
    "postgresql://user:pass@host/db",
    schema="fastaiagent",  # default; pass a custom name to share one DB
))
```

`PostgresCheckpointer` ships under the `[postgres]` extra
(`pip install 'fastaiagent[postgres]'`). It uses psycopg3 with `JSONB`
columns, `TIMESTAMPTZ` timestamps, a partial index on the
`failed`/`interrupted` rows, and a single `DELETE … RETURNING *` atomic
claim for `chain.resume(...)` — concurrent resumers see `AlreadyResumed`
deterministically.

> **Migration note (v1.0):** the constructor kwarg was renamed from `checkpoint_store` to `checkpointer`, and `CheckpointStore` was renamed to `SQLiteCheckpointer`. There is no deprecation alias — update call sites directly.

## Inspecting Checkpoints

```python
from fastaiagent import SQLiteCheckpointer

store = SQLiteCheckpointer()
store.setup()

for cp in store.list(execution_id="<id>"):
    print(f"Node: {cp.node_id}, State: {cp.state_snapshot}")

latest = store.get_last(execution_id="<id>")
print(f"Last completed: {latest.node_id}")   # "run_end" on a run that has ended
```

!!! note "`get_last` on a finished run returns the terminal marker"

    Since 1.65.0 every run that ends — successfully or not — writes one
    `run_end` row, and it is the newest. It is a tombstone, not an address: its
    `node_id` names no node. Code that picks a re-entry point should call
    `latest_resumable` (to resume) or `latest_forkable` (to branch) rather than
    `get_last`; see [Run-end helpers](../durability/api-reference.md#run-end-helpers).

The `Checkpointer` protocol also exposes `get_by_id`, `delete_execution`, and `prune(older_than=…)` for housekeeping.

## Disabling Checkpointing

For lightweight chains that don't need persistence:

```python
chain = Chain("quick-pipeline", checkpoint_enabled=False)
```

## Error Handling

```python
from fastaiagent._internal.errors import ChainCheckpointError

try:
    result = await chain.resume(execution_id="nonexistent-id")
except ChainCheckpointError as e:
    print(f"Checkpoint error: {e}")
```

---

## Next Steps

- [Chains](index.md) — Core chain documentation
- [Cyclic Workflows](cyclic-workflows.md) — Retry loops and exit conditions
- [Human-in-the-Loop](hitl.md) — Pause chains for human approval
- [Replay](../replay/index.md) — Debug failed executions with trace replay
