"""LLMClient — unified multi-provider LLM abstraction."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import os
import ssl
import time
import warnings
import weakref
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import astuple
from typing import Any, NoReturn

from pydantic import BaseModel, Field, PrivateAttr

from fastaiagent._internal.async_utils import run_sync
from fastaiagent._internal.config import get_config
from fastaiagent._internal.errors import LLMError, LLMProviderError, LLMRateLimitError
from fastaiagent._internal.scrub import CREDENTIAL_HEADERS, RedactedHeaders
from fastaiagent._internal.serialization import whole_text
from fastaiagent.llm.decisions import DecisionResult
from fastaiagent.llm.finish import (
    UnfinishedToolCallError,
    is_truncated,
    unfinished_call_error,
)
from fastaiagent.llm.message import (
    Message,
    MessageRole,
    ProviderContent,
    ProviderToolCall,
    ReasoningBlock,
    ToolCall,
)
from fastaiagent.llm.model_info import ModelInfo
from fastaiagent.llm.stream import (
    ProviderTurn,
    ReasoningDelta,
    StreamDone,
    StreamEvent,
    TextDelta,
    ToolCallEnd,
    ToolCallStart,
    Usage,
)
from fastaiagent.llm.structured import OutputSpec, _strip_code_fences

logger = logging.getLogger(__name__)

#: The ``tool_choice`` values ``AgentConfig`` and ``LLMClient`` accept (1.90.0).
TOOL_CHOICES = ("auto", "required", "none")
#: Providers already warned about an unsupported ``tool_choice`` — once each.
_TOOL_CHOICE_WARNED: set[str] = set()
#: The OpenAI endpoints ``LLMClient(api=...)`` can call (1.91.0, 2C).
APIS = ("chat", "responses")
#: Providers whose endpoint can serve the Responses API.
_RESPONSES_PROVIDERS = frozenset({"openai", "azure", "custom"})


def _parse_provider_error_body(text: str) -> tuple[str | None, str | None, str | None]:
    """``(message, code, request_id)`` from a provider's error body, where present.

    OpenAI, Anthropic and Gemini nest the details under ``error`` (Anthropic
    adds a top-level ``request_id``; Gemini's ``status`` is its symbolic code).
    Ollama sends ``{"error": "<text>"}``. Anything that is not JSON yields
    ``(None, None, None)``. Called on text that is already scrubbed.
    """
    try:
        data = _json.loads(text)
    except (ValueError, TypeError):
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None
    err = data.get("error")
    request_id = data.get("request_id")
    if isinstance(err, str):
        return err, None, request_id if isinstance(request_id, str) else None
    if not isinstance(err, dict):
        return None, None, request_id if isinstance(request_id, str) else None
    message = err.get("message")
    code = err.get("status") if isinstance(err.get("status"), str) else None
    code = code or err.get("code") or err.get("type")
    return (
        message if isinstance(message, str) else None,
        str(code) if code is not None else None,
        request_id if isinstance(request_id, str) else None,
    )


# Replay determinism: when a Replay rerun installs a *list* of recorded
# responses in this ContextVar (one per captured ``llm.*`` span on the
# original trace, in capture order), ``acomplete`` pops the front entry
# each time it's called and returns it instead of making a real HTTP
# call. Set by ``fastaiagent.trace.replay.ForkedReplay`` under
# ``determinism="recorded"``. Default ``None`` means "live mode" — every
# other code path is unaffected.
#
# v1.14.1 widened this from a single LLMResponse to an ordered list so
# multi-turn tool-loop traces replay correctly. Pre-v1.14.1 the same
# recorded response was returned for every LLM call in the rerun, which
# made tool-loop replays nonsensical.
_replay_recorded_response: ContextVar[Any] = ContextVar(
    "_fastaiagent_replay_recorded_response", default=None
)

# What to do when a determinism="recorded" rerun makes MORE LLM calls than the
# original trace captured (the queue above drains): "live" falls through to a
# real provider call (pre-1.48.0 behavior, now with a loud warning), "error"
# raises ReplayError so a regression suite can never silently spend tokens or
# return nondeterministic output. Set alongside the queue by ForkedReplay.
_replay_on_miss: ContextVar[str] = ContextVar("_fastaiagent_replay_on_miss", default="live")

# The Decisions API twin of ``_replay_recorded_response``: a list of
# ``DecisionResult`` rebuilt from the original trace's Decisions API spans, in
# capture order. ``adecide`` pops the front entry under determinism="recorded".
# Kept as its own queue because a decision is not a chat completion — mixing them
# would hand a decision's answers to the next ``acomplete`` and vice versa.
_replay_recorded_decisions: ContextVar[Any] = ContextVar(
    "_fastaiagent_replay_recorded_decisions", default=None
)

def _serialize_for_span(value: Any) -> str | None:
    """JSON-encode an arbitrary structure for span attributes, swallowing errors."""
    if value is None:
        return None
    try:
        return _json.dumps(value, default=str)
    except Exception:
        logger.debug("Failed to serialize value for span attribute", exc_info=True)
        return None


#: ``gen_ai.operation.name`` of a Decisions API call. The OTel GenAI conventions
#: name an operation after its API (``chat`` for ``/chat/completions``,
#: ``embeddings`` for ``/embeddings``), so ``/decisions`` is ``decisions``.
DECISIONS_OPERATION = "decisions"


def decision_span_name(provider: str, model: str) -> str:
    """Span name of one Decisions API call: ``llm.<provider>.decisions.<model>``."""
    return f"llm.{provider}.{DECISIONS_OPERATION}.{model}"


def stamp_decision_semconv(span: Any, *, provider: str, model: str) -> None:
    """Request-side standard attributes, so any OTel / OpenInference backend reads
    a Decisions call as an LLM call: OTel GenAI (``gen_ai.operation.name``,
    ``gen_ai.provider.name``) and OpenInference (``openinference.span.kind="LLM"``,
    ``llm.provider``, ``llm.model_name``). ``gen_ai.system`` /
    ``gen_ai.request.model`` come from ``set_genai_attributes`` as on chat spans.
    """
    span.set_attribute("gen_ai.operation.name", DECISIONS_OPERATION)
    span.set_attribute("gen_ai.provider.name", provider)
    span.set_attribute("openinference.span.kind", "LLM")
    span.set_attribute("llm.provider", provider)
    span.set_attribute("llm.model_name", model)


def is_decision_span(name: str | None, attributes: dict[str, Any] | None) -> bool:
    """Whether a captured span is a Decisions API call (replay keys on this)."""
    return (attributes or {}).get("gen_ai.operation.name") == DECISIONS_OPERATION and (
        name or ""
    ).startswith("llm.")


def _decision_matches(recorded: DecisionResult, questions: list[Any]) -> bool:
    """Whether a captured decision answers these questions (count, order, type, name)."""
    if len(recorded.answers) != len(questions):
        return False
    for answer, question in zip(recorded.answers, questions, strict=True):
        if answer.name != question.name:
            return False
        if answer.type != "refusal" and answer.type != question.type:
            return False
    return True


def _validate_openai_client(client: Any) -> None:
    """Fail fast when ``openai_client`` isn't a usable OpenAI-SDK client.

    The delegation path calls ``client.chat.completions.create(...)``. A common
    mix-up is passing a fastaiagent ``LLMClient`` (or some other object) here
    instead of a pre-built ``openai.OpenAI`` / ``openai.AzureOpenAI`` client,
    which otherwise surfaces as a cryptic ``'LLMClient' object has no attribute
    'chat'`` deep inside a request. Duck-type the one method we rely on and
    raise an actionable error at construction time instead.
    """
    create = getattr(getattr(getattr(client, "chat", None), "completions", None), "create", None)
    if callable(create):
        return
    hint = ""
    if type(client).__name__ == "LLMClient":
        hint = (
            " It looks like you passed an LLMClient — give that to Agent(llm=...) "
            "and pass only the raw openai SDK client to openai_client=."
        )
    raise TypeError(
        "openai_client must be a pre-built openai SDK client "
        "(openai.OpenAI / openai.AzureOpenAI or their Async variants); got "
        f"{type(client).__name__}." + hint
    )


def _augment_system_for_response_format(
    system_text: str | None, response_format: dict[str, Any], *, with_tools: bool = False
) -> str:
    """Inject JSON instructions into system prompt for providers without native response_format.

    ``with_tools`` (1.93.0): the request also offers tools, so the instruction is
    about the *final* answer. "Respond with the raw JSON object only" on its own
    made models answer at once without calling the tool."""
    rf_type = response_format.get("type", "text") if isinstance(response_format, dict) else "text"
    lead = (
        "\n\nCall the tools you need first. When you give your final answer, you"
        if with_tools
        else "\n\nYou"
    )
    if rf_type == "json_object":
        return (system_text or "") + (
            f"{lead} must respond with valid JSON only. Do not include any text, "
            "markdown formatting, or code fences outside the JSON object. "
            "Your entire response must be parseable by JSON.parse()."
        )
    elif rf_type == "json_schema":
        js = response_format.get("json_schema", {})
        schema_name = js.get("name", "response")
        schema_body = _json.dumps(js.get("schema", {}), indent=2)
        return (system_text or "") + (
            f"{lead} must respond with valid JSON matching this schema ('{schema_name}'):\n"
            f"```json\n{schema_body}\n```\n"
            "Respond with the raw JSON object only. Do not wrap it in markdown code fences "
            "or add any text outside the JSON. "
            "Your entire response must be parseable by JSON.parse()."
        )
    return system_text or ""


def _native_json_schema(
    response_format: dict[str, Any] | None, kwargs: dict[str, Any]
) -> dict[str, Any] | None:
    """The JSON schema to send in the provider's native structured-output field,
    when the agent asked for ``output_mode="native"`` (1.91.0, 2G) and the format
    has one; ``None`` keeps the prompted form."""
    if kwargs.get("output_mode") != "native" or not isinstance(response_format, dict):
        return None
    if response_format.get("type") != "json_schema":
        return None
    schema = (response_format.get("json_schema") or {}).get("schema")
    return schema if isinstance(schema, dict) else None


def _coerce_system_content_to_text(content: Any) -> str:
    """System prompts must be strings. Reject multimodal system content explicitly."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    raise LLMError(
        "system messages must be strings; multimodal content is not allowed in system prompts"
    )


def _anthropic_tool_result_content(content: Any) -> Any:
    """Build the ``content`` value for an Anthropic ``tool_result`` block.

    Anthropic accepts either a string or a list of typed blocks (text/image).
    String content passes through unchanged for backward compatibility.
    Multimodal tool returns (a ``list[ContentPart]``) get formatted via
    :func:`format_multimodal_message` so images embedded in tool results
    reach the model.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        from fastaiagent.multimodal.format import format_multimodal_message

        formatted = format_multimodal_message(content, "anthropic")
        return formatted.get("content", "")
    return str(content)


def _ollama_format_from_response_format(
    response_format: dict[str, Any],
) -> str | dict[str, Any] | None:
    """Convert OpenAI response_format to Ollama 'format' parameter."""
    rf_type = response_format.get("type", "text") if isinstance(response_format, dict) else "text"
    if rf_type == "json_object":
        return "json"
    elif rf_type == "json_schema":
        schema = response_format.get("json_schema", {}).get("schema")
        return schema if schema else "json"
    return None


def _apply_ollama_format(
    body: dict[str, Any],
    tools: list[dict[str, Any]] | None,
    response_format: dict[str, Any] | None,
) -> None:
    """Structured output for Ollama: ``format`` without tools, the schema in the
    prompt with them (1.93.0). ``format`` constrains every token to the schema,
    so beside tools the model could never call one; it answered with an
    invented value instead. Gemini and Groq take the same path."""
    if response_format is None:
        return
    if tools:
        _inject_system_text(
            body, _augment_system_for_response_format("", response_format, with_tools=True)
        )
        return
    fmt = _ollama_format_from_response_format(response_format)
    if fmt:
        body["format"] = fmt


def _ollama_tool_calls(
    msg: dict[str, Any], start: int
) -> list[tuple[str, str, dict[str, Any]]]:
    """``(id, name, arguments)`` for each tool call in an Ollama message. Ollama's
    own id is kept when it sends one; ``call_<n>`` (numbered from ``start``
    across a stream) otherwise."""
    calls = []
    for i, tc in enumerate(msg.get("tool_calls") or [], start=start):
        func = tc.get("function", {})
        calls.append((tc.get("id") or f"call_{i}", func.get("name", ""), func.get("arguments", {})))
    return calls


def _inject_system_text(body: dict[str, Any], extra_text: str) -> None:
    """Append ``extra_text`` to the first system message in ``body['messages']``.

    Used by the structured-output fallback for preset providers that don't
    natively support ``response_format``: instead of erroring, we augment
    the system prompt with JSON instructions. Inserts a new system message
    at index 0 if none exists.
    """
    if not extra_text:
        return
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        body["messages"] = [{"role": "system", "content": extra_text.lstrip()}]
        return
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "system":
            existing = m.get("content")
            if isinstance(existing, str):
                m["content"] = (existing + extra_text).strip()
            else:
                m["content"] = extra_text.lstrip()
            return
    messages.insert(0, {"role": "system", "content": extra_text.lstrip()})


#: Headers that carry the client's credential — ``extra_headers`` cannot replace them.
_CREDENTIAL_HEADERS = CREDENTIAL_HEADERS

_CONTEXT_OVERFLOW_CODES = frozenset({"context_length_exceeded", "string_above_max_length"})
_CONTEXT_OVERFLOW_PHRASES = (
    "context length",
    "context window",
    "maximum context",
    "prompt is too long",
    "too many tokens",
    "exceeds the maximum number of tokens",
    "input token count",
)


#: The HTTP status of an error a provider sends inside an HTTP 200, by the name it gives it.
_REPLY_ERROR_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "rate_limit_error": 429,
    "rate_limit_exceeded": 429,
    "timeout_error": 504,
    "overloaded_error": 529,
}


def _reply_error_status(error: Any) -> int:
    """The status the error would have had as an HTTP answer; 500 if it does not say."""
    details = error if isinstance(error, dict) else {}
    for status in (details.get("status_code"), details.get("code")):
        if isinstance(status, int) and 400 <= status < 600:
            return status
    for name in (details.get("type"), details.get("code")):
        if str(name) in _REPLY_ERROR_STATUS:
            return _REPLY_ERROR_STATUS[str(name)]
    return 500


def _is_context_overflow(error: LLMProviderError) -> bool:
    """The request was too long for the model (a 400 every provider words
    differently)."""
    if error.status_code not in (400, 413):
        return False
    if (error.provider_code or "") in _CONTEXT_OVERFLOW_CODES:
        return True
    text = f"{error.provider_message or ''} {error}".lower()
    return any(phrase in text for phrase in _CONTEXT_OVERFLOW_PHRASES)


def _retry_after_seconds(headers: Any) -> float | None:
    """``retry-after-ms`` or ``Retry-After`` (seconds, or an HTTP date), in seconds."""
    if headers is None:
        return None
    try:
        millis = headers.get("retry-after-ms")
        if millis is not None:
            return max(float(millis) / 1000.0, 0.0)
        value = headers.get("retry-after")
    except Exception:  # pragma: no cover - headers of an unexpected type
        return None
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(str(value))
        return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)
    except Exception:
        return None


class LLMResponse(BaseModel):
    """Normalized response from any LLM provider."""

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    model: str = ""
    finish_reason: str = ""
    latency_ms: int = 0
    # Populated when ``acomplete``/``complete`` is called with ``output_type``:
    # the response ``content`` parsed/validated into that type (``None`` if the
    # content couldn't be parsed).
    parsed: Any = None
    #: What the model showed of its reasoning (1.91.0): Anthropic summarized
    #: thinking, Gemini thought summaries, DeepSeek-style ``reasoning_content``.
    #: ``None`` when it showed none — OpenAI Chat Completions never does.
    reasoning: str | None = None
    #: The provider's opaque reasoning blocks, sent back by the agent loop —
    #: see :class:`~fastaiagent.llm.message.ReasoningBlock`.
    reasoning_blocks: list[ReasoningBlock] = Field(default_factory=list)
    #: Calls of provider-run tools (``web_search()`` …) made inside this model
    #: call (1.91.0, 2D) — the agent loop records each as a ``tool.<name>`` span.
    provider_tool_calls: list[ProviderToolCall] = Field(default_factory=list)
    #: The turn verbatim, when a provider-run tool ran in it — the agent loop
    #: puts it on the assistant message so it goes back unchanged.
    provider_content: ProviderContent | None = None
    #: A tool call whose JSON does not parse: ``acomplete`` raises this (1.115.0).
    _unreadable: UnfinishedToolCallError | None = PrivateAttr(default=None)


def _call_arguments(raw: Any, tool: str, finish_reason: str | None) -> dict[str, Any]:
    """A tool call's arguments from the JSON text a provider sent. Raises if they did
    not arrive whole (1.115.0): read as ``{}``, the tool ran with its default values.
    No text is a call without arguments, unless the reply was cut off right there.
    ``finish_reason`` is the reply's for its last call, the one a limit can cut off."""
    if raw or not is_truncated(finish_reason):
        try:
            args = _json.loads(raw or "{}") if isinstance(raw or "", str) else raw
        except ValueError:
            args = None
        if isinstance(args, dict):
            return args
    raise unfinished_call_error(tool, finish_reason)


