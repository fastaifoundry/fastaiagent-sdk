# Richer Trace Filtering

The Traces page filter bar is the entry point for finding any single
trace in a production dataset. Sprint 3 makes it production-grade:
full-text search across LLM prompts and responses (FTS5-indexed), a
custom date range picker on top of the quick-range buttons,
duration/cost range sliders, saved presets, and URL-state filters so
links survive refresh and sharing.

![Filter bar with everything expanded](screenshots/sprint3-9-filters-expanded.png)

## What's new in Sprint 3

| Enhancement | Where to look |
|---|---|
| **30d** quick-range button | Right of the existing 7d button |
| **Custom** date-range picker | Right of the quick ranges; opens a 2-month calendar |
| **More filters** disclosure | New row below the bar — duration / cost ranges |
| **Save preset** + presets dropdown | Right of the runner-type pills |
| **URL state** | Every active filter mirrors into `?key=value` query params |
| **Full-text search** | Input search now goes through SQLite FTS5 — sub-second on 100k+ spans |

## Full-text search

Type any word of a run. The box looks in the step names and in what the trace
page shows as each step's **Input** and **Output**:

- the question, the reply and the messages of every agent and model call,
  including a model you call directly
- what a chain, swarm or supervisor was given and what it returned
- a tool's arguments, result and error
- a knowledge base query, memory snippets, a Playground prompt and reply, and
  a decision's questions and answers

How it matches:

- **Whole words.** "teapot" finds "Where is my teapot?"; "teapo" does not. The
  same goes for a Chinese or Japanese word inside a longer sentence, because
  those have no spaces.
- **All the words, in the same step.** Their order does not matter.
- **Any language, ignoring case and accents.** "theiere" finds "Théière".

