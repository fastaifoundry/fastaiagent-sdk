"""Half an emoji no longer crashes a run, loses an approval or breaks a page (1.115.0).

A program that cuts text at a fixed length can leave one half of an emoji. Python holds
it as a lone surrogate, but it has no UTF-8 form: the request to the model, the row in
SQLite and the answer of the Local UI all raised ``UnicodeEncodeError``. A run whose tool
returned such text crashed after the tool had run, and crashed again on every resume.

What must not change matters as much: whole emojis, NaN, zero bytes and every other text
go out exactly as before, and the trace keeps what the tool really returned.

Real SQLite, real HTTP to a local server that answers like each provider, the real UI and
agent servers. On real models: ``tests/e2e/test_half_emoji_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

import fastaiagent as fa
from fastaiagent._internal.serialization import whole_text
from fastaiagent.client import _global_connection
from fastaiagent.llm import SystemMessage, UserMessage
from fastaiagent.trace import TraceStore, trace_context
from fastaiagent.trace.otel import reset as reset_tracer

HALF = "Great service \ud83d"
MARK = "Great service \ufffd"
WHOLE = "Great service \U0001f600"


@pytest.fixture(autouse=True)
def _own_tracer(isolated_local_db: Path) -> Iterator[None]:
    """Each test traces into its own database."""
    reset_tracer()
    yield
    reset_tracer()


# ── the function ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (HALF, MARK),
        ("\ude00 start", "\ufffd start"),
        ("\ud83d\ude00", "\U0001f600"),  # both halves, side by side
        ({"k" + HALF: [HALF, (HALF, 1)]}, {"k" + MARK: [MARK, (MARK, 1)]}),
    ],
)
def test_half_an_emoji_is_replaced_wherever_it_is(value: Any, expected: Any) -> None:
    clean = whole_text(value)
    assert clean == expected
    json.dumps(clean, ensure_ascii=False).encode()


@pytest.mark.parametrize(
    "value",
    [
        WHOLE,
        "a\x00b",
        "",
        1,
        None,
        b"\xed",
        float("nan"),
        {"a": [WHOLE, (1, float("nan"))]},
        object(),
    ],
    ids=repr,
)
def test_anything_else_is_the_very_same_object(value: Any) -> None:
    assert whole_text(value) is value


# ── requests to a model ────────────────────────────────────────────────────

_CHAT = {
    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_RESPONSES = {
    "status": "completed",
    "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
    ],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}
_ANTHROPIC = {
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
_GEMINI = {
    "candidates": [
        {"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}
    ],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
}
_OLLAMA = {"message": {"role": "assistant", "content": "ok"}, "done": True}
PROVIDERS = [
    pytest.param({"provider": "openai", "model": "gpt-4o"}, _CHAT, id="openai-chat"),
    pytest.param(
        {"provider": "openai", "model": "gpt-5.4-mini", "api": "responses"},
        _RESPONSES,
        id="openai-responses",
    ),
    pytest.param({"provider": "custom", "model": "m"}, _CHAT, id="openai-compatible"),
    pytest.param(
        {"provider": "anthropic", "model": "claude-haiku-5-5"}, _ANTHROPIC, id="anthropic"
    ),
    pytest.param({"provider": "gemini", "model": "gemini-3.5-flash"}, _GEMINI, id="gemini"),
    pytest.param({"provider": "ollama", "model": "llama3"}, _OLLAMA, id="ollama"),
]


def _sent(server: Any) -> str:
    """Everything the last request carried, as text."""
    return json.dumps(server.requests[-1]["body"], ensure_ascii=False)


@pytest.mark.parametrize("text", [HALF, WHOLE + " \x00"], ids=["half", "whole"])
@pytest.mark.parametrize(("config", "answer"), PROVIDERS)
def test_every_provider_gets_a_request_it_can_read(
    config: dict[str, Any], answer: dict[str, Any], text: str, capture_server: Any
) -> None:
    capture_server.set_response_sequence([(200, answer)])
    llm = fa.LLMClient(api_key="k", base_url=capture_server.url, **config)
    messages = [SystemMessage("Rules: " + text), UserMessage("Comment: " + text)]
    assert llm.complete(messages).content == "ok"
    expected = json.dumps(MARK if text == HALF else text, ensure_ascii=False)[1:-1]
    assert _sent(capture_server).count(expected) == 2


@pytest.mark.parametrize(("config", "_answer"), PROVIDERS)
def test_every_provider_gets_it_when_streaming(
    config: dict[str, Any], _answer: Any, capture_server: Any
) -> None:
    capture_server.set_response_sequence([(500, {"error": "enough: the request was read"})])
    llm = fa.LLMClient(api_key="k", base_url=capture_server.url, max_retries=0, **config)

    async def read() -> None:
        async for _ in llm.astream([UserMessage(HALF)]):
            pass

    with pytest.raises(Exception, match="500"):
        asyncio.run(read())
    assert MARK in _sent(capture_server)


def test_a_decision_gets_it_too(capture_server: Any) -> None:
    from fastaiagent.llm import Predicate

    capture_server.set_response_sequence([(400, {"error": "enough: the request was read"})])
    llm = fa.LLMClient(
        provider="openai", model="gpt-5.4-mini", api_key="k", base_url=capture_server.url
    )
    with pytest.raises(Exception, match="400"):
        llm.decide(HALF, Predicate(name="positive", instructions="It is positive: " + HALF))
    assert _sent(capture_server).count(MARK) == 2


def test_an_injected_openai_client_gets_it_too(capture_server: Any) -> None:
    openai = pytest.importorskip("openai")
    capture_server.set_response_sequence(
        [(200, {"id": "x", "object": "chat.completion", "created": 1, "model": "gpt-4o", **_CHAT})]
    )
    client = openai.OpenAI(api_key="k", base_url=capture_server.url)
    llm = fa.LLMClient(provider="openai", model="gpt-4o", openai_client=client)
    assert llm.complete([UserMessage(HALF)]).content == "ok"
    assert MARK in _sent(capture_server)


# ── a run ──────────────────────────────────────────────────────────────────


class _Comment(BaseModel):
    text: str


def _tool_call(name: str) -> dict[str, Any]:
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}
    message = {"role": "assistant", "content": None, "tool_calls": [call]}
    return {**_CHAT, "choices": [{"message": message, "finish_reason": "tool_calls"}]}


def _agent(server: Any, tool: Callable[..., Any], **kwargs: Any) -> fa.Agent:
    llm = fa.LLMClient(provider="openai", model="gpt-4o", api_key="k", base_url=server.url)
    tools = [fa.FunctionTool(name="read", fn=tool)]
    return fa.Agent(name="a", system_prompt="s", llm=llm, tools=tools, **kwargs)


@pytest.mark.parametrize(
    "returned",
    [HALF, {"text": HALF}, _Comment(text=HALF), [HALF]],
    ids=["text", "dict", "pydantic", "list"],
)
def test_a_tool_may_return_it(isolated_local_db: Path, capture_server: Any, returned: Any) -> None:
    def read() -> Any:
        """Read."""
        return returned

    capture_server.set_response_sequence([(200, _tool_call("read")), (200, _CHAT)])
    result = _agent(capture_server, read).run("go")
    assert result.output == "ok"
    # The trace shows what the tool really returned.
    trace = TraceStore().get_trace(result.trace_id)
    recorded = "".join(json.dumps(span.attributes) for span in trace.spans)
    assert "\\ud83d" in recorded


def test_a_run_stuck_on_it_before_the_upgrade_resumes(
    isolated_local_db: Path, tmp_path: Path, capture_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent.llm import client as client_module

    ran: list[int] = []

    def read() -> str:
        """Read."""
        ran.append(1)
        return HALF

    store = fa.SQLiteCheckpointer(db_path=str(tmp_path / "c.db"))
    agent = _agent(capture_server, read, checkpointer=store)
    capture_server.set_response_sequence([(200, _tool_call("read"))])
    with monkeypatch.context() as before:  # 1.114.0
        before.setattr(client_module, "whole_text", lambda body: body)
        with pytest.raises(UnicodeEncodeError):
            agent.run("go", execution_id="r1")

    capture_server.set_response_sequence([(200, _CHAT)])
    assert asyncio.run(agent.aresume("r1")).output == "ok"
    assert ran == [1], "the tool is not run a second time"


# ── a pause ────────────────────────────────────────────────────────────────


def _asks(reason: str) -> Callable[[], str]:
    def read() -> str:
        """Ask first."""
        answer = fa.interrupt(reason=reason, context={"note": HALF})
        return "approved" if answer.approved else "rejected"

    return read


@pytest.mark.parametrize("stream", [False, True], ids=["run", "astream"])
def test_an_agent_pauses_with_it_in_the_reason(
    isolated_local_db: Path, tmp_path: Path, capture_server: Any, stream: bool
) -> None:
    store = fa.SQLiteCheckpointer(db_path=str(tmp_path / "c.db"))
    agent = _agent(capture_server, _asks(HALF), checkpointer=store)
    chunk = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "tool_calls": [
                        {"index": 0, "id": "c1", "function": {"name": "read", "arguments": "{}"}}
                    ]
                },
            }
        ]
    }
    end = {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
    sse = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(end)}\n\ndata: [DONE]\n\n"

    if stream:
        capture_server.set_response_sequence([(200, sse, "text/event-stream")])

        async def read() -> list[Any]:
            return [e async for e in agent.astream("go", execution_id="p1")]

        paused = [e for e in asyncio.run(read()) if type(e).__name__ == "Paused"]
        assert [e.reason for e in paused] == [MARK]
    else:
        capture_server.set_response_sequence([(200, _tool_call("read"))])
        assert agent.run("go", execution_id="p1").status == "paused"

    assert [p.reason for p in store.list_pending_interrupts()] == [MARK]
    assert store.list_pending_interrupts()[0].context == {"note": HALF}, "JSON holds it as it was"
    capture_server.set_response_sequence([(200, _CHAT)])
    assert asyncio.run(agent.aresume("p1", resume_value=fa.Resume(approved=True))).output == "ok"


def test_a_chain_pauses_with_it_in_the_reason(isolated_local_db: Path, tmp_path: Path) -> None:
    store = fa.SQLiteCheckpointer(db_path=str(tmp_path / "c.db"))
    chain = fa.Chain("c", checkpoint_enabled=True, checkpointer=store)
    chain.add_node("ask", tool=fa.FunctionTool(name="ask", fn=_asks(HALF)))
    assert chain.execute({"input": "x"}, execution_id="p2").status == "paused"
    assert [p.reason for p in store.list_pending_interrupts()] == [MARK]


def test_the_plane_is_told_of_an_approval_by_such_a_name(
    isolated_local_db: Path, capture_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event was never saved, so it was never sent, without a word."""
    from fastaiagent.trace.hitl_export import get_hitl_exporter, record_resolution_event

    for name, value in {"api_key": "k", "target": capture_server.url, "project": "p"}.items():
        monkeypatch.setattr(_global_connection, name, value)
    record_resolution_event(run_id="r1", approved=True, resolver="Sam \ud83d")
    get_hitl_exporter().export([])
    get_hitl_exporter().shutdown()
    sent = [e for r in capture_server.requests for e in r["body"].get("events", [])]
    assert {(e["run_id"], e["resolver"]) for e in sent} == {("r1", "Sam \ufffd")}


