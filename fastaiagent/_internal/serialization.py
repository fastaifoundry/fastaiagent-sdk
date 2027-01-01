"""Serialization helpers for to_dict / from_dict patterns."""

from __future__ import annotations

import enum
import json
import math
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel


def serialize_value(value: Any) -> Any:
    """Recursively serialize a value to JSON-compatible types."""
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: serialize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize_value(v) for v in value]
    return str(value)


def whole_text(value: Any) -> Any:
    """``value`` with half an emoji replaced, wherever it is (1.115.0).

    A program that cuts text at a fixed length can leave one half of a surrogate pair.
    Python holds it, but it has no UTF-8 form, so a request, a database or a web answer
    that carries it raises ``UnicodeEncodeError``. Two halves side by side become the
    emoji again; a lone one becomes ``U+FFFD``. Without one the very same object comes
    back.
    """
    if isinstance(value, str):
        if value.isascii():
            return value
        try:
            value.encode()
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    new: Any
    if isinstance(value, dict):
        new = {whole_text(k): whole_text(v) for k, v in value.items()}
    elif type(value) in (list, tuple):
        new = type(value)(whole_text(v) for v in value)
    else:
        return value
    return value if new == value else new


def json_sendable(value: Any, *, zero_bytes: bool = True) -> Any:
    """``value`` with the two things a JSON request cannot carry replaced (1.115.0).

    ``local.db`` holds both, and ``httpx`` raises while building the request:

    * half of a surrogate pair, as :func:`whole_text` does.
    * ``NaN`` and the infinities, which JSON has no number for: sent as text.

    JSON can carry a zero byte, but the plane cannot store one in an approval event or
    an eval result. ``zero_bytes=False`` replaces it with ``U+FFFD`` for those two.
    """
    if isinstance(value, str):
        if not zero_bytes:
            value = value.replace("\x00", "\ufffd")
        return whole_text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return json.dumps(value)
    if isinstance(value, dict):
        return {
            json_sendable(k, zero_bytes=zero_bytes): json_sendable(v, zero_bytes=zero_bytes)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [json_sendable(v, zero_bytes=zero_bytes) for v in value]
    return value


def to_json(data: dict[str, Any], pretty: bool = False) -> str:
    """Convert a dict to JSON string."""
    kwargs: dict[str, Any] = {}
    if pretty:
        kwargs["indent"] = 2
    return json.dumps(data, default=str, **kwargs)


def from_json(text: str) -> dict[str, Any]:
    """Parse a JSON string to dict."""
    result: dict[str, Any] = json.loads(text)
    return result
