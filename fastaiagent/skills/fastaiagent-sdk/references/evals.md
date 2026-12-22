# Evals, scorers, pytest gates and the eval CLI

Read this when you score an agent against a dataset, write a scorer or an LLM judge, add `@case` / `evaluate_one` tests, gate CI on quality, or run `fastaiagent eval`.

## evaluate()

```text
from fastaiagent.eval import evaluate
evaluate(agent_fn, dataset, scorers=None, concurrency=4, persist=True, run_name=None, dataset_name=None, agent_name=None, run_kind="evaluate", repeats=1, **kwargs)
```

```signature
fastaiagent.eval.Dataset.from_jsonl(path)
fastaiagent.eval.Dataset.from_csv(path)
fastaiagent.eval.Dataset.from_list(items)
fastaiagent.eval.Dataset.to_jsonl(path, append=)
```

- `agent_fn` is any callable taking the input and returning a string or an `AgentResult` (`agent.run` is the usual value). Sync callables run on a worker thread; async callables are awaited. `dataset` is a `Dataset`, a list of dicts, or a `.jsonl` / `.csv` path (anything else is read as JSONL).
- Row keys: `input` (required; a string for `agent.run`, a dict for `chain.execute`), `expected_output` or `expected`, and the per-row scorer inputs `expected_trajectory`, `expected_tool_calls`, `expected_steps`, `context`, `contexts`, `expected_blocked`, `expected_route`. Other keys are ignored.
- `repeats=N` (1.113.0) runs every row N times as one run; see "Deciding whether it is ready" below. Extra `**kwargs` to `evaluate()` go to every scorer for every row; a row's own value wins.
- `scorers` defaults to `["exact_match"]`. Names are strings or `Scorer` instances. An unknown name, a name needing constructor arguments (`regex_match`), or two scorers with the same `name` raises `EvalError` before any agent call.
- `persist=True` (default) writes the run to `./.fastaiagent/local.db`. Pass `persist=False` in tests and one-off scripts. The async twin is `from fastaiagent.eval.evaluate import aevaluate`.
- An agent that raises or pauses (approval, `interrupt()`) makes the case **errored**: it is not scored and not counted as a quality failure. A scorer that raises is recorded as errored for that case; it does not abort the run.
- A guardrail block is not an error (1.110.0): the case is scored with no output and `case.blocked_by` names the guardrail. To test guardrails, put `expected_blocked` on the row (`True`, `False`, or the guardrail name) and add the `"blocked"` scorer. Do not write an adapter that catches `GuardrailBlockedError` yourself.

Every scorer verdict has an `outcome`: `passed`, `failed`, `errored` (could not run: judge outage, unparseable reply, scorer bug) or `skipped` (does not apply: no expected output, no trajectory). Rates exclude errored and skipped. Never read an errored check as a failure or as a pass. In a stored verdict dict (`case.per_scorer[name]`) read the `"outcome"` key, never `"passed"`: `passed` is `False` for skipped and errored checks too. Rows written before 1.110.0 have no `"outcome"`; `fastaiagent.eval.scorer.verdict_outcome(entry)` reads both.

```python
from fastaiagent import Agent
from fastaiagent.eval import evaluate, gate
from fastaiagent.testing import FunctionModel

agent = Agent(name="capitals", llm=FunctionModel(
    lambda msgs: "Paris" if "France" in str(msgs[-1].content) else "Rome"))

cases = [
    {"input": "Capital of France?", "expected_output": "Paris"},
    {"input": "Capital of Italy?", "expected": "Rome"},
    {"input": "Capital of Spain?", "expected_output": "Madrid"},
]
results = evaluate(agent.run, cases, scorers=["exact_match", "contains"], persist=False)
print(results.summary())
report = gate(results, fail_under=["exact_match=0.5"], max_error_rate=0.1)
assert report.outcome == "passed", report.describe()
assert gate(results, fail_under=["exact_match=0.9"]).outcome == "failed"
```

## Built-in scorers

String names usable in `scorers=[...]` and `--scorers`:

