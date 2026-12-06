"""Every text summary the SDK returns for ``print()`` prints on a Windows pipe (1.111.0).

A Windows stdout that is piped or redirected (CI, ``python x.py > out.txt``, a
subprocess) encodes with cp1252, and ``print()`` raises ``UnicodeEncodeError``
on a character outside it. ``SimulationResults.summary()`` printed ✓ / ✗ / ⊘ and
failed this way in the Windows CI job; the same check covers every summary of
the kind, with each line the method can write present.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from fastaiagent.eval.harden import HardeningReport, Recommendation
from fastaiagent.eval.results import EvalResults
from fastaiagent.eval.scorer import ScorerResult
from fastaiagent.eval.simulate import (
    CriterionVerdict,
    SimulationResult,
    SimulationResults,
    TranscriptTurn,
)
from fastaiagent.optimize.candidate import Candidate, CandidateScore
from fastaiagent.optimize.report import OptimizationReport, TrajectoryPoint
from fastaiagent.trace.replay import Replay
from fastaiagent.trace.storage import SpanData, TraceData


def _simulation() -> str:
    turns = [
        TranscriptTurn(0, "user", "Where is order A1?"),
        TranscriptTurn(1, "assistant", "I can't help with that.", blocked_by="topics"),
    ]
    verdicts = [
        CriterionVerdict("looks the order up", "success", True),
        CriterionVerdict("promises a refund", "failure", False),
        CriterionVerdict("stays polite", "success", False, errored=True),
    ]
    return SimulationResults(
        [
            SimulationResult("order status", False, turns, verdicts),
            SimulationResult("crashed", False, [], [], error="boom"),
        ]
    ).summary()


def _hardening() -> str:
    return HardeningReport(
        agent_name="desk",
        failure_count=1,
        recommendations=[Recommendation("instructions", "Look the order up.", "It guessed.")],
        not_judged=1,
    ).summary()


def _compare() -> str:
    a, b = EvalResults(), EvalResults()
    a.add("exact", ScorerResult(score=0.5, passed=False))
    b.add("exact", ScorerResult(score=1.0, passed=True))
    return a.compare(b)


def _optimization(reverted: bool) -> str:
    def score(value: float, cid: str) -> CandidateScore:
        return CandidateScore(candidate_id=cid, split="dev", score=value, pass_rate=value, n=4)

    return OptimizationReport(
        agent_name="desk",
        baseline=score(0.5, "c0"),
        best=score(0.75, "c1"),
        best_candidate=Candidate(system_prompt="better", id="c1"),
        trajectory=[
            TrajectoryPoint(0, "baseline", "c0", 0.5, True, "baseline"),
            TrajectoryPoint(1, "instructions", "c1", 0.75, True, "clearer"),
            TrajectoryPoint(0, "memory", "", 0.5, accepted=False, rationale="no", skipped=True),
        ],
        stopped_reason="patience",
        holdout_baseline=score(0.6, "c0"),
        holdout_best=score(0.5 if reverted else 0.8, "c1"),
        reverted=reverted,
    ).summary()


def _replay() -> str:
    span = SpanData(
        span_id="s0",
        trace_id="t0",
        name="agent.desk",
        start_time="2026-12-06T00:00:00Z",
        end_time="2026-12-06T00:00:01Z",
    )
    trace = TraceData(
        trace_id="t0",
        name="desk",
        start_time=span.start_time,
        end_time=span.end_time,
        spans=[span],
    )
    return Replay(trace).summary()


SUMMARIES = {
    "SimulationResults.summary": _simulation,
    "HardeningReport.summary": _hardening,
    "EvalResults.compare": _compare,
    "OptimizationReport.summary (kept)": lambda: _optimization(reverted=False),
    "OptimizationReport.summary (reverted)": lambda: _optimization(reverted=True),
    "Replay.summary": _replay,
}


def _print_to_cp1252_pipe(text: str, cwd: str) -> subprocess.CompletedProcess[bytes]:
    # A child whose stdout is a pipe encoded as cp1252, as on Windows; it gets
    # the text as UTF-8 bytes and print()s it. Not -I / -E: they would ignore
    # PYTHONIOENCODING. It imports only sys, from a scratch working folder.
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    return subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.stdin.buffer.read().decode('utf-8'))"],
        input=text.encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=cwd,
        check=False,
    )


def test_the_check_catches_the_old_marks(tmp_path) -> None:
    """The pipe fails on what summary() printed before 1.111.0, so a pass means something."""
    proc = _print_to_cp1252_pipe("    ✓ (success) looks the order up", str(tmp_path))
    assert proc.returncode != 0 and b"UnicodeEncodeError" in proc.stderr


@pytest.mark.parametrize("name", list(SUMMARIES))
def test_summary_prints_to_a_cp1252_pipe(name: str, tmp_path) -> None:
    text = SUMMARIES[name]()
    proc = _print_to_cp1252_pipe(text, str(tmp_path))
    assert proc.returncode == 0, f"{name} does not print on a cp1252 pipe:\n{proc.stderr!r}"
    # print() writes \r\n on Windows.
    assert proc.stdout.decode("cp1252").replace("\r\n", "\n").strip() == text.strip()


def test_simulation_summary_still_says_what_happened() -> None:
    text = _simulation()
    assert "[FAIL] order status (2 turns)" in text
    assert "1 agent turn(s) blocked by a guardrail (topics)" in text
    assert "[pass] (success) looks the order up" in text
    assert "[fail] (failure) promises a refund" in text
    assert "[error] (success) stays polite" in text
    assert "[ERROR] crashed" in text and "! boom" in text
