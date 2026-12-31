"""Live gate: an image and a PDF given to a streamed run are saved with its trace (1.115.0).

Real OpenAI and Claude models read both files. Up to 1.114.0 a streamed run saved neither.
Every way of running: ``tests/test_stream_attachments.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

FIXTURES = Path(__file__).parent.parent / "fixtures" / "multimodal"
CAT, CONTRACT = FIXTURES / "cat.jpg", FIXTURES / "contract.pdf"


async def _read(events: AsyncIterator[Any]) -> str:
    return "".join([getattr(event, "text", "") or "" async for event in events])


@pytest.mark.parametrize("way", ["stream", "astream"])
@pytest.mark.parametrize(
    ("provider", "model"), [("openai", "gpt-5.4-mini"), ("anthropic", "claude-haiku-5-5")]
)
def test_the_files_of_a_streamed_run_are_saved(
    provider: str, model: str, way: str, project_local_db: Path
) -> None:
    require_env()
    require_anthropic()
    import fastaiagent as fa
    from fastaiagent import PDF, Image
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.attachments import list_attachments_for_span

    agent = fa.Agent(
        name="sdk-files",
        system_prompt="Be brief.",
        llm=fa.LLMClient(provider=provider, model=model),
    )
    ask = [
        "Which word is in the image, and what kind of document is the PDF?",
        Image.from_file(CAT),
        PDF.from_file(CONTRACT),
    ]
    if way == "stream":
        answer = str(agent.stream(ask).output)
    else:
        answer = asyncio.run(_read(agent.astream(ask)))
    assert "cat" in answer.lower() and "agreement" in answer.lower(), answer

    store = TraceStore(db_path=str(project_local_db))
    (trace,) = store.list_traces(last_hours=None)
    (step,) = [s for s in store.get_trace(trace.trace_id).spans if s.name == "agent.sdk-files"]
    saved = list_attachments_for_span(db=store._db, trace_id=trace.trace_id, span_id=step.span_id)
    assert {(a.media_type, a.size_bytes) for a in saved} == {
        ("image/jpeg", CAT.stat().st_size),
        ("application/pdf", CONTRACT.stat().st_size),
    }