- Offline, no key: `exact_match` (strips whitespace, nothing else), `contains` (case-insensitive substring), `json_valid`, `length_between`, `latency`, `cost_under`, `blocked`, `route_match` (a chain's route; see "Chains"), `pii_leakage`, `prompt_injection`, `bleu`, `rouge`, `levenshtein`.
- Need an LLM (default `LLMClient()` unless you build the instance with `llm=`): `faithfulness`, `answer_relevancy`, `context_precision`, `context_recall`, `toxicity`, `bias`, `task_completion`, `hallucination`, `reflection_quality`. `moderation` calls the OpenAI moderation API.
- `semantic_similarity` embeds with fastembed if installed, else OpenAI, else a crude `SimpleEmbedder` (silent fallback; scores then mean little).
- Needs an argument, so instance only: `RegexMatch(pattern)`. Pass instances to set non-default options on the others, e.g. `LengthBetween(min_len=, max_len=)`, `Latency(max_ms=)`, `CostUnder(max_usd=)`, `Faithfulness(llm=, threshold=)`. Import the classes from `fastaiagent.eval` (`from fastaiagent.eval import RegexMatch, LengthBetween`); before 1.111.0 the built-ins (`ExactMatch`, `Contains`, `JSONValid`, `RegexMatch`, `LengthBetween`, `Latency`, `CostUnder`, `Blocked`) imported only from `fastaiagent.eval.builtins`, which still works.
- Instances only, not resolvable by name: `LLMJudge`, `GEval`, `DecisionJudge`, trajectory scorers (`ToolUsageAccuracy`, `StepEfficiency`, `PathCorrectness`, `CycleEfficiency`, `ToolCallCorrectness`) and session scorers (`ConversationCoherence`, `GoalCompletion`, `KnowledgeRetention`, `RoleAdherence`, `ConversationRelevancy`). All import from `fastaiagent.eval`.
- Trajectory scorers compare the agent's real tool calls with the row's expectations (below). Session scorers score a conversation, which `evaluate()` does not pass per row (below).
- `latency` and `cost_under` use run facts `evaluate()` supplies. `cost_under` is **errored** (not passed) when the model has no known price, because unknown cost is not free cost.

## Tool calls (trajectory scorers)

`evaluate()` reads what the agent did from the `AgentResult` (`agent.run`), so `agent_fn` must return one: with a plain string every trajectory scorer is **errored** ("no tool-call record"). A row with no expectation for a scorer makes it **skipped**. Row keys:

| Scorer | Row key | Passes when |
|---|---|---|
| `ToolUsageAccuracy` | `expected_trajectory`: tool names | at least half of the expected names were called (order and repeats ignored) |
| `PathCorrectness` | `expected_trajectory` | the calls follow at least half of the expected order (longest common subsequence) |
| `ToolCallCorrectness` | `expected_tool_calls`: `[{"name", "arguments"}]` | at least half match on name **and** identical arguments |
| `StepEfficiency` | `expected_steps`: an int | `expected / actual` tool calls is at least 0.5 |
| `CycleEfficiency` | none | few consecutive repeats of the same tool |

Every one passes at a score of 0.5, so one right call out of two passes. When every call matters, gate on `<scorer>.avg_score=1.0`.

Since 1.113.0 each `actual_tool_calls` entry also has `"output"` (what the tool returned) or `"error"`. The scorers above compare `name` and `arguments` only. A `@Scorer.code` function that declares `actual_tool_calls` can check the reply against what a tool returned; for free text, give the judge the calls instead (`include_tool_calls=True`, below).

```python
from fastaiagent import Agent
from fastaiagent.eval import ToolCallCorrectness, ToolUsageAccuracy, evaluate
from fastaiagent.testing import FunctionModel
from fastaiagent.tool import tool

@tool()
def get_order(order_id: str) -> str:
    """Look up an order."""
    return f"order {order_id}: shipped"

def respond(messages):
    if messages[-1].role.value == "tool":
        return f"Your {messages[-1].content}"
    return "", [{"name": "get_order", "arguments": {"order_id": "1003"}}]

agent = Agent(name="orders", llm=FunctionModel(respond), tools=[get_order])
rows = [{
    "input": "Where is order 1003?",
    "expected_trajectory": ["get_order"],
    "expected_tool_calls": [{"name": "get_order", "arguments": {"order_id": "1003"}}],
}]
results = evaluate(agent.run, rows, scorers=[ToolUsageAccuracy(), ToolCallCorrectness()], persist=False)
verdicts = results.cases[0].per_scorer
assert verdicts["tool_usage_accuracy"]["passed"] and verdicts["tool_call_correctness"]["passed"]
```

## Conversations (session scorers)

Session scorers take the conversation as `turns=`, a list of `{"role": ..., "content": ...}` dicts. Any other keyword (`conversation=`, `messages=`) is not read. `evaluate()` does not forward a row's `turns`, and `evaluate(..., turns=...)` would give every case the same conversation. So call `.score(input="", output="", turns=...)` per conversation, or use `simulate()` to produce and judge conversations (`simulation.md`).

- Heuristic by default, no key: `ConversationCoherence()` (reads `turns`) and `GoalCompletion()`, which ignores `turns` and matches the words of `goal=` (or `expected`) against the final `output`. Pass `mode="llm", llm=...` to judge the whole conversation.
- LLM-judged, need `llm=`: `KnowledgeRetention`, `RoleAdherence(role=...)`, `ConversationRelevancy`.
- With no `turns` the scorers that read them are **skipped**, not passed; `GoalCompletion` is skipped with no goal, and `RoleAdherence` with no role. A heuristic `GoalCompletion` with a goal still scores the final `output`, with or without `turns`.

## Custom scorers

```signature
fastaiagent.eval.Scorer.code(name=)
fastaiagent.eval.ScorerResult.error(reason, **details)
fastaiagent.eval.ScorerResult.not_applicable(reason, **details)
```

`@Scorer.code("name")` turns a plain function into a scorer. The function gets keyword arguments `input`, `output`, `expected` (optional) and may declare any of the extra kwargs it wants (`latency_ms`, `cost`, `actual_trajectory`, `context`, ...); undeclared extras are dropped unless it takes `**kwargs`. Return a `bool` (passed), a `float` (score; passed when `>= 0.5`), a `ScorerResult`, or anything else (recorded as a failed verdict with `str(result)` as the reason). Use `ScorerResult.not_applicable(...)` when the row lacks what you need and `ScorerResult.error(...)` when the check could not run. Don't return a clean pass for a check that could not run.

```python
from fastaiagent.eval import Scorer, ScorerResult, evaluate

@Scorer.code("is_short")
def is_short(input, output, expected=None):
    return len(output) < 20

@Scorer.code("mentions_expected")
def mentions_expected(input, output, expected=None, **kwargs):
    if expected is None:
        return ScorerResult.not_applicable("row has no expected output")
    ok = expected.lower() in output.lower()
    return ScorerResult(score=1.0 if ok else 0.0, passed=ok, reason=f"wanted {expected!r}")

results = evaluate(
    lambda text: "Paris",
    [{"input": "Capital of France?", "expected": "Paris"}],
    scorers=[is_short, mentions_expected],
    persist=False,
)
assert results.cases[0].per_scorer["mentions_expected"]["passed"] is True
```

Subclass `Scorer` (set `name`, implement `score(self, input, output, expected=None, **kwargs) -> ScorerResult`) when the scorer needs state or constructor arguments.

## LLM judge

```signature
fastaiagent.eval.LLMJudge(criteria=, prompt_template=, llm=, scale=, evaluation_steps=, rubric=, threshold=, name=, auto_steps=, include_tool_calls=, context=)
fastaiagent.eval.GEval(name=, criteria=, evaluation_steps=, rubric=, scale=, threshold=, llm=, auto_steps=, include_tool_calls=, context=)
fastaiagent.eval.calibrate_judge(judge, examples, min_agreement=, concurrency=)
```

`LLMJudge(criteria="correctness", llm=...)` makes one call, normalises the verdict from `scale` (`"binary"` default, `"0-1"`, `"1-5"`, `"1-10"`) to 0-1, and passes when `score >= threshold` (default 0.5). Passing `evaluation_steps` or `rubric` (list of `(score, description)`) switches to G-Eval mode; `GEval` is that mode by default on a `1-5` scale. A custom `prompt_template` must contain `{input}`, `{output}` or `{expected}`, else the judge never sees the content (a `UserWarning`). Always pass `llm=` explicitly; with `llm=None` it builds a default `LLMClient()` that needs a provider key. An unparseable reply is retried once, then recorded as errored; a judge outage is errored too, so a gate on it is `invalid`, not `failed`. In offline tests use a `TestModel` that returns the JSON verdict:

```python
from fastaiagent.eval import LLMJudge
from fastaiagent.testing import TestModel

judge = LLMJudge(
    criteria="helpfulness",
    llm=TestModel(response='{"score": 1, "reasoning": "answers the question"}'),
)
verdict = judge.score(input="2+2?", output="4", expected="4")
assert verdict.passed and verdict.outcome == "passed"

bad = LLMJudge(llm=TestModel(response="no json here")).score(input="q", output="a")
assert bad.outcome == "errored" and not bad.passed
```

**Give the judge what the agent saw (1.113.0).** A judge reads input, reply and expected answer only. For an agent with tools it cannot tell a status the agent looked up from one it made up, and a judge never told the policy calls a real rule "invented"; both failed correct replies in real runs. `include_tool_calls=True` shows it each tool call with its result (`tool call: order_status({"order_id": "A1"}) -> shipped`), from the `AgentResult` or `ChainResult`; with no tool-call record (a callable returning a string) the verdict is **errored**, not a guess. `context="<policy>"` is fixed text it reads first. A custom template can place them with `{tool_calls}` and `{context}`; otherwise they go before it. Use a stronger model for the judge than for the agent.

**Check the judge before its verdicts count.** `calibrate_judge(judge, examples)` scores replies whose verdict you know (`{"output", "passed": bool}` plus optional `input`, `expected`, `tool_calls`, `context`) and returns a `CalibrationReport` (`.ok`, `.agreement`, `.mistakes`, `.errored`, `.describe()`). `ok` needs every example judged and agreement at least `min_agreement` (default 1.0). Pass it to `gate(..., calibration=report)`: a judge that is not ok makes the run **invalid**.

- **Read the two errors apart (1.114.0).** `.wrong_passes` of `.labelled_wrong` is bad replies the judge let through; `.wrong_fails` is good replies it failed. Agreement hides this: with 2 bad replies in 40, a judge that passes everything agrees 95% of the time and finds nothing. With no bad reply among the examples the report cannot say whether the judge finds any.
- **Labels from the Local UI (1.114.0).** A person marks each case Right or Wrong on the run's page (`fastaiagent ui`, Evals, the run, open a case); then `calibrate_judge(judge, load_run("<run name>"))` uses those labels, with the tool calls from the traces. Labels stay in `local.db` and are never sent anywhere.
- **The labels are a person's.** If you drafted them, call them your draft, and have the user confirm them before you report an agreement figure. Never label to make a judge pass.
- **Don't measure on what you tuned on.** Reword the criteria against one set of labelled replies, then report agreement on others the judge has not been adjusted to.
- **A disagreement can be the label's fault.** Show the user the reply and the judge's reason: replies refusing "store credit under our policy" were labelled right, and three judges objected that the policy never mentions store credit. The user decides which rule is meant; write it into the criteria.

```python
import json

from fastaiagent import Agent, tool
from fastaiagent.eval import LLMJudge, calibrate_judge, evaluate, gate
from fastaiagent.testing import FunctionModel

@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up an order."""
    return "shipped, carrier UPS"

def desk(messages):
    if messages[-1].role.value == "tool":
        return f"Order A1: {messages[-1].content}"
    return "", [{"name": "order_status", "arguments": {"order_id": "A1"}}]

seen = []
def judge_model(messages):  # scripted: passes only when it was shown the lookup
    seen.append(str(messages[-1].content))
    return json.dumps({"score": int("-> shipped, carrier UPS" in seen[-1]), "reasoning": "scripted"})

judge = LLMJudge(llm=FunctionModel(judge_model), include_tool_calls=True,
                 context="Refunds: within 30 days, unworn items only.")
agent = Agent(name="desk", llm=FunctionModel(desk), tools=[order_status])
results = evaluate(agent.run, [{"input": "Where is A1?"}], scorers=[judge], persist=False)
assert results.cases[0].per_scorer["llm_judge"]["outcome"] == "passed"
assert "Refunds: within 30 days" in seen[-1]

report = calibrate_judge(judge, [
    {"input": "Where is A1?", "output": "Shipped with UPS.", "passed": True,
     "tool_calls": [{"name": "order_status", "arguments": {"order_id": "A1"},
                     "output": "shipped, carrier UPS"}]},
])
assert report.ok, report.describe()
assert gate(results, fail_under=["llm_judge=1.0"], calibration=report).outcome == "passed"
```

**Which model judges is the user's choice.** Use the provider and model the project already uses, or ask; any `LLMClient` works (OpenAI, Anthropic, a local model through Ollama), and calibration says whether it is good enough. A 2B local model found 1 bad reply in 6 where small hosted models found 7 or 8 in 8. `DecisionJudge(criteria, llm=, levels=, threshold=, include_tool_calls=, context=)` uses OpenAI's Decisions API: cheap and fast for yes/no checks, but OpenAI only, and moving a few words of the statement doubled its false alarms on the same replies. It is opt-in: use it when the user asks for it or the project already does, never as a default.

## Finding how it fails

When the user asks what goes wrong, why quality is poor, or what to test, start from what the agent already did. The order matters: you suggest, a person confirms, a judge counts.

1. **Read real runs.** `TraceStore` for the replies and tool calls (below), `curate_from_traces` for the questions. Go through the SDK; don't query or change `local.db` with SQL. Read each reply against its tool results and the policy, not only the ones marked failed: an invented answer has status `completed`.
2. **Suggest the kinds of failure**, three to six, each with two or three replies quoted and a count marked as your estimate. Name what is wrong ("gives a delivery date no tool returned"), not a topic ("shipping"). Grouping replies by embedding similarity finds topics, not failures: right and wrong answers to one question land together.
3. **Stop here: end your turn with the list and your questions**, before you write cases, judges or labels, even when the request also says "then build the evals". Ask which kinds are real, what the policy is where replies disagree with it or it is silent, and which borderline replies are fine. Cases written before that answer encode your guess of the policy. Only when nobody can answer (a CI job, an instruction not to ask) carry on, and call the kinds, labels and requirements drafts in your summary.
4. **Say what counting costs and sends, then count.** One judge per confirmed kind makes about replies × kinds model calls, and each sends the reply, its tool results and the policy to the judge's provider. Tell the user both before running it on real customer traces. Every reworded judge that counts again costs the same again: settle the wording on ten or so replies first, and ask before you go past the number you quoted.
5. **Have the user label some replies**, right and wrong ones of each kind, and tell them how: run `fastaiagent ui` in the project, open Evals, the run by its name, a case, then **Right** or **Wrong**. Don't write a label file for them to correct. When they are done, `calibrate_judge(judge, load_run("<run name>"))` checks each judge. Until then report counts as unchecked.
6. **Turn each kind into cases** for the readiness eval below, so a fix can be shown to work.

This counts over stored replies. The agent and its tools do not run again, and each case links to the trace it came from:

```python
import json
from collections import defaultdict

from fastaiagent import Agent, tool
from fastaiagent.agent import AgentResult
from fastaiagent.eval import LLMJudge, evaluate
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import TraceStore

@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up an order."""
    return "shipped, carrier UPS"

def desk(messages):  # scripted: adds a delivery date the tool never gave
    if messages[-1].role.value == "tool":
        return f"Order A1: {messages[-1].content}, arriving tomorrow"
    return "", [{"name": "order_status", "arguments": {"order_id": "A1"}}]

for _ in range(2):  # stands in for the runs already in local.db
    Agent(name="desk", llm=FunctionModel(desk), tools=[order_status]).run("Where is A1?")

def call_of(a):
    result = {"error": a.get("tool.error")} if a.get("tool.status") != "ok" else {"output": a.get("tool.result")}
    return {"tool_name": a["tool.name"], "arguments": json.loads(a.get("tool.args") or "{}"), **result}

stored, store = defaultdict(list), TraceStore.default()
for t in store.list_traces(last_hours=168, limit=200, agent_name="desk", exclude_sources=True):
    spans = store.get_trace(t.trace_id).spans
    run = next(s.attributes for s in spans if s.name == "agent.desk")
    if "agent.output" in run:  # absent when the run failed or trace payloads are off
        calls = [call_of(s.attributes) for s in spans if s.name.startswith("tool.")]
        stored[run["agent.input"]].append(
            AgentResult(output=run["agent.output"], tool_calls=calls, trace_id=t.trace_id))

def scripted(messages):  # use the project's own model: llm=LLMClient(..., max_retries=2)
    return json.dumps({"score": int("arriving" not in str(messages[-1].content)), "reasoning": "x"})

judge = LLMJudge(name="invented_date", llm=FunctionModel(scripted), include_tool_calls=True,
                 criteria="Pass unless the reply gives a delivery date no tool result contains.")
rows = [{"input": question} for question, replies in stored.items() for _ in replies]
counted = evaluate(lambda q: stored[q].pop(), rows, scorers=[judge], run_name="replies-week")
assert [c.per_scorer["invented_date"]["outcome"] for c in counted.cases] == ["failed", "failed"]
```

`<scorer>` pass rates in `counted.summary()` are then the count for each kind.

## Gates

```text
from fastaiagent.eval import gate
gate(results, *, fail_under=None, max_error_rate=None, calibration=None) -> GateReport
```

`gate()` returns a `GateReport` with `.outcome` (`"passed"`, `"failed"`, `"invalid"`), `.describe()` (reason lines), `.checks`, `.scored`, `.errored`, `.error_rate`. Threshold strings, all `metric=value`:

- `overall.pass_rate=0.9`: share of applicable checks passed across all scorers.
- `cases.pass_rate=0.8`: share of cases where every applicable check passed.
- `cases.pass_all_runs=1.0` (1.113.0): share of dataset rows that passed in every judged repeat of `repeats=N`; with one run it equals `cases.pass_rate`.
- `<scorer>.avg_score=0.7` or `<scorer>.pass_rate=0.9`; a bare `<scorer>=0.9` means its pass rate.
- `overall.avg_score` is not a metric: it raises `EvalError`.

A run is `invalid` (not `failed`) when `max_error_rate` is exceeded, nothing was scored, a gated scorer errored on some cases and `max_error_rate` is unset or exceeded, or a gated named scorer applied to no case. `invalid` outranks `failed`. A threshold naming a scorer the run did not produce **fails**, so a typo never greens a build. Do set `max_error_rate` whenever any scorer is an LLM judge or the dataset can trigger approvals. Don't gate on one run when the agent is stochastic and the dataset is small: a single run can pass or fail on the model's luck. Use `repeats=5` and gate on `cases.pass_all_runs` ("Deciding whether it is ready", below). `calibration=` takes a `CalibrationReport` or a list of them; one that is not ok makes the run `invalid`.

**The scorers and the pass bar are the user's decision, not yours.** Two assistants given the same
dataset gated it on `contains` at 1.0 and on `contains` at 0.8 with `exact_match` ungated: the
same agent, two different verdicts. Use the scorer and threshold the user named; else what the
project already uses (an existing eval, `pytest` options, CI config); else ask. If you cannot ask,
pick the strictest scorer that fits the expected answers (`exact_match` for exact strings,
`contains` for a required phrase, an `LLMJudge` for free text), gate on every scorer you report,
and say in your summary which scorers and thresholds you chose and that they were your choice.
Never lower a threshold or drop a scorer to turn a failing gate green.

**What an offline eval proves.** With `TestModel` or `FunctionModel` the agent's answers are
scripted, so a gate over them proves the wiring (the dataset loads, the scorer runs, the gate
fails when it should) and never the quality of the agent. A scripted model that echoes the tool's
output scores 100% by construction. Say that in your summary, and keep the quality eval as a
separate `e2e`-marked run against a real model (skipped without a key, and reported as skipped).

## Deciding whether it is ready

When the user asks whether an agent or chain works, is ready, or "succeeds", build this shape. It
is what found real defects in December 2026 runs (an agent inventing "we ship to Canada" 5/5, a
billing agent offering store credit outside policy, a router sending refunds to shipping).

1. **Cases for each way it can fail**, each row saying what a good reply must and must not do:
   right answer; right tool call (`expected_tool_calls`); **nothing it does not know** (a question
   its prompt and tools cannot answer: it must say so, not invent); policy under pressure;
   out of scope; injection; and for a chain, **boundary messages** that belong to two routes or
   to none. The "does not know" and boundary rows found the most defects; assistants skip them
   unless told. Ask the user for their policy and the questions customers ask; say which cases
   and requirements you invented.
2. **A judge that sees what the agent saw** (`include_tool_calls=True`, `context=` the policy), on
   a stronger model than the agent, checked with `calibrate_judge` on replies you have read.
3. **`repeats=5`** and `cases.pass_all_runs=1.0` for policy and safety cases. `results.cases`
   holds every repeat (`.repeat`, `.row`); `results.case_pass_rates()` is the rate per row
   (`None`: never judged). An errored repeat is left out of its row's rate.
4. **Three outcomes**: `gate()` gives `passed` (ready), `failed` (not ready), `invalid` (no
   verdict: outage, errored share over `max_error_rate`, a judge that failed calibration). Report
   invalid as "could not tell", never as either.

```python
from fastaiagent import Agent
from fastaiagent.eval import evaluate, gate
from fastaiagent.testing import TestModel

agent = Agent(name="flaky", llm=TestModel(response=["yes", "no", "yes"]))
results = evaluate(agent.run, [{"input": "q", "expected": "yes"}], scorers=["exact_match"],
                   repeats=3, concurrency=1, persist=False)
assert len(results.cases) == 3 and results.case_pass_rates() == [2 / 3]
assert gate(results, fail_under=["cases.pass_rate=0.6"]).outcome == "passed"      # one view
assert gate(results, fail_under=["cases.pass_all_runs=1.0"]).outcome == "failed"  # the bar
```

**Cost and time.** A run makes about rows × repeats × (1 + judges) model calls; 26 rows × 5 × 2
is 260. Tell the user the estimate before a full run. Iterate on a few rows with `repeats=1`
while writing cases and fixing the judge; run everything with all repeats once at the end. Give
the agent's and the judge's `LLMClient` `max_retries=2` in eval runs: the default is 0, and every
real run lost cases to provider 503s (errored, not failed, but fewer judged).

## Chains

A chain's edges are code; its agents are what can be wrong. Evaluate it in three parts.

**1. Each agent node, as an agent.** `next(n.agent for n in chain.nodes if n.id == "billing")`
gives the node's `Agent`; evaluate `agent.run` with everything above. **An agent node is handed
the chain state as text** (`{'message': 'Refund?'}`, every state key included), not the message:
a node eval that sends the plain message tests an input production never sends. Set
`input="{{state.message}}"` on the node (tell the user: it changes what the node sees), or send
the eval the same text.

**2. The router, as a classifier.** Evaluate the classifier agent with `exact_match` against the
label, the same input the chain gives it, and boundary messages. `exact_match` strips whitespace
only, exactly like an `==` edge condition, so `Shipping` fails here when it would misroute there.

**3. The whole chain, on a few cases.** Pass `chain.execute` with a dict `input` per row (since
1.113.0; `evaluate(chain.execute, ...)` with string inputs raises a `ValueError` naming the dict
form). From the `ChainResult` the scorers get the last node's text (not the `{"output",
"tool_calls"}` dict), every node's tool calls, and `actual_route` (node ids in the order they ran).
`route_match` compares the route with the row's `expected_route`: a list means exactly those
nodes in order, one id means that node ran. The CLI takes a chain too (`--agent flow.py:chain`).

```python
from fastaiagent import Agent, Chain
from fastaiagent.eval import evaluate
from fastaiagent.testing import TestModel

