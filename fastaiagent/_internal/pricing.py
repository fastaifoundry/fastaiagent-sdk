"""Best-effort USD cost estimate for common LLM models.

Since 1.67.0 the SDK populates ``fastaiagent.cost.total_usd`` on every
``llm.*`` span it emits, and ``AgentResult.cost`` from the same numbers. When that
attribute is missing (an older trace, a foreign span) but we know the model +
token counts, this table lets the UI show a reasonable estimate instead of "—".

This module lives under ``_internal`` rather than ``ui`` because it is on the
LLM hot path: ``LLMClient`` costs every completion. ``fastaiagent.ui.pricing``
re-exports the whole surface unchanged, so the UI routes and the trace exporter
keep their existing import.

**These are public list prices and will not match your invoice.** They know
nothing about negotiated or committed-use discounts, Amazon Bedrock / Google
Vertex partner rates (billed by those platforms, not Anthropic/OpenAI), the
Batch API's 50% reduction, or priority/flex tiers. Treat every figure as an
estimate, not accounting.

Since 1.91.0 a prompt is priced in parts: tokens read from the provider's cache
(``usage["cached_tokens"]``) at the cached rate, tokens written to it
(``cache_write_tokens``, the one-hour share ``cache_write_1h_tokens``) at the
write rate, the rest at the input rate — and above a long-context threshold the
whole call at that tier's rates. A rate with no cached or write price prices
those tokens at the input rate. Reasoning tokens are part of every provider's
completion count, so they are billed at the output rate.

Organisations with their own rates should override them rather than patch this
table — see :func:`set_rate_overrides` and the ``pricing`` block in
:mod:`fastaiagent.ui.model_catalog`'s ``models.json``. Overrides are picked up
by *every* caller of :func:`compute_cost_usd` (traces, analytics, evals, trace
export, framework integrations), not just the Playground.

Prices are USD per 1M tokens from the providers' own pricing pages: OpenAI and
Claude read 2026-12-31 (developers.openai.com/api/docs/pricing,
platform.claude.com pricing page), Google 2026-10-18 (ai.google.dev pricing), with
the increases Google has announced dated in ``_SCHEDULED``. A built-in row covers
its model's dated and suffixed ids, never a later version (``gpt-5`` prices
``gpt-5-2025-08-07``, not ``gpt-5.5``; ``claude-opus-5`` not ``claude-opus-5-6``):
an unknown model returns ``None`` — unpriced, never mispriced — and the UI falls
back to a dash.
"""

from __future__ import annotations

import logging
import re
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Rate:
    input_per_m: float
    output_per_m: float
    #: Tokens read from the prompt cache. ``None``: priced at the input rate.
    cached_input_per_m: float | None = None
    #: Tokens written to the cache (the provider's default lifetime). ``None``:
    #: the input rate — OpenAI before GPT-5.6 charges nothing extra.
    cache_write_per_m: float | None = None
    #: One-hour cache writes (Anthropic: 2x input). ``None``: the write rate.
    cache_write_1h_per_m: float | None = None
    #: ``(threshold, rate)``: a call whose prompt is longer than ``threshold``
    #: tokens is priced at ``rate`` throughout.
    long_context: tuple[int, _Rate] | None = None


def _claude(
    inp: float, out: float, read: float, long_context: tuple[int, _Rate] | None = None
) -> _Rate:
    """A Claude rate: writes are 1.25x input (5 minutes) and 2x (one hour) on every
    model; the read rate is per model (prompt-caching page)."""
    return _Rate(inp, out, read, inp * 1.25, inp * 2.0, long_context)


