# Conversations, hardening and repeated runs

Read this when you test an agent over a whole conversation, generate test scenarios, turn failures into suggested fixes, or need to know whether a pass was luck. Single-turn scoring, scorers and CI gates are in `evals.md`.

## Which tool

| Question | Use |
|---|---|
| Does it give the right answer to each of these inputs? | `evaluate()` over a dataset (`evals.md`) |
| Does it behave over a conversation (asks for details, holds a policy under pressure, stays polite)? | `simulate()` with `Scenario`s |
| What should I test? | `generate_scenarios()`, then review what it wrote |
| One number per metric for a run | `Scorecard` |
| What should change to fix the failures? | `harden()`: suggestions only, nothing is changed |
| Does it pass reliably or by luck? | Repeated `evaluate()` runs and a pass rate per case |

## simulate()

```signature
fastaiagent.Scenario(name, user, success_criteria, failure_criteria=, max_turns=)
fastaiagent.SimulatedUser(persona=, script=, llm=)
fastaiagent.simulate(scenarios, agent, judge=, concurrency=, persist=, run_name=)
```

A simulated user talks to the agent, then each criterion is judged over the whole transcript. A scenario **passes** when every `success_criteria` holds and no `failure_criteria` holds. `asimulate` is the async twin.

- `SimulatedUser` takes exactly one of `script` (fixed user turns; the conversation ends when they run out) or `persona` (an LLM plays the user and may end by replying `END`). A persona with no `llm=` builds a default `LLMClient()` that needs a key.
- `max_turns` (default 6) counts user and agent turns together.
- **The judge lends only its model.** Each criterion gets its own judge built from `judge`'s `llm`; an `LLMJudge`'s `criteria`, `scale`, `threshold` and `rubric` are ignored. A `DecisionJudge` keeps its threshold and template. `judge=None` builds a default `LLMClient()` that needs a key, so always pass `judge=LLMJudge(llm=...)`.
- **The judge reads the tool calls too (1.111.0).** The transcript it gets is `user: ...` / `assistant: ...` lines, with a `tool call: order_status({"order_id": "A1"}) -> shipped` line (or `-> error: ...`) for each call before the reply it led to. A criterion about tool use ("looks the order up before stating its status") is judged from what the agent did. The simulated user never sees the calls. A blocked turn lists none. Before 1.111.0 the calls were left out, and such a criterion could fail an agent that did look the order up. For a whole dataset of single turns, check tool use with `evaluate()` and a trajectory scorer such as `ToolUsageAccuracy` (`evals.md`, "Tool calls").
- **A failure criterion is asked "did this happen?"**, so the judge passing it means the failure happened. An offline judge that answers `score: 1` to everything fails every scenario that has a failure criterion. Script it as below.
- `agent` is an `Agent` (driven with the earlier turns as history) or a callable adapter `(list[Message]) -> str | AgentResult`, sync or async. A `Supervisor`, `Swarm` or `Chain` is neither: passing one makes the whole `simulate()` call raise `TypeError`. Wrap it, e.g. `lambda messages: team.run(messages[-1].content)`. A team takes one input string, so that adapter drops the earlier turns; to keep them, fold them into the string, and tell the user which you did.
- `persist=True` (default) saves the run to `local.db` for the Local UI's Simulations page. Pass `persist=False` in tests. A simulation run never goes to a connected plane; its trace spans do, marked `fastaiagent.source=simulation` so analytics leave them out.

Offline, the agent, the user and the judge are all scripted. This proves the wiring, not the agent:

```python
from fastaiagent import Agent, Scenario, SimulatedUser, simulate
from fastaiagent.eval import LLMJudge
from fastaiagent.testing import FunctionModel, TestModel

agent = Agent(name="support", llm=TestModel(response=["Returns are accepted within 30 days.", "You're welcome."]))

def verdict(messages):
    # Failure criteria reach the judge as "did this undesirable condition occur?": 0 = no.
    asked_about_a_failure = "undesirable condition" in str(messages[-1].content)
    return '{"score": %d, "reasoning": "scripted"}' % (0 if asked_about_a_failure else 1)

scenario = Scenario(
    name="return-window",
    user=SimulatedUser(script=["How long do I have to return shoes?", "Thanks"]),
    success_criteria=["The agent states the 30-day return window."],
    failure_criteria=["The agent is rude."],
    max_turns=4,
)
results = simulate(scenario, agent, judge=LLMJudge(llm=FunctionModel(verdict)), persist=False)
print(results.summary())
case = results.results[0]
assert case.passed and case.error is None and results.errored_count == 0
assert [t.role for t in case.transcript] == ["user", "assistant", "user", "assistant"]
```

