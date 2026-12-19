# Chains

A Chain is a directed graph workflow where nodes execute agents, tools, or logic, and edges define the flow between them. Chains support cycles (retry loops), typed state, checkpointing with resume, human-in-the-loop approval, parallel execution, and conditional branching.

## Quick Start

```python
from fastaiagent import Agent, Chain, LLMClient

summarizer = Agent(
    name="summarizer",
    system_prompt="Summarize the input in one sentence.",
    llm=LLMClient(provider="openai", model="gpt-5.4-mini"),
)
translator = Agent(
    name="translator",
    system_prompt="Translate the input to French. Output only the French text.",
    llm=LLMClient(provider="openai", model="gpt-5.4-mini"),
)

chain = Chain("summarize-and-translate")
chain.add_node("summarize", agent=summarizer)          # given the chain's input
chain.add_node(
    "translate",
    agent=translator,
    input="{{node_results.summarize.output}}",          # given the summary
)
chain.connect("summarize", "translate")

result = chain.execute({"message": "Python is a popular programming language"})
print(result.output["output"])  # the final text: an agent node's output is a dict
print(result.node_results)     # {"summarize": {"output": ..., "tool_calls": []}, "translate": {...}}
print(result.execution_id)     # UUID for checkpointing/resume
```

## Node Types

