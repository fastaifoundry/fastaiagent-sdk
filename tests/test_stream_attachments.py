"""An image and a PDF given to a streamed run are saved with its trace, as for ``run()`` (1.115.0).

Up to 1.114.0 ``stream()`` and ``astream()`` saved neither, so the trace page showed no picture and
the file could not be opened from it. The step that saves them is shared with ``run()`` since the
replay audit; this pins it for every way of starting a run.

No mocks: the real ``openai`` client talks to :mod:`tests._sse_provider` over a socket.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent import PDF, Image
from fastaiagent.agent import Swarm
from fastaiagent.trace import TraceStore
from fastaiagent.trace.attachments import list_attachments_for_span
from tests._sse_provider import Reply, SSEProvider, openai_stream

FIXTURES = Path(__file__).parent / "fixtures" / "multimodal"
CAT, CONTRACT = FIXTURES / "cat.jpg", FIXTURES / "contract.pdf"

WHOLE = Reply(
    body={
        "id": "c1",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-5.4-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "A cat."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
)


@pytest.fixture
def server(project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    for key in ("FASTAIAGENT_API_KEY", "FASTAIAGENT_TARGET"):
        monkeypatch.delenv(key, raising=False)
    running = SSEProvider().start()
    try:
        yield running
    finally:
        running.stop()


def _agent(server: SSEProvider, name: str = "desk") -> fa.Agent:
    llm = fa.LLMClient(
        provider="openai", model="gpt-5.4-mini", api_key="test", base_url=server.url + "/v1"
    )
    return fa.Agent(name=name, system_prompt="Be brief.", llm=llm)


def _swarm(server: SSEProvider) -> Swarm:
    return Swarm(
        name="team",
        agents=[_agent(server), _agent(server, "second")],
        entrypoint="desk",
        handoffs={"desk": ["second"], "second": []},
    )


async def _read(events: AsyncIterator[Any]) -> None:
    async for _ in events:
        pass


WAYS: dict[str, Callable[[Any, Any], Any]] = {
    "run": lambda target, ask: target.run(ask),
    "arun": lambda target, ask: asyncio.run(target.arun(ask)),
    "stream": lambda target, ask: target.stream(ask),
    "astream": lambda target, ask: asyncio.run(_read(target.astream(ask))),
}


@pytest.mark.parametrize("way", list(WAYS))
@pytest.mark.parametrize("make", [_agent, _swarm], ids=["agent", "swarm"])
def test_the_files_are_saved_with_the_trace(
    make: Callable[[SSEProvider], Any], way: str, server: SSEProvider
) -> None:
    server.script(Reply(events=openai_stream("A cat.")) if "stream" in way else WHOLE)
    WAYS[way](make(server), ["What are these?", Image.from_file(CAT), PDF.from_file(CONTRACT)])

    store = TraceStore()
    (trace,) = store.list_traces(last_hours=None)
    (step,) = [s for s in store.get_trace(trace.trace_id).spans if s.name == "agent.desk"]
    saved = list_attachments_for_span(db=store._db, trace_id=trace.trace_id, span_id=step.span_id)
    assert {(a.media_type, a.size_bytes) for a in saved} == {
        ("image/jpeg", CAT.stat().st_size),
        ("application/pdf", CONTRACT.stat().st_size),
    }
    assert all(a.thumbnail for a in saved)
