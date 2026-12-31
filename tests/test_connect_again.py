"""``connect(export_traces=False)`` stops traces whatever was called before (1.115.0).

``connect()`` started a background sender and nothing stopped it when ``connect()`` was
called again. In a notebook where a cell is changed to ``export_traces=False`` and run
again, prompts kept leaving the machine while the log said no exporter was registered.

What must not change matters as much: turning traces off, or connecting again, loses no
trace that was recorded to be sent.

Real SQLite, the real sender, real local HTTP servers. On real models and a real plane:
``tests/e2e/test_connect_again_live.py``.
"""

from __future__ import annotations

import itertools
import logging
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent._internal.errors import PlatformAuthError
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import otel, trace_context
from tests.conftest import CaptureServer


@pytest.fixture(autouse=True)
def _own_state(isolated_local_db: Path) -> Iterator[None]:
    fa.disconnect()
    otel.reset()
    yield
    fa.disconnect()
    otel.reset()


@pytest.fixture
def other_server() -> Iterator[CaptureServer]:
    server = CaptureServer().start()
    yield server
    server.stop()


def _connect(server: Any, key: str = "k", **kwargs: Any) -> None:
    url = server if isinstance(server, str) else server.url
    fa.connect(api_key=key, target=url, auto_register=False, **kwargs)


def _span(name: str) -> None:
    with trace_context(name):
        pass


def _flush() -> None:
    otel.get_tracer_provider().force_flush()


def _sent(server: CaptureServer) -> Counter[str]:
    """How often each span reached the server."""
    return Counter(s["name"] for r in server.ingest_requests for s in r["body"]["spans"])


def _waiting(db: Path) -> list[str]:
    with sqlite3.connect(db) as conn:
        return [n for (n,) in conn.execute("SELECT name FROM spans WHERE synced = 0")]


ORDERS = [o for n in (1, 2, 3) for o in itertools.product(("on", "off", "disconnect"), repeat=n)]


@pytest.mark.parametrize("order", ORDERS, ids="-".join)
def test_what_is_recorded_while_traces_are_on_is_sent_once_and_nothing_else(
    order: tuple[str, ...], capture_server: Any, isolated_local_db: Path
) -> None:
    expected = []
    for step, call in enumerate(order):
        if call == "disconnect":
            fa.disconnect()
        else:
            _connect(capture_server, export_traces=call == "on")
        _span(f"{step}-{call}")
        if call == "on":
            expected.append(f"{step}-{call}")
    fa.disconnect()
    assert _sent(capture_server) == Counter(expected)
    assert _waiting(isolated_local_db) == []


def test_the_log_says_what_happens(capture_server: Any, caplog: pytest.LogCaptureFixture) -> None:
    _connect(capture_server)
    with caplog.at_level(logging.INFO, logger="fastaiagent.client"):
        _connect(capture_server, export_traces=False)
    assert "traces=OFF" in caplog.text and "traces=on" not in caplog.text


@pytest.mark.parametrize("export", [True, False], ids=["on", "off"])
def test_a_waiting_trace_goes_to_the_plane_it_was_recorded_for(
    export: bool, capture_server: Any, other_server: CaptureServer
) -> None:
    _connect(capture_server)
    _span("first")
    _connect(other_server, export_traces=export)
    _span("second")
    _flush()
    assert _sent(capture_server) == Counter(["first"])
    assert _sent(other_server) == Counter(["second"] if export else [])


def test_a_new_key_is_used_from_the_next_trace_on(capture_server: Any) -> None:
    _connect(capture_server, key="old")
    _span("first")
    _connect(capture_server, key="new")
    _span("second")
    _flush()
    keys = {
        span["name"]: {k.lower(): v for k, v in request["headers"].items()}["x-api-key"]
        for request in capture_server.ingest_requests
        for span in request["body"]["spans"]
    }
    assert keys == {"first": "old", "second": "new"}


