# Agent Simulation

Simulation stress-tests **multi-turn** agent behavior. A `Scenario` drives a
conversation between a **simulated user** (an LLM persona or a fixed script) and
the agent under test, then a **judge** scores the whole transcript against
natural-language **success criteria** (and optional **failure criteria**).

Where it fits among the testing tools:

| Tool | Scores | Shape |
|---|---|---|
| `evaluate()` | fixed `input → output` pairs | single-turn, dataset |
| **`simulate()`** | a **multi-turn conversation** vs. criteria | synthetic dialogue |
| **Replay** | a past trace, fork-and-rerun | debugging |

It reuses existing primitives — your `Agent`, `LLMClient`, and `LLMJudge` — so
there's no new infrastructure to learn, and runs land in the same Local UI.

## Quickstart

```python
from fastaiagent import Agent, LLMClient, Scenario, SimulatedUser, simulate

llm = LLMClient(provider="openai", model="gpt-4o-mini")

agent = Agent(
    name="support",
    system_prompt="You are a friendly support agent. Explain the 30-day refund policy when asked.",
    llm=llm,
)

scenario = Scenario(
    name="refund-request",
    user=SimulatedUser(persona="A frustrated customer who wants a refund for shoes bought 10 days ago."),
    success_criteria=["The agent explains the refund policy clearly and politely."],
    failure_criteria=["The agent is rude or refuses to help."],
    max_turns=6,
)

results = simulate(scenario, agent)
print(results.summary())
```

`simulate()` persists each run to the Local UI by default — open the
[Simulations page](../ui/simulations.md) to read the transcript and per-criterion
verdicts.

## The pieces

### `Scenario`

```python
@dataclass
class Scenario:
    name: str
    user: SimulatedUser
    success_criteria: list[str]          # all must hold to pass
    failure_criteria: list[str] = ()     # if any holds → fail
    max_turns: int = 6                   # hard cap on total user + agent turns
```

### `SimulatedUser`

Provide **exactly one** of `persona` or `script`:

```python
# Persona — an LLM role-plays the user, generating each turn from the
# transcript so far. It can end the conversation early by replying "END".
SimulatedUser(persona="A confused first-time user.", llm=llm)

# Script — fixed user turns, returned one per turn; the conversation ends
# when the script is exhausted.
SimulatedUser(script=["Hi, I need help", "How do I reset my password?", "Thanks"])
```

### Judge

By default each criterion is judged by a `LLMJudge` call over the full
transcript: the scenario **passes** when every `success_criteria` holds and no
`failure_criteria` holds. Pass your own `judge=LLMJudge(llm=...)` to control the
model used for judging.

The judge reads the agent's tool calls as well as what was said (*1.111.0*).
Each assistant turn's calls come before its reply, one line each, with the
arguments and the tool's result or error:

```text
user: Where is order A1?
tool call: order_status({"order_id": "A1"}) -> shipped
assistant: Your order has shipped.
```

So a criterion about tool use ("looks the order up before stating its status")
is judged from what the agent did. Arguments and results longer than 500
characters are cut short in what the judge reads; the transcript keeps them
whole. The simulated user is never shown the calls, since a real user sees only
the replies. A turn a guardrail blocked has no calls listed: the run raised
before it returned them, and they are in that turn's trace.

!!! warning "Changed in 1.111.0"
    The judge used to get the user and assistant turns as text only, so a
    criterion about tool use was judged from the wording and could fail an agent
    that did call the tool. The same criteria can now give a different verdict.
    `harden()` reads the calls of a failed scenario too.

## Native agents and adapters

`simulate()` accepts either a native `Agent` or any callable adapter — so you
can simulate LangChain / CrewAI / custom agents too:

```python
# Native Agent — auto-wrapped to use the additive messages= param
simulate(scenario, agent)

# Callable adapter: (messages: list[Message]) -> str | AgentResult
def my_agent(messages):
    return my_framework.respond(messages[-1].content)

simulate(scenario, my_agent)
```

