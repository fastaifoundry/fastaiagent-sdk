"""One vocabulary for why a model stopped (1.89.0).

Providers say it differently: OpenAI ``length``, Anthropic ``max_tokens`` and
``model_context_window_exceeded``, Gemini ``MAX_TOKENS``, Ollama ``length``.
:attr:`LLMResponse.finish_reason` keeps the provider's raw value (decision D5);
callers that need to *act* on it (the Playground's truncation banner) normalise
it here.
"""

from __future__ import annotations

from typing import Any, Literal

from fastaiagent._internal.errors import LLMError

FinishKind = Literal["stop", "length", "tool_calls", "content_filter", "refusal", "other"]

_MAP: dict[str, FinishKind] = {
    "stop": "stop",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "eos": "stop",
    "pause_turn": "stop",
    "length": "length",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_calls": "tool_calls",
    "tool_use": "tool_calls",
    "function_call": "tool_calls",
    "content_filter": "content_filter",
    "safety": "content_filter",
    "recitation": "content_filter",
    "blocklist": "content_filter",
    "prohibited_content": "content_filter",
    "spii": "content_filter",
    "refusal": "refusal",
}


def normalize_finish_reason(raw: str | None) -> FinishKind | None:
    """``stop`` / ``length`` / ``tool_calls`` / ``content_filter`` / ``refusal`` /
    ``other``; ``None`` when the provider gave none."""
    if not raw:
        return None
    return _MAP.get(str(raw).strip().lower(), "other")


def is_truncated(raw: str | None) -> bool:
    """The output was cut off by a token limit."""
    return normalize_finish_reason(raw) == "length"


class UnfinishedToolCallError(LLMError):
    """A tool call's arguments did not arrive whole, so the tool was not run (1.115.0)."""

    #: The token limit cut the call off; ``False`` when the model wrote broken JSON.
    cut_off: bool = False
    #: The ``LLMResponse`` with the call in it, for the agent loop.
    response: Any = None


def unfinished_call_error(tool: str, finish_reason: str | None) -> UnfinishedToolCallError:
    """The error for a call to ``tool`` in a reply that ended with ``finish_reason``."""
    if not is_truncated(finish_reason):
        return UnfinishedToolCallError(
            f"The arguments of the call to the tool {tool!r} are not a valid JSON object, so "
            "the tool was not run."
        )
    error = UnfinishedToolCallError(
        f"The reply was cut off at the token limit in the middle of a call to the tool "
        f"{tool!r}, so the tool was not run. Raise max_tokens, or have the tool take less "
        "text per call."
    )
    error.cut_off = True
    return error


__all__ = [
    "FinishKind",
    "UnfinishedToolCallError",
    "is_truncated",
    "normalize_finish_reason",
    "unfinished_call_error",
]