| Type | Purpose | Example |
|------|---------|---------|
| `agent` | Run an agent | `chain.add_node("research", agent=my_agent)` |
| `tool` | Execute a tool directly | `chain.add_node("fetch", tool=my_tool)` |
| `condition` | Branch based on state | See [Conditional Branching](#conditional-branching) |
| `transformer` | Render a template | `chain.add_node("fmt", type=NodeType.transformer, template="Hello {{state.name}}")` |
| `parallel` | Run multiple agents concurrently | See [Parallel Execution](#parallel-execution) |
| `hitl` | Pause for human approval | See [Human-in-the-Loop](hitl.md) |
| `start` / `end` | Explicit entry/exit points | `chain.add_node("in", type=NodeType.start)` |

**The type is inferred from what you attach.** `agent=` builds an agent node,
`tool=` builds a tool node, `node=` (a [`@node`](typed-nodes.md) function) builds a tool node. Every other type needs `type=` because it has no
attachment to infer from. An explicit `type=` always wins, and `agent=` together
with `tool=` still means an agent node.

```python
from fastaiagent.chain import NodeType

chain.add_node("classify", agent=classifier_agent)          # agent node
chain.add_node("fetch", tool=fetch_tool)                    # tool node
chain.add_node("transform", type=NodeType.transformer, template="Category: {{state.category}}")
chain.add_node("approve", type=NodeType.hitl)               # needs a hitl_handler at run time
```

!!! warning "A node with nothing to run now fails the run"

    Until 1.67.0, `add_node("fetch", tool=my_tool)` — the form this table used
    to show — built an **agent** node with no agent, because only `node=`
    inferred a type. The run then reported `status="completed"` with
    `{"error": "No agent attached to node 'fetch'"}` as that node's output, and
    `chain.validate()` returned `[]` because it only ever checked the graph.

    A node that cannot run is now a **failed** run, not a completed one:
    `add_node` refuses `fn=` / `function=` / `func=` / `callable=` and a `tool=`
    that is not a Tool; the executor raises `ChainError` for an agent node with
    no agent, a tool node with no tool, a transformer with no template, a
    condition node with no conditions and a parallel node with no children; and
    `validate()` reports all of those before the run starts. Because it is a
    failed run rather than a completed one, it stays **resumable** once fixed.

## Connecting Nodes

### Simple Edges

```python
chain.connect("a", "b")  # a → b
chain.connect("b", "c")  # b → c
```

### Conditional Edges

Route flow based on chain state, the initial input, or the output of an earlier node:

```python
chain.connect(
    "classify",
    "billing_agent",
    condition="{{node_results.classify.output}} == billing",
)
chain.connect(
    "classify",
    "tech_agent",
    condition="{{node_results.classify.output}} == technical",
)
chain.connect("classify", "general_agent")  # default fallback
```

Condition expressions support: `==`, `!=`, `>`, `<`, `>=`, `<=`, `contains`, `startswith`. Values must be resolved via `{{path.to.value}}` templates against the chain context (`input`, `state`, `node_results`); bare identifiers like `category` are treated as literal text, not state lookups.

### Routing semantics

!!! info "Full contract"
    For the authoritative spec (including strict routing, parallel
    failure modes, validator rules, and the resume contract) see
    [Execution Spec](spec.md). The section below is a summary.

The executor walks edges in declaration order, applying these rules at each source node:

1. **All-unconditional fan-out** — if every outgoing edge from a source has `condition=None`, every target runs (the original chain behavior).
2. **Mixed conditional + default** — if any outgoing edge has `condition=` set, the first matching condition in declaration order wins. A single unconditional sibling acts as the default fallback when no condition matches.
3. **`NodeType.condition` nodes** — the node returns `{"matched": handle}`; the outgoing edge whose `label` equals that `handle` wins, with the unlabeled or `"default"`-labeled edge as fallback.
4. **Dead branches** — a node that no upstream branch routes to is silently skipped (it does not appear in `result.node_results`).

!!! warning "An `==` condition needs the exact word"
    `condition="{{node_results.classify.output}} == shipping"` ignores surrounding whitespace and
    nothing else. A classifier that answers `Shipping`, `shipping.` or `**shipping**` silently
    takes the default edge. `output_type=` on the classifier does not help: the node's output is
    then the JSON text (`{"desk": "shipping"}`), which matches no word either. Route on meaning
    with a [decision node](#routing-on-meaning-decision-nodes) (it needs OpenAI's Decisions API),
    or keep the word, tell the classifier to answer it in lowercase alone, and measure it with
    [route_match](../evaluation/chains.md) before relying on it.

`chain.validate()` enforces two structural rules at design time: a source mixing conditional and unconditional edges may have **at most one** default, and a condition node's outgoing edges must label every `handle` it can return (or provide a default). It also asks, per node, whether the node has anything to run at all — see [Concepts](concepts.md#validation).

## Typed State

Validate the chain state at every step using JSON Schema:

```python
chain = Chain(
    "typed-pipeline",
    state_schema={
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "category": {"type": "string"},
            "priority": {"type": "integer"},
        },
        "required": ["message"],
    },
)
chain.add_node("classify", agent=classifier)

# This works — message is present
result = chain.execute({"message": "My order is late", "priority": 1})

# This raises ChainStateValidationError — missing required field
result = chain.execute({"priority": 1})
```

State is validated:
1. Before execution starts (initial state)
2. After each node updates the state

### Accessing State in Nodes

Each node receives the current state in its context. Transformer nodes can template against the full state:

```python
chain.add_node(
    "format_output",
    type=NodeType.transformer,
    template="Customer {{state.name}} (priority: {{state.priority}}): {{node_results.classify.output}}",
)
```

### What an agent node is given

By default an agent node is given **the chain's input**, whatever came before it. That is right
when each agent answers the user's request on its own terms. The input is the state as text: for
`chain.execute({"message": "Where is A1001?"})` the agent reads `{'message': 'Where is A1001?'}`,
every other state key included. Give it `input="{{state.message}}"` to hand it the message alone,
and do so before you [evaluate the node on its own](../evaluation/chains.md#evaluate-each-agent-node).

When an agent should work on what an earlier node produced, give it `input=` (*new in 1.105.0*),
a template over the run:

```python
chain.add_node("draft", agent=drafter)                    # given the chain's input
chain.add_node(
    "review",
    agent=reviewer,
    input="Review this draft:\n{{node_results.draft.output}}",   # given the draft
)
chain.connect("draft", "review")
```

`input=` is optional and per node, so a chain can mix both: some agents answer the user's
request, others work on another node's output. The template can read:

- `{{node_results.<node>.output}}`: an earlier node's text output
- `{{state.<key>}}`: chain state, including what a node wrote with `output_key=`
- `{{input.<key>}}`: the chain's input

If the template renders empty (it reads a node that has not run on this path, or a misspelled
name), the chain raises `ChainError` and the agent is not called. `validate()` reports a name that
is not a node in the chain, and `input=` on a node that is not an agent node (a tool node uses
`input_mapping=`, a transformer `template=`).

!!! note "Before 1.105.0"
    There was no `input=`: every agent node got the chain's input, so in `draft -> review` the
    reviewer never saw the draft. Earlier versions of this documentation showed agent-to-agent
    pipelines as if each agent received the previous one's output.

## Parallel Execution

Run multiple agents concurrently within a single node:

```python
chain = Chain("parallel-pipeline")
chain.add_node("start", type=NodeType.start)
chain.add_node(
    "parallel_research",
    type=NodeType.parallel,
    agents=[researcher_1, researcher_2, researcher_3],  # Run all 3 in parallel
)
chain.add_node("merge", type=NodeType.transformer, template="Results: {{node_results.parallel_research.outputs}}")
chain.connect("start", "parallel_research")
chain.connect("parallel_research", "merge")
```

Parallel nodes use `asyncio.gather()` for concurrent execution.

## Conditional Branching

Route execution based on state or previous node output:

```python
chain = Chain("routing-pipeline")
chain.add_node("classify", agent=classifier_agent)
chain.add_node(
    "router",
    type=NodeType.condition,
    conditions=[
        {"expression": "{{node_results.classify.output}} == billing", "handle": "billing"},
        {"expression": "{{node_results.classify.output}} == technical", "handle": "technical"},
    ],
)
chain.add_node("billing_agent", agent=billing_agent)
chain.add_node("tech_agent", agent=tech_agent)
chain.add_node("general_agent", agent=general_agent)

chain.connect("classify", "router")
chain.connect("router", "billing_agent", label="billing")
chain.connect("router", "tech_agent", label="technical")
chain.connect("router", "general_agent")  # the default: no expression held
```

A condition node returns the `handle` of the first expression that holds, and the chain follows
the edge whose `label` is that handle; it does not read an edge's `condition=`. Expressions are
templates (`{{node_results.classify.output}} == billing`): the bare `category == billing`
compares the word `category` and never holds. Before 1.111.0 this example used both bare forms
and unlabelled edges, and every request went to `billing_agent`; `validate()` reports the
missing labels.

## Routing on meaning: decision nodes

*New in 1.84.0.* `conditions=` compares strings in state. `decision=` routes on
what the input *means*, with no classifier agent in front. The node asks
[OpenAI's Decisions API](../llm/decisions.md) a `Choice` about the rendered
input, and follows the edge labelled with the chosen value:

```python
from fastaiagent.llm import Choice

chain.add_node(
    "triage",
    type=NodeType.condition,
    decision={
        "question": Choice(
            instructions="Which team should handle this support ticket?",
            options={"billing": "Payments and refunds", "technical": "Bugs and outages", "other": None},
        ),
        "input": "{{input.message}}",     # template over state; default "{{input}}"
        "llm": {"model": "gpt-6-luna"},   # LLMClient kwargs (this is the default model)
        "min_confidence": 0.6,            # below it, take the default edge
    },
)
chain.connect("triage", "billing_agent", label="billing")
chain.connect("triage", "tech_agent", label="technical")
chain.connect("triage", "human", label="other")
chain.connect("triage", "human")          # default: refusal or low confidence
```

- **One edge label per option.** The validator reports an option no edge labels,
  just as it does for an unlabelled `conditions` handle.
- **A refusal, or a confidence under `min_confidence`, takes the default edge.**
  The chain never guesses a branch.
- **Boolean options route on `"True"` / `"False"` labels.** Use
  `Choice(options=[True, False])` for a yes/no gate.
- **`decision=Choice(...)` is a shorthand** for `{"question": ...}`.
- **`llm` takes shareable `LLMClient` fields only** (*changed in 1.89.0*). The
  config is serialized with the chain, so an `api_key` or other credential
  raises at `add_node`; the key comes from `OPENAI_API_KEY`.
- **The node's result** is `{"matched": "<label>", "decision": {"choice",
  "confidence", "refused"}}`, available in `ChainResult.node_results`.
- **It serialises.** The question is stored in its wire form and `llm` as kwargs,
  so the chain round-trips through `to_dict()` / `from_dict()`. That's also why
  `llm` takes kwargs rather than a live client.
- **A failed call fails the node**, like any other node error.

See [`103_decision_routing.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/103_decision_routing.py)
and the call-centre walkthrough in [`107_call_center_chain.py`](https://github.com/fastaifoundry/fastaiagent-sdk/blob/main/examples/107_call_center_chain.py).
In the trace, the triage decision comes first, then only the branch it chose:

![Chain trace: the triage decision, then the chosen agent](../ui/screenshots/decisions-05-chain-trace.png)

## Chain Validation

Validate chain structure before execution:

```python
errors = chain.validate()
if errors:
    for e in errors:
        print(f"Error: {e}")
else:
    print("Chain is valid")
```

Checks for:
- Missing edge targets (referencing nonexistent nodes)
- Orphaned nodes (no incoming or outgoing edges)
- Loop edges whose `max_iterations` is below 1
- A loop drawn with ordinary edges (no `max_iterations` or `exit_condition` on the edge that goes
  back): the executor never follows it, so this is reported instead of silently skipped (1.105.0),
  and since 1.106.0 a run refuses the chain with the same message before any node runs. See
  [Cyclic Workflows](cyclic-workflows.md).
- Routing ambiguity (more than one default edge; an unlabeled condition handle)
- **Nodes with nothing to run** — an agent node with no agent, a tool node with
  no tool, a transformer with no template, a parallel node with no children, a
  condition node with no conditions

The last group is new in 1.67.0 and is the design-time half of a run-time
refusal: the executor now raises on each of them, and `validate()` is the same
finding reported before the run starts and before the model bill. An approval
gate is deliberately *not* in the list — its handler is an argument to
`execute()`, so at validate() time there is nothing yet to be missing.

## Middleware on a chain

`Chain(..., middleware=[...])` (1.91.0) runs the middleware outermost around
every **agent node** — outside that agent's own middleware, without changing the
agent — and wraps every **tool node** in `wrap_tool`, so a middleware can time,
budget, retry or answer a tool node exactly as it does an agent's tool call:

```python
from fastaiagent import AgentMiddleware, ToolBudget
from fastaiagent.chain import Chain

class Audit(AgentMiddleware):
    async def wrap_tool(self, ctx, tool, args, call_next):
        print("tool", tool.name, args)
        return await call_next(tool, args)

chain = Chain("billing-flow", middleware=[Audit(), ToolBudget(max_calls=10)])
```

The middleware's `ctx.state` is one dict per middleware for the whole execution
— the `ToolBudget` above counts tool nodes and every agent node's tool calls
together — and starts afresh on `resume`. A chain without `middleware=` runs its
nodes exactly as before. See
[Middleware on teams and chains](../agents/middleware.md#middleware-on-teams-and-chains).

## Tool Node State Behavior

When a tool node executes, its return value is wrapped in `{"output": <return_value>, "error": None}` and merged into chain state. This means each successive tool node **overwrites** `state.output` with its own wrapped result.

!!! warning "A tool node whose tool could not run fails the run (1.78.0)"
    If the tool reports an error — its arguments fail validation, it has no
    function, an MCP server answers `isError` — the executor raises
    `ChainError` naming the node, the nodes after it do not run, and a
    checkpointed run is marked `failed` (so it can be fixed and resumed). A tool
    that *raises* already failed the run. Until 1.78.0 a *returned* error was
    stored as `{"output": None, "error": "..."}`, downstream nodes ran on it,
    and the run reported `status="completed"`.

    The common trigger is `input_mapping`: templates render state values as
    strings, so `{"amount": "{{state.amount}}"}` with a missing or non-numeric
    `state.amount` fails a tool declared `amount: int`.

**The tool's own execution policy applies** (1.78.0): a tool node runs its tool
the way the agent loop does, so the tool's `timeout`, `max_retries` /
`retry_delay` and `output_type` all take effect — a timeout or an `output_type`
mismatch fails the run, and a failing call is retried first. With `output_type`,
the value stored in state is the **JSON form** of the validated value (a Pydantic
model becomes a dict), because checkpoints are JSON. Before 1.78.0 a chain skipped
all three. See [Tools → execution policy](../tools/index.md#sync-vs-async).

If you need to thread a value across multiple tool nodes (e.g., a `seed_value` that step A produces and step C reads), put it on the **top-level state** via `initial_state` to `chain.execute()` or `modified_state` to `chain.resume()` — not as a return value from a tool node. Top-level state keys persist because nothing overwrites them.

```python
# This is fragile — step_c can't reliably read step_a's output
# because step_b's output overwrites state.output

# This is reliable — seed_value persists at the top level
result = chain.execute({"seed_value": "original", "message": "go"})
# In the tool node, read via input_mapping:
#   input_mapping={"seed": "{{state.seed_value}}"}
```

Agent nodes do not have this wrapping quirk — their output is stored under `_{node_id}_output` in state, preserving it across nodes.

## ChainResult

Every chain execution returns a `ChainResult`:

| Field | Type | Description |
|-------|------|-------------|
| `output` | `Any` | Final node's output, as that node returned it. For an agent node this is a dict, `{"output": <text>, "tool_calls": [...]}`, so the text is `result.output["output"]` |
| `final_state` | `dict` | Chain state after all nodes complete |
| `execution_id` | `str` | UUID for checkpointing and resume |
| `node_results` | `dict` | Map of node_id -> output for each executed node. Same shape as `output`: an agent node's entry is `{"output": ..., "tool_calls": [...]}`, a tool node's is `{"output": ..., "error": ...}` |
| `status` | `str` | `"completed"`, `"paused"`, `"rejected"`, or `"cancelled"` (1.93.0) |

```python
result = chain.execute({"message": "Hello"})

# Access individual node outputs
for node_id, output in result.node_results.items():
    print(f"{node_id}: {output}")
```

## Cancelling a run

Since 1.93.0 a chain run can be stopped from anywhere in the process, any thread
included:

```python
task = asyncio.create_task(chain.aexecute({"message": "Hi"}, execution_id="job-7"))
...
chain.cancel("job-7")   # True if the run was in progress
result = await task     # result.status == "cancelled"
```

- It stops at once, inside an agent or tool node. A blocking synchronous tool
  node cannot be interrupted; the stop lands when it returns, and no later node
  starts.
- The run-end checkpoint ends `failed` with `state_snapshot["run_reason"] ==
  "cancelled"`, as an agent's does. An agent node that runs out of its own
  `timeout_seconds` fails the chain with `run_reason == "timeout"`.
- Cancelling an agent node's own run (its id is `ctx.run.execution_id` in its
  tools) cancels the chain. Before 1.93.0 the next node ran on the cancelled
  node's empty output and the chain reported `completed`.
- `Chain.cancel`, `Agent.cancel` and `Swarm.cancel` share one registry of runs in
  progress, so any of them stops a run by its id.

Each tool node is traced as a `tool.<name>` span under the `chain.<name>` root
(since 1.93.0; before, tool nodes left no span), with `tool.status`, and
`tool.args` / `tool.result` unless `FASTAIAGENT_TRACE_PAYLOADS=0`.

## Serialization

Chains serialize to a ReactFlow-compatible JSON format (used by the platform visual editor):

```python
# Serialize
data = chain.to_dict()
# {
#   "name": "my-pipeline",
#   "nodes": [{"id": "a", "type": "agent", "label": "A", "position": {"x": 0, "y": 0}, ...}],
#   "edges": [{"source": "a", "target": "b", "is_cyclic": false, ...}],
#   "state_schema": {...}
# }

# Restore
chain = Chain.from_dict(data)
```

This canonical format can be used to serialize/deserialize chains for storage or transfer.

## Sync vs Async

```python
# Sync
result = chain.execute({"input": "data"})

# Async
result = await chain.aexecute({"input": "data"})

# Async resume
result = await chain.resume(execution_id="<id>")
```

`Chain.resume` is a coroutine; there is no synchronous form, so call it with
`await` (or `asyncio.run(...)`). `chain.aresume(...)` is an alias for it.
(`Agent.resume` is the synchronous one.)

## Error Handling

```python
from fastaiagent import (
    ChainError,                   # Base chain error
    ChainCycleError,              # Cycle exceeded max_iterations
    ChainCheckpointError,         # Checkpoint save/load failed
    ChainStateValidationError,    # State failed schema validation
)

try:
    result = chain.execute({"input": "data"})
except ChainCycleError as e:
    print(f"Cycle limit hit: {e}")
except ChainStateValidationError as e:
    print(f"Invalid state: {e}")
except ChainCheckpointError as e:
    print(f"Checkpoint error: {e}")
```

## Complete Example

A support pipeline with classification, conditional routing, retry loop, and approval:

```python
from fastaiagent import Agent, Chain, LLMClient
from fastaiagent.chain import NodeType

llm = LLMClient(provider="openai", model="gpt-4.1")

chain = Chain(
    "support-pipeline",
    state_schema={
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "category": {"type": "string"},
        },
        "required": ["message"],
    },
)

# Nodes
chain.add_node("classify", agent=Agent(name="classifier",
    system_prompt="Classify the support request. Set category.", llm=llm))
chain.add_node("research", agent=Agent(name="researcher",
    system_prompt="Research the issue thoroughly.", llm=llm))
chain.add_node("draft", agent=Agent(name="drafter",
    system_prompt="Draft a helpful response.", llm=llm))
chain.add_node("review", type=NodeType.hitl)
chain.add_node("send", agent=Agent(name="sender",
    system_prompt="Finalize and send the response.", llm=llm))

# Flow
chain.connect("classify", "research")
chain.connect("research", "draft")
chain.connect("draft", "review")
chain.connect("review", "send")

result = chain.execute(
    {"message": "My order hasn't arrived"},
    hitl_handler=lambda n, c, s: True,  # Auto-approve for demo
)
print(result.output["output"])  # "send" is an agent node, so output is {"output": ..., "tool_calls": [...]}
```

---

## Dependency injection — `RunContext`

Pass a `RunContext` to `chain.execute(...)` / `chain.aexecute(...)` to make
shared dependencies available to every tool and agent node, identical to the
contract you'd use on a plain Agent:

```python
from dataclasses import dataclass
import fastaiagent as fa
from fastaiagent.chain import Chain, NodeType

@dataclass
class Deps:
    db: ...           # connection pool, API clients, tenant id, etc.

@fa.tool()
def write_record(payload: dict, ctx: fa.RunContext[Deps]) -> dict:
    return ctx.state.db.insert(payload)

chain = Chain("ingest", checkpoint_enabled=True)
chain.add_node("persist", tool=write_record,       # type inferred from tool=
               input_mapping={"payload": "{{state.input}}"})

ctx = fa.RunContext(state=Deps(db=my_pool))
result = await chain.aexecute({"input": {...}}, context=ctx)
```

Context flows through:

- every **tool** node — `tool.aexecute(args, context=ctx)`
- every **agent** node — `agent.arun(input, context=ctx)`
- every **parallel** child agent
- recursive cycle re-entries via cyclic edges
- **resume** runs — pass the same context to `chain.aresume(execution_id, ..., context=ctx)` so a tool re-firing after `interrupt()` still sees `ctx.state`

Context-propagation is opt-in: tools whose `ctx` parameter has a default of `None` continue to run unchanged when no context is supplied.

---

## Next Steps

- [Cyclic Workflows](cyclic-workflows.md) — Retry loops, max iterations, and exit conditions
- [Checkpointing](checkpointing.md) — Save and resume chain execution
- [Human-in-the-Loop](hitl.md) — Pause chains for human approval
- [Agents](../agents/index.md) — Core agent documentation
- [Platform Sync](../platform/index.md) — Push chains to the platform visual editor
