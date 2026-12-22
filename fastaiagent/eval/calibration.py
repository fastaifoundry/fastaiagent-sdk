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

The examples can also be a stored run someone labelled in the Local UI
(1.114.0): ``calibrate_judge(judge, load_run("support"))`` uses the cases marked
right or wrong there.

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
    #: How many judged examples are labelled wrong (``passed: False``) (1.114.0).
    labelled_wrong: int = 0

    @property
    def judged(self) -> int:
        return self.total - self.errored

    @property
    def wrong_passes(self) -> int:
        """Replies labelled wrong that the judge passed: faults it would miss (1.114.0)."""
        return sum(1 for m in self.mistakes if not m["label"])

    @property
    def wrong_fails(self) -> int:
        """Replies labelled right that the judge failed: false alarms (1.114.0)."""
        return sum(1 for m in self.mistakes if m["label"])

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
        labelled_right = self.judged - self.labelled_wrong
        lines.append(
            f"  passed {self.wrong_passes} of {self.labelled_wrong} wrong replies; "
            f"failed {self.wrong_fails} of {labelled_right} right replies"
        )
        if self.judged and not (self.labelled_wrong and labelled_right):
            kind = "right" if self.labelled_wrong else "wrong"
            lines.append(
                f"  no {kind} replies among the examples, so this does not show "
                f"whether the judge can tell the two apart"
            )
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
            "wrong_passes": self.wrong_passes,
            "wrong_fails": self.wrong_fails,
            "labelled_wrong": self.labelled_wrong,
            "mistakes": self.mistakes,
        }


def _check_example(i: int, ex: Any) -> dict[str, Any]:
    if not isinstance(ex, dict) or "output" not in ex or not isinstance(ex.get("passed"), bool):
        raise EvalError(
            f"calibration example {i}: needs 'output' and a boolean 'passed' "
            "(the verdict you expect from the judge)"
        )
    return ex


def _examples_of(run: dict[str, Any]) -> list[dict[str, Any]]:
    """The cases of a :func:`~fastaiagent.eval.load_run` result a person labelled."""
    examples = [
        {
            "input": c.get("input", ""),
            "output": c.get("actual_output") or "",
            "expected": c.get("expected_output"),
            "passed": bool(c["human_passed"]),
            "tool_calls": c.get("tool_calls"),
        }
        for c in run.get("cases") or []
        if c.get("human_passed") is not None
    ]
    if not examples:
        raise EvalError(
            "calibrate_judge: no case of this run is labelled. Mark cases right or wrong "
            "on the run's page in the Local UI, then load the run again."
        )
    return examples


def label_agreement(cases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """How a run's stored verdicts compare with a person's labels (1.114.0).

    ``None`` when no case is labelled. No model call: it reads the verdicts the
    run already has, for each scorer and for the case as a whole (``overall``).
    A verdict that errored or did not apply is left out of ``judged``.
    """
    from fastaiagent.eval.compare import case_outcome
    from fastaiagent.eval.scorer import verdict_outcome

    labelled = [c for c in cases if c.get("human_passed") is not None]
    if not labelled:
        return None

    def tally(pairs: list[tuple[bool, str]]) -> dict[str, int]:
        judged = [(label, o) for label, o in pairs if o in ("passed", "failed")]
        wrong_pass = sum(1 for label, o in judged if not label and o == "passed")
        wrong_fail = sum(1 for label, o in judged if label and o == "failed")
        return {
            "judged": len(judged),
            "agreed": len(judged) - wrong_pass - wrong_fail,
            "wrong_passes": wrong_pass,
            "wrong_fails": wrong_fail,
        }

    scorers: dict[str, list[tuple[bool, str]]] = {}
    for c in labelled:
        per = c.get("per_scorer")
        for name, verdict in (per if isinstance(per, dict) else {}).items():
            scorers.setdefault(name, []).append((bool(c["human_passed"]), verdict_outcome(verdict)))
    return {
        "labelled": len(labelled),
        "overall": tally([(bool(c["human_passed"]), case_outcome(c)) for c in labelled]),
        "scorers": {name: tally(pairs) for name, pairs in scorers.items()},
    }


async def acalibrate_judge(
    judge: Scorer,
    examples: list[dict[str, Any]] | dict[str, Any],
    *,
    min_agreement: float = 1.0,
    concurrency: int = 4,
) -> CalibrationReport:
    """Async twin of :func:`calibrate_judge`."""
    if isinstance(examples, dict):
        examples = _examples_of(examples)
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
    agreed = errored = labelled_wrong = 0
    mistakes: list[dict[str, Any]] = []
    for i, (ex, v) in enumerate(zip(checked, verdicts)):
        if v.outcome not in ("passed", "failed"):
            errored += 1
            continue
        labelled_wrong += not ex["passed"]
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
        labelled_wrong=labelled_wrong,
    )


def calibrate_judge(
    judge: Scorer,
    examples: list[dict[str, Any]] | dict[str, Any],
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
    was judged and agreement is at least ``min_agreement``. ``wrong_passes`` and
    ``wrong_fails`` (1.114.0) say which way it was wrong.

    ``examples`` can also be what ``load_run(...)`` returns: the cases a person
    marked right or wrong in the Local UI are used, each with the tool calls of
    its trace (1.114.0). Pass the report to
    ``gate(..., calibration=report)`` to make a run invalid when the judge is
    not trustworthy.
    """
    return run_sync(
        acalibrate_judge(judge, examples, min_agreement=min_agreement, concurrency=concurrency)
    )
