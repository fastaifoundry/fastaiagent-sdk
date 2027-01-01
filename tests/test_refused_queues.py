"""One bad checkpoint, approval event or eval run no longer holds back the ones after it (1.115.0).

The same fault as ``tests/test_refused_spans.py``, in the three other queues. Each sends
its oldest rows as one batch, and a batch that failed because of one row was sent again,
whole, on every later drain. A checkpoint with a ``NaN`` in it stopped every later run
from being restorable; an eval run with a long name stopped every later result.

Nothing may be lost to fix that. A bad key, a rate limit or an outage must cost nothing,
and a restored run must get back the numbers it saved.

Real SQLite, the real senders and a real HTTP server that decides from what each request
carries. On real models and a real plane: ``tests/e2e/test_refused_queues_live.py``.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fastaiagent._internal import outbox
from fastaiagent._internal.config import get_config, reset_config
from fastaiagent._internal.serialization import json_sendable
from fastaiagent.chain.checkpoint import Checkpoint
from fastaiagent.checkpointers import SQLiteCheckpointer, platform_replica
from fastaiagent.client import _connection, _global_connection
from fastaiagent.eval import evaluate
from fastaiagent.eval.platform_export import EvalRunExporter
from fastaiagent.eval.results import record_gate_result
from fastaiagent.eval.scorer import Scorer, ScorerResult
from fastaiagent.trace.hitl_export import HitlEvent, HitlEventExporter, HitlEventStore

HALF = "Great service \ud83d"
WHOLE = "Great service \U0001f600"


class _Plane:
    """A real server that answers from what a request carries."""

    def __init__(self) -> None:
        self.bad: set[str] = set()  # a request that contains one of these texts fails
        self.code = 500  # with this status
        self.down: int | None = None  # every request fails with this status, empty ones too
        self.takes_nothing = False  # only an empty batch succeeds
        self.refuses: dict[str, str] = {}  # id -> reason, named inside a 201
        self.script: dict[int, int] = {}  # request number -> status
        self.raw_answer: bytes | None = None  # the body of every 2xx
        self.posts: list[list[str]] = []
        self.stored: dict[str, dict[str, Any]] = {}
        plane = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _reply(self, code: int, body: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                run = self.path.split("/")[-2]
                mine = [c for c in plane.stored.values() if c.get("execution_id") == run]
                if mine:
                    self._reply(200, json.dumps(mine[-1]).encode())
                else:
                    self._reply(404, b"{}")

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                self._reply(*plane._answer(raw))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _answer(self, raw: bytes) -> tuple[int, bytes]:
        (key, items), *_ = json.loads(raw).items()
        id_key = {"checkpoints": "checkpoint_id", "events": "event_id", "runs": "run_id"}[key]
        ids = [i[id_key] for i in items]
        self.posts.append(ids)
        if self.down is not None:
            return self.down, b"{}"
        if len(self.posts) in self.script:
            return self.script[len(self.posts)], b"{}"
        if items and (self.takes_nothing or any(b.encode() in raw for b in self.bad)):
            # As a framework does, the answer quotes what it refused.
            return self.code, raw
        refused = [{"event_id": i, "reason": self.refuses[i]} for i in ids if i in self.refuses]
        self.stored.update({i[id_key]: i for i in items if i[id_key] not in self.refuses})
        answer = {"ingested": len(ids) - len(refused), "rejections": refused}
        return 201, self.raw_answer or json.dumps(answer).encode()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Plane]:
    server = _Plane()
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    for exporter in (HitlEventExporter, EvalRunExporter):
        monkeypatch.setattr(exporter, "_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(platform_replica, "_BACKOFF_BASE", 0.0)
    monkeypatch.setattr(outbox, "_named", set())
    for name, value in {
        "api_key": "k",
        "target": server.url,
        "project": "p",
        "project_id": None,
        "export_checkpoints": True,
        "export_evals": False,  # recording a verdict must not start its own drain
    }.items():
        # Not ``_connection``: pytest 9.2 cannot undo a change made through that proxy.
        monkeypatch.setattr(_global_connection, name, value)
    reset_config()
    yield server
    server.close()
    reset_config()


# ── checkpoints ────────────────────────────────────────────────────────────


@pytest.fixture
def checkpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SQLiteCheckpointer:
    # Writes do not start a drain of their own; each test drains when it is ready.
    monkeypatch.setattr(platform_replica, "kick", lambda cp: None)
    # Nor does a drain send what an earlier test's store, not yet collected, still holds.
    monkeypatch.setattr(platform_replica, "_REGISTRY", weakref.WeakSet())
    store = SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    store.setup()
    return store


def _save(store: SQLiteCheckpointer, run: str, **parts: Any) -> None:
    store.put(
        Checkpoint(
            checkpoint_id=f"cp-{run}", execution_id=run, chain_name="c", node_id="n", **parts
        )
    )


BAD_VALUES = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="minus-infinity"),
    pytest.param(HALF, id="half-emoji"),
]
PARTS = ["state_snapshot", "node_input", "node_output", "interrupt_context"]


@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("value", BAD_VALUES)
def test_a_checkpoint_json_cannot_carry_holds_nothing_back(
    plane: _Plane, checkpoints: SQLiteCheckpointer, value: Any, part: str
) -> None:
    _save(checkpoints, "bad", **{part: {"value": value}})
    _save(checkpoints, "later", state_snapshot={"value": 1})

    platform_replica.drain_all_sync()

    assert set(plane.stored) == {"cp-bad", "cp-later"}
    assert checkpoints.fetch_unsynced(10) == []


def test_the_background_sender_no_longer_dies(
    plane: _Plane, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint write starts a thread. It used to end in a raw traceback."""
    died: list[str] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: died.append(args.exc_type.__name__))
    store = SQLiteCheckpointer(db_path=str(tmp_path / "own.db"))
    store.setup()
    before = set(threading.enumerate())
    _save(store, "bad", state_snapshot={"value": float("nan")})
    for thread in set(threading.enumerate()) - before:
        thread.join(10)
    platform_replica.drain_all_sync()
    assert died == []
    assert "cp-bad" in plane.stored


