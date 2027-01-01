# Platform Connection

FastAIAgent SDK works fully standalone. Optionally connect to [FastAIAgent Platform](https://login.fastaiagent.net/) for production observability, prompt management, and evaluation services.

## Design Principle

**Local-first, platform-optional.** Every feature works locally with zero platform dependency. `fa.connect()` is an optional upgrade that replaces local backends with platform services. Your code doesn't change — only where data goes and where config comes from.

```python
# Without connect — everything works locally
agent = Agent(name="support", llm=llm)
result = agent.run("Help me")
# Traces → local SQLite
# Prompts → local files
# Eval → local results

# With connect — same code, platform backends
import fastaiagent as fa
fa.connect(api_key="fa_k_...", target="https://<label>-dev.api.fastaiagent.net", project="my-project")
result = agent.run("Help me")
# Traces → platform (with local SQLite fallback)
# Prompts → platform registry (with local cache)
# Eval → results published to platform
```

## Setup

### 1. Create an Account

**SaaS (hosted):**
- Go to [https://login.fastaiagent.net/](https://login.fastaiagent.net/)
- Sign up with email or SSO

**On-premise (self-hosted):**
- Navigate to your organization's FastAIAgent instance URL

### 2. Create an API Key

- Go to Settings -> API Keys -> Create Key
- Select the **domain** and optionally a specific **project**
- Copy the key (shown only once): `fa_k_...`
- Copy your **program address** from the same dialog:
  `https://<label>-dev.api.fastaiagent.net`. Every account has its own, so there
  is no default — `connect()` needs it.

### 3. Connect

```python
import fastaiagent as fa

fa.connect(
    api_key="fa_k_...",
    target="https://<label>-dev.api.fastaiagent.net",  # your program address
    project="my-project",
)
```

**Environment variables** (alternative): `connect()` reads `FASTAIAGENT_TARGET`
when `target=` is not passed, and raises `ValueError` when neither is set. It
does **not** read `FASTAIAGENT_API_KEY`: `api_key` is required, so pass it
yourself, e.g. `fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"])`.
```bash
export FASTAIAGENT_API_KEY=fa_k_...
export FASTAIAGENT_TARGET=https://<label>-dev.api.fastaiagent.net
```

!!! note "No default target since 1.100.0"
    Until 1.100.0 `target` defaulted to `https://app.fastaiagent.net`, a host
    that no longer exists, so `connect(api_key=...)` alone reached nothing.

### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `api_key` | `str` | Required | Platform API key |
| `target` | `str \| None` | `FASTAIAGENT_TARGET` | Your program address. Required: from the argument, else the env var, else `ValueError` |
| `project` | `str \| None` | None | Project scope |
| `governance_fail_mode` | `str \| None` | `"open"` | `"closed"` makes a governed agent refuse tool calls when governance can't be confirmed. Falls back to `FASTAIAGENT_GOVERNANCE_FAIL_MODE` |
| `auto_register` | `bool` | `True` | Register every agent as a governed console object (see [above](#3-connect)) |
| `console_url` | `str \| None` | None | Console origin for deep links, when it differs from `target` |
| `export_traces` | `bool` | `True` | `False` connects for policy/scorers/prompts **without** registering a span exporter or claiming OTel's global tracer provider — for a runtime that already owns one. See [Guardrails & evals without the runtime](../integrations/primitives-without-the-runtime.md) |
| `export_experiments` | `bool \| None` | `None` (off) | Export replay reruns and Local UI Playground calls too. Off by default since 1.89.0: they are experiments, not runs of your agent. Falls back to `FASTAIAGENT_EXPORT_EXPERIMENTS`. See [provenance](../tracing/index.md#where-a-trace-came-from-provenance) |

**Turning traces off later (since 1.115.0).** `connect(export_traces=False)` works after an
earlier `connect()` too, in a notebook for example. Traces that still wait are sent first;
from then on every trace stays in `local.db`, and a later `connect()` does not send it. A run
in progress stops sending at that point, so the plane can show part of it.

This switch is for traces only. Checkpoints, approvals and eval results are still sent.
Checkpoints can hold prompts: `export_checkpoints=False` turns them off, and
`export_evals=False` the eval results.

> Before 1.115.0 the earlier `connect()` kept sending traces, prompts included, and the log
> did not say so. If a program of yours calls `connect()` and then
> `connect(export_traces=False)`, those traces are on the plane. Calling `disconnect()` in
> between avoided it.

## Services

### Observability (Traces)

Every `agent.run()` automatically sends traces to the platform. Local SQLite storage continues as both primary local store and offline fallback.

```python
fa.connect(api_key="fa_k_...", target="https://<label>-dev.api.fastaiagent.net", project="my-project")
result = agent.run("Help me")
# Trace automatically sent to platform
```

What you see on the platform:
- Trace dashboard with all SDK-generated traces
- Span inspection, token counts, cost, latency
- Agent Replay on platform UI
- Per-agent analytics
- Traces from all team members in one view

**Manual backfill** — publish existing local traces:

```python
trace_store = TraceStore()
for t in trace_store.list_traces(limit=100, exclude_sources=True):  # no replays or eval runs
    trace_data = trace_store.get_trace(t.trace_id)
    trace_data.publish()
```

`FASTAIAGENT_TRACE_PAYLOADS=0` and a redaction policy apply here as they do to automatic export
([details](../tracing/index.md#platform-export)).

### Prompt Registry

Pull versioned, tested, approved prompts from the platform. Non-engineers manage prompts in the UI. Your app runs the newest saved version, a fixed version, or the one deployed under a label.

```python
registry = PromptRegistry()

# Pull prompt from platform (the newest saved version)
prompt = registry.get("support-prompt")

# Pull specific version
prompt = registry.get("support-prompt", version=3)

# Pull the version deployed in the console: Deploy and Roll back decide what runs (1.115.0)
prompt = registry.get("support-prompt", label="production")

# Use in agent (the Prompt itself, so each trace names the version that ran)
agent = Agent(
    name="support",
    system_prompt=prompt,
    llm=llm,
)

# Publish a prompt to the platform
registry.publish(
    slug="support-prompt",
    content="You are a helpful support agent for {{company_name}}.",
    variables=["company_name"],
)
```

**Source control:**

```python
prompt = registry.get("support-prompt", source="platform")  # platform only
prompt = registry.get("support-prompt", source="local")      # local only
prompt = registry.get("support-prompt", source="auto")       # platform if connected, else local (default)
```

Platform prompts are cached locally (TTL: 5 minutes). Invalidate with `registry.refresh("support-prompt")`. With a label you never get another text in place of the deployed one: see [Run the deployed version](../prompts/index.md#run-the-deployed-version).

### Evaluation

Pull shared datasets, run evals locally, publish results to the platform.

```python
# Pull dataset from platform
dataset = Dataset.from_platform("golden-test-set")

# Run eval locally
results = evaluate(agent, dataset=dataset)

# Publish results to platform
results.publish(run_name="v2.1-release-candidate")

# Push local dataset to platform for team sharing
local_dataset = Dataset.from_jsonl("my_tests.jsonl")
local_dataset.publish("regression-tests")

# Pull scorer config from platform
scorer = Scorer.from_platform("correctness-judge")
```

### Knowledge Bases

Query a KB that was uploaded and ingested on the platform — the platform runs the full retrieval pipeline (hybrid search, reranking, relevance gate). Requires the `kb:read` scope on your API key.

```python
kb = fa.PlatformKB(kb_id="kb_abc123")

results = kb.search("refund policy", top_k=3)
for r in results:
    print(f"[{r.score:.3f}] {r.chunk.content[:80]}...")

# Same wiring as LocalKB — agents don't know which they got.
agent = fa.Agent(
    name="policy-bot",
    llm=fa.LLMClient(provider="openai", model="gpt-4o-mini"),
    tools=[kb.as_tool()],
)
```

See [PlatformKB](../knowledge-base/platform-kb.md) for the full API and platform vs. local trade-offs.

### Replay

Pull any trace from the platform and replay locally:

```python
replay = Replay.from_platform(trace_id="tr-abc123")
replay.step_through()

# Fork from a platform trace
forked = replay.fork_at(step=3)
forked.modify_prompt("Updated system prompt")
result = forked.rerun()
```

A rerun runs locally and stays local (1.89.0). Its trace is marked
`fastaiagent.source = "replay"` and is **not exported**, even while connected,
unless you pass `forked.with_export()` or `connect(export_experiments=True)`.
A rerun **never registers** its rebuilt agent, so it cannot overwrite the
console definition of the agent it replays. Its tools are blocked unless you
supply or allow them; see
[Replay guarantees](../replay/guarantees.md#tools-a-rerun-runs-only-what-you-supply).

### Registering agent definitions

When connected, agents **register themselves** so they appear in the console with
their prompt, model, tools, guardrails, and memory (`managed_by=sdk`, read-only) and
their traces group by `agent_id`. You never write a raw `httpx.post(...)`.

> **The one rule:** call `fa.connect()` once, before your agents run. They register
> automatically. Agents that exist at connect time register then; agents created
> later register on their first run. See [Registration](registration.md) for the full
> model and opt-out.

```python
import fastaiagent as fa

fa.connect(api_key="fa_k_…", target="https://<label>-dev.api.fastaiagent.net")

agent = Agent(
    name="support-bot",
    prompt_slug="support-prompt",   # references a governed registry prompt (optional)
    llm=LLMClient(provider="openai", model="gpt-4o"),
    memory=AgentMemory(),           # → memory_enabled: true (optional)
    tools=[...],
)
agent.run("hi")                     # auto-registers on first run

# Or register explicitly (CI/deploy) — same code path, returns a console URL:
result = agent.push()               # or fa.push(agent) / `fastaiagent push --module …`
print(result.agent_id, result.url)
```

Auto-registration is **ON by default** (best-effort, idempotent by name, non-fatal);
opt out with `fa.connect(..., auto_register=False)`. It is always off inside a
replay rerun (1.89.0).

`Agent.to_dict()` (the push payload) emits `{name, agent_type, system_prompt,
llm_endpoint, tools, guardrails, config}` plus two governed fields **only when
configured** (an agent with neither is serialized exactly as before):

| Field | Emitted when | Effect |
|-------|--------------|--------|
| `prompt_slug` | `Agent(prompt_slug=...)` is set | References a governed registry prompt. `system_prompt` is sent as `""` (the slug wins) so the console shows the **slug**, not "Inline". |
| `memory_enabled` | `memory=` is configured | Console shows memory **Enabled**. |

A runnable end-to-end demo (publish prompt → push agent → read back governance) is in
`examples/89_connected_agent_push.py`.

## What Does NOT Flow Through `fa.connect()`

| Capability | Reason |
|-----------|--------|
| Tool implementations | Tools are Python functions in SDK |
| Guardrail definitions | Guardrails are code-configured in SDK |
| Chain definitions | Chains are code in SDK |
| KB ingestion / document upload | Done on the platform UI or admin API, not via `fa.connect()`. Use [`PlatformKB`](../knowledge-base/platform-kb.md) at runtime to *query* a platform-hosted KB |
| LLM endpoint credentials | SDK manages its own API keys |

## Offline / Disconnected Behavior

Every service degrades gracefully when the platform is unreachable:

| Service | Connected | Disconnected |
|---------|-----------|-------------|
| Traces | Send to platform + local SQLite | Local SQLite only, **buffered for re-send** |
| Prompts | Fetch from platform (cached locally) | Use local cache or local files |
| Eval datasets | Pull from platform | Use local JSONL/CSV |
| Eval results | Publish to platform | Store locally, publish later |
| Replay | Pull platform traces | Local traces only |
| HITL events | Report pause/resolution to platform | Local SQLite only, **buffered for re-send** |
| Central memory | Read curated facts via `PlaneFactBlock` | Block injects nothing; agent runs normally |

No operation fails because the platform is down.

For the connected human-in-the-loop observer (pause/resolution reporting, the
compliance ledger, and the `connected_state_plane` gate), see
[Connected HITL](connected-hitl.md).

For connected central memory — reading curated, human-approved facts back into an
agent via `PlaneFactBlock` — see [Memory → PlaneFactBlock](../agents/memory.md#planefactblock-connected-central-memory).

### Durable trace buffering & retry

Trace export is **local-first, then drained to the platform**, so a platform
outage never loses spans:

1. Every span is written to local SQLite first (the durable source of truth).
   While trace export is on, it is marked un-acked (`synced=0`). A span recorded
   while not connected, or under `connect(export_traces=False)`, is written as
   kept (`synced=2`): it stays local and a later `connect()` never sends it.
2. The exporter drains un-acked spans and POSTs them to
   `/public/v1/traces/ingest`. Transient failures (connection errors, timeouts,
   HTTP 5xx) are **retried** with bounded exponential backoff (~3 attempts). A
   4xx (e.g. a bad key) is **not** retried: the spans stay queued for the next
   export. A batch refused for its content is split instead (below).
3. Spans are marked acked (`synced=1`) only after a confirmed `2xx`. Anything
   still un-acked stays buffered and **re-drains on the next export**: when the
   next trace is recorded, or on `disconnect()` ([below](#disconnecting)). No
   reconnect hook is needed.

Re-sending is safe: `/traces/ingest` is **idempotent by `span_id`** (a span
already stored returns `{"ingested": 0}`), so an outage that overlaps a partial
send never double-counts.

The same holds when `local.db` is busy for more than 5 seconds, on a very slow disk
or while another program holds it: a batch that could not be marked as sent goes out
once more. Before 1.116.0 the sender could get stuck there and send no new spans
until `disconnect()` or a restart.

All of this runs on a background thread — **agent execution is never blocked**
by the network.

**One bad span does not hold back the rest (since 1.115.0).**

- A batch the plane refuses for its content (HTTP 400, 413 or 422), such as a
  backlog over its request size limit, is sent in halves until everything it
  accepts is through.
- A span it still refuses on its own is not sent again. It stays in `local.db`,
  `traces prune` keeps it, and one warning names it: `The plane refused 1 span(s):
  'tool.fetch' (trace 4f2a…, HTTP 413, 52,224 KB). They will not be sent again;
  they stay in local.db.`
- If the plane accepts nothing at all, every span stays queued. A wrong key, a
  missing permission or a rate limit never discards a span.
- Half an emoji (text another program cut) is sent as `�`, and `NaN` or infinity
  as text, because JSON cannot carry them. `local.db` keeps the original.

> Upgrade note (1.115.0): before, one such span stopped every later trace for up to
> 7 days, across restarts, and with half an emoji or `NaN` there was no warning. A
> process stuck this way sends its waiting spans on the first export after the
> upgrade. On a plan with a monthly trace limit those traces count.

**Monthly trace limit (since 1.94.0).** A workspace with a monthly trace limit
(SaaS Free: 10,000 traces a month) answers a full month with `201` and
`limit_reached: true`, the reset time (`resets_at`, the 1st of next month 00:00
UTC), `rejected_traces` and `trace_limit` (plane wire v1.11). The SDK then:

- treats that batch as sent (the plane has dropped its new traces; they stay in
  `local.db`),
- **stops sending traces until `resets_at`**, and stays stopped across a restart
  (the reset time is kept in `local.db`, per plane address and project),
- logs one warning: `Trace limit reached; export resumes on 2026-11-01 (the
  workspace's monthly limit is 10000 traces). Traces are still recorded locally;
  ones from before the reset are not sent.`
- keeps recording every trace locally — the Local UI is unaffected,
- after the reset sends **only traces recorded after it**: the ones recorded
  during the pause are not sent later.

Other projects, and other planes, keep sending. Before 1.94.0 the SDK ignored the
limit and kept sending for the rest of the month, each new trace refused.

**Bounded buffer.** The re-send queue is capped (~10,000 un-acked spans or
~7 days). Beyond that, the oldest spans are dropped from the *re-send queue* but
**kept in `local.db`** (they still appear in the Local UI); the dropped count is
logged. Local trace history is never deleted to bound the buffer.

**Connecting never uploads earlier history.** Only spans recorded while connected
are queued. Traces recorded offline stay in `local.db`; use the manual backfill
below to push one on demand.

> Upgrade note (1.95.0): before 1.95.0 a span was queued whether or not the
> process was connected, so the first `connect()` uploaded up to 7 days of
> offline traces. The 1.95.0 migration marks every span still queued as handled,
> since an offline span and an outage backlog look the same. A backlog from a
> connected run that had not reached the plane before the upgrade stays local;
> publish it with the manual backfill if you need it there.

## Disconnecting

```python
fa.disconnect()
# Reverts to local-only mode
```

**End a script with `disconnect()`.** It first sends every trace, approval, eval result and
checkpoint that still waits, also from an outage earlier in the run or in an earlier program
(since 1.115.0). A program that ends without it can leave some of them behind: they stay in
`local.db` until a later program on the same machine connects, which never happens in a
one-off container.

When the plane is still down, each is tried once more and then stays queued; nothing is
lost. That takes about 1.5 seconds, or about 30 when the plane takes the connection but does
not answer.

> Before 1.115.0 `disconnect()` sent nothing that an earlier try had failed to send. A script
> that ran during a short outage left its trace behind although the plane was back, without a
> warning.

## Error Handling

```python
from fastaiagent import (
    PlatformAuthError,          # Invalid or expired API key
    PlatformConnectionError,    # Cannot reach the platform
    PlatformNotConnectedError,  # fa.connect() not called
    PlatformNotFoundError,      # Resource not found
    PlatformRateLimitError,     # Rate limit exceeded
    PlatformTierLimitError,     # Tier limit reached
)

try:
    fa.connect(api_key="bad-key", target="https://<label>-dev.api.fastaiagent.net")
except PlatformAuthError as e:
    print(f"Auth failed: {e}")
except ValueError as e:  # no target= and no FASTAIAGENT_TARGET, or a bad URL
    print(f"Bad target: {e}")
```

## Public API

```python
# Connection
fa.connect(api_key, target, project)
fa.disconnect()
fa.is_connected  # bool

# Prompt Registry
PromptRegistry.get(slug, version=None, source="auto")
PromptRegistry.publish(slug, content, variables=None)
PromptRegistry.refresh(slug)

# Evaluation
Dataset.from_platform(name) -> Dataset
Dataset.publish(name) -> None
EvalResults.publish(run_name=None) -> None
Scorer.from_platform(name) -> Scorer

# Replay
Replay.from_platform(trace_id) -> Replay

# Trace
TraceData.publish() -> None
```

---

## Internals

Every call to the plane carries `X-FAA-Protocol: v1.11` (since 1.94.0) — the
plane wire version the SDK understands, which the plane uses for telemetry and
feature-gating. New wire keys are additive, so an older SDK keeps working; the
header says what this one reads.

For contributors who need to understand the HTTP client, the connection lifecycle, the per-feature caching/fallback behavior, error handling, or how to add a new platform-facing endpoint, see [Platform API Internals](../internals/platform-api.md).

## Next Steps

- [Agents](../agents/index.md) — Build agents
- [Chains](../chains/index.md) — Build chains
- [Prompts](../prompts/index.md) — Manage prompts with versioning
- [Evaluation](../evaluation/index.md) — Test agent quality
- [Tracing](../tracing/index.md) — Understand the trace system
