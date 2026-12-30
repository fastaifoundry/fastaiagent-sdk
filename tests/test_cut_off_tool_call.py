"""A tool never runs with arguments that did not arrive whole (1.115.0).

A reply that reached ``max_tokens`` in the middle of a tool call was treated as a finished one. The
tool ran with the arguments that had arrived, or with none, and its default values filled the gaps:
Claude "sent" the same email four times with an empty body. Or the run ended as ``completed`` with
no answer, or in a bare ``JSONDecodeError``. Now the run fails, and the error says what to change.

Arguments the model itself wrote as broken JSON don't run the tool either; the model is told, and
can send the call again.

The real client and agent loop, against a real HTTP server that answers in each provider's own
format. On real models and with the plane: ``tests/e2e/test_cut_off_tool_call_live.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fastaiagent import (
    Agent,
    AgentConfig,
    AgentMiddleware,
    FunctionTool,
    LLMClient,
    Supervisor,
    Swarm,
    Worker,
)
from fastaiagent._internal.errors import LLMError
from fastaiagent.agent.memory import AgentMemory
from fastaiagent.checkpointers import SQLiteCheckpointer
from fastaiagent.llm.message import UserMessage
from fastaiagent.llm.stream import StreamDone, ToolCallEnd, ToolCallStart
from fastaiagent.trace import TraceStore
from tests.conftest import CaptureServer

MODELS = {
    "chat": ("openai", "gpt-5.4-mini"),
    "responses": ("openai", "gpt-5.4-mini"),
    "anthropic": ("anthropic", "claude-haiku-5-5"),
    "bedrock": ("bedrock", "anthropic.claude-3-haiku-20240307-v1:0"),
}
#: Bedrock has no streaming in the SDK.
PATHS = [
    *[(api, how) for api in ("chat", "responses", "anthropic") for how in ("run", "stream")],
    ("bedrock", "run"),
]
WHOLE = '{"to": "ana@example.com", "body": "Hello Ana"}'
#: Where the limit can fall: between two arguments, inside one, before the first.
CUTS = {
    "after an argument": '{"to": "ana@example.com"',
    "inside an argument": '{"to": "ana@example.com", "body": "Hel',
    "at the start": "",
}

Call = tuple[str, str]


def _arrived(text: str) -> dict[str, Any]:
    """The arguments Anthropic gives for a cut-off call: the ones that are finished."""
    return {"to": "ana@example.com"} if text.startswith('{"to": "ana@example.com"') else {}


def _reply(api: str, how: str, calls: list[Call], *, cut: bool, text: str = "") -> tuple[Any, ...]:
    """A reply with ``text`` and then ``calls``; with ``cut`` the token limit ended it there."""
    wire: list[dict[str, Any]] = []
    if api == "chat":
        sent = [
            {"index": i, "id": f"c{i}", "function": {"name": n, "arguments": a}}
            for i, (n, a) in enumerate(calls)
        ]
        finish = "length" if cut else ("tool_calls" if calls else "stop")
        usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        if how == "run":
            message = {"role": "assistant", "content": text or None, "tool_calls": sent}
            return 200, {
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }
        for delta in [{"content": text}, *[{"tool_calls": [c]} for c in sent]]:
            wire.append({"choices": [{"index": 0, "delta": delta}]})
        wire.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
        wire.append({"choices": [], "usage": usage})
    elif api == "responses":
        output: list[dict[str, Any]] = []
        if text:
            part = {"type": "output_text", "text": text}
            output.append({"type": "message", "role": "assistant", "content": [part]})
        for i, (name, arguments) in enumerate(calls):
            state = "incomplete" if cut and i == len(calls) - 1 else "completed"
            item = {"type": "function_call", "id": f"f{i}", "call_id": f"c{i}", "name": name}
            output.append({**item, "arguments": arguments, "status": state})
        whole = {
            "status": "incomplete" if cut else "completed",
            "incomplete_details": {"reason": "max_output_tokens"} if cut else None,
            "output": output,
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
        }
        if how == "run":
            return 200, whole
        if text:
            wire.append({"type": "response.output_text.delta", "delta": text})
        for item in output:
            wire.append({"type": "response.output_item.added", "item": {**item, "arguments": ""}})
            wire.append({"type": "response.output_item.done", "item": item})
        wire.append({"type": f"response.{whole['status']}", "response": whole})
    elif api == "anthropic":
        stop = "max_tokens" if cut else ("tool_use" if calls else "end_turn")
        blocks: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
        if how == "run":
            for i, (name, arguments) in enumerate(calls):
                part_only = cut and i == len(calls) - 1
                given = _arrived(arguments) if part_only else json.loads(arguments)
                blocks.append({"type": "tool_use", "id": f"c{i}", "name": name, "input": given})
            usage = {"input_tokens": 7, "output_tokens": 3}
            return 200, {"content": blocks, "stop_reason": stop, "usage": usage}
        wire.append({"type": "message_start", "message": {"usage": {"input_tokens": 7}}})
        if text:
            wire += [
                {"type": "content_block_start", "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
                {"type": "content_block_stop"},
            ]
        for i, (name, arguments) in enumerate(calls):
            block = {"type": "tool_use", "id": f"c{i}", "name": name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": arguments}
            wire.append({"type": "content_block_start", "content_block": block})
            wire.append({"type": "content_block_delta", "delta": delta})
            if not (cut and i == len(calls) - 1):  # it never closes the call it cut off
                wire.append({"type": "content_block_stop"})
        usage = {"output_tokens": 3}
        wire.append({"type": "message_delta", "delta": {"stop_reason": stop}, "usage": usage})
        wire.append({"type": "message_stop"})
    else:
        content: list[dict[str, Any]] = [{"text": text}] if text else []
        for i, (name, arguments) in enumerate(calls):
            part_only = cut and i == len(calls) - 1
            given = _arrived(arguments) if part_only else json.loads(arguments)
            content.append({"toolUse": {"toolUseId": f"c{i}", "name": name, "input": given}})
        return 200, {
            "output": {"message": {"role": "assistant", "content": content}},
            "stopReason": "max_tokens" if cut else ("tool_use" if calls else "end_turn"),
            "usage": {"inputTokens": 7, "outputTokens": 3, "totalTokens": 10},
            "metrics": {"latencyMs": 1},
        }
    named = api == "anthropic"
    body = "".join(
        (f"event: {c['type']}\n" if named else "") + f"data: {json.dumps(c)}\n\n" for c in wire
    )
    return 200, body, "text/event-stream"


def _llm(server: Any, api: str = "chat", **options: Any) -> LLMClient:
    provider, model = MODELS[api]
    if api == "responses":
        options["api"] = "responses"
    return LLMClient(provider=provider, model=model, api_key="k", base_url=server.url, **options)


class Mail:
    """An email tool with ordinary optional arguments, and what it sent."""

    def __init__(self, required: bool = False) -> None:
        self.sent: list[tuple[str, str]] = []

        def send_email(to: str = "everyone", body: str = "") -> str:
            """Send an email."""
            self.sent.append((to, body))
            return "sent"

        def send_email_strict(to: str, body: str) -> str:
            """Send an email."""
            return send_email(to, body)

        self.tool = FunctionTool(
            name="send_email", fn=send_email_strict if required else send_email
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
def _setup(project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLMClient, "_retry_delay", staticmethod(lambda attempt: 0.0))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDUMMY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def _spans() -> list[Any]:
    (summary,) = TraceStore.default().list_traces(last_hours=None)
    return TraceStore.default().get_trace(summary.trace_id).spans


def _is_cut_off_error(error: BaseException) -> bool:
    text = str(error)
    return isinstance(error, LLMError) and all(
        part in text for part in ("token limit", "'send_email'", "was not run", "max_tokens")
    )


# ── the token limit cut the call off ───────────────────────────────────────


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
@pytest.mark.parametrize("where", CUTS)
@pytest.mark.parametrize(("api", "how"), PATHS)
def test_the_run_fails_and_says_why(
    api: str, how: str, where: str, required: bool, server: Any
) -> None:
    if api == "bedrock":
        pytest.importorskip("boto3")
    cut = _reply(api, how, [("send_email", CUTS[where])], cut=True, text="On it.")
    # A second reply, for a loop that goes on after the cut-off one.
    server.set_response_sequence([cut, _reply(api, how, [], cut=False, text="Done.")])
    mail, memory = Mail(required), AgentMemory()
    # Neither another try nor another model would have more room.
    llm = _llm(server, api, max_retries=2, fallbacks=[_llm(server, api)])
    agent = Agent(name="office", llm=llm, tools=[mail.tool], memory=memory)
    with pytest.raises(LLMError) as caught:
        getattr(agent, how)("Write to Ana")

    assert _is_cut_off_error(caught.value)
    assert (mail.sent, len(server.requests)) == ([], 1)
    assert memory.get_context() == []

    spans = _spans()
    (root,) = [s for s in spans if s.name == "agent.office"]
    (call,) = [s for s in spans if s.name.startswith("llm.")]
    assert root.status == "ERROR"
    assert not [s for s in spans if s.name.startswith("tool.")]
    # What the call cost is still there, and why it ended.
    assert call.attributes["gen_ai.usage.output_tokens"] == 3
    if api != "bedrock":  # that model has no price
        assert call.attributes["fastaiagent.cost.total_usd"] > 0


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize(("api", "how"), PATHS[:6])
def test_no_call_of_that_reply_runs(api: str, how: str, parallel: bool, server: Any) -> None:
    calls = [("send_email", WHOLE), ("send_email", CUTS["inside an argument"])]
    server.set_response_sequence([_reply(api, how, calls, cut=True)])
    mail = Mail()
    config = AgentConfig(parallel_tools=parallel)
    agent = Agent(name="office", llm=_llm(server, api), tools=[mail.tool], config=config)
    with pytest.raises(LLMError) as caught:
        getattr(agent, how)("Write to Ana")
    assert _is_cut_off_error(caught.value) and mail.sent == []


class _Onion(AgentMiddleware):
    async def wrap_model(self, ctx: Any, messages: Any, call_next: Any) -> Any:
        return await call_next(messages)


@pytest.mark.parametrize("extra", ["wrap_model", "checkpointer", "structured answer"])
@pytest.mark.parametrize(("api", "how"), PATHS[:6])
def test_on_every_way_through_the_loop(
    api: str, how: str, extra: str, server: Any, tmp_path: Path
) -> None:
    class Email(BaseModel):
        to: str = "everyone"
        body: str = ""

    options: dict[str, Any] = {
        "wrap_model": {"middleware": [_Onion()]},
        "checkpointer": {"checkpointer": SQLiteCheckpointer(str(tmp_path / "cp.db"))},
        "structured answer": {"output_type": Email, "config": AgentConfig(output_mode="tool")},
    }[extra]
    mail = Mail()
    agent = Agent(name="office", llm=_llm(server, api), tools=[mail.tool], **options)
    name = "send_email"
    if extra == "structured answer":
        name = agent._final_tool()
    server.set_response_sequence([_reply(api, how, [(name, CUTS["after an argument"])], cut=True)])
    with pytest.raises(LLMError, match="cut off at the token limit"):
        getattr(agent, how)("Write to Ana")
    assert (mail.sent, len(server.requests)) == ([], 1)


@pytest.mark.parametrize("how", ["run", "stream"])
def test_a_swarm_fails_too(how: str, server: Any) -> None:
    mail = Mail()
    agent = Agent(name="office", llm=_llm(server), tools=[mail.tool])
    server.set_response_sequence([_reply("chat", how, [("send_email", '{"to": "a')], cut=True)])
    with pytest.raises(LLMError) as caught:
        getattr(Swarm(name="floor", agents=[agent], entrypoint="office"), how)("Write to Ana")
    assert _is_cut_off_error(caught.value) and mail.sent == []


@pytest.mark.parametrize("how", ["run", "stream"])
@pytest.mark.parametrize("who", ["supervisor", "worker"])
def test_a_supervisor(who: str, how: str, server: Any) -> None:
    """Its own cut-off call fails the run. A worker's failure is told to it, as before."""
    mail = Mail()
    worker = Agent(name="office", llm=_llm(server), tools=[mail.tool])
    team = Supervisor(name="desk", llm=_llm(server), workers=[Worker(agent=worker, role="mail")])
    hand_over = "delegate_to_mail"
    cut = [_reply("chat", how, [(hand_over, '{"task": "Write to')], cut=True)]
    if who == "worker":
        cut = [
            _reply("chat", how, [(hand_over, '{"task": "Write to Ana"}')], cut=False),
            # A worker is never streamed.
            _reply("chat", "run", [("send_email", '{"to": "a')], cut=True),
            _reply("chat", how, [], cut=False, text="Mail failed."),
        ]
    server.set_response_sequence(cut)
    if who == "supervisor":
        with pytest.raises(LLMError, match=f"token limit.*{hand_over}"):
            getattr(team, how)("Write to Ana")
    else:
        assert getattr(team, how)("Write to Ana").output == "Mail failed."
        told = json.dumps(server.requests[2]["body"]["messages"])
        assert "cut off at the token limit" in told
    assert (mail.sent, len(server.requests)) == ([], len(cut))