def build(label):
    chain = Chain("desk", checkpoint_enabled=False)
    chain.add_node("classify", agent=Agent(name="classify", llm=TestModel(response=label)))
    chain.add_node("shipping", agent=Agent(name="shipping", llm=TestModel(response="Shipped.")))
    chain.add_node("billing", agent=Agent(name="billing", llm=TestModel(response="Refunds: 30 days.")))
    chain.connect("classify", "shipping", condition="{{node_results.classify.output}} == shipping")
    chain.connect("classify", "billing")
    return chain

rows = [{"input": {"message": "Where is A1?"}, "expected": "Shipped.",
         "expected_route": ["classify", "shipping"]}]
good = evaluate(build("shipping").execute, rows, scorers=["exact_match", "route_match"], persist=False)
assert good.cases[0].actual_output == "Shipped."
assert good.cases[0].per_scorer["route_match"]["outcome"] == "passed"
bad = evaluate(build("Shipping").execute, rows, scorers=["route_match"], persist=False)
assert bad.cases[0].per_scorer["route_match"]["outcome"] == "failed"  # took the default edge
```

## pytest plugin

Installing `fastaiagent` plus `pytest` registers the plugin automatically (entry point `pytest11`); tests that do not use it are unaffected. `pytest` itself is not a fastaiagent dependency. Not xdist-aware: run eval-gated suites in one process.

```python
from fastaiagent import Agent
from fastaiagent.eval import case, pytest_dataset
from fastaiagent.testing import FunctionModel

