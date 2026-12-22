# Eval Datasets

Curate eval cases inside the UI instead of hand-editing JSONL.
Datasets are still the same files `Dataset.from_jsonl()` loads — the
editor just replaces the script-edit-rerun loop with point-and-click
CRUD, multimodal upload, import/export, and a one-click "Run eval"
against the registered agents.

Find it in the sidebar under `// EVALUATION → Datasets`, or save your
first case from the Playground via the **Save as eval case** button.

![Datasets list](screenshots/sprint3-5-datasets-list.png)

## What it does

**List page** (`/datasets`) — every `*.jsonl` under
`./.fastaiagent/datasets/` with its case count, last-modified time, and
a multimodal badge if any case has an image or PDF part.

- **New dataset** creates an empty `<name>.jsonl`. Name is restricted to
  `[A-Za-z0-9_-]+` so paths can't escape the datasets directory.
- **Export** downloads the file directly via
  `GET /api/datasets/{name}/export` — no client-side serialization.
- **Delete** removes the JSONL plus the per-dataset image folder
  (`images/{name}/`); persisted eval runs that pointed at this dataset
  keep their snapshots.

![Dataset detail with cases table](screenshots/sprint3-6-dataset-detail.png)

**Detail page** (`/datasets/{name}`) — the cases table with row actions
and a header full of bulk affordances:

- **Add case** opens the editor modal; the new line is appended to the
  JSONL atomically (tmp file → `os.replace`).
- **Import cases** uploads a JSONL file, validating each line has an
  `input` field. The first malformed line wins a 400 with the line
  number; nothing partial is written. `mode=append` (default) preserves
  existing cases; `mode=replace` overwrites.
