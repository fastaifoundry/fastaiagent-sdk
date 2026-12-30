"""A streamed run counts each reply once, however its server sends the token counts (1.115.0).

* **Never.** ``run()`` said its cost was not known. ``stream()`` never counted the call, so it said
  ``cost=0.0, cost_known=True``: ``max_cost_usd`` never stopped it and ``cost_limit`` passed it.
* **More than once.** Groq sends the counts twice, and a server may send a running total in every
  chunk. ``stream()`` added them all up, so its tokens and cost were double or worse.

The real client and agent loop, against a real HTTP server that answers in OpenAI's and in
Anthropic's format. On real models and with the plane:
``tests/e2e/test_stream_cost_known_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from fastaiagent import Agent, AgentConfig, FunctionTool, LLMClient, Supervisor, Swarm, Worker
from fastaiagent._internal.errors import GuardrailBlockedError, RunLimitError
from fastaiagent.agent.middleware import AgentMiddleware
from fastaiagent.guardrail import cost_limit
from fastaiagent.llm.message import UserMessage
from fastaiagent.llm.stream import StreamDone, ToolCallEnd, Usage

MODELS = {"openai": "gpt-5.4-mini", "anthropic": "claude-haiku-5-5"}
IN, OUT = 1000, 100


class _Server:
    """Asks for the ``stock`` tool, then answers. ``counts`` says which calls report tokens."""

    def __init__(self) -> None:
        self.counts: Callable[[int], bool] = lambda n: True
        self.sends = "once"  # how a streamed OpenAI-style reply reports them, see _reported
        self.calls = 0
        self.fail: list[int] = []  # statuses to answer first
        server = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if server.fail:
                    status, body = server.fail.pop(0), b'{"error": {"message": "busy"}}'
                else:
                    server.calls += 1
                    counted = server.counts(server.calls)
                    if self.path.endswith("/messages"):
                        status, body = 200, _anthropic(asked, counted)
                    else:
                        status, body = 200, _openai(asked, counted, server.sends)
                self.send_response(status)
                kind = "text/event-stream" if asked.get("stream") else "application/json"
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}/v1"
        threading.Thread(target=self._http.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()


def _wants_tool(asked: dict[str, Any]) -> tuple[str, dict[str, str]] | None:
    """A call of the first tool offered, until one has answered."""
    answered = any(
        m["role"] == "tool" or "tool_result" in json.dumps(m.get("content"))
        for m in asked["messages"]
    )
    if answered or not asked.get("tools"):
        return None
    tool = asked["tools"][0].get("function", asked["tools"][0])
    schema = tool.get("parameters") or tool["input_schema"]
    return tool["name"], {name: "lamps" for name in schema["properties"]}


def _reported(sends: str, chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``chunks`` with the token counts where a server puts them."""

    def usage(prompt: int, completion: int) -> dict[str, Any]:
        total = prompt + completion
        counts = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}
        return {"usage": counts}

    whole = usage(IN, OUT)
    if sends == "twice":  # Groq: on the last chunk, and once more after it
        return [*chunks[:-1], {**chunks[-1], **whole}, {"choices": [], **whole}]
    if sends == "running total":
        sofar = [{**c, **usage(IN, OUT * (i + 1) // 10)} for i, c in enumerate(chunks)]
        return [*sofar, {"choices": [], **whole}]
    if sends == "in two parts":
        return [{**chunks[0], **usage(IN, 0)}, *chunks[1:], {"choices": [], **usage(0, OUT)}]
    return [*chunks, {"choices": [], **whole}]


def _openai(asked: dict[str, Any], counted: bool, sends: str) -> bytes:
    wanted = _wants_tool(asked)
    name, arguments = wanted or ("", {})
    function = {"name": name, "arguments": json.dumps(arguments)}
    call = {"id": "c1", "type": "function", "function": function}
    said: dict[str, Any] = {"tool_calls": [call]} if wanted else {"content": "seven"}
    finish = "tool_calls" if wanted else "stop"
    usage = {"usage": {"prompt_tokens": IN, "completion_tokens": OUT, "total_tokens": IN + OUT}}
    if not asked.get("stream"):
        message = {"role": "assistant", "content": None, **said}
        whole = {"choices": [{"message": message, "finish_reason": finish}]}
        return json.dumps({**whole, **(usage if counted else {})}).encode()
    if wanted:
        said = {"tool_calls": [{"index": 0, **call}]}
    chunks: list[dict[str, Any]] = [
        {"choices": [{"delta": said, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": finish}]},
    ]
    if counted:
        chunks = _reported(sends, chunks)
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"


def _anthropic(asked: dict[str, Any], counted: bool) -> bytes:
    wanted = _wants_tool(asked)
    name, arguments = wanted or ("", {})
    block = (
        {"type": "tool_use", "id": "c1", "name": name, "input": arguments}
        if wanted
        else {"type": "text", "text": "seven"}
    )
    finish = "tool_use" if wanted else "end_turn"
    if not asked.get("stream"):
        whole = {"content": [block], "stop_reason": finish}
        usage = {"usage": {"input_tokens": IN, "output_tokens": OUT}}
        return json.dumps({**whole, **(usage if counted else {})}).encode()
    delta = (
        {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
        if wanted
        else {"type": "text_delta", "text": "seven"}
    )
    empty = {**block, "input": {}} if wanted else {"type": "text", "text": ""}
    start = {"usage": {"input_tokens": IN, "output_tokens": 0}} if counted else {}
    end = {"usage": {"output_tokens": OUT}} if counted else {}
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"role": "assistant", **start}},
        {"type": "content_block_start", "index": 0, "content_block": empty},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": finish}, **end},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


@pytest.fixture
def server() -> Iterator[_Server]:
    running = _Server()
    yield running
    running.close()


def _stock(item: str) -> str:
    """How many are in stock."""
    return "7"


def _agent(server: _Server, provider: str = "openai", **options: Any) -> Agent:
    model = MODELS.get(provider, "gpt-5.4-mini")
    retries = options.pop("max_retries", 0)
    return Agent(
        name=options.pop("name", "shop"),
        llm=LLMClient(
            provider=provider,
            model=model,
            api_key="k",
            base_url=server.url,
            max_retries=retries,
        ),
        tools=[FunctionTool(name="stock", fn=_stock)],
        **options,
    )


def _team(server: _Server, kind: str) -> Any:
    if kind == "agent":
        return _agent(server)
    if kind == "swarm":
        return Swarm(name="floor", agents=[_agent(server)], entrypoint="shop")
    return Supervisor(
        name="desk",
        llm=LLMClient(provider="openai", model=MODELS["openai"], api_key="k", base_url=server.url),
        workers=[Worker(agent=_agent(server), role="stock", description="Knows the stock")],
    )


HOWS = ["run", "stream"]


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize(
    ("which", "counts", "known"),
    [
        ("all", lambda n: True, True),
        ("none", lambda n: False, False),
        ("only the first", lambda n: n == 1, False),
        ("only the last", lambda n: n == 2, False),
    ],
    ids=["all", "none", "first", "last"],
)
def test_the_cost_is_known_only_when_every_call_was_counted(
    which: str, counts: Any, known: bool, provider: str, how: str, server: _Server
) -> None:
    server.counts = counts
    result = getattr(_agent(server, provider), how)("How many?", trace=False)
    assert (server.calls, result.output) == (2, "seven")
    assert result.cost_known is known
    assert (result.cost > 0) is known
    assert result.tokens_used == sum(counts(n) for n in (1, 2)) * (IN + OUT)


@pytest.mark.parametrize("kind", ["agent", "swarm", "supervisor"])
@pytest.mark.parametrize("counted", [True, False])
def test_a_streamed_team_says_what_a_run_says(kind: str, counted: bool, server: _Server) -> None:
    server.counts = lambda n: counted
    ran = _team(server, kind).run("How many?")
    calls, server.calls = server.calls, 0
    streamed = _team(server, kind).stream("How many?")
    # The supervisor and its worker make two calls each.
    assert server.calls == calls == (4 if kind == "supervisor" else 2)
    assert ran.cost_known is streamed.cost_known is counted
    assert ran.cost == pytest.approx(streamed.cost)


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("provider", MODELS)
def test_a_cost_cap_it_cannot_check_stops_the_run(provider: str, how: str, server: _Server) -> None:
    server.counts = lambda n: False
    agent = _agent(server, provider, config=AgentConfig(max_cost_usd=1.0))
    with pytest.raises(RunLimitError, match="sends no token counts"):
        getattr(agent, how)("How many?", trace=False)
    assert server.calls == 1, "refused before the second call"


@pytest.mark.parametrize("how", HOWS)
def test_the_cost_limit_guardrail_does_not_pass_it(how: str, server: _Server) -> None:
    server.counts = lambda n: False
    with pytest.raises(GuardrailBlockedError, match="sends no token counts"):
        getattr(_agent(server, guardrails=[cost_limit(1.0)]), how)("How many?", trace=False)
    allowed = _agent(server, guardrails=[cost_limit(1.0, on_error="allow")])
    assert getattr(allowed, how)("How many?", trace=False).output == "seven"


@pytest.mark.parametrize("how", HOWS)
def test_limits_still_work_when_the_counts_arrive(how: str, server: _Server) -> None:
    def go(**options: Any) -> Any:
        return getattr(_agent(server, **options), how)("How many?", trace=False)

    assert go(config=AgentConfig(max_cost_usd=1.0), guardrails=[cost_limit(1.0)]).output == "seven"
    assert go(config=AgentConfig(max_cost_usd=1e-6)).stop_reason == "max_cost_usd"
    with pytest.raises(GuardrailBlockedError, match="Cost limit exceeded"):
        go(guardrails=[cost_limit(1e-6)])


@pytest.mark.parametrize("provider", ["vllm", "lmstudio"])
@pytest.mark.parametrize("how", HOWS)
def test_a_self_hosted_model_is_free_with_or_without_counts(
    provider: str, how: str, server: _Server
) -> None:
    server.counts = lambda n: False
    limits: dict[str, Any] = {
        "config": AgentConfig(max_cost_usd=1.0),
        "guardrails": [cost_limit(1.0)],
    }
    result = getattr(_agent(server, provider, **limits), how)("How many?", trace=False)
    assert (result.output, result.cost, result.cost_known) == ("seven", 0.0, True)


@pytest.mark.parametrize("counted", [True, False])
def test_a_retried_stream_is_counted_once(counted: bool, server: _Server) -> None:
    server.counts = lambda n: counted
    straight = _agent(server).stream("How many?", trace=False)
    server.fail, server.calls = [503], 0
    retried = _agent(server, max_retries=1).stream("How many?", trace=False)
    assert (retried.cost, retried.cost_known) == (straight.cost, counted)


def test_a_stream_through_wrap_model_is_counted(server: _Server) -> None:
    class _Pass(AgentMiddleware):
        async def wrap_model(self, ctx: Any, messages: Any, call_next: Any) -> Any:
            return await call_next(messages)

    server.counts = lambda n: False
    assert _agent(server, middleware=[_Pass()]).stream("How many?", trace=False).cost_known is False
    server.counts = lambda n: True
    assert _agent(server, middleware=[_Pass()]).stream("How many?", trace=False).cost_known is True


# ── counts sent more than once ─────────────────────────────────────────────

SENDS = ["once", "twice", "running total", "in two parts"]


@pytest.mark.parametrize("kind", ["agent", "swarm", "supervisor"])
@pytest.mark.parametrize("sends", SENDS)
def test_a_streamed_reply_is_counted_once(sends: str, kind: str, server: _Server) -> None:
    ran = _team(server, kind).run("How many?")
    server.sends = sends
    streamed = _team(server, kind).stream("How many?")
    assert streamed.tokens_used == ran.tokens_used == server.calls // 2 * (IN + OUT)
    assert streamed.cost == pytest.approx(ran.cost)
    assert streamed.cost_known is True


@pytest.mark.parametrize("sends", SENDS)
def test_a_caller_gets_one_usage_event_for_each_reply(sends: str, server: _Server) -> None:
    server.sends = sends

    async def events() -> list[Any]:
        return [e async for e in _agent(server).astream("How many?", trace=False)]

    got = [e for e in asyncio.run(events()) if isinstance(e, Usage | ToolCallEnd | StreamDone)]
    # The tool call's reply, then the answer's: the order is the one it had for "once".
    assert [type(e) for e in got] == [Usage, ToolCallEnd, Usage, StreamDone]
    assert [e for e in got if isinstance(e, Usage)] == [Usage(IN, OUT)] * 2


@pytest.mark.parametrize("sends", SENDS)
def test_a_limit_allows_what_it_says(sends: str, server: _Server) -> None:
    server.sends = sends
    one_reply = IN + OUT
    enough = AgentConfig(max_total_tokens=int(one_reply * 1.5), max_cost_usd=0.0018)
    result = _agent(server, config=enough).stream("How many?", trace=False)
    assert (result.output, result.stop_reason) == ("seven", None)
    server.calls = 0
    tight = AgentConfig(max_total_tokens=one_reply)
    result = _agent(server, config=tight).stream("How many?", trace=False)
    assert (result.stop_reason, server.calls) == ("max_total_tokens", 1)


@pytest.mark.parametrize("sends", SENDS)
@pytest.mark.parametrize("own_client", [False, True], ids=["ours", "openai_client"])
def test_the_client_alone_counts_once(own_client: bool, sends: str, server: _Server) -> None:
    openai = pytest.importorskip("openai")
    server.sends = sends
    given = {"openai_client": openai.AsyncOpenAI(api_key="k", base_url=server.url)}
    llm = LLMClient(
        provider="openai",
        model=MODELS["openai"],
        **(given if own_client else {"api_key": "k", "base_url": server.url}),
    )
    usage = llm.stream([UserMessage("How many?")]).usage
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (IN, OUT)