# Prefix-matched. Longer prefixes win.
_PRICING: dict[str, _Rate] = {
    # OpenAI — developers.openai.com/api/docs/pricing, read 2026-12-31. Long-
    # context rates apply above 272k input tokens; from GPT-5.6 a cache write
    # costs 1.25x input (earlier models: no write charge). The gpt-live models
    # are billed per minute, so they stay unpriced.
    "gpt-6.3-astra": _Rate(
        8.00, 40.00, 0.40, 10.00, long_context=(272_000, _Rate(16.00, 60.00, 0.80, 20.00))
    ),
    "gpt-6.2-astra": _Rate(
        8.00, 40.00, 0.40, 10.00, long_context=(272_000, _Rate(16.00, 60.00, 0.80, 20.00))
    ),
    "gpt-6.2-sol": _Rate(
        2.00, 10.00, 0.10, 2.50, long_context=(272_000, _Rate(4.00, 15.00, 0.20, 5.00))
    ),
    "gpt-6.1-terra": _Rate(
        1.00, 5.00, 0.05, 1.25, long_context=(272_000, _Rate(2.00, 7.50, 0.10, 2.50))
    ),
    "chat-latest": _Rate(5.00, 30.00, 0.50),
    "gpt-6-astra": _Rate(
        10.00, 50.00, 1.00, 12.50, long_context=(272_000, _Rate(20.00, 75.00, 2.00, 25.00))
    ),
    "gpt-6.1-sol": _Rate(
        2.00, 10.00, 0.10, 2.50, long_context=(272_000, _Rate(4.00, 15.00, 0.20, 5.00))
    ),
    "gpt-6-sol": _Rate(
        2.00, 10.00, 0.20, 2.50, long_context=(272_000, _Rate(4.00, 15.00, 0.40, 5.00))
    ),
    "gpt-6-luna": _Rate(
        0.10, 0.50, 0.01, 0.125, long_context=(272_000, _Rate(0.20, 0.75, 0.02, 0.25))
    ),
    # $4 / $20 was an offer that has ended.
    "gpt-5.6-sol": _Rate(
        5.00, 30.00, 0.50, 6.25, long_context=(272_000, _Rate(10.00, 45.00, 1.00, 12.50))
    ),
    "gpt-5.6-terra": _Rate(
        2.00, 12.00, 0.20, 2.50, long_context=(272_000, _Rate(4.00, 18.00, 0.40, 5.00))
    ),
    "gpt-5.6-luna": _Rate(
        0.20, 1.20, 0.02, 0.25, long_context=(272_000, _Rate(0.40, 1.80, 0.04, 0.50))
    ),
    "gpt-5.5": _Rate(5.00, 30.00, 0.50, long_context=(272_000, _Rate(10.00, 45.00, 1.00))),
    "gpt-5.5-cyber-preview": _Rate(12.50, 75.00, 1.25),
    "gpt-5.5-pro": _Rate(30.00, 180.00, long_context=(272_000, _Rate(60.00, 270.00))),
    "gpt-5.4": _Rate(2.50, 15.00, 0.25, long_context=(272_000, _Rate(5.00, 22.50, 0.50))),
    "gpt-5.4-mini": _Rate(0.75, 4.50, 0.075),
    "gpt-5.4-nano": _Rate(0.20, 1.25, 0.02),
    "gpt-5.4-pro": _Rate(30.00, 180.00, long_context=(272_000, _Rate(60.00, 270.00))),
    "gpt-5.3-codex": _Rate(1.75, 14.00, 0.175),
    "gpt-5.2": _Rate(1.75, 14.00, 0.175),
    "gpt-5.2-pro": _Rate(21.00, 168.00),
    "gpt-5.1": _Rate(1.25, 10.00, 0.125),
    "gpt-5-pro": _Rate(15.00, 120.00),
    "gpt-5-nano": _Rate(0.05, 0.40, 0.005),
    "gpt-5-mini": _Rate(0.25, 2.00, 0.025),
    "gpt-5": _Rate(1.25, 10.00, 0.125),
    "gpt-4o-mini": _Rate(0.15, 0.60, 0.075),
    "gpt-4o-2024-05-13": _Rate(5.00, 15.00),
    "gpt-4o": _Rate(2.50, 10.00, 1.25),
    "gpt-4-turbo": _Rate(10.00, 30.00),
    "gpt-4.1-nano": _Rate(0.10, 0.40, 0.025),
    "gpt-4.1-mini": _Rate(0.40, 1.60, 0.10),
    "gpt-4.1": _Rate(2.00, 8.00, 0.50),
    "gpt-3.5-turbo": _Rate(0.50, 1.50),
    "o4-mini": _Rate(1.10, 4.40, 0.275),
    "o3-pro": _Rate(20.00, 80.00),
    "o3-mini": _Rate(1.10, 4.40, 0.55),
    "o3": _Rate(2.00, 8.00, 0.50),
    "o1-pro": _Rate(150.00, 600.00),
    "o1-mini": _Rate(1.10, 4.40),
    "o1-preview": _Rate(15.00, 60.00),
    "o1": _Rate(15.00, 60.00, 7.50),
    # Anthropic — platform.claude.com pricing + prompt-caching pages, read
    # 2026-12-31. Reads are 0.1x input except Fable/Mythos 5.1 and 5.2 (0.025x)
    # and Opus/Sonnet 5.5 and 5.6 (0.05x). Haiku 5.5 has a >100k-token prompt tier.
    "claude-3-5-haiku": _claude(0.80, 4.00, 0.08),
    "claude-3-5-sonnet": _claude(3.00, 15.00, 0.30),
    "claude-3-haiku": _claude(0.25, 1.25, 0.03),
    "claude-3-sonnet": _claude(3.00, 15.00, 0.30),
    "claude-3-opus": _claude(15.00, 75.00, 1.50),
    "claude-sonnet-4": _claude(3.00, 15.00, 0.30),
    "claude-sonnet-4-5": _claude(3.00, 15.00, 0.30),
    "claude-sonnet-4-6": _claude(3.00, 15.00, 0.30),
    # Opus 4.0/4.1 were $15/$75; from Opus 4.5 onward the tier is $5/$25.
    # These longer prefixes must stay ahead of the broad "claude-opus-4" row,
    # which otherwise reports 3x the real cost for every 4.5+ model.
    "claude-opus-4": _claude(15.00, 75.00, 1.50),
    "claude-opus-4-1": _claude(15.00, 75.00, 1.50),
    "claude-opus-4-5": _claude(5.00, 25.00, 0.50),
    "claude-opus-4-6": _claude(5.00, 25.00, 0.50),
    "claude-opus-4-7": _claude(5.00, 25.00, 0.50),
    "claude-opus-4-8": _claude(5.00, 25.00, 0.50),
    "claude-haiku-4-5": _claude(1.00, 5.00, 0.10),
    "claude-haiku-4": _claude(1.00, 5.00, 0.10),
    # Claude 5 family. Every version has its own row: ``_covers`` does not let
    # "claude-opus-5" price "claude-opus-5-6" (1.115.0; it did, 25% too high).
    "claude-opus-5": _claude(5.00, 25.00, 0.50),
    "claude-opus-5-5": _claude(4.00, 20.00, 0.20),
    "claude-opus-5-6": _claude(4.00, 20.00, 0.20),
    "claude-sonnet-5": _claude(2.00, 10.00, 0.20),
    "claude-sonnet-5-5": _claude(2.00, 10.00, 0.10),
    "claude-sonnet-5-6": _claude(2.00, 10.00, 0.10),
    "claude-haiku-5-5": _claude(
        0.10, 0.50, 0.01, long_context=(100_000, _claude(0.50, 2.50, 0.05))
    ),
    "claude-fable-5": _claude(10.00, 50.00, 1.00),
    "claude-fable-5-1": _claude(10.00, 50.00, 0.25),
    "claude-fable-5-2": _claude(8.00, 40.00, 0.20),
    "claude-mythos-5": _claude(10.00, 50.00, 1.00),
    "claude-mythos-5-1": _claude(10.00, 50.00, 0.25),
    "claude-mythos-5-2": _claude(8.00, 40.00, 0.20),
    # Google
    "gemini-1.5-flash": _Rate(0.075, 0.30),
    "gemini-1.5-pro": _Rate(1.25, 5.00),
    "gemini-2.0-flash": _Rate(0.10, 0.40),
    "gemini-2.5-flash": _Rate(0.30, 2.50),
    "gemini-2.5-pro": _Rate(1.25, 10.00),
    # Gemini 3.x / 4 — ai.google.dev/gemini-api/docs/pricing, read 2026-10-18.
    # Announced increases are in ``_SCHEDULED``. gemini-3.5-flash and 3.7-flash
    # are served but not on the pricing page, so they stay unpriced rather than
    # guessed. Implicit caching has no write charge.
    "gemini-4-argon": _Rate(2.00, 10.00, 0.10),
    "gemini-3.8-flash": _Rate(0.75, 3.75, 0.075),
    "gemini-3.6-flash": _Rate(0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": _Rate(0.30, 2.50, 0.03),
    "gemini-3.1-pro-preview": _Rate(
        2.00, 12.00, 0.20, long_context=(200_000, _Rate(4.00, 18.00, 0.40))
    ),
    "gemini-3.1-flash-lite": _Rate(0.25, 1.50, 0.025),
    "gemini-3-flash-preview": _Rate(0.50, 3.00, 0.05),
    # Local / Mistral / Groq
    "mixtral-8x7b": _Rate(0.24, 0.24),
    "llama-3.1-70b": _Rate(0.59, 0.79),
    "llama-3.1-8b": _Rate(0.05, 0.08),
    "llama-3.3-70b": _Rate(0.59, 0.79),
    # Groq (often free / cheap; rates from groq.com/pricing)
    "llama-3.1-70b-versatile": _Rate(0.59, 0.79),
    "llama-3.1-8b-instant": _Rate(0.05, 0.08),
    "mixtral-8x7b-32768": _Rate(0.24, 0.24),
    # The Groq preset's default and its smaller sibling (1.93.0). Groq rates from
    # console.groq.com/docs/models, read 2026-10-24; the same ids on OpenRouter
    # are billed at OpenRouter's own rates (set_rate_overrides to change them).
    "openai/gpt-oss-120b": _Rate(0.15, 0.60),
    "openai/gpt-oss-20b": _Rate(0.075, 0.30),
    # DeepSeek
    "deepseek-chat": _Rate(0.27, 1.10),
    "deepseek-reasoner": _Rate(0.55, 2.19),
    # Mistral
    "mistral-large": _Rate(2.00, 6.00),
    "mistral-small": _Rate(0.20, 0.60),
    "mistral-medium": _Rate(0.40, 2.00),
    "open-mistral-nemo": _Rate(0.15, 0.15),
    # Together AI
    "meta-llama/llama-3.1-70b-instruct-turbo": _Rate(0.88, 0.88),
    "meta-llama/llama-3.1-8b-instruct-turbo": _Rate(0.18, 0.18),
    # Fireworks
    "accounts/fireworks/models/llama-v3p1-70b-instruct": _Rate(0.90, 0.90),
    "accounts/fireworks/models/llama-v3p1-8b-instruct": _Rate(0.20, 0.20),
    # Perplexity (sonar online)
    "llama-3.1-sonar-small-128k-online": _Rate(0.20, 0.20),
    "llama-3.1-sonar-large-128k-online": _Rate(1.00, 1.00),
    # OpenRouter's names for OpenAI models. An ``anthropic/`` name has no row: it
    # is priced by Claude's own (``_listed``).
    "openai/gpt-5": _Rate(1.25, 10.00),
    "openai/gpt-4o-mini": _Rate(0.15, 0.60),
    "openai/gpt-4o": _Rate(2.50, 10.00),
}

#: Price changes a provider has already announced: prefix -> ``(effective_from,
#: rate)`` pairs, oldest first, each replacing the ``_PRICING`` rate from that
#: date (UTC) on. A cost is priced at the rate in force on the day it is
#: computed, so a published increase applies without an SDK release.
_SCHEDULED: dict[str, tuple[tuple[date, _Rate], ...]] = {
    "gemini-4-argon": ((date(2026, 12, 1), _Rate(4.00, 20.00, 0.20)),),
    "gemini-3.8-flash": ((date(2027, 1, 1), _Rate(1.50, 7.50, 0.15)),),
    "gemini-3.6-flash": ((date(2027, 1, 1), _Rate(1.50, 7.50, 0.15)),),
}


def _in_force(prefix: str, rate: _Rate, on: date) -> _Rate:
    for effective, scheduled in _SCHEDULED.get(prefix, ()):
        if on >= effective:
            rate = scheduled
    return rate


# ---------------------------------------------------------------------------
# Organisation rate overrides
# ---------------------------------------------------------------------------

_OVERRIDES: dict[str, _Rate] = {}
_OVERRIDES_LOADED = False
_OVERRIDES_LOCK = threading.Lock()


def set_rate_overrides(rates: dict[str, tuple[float, ...]] | None) -> None:
    """Replace the org rate table. Keys are model-id prefixes; values are
    ``(input_per_1m, output_per_1m)`` in USD, optionally followed by the cached-
    input and cache-write rates: ``(input, output, cached, write)`` (1.91.0).
    Without them, cached and written tokens are priced at the input rate.

    Passing ``None`` (or ``{}``) clears the overrides and falls back to list
    price. Overrides win over built-ins at equal prefix length, so
    ``{"claude-opus-5": (4.0, 20.0)}`` re-rates that model everywhere. An
    override is a plain prefix: ``"gpt-5"`` covers ``gpt-5.5`` too.
    """
    parsed: dict[str, _Rate] = {}
    for key, values in (rates or {}).items():
        if not 2 <= len(values) <= 4:
            raise ValueError(
                f"rate override {key!r} needs (input, output[, cached[, write]]), got {values!r}"
            )
        inp, out, *cache_rates = (float(v) for v in values)
        cached = cache_rates[0] if cache_rates else None
        write = cache_rates[1] if len(cache_rates) > 1 else None
        parsed[key.lower()] = _Rate(inp, out, cached, write)
    global _OVERRIDES, _OVERRIDES_LOADED
    with _OVERRIDES_LOCK:
        _OVERRIDES = parsed
        _OVERRIDES_LOADED = True


def reload_rate_overrides(db_path: str | None = None) -> dict[str, _Rate]:
    """Re-read the ``pricing`` block of ``models.json`` into the override table."""
    from fastaiagent.ui.model_catalog import read_catalog_file

    raw = read_catalog_file(db_path).get("pricing")
    parsed: dict[str, _Rate] = {}
    if raw is not None:
        if not isinstance(raw, dict):
            logger.warning(
                "Model catalog: 'pricing' must be an object mapping model prefix -> "
                "rates — ignoring it and using list prices."
            )
        else:
            for prefix, spec in raw.items():
                rate = _parse_rate(prefix, spec)
                if rate is not None:
                    parsed[prefix.lower()] = rate

    global _OVERRIDES, _OVERRIDES_LOADED
    with _OVERRIDES_LOCK:
        _OVERRIDES = parsed
        _OVERRIDES_LOADED = True
    return parsed


def _parse_rate(prefix: str, spec: object) -> _Rate | None:
    """Validate one ``pricing`` entry. Logs and returns ``None`` if malformed."""
    if not isinstance(spec, dict):
        logger.warning("Model catalog: pricing[%r] must be an object — ignoring.", prefix)
        return None
    try:
        cached = spec.get("cached_input_per_1m")
        write = spec.get("cache_write_per_1m")
        return _Rate(
            float(spec["input_per_1m"]),
            float(spec["output_per_1m"]),
            None if cached is None else float(cached),
            None if write is None else float(write),
        )
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "Model catalog: pricing[%r] needs numeric 'input_per_1m' and "
            "'output_per_1m' (and, optionally, 'cached_input_per_1m' and "
            "'cache_write_per_1m') — ignoring.",
            prefix,
        )
        return None


