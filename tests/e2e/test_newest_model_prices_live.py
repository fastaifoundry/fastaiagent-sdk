"""Live gate for the 1.115.0 fix: the newest OpenAI and Claude models cost what their page says.

Five OpenAI models had no price, so a run with a cost limit stopped on them. Claude Opus 5.6, Sonnet
5.6 and Fable 5.2 were priced as the model before them, and GPT-5.6 Sol at an offer that has ended.
The prices are written out here from the two pages (read 2026-12-31), not taken from the table.
Since 1.116.0 also Claude by OpenRouter's names, which had no price or an old one.
Every rate offline: ``tests/test_prompt_caching_and_pricing.py``.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

#: USD per million tokens: input, output, cache read, cache write.
PAGE = {
    "gpt-6.3-astra": (8.00, 40.00, 0.40, 10.00),
    "gpt-6.2-astra": (8.00, 40.00, 0.40, 10.00),
    "gpt-6.2-sol": (2.00, 10.00, 0.10, 2.50),
    "gpt-6.1-terra": (1.00, 5.00, 0.05, 1.25),
    "chat-latest": (5.00, 30.00, 0.50, 5.00),
    "gpt-5.6-sol": (5.00, 30.00, 0.50, 6.25),
    "claude-opus-5-6": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10, 2.50),
    "claude-fable-5-2": (8.00, 40.00, 0.20, 10.00),
}
#: Long enough for Claude to cache, so the second model call reads it back.
CATALOGUE = " Lamp catalogue text, sizes and colours." * 150


@pytest.fixture
def db(project_local_db: Path) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _run(model: str, llm: Any = None) -> Any:
    """Two model calls with a tool call between them, under a limit it stays far below."""
    import fastaiagent as fa
    from fastaiagent.agent import AgentConfig

    def stock(item: str) -> str:
        """Units in stock for an item."""
        return "41"

    claude = model.startswith("claude")
    if llm is None and claude:
        require_anthropic()
        llm = fa.LLMClient(provider="anthropic", model=model, cache=True)
    elif llm is None:
        llm = fa.LLMClient(provider="openai", model=model, api="responses")
    agent = fa.Agent(
        name="sdk-price",
        system_prompt="Call the stock tool, then answer in one short sentence."
        + (CATALOGUE if claude else ""),
        llm=llm,
        tools=[fa.FunctionTool(name="stock", fn=stock)],
        config=AgentConfig(max_cost_usd=1.0),
    )
    return agent.run("How many red lamps do we have?")


def _calls(db: Path, trace_id: str) -> list[dict[str, Any]]:
    from fastaiagent.trace import TraceStore

    spans = TraceStore(db_path=str(db)).get_trace(trace_id).spans
    return [s.attributes for s in spans if "gen_ai.usage.input_tokens" in s.attributes]


@pytest.mark.parametrize("model", list(PAGE))
def test_a_run_costs_what_the_price_page_says(model: str, db: Path) -> None:
    run = _run(model)
    assert "41" in run.output
    calls = _calls(db, run.trace_id)
    assert len(calls) >= 2
    inp, out, read, write = PAGE[model]
    real = 0.0
    cached = 0
    for a in calls:
        r = a.get("gen_ai.usage.cache_read.input_tokens") or 0
        w = a.get("gen_ai.usage.cache_creation.input_tokens") or 0
        plain = a["gen_ai.usage.input_tokens"] - r - w
        reply = a["gen_ai.usage.output_tokens"]
        cost = (plain * inp + r * read + w * write + reply * out) / 1e6
        assert a["fastaiagent.cost.total_usd"] == pytest.approx(cost)
        real += cost
        cached += r
    assert run.cost_known
    assert run.cost == pytest.approx(real)
    if model.startswith("claude"):
        assert cached, "no call read the cache, so its rate was not checked"


def test_a_claude_model_newer_than_the_sdk_is_not_known(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus 5.6 as an SDK sees it that knows only Opus 5: not known, not Opus 5's price."""
    from fastaiagent._internal import pricing
    from fastaiagent._internal.errors import RunLimitError

    monkeypatch.delitem(pricing._PRICING, "claude-opus-5-6", raising=False)
    with pytest.raises(RunLimitError, match="cannot be priced"):
        _run("claude-opus-5-6")

    pricing.set_rate_overrides({"claude-opus-5-6": PAGE["claude-opus-5-6"]})
    try:
        run = _run("claude-opus-5-6")
    finally:
        pricing.set_rate_overrides(None)
    assert run.cost_known and run.cost > 0


class _OpenRouter(BaseHTTPRequestHandler):
    """Takes a call as OpenRouter does and has the real Claude answer it, under the name asked for.

    There is no OpenRouter key in CI. Anthropic serves the same protocol itself.
    """

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        import httpx

        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        asked = sent["model"]
        sent["model"] = asked.removeprefix("anthropic/").replace(".", "-")
        answer = httpx.post(
            "https://api.anthropic.com/v1/chat/completions",
            json=sent,
            headers={"Authorization": f"Bearer {os.environ['ANTHROPIC_API_KEY']}"},
            timeout=60,
        )
        body = json.dumps(answer.json() | {"model": asked}).encode()
        self.send_response(answer.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.parametrize(
    ("model", "inp", "out"),
    [
        ("anthropic/claude-opus-5.6", 4.00, 20.00),
        ("anthropic/claude-sonnet-5", 2.00, 10.00),
        ("anthropic/claude-haiku-5.5", 0.10, 0.50),
    ],
)
def test_claude_by_openrouters_name_costs_what_claude_costs(
    model: str, inp: float, out: float, db: Path
) -> None:
    """Opus 5.6 had no price there, so the limit in ``_run`` stopped it at the second call."""
    require_anthropic()
    import fastaiagent as fa

    server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenRouter)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        run = _run(model, fa.LLMClient("openrouter", model=model, api_key="k", base_url=url))
    finally:
        server.shutdown()
        server.server_close()
    assert "41" in run.output
    calls = _calls(db, run.trace_id)
    assert len(calls) >= 2
    real = 0.0
    for a in calls:
        assert a["gen_ai.request.model"] == model
        reply = a["gen_ai.usage.output_tokens"]
        cost = (a["gen_ai.usage.input_tokens"] * inp + reply * out) / 1e6
        assert a["fastaiagent.cost.total_usd"] == pytest.approx(cost)
        real += cost
    assert run.cost_known
    assert run.cost == pytest.approx(real)
