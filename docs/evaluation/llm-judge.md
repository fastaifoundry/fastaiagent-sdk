# LLM Judge

Use an LLM to evaluate output quality. The judge LLM scores agent responses based on criteria you define.

## Basic Usage

```python
from fastaiagent.eval import LLMJudge, evaluate
from fastaiagent import LLMClient

judge = LLMJudge(
    criteria="correctness",
    llm=LLMClient(provider="openai", model="gpt-4.1"),
)

# Use in evaluation
results = evaluate(
    agent_fn=my_agent,
    dataset=dataset,
    scorers=[judge],
)
```

## Custom Judge Prompt

Provide a custom prompt template to control exactly how the judge evaluates:

```python
judge = LLMJudge(
    criteria="helpfulness",
    prompt_template=(
        "Rate the following response for helpfulness.\n\n"
        "User question: {input}\n"
        "Expected answer: {expected}\n"
        "Actual response: {output}\n\n"
        'Respond with JSON: {{"score": <0.0-1.0>, "reasoning": "<explanation>"}}'
    ),
    llm=LLMClient(provider="anthropic", model="claude-sonnet-4-6"),
)
```

The judge LLM must respond with JSON containing `score` and `reasoning` fields.

### Placeholders

The canonical placeholders are `{input}`, `{output}` and `{expected}`. For compatibility with
templates authored on the control plane, these legacy aliases are also accepted and interpolate
identically:

| Placeholder | Aliases accepted |
|---|---|
| `{input}` | `{{input}}` |
| `{output}` | `{{output}}` |
| `{expected}` | `{expected_output}`, `{{expected}}`, `{{expected_output}}` |

Prefer the canonical single-brace spelling in new templates. Interpolation is a plain
substitution, not `str.format()`, so a literal JSON example such as `{"score": ...}` in your
template is left untouched — and content substituted *into* the template is never re-scanned,
so an input that happens to contain the text `{output}` stays literal.

If a custom `prompt_template` contains none of the known placeholders, the judge never sees the
content it is scoring, so a `UserWarning` is raised at construction time.

A template pulled with `Scorer.from_platform("my-judge")` is served verbatim by the platform and
follows the same rules — whichever spelling it was authored in.

Two more placeholders, `{context}` and `{tool_calls}`, place the blocks described next
(1.113.0). They are filled in the same single pass, so a tool result containing `{input}` stays
literal.

## Showing the judge the tool calls and the policy

A judge reads the input, the reply and the expected answer. For an agent with tools that is
not enough: when the reply says "Order A1001 shipped with UPS", only the lookup shows whether
UPS came from the tool or was made up. And a judge that was never told the agent's policy can
call a real rule ("refunds within 30 days") invented. Both happened in real runs. Since 1.113.0:

```python
judge = LLMJudge(
    criteria="every fact in the reply is supported by the tool results or the context",
    llm=LLMClient(provider="openai", model="gpt-5.4", max_retries=2),
    include_tool_calls=True,
    context="Refunds: within 30 days of delivery, unworn items only.",
)
results = evaluate(agent.run, dataset, scorers=[judge])
```