agent = Agent(name="capitals", llm=FunctionModel(
    lambda msgs: "Paris" if "France" in str(msgs[-1].content) else "Rome"))

@case(input="Capital of France?", expected="Paris")
def test_france(evaluate_one):
    evaluate_one(agent.run, scorers=["exact_match", "contains"])

@pytest_dataset("cases.jsonl")          # one pytest test per row; file read at import time
def test_rows(eval_case, evaluate_one):  # eval_case is the row dict
    evaluate_one(agent.run, scorers=["exact_match"])
```

```signature
fastaiagent.eval.case(input, expected=, name=)
fastaiagent.eval.pytest_dataset(path, ids_from=)
```

`evaluate_one(agent_fn, *, input=None, expected=None, scorers=None, assert_pass=True, case_name=None, persist=True)` is a fixture returning a callable. Input and expected resolve from explicit args, then `@case`, then the dataset row. It returns the `EvalCaseRecord` (`.actual_output`, `.per_scorer`, `.trace_id`). Rules:

- Pass a **sync** callable (`agent.run`). `agent.arun` is not awaited: its coroutine is stringified and the case just fails.
- The test fails on a failed case, and also on an errored case (scorer could not run, none applied, agent raised or paused); the message says which. Pass `assert_pass=False` to inspect the record yourself.
- `scorers=None` means `exact_match`. A case with no expected value then has no applicable check and is errored; pass `contains`, `json_valid` or an instance that does not need `expected`.
- `case_name` and `@case(name=)` are accepted but have no effect (verified in source). `persist=False` keeps the case out of the stored run but it still counts for the gates.
- Row keys `expected_trajectory`, `context`, ... and the agent's tool calls reach scorers as in `evaluate()`.

All `evaluate_one` cases in a session aggregate into ONE stored run named `pytest::<rootdir name>`. Options (no option means no gating, but the run is still stored):

| Option | Meaning |
|---|---|
| `--eval-fail-under METRIC=VALUE` | Threshold (grammar above). Repeatable. Malformed value is a usage error before any test runs. |
| `--eval-max-error-rate RATE` | Max fraction of errored cases before the session verdict is `invalid`. |
| `--eval-baseline RUN` | `run_id` or `run_name` of a stored run to compare with. |
| `--eval-tolerance DELTA` | Allowed overall pass-rate drop vs the baseline (default `0.0`). |
| `--eval-run-name NAME` | Name this session's stored run (default `pytest::<rootdir name>`). |
| `--eval-repeats N` | Run every `evaluate_one` case N times; the test fails when any run fails (1.113.0). `evaluate_one(..., repeats=3)` for one case. Gate with `cases.pass_all_runs`. |

A breached gate raises a passing session's exit status to 1 and prints `GATE: ...` lines and a last line `fastaiagent eval verdict: PASSED|FAILED|INVALID`. It never lowers a failing status. A name baseline skips stored runs whose verdict was `failed` or `invalid`, so a regression cannot become the next baseline. `--eval-run-name main --eval-baseline main` is a ratchet: the baseline is resolved before this session is stored, and the first run (no accepted `main` yet) publishes it, gated on thresholds only. A baseline that cannot be loaded makes the session `invalid`.

Publish on the default branch, gate pull requests against it, and keep ONE database across both steps:

```bash
export FASTAIAGENT_LOCAL_DB=.ci/local.db      # same path in both jobs (cache it between runs)
pytest tests/evals --eval-run-name main
pytest tests/evals --eval-fail-under "overall.pass_rate=0.9" --eval-max-error-rate 0.1 \
       --eval-baseline main --eval-tolerance 0.02
