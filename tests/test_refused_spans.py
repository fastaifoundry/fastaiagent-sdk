"""One span the plane cannot take no longer holds back every later trace (1.115.0).

The exporter sends the oldest queued spans as one batch. A batch that was refused, or
that could not be built into a request at all, stayed whole at the front of the queue:
every later drain sent it again and failed again, for up to seven days, across
restarts, and in the second case without a warning.

The tests that matter most are the negative ones. It is easy to unblock a queue by
throwing away whatever is refused; a bad key, a rate limit or a proxy that refuses
everything must cost nothing.

Real SQLite, the real exporter and a real HTTP server that decides from what each
request carries. On real models and a real plane: ``tests/e2e/test_refused_spans_live.py``.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fastaiagent import Agent
from fastaiagent._internal.config import reset_config
from fastaiagent._internal.serialization import json_sendable
from fastaiagent.client import _connection, _global_connection
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import platform_export
from fastaiagent.trace.otel import reset as reset_tracer
from fastaiagent.trace.platform_export import PlatformSpanExporter
from fastaiagent.trace.storage import SYNC_ACKED, SYNC_KEPT, SYNC_QUEUED, TraceStore

LIMIT = {"limit_reached": True, "resets_at": "2999-01-01T00:00:00Z", "trace_limit": 10}


class _Plane:
    """A real server that answers from what a request carries."""

    def __init__(self) -> None:
        self.bad: set[str] = set()  # a request with one of these span ids is refused
        self.code = 422  # with this status
        self.max_bytes: int | None = None  # a longer request is refused with 413
        self.everything: int | None = None  # refuse every request with this status
        self.script: dict[int, tuple[int, dict[str, Any]]] = {}  # request number -> answer
        self.posts: list[list[str]] = []
        self.stored: dict[str, dict[str, Any]] = {}
        plane = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                code, answer = plane._answer(raw)
                body = json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _answer(self, raw: bytes) -> tuple[int, dict[str, Any]]:
        spans = {s["span_id"]: s for s in json.loads(raw)["spans"]}
        self.posts.append(list(spans))
        if self.everything is not None:
            return self.everything, {}
        if len(self.posts) in self.script:
            code, answer = self.script[len(self.posts)]
            if 200 <= code < 300:
                self.stored.update(spans)
            return code, answer
        if self.max_bytes is not None and len(raw) > self.max_bytes:
            return 413, {"error": "request_too_large"}
        if self.bad & spans.keys():
            # As FastAPI does, the answer quotes what it refused.
            return self.code, {"detail": [{"input": s["attributes"]} for s in spans.values()]}
        self.stored.update(spans)
        return 201, {"ingested": len(spans)}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def plane() -> Iterator[_Plane]:
    server = _Plane()
    yield server
    server.close()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plane: _Plane) -> Iterator[TraceStore]:
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.setattr(PlatformSpanExporter, "_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(platform_export, "_announced_pauses", set())
    for name, value in {
        "api_key": "k",
        "target": plane.url,
        "project": "p",
        "project_id": None,
        "_platform_processor": None,
    }.items():
        # Not ``_connection``: pytest 9.2 cannot undo a change made through that proxy.
        monkeypatch.setattr(_global_connection, name, value)
    reset_config()
    reset_tracer()
    traces = TraceStore()
    yield traces
    traces.close()
    reset_tracer()
    reset_config()


def _queue(store: TraceStore, *ids: str, attributes: dict[str, Any] | None = None) -> None:
    """Queue spans, oldest first; a later call queues newer ones."""
    from fastaiagent._internal.project import safe_get_project_id

    pid = safe_get_project_id()
    before = store.count_unsynced(pid) + len(_states(store))
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    for n, span_id in enumerate(ids):
        start = (base + timedelta(seconds=before + n)).isoformat()
        store._db.execute(
            "INSERT INTO spans (span_id, trace_id, name, start_time, end_time, status, "
            "attributes, events, project_id, synced) VALUES (?, ?, ?, ?, ?, 'OK', ?, '[]', ?, 0)",
            (
                span_id,
                f"trace-{span_id}",
                f"span-{span_id}",
                start,
                start,
                json.dumps(attributes or {"agent.input": f"private text of {span_id}"}),
                pid,
            ),
        )


def _states(store: TraceStore) -> dict[str, int]:
    return {
        r["span_id"]: r["synced"] for r in store._db.fetchall("SELECT span_id, synced FROM spans")
    }


def _drain(times: int = 1) -> None:
    exporter = PlatformSpanExporter()
    for _ in range(times):
        exporter.export([])
    exporter.shutdown()


@pytest.mark.parametrize("position", [0, 7, 19], ids=["oldest", "middle", "newest"])
@pytest.mark.parametrize("code", [400, 413, 422])
def test_one_refused_span_holds_back_no_other(
    code: int, position: int, store: TraceStore, plane: _Plane, caplog: pytest.LogCaptureFixture
) -> None:
    ids = [f"s{n:02d}" for n in range(20)]
    bad = ids[position]
    _queue(store, *ids)
    plane.bad, plane.code = {bad}, code
    with caplog.at_level(logging.WARNING, logger=platform_export.__name__):
        _drain()

    assert set(plane.stored) == set(ids) - {bad}
    assert _states(store) == {i: SYNC_KEPT if i == bad else SYNC_ACKED for i in ids}
    (warning,) = [r.getMessage() for r in caplog.records]
    assert f"span-{bad}" in warning and f"trace-{bad}" in warning and str(code) in warning
    assert "private text" not in warning  # the plane's answer quotes it

    sent = len(plane.posts)
    _queue(store, "later")
    _drain()
    assert plane.posts[sent:] == [["later"]]  # the refused span is not tried again


def test_a_batch_that_is_only_too_big_together_arrives_whole(
    store: TraceStore, plane: _Plane, caplog: pytest.LogCaptureFixture
) -> None:
    """A backlog after an outage: each span is fine, 500 of them are over the limit."""
    ids = [f"s{n:03d}" for n in range(120)]
    _queue(store, *ids, attributes={"tool.result": "x" * 2_000})
    plane.max_bytes = 60_000
    with caplog.at_level(logging.WARNING, logger=platform_export.__name__):
        _drain()
    assert set(plane.stored) == set(ids)
    assert set(_states(store).values()) == {SYNC_ACKED}
    assert caplog.records == []


def test_several_refused_spans(store: TraceStore, plane: _Plane) -> None:
    ids = [f"s{n:02d}" for n in range(40)]
    _queue(store, *ids)
    plane.bad = {"s00", "s01", "s02", "s03", "s20", "s38"}
    _drain()
    assert set(plane.stored) == set(ids) - plane.bad
    assert {i for i, state in _states(store).items() if state == SYNC_KEPT} == plane.bad


@pytest.mark.parametrize("code", [401, 403, 404, 405, 408, 409, 429, 500, 503])
def test_a_problem_with_the_connection_costs_nothing(
    code: int, store: TraceStore, plane: _Plane
) -> None:
    ids = [f"s{n:02d}" for n in range(20)]
    _queue(store, *ids)
    plane.everything = code
    _drain()
    assert set(_states(store).values()) == {SYNC_QUEUED}
    assert {len(post) for post in plane.posts} == {20}  # never split

    plane.everything = None
    _drain()
    assert set(plane.stored) == set(ids)


@pytest.mark.parametrize("code", [400, 413, 422])
def test_a_proxy_that_refuses_everything_costs_nothing(
    code: int, store: TraceStore, plane: _Plane, caplog: pytest.LogCaptureFixture
) -> None:
    """The same status as a bad span, but no span is at fault: nothing was accepted."""
    ids = [f"s{n:03d}" for n in range(500)]
    _queue(store, *ids)
    plane.everything = code
    with caplog.at_level(logging.WARNING, logger=platform_export.__name__):
        _drain()
    assert set(_states(store).values()) == {SYNC_QUEUED}
    assert len(plane.posts) <= 15  # and it does not hammer the plane
    assert "stay queued" in caplog.text

    plane.everything = None
    _drain()
    assert set(plane.stored) == set(ids)


def test_a_refused_span_alone_waits_for_proof(store: TraceStore, plane: _Plane) -> None:
    """With nothing accepted next to it, the span could be fine and the plane at fault."""
    _queue(store, "bad")
    plane.bad = {"bad"}
    _drain(times=2)
    assert _states(store) == {"bad": SYNC_QUEUED}

    _queue(store, "good")
    _drain()
    assert _states(store) == {"bad": SYNC_KEPT, "good": SYNC_ACKED}


@pytest.mark.parametrize("code", [429, 500])
def test_a_plane_that_stops_answering_halfway_loses_nothing(
    code: int, store: TraceStore, plane: _Plane
) -> None:
    ids = [f"s{n:02d}" for n in range(16)]
    _queue(store, *ids)
    plane.bad = {"s00"}
    plane.script = dict.fromkeys(range(3, 6), (code, {}))  # after the newest half got through
    _drain()
    assert set(plane.stored) == set(ids[8:])
    states = _states(store)
    assert {states[i] for i in ids[8:]} == {SYNC_ACKED}
    assert {states[i] for i in ids[:8]} == {SYNC_QUEUED}

    plane.script = {}
    _drain()
    assert set(plane.stored) == set(ids) - {"s00"}
    assert _states(store)["s00"] == SYNC_KEPT


def test_the_trace_limit_still_pauses_while_splitting(store: TraceStore, plane: _Plane) -> None:
    ids = [f"s{n:02d}" for n in range(8)]
    _queue(store, *ids)
    plane.bad = {"s00"}
    plane.script = {2: (201, LIMIT)}
    _drain()
    assert len(plane.posts) == 2  # stopped at once
    assert store.export_pause(platform_export._pause_scope(_connection)) is not None
    _queue(store, "later")
    _drain()
    assert len(plane.posts) == 2


def test_prune_keeps_a_span_that_was_set_aside(store: TraceStore, plane: _Plane) -> None:
    """It exists nowhere but here."""
    _queue(store, "bad", "good")
    plane.bad = {"bad"}
    _drain()
    store.prune_acked(older_than_days=0)
    assert set(_states(store)) == {"bad"}


UNSENDABLE = [
    pytest.param("cut \ud83d", "cut \ufffd", id="half-an-emoji"),
    pytest.param("\ud83d\ude00", "\U0001f600", id="two-halves"),
    pytest.param("a\ude00b", "a\ufffdb", id="second-half-alone"),
    pytest.param(float("nan"), "NaN", id="nan"),
    pytest.param(float("inf"), "Infinity", id="infinity"),
    pytest.param([1.5, {"k\ud83d": float("-inf")}], [1.5, {"k\ufffd": "-Infinity"}], id="nested"),
]


@pytest.mark.parametrize(("value", "sent"), UNSENDABLE)
def test_a_value_json_cannot_carry_is_replaced_and_sent(
    value: Any, sent: Any, store: TraceStore, plane: _Plane
) -> None:
    _queue(store, "odd", attributes={"my.value": value})
    _queue(store, "later")
    _drain()
    assert set(_states(store).values()) == {SYNC_ACKED}
    assert plane.stored["odd"]["attributes"]["my.value"] == sent
    # local.db keeps what was recorded.
    kept = store.get_trace("trace-odd").spans[0].attributes["my.value"]
    assert repr(kept) == repr(json.loads(json.dumps(value)))

    plane.stored.clear()
    store.get_trace("trace-odd").publish()  # raised before
    assert plane.stored["odd"]["attributes"]["my.value"] == sent


@pytest.mark.parametrize("value", ["", "日本語 😀", 0, 1.5, True, None, ["a", 2], {"a": 1}])
def test_what_json_can_carry_is_unchanged(value: Any) -> None:
    assert json_sendable(value) == value
    assert type(json_sendable(value)) is type(value)


def test_a_run_tagged_with_nan_and_the_run_after_it_both_arrive(
    capture_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole path: ``connect()``, two real runs, the background exporter."""
    import fastaiagent as fa

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    reset_tracer()
    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    try:
        Agent(name="scored", llm=FunctionModel(lambda _m: "ok")).run(
            "hi", metadata={"score": float("nan")}
        )
        Agent(name="later", llm=FunctionModel(lambda _m: "ok")).run("hi")
        _connection._platform_processor.force_flush()
    finally:
        fa.disconnect()
        reset_tracer()
        reset_config()
    sent = {s["name"]: s for r in capture_server.ingest_requests for s in r["body"]["spans"]}
    assert {"agent.scored", "agent.later"} <= set(sent)
    assert sent["agent.scored"]["attributes"]["fastaiagent.meta.score"] == "NaN"
