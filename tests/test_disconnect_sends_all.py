"""``disconnect()`` sends everything that still waits (1.115.0).

The background sender tried during an outage, failed, and had nothing left to start it
again. So with the plane back, ``disconnect()`` sent nothing: not the trace, not the
approval, not the eval result. They went out only if a later program on the same machine
ran an agent. An approval or eval recorded just before ``disconnect()`` was lost to the
same end, on a healthy plane.

What must not change: nothing is dropped while the plane is down, and a plane that is down
is not asked over and over.

Real SQLite, the real senders and a real local HTTP server. On real models and a real
plane: ``tests/e2e/test_disconnect_live.py``.
"""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent.client import _global_connection
from fastaiagent.eval import evaluate
from fastaiagent.eval.platform_export import EvalRunExporter
from fastaiagent.eval.results import record_gate_result
from fastaiagent.trace import otel, trace_context
from fastaiagent.trace.hitl_export import HitlEventExporter, record_resolution_event
from fastaiagent.trace.platform_export import PlatformSpanExporter
from tests.conftest import CaptureServer


class _Plane(CaptureServer):
    """Answers from what it is asked, and can be down."""

    down = False
    code = 503  # what it answers while down
    takes_one: str | None = None  # goes down after it accepted one request to this path
    bad: str | None = None  # a request that carries this name gets a 422
    answer: bytes = b'{"ingested": 1}'

    def _next_response(self) -> tuple[int, bytes, str, dict[str, str]]:
        request = self.requests[-1]
        kind = "application/json"
        if request["method"] == "GET":
            return 200, b"{}", kind, {}
        if self.down:
            return self.code, b"{}", kind, {}
        if self.bad and self.bad in request.raw.decode():  # type: ignore[attr-defined]
            return 422, b"{}", kind, {}
        if self.takes_one and request["path"].endswith(self.takes_one):
            self.down = True
        return 200, self.answer, kind, {}