# ── facts and knowledge bases ──────────────────────────────────────────────


def test_a_fact_is_saved_replaced_and_forgotten(isolated_local_db: Path) -> None:
    memory = fa.Memory(location="sqlite", agent_id="s")
    first = memory.persist(HALF, tier="user", id="u")
    assert memory.persist(HALF, tier="user", id="u") == first, "the same fact is one row"
    assert [f.fact for f in memory.retrieve(tier="user", id="u")] == [MARK]
    memory.update("Slow service \ud83d", old=HALF, tier="user", id="u")
    assert [f.fact for f in memory.retrieve(tier="user", id="u")] == ["Slow service \ufffd"]
    assert memory.forget(tier="user", id="u", fact="Slow service \ud83d") == 1


class _StrictEmbedder:
    """Refuses what a real embedder or its API refuses."""

    def embed(self, texts: list[str]) -> list[list[float]]:
        for text in texts:
            text.encode()
        return [[1.0, float(len(t))] for t in texts]


def test_a_knowledge_base_takes_it(tmp_path: Path) -> None:
    pytest.importorskip("faiss")
    kb = fa.LocalKB(name="k", path=str(tmp_path), embedder=_StrictEmbedder())
    assert kb.add(HALF + " for all", metadata={"source": "s", "by": HALF}) == 1
    (hit,) = kb.search("service \ud83d")
    assert hit.chunk.content == MARK + " for all" and hit.chunk.metadata["by"] == MARK
    assert kb.update(hit.chunk.id, "Now " + HALF)
    reopened = fa.LocalKB(name="k", path=str(tmp_path), embedder=_StrictEmbedder())
    assert [r.chunk.content for r in reopened.search("service")] == ["Now " + MARK]


