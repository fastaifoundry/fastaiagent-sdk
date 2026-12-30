"""Live gate for the 1.115.0 fixes: a streamed run counts each reply once.

Some gateways do not pass the token counts on. Here a relay to the real provider drops them from
its answer, streamed or not. A cost limit must then stop ``stream()`` as it stops ``run()``. Groq
sends them twice, which doubled a streamed run's tokens and cost. Every combination:
``tests/test_stream_cost_known.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param("openai", id="openai"),
    pytest.param("anthropic", id="anthropic"),
]
MODELS = {
    "openai": "gpt-5.4-mini",
    "anthropic": "claude-haiku-5-5",
    "groq": "openai/gpt-oss-20b",
}
#: CI has no Groq key. Its free tier takes 10 requests a minute.
GROQ = pytest.param(
    "groq",
    id="groq",
    marks=pytest.mark.skipif(not os.environ.get("GROQ_API_KEY"), reason="GROQ_API_KEY not set"),
)
HOWS = ["run", "stream"]


def _drop_counts(answer: Any) -> Any:
    """``answer`` without any ``usage``, at whatever level the provider puts it."""
    if isinstance(answer, dict):
        return {k: _drop_counts(v) for k, v in answer.items() if k != "usage"}
    return [_drop_counts(v) for v in answer] if isinstance(answer, list) else answer


class _Relay(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        import httpx

        host = "api.anthropic.com" if self.path.endswith("/messages") else "api.openai.com"
        kept = ("authorization", "x-api-key", "anthropic-version", "content-type")
        answer = httpx.post(
            f"https://{host}{self.path}",
            content=self.rfile.read(int(self.headers["Content-Length"])),
            headers={k: v for k, v in self.headers.items() if k.lower() in kept},
            timeout=60,
        )
        body = answer.text
        if not self.server.counts:  # type: ignore[attr-defined]
            if answer.headers["content-type"].startswith("text/event-stream"):
                lines = [
                    f"data: {json.dumps(_drop_counts(json.loads(line[6:])))}"
                    if line.startswith("data: {")
                    else line
                    for line in body.split("\n")
                ]
                body = "\n".join(lines)
            else:
                body = json.dumps(_drop_counts(answer.json()))
        self.send_response(answer.status_code)
        self.send_header("Content-Type", answer.headers["content-type"])
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())


@pytest.fixture
def relay(project_local_db: Path) -> Iterator[Any]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    server: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    server.counts = False
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
    fa.disconnect()


def _llm(relay: Any | None, provider: str) -> Any:
    if provider == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    return fa.LLMClient(
        provider=provider,
        model=MODELS[provider],
        base_url=f"http://127.0.0.1:{relay.server_port}/v1" if relay else None,
        api_key=os.environ[f"{provider.upper()}_API_KEY"],
    )


def _agent(relay: Any | None, provider: str, **options: Any) -> Any:
    import fastaiagent as fa

    def stock(item: str) -> str:
        """How many of an item are in stock."""
        return "7 in stock"

    return fa.Agent(
        name="sdk-stream-cost",
        system_prompt="Use the stock tool, then answer in one short sentence.",
        tools=[fa.FunctionTool(name="stock", fn=stock)],
        llm=_llm(relay, provider),
        **options,
    )


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_run_says_its_cost_is_not_known(provider: str, how: str, relay: Any) -> None:
    result = getattr(_agent(relay, provider), how)("How many lamps are left?")
    assert "7" in result.output or "seven" in result.output.lower()
    assert (result.cost, result.cost_known, result.tokens_used) == (0.0, False, 0)

    relay.counts = True
    result = getattr(_agent(relay, provider), how)("How many lamps are left?")
    assert result.cost_known and result.cost > 0 and result.tokens_used > 0


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_cost_limit_does_not_let_it_through(provider: str, how: str, relay: Any) -> None:
    from fastaiagent import AgentConfig
    from fastaiagent._internal.errors import GuardrailBlockedError, RunLimitError
    from fastaiagent.guardrail import cost_limit

    # Far above what the run costs: only an unknown cost can stop it.
    capped = _agent(relay, provider, config=AgentConfig(max_cost_usd=5.0))
    guarded = _agent(relay, provider, guardrails=[cost_limit(max_usd=5.0)])
    with pytest.raises(RunLimitError, match="sends no token counts"):
        getattr(capped, how)("How many lamps are left?")
    with pytest.raises(GuardrailBlockedError, match="sends no token counts"):
        getattr(guarded, how)("How many lamps are left?")

    relay.counts = True
    for agent in (capped, guarded):
        assert getattr(agent, how)("How many lamps are left?").status == "completed"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_plane_stores_the_streamed_run(provider: str, relay: Any) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay

    connect: dict[str, Any] = {
        "api_key": os.environ["FASTAIAGENT_API_KEY"],
        "target": os.environ["FASTAIAGENT_TARGET"],
        "auto_register": False,
    }
    fa.connect(**connect)
    result = _agent(relay, provider).stream("How many lamps are left?")
    fa.disconnect()
    assert result.cost_known is False

    fa.connect(**connect)
    here = TraceStore().get_trace(result.trace_id)
    for _ in range(20):
        try:
            there = Replay.from_platform(result.trace_id)._trace
            if len(there.spans) == len(here.spans):
                break
        except Exception:  # noqa: BLE001 — not stored yet
            pass
        time.sleep(1)
    assert {s.name for s in there.spans} == {s.name for s in here.spans}
    calls = [s for s in there.spans if s.name.startswith("llm.")]
    assert len(calls) >= 2
    assert not any("fastaiagent.cost.total_usd" in s.attributes for s in calls)


@pytest.fixture
def db(project_local_db: Path) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _spent(spans: list[Any]) -> tuple[int, float]:
    """The tokens and the cost of a trace's model calls."""
    calls = [s.attributes for s in spans if s.name.startswith("llm.")]
    parts = ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens")
    tokens = sum(int(a[part]) for a in calls for part in parts)
    return tokens, sum(a["fastaiagent.cost.total_usd"] for a in calls)


