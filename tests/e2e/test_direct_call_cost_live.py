"""Live gate for the 1.115.0 fix: a call an app makes with the OpenAI or Claude SDK itself is
traced with the counts, the cost and the instructions it really had.

Every check compares the trace with what the provider reported for that same call. The prompt is
long enough to be cached: the cached part was missing from the trace, and Claude's instructions
too. Every shape of reply: ``tests/test_direct_call_cost.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

GPT = "gpt-5.4-mini"
HAIKU = "claude-haiku-5-5"
SAVED = "fastaiagent.cost.total_usd"
ASK = [{"role": "user", "content": "Say hi in one word."}]


@pytest.fixture
def db(project_local_db: Path) -> Iterator[Path]:
    require_env()
    require_anthropic()
    pytest.importorskip("openai")
    pytest.importorskip("anthropic")
    import fastaiagent as fa
    from fastaiagent.integrations import anthropic as claude_int
    from fastaiagent.integrations import openai as openai_int

    fa.disconnect()
    openai_int.enable()
    claude_int.enable()
    yield project_local_db
    openai_int.disable()
    claude_int.disable()
    fa.disconnect()


def _rules() -> str:
    """Long enough for both providers to cache, and new in every test."""
    return f"You are ORCA {uuid.uuid4().hex}, a parcel desk. Answer in one word. " + (
        "Policy text about parcels, customs and delays. " * 900
    )


def _openai(way: str, rules: str) -> dict[str, Any]:
    """One call; the counts OpenAI reported for it."""
    import openai

    kwargs: dict[str, Any] = {
        "model": GPT,
        "messages": [{"role": "system", "content": rules}, *ASK],
        "max_completion_tokens": 200,
    }
    if way == "stream":
        kwargs |= {"stream": True, "stream_options": {"include_usage": True}}
        chunks = list(openai.OpenAI().chat.completions.create(**kwargs))
        return next(c.usage for c in reversed(chunks) if c.usage).model_dump()
    if way == "async":

        async def go() -> Any:
            async with openai.AsyncOpenAI() as client:
                return await client.chat.completions.create(**kwargs)

        return asyncio.run(go()).usage.model_dump()
    return openai.OpenAI().chat.completions.create(**kwargs).usage.model_dump()


def _claude(way: str, rules: str) -> dict[str, Any]:
    """One call; the counts Claude reported for it."""
    import anthropic

    kwargs: dict[str, Any] = {
        "model": HAIKU,
        "max_tokens": 30,
        "system": [{"type": "text", "text": rules, "cache_control": {"type": "ephemeral"}}],
        "messages": ASK,
    }
    if way == "stream":
        with anthropic.Anthropic().messages.stream(**kwargs) as events:
            return events.get_final_message().usage.model_dump()
    if way == "async":

        async def go() -> Any:
            async with anthropic.AsyncAnthropic() as client:
                return await client.messages.create(**kwargs)

        return asyncio.run(go()).usage.model_dump()
    return anthropic.Anthropic().messages.create(**kwargs).usage.model_dump()


def _expected(name: str, usage: dict[str, Any]) -> tuple[tuple[int, int, int], float]:
    """(prompt, cached, reply) and the price, worked out here from the provider's own counts."""
    from fastaiagent._internal.pricing import compute_cost_usd

    if name == "openai":
        cached = (usage["prompt_tokens_details"] or {}).get("cached_tokens") or 0
        counts = (usage["prompt_tokens"], cached, usage["completion_tokens"])
        cost = compute_cost_usd(GPT, counts[0], counts[2], cached_tokens=cached)
    else:
        cached, written = usage["cache_read_input_tokens"], usage["cache_creation_input_tokens"]
        counts = (usage["input_tokens"] + cached + written, cached, usage["output_tokens"])
        cost = compute_cost_usd(
            HAIKU, counts[0], counts[2], cached_tokens=cached, cache_write_tokens=written
        )
    assert cost
    return counts, cost