def _usage(
    prompt: int,
    completion: int,
    *,
    total: int | None = None,
    reasoning: int | None = None,
    cached: int | None = None,
    cache_write: int | None = None,
    cache_write_1h: int | None = None,
) -> dict[str, Any]:
    """One usage shape for every provider (1.91.0). ``prompt`` is the whole prompt,
    cached part included. A count the provider did not report is left out, so a
    response that reports none keeps the three keys it always had."""
    usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion if total is None else total,
    }
    for key, value in (
        ("reasoning_tokens", reasoning),
        ("cached_tokens", cached),
        ("cache_write_tokens", cache_write),
        ("cache_write_1h_tokens", cache_write_1h),
    ):
        if value is not None:
            usage[key] = int(value)
    return usage


def _openai_usage(raw: dict[str, Any] | None) -> dict[str, Any]:
    """OpenAI usage with its cache and reasoning counts lifted out of the
    ``*_details`` objects. ``prompt_tokens`` already includes the cache."""
    usage = dict(raw or {})
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}
    for key, value in (
        ("cached_tokens", prompt_details.get("cached_tokens")),
        ("cache_write_tokens", prompt_details.get("cache_write_tokens")),
        ("reasoning_tokens", completion_details.get("reasoning_tokens")),
    ):
        if value is not None:
            usage[key] = int(value)
    return usage