def test_an_ordinary_document_is_not_copied(tmp_path: Path) -> None:
    from fastaiagent.kb.document import Document
    from fastaiagent.kb.local import _whole

    document = Document(content=WHOLE, metadata={"n": float("nan"), "z": "\x00"})
    assert _whole(document) is document


# ── the Local UI, the export and the agent server ──────────────────────────


@pytest.fixture
def ui(isolated_local_db: Path) -> Any:
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from fastaiagent.ui.server import build_app

    app = build_app(db_path=str(isolated_local_db), no_auth=True)
    return TestClient(app, base_url="http://127.0.0.1:7842", raise_server_exceptions=False)


def _trace(value: Any) -> str:
    with trace_context("t") as span:
        span.set_attribute("tool.result", value)
    return str(TraceStore().list_traces()[0].trace_id)


def test_the_trace_page_opens(ui: Any) -> None:
    trace_id = _trace(HALF)
    for page in ("", "/spans"):
        answer = ui.get(f"/api/traces/{trace_id}{page}")
        assert answer.status_code == 200 and MARK in answer.text


def test_the_run_state_page_opens(ui: Any, isolated_local_db: Path) -> None:
    from fastaiagent.chain.checkpoint import Checkpoint

    store = fa.SQLiteCheckpointer(db_path=str(isolated_local_db))
    store.setup()
    state = {"text": HALF, "score": float("nan")}
    store.put(Checkpoint(execution_id="e", chain_name="c", node_id="n", state_snapshot=state))
    answer = ui.get("/api/executions/e")
    assert answer.status_code == 200 and MARK in answer.text