@pytest.fixture
def plane() -> Iterator[_Plane]:
    server = _Plane()
    server.start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _own_state(isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for exporter in (PlatformSpanExporter, HitlEventExporter, EvalRunExporter):
        monkeypatch.setattr(exporter, "_BACKOFF_BASE", 0.0)
    fa.disconnect()
    otel.reset()
    yield
    fa.disconnect()
    otel.reset()


def _connect(plane: _Plane, **kwargs: Any) -> None:
    kwargs = {"export_checkpoints": False, **kwargs}
    fa.connect(api_key="k", target=plane.url, auto_register=False, **kwargs)


def _trace(name: str) -> None:
    with trace_context(name):
        pass


def _approval(name: str) -> None:
    record_resolution_event(run_id=name, approved=True, resolver="Sam")


def _eval(name: str) -> None:
    case = {"input": "q", "expected_output": "a"}
    run = evaluate(lambda _q: "a", [case], scorers=["exact_match"], run_name=name)
    record_gate_result(run.run_id, gate_outcome="passed")


#: record one, its table, the endpoint, the key of the items, the field with the name
KINDS = {
    "traces": (_trace, "spans", "/traces/ingest", "spans", "name"),
    "approvals": (_approval, "hitl_events", "/hitl/events", "events", "run_id"),
    "evals": (_eval, "eval_runs", "/eval/runs/ingest", "runs", "run_name"),
}
EXPORTERS = {
    "traces": PlatformSpanExporter,
    "approvals": HitlEventExporter,
    "evals": EvalRunExporter,
}
every_kind = pytest.mark.parametrize("kind", KINDS)


def _posts(plane: _Plane, kind: str) -> list[list[str]]:
    """The names in each request of this kind."""
    _, _, path, key, field = KINDS[kind]
    return [
        [item[field] for item in r["body"][key]]
        for r in list(plane.requests)
        if r["path"].endswith(path)
    ]


def _waiting(db: Path, kind: str) -> int:
    with sqlite3.connect(db) as conn:
        query = f"SELECT count(*) FROM {KINDS[kind][1]} WHERE synced = 0"
        return int(conn.execute(query).fetchone()[0])


def _during_an_outage(plane: _Plane, kind: str, names: list[str]) -> None:
    """Record while the plane is down, until the background tries have ended."""
    plane.down = True
    for name in names:
        KINDS[kind][0](name)
    otel.get_tracer_provider().force_flush()
    for thread in threading.enumerate():
        if "_kick_drain" in thread.name:
            thread.join(10)
    assert _posts(plane, kind), "it was tried"
    plane.down = False
    plane.requests.clear()


# ── after an outage ────────────────────────────────────────────────────────


@every_kind
def test_what_waits_after_an_outage_is_sent(
    kind: str, plane: _Plane, isolated_local_db: Path
) -> None:
    _connect(plane)
    _during_an_outage(plane, kind, ["a"])
    assert _waiting(isolated_local_db, kind) == 1
    fa.disconnect()
    assert _posts(plane, kind) == [["a"]]
    assert _waiting(isolated_local_db, kind) == 0


@every_kind
def test_a_backlog_longer_than_one_request_is_sent_in_order(
    kind: str, plane: _Plane, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(EXPORTERS[kind], "_DRAIN_LIMIT", 3)
    _connect(plane)
    names = [f"n{i}" for i in range(8)]
    _during_an_outage(plane, kind, names)
    fa.disconnect()
    assert _posts(plane, kind) == [names[:3], names[3:6], names[6:]]
    assert _waiting(isolated_local_db, kind) == 0


@every_kind
def test_a_later_program_sends_it_without_running_an_agent(
    kind: str, plane: _Plane, isolated_local_db: Path
) -> None:
    _connect(plane)
    _during_an_outage(plane, kind, ["a"])
    plane.down = True
    fa.disconnect()
    plane.down = False
    plane.requests.clear()
    _connect(plane)
    fa.disconnect()
    assert _posts(plane, kind) == [["a"]]


@pytest.mark.parametrize("count", [512, 1501])
def test_many_spans_at_once_leave_none_behind(
    count: int, plane: _Plane, isolated_local_db: Path
) -> None:
    """A full buffer of 512 went out as one request of 500.

    Each one arrives, not each one once: on a slow disk a batch can wait too long to be
    marked as sent, and then goes out again. The plane skips what it has.
    """
    _connect(plane)
    for i in range(count):
        _trace(f"s{i}")
    fa.disconnect()
    got = {n for post in _posts(plane, "traces") for n in post}
    assert got == {f"s{i}" for i in range(count)}
    assert _waiting(isolated_local_db, "traces") == 0


def test_turning_traces_off_sends_what_waits_first(plane: _Plane, isolated_local_db: Path) -> None:
    _connect(plane)
    _during_an_outage(plane, "traces", ["a"])
    _connect(plane, export_traces=False)
    assert _posts(plane, "traces") == [["a"]]


# ── just before disconnect ─────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["approvals", "evals"])
def test_what_is_recorded_just_before_is_sent(
    kind: str, plane: _Plane, isolated_local_db: Path
) -> None:
    plane.delay = 0.05
    for i in range(4):
        _connect(plane)
        KINDS[kind][0](f"n{i}")
        fa.disconnect()
        assert _waiting(isolated_local_db, kind) == 0
    assert {n for post in _posts(plane, kind) for n in post} == {"n0", "n1", "n2", "n3"}


@pytest.mark.parametrize("at_exit", [False, True], ids=["last-line", "exit-hook"])
def test_a_program_that_ends_has_sent_everything(
    at_exit: bool, plane: _Plane, isolated_local_db: Path
) -> None:
    plane.delay = 0.1
    script = f"""
import atexit
import fastaiagent as fa
from tests.test_disconnect_sends_all import KINDS
fa.connect(api_key="k", target={plane.url!r}, auto_register=False)
if {at_exit}:
    atexit.register(fa.disconnect)
for kind, (record, *_) in KINDS.items():
    record("nightly-" + kind)
if not {at_exit}:
    fa.disconnect()
"""
    root = str(Path(__file__).parents[1])
    env = {**os.environ, "PYTHONPATH": root}
    ended = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env, timeout=60, capture_output=True
    )
    assert ended.returncode == 0 and b"Traceback" not in ended.stderr, ended.stderr
    for kind in KINDS:
        assert any("nightly-" + kind in post for post in _posts(plane, kind))
        assert _waiting(isolated_local_db, kind) == 0


# ── the plane does not take it ─────────────────────────────────────────────


@every_kind
def test_a_plane_that_is_still_down_is_tried_once_and_nothing_is_lost(
    kind: str, plane: _Plane, isolated_local_db: Path
) -> None:
    _connect(plane)
    _during_an_outage(plane, kind, ["a", "b"])
    plane.down = True
    fa.disconnect()
    sent = [post for post in _posts(plane, kind) if post]  # an empty one asks if it is up
    assert sent == [["a", "b"]] * 3, "one export: three attempts, as in the background"
    assert _waiting(isolated_local_db, kind) == 2


def test_a_run_and_then_disconnect_on_a_plane_that_is_down_tries_once(plane: _Plane) -> None:
    """The flush has just tried; asking again would double the wait."""
    _connect(plane)
    plane.down = True
    _trace("a")
    fa.disconnect()
    assert _posts(plane, "traces") == [["a"]] * 3


@every_kind
def test_a_plane_that_goes_down_midway_keeps_what_it_took(
    kind: str, plane: _Plane, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(EXPORTERS[kind], "_DRAIN_LIMIT", 2)
    _connect(plane)
    _during_an_outage(plane, kind, ["a", "b", "c", "d", "e", "f"])
    plane.takes_one = KINDS[kind][2]
    fa.disconnect()
    posts = [post for post in _posts(plane, kind) if post]
    assert posts == [["a", "b"]] + [["c", "d"]] * 3
    assert _waiting(isolated_local_db, kind) == 4


@every_kind
def test_a_wrong_key_is_tried_once(kind: str, plane: _Plane, isolated_local_db: Path) -> None:
    _connect(plane)
    _during_an_outage(plane, kind, ["a"])
    plane.down, plane.code = True, 401
    fa.disconnect()
    assert _posts(plane, kind) == [["a"]]
    assert _waiting(isolated_local_db, kind) == 1


@every_kind
def test_one_the_plane_refuses_does_not_keep_disconnect_waiting(
    kind: str, plane: _Plane, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(EXPORTERS[kind], "_DRAIN_LIMIT", 3)
    _connect(plane)
    _during_an_outage(plane, kind, ["bad", "a", "b", "c", "d"])
    plane.bad = '"bad"'
    fa.disconnect()
    taken = {n for post in _posts(plane, kind) if "bad" not in post for n in post}
    assert taken == {"a", "b", "c", "d"}
    assert _waiting(isolated_local_db, kind) == (0 if kind == "traces" else 1), "kept, or queued"
    assert len(_posts(plane, kind)) < 12


def test_at_the_trace_limit_nothing_more_is_sent(
    plane: _Plane, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PlatformSpanExporter, "_DRAIN_LIMIT", 2)
    _connect(plane)
    _during_an_outage(plane, "traces", ["a", "b", "c", "d"])
    plane.answer = b'{"limit_reached": true, "resets_at": "2999-01-01T00:00:00Z"}'
    fa.disconnect()
    assert _posts(plane, "traces") == [["a", "b"]]


def test_a_plane_that_hangs_is_waited_for_once(
    plane: _Plane, isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approvals and evals are sent beside the traces, not after them."""
    _connect(plane)
    for kind in KINDS:
        _during_an_outage(plane, kind, ["a"])
    for exporter in EXPORTERS.values():
        monkeypatch.setattr(exporter, "_TIMEOUT", 0.5)
    with socket.socket() as hangs:  # takes the connection and never answers
        hangs.bind(("127.0.0.1", 0))
        hangs.listen(16)
        url = f"http://127.0.0.1:{hangs.getsockname()[1]}"
        monkeypatch.setattr(_global_connection, "target", url)
        start = time.monotonic()
        fa.disconnect()
        took = time.monotonic() - start
    assert 1.4 < took < 2.6, "three attempts of 0.5 s each, for all of them together"
    assert all(_waiting(isolated_local_db, kind) for kind in KINDS)


# ── what is switched off stays off ─────────────────────────────────────────


def test_a_switch_that_is_off_is_respected(plane: _Plane, isolated_local_db: Path) -> None:
    _connect(plane)
    for kind in KINDS:
        _during_an_outage(plane, kind, ["a"])
    fa.disconnect()
    plane.requests.clear()

    _connect(plane, export_traces=False, export_evals=False)
    _trace("t")
    _eval("e")
    fa.disconnect()
    assert not _posts(plane, "traces") and not _posts(plane, "evals")


def test_without_a_connection_nothing_is_sent_or_created(
    plane: _Plane, isolated_local_db: Path
) -> None:
    fa.disconnect()
    assert not plane.requests and not isolated_local_db.exists()


def test_it_ends_while_other_threads_go_on_recording(
    plane: _Plane, isolated_local_db: Path
) -> None:
    _connect(plane)
    done = threading.Event()

    def work() -> None:
        while not done.wait(0.001):
            _trace("t")

    workers = [threading.Thread(target=work) for _ in range(3)]
    for worker in workers:
        worker.start()
    closing = threading.Thread(target=fa.disconnect)
    closing.start()
    closing.join(20)
    ended = not closing.is_alive()
    done.set()
    for worker in workers:
        worker.join()
    assert ended