#: Per-call fees of provider-run tools, USD per call (1.91.0, 2D), on top of the
#: tokens: ``web_search()`` / ``file_search()`` per request, and an OpenAI
#: ``code_execution()`` container per container (its 1 GB, 20-minute session).
#: From the providers' pricing pages, read 2026-10-19 — OpenAI web search $10 /
#: 1k calls, file search $2.50 / 1k, containers $0.03; Anthropic web search $10 /
#: 1k; Gemini 3+ Google Search grounding $14 / 1k after 5,000 free a month,
#: which is not modelled (the price can overstate a small account's bill).
#: Anthropic's code execution is billed by container-hour (1,550 free a month,
#: then $0.05 / hour) and is not priced here. A fee the table does not know —
#: the same tool through Azure or a custom gateway — leaves the call unpriced.
_TOOL_FEES: dict[tuple[str, str], float] = {
    ("openai", "web_search"): 10.0 / 1000,
    ("openai", "file_search"): 2.50 / 1000,
    ("openai", "container"): 0.03,
    ("anthropic", "web_search"): 10.0 / 1000,
    ("gemini", "web_search"): 14.0 / 1000,
}
_TOOL_FEE_OVERRIDES: dict[tuple[str, str], float] = {}


def set_tool_fee_overrides(fees: dict[str, float] | None) -> None:
    """Replace the org's provider-tool fees (1.91.0). Keys are
    ``"<provider>/<tool>"`` — ``"openai/web_search"``, ``"openai/container"``,
    ``"gemini/web_search"`` …; values are USD per call. ``None`` clears them."""
    parsed: dict[tuple[str, str], float] = {}
    for key, fee in (fees or {}).items():
        provider, sep, tool = key.partition("/")
        if not sep or not provider or not tool:
            raise ValueError(f"tool fee key must be '<provider>/<tool>', got {key!r}")
        parsed[(provider.lower(), tool.lower())] = float(fee)
    global _TOOL_FEE_OVERRIDES
    _TOOL_FEE_OVERRIDES = parsed


