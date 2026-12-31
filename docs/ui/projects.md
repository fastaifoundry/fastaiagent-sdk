# Project scoping

A project is the folder you run in. Each folder keeps its own
`.fastaiagent/local.db`, and `fastaiagent ui` shows everything in the
database of the folder you start it in. Start it from the same folder you
run your agents from: a run from `src/` is stored in `src/.fastaiagent/`,
and a UI started in the root folder does not show it.

The UI reads SQLite only; Postgres is supported for checkpoints
(`PostgresCheckpointer`), not as the UI's store.

## Show the project name in the header

The name is optional. Pass it when you want to tell two open UIs apart:

```bash
fastaiagent ui --project-name refund-bot
```

The header then reads `Local > refund-bot`. In the Classic view it reads
`Local UI // refund-bot`, as in this screenshot from a project named
`sprint1-demo`:

![Header breadcrumb showing the project name](screenshots/sprint1-6-project-breadcrumb.png)

It is a label only and does not change which data the UI shows. Without the
flag the header shows no project name. With a login, the name appears after
you sign in.

## Lifecycle

The project_id comes from `./.fastaiagent/config.toml`. It's created
**on first execution** (not on import) — running an Agent or a Chain
in a fresh directory creates:

```
./.fastaiagent/
├── config.toml      # project_id, created_at, sdk_version
├── .gitignore       # ignores local.db so the DB doesn't get committed
└── local.db         # SQLite, the trace + checkpoint store
```

`config.toml` looks like:

```toml
project_id = "my-project"
created_at = "2026-04-29"
sdk_version = "1.2.0"
```

The `project_id` defaults to the current directory's name. Edit
`config.toml` to choose a different one. Multiple project directories
can coexist:

```
/projects/refund-bot/.fastaiagent/config.toml   → project_id = "refund-bot"
/projects/weather-bot/.fastaiagent/config.toml  → project_id = "weather-bot"
```

