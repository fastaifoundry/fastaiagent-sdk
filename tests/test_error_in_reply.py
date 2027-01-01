"""An HTTP 200 without an answer fails the run (1.115.0).

A server can answer HTTP 200 and put only an error in the body. OpenRouter documents that it does
this, and LM Studio did it for an address without ``/v1``. Nothing looked for it: the run ended as
``completed`` with an empty answer, the empty answer was saved to memory, and ``fallbacks`` and
``max_retries`` never started. The same went for a body that is no reply at all.

``tests/test_stream_error.py`` covers an error that comes inside a stream. Here ``stream()`` gets
one JSON body instead of a stream. The real client and agent loop, against a real HTTP server that
answers in each provider's own format. On real models and with the plane:
``tests/e2e/test_error_in_reply_live.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent, LLMClient, Supervisor, Swarm, Worker
from fastaiagent._internal.errors import LLMProviderError, LLMRateLimitError
from fastaiagent.agent.memory import AgentMemory
from fastaiagent.llm.message import UserMessage
from fastaiagent.trace import TraceStore
from tests.conftest import CaptureServer

#: Name -> how the client is built.
CLIENTS: dict[str, dict[str, Any]] = {
    "openai": {"provider": "openai", "model": "gpt-5.4-mini"},
    "responses": {"provider": "openai", "model": "gpt-5.4-mini", "api": "responses"},
    "openrouter": {"provider": "openrouter", "model": "openai/gpt-5.4-mini"},
    "anthropic": {"provider": "anthropic", "model": "claude-haiku-5-5"},
    "ollama": {"provider": "ollama", "model": "llama3"},
    "gemini": {"provider": "gemini", "model": "gemini-3.8-flash"},
}
#: The error each one sends as the whole body, and the status and message ours must carry.
ERRORS: dict[str, tuple[Any, int, str]] = {
    "openai": ({"error": {"message": "Try later", "type": "server_error"}}, 500, "Try later"),
    "responses": ({"error": {"message": "Try later", "type": "server_error"}}, 500, "Try later"),
    "openrouter": (
        {"id": "gen-1", "error": {"code": 502, "message": "Provider returned error"}},
        502,
        "Provider returned error",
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
HOW = ["run", "stream"]


def _chat(message: Any, finish: str = "stop", **more: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "message": message, "finish_reason": finish}], **more}


def _sse(*chunks: Any, space: str = " ", named: bool = False) -> str:
    return "".join(
        (f"event: {c['type']}\n" if named else "") + f"data:{space}{json.dumps(c)}\n\n"
        for c in chunks
    )


def _answer(name: str, how: str, text: str) -> tuple[Any, ...]:
    """A good reply that says ``text``; "" is an empty answer from the model itself."""
    if name == "anthropic":
        blocks = [{"type": "text", "text": text}] if text else []
        if how == "run":
            return 200, {"type": "message", "content": blocks, "stop_reason": "end_turn"}
        delta = {"type": "text_delta", "text": text}
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 5}}},
            *(
                [
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
                    {"type": "content_block_delta", "index": 0, "delta": delta},
                    {"type": "content_block_stop", "index": 0},
                ]
                if text
                else []
            ),
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        return 200, _sse(*events, named=True), "text/event-stream"
    if name == "ollama":
        return 200, {"message": {"role": "assistant", "content": text}, "done": True}
    if name == "gemini":
        reply = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}
        return (200, reply) if how == "run" else (200, _sse(reply), "text/event-stream")
    if name == "responses":
        part = {"type": "output_text", "text": text}
        output = [{"type": "message", "content": [part]}] if text else []
        whole = {"status": "completed", "error": None, "output": output}
        if how == "run":
            return 200, whole
        events = [{"type": "response.output_text.delta", "delta": text}] if text else []
        events.append({"type": "response.completed", "response": whole})
        return 200, _sse(*events), "text/event-stream"
    if how == "run":
        return 200, _chat({"role": "assistant", "content": text}, error=None)
    chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": "stop"}]}
    return 200, _sse(chunk) + "data: [DONE]\n\n", "text/event-stream"


def _llm(server: Any, name: str = "openrouter", **options: Any) -> LLMClient:
    return LLMClient(**CLIENTS[name], api_key="k", base_url=server.url, **options)


@pytest.fixture(scope="module")
def _one_server() -> Iterator[CaptureServer]:
    server = CaptureServer().start()
    yield server
    server.stop()


@pytest.fixture
def server(
    _one_server: CaptureServer, project_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> CaptureServer:
    monkeypatch.setattr(LLMClient, "_retry_delay", staticmethod(lambda attempt: 0.0))
    _one_server.requests.clear()
    return _one_server


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_an_error_as_the_whole_reply_fails_the_run(name: str, how: str, server: Any) -> None:
    body, status, message = ERRORS[name]
    server.set_response_sequence([(200, body), _answer(name, how, "Not reached.")])
    memory = AgentMemory()
    agent = Agent(name="shop", llm=_llm(server, name), memory=memory)
    with pytest.raises(LLMProviderError) as caught:
        getattr(agent, how)("hi")
    assert caught.value.status_code == status
    assert message in (caught.value.provider_message or "")
    assert (len(server.requests), memory.get_context()) == (1, [])

    (summary,) = TraceStore.default().list_traces(last_hours=None)
    spans = TraceStore.default().get_trace(summary.trace_id).spans
    assert summary.status == "ERROR"
    assert [s.status for s in spans if s.name.startswith("llm.")] == ["ERROR"]


@pytest.mark.parametrize("name", [n for n in CLIENTS if n != "ollama"])
def test_a_stream_reads_an_error_written_over_several_lines(name: str, server: Any) -> None:
    """Google writes its JSON like this. Ollama sends one JSON object per line."""
    body, status, message = ERRORS[name]
    server.set_response_sequence([(200, json.dumps(body, indent=2))])
    with pytest.raises(LLMProviderError) as caught:
        Agent(name="shop", llm=_llm(server, name)).stream("hi")
    assert caught.value.status_code == status
    assert message in (caught.value.provider_message or "")


@pytest.mark.parametrize("option", ["max_retries", "fallbacks"])
@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_another_try_starts(name: str, how: str, option: str, server: Any) -> None:
    server.set_response_sequence([(200, ERRORS[name][0]), _answer(name, how, "All of it.")])
    value: Any = 1 if option == "max_retries" else [_llm(server, name)]
    agent = Agent(name="shop", llm=_llm(server, name, **{option: value}))
    assert getattr(agent, how)("hi").output == "All of it."
    assert len(server.requests) == 2


@pytest.mark.parametrize("how", HOW)
def test_a_rate_limit_is_a_rate_limit(how: str, server: Any) -> None:
    server.set_response_sequence([(200, {"error": {"code": 429, "message": "Slow down"}})])
    with pytest.raises(LLMRateLimitError, match="Slow down"):
        getattr(Agent(name="shop", llm=_llm(server)), how)("hi")


def test_openrouters_error_beside_half_an_answer_is_raised(server: Any) -> None:
    """The reply from its docs. The half answer stays out of the error text."""
    error = {
        "code": 502,
        "message": "Provider disconnected mid-stream",
        "metadata": {"error_type": "provider_unavailable"},
    }
    reply = _chat({"role": "assistant", "content": "partial output..."}, "error", id="gen-1")
    reply["choices"][0]["error"] = error
    server.set_response_sequence([(200, reply)])
    memory = AgentMemory()
    with pytest.raises(LLMProviderError, match="Provider disconnected") as caught:
        Agent(name="shop", llm=_llm(server), memory=memory).run("hi")
    assert caught.value.status_code == 502 and memory.get_context() == []
    assert "gen-1" in str(caught.value) and "partial output" not in str(caught.value)


@pytest.mark.parametrize("how", HOW)
def test_an_address_without_v1_says_what_the_server_said(how: str, server: Any) -> None:
    said = "Unexpected endpoint or method. (POST /chat/completions)"
    server.set_response_sequence([(200, {"error": said})])
    llm = LLMClient(provider="custom", model="m", api_key="k", base_url=server.url)
    with pytest.raises(LLMProviderError) as caught:
        getattr(Agent(name="shop", llm=llm), how)("hi")
    assert caught.value.provider_message == said


@pytest.mark.parametrize("body", [{"status": "ok"}, {}, [], "null", '"hello"'], ids=str)
@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_a_body_that_is_no_reply_fails(name: str, how: str, body: Any, server: Any) -> None:
    """Something other than a model answered. A second try would get the same."""
    server.set_response_sequence([(200, body), _answer(name, how, "Not reached.")])
    llm = _llm(server, name, max_retries=2, fallbacks=[_llm(server, name)])
    with pytest.raises(LLMProviderError, match="sent no readable answer") as caught:
        getattr(Agent(name="shop", llm=llm), how)("hi")
    assert (caught.value.status_code, len(server.requests)) == (200, 1)
    assert (body.strip('"') if isinstance(body, str) else json.dumps(body)) in str(caught.value)


@pytest.mark.parametrize("choices", [[], None], ids=str)
def test_a_reply_without_a_choice_fails(choices: Any, server: Any) -> None:
    """It was a bare ``IndexError`` or ``TypeError``, which ``except LLMError`` missed."""
    server.set_response_sequence([(200, {"id": "gen-1", "choices": choices})])
    with pytest.raises(LLMProviderError, match="sent no readable answer"):
        _llm(server).complete([UserMessage("hi")])


@pytest.mark.parametrize("body", ["", "data: [DONE]\n\n", ": hello\n\n", "data:\n\n"], ids=repr)
def test_a_stream_without_a_reply_fails(body: str, server: Any) -> None:
    server.set_response_sequence([(200, body, "text/event-stream")])
    with pytest.raises(LLMProviderError, match="sent no readable answer"):
        Agent(name="shop", llm=_llm(server)).stream("hi")


@pytest.mark.parametrize("name", ["responses", "anthropic", "ollama", "gemini"])
def test_an_empty_stream_fails(name: str, server: Any) -> None:
    server.set_response_sequence([(200, "", "text/event-stream")])
    with pytest.raises(LLMProviderError, match="sent no readable answer"):
        Agent(name="shop", llm=_llm(server, name)).stream("hi")


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_an_empty_answer_from_the_model_stays(name: str, how: str, server: Any) -> None:
    server.set_response_sequence([_answer(name, how, "")])
    result = getattr(Agent(name="shop", llm=_llm(server, name)), how)("hi")
    assert (result.status, result.output) == ("completed", "")


@pytest.mark.parametrize("how", HOW)
def test_a_prompt_gemini_blocks_stays(how: str, server: Any) -> None:
    """It has no candidates, only the reason: a refusal, not a failure."""
    reply = {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 5}}
    body = reply if how == "run" else _sse(reply)
    server.set_response_sequence([(200, body)])
    result = getattr(Agent(name="shop", llm=_llm(server, "gemini")), how)("hi")
    assert (result.status, result.output) == ("completed", "")


@pytest.mark.parametrize("empty", [None, "", {}], ids=repr)
def test_an_empty_error_field_is_not_an_error(empty: Any, server: Any) -> None:
    reply = _chat({"role": "assistant", "content": "Yes."}, error=empty)
    reply["choices"][0]["error"] = empty
    server.set_response_sequence([(200, reply)])
    assert Agent(name="shop", llm=_llm(server)).run("hi").output == "Yes."


@pytest.mark.parametrize("name", [n for n in CLIENTS if n != "ollama"])
def test_a_stream_without_the_space_after_data_is_read(name: str, server: Any) -> None:
    """The space is optional in the format. Such a reply was read as an empty answer."""
    _, body, kind = _answer(name, "stream", "All of it.")
    body = ": hello\n\ndata:\n\n" + body.replace("data: ", "data:")
    server.set_response_sequence([(200, body, kind)])
    assert Agent(name="shop", llm=_llm(server, name)).stream("hi").output == "All of it."


@pytest.mark.parametrize("sync", [True, False], ids=["OpenAI", "AsyncOpenAI"])
@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("how", HOW)
def test_an_injected_openai_client_too(how: str, api: str, sync: bool, server: Any) -> None:
    """``run()`` was a bare ``TypeError`` on Chat Completions, and '' on the Responses API."""
    openai = pytest.importorskip("openai")
    kind = openai.OpenAI if sync else openai.AsyncOpenAI
    client = kind(api_key="k", base_url=server.url, max_retries=0)
    llm = LLMClient(provider="openai", model="m", api=api, openai_client=client)
    server.set_response_sequence([(200, ERRORS["openrouter"][0])])
    with pytest.raises(LLMProviderError) as caught:
        getattr(Agent(name="shop", llm=llm), how)("hi")
    if how == "run":
        assert caught.value.status_code == 502
        assert caught.value.provider_message == "Provider returned error"


def test_a_key_in_the_error_is_masked(server: Any) -> None:
    key = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
    server.set_response_sequence([(200, {"error": {"message": f"Bad key {key}"}})] * 2)
    for how in HOW:
        with pytest.raises(LLMProviderError, match="Bad key") as caught:
            getattr(Agent(name="shop", llm=_llm(server)), how)("hi")
        assert key not in str(caught.value)


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("kind", ["swarm", "supervisor"])
def test_a_team_fails_too(kind: str, how: str, server: Any) -> None:
    agent = Agent(name="shop", llm=_llm(server))
    team: Any = (
        Swarm(name="floor", agents=[agent], entrypoint="shop")
        if kind == "swarm"
        else Supervisor(name="lead", llm=_llm(server), workers=[Worker(agent=agent, role="shop")])
    )
    server.set_response_sequence([(200, ERRORS["openrouter"][0])])
    with pytest.raises(LLMProviderError, match="Provider returned error"):
        getattr(team, how)("hi")