It does not look in an agent's settings, such as its tool list, nor in the error
text of a failed run. To find part of a word, or text anywhere in a step's
attributes, use
[`TraceStore().search("teapo")`](../tracing/index.md#querying-traces) in Python.

*Since 1.115.0.* Before, the box missed a direct model call's reply, a knowledge
base query, the input of a chain with no agent and a tool's error. In model
messages and tool arguments it also missed a word after a line break or with a
letter outside English.

### The index

Each step's name and text are kept in an SQLite full-text index (`span_fts`) in
`local.db`, updated as steps are saved, so a search takes well under a second on
100,000 steps. Without FTS5 in your SQLite (rare), the box searches the stored
text instead; there is nothing to set.

Upgrading to 1.115.0 rebuilds the index once, the first time the SDK or
`fastaiagent ui` opens the file, so traces you already have are found too. That
takes under a second for most files and about 15 seconds per GB. A program on
1.115.0 that starts meanwhile waits for it. One that is still running an older
version waits 5 seconds and then loses the steps it saves, so with a `local.db`
over 300 MB, stop your running agents before you upgrade.

## Date range picker

![Custom date range picker](screenshots/sprint3-10-date-range.png)

The fixed quick-range buttons (15m, 1h, 24h, 7d, **30d**, All) stay
for the common cases. **Custom** opens a two-month calendar; on
**Apply** the picker sets `since` to the start of the chosen "from"
day and `until` to the end of the chosen "to" day, both as ISO 8601
timestamps. **Clear range** in the picker drops both. Powered by
`react-day-picker`.

## Status is the root span's

`status=ERROR` lists traces whose **root** span failed, and `status=OK` those
whose root ended OK or UNSET (1.89.0). It used to match any span, so a run that
completed after a `warn` guardrail, whose guardrail span is ERROR, was listed
as failing. Home's *failing traces* count reads the root the same way.

A trace whose root is not saved is ERROR if any of its top steps failed. One
marked **Start not saved** is in neither list, because how it ended is not known
(1.115.0). See [When the first step is not saved](index.md#when-the-first-step-is-not-saved).

## Duration and cost range filters

Folded under **More filters** so the main bar stays clean. The toggle
shows a count of active filters when something is set so you don't
forget about a hidden constraint:

```
▼ More filters (2 active)
   Duration (ms): [min ___] — [max ___]
   Cost (USD):    [min ___] — [max ___]
```

Both ranges are inclusive on both ends. They apply post-aggregation in
the existing `list_traces` route (the per-trace summary is already
computed for the row payload, so adding the cap is free).

## Saved presets

![Presets dropdown + manage](screenshots/sprint3-11-presets-menu.png)

A developer who frequently checks "Agent traces from the last 7 days
with errors" shouldn't have to re-apply those filters every time.

- **Save preset** captures every active filter dimension (search, time
  range, status, agent, runner type, thread id, duration, cost) and
  asks for a name. Pagination is intentionally excluded so loading a
  preset always starts on page 1.
- The **dropdown** to its left lists the project's presets. Picking
  one applies its filters atomically.
- The **gear** icon (visible once you have at least one preset) opens
  the manage dialog where you can delete presets you no longer need.

Presets are project-scoped via `saved_filters.project_id` (added in
the v6 migration on top of the v1 table; no parallel `filter_presets`
table). They're personal local-UI state — not synced to Platform, not
shared across users. The dropdown defaults to "no value" after each
selection so picking the same preset again still triggers a refresh.

## URL state

Every active filter mirrors into the URL query string:

```
/traces?q=refund&status=ERROR&runner_type=agent&since=2026-04-26T00%3A00%3A00.000Z&min_duration_ms=1000&max_cost=0.5
```

This buys you four things at once:

1. **Bookmarkable** — save "error traces this week" as a browser
   bookmark.
2. **Shareable** — paste the URL to a colleague.
3. **Browser navigation** — back/forward preserve filter state.
4. **Refresh-safe** — F5 doesn't lose your filters.

The page uses React Router's `useSearchParams` and writes with
`{ replace: true }` so the URL doesn't accumulate a history entry per
keystroke.

## Endpoints

```
GET  /api/traces?q=…&status=…&since=…&until=…&min_duration_ms=…&max_duration_ms=…&min_cost=…&max_cost=…&min_tokens=…&runner_type=…&thread_id=…&agent=…&page=…&page_size=…
```

`q` uses FTS5 when the v6 schema is present, otherwise falls back to
LIKE-on-JSON. `max_cost` is new in Sprint 3.

Since 1.89.0:

- **`total` is the number of traces the filters keep.** The agent, thread,
  runner, duration, cost and token filters were applied after counting, so
  the count said 240 while the pages ran out at 12. Now the count and every
  page agree. With none of those filters, the list keeps its fast path:
  count in SQL, summarise one page.
- **The list shows everything by default**, Playground, replay, eval and
  KB-search runs included. The **Hide experiments** chip
  (`exclude_experiments=true`; `production_only=true` is the same, in the
  API and in the URL) hides those experiments. The **Source** box
  (`source=<value>`) keeps traces with that `fastaiagent.source` on any
  span; it suggests `playground`, `replay`, `kb_search`, `eval`, `learn`,
  `simulation` and `optimize`, and takes any other value.
- **Runner chips** include **Playground** and **Retrieval** (a KB search), so
  those runs no longer show as AGENT. `runner_type` also accepts `llm`,
  `tool`, `embedding`, `reranker`, `guardrail` and `evaluator` for traces
  whose root is one of those.
- **Noted** (`noted=true`) keeps traces with a note, `noted=false` those
  without; noted traces show a note icon in the list.

![The Traces list with a replay rerun badged replay, beside the Hide experiments chip, the Source box and the Noted chip](screenshots/189-replay-01-traces-source-badge.png)

![Runner badges: Playground runs and a KB search (retrieval, badged kb_search)](screenshots/189-playground-07-traces-badges.png)

```
GET    /api/filter-presets                    → FilterPreset[]
POST   /api/filter-presets                    → 201 FilterPreset
PATCH  /api/filter-presets/{id}               → 200 FilterPreset (rename / replace filters)
DELETE /api/filter-presets/{id}               → 204
```

All preset endpoints are project-scoped via the standard `AppContext`
plumbing — same-Postgres-multi-project setups can't see across
projects.

## Trace notes and trace detail

Add a note to any trace from the **Note** card on its detail page: what went
wrong, what to try, why it matters. Notes stay in `local.db` (`trace_notes`)
and are never exported.

- At most 20,000 characters, with a counter.
- Saving an empty note removes it, as does
  `DELETE /api/traces/{id}/notes`. (An empty note used to be stored, and the
  trace still counted as noted.)
- `GET /api/traces/{id}` returns `note: {text, updated_at}` or `null`, and
  `source`, which the page shows in its subtitle.
- `curate_from_traces(filter="noted")` turns noted traces into eval cases,
  with the note on each case; blank notes no longer count.

![The Noted filter: one trace left, with its note icon](screenshots/189-playground-08-noted-filter.png)

The inspector's Input and Output tabs show a Playground run's prompt and
reply. **Open in Replay** is disabled for Playground and KB-search traces,
and for any trace without an agent, chain, swarm or supervisor root: Replay
rebuilds from that root.

## Schema additions

v6 migration (run automatically by `init_local_db()`):

```sql
CREATE VIRTUAL TABLE IF NOT EXISTS span_fts USING fts5(
    trace_id, span_id UNINDEXED, name, input_text, output_text,
    tokenize = 'unicode61'
);

CREATE TRIGGER spans_fts_ai AFTER INSERT ON spans BEGIN
    INSERT INTO span_fts(...) VALUES (
        new.trace_id, new.span_id, new.name,
        json_extract(new.attributes, '$."gen_ai.prompt"'),
        json_extract(new.attributes, '$."gen_ai.response.text"')
    );
END;
-- (similar AFTER DELETE / AFTER UPDATE triggers omitted for brevity)

INSERT INTO span_fts(...) SELECT ... FROM spans;  -- bulk backfill

ALTER TABLE saved_filters ADD COLUMN project_id TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_saved_filters_project ON saved_filters(project_id);
```

v10 migration drops and recreates those three triggers (and rebuilds the
index content) over a wider `COALESCE` so the input/output columns also
pull from `agent.input` / `agent.output`, `gen_ai.request.messages`, and
`tool.args` / `tool.result` — the keys native spans actually write:

```sql
-- spans_fts_ai / _au input_text COALESCE (output_text is analogous):
COALESCE(
    json_extract(new.attributes, '$."gen_ai.prompt"'),
    json_extract(new.attributes, '$."fastaiagent.gen_ai.prompt"'),
    json_extract(new.attributes, '$."agent.input"'),
    json_extract(new.attributes, '$."gen_ai.request.messages"'),
    json_extract(new.attributes, '$."tool.args"'),
    ''
)
```

Postgres parity: the UI's read tables are SQLite-only in this repo.
The Postgres deployment is currently checkpointer-only (see
`checkpointers/migrations/postgres_v1.sql`). When the read side moves
to Postgres, the equivalent index is:

```sql
CREATE INDEX idx_spans_attributes_fts
    ON fastaiagent.spans
    USING gin (to_tsvector('english', attributes::text));
```

## Performance

The FTS5 index is non-negotiable at scale. On a 100 k-span DB, the
LIKE fallback degrades to a table scan; the FTS5 path stays in the
order-of-milliseconds range. The Sprint 3 test suite enforces a
< 1.5 s budget at 1 k spans as a regression guard.

The search input debounces by 300 ms — typing "refund" only fires one
query, not six. The dependency is internal (`useEffect` + `setTimeout`
in `TraceFilters.tsx`); no extra runtime dep.

## Example

The example script
[`examples/54_trace_filters.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/54_trace_filters.py)
seeds 20 traces (varying topics, agents, costs, durations) and prints
a battery of pre-filtered URLs you can paste into the browser to see
each filter in action.