def _tool_fee(provider: str, tool: str) -> float | None:
    key = (provider.lower(), tool)
    if key in _TOOL_FEE_OVERRIDES:
        return _TOOL_FEE_OVERRIDES[key]
    return _TOOL_FEES.get(key)


def tool_fees_cost(provider: str | None, usage: dict[str, Any] | None) -> tuple[float, bool]:
    """The provider-run tool fees of one call: ``(usd, known)``. ``(0.0, True)``
    when the call ran none. ``usage["tool_requests"]`` counts the requests by
    tool; ``usage["containers"]`` lists the code containers it ran in."""
    usage = usage or {}
    requests = dict(usage.get("tool_requests") or {})
    containers = list(usage.get("containers") or [])
    if containers:
        requests["container"] = len(set(containers))
    total = 0.0
    for tool, count in requests.items():
        if not count:
            continue
        fee = _tool_fee(provider or "", tool)
        if fee is None:
            return 0.0, False
        total += fee * int(count)
    return total, True


def _active_overrides() -> dict[str, _Rate]:
    """Override table, loading it from disk on first use."""
    if not _OVERRIDES_LOADED:
        try:
            reload_rate_overrides()
        except Exception:  # noqa: BLE001 — cost display must never be fatal
            logger.debug("Model catalog: rate override load failed", exc_info=True)
            set_rate_overrides(None)
    return _OVERRIDES


