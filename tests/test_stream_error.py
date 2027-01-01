"""A provider's error inside a stream fails the run, and no reply is shown twice (1.115.0).

A provider answers HTTP 200, streams part of its reply, and then sends an error in the stream: an
overloaded model, for example. The stream readers skipped it. The run ended as ``completed`` with
half an answer, the half was saved to memory, ``fallbacks`` and ``max_retries`` never started, and
a tool call cut off halfway ran with its default values.

``max_retries`` also started a reply over after the caller had received part of it, so a connection
that dropped halfway gave "Half anHalf an answer.".

The real client and agent loop, against a real HTTP server that answers in each provider's own
format. On real models and with the plane: ``tests/e2e/test_stream_error_live.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent, FunctionTool, LLMClient, Supervisor, Swarm, Worker
from fastaiagent._internal.errors import LLMProviderError, LLMRateLimitError
from fastaiagent.agent.memory import AgentMemory
from fastaiagent.llm.message import UserMessage
from fastaiagent.llm.stream import ReasoningDelta, TextDelta, ToolCallEnd, ToolCallStart, Usage
from fastaiagent.trace import TraceStore
from tests.conftest import CaptureServer

MODELS = {
    "openai": "gpt-5.4-mini",
    "groq": "openai/gpt-oss-20b",
    "anthropic": "claude-haiku-5-5",
    "ollama": "llama3",
    "gemini": "gemini-3.8-flash",
}
#: The error each provider sends, and the status and message ours must carry.
ERRORS: dict[str, tuple[Any, int, str]] = {
    "openai": ({"error": {"message": "Try later", "type": "server_error"}}, 500, "Try later"),
    "groq": (
        {"error": {"message": "Over capacity", "type": "internal", "status_code": 503}},
        503,
        "Over capacity",
    ),
    "anthropic": (
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        529,
        "Overloaded",
    ),
    "ollama": ({"error": "model runner has unexpectedly stopped"}, 500, "model runner"),
    "gemini": (
        {"error": {"code": 503, "message": "Overloaded", "status": "UNAVAILABLE"}},
        503,
        "Overloaded",
    ),
}
WHERE = ["before any text", "halfway the text", "halfway a tool call"]


def _wire(provider: str, *chunks: Any) -> str:
    """``chunks`` as this provider streams them."""
    if provider == "ollama":
        return "".join(json.dumps(c) + "\n" for c in chunks)
    named = provider == "anthropic"
    return "".join(
        (f"event: {c['type']}\n" if named else "") + f"data: {json.dumps(c)}\n\n" for c in chunks
    )


def _delta(**delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta}]}


def _text(provider: str, text: str) -> list[Any]:
    if provider == "anthropic":
        return [
            {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ]
    if provider == "ollama":
        return [{"message": {"role": "assistant", "content": text}, "done": False}]
    if provider == "gemini":
        return [{"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]}]
    return [_delta(content=text)]


def _tool_call(provider: str) -> list[Any]:
    """A ``refund`` call that is not finished. Ollama and Gemini send a call in one piece."""
    half, whole = '{"order": "A17", "amo', {"order": "A17", "amount": 5}
    if provider == "anthropic":
        block = {"type": "tool_use", "id": "c1", "name": "refund", "input": {}}
        return [
            {"type": "content_block_start", "index": 0, "content_block": block},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": half},
            },
        ]
    if provider == "ollama":
        call = {"function": {"name": "refund", "arguments": whole}}
        return [{"message": {"role": "assistant", "content": "", "tool_calls": [call]}}]
    if provider == "gemini":
        part = {"functionCall": {"name": "refund", "args": whole}}
        return [{"candidates": [{"content": {"role": "model", "parts": [part]}}]}]
    function = {"name": "refund", "arguments": half}
    return [_delta(tool_calls=[{"index": 0, "id": "c1", "function": function}])]


def _whole(provider: str, text: str) -> tuple[Any, ...]:
    """An answer that ends well."""
    if provider == "anthropic":
        end: list[Any] = [
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    elif provider == "ollama":
        end = [{"message": {"content": ""}, "done": True, "done_reason": "stop"}]
    elif provider == "gemini":
        end = [{"candidates": [{"finishReason": "STOP"}]}]
    else:
        end = [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "error": None}]
    return _sent(_wire(provider, *_text(provider, text), *end))


def _sent(body: str) -> tuple[Any, ...]:
    return 200, body, "text/event-stream"


def _dropped(body: str) -> tuple[Any, ...]:
    """``body``, and then the connection closes before the reply is over."""
    chunk = f"{len(body.encode()):x}\r\n{body}\r\n"
    return 200, chunk, "text/event-stream", {"Transfer-Encoding": "chunked"}


def _failed(provider: str, where: str = WHERE[0]) -> tuple[Any, ...]:
    start: list[Any] = {
        WHERE[0]: [],
        WHERE[1]: _text(provider, "Half an"),
        WHERE[2]: _tool_call(provider),
    }[where]
    return _sent(_wire(provider, *start, ERRORS[provider][0]))


def _llm(server: Any, provider: str = "openai", **options: Any) -> LLMClient:
    return LLMClient(
        provider=provider, model=MODELS[provider], api_key="k", base_url=server.url, **options
    )


@pytest.fixture(scope="module")
def _one_server() -> Iterator[CaptureServer]:
    server = CaptureServer().start()
    yield server
    server.stop()


@pytest.fixture
def server(_one_server: CaptureServer) -> CaptureServer:
    _one_server.requests.clear()
    return _one_server


@pytest.fixture(autouse=True)
def _no_wait(project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLMClient, "_retry_delay", staticmethod(lambda attempt: 0.0))


async def _collect(stream: Any) -> tuple[list[Any], Exception | None]:
    """What the caller received, and the error it ended with."""
    got: list[Any] = []
    try:
        async for event in stream:
            got.append(event)
    except Exception as error:
        return got, error
    return got, None


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("provider", MODELS)
def test_the_run_fails_with_the_providers_error(provider: str, where: str, server: Any) -> None:
    ran: list[Any] = []

    def refund(order: str = "all", amount: float = 100.0) -> str:
        """Refund an order."""
        ran.append((order, amount))
        return "done"

    # A second reply, for a loop that goes on after the failed one.
    server.set_response_sequence([_failed(provider, where), _whole(provider, "Done.")])
    memory = AgentMemory()
    agent = Agent(
        name="shop",
        llm=_llm(server, provider),
        tools=[FunctionTool(name="refund", fn=refund)],
        memory=memory,
    )
    got, error = asyncio.run(_collect(agent.astream("hi")))

    _, status, message = ERRORS[provider]
    assert isinstance(error, LLMProviderError)
    assert error.status_code == status
    assert message in (error.provider_message or "") and "stream error" in str(error)
    # What the caller already had stays; nothing is made of the rest.
    text = "".join(e.text for e in got if isinstance(e, TextDelta))
    assert text == ("Half an" if where == WHERE[1] else "")
    assert (len(server.requests), ran) == (1, [])
    assert memory.get_context() == []

    (summary,) = TraceStore.default().list_traces(last_hours=None)
    assert summary.status == "ERROR"
    (call,) = [
        s
        for s in TraceStore.default().get_trace(summary.trace_id).spans
        if s.name.startswith("llm.")
    ]
    assert call.status == "ERROR"


@pytest.mark.parametrize(
    ("sent", "status"),
    [
        ({"type": "rate_limit_error"}, 429),
        ({"code": "rate_limit_exceeded", "type": "tokens"}, 429),
        ({"type": "invalid_request_error", "code": "tool_use_failed"}, 400),
        ({"code": 502}, 502),
        ({"code": 0, "type": "api_error"}, 500),
        ({"type": "something new"}, 500),
        ("just text", 500),
    ],
    ids=str,
)
def test_it_has_the_status_an_http_answer_would_have(sent: Any, status: int, server: Any) -> None:
    server.set_response_sequence([_sent(_wire("openai", {"error": sent}))])
    _, error = asyncio.run(_collect(_llm(server).astream([UserMessage("hi")])))
    assert isinstance(error, LLMProviderError) and error.status_code == status
    assert isinstance(error, LLMRateLimitError) is (status == 429)


def test_openrouters_documented_error_is_raised(server: Any) -> None:
    """The chunk from its docs: the error beside an empty choice that ends the stream."""
    chunk = {
        "id": "gen-abc123",
        "object": "chat.completion.chunk",
        "error": {
            "code": 429,
            "message": "Rate limit exceeded",
            "metadata": {"error_type": "rate_limit_exceeded"},
        },
        "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}],
    }
    server.set_response_sequence([_sent(_wire("openrouter", chunk))])
    llm = LLMClient(provider="openrouter", model="x/y", api_key="k", base_url=server.url)
    got, error = asyncio.run(_collect(llm.astream([UserMessage("hi")])))
    assert isinstance(error, LLMRateLimitError) and got == []


@pytest.mark.parametrize("how", ["max_retries", "fallbacks"])
@pytest.mark.parametrize("provider", MODELS)
def test_another_try_starts_when_nothing_has_arrived(provider: str, how: str, server: Any) -> None:
    server.set_response_sequence([_failed(provider), _whole(provider, "All of it.")])
    options: Any = 1 if how == "max_retries" else [_llm(server, provider)]
    agent = Agent(name="shop", llm=_llm(server, provider, **{how: options}))
    assert agent.stream("hi").output == "All of it."
    assert len(server.requests) == 2


def test_a_dropped_connection_is_tried_again_when_nothing_has_arrived(server: Any) -> None:
    server.set_response_sequence([_dropped(": hello\n\n"), _whole("openai", "All of it.")])
    agent = Agent(name="shop", llm=_llm(server, max_retries=1))
    assert agent.stream("hi").output == "All of it."


def test_a_refused_request_is_not_tried_again(server: Any) -> None:
    """Groq's ``tool_use_failed`` is a 400: every try would be refused the same way."""
    refused = {"message": "Tool choice is none", "code": "tool_use_failed", "status_code": 400}
    server.set_response_sequence([_sent(_wire("groq", {"error": refused}))])
    llm = _llm(server, "groq", max_retries=2, fallbacks=[_llm(server)])
    with pytest.raises(LLMProviderError, match="Tool choice is none"):
        Agent(name="shop", llm=llm).stream("hi")
    assert len(server.requests) == 1