def _latest(db: Path, seen: set[str]) -> tuple[str, dict[str, Any]]:
    from fastaiagent.trace import TraceStore

    store = TraceStore(db_path=str(db))
    (new,) = [t for t in store.list_traces(last_hours=None) if t.trace_id not in seen]
    seen.add(new.trace_id)
    (span,) = store.get_trace(new.trace_id).spans
    return new.trace_id, span.attributes


@pytest.mark.parametrize("name", ["openai", "claude"])
def test_the_trace_says_what_the_provider_reported(name: str, db: Path) -> None:
    call = _openai if name == "openai" else _claude
    rules, seen, cached = _rules(), set(), 0
    for way in ("create", "create", "stream", "async"):
        counts, cost = _expected(name, call(way, rules))
        _, a = _latest(db, seen)
        assert (
            a["gen_ai.usage.input_tokens"],
            a["gen_ai.usage.cache_read.input_tokens"],
            a["gen_ai.usage.output_tokens"],
        ) == counts, way
        assert a[SAVED] == pytest.approx(cost), way
        first, *rest = json.loads(a["gen_ai.request.messages"])
        assert first["role"] == "system" and rules in json.dumps(first["content"])
        assert rest == ASK
        cached = max(cached, counts[1])
    assert cached > 1000, "no call read the cache, so this checked nothing"


def test_a_claude_stream_left_early_saves_no_cost(db: Path) -> None:
    import anthropic

    from fastaiagent.ui.trace_cost import span_cost

    rules = _rules()
    _claude("create", rules)
    seen: set[str] = set()
    _latest(db, seen)
    with anthropic.Anthropic().messages.stream(
        model=HAIKU,
        max_tokens=400,
        system=[{"type": "text", "text": rules, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": "Write 150 words about parcels."}],
    ) as events:
        next(iter(events.text_stream))
    _, a = _latest(db, seen)
    read = a["gen_ai.usage.cache_read.input_tokens"]
    assert read > 1000 and a["gen_ai.usage.input_tokens"] > read
    assert SAVED not in a
    # The Local UI's estimate has the cache's rate: far below the full price of the prompt.
    from fastaiagent._internal.pricing import compute_cost_usd

    full = compute_cost_usd(HAIKU, a["gen_ai.usage.input_tokens"], 1)
    assert 0 < span_cost(a) < full / 3


def test_a_claude_web_search_is_in_the_cost(db: Path) -> None:
    import anthropic

    from fastaiagent._internal.pricing import compute_cost_usd

    reply = anthropic.Anthropic().messages.create(
        model=HAIKU,
        max_tokens=600,
        messages=[{"role": "user", "content": "Search once: the newest stable Python version?"}],
        tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 1}],
        tool_choice={"type": "tool", "name": "web_search"},
    )
    searches = reply.usage.server_tool_use.web_search_requests
    assert searches, "Claude did not search, so this checked nothing"
    _, a = _latest(db, set())
    u = reply.usage
    tokens = compute_cost_usd(HAIKU, u.input_tokens, u.output_tokens)
    assert a[SAVED] == pytest.approx(tokens + searches * 0.01)


@pytest.mark.parametrize("name", ["openai", "claude"])
def test_the_plane_gets_the_whole_prompt(name: str, db: Path) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent._platform.api import get_platform_api

    connect: dict[str, Any] = {
        "api_key": os.environ["FASTAIAGENT_API_KEY"],
        "target": os.environ["FASTAIAGENT_TARGET"],
        "auto_register": False,
    }
    call = _openai if name == "openai" else _claude
    rules, seen = _rules(), set()
    fa.connect(**connect)
    call("create", rules)
    _latest(db, seen)
    counts, _ = _expected(name, call("create", rules))
    trace_id, _ = _latest(db, seen)
    fa.disconnect()

    # A second connection to read it back.
    fa.connect(**connect)
    for _ in range(30):
        try:
            there = get_platform_api().get(f"/public/v1/traces/{trace_id}")
            if there.get("spans"):
                break
        except Exception:  # noqa: BLE001 - not there yet
            pass
        time.sleep(1)
    else:
        pytest.fail("the trace did not reach the plane")
    assert there["total_tokens"] == counts[0] + counts[2]
    assert rules[:40] in json.dumps(there["spans"])