def compute_cost_usd(
    model: str | None,
    input_tokens: int | float | None,
    output_tokens: int | float | None,
    *,
    on: date | None = None,
    cached_tokens: int | float | None = None,
    cache_write_tokens: int | float | None = None,
    cache_write_1h_tokens: int | float | None = None,
) -> float | None:
    """Return an estimated USD cost from model + token counts, or ``None``.

    Prefix-matches ``model`` against the org override table first, then the
    built-in list-price table. Longest matching prefix wins, so
    ``gpt-4o-mini-2024-07-18`` still resolves to the ``gpt-4o-mini`` rate.

    ``input_tokens`` is the whole prompt; ``cached_tokens`` /
    ``cache_write_tokens`` (``cache_write_1h_tokens`` of them one-hour writes)
    are the parts of it read from and written to the provider's cache, each
    priced at its own rate (1.91.0). A prompt longer than the model's
    long-context threshold is priced at that tier.

    ``on`` is the day whose built-in rate applies (default: today, UTC) — it only
    matters for a model with an announced price change (``_SCHEDULED``). Org
    overrides are not dated: an override is the rate.

    This is an estimate — see the module docstring for what it can't account
    for (negotiated discounts, partner pricing, batch).
    """
    if not model:
        return None
    rate = _match(model, on=on)
    if rate is None:
        return None
    inp = float(input_tokens or 0)
    out = float(output_tokens or 0)
    if inp == 0 and out == 0:
        return None
    if rate.long_context is not None and inp > rate.long_context[0]:
        rate = rate.long_context[1]
    cached = min(float(cached_tokens or 0), inp)
    written = min(float(cache_write_tokens or 0), inp - cached)
    written_1h = min(float(cache_write_1h_tokens or 0), written)
    plain = inp - cached - written
    cached_rate = rate.input_per_m if rate.cached_input_per_m is None else rate.cached_input_per_m
    write_rate = rate.input_per_m if rate.cache_write_per_m is None else rate.cache_write_per_m
    write_1h_rate = write_rate if rate.cache_write_1h_per_m is None else rate.cache_write_1h_per_m
    return (
        plain * rate.input_per_m
        + cached * cached_rate
        + (written - written_1h) * write_rate
        + written_1h * write_1h_rate
        + out * rate.output_per_m
    ) / 1_000_000.0