- **Export** downloads the JSONL.
- **Run eval** opens a dialog (*1.89.0*) that runs the eval framework on the
  dataset:
  - **Target.** A registered agent, or a **dataset check**, which echoes each
    input back: it tests that the dataset loads and scores, not a model, and is
    recorded as `kind: ui-echo` and left out of the trend and the Home
    headline. Agents are selectable once registered: start the UI with
    `fastaiagent ui --agent app.py:my_agent`. A Chain is listed but cannot be
    evaluated (it has no `run()`); evaluate its agents. Before 1.89.0 the
    button always ran the echo check with `exact_match`, and no agent could be
    picked.
  - **Scorers**, grouped as deterministic (`exact_match`, `contains`,
    `regex_match` with its pattern, `length_between`, `latency`,
    `cost_under`, BLEU, ROUGE, Levenshtein, PII, prompt injection), LLM judges
    (`task_completion`, `toxicity`, `bias`, `answer_relevancy`, your own
    `llm_judge` criteria, or `geval` with steps and a rubric, each with a judge
    model chosen from those with a key on the server), trajectory scorers (they
    read the agent's tool calls against each row's `expected_trajectory` /
    `expected_tool_calls` / `expected_steps`) and RAG scorers (each row's
    `context`). A scorer the dataset cannot feed is disabled with the reason.
  - **What your judge sees** (*1.114.0*). `llm_judge` and `geval` take a
    **policy or facts** text the judge reads first, and an option to **show the
    judge what the agent's tools returned**. Without it a judge can call a fact
    the agent looked up "made up". It is off until you tick it, because it sends
    the tool results to the judge model.
  - **Judge model.** Any model of a provider with a key on the server, or a
    local one. Pick **Other model…** (*1.114.0*) to type a name the list does
    not have. The Decisions API is not offered here; use
    [`DecisionJudge`](../evaluation/llm-judge.md#decisionjudge-decisions-api)
    in code if you want it.
  - **Runs per question** (*1.114.0*): 1, 3, 5 or 10. With more than one, the
    result says how many questions passed every run, the run's page groups the
    runs by question, and **Run again** repeats the same number. The agent
    really runs that often, its tools included. See
    [Repeated runs](../evaluation/repeated-runs.md).
  - **Warnings** before you run: rows missing what a scorer needs (those cases
    are n/a), image or PDF rows under text scorers, and roughly how many agent
    runs and judge calls the run makes.

    ![The judge's options: a policy text, the tick box that shows it the tool results, and a typed judge model](screenshots/1114-run-eval-judge.png)

  - The result shows cases passed / failed / errored, the checks rate and a
    link to `/evals/{run_id}`. Every invalid request (an unknown scorer, a bad
    parameter, a regex that does not compile, a judge model with no key, the
    same scorer twice, no target chosen, an image a row points at that cannot
    be loaded) is a `422` that says why, and nothing runs. Judge-backed runs
    share the Playground's per-minute LLM rate limit. Runs are synchronous.

    ![Run eval on a registered gpt-4o-mini agent with contains and an llm_judge: the warnings say one row has no expected_output (n/a there) and about five judge calls, and the result counts cases and checks](screenshots/189-eval-07-run-eval-result.png)
- **Fields the editor does not show are kept** (*1.89.0*). A row's
  `expected_trajectory`, `context`, `source_trace_id` and any other field
  appear read-only under "Other fields". Before 1.89.0 adding, editing or
  deleting any case rewrote the file with only `input`, `expected_output`,
  `tags` and `metadata`, so those fields were dropped from **every** row.

## Case editor

![Case editor with multimodal attachment](screenshots/sprint3-7-case-editor-multimodal.png)

- **Input** — plain textarea. Attach images via the **Attach image**
  button; the upload lands at `<datasets>/images/<name>/<file>` and the
  case input becomes a typed-parts list:
  ```json
  {"input": [
    {"type": "text", "text": "What animal is this?"},
    {"type": "image", "path": "images/vision/cat.png"}
  ], "expected_output": "cat"}
  ```
  This is exactly the shape `Dataset._resolve_multimodal_part` walks at
  load time, so the case is immediately runnable through the eval
  framework.
- **Expected output** — optional. Leave blank for cases scored by
  LLM-as-Judge only (no exact-match assertion).
- **Tags** — comma-separated. Useful for filtering runs by category
  (`exact_match`, `retrieval`, `edge_case`).
- **Metadata** — collapsible JSON object. The eval framework doesn't
  read it, but the field is preserved on disk so the developer can
  attach provenance (e.g. `{"source": "production_trace_abc"}`).

## "Save as eval case" — Playground bridge

![Playground combo over existing datasets](screenshots/sprint3-8-save-as-eval.png)

The Playground's **Save as eval case** button now combos over existing
datasets (with a `+ New` escape hatch), so the inner-loop iteration in
the Playground feeds the outer-loop curation in the editor without
copy-pasting a name. The same dialog is used by Replay's *Save as
regression test*.

## From captured traces

*In the UI (1.108.0):* **Add to dataset** on a trace page, or on the rows you
tick in the trace list, appends one case per agent run to a dataset you pick or
name. Choose whether the agent's answer is the expected output, or the case is
left for review. See [Add to dataset](index.md#add-to-dataset).

![One trace added for review: it still needs an expected answer](screenshots/1108-eval-loop-03-add-trace-for-review.png)

*In bulk, from code or the CLI:* `Dataset.from_traces(filter="favorites")` or
`fastaiagent eval curate --filter guardrail --out fixme.jsonl`. Each
`agent.<name>` span becomes one case. See
[Trace Curation](../evaluation/curation.md).

Both write the same row: the UI calls `curate_from_traces` with the trace ids.

## The loop

With 1.108.0 the whole loop runs from the UI, and each step has the same result
as its line of code:

1. **Keep a run.** Add a trace to a dataset (`fastaiagent eval curate`).
2. **Score the agent.** Run eval on the dataset (`evaluate(agent.run, …)`).
3. **Read it.** Sort the cases by time or cost; open the failed ones.
4. **Change the agent, run again.** Restart the UI after editing the agent's
   code, press **Run again**, and read Compare
   (`fastaiagent eval compare A B`).

The Agent page's **Evaluation** tab shows where that leaves the agent over time.

## JSONL format

Plain text case:

```json
{"input": "Reply with the word 'hello'.", "expected_output": "hello", "tags": ["smoke"], "metadata": {}}
```

Multimodal case:

```json
{"input": [{"type": "text", "text": "What animal is this?"}, {"type": "image", "path": "images/echo/cat.png"}], "expected_output": "cat"}
```

The editor accepts both `expected` and `expected_output` on read (so
hand-edited spec-format files keep working) and writes
`expected_output` on save (matching the Playground's existing
convention so files written by either tool stay consistent).

## Endpoints

```
GET    /api/datasets                          → DatasetSummary[]
POST   /api/datasets                          → 201 DatasetSummary
GET    /api/datasets/{name}                   → DatasetDetail
DELETE /api/datasets/{name}                   → 204
POST   /api/datasets/{name}/cases             → 201 CaseRow (append)
PUT    /api/datasets/{name}/cases/{index}     → 200 CaseRow (in-place)
DELETE /api/datasets/{name}/cases/{index}     → 204 (re-indexes the rest)
POST   /api/datasets/{name}/import            → ImportResult (multipart)
GET    /api/datasets/{name}/export            → JSONL download
POST   /api/datasets/{name}/images            → 201 ImageUploadResult
GET    /api/datasets/{name}/images/{filename} → image bytes
GET    /api/datasets/{name}/run-eval/options  → agents, scorer catalog, judge models, row features
POST   /api/datasets/{name}/run-eval          → RunEvalResult
POST   /api/datasets/{name}/cases/from-traces → FromTracesResult (1.108.0)
POST   /api/evals/{run_id}/rerun              → RunEvalResult + rerun_of (1.108.0)
```

Adding traces (*1.108.0*):

```json
{"trace_ids": ["07c5b72e…", "df988e46…"], "expected": "output", "create": true}
```

`expected` is `output` (the agent's answer becomes `expected_output`) or
`review` (left empty, the row marked `needs_review`). `create` makes the
dataset when it does not exist; without it a missing dataset is a 404. The
response says how many cases were added, how many need review, and each
skipped trace with its reason:

```json
{"dataset": "support-kept", "added": 1, "needs_review": 0, "total_cases": 4,
 "skipped": [{"trace_id": "df988e46…", "reason": "already in this dataset"}]}
```

`POST /api/evals/{run_id}/rerun` takes no body. It repeats the request a
UI-started run kept in its metadata (`run_request`) and returns the new run. A
run that was not started from the UI is a 409 that says so.

The run-eval body (*1.89.0*):

```json
{
  "agent_name": "support",
  "scorers": [
    "contains",
    {"type": "builtin", "name": "regex_match", "params": {"pattern": "^Order"}},
    {"type": "builtin", "name": "task_completion",
     "model": {"provider": "openai", "model": "gpt-4o-mini"}},
    {"type": "llm_judge", "name": "tone", "criteria": "Polite and brief?",
     "scale": "1-5", "threshold": 0.6,
     "model": {"provider": "openai", "model": "gpt-4o-mini"}}
  ]
}
```

or `{"mode": "echo", "scorers": [...]}` for a dataset check. The specs are
`fastaiagent.eval.scorer_specs`, usable from Python too:
`build_scorer({...})` returns the scorer, validated, without calling a model.
The response adds `kind`, `cases {passed, failed, errored, pass_rate}` and
`checks {passed, failed, errored, skipped, pass_rate}`.

Every endpoint is project-scoped via the standard `AppContext` wiring;
the dataset directory resolves relative to the project's
`.fastaiagent/local.db`, so multi-project setups (Postgres) keep their
cases isolated.

## Integration matrix

| From | Action | Lands in |
|---|---|---|
| Playground | Save as eval case | New row in chosen dataset |
| Replay | Save as regression test | New row in `regression_tests.jsonl`, linked to the rerun's trace |
| Trace detail / trace list | Add to dataset | New row(s) in chosen dataset, linked to the trace |
| Dataset editor | Add case | Same JSONL the eval framework reads |
| Dataset editor | Run eval | New row in `/evals` |
| Eval run (started from the UI) | Run again | New row in `/evals`, then `/evals/compare` on the pair |
| Eval Runs | Compare with… | `/evals/compare` (existing) |

Same observability surface throughout — every editor write is
synchronous and the file is the source of truth.

## Example

The example script
[`examples/53_dataset_editor.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/53_dataset_editor.py)
seeds a dataset with text and image cases and prints the
`/datasets/<name>` URL so you can open the editor against real data.
