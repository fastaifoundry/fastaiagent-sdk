"""Live gate for the 1.115.0 fix: ``connect(export_traces=False)`` after a ``connect()``.

Real models and a real plane, read back: before, the prompt was there to read. Every order
of calls: ``tests/test_connect_again.py``.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


@pytest.fixture(autouse=True)
def _own_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.delenv("FASTAIAGENT_TRACE_PAYLOADS", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield
    fa.disconnect()
    reset_config()
    otel.reset()


def _connect(**kwargs: Any) -> None:
    import fastaiagent as fa

    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        auto_register=False,
        export_checkpoints=False,
        **kwargs,
    )


def _run(provider: tuple[str, str], stream: bool = False) -> tuple[str, str]:
    """A real run; its trace id and a word only its prompt has."""
    import asyncio

    import fastaiagent as fa

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
    extra = {"reasoning": "none"} if vendor == "openai" else {}
    llm = fa.LLMClient(provider=vendor, model=model, **extra)
    agent = fa.Agent(name="sdk-connect-again", system_prompt="Answer in one word.", llm=llm)
    word = f"ref-{uuid.uuid4().hex[:10]}"
    if stream:

        async def read() -> None:
            async for _ in agent.astream(f"Say ok. {word}"):
                pass

        asyncio.run(read())
    else:
        agent.run(f"Say ok. {word}")
    return str(fa.TraceStore().list_traces()[0].trace_id), word


def _on_plane(trace_id: str) -> httpx.Response:
    for _ in range(12):
        answer = httpx.get(
            f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/traces/{trace_id}",
            headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]},
            timeout=20,
        )
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    return answer


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("stream", [False, True], ids=["run", "astream"])
def test_no_trace_leaves_after_traces_are_turned_off(
    provider: tuple[str, str], stream: bool
) -> None:
    import fastaiagent as fa
    from fastaiagent.trace import otel

    _connect()
    before, before_word = _run(provider, stream)
    _connect(export_traces=False)
    off, _ = _run(provider, stream)
    otel.get_tracer_provider().force_flush()
    assert _on_plane(off).status_code == 404

    _connect()
    after, after_word = _run(provider, stream)
    fa.disconnect()
    for trace_id, word in ((before, before_word), (after, after_word)):
        answer = _on_plane(trace_id)
        assert answer.status_code == 200 and word in answer.text
    assert _on_plane(off).status_code == 404, "a later connect() does not send it either"


def test_a_trace_is_sent_when_connect_is_called_again_before_disconnect() -> None:
    import fastaiagent as fa

    _connect()
    trace_id, word = _run(("openai", "gpt-5.4-mini"))
    _connect()
    fa.disconnect()
    answer = _on_plane(trace_id)
    assert answer.status_code == 200 and word in answer.text
