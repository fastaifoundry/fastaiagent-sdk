"""What a trace cost, when a model call in it has no known price (1.115.0).

The export said ``total_cost: 0.0`` for a run on a model with no price, the same as for a run that
was free, and a partial sum for a trace with one priced and one unpriced call. ``cost_known`` now
tells them apart, in the export and in the Local UI. ``total_cost`` also lost its last digits.

Real SQLite files, the real UI app and the real command. On both models and with the plane:
``tests/e2e/test_export_cost_live.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from fastaiagent.cli.main import app  # noqa: E402
from fastaiagent.trace.storage import TraceStore  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

COST = "fastaiagent.cost.total_usd"


def _call(model: str, cost: float | None = None, tokens: tuple[int, int] = (10, 5)) -> dict:
    said = {} if cost is None else {COST: cost}
    return {
        "gen_ai.request.model": model,
        "gen_ai.usage.input_tokens": tokens[0],
        "gen_ai.usage.output_tokens": tokens[1],
        **said,
    }


HAIKU = _call("claude-haiku-5-5", 4.5e-06)
MINI = _call("gpt-5.4-mini", 3.075e-05)
PRIVATE = _call("our-private-model")

#: name -> (root attributes, model calls, total_cost, cost_known)
TRACES: dict[str, tuple[dict[str, Any], list[dict[str, Any]], float, bool]] = {
    "priced": ({}, [HAIKU], 4.5e-06, True),
    "both-priced": ({}, [HAIKU, MINI], 3.525e-05, True),
    "no-price": ({}, [PRIVATE], 0.0, False),
    "mixed": ({}, [HAIKU, PRIVATE], 4.5e-06, False),
    # A knowledge base search: no model call, so nothing is missing from the sum.
    "no-model-call": ({}, [], 0.0, True),
    # A call that failed before the model answered has no tokens to price.
    "failed-call": ({}, [{"gen_ai.request.model": "our-private-model"}], 0.0, True),
    # The model answered, but the provider did not say how many tokens it took.
    "no-tokens": (
        {},
        [HAIKU, {"gen_ai.request.model": "gpt-5.4-mini", "gen_ai.response.finish_reason": "stop"}],
        4.5e-06,
        False,
    ),
    # A scripted model in an offline test says 0 tokens, and is free.
    "scripted": (
        {},
        [
            HAIKU,
            {**_call("function-model", tokens=(0, 0)), "gen_ai.response.finish_reason": "stop"},
        ],
        4.5e-06,
        True,
    ),
    # A rerun that plays a saved reply back calls no model.
    "played-back": (
        {},
        [
            {
                "gen_ai.request.model": "gpt-5.4-mini",
                "gen_ai.response.finish_reason": "stop",
                "replay.mode": "recorded",
            }
        ],
        0.0,
        True,
    ),
    # An old trace: the cost was not saved, so it is worked out from the tokens.
    "estimated": ({}, [_call("gpt-4o-mini", tokens=(1_000_000, 0))], 0.15, True),
    # The run said its own cost and no call has one: that is the cost.
    "run-cost": ({"agent.cost_usd": 0.02}, [PRIVATE], 0.02, True),
}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "local.db"
    store = TraceStore(db_path=str(path))
    for trace, (root, calls, _, _) in TRACES.items():
        steps = [("agent.shop", None, root)]
        steps += [(f"llm.{i}", "agent.shop", call) for i, call in enumerate(calls)]
        for i, (name, parent, attributes) in enumerate(steps):
            store._db.execute(
                "INSERT INTO spans (span_id, trace_id, parent_span_id, name, start_time, end_time,"
                " status, attributes, events) VALUES (?, ?, ?, ?, ?, ?, 'OK', ?, '[]')",
                (
                    f"{trace}-{name}",
                    trace,
                    f"{trace}-{parent}" if parent else None,
                    name,
                    f"2026-12-29T10:00:0{i}+00:00",
                    f"2026-12-29T10:00:0{i + 1}+00:00",
                    json.dumps(attributes),
                ),
            )
    return path


@pytest.fixture
def ui(db: Path) -> TestClient:
    return TestClient(build_app(db_path=str(db), no_auth=True))


@pytest.mark.parametrize("trace", TRACES)
def test_the_export_says_whether_the_cost_is_all_of_it(trace: str, ui: TestClient) -> None:
    _, _, cost, known = TRACES[trace]
    exported = ui.get(f"/api/traces/{trace}/export").json()["trace"]
    assert (exported["total_cost"], exported["cost_known"]) == (cost, known)


@pytest.mark.parametrize("trace", TRACES)
def test_the_command_writes_what_the_button_downloads(
    trace: str, ui: TestClient, db: Path, tmp_path: Path
) -> None:
    out = tmp_path / "trace.json"
    done = CliRunner().invoke(
        app, ["export-trace", "--trace-id", trace, "--output", str(out), "--db", str(db)]
    )
    assert done.exit_code == 0, done.output
    written, downloaded = json.loads(out.read_text()), ui.get(f"/api/traces/{trace}/export").json()
    assert "cost_known" in written["trace"]
    assert (written["trace"], written["spans"]) == (downloaded["trace"], downloaded["spans"])


@pytest.mark.parametrize("trace", TRACES)
def test_the_local_ui_says_the_same_as_the_export(trace: str, ui: TestClient) -> None:
    _, _, cost, known = TRACES[trace]
    (row,) = [r for r in ui.get("/api/traces").json()["rows"] if r["trace_id"] == trace]
    page = ui.get(f"/api/traces/{trace}").json()
    for shown in (row, page):
        assert shown["total_cost_usd"] == (pytest.approx(cost) if cost else None)
        assert shown["cost_known"] is known


def test_a_step_keeps_the_digits_of_its_cost(ui: TestClient) -> None:
    spans = ui.get("/api/traces/both-priced/export").json()["spans"]
    assert [s["cost"] for s in spans] == [None, 4.5e-06, 3.075e-05]
