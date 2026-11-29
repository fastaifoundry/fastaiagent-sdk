# Durability API reference

Every primitive the v1.0 durability surface ships, with exact signatures
and the contract each one upholds. For tutorials, start with
[Quickstart](quickstart.md). For end-to-end shapes, see
[Patterns](patterns.md).

## Public exports

All of these are importable directly from the top-level `fastaiagent`
package:

```python
from fastaiagent import (
    # Checkpointers
    Checkpointer,            # Protocol — implement to add a backend.
    SQLiteCheckpointer,      # Default backend.
    PendingInterrupt,        # Pydantic model for /api/pending-interrupts rows.

    # Suspension primitives
    interrupt,               # Call from any node to suspend.
    Resume,                  # Value passed to aresume().
    InterruptSignal,         # Internal control-flow exception.
    AlreadyResumed,          # Raised on a stale claim, or on a run that already finished.

    # Side-effect protection
    idempotent,              # Decorator.
    IdempotencyError,        # Raised on non-JSON-serializable returns.
)
```

`PostgresCheckpointer` is **lazily** importable and only loads psycopg
when actually used:

```python
from fastaiagent.checkpointers.postgres import PostgresCheckpointer
# requires `pip install 'fastaiagent[postgres]'`
```

## `job_scope`

```python
@contextmanager
def job_scope(
    *,
    api_key: str | None = None,
    target: str | None = None,
    project: str | None = None,
    tools: Sequence[Any] | None = None,
    normalize: bool | None = None,
    framework: str | None = None,
) -> Iterator[None]: ...
```

Request-scopes the SDK's process-global state to the current job so a runner can
run concurrent jobs for one tenant in one process without cross-job clobbering —
the `connect()` connection, the tool registry, the local `project_id`, and the
trace-normalize flags. Omitted connection fields inherit the global `connect()`;
tools are overlaid on the global registry (job wins on a name collision) and
tools created inside the scope stay job-local. **Outside** a `job_scope` every
accessor uses the process global, so the single-agent path is unchanged.

ContextVar-based and async-task-local: launch each job as its own
`asyncio.create_task`. See [Concurrency & job scoping](concurrency.md).

## `interrupt`

```python
def interrupt(reason: str, context: dict[str, Any]) -> Resume: ...
```

Suspend the current workflow. First call (no resume value in scope):
raises `InterruptSignal`. The chain / agent executor catches it,
persists an `interrupted` checkpoint plus a row in `pending_interrupts`,
and returns `ChainResult(status="paused")` /
`AgentResult(status="paused")`. Second call (after `chain.aresume(...)`):
returns the `Resume` value the resumer passed in.

