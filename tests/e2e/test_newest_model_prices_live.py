"""Live gate for the 1.115.0 fix: the newest OpenAI and Claude models cost what their page says.

Five OpenAI models had no price, so a run with a cost limit stopped on them. Claude Opus 5.6, Sonnet
5.6 and Fable 5.2 were priced as the model before them, and GPT-5.6 Sol at an offer that has ended.
The prices are written out here from the two pages (read 2026-12-31), not taken from the table.
Every rate offline: ``tests/test_prompt_caching_and_pricing.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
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


def _run(model: str) -> Any:
    """Two model calls with a tool call between them, under a limit it stays far below."""
    import fastaiagent as fa
    from fastaiagent.agent import AgentConfig

    def stock(item: str) -> str:
        """Units in stock for an item."""
        return "41"

    claude = model.startswith("claude")
    if claude:
        require_anthropic()
        llm = fa.LLMClient(provider="anthropic", model=model, cache=True)
    else:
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
