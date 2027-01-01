"""How long a trace took, and when it ended, read from Python (1.115.0).

``list_traces()`` and ``search()`` said 0 ms for every trace, so "slower than a second" found
nothing. ``get_trace().end_time`` was the end of the step that *started* last. Both now agree with
the Local UI. Names, statuses and counts are only worked out for the traces that are returned.

Real SQLite files, the real store and the real UI app. Against the clock, on both models and with
the plane: ``tests/e2e/test_trace_numbers_live.py``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent.trace.replay import Replay  # noqa: E402
from fastaiagent.trace.storage import TraceStore  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)


def _at(seconds: float) -> str:
    return (NOW + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def store(tmp_path: Path) -> TraceStore:
    return TraceStore(db_path=str(tmp_path / "local.db"))


def _step(
    store: TraceStore,
    trace: str,
    name: str,
    start: float,
    end: float | None,
    parent: str | None = None,
    **attributes: Any,
) -> None:
    store._db.execute(
        "INSERT INTO spans (span_id, trace_id, parent_span_id, name, start_time, end_time,"
        " status, attributes, events) VALUES (?, ?, ?, ?, ?, ?, 'OK', ?, '[]')",
        (
            f"{trace}-{name}",
            trace,
            f"{trace}-{parent}" if parent else None,
            name,
            _at(start),
            _at(end) if end is not None else "",
            json.dumps(attributes),
        ),
    )


def _run(store: TraceStore, trace: str, start: float, name: str = "agent.shop") -> None:
    _step(store, trace, name, start, start + 0.5)
    _step(store, trace, "llm.openai", start + 0.1, start + 0.4, name, **{"agent.input": "teapot"})


@pytest.fixture
def three(store: TraceStore) -> dict[str, tuple[int, float]]:
    """Three shapes of run, with the time each took and when it ended."""
    # Your own span works on after the agent, which is the last step to start.
    _step(store, "request", "POST /ticket", 0, 4.25, note="lamp")
    _step(store, "request", "agent.shop", 0.1, 1, "POST /ticket")
    _step(store, "request", "llm.openai", 0.2, 0.9, "agent.shop")
    # Two last steps side by side: the one that started last is the first to finish.
    _step(store, "chain", "chain.both", 10, 13, note="lamp")
    _step(store, "chain", "tool.slow", 10.5, 12.9, "chain.both")
    _step(store, "chain", "tool.fast", 10.6, 10.8, "chain.both")
    # Killed: the run's first step was never saved.
    _step(store, "killed", "llm.openai", 20, 21.5, "gone", note="lamp")
    _step(store, "killed", "tool.look_up", 21.5, 21.6, "gone")
    return {"request": (4250, 4.25), "chain": (3000, 13), "killed": (1600, 21.6)}


def test_a_trace_took_as_long_as_the_local_ui_says(
    store: TraceStore, three: dict[str, tuple[int, float]]
) -> None:
    took = {trace: ms for trace, (ms, _) in three.items()}
    assert {t.trace_id: t.duration_ms for t in store.list_traces()} == took
    assert {t.trace_id: t.duration_ms for t in store.search("lamp")} == took
    assert {t.trace_id: t.duration_ms for t in store.search()} == took
    assert [t.trace_id for t in store.list_traces() if t.duration_ms > 3500] == ["request"]
    with TestClient(build_app(db_path=store.db_path, no_auth=True)) as ui:
        rows = ui.get("/api/traces").json()["rows"]
    assert {r["trace_id"]: r["duration_ms"] for r in rows} == took


def test_a_trace_ends_when_its_last_step_finishes(
    store: TraceStore, three: dict[str, tuple[int, float]]
) -> None:
    for trace, (_, end) in three.items():
        assert store.get_trace(trace).end_time == _at(end)
        assert json.loads(store.export(trace))["end_time"] == _at(end)
        with TestClient(build_app(db_path=store.db_path, no_auth=True)) as ui:
            assert ui.get(f"/api/traces/{trace}").json()["end_time"] == _at(end)
    start = store.get_trace("request").start_time
    assert f"Duration: {start} -> {_at(4.25)}" in Replay(store.get_trace("request")).summary()


def test_a_step_without_an_end_time(store: TraceStore) -> None:
    """The SDK always saves one; a step written by something else may lack it."""
    _step(store, "some", "agent.a", 0, None)
    _step(store, "some", "llm.openai", 0.5, 2, "agent.a")
    _step(store, "none", "agent.a", 0, None)
    assert {t.trace_id: t.duration_ms for t in store.list_traces()} == {"some": 2000, "none": 0}
    assert store.get_trace("some").end_time == _at(2)
    assert store.get_trace("none").end_time == ""


def test_the_same_traces_come_back_in_the_same_order(store: TraceStore) -> None:
    for i in range(120):
        _run(store, f"t{i:03}", start=i, name="chain.sales" if i % 10 == 0 else "agent.shop")
    _step(store, "old", "agent.shop", -3600 * 48, -3600 * 48 + 1, **{"agent.name": "ada"})
    _step(store, "replay", "agent.shop", 200, 201, **{"fastaiagent.source": "replay"})

    def ids(**how: Any) -> list[str]:
        return [t.trace_id for t in store.list_traces(**how)]

    newest = [f"t{i:03}" for i in reversed(range(120))]
    assert ids() == ["replay", *newest[:99]]
    assert ids(limit=3) == ["replay", *newest[:2]]
    assert ids(limit=0) == []
    assert ids(limit=None) == ["replay", *newest]
    assert ids(limit=None, last_hours=None) == ["replay", *newest, "old"]
    assert ids(limit=2, exclude_sources=True) == newest[:2]
    assert ids(limit=2, name_filter="chain.") == ["t110", "t100"]
    assert ids(last_hours=None, agent_name="ada") == ["old"]
    assert [t.trace_id for t in store.search("teapot")] == newest[:100]
    first = store.list_traces(limit=2)[1]
    assert (first.name, first.status, first.span_count) == ("agent.shop", "OK", 2)
    assert first.start_time == _at(119)
