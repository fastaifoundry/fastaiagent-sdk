"""A failed provider call does not put the key in a traceback (1.111.0).

A Gemini call that failed (HTTP 402) printed the API key in pytest's default
traceback: the frame that raised held the request headers in a local, and pytest
shows the arguments of the raising frame, plus up to 8 more of its variables when
the function takes ``**kwargs`` (it adds ``co_flags & CO_VARKEYWORDS``, which is
8). Error trackers that record frame variables print them the same way, with
``repr``. Request headers that carry a credential are now a mapping whose
``repr`` hides it, and the request builders that take ``**kwargs`` hold no
``api_key`` variable. The key is still sent.

Real clients, a real local HTTP server answering 402. No mocks.
"""

from __future__ import annotations

import asyncio
from types import TracebackType
from typing import Any

import pytest

from fastaiagent import LLMClient, LLMProviderError
from fastaiagent._internal.scrub import RedactedHeaders
from fastaiagent.llm.message import UserMessage

KEY = "sk-test-NotARealKey0123456789abcdefghijklmnopqrstuvwxyz"

PROVIDERS = [
    ("openai", "gpt-5-mini", "OPENAI_API_KEY"),
    ("anthropic", "claude-haiku-4-5", "ANTHROPIC_API_KEY"),
    ("gemini", "gemini-3.5-flash", "GEMINI_API_KEY"),
]


def _frames(exc: BaseException) -> list[tuple[str, str, Any]]:
    """Every (function, variable, value) on the traceback, causes included."""
    out: list[tuple[str, str, Any]] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        tb: TracebackType | None = cur.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            out.extend((frame.f_code.co_name, k, v) for k, v in frame.f_locals.items())
            tb = tb.tb_next
        cur = cur.__cause__ or cur.__context__
    return out


def _showing_the_key(exc: BaseException) -> list[str]:
    shown = []
    for func, name, value in _frames(exc):
        try:
            text = repr(value)
        except Exception:  # pragma: no cover — an object whose repr fails
            continue
        if KEY in text:
            shown.append(f"{func}: {name}")
    return shown


def _fail(client: LLMClient, stream: bool) -> None:
    messages = [UserMessage("hi")]
    if not stream:
        client.complete(messages)
        return

    async def drain() -> None:
        async for _ in client.astream(messages):
            pass

    asyncio.run(drain())


@pytest.mark.parametrize("stream", [False, True], ids=["complete", "stream"])
@pytest.mark.parametrize(("provider", "model", "env"), PROVIDERS, ids=[p[0] for p in PROVIDERS])
def test_a_failed_call_shows_no_key_in_any_frame(
    capture_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    env: str,
    stream: bool,
) -> None:
    monkeypatch.setenv(env, KEY)
    capture_server.set_response_sequence(
        [(402, {"error": {"code": 402, "message": "credits depleted"}})] * 4
    )
    client = LLMClient(provider=provider, model=model, base_url=capture_server.url, max_retries=0)

    with pytest.raises(LLMProviderError) as info:
        _fail(client, stream)

    # Checked before this frame binds anything that holds the key itself.
    assert _showing_the_key(info.value) == []
    rendered = str(info.getrepr(style="long", showlocals=True))
    assert KEY not in rendered
    assert "[REDACTED]" in rendered, "the headers are still shown, without the key"
    headers_sent = capture_server.requests[0]["headers"].values()
    assert any(KEY in str(v) for v in headers_sent), "the key was sent, so it was there to show"


def test_redacted_headers_send_the_key_and_hide_it_in_repr() -> None:
    headers = RedactedHeaders({"Authorization": f"Bearer {KEY}", "X-Goog-Api-Key": KEY, "A": "b"})
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert dict(headers)["X-Goog-Api-Key"] == KEY
    assert KEY not in repr(headers) and KEY not in str(headers) and KEY not in f"{headers}"
    assert "'A': 'b'" in repr(headers)
