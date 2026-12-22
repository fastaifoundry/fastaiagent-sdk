"""Pytest plugin for fastaiagent's evaluation framework (Agent CI).

Registered via the ``[project.entry-points.pytest11]`` group in
``pyproject.toml`` so any project that has ``fastaiagent`` installed picks
it up automatically.

What you get:

- A :func:`case` decorator — turn a regular pytest function into a single
  evaluation case with ``input`` and ``expected``. The fixture
  ``evaluate_one`` exposes a one-call helper that runs the agent and
  scores against the expected output.

- A :func:`dataset` decorator — parametrise a test over every row of a
  JSONL or CSV dataset (uses :class:`fastaiagent.eval.Dataset`).

- ``evaluate_one`` fixture — runs a single eval inline, returns an
  :class:`fastaiagent.eval.results.EvalCaseRecord`, asserts pass on
  ``exact_match`` by default unless overridden.

- **Session aggregation** (1.48.0): all ``evaluate_one`` cases in a pytest
  session roll up into ONE ``eval_runs`` row (previously each case wrote its
  own single-case run, polluting the Local UI). Infra failures (agent raised)
  are recorded as *errored* — unscored, excluded from pass/fail, but counted.

- **Aggregate gates** (1.48.0), all optional:

  * ``--eval-fail-under "overall.pass_rate=0.9"`` (repeatable; also
    ``<scorer>.avg_score=…`` or bare ``<scorer>=…`` meaning its pass_rate)
  * ``--eval-max-error-rate 0.1`` — more errored cases than this and the
    run is INVALID (fails CI as infra, never reported as agent quality)
  * ``--eval-baseline <run_id|run_name>`` + ``--eval-tolerance 0.02`` —
    compare against a persisted baseline run; fail when the overall
    pass-rate drops more than the tolerance
  * ``--eval-run-name main`` — name this session's persisted run (so a
    later run can select it as ``--eval-baseline main``)

  A breached gate fails the pytest session (exit 1) and prints a
  ``fastaiagent eval`` terminal summary explaining exactly what missed.

Example:

    from fastaiagent.testing import TestModel
    from fastaiagent.agent import Agent
    from fastaiagent.eval import case

    @case(input="hello", expected="hi")
    def test_greet(evaluate_one):
        agent = Agent(name="g", llm=TestModel(response="hi"))
        evaluate_one(agent.run, scorers=["exact_match"])

The plugin is opt-in: tests that don't use these helpers are unaffected, and
no gate options means no gating. Not xdist-aware in this release (each worker
would persist its own run); run eval-gated suites in a single process.
"""

from __future__ import annotations

import inspect
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fastaiagent._internal.pause import describe_pause
from fastaiagent.eval.dataset import Dataset
from fastaiagent.eval.evaluate import infer_agent_name
from fastaiagent.eval.results import EvalCaseRecord, EvalResults
from fastaiagent.eval.scorer import Scorer, ScorerResult

logger = logging.getLogger(__name__)

# Marker name we attach via raw setattr so the plugin can find decorated
# tests at fixture time. We avoid pytest.mark to keep the surface explicit.
_CASE_ATTR = "_fastaiagent_case"


