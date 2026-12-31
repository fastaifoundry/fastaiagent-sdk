# Local UI

A polished, single-user web UI for traces, eval runs, prompts, guardrail events,
and agents — shipped inside the `fastaiagent` wheel. Runs on your laptop, reads
from `./.fastaiagent/local.db`, nothing leaves the machine.

!!! tip "Your project, your UI"
    Zero Docker. Zero Postgres. Zero cloud account.
    `pip install 'fastaiagent[ui]'`, run `fastaiagent ui`, done.

## Install

The UI's web stack (FastAPI, uvicorn, aiosqlite, bcrypt, itsdangerous) lives
behind an optional extra so non-UI users don't pay for it.

```bash
pip install 'fastaiagent[ui]'
```

## First run

```bash
fastaiagent ui
```

First launch prompts for a username and password, saves a bcrypt-hashed
credential to `./.fastaiagent/auth.json`, and opens your browser on
`http://127.0.0.1:7842`.

```text
FastAIAgent Local UI — first run
Set a username: upendra
Set a password: ***
Confirm password: ***
✓ Credentials saved to ./.fastaiagent/auth.json
Starting UI on http://127.0.0.1:7842
Opening browser...
```

![Login page](screenshots/12-login.png)

## Flags

| Flag | Default | Effect |
|------|---------|--------|
| `--host` | `127.0.0.1` | Bind address. Keep on loopback unless you really need LAN access. |
| `--port` | `7842` | Pick anything you like. |
| `--no-auth` | off | Skip login entirely. Intended for throwaway containers, not everyday use. |
| `--no-open` | off | Don't launch the browser. |
| `--db PATH` | `./.fastaiagent/local.db` | Override the local DB path. Also settable via `FASTAIAGENT_LOCAL_DB`. Since 1.89.0 it binds the **whole process**: the tracer, checkpointers and every other store use `PATH` too, so a Playground run's trace, a replay rerun and a resumed approval all land where the UI reads. A conflicting `FASTAIAGENT_TRACE_DB_PATH` / `FASTAIAGENT_CHECKPOINT_DB_PATH` is overridden, with a note. |
| `--auth-file PATH` | `./.fastaiagent/auth.json` | Override the credentials file. |
| `--agent SPEC` | none | Register an agent with the server. Repeatable. See below. |
| `--project-name NAME` | none | Show `NAME` in the header. A label only: it does not change which data the UI shows. Without it the header shows no project name. |

### `--agent` — let the UI act on your agents, not just read their traces

Most of the UI reads `local.db`, so it works with no setup at all. Three
features need the *live object*, not its telemetry: resuming an approval,
evaluating a dataset against a real agent, and listing an agent's tools
before it has ever run. `--agent` hands those objects to the server.

```bash
fastaiagent ui --agent app.py:support_agent
fastaiagent ui --agent app.py:support --agent app.py:billing_swarm
fastaiagent ui --agent mypkg.agents:triage        # dotted module form
```

The spec is `path/to/file.py:attr` or `pkg.module:attr` — the same syntax
`fastaiagent eval run` and `fastaiagent agent serve` accept. It resolves to
an `Agent`, `Chain`, `Swarm`, or `Supervisor`.

What it unlocks:

| Without `--agent` | With it |
|---|---|
| **Approvals** show pending interrupts but Approve/Reject returns 503 | Approve/Reject resumes the real run |
| **Run eval** offers only a dataset check (inputs echoed back) | Evaluates the real agent with the scorers you pick, judges included; result reports `mode: "agent"` |
| **Agents** lists only agents that have already run; tools come from the last run's span | Registered agents appear immediately, with their current tools and `replay_class` |

On startup it prints what it loaded:

```
Registered 2 target(s):
  support-bot (agent)
  billing-swarm (swarm)
```

!!! warning "The module is imported, so it executes"
    Anything at module level runs when the UI starts. Guard demo calls with
    `if __name__ == "__main__":`. A target that fails to resolve is reported
    and skipped — the UI still starts — but a module calling `sys.exit()` at
    import time will stop it.

Embedded callers do the same thing directly:

```python
from fastaiagent.ui.server import build_app

app = build_app(runners=[support_agent, billing_swarm])
```

### Forgot password

```bash
fastaiagent ui reset-password
```

Deletes `./.fastaiagent/auth.json`. Next `fastaiagent ui` prompts you to
create new credentials.

---

## Appearance

The UI ships **two complete looks**, switched from the toggle in the top-right
of the header. Both serve the same routes and the same data — the difference is
navigation and styling only.

| | **New** (default) | **Classic** |
|---|---|---|
| Navigation | 80px icon rail; hovering a pillar pops a flyout of its pages | Fixed 240px sidebar, always visible |
| Pillars | Build · Evaluate · Observe · Govern | 7 flat `// SECTION` groups |
| Palette | Indigo, calm slate surfaces | Indigo light / electric-cyan dark |
| Type | IBM Plex Sans + IBM Plex Mono | DM Sans + JetBrains Mono |
| Search | `⌘K` / `Ctrl-K` command palette | — |

The New shell matches the FastAIAgent Enterprise console, so the two products
read as one system. Classic is the original Local UI, kept as an escape hatch.

Your choice persists in `localStorage` under `fastaiagent-ui-skin` and is
applied before first paint, so there is no flash on reload. Theme (light / dark
/ system) is an independent axis — every combination of skin and theme works.

!!! note "Switching reloads the page"
    Changing skin swaps the whole app shell, so the toggle persists the choice
    and reloads. Nothing is lost — the UI reads from `local.db` on every view.

## Tour

Screenshots below are captured from a real running instance against the
seeded snapshot DB — they stay in sync with the code via
`scripts/capture-ui-screenshots.sh`. They show the **New** shell.