def test_a_prompt_that_is_too_long_goes_to_the_fallback(server: Any) -> None:
    long = {"type": "invalid_request_error", "code": "context_length_exceeded", "message": "long"}
    server.set_response_sequence(
        [_sent(_wire("openai", {"error": long})), _whole("openai", "All of it.")]
    )
    llm = _llm(server, fallbacks=[_llm(server)])
    assert Agent(name="shop", llm=llm).stream("hi").output == "All of it."


@pytest.mark.parametrize("ends", ["error", "drop"])
@pytest.mark.parametrize(
    ("chunks", "event"),
    [
        (_text("openai", "Half an"), TextDelta),
        ([_delta(reasoning_content="Let me")], ReasoningDelta),
        (_tool_call("openai"), ToolCallStart),
    ],
    ids=["text", "reasoning", "tool call"],
)
def test_nothing_starts_over_once_a_part_has_arrived(
    chunks: list[Any], event: type, ends: str, server: Any
) -> None:
    body = _wire("openai", *chunks)
    failed = _dropped(body) if ends == "drop" else _sent(body + _wire("openai", {"error": "x"}))
    server.set_response_sequence([failed, _whole("openai", "Half an answer, whole.")])
    llm = _llm(server, max_retries=2, fallbacks=[_llm(server)])
    got, error = asyncio.run(_collect(llm.astream([UserMessage("hi")])))
    assert error is not None
    assert [type(e) for e in got] == [event]
    assert len(server.requests) == 1