def _openai_reasoning_text(message: dict[str, Any]) -> str | None:
    """Reasoning text an OpenAI-compatible provider put beside the answer:
    ``reasoning_content`` (DeepSeek, vLLM) or ``reasoning`` (Groq, OpenRouter).
    OpenAI's own Chat Completions returns none."""
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _anthropic_usage(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Anthropic usage, with the cache added back into ``prompt_tokens``:
    ``input_tokens`` counts only what follows the last cache breakpoint."""
    raw = raw or {}
    read = raw.get("cache_read_input_tokens")
    write = raw.get("cache_creation_input_tokens")
    prompt = int(raw.get("input_tokens", 0)) + int(read or 0) + int(write or 0)
    one_hour = (raw.get("cache_creation") or {}).get("ephemeral_1h_input_tokens")
    return _usage(
        prompt,
        int(raw.get("output_tokens", 0)),
        reasoning=(raw.get("output_tokens_details") or {}).get("thinking_tokens"),
        cached=read,
        cache_write=write,
        cache_write_1h=one_hour or None,
    )


def _track_anthropic_block(
    event_type: str,
    data: dict[str, Any],
    blocks: dict[int, dict[str, Any]],
    block_json: dict[int, str],
) -> None:
    """Rebuild a streamed Anthropic content block from its events (1.91.0, 2D),
    as a non-streamed response would have carried it."""
    index = data.get("index")
    if not isinstance(index, int):
        return
    if event_type == "content_block_start":
        blocks[index] = dict(data.get("content_block") or {})
    elif event_type == "content_block_delta" and index in blocks:
        block, delta = blocks[index], data.get("delta") or {}
        kind = delta.get("type")
        if kind == "text_delta":
            block["text"] = block.get("text", "") + delta.get("text", "")
        elif kind == "citations_delta" and delta.get("citation"):
            block.setdefault("citations", []).append(delta["citation"])
        elif kind == "input_json_delta":
            block_json[index] = block_json.get(index, "") + delta.get("partial_json", "")
        elif kind == "thinking_delta":
            block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
        elif kind == "signature_delta":
            block["signature"] = block.get("signature", "") + delta.get("signature", "")
    elif event_type == "content_block_stop" and index in block_json:
        try:
            blocks[index]["input"] = _json.loads(block_json.pop(index) or "{}")
        except (_json.JSONDecodeError, KeyError):
            pass


def _bedrock_usage(raw: dict[str, Any]) -> dict[str, Any]:
    """Converse usage, with the cache in ``prompt_tokens``. Whether ``inputTokens``
    already includes the cache is read off ``totalTokens``, not assumed."""
    inp = int(raw.get("inputTokens", 0))
    out = int(raw.get("outputTokens", 0))
    read = raw.get("cacheReadInputTokens")
    write = raw.get("cacheWriteInputTokens")
    cache = int(read or 0) + int(write or 0)
    total = raw.get("totalTokens")
    excludes_cache = cache and total is not None and int(total) >= inp + out + cache
    prompt = inp + cache if excludes_cache else inp
    return _usage(prompt, out, cached=read, cache_write=write)


def _bedrock_reasoning_in(block: dict[str, Any]) -> dict[str, Any]:
    """A ``reasoningContent`` block, JSON-safe for a checkpoint: boto3 returns a
    redacted block's bytes, kept here as base64."""
    import base64

    content = dict(block["reasoningContent"])
    redacted = content.get("redactedContent")
    if isinstance(redacted, (bytes, bytearray)):
        content["redactedContent"] = base64.b64encode(bytes(redacted)).decode()
    return {"reasoningContent": content}


def _bedrock_reasoning_out(data: dict[str, Any]) -> dict[str, Any]:
    """Inverse of :func:`_bedrock_reasoning_in`, for the request."""
    import base64

    content = dict(data.get("reasoningContent") or {})
    if isinstance(content.get("redactedContent"), str):
        content["redactedContent"] = base64.b64decode(content["redactedContent"])
    return {"reasoningContent": content}


def _usage_event(usage: dict[str, Any]) -> Usage:
    """The streamed :class:`Usage` event for a usage dict."""
    return Usage(
        prompt_tokens=int(usage.get("prompt_tokens", 0)),
        completion_tokens=int(usage.get("completion_tokens", 0)),
        reasoning_tokens=int(usage.get("reasoning_tokens", 0)),
        cached_tokens=int(usage.get("cached_tokens", 0)),
        cache_write_tokens=int(usage.get("cache_write_tokens", 0)),
        cache_write_1h_tokens=int(usage.get("cache_write_1h_tokens", 0)),
    )


def _usage_span_kwargs(usage: dict[str, Any]) -> dict[str, Any]:
    """The cache and reasoning counts for ``set_genai_attributes``."""
    return {
        "reasoning_tokens": usage.get("reasoning_tokens"),
        "cache_read_tokens": usage.get("cached_tokens"),
        "cache_write_tokens": usage.get("cache_write_tokens"),
    }


# Built-in providers — these have first-class code paths in this module.
# Anything else is resolved via ``fastaiagent.llm.providers.get_preset``.
_BUILTIN_PROVIDERS: frozenset[str] = frozenset(
    {"openai", "anthropic", "ollama", "azure", "bedrock", "custom"}
)
#: Built-ins that can never serve the default OpenAI model id, so ``model=`` is
#: required (1.111.0). ``azure`` and ``custom`` keep the default: an Azure
#: deployment or an OpenAI-compatible gateway can serve ``gpt-4o-mini``.
_MODEL_REQUIRED: frozenset[str] = frozenset({"anthropic", "bedrock", "ollama"})


class _Unset:
    """Sentinel for "the caller did not pass this multimodal argument".

    Needed because the meaningful values overlap with the defaults: an explicit
    ``max_image_size_mb=None`` means "use the provider's own cap" and must beat
    ``fa.config.max_image_size_mb``, while *omitting* the argument must let the
    global through. A plain ``None`` default cannot tell those apart.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return "<unset>"


_UNSET: Any = _Unset()


def _sanitized_history(messages: list[Message], *, where: str) -> list[Message]:
    """Last line of defence for the tool-call/tool-result invariant.

    Every path that can break the invariant repairs itself at the source (see
    ``balance_tool_messages``); this is belt and braces for the ones nobody has
    found yet, and for histories users assemble by hand and pass straight to
    ``acomplete``.

    It **warns, naming the ids**, rather than repairing quietly. A silent repair
    here would turn every future instance of this class of bug into an invisible
    fix — the operator would see a working agent and no signal that the history
    their code built was wrong — which is the same failure mode as a guardrail
    that cannot run reporting a clean pass.
    """
    from fastaiagent.llm.message import balance_tool_messages, tool_message_imbalance

    unanswered, orphans = tool_message_imbalance(messages)
    if not unanswered and not orphans:
        return messages
    logger.warning(
        "%s: message history broke the tool-call contract and was repaired before "
        "sending — unanswered tool_call id(s): %s; orphaned tool result id(s): %s. "
        "Every assistant tool_call needs exactly one tool result and every tool "
        "result needs a parent call; the provider would have rejected this request. "
        "If the history is yours, fix it at the source.",
        where,
        unanswered or "none",
        orphans or "none",
    )
    return balance_tool_messages(messages, note="no result was recorded for this tool call")


class LLMClient:
    """Unified LLM client supporting multiple providers.

    Built-in providers: ``openai``, ``anthropic``, ``ollama``, ``azure``,
    ``bedrock``, ``custom``.

    Additional providers shipped via the registry (``fastaiagent.llm.providers``):
    ``gemini`` (native wire), ``groq``, ``openrouter``, ``deepseek``,
    ``together``, ``fireworks``, ``perplexity``, ``mistral``, ``lmstudio``,
    ``vllm``, ``sambanova``, ``cerebras``. These pick up sensible defaults
    for ``base_url`` and resolve API keys from their canonical env vars
    (``GROQ_API_KEY``, ``GEMINI_API_KEY``, ``OPENROUTER_API_KEY``, …).

    Example:
        llm = LLMClient(provider="openai", model="gpt-4o", api_key="sk-...")
        response = llm.complete([UserMessage("Hello")])

        # Preset providers — base_url + API key inferred from env var:
        llm = LLMClient(provider="groq", model="llama-3.1-70b-versatile")

    Custom providers can be registered via
    :func:`fastaiagent.llm.providers.register_provider`.

    The multimodal arguments ``pdf_mode``, ``max_pdf_pages`` and
    ``max_image_size_mb`` fall back to ``fastaiagent.config`` when omitted, so
    ``fa.config.pdf_mode = "vision"`` reaches every client in the process.
    Passing them explicitly always wins — including an explicit
    ``max_image_size_mb=None``, which means "use the provider's own cap".
    """

    def __init__(
        self,
        provider: str = "openai",
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        max_retries: int = 0,
        top_p: float | None = None,
        stop: str | list[str] | None = None,
        seed: int | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        parallel_tool_calls: bool | None = None,
        pdf_mode: str = _UNSET,
        max_pdf_pages: int = _UNSET,
        max_image_size_mb: float | None = _UNSET,
        verify: bool | str | ssl.SSLContext | None = None,
        openai_client: Any = None,
        extra_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        max_concurrency: int | None = None,
        fallbacks: list[LLMClient] | None = None,
        reasoning: str | None = None,
        cache: bool | str = False,
        api: str = "chat",
        region: str | None = None,
    ):
        """Configure a client for one provider and model.

        ``region`` is the AWS region of a Bedrock client (default
        ``us-east-1``); other providers ignore it. Before 1.111.0 it was read
        from ``**kwargs``, which also took any misspelt keyword without a word:
        ``LLMClient(modle="gpt-5-mini")`` ran the default model. An unknown
        keyword is now a ``TypeError``.

        ``api`` (1.91.0) picks OpenAI's endpoint: ``"chat"`` (Chat Completions,
        the default) or ``"responses"`` (the Responses API — see
        :mod:`fastaiagent.llm.responses`). OpenAI serves tool calling with
        reasoning on its current models only through ``"responses"``, and its
        provider-run tools (``web_search()`` …) live there. Valid for
        ``provider="openai"``, ``"azure"`` and ``"custom"``.

        ``reasoning`` (1.91.0) sets how hard the model thinks: ``"none"``,
        ``"minimal"``, ``"low"``, ``"medium"``, ``"high"``, ``"xhigh"`` or
        ``"max"``, put in each provider's own field (OpenAI ``reasoning_effort``,
        Anthropic ``output_config.effort`` + thinking, Gemini ``thinkingLevel`` /
        ``thinkingBudget``) — see :mod:`fastaiagent.llm.reasoning`. Unset sends
        nothing: the model's default. A call can pass its own ``reasoning=``.
        What the model shows of its reasoning is :attr:`LLMResponse.reasoning`.

        ``cache`` (1.91.0) turns on prompt caching where it must be asked for —
        Anthropic (automatic ``cache_control``) and Bedrock (``cachePoint``s);
        ``"1h"`` asks for the one-hour lifetime. OpenAI and Gemini cache on their
        own. Cache reads and writes are counted in ``usage`` and priced at their
        own rates.

        ``extra_body`` / ``extra_headers`` (1.91.0) are added to every request —
        a provider option the SDK has no parameter for (``service_tier``,
        ``metadata``, a beta header). The SDK's own keys win over ``extra_body``;
        the credential header cannot be replaced. A call can pass its own
        ``extra_body=`` / ``extra_headers=``, merged over these. Bedrock sends
        ``extra_body`` as ``additionalModelRequestFields``. Neither is part of
        :meth:`to_dict` — a header often carries a credential.

        ``max_concurrency`` caps this client's in-flight calls. ``fallbacks`` are
        tried in order when this client's call fails — after its own
        ``max_retries`` — on a rate limit, a server error, a connection error, a
        timeout or a context overflow; each attempt is its own ``llm.*`` span and
        is priced at its own model. A stream falls back only before its first
        event. Neither is part of :meth:`to_dict`.
        """
        # Preset lookup is opt-in: built-in providers (openai/anthropic/
        # ollama/azure/bedrock/custom) bypass the registry entirely.
        from fastaiagent.llm.providers import get_preset
        from fastaiagent.llm.reasoning import cache_setting, reasoning_level

        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1 or None, got {max_concurrency!r}")
        if api not in APIS:
            raise ValueError(f"api must be one of {APIS}, got {api!r}")
        if api == "responses" and provider not in _RESPONSES_PROVIDERS:
            raise ValueError(
                f"api='responses' is OpenAI's Responses API; provider {provider!r} does not "
                f"serve it. Use provider='openai', 'azure' or 'custom' (a base_url that "
                f"serves /responses)."
            )
        self.api = api
        self.reasoning: str | None = reasoning_level(reasoning)
        self.cache: str | None = cache_setting(cache)
        self.extra_body: dict[str, Any] = dict(extra_body or {})
        self.extra_headers: dict[str, str] = dict(extra_headers or {})
        self.max_concurrency = max_concurrency
        self.fallbacks: list[LLMClient] = list(fallbacks or [])
        # One semaphore per event loop: ``run_sync`` runs each call on a fresh
        # loop, and an asyncio primitive binds to the loop that first awaits it.
        self._slots: weakref.WeakKeyDictionary[Any, asyncio.Semaphore] = (
            weakref.WeakKeyDictionary()
        )

        preset = None if provider in _BUILTIN_PROVIDERS else get_preset(provider)

        self.provider = provider
        # An omitted model is the preset's default (1.91.0). Before, every
        # provider got ``gpt-4o-mini`` — a client for Gemini or Groq that sent an
        # OpenAI model id and could never succeed. The built-ins that cannot serve
        # that id refuse at construction (1.111.0): they used to fail only on the
        # first call, with the provider's "model not found".
        if model is None and provider in _MODEL_REQUIRED:
            raise ValueError(
                f"LLMClient(provider={provider!r}) needs model=: there is no default "
                f"{provider} model, and the SDK's default ('gpt-4o-mini') is an OpenAI "
                f"id that {provider} does not serve. Pass the model id, for example "
                f"LLMClient(provider={provider!r}, model='<a model {provider} serves>')."
            )
        if model is None:
            model = preset.default_model if preset is not None else "gpt-4o-mini"
        self.model: str = model
        self.api_key = api_key
        self.base_url = base_url or self._default_base_url(provider)
        # Fill api_key from the preset's env var if neither was passed
        # explicitly nor previously set by the caller.
        if self.api_key is None and preset is not None:
            env_value = os.environ.get(preset.env_var)
            if env_value:
                self.api_key = env_value
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_retries = max_retries
        self.top_p = top_p
        self.stop = stop
        self.seed = seed
        self.frequency_penalty = frequency_penalty
        self.presence_penalty = presence_penalty
        self.parallel_tool_calls = parallel_tool_calls
        # Multimodal settings resolve caller kwarg > ``fa.config`` > built-in
        # default. Before 1.67.0 ``fastaiagent.multimodal.format`` never called
        # ``get_config()`` at all, so ``fa.config.pdf_mode`` / ``max_pdf_pages``
        # / ``max_image_size_mb`` were documented but had no path to any code —
        # only the per-client kwargs worked.
        _cfg = get_config()
        self.pdf_mode: str = _cfg.pdf_mode if pdf_mode is _UNSET else pdf_mode
        self.max_pdf_pages: int = _cfg.max_pdf_pages if max_pdf_pages is _UNSET else max_pdf_pages
        # ``None`` keeps its meaning — "use the provider's own per-image cap"
        # (Anthropic 5 MB, OpenAI 20 MB). ``SDKConfig.max_image_size_mb``
        # defaults to ``None`` for exactly that reason: applying a blanket 20 MB
        # would have *raised* Anthropic's effective ceiling fourfold.
        self.max_image_size_mb: float | None = (
            _cfg.max_image_size_mb if max_image_size_mb is _UNSET else max_image_size_mb
        )
        self._verify = self._resolve_verify(verify)
        # Optional pre-constructed OpenAI-SDK client (openai.OpenAI /
        # openai.AzureOpenAI / their Async variants). When supplied, the
        # OpenAI-compatible code paths delegate the actual HTTP call to it
        # instead of fastaiagent's own httpx transport — so the client's
        # base_url, auth (incl. Azure AD / managed-identity token refresh via
        # ``azure_ad_token_provider``), ``api_version``, and ``http_client``
        # (e.g. ``verify=False``) are reused as-is. ``base_url``/``api_key``/
        # ``verify`` on this LLMClient are ignored on that path.
        if openai_client is not None:
            _validate_openai_client(openai_client)
        self._openai_client = openai_client
        self._openai_client_is_async = self._detect_async_client(openai_client)
        self.region: str | None = region
        self._preset = preset

    @staticmethod
    def _resolve_verify(
        verify: bool | str | ssl.SSLContext | None,
    ) -> bool | ssl.SSLContext:
        """Normalise the ``verify`` argument into an httpx-compatible value.

        Accepts the same shapes a user would expect from httpx, plus a CA-bundle
        path string for convenience:

        - ``True`` / ``False`` — enable / disable TLS verification.
        - ``ssl.SSLContext`` — a fully custom context (advanced).
        - ``str`` — path to a PEM CA bundle; converted to an ``SSLContext`` via
          :func:`ssl.create_default_context` because httpx 0.28 deprecated
          passing a path string directly to ``verify``.
        - ``None`` (the default) — *unspecified*: consult the
          ``FASTAIAGENT_LLM_VERIFY`` environment variable so the setting can be
          configured without code (e.g. via an Azure ML deployment's
          ``environment_variables``); it accepts any of the boolean spellings
          (``0``/``false``/``no``/``off`` and ``1``/``true``/``yes``/``on``) or a
          CA-bundle path. Absent the env var, verification is on.

        This one variable is **tri-state**, so it is not an ``env_flag`` — but it
        reuses the same vocabulary. Before 1.67.0 it recognised only a subset,
        so ``FASTAIAGENT_LLM_VERIFY=off`` fell through to the path branch and was
        handed to ``ssl.create_default_context(cafile="off")``, which raises.

        security_audit_2 N14: the env var is consulted **only** when ``verify``
        is unspecified (``None``). An explicit ``verify=True`` is never silently
        downgraded to ``False`` by the environment — explicit intent wins.
        """
        if verify is None:
            from fastaiagent._internal.env import FALSE_VALUES, TRUE_VALUES

            env = os.environ.get("FASTAIAGENT_LLM_VERIFY")
            if env and env.strip():
                lowered = env.strip().lower()
                if lowered in FALSE_VALUES:
                    verify = False
                elif lowered in TRUE_VALUES:
                    verify = True
                else:
                    # A CA-bundle path — expand ``~``/``$VARS`` so a deployment
                    # can write ``~/certs/corp.pem`` and have it resolve.
                    verify = os.path.expanduser(os.path.expandvars(env.strip()))
            else:
                verify = True

        if isinstance(verify, str):
            return ssl.create_default_context(
                cafile=os.path.expanduser(os.path.expandvars(verify))
            )
        if verify is False:
            # Warn for interactive/dev visibility AND log so the disabled state
            # is captured even when Python warnings are filtered in production.
            message = (
                "LLMClient TLS verification is disabled (verify=False); LLM "
                "traffic is vulnerable to interception. Prefer verify='<path to "
                "CA bundle>' to trust a corporate gateway certificate instead."
            )
            warnings.warn(message, stacklevel=3)
            logger.warning(message)
        return verify

    def _new_async_client(self, **kw: Any) -> Any:
        """Create an ``httpx.AsyncClient`` honoring this client's TLS ``verify``.

        Centralises client construction so every provider HTTP path shares the
        same timeout and verification settings.
        """
        import httpx

        kw.setdefault("timeout", 120)
        return httpx.AsyncClient(verify=self._verify, **kw)

    @staticmethod
    def _detect_async_client(openai_client: Any) -> bool:
        """Return True if ``openai_client`` is an async OpenAI-SDK client."""
        if openai_client is None:
            return False
        try:
            from openai import AsyncOpenAI

            return isinstance(openai_client, AsyncOpenAI)
        except Exception:
            import inspect

            create = getattr(
                getattr(getattr(openai_client, "chat", None), "completions", None),
                "create",
                None,
            )
            return inspect.iscoroutinefunction(create)

    async def _create_via_openai_client(self, body: dict[str, Any]) -> Any:
        """Call ``chat.completions.create`` on the injected OpenAI-SDK client.

        A sync client is run in a worker thread so the event loop is not
        blocked; an async client is awaited directly. Returns the raw
        ``ChatCompletion`` (non-streaming) or stream object the SDK yields.
        """
        client = self._openai_client
        if self._openai_client_is_async:
            return await client.chat.completions.create(**body)
        return await asyncio.to_thread(lambda: client.chat.completions.create(**body))

    async def _aiter_openai_client_chunks(
        self, body: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Yield streaming chunks (as dicts) from the injected OpenAI-SDK client.

        Normalises the sync ``Stream`` / async ``AsyncStream`` the SDK returns
        into the same ``dict`` chunk shape the SSE path produces, so the
        downstream delta-handling logic is shared.
        """
        stream = await self._create_via_openai_client(body)
        if self._openai_client_is_async:
            async for chunk in stream:
                yield chunk.model_dump()
            return

        # Sync Stream: pull each item off the event loop's thread pool.
        sentinel = object()
        iterator = iter(stream)
        while True:
            chunk = await asyncio.to_thread(next, iterator, sentinel)
            if chunk is sentinel:
                break
            yield chunk.model_dump()

    async def _aiter_openai_sse_chunks(
        self, body: dict[str, Any], headers: dict[str, str]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Yield streaming chunks (as dicts) from the OpenAI-compatible SSE endpoint."""
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        async with self._new_async_client() as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                if resp.status_code != 200:
                    body_text = await resp.aread()
                    raise self._provider_error(
                        f"{self._wire_name()} API error {resp.status_code}",
                        body_text.decode(errors="replace"),
                        resp.status_code,
                        resp.headers,
                    )
                api = f"{self._wire_name()} API"
                async for line in self._sse_lines(resp, api):
                    if line.startswith("data: "):
                        yield self._json_chunk(line[6:], api)

    def _wire_name(self) -> str:
        """Who an OpenAI-compatible error came from (1.93.0): a Groq or other
        preset's errors read "OpenAI API error", pointing at the wrong vendor."""
        return {"openai": "OpenAI", "azure": "Azure OpenAI"}.get(self.provider, self.provider)

    def _capability(self, name: str, default: object = None) -> object:
        """Look up a capability flag from the registered preset, if any."""
        if self._preset is None:
            return default
        return self._preset.cap(name, default)

    def _requested_tool_choice(
        self, tools: list[dict[str, Any]] | None, kwargs: dict[str, Any]
    ) -> str | None:
        """The per-call ``tool_choice`` to send (1.90.0), or ``None`` to send none.

        ``"auto"`` — the provider default — sends nothing, so an agent on the
        default sends the request it always did. Without tools there is nothing to
        choose. ``"required"`` / ``"none"`` are returned for the body builder to
        put in its own wire shape. A provider with no such option warns once and
        sends nothing: Ollama has none, and Bedrock Converse has no ``"none"`` (it
        also requires ``toolConfig`` once a history holds tool blocks, so the
        tools cannot simply be withheld).
        """
        choice = kwargs.get("tool_choice")
        if choice in (None, "auto") or not tools:
            return None
        if choice not in TOOL_CHOICES:
            raise ValueError(f"tool_choice must be one of {TOOL_CHOICES}, got {choice!r}")
        if self.provider == "ollama" or (self.provider == "bedrock" and choice == "none"):
            key = f"{self.provider}:{choice}"
            if key not in _TOOL_CHOICE_WARNED:
                _TOOL_CHOICE_WARNED.add(key)
                logger.warning(
                    "tool_choice=%r is not supported by provider %r; it is not sent.",
                    choice,
                    self.provider,
                )
            return None
        return str(choice)

    def _provider_dict_kwargs(self) -> dict[str, Any]:
        """Build the kwargs passed to ``Message.to_provider_dict`` from this client's config."""
        from fastaiagent.multimodal.registry import is_vision_capable

        return {
            "model": self.model,
            "pdf_mode": self.pdf_mode,
            "is_vision_capable": is_vision_capable(self.provider, self.model),
            "max_pdf_pages": self.max_pdf_pages,
            "max_image_size_mb": self.max_image_size_mb,
        }

    @property
    def model_info(self) -> ModelInfo:
        """This model's limits and capabilities — context window, max output
        tokens, reasoning, caching, images, PDF (1.91.0). ``None`` fields are
        unknown, never guessed. See :mod:`fastaiagent.llm.model_info`."""
        from fastaiagent.llm.model_info import model_info

        return model_info(self.provider, self.model)

    def _default_max_tokens(self) -> int:
        """``max_tokens`` for a provider that requires one (Anthropic, Bedrock)
        when nothing set it: the model's own maximum, else the old 4096."""
        return self.model_info.max_output_tokens or 4096

    @staticmethod
    def _should_retry(status_code: int | None) -> bool:
        """Retry on rate limit (429) and server errors (5xx)."""
        if status_code is None:
            return False
        return status_code == 429 or status_code >= 500

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        """Exponential backoff: 1s, 2s, 4s, 8s, ... capped at 30s."""
        return min(2**attempt, 30)

    @classmethod
    def _delay_for(cls, attempt: int, error: BaseException) -> float:
        """How long to wait before retrying after ``error`` (1.91.0): what the
        provider asked for in ``Retry-After`` (capped at 60 s), else the
        exponential backoff."""
        if isinstance(error, LLMRateLimitError) and error.retry_after is not None:
            return min(max(error.retry_after, 0.0), 60.0)
        return float(cls._retry_delay(attempt))

    @classmethod
    def _retryable(cls, error: BaseException) -> bool:
        """A 429 / 5xx, or a transport failure — a refused connection, a reset, a
        timeout (1.91.0: those were never retried)."""
        if isinstance(error, LLMProviderError):
            return cls._should_retry(error.status_code)
        # By name, so a raw ``httpcore`` error after a re-import counts too.
        from fastaiagent._internal.http_errors import is_transport_error

        return is_transport_error(error)

    @classmethod
    def _falls_back(cls, error: BaseException) -> bool:
        """Should a fallback model be tried after ``error``? Everything retryable,
        and a context overflow (another model may have a bigger window). Not a
        plain 4xx: that is the request's fault, and every model would refuse it."""
        if cls._retryable(error):
            return True
        return isinstance(error, LLMProviderError) and _is_context_overflow(error)

    @asynccontextmanager
    async def _slot(self) -> AsyncIterator[None]:
        """Hold one of ``max_concurrency`` places for the length of one call."""
        if self.max_concurrency is None:
            yield
            return
        loop = asyncio.get_running_loop()
        sem = self._slots.get(loop)
        if sem is None:
            sem = self._slots[loop] = asyncio.Semaphore(self.max_concurrency)
        async with sem:
            yield

    def _reasoning(self, kwargs: dict[str, Any]) -> str | None:
        """This call's reasoning level: the call's ``reasoning=``, else the client's."""
        from fastaiagent.llm.reasoning import reasoning_level

        return reasoning_level(kwargs.get("reasoning", self.reasoning))

    def _cache(self, kwargs: dict[str, Any]) -> str | None:
        """This call's cache setting: the call's ``cache=``, else the client's."""
        from fastaiagent.llm.reasoning import cache_setting

        return cache_setting(kwargs["cache"]) if "cache" in kwargs else self.cache

    def _anthropic_reasoning_fields(
        self, kwargs: dict[str, Any], max_tokens: int
    ) -> dict[str, Any]:
        """``thinking`` / ``output_config`` for this call (Anthropic and Bedrock Claude)."""
        from fastaiagent.llm.reasoning import anthropic_fields

        level = self._reasoning(kwargs)
        return {} if level is None else anthropic_fields(self.model, level, max_tokens)

    def _extras(self, kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
        """This call's ``extra_body`` / ``extra_headers``: the client's, with the
        call's own merged over them."""
        body = {**self.extra_body, **(kwargs.get("extra_body") or {})}
        headers = {**self.extra_headers, **(kwargs.get("extra_headers") or {})}
        return body, headers

    def _apply_extras(
        self, body: dict[str, Any], headers: dict[str, str] | None, kwargs: dict[str, Any]
    ) -> None:
        """Merge the extras into a request: the SDK's keys win in the body, and
        the credential header is never replaced."""
        extra_body, extra_headers = self._extras(kwargs)
        for key, value in extra_body.items():
            body.setdefault(key, value)
        if headers is not None:
            for name, value in extra_headers.items():
                if name.lower() not in _CREDENTIAL_HEADERS:
                    headers[name] = value

    @staticmethod
    def _default_base_url(provider: str) -> str:
        defaults = {
            "openai": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com/v1",
            "ollama": "http://localhost:11434",
            "azure": "",
            "bedrock": "",
            "custom": "",
        }
        if provider in defaults:
            return defaults[provider]
        # Preset registry covers the rest. Returns "" if unknown — keeps the
        # historical behaviour of leaving base_url blank for unknown keys
        # (the dispatcher will then raise a friendly error).
        from fastaiagent.llm.providers import get_preset

        preset = get_preset(provider)
        return preset.base_url if preset is not None else ""

    def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        output_type: Any | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Synchronous completion. See :meth:`acomplete` for ``output_type``."""
        return run_sync(
            self.acomplete(messages, tools=tools, output_type=output_type, **kwargs)
        )

    async def acomplete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        output_type: Any | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Async completion, optionally parsed into ``output_type``.

        When ``output_type`` is given, the call requests structured output and
        populates :attr:`LLMResponse.parsed` with the response parsed/validated
        into that type. ``output_type`` accepts any Pydantic-compatible type — a
        ``BaseModel``, ``list[Model]``, a primitive, etc. This is a convenience
        over building ``response_format`` by hand; the Agent layer layers
        retry-on-failure and strict mode on top.
        """
        if output_type is None:
            return await self._acomplete_with_fallbacks(messages, tools, kwargs)
        spec = OutputSpec(output_type)
        kwargs.setdefault("response_format", spec.response_format(strict=False))
        response = await self._acomplete_with_fallbacks(messages, tools, kwargs)
        if response.content is not None:
            response.parsed, _ = spec.parse(response.content)
        return response

    async def _acomplete_with_fallbacks(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        kwargs: dict[str, Any],
    ) -> LLMResponse:
        """This client's call, then each fallback in turn (1.91.0, 2E). Each is a
        whole call — its own span, retries and cost — so a trace shows the failed
        attempt and the one that answered, and the run is priced at the model
        that actually ran."""
        try:
            return await self._acomplete_raw(messages, tools=tools, **kwargs)
        except Exception as error:
            if not self.fallbacks or not self._falls_back(error):
                raise
            last: Exception = error
        for fallback in self.fallbacks:
            logger.warning(
                "%s/%s failed (%s); falling back to %s/%s",
                self.provider,
                self.model,
                type(last).__name__,
                fallback.provider,
                fallback.model,
            )
            try:
                return await fallback.acomplete(messages, tools=tools, **kwargs)
            except Exception as error:
                if not self._falls_back(error):
                    raise
                last = error
        raise last

    async def _acomplete_raw(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Async completion — routes to the appropriate provider.

        Wraps the call in an OTel span so every LLM call shows up on the
        replay timeline regardless of provider. The integration-level monkey
        patches in ``fastaiagent/integrations/`` only fire for users calling
        the bare provider SDKs directly; LLMClient hits provider HTTP APIs
        with httpx, so this wrapper is what produces spans for the agent
        flow.

        Replay determinism: if a ``Replay`` rerun has installed a recorded
        response in :data:`_replay_recorded_response` (via
        ``ForkedReplay.arerun(determinism="recorded")``), the HTTP call is
        skipped and the recorded response is returned instead. The OTel span
        is still emitted with ``replay.mode="recorded"`` so the rerun trace
        remains observable.
        """
        from fastaiagent.trace.otel import get_tracer
        from fastaiagent.trace.span import set_genai_attributes

        messages = _sanitized_history(messages, where="acomplete")

        tracer = get_tracer("fastaiagent.llm.client")
        with tracer.start_as_current_span(f"llm.{self.provider}.{self.model}") as span:
            set_genai_attributes(
                span,
                system=self.provider,
                model=self.model,
                temperature=kwargs.get("temperature", self.temperature),
                max_tokens=kwargs.get("max_tokens", self.max_tokens),
                request_messages=_serialize_for_span([m.to_openai_format() for m in messages]),
                request_tools=_serialize_for_span(tools),
            )

            # Gap 4: attribute this call to a control-plane registry prompt when
            # the run is using one, so it flows into Prompt Analytics. Provenance
            # is carried by a ContextVar set by the agent; no-op otherwise.
            self._set_prompt_provenance(span)

            recorded_queue = _replay_recorded_response.get()
            if recorded_queue is not None and not recorded_queue:
                # The rerun made more LLM calls than the original trace
                # captured (e.g. a modified prompt triggers an extra
                # reasoning turn). "error" fails loud — a recorded suite
                # must never silently spend tokens or go nondeterministic;
                # "live" preserves the pre-1.48.0 fall-through, now warned.
                if _replay_on_miss.get() == "error":
                    from fastaiagent._internal.errors import ReplayError

                    raise ReplayError(
                        "determinism='recorded' ran out of captured LLM responses: "
                        "the rerun makes more LLM calls than the original trace. "
                        "Use with_determinism('recorded', on_miss='live') to allow "
                        "falling through to live provider calls."
                    )
                logger.warning(
                    "determinism='recorded' ran out of captured LLM responses; "
                    "falling through to a LIVE %s call (billed, nondeterministic). "
                    "Pass with_determinism('recorded', on_miss='error') to fail "
                    "instead.",
                    self.provider,
                )
            if recorded_queue:
                # v1.14.1: queue is a list of LLMResponses, one per captured
                # ``llm.*`` span in capture order. We pop the front so a
                # multi-turn tool-loop rerun replays turn-1 then turn-2…
                # matching the original trace's call sequence.
                recorded = recorded_queue[0]
                del recorded_queue[0]
                span.set_attribute("replay.mode", "recorded")
                set_genai_attributes(
                    span,
                    input_tokens=recorded.usage.get("prompt_tokens")
                    or recorded.usage.get("input_tokens"),
                    output_tokens=recorded.usage.get("completion_tokens")
                    or recorded.usage.get("output_tokens"),
                    response_content=recorded.content,
                    # Stamped so a rerun's own trace can be replayed again —
                    # a tool-call-only turn has no content to carry it.
                    response_tool_calls=_serialize_for_span(
                        [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in recorded.tool_calls
                        ]
                    )
                    if recorded.tool_calls
                    else None,
                    finish_reason=recorded.finish_reason or None,
                )
                return recorded

            return await self._acomplete_with_retries(span, messages, tools, **kwargs)

    async def _acomplete_with_retries(
        self,
        span: Any,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        from fastaiagent._internal.pricing import record_run_cost
        from fastaiagent.trace.span import set_fastaiagent_attributes, set_genai_attributes

        start = time.monotonic()
        provider_fn = self._get_provider_fn()

        for attempt in range(self.max_retries + 1):
            try:
                async with self._slot():
                    response: LLMResponse = await provider_fn(messages, tools, **kwargs)
                response.latency_ms = int((time.monotonic() - start) * 1000)
                set_genai_attributes(
                    span,
                    input_tokens=response.usage.get("prompt_tokens")
                    or response.usage.get("input_tokens"),
                    output_tokens=response.usage.get("completion_tokens")
                    or response.usage.get("output_tokens"),
                    response_content=response.content,
                    response_tool_calls=_serialize_for_span(
                        [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in response.tool_calls
                        ]
                    )
                    if response.tool_calls
                    else None,
                    finish_reason=response.finish_reason or None,
                    response_reasoning=response.reasoning,
                    **_usage_span_kwargs(response.usage),
                )
                # Cost, priced at the call — the one place every completion this
                # client makes passes through, so a tool loop's third turn and a
                # structured re-ask are both counted without any call site having
                # to remember. ``fastaiagent.cost.total_usd`` is
                # already in ``FASTAIAGENT_ATTRIBUTES``: an existing key on an
                # existing payload, so not a wire event (CLAUDE.md §2.2).
                #
                # The attribute is set only when the cost is known. A genuinely
                # unpriced model (a private fine-tune, a bedrock/azure deployment
                # id) leaves it absent, which is what lets the UI fall back to its
                # own estimate instead of reading a fabricated $0.00. A
                # self-hosted provider is a known zero rather than an unknown —
                # see ``LOCAL_FREE_PROVIDERS`` — so a cost gate does not refuse a
                # laptop running ollama.
                cost, cost_known = record_run_cost(
                    self.model, response.usage, provider=self.provider
                )
                if cost_known:
                    set_fastaiagent_attributes(span, **{"cost.total_usd": cost})
                if response._unreadable is not None:
                    response._unreadable.response = response
                    raise response._unreadable
                return response
            except Exception as e:
                # A 429 / 5xx, or a transport failure in either spelling (raw
                # ``httpcore`` after a re-import, 1.91.0); anything else raises.
                if attempt < self.max_retries and self._retryable(e):
                    await asyncio.sleep(self._delay_for(attempt, e))
                    continue
                raise

        raise LLMProviderError("Retries exhausted")  # unreachable — satisfies type checker

    def _set_prompt_provenance(self, span: Any) -> None:
        """Attribute this call to the registry prompt in use, if any.

        Provenance rides on a ContextVar the agent binds for each run (``arun``,
        ``aresume``, ``astream``); see
        :func:`~fastaiagent.prompt.provenance.stamp_prompt_provenance` for what
        is stamped. Shared by the streamed and non-streamed paths.
        """
        try:
            from fastaiagent.prompt.provenance import stamp_prompt_provenance

            stamp_prompt_provenance(span)
        except Exception:  # pragma: no cover — provenance must never break a call
            logger.debug("Could not attach prompt provenance to the span", exc_info=True)

    async def astream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Async streaming — yields StreamEvent objects as tokens arrive.

        With ``fallbacks``, a stream that fails before its first event is
        streamed from the next client instead (1.91.0, 2E). Once an event has
        been yielded it is not: the caller already holds part of one model's
        answer, and splicing another model's after it would be worse than the
        error.

        Example:
            async for event in llm.astream([UserMessage("Hello")]):
                if isinstance(event, TextDelta):
                    print(event.text, end="", flush=True)
        """
        clients: list[LLMClient] = [self, *self.fallbacks]
        last: Exception | None = None
        for index, client in enumerate(clients):
            if index:
                logger.warning(
                    "%s/%s stream failed (%s); falling back to %s/%s",
                    clients[index - 1].provider,
                    clients[index - 1].model,
                    type(last).__name__,
                    client.provider,
                    client.model,
                )
            started = False
            stream = client._astream_own(messages, tools, **kwargs) if index == 0 else (
                client.astream(messages, tools, **kwargs)
            )
            try:
                async for event in stream:
                    started = True
                    yield event
                return
            except Exception as error:
                if started or index == len(clients) - 1 or not self._falls_back(error):
                    raise
                last = error

    async def _astream_own(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamEvent, None]:
        """This client's own stream, with its retries — no fallbacks."""
        messages = _sanitized_history(messages, where="astream")

        stream_providers: dict[str, Any] = {
            "openai": self._stream_openai,
            "anthropic": self._stream_anthropic,
            "ollama": self._stream_ollama,
            "azure": self._stream_openai,
            "bedrock": None,
            "custom": self._stream_openai,
        }
        fn = (
            self._stream_openai_responses
            if self.api == "responses"
            else stream_providers.get(self.provider)
        )
        if fn is None and self._preset is not None:
            if self._preset.wire == "openai_compat" and self._preset.cap("streaming", True):
                fn = self._stream_openai
            elif self._preset.wire == "native_gemini":
                from fastaiagent.llm.providers.gemini import astream_gemini

                async def _gemini_stream(
                    messages: list[Message],
                    tools: list[dict[str, Any]] | None = None,
                    **kwargs: Any,
                ) -> AsyncGenerator[StreamEvent, None]:
                    async for event in astream_gemini(self, messages, tools, **kwargs):
                        yield event

                fn = _gemini_stream
        if fn is None:
            raise LLMError(
                f"Streaming not supported for provider '{self.provider}'. "
                f"Supported streaming providers: openai, anthropic, ollama, azure, custom, "
                f"gemini, groq, openrouter, deepseek, together, fireworks, mistral, "
                f"lmstudio, vllm, sambanova, cerebras."
            )

        from fastaiagent._internal.pricing import record_run_cost
        from fastaiagent.trace.otel import get_tracer
        from fastaiagent.trace.span import set_fastaiagent_attributes, set_genai_attributes

        # A streamed call gets the same ``llm.{provider}.{model}`` span a
        # non-streamed one has always had. Without it a streamed run emitted no
        # LLM span at all, so no ``gen_ai.usage.*`` existed anywhere in the
        # trace — and the control plane, which derives a run's token total from
        # LLM spans alone, reported 0 for the whole run. The SDK's own
        # ``tokens_used`` became correct in 1.68.0, which made the divergence
        # visible rather than causing it.
        #
        # ``start_span`` rather than ``start_as_current_span``: this is an async
        # generator, so it is suspended at every ``yield`` and resumes in a
        # different context. Attaching the span as *current* across those
        # suspensions mis-nests anything the consumer starts between tokens. An
        # ``llm.*`` span is a leaf, so it needs a parent (taken from the context
        # at creation) and nothing else.
        tracer = get_tracer("fastaiagent.llm.client")
        span = tracer.start_span(f"llm.{self.provider}.{self.model}")
        set_genai_attributes(
            span,
            system=self.provider,
            model=self.model,
            temperature=kwargs.get("temperature", self.temperature),
            max_tokens=kwargs.get("max_tokens", self.max_tokens),
            request_messages=_serialize_for_span([m.to_openai_format() for m in messages]),
            request_tools=_serialize_for_span(tools),
        )
        self._set_prompt_provenance(span)

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        streamed_tool_calls: list[dict[str, Any]] = []
        usage_seen: dict[str, Any] | None = None
        finish_seen = ""
        # The fees a provider-run tool adds (1.91.0, 2D) — a stream reports them
        # on ``ProviderTurn``, just before its ``Usage``.
        tool_fees: dict[str, Any] = {}
        open_calls: dict[str, ToolCallStart] = {}

        started = False
        try:
            for attempt in range(self.max_retries + 1):
                counted = False
                try:
                    async with self._slot():
                        async for event in fn(messages, tools, **kwargs):
                            # The streamed twin of the cost recorded in
                            # ``_acomplete_with_retries``. A ``Usage`` event is
                            # the only place a stream reports its token counts,
                            # so it is where a streamed turn gets priced —
                            # otherwise ``Agent.stream`` would report the trace
                            # id and tokens it gained in 1.67.0 and still hand
                            # back ``cost=0.0``.
                            if isinstance(event, Usage):
                                usage_seen = {
                                    "prompt_tokens": event.prompt_tokens,
                                    "completion_tokens": event.completion_tokens,
                                    # Priced at their own rates (1.91.0, X18).
                                    "cached_tokens": event.cached_tokens,
                                    "cache_write_tokens": event.cache_write_tokens,
                                    "cache_write_1h_tokens": event.cache_write_1h_tokens,
                                    "reasoning_tokens": event.reasoning_tokens,
                                    **tool_fees,
                                }
                                record_run_cost(self.model, usage_seen, provider=self.provider)
                                counted = True
                            elif isinstance(event, ProviderTurn):
                                if event.tool_requests:
                                    tool_fees["tool_requests"] = dict(event.tool_requests)
                                if event.containers:
                                    tool_fees["containers"] = list(event.containers)
                            elif isinstance(event, TextDelta):
                                text_parts.append(event.text)
                            elif isinstance(event, ReasoningDelta):
                                reasoning_parts.append(event.text)
                            elif isinstance(event, ToolCallStart):
                                open_calls[event.call_id] = event
                            elif isinstance(event, ToolCallEnd):
                                open_calls.pop(event.call_id, None)
                                streamed_tool_calls.append(
                                    {
                                        "id": event.call_id,
                                        "name": event.tool_name,
                                        "arguments": event.arguments,
                                    }
                                )
                            elif isinstance(event, StreamDone):
                                finish_seen = event.finish_reason
                                event.unfinished_calls = list(open_calls.values())
                            started = True
                            yield event
                    if not counted:
                        # The server sent no token counts, so what the run spent is
                        # not known, as ``acomplete`` says (1.115.0). Not counted, the
                        # run read as free and every cost limit let it through.
                        record_run_cost(self.model, None, provider=self.provider)
                    return
                except Exception as e:
                    # A retry streams from the top. Once the caller holds part of the
                    # reply it would get that part twice, so then the error is raised,
                    # the rule ``fallbacks`` follow too (1.115.0).
                    if not started and attempt < self.max_retries and self._retryable(e):
                        await asyncio.sleep(self._delay_for(attempt, e))
                        continue
                    raise
        except Exception as e:
            # Any failure, not only a provider error: a refused connection or a
            # malformed chunk failed the call just the same. ERROR, like
            # ``acomplete``'s span gets from ``start_as_current_span`` (1.89.0).
            # ``GeneratorExit`` (consumer stopped early) and ``CancelledError``
            # are BaseException, so neither lands here.
            from fastaiagent.trace.span import mark_span_error

            mark_span_error(span, e)
            raise
        finally:
            # Runs on exhaustion, on an exception, AND when a consumer abandons
            # the generator early (``GeneratorExit`` at the yield) — a streamed
            # span that never ends is worse than none, because it never exports.
            try:
                if usage_seen is not None:
                    set_genai_attributes(
                        span,
                        input_tokens=usage_seen.get("prompt_tokens"),
                        output_tokens=usage_seen.get("completion_tokens"),
                        # A stream reports zeros for counts its provider has not
                        # got; only a real count goes on the span.
                        **{k: v or None for k, v in _usage_span_kwargs(usage_seen).items()},
                    )
                set_genai_attributes(
                    span,
                    response_content="".join(text_parts) or None,
                    response_reasoning="".join(reasoning_parts) or None,
                    response_tool_calls=_serialize_for_span(streamed_tool_calls)
                    if streamed_tool_calls
                    else None,
                    # A streamed span recorded no finish reason (1.89.0), so a
                    # reply cut off at max_tokens looked complete in the trace.
                    finish_reason=finish_seen or None,
                )
                if usage_seen is not None:
                    from fastaiagent._internal.pricing import usage_cost

                    usd, known = usage_cost(
                        self.model, usage_seen, provider=self.provider
                    )
                    if known:
                        set_fastaiagent_attributes(span, **{"cost.total_usd": usd})
            except Exception:  # pragma: no cover — a span must never break a stream
                logger.debug("Could not finalise the streaming LLM span", exc_info=True)
            finally:
                span.end()

    def stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Synchronous streaming — collects stream into a single LLMResponse.

        For true streaming, use ``astream()`` in an async context.
        """

        async def _collect() -> LLMResponse:
            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            reasoning_blocks: list[ReasoningBlock] = []
            tool_calls: list[ToolCall] = []
            usage_data: dict[str, Any] = {}
            # Accumulate tool call args per call_id
            pending_tools: dict[str, dict[str, Any]] = {}
            provider_finish = ""
            turn: ProviderTurn | None = None

            async for event in self.astream(messages, tools=tools, **kwargs):
                if isinstance(event, StreamDone):
                    provider_finish = event.finish_reason
                if isinstance(event, ProviderTurn):
                    turn = event
                if isinstance(event, TextDelta):
                    content_parts.append(event.text)
                elif isinstance(event, ReasoningDelta):
                    reasoning_parts.append(event.text)
                    if event.block is not None:
                        reasoning_blocks.append(event.block)
                elif isinstance(event, ToolCallStart):
                    pending_tools[event.call_id] = {"name": event.tool_name, "args": ""}
                elif isinstance(event, ToolCallEnd):
                    tool_calls.append(
                        ToolCall(
                            id=event.call_id,
                            name=event.tool_name,
                            arguments=event.arguments,
                            signature=event.signature,
                        )
                    )
                    pending_tools.pop(event.call_id, None)
                elif isinstance(event, Usage):
                    usage_data = _usage(
                        event.prompt_tokens,
                        event.completion_tokens,
                        reasoning=event.reasoning_tokens or None,
                        cached=event.cached_tokens or None,
                        cache_write=event.cache_write_tokens or None,
                        cache_write_1h=event.cache_write_1h_tokens or None,
                    )

            content = "".join(content_parts) or None
            # The provider's own reason when it gave one (1.89.0): this was
            # hard-coded, so a truncated reply reported "stop".
            finish = provider_finish or ("tool_calls" if tool_calls else "stop")
            if turn is not None:
                if turn.tool_requests:
                    usage_data["tool_requests"] = dict(turn.tool_requests)
                if turn.containers:
                    usage_data["containers"] = list(turn.containers)
            return LLMResponse(
                content=content,
                tool_calls=tool_calls,
                usage=usage_data,
                model=self.model,
                finish_reason=finish,
                reasoning="".join(reasoning_parts) or None,
                reasoning_blocks=reasoning_blocks,
                provider_tool_calls=list(turn.calls) if turn is not None else [],
                provider_content=turn.content if turn is not None else None,
            )

        return run_sync(_collect())

    # ------------------------------------------------------------------
    # Decisions API (POST /v1/decisions)
    # ------------------------------------------------------------------

    def decide(
        self,
        input: Any,
        questions: Any,
        *,
        safety_identifier: str | None = None,
    ) -> DecisionResult:
        """Synchronous :meth:`adecide`."""
        return run_sync(self.adecide(input, questions, safety_identifier=safety_identifier))

    async def adecide(
        self,
        input: Any,
        questions: Any,
        *,
        safety_identifier: str | None = None,
    ) -> DecisionResult:
        """Ask OpenAI's Decisions API fixed-answer questions about ``input``.

        Args:
            input: The shared evidence — a ``str``, an ``Image``, a list mixing
                ``str`` and ``Image``, or a list of user ``Message`` objects.
            questions: One or more ``Predicate`` / ``Choice`` / ``Score`` (or
                their dict form). Answers come back in the same order.
            safety_identifier: Optional opaque end-user id, passed through.

        Returns:
            A :class:`~fastaiagent.llm.decisions.DecisionResult`. Any single
            answer may be a ``Refusal``; nothing here turns one into a score.

        Raises:
            ValueError: a question that cannot decide anything (no instructions,
                fewer than two options/levels, repeated names).
            LLMError: a provider that does not serve the endpoint, unsupported
                input (PDF, files, non-user messages), or an unreadable reply.
            LLMProviderError: a non-200 from the endpoint (429/5xx are retried
                up to ``max_retries``).

        The client's ``model`` is used as-is; the endpoint serves ``gpt-6-luna``
        today, so build the client with ``LLMClient(model="gpt-6-luna")``.
        """
        from fastaiagent.llm.decisions import (
            build_decision_input,
            normalize_questions,
            summarize_decision_input,
        )
        from fastaiagent.trace.otel import get_tracer
        from fastaiagent.trace.span import set_fastaiagent_attributes, set_genai_attributes

        qs = normalize_questions(questions)
        self._check_decisions_supported()
        body: dict[str, Any] = {
            "model": self.model,
            "input": build_decision_input(input, image_cap_mb=self._decision_image_cap_mb()),
            "questions": [q.to_wire() for q in qs],
        }
        if safety_identifier is not None:
            body["safety_identifier"] = safety_identifier

        from opentelemetry.trace import SpanKind

        tracer = get_tracer("fastaiagent.llm.client")
        # ``llm.<provider>.decisions.<model>`` — provider, then the API, then the
        # model, so it reads right next to chat spans (``llm.openai.gpt-5.1``).
        # CLIENT kind: an outbound model call, per the OTel GenAI conventions.
        with tracer.start_as_current_span(
            decision_span_name(self.provider, self.model), kind=SpanKind.CLIENT
        ) as span:
            # No ``gen_ai.response.content`` here, ever: replay rebuilds a chat
            # response from any span carrying it, and a decision is not one.
            set_genai_attributes(span, system=self.provider, model=self.model)
            # The endpoint is OpenAI's whatever the transport (a gateway shows
            # ``gen_ai.system="custom"``), so the standard provider key says openai.
            stamp_decision_semconv(span, provider="openai", model=self.model)
            set_fastaiagent_attributes(
                span,
                **{
                    "decision.input": summarize_decision_input(input),
                    "decision.questions": _serialize_for_span(body["questions"]),
                },
            )

            recorded = self._pop_recorded_decision(qs)
            if recorded is not None:
                span.set_attribute("replay.mode", "recorded")
                self._stamp_decision(span, recorded)
                return recorded

            return await self._adecide_with_retries(span, body, qs)

    async def _adecide_with_retries(
        self, span: Any, body: dict[str, Any], questions: list[Any]
    ) -> DecisionResult:
        from fastaiagent._internal.pricing import record_decision_cost
        from fastaiagent.llm.decisions import parse_decision
        from fastaiagent.trace.span import set_fastaiagent_attributes

        start = time.monotonic()
        data: dict[str, Any] = {}
        request_id: str | None = None
        for attempt in range(self.max_retries + 1):
            try:
                data, request_id = await self._post_decision(body)
                break
            except LLMProviderError as e:
                if attempt < self.max_retries and self._should_retry(e.status_code):
                    await asyncio.sleep(self._retry_delay(attempt))
                    continue
                raise

        result = parse_decision(data, questions)
        result.latency_ms = int((time.monotonic() - start) * 1000)
        result.request_id = request_id
        if request_id:
            span.set_attribute("gen_ai.response.id", request_id)
        if not result.model:
            result.model = self.model
        # Same run accumulator as completions, so ``AgentResult.cost`` and a
        # ``cost_limit`` rule see decisions too — at the decisions rate.
        cost, known = record_decision_cost(result.model, result.usage)
        if known:
            result.cost_usd = cost
            set_fastaiagent_attributes(span, **{"cost.total_usd": cost})
        self._stamp_decision(span, result)
        return result

    @staticmethod
    def _stamp_decision(span: Any, result: DecisionResult) -> None:
        from fastaiagent.trace.span import set_fastaiagent_attributes, set_genai_attributes

        set_genai_attributes(
            span,
            input_tokens=result.usage.get("input_tokens"),
            output_tokens=result.usage.get("output_tokens"),
        )
        # Response-side standard attributes (OTel GenAI + OpenInference).
        if result.model:
            span.set_attribute("gen_ai.response.model", result.model)
        tokens_in = result.usage.get("input_tokens")
        tokens_out = result.usage.get("output_tokens")
        if tokens_in is not None:
            span.set_attribute("llm.token_count.prompt", tokens_in)
        if tokens_out is not None:
            span.set_attribute("llm.token_count.completion", tokens_out)
        if result.usage.get("total_tokens") is not None:
            span.set_attribute("llm.token_count.total", result.usage["total_tokens"])
        set_fastaiagent_attributes(
            span,
            **{
                "decision.answers": _serialize_for_span(
                    [a.model_dump(mode="json") for a in result.answers]
                ),
                "decision.refusals": len(result.refusals),
            },
        )

    def _pop_recorded_decision(self, questions: list[Any]) -> DecisionResult | None:
        """Serve the next captured decision under determinism="recorded"."""
        queue = _replay_recorded_decisions.get()
        if queue is None:
            return None
        if queue and _decision_matches(queue[0], questions):
            result: DecisionResult = queue.pop(0)
            return result
        why = (
            "ran out of captured decisions"
            if not queue
            else "reached a captured decision that answers different questions"
        )
        if _replay_on_miss.get() == "error":
            from fastaiagent._internal.errors import ReplayError

            raise ReplayError(
                f"determinism='recorded' {why}: the rerun asks decisions the original "
                f"trace did not. Use with_determinism('recorded', on_miss='live') to "
                f"allow live calls."
            )
        logger.warning(
            "determinism='recorded' %s; making a LIVE Decisions API call (billed). "
            "Pass with_determinism('recorded', on_miss='error') to fail instead.",
            why,
        )
        return None

    def _check_decisions_supported(self) -> None:
        if self._openai_client is not None:
            return
        if self.provider == "openai":
            return
        if self.provider == "custom":
            if not self.base_url:
                raise LLMError("decide() with provider='custom' needs a base_url.")
            return
        raise LLMError(
            f"decide() calls OpenAI's Decisions API (POST /v1/decisions), which "
            f"provider {self.provider!r} does not serve. Use "
            f"LLMClient(provider='openai', model='gpt-6-luna'), provider='custom' "
            f"with a base_url that serves /decisions, or pass openai_client=."
        )

    def _decision_image_cap_mb(self) -> float:
        from fastaiagent.multimodal.format import _PROVIDER_IMAGE_LIMIT_MB

        if self.max_image_size_mb is not None:
            return float(self.max_image_size_mb)
        return _PROVIDER_IMAGE_LIMIT_MB["openai"]

    async def _post_decision(self, body: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """POST the request; returns the JSON body and OpenAI's ``x-request-id``."""
        body = whole_text(body)
        if self._openai_client is not None:
            return await self._decide_via_openai_client(body)

        env_var, env_label = self._api_key_env()
        api_key = self.api_key or os.environ.get(env_var, "")
        if not api_key:
            raise LLMProviderError(
                f"No API key for provider '{self.provider}'. "
                f"Set the api_key parameter or the {env_label} environment variable."
            )
        headers = RedactedHeaders(
            {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        )
        url = f"{self.base_url.rstrip('/')}/decisions"
        async with self._new_async_client() as client:
            resp = await client.post(url, json=body, headers=headers)
        if resp.status_code != 200:
            raise self._provider_error(
                f"OpenAI Decisions API error {resp.status_code}",
                resp.text,
                resp.status_code,
                resp.headers,
            )
        try:
            data: dict[str, Any] = resp.json()
        except ValueError as e:
            raise self._provider_error(
                "OpenAI Decisions API returned non-JSON",
                resp.text[:300],
                resp.status_code,
                resp.headers,
            ) from e
        return data, resp.headers.get("x-request-id")

    async def _decide_via_openai_client(
        self, body: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        """POST /decisions through the injected openai SDK client.

        ``client.decisions.create`` exists from openai 3.26. Older clients (the
        1.x/2.x most installs pin) still have the generic ``client.post``, which
        reuses the client's base_url, auth (incl. Azure AD) and http_client — so
        an injected client works without upgrading openai.
        """
        client = self._openai_client
        resource = getattr(client, "decisions", None)

        try:
            if self._openai_client_is_async:
                if resource is not None:
                    raw = await resource.create(**body)
                else:
                    import httpx

                    raw = await client.post("/decisions", cast_to=httpx.Response, body=body)
            else:

                def _call() -> Any:
                    if resource is not None:
                        return resource.create(**body)
                    import httpx

                    return client.post("/decisions", cast_to=httpx.Response, body=body)

                raw = await asyncio.to_thread(_call)
        except Exception as e:
            status = getattr(e, "status_code", None)
            if isinstance(status, int):
                # Wrapped so the retry loop and callers see one error type.
                raise self._provider_error(
                    f"OpenAI Decisions API error {status}", str(e), status
                ) from e
            raise

        if hasattr(raw, "model_dump"):
            # openai SDK models carry the request id as ``_request_id``.
            dumped: dict[str, Any] = raw.model_dump()
            return dumped, getattr(raw, "_request_id", None)
        parsed: dict[str, Any] = self._json_body(raw, "OpenAI Decisions API")
        return parsed, raw.headers.get("x-request-id")

    def _get_provider_fn(self) -> Any:
        if self.api == "responses":
            return self._call_openai_responses
        providers = {
            "openai": self._call_openai,
            "anthropic": self._call_anthropic,
            "ollama": self._call_ollama,
            "azure": self._call_openai,  # Azure uses OpenAI-compatible API
            "bedrock": self._call_bedrock,
            "custom": self._call_openai,  # Custom endpoints are OpenAI-compatible
        }
        fn = providers.get(self.provider)
        if fn is not None:
            return fn

        # Preset registry — Gemini takes the native wire, everything else
        # rides the OpenAI-compatible body builder with the preset's
        # base_url + api_key already resolved on this client.
        if self._preset is not None:
            if self._preset.wire == "openai_compat":
                return self._call_openai
            if self._preset.wire == "native_gemini":
                from fastaiagent.llm.providers.gemini import acomplete_gemini

                async def _gemini_call(
                    messages: list[Message],
                    tools: list[dict[str, Any]] | None = None,
                    **kwargs: Any,
                ) -> LLMResponse:
                    return await acomplete_gemini(self, messages, tools, **kwargs)

                return _gemini_call

        from fastaiagent.llm.providers import list_provider_keys

        supported = ", ".join(list_provider_keys())
        raise LLMError(
            f"Unsupported provider '{self.provider}'. "
            f"Supported providers: {supported}.\n"
            f"Example: LLMClient(provider='openai', model='gpt-4o')\n"
            f"Or register a custom preset via "
            f"fastaiagent.llm.providers.register_provider()."
        )

    def _split_multimodal_tool_messages_for_openai(self, messages: list[Message]) -> list[Message]:
        """Split tool messages with multimodal content into (tool, user) pairs.

        OpenAI's chat-completions API rejects ``image_url`` blocks inside
        tool-result messages — only user messages may carry images. When a
        tool returns an :class:`Image` or :class:`PDF` (in vision mode),
        the executor records a ``ToolMessage`` whose content is a
        ``list[ContentPart]``. For OpenAI we split that into:

        * a tool message with the textual summary only (satisfies the API)
        * a synthetic user message with the multimodal content prefixed by
          a short label (``"Here is the result of <tool>:"``)

        Anthropic and Bedrock accept images directly inside tool-result
        blocks, so this rewrite is OpenAI-only.
        """
        out: list[Message] = []
        for m in messages:
            if (
                m.role != MessageRole.tool
                or not m.has_multimodal_content()
                or not isinstance(m.content, list)
            ):
                out.append(m)
                continue
            text_parts = [p for p in m.content if isinstance(p, str)]
            media_parts = [p for p in m.content if not isinstance(p, str)]
            summary = "\n".join(text_parts) if text_parts else "[tool returned multimodal content]"
            out.append(
                Message(
                    role=MessageRole.tool,
                    content=summary,
                    tool_call_id=m.tool_call_id,
                )
            )
            user_parts: list[Any] = ["Here is the multimodal result from the previous tool call:"]
            user_parts.extend(media_parts)
            out.append(Message(role=MessageRole.user, content=user_parts))
        return out

    def _build_openai_body(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Build the OpenAI-compatible API request body and headers.

        Returns (body, headers) tuple. Used by both _call_openai and
        _stream_openai to avoid duplicating message preparation, parameter
        building, and header construction logic.
        """
        from fastaiagent.llm.provider_tools import refuse_provider_tools

        refuse_provider_tools(
            tools,
            "Chat Completions (use api='responses')"
            if self.provider in _RESPONSES_PROVIDERS
            else f"provider {self.provider!r}",
        )
        prepared = self._split_multimodal_tool_messages_for_openai(messages)
        # All OpenAI-compatible providers share this wire format, but the
        # multimodal formatter needs the *real* provider to resolve pdf_mode:
        # ``azure``/``custom`` deployments carry arbitrary model names that the
        # native-PDF prefix registry can't match, so an explicit
        # ``pdf_mode="native"`` must be honored via the formatter's escape hatch
        # rather than silently downgraded to vision. Third-party presets (groq,
        # openrouter, ...) aren't known to the formatter, so normalize those to
        # ``openai``.
        fmt_provider = self.provider if self.provider in ("openai", "azure", "custom") else "openai"
        msg_dicts = [
            m.to_provider_dict(fmt_provider, **self._provider_dict_kwargs()) for m in prepared
        ]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": msg_dicts,
        }
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        if tools:
            body["tools"] = tools
            tool_choice = self._requested_tool_choice(tools, kwargs)
            if tool_choice is not None:
                body["tool_choice"] = tool_choice
        temperature = kwargs.get("temperature", self.temperature)
        if temperature is not None:
            body["temperature"] = temperature
        # OpenAI proper uses max_completion_tokens for newer models. The
        # ``custom`` path and any third-party preset (Groq, OpenRouter,
        # DeepSeek, Mistral, ...) sit behind classic Chat Completions APIs
        # that still accept ``max_tokens`` — using the new field there
        # would 400.
        max_tok = kwargs.get("max_tokens", self.max_tokens)
        if max_tok is not None:
            if self.provider == "custom" or self._preset is not None:
                body["max_tokens"] = max_tok
            else:
                body["max_completion_tokens"] = max_tok
        # Structured output — fall back to system-prompt augmentation when
        # the preset declares no native ``response_format`` support.
        response_format = kwargs.get("response_format")
        if response_format is not None:
            rf_caps = self._capability("response_format", "native")
            # A preset that refuses JSON mode beside tools (Groq: HTTP 400 "json
            # mode cannot be combined with tool/function calling") gets the
            # schema in the prompt on tool turns, as Gemini does (1.93.0).
            refuses_with_tools = bool(tools) and not self._capability(
                "response_format_with_tools", True
            )
            if rf_caps in (False, "none") or refuses_with_tools:
                # Augment the system message instead. The body builder has
                # already rendered messages, so we patch the first system
                # entry in-place (or insert one) with the augmented text.
                augmented = _augment_system_for_response_format(
                    "", response_format, with_tools=bool(tools)
                )
                _inject_system_text(body, augmented)
            else:
                body["response_format"] = response_format
        # Additional parameters
        top_p = kwargs.get("top_p", self.top_p)
        if top_p is not None:
            body["top_p"] = top_p
        stop = kwargs.get("stop", self.stop)
        if stop is not None:
            body["stop"] = stop
        seed = kwargs.get("seed", self.seed)
        if seed is not None:
            body["seed"] = seed
        freq_pen = kwargs.get("frequency_penalty", self.frequency_penalty)
        if freq_pen is not None:
            body["frequency_penalty"] = freq_pen
        pres_pen = kwargs.get("presence_penalty", self.presence_penalty)
        if pres_pen is not None:
            body["presence_penalty"] = pres_pen
        ptc = kwargs.get("parallel_tool_calls", self.parallel_tool_calls)
        if ptc is not None and tools:
            # Drop silently when the preset declares no parallel-tool-call
            # support — including the field would 400 on those providers.
            if not (
                self._preset is not None and not self._preset.cap("parallel_tool_calls", False)
            ):
                body["parallel_tool_calls"] = ptc
        # Reasoning (1.91.0, 2A): the level as given — which levels a model takes
        # varies, and the provider names them in its 400.
        reasoning = self._reasoning(kwargs)
        if reasoning is not None:
            body["reasoning_effort"] = reasoning

        headers = self._openai_auth(body, kwargs)
        return whole_text(body), headers

    def _openai_auth(self, body: dict[str, Any], kwargs: dict[str, Any]) -> dict[str, str]:
        """Headers for an OpenAI-compatible request, with the pass-through options
        merged into ``body`` — shared by Chat Completions and Responses."""
        # When delegating to an injected OpenAI-SDK client, auth (and headers)
        # are owned by that client — fastaiagent neither needs nor sends its own
        # API key. This is what makes keyless flows (Azure AD / managed identity
        # via ``azure_ad_token_provider``) work. Only ``body`` is used on that
        # path; the returned headers are ignored.
        if self._openai_client is not None:
            # The OpenAI SDK takes pass-through options as its own
            # ``extra_body`` / ``extra_headers`` arguments (1.91.0, 2K).
            extra_body, extra_headers = self._extras(kwargs)
            if extra_body:
                body["extra_body"] = extra_body
            if extra_headers:
                body["extra_headers"] = extra_headers
            return {"Content-Type": "application/json"}

        env_var, env_label = self._api_key_env()
        api_key = self.api_key or os.environ.get(env_var, "")
        if not api_key:
            raise LLMProviderError(
                f"No API key for provider '{self.provider}'. "
                f"Set the api_key parameter or the {env_label} environment variable.\n"
                f"Example: LLMClient(provider='{self.provider}', "
                f"model='{self.model}', api_key='...')"
            )
        # A mapping whose repr hides the key (1.111.0): the frames that raise on a
        # failed call hold it, and tracebacks print frame variables.
        headers = RedactedHeaders(
            {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        )
        self._apply_extras(body, headers, kwargs)

        return headers

    def _credential_values(self) -> list[str]:
        """Every credential this client could have sent: its own key, plus the
        provider keys in the environment (the env var it fell back to among them)."""
        from fastaiagent._internal.scrub import known_credential_values

        values = known_credential_values()
        if self.api_key:
            values.insert(0, self.api_key)
        return values

    def _json_body(self, resp: Any, api: str) -> Any:
        """``resp.json()``, or an :class:`LLMProviderError` when it is not a JSON object.

        A 200 with an HTML page (a proxy, a wrong ``base_url``) raised a bare
        ``JSONDecodeError`` that escaped ``except LLMError`` (1.95.0).
        """
        try:
            body = resp.json()
        except ValueError as e:
            raise self._provider_error(
                f"{api} returned a body that is not JSON (HTTP {resp.status_code})",
                resp.text[:300],
                resp.status_code,
                resp.headers,
            ) from e
        if not isinstance(body, dict):
            self._no_answer(body, api)
        return body

    def _json_chunk(self, payload: str, api: str) -> Any:
        """One streamed chunk as JSON; the same error as :meth:`_json_body` if not,
        and the provider's own error if the chunk reports one."""
        try:
            chunk = _json.loads(payload)
        except ValueError as e:
            raise self._provider_error(
                f"{api} streamed a chunk that is not JSON (HTTP 200)", payload[:300], 200
            ) from e
        if not isinstance(chunk, dict):
            self._no_answer(chunk, f"{api} stream")
        self._raise_reply_error(chunk, f"{api} stream")
        return chunk

    def _raise_reply_error(self, reply: Any, api: str) -> None:
        """Raise the error a provider sent inside a reply that began with HTTP 200.

        It was skipped, so the run ended as completed with half an answer or none, and
        a tool call cut off halfway ran with its default values (1.115.0).
        """
        if error := isinstance(reply, dict) and reply.get("error"):
            said = {k: v for k, v in reply.items() if v is not None and k != "choices"}
            raise self._provider_error(
                f"{api} error", _json.dumps(said), _reply_error_status(error)
            )

    def _no_answer(self, sent: Any, api: str) -> NoReturn:
        """Raise for an HTTP 200 that holds no answer: the provider's own error if it
        sent one, else what it did send (1.115.0)."""
        if isinstance(sent, str):
            try:
                sent = _json.loads(sent)
            except ValueError:
                pass
        self._raise_reply_error(sent, api)
        text = sent if isinstance(sent, str) else _json.dumps(sent)
        raise self._provider_error(
            f"{api} sent no readable answer (HTTP 200)", text[:300] or "nothing", 200
        )

    def _check_reply(self, reply: dict[str, Any], api: str, *answer: str) -> None:
        """Raise unless ``reply`` has one of the ``answer`` keys and reports no error."""
        self._raise_reply_error(reply, api)
        if all(reply.get(key) is None for key in answer):
            self._no_answer(reply, api)

    async def _sse_lines(self, resp: Any, api: str) -> AsyncGenerator[str, None]:
        """The lines of a streamed reply up to ``[DONE]``; an error if it is no stream.

        A server may answer a streamed call with HTTP 200 and one JSON body, its error
        for example. No line of that is an event, so the run completed with '' (1.115.0).
        """
        body: list[str] | None = []
        async for line in resp.aiter_lines():
            if line.startswith("data:"):
                body = None
                payload = line[5:].strip()
                if payload == "[DONE]":
                    return
                if not payload:
                    continue
                line = f"data: {payload}"  # the space is optional in SSE
            elif body is not None:
                body.append(line)
            yield line
        if body is not None:
            self._no_answer("\n".join(body).strip(), f"{api} stream")

    def _provider_error(
        self,
        prefix: str,
        body: str,
        status: int | None,
        headers: Any = None,
    ) -> LLMProviderError:
        """An :class:`LLMProviderError` for a failed provider call, scrubbed (1.89.0).

        A provider may echo the rejected key in its error body (OpenAI does:
        ``"Incorrect API key provided: sk-…"``), and this message is copied into
        span events, status descriptions, logs and the plane's ``trace.error``.
        So it is cleaned here, where it is built, and every channel downstream
        gets it already clean. The message keeps its ``"{prefix}: {body}"`` shape.
        """
        from fastaiagent._internal.scrub import scrub_secrets

        clean = scrub_secrets(body or "", self._credential_values())
        message, code, request_id = _parse_provider_error_body(clean)
        if self.api == "chat" and "/v1/responses" in clean:
            # OpenAI serves some models' tool calling only on the Responses API
            # and says so; say how to get there from here (1.91.0, 2C).
            clean += " — with fastaiagent: LLMClient(provider='openai', api='responses')"
        if request_id is None and headers is not None:
            try:
                request_id = headers.get("x-request-id") or headers.get("request-id")
            except Exception:  # pragma: no cover — headers of an unexpected type
                request_id = None
        if status == 429:
            # 1.91.0: a rate limit says so, with the wait the provider asked for.
            return LLMRateLimitError(
                f"{prefix}: {clean}",
                retry_after=_retry_after_seconds(headers),
                provider=self.provider,
                provider_message=message,
                provider_code=code,
                request_id=request_id,
            )
        return LLMProviderError(
            f"{prefix}: {clean}",
            status_code=status,
            provider=self.provider,
            provider_message=message,
            provider_code=code,
            request_id=request_id,
        )

    def _api_key_env(self) -> tuple[str, str]:
        """Return (env_var, label) for API key resolution.

        Built-in OpenAI/Azure/Custom share ``OPENAI_API_KEY``. Preset
        providers each declare their own env var (``GROQ_API_KEY``,
        ``OPENROUTER_API_KEY``, ...). The label is what we surface in
        error messages.
        """
        if self._preset is not None:
            return self._preset.env_var, self._preset.env_var
        return "OPENAI_API_KEY", "OPENAI_API_KEY"

    async def _call_openai(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        """Call OpenAI-compatible endpoint."""
        body, headers = self._build_openai_body(messages, tools, **kwargs)

        # Delegate to an injected OpenAI-SDK client when provided (e.g. a
        # pre-built ``AzureOpenAI`` that already handles the classic deployments
        # URL, ``api_version``, and Azure AD token refresh).
        if self._openai_client is not None:
            resp = await self._create_via_openai_client(body)
            return self._parse_openai_response(resp.model_dump())

        url = f"{self.base_url.rstrip('/')}/chat/completions"
        async with self._new_async_client() as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code != 200:
                raise self._provider_error(
                    f"{self._wire_name()} API error {resp.status_code}",
                    resp.text,
                    resp.status_code,
                    resp.headers,
                )
            data = self._json_body(resp, f"{self._wire_name()} API")

        return self._parse_openai_response(data)

    def _parse_openai_response(self, data: dict[str, Any]) -> LLMResponse:
        """Parse OpenAI-compatible response into LLMResponse."""
        api = f"{self._wire_name()} API"
        self._check_reply(data, api, "choices")
        if not data["choices"]:
            self._no_answer(data, api)
        choice = data["choices"][0]
        # OpenRouter puts an error that came after some text here, beside that text.
        self._raise_reply_error({"id": data.get("id"), "error": choice.get("error")}, api)
        msg = choice.get("message") or {}

        tool_calls = []
        unreadable: UnfinishedToolCallError | None = None
        if raw_tc := msg.get("tool_calls"):
            for tc in raw_tc:
                func = tc.get("function", {})
                call = ToolCall(id=tc["id"], name=func["name"])
                finish = choice.get("finish_reason") if tc is raw_tc[-1] else None
                try:
                    call.arguments = _call_arguments(
                        func.get("arguments", "{}"), call.name, finish
                    )
                except UnfinishedToolCallError as e:
                    call._unfinished = unreadable = e
                tool_calls.append(call)

        response = LLMResponse(
            content=msg.get("content"),
            tool_calls=tool_calls,
            usage=_openai_usage(data.get("usage")),
            model=data.get("model", self.model),
            finish_reason=choice.get("finish_reason", ""),
            reasoning=_openai_reasoning_text(msg),
        )
        response._unreadable = unreadable
        return response

    # ------------------------------------------------------------------
    # Responses API (POST /v1/responses) — api="responses" (1.91.0, 2C)
    # ------------------------------------------------------------------

    def _responses_request(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        *,
        stream: bool,
        kwargs: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        from fastaiagent.llm.responses import build_body

        body = build_body(self, messages, tools, stream=stream, kwargs=kwargs)
        headers = self._openai_auth(body, kwargs)
        return whole_text(body), headers

    async def _responses_via_openai_client(self, body: dict[str, Any]) -> Any:
        """``responses.create`` on the injected OpenAI-SDK client; an HTTP error
        becomes an :class:`LLMProviderError` so retries and fallbacks see it."""
        client = self._openai_client
        try:
            if self._openai_client_is_async:
                return await client.responses.create(**body)
            return await asyncio.to_thread(lambda: client.responses.create(**body))
        except Exception as e:
            status = getattr(e, "status_code", None)
            if isinstance(status, int):
                raise self._provider_error(
                    f"OpenAI Responses API error {status}", str(e), status
                ) from e
            raise

    async def _call_openai_responses(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        """One non-streamed Responses API call."""
        from fastaiagent.llm.responses import parse

        body, headers = self._responses_request(messages, tools, stream=False, kwargs=kwargs)
        if self._openai_client is not None:
            raw = await self._responses_via_openai_client(body)
            return parse(self, raw.model_dump() if hasattr(raw, "model_dump") else dict(raw))
        url = f"{self.base_url.rstrip('/')}/responses"
        async with self._new_async_client() as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code != 200:
                raise self._provider_error(
                    f"OpenAI Responses API error {resp.status_code}",
                    resp.text,
                    resp.status_code,
                    resp.headers,
                )
            data = self._json_body(resp, "OpenAI Responses API")
        return parse(self, data)

    async def _responses_sse(
        self, body: dict[str, Any], headers: dict[str, str]
    ) -> AsyncGenerator[dict[str, Any], None]:
        """The Responses SSE events, as dicts, from either transport."""
        if self._openai_client is not None:
            stream = await self._responses_via_openai_client(body)
            if self._openai_client_is_async:
                async for event in stream:
                    yield event.model_dump()
                return
            sentinel = object()
            iterator = iter(stream)
            while True:
                event = await asyncio.to_thread(next, iterator, sentinel)
                if event is sentinel:
                    break
                yield event.model_dump()
            return
        url = f"{self.base_url.rstrip('/')}/responses"
        async with self._new_async_client() as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                if resp.status_code != 200:
                    body_text = await resp.aread()
                    raise self._provider_error(
                        f"OpenAI Responses API error {resp.status_code}",
                        body_text.decode(errors="replace"),
                        resp.status_code,
                        resp.headers,
                    )
                async for line in self._sse_lines(resp, "OpenAI Responses API"):
                    if line.startswith("data: "):
                        yield self._json_chunk(line[6:], "OpenAI Responses API")

    async def _stream_openai_responses(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        """One streamed Responses API call."""
        from fastaiagent.llm.responses import stream_events

        body, headers = self._responses_request(messages, tools, stream=True, kwargs=kwargs)
        async for event in stream_events(self, self._responses_sse(body, headers)):
            yield event

    def _build_anthropic_body(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        stream: bool = False,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Build the Anthropic API request body and headers.

        Returns (body, headers) tuple. Used by both _call_anthropic and
        _stream_anthropic to avoid duplicating the message conversion,
        system prompt extraction, tool format conversion, and parameter
        building logic.
        """
        # Extract system messages — Anthropic uses a separate 'system' field
        # Convert OpenAI message format to Anthropic format:
        #   - system messages → separate 'system' field
        #   - assistant messages with tool_calls → content blocks with type: tool_use
        #   - tool messages → user messages with content blocks type: tool_result
        system_parts: list[str] = []
        filtered_msgs: list[dict[str, Any]] = []
        for m in messages:
            verbatim = m.content_for("anthropic") if m.role == MessageRole.assistant else None
            if m.role == MessageRole.system:
                system_parts.append(_coerce_system_content_to_text(m.content))
            elif verbatim is not None:
                # A turn in which a server tool ran goes back exactly as it came
                # (1.91.0, 2D): a search requested beside a client tool runs only
                # once its ``server_tool_use`` block is sent back.
                filtered_msgs.append({"role": "assistant", "content": verbatim})
            elif m.role == MessageRole.assistant and m.tool_calls:
                # Claude's thinking goes back first, unchanged, while the tool-use
                # turn is in progress — the API requires it (1.91.0, X17).
                content: list[dict[str, Any]] = list(m.reasoning_for("anthropic"))
                if m.content:
                    content.append({"type": "text", "text": m.content})
                for tc in m.tool_calls:
                    content.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                filtered_msgs.append({"role": "assistant", "content": content})
            elif m.role == MessageRole.tool:
                filtered_msgs.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": m.tool_call_id,
                                "content": _anthropic_tool_result_content(m.content),
                            }
                        ],
                    }
                )
            else:
                filtered_msgs.append(
                    m.to_provider_dict("anthropic", **self._provider_dict_kwargs())
                )

        system_text = "\n\n".join(system_parts) if system_parts else None

        # Structured output: the schema in the system prompt, or — with
        # ``output_mode="native"`` (1.91.0, 2G) — Anthropic's own
        # ``output_config.format``, set below.
        response_format = kwargs.get("response_format")
        native_schema = _native_json_schema(response_format, kwargs)
        if response_format is not None and native_schema is None:
            system_text = _augment_system_for_response_format(system_text, response_format)

        body: dict[str, Any] = {
            "model": self.model,
            "messages": filtered_msgs,
            # Anthropic requires max_tokens. Unset, it is the model's own maximum
            # (1.91.0, 2F) — 4096 cut long answers short on models that take 64k+.
            "max_tokens": kwargs.get("max_tokens", self.max_tokens) or self._default_max_tokens(),
        }
        if stream:
            body["stream"] = True
        if system_text:
            body["system"] = system_text
        temperature = kwargs.get("temperature", self.temperature)
        if temperature is not None:
            body["temperature"] = temperature
        # Additional parameters (Anthropic supports top_p and stop_sequences)
        top_p = kwargs.get("top_p", self.top_p)
        if top_p is not None:
            body["top_p"] = top_p
        stop = kwargs.get("stop", self.stop)
        if stop is not None:
            body["stop_sequences"] = [stop] if isinstance(stop, str) else stop
        # Reasoning and prompt caching (1.91.0, 2A + 2B). The automatic top-level
        # ``cache_control`` puts one breakpoint on the last cacheable block and
        # moves it forward as the conversation grows.
        body.update(self._anthropic_reasoning_fields(kwargs, body["max_tokens"]))
        if native_schema is not None:
            from fastaiagent.llm.structured import anthropic_schema

            body["output_config"] = {
                **body.get("output_config", {}),
                "format": {"type": "json_schema", "schema": anthropic_schema(native_schema)},
            }
        cache = self._cache(kwargs)
        if cache is not None:
            body["cache_control"] = (
                {"type": "ephemeral", "ttl": "1h"} if cache == "1h" else {"type": "ephemeral"}
            )

        # Convert tools from OpenAI format to Anthropic format; a provider-run
        # tool becomes Anthropic's server tool (1.91.0, 2D).
        if tools:
            from fastaiagent.llm.provider_tools import anthropic_tool, split_tools

            functions, specs = split_tools(tools)
            anthropic_tools = []
            for t in functions:
                func = t.get("function", t)
                anthropic_tools.append(
                    {
                        "name": func["name"],
                        "description": func.get("description", ""),
                        "input_schema": func.get(
                            "parameters", {"type": "object", "properties": {}}
                        ),
                    }
                )
            anthropic_tools.extend(anthropic_tool(s) for s in specs)
            body["tools"] = anthropic_tools
            tool_choice = self._requested_tool_choice(tools, kwargs)
            if tool_choice is not None:
                body["tool_choice"] = {"required": {"type": "any"}, "none": {"type": "none"}}[
                    tool_choice
                ]

        # The key is never a variable of this frame (1.111.0): it takes **kwargs, so
        # pytest's traceback shows its first variables besides its arguments.
        headers = RedactedHeaders(
            {
                "Content-Type": "application/json",
                "x-api-key": self._anthropic_api_key(),
                "anthropic-version": "2023-06-01",
            }
        )
        self._apply_extras(body, headers, kwargs)

        return whole_text(body), headers

    def _anthropic_api_key(self) -> str:
        api_key = self.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not api_key:
            raise LLMProviderError(
                f"No API key for provider 'anthropic'. "
                f"Set the api_key parameter or the ANTHROPIC_API_KEY environment variable.\n"
                f"Example: LLMClient(provider='anthropic', "
                f"model='{self.model}', api_key='sk-ant-...')"
            )
        return api_key

    async def _call_anthropic(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        """Call Anthropic Messages API."""
        body, headers = self._build_anthropic_body(messages, tools, **kwargs)
        response_format = kwargs.get("response_format")

        url = f"{self.base_url.rstrip('/')}/messages"
        async with self._new_async_client() as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code != 200:
                raise self._provider_error(
                    f"Anthropic API error {resp.status_code}",
                    resp.text,
                    resp.status_code,
                    resp.headers,
                )
            data = self._json_body(resp, "Anthropic API")
        self._check_reply(data, "Anthropic API", "content")

        # Parse Anthropic response
        content_text = ""
        tool_calls = []
        reasoning_text = ""
        reasoning_blocks: list[ReasoningBlock] = []
        for block in data.get("content", []):
            if block.get("type") == "text":
                content_text += block.get("text", "")
            elif block.get("type") in ("thinking", "redacted_thinking"):
                reasoning_text += block.get("thinking", "")
                reasoning_blocks.append(ReasoningBlock(provider="anthropic", data=dict(block)))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=block["id"],
                        name=block["name"],
                        arguments=block.get("input", {}),
                    )
                )

        # Strip markdown code fences if response_format was requested
        if content_text and response_format is not None:
            rf_type = (
                response_format.get("type", "text") if isinstance(response_format, dict) else "text"
            )
            if rf_type in ("json_object", "json_schema"):
                content_text = _strip_code_fences(content_text)

        # Normalize usage — the cache added back into the prompt (1.91.0).
        usage = _anthropic_usage(data.get("usage"))
        from fastaiagent.llm.provider_tools import parse_anthropic

        report = parse_anthropic(data.get("content") or [], data.get("usage"), messages)
        report.apply_to_usage(usage)

        # Normalize finish reason
        stop_reason = data.get("stop_reason", "")
        finish_reason = {
            "end_turn": "stop",
            "tool_use": "tool_calls",
        }.get(stop_reason, stop_reason)

        # Cut off inside the last call: only the finished arguments are there (1.115.0).
        if tool_calls and is_truncated(finish_reason):
            if data["content"][-1].get("type") == "tool_use":
                last = tool_calls[-1]
                last._unfinished = unfinished_call_error(last.name, finish_reason)

        return LLMResponse(
            content=content_text or None,
            tool_calls=tool_calls,
            usage=usage,
            model=data.get("model", self.model),
            finish_reason=finish_reason,
            reasoning=reasoning_text or None,
            reasoning_blocks=reasoning_blocks,
            provider_tool_calls=report.calls,
            provider_content=report.content,
        )

    async def _call_ollama(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        """Call Ollama API."""
        from fastaiagent.llm.provider_tools import refuse_provider_tools

        refuse_provider_tools(tools, "Ollama")
        msg_dicts = [m.to_provider_dict("ollama", **self._provider_dict_kwargs()) for m in messages]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": msg_dicts,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            # Ollama's /api/chat has no tool_choice: this warns and sends nothing.
            self._requested_tool_choice(tools, kwargs)

        options: dict[str, Any] = {}
        temperature = kwargs.get("temperature", self.temperature)
        if temperature is not None:
            options["temperature"] = temperature
        max_tok = kwargs.get("max_tokens", self.max_tokens)
        if max_tok is not None:
            options["num_predict"] = max_tok
        # Additional parameters
        top_p = kwargs.get("top_p", self.top_p)
        if top_p is not None:
            options["top_p"] = top_p
        stop = kwargs.get("stop", self.stop)
        if stop is not None:
            options["stop"] = [stop] if isinstance(stop, str) else stop
        seed = kwargs.get("seed", self.seed)
        if seed is not None:
            options["seed"] = seed
        freq_pen = kwargs.get("frequency_penalty", self.frequency_penalty)
        if freq_pen is not None:
            options["frequency_penalty"] = freq_pen
        pres_pen = kwargs.get("presence_penalty", self.presence_penalty)
        if pres_pen is not None:
            options["presence_penalty"] = pres_pen
        if options:
            body["options"] = options
        _apply_ollama_format(body, tools, kwargs.get("response_format"))

        self._apply_ollama_think(body, kwargs)
        url = f"{self.base_url.rstrip('/')}/api/chat"
        ollama_headers: dict[str, str] = {}
        self._apply_extras(body, ollama_headers, kwargs)
        async with self._new_async_client() as client:
            resp = await client.post(url, json=whole_text(body), headers=ollama_headers or None)
            if resp.status_code != 200:
                raise self._provider_error(
                    f"Ollama API error {resp.status_code}",
                    resp.text,
                    resp.status_code,
                    resp.headers,
                )
            data = self._json_body(resp, "Ollama API")
        self._check_reply(data, "Ollama API", "message")

        msg = data.get("message", {})
        tool_calls = [
            ToolCall(id=call_id, name=name, arguments=args)
            for call_id, name, args in _ollama_tool_calls(msg, 0)
        ]

        usage = {
            "prompt_tokens": data.get("prompt_eval_count", 0),
            "completion_tokens": data.get("eval_count", 0),
            "total_tokens": (data.get("prompt_eval_count", 0) + data.get("eval_count", 0)),
        }

        finish_reason = "tool_calls" if tool_calls else "stop"

        return LLMResponse(
            content=msg.get("content"),
            tool_calls=tool_calls,
            usage=usage,
            model=self.model,
            finish_reason=finish_reason,
            reasoning=msg.get("thinking") or None,
        )

    def _apply_ollama_think(self, body: dict[str, Any], kwargs: dict[str, Any]) -> None:
        """Ollama's ``think`` for this call's reasoning level (1.91.0)."""
        from fastaiagent.llm.reasoning import ollama_think

        level = self._reasoning(kwargs)
        if level is not None:
            body["think"] = ollama_think(self.model, level)

    def _bedrock_converse_body(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """The Converse request (minus ``inferenceConfig``) for ``messages`` (1.90.0).

        Converse takes lists of content blocks, not strings, and strictly
        alternating ``user`` / ``assistant`` turns. Until 1.90.0 messages went in
        the OpenAI shape — which boto3 refused before sending, even for "hi" — and
        ``tools`` were never sent.

        * system messages → ``system`` text blocks;
        * text → ``{"text": ...}``; multimodal content keeps the Bedrock blocks
          ``to_provider_dict("bedrock")`` already builds;
        * an assistant's tool calls → ``toolUse`` blocks after its text;
        * a tool result → a ``toolResult`` block in a **user** turn;
        * neighbours with the same role are merged into one turn (a run of tool
          results answering one assistant message becomes one user turn).
        """
        from fastaiagent.llm.provider_tools import refuse_provider_tools

        refuse_provider_tools(tools, "Bedrock Converse")
        system: list[dict[str, Any]] = []
        turns: list[dict[str, Any]] = []

        def _add(role: str, blocks: list[dict[str, Any]]) -> None:
            if not blocks:
                return
            if turns and turns[-1]["role"] == role:
                turns[-1]["content"].extend(blocks)
            else:
                turns.append({"role": role, "content": list(blocks)})

        for m in messages:
            role = m.role.value
            if m.has_multimodal_content():
                blocks = list(
                    m.to_provider_dict("bedrock", **self._provider_dict_kwargs()).get("content")
                    or []
                )
            else:
                blocks = [{"text": m.content}] if m.content else []
            if role == "system":
                system.extend(b for b in blocks if "text" in b)
            elif role == "tool":
                result = blocks or [{"text": ""}]
                _add(
                    "user",
                    [{"toolResult": {"toolUseId": m.tool_call_id or "", "content": result}}],
                )
            elif role == "assistant":
                calls = [
                    {"toolUse": {"toolUseId": tc.id, "name": tc.name, "input": tc.arguments}}
                    for tc in (m.tool_calls or [])
                ]
                # The model's reasoning goes back ahead of its calls (1.91.0).
                thinking = [_bedrock_reasoning_out(b) for b in m.reasoning_for("bedrock")]
                _add("assistant", [*(thinking if calls else []), *blocks, *calls])
            else:
                _add("user", blocks)

        # Structured output (1.91.0): ``outputConfig.textFormat`` for
        # ``output_mode="native"``, else the schema in the system prompt — before
        # 1.91.0 Bedrock sent neither, so a structured agent got no schema (X21).
        response_format = kwargs.get("response_format")
        native_schema = _native_json_schema(response_format, kwargs)
        if response_format is not None and native_schema is None:
            instruction = _augment_system_for_response_format("", response_format).strip()
            if instruction:
                system.append({"text": instruction})

        cache = self._cache(kwargs)
        point: dict[str, Any] = {"type": "default"}
        if cache == "1h":
            point["ttl"] = "1h"
        body: dict[str, Any] = {"messages": turns}
        if native_schema is not None:
            name = (response_format or {}).get("json_schema", {}).get("name") or "response"
            body["outputConfig"] = {
                "textFormat": {
                    "type": "json_schema",
                    "structure": {
                        "jsonSchema": {"schema": _json.dumps(native_schema), "name": name}
                    },
                }
            }
        if system:
            body["system"] = system
            if cache is not None:
                body["system"] = [*system, {"cachePoint": dict(point)}]
        if cache is not None and turns:
            # A breakpoint on the last turn caches the conversation so far.
            turns[-1]["content"].append({"cachePoint": dict(point)})
        if tools:
            specs = []
            for t in tools:
                func = t.get("function", t)
                specs.append(
                    {
                        "toolSpec": {
                            "name": func["name"],
                            "description": func.get("description") or func["name"],
                            "inputSchema": {
                                "json": func.get("parameters")
                                or {"type": "object", "properties": {}}
                            },
                        }
                    }
                )
            if cache is not None:
                specs.append({"cachePoint": dict(point)})
            tool_config: dict[str, Any] = {"tools": specs}
            if self._requested_tool_choice(tools, kwargs) == "required":
                tool_config["toolChoice"] = {"any": {}}
            body["toolConfig"] = tool_config
        return body

    async def _call_bedrock(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> LLMResponse:
        """Call AWS Bedrock (via boto3)."""
        try:
            import boto3
        except ImportError:
            raise LLMError(
                "boto3 is required for Bedrock provider. Install it with: pip install boto3"
            )

        client = boto3.client(
            "bedrock-runtime",
            region_name=self.region or "us-east-1",
            # ``base_url`` is the Converse endpoint when set: a VPC endpoint, a
            # proxy, or a test server. Unset, boto3 picks the regional default.
            endpoint_url=self.base_url or None,
        )
        body = self._bedrock_converse_body(messages, tools, kwargs)
        inference_config: dict[str, Any] = {}
        temperature = kwargs.get("temperature", self.temperature)
        if temperature is not None:
            inference_config["temperature"] = temperature
        max_tok = kwargs.get("max_tokens", self.max_tokens) or self._default_max_tokens()
        inference_config["maxTokens"] = max_tok
        # Additional parameters (Bedrock supports topP and stopSequences)
        top_p = kwargs.get("top_p", self.top_p)
        if top_p is not None:
            inference_config["topP"] = top_p
        stop = kwargs.get("stop", self.stop)
        if stop is not None:
            inference_config["stopSequences"] = [stop] if isinstance(stop, str) else stop
        body["inferenceConfig"] = inference_config
        # Pass-through options are Converse's model-specific fields (1.91.0, 2K).
        # Bedrock takes no extra HTTP headers through boto3. Claude's reasoning
        # fields travel the same way (2A) and, like the SDK's own keys elsewhere,
        # win over ``extra_body``.
        extra_body, _ = self._extras(kwargs)
        model_fields = {**extra_body, **self._bedrock_reasoning_fields(kwargs, max_tok)}
        if model_fields:
            body["additionalModelRequestFields"] = {
                **body.get("additionalModelRequestFields", {}),
                **model_fields,
            }

        # boto3 is synchronous: off the event loop, so a slow Bedrock call does
        # not stall every other task (and a Tool timeout) while it runs.
        response = await asyncio.to_thread(client.converse, modelId=self.model, **body)

        output = response.get("output", {})
        msg_out = output.get("message", {})
        content_text = ""
        tool_calls = []
        reasoning_text = ""
        reasoning_blocks: list[ReasoningBlock] = []
        for block in msg_out.get("content", []):
            if "text" in block:
                content_text += block["text"]
            elif "reasoningContent" in block:
                kept = _bedrock_reasoning_in(block)
                reasoning_text += kept["reasoningContent"].get("reasoningText", {}).get("text", "")
                reasoning_blocks.append(ReasoningBlock(provider="bedrock", data=kept))
            elif "toolUse" in block:
                tu = block["toolUse"]
                tool_calls.append(
                    ToolCall(
                        id=tu.get("toolUseId", ""),
                        name=tu.get("name", ""),
                        arguments=tu.get("input", {}),
                    )
                )

        usage = _bedrock_usage(response.get("usage") or {})

        stop_reason = response.get("stopReason", "")
        finish_reason = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "tool_use": "tool_calls",
            "max_tokens": "length",
            "guardrail_intervened": "content_filter",
            "content_filtered": "content_filter",
        }.get(stop_reason, stop_reason)

        # Cut off inside the last call, as on Anthropic (1.115.0).
        if tool_calls and is_truncated(finish_reason) and "toolUse" in msg_out["content"][-1]:
            last = tool_calls[-1]
            last._unfinished = unfinished_call_error(last.name, finish_reason)

        # A prompted JSON reply may come fenced (1.91.0, X21), as on Anthropic.
        rf = kwargs.get("response_format")
        if (
            content_text
            and isinstance(rf, dict)
            and rf.get("type") in ("json_object", "json_schema")
        ):
            content_text = _strip_code_fences(content_text)

        return LLMResponse(
            content=content_text or None,
            tool_calls=tool_calls,
            usage=usage,
            model=self.model,
            finish_reason=finish_reason,
            reasoning=reasoning_text or None,
            reasoning_blocks=reasoning_blocks,
        )

    def _bedrock_reasoning_fields(self, kwargs: dict[str, Any], max_tokens: int) -> dict[str, Any]:
        """Claude's reasoning fields for a Bedrock call; other Bedrock models have
        their own, which ``extra_body`` can carry."""
        from fastaiagent.llm.reasoning import _warn_once

        level = self._reasoning(kwargs)
        if level is None:
            return {}
        if "anthropic." not in self.model.lower():
            _warn_once(
                f"bedrock-reasoning:{self.model}",
                "reasoning=%r is mapped for Claude models on Bedrock only; pass %s's "
                "own reasoning fields in extra_body.",
                level,
                self.model,
            )
            return {}
        return self._anthropic_reasoning_fields(kwargs, max_tokens)

    # --- Streaming provider methods ---

    async def _stream_openai(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream from an OpenAI-compatible endpoint (SSE) or an injected client."""
        body, headers = self._build_openai_body(messages, tools, stream=True, **kwargs)

        # Accumulate tool call arguments across chunks
        tool_calls_acc: dict[int, dict[str, Any]] = {}

        # Source chunks (as dicts) from the injected OpenAI-SDK client when one
        # is supplied, else from our own SSE transport. The delta-handling below
        # is identical for both.
        if self._openai_client is not None:
            chunk_source = self._aiter_openai_client_chunks(body)
        else:
            chunk_source = self._aiter_openai_sse_chunks(body, headers)

        finish_reason = ""
        counts: Usage | None = None
        answered = False
        async for chunk in chunk_source:
            choices = chunk.get("choices", [])
            answered = answered or bool(choices)
            delta = choices[0].get("delta", {}) if choices else {}
            if choices and choices[0].get("finish_reason"):
                finish_reason = str(choices[0]["finish_reason"])

            # Reasoning text, on the OpenAI-compatible providers that stream it.
            if thought := _openai_reasoning_text(delta):
                yield ReasoningDelta(text=thought)

            # Text content
            if text := delta.get("content"):
                yield TextDelta(text=text)

            # Tool calls (streamed incrementally)
            if raw_tcs := delta.get("tool_calls"):
                for tc_delta in raw_tcs:
                    idx = tc_delta.get("index", 0)
                    if idx not in tool_calls_acc:
                        tool_calls_acc[idx] = {
                            "id": tc_delta.get("id", ""),
                            "name": tc_delta.get("function", {}).get("name", ""),
                            "arguments_str": "",
                        }
                        if tool_calls_acc[idx]["name"]:
                            yield ToolCallStart(
                                call_id=tool_calls_acc[idx]["id"],
                                tool_name=tool_calls_acc[idx]["name"],
                            )
                    # Accumulate argument chunks
                    arg_chunk = tc_delta.get("function", {}).get("arguments", "")
                    if arg_chunk:
                        tool_calls_acc[idx]["arguments_str"] += arg_chunk

            # Usage (typically in the final chunk). Groq sends it twice, and a server
            # may send a running total in every chunk: keep the largest counts, as
            # the Gemini stream does (1.115.0). Each one yielded was added up.
            if usage := chunk.get("usage"):
                sent = _usage_event(_openai_usage(usage))
                counts = Usage(*map(max, astuple(counts or Usage()), astuple(sent)))

        if not answered:
            self._no_answer("", f"{self._wire_name()} API stream")

        if counts is not None:
            yield counts

        # Emit ToolCallEnd for each accumulated tool call
        for _idx, tc_acc in sorted(tool_calls_acc.items()):
            last = tc_acc is tool_calls_acc[max(tool_calls_acc)]
            try:
                args = _call_arguments(
                    tc_acc["arguments_str"], tc_acc["name"], finish_reason if last else None
                )
            except UnfinishedToolCallError:
                continue  # reported on ``StreamDone.unfinished_calls``
            yield ToolCallEnd(
                call_id=tc_acc["id"],
                tool_name=tc_acc["name"],
                arguments=args,
            )

        yield StreamDone(finish_reason=finish_reason)

    async def _stream_anthropic(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream from Anthropic Messages API via SSE."""
        body, headers = self._build_anthropic_body(messages, tools, stream=True, **kwargs)

        url = f"{self.base_url.rstrip('/')}/messages"

        # Track current tool call state
        current_tool_id = ""
        current_tool_name = ""
        current_tool_input_str = ""
        # The thinking block being streamed: its text and signature arrive as
        # deltas, and it is sent back whole (1.91.0, X17).
        current_thinking: dict[str, Any] | None = None
        usage_raw: dict[str, Any] = {}
        finish_reason = ""
        # Every block rebuilt whole, by index (1.91.0, 2D): a turn in which a
        # server tool ran goes back verbatim, so it is reassembled here.
        blocks: dict[int, dict[str, Any]] = {}
        block_json: dict[int, str] = {}

        async with self._new_async_client() as client:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                if resp.status_code != 200:
                    body_text = await resp.aread()
                    raise self._provider_error(
                        f"Anthropic API error {resp.status_code}",
                        body_text.decode(errors="replace"),
                        resp.status_code,
                        resp.headers,
                    )

                event_type = ""
                async for line in self._sse_lines(resp, "Anthropic API"):
                    if line.startswith("event: "):
                        event_type = line[7:].strip()
                        continue
                    if not line.startswith("data: "):
                        continue
                    data = self._json_chunk(line[6:], "Anthropic API")
                    _track_anthropic_block(event_type, data, blocks, block_json)

                    if event_type == "content_block_start":
                        block = data.get("content_block", {})
                        if block.get("type") == "tool_use":
                            current_tool_id = block.get("id", "")
                            current_tool_name = block.get("name", "")
                            current_tool_input_str = ""
                            yield ToolCallStart(
                                call_id=current_tool_id,
                                tool_name=current_tool_name,
                            )
                        elif block.get("type") in ("thinking", "redacted_thinking"):
                            current_thinking = dict(block)

                    elif event_type == "content_block_delta":
                        delta = data.get("delta", {})
                        if delta.get("type") == "text_delta":
                            yield TextDelta(text=delta.get("text", ""))
                        elif delta.get("type") == "input_json_delta":
                            current_tool_input_str += delta.get("partial_json", "")
                        elif delta.get("type") == "thinking_delta" and current_thinking:
                            piece = delta.get("thinking", "")
                            current_thinking["thinking"] = (
                                current_thinking.get("thinking", "") + piece
                            )
                            if piece:
                                yield ReasoningDelta(text=piece)
                        elif delta.get("type") == "signature_delta" and current_thinking:
                            signature = delta.get("signature", "")
                            current_thinking["signature"] = (
                                current_thinking.get("signature", "") + signature
                            )

                    elif event_type == "content_block_stop":
                        if current_thinking is not None:
                            yield ReasoningDelta(
                                block=ReasoningBlock(provider="anthropic", data=current_thinking)
                            )
                            current_thinking = None
                        elif current_tool_id:
                            try:
                                args = _call_arguments(
                                    current_tool_input_str, current_tool_name, None
                                )
                            except UnfinishedToolCallError:
                                pass  # reported on ``StreamDone.unfinished_calls``
                            else:
                                yield ToolCallEnd(
                                    call_id=current_tool_id,
                                    tool_name=current_tool_name,
                                    arguments=args,
                                )
                            current_tool_id = ""
                            current_tool_name = ""
                            current_tool_input_str = ""

                    elif event_type == "message_start":
                        # Input and cache counts arrive here; output in message_delta.
                        usage_raw.update(data.get("message", {}).get("usage") or {})

                    elif event_type == "message_delta":
                        usage_raw.update(data.get("usage") or {})
                        stop_reason = (data.get("delta") or {}).get("stop_reason") or ""
                        if stop_reason:
                            # Same mapping as a non-streamed call.
                            finish_reason = {
                                "end_turn": "stop",
                                "tool_use": "tool_calls",
                            }.get(stop_reason, stop_reason)

        from fastaiagent.llm.provider_tools import parse_anthropic

        report = parse_anthropic([blocks[i] for i in sorted(blocks)], usage_raw, messages)
        if report.calls or report.content is not None:
            yield ProviderTurn(
                calls=report.calls,
                content=report.content,
                tool_requests={k: v for k, v in report.tool_requests.items() if v},
            )
        usage = _anthropic_usage(usage_raw)
        if usage["prompt_tokens"] or usage["completion_tokens"]:
            yield _usage_event(usage)
        yield StreamDone(finish_reason=finish_reason)

    async def _stream_ollama(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream from Ollama API via newline-delimited JSON."""
        from fastaiagent.llm.provider_tools import refuse_provider_tools

        refuse_provider_tools(tools, "Ollama")
        msg_dicts = [m.to_provider_dict("ollama", **self._provider_dict_kwargs()) for m in messages]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": msg_dicts,
            "stream": True,
        }
        if tools:
            body["tools"] = tools
            # Ollama's /api/chat has no tool_choice: this warns and sends nothing.
            self._requested_tool_choice(tools, kwargs)

        options: dict[str, Any] = {}
        temperature = kwargs.get("temperature", self.temperature)
        if temperature is not None:
            options["temperature"] = temperature
        max_tok = kwargs.get("max_tokens", self.max_tokens)
        if max_tok is not None:
            options["num_predict"] = max_tok
        # Additional parameters
        top_p = kwargs.get("top_p", self.top_p)
        if top_p is not None:
            options["top_p"] = top_p
        stop = kwargs.get("stop", self.stop)
        if stop is not None:
            options["stop"] = [stop] if isinstance(stop, str) else stop
        seed = kwargs.get("seed", self.seed)
        if seed is not None:
            options["seed"] = seed
        freq_pen = kwargs.get("frequency_penalty", self.frequency_penalty)
        if freq_pen is not None:
            options["frequency_penalty"] = freq_pen
        pres_pen = kwargs.get("presence_penalty", self.presence_penalty)
        if pres_pen is not None:
            options["presence_penalty"] = pres_pen
        if options:
            body["options"] = options
        _apply_ollama_format(body, tools, kwargs.get("response_format"))

        self._apply_ollama_think(body, kwargs)
        url = f"{self.base_url.rstrip('/')}/api/chat"
        calls_seen = 0
        prompt_tokens = 0
        completion_tokens = 0
        finish_reason = ""

        ollama_headers: dict[str, str] = {}
        self._apply_extras(body, ollama_headers, kwargs)
        async with self._new_async_client() as client:
            async with client.stream(
                "POST", url, json=whole_text(body), headers=ollama_headers or None
            ) as resp:
                if resp.status_code != 200:
                    body_text = await resp.aread()
                    raise self._provider_error(
                        f"Ollama API error {resp.status_code}",
                        body_text.decode(errors="replace"),
                        resp.status_code,
                        resp.headers,
                    )

                answered = False
                chunk: Any = ""
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    chunk = self._json_chunk(line, "Ollama API")
                    answered = answered or "message" in chunk

                    # Text content
                    msg = chunk.get("message", {})
                    if thought := msg.get("thinking"):
                        yield ReasoningDelta(text=thought)
                    if text := msg.get("content"):
                        yield TextDelta(text=text)

                    # Tool calls can come in any chunk: Ollama 0.24 sends them
                    # in a ``done: false`` one. Reading only the final chunk
                    # dropped every streamed call (1.93.0).
                    for call_id, name, args in _ollama_tool_calls(msg, calls_seen):
                        calls_seen += 1
                        yield ToolCallStart(call_id=call_id, tool_name=name)
                        yield ToolCallEnd(call_id=call_id, tool_name=name, arguments=args)

                    if chunk.get("done"):
                        prompt_tokens = chunk.get("prompt_eval_count", 0)
                        completion_tokens = chunk.get("eval_count", 0)
                        finish_reason = str(chunk.get("done_reason") or "")
                if not answered:
                    self._no_answer(chunk, "Ollama API stream")

        if prompt_tokens or completion_tokens:
            yield Usage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        yield StreamDone(finish_reason=finish_reason)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to canonical format."""
        data: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
        }
        if self.base_url and self.base_url != self._default_base_url(self.provider):
            data["base_url"] = self.base_url
        if self.temperature is not None:
            data["temperature"] = self.temperature
        if self.max_tokens is not None:
            data["max_tokens"] = self.max_tokens
        if self.max_retries:
            data["max_retries"] = self.max_retries
        if self.top_p is not None:
            data["top_p"] = self.top_p
        if self.stop is not None:
            data["stop"] = self.stop
        if self.seed is not None:
            data["seed"] = self.seed
        if self.frequency_penalty is not None:
            data["frequency_penalty"] = self.frequency_penalty
        if self.presence_penalty is not None:
            data["presence_penalty"] = self.presence_penalty
        if self.parallel_tool_calls is not None:
            data["parallel_tool_calls"] = self.parallel_tool_calls
        # Multimodal settings are emitted only when they differ from what
        # ``fa.config`` would resolve them to, so a default client's payload is
        # byte-identical to what pre-1.67.0 produced (it reaches the plane as
        # ``agent.llm.config`` and is what Replay reconstructs from) while an
        # explicitly-configured client now survives a round-trip instead of
        # silently picking up the *reconstructing* machine's globals.
        _cfg = get_config()
        if self.pdf_mode != _cfg.pdf_mode:
            data["pdf_mode"] = self.pdf_mode
        if self.max_pdf_pages != _cfg.max_pdf_pages:
            data["max_pdf_pages"] = self.max_pdf_pages
        if self.max_image_size_mb != _cfg.max_image_size_mb:
            data["max_image_size_mb"] = self.max_image_size_mb
        # ``region`` (Bedrock) decides where the call goes and is no secret.
        # Before 1.91.0 it was dropped, so a replayed or plane-dispatched
        # Bedrock agent ran in us-east-1 (X9).
        if self.region:
            data["region"] = str(self.region)
        # Reasoning and caching change what a replayed or plane-dispatched run
        # does, and neither is a secret (1.91.0; new keys signed off 2026-10-18).
        # Emitted only when set, so a default client's payload is unchanged.
        if self.reasoning is not None:
            data["reasoning"] = self.reasoning
        if self.cache is not None:
            data["cache"] = self.cache
        # The endpoint (1.91.0; key signed off 2026-10-19, b2-d15): a rebuilt GPT-6
        # agent with tools on Chat Completions would 400. Only when not the default.
        if self.api != "chat":
            data["api"] = self.api
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LLMClient:
        """Deserialize from canonical format.

        security_audit_2 N5: this dict can come from an untrusted source — a
        replayed trace read from ``local.db``, or a runner job payload from the
        control plane. Two guards:

        * ``api_key`` is **never** taken from the dict. ``to_dict`` never emits
          it, so its presence means a hand-crafted or tampered payload; we ignore
          it (resolving credentials locally from the environment) and warn.
        * ``base_url`` scheme is validated to ``http(s)`` so a junk/``file://``
          value can't be reconstructed. (We deliberately don't block private-IP
          endpoints — local LLMs like Ollama are legitimate — but the tool-egress
          SSRF guards still apply to RESTTool/MCPTool.)
        """
        if data.get("api_key"):
            logger.warning(
                "Ignoring 'api_key' found in a serialized LLM config; credentials "
                "are resolved locally, not from the payload. to_dict() never emits "
                "this field, so its presence may indicate a tampered config."
            )
        base_url = data.get("base_url")
        if base_url is not None:
            from urllib.parse import urlparse

            scheme = urlparse(str(base_url)).scheme.lower()
            if scheme not in ("http", "https"):
                raise ValueError(
                    f"Refusing to deserialize LLM base_url with scheme {scheme!r}: "
                    "only http(s) is allowed."
                )
        return cls(
            provider=data.get("provider", "openai"),
            # Absent (``to_dict`` always writes it): the constructor's default, so a
            # preset gets its own model and a provider that needs one says so.
            model=data.get("model"),
            api_key=None,  # N5: never trust a serialized api_key
            base_url=base_url,
            temperature=data.get("temperature"),
            max_tokens=data.get("max_tokens"),
            max_retries=data.get("max_retries", 0),
            top_p=data.get("top_p"),
            stop=data.get("stop"),
            seed=data.get("seed"),
            frequency_penalty=data.get("frequency_penalty"),
            presence_penalty=data.get("presence_penalty"),
            parallel_tool_calls=data.get("parallel_tool_calls"),
            # ``to_dict`` has always emitted these three; ``from_dict`` never
            # read them back, so a replayed/dispatched client silently lost the
            # recorded multimodal settings. Harmless while the only source was a
            # hard-coded default; a real divergence now that ``fa.config``
            # supplies them, because the rerun would pick up the *local*
            # machine's globals instead of what the trace recorded. A key that is
            # absent (an older payload) still falls through to the globals.
            **{
                key: data[key]
                for key in (
                    "pdf_mode",
                    "max_pdf_pages",
                    "max_image_size_mb",
                    "region",
                    "reasoning",
                    "cache",
                    "api",
                )
                if key in data
            },
        )
