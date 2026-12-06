"""``from fastaiagent.chain import node, interrupt, idempotent`` works (1.111.0).

The three names are modules of ``fastaiagent.chain`` *and* the functions in them,
so that import gave the module: ``@node(...)`` raised ``TypeError: 'module' object
is not callable`` and ``interrupt(...)`` failed only when a run reached the gate.
The 2026-12 skills audit found coding assistants guessing exactly this import
(``NodeType`` and ``Chain`` *do* come from ``fastaiagent.chain``). Calling one of
these modules now calls its function; the modules stay modules.

Real ``Chain`` and ``SQLiteCheckpointer``; no model.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

import fastaiagent
from fastaiagent import Chain, Resume
from fastaiagent.chain import idempotent, interrupt, node
from fastaiagent.chain.node import Node
from fastaiagent.checkpointers.sqlite import SQLiteCheckpointer


@pytest.mark.asyncio
async def test_a_chain_built_from_the_submodule_imports_pauses_and_resumes(
    tmp_path: Path,
) -> None:
    charges: list[str] = []

    @idempotent
    def charge(amount: str) -> str:
        charges.append(amount)
        return f"ch_{len(charges)}"

    @node(output_key="receipt")
    def pay(amount: str) -> str:  # a mapped template renders to a string
        receipt = charge(amount)
        decision = interrupt("confirm", {"receipt": receipt})
        return f"{receipt}:{'ok' if decision.approved else 'no'}"

    assert isinstance(pay, Node)
    chain = Chain("pay", checkpointer=SQLiteCheckpointer(str(tmp_path / "cp.db")))
    chain.add_node("pay", node=pay, input_mapping={"amount": "{{state.amount}}"})

    paused = await chain.aexecute({"amount": 40}, execution_id="run-1")
    assert paused.status == "paused"
    done = await chain.aresume("run-1", resume_value=Resume(approved=True))
    assert done.status == "completed"
    assert done.final_state["receipt"] == "ch_1:ok"
    assert charges == ["40"], "the idempotent side effect ran again on resume"


def test_idempotent_with_arguments_through_the_module() -> None:
    @idempotent(key_fn=lambda x: str(x))
    def double(x: int) -> int:
        return x * 2

    assert double(4) == 8  # outside a run: no caching, the body runs


def test_the_names_are_still_the_modules() -> None:
    for name, func in (
        ("node", fastaiagent.node),
        ("interrupt", fastaiagent.interrupt),
        ("idempotent", fastaiagent.idempotent),
    ):
        mod = importlib.import_module(f"fastaiagent.chain.{name}")
        assert getattr(fastaiagent.chain, name) is mod
        assert getattr(mod, name) is func
    # The module's other names are where they were.
    from fastaiagent.chain.idempotent import IdempotencyError
    from fastaiagent.chain.interrupt import InterruptSignal

    assert issubclass(IdempotencyError, Exception)
    assert issubclass(InterruptSignal, Exception)


def test_patching_the_function_reaches_a_call_through_the_module(monkeypatch) -> None:
    import fastaiagent.chain.interrupt as interrupt_module

    monkeypatch.setattr(interrupt_module, "interrupt", lambda reason, context: reason)
    assert interrupt("why", {}) == "why"