The `context` dict is **JSON-serialized at suspend time** and frozen
into the checkpoint and the pending row. The resumer always sees the
original snapshot — context is never recomputed. See
[the frozen-context invariant](side-effects.md#the-frozen-context-invariant).

## `Resume`

```python
class Resume(BaseModel):
    approved: bool
    metadata: dict[str, Any] = Field(default_factory=dict)
```

Value passed to `chain.aresume(...)` /
`agent.aresume(...)` / `swarm.aresume(...)` /
`supervisor.aresume(...)` and returned by `interrupt()` on resume.

The `metadata` dict is the structured channel for non-decision data:
`{"approver": "alice", "reason": "verified ID", "ticket": "T-1234"}`.

!!! warning "`approved` and `metadata` are the only two fields"
    There is no `data` field. `Resume` ignores unknown keyword arguments, so
    `Resume(approved=True, data={"amount": 500})` **silently drops** the `data`
    dict — no error, and `model_extra` is `None`. Put non-approval payload in
    `metadata` instead:

    ```python
    Resume(approved=True, metadata={"amount": 500, "approver": "alice"})
    ```

    If you have seen `data` described as *reserved for non-approval resume
    cases*, read that as a note about a possible future field rather than an
    API: nothing declares it, nothing reads it, and passing it today loses your
    payload.

## `InterruptSignal`

```python
class InterruptSignal(Exception):
    reason: str
    context: dict[str, Any]
```

Raised by `interrupt()` when no resume value is in scope. The chain /
agent / swarm / supervisor executors catch it; user code should not.

## `AlreadyResumed`

```python
class AlreadyResumed(Exception): ...
```

Raised by `chain.aresume(...)` (and friends) in two situations:

1. **The `pending_interrupts` row was already claimed by another resumer.**
   Concurrency safety net: a double-clicked Approve button, two webhook
   deliveries of the same payload, or two replicas racing on the same
   execution all converge here.
2. **The run already finished.** Since 1.65.0 a completed run writes a run-end
   marker, and resuming one raises rather than silently re-executing it. To run
   again, use a fresh `execution_id`; to branch from a step of the finished run,
   call `fork(execution_id, checkpoint_id=<an earlier step>)` — with an
   **explicit** `checkpoint_id`, because a bare `fork()` branches from the last
   executed step and a chain that ran to its last node has nothing downstream of
   it. A **failed** run is still resumable — that is crash recovery, not a
   repeat.

The HTTP `POST /api/executions/{id}/resume` endpoint maps this to
`409 Conflict`. The CLI's `fastaiagent resume` exits with code 2.

## `Chain.aresume`

```python
async def aresume(
    self,
    execution_id: str,
    *,
    resume_value: Resume | None = None,
    modified_state: dict[str, Any] | None = None,
) -> ChainResult: ...
```

Async alias for `Chain.resume(...)` — exists so `Chain` matches the
`Agent` / `Swarm` / `Supervisor` surface, letting the HTTP / CLI
entrypoints treat all four runner types uniformly.

For an interrupted checkpoint: pass `resume_value`. The
`pending_interrupts` row is atomically claimed before the suspended
node re-executes. Concurrent resumers see `AlreadyResumed`.

For a failed checkpoint (no `interrupt()`, just a regular exception):
pass `modified_state` to patch chain state before the next node runs.
This is the v0.x behavior, preserved.

Either way the resume carries on with the nodes the run would have run next: it walks
the run's record from the top and goes live where the record ends (1.106.0; see
[Where a resume carries on](../chains/checkpointing.md#where-a-resume-carries-on)).
`ChainResumeError` when the chain's nodes or edges no longer match the record.
`result.node_results` holds only the nodes this resume ran.

## `Chain.afork`

```python
async def afork(
    self,
    execution_id: str,
    *,
    checkpoint_id: str | None = None,
    input: Any | None = None,
    modified_state: dict[str, Any] | None = None,
    context: Any | None = None,
) -> ChainResult: ...
```

Fork a run from a saved checkpoint into a **new, independent** execution.
Unlike `resume` (which continues the *same* `execution_id`), `afork` branches
under a **fresh** id, so the original run is left completely intact.
`checkpoint_id` selects the step to branch from (omit for the last **executed**
step — the run-end marker is skipped, because it names no node to run forward
from; `checkpointer.list(execution_id)` lists ids). `input` / `modified_state`
patch the state **at** the fork point, so the routing out of that step sees them
and the branch can diverge there; the chain then runs what comes after it, the way
the run would have. The fork walks the source run's record up to that step
(1.106.0), so it keeps the branch, the waiting siblings and the loop count the run
had there. A fork from the last step raises `ChainResumeError` and writes nothing.
The result's `execution_id` is the new forked id, linked to the source via
`parent_checkpoint_id`; its origin row also names the source run and step in
`node_input`, so a resume of the fork walks both records. A sync `fork(...)`
wrapper exists.

Unlike `resume`, forking a **finished** run is ordinary rather than refused — a
fork writes a new `execution_id` and leaves the original untouched. Forking a
**failed** run branches from its last executed step. Either way the run is
pulled down from the plane first when this machine has never seen it
([`restore_if_missing`](#restore_if_missing)) — wired into `afork` in 1.67.0,
having been on the resume paths only.

!!! note "A forked branch closes itself (1.68.0)"
    The branch now writes its own `run_end` row under its own `execution_id`,
    the same as any run: `failed` when it raises, `completed` when it finishes,
    none when it pauses. Before 1.68.0 `afork` wrote neither, so a dead branch
    was indistinguishable from one that merely stopped.

    What that changes for **resuming the branch** — and the direction is the one
    people guess wrong: a **completed** branch is now refused with
    `AlreadyResumed`, exactly like a completed run, where it previously
    re-executed. A **crashed** branch is *not* refused —
    [`latest_resumable`](#run-end-helpers) steps over a `failed` marker and hands
    back the last real checkpoint, because crash recovery is the feature. The
    marker's value on a crash is that the branch is now *distinguishable* as
    dead, on the branch's own row rather than by inference.

This is the SDK's checkpoint-fork primitive. Trace-based counterfactual replay
(re-deriving a run from ingested spans) is the Enterprise plane's job, not the
SDK's.

## `Agent.aresume`

```python
async def aresume(
    self,
    execution_id: str,
    *,
    resume_value: Resume | None = None,
    context: RunContext[Any] | None = None,
    agent_path_prefix: str | None = None,
    **kwargs: Any,
) -> AgentResult: ...
```

Three resume shapes are auto-detected from the latest checkpoint:

1. **Interrupted** — pass `resume_value`. Claims the pending row,
   re-invokes the suspended tool with `_resume_value` in scope.
2. **Tool-boundary crash** — saved tool re-invoked with saved args; LLM
   is **not** re-called. Managed governance is asked again first (1.90.0).
3. **Turn-boundary crash** — loop re-enters at the saved turn,
   re-issuing the LLM call.

In shapes 1 and 2 the re-invoked call takes the same governed path as a call
inside the loop (1.90.0): `tool_call` guardrails, `wrap_tool` middleware, the
`tool.<name>` span, the tool's timeout and retries, `tool_result` guardrails.

In shapes 1 and 2 the resumed tool's result is appended to the saved history
before the loop continues. If that turn declared **several** tool calls and the
crash or pause landed on one of the earlier ones, the siblings are answered with
a note saying the tool did not run — they are **not re-dispatched**, so their side
effects never happen. Every assistant `tool_calls` message therefore leaves the
resume with exactly one result per `tool_call_id`, which is what OpenAI and
Anthropic require of the next request. See
[Concepts → A turn with several tool calls](concepts.md#a-turn-with-several-tool-calls).

`agent_path_prefix` is an advanced kwarg used by `Supervisor`'s
delegate tools to scope the resume to a worker's subtree (so the
worker doesn't accidentally pick up a sibling supervisor pre-tool
checkpoint as "latest").

### A resume is its own, linked trace

Since 1.89.0 each resume opens one root `agent.<name>` span around the
re-invoked tool and the continued loop. Before, it opened none: the model
calls it made were stored as orphan `llm.*` traces, the re-invoked tool ran
outside any agent, and the result's `trace_id` was `None`.

The resume is a **new trace**, linked to the original by attributes, not by
parentage:

| Attribute | Value |
|---|---|
| `agent.execution_id` | the execution's id, on every run of it (the original carries it too) |
| `agent.resumed_execution_id` | set only on a resume |
| `agent.resume.node_id` | where it re-entered |
| `agent.resume.kind` | `approval`, `interrupt`, `tool_boundary` or `turn_boundary` |
| `agent.resume.approved` | with a `resume_value` |
| `agent.resume.resolver` | `Resume.metadata["resolver"]`, else `["approver"]` |
| `agent.resume.reason` | `Resume.metadata["reason"]`; a payload key, held back on export under `FASTAIAGENT_TRACE_PAYLOADS=0` |
| `agent.status` | `completed`, `paused`, or (1.91.0) `cancelled` |

To find every trace of one execution, match `agent.execution_id` (or
`chain.`/`swarm.`/`supervisor.execution_id`). `result.trace_id` names the
resume's trace even when it pauses again. A refused resume (`AlreadyResumed`,
`ChainCheckpointError`) opens no span. Pass `trace=False` to skip the span.
`afork` works the same way and stamps `agent.forked_execution_id`,
`agent.fork.of_execution` and `agent.fork.checkpoint_id`; a fork without
`input` used to open no span either.

On a connected plane, a paused-then-resumed run is therefore two traces, both
rooted at `agent.<name>`, instead of one agent trace plus agent-less `llm.*`
traces.

In the Local UI, approving from `/approvals/{execution_id}` lands on the
execution page, whose **Outcome** card shows the decision, the reason, the
final output and both runs, each linked to its trace:

![An approval resolved in the UI: Resumed (approved), the Outcome card with the reason, the final output and the paused and resumed runs, and the timeline's interrupt marked resolved](../ui/screenshots/189-playground-09-execution-outcome.png)

## `Agent.afork`

```python
async def afork(
    self,
    execution_id: str,
    *,
    checkpoint_id: str | None = None,
    input: AgentInput | None = None,
    context: RunContext[Any] | None = None,
    **kwargs: Any,
) -> AgentResult: ...
```

Fork an agent run from a checkpoint into a **new** execution (sibling of
`aresume`). Pass `input` to re-ask the run with a different request — the
counterfactual "what if the user had asked X"; the branch runs as a fresh,
traced conversation under the new id. Omit `input` to re-run the restored
conversation forward (e.g. with a modified `context`); the restored history is
balanced first, so a branch taken at a pre-tool checkpoint answers the calls it
steps over instead of sending the provider a history it rejects. The new run
links back to the source via `parent_checkpoint_id` — at the last **executed**
turn, never at the run-end marker, and without inheriting that marker's
`run_status` into the branch's state (both fixed in 1.67.0). A sync `fork(...)`
wrapper exists.
`Swarm` / `Supervisor` forking is a planned fast-follow.

Since 1.68.0 the branch also writes its own terminal `run_end` row — `failed` on
a crash, `completed` on a finished branch — so the same
`AlreadyResumed`-on-complete / step-over-on-failure rule that governs any run now
governs a forked one. See the note under [`Chain.afork`](#chainafork).

## `Swarm.aresume`

```python
async def aresume(
    self,
    execution_id: str,
    *,
    resume_value: Resume | None = None,
    context: RunContext[Any] | None = None,
    **kwargs: Any,
) -> AgentResult: ...
```

Determines the active agent from the latest checkpoint's `agent_path`,
recovers `SwarmState` from the most recent `handoff:N` boundary, then
either:

- calls `agent.aresume(...)` (interrupt resume), or
- calls `agent.arun(...)` (crash recovery — re-issues LLM).

After the active agent returns, the swarm loop continues with
remaining handoffs, allowlists, and `max_handoffs` enforced.

Since 1.67.0 the whole resume runs inside its own `swarm.<name>` root span, so
a resumed swarm renders as **one** trace and the returned `AgentResult` carries
its `trace_id`. Before that it opened no span at all: the resumed agents' spans
were emitted as unrelated orphan roots, and the result had nothing for an eval
case, a replay or the UI to point at. The resumed run is a new trace — a resume
is a new execution of the same `execution_id`, not a continuation of the
original trace.

## `Supervisor.aresume`

```python
async def aresume(
    self,
    execution_id: str,
    *,
    resume_value: Resume | None = None,
    context: RunContext[Any] | None = None,
    **kwargs: Any,
) -> AgentResult: ...
```

Recovers the original supervisor input from the supervisor's earliest
checkpoint, binds `_resume_value` in a ContextVar, and re-runs
`supervisor.arun(...)`. The supervisor's LLM is re-issued; each
`delegate_to_<role>` tool detects existing worker state and resumes
that worker instead of running it fresh.

## `idempotent`

```python
def idempotent(
    fn: Callable[..., Any] | None = None,
    *,
    key_fn: Callable[..., str] | None = None,
) -> Callable[..., Any]: ...
```

Decorator. Cache the wrapped function's result by
`(execution_id, sha256(qualname + args + kwargs))` so a re-executed
node — typically the suspended node on resume from `interrupt()` —
does not re-run the side effect.

```python
@idempotent
def charge_customer(amount, customer_id):
    return stripe.charge(...)

@idempotent(key_fn=lambda user, req: f"{user.id}:{req.id}")
def process(user, req):
    ...
```

- First call inside an execution: runs the body, stores the result.
- Subsequent calls in the same execution with the same key: returns
  the cached value, never re-runs the body.
- Calls in a different execution_id: cache miss, runs again.
- Calls outside any chain run: no caching, body runs every time.

Returns are stored via `pydantic_core.to_jsonable_python`, so Pydantic
models and dataclasses round-trip cleanly. Non-JSONable returns raise
`IdempotencyError` at the first call.

A consequence: the first call returns the original Python object; a
**cache hit** returns the JSON-deserialized form (a dict, list, or
primitive). Design idempotent functions to return plain data, or
hydrate the cached dict back into a model at the call site.

## `IdempotencyError`

```python
class IdempotencyError(Exception): ...
```

Raised when an `@idempotent` function returns a value that is not
JSON-serializable (e.g. an open file handle, a live socket). Wrap the
return in a Pydantic model, return plain data, or split this into a
non-cached node.

## `Checkpointer` (Protocol)

```python
@runtime_checkable
class Checkpointer(Protocol):
    def setup(self) -> None: ...
    def put(self, checkpoint: Checkpoint) -> None: ...
    def put_writes(self, execution_id: str, checkpoint_id: str, writes: list[Any]) -> None: ...
    def get_last(self, execution_id: str) -> Checkpoint | None: ...
    def get_by_id(self, execution_id: str, checkpoint_id: str) -> Checkpoint | None: ...
    def list(self, execution_id: str, *, limit: int = 100) -> list[Checkpoint]: ...
    def list_pending_interrupts(self, *, limit: int = 100) -> list[PendingInterrupt]: ...
    def record_interrupt(self, checkpoint: Checkpoint, pending: PendingInterrupt) -> None: ...
    def delete_pending_interrupt_atomic(self, execution_id: str) -> PendingInterrupt | None: ...
    def delete_execution(self, execution_id: str) -> None: ...
    def get_idempotent(self, execution_id: str, function_key: str) -> Any | None: ...
    def put_idempotent(self, execution_id: str, function_key: str, result: Any) -> None: ...
    def prune(self, older_than: timedelta) -> int: ...
```

Two contract requirements that are not in the type signatures:

- **`record_interrupt(...)` must persist both rows in one transaction.**
  The `/approvals` UI must never observe a half-suspended workflow
  (interrupted checkpoint without a `pending_interrupts` row, or vice
  versa).
- **`delete_pending_interrupt_atomic(...)` must be atomic with respect
  to concurrent callers.** Of N callers on the same execution_id,
  exactly one returns the row; the rest return `None`. Postgres uses
  `DELETE … RETURNING *`; SQLite uses `BEGIN; SELECT; DELETE; COMMIT`.

`prune(older_than)` must skip `interrupted` checkpoints — pending HITL
workflows that have been waiting longer than the cutoff are preserved.

Two **optional** protocols sit alongside it, deliberately separate so adding
either never stops an existing third-party checkpointer from conforming:

```python
@runtime_checkable
class ReplicatedCheckpointer(Protocol):        # connected-plane outbox
    def fetch_unsynced(self, limit: int, project_id: str | None = None) -> list[dict]: ...
    def mark_synced(self, checkpoint_ids: list[str]) -> None: ...

@runtime_checkable
class QuarantinableCheckpointer(Protocol):     # poison-row parking
    def mark_quarantined(self, reasons: dict[str, str]) -> None: ...
```

`mark_quarantined` sets the same "no longer a re-send candidate" flag
`mark_synced` sets **and** records why the row can never reach the plane, so the
two stay distinguishable. A checkpointer without it keeps the older behaviour —
the rows stay buffered and the drain stops — because losing a checkpoint you
cannot record the loss of is worse than stalling. See
[Connected checkpoints](connected-checkpoints.md).

## Run-end helpers

```python
from fastaiagent.chain.checkpoint import (
    RUN_END, is_run_end, latest_forkable, latest_resumable,
)
```

```text
is_run_end(checkpoint) -> bool
latest_resumable(checkpointer, execution_id, *, latest=None, runner="Execution") -> Checkpoint | None
latest_forkable(checkpointer, execution_id, *, checkpoint_id=None) -> Checkpoint | None
```

`is_run_end` is true for the terminal row a run writes when it ends. A
`step_type` of `None` — every checkpoint written before local schema v20 — reads
as *not* an ending, which keeps pre-upgrade runs resumable.

`latest_resumable` is what every resume path calls instead of `get_last`. It
raises [`AlreadyResumed`](#alreadyresumed) for a `completed` run-end marker, and
steps **past** a `failed` one to the last real checkpoint. Use it if you build
your own resume surface: a run-end row's `node_id` names no node the executor can
restart at, and `Chain.resume` matching it against the topological order would
find nothing, leave `start_node` as `None`, and replay the chain from the top.

`latest_forkable` is the same skip for the **fork** paths, and the asymmetry
between the two is deliberate: it never raises `AlreadyResumed`, because a
finished run is the most ordinary thing anyone forks — a fork writes a new
`execution_id` and re-enters nothing. It returns `None` when a run holds nothing
but its marker (it died at node 0), so the caller can say "no checkpoint to
fork"; and it raises `ChainCheckpointError` when an explicitly passed
`checkpoint_id` names the marker, which is a caller mistake rather than an empty
history. Added in 1.67.0, when both fork paths were found still calling
`get_last` raw and refusing every finished run with a message that called
`run_end` a node.

## `restore_if_missing`

```python
from fastaiagent.checkpointers.platform_replica import restore_if_missing
```

```text
restore_if_missing(checkpointer, execution_id) -> Checkpoint | None
```

Called automatically at the top of every `resume` **and** `fork` path (fork
since 1.67.0). Fetches the run from the
plane **only** when connected and the local store has no record of it; returns
`None` otherwise. `FASTAIAGENT_RESTORE_FROM_PLANE=0` disables it. See
[Restore-anywhere](connected-checkpoints.md#restore-anywhere).

## `SQLiteCheckpointer`

```python
class SQLiteCheckpointer:
    def __init__(self, db_path: str | None = None) -> None: ...
```

Default backend. If `db_path` is omitted, uses
`get_config().resolved_checkpoint_db_path` (the configured local DB,
defaulting to `./.fastaiagent/local.db`). Schema lives in the unified
local.db; calling `setup()` is idempotent (gated on
`PRAGMA user_version`).

Adds two non-protocol helpers used internally by `@idempotent`:
`get_idempotent`, `put_idempotent`. The Postgres backend exposes the
same shape.

## `PostgresCheckpointer`

```python
class PostgresCheckpointer:
    def __init__(
        self,
        connection_string: str,
        *,
        schema: str = "fastaiagent",
        min_pool_size: int = 1,
        max_pool_size: int = 10,
    ) -> None: ...
```

Ships under the `[postgres]` extra. Uses psycopg3 + `psycopg_pool`.
Stores all JSON columns as `JSONB` and timestamps as `TIMESTAMPTZ`.
The pending-interrupt claim is a single
`DELETE … RETURNING *` statement.

`schema` must match `[A-Za-z_][A-Za-z0-9_]*` (the SDK validates this
to keep the migration template safe).

## `PendingInterrupt`

```python
class PendingInterrupt(BaseModel):
    execution_id: str
    chain_name: str
    node_id: str
    reason: str
    context: dict[str, Any]
    agent_path: str | None
    created_at: str
```

The shape returned by `Checkpointer.list_pending_interrupts()` and
`delete_pending_interrupt_atomic()`. Identical to the row the
`/approvals` UI page renders.

## `ChainResult` / `AgentResult`

Both gained the durability fields in v1.0:

```python
class ChainResult(BaseModel):
    # ... v0.x fields ...
    execution_id: str = ""
    status: str = "completed"             # "completed" or "paused"
    pending_interrupt: dict[str, Any] | None = None

class AgentResult(BaseModel):
    # ... v0.x fields ...
    execution_id: str = ""
    status: str = "completed"             # "completed", "paused" or (1.91.0) "cancelled"
    pending_interrupt: dict[str, Any] | None = None
```

`AgentResult` carries more than the durability three — see the
[full field table](../agents/index.md#agentresult).

`pending_interrupt` (when `status == "paused"`) carries the same
payload as the corresponding `pending_interrupts` row:
`{reason, context, node_id, agent_path}`. The `/approvals` UI reads
both and renders the same data.

## HTTP endpoints (Local UI)

Mounted by [`build_app(...)`](../ui/index.md). Pass an iterable of
`runners=` so the server can resume them — or start the UI with
`fastaiagent ui --agent app.py:my_chain`, which fills the same registry.
Without either, resume returns `503`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/executions/{execution_id}` | Full checkpoint history, plus (*since 1.89.0*) the outcome: `pending_interrupt`, `checkpoints[].interrupt_state` (`pending`/`resolved`), `runs` (each trace that ran it: `run`/`resume`/`fork`, with status, output and resume details), `resolution` (decision, resolver, reason, time, trace) and `final_output`. Returns `404` on unknown id. |
| `GET` | `/api/pending-interrupts` | List of pending rows (paginated by `?limit=`). |
| `POST` | `/api/executions/{execution_id}/resume` | Atomic resume. Body: `{"approved": bool, "metadata": {...}, "reason": "?"}`. `reason` is stored as `metadata.reason` (*since 1.89.0*; it was echoed and dropped); with auth on and no `metadata.resolver`, the signed-in user is the resolver. Returns the resumed run's `trace_id`. `409` on `AlreadyResumed`, `503` if no runner is registered for this `chain_name`. |

Before 1.89.0 the execution page could not tell a pause that was still
waiting from one already decided: every `interrupted` checkpoint looked
pending forever. It now marks each pause *waiting* or *resolved*, and an
Outcome card shows the decision, who made it and why, the final output, and a
link to each run's trace.
| `GET` | `/api/overview` | Home dashboard counts; includes `pending_approvals_count` and `failed_executions_count`. |

## CLI

| Command | Purpose |
|---|---|
| `fastaiagent resume <id> --runner module:attr [--value JSON]` | Resume via Python entrypoint. Exit code `2` on `AlreadyResumed`. |
| `fastaiagent list-pending [--db-path PATH]` | Rich table of pending interrupts. |
| `fastaiagent inspect <id> [--db-path PATH]` | Checkpoint history for one execution. Exit code `1` if the execution is unknown. |
| `fastaiagent setup-checkpointer --backend [sqlite\|postgres] --connection-string ...` | Provision / verify the backend's schema. Idempotent. |

## ContextVars (advanced)

For users implementing custom topologies or backends. The first three live in
`fastaiagent.chain.interrupt`; `_current_checkpointer` lives in
`fastaiagent.chain.idempotent` (with the decorator that reads it), and is
imported from there by every runner:

| ContextVar | Set by | Read by |
|---|---|---|
| `_execution_id: ContextVar[str \| None]` | `execute_chain`, `Agent._arun_core`, `Swarm._arun_swarm`, `Supervisor.arun` | `interrupt()`, `@idempotent`, `record_interrupt(...)` |
| `_resume_value: ContextVar[Resume \| None]` | `Chain.aresume`, `Agent.aresume`, `Swarm.aresume`, `Supervisor.aresume` (just before re-invoking the suspended node) | `interrupt()` (returns this when set) |
| `_agent_path: ContextVar[str \| None]` | Each runner extends with its segment | `record_interrupt(...)`, `_put_*_checkpoint` helpers |
| `_current_checkpointer: ContextVar[Checkpointer \| None]` *(defined in `fastaiagent.chain.idempotent`)* | `execute_chain`, `Agent._arun_core`, `Swarm._arun_swarm` | `@idempotent`'s `inner(...)` |

In normal usage you never read or set these directly — the runners do
it for you.
