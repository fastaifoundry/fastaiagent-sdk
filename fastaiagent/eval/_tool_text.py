"""How a tool call is shown to a judge: one line each, shared by ``simulate()``
and ``LLMJudge(include_tool_calls=True)`` (1.113.0)."""

from __future__ import annotations

import json
from typing import Any

#: How much of a tool call's arguments, and of its result, the judge is shown.
TOOL_TEXT_LIMIT = 500


def clip(text: str) -> str:
    return text if len(text) <= TOOL_TEXT_LIMIT else text[:TOOL_TEXT_LIMIT] + "…"


def tool_call_line(call: dict[str, Any]) -> str:
    """``tool call: order_status({"order_id": "A1"}) -> shipped`` (or ``-> error: ...``)."""
    name = call.get("name") or call.get("tool_name") or ""
    args = clip(json.dumps(call.get("arguments") or {}, default=str))
    if "error" in call:
        result = "error: " + clip(str(call["error"]))
    else:
        result = clip(str(call.get("output", "")))
    return f"tool call: {name}({args}) -> {result}"


def tool_calls_block(calls: list[dict[str, Any]]) -> str:
    """The calls as lines, or a plain statement that there were none."""
    if not calls:
        return "(the agent made no tool calls)"
    return "\n".join(tool_call_line(c) for c in calls)
