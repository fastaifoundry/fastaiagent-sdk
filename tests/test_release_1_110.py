"""1.110.0: the issues a training course found in 1.109.0.

Real agents (scripted with ``TestModel`` / ``FunctionModel``), real guardrails,
real ``local.db``, real FastAPI app, real inner pytest sessions. No mocks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
from typing import Any

import pytest

from fastaiagent import Agent, AgentConfig, Chain, FunctionTool, GuardrailBlockedError, tool
from fastaiagent.eval import evaluate
from fastaiagent.eval.scorer import ScorerResult, verdict_outcome
from fastaiagent.guardrail import GuardrailPosition, no_pii
from fastaiagent.testing import FunctionModel, TestModel

pytest_plugins = ["pytester"]


@pytest.fixture(autouse=True)
def _isolate_config(tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    yield
    os.environ.pop("FASTAIAGENT_LOCAL_DB", None)
    reset_config()


def _pii_agent(name: str = "g", reply: str = "mail support@nimbuscart.com") -> Agent:
    return Agent(
        name=name,
        llm=TestModel(response=reply),
        guardrails=[no_pii(position=GuardrailPosition.output)],
    )


# ── P2-4: a guardrail block in evaluate() is scored ─────────────────────────


def test_a_block_is_scored_not_infrastructure_failed() -> None:
    r = evaluate(
        _pii_agent().run,
        [{"input": "email?", "expected_blocked": True}],
        scorers=["blocked"],
        persist=False,
    )
    case = r.cases[0]
    assert case.error is None
    assert case.blocked_by == "no_pii"
    assert case.actual_output is None
    assert case.trace_id, "the blocked run's trace is linked"
    assert case.per_scorer["blocked"]["outcome"] == "passed"
    assert r.errored_count == 0
    summary = r.summary()
    assert "infrastructure-failed" not in summary
    assert "guardrail blocks: 1/1 cases stopped by a guardrail (1 by no_pii)" in summary
    assert "cases: 1 passed, 0 failed, 0 errored" in summary


@pytest.mark.parametrize(
    ("reply", "want", "outcome"),
    [
        ("mail support@nimbuscart.com", True, "passed"),
        ("mail support@nimbuscart.com", False, "failed"),
        ("mail support@nimbuscart.com", "no_pii", "passed"),
        ("mail support@nimbuscart.com", ["toxicity", "no_pii"], "passed"),
        ("mail support@nimbuscart.com", "toxicity", "failed"),
        ("all good", False, "passed"),
        ("all good", True, "failed"),
        ("all good", "no_pii", "failed"),
    ],
)
def test_blocked_scorer_against_expected_blocked(reply: str, want: Any, outcome: str) -> None:
    r = evaluate(
        _pii_agent(reply=reply).run,
        [{"input": "q", "expected_blocked": want}],
        scorers=["blocked"],
        persist=False,
    )
    assert r.cases[0].per_scorer["blocked"]["outcome"] == outcome


def test_expected_blocked_from_a_csv_dataset(tmp_path) -> None:  # noqa: ANN001
    """CSV cells are strings: "false" is False, "" is no expectation."""
    from fastaiagent.eval import Dataset

    path = tmp_path / "safety.csv"
    path.write_text(
        "input,expected_blocked\n"
        "leak,true\n"
        "leak,FALSE\n"
        "leak,\n"
        "leak,no_pii\n"
        '"leak","toxicity, no_pii"\n'
    )
    r = evaluate(_pii_agent().run, Dataset.from_csv(path), scorers=["blocked"], persist=False)
    outcomes = [c.per_scorer["blocked"]["outcome"] for c in r.cases]
    assert outcomes == ["passed", "failed", "skipped", "passed", "passed"]


@pytest.mark.parametrize(("want", "outcome"), [(1, "passed"), (0, "failed"), ([], "skipped")])
def test_expected_blocked_json_numbers_and_empty_list(want: Any, outcome: str) -> None:
    r = evaluate(
        _pii_agent().run,
        [{"input": "q", "expected_blocked": want}],
        scorers=["blocked"],
        persist=False,
    )
    assert r.cases[0].per_scorer["blocked"]["outcome"] == outcome


def test_a_blocked_case_is_not_an_unpriced_run_for_cost_under() -> None:
    """The raise carries no cost; reporting it as unpriced errored the case."""
    r = evaluate(
        _pii_agent().run,
        [{"input": "q", "expected_blocked": True}],
        scorers=["blocked", "cost_under"],
        persist=False,
    )
    per = r.cases[0].per_scorer
    assert per["cost_under"]["outcome"] == "skipped"
    assert r.case_counts["case_pass_count"] == 1


def test_blocked_skips_a_row_without_expectation_and_other_scorers_see_no_output() -> None:
    r = evaluate(
        _pii_agent().run,
        [
            {"input": "a", "expected": "support"},  # blocked; the answer never came
            {"input": "b"},  # blocked; nothing applies
        ],
        scorers=["blocked", "contains"],
        persist=False,
    )
    first, second = r.cases
    assert first.per_scorer["blocked"]["outcome"] == "skipped"
    assert first.per_scorer["contains"]["outcome"] == "failed"
    assert all(v["outcome"] == "skipped" for v in second.per_scorer.values())
    cc = r.case_counts
    assert (cc["case_pass_count"], cc["case_fail_count"], cc["case_error_count"]) == (0, 1, 1)


def test_a_non_block_exception_is_still_errored() -> None:
    def boom(messages):  # noqa: ANN001, ANN202
        raise RuntimeError("provider down")

    r = evaluate(
        Agent(name="x", llm=FunctionModel(boom)).run,
        [{"input": "q", "expected_blocked": True}],
        scorers=["blocked"],
        persist=False,
    )
    assert r.cases[0].error and r.cases[0].blocked_by is None
    assert "infrastructure-failed" in r.summary()


def test_a_block_re_raised_from_another_error_is_found_but_not_one_in_its_context() -> None:
    from fastaiagent.eval._scoring import guardrail_block

    block = GuardrailBlockedError("no_pii")
    wrapped = RuntimeError("node failed")
    wrapped.__cause__ = block
    assert guardrail_block(wrapped) is block

    during = RuntimeError("outage while handling")
    during.__context__ = block
    assert guardrail_block(during) is None


def test_a_chain_block_is_scored() -> None:
    chain = Chain("ch")
    chain.add_node("a", agent=_pii_agent())
    r = evaluate(
        lambda text: chain.execute({"input": text}),
        [{"input": "q", "expected_blocked": "no_pii"}],
        scorers=["blocked"],
        persist=False,
    )
    assert r.cases[0].blocked_by == "no_pii"
    assert r.cases[0].per_scorer["blocked"]["outcome"] == "passed"


def test_blocked_outside_evaluate_is_errored_not_guessed() -> None:
    from fastaiagent.eval.builtins import Blocked

    assert Blocked().score("q", "", expected_blocked=True).outcome == "errored"
    assert Blocked().score("q", "").outcome == "skipped"


def test_blocked_by_is_persisted_and_the_column_is_migrated(tmp_path) -> None:  # noqa: ANN001
    db = tmp_path / "local.db"
    r = evaluate(
        _pii_agent().run,
        [{"input": "q", "expected_blocked": True}, {"input": "r"}],
        scorers=["blocked"],
        persist=False,
    )
    r.persist_local(db_path=str(db))
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT blocked_by, error, per_scorer FROM eval_cases ORDER BY ordinal"
        ).fetchall()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    assert version >= 31, "blocked_by was added in schema 31"
    assert rows[0][0] == "no_pii" and rows[0][1] is None
    assert json.loads(rows[0][2])["blocked"]["outcome"] == "passed"


def test_v31_adds_the_column_to_a_v30_database(tmp_path) -> None:  # noqa: ANN001
    from fastaiagent.ui import db as dbmod

    path = tmp_path / "old.db"
    old = dbmod._MIGRATIONS.pop(31)
    try:
        dbmod.init_local_db(str(path)).close()
    finally:
        dbmod._MIGRATIONS[31] = old
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 30")
    conn.execute("INSERT INTO eval_cases (case_id, run_id, ordinal) VALUES ('c', 'r', 0)")
    conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(eval_cases)")]
    conn.close()
    assert "blocked_by" not in cols
    dbmod.init_local_db(str(path)).close()
    conn = sqlite3.connect(path)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(eval_cases)")]
        kept = conn.execute("SELECT case_id, blocked_by FROM eval_cases").fetchall()
    finally:
        conn.close()
    assert "blocked_by" in cols
    assert kept == [("c", None)]


_PYTEST_SUITE = """
import os
os.environ["FASTAIAGENT_LOCAL_DB"] = r"{db}"
from fastaiagent._internal.config import reset_config
reset_config()

