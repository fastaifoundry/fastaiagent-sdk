"""Example 36 — Multi-agent chain as a single trace.

Demonstrates the 0.8 workflow-root behavior: a Chain with two Agents
emits ONE trace with a `chain.<name>` root span wrapping the two child
`agent.*` spans (which in turn wrap their LLM call spans).

The summariser works on the researcher's output, so its node passes
``input="{{node_results.research.output}}"`` (1.105.0). Without ``input=`` an
agent node is given the chain's input.

Prereqs:
    pip install 'fastaiagent[ui,openai]'
    export OPENAI_API_KEY=...

Run:
    python examples/36_chain_workflow.py
    fastaiagent ui          # Workflow badge shows "chain" in the traces list
"""

from __future__ import annotations

import os

from fastaiagent import Agent, LLMClient
from fastaiagent.chain import Chain


def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is required to run this example.")

    llm = LLMClient(provider="openai", model="gpt-5.4-mini")

    researcher = Agent(
        name="researcher",
        system_prompt=("Given a topic, write 2 crisp bullet points with the key facts. Be brief."),
        llm=llm,
    )
    summariser = Agent(
        name="summariser",
        system_prompt=(
            "Given research bullet points, write a one-sentence summary in plain English."
        ),
        llm=llm,
    )

    chain = Chain(name="research-then-summarise")
    chain.add_node("research", agent=researcher)  # given the chain's input (the topic)
    chain.add_node(
        "summarise",
        agent=summariser,
        # Without input= the summariser would get the topic too, never the bullets.
        input="{{node_results.research.output}}",
    )
    chain.connect("research", "summarise")

    print("► running chain research-then-summarise")
    result = chain.execute({"message": "The history of SQLite"})

    print("\nresearch:", result.node_results["research"]["output"][:300])
    print("\nsummary: ", result.node_results["summarise"]["output"][:300])
    print("\nOne trace, tree of spans:")
    print("    chain.research-then-summarise")
    print("      agent.researcher")
    print("        llm.chat")
    print("      agent.summariser")
    print("        llm.chat")
    print("\nOpen `fastaiagent ui` — the Workflow column shows this as a 'chain'.")
    print(
        "\nTo render the topology view, register the chain with the UI server:\n"
        "    from fastaiagent.ui.server import build_app\n"
        "    app = build_app(runners=[chain])\n"
        "    uvicorn.run(app, host='127.0.0.1', port=7843)\n"
        "Then visit http://127.0.0.1:7843/workflows/chain/research-then-summarise"
    )


if __name__ == "__main__":
    main()