def test_a_restored_run_gets_its_numbers_back(
    plane: _Plane, checkpoints: SQLiteCheckpointer, tmp_path: Path
) -> None:
    """The plane holds text where JSON has no number; resume must not see that text. A
    text that only looks like one stays text."""
    state = {
        "score": float("nan"),
        "label": "NaN",
        "rows": [{"low": float("-inf"), "high": 2.5}, [1, float("inf"), "Infinity"]],
    }
    _save(checkpoints, "r", state_snapshot=state, node_output={"value": float("nan")})
    platform_replica.drain_all_sync()

    fresh = SQLiteCheckpointer(db_path=str(tmp_path / "fresh.db"))
    fresh.setup()
    assert platform_replica.restore_from_plane(fresh, "r") is not None
    back = fresh.get_last("r")

    assert back is not None
    assert math.isnan(back.state_snapshot["score"])
    assert back.state_snapshot["label"] == "NaN"
    assert back.state_snapshot["rows"] == [
        {"low": float("-inf"), "high": 2.5},
        [1, float("inf"), "Infinity"],
    ]
    assert math.isnan(back.node_output["value"])


def test_the_number_is_found_under_a_key_that_was_cleaned(
    plane: _Plane, checkpoints: SQLiteCheckpointer
) -> None:
    _save(checkpoints, "r", state_snapshot={HALF: {"v": float("inf")}})
    platform_replica.drain_all_sync()
    back = platform_replica.fetch_latest_from_plane("r")
    assert back is not None
    assert back.state_snapshot == {"Great service \ufffd": {"v": float("inf")}}


def test_an_ordinary_checkpoint_is_sent_as_before(
    plane: _Plane, checkpoints: SQLiteCheckpointer
) -> None:
    state = {"text": f"{WHOLE} \x00 NaN", "n": 1, "f": 0.5, "none": None, "list": [True, {}]}
    _save(checkpoints, "r", state_snapshot=state)
    platform_replica.drain_all_sync()
    sent = plane.stored["cp-r"]
    assert sent["state_snapshot"] == state
    assert "non_finite" not in sent["metadata"]


def test_the_local_checkpoint_keeps_the_original(
    plane: _Plane, checkpoints: SQLiteCheckpointer
) -> None:
    _save(checkpoints, "r", state_snapshot={"n": float("nan"), "t": HALF})
    platform_replica.drain_all_sync()
    kept = checkpoints.get_last("r")
    assert kept is not None
    assert math.isnan(kept.state_snapshot["n"]) and kept.state_snapshot["t"] == HALF


@pytest.mark.parametrize(
    "note", [None, [], [[]], ["x"], [["gone", 1]], [["state_snapshot", "t"]], 5, "ab"]
)
def test_a_note_that_does_not_fit_is_ignored(note: Any) -> None:
    data = {
        "checkpoint_id": "1",
        "state_snapshot": {"t": "hello"},
        "metadata": {"non_finite": note},
    }
    assert platform_replica._wire_to_checkpoint(data).state_snapshot == {"t": "hello"}


# ── approvals and eval results: one sender, so one set of promises ─────────


def run_db() -> str:
    return get_config().resolved_trace_db_path