#: Claude writes a later version with a hyphen: ``claude-opus-5`` then
#: ``claude-opus-5-6``. ``-20250514`` is a date, and ``claude-opus-4-0`` is Opus 4.
_CLAUDE_MINOR = re.compile(r"-[1-9]\d?(?!\d)")


def _covers(prefix: str, model: str) -> bool:
    """Does built-in row ``prefix`` price ``model``? Its dated or suffixed ids
    (``gpt-5-2025-08-07``, ``gpt-5-mini``), not a later version (``gpt-5.5``):
    a row for a model that did not exist when it was written must not price it."""
    if not model.startswith(prefix):
        return False
    rest = model[len(prefix) :]
    if prefix.startswith("claude-") and _CLAUDE_MINOR.match(rest):
        return False
    return not rest or not (rest[0] == "." or rest[0].isdigit())


def _listed(model: str) -> str:
    """The name the built-in table has for ``model`` (1.116.0).

    OpenRouter writes ``anthropic/claude-opus-5.6`` and LiteLLM
    ``anthropic/claude-opus-5-6``. Both cost what Claude's own ``claude-opus-5-6``
    does. OpenRouter's ``:batch`` is half price, so it stays unpriced.
    """
    if not model.startswith("anthropic/claude-") or model.endswith(":batch"):
        return model
    return model.removeprefix("anthropic/").replace(".", "-")


def _match(model: str, *, on: date | None = None) -> _Rate | None:
    normalised = model.lower()
    listed = _listed(normalised)
    day = on or datetime.now(timezone.utc).date()
    best: tuple[int, _Rate] | None = None
    # Overrides are checked with ">=" so an org rate beats a built-in of the
    # same prefix length; built-ins are checked first with ">".
    for prefix, rate in _PRICING.items():
        if _covers(prefix, listed):
            length = len(prefix)
            if best is None or length > best[0]:
                best = (length, _in_force(prefix, rate, day))
    if best is not None and listed != normalised:
        # An override is for the name as written, so any that matches it wins.
        best = (0, best[1])
    for prefix, rate in _active_overrides().items():
        if normalised.startswith(prefix):
            length = len(prefix)
            if best is None or length >= best[0]:
                best = (length, rate)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Run-scoped usage accumulation (cost AND tokens)
# ---------------------------------------------------------------------------
#
# ``AgentResult.cost`` was declared in the very first release and never
# assigned. Meanwhile the three foreign-framework integrations each computed it
# and set ``fastaiagent.cost.total_usd`` — so the SDK's own runs were the only
# framework where the plane received no cost at all, and the Local UI hid it
# behind a read-time estimate from token counts.
#
# The accumulator is written in ONE place — ``LLMClient._acomplete_with_retries``,
# where the token attributes already go — so a run that makes three LLM calls
# (a tool loop turn, a structured re-ask, a guardrail re-ask) reports the sum of
# all three rather than whichever response happened to come back last.
#
# ``tokens_used`` is in the same bucket for exactly that reason. Until 1.68.0 it
# was computed at the call site from ``response.usage["total_tokens"]``, and
# ``execute_tool_loop`` returns only the LAST response — so a three-turn run
# reported one turn's tokens next to a cost that covered all three. Two numbers
# derived from the same completions have to be produced by the same hook, or
# they drift, and one of them is always the one nobody re-checks.
#
# "Unknown" is tracked separately from "zero" — for cost. ``compute_cost_usd``
# returns ``None`` for a model it has no rate for: ollama and lmstudio are
# genuinely free, but a bedrock/azure deployment id is partner-billed and a
# private fine-tune is simply unknown. Reporting any of those as ``$0.00 spent``
# would make a budget gate certify a run it never priced — the §2.4 shape of a
# check that cannot check reporting a clean verdict. So the run carries a
# ``cost_known`` flag alongside the number, and a budget check treats unknown as
# unknown. Tokens need no such flag: a provider either reported a count or it
# reported nothing, and nothing is zero.

