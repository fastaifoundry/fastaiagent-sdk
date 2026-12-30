"""The rules for a trace with no root give one answer, in Python and in SQL (1.115.0).

``fastaiagent.trace.top_steps`` holds each rule twice: the trace page reads loaded spans,
and the list's filters, Home and the CLI read SQL. If the two drift apart, a run has one
status in the list and another on its page.
"""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fastaiagent.trace import top_steps as tops

NAMES = ["agent.a", "chain.c", "llm.openai.m", "tool.t", "guardrail.g"]
#: How a name counts for the label: a run the SDK finished, or a single step.
SINGLE_STEPS = {"llm.openai.m", "tool.t", "guardrail.g"}


def _span(sid: str, parent: str | None, name: str = "llm.openai.m", status: str = "UNSET") -> Any:
    return {"span_id": sid, "parent_span_id": parent, "name": name, "status": status}


def _random_trace(rng: random.Random) -> list[dict[str, Any]]:
    """Up to five spans in start order; a parent is absent, stored earlier, or not stored."""
    spans: list[dict[str, Any]] = []
    for i in range(rng.randint(1, 5)):
        parents: list[str | None] = [None, "", "gone", "gone", "elsewhere"]
        parents += [s["span_id"] for s in spans] * 2
        spans.append(
            _span(
                f"s{i}",
                rng.choice(parents),
                rng.choice(NAMES),
                rng.choice(["UNSET", "UNSET", "OK", "ERROR"]),
            )
        )
    return spans


def _store(path: Path, traces: list[list[dict[str, Any]]]) -> None:
    from fastaiagent.ui.db import init_local_db

    init_local_db(path).close()
    with sqlite3.connect(path) as db:
        for n, spans in enumerate(traces):
            rows = [
                (f"t{n}-{s['span_id']}", f"t{n}", s["parent_span_id"], s["name"], s["status"], i)
                for i, s in enumerate(spans)
            ]
            db.executemany(
                "INSERT INTO spans (span_id, trace_id, parent_span_id, name, status, start_time) "
                "VALUES (?, ?, CASE WHEN ?3 IN ('', NULL) THEN ?3 "
                "WHEN ?3 IS NOT NULL THEN ?2 || '-' || ?3 END, ?4, ?5, "
                "'2026-12-30T10:00:0' || ?6 || '+00:00')",
                rows,
            )


def test_python_and_sql_agree_on_two_thousand_traces(tmp_path: Path) -> None:
    rng = random.Random(1115)
    traces = [_random_trace(rng) for _ in range(2000)]
    path = tmp_path / "local.db"
    _store(path, traces)
    with sqlite3.connect(path) as db:
        whole = db.execute(
            f"SELECT trace_id, {tops.TRACE_NAME_SQL}, {tops.TRACE_STATUS_SQL}, "
            f"{tops.START_MISSING_SQL} FROM spans GROUP BY trace_id"
        ).fetchall()
        for rule, sql in ((tops.top_steps, tops.top_step_sql), (tops.run_steps, tops.run_step_sql)):
            for alias in ("spans", "x"):
                stored = db.execute(
                    f"SELECT x.span_id FROM spans AS x WHERE {sql('x')}"
                    if alias == "x"
                    else f"SELECT span_id FROM spans WHERE {sql()}"
                ).fetchall()
                assert {r[0] for r in stored} == {
                    f"t{n}-{s['span_id']}" for n, spans in enumerate(traces) for s in rule(spans)
                }

    assert len(whole) == len(traces)
    unrooted = 0
    for trace_id, name, status, missing in whole:
        spans = traces[int(trace_id[1:])]
        steps = tops.run_steps(spans)
        unrooted += bool(steps[0]["parent_span_id"])
        if not steps[0]["parent_span_id"]:
            # Several roots in one trace: SQL takes the first by name, as before.
            assert name in {s["name"] for s in steps}
        else:
            assert name == steps[0]["name"], spans
        # OK and UNSET are one status to every reader.
        assert (status == "ERROR") == (tops.run_status(spans) == "ERROR"), spans
        assert bool(missing) == tops.start_missing(spans), spans
    assert 300 < unrooted < 1700  # both kinds were really tried


@pytest.mark.parametrize(
    ("spans", "status", "missing"),
    [
        pytest.param([_span("a", None, "agent.a")], "UNSET", False, id="ordinary run"),
        pytest.param(
            [_span("a", None, "agent.a"), _span("g", "a", "guardrail.g", "ERROR")],
            "UNSET",
            False,
            id="a warning inside an ordinary run",
        ),
        pytest.param([_span("l", "gone"), _span("t", "gone", "tool.t")], "UNSET", True, id="kill"),
        pytest.param(
            [_span("g", "gone", "guardrail.g", "ERROR"), _span("l", "gone")],
            "UNSET",
            True,
            id="a warning in a killed run",
        ),
        pytest.param([_span("g", "gone", "guardrail.g", "ERROR")], "ERROR", True, id="one check"),
        pytest.param(
            [_span("a", "app", "agent.a"), _span("b", "app", "agent.b")],
            "UNSET",
            False,
            id="two runs in one request",
        ),
        pytest.param(
            [_span("a", "app", "agent.a"), _span("b", "app", "agent.b", "ERROR")],
            "ERROR",
            False,
            id="the second run failed",
        ),
        pytest.param(
            [_span("a", "app", "agent.a"), _span("l", "a", status="ERROR")],
            "UNSET",
            False,
            id="a call failed inside a run that did not",
        ),
    ],
)
def test_what_a_trace_says(spans: list[dict[str, Any]], status: str, missing: bool) -> None:
    assert tops.run_status(spans) == status
    assert tops.start_missing(spans) is missing


def test_the_step_that_stands_for_the_run() -> None:
    root = _span("a", None, "agent.a")
    assert tops.run_root([_span("l", "a"), root]) is root
    in_app = _span("a", "app", "agent.a")
    assert tops.run_root([in_app, _span("l", "a")]) is in_app
    assert tops.run_root([_span("l", "gone"), _span("t", "gone", "tool.t")]) is None
    assert tops.run_root([]) is None