class _Queue:
    """What the two queues have in common, for the tests below."""

    def __init__(self, add: Callable[..., str], drain: Callable[[], Any], table: str, key: str):
        self.add, self.drain, self._table, self._key = add, drain, table, key

    def states(self) -> dict[str, int]:
        with sqlite3.connect(run_db()) as db:
            return dict(db.execute(f"SELECT {self._key}, synced FROM {self._table}").fetchall())


def _approvals() -> _Queue:
    from fastaiagent._internal.project import safe_get_project_id

    def add(name: str, text: str = "ok") -> str:
        store = HitlEventStore()
        event = HitlEvent(
            event_id=name, run_id=f"run-{name}", event_type="paused", kind="interrupt", reason=text
        )
        store.record(event, safe_get_project_id())
        store.close()
        return name

    return _Queue(add, lambda: HitlEventExporter().export([]), "hitl_events", "event_id")


class _Says(Scorer):
    name = "says"

    def __init__(self, text: str) -> None:
        self.text = text

    def score(self, *args: Any, **kwargs: Any) -> ScorerResult:
        return ScorerResult(score=1.0, passed=True, reason=self.text)


def _evals() -> _Queue:
    def add(name: str, text: str = "ok") -> str:
        case = {"input": "q", "expected_output": "a"}
        run = evaluate(lambda q: "a", [case], scorers=[_Says(text)], run_name=name)
        record_gate_result(run.run_id, gate_outcome="passed")
        # Recorded with export off, so nothing sends it early; queued here instead.
        with sqlite3.connect(run_db()) as db:
            db.execute("UPDATE eval_runs SET synced = 0 WHERE run_id = ?", (run.run_id,))
        return str(run.run_id)

    def drain() -> None:
        _connection.export_evals = True
        try:
            EvalRunExporter().export([])
        finally:
            _connection.export_evals = False

    return _Queue(add, drain, "eval_runs", "run_id")


@pytest.fixture(params=["approvals", "evals"])
def queue(request: pytest.FixtureRequest, plane: _Plane) -> _Queue:
    return _approvals() if request.param == "approvals" else _evals()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_zero_byte_is_sent_as_a_mark(plane: _Plane, queue: _Queue) -> None:
    """The real plane answers 500 to a zero byte, here as the text JSON carries it in."""
    plane.bad = {"\\u0000"}
    bad, later = queue.add("bad", "Great \x00 service"), queue.add("later")
    queue.drain()
    assert queue.states() == {bad: 1, later: 1}
    assert "Great \ufffd service" in json.dumps(plane.stored[bad], ensure_ascii=False)


def test_half_an_emoji_in_a_scorer_reason_holds_nothing_back(plane: _Plane) -> None:
    queue = _evals()
    bad, later = queue.add("bad", HALF), queue.add("later", WHOLE)
    queue.drain()
    assert queue.states() == {bad: 1, later: 1}
    assert plane.stored[bad]["cases"][0]["per_scorer"]["says"]["reason"] == "Great service \ufffd"
    assert plane.stored[later]["cases"][0]["per_scorer"]["says"]["reason"] == WHOLE


