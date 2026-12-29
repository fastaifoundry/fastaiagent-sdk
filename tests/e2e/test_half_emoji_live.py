"""Live gate for the 1.115.0 fix: text cut in the middle of an emoji.

Real models: each case crashed the run, lost the approval or broke the page before.
Offline cases, and what must not change: ``tests/test_half_emoji.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
#: What another system leaves when it cuts text in the middle of an emoji.
HALF = str(json.loads('"The delivery was fantastic \\ud83d"'))
MARK = "The delivery was fantastic \ufffd"


@pytest.fixture(autouse=True)
def _own_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace.otel import reset as reset_tracer

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    reset_tracer()
    yield
    fa.disconnect()
    reset_config()
    reset_tracer()


def _llm(provider: tuple[str, str]) -> Any:
    from fastaiagent import LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        return LLMClient(provider=vendor, model=model)
    return LLMClient(provider=vendor, model=model, reasoning="none")


def _agent(provider: tuple[str, str], *tools: Callable[..., Any], **kwargs: Any) -> Any:
    import fastaiagent as fa

    return fa.Agent(
        name="sdk-half-emoji",
        llm=_llm(provider),
        tools=[fa.FunctionTool(name=t.__name__, fn=t) for t in tools],
        **kwargs,
    )


def _store(tmp_path: Path) -> Any:
    from fastaiagent import SQLiteCheckpointer

    return SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))


def _answer(agent: Any, question: str, stream: bool, **kwargs: Any) -> str:
    if not stream:
        return str(agent.run(question, **kwargs).output)

    async def read() -> str:
        return "".join([getattr(e, "text", "") async for e in agent.astream(question, **kwargs)])

    return asyncio.run(read())


both_ways = pytest.mark.parametrize("stream", [False, True], ids=["run", "astream"])
all_models = pytest.mark.parametrize("provider", PROVIDERS)


@all_models
@both_ways
def test_the_model_answers_a_message_with_it(provider: tuple[str, str], stream: bool) -> None:
    agent = _agent(provider, system_prompt=f"Answer yes or no. A good comment: {HALF}")
    answer = _answer(agent, f"Is this comment positive? {HALF}", stream)
    assert "yes" in answer.lower()


class _Comment(BaseModel):
    text: str


@all_models
@both_ways
@pytest.mark.parametrize("returned", [HALF, _Comment(text=HALF)], ids=["text", "pydantic"])
def test_the_model_reads_what_a_tool_returned(
    provider: tuple[str, str], stream: bool, returned: Any
) -> None:
    ran: list[int] = []

    def fetch_comment(comment_id: int) -> Any:
        """Fetch a customer comment."""
        ran.append(comment_id)
        return returned

    agent = _agent(
        provider, fetch_comment, system_prompt="Fetch the comment, then answer in one word."
    )
    answer = _answer(agent, "What does comment 7 say was fantastic?", stream)
    assert "delivery" in answer.lower() and ran == [7]


@all_models
def test_a_run_stuck_on_it_before_the_upgrade_finishes(
    provider: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent.llm import client

    ran: list[int] = []

    def fetch_comment(comment_id: int) -> str:
        """Fetch a customer comment."""
        ran.append(comment_id)
        return HALF

    agent = _agent(
        provider,
        fetch_comment,
        system_prompt="Fetch the comment, then answer in one word.",
        checkpointer=_store(tmp_path),
    )
    with monkeypatch.context() as before:  # 1.114.0
        before.setattr(client, "whole_text", lambda body: body)
        with pytest.raises(UnicodeEncodeError):
            agent.run("What does comment 7 say was fantastic?", execution_id="stuck")
    result = asyncio.run(agent.aresume("stuck"))
    assert "delivery" in result.output.lower()
    assert ran == [7], "the tool is not run a second time"


def _refund_agent(provider: tuple[str, str], tmp_path: Path) -> Any:
    def refund(amount: int) -> str:
        """Refund a customer."""
        import fastaiagent as fa

        answer = fa.interrupt(reason=HALF, context={"amount": amount, "note": HALF})
        return f"refunded {amount}" if answer.approved else "refused"

    return _agent(
        provider,
        refund,
        system_prompt="Use the refund tool for every refund, then repeat what it said.",
        checkpointer=_store(tmp_path),
    )


@all_models
@both_ways
def test_a_run_pauses_and_goes_on_with_it_in_the_reason(
    provider: tuple[str, str], stream: bool, tmp_path: Path
) -> None:
    from fastaiagent import Resume

    agent = _refund_agent(provider, tmp_path)
    _answer(agent, "Refund 50 dollars.", stream, execution_id="p")
    assert [p.reason for p in _store(tmp_path).list_pending_interrupts()] == [MARK]
    result = asyncio.run(agent.aresume("p", resume_value=Resume(approved=True)))
    assert result.status == "completed" and "refunded 50" in result.output.lower()


@all_models
def test_the_plane_gets_an_approval_by_such_a_name(
    provider: tuple[str, str], tmp_path: Path
) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent.trace.hitl_export import HitlEventStore, get_hitl_exporter

    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        export_traces=False,
        auto_register=False,
    )
    run = f"sdk-half-emoji-{uuid.uuid4().hex[:8]}"
    agent = _refund_agent(provider, tmp_path)
    assert agent.run("Refund 50 dollars.", execution_id=run).status == "paused"
    approved = fa.Resume(approved=True, metadata={"resolver": "Sam \ud83d"})
    assert asyncio.run(agent.aresume(run, resume_value=approved)).status == "completed"

    get_hitl_exporter().export([])
    store = HitlEventStore()
    rows = store._db.fetchall("SELECT * FROM hitl_events WHERE run_id = ?", (run,))
    store.close()
    events = {r["event_type"]: (r["synced"], HitlEventStore._row_to_event(r)) for r in rows}
    assert {kind: synced for kind, (synced, _) in events.items()} == {"paused": 1, "resolved": 1}
    assert events["resolved"][1].resolver == "Sam \ufffd"
    for _, event in events.values():
        assert _plane_holds(event.to_wire())


def _plane_holds(event: dict[str, Any]) -> bool:
    """Whether the plane already has it: it counts a second copy as 0 new ones."""
    for _ in range(10):
        answer = httpx.post(
            f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/hitl/events",
            headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]},
            json={"events": [event]},
            timeout=20,
        )
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    assert answer.status_code == 201, answer.text[:200]
    return bool(answer.json() == {"ingested": 0})


@all_models
def test_the_model_uses_a_fact_and_a_document_with_it(
    provider: tuple[str, str], tmp_path: Path
) -> None:
    import fastaiagent as fa
    from fastaiagent.kb.embedding import OpenAIEmbedder

    memory = fa.Memory(location="sqlite", agent_id="sdk-half-emoji")
    memory.persist("The customer's dog is called Biscuit \ud83d", tier="user", id="u1")
    (fact,) = memory.retrieve(tier="user", id="u1")

    kb = fa.LocalKB(name="half", path=str(tmp_path / "kb"), embedder=OpenAIEmbedder())
    kb.add("Parcels to Norway take nine days \ud83d")
    (hit,) = kb.search("How long to Norway? \ud83d")

    agent = _agent(provider, system_prompt=f"Facts: {fact.fact}. {hit.chunk.content}")
    answer = agent.run("The dog's name, and the days to Norway? Be brief.").output.lower()
    assert "biscuit" in answer and ("nine" in answer or "9" in answer)


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[str]:
    """The real ``fastaiagent ui`` in its own process."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    command = "from fastaiagent.cli.main import app; app()"
    args = ["ui", "start", "--no-auth", "--no-open", "--port", str(port)]
    with (tmp_path / "ui.log").open("w") as log:
        server = subprocess.Popen(
            [sys.executable, "-c", command, *args],
            stdout=log,
            stderr=log,
            cwd=Path(__file__).parents[2],
        )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            try:
                httpx.get(f"{url}/api/auth/status", timeout=2)
                break
            except httpx.TransportError:
                time.sleep(0.2)
        yield url
    finally:
        server.terminate()
        server.wait(10)


@all_models
def test_the_local_ui_shows_a_run_with_it(
    provider: tuple[str, str], tmp_path: Path, ui: str
) -> None:
    from fastaiagent import SQLiteCheckpointer
    from fastaiagent.eval import evaluate

    def fetch_comment(comment_id: int) -> str:
        """Fetch a customer comment."""
        return HALF

    agent = _agent(
        provider,
        fetch_comment,
        system_prompt="Fetch the comment, then answer in one word.",
        checkpointer=SQLiteCheckpointer(db_path=str(tmp_path / "local.db")),
    )
    result = agent.run("Is comment 7 positive?", execution_id="shown")
    case = {"input": f"Is this positive? {HALF}", "expected_output": "yes"}
    run = evaluate(lambda q: agent.run(q).output, [case], scorers=["exact_match"])

    pages = [
        f"traces/{result.trace_id}",
        f"traces/{result.trace_id}/spans",
        "executions/shown",
        f"evals/{run.run_id}",
    ]
    for page in pages:
        answer = httpx.get(f"{ui}/api/{page}", timeout=20)
        assert answer.status_code == 200 and MARK in answer.text, page