### Home

Home leads with **what needs attention**, not with what exists. A ranked strip
calls out failed or interrupted executions, failing traces (naming the agents
behind them), runs blocked waiting on a human approval, an eval **cases**
pass rate below 70%, and gated eval runs that failed or were invalid — each
one linking to the page that owns the fix.

The eval headline (*1.89.0*) is the **cases** pass rate of the latest run per
dataset over the last 7 days. Dataset checks (the echo agent), AutoLLM
candidate runs and **invalid** runs (an outage: the gate could not judge them)
are left out and counted beside it ("N datasets · X counted, Y left out"); an
invalid run shows up in the "gated eval runs failed or were invalid" item
instead, so an outage never reads as a quality drop. It used to average the checks rate of every run, so one echo
check at 0% could drag the headline under the warning line.

When nothing is wrong it collapses to a single line, so an all-clear takes one
glance rather than six.

Below that: the counts you'd expect (traces and failures in the last 24 hours,
eval runs and average pass rate over 7 days, pending approvals, failed
executions), the most recent traces and eval runs, plus the agents appearing in
recent failures and any prompt versions committed in the last week.

![Home overview](screenshots/01-overview.png)

### Traces

Compact, monospace-numeric list with filters on top: search across
name/input/output, time-range pills (15m / 1h / 24h / 7d / All), status
selector, **runner-type pill (Agent / Chain / Swarm / Supervisor)**, agent
name, and thread id. Every row carries a **Workflow** badge that tells you
at a glance whether the trace was a single agent or a multi-agent
orchestration. Per-row copy-trace-id, favorite, and delete buttons. Click
any row to open the detail view; multi-select + bulk delete available
from a sticky toolbar. Deleting a trace also deletes its images and files
(since 1.115.0), notes, favorite and guardrail events from this machine, and its
text can no longer be read in the `local.db` file either
([what is erased](../security.md#deleted-text-is-erased-from-the-file)). A copy
already sent to a control plane stays there.

![Traces list](screenshots/02-traces.png)

#### How workflows are traced

`Agent.arun()` emits an `agent.<name>` root span. When you run a
**Chain**, **Swarm**, or **Supervisor**, the SDK wraps the whole run in
one `chain.<name>` / `swarm.<name>` / `supervisor.<name>` root span, and
every child agent + LLM call nests beneath it. That means a 3-agent
chain is **one** trace with a tree, not three orphan agent traces — and
the Workflow badge shows you which kind of runner it was.

!!! warning "The list names a trace by its **root** span (1.68.0)"
    Until 1.68.0 the traces list and the Home page named a trace by the
    lexicographically smallest span name in it, not its root. Because `agent.*`
    and `chain.*` both sort ahead of `supervisor.*` and `swarm.*`, that was most
    multi-agent traces: a swarm whose spans were `swarm.pair` and `agent.alpha`
    listed as **`agent.alpha`**. It now lists as **`swarm.pair`**.

    So a trace you knew by a child agent's name is now under its runner's name.
    Any saved filter, bookmark or screenshot that referred to a swarm or
    supervisor run by a child agent is stale.

Everything the SDK does is traced as a span in that tree:

| Span name | Emitted by | Notable attributes |
|---|---|---|
| `agent.<name>` | `Agent.arun()` | `agent.name`, `agent.input`, `agent.output`, `agent.tokens_used` (whole run, every turn — see [`AgentResult`](../agents/index.md#agentresult)), `agent.latency_ms`, `agent.llm.*` |
| `chain.<name>` / `swarm.<name>` / `supervisor.<name>` | `Chain.execute()` / `Swarm.arun()` / `Supervisor.arun()` | `fastaiagent.runner.type`, `chain.node_count`, `swarm.entrypoint`, and — on a streamed run — `swarm.tokens_used` / `supervisor.tokens_used` |
| `llm.<provider>.<model>` | `LLMClient.complete()` | `gen_ai.request.*`, `gen_ai.usage.*`, `gen_ai.response.*` |
| `tool.<name>` | every `@tool` / `FunctionTool.aexecute` | `tool.name`, `tool.args`, `tool.status`, `tool.result`, `tool.error` |
| `retrieval.<kb_name>` | `LocalKB.search()` / `PlatformKB.search()` | `retrieval.kb_name`, `retrieval.kb_id` (PlatformKB only; ungated), `retrieval.backend`, `retrieval.search_type`, `retrieval.query`, `retrieval.top_k`, `retrieval.result_count`, `retrieval.latency_ms`, `retrieval.doc_ids` |

The Inspector's **Input** tab surfaces whichever of `*.input` / `tool.args` /
`retrieval.query` is present on the selected span; **Output** surfaces
`*.output` / `tool.result` / `retrieval.doc_ids` / `gen_ai.response.*`.
Payload-bearing attributes (messages, queries, doc ids) respect
`FASTAIAGENT_TRACE_PAYLOADS=0` if you want structural-only tracing.

#### When the first step is not saved

A step is saved when it ends, and the root ends last. So the root is missing when
the program was stopped part-way (a crash, an out-of-memory kill, a stopped
container), and while a run is still going. It is also missing when your app has
its own OpenTelemetry request tracing: the run then starts inside your app's span,
which `local.db` does not hold.

Such a trace is read from its **top steps**, the ones whose parent is not saved
(1.115.0):

- The trace page shows all of them, one below the other.
- The name is the first one's. The status is ERROR if any of them failed.
- **Start not saved** (grey) stands in place of a green OK when the top steps are
  not whole agent, chain, swarm or supervisor runs. It is what a killed run looks
  like. A model call or a search your app made by itself inside its own request
  looks the same, so the label only says what is certain.
- `status=OK` and `status=ERROR` both leave a **Start not saved** trace out.
  Analytics counts it, without a duration.

A chain killed after one agent finished, and before the next one's first model
call ended, still shows OK: the finished agent is all that was saved.

Before 1.115.0 only the first of these steps was shown, a run that failed inside
your app's own request showed OK and was missing from the failing count and from
Analytics, and `traces purge --older-than-days` never deleted any of them.

### Trace detail

Summary bar across the top with trace id, agent, duration, span count,
tokens, cost, and status pill. A cost with "≥" is at least that much: a model
call in the trace [has no known price](cost-tracking.md#where-a-cost-belongs-1890).
The left pane is a Gantt-style span tree —
icons and colors per span type (agent / LLM / tool / retrieval / guardrail),
indentation reflects the parent→child relationship, error spans are marked.
The right pane is an inspector with four tabs:

| Tab | Contents |
|---|---|
| **Input** | What went into this step. Picks the input-shaped keys out of span attributes: `gen_ai.request.messages`, `agent.input`, `tool.args`, `retrieval.query`, etc. |
| **Output** | What the step produced. Picks the output-shaped keys: `gen_ai.response.content`, `agent.output`, `tool.result`, `retrieval.doc_ids`, etc. |
| **Attributes** | Everything else — the remaining OpenTelemetry attributes (agent name, model, tokens, cost, runner type, thread id, payload-gated retrieval fields, …). |
| **Events** | OpenTelemetry-level *timestamped occurrences* attached to the span — separate from attributes. See below. |

![Trace detail](screenshots/03-trace-detail.png)

#### Decisions API spans

A call to [OpenAI's Decisions API](../llm/decisions.md) appears as
`llm.<provider>.decisions.<model>` (e.g. `llm.openai.decisions.gpt-6-luna`), right
next to chat spans such as `llm.openai.gpt-5.1`. Its **Attributes** tab carries the
standard OTel GenAI and OpenInference keys, the questions asked, and every
answer with its probabilities. Its cost appears per model under
**Analytics → Cost breakdown**. The
[call-centre walkthrough](../tutorials/decision-routing.md#7-end-to-end-in-the-local-ui)
tours a routed run end to end.

![A Decisions API span in the trace inspector](screenshots/decisions-04-decisions-span.png)

#### About the Events tab

A span's events are a list of `{name, timestamp, attributes}` records.
The dominant case in the fastaiagent SDK is automatic: whenever code
running inside a span raises, OTel's `span.record_exception(exc)`
records an event named `"exception"` carrying three well-known
attributes:

- `exception.type` — e.g. `ValueError`
- `exception.message` — the exception message
- `exception.stacktrace` — the full traceback as a multi-line string

The UI recognizes this shape and renders it as a dedicated exception
card: type in bold red, message on one line, full traceback hidden
behind an expandable **Traceback** disclosure (so the page stays
scannable). A clean happy-path run leaves this tab empty.

Some tracers record no exception and write the reason only as the span's status
text, OpenInference's for the OpenAI Agents SDK for example. Since 1.115.0 the
inspector shows that text in red above the tabs.

Custom `span.add_event(name, attributes)` calls — or events from other
OpenTelemetry auto-instrumentation — render with a generic name row
plus a collapsible JSON attributes viewer.

#### Add to dataset

*New in 1.108.0.* **Add to dataset** on a trace page turns that run into an
eval case. On the trace list, tick several rows and the same button in the
selection bar adds them all. Pick a dataset or name a new one, then choose what
the case expects:

- **Use the agent's answer**: for a run you checked and want to keep working.
  The answer becomes `expected_output`. A run with no answer is skipped.
- **Leave it empty for review**: for a run that went wrong. `expected_output`
  stays empty, the row is marked `needs_review`, and the answer is kept beside
  it as `actual_output` so you can write the right one in the dataset editor.
  Until you do, scorers that need an expected answer report **n/a** for that
  case rather than a verdict.

![Three selected traces going into a new dataset](screenshots/1108-eval-loop-01-add-traces-dialog.png)

The dialog stays open to say what happened: how many cases were added, and for
each trace that was not, why (`already in this dataset`, `trace not found`,
`no agent run in this trace`).

![The result: three cases added, with a link to the dataset](screenshots/1108-eval-loop-02-add-traces-result.png)

The rows are the ones [`fastaiagent eval curate`](../evaluation/curation.md)
writes: the button calls the same `curate_from_traces` code with the trace ids,
so each case keeps its `source_trace_id` and the CLI and the UI cannot drift.

### Agent Replay

The same span tree as Trace Detail, but with a **Fork here** button in the
header. Pick a span on the tree, open the fork dialog.

![Agent Replay](screenshots/04-agent-replay.png)

The fork dialog has four tabs for the four kinds of modification:

- **Prompt** — override the system prompt, for the whole rerun.
- **Input** — provide a new input JSON for the run.
- **Tools** — Block, Stub or Live for each of the agent's tools (below).
- **LLM params** — change temperature / max tokens.

The agent reruns from the top. The span you forked at is kept on the rerun as a
label, and the comparison covers every step whichever span you picked.

It also sets how the rerun calls the model (**live**, **recorded** or
**deterministic**, and in recorded mode whether running out of recorded turns
is an error), and what it does with each of the agent's tools (1.89.0):

- **Block** *(default)*: the tool is not run. The model gets an error result
  that names the tool.
- **Stub**: the tool returns the value you type.
- **Live**: the tool really runs. That is possible only when the UI process
  has its function, or for a REST or MCP tool whose endpoint is in the trace.
  The function is the tool of the agent registered with `--agent` under the
  trace's agent name; with no such agent, a tool in the process's registry
  whose description and parameters match the recorded tool (1.115.0: before,
  any runner's tool of that name was offered, and the rerun ran the registry's
  last one, so one agent's rerun could run another agent's tool). A REST tool
  whose credentials were redacted from the trace cannot run live: its call
  could not authenticate.

Each tool shows its `replay_class`. See
[Replay guarantees](../replay/guarantees.md#tools-a-rerun-runs-only-what-you-supply).

When the original run had middleware (`RedactPII`, `ToolBudget`, …) the
registered agent of the same name supplies its own. With no such agent the
dialog says so and offers **Rerun without middleware**; unticked, the rerun is
refused (1.115.0). A trace records middleware names, not middleware.

A guardrail written as a Python function (`fn=`) works the same way (1.115.0):
the function comes from the registered agent's guardrail of the same name and
position, and everything else about the guardrail stays as recorded. With no
such agent the check cannot run, so it blocks the rerun and the message says so.

A rerun that fails says why (1.115.0; before, it said "Internal Server
Error"): which guardrail blocked it, or what the model provider answered.
`FASTAIAGENT_UI_PROVIDER_ERRORS=redacted` hides the provider's answer here too
and writes it to the UI's log.

![Fork dialog](screenshots/05-replay-fork-dialog.png)

After rerun completes, a side-by-side comparison panel appears below with
the original vs. new output and a step-by-step comparison of both traces,
highlighting where they diverged. Tool calls whose outcome changed are
listed with what the rerun did with each tool. A rerun that blocked a tool
call says so: its answer does not show that call's effect.

![A recorded rerun with refund_order blocked: the tool chip, the blocked-call warning, the local-only note and the outputs side by side](screenshots/189-replay-05-rerun-blocked.png)

A rerun's trace is marked `fastaiagent.source = "replay"`. It is **not
exported** and **not counted** in Analytics, Overview or Agents, and its Trace
Detail page links back to the trace it replays. A **Save as regression test**
button appends the case to `.fastaiagent/datasets/regression_tests.jsonl`
(the directory the Datasets page reads) so `evaluate()` can pick it up. The
case records the failing trace as `source_trace_id` and the rerun that fixed it
as `trace_id` / `fixed_trace_id` (*1.107.0*; the button used to leave the
rerun's id empty).

### Eval runs

Every number on these pages reads **cases first, checks second** (*1.89.0*):
a case is one dataset row and passes only when every check that applied to it
passed; a check is one scorer's verdict on one case. A check that **could not
run** (errored: a judge outage, a scorer that raised) or **does not apply**
(n/a: no expected output, no expected trajectory) is shown beside the rates,
never inside them. See
[Four outcomes, cases and checks](../evaluation/concepts.md#four-outcomes-cases-and-checks).

A quality trend chart at the top: one line per dataset (or per pytest run
name), the cases pass rate over time, with the checks rate and gate outcome in
the tooltip. Dataset checks and AutoLLM candidate runs are left out (a toggle
brings them back), and an invalid run leaves a gap rather than a dip. Below it, the runs table: cases pass rate (checks rate on
hover), errored cases, gate badge, git branch, **agent cost**, avg latency and
started-ago. Filter by kind (All / Evals / Pytest / UI / AutoLLM / Dataset
checks), by gate outcome or by name; filters live in the URL, and the list
pages.

![Eval runs](screenshots/24-evals-list.png)

Click a run to see per-case results. The headline tiles:

| Tile | Shows |
|---|---|
| **Cases passed** | the cases rate, and passed / judged cases |
| **Failed** / **Errored** | failed cases, and cases that could not be judged (agent error, a scorer that could not run, or nothing applied) |
| **Checks** | e.g. `16/20 · 4 n/a · 1 errored`: the rate `--eval-fail-under overall.pass_rate` gates |
| **Agent cost** / **Eval cost** | the agent's calls, and the judges' calls, kept apart. "—" when not traced; "partial" when a call could not be priced |
| **Started** | with the run's duration and average case latency |

**Scorer chips** carry pass / total plus errored and n/a counts. A banner marks
a **dataset check** (an echo run: not a model evaluation), and a run stored
before 1.89.0, whose stored rate counted errored and skipped checks as
failures. When the run was gated, the **Agent CI** panel shows the gate
outcome, each threshold with its actual value, errored cases against the
allowed rate, why a run was invalid, the baseline with a compare link, and the
git commit and branch. A **Scorer configuration** card lists each scorer's
settings (a judge's criteria, scale, threshold, provider and model; never a
key), and a **Hardening** card shows a saved `harden()` report.

![A live gpt-4o-mini run: 5/5 cases, checks 9/9 · 1 n/a, agent and eval cost priced, contains 4/4 · 1 n/a, and the Agent CI gate with its threshold](screenshots/189-eval-02-run-cases-first.png)

![The same agent with a judge model that does not exist: every case errored, helpfulness 0/0 · 5 errored, and the gate INVALID with the reason](screenshots/189-eval-04-judge-outage-invalid.png)

Each case row expands to show the input, a side-by-side **expected vs actual**
diff (an "Identical" panel when they match), images and PDFs as thumbnails,
and a **verdict table**: per scorer, its outcome, its score (none for errored
or n/a), the full reason, and a link to the judges' trace for that case.
Trajectory scorers show the expected and actual tool lists. **Trace** and
**Replay** buttons open the case's agent trace.

![Eval run detail](screenshots/25-eval-detail.png)

The card also lists the **tools the agent called** with what each returned (*1.114.0*), so you can
tell a fact the agent looked up from one it made up, or says that it called none. When the trace is
gone, or its content was not recorded, the card shows neither.

##### Runs with repeats

*1.114.0.* For a run made with [`repeats=N`](../evaluation/repeated-runs.md), the page lists one line
per dataset row with how many of its runs passed, and a **Passed every run** tile. Open a row to see
each run.

![A repeated run: one line per question, from 5 of 5 runs passed to 0 of 5](screenshots/1114-eval-repeats.png)

##### Label a reply

*1.114.0.* Open a case and mark it **Right** or **Wrong**, with a note if you like. Nothing else asks
you to: a run without labels looks as it did before. Once a run has labels, the page shows how
often its judges agree with you, with the wrong replies they passed and the right ones they failed
counted apart. The same labels check any other judge from code, see
[Label replies in the Local UI](../evaluation/llm-judge.md#label-replies-in-the-local-ui).

Labels are kept in `local.db` on your machine and never sent to a plane. A case whose agent run
errored has no reply to label.

![An open case: the reply, the tool it called, the judge's verdict and the Right / Wrong buttons](screenshots/1114-eval-label.png)

#### Compare two runs

From any run detail page, click **Compare with…** (or visit
`/evals/compare` directly) to pick two runs and see what changed.

The compare page puts every case in one bucket:

- **Regressed** — passed in A, failed in B. Red card.
- **Improved** — failed in A, passed in B. Green card.
- **Unchanged pass** / **Unchanged fail** — counted but not expanded,
  so the page stays focused on what actually changed.
- **Errored** (*1.89.0*) — a pair where either side could not be judged, with
  which side; neither a regression nor an improvement.
- **Unmatched** (*1.89.0*) — cases only in the baseline or only in the
  current run. Both used to be dropped without a word.
- **Score drift** (*1.89.0*) — same outcome, but a scorer's score moved by
  0.1 or more.
- **Within run-to-run variation** (*1.114.0*) — only for runs with repeats, where
  the page compares dataset rows instead of single cases: the row's pass rate
  moved, but no more than an unchanged agent's does. See
  [Comparing two repeated runs](../evaluation/repeated-runs.md#comparing-two-repeated-runs).

The header shows the deltas for the cases rate, the checks rate, agent cost
and eval cost, and warns when one run was stored before 1.89.0, whose checks
rate is not like for like.

Each regressed / improved case renders as a `CaseDiffCard` with two
side-by-side diffs: **expected vs actual (B)** on top, and **actual
(A) vs actual (B)** below so you can see exactly how the output
drifted between runs. In the verdict table, the row of a scorer whose
verdict flipped between A and B is tinted and labelled **changed**.
Header stats show pass-rate delta and cost delta. The two runs need not
share a dataset: cases are matched by position, then by input.

Cases are matched between the two runs by `ordinal` (a case's position
in the dataset) when both runs hold the same input there, and by `input`
equality otherwise — so a dataset with reordered cases still aligns
correctly. The same matching drives `fastaiagent eval compare` and the
pytest `--eval-baseline` gate. (Before 1.87.0, `evaluate()` stored the
order its concurrent cases *finished* in, and a comparison could pair two
different cases; runs stored that way now pair by input.)

![Eval compare](screenshots/26-eval-compare.png)

See [`examples/40_evals_compare.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/40_evals_compare.py)
for an end-to-end before/after demo you can run against your own
`OPENAI_API_KEY`. It prints the exact `/evals/compare?a=…&b=…` URL
when it's done.

#### What each case took and cost

*New in 1.108.0.* The case table has a **Time** and a **Cost** column, read
from the case's own trace the way the run's totals are. Click a header to sort:
highest first, then lowest first, then back to dataset order. A case with no
trace (it errored before one started, or the trace was deleted) shows `—` and
sorts last. `≥` before a cost means a model call in that trace could not be
priced, so the figure is a lower bound; hover for the token count.

![The case table sorted by time, slowest first](screenshots/1108-eval-loop-04-run-time-and-cost.png)

#### Run again

*New in 1.108.0.* A run started from the UI keeps the request that produced it,
so its page has a **Run again** button: the same dataset file as it is now, the
same registered agent, the same scorers. When it finishes you land on Compare
with the earlier run as A and the new one as B. The new run's page links back
to the run it repeats.

Two things to know:

- The UI runs the agent **as it was loaded** when `fastaiagent ui --agent …`
  started. After editing the agent's code, restart the UI, then press Run
  again. Compare tells you when both runs used the same agent definition
  (prompt, model and tool list).
- A run started from code, `fastaiagent eval run` or pytest has no button: its
  scorers and its agent live in that code, so run it again there.

![Compare after Run again: both runs used the same agent definition](screenshots/1108-eval-loop-05-run-again-compare.png)

Compare also warns when the two runs were **not asked the same thing**: cases
that are in one run only, and (*1.108.0*) matched cases whose expected answer
was edited between the runs. Both make the rates not like for like.

![Compare warning that a matched case has a different expected answer](screenshots/1108-eval-loop-06-compare-dataset-changed.png)

### Prompts

Registry browser — list every prompt with latest version, total versions,
and the number of traces that used it. Click to edit.

![Prompts list](screenshots/08-prompts.png)

The editor lists versions on the left, with the template on the right
(auto-detected `{{variable}}` placeholders shown in the header). Save
creates a new version; the lineage panel below lists every trace and eval
run using this prompt.

Since 1.89.0 the editor:

- **Edits the stored template.** `{{@fragment}}` references stay as written and
  are listed under the template, so a later fragment edit still reaches the
  saved version. Before, it edited the resolved text and froze each fragment
  into a copy on save.
- **Keeps metadata.** A new version inherits the metadata of the version you
  edited. Before, every save wrote empty metadata.
- **Labels its versions `ui`** in the versions list, where code-registered
  versions say `code`.

The REST API matches: every prompt endpoint returns `template` (resolved),
`template_raw`, `fragments`, `variables` (a list) and `metadata`, and
`PUT /api/prompts/{slug}` takes `base_version`. An omitted `metadata` inherits
from that version, and `metadata: {}` clears it.

When the registry lives outside the current project folder the editor is
disabled and a banner explains why (the rule is "UI mutates only what's
clearly local and personal"; external paths are owned by whoever runs that
environment).

![Prompt editor](screenshots/09-prompt-editor.png)

### Playground

`// PROMPT REGISTRY → Playground`. Pick a prompt, fill its variables,
choose a model, click **Run**, watch the response stream back. Edit the
template inline for one-off experiments, attach an image for vision
models, or click **Save as eval case** to append the input/output pair
to a JSONL dataset. Every run emits a trace tagged
`fastaiagent.source = "playground"`. You can open it in Traces, but it is
not exported and not counted in Analytics, Overview or Agents (1.89.0). See
[Prompt Playground](playground.md).

![Prompt Playground](screenshots/sprint2-3-playground-streamed-response.png)

### Agent dependency graph

The **Dependencies** tab on any `/agents/{name}` page shows a structural
"what is this agent made of" view: tools, knowledge bases, prompts,
guardrails, model — all clickable, with click-through to the
dependency's own detail page. For Supervisors, workers appear as
sub-agent subtrees; for Swarms, peers appear as siblings with handoff
edges. See [Agent Dependency Graph](agent-dependencies.md).

![Agent dependency graph](screenshots/sprint2-4-agent-dependency-graph.png)

### Guardrail event detail

Click any row on `/guardrails` (or any guardrail badge in the *Scores*
card on a Trace Detail) to open the event's detail page. Three panels
break down *what the rule judged* (the exact text, since 1.89.0), *which
rule ran and how it was configured* (with the evidence for its type, such as
an LLM judge's prompt and reply), and *what it did to the run* — with a
before/after diff for rewritten payloads. The execution-context
section below shows the surrounding span timeline plus other
guardrails that ran on the same content. **Mark as false positive**
flips a flag stored on the event row that persists across refreshes
and feeds the new `FP: yes / FP: no` filter on the list page. See
[Guardrail Event Detail](guardrail-events.md).

![Guardrail event detail](screenshots/sprint2-7-guardrail-detail-blocked.png)

### Guardrail events

Every guardrail check — name, type, position, outcome pill (passed /
blocked / warned / filtered / re-asked / errored), what it did to the run,
score, agent, message. Rows are recorded whenever tracing is on (1.89.0; it
used to need `FASTAIAGENT_UI_ENABLED` in the agent's process). Filter by rule /
outcome / agent / type / position / time range; passes are hidden by default.
Click the ↗ icon to jump to the parent trace.

In a trace's span tree a guardrail span is coloured by what it did (pass,
warned, rewrote, re-asked, blocked, observe-only, could not run), not by its
OTel status, which is ERROR for any failed verdict, a `warn` included. A trace
is failing when its **root** span failed, in the Traces status filter and on
Home alike.

![Guardrail events](screenshots/10-guardrails.png)

### Workflows

Read-only directory of every **chain, swarm, and supervisor** run by the
SDK. One card per `(runner_type, workflow_name)`, with node count,
runs, success rate, avg latency, avg cost, and last run time. Top-of-page
tabs filter the list by runner type (All / Chains / Swarms / Supervisors).

Click a card to open the workflow's detail page, which drills into the
trace list filtered by `runner_type` + `runner_name` — so you see every
run of that specific chain/swarm/supervisor, nothing else.

The screenshots below are from actual agent runs (via
[`examples/39_workflows_demo.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/39_workflows_demo.py)),
not synthetic fixtures:

![Workflows directory](screenshots/21-workflows.png)

Filter by runner type — swarms only:

![Workflows — swarms](screenshots/23-workflows-swarms.png)

Drill into one workflow to see its per-run trace list:

![Workflow detail](screenshots/22-workflow-detail.png)

#### Topology view

When a runner is registered with `build_app(runners=[chain])`, the
detail page also renders an interactive React Flow topology of nodes and
edges. Conditional edges, HITL gates, swarm handoffs, and supervisor
delegations all get distinct visual treatments. See
[Workflow visualization](workflow-visualization.md) for the full
reference.

#### Multimodal trace rendering

Span input/output tabs render inline image thumbnails and PDF cards
when the message content carries them — no more raw base64 in the JSON.
See [Multimodal traces](multimodal.md) for the full reference and a
screenshot.

#### Checkpoint inspector

The execution detail page (`/executions/{id}`) shows a vertical
timeline of every checkpoint, expandable to reveal `state_snapshot` /
`node_input` / `node_output`, with an automatic state diff between
adjacent expanded rows and an idempotency-cache panel listing the
`@idempotent` results that would be skipped on resume. See
[Checkpoint inspector](checkpoint-inspector.md).

#### Cost tracking

A **// COST BREAKDOWN** section at the bottom of Analytics slices spend
three ways: by model, by agent, or by chain node. See
[Cost tracking](cost-tracking.md).

#### Export trace as JSON

The trace detail page has an **Export** button that opens a dialog with
checkboxes for embedding attachment bytes and checkpoint state. The
same export is available via `fastaiagent export-trace --trace-id <id>
--output <path>` on the CLI. See [Export trace as JSON](export-trace.md).

#### Project scoping

`fastaiagent ui` shows everything in the database it opens, which is the one
in your project's folder by default. When several projects share one
database, embed the server with `build_app(project_id=...)` to show one of
them. See [Project scoping](projects.md).

### Agents

Cards summarizing every agent the SDK has seen: run count, success rate
(color-graded), average latency, average cost, last-run time. Click a card
to see the full trace list filtered to that agent, **plus a Tools section**
showing what's registered, what's been called, and origin-typed chips
(`function`, `kb`, `mcp`, `rest`, `custom`).

![Agents](screenshots/11-agents.png)

#### Tools per agent

Each row on `/agents/:name` shows one tool with:

- **Name + description** — the tool's declared signature.
- **Origin chip** — color-coded by kind:
  `function` (green) for `@tool` / `FunctionTool`,
  `kb` (blue) for `LocalKB.as_tool()`,
  `mcp` (purple) for MCP-backed tools,
  `rest` (amber) for `RESTTool`,
  `custom` (grey) for user-defined `Tool` subclasses,
  `unknown` (red) for hallucinated names the LLM called but weren't
  registered.
- **Calls / success / avg latency / last used** — aggregated from every
  `tool.*` span under an `agent.<name>` span.
- **Status badges** — `unused` when a tool is registered but has never
  been called (suggests dead code), `unregistered` when the LLM has
  called a tool name that wasn't in the agent's `tools=[...]` list
  (suggests a hallucinated tool call — worth a guardrail).

Registered tools come off the most recent agent root span's
`agent.tools` attribute (SDK emits this automatically from
`to_dict()`). Usage data comes from descendant `tool.*` spans. Traces
emitted before 0.9.4 won't have `origin` recorded — those rows render
with the `unknown` chip.

![Agent tools section](screenshots/27-agent-tools.png)

See [`examples/41_agent_tools.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/41_agent_tools.py)
for a runnable demo that registers one tool of each origin, runs the
agent, and points you at the detail page.

#### Evaluation tab

*New in 1.108.0.* The **Evaluation** tab answers "how well does this agent
answer?", which the page's runs, latency and cost do not. It shows the agent's
quality trend (cases pass rate over time, one line per dataset) and its ten
latest eval runs with cases passed, errored cases and the gate verdict. A run
is listed when it names this agent: `evaluate(agent.run, …)` does that on its
own, and so does **Run eval** on a dataset. Dataset checks and AutoLLM
candidate runs are left out, as on the Eval Runs trend.

![The Evaluation tab: quality trend and latest eval runs for one agent](screenshots/1108-eval-loop-07-agent-evaluation-tab.png)

### Analytics

Headline numbers first — traces, success rate, errors and total cost — then
latency **p50 / p95 / p99** on their own row. The p99 matters: a healthy median
routinely hides a slow tail, and an average alone will not show it.

Charts across a configurable window (24h / 7d / 30d):

- **Latency percentiles** — p50 / p95 / p99 over time.
- **Cost over time** — USD spend per bucket.
- **Error rate** — share of traces ending in error.
- **Volume by status** — traces per bucket with failures stacked on top, so a
  bad period is visible at any height. (A single volume line can't distinguish
  a healthy hour from a failing one.)
- **Top models by cost** — direct-labelled, largest first.
- **Token split** — prompt vs completion across all models.

Below: top-5 slowest and top-5 priciest agents, and a per-model / per-agent /
per-node cost breakdown.

!!! note "Costs are estimates"
    Cost figures are derived from recorded token counts and published API
    pricing. Local models (e.g. Ollama) show `$0.00`, and actual billing may
    differ under your provider agreement.

!!! note "Experiments are counted separately (1.89.0)"
    Analytics, Overview and Agents count production runs only. Replay reruns,
    Playground calls and other traces with a non-production
    `fastaiagent.source` are left out, and a note says how many were left out
    and what they cost, by source. The money was really spent, so it is
    reported, not hidden. Turn on **Include experiments** to count them in.
    Traces lists everything, with a source badge; **Hide experiments**
    filters them out. See
    [Tracing → provenance](../tracing/index.md#where-a-trace-came-from-provenance).

![Analytics](screenshots/13-analytics.png)

![Analytics with one replay rerun left out: "Excludes 1 experiment trace (replay 1)" and the Include experiments toggle](screenshots/189-replay-03-analytics-excludes.png)

### Thread view

Agent runs that share the same `thread.id` span attribute group into a
thread (equivalent to a "session" in Langfuse):

```python
from fastaiagent.trace import trace_context

with trace_context("chat turn") as span:
    span.set_attribute("thread.id", "user_1")
    agent.run("Where is my order?")
```

Open one from the **Thread** column on the Traces list, from the pill on a
Trace Detail summary bar, or by hitting `/threads/<id>` directly.

The page shows the runs of exactly that id. Before 1.115.0 the page of `user_1`
also showed `user-1`, an id with a letter outside English or a quote showed no
runs, and one with a slash did not open.

![Thread view](screenshots/14-thread.png)

### Scores on a trace

The Trace Detail page now shows every score attached to the trace: each
guardrail event (passed / blocked / warned) and every eval case that
pointed at this trace. Click through to the owning eval run.

![Trace scores](screenshots/15-trace-scores.png)

### Knowledge Bases (read-only)

**Sidebar → Knowledge Bases**. Every `LocalKB` collection found under
`./.fastaiagent/kb/` (or `$FASTAIAGENT_KB_DIR`) appears with its document
count, chunk count, size on disk, and last-updated timestamp.

![Knowledge Bases list](screenshots/16-kb-list.png)

Open a collection to get three tabs:

- **Documents** — every ingested source with chunk count and preview; click
  one to see its chunks inline.

  ![KB documents tab](screenshots/17-kb-documents.png)

- **Search playground** — type a query, pick a `top_k`, click **Run**. The
  UI calls the same `kb.search()` you'd use from code and shows ranked
  chunks with similarity scores and metadata. No streaming — one
  request, one set of results, user clicks **Refresh** for more.

  ![KB search playground](screenshots/18-kb-search.png)

- **Lineage** — agents and recent traces that issued `retrieval.<kb>`
  spans, derived from the spans table. Great for answering "who's
  actually hitting this KB and when?"

  ![KB lineage tab](screenshots/19-kb-lineage.png)

The UI never writes to a KB. Adding, deleting, or re-indexing documents
stays in code (`kb.add()`, `kb.delete()`, `kb.clear()`) — the Local UI
is a read-only browser, consistent with the rest of Local tier.

See [KB browser →](kb.md) for the full tour.

---

## Managing disk space

Traces add up. Two ways to clean up:

- **Per-row**: trash icon on any row of `/traces`, with a confirmation
  dialog that lists exactly what will be removed (spans, notes, favorites,
  and linked guardrail events — eval cases are kept with a nulled
  `trace_id`).
- **Bulk**: select checkboxes on the left of `/traces` and click
  **Delete N** in the sticky bulk-action toolbar.

Or at the filesystem level, `rm .fastaiagent/local.db` nukes everything
local and `fastaiagent ui` starts fresh.

---

## Data

Everything lives in a single SQLite file at `./.fastaiagent/local.db`:

| Category | Tables |
|---|---|
| Traces | `spans` |
| Checkpoints | `checkpoints` |
| Prompts | `prompts`, `prompt_versions`, `prompt_aliases`, `prompt_fragments` |
| Evals | `eval_runs`, `eval_cases` |
| Guardrails | `guardrail_events` |
| UI view-state | `trace_notes`, `trace_favorites`, `saved_filters` |

No cloud dependency. No external service. Copy the file, back it up, or
`rm .fastaiagent/local.db` to start fresh.

## Migration from 0.7.x

0.7.x wrote three locations: `.fastaiagent/traces.db`, `.fastaiagent/checkpoints.db`,
and `./.prompts/*.yaml`. 0.8 unifies them into `./.fastaiagent/local.db`.

```bash
fastaiagent migrate
```

Copies spans, checkpoints, prompts, and fragments from the legacy stores
into `local.db`. Legacy files are left in place; delete them once you've
confirmed the report.

- **Each source is imported once.** `local.db` records what it imported, and
  later runs skip it, so spans you delete or prune in `local.db` stay deleted.
  `fastaiagent migrate --force` imports a source again.
- **Imported traces and checkpoints are not queued for a plane.** Connecting
  never pushes this history; publish it deliberately with
  `TraceData.publish()` if you want it there.
- **`fastaiagent traces prune` keeps imported traces**, since no plane confirmed
  them. Before 1.115.0 it deleted them; if it did, `fastaiagent migrate --force`
  imports them again while the old `traces.db` is still there. Traces imported
  by 1.97.0 to 1.114.0 keep their old mark, so prune still deletes those.

`fastaiagent ui` invokes the same import automatically when it finds legacy
files, and is silent once they have been imported.

!!! warning "Changed in 1.79.0"
    Before 1.79.0 the import re-ran on every `fastaiagent ui` start and copied
    back any span you had deleted, and imported rows were marked *unsent*, so
    the next connected run pushed that history to the plane. On the first start
    after upgrading, the import runs one last time (not queued) and is then
    recorded.

## Architecture

The UI is a FastAPI server plus a static React SPA:

```
fastaiagent ui  ──►  FastAPI (uvicorn)  ──►  local.db (SQLite)
                      │                      ▲
                      ▼                      │
                    static/index.html        │ writes
                    + assets/                │
                                            agent runs,
                                            guardrail execs,
                                            evaluate() calls
```

The frontend is a plain React 19 + Vite SPA built at release time and bundled
into the wheel under `fastaiagent/ui/static/`. At runtime, FastAPI serves the
bundle and an `/api/*` REST surface. **There is no WebSocket or live stream** —
every page refreshes on user action via React Query.

Both skins are one bundle, not two builds. Every colour, radius and font is a
CSS custom property, so selecting Classic adds a single `skin-classic` class to
`<html>` and the whole app restyles — no rebuild, no second stylesheet. Only the
app shell (rail vs sidebar) is a separate React component. Fonts for both skins
are self-hosted so the strict CSP needs no external font-CDN allowance.

## Privacy

- Binds to `127.0.0.1` by default — nothing on your LAN can reach it.
- `HttpOnly` + `SameSite=Strict` session cookie.
- No telemetry. No phone-home. No account.
- `--no-auth` is available for throwaway containers but NOT the default.

## Testing

The UI ships with a full test pyramid:

- **Backend (pytest)** — `tests/test_ui_server.py` exercises every REST
  route against a real FastAPI app + real SQLite fixtures + real bcrypt
  auth. `tests/test_ui_events.py`, `tests/test_ui_cli.py`,
  `tests/test_ui_migration.py`, `tests/test_ui_db.py` cover the rest.
- **Frontend unit (Vitest + Testing Library)** — real DOM rendering
  through the Provider stack (`src/test/utils.tsx`). Coverage includes
  format helpers, status badges, pass-rate bar, sidebar routing, traces
  table, span tree interactions, and the login flow. Run them, and the
  frontend lint, from `ui-frontend/`:

  ```bash
  npm test          # vitest — runs in CI on every PR
  npm run lint      # eslint — runs in CI, advisory
  npm run typecheck # tsc
  ```
- **Frontend E2E / screenshots (Playwright)** —
  `ui-frontend/tests/screenshots.spec.ts` drives a real browser against the
  FastAPI server and captures the screenshots shown above. Run it with:

  ```bash
  bash scripts/capture-ui-screenshots.sh
  ```

  The script seeds a snapshot DB, starts the server on `127.0.0.1:7843` in
  `--no-auth` mode, runs every screenshot test, and tears down.

All three layers run against real libraries (real SQLite, real FastAPI,
real browser, real bcrypt) — no mocking of the subject under test.