@pytest.mark.parametrize("code", [500, 400, 413, 422])
def test_one_item_the_plane_cannot_store_holds_nothing_back(
    plane: _Plane, queue: _Queue, code: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing is given up either: it stays queued, and one warning names it."""
    plane.bad, plane.code = {"UNSTORABLE"}, code
    first = queue.add("first")
    bad = queue.add("bad", "UNSTORABLE secret")
    last = queue.add("last")

    with caplog.at_level(logging.WARNING):
        queue.drain()
        queue.drain()

    assert queue.states() == {first: 1, bad: 0, last: 1}
    said = _warnings(caplog)
    assert len(said) == 1 and "could not store 1" in said[0] and f"HTTP {code}" in said[0]
    assert bad in said[0]
    assert "secret" not in said[0], "the plane's answer quotes content; the warning must not"


def test_it_is_sent_once_the_plane_can_store_it(plane: _Plane, queue: _Queue) -> None:
    plane.bad = {"UNSTORABLE"}
    bad = queue.add("bad", "UNSTORABLE")
    queue.add("later")
    queue.drain()
    plane.bad = set()  # the plane was fixed
    queue.drain()
    assert queue.states()[bad] == 1 and bad in plane.stored


def test_a_bad_item_on_its_own_is_named_too(
    plane: _Plane, queue: _Queue, caplog: pytest.LogCaptureFixture
) -> None:
    """Every run of a project with a long run name fails: no later one proves the plane
    is up. The empty request does."""
    plane.bad = {"UNSTORABLE"}
    bad = queue.add("bad", "UNSTORABLE")
    with caplog.at_level(logging.WARNING):
        queue.drain()
    assert queue.states() == {bad: 0}
    assert len(_warnings(caplog)) == 1


def test_items_are_sent_in_order(plane: _Plane, queue: _Queue) -> None:
    """The plane matches approvals to their pauses by the order they arrive in."""
    plane.bad = {"UNSTORABLE"}
    ids = [queue.add(f"i{n}", "UNSTORABLE" if n == 1 else "ok") for n in range(4)]
    queue.drain()
    assert list(plane.stored) == [ids[0], ids[2], ids[3]]


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_an_outage_costs_one_more_request_and_loses_nothing(
    plane: _Plane, queue: _Queue, code: int, caplog: pytest.LogCaptureFixture
) -> None:
    plane.down = code
    ids = [queue.add(f"i{n}") for n in range(3)]
    with caplog.at_level(logging.WARNING):
        queue.drain()
    assert [len(p) for p in plane.posts] == [3, 3, 3, 0], "three tries, then the empty one"
    assert set(queue.states().values()) == {0}
    assert _warnings(caplog) == []

    plane.down = None
    queue.drain()
    assert queue.states() == dict.fromkeys(ids, 1)


@pytest.mark.parametrize("code", [401, 403, 404, 408, 409, 429])
def test_a_refusal_about_the_connection_is_not_split(
    plane: _Plane, queue: _Queue, code: int
) -> None:
    plane.down = code
    for n in range(3):
        queue.add(f"i{n}")
    queue.drain()
    assert [len(p) for p in plane.posts] == [3]
    assert set(queue.states().values()) == {0}


def test_an_unreachable_plane_is_not_asked_again(
    plane: _Plane, queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue.add("a")
    queue.add("b")
    plane.close()
    monkeypatch.setattr(_global_connection, "target", "http://127.0.0.1:9")
    queue.drain()
    assert plane.posts == []
    assert set(queue.states().values()) == {0}


def test_a_rate_limit_half_way_stops_and_keeps_the_rest(plane: _Plane, queue: _Queue) -> None:
    plane.bad, plane.code = {"UNSTORABLE"}, 422
    ids = [queue.add("bad", "UNSTORABLE")] + [queue.add(f"i{n}") for n in range(3)]
    plane.script = {4: 429}  # the batch, the bad one, a good one, then the limit
    queue.drain()
    assert len(plane.posts) == 4
    assert [queue.states()[i] for i in ids] == [0, 1, 0, 0]


def test_a_plane_that_stores_nothing_is_not_flooded(plane: _Plane) -> None:
    queue = _approvals()
    plane.takes_nothing = True
    for n in range(30):
        queue.add(f"i{n:02}")
    queue.drain()
    assert len(plane.posts) == 3 + 1 + outbox._MAX_FAILED_ALONE
    assert set(queue.states().values()) == {0}


def test_an_ordinary_batch_is_one_request(plane: _Plane, queue: _Queue) -> None:
    ids = [queue.add(f"i{n}", WHOLE) for n in range(3)]
    queue.drain()
    assert plane.posts == [ids]
    assert queue.states() == dict.fromkeys(ids, 1)


# ── approvals: a refusal inside a 201 ──────────────────────────────────────


def test_a_refused_event_is_not_marked_as_sent(
    plane: _Plane, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _approvals()
    plane.refuses = {"bad": "resolver is 300 characters; the column holds 200"}
    queue.add("bad")
    queue.add("good")
    with caplog.at_level(logging.WARNING):
        queue.drain()
        queue.drain()
    assert queue.states() == {"bad": 2, "good": 1}
    assert plane.posts == [["bad", "good"]], "the refusal is final, so it is not sent again"
    said = _warnings(caplog)
    assert len(said) == 1
    assert "'paused' of run run-bad: resolver is 300 characters; the column holds 200" in said[0]


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"stored",
        b"[]",
        b'{"rejections": null}',
        b'{"rejections": 5}',
        b'{"rejections": [{"event_id": ["a"], "reason": "x"}]}',
        b'{"rejections": ["x", {"reason": "no id"}, {"event_id": "someone-elses"}]}',
    ],
)
def test_an_answer_that_names_no_event_of_ours_means_stored(plane: _Plane, answer: bytes) -> None:
    """An older plane says nothing about single events."""
    queue = _approvals()
    plane.raw_answer = answer or b" "
    queue.add("a")
    queue.drain()
    assert queue.states() == {"a": 1}


# ── the cleaning function ──────────────────────────────────────────────────


def test_a_zero_byte_is_kept_unless_asked() -> None:
    """Traces and checkpoints store one; approvals and eval results cannot."""
    value = {"a\x00": ["b\x00", {"c": HALF + "\x00"}]}
    assert json_sendable({"a": "b\x00"}) == {"a": "b\x00"}
    assert json_sendable(value, zero_bytes=False) == {
        "a\ufffd": ["b\ufffd", {"c": "Great service \ufffd\ufffd"}]
    }
