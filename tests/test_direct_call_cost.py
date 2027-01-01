"""A call an app makes with the OpenAI or Claude SDK itself (``fastaiagent.integrations``)
is traced with the counts, the cost and the instructions it really had (1.115.0).

Three things were wrong. The cached part of a prompt was left out (Claude reports it apart from
``input_tokens``, so a 13,557-token prompt was traced as 10), no cost was saved with the call (the
Local UI estimated one without the cache, the control plane showed "not known"), and Claude's
``system=`` was not in the trace.

No mocks: the real ``openai`` and ``anthropic`` clients talk to :mod:`tests._sse_provider` over a
socket, and the spans are read from ``local.db`` as the Local UI reads them. The models here have
prices set by the test, so a price change does not move the numbers.

Sweep: provider × sync/async × whole reply / ``stream=True`` / the SDK's ``.stream()`` helper.
Real calls: ``tests/e2e/test_direct_call_cost_live.py``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from tests._sse_provider import Reply, SSEProvider, anthropic_stream, openai_stream

openai = pytest.importorskip("openai")
anthropic = pytest.importorskip("anthropic")

MODEL = "priced-by-the-test"
#: USD per million tokens: input, output, read from the cache, written to it.
RATES = (10.0, 20.0, 1.0, 12.5)

#: A 1,000-token prompt and a 100-token reply, as each provider reports them.
OPENAI_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 100,
    "total_tokens": 1100,
    "prompt_tokens_details": {"cached_tokens": 800},
    "completion_tokens_details": {"reasoning_tokens": 40},
}
OPENAI_COST = (200 * 10 + 800 * 1 + 100 * 20) / 1e6
CLAUDE_USAGE = {
    "input_tokens": 100,
    "cache_read_input_tokens": 700,
    "cache_creation_input_tokens": 200,
    "output_tokens": 100,
}
CLAUDE_COST = (100 * 10 + 700 * 1 + 200 * 12.5 + 100 * 20) / 1e6

ASYNC = pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
WAYS = pytest.mark.parametrize("way", ["create", "stream=True", ".stream()"])
PROVIDERS = pytest.mark.parametrize("name", ["openai", "claude"])


@pytest.fixture(scope="module")
def server() -> Any:
    running = SSEProvider().start()
    try:
        yield running
    finally:
        running.stop()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastaiagent._internal.config import reset_config
    from fastaiagent._internal.pricing import set_rate_overrides
    from fastaiagent.integrations import anthropic as claude_int
    from fastaiagent.integrations import openai as openai_int
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    for key in ("FASTAIAGENT_API_KEY", "FASTAIAGENT_TARGET", "FASTAIAGENT_TRACE_PAYLOADS"):
        monkeypatch.delenv(key, raising=False)
    reset_config()
    otel.reset()
    set_rate_overrides({MODEL: RATES})
    openai_int.enable()
    claude_int.enable()
    try:
        yield path
    finally:
        openai_int.disable()
        claude_int.disable()
        set_rate_overrides(None)
        otel.reset()
        reset_config()


# -- what the provider sends ------------------------------------------------------


def _reply(name: str, way: str, usage: dict[str, Any] | None = None) -> Reply:
    if name == "openai":
        usage = OPENAI_USAGE if usage is None else usage
        if way == "create":
            return Reply(
                body={
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "Hello!"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                }
            )
        events = openai_stream("Hel", "lo!")
        events[-2][1]["usage"] = usage
        return Reply(events=events)
    usage = CLAUDE_USAGE if usage is None else usage
    if way == "create":
        return Reply(
            body={
                "id": "m1",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [{"type": "text", "text": "Hello!"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": usage,
            }
        )
    # Claude sends the prompt's counts first and the reply's count last.
    events = anthropic_stream("Hel", "lo!")
    last = {k: v for k, v in usage.items() if k in ("output_tokens", "server_tool_use")}
    events[0][1]["message"]["usage"] = {**usage, "output_tokens": 1, "server_tool_use": None}
    events[-2][1]["usage"] = last
    return Reply(events=events)


# -- the app's own call -------------------------------------------------------------


def _call(
    name: str,
    way: str,
    server: SSEProvider,
    *,
    is_async: bool = False,
    leave_early: bool = False,
    **extra: Any,
) -> None:
    kwargs: dict[str, Any] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }
    if name == "openai":
        cls = openai.AsyncOpenAI if is_async else openai.OpenAI
        client = cls(api_key="k", base_url=f"{server.url}/v1", max_retries=0)
        calls = client.chat.completions
        if way != "create":
            kwargs.setdefault("stream_options", {"include_usage": True})
    else:
        cls = anthropic.AsyncAnthropic if is_async else anthropic.Anthropic
        client = cls(api_key="k", base_url=server.url, max_retries=0)
        calls = client.messages
        kwargs["max_tokens"] = 64
    if way == "stream=True":
        kwargs["stream"] = True

    if not is_async:
        if way == "create":
            calls.create(**kwargs)
            return
        with calls.stream(**kwargs) if way == ".stream()" else calls.create(**kwargs) as events:
            for i, _ in enumerate(events):
                if leave_early and i == 2:
                    break
        return

    async def go() -> None:
        if way == "create":
            await calls.create(**kwargs)
            return
        manager = calls.stream(**kwargs) if way == ".stream()" else await calls.create(**kwargs)
        async with manager as events:
            i = 0
            async for _ in events:
                if leave_early and i == 2:
                    break
                i += 1

    asyncio.run(go())


# -- what the trace holds -----------------------------------------------------------


def _trace(db: Path) -> Any:
    from fastaiagent.trace import TraceStore

    store = TraceStore(db_path=str(db))
    (summary,) = store.list_traces(last_hours=None)
    return store.get_trace(summary.trace_id)


def _span(db: Path) -> dict[str, Any]:
    (span,) = _trace(db).spans
    return span.attributes


def _counts(a: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(
        a.get(f"gen_ai.usage.{key}")
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read.input_tokens",
            "cache_creation.input_tokens",
            "reasoning_tokens",
        )
    )


def _ui_costs(db: Path) -> dict[str, float | None]:
    """The one trace's cost everywhere the Local UI and its export show it."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    with TestClient(build_app(db_path=str(db), no_auth=True)) as ui:
        (row,) = ui.get("/api/traces").json()["rows"]
        export = ui.get(f"/api/traces/{row['trace_id']}/export").json()
        (model,) = ui.get("/api/analytics/costs?group_by=model&period=all").json()["rows"]
    return {
        "list": row["total_cost_usd"],
        "export": export["trace"]["total_cost"],
        "exported step": export["spans"][0]["cost"],
        "analytics": model["cost_usd"],
    }