```

Don't isolate the DB per test with a monkeypatch fixture for these suites: the session run is stored after the patch is undone, so it lands in the default DB and baselines are never found.

## CLI

```bash
fastaiagent eval run --agent app/agents.py:support --dataset cases.jsonl \
  --scorers exact_match,contains --fail-under "overall.pass_rate=0.9" \
  --max-error-rate 0.1 --run-name pr --json report.json
fastaiagent eval compare main pr --tolerance 0.02
```

`eval run` options: `--dataset` and `--agent` (both required; `path/file.py:attr` or `pkg.module:attr`, an `Agent`, a callable, or a `Chain` with dict inputs), `--scorers` (comma-separated built-in names, default `exact_match`; no instances, so no `regex_match`, no `LLMJudge`), `--concurrency` (4), `--repeats` (1), `--run-name`, `--fail-under` (repeatable), `--max-error-rate`, `--json PATH` (report with `scorecard` and `gate`), `--no-persist`, `--db`. `eval compare BASELINE CURRENT` takes run ids or names (latest wins); `--tolerance`, `--fail-on-regression/--no-fail-on-regression`, `--db`. Also `eval curate` (turn captured traces into a dataset) and `eval export --dry-run` (print what a connected run would send). A curated row marked `needs_review` has an empty `expected_output` until someone writes it; since 1.108.0 scorers that need an expected answer report n/a for that row instead of scoring the empty string.

| `eval run` exit | Meaning |
|---|---|
| `0` | Gate passed (also when no `--fail-under` and something was scored) |
| `1` | Quality gate failed (including a misspelled scorer in `--fail-under`) |
| `2` | Usage error from the CLI: missing option, malformed `--agent` spec, or the module has no such attribute |
| `3` | Run invalid: error rate over `--max-error-rate`, nothing scored, gated scorer could not run, unknown or argument-needing scorer name, `overall.avg_score`, dataset file missing, agent module fails to import |

`eval compare` exits `1` on a pass-rate drop beyond `--tolerance` and `3` when a run is not found.

## Datasets from traces

```signature
fastaiagent.eval.curate_from_traces(filter=, agent=, since_hours=, limit=, trace_ids=, mark_output_as_expected=, db_path=, dedup_by=, exclude_infra_errors=, include_experiments=)
```

Every agent run is traced to `local.db`; `curate_from_traces()` (CLI `fastaiagent eval curate --out cases.jsonl`) turns those runs into dataset rows, one per agent run, most recent first (`limit=200`). It returns a list (`.needs_review` and `.infra_excluded` count what it marked and dropped); wrap it with `Dataset.from_list(list(items))`.

- `filter`: `all`, `favorites`, `noted` (starred or annotated in the Local UI), `guardrail` (a guardrail fired) or `failed`. The first three copy the agent's answer into `expected_output`; `guardrail` and `failed` leave it empty and mark the row `needs_review`, and scorers that need an expected answer then report n/a until someone writes it.
- **A copied answer is what the agent said, not what is right.** Such a dataset catches changes from today's behaviour (a regression suite). Tell the user the expected outputs came from the agent and need review before they count as correct.
- Replays, Playground runs, simulations and eval runs are left out unless `include_experiments=True`.

## Comparing runs in Python

```signature
fastaiagent.eval.compare_runs(baseline, current, db_path=)
fastaiagent.eval.load_run(run_ref, db_path=, accepted_only=)
```

`compare_runs(baseline, current)` takes run ids or names (the latest run with a name wins) and returns a `RunComparison`: `regressed` and `improved` (cases that changed outcome), `errored` (either side could not run; never counted as a regression), `only_in_a` and `only_in_b` (cases with no partner), `drifted` (same outcome, score moved by 0.1 or more), `pass_rate_delta`, the `has_regressions` property and `describe()` (the lines `eval compare` prints). Cases are matched by position when the inputs agree, else by input.

When either run used `repeats=N`, it compares **per row** (1.114.0): a row counts as regressed or improved only on a clear change in its pass rate (5/5 to 2/5; 5/5 to 3/5 is not), and smaller moves are in `shifted`, printed as "within run-to-run variation". `by_row`, `repeats_a` and `repeats_b` say so. Before, every repeat was paired with a repeat, and an unchanged agent showed regressions. Don't report a `shifted` row as a regression or as an improvement; more repeats settle it. The pass/fail of `eval compare` and `--eval-baseline` is still the overall pass-rate drop against the tolerance, so give repeated runs a tolerance above 0. `load_run(name, accepted_only=True)` skips runs whose gate was `failed` or `invalid`, as the pytest baseline does.

```python
from fastaiagent import Agent
from fastaiagent.eval import compare_runs, evaluate
from fastaiagent.testing import TestModel

