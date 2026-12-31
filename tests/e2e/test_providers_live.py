"""Live LLM tests for the v1.8.0 provider expansion.

Two providers are exercised end-to-end:

- **Groq** — exercises the ``openai_compat`` wire shared by 11 of the 12
  shipped presets, so a green Groq run is strong evidence the others
  work too (modulo provider-specific quirks).
- **Gemini** — the only ``native_gemini`` wire, must be tested directly.

All tests are gated on env vars (``GROQ_API_KEY``, ``GEMINI_API_KEY``).
Run via:

    zsh -lc 'pytest tests/e2e/test_providers_live.py -m e2e -v'

**Why this lives in ``tests/e2e/`` and is marked ``e2e``.** It makes real
provider calls, so it fails transiently for provider reasons — a Gemini
tool-call test failed once during the 1.70.0 work and passed four times either
side of it. A suite that is supposed to be deterministic must not contain that.
Per CLAUDE.md §3, a test that needs a model belongs here. In CI the keys live in
the e2e job, so this ran nowhere useful from ``tests/integration/`` anyway; here
it runs in the gate that actually has them.

Cost: each test uses a tiny prompt; a full run costs less than a
fraction of a cent on either provider's free tier.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path

import pytest

from fastaiagent.llm import LLMClient
from fastaiagent.llm.message import UserMessage
from fastaiagent.llm.stream import TextDelta, ToolCallEnd, ToolCallStart

pytestmark = pytest.mark.e2e

HAS_GROQ = bool(os.environ.get("GROQ_API_KEY"))
HAS_GEMINI = bool(os.environ.get("GEMINI_API_KEY"))

# Groq decommissions models on its own schedule — the llama-3.1/3.3 and
# mixtral ids these tests used were all returning 400/404 by 2026-08.
# Keep the model id in one place so the next retirement is a one-line fix.
GROQ_MODEL = "openai/gpt-oss-20b"

needs_groq = pytest.mark.skipif(not HAS_GROQ, reason="GROQ_API_KEY not set")
needs_gemini = pytest.mark.skipif(not HAS_GEMINI, reason="GEMINI_API_KEY not set")


def _skip_on_quota(exc: Exception) -> None:
    """Convert provider rate-limit / quota errors into a pytest skip.

    The Gemini free tier caps at ~10 requests/minute; running this whole
    suite back-to-back trips the limit. Treat that as an infra issue
    rather than a real test failure.
    """
    msg = str(exc).lower()
    if "429" in msg or "quota" in msg or "rate limit" in msg or "resource_exhausted" in msg:
        pytest.skip(f"Provider rate-limited; skipping. Underlying error: {exc!s:.200}")
    raise exc


# ---------------------------------------------------------------------------
# Groq — openai_compat wire
# ---------------------------------------------------------------------------


@needs_groq
def test_groq_simple_completion() -> None:
    client = LLMClient(provider="groq", model=GROQ_MODEL)
    resp = client.complete(
        [UserMessage("Reply with the single word: pong. Nothing else.")]
    )
    assert resp.content
    assert "pong" in resp.content.lower()
    # Provider tag flows into model field — pricing prefix-match should work.
    assert resp.usage.get("prompt_tokens", 0) > 0


@needs_groq
def test_groq_streaming_accumulates() -> None:
    client = LLMClient(provider="groq", model=GROQ_MODEL)

    async def collect() -> str:
        chunks: list[str] = []
        async for ev in client.astream(
            [UserMessage("Reply with: ack. Nothing else.")]
        ):
            if isinstance(ev, TextDelta):
                chunks.append(ev.text)
        return "".join(chunks)

    text = asyncio.run(collect())
    assert "ack" in text.lower()


@needs_groq
def test_groq_tool_call() -> None:
    """Groq supports OpenAI-style tool calling on the larger Llama models."""
    client = LLMClient(
        provider="groq",
        model=GROQ_MODEL,
        temperature=0.0,
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_temperature",
                "description": "Return the current temperature for a city.",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    resp = client.complete(
        [UserMessage("What is the temperature in Paris? Use the tool.")],
        tools=tools,
    )
    if not resp.tool_calls:
        pytest.skip(
            "Groq did not invoke the tool on this run; tool-call routing is "
            "model-dependent and acceptably flaky on the free tier."
        )
    assert resp.tool_calls[0].name == "get_temperature"


@needs_groq
@pytest.mark.parametrize("method", ["run", "stream"])
def test_groq_structured_output_beside_a_tool(method: str) -> None:
    """1.93.0: Groq refused ``response_format`` with tools (HTTP 400 "json mode
    cannot be combined with tool/function calling"); the schema now goes in the
    prompt on tool turns."""
    from pydantic import BaseModel

    from fastaiagent import Agent, FunctionTool

    class CityFact(BaseModel):
        city: str
        population_millions: float

    def get_population(city: str) -> float:
        """The population of a city in millions."""
        return 2.1 if "lyon" in city.lower() else 0.0

    agent = Agent(
        name="groq-structured",
        system_prompt="Always call get_population, then report its value exactly.",
        llm=LLMClient(provider="groq", model=GROQ_MODEL, temperature=0.0),
        tools=[FunctionTool(name="get_population", fn=get_population)],
        output_type=CityFact,
    )
    prompt = "Use get_population for Lyon and report it."
    # stream() drives astream() and collects its result.
    result = agent.run(prompt) if method == "run" else agent.stream(prompt)
    assert [tc["tool_name"] for tc in result.tool_calls] == ["get_population"]
    assert result.parsed is not None and result.parsed.population_millions == 2.1


@needs_groq
def test_groq_trace_span_records_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored span of a Groq call names Groq, its model and its tokens.

    Until 1.115.0 this always skipped: it looked for OTel's no-op provider, which
    is never the global one, so it never checked a span.
    """
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    db_path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    reset_config()
    otel.reset()
    try:
        answer = LLMClient(provider="groq", model=GROQ_MODEL).complete([UserMessage("ok")])
        with sqlite3.connect(db_path) as db:
            spans = dict(db.execute("SELECT name, attributes FROM spans").fetchall())
    finally:
        reset_config()
        otel.reset()

    assert list(spans) == [f"llm.groq.{GROQ_MODEL}"]
    attrs = json.loads(spans[f"llm.groq.{GROQ_MODEL}"])
    assert attrs["gen_ai.system"] == "groq"
    assert attrs["gen_ai.request.model"] == GROQ_MODEL
    assert attrs["gen_ai.usage.input_tokens"] == answer.usage["prompt_tokens"] > 0
    assert attrs["gen_ai.usage.output_tokens"] == answer.usage["completion_tokens"] > 0


# ---------------------------------------------------------------------------
# Gemini — native_gemini wire
# ---------------------------------------------------------------------------


@needs_gemini
def test_gemini_simple_completion() -> None:
    client = LLMClient(provider="gemini", model="gemini-2.5-flash")
    try:
        resp = client.complete(
            [UserMessage("Reply with the single word: pong. Nothing else.")]
        )
    except Exception as e:
        _skip_on_quota(e)
        raise
    assert resp.content
    assert "pong" in resp.content.lower()


@needs_gemini
def test_gemini_streaming_accumulates() -> None:
    client = LLMClient(provider="gemini", model="gemini-2.5-flash")

    async def collect() -> str:
        chunks: list[str] = []
        async for ev in client.astream(
            [UserMessage("Reply with: ack. Nothing else.")]
        ):
            if isinstance(ev, TextDelta):
                chunks.append(ev.text)
        return "".join(chunks)

    try:
        text = asyncio.run(collect())
    except Exception as e:
        _skip_on_quota(e)
        raise
    assert "ack" in text.lower()


@needs_gemini
def test_gemini_tool_call() -> None:
    client = LLMClient(provider="gemini", model="gemini-2.5-flash", temperature=0.0)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_temperature",
                "description": "Return the current temperature for a city.",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    try:
        resp = client.complete(
            [
                UserMessage(
                    "Use the get_temperature tool to look up the temperature in Paris."
                )
            ],
            tools=tools,
        )
    except Exception as e:
        _skip_on_quota(e)
        raise
    if not resp.tool_calls:
        pytest.skip("Gemini did not invoke the tool on this run; flaky.")
    assert resp.tool_calls[0].name == "get_temperature"
    assert "city" in resp.tool_calls[0].arguments


@needs_gemini
def test_gemini_streaming_emits_tool_call_pair() -> None:
    client = LLMClient(provider="gemini", model="gemini-2.5-flash", temperature=0.0)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "echo",
                "description": "Echo the input back.",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            },
        }
    ]

    async def collect() -> list:
        events = []
        async for ev in client.astream(
            [
                UserMessage(
                    "Use the echo tool with text='hello'."
                )
            ],
            tools=tools,
        ):
            events.append(ev)
        return events

    try:
        events = asyncio.run(collect())
    except Exception as e:
        _skip_on_quota(e)
        raise
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    ends = [e for e in events if isinstance(e, ToolCallEnd)]
    if not starts:
        pytest.skip("Gemini did not invoke the tool on this run; flaky.")
    assert len(starts) == len(ends)
    assert ends[0].tool_name == "echo"


@needs_gemini
def test_gemini_structured_output_via_response_format() -> None:
    """Gemini honours generationConfig.responseSchema when we set
    response_format=json_schema."""
    client = LLMClient(provider="gemini", model="gemini-2.5-flash", temperature=0.0)
    schema = {
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "country": {"type": "string"},
        },
        "required": ["city", "country"],
    }
    try:
        resp = client.complete(
            [
                UserMessage(
                    "Return a JSON object with the city and country of the Eiffel Tower."
                )
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "place", "schema": schema},
            },
        )
    except Exception as e:
        _skip_on_quota(e)
        raise
    import json

    assert resp.content
    parsed = json.loads(resp.content)
    assert parsed.get("city", "").lower() == "paris"
    assert parsed.get("country", "").lower() in {"france", "fr"}