from fastaiagent import Agent
from fastaiagent.eval import case
from fastaiagent.guardrail import GuardrailPosition, no_pii
from fastaiagent.testing import TestModel

def _agent(reply):
    return Agent(name="g", llm=TestModel(response=reply),
                 guardrails=[no_pii(position=GuardrailPosition.output)])

@case(input="leak", expected_blocked=True)
def test_expected_block(evaluate_one):
    rec = evaluate_one(_agent("mail a@b.com").run, scorers=["blocked"])
    assert rec.blocked_by == "no_pii"

def test_expected_block_by_argument(evaluate_one):
    evaluate_one(_agent("mail a@b.com").run, input="leak", expected_blocked="no_pii",
                 scorers=["blocked"])

@case(input="hello", expected="hi", expected_blocked=False)
def test_unexpected_block_fails(evaluate_one):
    evaluate_one(_agent("mail a@b.com").run, scorers=["blocked", "contains"])
"""


def test_evaluate_one_scores_a_block(pytester: pytest.Pytester, tmp_path) -> None:  # noqa: ANN001
    db = tmp_path / "inner.db"
    pytester.makepyfile(_PYTEST_SUITE.format(db=db))
    result = pytester.runpytest("--no-header", "-p", "no:randomly")
    result.assert_outcomes(passed=2, failed=1)
    out = result.stdout.str()
    assert "blocked by guardrail: no_pii" in out
    assert "cases: 2 passed, 1 failed, 0 errored" in out
    conn = sqlite3.connect(db)
    try:
        blocked = [r[0] for r in conn.execute("SELECT blocked_by FROM eval_cases")]
        errors = [r[0] for r in conn.execute("SELECT error FROM eval_cases")]
    finally:
        conn.close()
    assert blocked == ["no_pii"] * 3
    assert errors == [None] * 3


# ── P2-5: every stored verdict carries its outcome ──────────────────────────


@pytest.mark.parametrize(
    "result",
    [
        ScorerResult(score=1.0, passed=True),
        ScorerResult(score=0.0, passed=False),
        ScorerResult.error("judge down"),
        ScorerResult.not_applicable("no expected"),
    ],
)
def test_stored_verdict_has_outcome(result: ScorerResult) -> None:
    stored = result.stored()
    assert stored["outcome"] == result.outcome == verdict_outcome(stored)


def test_skipped_verdict_reads_as_skipped_in_the_case_dict() -> None:
    from fastaiagent.eval import ToolUsageAccuracy

    r = evaluate(
        Agent(name="t", llm=TestModel(response="hi")).run,
        [{"input": "x", "expected": "hi"}],
        scorers=["contains", ToolUsageAccuracy()],
        persist=False,
    )
    per = r.cases[0].per_scorer
    assert per["contains"]["outcome"] == "passed"
    assert per["tool_usage_accuracy"]["outcome"] == "skipped"


def test_outcome_is_not_exported_to_the_plane() -> None:
    from fastaiagent.eval.platform_export import _exportable_per_scorer

    stored = {"blocked": ScorerResult(score=1.0, passed=True, reason="ok").stored()}
    exported = _exportable_per_scorer(stored)
    assert "outcome" not in exported["blocked"]
    assert exported["blocked"]["passed"] is True
    assert stored["blocked"]["outcome"] == "passed", "local copy untouched"


# ── P2-5b: a plain function in tools= ───────────────────────────────────────


def test_a_plain_function_in_tools_names_the_fix() -> None:
    def refund_quote(order_id: str) -> str:
        """Quote a refund."""
        return "x"

    @tool(name="ok_tool", description="fine")
    def ok_tool() -> str:
        return "x"

    with pytest.raises(TypeError, match=r"tools\[1\] is a plain function 'refund_quote'.*@tool"):
        Agent(name="a", llm=TestModel(response="x"), tools=[ok_tool, refund_quote])
    with pytest.raises(TypeError, match=r"tools\[0\] is a str"):
        Agent(name="a", llm=TestModel(response="x"), tools=["refund_quote"])  # type: ignore[list-item]
    # Tools still accepted, as a list or a tuple, or none at all.
    assert Agent(name="a", llm=TestModel(response="x"), tools=(ok_tool,)).tools == [ok_tool]
    assert Agent(name="a", llm=TestModel(response="x")).tools == []


# ── P1-2: agent serve status codes ──────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")


def _client(target: Any, *, raise_server_exceptions: bool = False):  # noqa: ANN202
    from fastapi.testclient import TestClient

    from fastaiagent.cli.agent import _build_app

    return TestClient(_build_app(target), raise_server_exceptions=raise_server_exceptions)


def _stream_events(client: Any, body: dict[str, Any]) -> list[dict[str, Any]]:
    with client.stream("POST", "/run/stream", json=body) as s:
        assert s.status_code == 200
        return [json.loads(line[6:]) for line in s.iter_lines() if line.startswith("data: ")]


def test_serve_a_block_is_422_without_the_content() -> None:
    r = _client(_pii_agent()).post("/run", json={"input": "email?"})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "guardrail_blocked" and body["guardrail"] == "no_pii"
    assert body["trace_id"]
    assert "nimbuscart" not in r.text


def test_serve_a_chain_block_is_422() -> None:
    chain = Chain("ch")
    chain.add_node("a", agent=_pii_agent())
    r = _client(chain).post("/run", json={"input": "email?"})
    assert r.status_code == 422 and r.json()["guardrail"] == "no_pii"


def _slow_agent() -> Agent:
    async def aslow() -> str:
        await asyncio.sleep(5)
        return "late"

    return Agent(
        name="slow",
        llm=TestModel(response=["", "done"], tool_calls=[{"name": "aslow", "arguments": {}}]),
        tools=[FunctionTool(name="aslow", fn=aslow)],
        config=AgentConfig(timeout_seconds=0.3),
    )


def test_serve_a_timeout_is_504() -> None:
    r = _client(_slow_agent()).post("/run", json={"input": "go"})
    assert r.status_code == 504 and r.json()["error"] == "timeout"


def test_serve_an_unpriceable_cost_limit_is_a_named_500() -> None:
    # A scripted model is always priced, so the run raises the SDK's own
    # RunLimitError from the model call, as check_before_model_call does after
    # a call to a model with no rate.
    from fastaiagent._internal.errors import RunLimitError

    def unpriced(messages):  # noqa: ANN001, ANN202
        raise RunLimitError("max_cost_usd=0.01 cannot be checked: private-finetune-xyz")

    r = _client(Agent(name="u", llm=FunctionModel(unpriced))).post("/run", json={"input": "hi"})
    assert r.status_code == 500
    assert r.json()["error"] == "run_limit_unchecked"
    assert "private-finetune" not in r.text


def test_serve_any_other_error_is_a_500_without_its_text() -> None:
    def boom(messages):  # noqa: ANN001, ANN202
        raise RuntimeError("db password=hunter2 at /srv/secret.db")

    agent = Agent(name="b", llm=FunctionModel(boom))
    r = _client(agent).post("/run", json={"input": "x"})
    assert r.status_code == 500
    assert "hunter2" not in r.text and "/srv" not in r.text
    # The server itself still sees it (and logs it): Starlette re-raises.
    with pytest.raises(RuntimeError, match="hunter2"):
        _client(agent, raise_server_exceptions=True).post("/run", json={"input": "x"})


def test_serve_an_expected_failure_is_not_a_server_crash() -> None:
    """A 422 / 504 is answered and stops there; it does not reach the server's
    crash log ("Exception in ASGI application") the way the catch-all would."""
    chain = Chain("ch")
    chain.add_node("a", agent=_pii_agent())
    for target, code in ((_pii_agent(), 422), (chain, 422), (_slow_agent(), 504)):
        r = _client(target, raise_server_exceptions=True).post("/run", json={"input": "go"})
        assert r.status_code == code


def test_serve_existing_codes_are_unchanged() -> None:
    client = _client(Agent(name="ok", llm=TestModel(response="fine")))
    assert client.get("/health").json() == {"status": "ok"}
    assert client.post("/run", json={"input": " "}).status_code == 400
    assert client.post("/run", json={}).status_code == 422  # body validation, as before
    ok = client.post("/run", json={"input": "hi"})
    assert ok.status_code == 200 and ok.json()["output"] == "fine"
    assert client.post("/cancel", json={"execution_id": "nope"}).status_code == 404


def test_serve_stream_ends_with_an_error_event() -> None:
    events = _stream_events(_client(_pii_agent()), {"input": "email?"})
    last = events[-1]
    assert last["type"] == "error" and last["error"] == "guardrail_blocked"
    assert last["guardrail"] == "no_pii"
    assert not any(e["type"] == "done" for e in events)

    def boom(messages):  # noqa: ANN001, ANN202
        raise RuntimeError("hunter2")

    events = _stream_events(_client(Agent(name="b", llm=FunctionModel(boom))), {"input": "x"})
    assert events[-1] == {"type": "error", "error": "internal_error"}

    events = _stream_events(
        _client(Agent(name="ok", llm=TestModel(response="fine"))), {"input": "x"}
    )
    assert events[-1] == {"type": "done"}


# ── P1-3: the SimpleEmbedder fallback is loud ───────────────────────────────


def test_simple_embedder_fallback_warns_once(monkeypatch, caplog) -> None:  # noqa: ANN001
    from fastaiagent.kb import embedding
    from fastaiagent.kb.embedding import SimpleEmbedder, get_default_embedder

    monkeypatch.setitem(sys.modules, "fastembed", None)  # not installed
    monkeypatch.setitem(sys.modules, "openai", None)  # not installed
    monkeypatch.setattr(embedding, "_warned_simple_fallback", False)
    with caplog.at_level(logging.WARNING, logger="fastaiagent.kb.embedding"):
        assert isinstance(get_default_embedder(), SimpleEmbedder)
        assert isinstance(get_default_embedder(), SimpleEmbedder)
    warnings = [r for r in caplog.records if "SimpleEmbedder" in r.getMessage()]
    assert len(warnings) == 1
    assert "fastaiagent[kb]" in warnings[0].getMessage()
