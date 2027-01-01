"""``metadata={...}`` given to a streamed run is saved, as it is for ``run()`` (1.115.0).

``Agent.astream()`` and ``Agent.stream()`` took the argument with no error and dropped it: it was
not in the trace, a search did not find the run, and the control plane never got it. A streamed
``Supervisor`` and ``Swarm`` go through the same method, so they lost it too.

No mocks: the real ``openai`` client talks to :mod:`tests._sse_provider` over a socket, and the
labels are read back from ``local.db``.

Sweep: agent/supervisor/swarm × ``run``/``arun``/``stream``/``astream``.
Real calls and the control plane: ``tests/e2e/test_stream_metadata_live.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent.agent import Supervisor, Swarm, Worker
from fastaiagent.llm.stream import TextDelta
from fastaiagent.trace import TraceStore
from tests._sse_provider import Reply, SSEProvider, openai_chunk, openai_stream

LABELS = {"customer": "acme-4271", "n": 3, "vip": True, "tags": ["a", "b"], "nothing": None}
#: What the trace holds for them: a list as JSON text, and no entry for ``None``.
SAVED = {"customer": "acme-4271", "n": 3, "vip": True, "tags": '["a", "b"]'}
PREFIX = "fastaiagent.meta."

WHOLE = Reply(
    body={
        "id": "c1",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-5.4-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
)
STREAMED = Reply(events=openai_stream("Hel", "lo!"))


@pytest.fixture(scope="module")
def running() -> Any:
    server = SSEProvider().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def server(running: SSEProvider, project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    for key in ("FASTAIAGENT_API_KEY", "FASTAIAGENT_TARGET"):
        monkeypatch.delenv(key, raising=False)
    running.script(STREAMED)
    return running


def _llm(server: SSEProvider) -> fa.LLMClient:
    return fa.LLMClient(
        provider="openai", model="gpt-5.4-mini", api_key="test", base_url=server.url + "/v1"
    )


def _agent(server: SSEProvider, name: str = "desk") -> fa.Agent:
    return fa.Agent(name=name, system_prompt="Answer in one word.", llm=_llm(server))


def _supervisor(server: SSEProvider) -> Supervisor:
    worker = Worker(agent=_agent(server, "greeter"), role="greeter", description="says hello")
    return Supervisor(name="desk", llm=_llm(server), workers=[worker])


def _swarm(server: SSEProvider) -> Swarm:
    return Swarm(
        name="team",
        agents=[_agent(server, "desk"), _agent(server, "second")],
        entrypoint="desk",
        handoffs={"desk": ["second"], "second": []},
    )


async def _read(events: AsyncIterator[Any]) -> str:
    return "".join([e.text async for e in events if isinstance(e, TextDelta)])


#: Each way returns the answer, so a check also sees that the run itself is unchanged.
WAYS: dict[str, Callable[..., str]] = {
    "run": lambda target, **kw: target.run("Say hello", **kw).output,
    "arun": lambda target, **kw: asyncio.run(target.arun("Say hello", **kw)).output,
    "stream": lambda target, **kw: target.stream("Say hello", **kw).output,
    "astream": lambda target, **kw: asyncio.run(_read(target.astream("Say hello", **kw))),
}
KINDS: dict[str, Callable[[SSEProvider], Any]] = {
    "agent": _agent,
    "supervisor": _supervisor,
    "swarm": _swarm,
}
#: ``Swarm.run()`` and ``Swarm.stream()`` have no ``metadata`` argument: a clear ``TypeError``.
CASES = [
    (kind, way)
    for kind in KINDS
    for way in WAYS
    if (kind, way) not in {("swarm", "run"), ("swarm", "stream")}
]


def _labels() -> dict[str, dict[str, Any]]:
    """The labels in the one trace of the test, for each step that has any."""
    store = TraceStore()
    (trace,) = store.list_traces(last_hours=None)
    found: dict[str, dict[str, Any]] = {}
    for span in store.get_trace(trace.trace_id).spans:
        labels = {
            key.removeprefix(PREFIX): value
            for key, value in span.attributes.items()
            if key.startswith(PREFIX)
        }
        if labels:
            found[span.name] = labels
    return found


@pytest.mark.parametrize(("kind", "way"), CASES, ids=[f"{k}.{w}" for k, w in CASES])
def test_the_labels_are_in_the_trace(kind: str, way: str, server: SSEProvider) -> None:
    server.script(STREAMED if "stream" in way else WHOLE)
    assert WAYS[way](KINDS[kind](server), metadata=dict(LABELS)) == "Hello!"
    assert _labels() == {"agent.desk": SAVED}
    assert len(TraceStore().search("acme-4271")) == 1
    assert "acme-4271" not in json.dumps(server.requests), "labels are not for the model"


def test_every_agent_of_a_streamed_swarm_has_them(server: SSEProvider) -> None:
    call = {
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": "handoff_to_second", "arguments": '{"reason": "billing"}'},
    }
    handoff = openai_chunk()
    handoff["choices"][0]["delta"] = {"tool_calls": [call]}
    server.script(
        Reply(
            events=[(None, handoff), (None, openai_chunk(finish="tool_calls")), (None, "[DONE]")]
        ),
        STREAMED,
    )
    answer = asyncio.run(_read(_swarm(server).astream("Say hello", metadata=dict(LABELS))))
    assert answer == "Hello!"
    assert _labels() == {"agent.desk": SAVED, "agent.second": SAVED}


def test_a_stream_left_early_has_them(server: SSEProvider) -> None:
    async def first_word() -> None:
        async with aclosing(_agent(server).astream("Say hello", metadata=dict(LABELS))) as events:
            async for event in events:
                if isinstance(event, TextDelta):
                    break

    asyncio.run(first_word())
    assert _labels() == {"agent.desk": SAVED}


def test_a_stream_that_fails_has_them(server: SSEProvider) -> None:
    server.script(Reply(status=400, body={"error": {"message": "no", "type": "invalid"}}))
    with pytest.raises(fa.FastAIAgentError):
        _agent(server).stream("Say hello", metadata=dict(LABELS))
    assert _labels() == {"agent.desk": SAVED}


@pytest.mark.parametrize("given", [{}, {"metadata": None}, {"metadata": {}}], ids=str)
@pytest.mark.parametrize("way", ["stream", "astream"])
def test_a_stream_without_labels_is_as_before(
    way: str, given: dict[str, Any], server: SSEProvider
) -> None:
    assert WAYS[way](_agent(server), **given) == "Hello!"
    assert _labels() == {}


@pytest.mark.parametrize("way", list(WAYS))
def test_with_the_run_step_off_there_is_no_place_for_them(way: str, server: SSEProvider) -> None:
    """``trace=False``: the caller owns the run's step. All four ways are the same."""
    server.script(STREAMED if "stream" in way else WHOLE)
    assert WAYS[way](_agent(server), trace=False, metadata=dict(LABELS)) == "Hello!"
    assert _labels() == {}