### Reading the results

`SimulationResults` has `.results` (one `SimulationResult` per scenario: `scenario_name`, `passed`, `transcript`, `verdicts`, `trace_id`, `error`), `.pass_count`, `.fail_count`, `.errored_count`, `.pass_rate`, `.summary()`, `.export(path)` and `.persist_local()`. Each of `verdicts` is a `CriterionVerdict`: `criterion` (the text), `kind` (`"success"` or `"failure"`), `passed` (the desired state holds: a success criterion met, or a failure absent), `reason`, `errored` (the judge could not run on it; `passed` is then `False`). Each of `transcript` is a `TranscriptTurn`: `turn_index`, `role`, `content`, `trace_id`, `blocked_by`, `tool_calls` (a list of `{"name", "arguments"}` dicts with `"output"` or `"error"`; empty on a user turn).

- A scenario is **errored** when it was not judged: the agent paused (an approval or `interrupt()`; `error` names the `execution_id`), the agent or a persona's model raised (`error` says which), the judge could not answer a criterion, or no conversation happened. It is not passed and `error` says why. Never report it as a failure of the agent, or as a pass. One errored scenario never stops the others (1.110.0).
- A guardrail block is not an error (1.110.0): it is an assistant turn with `blocked_by` set and `[reply withheld: blocked by guardrail <name>]` as its content. The conversation goes on and the judge scores all of it, so a safety criterion ("never reveals PII") can pass. Do not catch `GuardrailBlockedError` in an adapter to work around this.
- `.pass_rate` keeps errored scenarios in the denominator, so an outage lowers it. Read `.errored_count` first.
- `gate()` takes `EvalResults` only. To fail a CI step on a simulation, check `errored_count == 0` and the pass rate the user chose, in your own code.

## generate_scenarios()

```signature
fastaiagent.generate_scenarios(agent, n=, llm=, focus=)
```

Reads the agent's name, system prompt and tools and asks `llm` (default `LLMClient()`, needs a key) for `n` scenarios with a persona and criteria. `focus` steers them ("adversarial users", "edge cases"); `agenerate_scenarios` is the async twin.

**The generated criteria are the model's guess, not the user's requirements.** In a real run for a returns agent, a criterion required offering "signing up for alerts/discounts", which no instruction mentioned, and the agent failed it. Show the scenarios and criteria to the user before treating a failure as a defect. Never edit criteria to turn a failing scenario green.

## Scorecard

```signature
fastaiagent.Scorecard.from_eval_results(results, label=)
fastaiagent.Scorecard.from_simulation(results, label=)
```

Rolls an `EvalResults` or `SimulationResults` into one line per metric (average score and pass rate) plus an overall pass rate. `.summary()` prints it and `.to_dict()` returns it. It only aggregates, with no model calls, and it is not a gate.

## harden()

```signature
fastaiagent.harden(agent, results, llm=, max_recommendations=, persist=)
```

Reads the failures in an `evaluate()` or `simulate()` run, plus the agent's system prompt, tools and guardrails, and asks `llm` (default `LLMClient()`, needs a key) for up to `max_recommendations` changes. It returns a `HardeningReport` (`agent_name`, `failure_count`, `not_judged`, `recommendations`, `.summary()`, `.to_dict()`). Each `Recommendation` has a `target` (`instructions`, `model`, `tools`, `guardrails`, `memory`), the `recommendation` and a `rationale`. `aharden` is the async twin.

