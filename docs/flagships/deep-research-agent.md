# Deep Research Agent

A flagship template for long-horizon research, native to fastaiagent-sdk. Implements the now-canonical pattern (popularized by Open Deep Research and Anthropic's research agents): **Scope → parallel Research → Write**.

The full source lives at [`examples/deep-research-agent/`](https://github.com/fastaifoundry/fastaiagent-sdk/tree/main/examples/deep-research-agent).

## Architecture

```
ScopeAgent ──→ ResearchBrief
                 │
                 ▼
            Researcher × N  (parallel via asyncio.gather)
                 │
                 ▼
           ResearchFindings × N
                 │
                 ▼
             WriteAgent ──→ Markdown report
```

**Why this shape.** Empirically, multi-agent synthesis fails at writing — outputs become disjoint sections that don't compose. The pattern that works is to *parallelize information gathering* and *serialize writing*. Each sub-researcher works in its own context window on a single subtopic; a single one-shot writer composes the final report from their pruned findings.

## Three phases

### Phase 1 — Scope

A single `ScopeAgent` with `output_type=ResearchBrief` (Pydantic) reads the user's topic and produces a structured brief: a refined topic statement, a 2–3 sentence summary, and 2–5 *independent* subtopics.

```python
class Subtopic(BaseModel):
    title: str
    rationale: str

class ResearchBrief(BaseModel):
    topic: str
    summary: str
    subtopics: list[Subtopic]
```

The brief is persisted on a `deep_research.scope` span as JSON in the `fastaiagent.research.brief` attribute.

### Phase 2 — parallel Research

For each subtopic, the template constructs a fresh `Researcher` agent (its own context window, its own tool budget) and dispatches them all via `asyncio.gather`:

```python
tasks = [
    _run_one_researcher(st.title, st.rationale, ctx)
    for st in brief.subtopics
]
all_findings = await asyncio.gather(*tasks)
```

Each researcher has two tools: `web_search` (Tavily / Brave / Serper / mock fallback) and `web_fetch` (httpx + stdlib HTML stripper). It returns a typed `ResearchFindings` (subtopic, summary, citations).

> **Why no Supervisor here?** A `Supervisor` delegates through tool calls, and an agent runs its tool calls one after another unless you set `AgentConfig(parallel_tools=True)` — and even then it falls back to one at a time whenever the agent has middleware, a checkpointer or an `agent_id`. Going through `delegate_to_<role>` would not reliably run the branches side by side. `asyncio.gather` over independent `Agent.arun` calls always does, so that is the pattern this template uses.

Each branch emits its own `deep_research.research` span carrying the subtopic and structured findings.

### Phase 3 — Write

A single `WriteAgent` receives the brief plus all `ResearchFindings` and composes the final Markdown report in one LLM call. No iteration, no revision loop — the eval suite checks citation coverage post-hoc.

The `deep_research.write` span carries lightweight report metadata (length, citation count).

## Trace shape

```
deep_research.session         ← template.kind="deep-research", topic, plan
  ├── deep_research.scope     ← ResearchBrief (JSON)
  ├── deep_research.research  ← ResearchFindings (parallel × N)
  └── deep_research.write     ← report metadata
```

### Identifying a deep-research trace

The session span carries `fastaiagent.template.kind = "deep-research"`. This is the canonical marker — the UI can render a per-template badge and filter trace lists without parsing span names. Any other flagship template can do the same via `set_template_kind(span, "<kind>")` from `fastaiagent.trace.span`.

Attribute keys are stored whole, dots included (`"fastaiagent.template.kind"`), so a JSON path must quote them — `'$."fastaiagent.template.kind"'`, not `'$.fastaiagent.template.kind'`, which looks for nested objects and matches nothing.

```sh
# Find every deep-research run by template marker
sqlite3 .fastaiagent/local.db \
  "SELECT trace_id, json_extract(attributes, '\$.\"fastaiagent.research.topic\"')
   FROM spans
   WHERE json_extract(attributes, '\$.\"fastaiagent.template.kind\"') = 'deep-research';"
```

The same data is on the Local UI's REST API. The UI needs the `ui` extra, which this example's `requirements.txt` does not install, and it asks for a login by default — `--no-auth` skips that for a throwaway local session so `curl` can reach it:

```sh
pip install 'fastaiagent[ui]'
fastaiagent ui --no-auth --no-open      # serves on 127.0.0.1:7842

# Same listing via the REST API
curl -s 'http://127.0.0.1:7842/api/traces?last_hours=24' \
  | jq '.rows[] | select(.name == "deep_research.session")'

# Drill into one trace's structured payloads
curl -s 'http://127.0.0.1:7842/api/traces/<trace_id>' \
  | jq '.spans[] | select(.name | startswith("deep_research")) | {name, attrs: .attributes}'
```

## Running

```sh
cd examples/deep-research-agent
pip install -r requirements.txt
export TAVILY_API_KEY=...               # optional — falls back to mock
python agent.py --topic "Current state of Model Context Protocol (MCP) adoption in 2026"
```

Spell out acronyms in the topic. The scope agent picks the meaning, and an older model given only "MCP" researched *microchannel plates*.

Without a search key the researchers search a small built-in mock corpus, so the report cites only what that corpus holds. Set a Tavily, Brave or Serper key for real web results.

The companion scripts:
- `streaming_demo.py` — per-phase progress trace with timings
- `replay_demo.py` — re-render the most recent run from `local.db`
- `eval_suite.py` — golden questions with two non-LLM scorers

## Configuration

| Env var | Default | Controls |
|---|---|---|
| `LLM_PROVIDER`         | `openai`       | Provider for all three phases |
| `LLM_MODEL_SCOPE`      | `gpt-5.5`      | Scope agent model |
| `LLM_MODEL_RESEARCHER` | `gpt-5.4-mini` | Researcher model (cheap, volume) |
| `LLM_MODEL_WRITER`     | `gpt-5.5`      | Writer model |
| `SEARCH_BACKEND`       | `auto`         | `tavily` / `brave` / `serper` / `mock` |
| `SEARCH_TOP_K`         | `5`            | Results per search call |
| `RESEARCH_TOOL_BUDGET` | `6`            | Max tool calls per branch |
| `FETCH_MAX_CHARS`      | `8000`         | Truncate `web_fetch` output |
| `DEEP_RESEARCH_DISABLE_LEARNED_MEMORY` | unset | `1` runs without learned facts |
| `DEEP_RESEARCH_MAX_LEARNED_FACTS`      | `30`  | Most learned facts injected per call |

## Learned memory

The scope and write agents read facts learned from earlier runs. `memory_setup.py` attaches a `PersistentFactBlock` scoped to `agent:deep-research`; researchers get none, since they are stateless workers. The block only reads. Facts are written offline, by mining past traces:

```sh
# After a few runs: mine the last 24h of traces into agent:deep-research facts
fastaiagent learn --scope-id deep-research

# See what was learned
fastaiagent learn list --scope agent --scope-id deep-research
```

Without `--agent`, `learn` reads every trace in the window and files all the facts under the one scope id. Run it from this example's directory: there, `.fastaiagent/local.db` holds only this template's traces.

The next run injects them, and its trace shows a `memory.read.persistent_facts` span with the facts it rendered. To compare runs with and without them, set `DEEP_RESEARCH_DISABLE_LEARNED_MEMORY=1`. See [`fastaiagent learn`](../cli/learn.md) for the extraction flags and [Memory loop](../learning/memory-loop.md) for how the loop works.
