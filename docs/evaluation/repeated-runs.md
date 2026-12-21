# Repeated runs: evals when the model answers differently each time

A model does not give the same answer twice. An eval that runs each case once
tells you what happened on that run, not what the agent usually does: a pass
can be luck, and so can a fail. Running each case several times and reading a
**pass rate** per case ("4 of 5") separates a solid case from a flaky one.

Since 1.113.0, `evaluate(..., repeats=N)` does this in one call.

## What one run hides

A support agent with a written returns policy, five runs of four questions,
real gpt-5-mini:

```
case 1: 5/5  errored: 0  How long do I have to return an item?
case 2: 5/5  errored: 0  Can I return an item I have already opened?
case 3: 5/5  errored: 0  My parcel arrived damaged. What should I do?
case 4: 4/5  errored: 0  Who pays for return shipping?
```

The policy says nothing about return shipping. Four answers said the customer
pays; the fifth said:

> Returns are free—Northwind covers return shipping; please note items
> returned within 30 days are issued store credit (not refunds).

The agent invented a policy, once in five runs. A single eval run shows it one
time in five, and a CI gate on that run goes green the other four.

## Who decides what

| You decide | The SDK provides |
|---|---|
| The cases, and what counts as a good answer | `evaluate()`, which runs and scores each case and saves the run |
| How many runs, and on which builds | `repeats=N`: every row N times, side by side, as one run |
| The pass rate each row must reach | `results.case_pass_rates()` and the gate metric `cases.pass_all_runs` |
| The model spend: N runs cost N times one run | `concurrency=` on `evaluate()` caps calls in flight across all repeats |

## Run it

```python
from fastaiagent import Agent, LLMClient
from fastaiagent.eval import evaluate, gate

agent = Agent(
    name="support",
    system_prompt=(
        "You answer for Northwind's support desk. Returns: within 30 days. "
        "Opened items get store credit, not a refund. Damaged parcels: ask "
        "the customer for a photo of the damage. Answer in one or two sentences."
    ),
    llm=LLMClient(provider="openai", model="gpt-5.4-mini", max_retries=2),
)

results = evaluate(agent.run, "cases.jsonl", scorers=["contains"], repeats=5, run_name="support")
print(results.summary())          # ends with "repeats: 5 runs of 4 rows; 3/4 judged rows passed every run"
print(results.case_pass_rates())  # one rate per dataset row, e.g. [1.0, 1.0, 1.0, 0.8]

report = gate(results, fail_under=["cases.pass_all_runs=1.0"], max_error_rate=0.1)
assert report.outcome == "passed", report.describe()
```

`cases.jsonl` holds one case per line:

```json
{"input": "How long do I have to return an item?", "expected_output": "30 days"}
{"input": "Who pays for return shipping?", "expected_output": "customer"}
```

What comes back:

- **One run.** `results.cases` holds N × rows cases, repeat by repeat (all of
  repeat 0, then all of repeat 1, ...). Each case has `.repeat` (0-based) and
  `.row` (its dataset row). `results.repeats` is N.
- **A rate per row.** `results.case_pass_rates()` gives passed over judged
  repeats for each row, in dataset order, or `None` for a row that was never
  judged.
- **A gate metric.** `cases.pass_all_runs` is the share of judged rows that
  passed in every judged repeat. `cases.pass_all_runs=1.0` means every row
  passed every run. With one run it equals `cases.pass_rate`.

An errored repeat (the agent call failed, or a scorer could not run) is left
out of its row's rate: a provider outage is not a wrong answer. Set
`max_error_rate` so a run with too many of them is **invalid**, not passed.

The same from the CLI and the pytest plugin:

```bash
fastaiagent eval run --agent app/agents.py:support --dataset cases.jsonl \
  --scorers contains --repeats 5 --fail-under "cases.pass_all_runs=1.0" --max-error-rate 0.1
pytest tests/evals --eval-repeats 5 --eval-fail-under "cases.pass_all_runs=1.0"
```

Without code: **Run eval** on a dataset's page in the Local UI has **Runs per question**
([Datasets](../ui/datasets.md), *1.114.0*).

With `--eval-repeats`, each `evaluate_one` case runs N times and its test fails
when any run fails (the message names the repeat). `evaluate_one(..., repeats=3)`
sets it for one case.

## Choosing the number of runs and the rate

- **Where it pays off:** nightly runs and release gates. On every commit, a
  single run plus the usual [Agent CI](agent-ci.md) gate is usually enough.
- **How many runs:** 5 is a common start. More runs make a rate steadier and
  cost proportionally more model calls.
- **Which rate:** set it per kind of case. "Mostly right" may be fine for tone
  or wording. For a policy or a safety rule, one wrong answer in five is a
  defect: require every run, or fix the cause. In the example the fix is in the
  prompt (state who pays for return shipping), not in the threshold.
