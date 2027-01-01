"""Live gate for the 1.115.0 fix: how long a trace took and when it ended, read from Python.

Real runs on both models against the clock, the Local UI and the plane. Every shape of trace:
``tests/test_trace_numbers.py``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


@pytest.fixture
def db(project_local_db: Path) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _request(provider: tuple[str, str]) -> tuple[str, float]:
    """An agent inside the app's own span, which works on for a second and a half."""
    if provider[0] == "anthropic":
        require_anthropic()
    import fastaiagent as fa
    from fastaiagent.trace import trace_context

    began = time.time()
    with trace_context("POST /ticket"):
        run = fa.Agent(
            name="sdk-numbers",
            system_prompt="Answer in one word.",
            llm=fa.LLMClient(provider=provider[0], model=provider[1]),
        ).run("Say hello")
        time.sleep(1.5)
    assert run.trace_id
    return run.trace_id, (time.time() - began) * 1000


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_clock_the_store_and_the_local_ui_agree(provider: tuple[str, str], db: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay
    from fastaiagent.ui.server import build_app

    trace_id, clock = _request(provider)
    store = TraceStore()
    (listed,), (found,) = store.list_traces(), store.search("Say hello")
    assert listed.duration_ms == found.duration_ms == pytest.approx(clock, abs=150)
    with TestClient(build_app(db_path=str(db), no_auth=True)) as ui:
        (row,) = ui.get("/api/traces").json()["rows"]
    assert row["duration_ms"] == listed.duration_ms

    trace = store.get_trace(trace_id)
    (root,) = [s for s in trace.spans if s.parent_span_id is None]
    assert trace.end_time == root.end_time
    assert f"-> {root.end_time}" in Replay.load(trace_id).summary()


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_trace_read_back_from_the_plane_ends_at_the_same_time(
    provider: tuple[str, str], db: Path
) -> None:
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
    trace_id, _ = _request(provider)
    fa.disconnect()

    fa.connect(**connect)
    here = TraceStore().get_trace(trace_id)
    (root,) = [s for s in here.spans if s.parent_span_id is None]
    for _ in range(20):
        try:
            there = Replay.from_platform(trace_id)
            if len(there._trace.spans) == len(here.spans):
                break
        except Exception:  # noqa: BLE001 — not stored yet
            pass
        time.sleep(1)
    assert datetime.fromisoformat(there._trace.end_time) == datetime.fromisoformat(root.end_time)