def test_a_span_that_ends_while_connect_runs_is_not_lost(
    capture_server: Any, isolated_local_db: Path
) -> None:
    """A busy server that changes its key: runs go on while the key is checked."""
    _connect(capture_server, key="old")
    capture_server.delay = 1.0  # time for more than five spans on a slow machine
    done, names = threading.Event(), []

    def work() -> None:
        while not done.wait(0.01):
            names.append(f"s{len(names)}")
            _span(names[-1])

    worker = threading.Thread(target=work)
    worker.start()
    _connect(capture_server, key="new")
    done.set()
    worker.join()
    capture_server.delay = 0.0
    fa.disconnect()
    assert len(names) > 5 and set(_sent(capture_server)) == set(names)
    assert _waiting(isolated_local_db) == []


def test_a_trace_that_cannot_be_sent_now_waits(
    capture_server: Any, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turning traces off while the plane is down loses nothing recorded before."""
    monkeypatch.setattr("fastaiagent.trace.platform_export.PlatformSpanExporter._BACKOFF_BASE", 0)
    _connect("http://127.0.0.1:9")
    _span("before")
    _connect("http://127.0.0.1:9", export_traces=False)
    _span("off")
    assert _waiting(isolated_local_db) == ["before"]

    _connect(capture_server)
    _span("after")
    fa.disconnect()
    assert _sent(capture_server) == Counter(["before", "after"])


def test_connecting_again_to_the_same_plane_does_not_wait(
    capture_server: Any, isolated_local_db: Path
) -> None:
    _connect(capture_server)
    _span("first")
    _connect(capture_server)
    assert _waiting(isolated_local_db) == ["first"], "the running sender takes it in its own time"
    fa.disconnect()
    assert _sent(capture_server) == Counter(["first"])


def test_a_refused_key_sends_nothing_and_a_good_one_goes_on(
    capture_server: Any, other_server: CaptureServer
) -> None:
    _connect(capture_server)
    other_server.set_status_sequence([401])
    with pytest.raises(PlatformAuthError):
        _connect(other_server, key="wrong")
    _span("not connected")
    _connect(capture_server)
    _span("again")
    fa.disconnect()
    assert _sent(capture_server) == Counter(["again"]) and not _sent(other_server)


def test_a_run_in_progress_sends_no_more_once_traces_are_off(capture_server: Any) -> None:
    def look() -> str:
        """Look."""
        return "seen"

    def turn_off() -> str:
        """Turn traces off."""
        _connect(capture_server, export_traces=False)
        return "off"

    _connect(capture_server)
    replies = iter([("", [{"name": n, "arguments": {}}]) for n in ("look", "turn_off")] + ["done"])
    result = fa.Agent(
        name="a",
        system_prompt="s",
        llm=FunctionModel(lambda _messages: next(replies)),
        tools=[fa.FunctionTool(name=f.__name__, fn=f) for f in (look, turn_off)],
    ).run("go")
    _flush()
    assert result.output == "done"
    sent = _sent(capture_server)
    assert sent["tool.look"] == 1, "it ended before traces were off"
    assert not sent.keys() & {"tool.turn_off", "agent.a"}
    local = {span.name for span in fa.TraceStore().get_trace(result.trace_id).spans}
    assert local >= {"agent.a", "tool.look", "tool.turn_off"}


def test_calling_connect_often_starts_no_more_threads(capture_server: Any) -> None:
    def senders() -> int:
        return sum("BatchSpan" in t.name for t in threading.enumerate())

    before = senders()
    _connect(capture_server)
    once = senders() - before
    for _ in range(4):
        _connect(capture_server)
    assert once > 0 and senders() - before == once


def test_approvals_are_still_sent_with_traces_off(capture_server: Any) -> None:
    """The switch is for traces only, as the docs say."""
    from fastaiagent.trace.hitl_export import get_hitl_exporter, record_resolution_event

    _connect(capture_server)
    _connect(capture_server, export_traces=False)
    record_resolution_event(run_id="r1", approved=True, resolver="Sam")
    get_hitl_exporter().export([])
    events = [r for r in capture_server.requests if r["path"].endswith("/hitl/events")]
    assert events and events[0]["body"]["events"][0]["run_id"] == "r1"