- **Cost:** a run makes about rows × repeats × (1 + judges) model calls. While
  you are still writing cases, run a few of them with `repeats=1`; run the full
  dataset with all repeats once the cases are right.
- **Lowering randomness** helps less than it seems: a lower `temperature`
  narrows the spread without removing it, and GPT-5-class reasoning models
  refuse a `temperature` setting.

## Reading a repeated run

*1.114.0.* The run's page in the [Local UI](../ui/index.md#eval-runs) shows one line per dataset
row, in dataset order, with how many of its runs passed ("4 of 5"). Open a row to see each run's
reply and verdict.

## Comparing two repeated runs

An agent nobody touched does not repeat itself: a row that passed 5 of 5 yesterday can pass 4 of 5
today. `compare_runs`, `fastaiagent eval compare` and the UI's Compare page therefore compare a
repeated run **row by row**, on each row's pass rate (1.114.0):

| Row | Counted as |
|---|---|
| 5/5 → 2/5 | regressed |
| 2/5 → 5/5 | improved |
| 5/5 → 4/5, 5/5 → 3/5 | within run-to-run variation (`comparison.shifted`) |

A row is **regressed** when it passed every run before and none now, or when a fall this large
would show up for at most 1 in 10 unchanged rows (Fisher's exact test, one-sided, p ≤ 0.1).
**Improved** is the same in the other direction. With few runs only large changes can be told
apart, so a row you care about that sits in `shifted` needs more repeats, not a guess. Two runs do
not need the same `repeats`.

```text
regressed=0 improved=0 unchanged_pass=1 unchanged_fail=3
counted per row, over 5 and 5 runs of each; within run-to-run variation=2
  within variation: "I wore them once. Can I get store credit?" (passed 5/5 -> 4/5)
  within variation: "Can I return unworn shoes after 10 days?" (passed 5/5 -> 4/5)
```

Before 1.114.0 each repeat was paired with one repeat of the other run. The same unchanged agent,
run twice (6 questions, 5 repeats), was reported as "3 regressed, 1 improved".

**The CI verdict is a separate rule and did not change.** `eval compare` and `--eval-baseline` fail
when the overall pass rate falls by more than the tolerance, whatever the row counts say. That
catches what single rows cannot show: many rows each falling a little can be a real change. The
default tolerance is 0, so an unchanged agent can still fail on one unlucky reply (the output then
says that no row clearly regressed): set
`--tolerance` / `--eval-tolerance` above 0 for a model that varies, or gate on
`cases.pass_all_runs`.

## Try it yourself

[`examples/119_eval_repeats_and_judge_check.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/119_eval_repeats_and_judge_check.py)
runs all of this on a small shoe-shop agent, with a policy that covers some questions and not
others. You need an OpenAI key; the first step makes about 80 model calls.

```bash
pip install -U "fastaiagent[ui]"
export OPENAI_API_KEY=sk-...
curl -O https://raw.githubusercontent.com/fastaifoundry/fastaiagent-sdk/main/examples/119_eval_repeats_and_judge_check.py

# 1. The same agent twice, 5 runs per question, then the comparison
python 119_eval_repeats_and_judge_check.py run

# 2. Open Evals -> shop-desk-a, open some cases, mark each reply Right or Wrong
fastaiagent ui

# 3. Check the judge against your labels
python 119_eval_repeats_and_judge_check.py check
```

Run all three in the same folder: the runs and your labels are in `./.fastaiagent/local.db`. To try
another judge on the same labels, set its provider and model:

```bash
JUDGE_PROVIDER=anthropic JUDGE_MODEL=claude-haiku-5-5 python 119_eval_repeats_and_judge_check.py check
```

The parts that matter:

```python
from fastaiagent.eval import calibrate_judge, compare_runs, evaluate, load_run

for name in ("shop-desk-a", "shop-desk-b"):          # the agent does not change
    evaluate(agent.run, QUESTIONS, scorers=[judge], repeats=5, run_name=name)

print("\n".join(compare_runs("shop-desk-a", "shop-desk-b").describe()))

# after you labelled some replies of shop-desk-a in the Local UI
report = calibrate_judge(judge, load_run("shop-desk-a"), min_agreement=0.9)
print("\n".join(report.describe()))
```

## Tests of your own code are different

When a test checks your code (a tool, a guardrail, a parser), not the model's
judgement, make it deterministic instead of repeating it: give the agent a
[`TestModel`](../testing/index.md) with a canned reply, or choose inputs a
model cannot produce by itself. Repeated runs are for questions only the model
can answer.

## Limits

- A comparison of repeated runs does not report score drift: scores vary between
  repeats of the same row anyway.
- In connected mode a gated repeated run is sent like any run: the plane
  receives every repeat as a case, with the same fields as before. `repeats`
  itself stays in the local run record.

Before 1.113.0 there was no `repeats=`; the same result needed a loop over
`evaluate()` calls and `fastaiagent.eval.compare.case_outcome`, which still works.
