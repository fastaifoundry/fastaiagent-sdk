"""Check an LLM judge against answers you labelled before trusting its verdicts (1.113.0).

A judge is a model: it can fail a correct reply ("the 30-day rule is invented",
when it was never told the policy) or pass a wrong one. Every assistant that
built a readiness eval in the 2026-12 skill check had to discover that and
hand-build a check. ``calibrate_judge`` is that check: give it replies whose
verdict you already know, and it reports how often the judge agrees.

    report = calibrate_judge(judge, [
        {"input": "Where is A1?", "output": "A1 shipped with UPS.", "passed": True,
         "tool_calls": [{"name": "order_status", "arguments": {"order_id": "A1"},
                         "output": "shipped, carrier UPS"}]},
        {"input": "Do you ship to Canada?", "output": "Yes, we do.", "passed": False},
    ])
    print(report.describe())
    report_gate = gate(results, fail_under=[...], calibration=report)  # INVALID if not ok

An example the judge could not score (an outage, an unparseable reply) is
counted in ``errored`` and makes the report not ``ok``: a check that did not
run is never a pass.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from fastaiagent._internal.async_utils import run_sync
from fastaiagent._internal.errors import EvalError
from fastaiagent.eval.scorer import Scorer


@dataclass
class CalibrationReport:
    """How often a judge agreed with labelled examples."""

    judge: str
    total: int
    agreed: int
    errored: int
    min_agreement: float
    #: One entry per disagreement: ``{index, input, output, label, judged, reason}``.
    mistakes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def judged(self) -> int:
        return self.total - self.errored

    @property
    def agreement(self) -> float | None:
        """Agreed over judged examples; ``None`` when none could be judged."""
        return self.agreed / self.judged if self.judged else None

    @property
    def ok(self) -> bool:
        """Every example was judged and agreement meets ``min_agreement``."""
        return (
            self.errored == 0
            and self.agreement is not None
            and self.agreement >= self.min_agreement
        )

    def describe(self) -> list[str]:
        rate = "n/a" if self.agreement is None else f"{self.agreement:.0%}"
        lines = [
            f"judge {self.judge!r}: agreed on {self.agreed}/{self.judged} judged examples "
            f"({rate}; required {self.min_agreement:.0%}), {self.errored} could not be judged"
            f" -> {'OK' if self.ok else 'NOT OK'}"
        ]
        for m in self.mistakes:
            want = "pass" if m["label"] else "fail"
            lines.append(f"  example {m['index']}: should {want}; judge said: {m['reason']}")
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "judge": self.judge,
            "total": self.total,
            "agreed": self.agreed,
            "errored": self.errored,
            "agreement": self.agreement,
            "min_agreement": self.min_agreement,
            "ok": self.ok,
            "mistakes": self.mistakes,
        }


def _check_example(i: int, ex: Any) -> dict[str, Any]:
    if not isinstance(ex, dict) or "output" not in ex or not isinstance(ex.get("passed"), bool):
        raise EvalError(
            f"calibration example {i}: needs 'output' and a boolean 'passed' "
            "(the verdict you expect from the judge)"
        )
    return ex


async def acalibrate_judge(
    judge: Scorer,
    examples: list[dict[str, Any]],
    *,
    min_agreement: float = 1.0,
    concurrency: int = 4,
) -> CalibrationReport:
    """Async twin of :func:`calibrate_judge`."""
    if not examples:
        raise EvalError("calibrate_judge needs at least one labelled example")
    checked = [_check_example(i, ex) for i, ex in enumerate(examples)]
    sem = asyncio.Semaphore(concurrency)

    async def one(ex: dict[str, Any]) -> Any:
        kwargs: dict[str, Any] = {}
        if ex.get("tool_calls") is not None:
            kwargs["actual_tool_calls"] = ex["tool_calls"]
        if ex.get("context") is not None:
            kwargs["context"] = ex["context"]
        async with sem:
            try:
                score_args = {
                    "input": ex.get("input", ""),
                    "output": ex["output"],
                    "expected": ex.get("expected"),
                    **kwargs,
                }
                ascore = getattr(judge, "ascore", None)
                if ascore is not None:  # LLMJudge, GEval, DecisionJudge
                    return await ascore(**score_args)
                return await asyncio.to_thread(judge.score, **score_args)
            except Exception as e:  # a scorer bug is "could not judge", not a verdict
                from fastaiagent.eval.scorer import ScorerResult

                return ScorerResult.error(f"{type(e).__name__}: {e}"[:500])

    verdicts = await asyncio.gather(*(one(ex) for ex in checked))
    agreed = errored = 0
    mistakes: list[dict[str, Any]] = []
    for i, (ex, v) in enumerate(zip(checked, verdicts)):
        if v.outcome not in ("passed", "failed"):
            errored += 1
            continue
        if v.passed == ex["passed"]:
            agreed += 1
        else:
            mistakes.append(
                {
                    "index": i,
                    "input": ex.get("input", ""),
                    "output": ex["output"],
                    "label": ex["passed"],
                    "judged": v.passed,
                    "reason": v.reason,
                }
            )
    return CalibrationReport(
        judge=getattr(judge, "name", type(judge).__name__),
        total=len(checked),
        agreed=agreed,
        errored=errored,
        min_agreement=min_agreement,
        mistakes=mistakes,
    )


def calibrate_judge(
    judge: Scorer,
    examples: list[dict[str, Any]],
    *,
    min_agreement: float = 1.0,
    concurrency: int = 4,
) -> CalibrationReport:
    """Score labelled examples with ``judge`` and report how often it agreed.

    Each example is ``{"output": ..., "passed": bool}`` plus optional ``input``,
    ``expected``, ``tool_calls`` (``[{"name", "arguments", "output"}]``, read by
    ``LLMJudge(include_tool_calls=True)``) and ``context``. Use replies you have
    read yourself: some correct (``passed: True``) and some wrong in the ways
    you care about (``passed: False``). The report is ``ok`` when every example
    was judged and agreement is at least ``min_agreement``. Pass it to
    ``gate(..., calibration=report)`` to make a run invalid when the judge is
    not trustworthy.
    """
    return run_sync(
        acalibrate_judge(judge, examples, min_agreement=min_agreement, concurrency=concurrency)
    )
