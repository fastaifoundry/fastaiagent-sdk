# Tracing

The SDK provides OTel-native (OpenTelemetry) tracing that records every LLM call, tool execution, and chain step. Traces are stored locally in SQLite by default and can be exported to any OTel-compatible backend (Jaeger, Datadog, Grafana, etc.).

!!! tip "Start from the mental model"
    [Where a trace has to hold](trace-boundaries.md) explains tracing one
    boundary at a time — how the tree is discovered, when a span is on disk,
    what leaves the machine, how the plane queue works, how foreign spans land
    — with a real run behind every claim.

## Quick Start

Tracing is automatic — every agent and chain execution creates spans:

```python
from fastaiagent import Agent, LLMClient

agent = Agent(
    name="support-bot",
    system_prompt="Be helpful.",
    llm=LLMClient(provider="openai", model="gpt-4.1"),
)

# This execution is automatically traced
result = agent.run("Hello")

# Every result includes a trace_id
print(result.trace_id)  # e.g. "b6acf1ef2c2779bbc2fcf80802ae0534"

# Use it to replay and debug later
from fastaiagent.trace import Replay
replay = Replay.load(result.trace_id)
```

## Manual Tracing with Context Manager

Wrap any code block in a trace span:

```python
from fastaiagent.trace import trace_context

with trace_context("my-operation") as span:
    span.set_attribute("custom.key", "value")
    # ... your code here ...
    result = do_work()
```

You can also give the attributes when you open the span. A list or a dict is saved as JSON text:

```python
with trace_context("checkout", tags=["vip", "eu"], cart={"items": 3}) as span:
    ...  # tags is saved as ["vip", "eu"], cart as {"items": 3}
```

Before 1.115.0 a list was saved as Python text (`['vip', 'eu']`) and a dict was not saved. Traces from
before keep the old text. When you are connected, these attributes go to the platform too, also with
`FASTAIAGENT_TRACE_PAYLOADS=0`: that setting holds back the SDK's own content attributes, not names you
choose. Do not put private data in them.

`span.set_attribute()` is OpenTelemetry's own: it keeps a list as a list and does not take a dict.

### Nested Spans

Spans nest automatically — inner spans become children of the outer span:

```python
with trace_context("parent-operation") as parent:
    parent.set_attribute("step", "start")

    with trace_context("step-1") as child1:
        # This span is a child of parent-operation
        do_step_1()

    with trace_context("step-2") as child2:
        do_step_2()
```

This creates a trace tree:
```
parent-operation
├── step-1
└── step-2
```

## Local Storage

All traces are stored automatically in a local SQLite database at `.fastaiagent/local.db`. No configuration needed.