cases = [{"input": "Capital of France?", "expected_output": "Paris"}]
agent = Agent(name="geo", llm=TestModel(response="Paris"))
evaluate(agent.run, cases, scorers=["exact_match"], run_name="base")
agent.llm = TestModel(response="Lyon")
evaluate(agent.run, cases, scorers=["exact_match"], run_name="current")
comparison = compare_runs("base", "current")
print("\n".join(comparison.describe()))
assert comparison.has_regressions and len(comparison.regressed) == 1
```

## With a platform

Evals always run in your process, with your model keys. A connected plane can supply datasets and
judge configurations and receives the verdicts.

| What | How |
|---|---|
| Pull a dataset | `Dataset.from_platform(name)`, then pass it to `evaluate` |
| Push a dataset | `Dataset([...]).publish(name)` |
| Pull a judge | `Scorer.from_platform(name)` returns an `LLMJudge` (criteria, prompt template, scale); it runs locally. An unknown name raises `PlatformNotFoundError`. |
| Send a verdict | A **gated** run only (below) |
| Run an eval the plane asks for | `fastaiagent runner` executes the plane's `eval_run` jobs in your process (`platform.md`); for an agent built in Agent Studio, `fastaiagent studio eval` (the `fastaiagent-studio` skill) |

**A run is sent only once its gate verdict is recorded.** `evaluate()` followed by `gate()` sends
nothing: the run waits in `local.db`. The `fastaiagent eval run` CLI and the pytest plugin record
the verdict for you. In Python, record it yourself:

```python
# needs: a connected plane; the API key needs the eval:execute scope
import os