@pytest.mark.parametrize("kind", ["swarm", "supervisor"])
def test_a_team_fails_too(kind: str, server: Any) -> None:
    agent = Agent(name="shop", llm=_llm(server))
    team: Any = (
        Swarm(name="floor", agents=[agent], entrypoint="shop")
        if kind == "swarm"
        else Supervisor(
            name="desk",
            llm=_llm(server),
            workers=[Worker(agent=agent, role="stock", description="Knows the stock")],
        )
    )
    server.set_response_sequence([_failed("openai", WHERE[1])])
    got, error = asyncio.run(_collect(team.astream("hi")))
    assert isinstance(error, LLMProviderError) and error.provider_message == "Try later"
    assert [e.text for e in got if isinstance(e, TextDelta)] == ["Half an"]


def test_the_served_agent_sends_an_error_event(server: Any) -> None:
    testclient = pytest.importorskip("fastapi.testclient")
    from fastaiagent.cli.agent import _build_app

    server.set_response_sequence([_failed("openai", WHERE[1])])
    app = _build_app(Agent(name="shop", llm=_llm(server)))
    answer = testclient.TestClient(app).post("/run/stream", json={"input": "hi"}).text
    kinds = [json.loads(line[6:])["type"] for line in answer.splitlines() if line]
    assert kinds == ["delta", "error"]


def test_the_responses_api_tries_the_fallback(server: Any) -> None:
    """It raised already, but without a status, so nothing was tried again."""
    error = {"type": "error", "error": {"type": "server_error", "message": "Try later"}}
    server.set_response_sequence([_sent(_wire("openai", error)), _whole("openai", "Yes.")])
    llm = _llm(server, api="responses", fallbacks=[_llm(server)])
    assert Agent(name="shop", llm=llm).stream("hi").output == "Yes."


def test_a_key_in_the_error_is_masked(server: Any) -> None:
    key = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
    sent = _sent(_wire("openai", {"error": {"message": f"Bad key {key}"}}))
    server.set_response_sequence([sent])
    with pytest.raises(LLMProviderError, match="Bad key") as caught:
        Agent(name="shop", llm=_llm(server)).stream("hi")
    assert key not in str(caught.value) and key not in str(caught.value.provider_message)


@pytest.mark.parametrize("empty", [None, "", {}])
def test_an_empty_error_field_is_not_an_error(empty: Any, server: Any) -> None:
    """Some servers send ``"error": null`` in every chunk."""
    call = {"index": 0, "id": "c1", "function": {"name": "refund", "arguments": "{}"}}
    chunks = [
        {**_delta(content="Yes."), "error": empty},
        {**_delta(tool_calls=[call]), "error": empty},
        {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}, "error": empty},
    ]
    server.set_response_sequence([_sent(_wire("openai", *chunks))])
    got, error = asyncio.run(_collect(_llm(server).astream([UserMessage("hi")])))
    assert error is None
    assert {TextDelta, ToolCallEnd, Usage} <= {type(e) for e in got}
