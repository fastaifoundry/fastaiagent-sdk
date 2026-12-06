"""A loop edge's ``condition=`` is read (1.111.0).

``connect("retry", "draft", condition="{{state.retry_count}} < 3", max_iterations=10)`` took
``condition=`` and ignored it on a loop edge: only ``max_iterations`` and ``exit_condition``
were read. A GitHub Copilot run in the 2026-12 skills audit built "draft, review, go back at
most twice" this way, with a counter node; the loop never stopped on the counter, ran to the
cap and raised ``ChainCycleError``, and the assistant gave up and unrolled the loop by hand.

The loop edge now goes back only while its condition holds; when it does not, the chain carries
on to the source's other edges, as with any edge. Not taking it does not count as a pass.

No mocks: real chains, real ``@node`` tool nodes, scripted models.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent, Chain, ChainCycleError, node
from fastaiagent.testing import TestModel


@node(output_key="retry_count")
def count_retry(retry_count: str = "0") -> int:
    return int(retry_count) + 1


@node(output_key="final")
def finish(draft: str, review: str, retry_count: str = "0") -> dict[str, Any]:
    return {"approved": review.startswith("PASS"), "reply": draft, "retries": int(retry_count)}


def _workflow(
    reviews: list[str],
    *,
    checkpoint: bool = False,
    exit_condition: str | None = None,
    cap: int = 10,
) -> tuple[Chain, TestModel]:
    """draft -> review -> (FAIL) retry -> draft while retry_count < 3; else -> finalize."""
    drafts = TestModel(response=[f"draft v{i}" for i in range(1, 30)])
    chain = Chain("reply", checkpoint_enabled=checkpoint)
    chain.add_node(
        "draft",
        agent=Agent(name="d", llm=drafts),
        input="Email: {{state.email}}\nLast review: {{node_results.review.output}}",
    )
    chain.add_node(
        "review",
        agent=Agent(name="r", llm=TestModel(response=reviews)),
        input="Review: {{node_results.draft.output}}",
    )
    chain.add_node(
        "retry", node=count_retry, input_mapping={"retry_count": "{{state.retry_count}}"}
    )
    chain.add_node(
        "finalize",
        node=finish,
        input_mapping={
            "draft": "{{node_results.draft.output}}",
            "review": "{{node_results.review.output}}",
            "retry_count": "{{state.retry_count}}",
        },
    )
    chain.connect("draft", "review")
    chain.connect("review", "retry", condition="{{node_results.review.output}} startswith FAIL")
    chain.connect("review", "finalize", condition="{{node_results.review.output}} startswith PASS")
    chain.connect(
        "retry",
        "draft",
        condition="{{state.retry_count}} < 3",
        max_iterations=cap,
        exit_condition=exit_condition,
    )
    chain.connect("retry", "finalize")
    return chain, drafts


def _final(result: Any) -> dict[str, Any]:
    return result.final_state["final"]


@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("run", ["execute", "aexecute"])
def test_the_loop_stops_on_its_condition_and_the_chain_carries_on(
    isolated_local_db: Path, checkpoint: bool, run: str
) -> None:
    chain, drafts = _workflow(["FAIL: one"] * 10, checkpoint=checkpoint)
    state = {"email": "Where is my order?", "retry_count": 0}
    if run == "execute":
        result = chain.execute(state)
    else:
        result = asyncio.run(chain.aexecute(state))
    assert result.status == "completed"
    assert len(drafts.calls) == 3, "the first draft and two redrafts"
    assert _final(result) == {"approved": False, "reply": "draft v3", "retries": 3}


def test_a_review_that_passes_ends_the_loop_early(isolated_local_db: Path) -> None:
    chain, drafts = _workflow(["FAIL: one", "PASS: good"])
    result = chain.execute({"email": "hi", "retry_count": 0})
    assert len(drafts.calls) == 2
    assert _final(result) == {"approved": True, "reply": "draft v2", "retries": 1}


def test_the_exit_condition_still_leaves_while_the_condition_holds(
    isolated_local_db: Path,
) -> None:
    chain, drafts = _workflow(
        ["FAIL: one"] * 10, exit_condition="{{node_results.retry.output}} >= 2"
    )
    result = chain.execute({"email": "hi", "retry_count": 0})
    assert len(drafts.calls) == 2, "left on the exit condition at the second retry"
    assert _final(result)["retries"] == 2


def test_the_cap_still_holds_when_the_condition_never_stops_it(isolated_local_db: Path) -> None:
    chain, drafts = _workflow(["FAIL: one"] * 10, cap=2)
    with pytest.raises(ChainCycleError, match=r"exceeded max_iterations \(2\)"):
        chain.execute({"email": "hi", "retry_count": 0})
    assert len(drafts.calls) == 2


def test_a_condition_that_does_not_hold_on_the_first_pass_takes_no_loop(
    isolated_local_db: Path,
) -> None:
    chain, drafts = _workflow(["FAIL: one"] * 10)
    result = chain.execute({"email": "hi", "retry_count": 7})
    assert len(drafts.calls) == 1
    assert _final(result)["retries"] == 8


def test_a_chain_loaded_from_a_dict_reads_it_too(isolated_local_db: Path) -> None:
    chain, _ = _workflow(["FAIL: one"] * 10)
    data = chain.to_dict()
    back_edges = [e for e in data["edges"] if e.get("is_cyclic")]
    assert back_edges and back_edges[0]["condition"] == "{{state.retry_count}} < 3"

    loaded = Chain.from_dict(data)
    drafts = TestModel(response=[f"loaded v{i}" for i in range(1, 30)])
    for n in loaded.nodes:
        if n.id == "draft":
            n.agent = Agent(name="d", llm=drafts)
        if n.id == "review":
            n.agent = Agent(name="r", llm=TestModel(response=["FAIL: one"] * 10))
        if n.id == "retry":
            n.tool = count_retry.tool
        if n.id == "finalize":
            n.tool = finish.tool
    result = loaded.execute({"email": "hi", "retry_count": 0})
    assert len(drafts.calls) == 3
    assert _final(result)["retries"] == 3