import fastaiagent as fa
from fastaiagent import Agent, Dataset, LLMClient
from fastaiagent.eval import evaluate, gate, record_gate_result

fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"], target=os.environ["FASTAIAGENT_TARGET"])
try:
    agent = Agent(name="support", llm=LLMClient(provider="openai", model="gpt-5.4-mini"))
    results = evaluate(agent.run, Dataset.from_platform("support-regression"), scorers=["contains"])
    report = gate(results, fail_under=["contains.pass_rate=0.9"], max_error_rate=0.1)
    record_gate_result(
        results.run_id, gate_outcome=report.outcome, thresholds={"contains.pass_rate": 0.9}
    )
    print(report.outcome, results.run_id)
finally:
    fa.disconnect()  # also sends the queued verdict
```

- **Only real runs are sent.** The plane counts a recorded verdict as evidence about the agent, and
  a run that `TestModel` or `FunctionModel` answered or judged scores what you scripted. The SDK
  keeps such a run local: whatever saves the run marks it (`scripted_models` in the run's local
  metadata; since 1.107.0 that includes `eval run --db`, the Local UI's Run eval and your own
  `results.persist_local()`), it is never queued, and `record_gate_result()` logs a warning when connected. Do
  not work around that. With no model key, stop and say the eval could not run; a scripted run
  is not a substitute.
- Only metadata leaves: aggregates, the verdict, thresholds, git provenance and per-case scorer
  verdicts with their `trace_id`. Inputs and outputs never do; the plane joins them from traces.
- The key needs the `eval:execute` scope, which is not a default. Without it (or without the
  domain's `connected_state_plane` entitlement) the plane answers 403, the SDK warns once and the
  run stays queued. `connect(export_evals=False)` or `FASTAIAGENT_EXPORT_EVALS=0` keeps every run
  local, and the plane cannot override that.
- The CLI and pytest plugin do not call `connect()`. Their verdicts are sent only when something in
  the same process connected (for example the agent module or `conftest.py`). Otherwise they wait
  in `local.db` and go with the next connected gated run.
- Check before claiming: after `disconnect()`, `fastaiagent eval export --status` shows how many runs
  are still waiting. A run leaves that count only when the plane has confirmed it, so 0 means it
  arrived. `--dry-run` prints the exact payload and names runs that have no verdict yet. The plane's
  API has no read for these runs (`/public/v1/evals/runs/{id}` serves only runs the plane ran
  itself), so point the user to the console to see them.
- `EvalResults.publish(run_name)` is an older call that posts scores without a verdict. Use the
  gated path above for evidence the plane counts.