!!! warning "Sensitive data in `local.db`"
    Traces capture **prompts, tool inputs/outputs, and LLM responses
    verbatim**, plus image / PDF attachment bytes when
    `trace_full_images=True`. Anything a user types — names, emails,
    tickets, screenshots — lands in `local.db` as written. Treat the
    file as you would any database backing your app:

    * The SDK creates `.fastaiagent/local.db` with mode `0o600` and
      the parent directory with `0o700` (POSIX) so other users on the
      same machine can't read it. Don't widen those permissions
      without a reason.
    * Before sharing a project directory or cutting a backup, scrub
      historical traces with the CLI:

      ```bash
      # Delete everything older than 30 days, including attachments.
      fastaiagent traces purge --older-than-days 30 --attachments

      # Wipe the whole trace store (interactive prompt).
      fastaiagent traces purge --attachments
      ```

      Without `--attachments`, images and files stay; see
      [`traces purge`](../cli/index.md#traces-purge). Before 1.115.0 the
      deleted text could still be read in the file: run the command once more
      after upgrading, before you share it.

    * `FASTAIAGENT_TRACE_PAYLOADS=0` does not change this file. It stops
      prompts and outputs from being *sent* anywhere (see [Payload
      Gating](#payload-gating-fastaiagent_trace_payloads)); `local.db`
      still has them. To record nothing, set
      `FASTAIAGENT_TRACE_ENABLED=0`.

### Querying Traces

```python
from fastaiagent.trace import TraceStore

store = TraceStore()

# List recent traces, newest first
traces = store.list_traces(last_hours=24)
for t in traces:
    print(f"{t.trace_id[:12]}  {t.name}  spans={t.span_count}  {t.start_time}")

# Narrow it down
store.list_traces(last_hours=None, limit=500)          # all time, up to 500
store.list_traces(name_filter="chain.sales-sdr")       # trace name starts with…
store.list_traces(agent_name="support-bot")            # traces this agent ran in

# Get a specific trace with all spans
trace = store.get_trace("abc123def456...")
print(f"Name: {trace.name}")
print(f"Status: {trace.status}")
print(f"Spans: {len(trace.spans)}")

for span in trace.spans:
    print(f"  {span.name}  {span.start_time} → {span.end_time}")
    print(f"    Attributes: {span.attributes}")

# Find text in the step names or attributes (the 100 most recent traces with it)
results = store.search("support-bot")

# Export as JSON
json_str = store.export("abc123def456...", format="json")
```

`list_traces()` returns traces that **started within `last_hours`** (default
24; `None` for all time), newest first, at most `limit` (default 100).
`agent_name` matches an agent anywhere in the trace — the root, or a child span
inside a swarm, chain or supervisor. Until 1.81.0 every argument was ignored and
the call returned the newest 100 traces of all time.

`search()` finds your text as one piece, also inside a longer word, in any
language; it ignores case for the letters A to Z only. Since 1.115.0 it finds
letters outside English, and `_` and `%` match only themselves: `TX_7781` used to
find `TX-7781` too. The Local UI's search box
[works by whole words](../ui/trace-filters.md#full-text-search).

`search()` has no filters, such as `last_hours`: it ignores one, and since 1.115.0
warns about it, as `list_traces()` does for a filter it does not know.

### Tailing spans as they land

`list_traces()` and `get_trace()` are both trace-shaped: to watch spans arrive
you would have to poll each trace and diff it. `list_spans()` reads across
traces directly, oldest first, from a cursor.

```python
import time

from fastaiagent.trace import TraceStore

store = TraceStore()
cursor = 0

while True:
    page = store.list_spans(since=cursor, limit=100)
    for record in page:
        print(f"{record.span.name}  {record.span.status}")
        cursor = record.cursor          # advance past what you handled
    if not page:
        time.sleep(0.5)                 # nothing new yet — keep the cursor
```

`since` is a **cursor, not a timestamp**. Pass `0` first, then the `cursor` of
the last record you handled. Each call returns only rows written after it, so a
span is read exactly once even while new ones keep arriving.

That distinction matters. A long span *starts* before a short one that finishes
first, so it is written second while carrying the earlier start time. A
timestamp cursor would step straight over it; a write-order cursor cannot.

An empty page means "nothing new yet", not "end of stream" — keep the cursor and
call again.

Two optional filters narrow the stream:

```python
store.list_spans(trace_id="abc123def456...")   # one trace
store.list_spans(execution_id="run-42")        # one durable run, across traces
```

`execution_id` matches the `chain.execution_id` attribute, so a durable run is
followed across every trace it spans.

### SpanRecord

Returned by `list_spans()`:

| Field | Type | Description |
|-------|------|-------------|
| `cursor` | `int` | Opaque write-order position. Pass it back as `since`. |
| `span` | `SpanData` | The span itself |

The cursor is deliberately not a field on `SpanData`. That model is serialized
whole when spans are exported to the Platform, so a field added to it would put
a new key on the wire for something only local readers use.

### TraceSummary

Returned by `list_traces()` and `search()`:

| Field | Type | Description |
|-------|------|-------------|
| `trace_id` | `str` | Unique trace identifier |
| `name` | `str` | Root span name. When the root is not stored, the name of the first span whose parent is not stored (1.115.0). |
| `start_time` | `str` | ISO timestamp |
| `status` | `str` | The root span's status: OK, ERROR, UNSET. When the root is not stored, ERROR if any span whose parent is not stored failed (1.115.0). The root is missing after a kill, while a run is going, and inside your app's own OpenTelemetry span: see [When the first step is not saved](../ui/index.md#when-the-first-step-is-not-saved). |
| `span_count` | `int` | Number of spans |
| `duration_ms` | `int` | From the start of the first step to the end of the last one, in milliseconds, as the Local UI shows it. It was always 0 before 1.115.0. For a run that was killed or is still going, it covers the steps saved so far. |

!!! note "`status` became the root span's in 1.89.0"
    It was `MIN(status)` over every span. A run that completed after a `warn`
    guardrail (an ERROR guardrail span under an UNSET root) reported ERROR, and
    so did `fastaiagent traces list`. `search()` now also reports each matching
    trace as a whole, not only the spans that matched the query.

!!! note "`name` became the root span in 1.68.0"
    It was the smallest span name in the trace, full stop — so a swarm whose
    spans were `swarm.pair` and `agent.alpha` came back as `agent.alpha`, because
    `agent.*` sorts ahead of `swarm.*`. That hit most multi-agent traces, and the
    same expression backs the Local UI's traces list and Home page, so a run you
    knew by a child agent's name now lists under its runner's.

### TraceData

Returned by `get_trace()`:

| Field | Type | Description |
|-------|------|-------------|
| `trace_id` | `str` | Unique trace identifier |
| `name` | `str` | Root span name |
| `start_time` | `str` | ISO timestamp |
| `end_time` | `str` | ISO timestamp: when the last step finished. Before 1.115.0 it was the end of the step that started last. |
| `status` | `str` | OK, ERROR, UNSET |
| `metadata` | `dict` | Always empty for a trace from `local.db`. What you record is on the spans: read `span.attributes`. |
| `spans` | `list[SpanData]` | All spans in the trace |

### SpanData

| Field | Type | Description |
|-------|------|-------------|
| `span_id` | `str` | Unique span identifier |
| `trace_id` | `str` | Parent trace |
| `parent_span_id` | `str \| None` | Parent span (None for root) |
| `name` | `str` | Span name (e.g., "llm.chat_completion") |
| `start_time` | `str` | ISO timestamp |
| `end_time` | `str` | ISO timestamp |
| `status` | `str` | OK, ERROR, UNSET |
| `attributes` | `dict` | Key-value metadata |
| `events` | `list[dict]` | Span events |

## Where a trace came from (provenance)

A replay rerun or a Playground call produces a trace that looks like any run
of your agent. Since 1.89.0 such traces say where they came from, and the
SDK's production views leave them out.

Every span started inside an experiment carries `fastaiagent.source`:

| `fastaiagent.source` | Set by | Exported by default |
|---|---|---|
| `replay` | `ForkedReplay.rerun()` / `arerun()`, the CLI `replay fork`, the UI's rerun | no |
| `playground` | the local UI's Prompt Playground | no |
| `learn` | `fastaiagent learn` (the extraction model's calls) | yes |
| `eval` | `evaluate()` / `aevaluate()`, the pytest plugin, `eval run`, the UI's run-eval: each case's agent trace, its `eval.score` scoring trace, and `harden()`'s `eval.harden` analysis | yes |
| `optimize` | an AutoLLM candidate's eval run (same traces as `eval`), and the proposer's call that rewrites the prompt (since 1.95.0; before, it was unstamped and `learn` learned from it) | yes |
| `simulation` | `simulate()`: every span of a simulated conversation | yes |

An eval case's two traces carry `fastaiagent.eval.run_id`, `run_name`, `kind`
and `case_ordinal` on their root, and the scoring trace adds
`fastaiagent.eval.subject_trace_id` (the agent trace it judged). The scoring
trace's root is `eval.score`, with one `eval.scorer` child per scorer carrying
`fastaiagent.eval.scorer`, `outcome`, `score` and `passed`; never the reason.
A judge's `llm.*` call is its child. Before 1.89.0 each judge call was a loose
root trace of its own, and a case's agent trace counted as production traffic.
They are still exported: a connected plane checks eval verdicts against them.

A trace with no `fastaiagent.source`, or with a value of your own (say
`"batch-job"`), counts as production. `fastaiagent.trace.provenance.NON_PRODUCTION_SOURCES`
is the full set the SDK treats as experiments.

**Not exported.** A `replay` or `playground` span is written to `local.db`
already marked as sent, and also stamped `fastaiagent.export.local_only`. So
no exporter ships it: not the platform drain (including an older SDK that
shares the store), and not an `add_exporter` sink. To export experiments
anyway, use `fa.connect(export_experiments=True)` or
`FASTAIAGENT_EXPORT_EXPERIMENTS=1`, or `ForkedReplay.with_export()` for one
rerun. The spans keep their `fastaiagent.source`, so the receiver can still
tell them apart.

**Left out of production views.** These exclude any trace with an experiment
span, and say how many they excluded:

| Reader | Opt back in |
|---|---|
| UI Analytics, Overview, Agents | the "Include experiments" toggle (`include_experiments=true`) |
| UI Traces | shows everything; "Hide experiments" filters (`exclude_experiments=true`) |
| `TraceStore.list_traces(exclude_sources=True)` | default `False`; pass a collection to exclude only those sources |
| `fastaiagent eval curate` | `--include-experiments` |
| `fastaiagent learn` | `--include-experiments` |

Analytics reports the excluded traces' count and cost by source, so real spend
is never hidden. Trace ids you pass explicitly
(`curate_from_traces(trace_ids=[...])`) are never filtered.

Your own code can mark a block of work the same way:

```python
from fastaiagent.trace import provenance_scope

with provenance_scope("batch-backfill"):     # not in NON_PRODUCTION_SOURCES:
    agent.run("…")                           # counts as production, but labelled
```

And exclude experiments from your own SQL over `local.db`:

```python
from fastaiagent.trace import non_production_filter

clause, params = non_production_filter(column="trace_id")
rows = db.execute(f"SELECT trace_id FROM spans WHERE 1=1 {clause}", params)
```

The attributes carry no payload, so the export policy leaves them alone.

## GenAI Semantic Conventions

The SDK follows the OpenTelemetry GenAI semantic conventions for LLM-related attributes:

| Attribute | Description | Example |
|-----------|-------------|---------|
| `gen_ai.system` | LLM provider | `"openai"`, `"anthropic"` |
| `gen_ai.request.model` | Model name | `"gpt-4.1"` |
| `gen_ai.request.temperature` | Temperature | `0.7` |
| `gen_ai.request.max_tokens` | Max tokens | `1000` |
| `gen_ai.usage.input_tokens` | Prompt tokens | `150` |
| `gen_ai.usage.output_tokens` | Completion tokens | `45` |
| `gen_ai.response.finish_reasons` | Stop reasons | `["stop"]` |

### FastAIAgent Custom Attributes

| Attribute | Description |
|-----------|-------------|
| `agent.name` | Agent name |
| `agent.id` | The agent's plane id, on its own span once it is registered (1.99.0). A Supervisor worker's or Swarm member's span carries its own, so a team run names each registered agent, not only the root |
| `supervisor.workers` / `swarm.agents` | On a team's root span: the member agents' names, in order (1.99.0) |
| `fastaiagent.chain.name` | Chain name |
| `fastaiagent.chain.node_id` | Current node in chain |
| `fastaiagent.chain.iteration` | Cycle iteration count |
| `fastaiagent.tool.name` | Tool being executed |
| `fastaiagent.checkpoint.id` | Checkpoint ID |
| `fastaiagent.guardrail.name` | Guardrail name — what the platform keys the guardrail row on |
| `fastaiagent.guardrail.passed` | Whether the guardrail passed |
| `fastaiagent.guardrail.position` | `input` / `tool_call` / `tool_result` / `output` |
| `fastaiagent.guardrail.errored` | The check couldn't run; `passed` reflects `on_error`, not a verdict |
| `fastaiagent.guardrail.checks` | JSON `[{"name": ..., "result": "pass"｜"block"｜"error"}]` |
| `fastaiagent.cost.total_usd` | Estimated USD cost of that one LLM call, priced from the model id and the provider's token counts. Set by `LLMClient` on every `llm.*` span since 1.67.0, and before that by the framework integrations removed in 1.96.0. Sum it across a trace for the run's cost. **Absent** — not `0.0` — when the model has no rate, so a reader can fall back to its own estimate instead of trusting a fabricated zero. |
| `fastaiagent.template.kind` | Flagship-template marker on root span (e.g. `"deep-research"`) — set via `set_template_kind()`. Lets the UI badge / filter trace lists by template. |

### OpenInference standard attributes

Spans are also classified with the OpenInference `openinference.span.kind`, so
any consumer of that ecosystem understands them without knowing FastAIAgent:

| Attribute | Set on | Notes |
|-----------|--------|-------|
| `openinference.span.kind = "GUARDRAIL"` | every guardrail span | The `fastaiagent.guardrail.*` fields above are the *outcome* convention riding under this kind — OpenInference standardizes the kind, not the fields. Guardrail spans also still carry a legacy `span_type="guardrail"`; that dual-write is transitional. |
| `openinference.span.kind = "EVALUATOR"` + `evaluation.{name,score,label,explanation,annotator_kind}` | an inline eval-score span | `evaluation.score` is a **0..1** scale. Nothing in `agent.run` emits this — you emit it when you score a turn yourself, via `set_evaluation_attributes()` / `emit_evaluation()`. |

Both are plain attributes on the open OTel envelope, so they need no wire
change. See [Guardrails & evals without the runtime](../integrations/primitives-without-the-runtime.md)
for emitting them from a runtime that isn't `fa.Agent`.

### Marking template traces

Flagship example templates (e.g. `examples/deep-research-agent`) stamp a kebab-case marker on their root span so the UI can identify them without parsing span names:

```python
from fastaiagent.trace import trace_context
from fastaiagent.trace.span import set_template_kind

with trace_context("deep_research.session") as span:
    set_template_kind(span, "deep-research")
    # ...
```

Filter via SQL. An attribute name has dots in it, so it needs double quotes in the path:

```sql
SELECT trace_id, json_extract(attributes, '$."fastaiagent.research.topic"')
FROM spans
WHERE json_extract(attributes, '$."fastaiagent.template.kind"') = 'deep-research';
```

Convention: the kind matches the template's directory under `examples/`. Any new template (`customer-support`, `meeting-notes`, …) can adopt the same marker for free.

### Agent Reconstruction Attributes (used by Replay)

Every `agent.run()` root span carries enough metadata for [Agent Replay](../replay/index.md) to reconstruct the agent from a stored trace and rerun it, and since 1.115.0 so does every `agent.stream()` / `astream()` root (before, a streamed root held only the input, and its replay rebuilt a default agent). These are always captured (structural, not payload):

| Attribute | Description |
|-----------|-------------|
| `agent.name` | Agent name |
| `agent.input` | Input passed to `agent.run()` (a text summary when it is multimodal) |
| `agent.input.parts` | A multimodal input's layout: every part in order, text verbatim, and each image, PDF or file by type, size, sha256 and origin (path, URL, provider `file_id`, attachment id), not its bytes. Absent for a plain string. Payload: stripped from exports with payloads off. New in 1.115.0 |
| `agent.output` | Final output |
| `agent.tokens_used` | Tokens across every LLM call of the run (each tool-loop turn and every re-ask), not just the last response. Whole-run since 1.68.0. |
| `agent.latency_ms` | Wall-clock duration |
| `swarm.tokens_used` | Tokens across a streamed swarm run, summed over every hop. Set by `Swarm.stream()` only — the non-streaming path reports the same number on the result. New in 1.68.0. |
| `supervisor.tokens_used` | The supervisor's **own** turns, not its workers' — each worker reports its spend on its own result. Set by `Supervisor.stream()` only. New in 1.68.0. |
| `agent.config` | JSON-encoded `AgentConfig` (max_iterations, temperature, max_tokens, etc.) |
| `agent.tools` | JSON-encoded list of tool schemas (name, description, parameters) |
| `agent.guardrails` | JSON-encoded list of guardrails (name, position, blocking, type) |
| `agent.llm.provider` | LLM provider (`openai`, `anthropic`, ...) |
| `agent.llm.model` | Model id |
| `agent.llm.config` | JSON-encoded `LLMClient.to_dict()` (api_key stripped) |
| `fastaiagent.middleware` | The run's middleware, in order — a list of names (each middleware's `name`, or its class name). Also on `chain.*`, `swarm.*` and `supervisor.*` root spans, naming the container's own `middleware=`. Structural, never payload-gated; absent when there is no middleware. New in 1.91.0 |

Tool invocations emit their own `tool.{name}` span with:

| Attribute | Description |
|-----------|-------------|
| `tool.name` | Tool name |
| `tool.origin` | `function` / `rest` / `mcp` / `kb` / `custom` / `unknown` |
| `tool.status` | `ok` / `error` / `unknown` |
| `tool.args` | JSON-encoded arguments (payload-gated — see below) |
| `tool.result` | JSON-encoded return value (payload-gated) |
| `tool.error` | Error string when status is `error` (payload-gated since 1.90.0 — it quotes arguments and upstream responses) |
| `fastaiagent.runner.type` | Always `tool` — classifies the span as a tool call |
| `fastaiagent.tool.replay_class` | `read_only` / `idempotent` / `side_effecting` — the tool's [replay-safety class](../tools/index.md#replay-safety-replay_class) (default `side_effecting`) |

The last two are **always** captured (structural, not payload-gated) so the
Replay engine can classify the span and pick inject-vs-execute even with
payloads disabled. An unmarked tool resolves to `side_effecting`.

LLM calls emit `llm.{provider}.{model}` spans with standard GenAI attributes plus payload-gated `gen_ai.request.messages`, `gen_ai.request.tools`, `gen_ai.response.content`, `gen_ai.response.tool_calls`, and `gen_ai.response.finish_reason`.

### Payload Gating (`FASTAIAGENT_TRACE_PAYLOADS`)

Payload-bearing attributes — LLM messages, LLM response content, tool arguments, tool results, tool error text, and resolved system prompts — can contain sensitive data. They are always captured into `local.db`, so the Local UI and Replay work, and you decide whether they may **leave the machine**:

```bash
export FASTAIAGENT_TRACE_PAYLOADS=0
```

With payloads off:
- Every span still lands in `local.db` in full.
- Before a span reaches the platform, or any exporter registered with `add_exporter()`, the payload keys are stripped from its attributes, its exception events and its status description. Structural metadata (`agent.config`, `agent.tools`, `agent.guardrails`, `agent.llm.config`, `gen_ai.system`, `gen_ai.request.model`, token counts, finish reasons, `tool.name`/`tool.status`) is always exported.
- A value other than `1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off` fails closed: payloads stay local.
- Since 1.90.0 this includes `tool.error` (the agent loop and the runner) and the `message` of the CrewAI integration's `tool.error` / `llm.error` events. Both carried a tool's failure text, which quotes its arguments, out of the machine with payloads off. The event name and `tool.status` still flow.

Defaults to `1` (on). Set it to `0` wherever traces leave a machine that handles PII. To capture nothing at all, use `FASTAIAGENT_TRACE_ENABLED=0`. The behaviour is proved on [Where a trace has to hold](trace-boundaries.md#3-between-capture-and-egress-full-fidelity-in-filtered-out).

### Setting Attributes Programmatically

```python
from fastaiagent.trace.span import set_genai_attributes, set_fastai_attributes

with trace_context("my-llm-call") as span:
    set_genai_attributes(
        span,
        system="openai",
        model="gpt-4.1",
        input_tokens=150,
        output_tokens=45,
    )
    set_fastai_attributes(
        span,
        **{"agent.name": "support-bot", "cost.total_usd": 0.003},
    )
```

## Exporting to External Backends

### OTLP (Jaeger, Grafana, Datadog)

```python
from fastaiagent.trace import add_exporter
from fastaiagent.trace.export import create_otlp_exporter

# HTTP exporter (most common)
exporter = create_otlp_exporter(
    endpoint="http://localhost:4318/v1/traces",
    headers={"Authorization": "Bearer my-token"},
)
add_exporter(exporter)

# gRPC exporter
exporter = create_otlp_exporter(
    endpoint="http://localhost:4317",
    protocol="grpc",
)
add_exporter(exporter)
```

Requires: `pip install fastaiagent[otel-export]`

### Any OTel SpanExporter

```python
from fastaiagent.trace import add_exporter

# Use any OTel-compatible exporter
from opentelemetry.sdk.trace.export import ConsoleSpanExporter
add_exporter(ConsoleSpanExporter())
```

Traces are always stored locally AND sent to exporters — adding an exporter doesn't replace local storage.

## Custom Storage Path

Traces are always stored as SQLite. The database path can point to any filesystem location — local disk or a cloud-mounted volume.

### Local

```bash
export FASTAIAGENT_LOCAL_DB=/data/my-project/local.db
```

```python
from fastaiagent.trace import TraceStore
store = TraceStore(db_path="/data/my-project/local.db")
```

### Cloud-Mounted Filesystems

Mount a cloud volume and point the trace path to it. SQLite works on any POSIX-compatible filesystem mount:

| Cloud Provider | Mount Tool | Example Path |
|----------------|-----------|--------------|
| **Azure Files** | Azure File Share (SMB/NFS) | `/mnt/azure-share/local.db` |
| **AWS S3** | [Mountpoint for S3](https://github.com/awslabs/mountpoint-s3) or s3fs-fuse | `/mnt/s3-bucket/local.db` |
| **AWS EFS** | NFS mount | `/mnt/efs/local.db` |
| **GCS** | [Cloud Storage FUSE](https://cloud.google.com/storage/docs/gcs-fuse) | `/mnt/gcs-bucket/local.db` |

```bash
# Azure Files example
export FASTAIAGENT_LOCAL_DB=/mnt/azure-share/local.db

# S3 via Mountpoint
export FASTAIAGENT_LOCAL_DB=/mnt/s3-bucket/local.db
```

```python
# Or set programmatically
store = TraceStore(db_path="/mnt/azure-share/local.db")
```

> **Note:** SQLite requires a filesystem that supports file locking. Most cloud-mounted POSIX filesystems (Azure Files, EFS, GCS FUSE) support this. Object-storage mounts (S3 Mountpoint, s3fs-fuse) work for single-writer scenarios — avoid concurrent writes from multiple processes to the same SQLite file on these mounts.

See [Example 10](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/10_trace_query.py) for a runnable demo of trace querying with custom storage paths.

## CLI Commands

```bash
# List recent traces
fastaiagent traces list
fastaiagent traces list --last-hours 1

# Export a trace as JSON
fastaiagent traces export <trace_id>
fastaiagent traces export abc123def456 --format json
```

`traces export` prints the steps as they were recorded. `fastaiagent export-trace` writes a
file that is easier to read, with each step's input, output, tokens and cost
([what differs](../ui/export-trace.md#export-trace-or-traces-export)).

## Disabling Tracing

```bash
export FASTAIAGENT_TRACE_ENABLED=false   # 0 / no / off all work too
```

This is the **master switch**: the SDK hands out OpenTelemetry's no-op tracer,
so no span is built, nothing is written to `local.db`, no attachment bytes are
stored, and there is nothing to export. The Local UI and Replay go with it —
there is no trace to read. `result.trace_id` is `None` rather than raising. Before
1.115.0 `agent.stream()`, a simulation and a runner tool job gave 32 zeros instead,
which looked like an id but belonged to no trace.

!!! warning "This started working in 1.67.0"
    The variable was parsed and documented from the beginning but read by
    nothing. If you have it set, your next upgrade stops capturing traces — which
    is what you asked for, but it may not be what you have been getting.

To keep local traces while stopping content from leaving the machine, use
`FASTAIAGENT_TRACE_PAYLOADS=0` instead — see
[Security Posture](../security.md).

`trace=False` on agent/chain execution is narrower: it skips that call's own
root span (`agent.<name>` / `chain.<name>`), for a run inside a workflow that
already owns the root. The model and tool spans the call makes are still
recorded, under the caller's span or as their own roots. It is not a way to
keep a call out of `local.db`; the master switch above is.

```python
result = agent.run("Hello", trace=False)  # no agent.<name> span; llm.* spans still written
```

In code, the same switch is `fastaiagent.config.trace_enabled` — set it before
the first traced run (see [SDK configuration](../configuration/sdk-config.md)).

## Resetting the Tracer

For testing or reconfiguration:

```python
from fastaiagent.trace import reset

reset()  # Shuts down existing provider, clears singleton
# Next trace operation creates a fresh provider
```

## Architecture

```
Your Code
    │
    ▼
OTel TracerProvider (singleton)
    │
    ├── LocalStorageProcessor → SQLite (.fastaiagent/local.db)
    │
    ├── BatchSpanProcessor → OTLP Exporter (Jaeger, Datadog, etc.)
    │
    └── BatchSpanProcessor → Any additional exporters
```

- **LocalStorageProcessor** writes every span to SQLite as it completes
- **BatchSpanProcessor** batches spans for efficient export to remote backends
- Multiple exporters can run simultaneously
- The TracerProvider is a singleton — initialized on first use, reused globally

---

## Platform Export

When connected to the FastAIAgent Platform, traces are automatically sent to the platform dashboard alongside local SQLite storage. No code changes needed.

```python
import fastaiagent as fa

fa.connect(api_key="fa_k_...", target="https://<label>-dev.api.fastaiagent.net", project="my-project")

# Every agent.run() now sends traces to both local SQLite and platform
result = agent.run("Help me")
# View in platform dashboard: execution traces, token costs, latency
```

Export is **local-first and durable**: every span is written to local SQLite,
then drained to the platform on a background thread. Transient failures
(connection errors, timeouts, HTTP 5xx) are retried with bounded backoff, and any
spans not yet acknowledged are buffered and re-sent on the next export — so a
platform outage never loses traces and never blocks `agent.run()`. Re-sends are
idempotent (`/traces/ingest` dedups by `span_id`). The re-send queue is bounded
(~10k spans / ~7 days); spans beyond the bound are dropped from the queue but
kept in local SQLite. See
[Offline / Disconnected Behavior](../platform/index.md#offline-disconnected-behavior).

**Manual backfill** — publish existing local traces to the platform:

```python
trace_store = TraceStore()
traces = trace_store.list_traces(last_hours=None, limit=100, exclude_sources=True)  # all time
for t_summary in traces:
    trace_data = trace_store.get_trace(t_summary.trace_id)
    trace_data.publish()  # sends to platform
```

`exclude_sources=True` leaves out replays, Playground calls and eval runs. Without it the loop
publishes those too: `publish()` sends whatever trace you call it on.

`publish()` sends what the automatic export would: with `FASTAIAGENT_TRACE_PAYLOADS=0` prompts and
outputs are held back, and an installed redaction policy is applied.

!!! warning "Before 1.115.0 `publish()` ignored both settings"
    It sent the full stored trace, prompts and outputs included. If you published traces with
    payloads off or a redaction policy installed, check what is on your control plane: upgrading
    does not remove it.

If the platform is unreachable, traces are safe in local SQLite. No operation fails because the platform is down.

---

## Tagging a run with metadata

Attach your own key/values to a run (MLflow-style tags) and they land on the
run's root span as `fastaiagent.meta.*` attributes — queryable in the trace store
and, when connected, on the plane. You own the keys, the values, and any PII
implications.

```python
agent.run(
    "Refund my order",
    metadata={"customer": "acme", "env": "prod", "ticket": 4271},
)
```

`arun()`, `stream()` and `astream()` take it too. On a `Supervisor` the labels are on
its lead agent's step (`agent.<name>`), or on the chosen worker's with
`routing="decisions"`. On a `Swarm`, which takes them in `arun()` and `astream()`, they
are on the step of each agent that ran.

`FASTAIAGENT_TRACE_PAYLOADS=0` does not hold the labels back, so don't put a prompt, a
secret or personal data in one. A redaction policy masks a label only if you add its key,
such as `fastaiagent.meta.customer`, to the policy's `apply_to_keys`.

!!! warning "Before 1.115.0 a streamed run lost its labels"
    `stream()` and `astream()` accepted `metadata` with no error and did not save it.
    Runs recorded before the upgrade stay without their labels. If you are connected to
    a control plane, the labels of streamed runs are now sent there, as those of `run()`
    always were.

## Guardrail CHECKS

Each guardrail that runs on a turn emits a child `guardrail.*` span (on **pass and
block**) carrying its outcome, so a trace shows a per-span CHECKS row. Nothing extra
in your code — just add `guardrails=[…]` to the agent.

## Pruning the local buffer

Traces are buffered in `local.db`. Reclaim space by deleting spans the plane
confirmed it received:

```bash
fastaiagent traces prune               # every span the plane already has
fastaiagent traces prune --older-than-days 7
```

A span that never reached a plane is kept, since `local.db` holds its only copy:
local-only runs, traces recorded while not connected, spans dropped from the
re-send queue, traces imported from a version before 0.8 (since 1.115.0), and
everything recorded before 1.97.0. Before 1.97.0 prune also deleted those, so in
a project that never connected it deleted every trace. To delete them anyway, use
`fastaiagent traces purge`, which deletes by scope: with `--older-than-days N`,
every trace that old, sent or not.

Since 1.115.0 prune also deletes the attachments of the traces it removed
(thumbnails, and the originals kept with `FASTAIAGENT_TRACE_FULL_IMAGES=1`),
except those written in the last hour, which may belong to a run still in
progress. `purge` deletes attachments only with `--attachments`; see
[`traces purge`](../cli/index.md#traces-purge).

## Internals

For contributors who need to modify the tracing layer, add new span attributes, debug missing spans, or understand the dual-sink model (SQLite + platform), see [Tracing Architecture (Internals)](../internals/tracing-architecture.md).

## Next Steps

- [Replay](../replay/index.md) — Debug agent execution with fork-and-rerun
- [Integrations](../integrations/index.md) — Auto-trace OpenAI and Anthropic; [your existing framework](../integrations/frameworks.md) through OpenTelemetry
- [Capture any OTel / OpenInference framework](third-party-otel.md) — `enable_otel_capture()` for third-party instrumentors
- [Agents](../agents/index.md) — Build agents with automatic tracing

## Examples

- [Example 09](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/09_otel_export.py) — Export traces to OTel collectors (Jaeger, Datadog)
- [Example 10](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/10_trace_query.py) — Query, search, and export local traces with custom storage paths
