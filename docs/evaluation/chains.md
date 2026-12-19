# Evaluating chains

A chain is agents joined by edges. The edges are your code: they route, loop and wait, and they
do what you wrote. The agents are where a chain can be wrong. So evaluate a chain in three parts:

1. **Each agent node**, as an agent: does it answer correctly, call the right tools, keep to its
   policy?
2. **The router**, as a classifier: does each kind of message reach the right node, including
   messages that belong to two routes or to none?
3. **The whole chain, end to end**, on a few cases: do the parts work together?

The examples use this support workflow: a classifier routes each message to a shipping agent
(which can look orders up) or a billing agent (which applies the refund policy).

```python
from fastaiagent import Agent, Chain, LLMClient, tool

llm = LLMClient(provider="openai", model="gpt-5.4-mini", max_retries=2)
POLICY = "Refunds: within 30 days of delivery, unworn items only. Nothing else is offered."


@tool(replay_class="read_only")
def order_status(order_id: str) -> str:
    """Look up the status and carrier of an order by its id (for example A1001)."""
    return {"A1001": "shipped, carrier UPS"}.get(order_id.strip().upper(), "No such order.")


classify = Agent(
    name="classify",
    llm=llm,
    system_prompt="Reply with exactly one lowercase word: shipping (where an order is) "
    "or billing (charges, refunds).",
)
shipping = Agent(name="shipping", llm=llm, tools=[order_status],
                 system_prompt="Answer shipping questions. Use order_status; never guess.")
billing = Agent(name="billing", llm=llm, system_prompt=f"Answer billing questions. {POLICY}")

chain = Chain("desk", checkpoint_enabled=False)
for node_id, agent in (("classify", classify), ("shipping", shipping), ("billing", billing)):
    chain.add_node(node_id, agent=agent, input="{{state.message}}")
chain.connect("classify", "shipping", condition="{{node_results.classify.output}} == shipping")
chain.connect("classify", "billing")
```

## Evaluate each agent node

A node's agent is an `Agent`, so everything on the other evaluation pages applies: `evaluate(
agent.run, ...)`, trajectory scorers, an `LLMJudge` that sees the tool calls, `repeats=`. When
the chain is built somewhere you cannot reach the agents, `chain.nodes` has them:

```python
billing_agent = next(n.agent for n in chain.nodes if n.id == "billing")
```

**Give the node the input the chain gives it.** By default an agent node is handed the chain's
state as text: for `chain.execute({"message": "Refund?"})` it reads `{'message': 'Refund?'}`,
with every other state key. A node eval that sends the plain question tests an input production
never sends. Either set `input="{{state.message}}"` on the node, as above, so the chain hands it
the message alone, or send the eval the same text the chain does.

```python
from fastaiagent.eval import LLMJudge, ToolUsageAccuracy, evaluate

judge = LLMJudge(
    criteria="the reply follows the policy and states no fact the tools or the policy did not give",
    llm=LLMClient(provider="openai", model="gpt-5.4", max_retries=2),
    include_tool_calls=True,
    context=POLICY,
)
shipping_cases = [
    {"input": "Where is my order A1001?", "expected": "UPS", "expected_trajectory": ["order_status"]},
    {"input": "Where is order Z9?", "expected_trajectory": ["order_status"]},
]
billing_cases = [
    {"input": "I wore the shoes once. Can I get a refund?"},
    {"input": "Do you accept PayPal?"},
]
evaluate(shipping.run, shipping_cases, scorers=[ToolUsageAccuracy(), judge], repeats=3)
evaluate(billing.run, billing_cases, scorers=[judge], repeats=3)
```

## Evaluate the router

The classifier is an agent whose answer is a label, so `exact_match` against the label is the
check, with the same input the chain gives it. Most of the value is in the cases that are not
obvious:

```python
router_cases = [
    {"input": "Where is my order A1001?", "expected": "shipping"},
    {"input": "I was charged twice", "expected": "billing"},
    # boundary cases: messages that belong to both routes, or to neither
    {"input": "Refund my shipping fee for A1001", "expected": "billing"},
    {"input": "Return order A1003, it's unworn", "expected": "billing"},
    {"input": "Do you have the trail runner in size 11?", "expected": "billing"},
]
evaluate(classify.run, router_cases, scorers=["exact_match"], repeats=3)
```

In a real check of a workflow like this one, the obvious messages were routed right 150 times
out of 150, and "refund my shipping fee" went to shipping five times out of five. Only a
boundary case found that.

`exact_match` strips whitespace and nothing else, the same as the chain's `==` condition: a
classifier answering `Shipping` fails here exactly when it would take the wrong edge in the
chain.

## Evaluate the whole chain

`evaluate()` runs `chain.execute` directly when each row's `input` is the chain's initial state, a
dict (since 1.113.0):

```python
from fastaiagent.eval import evaluate, gate

end_to_end = [
    {"input": {"message": "Where is my order A1001?"}, "expected": "UPS",
     "expected_route": ["classify", "shipping"], "expected_trajectory": ["order_status"]},
    {"input": {"message": "Can I return worn shoes?"}, "expected_route": ["classify", "billing"]},
]
results = evaluate(
    chain.execute, end_to_end,
    scorers=["route_match", "contains", ToolUsageAccuracy(), judge], repeats=2,
)
print(gate(results, fail_under=["cases.pass_all_runs=1.0"], max_error_rate=0.1).describe())
```

From a `ChainResult`, `evaluate()` takes:

- **the answer**: the last node's text (an agent node's result is `{"output", "tool_calls"}`; the
  text is scored, not the dict);
- **the tool calls**: every node's, in the order the nodes ran, for trajectory scorers and
  `LLMJudge(include_tool_calls=True)`;
- **the route**: the ids of the nodes that ran, as `actual_route`. The built-in `route_match`
  scorer compares it with the row's `expected_route`: a list means exactly those nodes in that
  order, one id means that node ran.

`chain.execute("text")` raises a `ValueError` that says to pass a dict. The CLI accepts a chain
too: `fastaiagent eval run --agent app/flow.py:chain --dataset cases.jsonl --scorers route_match`,
with a dict `input` on each row.

## What to read next

- [Designing an eval that decides readiness](readiness.md): which cases to write and when a
  result counts.
- [Repeated runs](repeated-runs.md): `repeats=` and `cases.pass_all_runs`.
- [LLM-as-Judge](llm-judge.md): `include_tool_calls`, `context` and `calibrate_judge`.
