"""Every document type an agent takes, in every place a document is saved or handed on.

``File`` came after ``Image`` and ``PDF``, and three places did not know it: a chain or
swarm that saves its progress failed, a swarm's next agent did not get the document, and
the input text in traces, guardrails and memory left it out. The tests had ``Image`` and
``PDF`` only. The samples here are checked against ``ContentPart``, so a new type fails
until it has one, and then runs through all of this.

Real chains, swarms, ``SQLiteCheckpointer`` and traces; the offline ``FunctionModel``.
Real models: ``tests/e2e/test_every_document_type_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, get_args

import pytest

import fastaiagent as fa
from fastaiagent import PDF, File, Image
from fastaiagent.chain.state import ChainState
from fastaiagent.guardrail.guardrail import Guardrail, GuardrailPosition
from fastaiagent.multimodal.types import ContentPart
from fastaiagent.testing import FunctionModel

FIXTURES = Path(__file__).parent / "fixtures" / "multimodal"
CONTRACT = FIXTURES / "contract.pdf"

#: How to make one, and how the input text names it.
SAMPLES: dict[str, tuple[Any, str]] = {
    "image": (lambda: Image.from_file(FIXTURES / "cat.jpg"), "[image:image/jpeg:"),
    "pdf": (lambda: PDF.from_file(CONTRACT), "[pdf:"),
    "file": (lambda: File.from_path(CONTRACT), "[file:application/pdf:"),
    "file-not-text": (
        lambda: File.from_bytes(b"\xff\x00\x81", mime_type="audio/wav"),
        "[file:audio/wav:3b]",
    ),
    "file-id": (
        lambda: File.from_file_id("file-1", mime_type="text/csv"),
        "[file:text/csv:id=file-1]",
    ),
}
#: What ``Agent.run`` takes as a ``File`` too.
RAW: dict[str, Any] = {"path": lambda: CONTRACT, "bytes": CONTRACT.read_bytes}

every_type = pytest.mark.parametrize("kind", list(SAMPLES))


def test_there_is_a_sample_of_every_type() -> None:
    assert {type(make()) for make, _ in SAMPLES.values()} == set(get_args(ContentPart)) - {str}


# --- Chains -------------------------------------------------------------------------


def _ask() -> str:
    """Ask a person."""
    return "yes" if fa.interrupt("approve", {}).approved else "no"


@every_type
def test_a_chain_resumes_with_the_document(kind: str, isolated_local_db: Path) -> None:
    doc = SAMPLES[kind][0]()

    def chain() -> fa.Chain:
        c = fa.Chain("doc", checkpointer=fa.SQLiteCheckpointer(str(isolated_local_db)))
        c.add_node("before", tool=fa.FunctionTool(name="before", fn=lambda: "ok"))
        c.add_node("ask", tool=fa.FunctionTool(name="ask", fn=_ask))
        c.connect("before", "ask")
        return c

    state = {"doc": doc, "deep": {"list": [doc]}}
    assert chain().execute(state, execution_id="run").status == "paused"
    done = asyncio.run(chain().aresume("run", resume_value=fa.Resume(approved=True)))

    assert done.status == "completed"
    saved = fa.SQLiteCheckpointer(str(isolated_local_db)).list("run")
    assert len(saved) >= 3
    for row in saved:
        back = ChainState(row.state_snapshot)
        assert back["doc"] == doc
        assert back["deep"]["list"] == [doc]


@every_type
def test_a_step_can_return_the_document(kind: str, isolated_local_db: Path) -> None:
    doc = SAMPLES[kind][0]()
    c = fa.Chain("doc", checkpointer=fa.SQLiteCheckpointer(str(isolated_local_db)))
    c.add_node("make", tool=fa.FunctionTool(name="make", fn=lambda: doc))

    result = c.execute({}, execution_id="run")

    assert result.status == "completed"
    assert result.output["output"] == doc


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "not-saved"])
def test_a_file_is_still_a_file_in_final_state(saved: bool, isolated_local_db: Path) -> None:
    """Saving it does not change what the caller gets."""
    doc = File.from_path(CONTRACT)
    c = fa.Chain("doc", checkpoint_enabled=saved)
    c.add_node("s", tool=fa.FunctionTool(name="s", fn=lambda: "ok"))

    assert c.execute({"doc": doc}).final_state["doc"] == doc


def test_a_dict_of_the_users_own_stays_a_dict(isolated_local_db: Path) -> None:
    """``file.to_dict()`` in the state was the way round the failure. It still works."""
    own = File.from_path(CONTRACT).to_dict()
    got: list[str] = []
    c = fa.Chain("doc", checkpointer=fa.SQLiteCheckpointer(str(isolated_local_db)))
    c.add_node(
        "read",
        tool=fa.FunctionTool(name="read", fn=lambda doc: got.append(doc)),
        input_mapping={"doc": "{{state.doc}}"},
    )

    result = c.execute({"doc": own}, execution_id="run")

    assert json.loads(got[0]) == own
    assert result.final_state["doc"] == own
    assert fa.SQLiteCheckpointer(str(isolated_local_db)).list("run")[0].state_snapshot["doc"] == own


# --- Swarms -------------------------------------------------------------------------


def _swarm(seen: list[Any], store: Path | None, *, pause: bool = False) -> fa.Swarm:
    def reader(messages: list[Any]) -> Any:
        if pause and messages[-1].role.value != "tool":
            return "", [{"name": "ask", "arguments": {}}]
        seen.append(next(m.content for m in messages if m.role.value == "user"))
        return "read"

    def desk(messages: list[Any]) -> Any:
        return "", [{"name": "handoff_to_reader", "arguments": {"reason": "a document"}}]

    tools = [fa.FunctionTool(name="ask", fn=_ask)] if pause else []
    return fa.Swarm(
        name="docs",
        agents=[
            fa.Agent(name="desk", llm=FunctionModel(desk)),
            fa.Agent(name="reader", llm=FunctionModel(reader), tools=tools),
        ],
        entrypoint="desk",
        checkpointer=fa.SQLiteCheckpointer(str(store)) if store else None,
    )


async def _drain(swarm: fa.Swarm, value: Any) -> None:
    async for _ in swarm.astream(value):
        pass


RUNS = {
    "run": lambda swarm, value: swarm.run(value),
    "stream": lambda swarm, value: swarm.stream(value),
    "astream": lambda swarm, value: asyncio.run(_drain(swarm, value)),
}


@pytest.mark.parametrize("traced", [True, False], ids=["traced", "untraced"])
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "not-saved"])
@pytest.mark.parametrize("how", list(RUNS))
@pytest.mark.parametrize("kind", [*SAMPLES, *RAW])
def test_the_next_agent_of_a_swarm_gets_the_document(
    kind: str,
    how: str,
    saved: bool,
    traced: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_local_db: Path,
) -> None:
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_TRACE_ENABLED", "1" if traced else "0")
    reset_config()
    make = RAW[kind] if kind in RAW else SAMPLES[kind][0]
    want = {"path": File.from_path(CONTRACT), "bytes": File.from_bytes(CONTRACT.read_bytes())}
    doc = want[kind] if kind in want else make()

    for value in (make(), ["What is this?", make()]):
        seen: list[Any] = []
        RUNS[how](_swarm(seen, tmp_path / "ckpt.db" if saved else None), value)
        assert isinstance(seen[0], list), f"the reader got text only: {str(seen[0])[:120]}"
        assert seen[0][-1] == doc


@pytest.mark.parametrize("kind", [*SAMPLES, *RAW])
def test_a_resumed_swarm_still_has_the_document(
    kind: str, tmp_path: Path, isolated_local_db: Path
) -> None:
    make = RAW[kind] if kind in RAW else SAMPLES[kind][0]
    store = tmp_path / "ckpt.db"
    seen: list[Any] = []

    paused = _swarm(seen, store, pause=True).run(make())
    assert paused.status == "paused"
    done = _swarm(seen, store, pause=True).resume(
        paused.execution_id, resume_value=fa.Resume(approved=True)
    )

    assert done.status == "completed"
    last = seen[-1][-1]
    assert isinstance(last, tuple(get_args(ContentPart))) and not isinstance(last, str)
    assert last.data == (make().data if kind in SAMPLES else CONTRACT.read_bytes())


# --- The input as text --------------------------------------------------------------


@every_type
def test_the_input_text_names_the_document(kind: str, project_local_db: Path) -> None:
    make, name = SAMPLES[kind]
    judged: list[str] = []

    def look(text: str) -> bool:
        judged.append(text)
        return True

    memory = fa.AgentMemory()
    agent = fa.Agent(
        name="a",
        llm=FunctionModel(lambda messages: "ok"),
        guardrails=[Guardrail(name="look", position=GuardrailPosition.input, fn=look)],
        memory=memory,
    )

    agent.run([make()])

    assert judged and judged[0].startswith(name)
    assert str(memory.get_context()[0].content).startswith(name)

    from fastaiagent.trace.otel import get_tracer_provider

    get_tracer_provider().force_flush()
    with sqlite3.connect(project_local_db) as conn:
        rows = conn.execute("SELECT attributes FROM spans WHERE parent_span_id IS NULL").fetchall()
    conn.close()
    assert [json.loads(r[0])["agent.input"] for r in rows] == [judged[0]]