@pytest.mark.parametrize("provider", [*PROVIDERS, GROQ])
def test_a_streamed_run_counts_each_reply_once(provider: str, db: Path) -> None:
    from fastaiagent.llm.message import UserMessage
    from fastaiagent.llm.stream import Usage
    from fastaiagent.trace import TraceStore

    result = _agent(None, provider).stream("How many lamps are left?")
    tokens, cost = _spent(TraceStore().get_trace(result.trace_id).spans)
    assert result.tokens_used == tokens > 0
    assert result.cost_known and result.cost == pytest.approx(cost)

    async def replies() -> list[Any]:
        events = _llm(None, provider).astream([UserMessage("Say hello")])
        return [e async for e in events if isinstance(e, Usage)]

    assert len(asyncio.run(replies())) == 1


@pytest.mark.parametrize("provider", [GROQ])
def test_the_plane_gets_the_tokens_once(provider: str, db: Path) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay

    connect: dict[str, Any] = {
        "api_key": os.environ["FASTAIAGENT_API_KEY"],
        "target": os.environ["FASTAIAGENT_TARGET"],
        "auto_register": False,
    }
    fa.connect(**connect)
    result = _agent(None, provider).stream("How many lamps are left?")
    fa.disconnect()

    fa.connect(**connect)
    here = TraceStore().get_trace(result.trace_id).spans
    for _ in range(20):
        try:
            there = Replay.from_platform(result.trace_id)._trace.spans
            if len(there) == len(here):
                break
        except Exception:  # noqa: BLE001 — not stored yet
            pass
        time.sleep(1)
    (run,) = [s for s in there if s.name.startswith("agent.")]
    assert run.attributes["agent.tokens_used"] == result.tokens_used == _spent(there)[0]