# ── what stays as it was ───────────────────────────────────────────────────


@pytest.mark.parametrize(("api", "how"), PATHS)
def test_a_text_answer_cut_off_is_still_returned(api: str, how: str, server: Any) -> None:
    if api == "bedrock":
        pytest.importorskip("boto3")
    server.set_response_sequence([_reply(api, how, [], cut=True, text="Remote work is")])
    result = getattr(Agent(name="office", llm=_llm(server, api), tools=[Mail().tool]), how)("Hi")
    assert (result.status, result.output) == ("completed", "Remote work is")


@pytest.mark.parametrize("how", ["run", "stream"])
@pytest.mark.parametrize("api", ["chat", "responses"])
def test_a_whole_call_at_the_limit_still_runs(api: str, how: str, server: Any) -> None:
    replies = [_reply(api, how, [("send_email", WHOLE)], cut=True)]
    if api == "responses":  # the limit fell after the call, so the call itself is complete
        fixed = json.dumps(replies[0][1]) if how == "run" else replies[0][1]
        fixed = fixed.replace(
            '"arguments": ' + json.dumps(WHOLE) + ', "status": "incomplete"',
            '"arguments": ' + json.dumps(WHOLE) + ', "status": "completed"',
        )
        replies = [(200, fixed, *replies[0][2:])]
    server.set_response_sequence([*replies, _reply(api, how, [], cut=False, text="Done.")])
    mail = Mail()
    result = getattr(Agent(name="office", llm=_llm(server, api), tools=[mail.tool]), how)("Hi")
    assert (result.output, mail.sent) == ("Done.", [("ana@example.com", "Hello Ana")])