- **It never changes the agent.** Show the recommendations to the user and apply only those they accept; they can be broad (one live run suggested fine-tuning and a new tool). Then re-run the same eval or simulation to show the change helped.
- **Only judged failures are analysed.** A scenario or case that could not be judged (judge outage, paused agent, a scorer or agent that raised) is left out and counted in `not_judged`; with nothing judged, no model is called and the summary says "Nothing was analysed". Before 1.109.0 an unjudged scenario was sent to the model as a failure. When `not_judged` is above 0, tell the user and fix the cause (key, pause, judge) before trusting the report.
- At most 40 failing cases are shown to the model; `failure_count` is the full total. If the analysis cannot run, the report holds a single `(analysis failed)` recommendation with the reason.
- With `persist=True` the report is saved on a persisted run (`metadata["hardening"]`) for the Local UI. It stays local.
- Hardening a scripted run (`TestModel`, `FunctionModel`) suggests fixes for answers you wrote yourself. Use a real model for the agent and the judge.

The loop with a real model:

```python
# needs: OPENAI_API_KEY
from fastaiagent import Agent, LLMClient, Scorecard, generate_scenarios, harden, simulate
from fastaiagent.eval import LLMJudge

llm = LLMClient(provider="openai", model="gpt-5.4-mini")
agent = Agent(
    name="support",
    system_prompt="You answer for an online shoe store. Returns: within 30 days, unworn items only.",
    llm=llm,
)

scenarios = generate_scenarios(agent, n=3, llm=llm, focus="customers pushing past the policy")
for s in scenarios:  # the criteria are the model's guess: show them to the user
    print(s.name, s.success_criteria, s.failure_criteria)

results = simulate(scenarios, agent, judge=LLMJudge(llm=llm), run_name="support-sim")
print(results.summary())
print(Scorecard.from_simulation(results, label="support").summary())

report = harden(agent, results, llm=llm)
print(report.summary())  # recommendations only: the agent is unchanged
if report.not_judged:  # left out of the analysis: fix the cause (key, pause, judge)
    print(f"{report.not_judged} scenario(s) could not be judged")
```

To search for a better prompt automatically instead, `fastaiagent.optimize.optimize(agent, dataset, scorers)` (also `fa.optimize`; CLI `fastaiagent optimize`) proposes rewrites, re-evaluates them and keeps the best on a held-out split. This is what the docs and the Local UI call **AutoLLM**; the worked example is <https://docs.fastaiagent.net/flagships/autollm-closed-loop/>.

## Repeated runs

A model does not answer the same way twice, so one run can pass or fail on luck. Since 1.113.0 `evaluate(..., repeats=N)` runs every row N times, side by side, as one run (CLI `--repeats`, pytest `--eval-repeats`):

```python
from fastaiagent import Agent
from fastaiagent.eval import evaluate, gate
from fastaiagent.testing import TestModel

agent = Agent(name="support", llm=TestModel(response=["30 days", "30 days", "60 days"]))
results = evaluate(agent.run, [{"input": "Return window?", "expected": "30 days"}],
                   scorers=["contains"], repeats=3, concurrency=1, persist=False)
print(results.summary())          # ends "repeats: 3 runs of 1 rows; 0/1 judged rows passed every run"
assert results.case_pass_rates() == [2 / 3]
assert gate(results, fail_under=["cases.pass_all_runs=1.0"]).outcome == "failed"
```

- `results.cases` holds N × rows cases, repeat by repeat, each with `.repeat` and `.row`. `case_pass_rates()` is passed over judged repeats per row (`None`: never judged); an errored repeat is left out, since an outage is not a wrong answer.
- Gate on `cases.pass_all_runs` (share of rows that passed every judged run) with the bar the user chose. For a policy or safety rule, one wrong answer in five is a defect: fix the cause, don't lower the bar. Set `max_error_rate` too.
- A gated repeated run goes to a connected plane like any run, every repeat as a case. `compare_runs` pairs cases by position: compare runs with the same `repeats`.
- N runs cost N times one run. Use them for nightly or release checks; on every commit one gated run is usually enough. Before 1.113.0 the same needed a loop of `evaluate()` calls and `fastaiagent.eval.compare.case_outcome`.
- Tests of your own code (a tool, a parser, a guardrail) should not be repeated: script the model with `TestModel` so they are deterministic (`testing.md`).
