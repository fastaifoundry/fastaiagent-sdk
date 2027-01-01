"""Live gate for the 1.115.0 fix: a list or dict you give a step is saved and sent as JSON.

Real models and a real plane read back. Every other case: ``tests/test_step_attributes.py``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
TAGS = ["vip", "it's late", "Müller"]
CART = {"items": 3, "region": "eu"}


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    fa.disconnect()
    reset_config()
    otel.reset()


def _checkout(provider: str, model: str) -> str:
    """An agent run inside a step that was given a list and a dict; the trace id."""
    import fastaiagent as fa
    from fastaiagent.trace.span import trace_id_of

    options = {"reasoning": "none"} if provider == "openai" else {}
    llm = fa.LLMClient(provider=provider, model=model, **options)
    with fa.trace_context("checkout", tags=TAGS, cart=CART) as span:
        result = fa.Agent(name="sdk-step-lists", llm=llm).run("Say ok")
        trace_id = trace_id_of(span)
    assert result.output and trace_id
    return trace_id


def _step(spans: list[tuple[str, Any]]) -> dict[str, Any]:
    ((_, attributes),) = [span for span in spans if span[0] == "checkout"]
    return json.loads(attributes) if isinstance(attributes, str) else attributes


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_list_and_a_dict_are_saved_as_json(local_db: Path, provider: tuple[str, str]) -> None:
    if provider[0] == "anthropic":
        require_anthropic()
    _checkout(*provider)
    with sqlite3.connect(local_db) as db:
        rows = db.execute("SELECT name, attributes FROM spans").fetchall()
    assert len(rows) == 3  # the step, the agent in it, its model call
    step = _step(rows)
    assert json.loads(step["tags"]) == TAGS
    assert json.loads(step["cart"]) == CART


def test_the_plane_gets_the_same_json() -> None:
    require_platform()
    import fastaiagent as fa

    key, target = os.environ["FASTAIAGENT_API_KEY"], os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    fa.connect(api_key=key, target=target, auto_register=False)
    trace_id = _checkout("openai", "gpt-5.4-mini")
    fa.disconnect()

    for _ in range(12):
        answer = httpx.get(
            f"{target}/public/v1/traces/{trace_id}", headers={"X-API-Key": key}, timeout=20
        )
        if answer.status_code not in (404, 429):  # not stored yet, the key's rate limit
            break
        time.sleep(1.5)
    answer.raise_for_status()
    step = _step([(span["name"], span["input"]) for span in answer.json()["spans"]])
    assert json.loads(step["tags"]) == TAGS
    assert json.loads(step["cart"]) == CART
