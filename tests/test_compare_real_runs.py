"""What Compare traces says about runs the SDK itself recorded (1.115.0).

``GET /api/traces/compare`` looked for outputs under names no SDK span has, so on real
runs it never said ``different_output``. Its test did not notice: it seeded those names by
hand. Here every trace is written by a real run (scripted model, real SDK), so the names
are the ones the SDK writes. On real models: ``tests/e2e/test_compare_real_runs_live.py``.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import fastaiagent as fa  # noqa: E402
from fastaiagent.guardrail import Guardrail, GuardrailPosition, GuardrailType  # noqa: E402
from fastaiagent.testing import FunctionModel  # noqa: E402

_ids = itertools.count()


@pytest.fixture
def db(isolated_local_db: Path) -> Any:
    from fastaiagent.trace import otel

    otel.reset()
    yield isolated_local_db
    otel.reset()


def _says(text: str) -> FunctionModel:
    return FunctionModel(lambda messages: text)


def _calls(name: str, arguments: dict[str, Any], then: str = "done") -> FunctionModel:
    """Asks for one tool, with a new call id each time as a provider mints one."""

    def reply(messages: Any) -> Any:
        if any(m.role.value == "tool" for m in messages):
            return then
        return "", [{"id": f"call_{next(_ids)}", "name": name, "arguments": arguments}]

    return FunctionModel(reply)


def _order_status(order_id: str) -> str:
    return f"Order {order_id} ships on Friday."


def _broken(why: str) -> str:
    raise ValueError(f"the database is down: {why}")


def _with_tool(fn: Any, name: str, arguments: dict[str, Any], agent: str = "shop") -> fa.Agent:
    return fa.Agent(
        name=agent,
        llm=_calls(name, arguments),
        tools=[fa.FunctionTool(name=name, fn=fn, register=False)],
    )


def _agent(word: str) -> None:
    fa.Agent(name="shop", llm=_says(word)).run("go")


def _streamed(word: str) -> None:
    list(fa.Agent(name="shop", llm=_says(word)).stream("go"))


def _tool(word: str) -> None:
    _with_tool(_order_status, "order_status", {"order_id": word}).run("go")


def _failing_tool(word: str) -> None:
    _with_tool(_broken, "broken", {"why": word}).run("go")


def _chain(word: str) -> None:
    chain = fa.Chain("triage")
    chain.add_node(
        "first", agent=_with_tool(_order_status, "order_status", {"order_id": word}, "first")
    )
    chain.execute({"input": "go"})


def _supervisor(word: str) -> None:
    fa.Supervisor(
        name="team",
        llm=_says(word),
        workers=[fa.Worker(agent=fa.Agent(name="helper", llm=_says("ok")), role="helper")],
    ).run("go")


def _swarm(word: str) -> None:
    fa.Swarm(name="sw", agents=[fa.Agent(name="one", llm=_says(word))], entrypoint="one").run("go")


def _model_error(word: str) -> None:
    def fail(messages: Any) -> Any:
        raise RuntimeError(f"Bad request: {word} (request_id: req_{next(_ids)}abc)")

    with pytest.raises(RuntimeError):
        fa.Agent(name="shop", llm=FunctionModel(fail)).run("go")


KINDS: dict[str, tuple[Callable[[str], None], set[str]]] = {
    # kind: (run it, the spans whose output holds the word)
    "agent": (_agent, {"agent.shop", "llm."}),
    "streamed agent": (_streamed, {"agent.shop", "llm."}),
    "tool": (_tool, {"tool.order_status", "llm."}),
    "failing tool": (_failing_tool, {"tool.broken", "llm."}),
    "chain": (_chain, {"chain.triage", "tool.order_status"}),
    "supervisor": (_supervisor, {"supervisor.team", "llm."}),
    "swarm": (_swarm, {"swarm.sw", "agent.one", "llm."}),
    # A scripted model fails before its own span opens; the live test has a real one.
    "model error": (_model_error, {"agent.shop"}),
}


def _compare(db: Path, run: Callable[[str], None], first: str, second: str) -> list[dict[str, Any]]:
    from fastaiagent.trace import otel
    from fastaiagent.ui.server import build_app

    ids = []
    for word in (first, second):
        run(word)
        otel.get_tracer_provider().force_flush()
        with sqlite3.connect(db) as conn:
            ids.append(
                conn.execute(
                    "SELECT trace_id FROM spans WHERE parent_span_id IS NULL "
                    "ORDER BY start_time DESC LIMIT 1"
                ).fetchone()[0]
            )
    assert ids[0] != ids[1]
    ui = TestClient(build_app(db_path=str(db), no_auth=True))
    answer = ui.get("/api/traces/compare", params={"a": ids[0], "b": ids[1]})
    assert answer.status_code == 200, answer.text
    rows: list[dict[str, Any]] = answer.json()["alignment"]
    assert all(r["span_a"] and r["span_b"] for r in rows), rows
    return rows


@pytest.mark.parametrize("kind", KINDS)
def test_another_result_is_seen(kind: str, db: Path) -> None:
    run, expected = KINDS[kind]
    rows = _compare(db, run, "apple", "pear")
    changed = [r["span_a"]["name"] for r in rows if r["output_changed"]]
    for name in expected:
        assert any(c.startswith(name) for c in changed), (name, changed)


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_result_is_not_called_different(kind: str, db: Path) -> None:
    """Call ids, request ids, times and tracebacks differ in every run."""
    rows = _compare(db, KINDS[kind][0], "apple", "apple")
    assert [r["span_a"]["name"] for r in rows if r["output_changed"]] == []
    assert "different_output" not in {r["match"] for r in rows}


def test_a_rule_that_passes_in_one_run_only(db: Path) -> None:
    rule = Guardrail(
        name="no_pear",
        guardrail_type=GuardrailType.regex,
        position=GuardrailPosition.output,
        config={"pattern": "pear", "should_match": False},
        action="warn",
    )

    def run(word: str) -> None:
        fa.Agent(name="shop", llm=_says(word), guardrails=[rule]).run("go")

    rows = _compare(db, run, "apple", "pear")
    changed = {r["span_a"]["name"] for r in rows if r["output_changed"]}
    assert "guardrail.no_pear" in changed


# ── Speed and content together, and traces from elsewhere: rows written by hand ──


def _row(name: str, ms: int, attributes: dict[str, Any], **more: Any) -> Any:
    from fastaiagent.ui.routes.traces import SpanRow

    return SpanRow(
        span_id=f"s{next(_ids)}",
        trace_id="t",
        parent_span_id=None,
        name=name,
        start_time="2026-12-30T10:00:00+00:00",
        end_time=f"2026-12-30T10:00:{ms // 1000:02d}.{ms % 1000:03d}000+00:00",
        status="OK",
        attributes=attributes,
        events=more.get("events", []),
    )


def _marks(a: Any, b: Any) -> tuple[str, bool]:
    from fastaiagent.ui.routes.traces import _align_spans

    (row,) = _align_spans([a], [b])
    return row["match"], row["output_changed"]


@pytest.mark.parametrize(("ms", "speed"), [(3000, "slower"), (200, "faster"), (1000, None)])
def test_speed_keeps_its_mark_and_no_longer_hides_the_change(ms: int, speed: str | None) -> None:
    def llm(text: str, ms: int) -> Any:
        return _row("llm.x", ms, {"gen_ai.response.content": text})

    assert _marks(llm("yes", 1000), llm("no", ms)) == (speed or "different_output", True)
    assert _marks(llm("yes", 1000), llm("yes", ms)) == (speed or "same", False)


def test_a_span_on_one_side_has_no_change_to_report() -> None:
    from fastaiagent.ui.routes.traces import _align_spans

    rows = _align_spans([_row("tool.a", 1, {})], [_row("tool.b", 1, {})])
    assert [(r["match"], r["output_changed"]) for r in rows] == [
        ("new_in_a", None),
        ("new_in_b", None),
    ]


@pytest.mark.parametrize(
    "name",
    [
        "gen_ai.completion",
        "gen_ai.response.text",
        "fastaiagent.gen_ai.response.text",
        "fastaiagent.decision.answers",
        "fastaiagent.playground.output",
        "memory.snippets",
        "retrieval.doc_ids",
        "tool.output",
        "output",
    ],
)
def test_other_kinds_of_output(name: str) -> None:
    a, b = json.dumps(["one"]), json.dumps(["two"])
    assert _marks(_row("x", 5, {name: a}), _row("x", 5, {name: b})) == ("different_output", True)
    assert _marks(_row("x", 5, {name: a}), _row("x", 5, {name: '[ "one" ]'})) == ("same", False)


def test_metadata_is_not_output() -> None:
    a = {"agent.output": "hi", "agent.execution_id": "1", "gen_ai.response.id": "r1"}
    b = {"agent.output": "hi", "agent.execution_id": "2", "gen_ai.response.id": "r2"}
    assert _marks(_row("agent.x", 5, a), _row("agent.x", 5, b)) == ("same", False)