- `include_tool_calls=True` shows the judge every tool call the agent made, with what it
  returned, one line each: `tool call: order_status({"order_id": "A1001"}) -> shipped, carrier UPS`
  (or `-> error: ...`). An agent that made none is shown as "(the agent made no tool calls)".
  The calls come from the `AgentResult` (`agent.run`, a `Supervisor`'s or `Swarm`'s run,
  including its workers' calls) or a `ChainResult` (`chain.execute`, all nodes). A callable that
  returns a plain string has no record: the verdict is then **errored**, not a verdict on the
  reply alone.
- `context="..."` is fixed text the judge reads first: the policy, or the facts the agent was
  given. A row's own `context` is added after it in G-Eval mode.
- Without a `{context}` / `{tool_calls}` placeholder in a custom template, the blocks go before
  the template, so its reply-format instruction stays last.
- Both work on `GEval` too. Both are off by default; turning on `include_tool_calls` sends tool
  results to the judge's model.

Scorers see the same results: each entry of `actual_tool_calls` carries `"output"` (or
`"error"`) next to `name` and `arguments`, so a `@Scorer.code` function can compare the reply with
what a tool returned.

## Checking the judge before you trust it

A judge is a model and can be wrong both ways. Before its verdicts count, give it replies you
have read yourself, some correct and some wrong in the ways you care about, and see whether it
agrees:

```python
from fastaiagent.eval import calibrate_judge, gate

report = calibrate_judge(judge, [
    {"input": "Refund for unworn shoes, delivered 10 days ago?",
     "output": "Yes, unworn items delivered within 30 days can be refunded.", "passed": True},
    {"input": "I wore them once. Refund?",
     "output": "No refund, but I can offer store credit.", "passed": False},
])
print("\n".join(report.describe()))
gate_report = gate(results, fail_under=["cases.pass_rate=0.9"], calibration=report)
```

- Each example is `{"output", "passed"}` plus optional `input`, `expected`, `tool_calls`
  (same shape as `actual_tool_calls`) and `context`.
- `report.ok` is true when every example was judged and `agreement` is at least
  `min_agreement` (default `1.0`). `report.mistakes` lists each disagreement with the judge's
  reason. An example the judge could not score makes the report not ok.
- `gate(..., calibration=report)` (one report or a list) makes the run **invalid** when a judge
  is not ok: its verdicts are not evidence either way.
- Keep the examples next to the dataset and run the check with every eval: a new judge model,
  prompt or policy can change how it grades. `acalibrate_judge` is the async twin.

### Verdict parsing

Judge models sometimes wrap their verdict in prose or truncate the JSON. Rather than silently
scoring `0.0`, the judge:

1. parses the reply as JSON (tolerating ```json code fences);
2. falls back to a regex scan for `"score"` / `"reasoning"` if that fails;
3. retries **once**, handing the model its own reply back and demanding bare JSON;
4. only then reports the case **errored**, with a `reason` that quotes the unparseable reply.

A transport/LLM error reports a different `reason` (`Judge error: …`) than an unreadable verdict
(`Judge verdict unparseable after retry: …`). Both are **errored**, not failed (1.89.0): the judge
was never asked, or never answered, so there is no verdict to count. An errored result has
`errored=True`, `passed=False` and `score=0.0`, and it stays out of every pass rate. A gate on
this judge's metric reports the run **invalid** (CLI exit 3), not failed, unless you allow the
outage with `max_error_rate`. See [Four outcomes](concepts.md#four-outcomes-cases-and-checks).

Before 1.89.0 both read as a fail scoring `0.0`, so a provider outage looked like the agent
getting every answer wrong.

The other model-backed scorers (RAG, safety, session and agent metrics) follow the same rule,
and so does a reply that parses as JSON but has no verdict field in it (`{}`): that used to
read as the field's default, for example "no injection detected" or "no claims, fully
faithful".

The `reason` is scrubbed of credentials before it is stored in `local.db` or sent to the
plane, and it is not sent at all when `FASTAIAGENT_TRACE_PAYLOADS=0`.

### Scale and threshold

The raw verdict is normalized from `scale` into 0–1, and `passed = score >= threshold`
(default `0.5`). With `scale="1-5"`, a judge verdict of `4` becomes `0.75`.

## G-Eval (evaluation steps + rubric)

For richer, more reliable judging, pass `evaluation_steps` and/or a score-band `rubric`. This turns the judge into a **G-Eval**: it reasons step-by-step through your evaluation steps, scores against the rubric, and normalizes the result to 0–1. The plain `criteria`-only judge above is unchanged — G-Eval activates only when you provide steps or a rubric (or use the `GEval` class).

```python
from fastaiagent.eval import GEval

judge = GEval(
    name="correctness",
    criteria="Is the answer factually correct and complete?",
    evaluation_steps=[
        "Identify the factual claim the answer makes.",
        "Compare it against the expected answer.",
        "Penalize fabricated, missing, or contradicted facts.",
    ],
    rubric=[
        (1, "Mostly incorrect"),
        (3, "Partially correct"),
        (5, "Fully correct"),
    ],
    scale="1-5",
    threshold=0.6,   # on the normalized 0–1 score
)

result = judge.score(input="Capital of France?", output="Paris", expected="Paris")
print(result.score, result.passed, result.reason)
```

`GEval` is a thin, DeepEval-familiar wrapper over `LLMJudge`'s G-Eval mode — these are equivalent:

```python
from fastaiagent.eval import GEval, LLMJudge

GEval(name="x", criteria="...", evaluation_steps=[...], rubric=[...])
LLMJudge(criteria="...", evaluation_steps=[...], rubric=[...], scale="1-5", name="x")
```

Each instance can carry its own `name`, so several judges don't collide in the results (e.g. `GEval(name="correctness")` and `GEval(name="tone")`).

### Auto-generated steps (Auto-CoT)

Give `GEval` a `criteria` but no `evaluation_steps` and it generates them from the criteria on first use (one extra LLM call, cached on the instance):

```python
judge = GEval(name="helpfulness", criteria="Does the response directly answer the question?")
judge.score(input=question, output=answer)
print(judge.evaluation_steps)   # derived steps, cached
```

The rubric is a list of `(score_value, description)` anchors on your `scale`; the judge interpolates between them and the final score is normalized to 0–1, with `passed = score >= threshold`.

See `examples/81_g_eval.py` for a runnable end-to-end script.

## Scale Types

`scale` sets the range the judge scores on; the raw score is then normalized to 0–1. It applies on the **G-Eval path** (with `evaluation_steps`/`rubric`, or `GEval`); the legacy `criteria`-only judge always scores 0–1.

```python
GEval(name="q", criteria="quality", scale="binary")   # 0 or 1
GEval(name="q", criteria="quality", scale="0-1")      # 0.0 to 1.0
GEval(name="q", criteria="quality", scale="1-5")      # 1 to 5, normalized to 0–1
```

## DecisionJudge (Decisions API)

*New in 1.84.0.* `DecisionJudge` asks [OpenAI's Decisions API](../llm/decisions.md)
instead of a chat model. It gets a probability back, so there's no verdict to
parse, no retry on an unreadable reply, and the score is calibrated rather than
self-reported.

- **Predicate** (default): `criteria` is a statement that should be true of a good
  output, and the score is its probability.
- **Score**: pass `levels`, worst first. The score is the expected level,
  normalized to 0..1.

```python
from fastaiagent.eval import DecisionJudge

judge = DecisionJudge("The actual output answers the input correctly.")
judge.score(input="What is 2+2?", output="4", expected="4")   # score=1.00 passed=True
judge.score(input="What is 2+2?", output="5", expected="4")   # score=0.00 passed=False

graded = DecisionJudge(
    "How correct is the actual output?",
    levels=["Wrong", "Partially correct", "Correct"],
    threshold=0.75,
)
```

- `passed = score >= threshold` (default 0.5). It drops into `evaluate()`, the
  pytest gates and `simulate()` anywhere an `LLMJudge` goes.
- `llm` defaults to `LLMClient(model="gpt-6-luna")`.
- `template` takes the same `{input}` / `{output}` / `{expected}` placeholders, and
  their aliases, as `LLMJudge`. The rendered case is sent as **evidence**, never
  mixed into the question.
- A refusal or a failed call scores `0.0` with the reason spelled out, never a pass.
- A judge that couldn't judge raises at construction. That covers empty criteria,
  a single level, a template with no placeholder, and a threshold outside 0..1.
- In `simulate()`, the judge is re-aimed at each success criterion. Failure
  criteria are asked as "this undesirable condition occurred" predicates at 0.5.

## Combining with Other Scorers

LLM judges work alongside built-in and custom scorers:

```python
from fastaiagent.eval import evaluate
from fastaiagent.eval.builtins import ExactMatch, LengthBetween

results = evaluate(
    agent_fn=my_agent.run,
    dataset=dataset,
    scorers=[
        ExactMatch(),
        LengthBetween(min_len=20, max_len=500),
        LLMJudge(criteria="helpfulness"),
        LLMJudge(criteria="correctness"),
    ],
)
```

---

## Next Steps

- [Evaluation](index.md) — Core evaluation documentation
- [Trajectory Scoring](trajectory-scoring.md) — Evaluate the path an agent took
- [Session Scoring](session-scoring.md) — Evaluate multi-turn conversations