def case(
    *,
    input: Any,
    expected: Any | None = None,
    name: str | None = None,
    expected_blocked: bool | str | list[str] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Tag a pytest function as a single fastaiagent eval case.

    The ``evaluate_one`` fixture inside the test reads the tag and feeds
    ``input`` / ``expected`` automatically.

    Args:
        input: Whatever you'd pass to your agent's ``run()``.
        expected: Reference answer used by scorers like ``exact_match``.
        name: Optional case name (defaults to the test function name).
        expected_blocked: For the ``blocked`` scorer (1.110.0): ``True`` when a
            guardrail must block the run, ``False`` when none may, or the
            guardrail name(s) that must.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(
            fn,
            _CASE_ATTR,
            {
                "input": input,
                "expected": expected,
                "name": name or fn.__name__,
                "expected_blocked": expected_blocked,
            },
        )
        return fn

    return decorator


def dataset(
    path: str | Path,
    *,
    ids_from: str = "input",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Parametrise a test over every row of a JSONL/CSV dataset.

    Each row becomes a separate pytest invocation. The test signature must
    accept an ``eval_case`` argument (a dict with ``input`` and ``expected``
    keys); use the ``evaluate_one`` fixture to score against it.

    Args:
        path: Path to a ``.jsonl`` or ``.csv`` file.
        ids_from: Field used to label parametrised cases in pytest output.
    """
    p = Path(path)

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        if p.suffix == ".csv":
            ds = Dataset.from_csv(p)
        else:
            ds = Dataset.from_jsonl(p)
        cases = list(ds)
        ids = [str(c.get(ids_from, i)) for i, c in enumerate(cases)]
        wrapped: Callable[..., Any] = pytest.mark.parametrize("eval_case", cases, ids=ids)(fn)
        return wrapped

    return decorator


def _resolve_scorers(scorers: list[Scorer | str] | None) -> list[Scorer]:
    """``aevaluate``'s scorer resolution (shared, 1.89.0), as a clean test failure."""
    from fastaiagent._internal.errors import EvalError
    from fastaiagent.eval._scoring import resolve_scorers

    try:
        return resolve_scorers(scorers)
    except EvalError as e:
        pytest.fail(str(e))


def _format_failure(case_record: EvalCaseRecord) -> str:
    lines = [
        "fastaiagent eval case failed.",
        f"  input:    {case_record.input!r}",
        f"  expected: {case_record.expected_output!r}",
        f"  actual:   {case_record.actual_output!r}",
    ]
    if case_record.blocked_by:
        lines.append(f"  blocked by guardrail: {case_record.blocked_by}")
    lines.append("  scorers:")
    from fastaiagent._internal.scrub import known_credential_values, scrub_secrets
    from fastaiagent.eval.scorer import verdict_outcome

    secrets = known_credential_values()
    for name, info in (case_record.per_scorer or {}).items():
        score = info.get("score")
        # Test output lands in CI logs: no credential in a judge's reason (1.89.0).
        reason = scrub_secrets(str(info.get("reason")), secrets)
        lines.append(f"    - {name}: {verdict_outcome(info)} score={score} reason={reason}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Session aggregation + gates (Agent CI)
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


@dataclass
class _CollectedCase:
    record: EvalCaseRecord
    scorer_results: dict[str, ScorerResult] = field(default_factory=dict)
    persist: bool = True
    # The agent this case exercised, when it can be inferred from the callable.
    # Connected mode needs it: the plane attaches eval evidence to a real agent,
    # so an unattributed run marks nothing.
    agent_name: str | None = None
    # A scripted model (TestModel / FunctionModel) answered or judged this case
    # (1.104.0). A session with one keeps its run local.
    scripted: bool = False


@dataclass
class _SessionCollector:
    cases: list[_CollectedCase] = field(default_factory=list)
    run_id: str | None = None  # set at sessionfinish once persisted
    # Fixed at session start so every case's agent and scoring spans carry the
    # id the run is persisted under (1.89.0).
    session_run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    run_name: str | None = None
    gate_lines: list[str] = field(default_factory=list)
    gate_failed: bool = False
    persist_error: str | None = None
    # Set when a --eval-baseline comparison ran; travels to the plane as evidence
    # of regression tracking (Part D).
    baseline_summary: dict[str, Any] | None = None
    baseline_detail: dict[str, Any] | None = None
    # When the first case began and the last one finished (1.107.0). The run
    # was saved with the save time as both, so it had no duration.
    started_at: str | None = None
    finished_at: str | None = None
    # One per evaluate_one call: its repeats share the row (1.113.0).
    rows: int = 0

    def next_row(self) -> int:
        self.rows += 1
        return self.rows - 1

    def begin_case(self) -> None:
        if self.started_at is None:
            self.started_at = _now()

    def add_case(self, collected: _CollectedCase) -> None:
        self.cases.append(collected)
        self.finished_at = _now()

    def build_results(self, *, persisted_only: bool = False) -> EvalResults:
        results = EvalResults()
        kept = [c for c in self.cases if not (persisted_only and not c.persist)]
        repeats = max((c.record.repeat for c in kept), default=0) + 1
        if repeats > 1:
            # Repeat-major, like ``evaluate(..., repeats=)``: the stored ordinal
            # is then ``repeat * rows + row`` (1.113.0).
            kept.sort(key=lambda c: (c.record.repeat, c.record.row or 0))
        results.repeats = repeats
        for collected in kept:
            results.add_case(collected.record)
            for name, sr in collected.scorer_results.items():
                results.add(name, sr)
        return results


_COLLECTOR_KEY: pytest.StashKey[_SessionCollector] = pytest.StashKey()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("fastaiagent", "fastaiagent Agent CI eval gates")
    group.addoption(
        "--eval-fail-under",
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help=(
            "Aggregate quality threshold over all evaluate_one cases, e.g. "
            "'overall.pass_rate=0.9', 'geval.avg_score=0.7', 'exact_match=0.9' "
            "(bare scorer = its pass_rate). Repeatable; any miss fails the session."
        ),
    )
    group.addoption(
        "--eval-max-error-rate",
        type=float,
        default=None,
        metavar="RATE",
        help=(
            "Maximum fraction of cases allowed to infrastructure-fail (agent "
            "raised; unscored). Above this the run is INVALID and the session fails."
        ),
    )
    group.addoption(
        "--eval-baseline",
        default=None,
        metavar="RUN",
        help=(
            "run_id or run_name of a persisted eval run to compare against; "
            "the session fails if overall pass-rate drops more than --eval-tolerance."
        ),
    )
    group.addoption(
        "--eval-tolerance",
        type=float,
        default=0.0,
        metavar="DELTA",
        help="Allowed overall pass-rate drop vs --eval-baseline (default 0.0).",
    )
    group.addoption(
        "--eval-repeats",
        type=int,
        default=1,
        metavar="N",
        help=(
            "Run every evaluate_one case N times; a test fails when any run fails. "
            "Gate with --eval-fail-under cases.pass_all_runs=1.0 (default 1)."
        ),
    )
    group.addoption(
        "--eval-run-name",
        default=None,
        metavar="NAME",
        help=(
            "run_name for this session's aggregated eval run "
            "(default 'pytest::<rootdir>'); use it to publish a baseline, "
            "e.g. --eval-run-name main."
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    collector = _SessionCollector()
    collector.run_name = config.getoption("--eval-run-name", None) or (
        f"pytest::{config.rootpath.name}"
    )
    config.stash[_COLLECTOR_KEY] = collector
    # A malformed threshold used to raise inside sessionfinish, after the run was
    # persisted, leaving a run with no verdict. Refuse it up front instead.
    from fastaiagent._internal.errors import EvalError
    from fastaiagent.eval.gate import parse_threshold

    for spec in config.getoption("--eval-fail-under", default=None) or []:
        try:
            parse_threshold(spec)
        except EvalError as e:
            raise pytest.UsageError(f"--eval-fail-under: {e}") from e


def _gating_requested(config: pytest.Config) -> bool:
    return bool(
        config.getoption("--eval-fail-under")
        or config.getoption("--eval-max-error-rate") is not None
        or config.getoption("--eval-baseline")
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Persist ONE aggregated eval run + apply gates.

    Only raises the exit status (0/`no tests` -> 1 on gate breach); never
    lowers it — genuinely failed tests keep the session red regardless.
    """
    config = session.config
    collector = config.stash.get(_COLLECTOR_KEY, None)
    if collector is None or not collector.cases:
        return

    from fastaiagent.eval.gate import gate as run_gate

    all_results = collector.build_results()
    run_name = config.getoption("--eval-run-name") or f"pytest::{config.rootpath.name}"

    # Resolve the baseline BEFORE persisting this session (E2, 1.89.0): with
    # ``--eval-run-name main --eval-baseline main`` a lookup after the persist
    # found this session's own run and compared it with itself.
    baseline_ref = config.getoption("--eval-baseline")
    baseline_snapshot, baseline_state = (
        _resolve_baseline(collector, baseline_ref, run_name) if baseline_ref else (None, None)
    )

    # Persist one aggregated run (best-effort, never fails the session).
    persisted = collector.build_results(persisted_only=True)
    if persisted.cases:
        try:
            scripted = any(c.scripted for c in collector.cases if c.persist)
            collector.run_id = persisted.persist_local(
                run_id=collector.session_run_id,
                run_name=run_name,
                agent_name=_session_agent_name(collector),
                kind="pytest",
                metadata={"scripted_models": True} if scripted else None,
                started_at=collector.started_at,
                finished_at=collector.finished_at,
            )
        except Exception as e:  # pragma: no cover — non-fatal
            collector.persist_error = str(e)
            logger.warning("Failed to persist aggregated pytest eval run", exc_info=True)

    if not _gating_requested(config):
        # No gate was demanded, but evals DID run — still evidence. Record a
        # trivial verdict (empty thresholds = "no gate demanded") so a connected
        # plane sees the activity instead of marking the agent as eval-less.
        _record_gate(collector, outcome=_ungated_outcome(all_results), thresholds={})
        return

    report = run_gate(
        all_results,
        fail_under=list(config.getoption("--eval-fail-under")),
        max_error_rate=config.getoption("--eval-max-error-rate"),
    )
    collector.gate_lines.extend(report.describe())

    baseline_verdict: str | None = None
    if baseline_ref and report.outcome != "invalid":
        if baseline_state == "bootstrap":
            collector.gate_lines.append(
                f"baseline {baseline_ref!r} has no accepted run yet: this session publishes it "
                f"(gated on thresholds only)"
            )
        elif baseline_snapshot is None:
            baseline_verdict = "unavailable"
        else:
            tolerance = float(config.getoption("--eval-tolerance"))
            baseline_verdict = _apply_baseline_gate(
                collector, all_results, baseline_snapshot, tolerance
            )

    # ONE verdict (E1, 1.89.0): it is both what gets recorded for the plane and
    # what sets the exit status. They used to be computed separately, so a
    # regression exited 1 while recording ``passed``.
    outcome = _session_outcome(report.outcome, baseline_verdict)
    _record_gate(
        collector,
        outcome=outcome,
        thresholds={
            f"{t.threshold.metric}.{t.threshold.field}": t.threshold.minimum for t in report.checks
        },
        baseline=collector.baseline_summary,
        report=report,
    )

    if report.outcome == "invalid":
        collector.gate_lines.append(
            "GATE: INVALID — infra failures disqualify this run (not an agent regression)"
        )
    elif baseline_verdict == "unavailable":
        collector.gate_lines.append(
            "GATE: INVALID — the baseline could not be loaded, so nothing was compared"
        )
    elif report.outcome == "failed":
        collector.gate_lines.append("GATE: FAILED — quality threshold(s) missed")
    collector.gate_failed = outcome != "passed"
    collector.gate_lines.append(
        f"fastaiagent eval verdict: {outcome.upper()} (recorded as gate_outcome={outcome})"
    )

    if collector.gate_failed and session.exitstatus in (0, 5):
        session.exitstatus = 1


def _session_agent_name(collector: _SessionCollector) -> str | None:
    """The agent this session evaluated, when the whole session agrees.

    A suite that exercises several agents has no single owner, so report none
    rather than crediting the evidence to whichever ran first.
    """
    names = {c.agent_name for c in collector.cases if c.agent_name}
    return names.pop() if len(names) == 1 else None


def _ungated_outcome(results: EvalResults) -> str:
    """Verdict for a run nobody gated: invalid when nothing was scored, else passed."""
    from fastaiagent.eval.gate import gate as run_gate

    return run_gate(results).outcome


def _record_gate(
    collector: _SessionCollector,
    *,
    outcome: str,
    thresholds: dict[str, Any] | None = None,
    baseline: dict[str, Any] | None = None,
    report: Any = None,
) -> None:
    """Attach the verdict to the persisted run and offer it to the plane."""
    if not collector.run_id:
        return
    from fastaiagent.eval.results import record_gate_result

    record_gate_result(
        collector.run_id,
        gate_outcome=outcome,
        thresholds=thresholds,
        baseline=baseline,
        report=report,
        baseline_detail=collector.baseline_detail,
    )


def _session_outcome(gate_outcome: str, baseline: str | None) -> str:
    """The session's one verdict: ``invalid`` | ``failed`` | ``passed``.

    ``baseline`` is ``"passed"`` | ``"regressed"`` | ``"unavailable"``, or None
    when no comparison ran. A baseline that could not be loaded means nothing
    was compared, so the run *could not be gated*: ``invalid``, never a quality
    ``failed`` (CLAUDE.md §2.4).
    """
    if gate_outcome == "invalid" or baseline == "unavailable":
        return "invalid"
    if gate_outcome == "failed" or baseline == "regressed":
        return "failed"
    return "passed"


def _resolve_baseline(
    collector: _SessionCollector, baseline_ref: str, run_name: str
) -> tuple[dict[str, Any] | None, str]:
    """Load the baseline before this session persists: ``(snapshot, state)``.

    ``state`` is ``"found"``, ``"bootstrap"`` (the session publishes the
    baseline it names, and none has been accepted yet) or ``"unavailable"``.

    A *name* lookup skips runs whose gate failed (D3), so a regression cannot
    become the next baseline by being the newest run with that name.
    """
    from fastaiagent.eval.compare import load_run

    try:
        return load_run(baseline_ref, accepted_only=True), "found"
    except Exception as e:
        if baseline_ref == run_name:
            # The ratchet's first run, or the first after only rejected runs:
            # gate on thresholds alone and publish. Without this the name could
            # never acquire an accepted run, and every session would be invalid.
            return None, "bootstrap"
        collector.gate_lines.append(f"baseline comparison failed: {e} (gate fails)")
        return None, "unavailable"


def _apply_baseline_gate(
    collector: _SessionCollector,
    results: EvalResults,
    baseline: dict[str, Any],
    tolerance: float,
) -> str:
    """Compare vs the already-loaded baseline: ``"passed"`` | ``"regressed"`` |
    ``"unavailable"`` (the comparison itself failed)."""
    from fastaiagent.eval.compare import compare_runs
    from fastaiagent.eval.results import SUMMARY_VERSION, Scorecard

    try:
        current = {
            "run": {
                "run_id": collector.run_id or "(unpersisted)",
                "run_name": "(current session)",
                "pass_rate": Scorecard.from_eval_results(results).overall_pass_rate,
                # The pass rate above uses this SDK's definition. Without the
                # stamp the run read as pre-1.89.0, so every baseline gate said
                # "not like for like" (1.95.0).
                "summary_version": SUMMARY_VERSION,
                "metadata": {"repeats": results.repeats},
            },
            "cases": [
                {
                    "ordinal": i,
                    "row_index": c.record.row,
                    "input": c.record.input,
                    "per_scorer": c.record.per_scorer,
                    "error": c.record.error,
                }
                for i, c in enumerate(collector.cases)
            ],
        }
        comparison = compare_runs(baseline, current)
    except Exception as e:
        collector.gate_lines.append(f"baseline comparison failed: {e} (gate fails)")
        return "unavailable"

    collector.gate_lines.extend(comparison.describe())
    # Kept for the plane: a pass-rate alone evidences "evals ran"; the delta vs a
    # named baseline is what evidences "regressions tracked across versions".
    collector.baseline_summary = {
        "run_id": comparison.run_a.get("run_id"),
        "pass_rate_delta": comparison.pass_rate_delta,
        "regressed_count": len(comparison.regressed),
    }
    # Local only (the wire's baseline object keeps its three keys): what the
    # Local UI's Agent-CI panel shows beside it (1.89.0).
    collector.baseline_detail = {
        "run_name": comparison.run_a.get("run_name"),
        "tolerance": tolerance,
        "case_pass_rate_delta": comparison.case_pass_rate_delta,
        "errored_count": len(comparison.errored),
        "unmatched_count": len(comparison.only_in_a) + len(comparison.only_in_b),
        "pass_rate_comparable": comparison.pass_rate_comparable,
    }
    drop = -comparison.pass_rate_delta
    if drop > tolerance:
        collector.gate_lines.append(
            f"GATE: REGRESSION — overall pass-rate dropped {drop:.4f} "
            f"vs baseline {comparison.run_a.get('run_id')} (tolerance {tolerance})"
        )
        if comparison.by_row and not comparison.regressed:
            collector.gate_lines.append(
                f"GATE: no single row clearly regressed; {len(comparison.shifted)} moved a "
                "little. If that is the model varying, allow for it with --eval-tolerance."
            )
        return "regressed"
    return "passed"


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    collector = config.stash.get(_COLLECTOR_KEY, None)
    if collector is None or not collector.cases:
        return
    from fastaiagent.eval.results import Scorecard

    tr = terminalreporter
    tr.section("fastaiagent eval")
    scorecard = Scorecard.from_eval_results(collector.build_results())
    for line in scorecard.summary().splitlines():
        tr.write_line(line)
    if collector.run_id:
        tr.write_line(f"persisted run_id={collector.run_id} (Local UI: /evals/{collector.run_id})")
    elif collector.persist_error:
        tr.write_line(f"persist failed: {collector.persist_error}")
    for line in collector.gate_lines:
        tr.write_line(line)


@pytest.fixture
def evaluate_one(request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """Run a single agent invocation and score it against ``expected``.

    Reads the ``@case(input=..., expected=...)`` tag from the calling test
    or falls back to a parametrised ``eval_case`` arg from ``@dataset(...)``.

    All cases in the session aggregate into ONE persisted ``eval_runs`` row
    (see the module docstring); an agent exception records the case as
    *errored* (unscored) and still fails the test loudly.

    Returns the helper as a callable so the test body retains control over
    timing, error handling, and any assertions on the result besides the
    eval pass/fail.
    """
    test_fn = request.function
    case_meta = getattr(test_fn, _CASE_ATTR, None)
    eval_case = (
        request.getfixturevalue("eval_case") if "eval_case" in request.fixturenames else None
    )
    collector = request.config.stash.get(_COLLECTOR_KEY, None)

    def _run(
        agent_fn: Callable[..., Any],
        *,
        input: Any | None = None,
        expected: Any | None = None,
        scorers: list[Scorer | str] | None = None,
        assert_pass: bool = True,
        case_name: str | None = None,
        persist: bool = True,
        expected_blocked: bool | str | list[str] | None = None,
        repeats: int | None = None,
    ) -> EvalCaseRecord:
        # Resolve input / expected: explicit args > @case tag > @dataset row.
        in_text = input
        exp = expected
        want_block = expected_blocked
        if want_block is None and case_meta:
            want_block = case_meta.get("expected_blocked")
        if in_text is None and case_meta:
            in_text = case_meta.get("input")
        if exp is None and case_meta:
            exp = case_meta.get("expected")
        if in_text is None and isinstance(eval_case, dict):
            in_text = eval_case.get("input")
        if exp is None and isinstance(eval_case, dict):
            from fastaiagent.eval._scoring import expected_of

            exp = expected_of(eval_case)
        if in_text is None:
            pytest.fail(
                "evaluate_one: no input. Use @case(input=..., expected=...) "
                "or @dataset(...) on the test, or pass input= explicitly."
            )

        def _attempt(rep: int) -> tuple[EvalCaseRecord, str | None, bool]:
            from fastaiagent.eval._scoring import EvalSpanContext, agent_scope

            span_ctx = (
                EvalSpanContext(
                    run_id=collector.session_run_id,
                    run_name=collector.run_name,
                    kind="pytest",
                    case_ordinal=len(collector.cases),
                )
                if collector is not None
                else None
            )
            from fastaiagent._internal.scripted import scripted_model_recorder
            from fastaiagent.eval._scoring import guardrail_block

            sig = inspect.signature(agent_fn)
            error: str | None = None
            output: Any = None
            blocked_by: str | None = None
            block_trace_id: str | None = None
            if collector is not None:
                collector.begin_case()
            try:
                with agent_scope(span_ctx), scripted_model_recorder() as answered_by_script:
                    output = agent_fn(in_text) if len(sig.parameters) >= 1 else agent_fn()
            except Exception as e:
                block = guardrail_block(e)
                if block is not None:
                    # A guardrail stopped the run (1.110.0): the agent's behaviour,
                    # scored with no output, as in ``evaluate()``.
                    blocked_by = block.guardrail_name
                    block_trace_id = block.trace_id
                else:
                    # Infra failure: the agent never produced an output. Recorded as
                    # errored (unscored) so it can't masquerade as a quality miss in
                    # the aggregated run — and the test still fails loudly below.
                    error = (describe_pause(e) or str(e))[:500]
            else:
                # A paused run (approval policy / interrupt()) has no output either:
                # scoring its "" graded a run that never finished as a wrong answer.
                error = describe_pause(output)

            if error is not None:
                record = EvalCaseRecord(
                    input=in_text,
                    expected_output=exp,
                    actual_output=None,
                    trace_id=None,
                    per_scorer={},
                    error=error,
                    repeat=rep,
                    row=row,
                )
                if collector is not None:
                    collector.add_case(
                        _CollectedCase(
                            record=record,
                            persist=persist,
                            agent_name=infer_agent_name(agent_fn),
                            scripted=bool(answered_by_script),
                        )
                    )
                # Fails the test whatever ``assert_pass`` says, as it always did.
                return (
                    record,
                    f"fastaiagent eval case errored (infra, not scored): {error}\n"
                    f"  input: {in_text!r}",
                    True,
                )

            if blocked_by is not None:
                output_text = ""
                trace_id = block_trace_id
            elif hasattr(output, "output"):
                from fastaiagent.eval._scoring import output_value

                # A ChainResult's agent-node dict gives its text (1.113.0).
                output_text = output_value(output)
                trace_id = getattr(output, "trace_id", None)
            else:
                output_text = str(output)
                trace_id = getattr(output, "trace_id", None)

            from fastaiagent.eval._scoring import row_facts, score_case, trajectory_facts

            facts: dict[str, Any] = {
                "blocked_by": blocked_by,
                **trajectory_facts(output),
                **row_facts(eval_case),
            }
            if want_block is not None:
                facts["expected_blocked"] = want_block

            scorer_objs = _resolve_scorers(scorers)
            # The shared guard (1.89.0): a scorer that raises is recorded as errored
            # for this case, and the case is still added to the session run (it was
            # lost). The agent's tool calls and the row's expectations reach the
            # scorers, as in ``evaluate()``.
            with scripted_model_recorder() as judged_by_script:
                per_scorer, scored, scoring_trace_id = score_case(
                    scorer_objs,
                    input=str(in_text),
                    output=output_text,
                    expected=exp,
                    score_kwargs=facts,
                    span_context=span_ctx,
                    subject_trace_id=trace_id,
                )
            scorer_results: dict[str, ScorerResult] = dict(scored)

            record = EvalCaseRecord(
                input=in_text,
                expected_output=exp,
                actual_output=None if blocked_by else output_text,
                trace_id=trace_id,
                per_scorer=per_scorer,
                scoring_trace_id=scoring_trace_id,
                blocked_by=blocked_by,
                repeat=rep,
                row=row,
            )
            if collector is not None:
                collector.add_case(
                    _CollectedCase(
                        record=record,
                        scorer_results=scorer_results,
                        persist=persist,
                        agent_name=infer_agent_name(agent_fn),
                        scripted=bool(answered_by_script or judged_by_script),
                    )
                )

            from fastaiagent.eval.compare import case_outcome

            outcome = case_outcome({"error": None, "per_scorer": per_scorer})
            if outcome == "failed":
                return record, _format_failure(record), False
            if outcome == "errored":
                return (
                    record,
                    "fastaiagent eval case errored (scorer could not run, or none applied):\n"
                    + _format_failure(record).split("\n", 1)[1],
                    False,
                )
            return record, None, False

        # ``--eval-repeats N`` / ``repeats=`` (1.113.0): the case runs N times;
        # the test fails when any run fails. Each run is its own case in the
        # session run, with ``repeat`` and ``row`` set, so the session gate can
        # read ``cases.pass_all_runs``.
        n_repeats = _repeats_for(request.config, repeats)
        row = collector.next_row() if collector is not None else 0
        first_failure: tuple[EvalCaseRecord, str] | None = None
        last: EvalCaseRecord | None = None
        for rep in range(n_repeats):
            last, why, always = _attempt(rep)
            if why is not None and (always or assert_pass) and first_failure is None:
                prefix = f"repeat {rep + 1} of {n_repeats}: " if n_repeats > 1 else ""
                first_failure = (last, prefix + why)
        if first_failure is not None:
            pytest.fail(first_failure[1])
        assert last is not None
        return last

    return _run


def _repeats_for(config: pytest.Config, explicit: int | None) -> int:
    """How many times a case runs: ``repeats=`` on the call, else ``--eval-repeats``."""
    n = explicit if explicit is not None else config.getoption("--eval-repeats", default=1)
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        pytest.fail(f"evaluate_one: repeats must be a whole number of at least 1, got {n!r}")
    return n