def test_the_eval_page_opens(ui: Any, isolated_local_db: Path) -> None:
    from fastaiagent.eval import evaluate

    case = {"input": HALF, "expected_output": "a"}
    run = evaluate(lambda q: q, [case], scorers=["exact_match"], run_name=HALF)
    assert run.run_id, "a run with such a name is saved too"
    answer = ui.get(f"/api/evals/{run.run_id}")
    assert answer.status_code == 200 and MARK in answer.text


def test_the_page_changes_nothing_in_the_database(ui: Any, isolated_local_db: Path) -> None:
    trace_id = _trace(HALF)
    ui.get(f"/api/traces/{trace_id}")
    with sqlite3.connect(isolated_local_db) as db:
        (stored,) = db.execute("SELECT attributes FROM spans").fetchone()
    assert json.loads(stored)["tool.result"] == HALF


def test_nan_is_shown_as_before(ui: Any) -> None:
    answer = ui.get(f"/api/traces/{_trace(float('nan'))}")
    assert answer.status_code == 200 and '"tool.result":null' in answer.text


def test_a_trace_with_it_can_be_exported(isolated_local_db: Path) -> None:
    exported = TraceStore().export(_trace(HALF))
    exported.encode()  # it is printed, or written to a file
    assert json.loads(exported)["spans"][0]["attributes"]["tool.result"] == HALF


def test_an_ordinary_export_is_unchanged(isolated_local_db: Path) -> None:
    trace_id = _trace(WHOLE)
    store = TraceStore()
    assert store.export(trace_id) == store.get_trace(trace_id).model_dump_json(indent=2)


def test_the_agent_server_answers_with_it(tmp_path: Path) -> None:
    """A run that waits for an approval answers with what it asked."""
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient

    from fastaiagent.cli.agent import _build_app

    store = fa.SQLiteCheckpointer(db_path=str(tmp_path / "c.db"))
    chain = fa.Chain("c", checkpoint_enabled=True, checkpointer=store)
    chain.add_node("ask", tool=fa.FunctionTool(name="ask", fn=_asks("Refund?")))
    client = TestClient(_build_app(chain), raise_server_exceptions=False)
    answer = client.post("/run", json={"input": "x"})
    assert answer.status_code == 200
    assert answer.json()["pending_interrupt"]["context"] == {"note": MARK}


def test_the_answer_class_leaves_other_values_alone() -> None:
    from fastaiagent._internal.fastapi_compat import WholeTextJSONResponse

    answer = WholeTextJSONResponse({"a": WHOLE, "n": 1.5})
    assert (
        answer.body
        == json.dumps({"a": WHOLE, "n": 1.5}, ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert not math.isnan(json.loads(answer.body)["n"])