Both can point at the same SQLite file (`FASTAIAGENT_LOCAL_DB`); see
[Multiple projects, one database](#multiple-projects-one-database).

`import fastaiagent` is **side-effect-free** — it never touches the
filesystem. Folder and config creation happen lazily, on the first
SDK call that actually writes a record.

## Opt out

To skip local storage entirely, turn tracing off before the first run:

```bash
export FASTAIAGENT_TRACE_ENABLED=false
```

No spans are written, no `.fastaiagent/` directory is created. (`agent.run(..., trace=False)`
is not the same: it skips only the agent's own root span, and the model and tool
spans are still recorded. See [Disabling Tracing](../tracing/index.md#disabling-tracing).)

## What gets stamped

Migration v4 (run automatically on `init_local_db`) adds
`project_id TEXT NOT NULL DEFAULT ''` to:

| Table | Stamped by |
|---|---|
| `spans` | `LocalStorageProcessor` (every OTel span export) |
| `checkpoints` | `SQLiteCheckpointer.put` |
| `pending_interrupts` | `SQLiteCheckpointer.record_interrupt` |
| `idempotency_cache` | `SQLiteCheckpointer.put_idempotent` |
| `trace_attachments` | `save_attachment()` |
| `prompts` / `prompt_versions` | `LocalStorageBackend.save_prompt` |
| `eval_runs` / `eval_cases` | `EvalResults.save_to_local_db` |
| `guardrail_events` | `record_guardrail_event` |

Existing rows pre-migration are backfilled with the current
`project_id` so legacy data carries through.

## What gets filtered

`fastaiagent ui` does not filter: it shows everything in the database it
opens. Filtering applies when you embed the server yourself and pass
`build_app(project_id="refund-bot")`. These endpoints then return only that
project's data, and the ones that change something change only that project's.
[`tests/test_project_scope_sweep.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/tests/test_project_scope_sweep.py)
checks each address of the server, and fails when a new one has no case:

- Traces — `GET /api/traces`, `GET /api/traces/{id}`,
  `GET /api/traces/{id}/spans`, `GET /api/traces/{id}/scores`,
  `GET /api/traces/{id}/spans/{span_id}/attachments` (+ binary stream),
  `GET /api/traces/threads`, `GET /api/threads/{thread_id}`,
  `GET /api/traces/compare`, `GET /api/traces/{id}/export` (since 1.115.0),
  delete, notes and favorites
- Replay — open, fork, rerun and compare (since 1.115.0)
- Agents — `GET /api/agents`, `GET /api/agents/{name}`,
  `GET /api/agents/{name}/tools`, `GET /api/agents/{name}/dependencies`
- Workflows — `GET /api/workflows`, `GET /api/workflows/{type}/{name}`
- Analytics — `GET /api/analytics`, `GET /api/analytics/costs`
- Overview — `GET /api/overview`
- Prompts — `GET /api/prompts`, `GET /api/prompts/{slug}`,
  `GET /api/prompts/{slug}/versions`,
  `GET /api/prompts/{slug}/lineage`, and since 1.115.0 a single version, the
  diff, editing and aliases
- Evals — `GET /api/evals`, `GET /api/evals/{run_id}`,
  `GET /api/evals/trend`, `GET /api/evals/compare`, labels and reruns
- Simulations, optimizer runs, learned memories and saved filters
- Guardrails — `GET /api/guardrail-events`, `GET /api/guardrail-events/{id}`
- Executions — `GET /api/pending-interrupts`,
  `GET /api/executions/{id}`,
  `GET /api/executions/{id}/idempotency-cache`,
  `POST /api/executions/{id}/resume`
- KB lineage — `GET /api/kb/{name}/lineage`

Per-id endpoints (single trace, single eval run, single prompt,
single execution) return **404** for cross-project lookups so a
probing caller can't even confirm the resource exists in another
project. List endpoints return 200 with no rows belonging to other
projects.

What you start in such a UI belongs to its project too: a replay rerun, a
Playground call, an evaluation, or a run you resume (since 1.115.0). It does not
matter which folder your server runs in, and your server's own agent runs keep
their own project. Before 1.115.0 these runs were filed under the project of the
folder the server ran in, so the UI did not show them; those records are not moved.

When `project_id` is the empty string the filter is skipped. That is the
default, and what `fastaiagent ui` uses.

Limits when you do pass a `project_id`:

- Records stored with no project name are hidden. Learned memories are stored
  that way.
- Prompt fragments (`{{@name}}`) have no project: any project can use them and,
  by name, read them.
- Datasets and knowledge bases are files, not rows in the database, and have no
  project. Knowledge bases are read from the folder the UI runs in. So are
  datasets, unless the database is in a folder named `.fastaiagent`: then they
  are beside it, and every UI on that database shows them.
- A prompt name exists once per database. When two projects register the same
  name, the first owns it and only its UI shows it.
- When your server is connected to the control plane, what its UI started goes out
  through your server's connection, as before. Records of the project that another
  program left waiting are not sent by your server.

It keeps projects apart in the UI. It is not a security boundary: anyone who can
read the database file can read every project in it.

## Multiple projects, one database

Agents in different folders write to one file when
`FASTAIAGENT_LOCAL_DB=/shared/local.db` is set. A UI opened on that file
shows **every** project in it, whichever folder you start it from:

```bash
fastaiagent ui --db /shared/local.db
```

To keep projects apart, leave each folder with its own database (the
default). To share a file and still show one project, embed the server with
`build_app(db_path="/shared/local.db", project_id="refund-bot")`.

The UI does not read Postgres. A production run can keep its
checkpoints in `PostgresCheckpointer(conn, schema="fastaiagent_refund_bot")`
for separate schemas and permissions; those runs do not appear in the
Local UI.

## Tests

[`tests/test_project_scope_sweep.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/tests/test_project_scope_sweep.py)
seeds two projects in one DB and calls every address with the other
project's ids. `tests/e2e/test_project_scope_live.py` does the same with two
real projects on real models.
[`tests/e2e/test_project_scoping.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/tests/e2e/test_project_scoping.py)
also covers:

- the lifecycle (config.toml + .gitignore creation on first call)
- `import fastaiagent` not touching the filesystem
- `set_project_id()` override for tests
- the v4 migration adding columns to all 10 project-scoped tables
- backwards-compat unscoped mode

## API surface

For programmatic use:

```python
from fastaiagent._internal.project import (
    get_project_id,
    set_project_id,
    load_or_create,
)

# Read the active project
print(get_project_id())   # "my-project"

# Override at runtime (tests use this for isolation)
set_project_id("test-fixture")

# Force the .fastaiagent/ lifecycle
config = load_or_create()
print(config.project_id, config.created_at, config.sdk_version)
```

## Verify it end-to-end

[`scripts/verify_project_scoping.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/scripts/verify_project_scoping.py)
spins up two project directories sharing one SQLite DB, runs a real
``Agent.run()`` in each, then boots two scoped FastAPI servers and
asserts no cross-project string ever appears in the other project's
response. Run it after a fresh checkout:

```bash
python scripts/verify_project_scoping.py
# ✅ ALL VERIFICATIONS PASSED — project scoping holds end-to-end.
```

The script is the canonical "does this actually work?" demo and runs
against the real SDK + real FastAPI + real SQLite (no mocks).