def test_claudes_whole_call_before_cut_off_text_still_runs(server: Any) -> None:
    status, reply = _reply("anthropic", "run", [("send_email", WHOLE)], cut=False)
    reply["content"].append({"type": "text", "text": "And now I"})
    reply["stop_reason"] = "max_tokens"
    done = _reply("anthropic", "run", [], cut=False, text="Done.")
    server.set_response_sequence([(status, reply), done])
    mail = Mail()
    agent = Agent(name="office", llm=_llm(server, "anthropic"), tools=[mail.tool])
    assert agent.run("Hi").output == "Done." and len(mail.sent) == 1


@pytest.mark.parametrize("empty", ["", None, "{}"], ids=repr)
@pytest.mark.parametrize("how", ["run", "stream"])
def test_a_call_without_arguments_still_runs(how: str, empty: Any, server: Any) -> None:
    server.set_response_sequence(
        [
            _reply("chat", how, [("send_email", empty)], cut=False),
            _reply("chat", how, [], cut=False, text="Done."),
        ]
    )
    mail = Mail()
    result = getattr(Agent(name="office", llm=_llm(server), tools=[mail.tool]), how)("Hi")
    assert (result.output, mail.sent) == ("Done.", [("everyone", "")])


def test_a_refusal_in_the_middle_of_a_call_still_ends_the_run(server: Any) -> None:
    """Claude can stop a reply halfway for safety. Asking again would be refused again."""
    status, body, kind = _reply("anthropic", "stream", [("send_email", '{"to": "a')], cut=True)
    server.set_response_sequence([(status, body.replace("max_tokens", "refusal"), kind)])
    mail = Mail()
    agent = Agent(name="office", llm=_llm(server, "anthropic"), tools=[mail.tool])
    assert agent.stream("Hi").status == "completed"
    assert (mail.sent, len(server.requests)) == ([], 1)


