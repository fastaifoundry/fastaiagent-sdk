"""How a tool call is shown to a judge: one line each, shared by ``simulate()``
and ``LLMJudge(include_tool_calls=True)`` (1.113.0). Also reads a stored case's
tool calls back from its trace (1.114.0)."""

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


def tool_calls_by_trace(db: Any, trace_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Each trace's tool calls in the order they ran, as ``actual_tool_calls`` has
    them: ``{"name", "arguments", "output"}``, or ``"error"`` for a failed call.

    A trace with no tool call maps to ``[]``. One that is no longer stored, or
    whose tool results were not recorded (trace payloads off), is left out, so
    "called nothing" and "not known" stay apart.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    ids = sorted(set(trace_ids))
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for row in db.fetchall(
            f"SELECT DISTINCT trace_id FROM spans WHERE trace_id IN ({marks})", tuple(chunk)
        ):
            out[row["trace_id"]] = []
        for row in db.fetchall(
            f"SELECT trace_id, attributes FROM spans WHERE trace_id IN ({marks}) "
            "AND name LIKE 'tool.%' ORDER BY start_time, rowid",
            tuple(chunk),
        ):
            call = _call_of(row["attributes"])
            if call is None:
                out.pop(row["trace_id"], None)
            elif row["trace_id"] in out:
                out[row["trace_id"]].append(call)
    return out


def _call_of(attributes: Any) -> dict[str, Any] | None:
    attrs = _loads(attributes)
    attrs = attrs if isinstance(attrs, dict) else {}
    args = _loads(attrs.get("tool.args"))
    call: dict[str, Any] = {
        "name": str(attrs.get("tool.name") or ""),
        "arguments": args if isinstance(args, dict) else {},
    }
    if attrs.get("tool.status") == "unknown":
        call["error"] = "unknown tool"
    elif attrs.get("tool.status") == "error":
        call["error"] = str(attrs.get("tool.error") or "the call failed")
    elif "tool.result" in attrs:
        call["output"] = attrs["tool.result"]
    else:
        return None
    return call


def _loads(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return None