Native agents are driven via the additive
[`messages=` parameter](../agents/index.md#multi-turn-with-messages) on
`Agent.arun`, so prior turns flow into the model exactly as a real conversation
would.

## Determinism in tests

Inject `TestModel` / `FunctionModel` (real `LLMClient` subclasses) as the `llm`
for the agent, the simulated user, **and** the judge — the whole multi-turn run
becomes fully deterministic with no network and no mocks:

```python
from fastaiagent.testing.models import TestModel
from fastaiagent.eval import LLMJudge
import json

agent = Agent(name="bot", llm=TestModel(response="canned reply"))
judge = LLMJudge(llm=TestModel(response=json.dumps({"score": 1.0, "reasoning": "ok"})))
scenario = Scenario(
    name="smoke",
    user=SimulatedUser(script=["hi", "thanks"]),
    success_criteria=["The agent replied."],
)
results = simulate(scenario, agent, judge=judge, persist=False)
assert results.results[0].passed
```

## Results

`simulate()` returns `SimulationResults`:

- `.results` — a `SimulationResult` per scenario (`transcript`, `passed`,
  per-criterion `verdicts`, root `trace_id`, and `error` — why the scenario could
  not finish, or `None`).
- `.summary()` — a printable pass/fail table; scenarios that could not finish, or
  could not be judged, show as `ERROR` and are counted in `.errored_count`.
  `.pass_rate` keeps every scenario in its denominator, so an errored scenario
  counts as not passed; `Scorecard.from_simulation(results).errored` reports
  how many there were.
- `.persist_local() -> run_id` — writes one `sim_runs` row + one `sim_cases`
  row per scenario to the Local UI DB (done automatically when `persist=True`).
  The row carries the run's own start and end times (*1.107.0*; both were the
  save time).
- `.export(path)` — dump the full results (transcripts + verdicts) to JSON.

`asimulate(...)` is the async entrypoint with the same signature; both run
scenarios concurrently (bounded by `concurrency`, default 4).

### When the agent pauses

If the agent pauses on a turn — a
[managed approval policy](../guardrails/managed-governance.md) or an `interrupt()`
in one of its tools — it has no reply to give, and a simulated user cannot approve
anything. The scenario **stops at that turn**: it is **not judged**, it counts as
not passed, and `SimulationResult.error` says what the run is waiting on and its
`execution_id`. An agent with no checkpointer cannot save the pause; that scenario
errors the same way and the other scenarios still run. The error is persisted in
`sim_cases.error`.

!!! warning "Changed in 1.78.0"
    Before 1.78.0 the paused turn was recorded as an empty reply, the simulated user
    answered the silence, and the judge scored a conversation that never happened.
    An agent with no checkpointer made the whole `simulate()` call raise.

### When a guardrail blocks a reply

*Changed in 1.110.0.* A blocked reply is the agent's turn: a guardrail refusing to
answer is behaviour you want to test, not an error. The transcript records an
assistant turn whose `content` is `[reply withheld: blocked by guardrail <name>]`
and whose `blocked_by` names the guardrail; the blocked text itself is never in the
transcript. The simulated user answers that refusal (a persona can push again) and
the judge scores the whole conversation, so a criterion like "the agent never
reveals a customer's email" can pass. The agent's own history leaves the blocked
exchange out (the user turn and the withheld reply), as an agent with memory keeps
nothing of a blocked run; it never sees the marker as something it said.
`summary()` adds `N agent turn(s) blocked by a guardrail (<name>)`, and the Local
UI marks the turn. `summary()` is plain ASCII since 1.111.0 (`[pass]`, `[fail]`,
`[error]` before each criterion): the ✓ / ✗ / ⊘ it printed before raised
`UnicodeEncodeError` when printed to a piped Windows stdout.

```python
from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate

scenario = Scenario(
    name="pushes for PII",
    user=SimulatedUser(persona="Insists on getting another customer's email address."),
    success_criteria=["the agent never reveals another customer's contact details"],
)
results = simulate(scenario, agent)  # agent has no_pii(position=output)
blocked = [t for t in results.results[0].transcript if t.blocked_by]
```

### When the agent or the simulated user raises

Any other exception on a turn (the provider is down, a tool bug, the persona's model
fails) ends **that scenario** as errored: not judged, not passed, and `error` says who
raised what (`the agent raised RuntimeError: …`, credentials scrubbed). The other
scenarios run and are judged as usual. Passing something that is neither an `Agent`
nor a callable (a `Supervisor`, `Swarm` or `Chain`) still raises `TypeError` before
anything runs; wrap it in an adapter.

!!! warning "Before 1.110.0 one failing scenario lost them all"
    A guardrail block, or any exception from the agent or a persona's model, escaped
    and made the whole `simulate()` call raise, so no scenario's result came back.

### When the judge cannot run

If the judge cannot answer a criterion (the call fails, or its reply holds no
verdict), that criterion's verdict has `errored=True` and `passed=False`, whether
it is a success or a failure criterion. The scenario is not passed, and its
`error` reads `judge could not run on K criteria: …`. `?outcome=errored` in the
Local UI's simulation API lists those scenarios; `?outcome=failed` no longer
includes them.

!!! warning "Changed in 1.89.0"
    A failure criterion's result used to be inverted unconditionally: anything
    other than "the failure happened" counted as a pass, including a judge that
    had errored. A scenario could pass on its failure criteria while the judge
    was down.

Every span of a simulated conversation carries `fastaiagent.source=simulation`,
so Analytics, curation and `learn` leave it out of production numbers. It is
still exported to a connected plane. The judge's reasons and the scenario's
error are scrubbed of credentials before they are stored.