SAVED = "fastaiagent.cost.total_usd"


@WAYS
@ASYNC
@PROVIDERS
def test_the_cached_prompt_is_counted_and_the_cost_is_saved(
    name: str, is_async: bool, way: str, server: SSEProvider, db: Path
) -> None:
    server.script(_reply(name, way))
    _call(name, way, server, is_async=is_async)
    a = _span(db)
    if name == "openai":
        assert _counts(a) == (1000, 100, 800, None, 40)
        assert a[SAVED] == pytest.approx(OPENAI_COST)
    else:
        assert _counts(a) == (1000, 100, 700, 200, None)
        assert a[SAVED] == pytest.approx(CLAUDE_COST)
    assert a["gen_ai.response.content"] == "Hello!"


@pytest.mark.parametrize("way", ["create", "stream=True"])
@PROVIDERS
def test_the_local_ui_shows_the_saved_cost(
    name: str, way: str, server: SSEProvider, db: Path
) -> None:
    server.script(_reply(name, way))
    _call(name, way, server)
    real = OPENAI_COST if name == "openai" else CLAUDE_COST
    for where, cost in _ui_costs(db).items():
        assert cost == pytest.approx(real, abs=1e-6), where


@pytest.mark.parametrize("way", ["create", "stream=True"])
@PROVIDERS
def test_a_model_without_a_price_stays_not_known(
    name: str, way: str, server: SSEProvider, db: Path
) -> None:
    server.script(_reply(name, way))
    _call(name, way, server, model="nobody-priced-this")
    a = _span(db)
    assert _counts(a)[:3] == ((1000, 100, 800) if name == "openai" else (1000, 100, 700))
    assert SAVED not in a


def test_an_openai_stream_without_counts_has_no_cost(server: SSEProvider, db: Path) -> None:
    """OpenAI sends them only with ``include_usage``: unknown, not free."""
    server.script(Reply(events=openai_stream("Hel", "lo!", usage=False)))
    _call("openai", "stream=True", server, stream_options={"include_usage": False})
    a = _span(db)
    assert _counts(a) == (None,) * 5
    assert SAVED not in a


@pytest.mark.parametrize("way", ["stream=True", ".stream()"])
@ASYNC
def test_a_claude_stream_left_early_has_an_estimate_and_no_saved_cost(
    is_async: bool, way: str, server: SSEProvider, db: Path
) -> None:
    """Claude sends the reply's count last, so an exact-looking cost would be too low. The
    estimate the Local UI makes instead prices the cached prompt at the cache's rate."""
    server.script(_reply("claude", way))
    _call("claude", way, server, is_async=is_async, leave_early=True)
    a = _span(db)
    assert _counts(a) == (1000, 1, 700, 200, None)
    assert SAVED not in a
    estimate = (100 * 10 + 700 * 1 + 200 * 12.5 + 1 * 20) / 1e6
    for where, cost in _ui_costs(db).items():
        assert cost == pytest.approx(estimate, abs=1e-6), where