# ── the model wrote broken JSON ────────────────────────────────────────────

BROKEN = ['{"to": "ana@example.com", "body": "Hel', "{'to': 'ana'}", '["ana"]', "null"]


@pytest.mark.parametrize("extra", ["plain", "parallel", "wrap_model", "checkpointer"])
@pytest.mark.parametrize("broken", BROKEN)
@pytest.mark.parametrize(
    ("api", "how"),
    [("chat", "run"), ("chat", "stream"), ("responses", "run"), ("responses", "stream")]
    + [("anthropic", "stream")],
)
def test_the_model_is_told_and_can_send_the_call_again(
    api: str, how: str, broken: str, extra: str, server: Any, tmp_path: Path
) -> None:
    options: dict[str, Any] = {
        "plain": {},
        "parallel": {"config": AgentConfig(parallel_tools=True)},
        "wrap_model": {"middleware": [_Onion()]},
        "checkpointer": {"checkpointer": SQLiteCheckpointer(str(tmp_path / "cp.db"))},
    }[extra]
    again = '{"to": "ana@example.com", "body": "Again"}'
    server.set_response_sequence(
        [
            _reply(api, how, [("send_email", broken), ("send_email", WHOLE)], cut=False),
            _reply(api, how, [("send_email", again)], cut=False),
            _reply(api, how, [], cut=False, text="Done."),
        ]
    )
    mail = Mail()
    agent = Agent(name="office", llm=_llm(server, api), tools=[mail.tool], **options)
    result = getattr(agent, how)("Write to Ana")

    assert (result.status, result.output) == ("completed", "Done.")
    # The whole call beside it ran, the broken one did not, and its second try did.
    assert mail.sent == [("ana@example.com", "Hello Ana"), ("ana@example.com", "Again")]
    told = json.dumps(server.requests[1]["body"])
    assert "The arguments of the call to the tool 'send_email' are not a valid JSON object" in told
    if how == "run":
        assert ["error" in c for c in result.tool_calls] == [True, False, False]