_TOKEN_KEYS_IN = ("prompt_tokens", "input_tokens")
_TOKEN_KEYS_OUT = ("completion_tokens", "output_tokens")


def _tokens(usage: dict[str, Any] | None, keys: tuple[str, ...]) -> int:
    if not usage:
        return 0
    for key in keys:
        value = usage.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


#: Providers that run the model on hardware the operator already pays for, so a
#: completion costs nothing *to the provider*. These are known-zero, not unknown.
#:
#: The distinction is the whole point of ``known``: a bedrock or azure deployment
#: id is partner-billed and a private fine-tune has a rate we simply do not hold,
#: and a budget gate must not certify either of those as free. A local run, by
#: contrast, is free in the only sense a cost gate measures — and treating it as
#: unpriced would block ``cost_limit`` on every laptop running ollama, which is
#: a false positive, not a safety property.
LOCAL_FREE_PROVIDERS: frozenset[str] = frozenset({"ollama", "lmstudio", "vllm"})


def is_local_free(provider: str | None, model: str | None = None) -> bool:
    """Whether this completion ran on self-hosted infrastructure.

    Matched on the **provider**, because a local model name carries no marker —
    ollama serves ``llama3``, which is indistinguishable from a hosted model of
    the same name. A ``provider/model`` prefix is honoured as a fallback for
    callers that only have the model string.
    """
    if provider and provider.strip().lower() in LOCAL_FREE_PROVIDERS:
        return True
    if model and "/" in model:
        return model.split("/", 1)[0].strip().lower() in LOCAL_FREE_PROVIDERS
    return False


def usage_cost(
    model: str | None,
    usage: dict[str, Any] | None,
    *,
    provider: str | None = None,
) -> tuple[float, bool]:
    """Price one completion. Returns ``(usd, known)``.

    ``known`` is ``False`` when the model has no rate in the table **or** the
    provider reported no tokens — in both cases the ``0.0`` means "we could not
    price this", not "this was free".

    The exception is a self-hosted provider (see :data:`LOCAL_FREE_PROVIDERS`),
    which is ``(0.0, True)``: genuinely free rather than unpriced.
    """
    if is_local_free(provider, model):
        return 0.0, True
    cost = compute_cost_usd(
        model,
        _tokens(usage, _TOKEN_KEYS_IN),
        _tokens(usage, _TOKEN_KEYS_OUT),
        cached_tokens=_tokens(usage, ("cached_tokens",)),
        cache_write_tokens=_tokens(usage, ("cache_write_tokens",)),
        cache_write_1h_tokens=_tokens(usage, ("cache_write_1h_tokens",)),
    )
    if cost is None:
        return 0.0, False
    # Provider-run tools bill per call on top of the tokens (1.91.0, 2D).
    fees, fees_known = tool_fees_cost(provider, usage)
    if not fees_known:
        return 0.0, False
    return cost + fees, True


def usage_tokens(usage: dict[str, Any] | None) -> int:
    """Total tokens one completion reported, however the provider spelled it.

    ``total_tokens`` when the provider gave one (every OpenAI-compatible wire
    does), else prompt + completion — which is what the Anthropic, Gemini,
    Bedrock and Ollama adapters normalise to, and the only shape a streamed
    ``Usage`` event has.
    """
    if not usage:
        return 0
    total = usage.get("total_tokens")
    if total is not None:
        try:
            return int(total)
        except (TypeError, ValueError):
            return 0
    return _tokens(usage, _TOKEN_KEYS_IN) + _tokens(usage, _TOKEN_KEYS_OUT)


@dataclass
class _RunUsage:
    """What one run has spent, in dollars and in tokens.

    One bucket rather than two because the two numbers describe the same set of
    completions. Keeping them apart is how ``cost`` ended up correct across
    every turn of a tool loop while ``tokens_used`` reported only the last.
    """

    usd: float = 0.0
    calls: int = 0
    priced_calls: int = 0
    tokens: int = 0
    #: Code containers already priced in this run (1.91.0): one container used
    #: across several model calls is one session, billed once.
    containers: set[str] = field(default_factory=set)

    @property
    def known(self) -> bool:
        """True only when EVERY call in the run could be priced.

        A run that made three calls and priced two of them does not know what
        it spent; reporting the partial sum as the total would under-report.

        Zero calls is *known* and zero: a scope that has not called a model yet
        has provably spent nothing. That is what lets an ``input``-position
        ``cost_limit`` rule give a real verdict instead of erroring.

        Cost only — tokens carry no such flag, see the section comment above.
        """
        return self.priced_calls == self.calls