@pytest.mark.parametrize("way", ["create", "stream=True"])
def test_claude_web_searches_are_in_the_cost(way: str, server: SSEProvider, db: Path) -> None:
    usage = {**CLAUDE_USAGE, "server_tool_use": {"web_search_requests": 2, "web_fetch_requests": 0}}
    server.script(_reply("claude", way, usage))
    _call("claude", way, server)
    assert _span(db)[SAVED] == pytest.approx(CLAUDE_COST + 2 * 0.01)


@pytest.mark.parametrize("way", ["create", "stream=True"])
def test_a_one_hour_cache_write_has_its_own_price(way: str, server: SSEProvider, db: Path) -> None:
    from fastaiagent._internal.pricing import compute_cost_usd

    model = "claude-haiku-5-5"
    usage = {
        **CLAUDE_USAGE,
        "cache_creation": {"ephemeral_1h_input_tokens": 200, "ephemeral_5m_input_tokens": 0},
    }
    server.script(_reply("claude", way, usage))
    _call("claude", way, server, model=model)
    counts = {"cached_tokens": 700, "cache_write_tokens": 200}
    one_hour = compute_cost_usd(model, 1000, 100, **counts, cache_write_1h_tokens=200)
    assert one_hour != compute_cost_usd(model, 1000, 100, **counts)
    assert _span(db)[SAVED] == pytest.approx(one_hour)


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None},
        {"prompt_tokens": 5, "completion_tokens": 1, "prompt_tokens_details": None},
        {"prompt_tokens": 5, "completion_tokens": 1, "prompt_tokens_details": "none"},
        {"prompt_tokens": "five", "completion_tokens": [], "total_tokens": {}},
        {"note": "a server of its own"},
    ],
    ids=["nulls", "no details", "text details", "wrong types", "other keys"],
)
@pytest.mark.parametrize("way", ["create", "stream=True"])
def test_odd_counts_from_a_compatible_server_never_break_the_call(
    way: str, usage: dict[str, Any], server: SSEProvider, db: Path, recwarn: Any
) -> None:
    server.script(_reply("openai", way, usage))
    _call("openai", way, server)
    assert _span(db)["gen_ai.response.content"] == "Hello!"
    assert not [w for w in recwarn if "serializ" in str(w.message).lower()]


# -- Claude's instructions ------------------------------------------------------------

RULES = "Never give refunds over $50."


@pytest.mark.parametrize(
    "system", [RULES, [{"type": "text", "text": RULES}]], ids=["text", "blocks"]
)
@WAYS
@ASYNC
def test_claude_instructions_are_recorded_first(
    is_async: bool, way: str, system: Any, server: SSEProvider, db: Path
) -> None:
    server.script(_reply("claude", way))
    _call("claude", way, server, is_async=is_async, system=system)
    assert json.loads(_span(db)["gen_ai.request.messages"]) == [
        {"role": "system", "content": system},
        {"role": "user", "content": "hi"},
    ]
    # What Claude is sent is the app's own request.
    (request,) = server.requests
    assert request["body"]["system"] == system
    assert request["body"]["messages"] == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize("extra", [{}, {"system": anthropic.NOT_GIVEN}], ids=["none", "NOT_GIVEN"])
def test_a_claude_call_without_instructions_records_only_its_messages(
    extra: dict[str, Any], server: SSEProvider, db: Path
) -> None:
    server.script(_reply("claude", "create"))
    _call("claude", "create", server, **extra)
    assert json.loads(_span(db)["gen_ai.request.messages"]) == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize(
    "system", [RULES, [{"type": "text", "text": RULES}]], ids=["text", "blocks"]
)
def test_the_privacy_settings_cover_claude_instructions(
    system: Any, server: SSEProvider, db: Path
) -> None:
    from fastaiagent.trace.redaction import (
        RedactionPolicy,
        apply_export_policy,
        set_redaction_policy,
    )

    set_redaction_policy(RedactionPolicy(patterns=[r"refunds over \$\d+"], mode="capture"))
    try:
        server.script(_reply("claude", "create"))
        _call("claude", "create", server, system=system)
        a = _span(db)
    finally:
        set_redaction_policy(None)
    assert "refunds over" not in json.dumps(a)
    assert "Never give" in a["gen_ai.request.messages"]
    with pytest.MonkeyPatch.context() as env:
        env.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
        sent = apply_export_policy(a)
    assert "Never give" not in json.dumps(sent)
    assert sent[SAVED] == pytest.approx(CLAUDE_COST)