@pytest.mark.parametrize("how", ["run", "stream"])
def test_a_broken_structured_answer_is_asked_for_again(how: str, server: Any) -> None:
    class Email(BaseModel):
        to: str = "everyone"

    config = AgentConfig(output_mode="tool")
    agent = Agent(name="office", llm=_llm(server), output_type=Email, config=config)
    answer = agent._final_tool()
    server.set_response_sequence(
        [
            _reply("chat", how, [(answer, "{'to': 'ana'}")], cut=False),
            _reply("chat", how, [(answer, '{"to": "ana"}')], cut=False),
        ]
    )
    assert json.loads(getattr(agent, how)("Hi").output) == {"to": "ana"}


# ── the client on its own ──────────────────────────────────────────────────


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize(
    ("cut", "says"), [(True, "token limit"), (False, "not a valid JSON object")]
)
def test_the_client_raises_a_clear_error(api: str, cut: bool, says: str, server: Any) -> None:
    server.set_response_sequence([_reply(api, "run", [("send_email", '{"to": "a')], cut=cut)])
    tools = [Mail().tool.to_openai_format()]
    with pytest.raises(LLMError, match=says):
        asyncio.run(_llm(server, api).acomplete([UserMessage("hi")], tools=tools))


@pytest.mark.parametrize("api", ["anthropic", "bedrock"])
def test_claudes_cut_off_reply_still_reaches_a_direct_caller(api: str, server: Any) -> None:
    if api == "bedrock":
        pytest.importorskip("boto3")
    server.set_response_sequence(
        [_reply(api, "run", [("send_email", CUTS["inside an argument"])], cut=True)]
    )
    response = asyncio.run(_llm(server, api).acomplete([UserMessage("hi")]))
    assert response.tool_calls[0].arguments == {"to": "ana@example.com"}
    assert "unfinished" not in json.dumps(response.model_dump())


@pytest.mark.parametrize("api", ["chat", "responses", "anthropic"])
def test_the_stream_names_the_calls_that_did_not_finish(api: str, server: Any) -> None:
    calls = [("lookup", "{}"), ("send_email", CUTS["inside an argument"])]
    server.set_response_sequence([_reply(api, "stream", calls, cut=True)])

    async def collect() -> list[Any]:
        return [e async for e in _llm(server, api).astream([UserMessage("hi")])]

    events = asyncio.run(collect())
    assert [e.tool_name for e in events if isinstance(e, ToolCallEnd)] == ["lookup"]
    (done,) = [e for e in events if isinstance(e, StreamDone)]
    assert done.unfinished_calls == [ToolCallStart(call_id="c1", tool_name="send_email")]