_run_cost: ContextVar[_RunUsage | None] = ContextVar("fastaiagent_run_cost", default=None)


def start_run_cost(initial: _RunUsage | None = None) -> Token[_RunUsage | None]:
    """Begin accumulating cost + tokens for the current task. Returns the reset token.

    Nested runs (a swarm's child agent inside the swarm's own scope) each open
    their own accumulator, so a child's usage is reported on the child's result
    and re-counted on the parent only if the parent also accumulates.

    ``initial`` seeds it: a resume's re-run tool call (an ``llm_judge``
    guardrail on it calls a model) happens before the continued loop opens its
    accumulator, and is part of the same run.
    """
    if initial is None:
        return _run_cost.set(_RunUsage())
    return _run_cost.set(replace(initial, containers=set(initial.containers)))


def bind_run_cost(bucket: _RunUsage) -> Token[_RunUsage | None]:
    """Make ``bucket`` the active accumulator — the same object, not a copy.

    For a run that is not one coroutine: ``Agent.astream`` is a generator, so it
    binds its bucket around each step instead of holding one across yields.
    """
    return _run_cost.set(bucket)


def current_run_usage() -> _RunUsage | None:
    """The accumulator :func:`start_run_cost` opened, or ``None`` outside one."""
    return _run_cost.get()


def record_run_cost(
    model: str | None,
    usage: dict[str, Any] | None,
    *,
    provider: str | None = None,
) -> tuple[float, bool]:
    """Price one completion, count its tokens, and add both to the active run."""
    bucket = _run_cost.get()
    if bucket is not None and usage and usage.get("containers"):
        # A container this run already paid for is not a new session.
        fresh = [c for c in usage["containers"] if c not in bucket.containers]
        bucket.containers.update(usage["containers"])
        usage = {**usage, "containers": fresh}
    cost, known = usage_cost(model, usage, provider=provider)
    if bucket is not None:
        bucket.calls += 1
        bucket.tokens += usage_tokens(usage)
        if known:
            bucket.priced_calls += 1
            bucket.usd += cost
    return cost, known


#: Decisions API (``POST /v1/decisions``) rates, USD per 1M **input** tokens.
#: OpenAI's Decisions guide lists no output charge. Kept apart from ``_PRICING``
#: because the same model id is billed differently through the chat endpoints —
#: one table would price a decision at the chat rate or a chat call at this one.
_DECISION_PRICING: dict[str, float] = {
    "gpt-6-luna": 0.10,
}


def decision_usage_cost(model: str | None, usage: dict[str, Any] | None) -> tuple[float, bool]:
    """Price one Decisions API call. Returns ``(usd, known)`` like :func:`usage_cost`."""
    if not model:
        return 0.0, False
    normalised = model.lower()
    best: tuple[int, float] | None = None
    for prefix, rate in _DECISION_PRICING.items():
        if normalised.startswith(prefix) and (best is None or len(prefix) > best[0]):
            best = (len(prefix), rate)
    inp = _tokens(usage, _TOKEN_KEYS_IN)
    if best is None or inp == 0:
        return 0.0, False
    return inp * best[1] / 1_000_000.0, True


def record_decision_cost(model: str | None, usage: dict[str, Any] | None) -> tuple[float, bool]:
    """Price one Decisions API call and add it to the active run (cost + tokens)."""
    cost, known = decision_usage_cost(model, usage)
    bucket = _run_cost.get()
    if bucket is not None:
        bucket.calls += 1
        bucket.tokens += usage_tokens(usage)
        if known:
            bucket.priced_calls += 1
            bucket.usd += cost
    return cost, known


def record_run_tokens(usage: dict[str, Any] | None) -> None:
    """Count one completion's tokens without pricing it.

    For completions the SDK makes through something that is *not*
    ``LLMClient._acomplete_with_retries`` — the offline ``TestModel`` /
    ``FunctionModel``, which implement the client surface rather than extend its
    internals. They have no rate and must not be priced (a ``test-model`` with a
    price would make every offline run's ``cost_known`` false), but their token
    counts are real and a multi-turn offline run should report all of them.
    """
    bucket = _run_cost.get()
    if bucket is not None:
        bucket.tokens += usage_tokens(usage)


def run_cost() -> tuple[float, bool]:
    """``(usd, known)`` for the active run. ``(0.0, False)`` when not tracking."""
    bucket = _run_cost.get()
    if bucket is None:
        return 0.0, False
    return (bucket.usd, True) if bucket.known else (0.0, False)


def run_tokens() -> int:
    """Tokens billed to the active run so far. ``0`` when not tracking."""
    bucket = _run_cost.get()
    return bucket.tokens if bucket is not None else 0


def stop_run_cost(token: Token[_RunUsage | None]) -> None:
    _run_cost.reset(token)
