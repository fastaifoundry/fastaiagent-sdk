"""Load and compare persisted eval runs (Agent CI baselines).

The Local UI has compared two runs since the EvalComparePage shipped, but the
logic lived inside the authed HTTP route — unreachable from Python or CI.
This module is the single home for that logic:

* :func:`load_run` — read one persisted run (+ cases) straight from
  ``local.db`` by ``run_id`` or ``run_name`` (latest wins).
* :func:`align_cases` / :func:`scorer_deltas` — the ordinal-then-input case
  alignment and per-scorer delta computation the UI route now delegates to.
* :func:`compare_cases` — every case in one bucket: regressed / improved /
  unchanged / errored / only in one run, plus score drift (1.89.0).
* :func:`compare_rows` — the same for runs made with ``repeats=N``: dataset rows
  are compared by how many of their repeats passed, not repeat by repeat (1.114.0).
* :func:`compare_runs` — the same, plus the rate deltas, as a plain dataclass
  for pytest and the CLI to gate on.

Errored (infra-failed, unscored) cases are non-signal on either side: an
outage must not read as a regression or an improvement. Since 1.89.0 they are
listed in their own bucket instead of being dropped.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastaiagent._internal.errors import EvalError

logger = logging.getLogger(__name__)

_JSON_CASE_KEYS = ("per_scorer", "input", "expected_output", "actual_output")
_JSON_RUN_KEYS = ("scorers", "metadata")


def _unpack(row: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    out = dict(row)
    for key in keys:
        if key in out and isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key])
            except json.JSONDecodeError:
                logger.debug("Failed to parse JSON for eval field %r", key, exc_info=True)
    return out


def case_outcome_detail(case: dict[str, Any]) -> tuple[str, str | None]:
    """``(outcome, errored_kind)`` for one stored case. The one shared rule (1.89.0).

    First match wins:

    1. ``("errored", "agent")`` — the agent run failed or paused (``error``).
    2. ``("failed", None)`` — any applicable verdict failed. A fail stays a fail
       even when another scorer errored.
    3. ``("errored", "scorer")`` — a verdict errored (the check could not run).
    4. ``("errored", "unscored")`` — no verdict applied (all skipped, or none).
       This was ``"passed"``: a case nothing checked read as a pass.
    5. ``("passed", None)``.

    Mirrored by ``evalCaseOutcome`` in the UI.
    """
    from fastaiagent.eval.scorer import verdict_outcome

    if case.get("error"):
        return "errored", "agent"
    per = case.get("per_scorer") or {}
    if not isinstance(per, dict):
        per = {}
    outcomes = [verdict_outcome(v) for v in per.values()]
    if "failed" in outcomes:
        return "failed", None
    if "errored" in outcomes:
        return "errored", "scorer"
    if "passed" not in outcomes:
        return "errored", "unscored"
    return "passed", None


def case_outcome(case: dict[str, Any]) -> str:
    """``passed`` | ``failed`` | ``errored``; see :func:`case_outcome_detail`."""
    return case_outcome_detail(case)[0]


def summarize_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Case and check counts for a run's stored cases (1.89.0).

    *Cases*: passed / failed / errored, and ``case_pass_rate`` = passed over
    passed + failed (``None`` when no case reached a verdict). *Checks*: every
    applicable verdict; ``check_pass_rate`` is passed over passed + failed, the
    rate ``overall.pass_rate`` gates and ``eval_runs.pass_rate`` stores. Errored
    and skipped verdicts are counted, never rated.
    """
    from fastaiagent.eval.scorer import verdict_outcome

    counts = {"passed": 0, "failed": 0, "errored": 0}
    checks = {"passed": 0, "failed": 0, "errored": 0, "skipped": 0}
    for case in cases:
        counts[case_outcome(case)] += 1
        if case.get("error"):
            continue
        per = case.get("per_scorer") or {}
        if isinstance(per, dict):
            for v in per.values():
                checks[verdict_outcome(v)] += 1
    judged = counts["passed"] + counts["failed"]
    rated = checks["passed"] + checks["failed"]
    return {
        "case_count": len(cases),
        "case_pass_count": counts["passed"],
        "case_fail_count": counts["failed"],
        "case_error_count": counts["errored"],
        "case_pass_rate": round(counts["passed"] / judged, 4) if judged else None,
        "check_pass_count": checks["passed"],
        "check_fail_count": checks["failed"],
        "check_error_count": checks["errored"],
        "check_skip_count": checks["skipped"],
        "check_pass_rate": round(checks["passed"] / rated, 4) if rated else None,
    }


def _score_of(entry: Any) -> float | None:
    if not isinstance(entry, dict):
        return None
    value = entry.get("score")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def scorer_deltas(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-scorer deltas for one case pair.

    ``passed_before`` / ``passed_after`` / ``changed`` as before; 1.89.0 adds
    ``outcome_before`` / ``outcome_after`` (passed, failed, errored, skipped or
    ``None`` when the scorer did not run on that side) and ``score_before`` /
    ``score_after`` / ``score_delta``. An errored or skipped verdict's score is
    ``None``, never the placeholder 0.0.
    """
    from fastaiagent.eval.scorer import verdict_outcome

    per_a = a.get("per_scorer") or {}
    per_b = b.get("per_scorer") or {}
    if not isinstance(per_a, dict) or not isinstance(per_b, dict):
        return []
    out = []
    for scorer in sorted(set(per_a) | set(per_b)):
        ra = per_a.get(scorer)
        rb = per_b.get(scorer)
        pa = bool(ra.get("passed")) if isinstance(ra, dict) else False
        pb = bool(rb.get("passed")) if isinstance(rb, dict) else False
        oa = verdict_outcome(ra) if isinstance(ra, dict) else None
        ob = verdict_outcome(rb) if isinstance(rb, dict) else None
        sa = _score_of(ra) if oa in ("passed", "failed") else None
        sb = _score_of(rb) if ob in ("passed", "failed") else None
        out.append(
            {
                "scorer": scorer,
                "passed_before": pa,
                "passed_after": pb,
                "changed": pa != pb,
                "outcome_before": oa,
                "outcome_after": ob,
                "score_before": sa,
                "score_after": sb,
                "score_delta": round(sb - sa, 4) if sa is not None and sb is not None else None,
            }
        )
    return out


def _input_key(case: dict[str, Any]) -> str | None:
    try:
        return json.dumps(case.get("input"), sort_keys=True)
    except (TypeError, ValueError):
        logger.debug("Failed to serialize eval case input for comparison", exc_info=True)
        return None


def align_cases(
    cases_a: list[dict[str, Any]], cases_b: list[dict[str, Any]]
) -> tuple[
    list[tuple[dict[str, Any], dict[str, Any]]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """``(pairs, only_in_a, only_in_b)``: align cases across two runs.

    By ``ordinal`` when both runs hold the same input there, by ``input``
    equality otherwise, so reordered datasets still match. Each ``b`` case is
    used at most once (1.89.0): duplicate inputs pair in order instead of all
    pairing with the last duplicate. Cases with no partner are returned rather
    than dropped, so a compare can say what it could not compare.

    The input check matters: before 1.87.0 ``evaluate()`` stored ordinals in the
    order its concurrent cases *finished*, so the same ordinal in two runs of one
    dataset could hold different inputs — and a comparison paired them anyway.
    """

    input_key = _input_key
    index_b: dict[Any, int] = {}
    by_input: dict[str, list[int]] = {}
    for i, c in enumerate(cases_b):
        key = c.get("ordinal")
        if key is not None:
            index_b.setdefault(key, i)
        ikey = input_key(c)
        if ikey is not None:
            by_input.setdefault(ikey, []).append(i)

    used: set[int] = set()
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    only_a: list[dict[str, Any]] = []
    for ca in cases_a:
        a_key = input_key(ca)
        j = index_b.get(ca.get("ordinal"))
        if j is not None and (j in used or (a_key is not None and input_key(cases_b[j]) != a_key)):
            j = None  # same position, different (or already paired) case
        if j is None and a_key is not None:
            j = next((k for k in by_input.get(a_key, ()) if k not in used), None)
        if j is None:
            only_a.append(ca)
            continue
        used.add(j)
        pairs.append((ca, cases_b[j]))
    only_b = [c for i, c in enumerate(cases_b) if i not in used]
    return pairs, only_a, only_b


def match_cases(
    cases_a: list[dict[str, Any]], cases_b: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The matched pairs of :func:`align_cases`; unmatched cases are left out."""
    return align_cases(cases_a, cases_b)[0]


@dataclass
class CaseComparison:
    """Every case of two runs, in exactly one of regressed / improved /
    unchanged / errored / only_in_a / only_in_b (1.89.0).

    ``errored`` holds pairs where either side errored, as
    ``{"a", "b", "side"}`` with ``side`` one of ``a`` / ``b`` / ``both``: an
    outage is neither a regression nor an improvement, but it is not silence
    either. ``drifted`` is an annotation on the unchanged pairs, not another
    bucket: those whose case outcome held while a scorer's score moved by at
    least ``drift_threshold`` (each entry lists only the scorers that moved).
    """

    regressed: list[dict[str, Any]] = field(default_factory=list)
    improved: list[dict[str, Any]] = field(default_factory=list)
    unchanged_pass: int = 0
    unchanged_fail: int = 0
    errored: list[dict[str, Any]] = field(default_factory=list)
    only_in_a: list[dict[str, Any]] = field(default_factory=list)
    only_in_b: list[dict[str, Any]] = field(default_factory=list)
    drifted: list[dict[str, Any]] = field(default_factory=list)
    shifted: list[dict[str, Any]] = field(default_factory=list)
    """Repeated runs only (1.114.0): rows whose pass count moved, but by no more
    than the same agent can move between two runs. See :func:`compare_rows`."""


def compare_cases(
    cases_a: list[dict[str, Any]],
    cases_b: list[dict[str, Any]],
    *,
    drift_threshold: float = 0.1,
) -> CaseComparison:
    """Bucket two runs' cases; see :class:`CaseComparison`."""
    pairs, only_a, only_b = align_cases(cases_a, cases_b)
    out = CaseComparison(only_in_a=only_a, only_in_b=only_b)
    for ca, cb in pairs:
        oa, ob = case_outcome(ca), case_outcome(cb)
        deltas = scorer_deltas(ca, cb)
        entry = {"a": ca, "b": cb, "scorer_deltas": deltas}
        if oa == "errored" or ob == "errored":
            side = "both" if oa == ob else ("a" if oa == "errored" else "b")
            out.errored.append({**entry, "side": side})
        elif oa == "passed" and ob != "passed":
            out.regressed.append(entry)
        elif ob == "passed" and oa != "passed":
            out.improved.append(entry)
        else:
            if oa == "passed":
                out.unchanged_pass += 1
            else:
                out.unchanged_fail += 1
            moved = [
                d
                for d in deltas
                if d["score_delta"] is not None and abs(d["score_delta"]) >= drift_threshold
            ]
            if moved:
                out.drifted.append({**entry, "scorer_deltas": moved})
    return out


def run_repeats(run: dict[str, Any]) -> int:
    """How many times each row ran (``metadata.repeats``); 1 when not recorded."""
    meta = run.get("metadata")
    value = meta.get("repeats") if isinstance(meta, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 1 else 1


def group_rows(cases: list[dict[str, Any]], repeats: int) -> list[list[dict[str, Any]]]:
    """A run's cases as dataset rows, each a list of its repeats (1.114.0).

    A case saved since 1.114.0 says which row it is (``row_index``). An older
    repeated run is rebuilt from its ordinals (``repeat * rows + row``), and by
    input when they do not line up, as in a pytest session whose cases ran a
    different number of times.
    """
    if repeats <= 1:
        return [[c] for c in cases]
    keys: list[Any] = [c.get("row_index") for c in cases]
    if any(k is None for k in keys):
        inputs = [_input_key(c) for c in cases]
        rows = len(cases) // repeats
        by_position = [i % rows if rows else i for i in range(len(cases))]
        lines_up = len(cases) == rows * repeats and all(
            inputs[i] == inputs[by_position[i]] for i in range(len(cases))
        )
        by_input = [i if k is None else k for i, k in enumerate(inputs)]
        keys = by_position if lines_up else by_input
    grouped: dict[Any, list[dict[str, Any]]] = {}
    for key, case in zip(keys, cases):
        grouped.setdefault(key, []).append(case)
    return list(grouped.values())


def row_tally(cases: list[dict[str, Any]]) -> dict[str, int]:
    """``{"passed", "judged", "total"}`` over one row's repeats. An errored repeat
    is not judged: it is not a wrong answer."""
    outcomes = [case_outcome(c) for c in cases]
    passed = outcomes.count("passed")
    return {
        "passed": passed,
        "judged": passed + outcomes.count("failed"),
        "total": len(cases),
    }


#: A drop this unlikely between two runs of an unchanged agent counts as a change.
_CLEAR_CHANGE_P = 0.1


def _is_clear_drop(before: dict[str, int], after: dict[str, int]) -> bool:
    """Whether ``after`` passing less often is more than run-to-run variation.

    True when every judged repeat passed before and none does now, or when a
    one-sided Fisher exact test puts the drop at 0.1 or less. With 5 repeats,
    5/5 -> 2/5 is clear and 5/5 -> 3/5 is not.
    """
    pa, na, pb, nb = before["passed"], before["judged"], after["passed"], after["judged"]
    if pa == na and pb == 0:
        return True
    passes, total = pa + pb, na + nb
    ways = sum(
        math.comb(passes, k) * math.comb(total - passes, nb - k)
        for k in range(max(0, nb - (total - passes)), pb + 1)
    )
    return ways / math.comb(total, nb) <= _CLEAR_CHANGE_P


def _shown_repeat(cases: list[dict[str, Any]], prefer: str) -> dict[str, Any]:
    """The repeat that stands for its row: the first with outcome ``prefer``, else
    the first judged one, else the first."""
    outcomes = [case_outcome(c) for c in cases]
    for wanted in ((prefer,), ("passed", "failed")):
        for case, outcome in zip(cases, outcomes):
            if outcome in wanted:
                return case
    return cases[0]


def align_rows(
    rows_a: list[list[dict[str, Any]]], rows_b: list[list[dict[str, Any]]]
) -> tuple[
    list[tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    list[list[dict[str, Any]]],
    list[list[dict[str, Any]]],
]:
    """:func:`align_cases` for grouped rows: by row position, then by input."""

    def stand_ins(rows: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        return [{"ordinal": i, "input": r[0].get("input"), "rows": r} for i, r in enumerate(rows)]

    pairs, only_a, only_b = align_cases(stand_ins(rows_a), stand_ins(rows_b))
    return (
        [(a["rows"], b["rows"]) for a, b in pairs],
        [a["rows"] for a in only_a],
        [b["rows"] for b in only_b],
    )


def compare_rows(
    rows_a: list[list[dict[str, Any]]], rows_b: list[list[dict[str, Any]]]
) -> CaseComparison:
    """Compare repeated runs row by row, on how many repeats passed (1.114.0).

    Pairing repeat 3 with repeat 3 made an unchanged agent look like it had
    regressed: a row that passes 4 times in 5 fails a different repeat each run.
    Here a row is ``regressed`` / ``improved`` only on a clear move, and
    ``shifted`` on a smaller one. Each entry has ``runs_a`` and ``runs_b``
    (:func:`row_tally`); its ``a`` and ``b`` are one repeat from each side that
    shows the change. A row no repeat of which was judged on either side is
    ``errored``. Score drift is not computed for repeated runs.
    """
    pairs, only_a, only_b = align_rows(rows_a, rows_b)
    out = CaseComparison(only_in_a=[r[0] for r in only_a], only_in_b=[r[0] for r in only_b])
    for ra, rb in pairs:
        ta, tb = row_tally(ra), row_tally(rb)
        if not ta["judged"] or not tb["judged"]:
            side = "b" if ta["judged"] else ("a" if tb["judged"] else "both")
            entry = _row_entry(ra, rb, ta, tb, "passed", "passed")
            out.errored.append({**entry, "side": side})
            continue
        # Compared as whole numbers: 3/3 and 5/5 are the same rate.
        move = tb["passed"] * ta["judged"] - ta["passed"] * tb["judged"]
        if move < 0:
            entry = _row_entry(ra, rb, ta, tb, "passed", "failed")
            (out.regressed if _is_clear_drop(ta, tb) else out.shifted).append(entry)
        elif move > 0:
            entry = _row_entry(ra, rb, ta, tb, "failed", "passed")
            (out.improved if _is_clear_drop(tb, ta) else out.shifted).append(entry)
        elif ta["passed"] == ta["judged"]:
            out.unchanged_pass += 1
        else:
            out.unchanged_fail += 1
    return out


def _row_entry(
    ra: list[dict[str, Any]],
    rb: list[dict[str, Any]],
    ta: dict[str, int],
    tb: dict[str, int],
    prefer_a: str,
    prefer_b: str,
) -> dict[str, Any]:
    a, b = _shown_repeat(ra, prefer_a), _shown_repeat(rb, prefer_b)
    return {"a": a, "b": b, "scorer_deltas": scorer_deltas(a, b), "runs_a": ta, "runs_b": tb}


@dataclass
class RunComparison:
    """Case-matched comparison of run ``a`` (baseline) vs run ``b`` (current)."""

    run_a: dict[str, Any]
    run_b: dict[str, Any]
    regressed: list[dict[str, Any]] = field(default_factory=list)
    improved: list[dict[str, Any]] = field(default_factory=list)
    unchanged_pass: int = 0
    unchanged_fail: int = 0
    pass_rate_delta: float = 0.0
    """Checks rate delta (``eval_runs.pass_rate``). Stays a float, ``0.0`` when
    either side has no rate; read :attr:`pass_rate_comparable` first."""
    errored: list[dict[str, Any]] = field(default_factory=list)
    only_in_a: list[dict[str, Any]] = field(default_factory=list)
    only_in_b: list[dict[str, Any]] = field(default_factory=list)
    drifted: list[dict[str, Any]] = field(default_factory=list)
    case_pass_rate_delta: float | None = None
    """Cases rate delta; ``None`` when either run has no judged case."""
    pass_rate_comparable: bool = True
    """False when the two runs stored ``pass_rate`` under different rules: a
    run persisted before 1.89.0 counted errored and skipped verdicts as fails."""
    shifted: list[dict[str, Any]] = field(default_factory=list)
    """Repeated runs only (1.114.0): rows that passed more or less often, within
    what the same agent does between two runs. Not in :attr:`has_regressions`."""
    repeats_a: int = 1
    repeats_b: int = 1

    @property
    def by_row(self) -> bool:
        """The counts are dataset rows, because a run repeated them (1.114.0)."""
        return self.repeats_a > 1 or self.repeats_b > 1

    @property
    def has_regressions(self) -> bool:
        return bool(self.regressed)

    def describe(self) -> list[str]:
        def rate(run: dict[str, Any]) -> str:
            value = run.get("pass_rate")
            return f"{value:.4f}" if isinstance(value, (int, float)) else "n/a"

        lines = [
            f"baseline: {self.run_a.get('run_name') or self.run_a.get('run_id')} "
            f"pass_rate={rate(self.run_a)}",
            f"current:  {self.run_b.get('run_name') or self.run_b.get('run_id')} "
            f"pass_rate={rate(self.run_b)} "
            f"(delta {self.pass_rate_delta:+.4f})",
            f"regressed={len(self.regressed)} improved={len(self.improved)} "
            f"unchanged_pass={self.unchanged_pass} unchanged_fail={self.unchanged_fail}",
        ]
        if self.by_row:
            lines.append(
                f"counted per row, over {self.repeats_a} and {self.repeats_b} runs of each; "
                f"within run-to-run variation={len(self.shifted)}"
            )
        if self.case_pass_rate_delta is not None:
            lines.append(f"cases pass_rate delta {self.case_pass_rate_delta:+.4f}")
        if self.errored or self.only_in_a or self.only_in_b or self.drifted:
            lines.append(
                f"errored={len(self.errored)} only_in_baseline={len(self.only_in_a)} "
                f"only_in_current={len(self.only_in_b)}"
                # Not computed for repeated runs, so not reported as 0.
                + ("" if self.by_row else f" score_drift={len(self.drifted)}")
            )
        if not self.pass_rate_comparable:
            lines.append(
                "warning: one run was persisted before 1.89.0, when pass_rate "
                "counted errored and skipped checks as failures; the pass_rate delta "
                "is not like for like. Re-run and re-publish the baseline."
            )

        def runs(entry: dict[str, Any]) -> str:
            before, after = entry["runs_a"], entry["runs_b"]
            return (
                f"passed {before['passed']}/{before['judged']} -> "
                f"{after['passed']}/{after['judged']}"
            )

        def snippet(entry: dict[str, Any]) -> str:
            text = json.dumps(entry["a"].get("input"), default=str)
            return text if len(text) <= 80 else text[:77] + "..."

        for entry in self.regressed:
            changed = [d["scorer"] for d in entry["scorer_deltas"] if d["changed"]]
            counts = f"{runs(entry)}; " if "runs_a" in entry else ""
            scorers = f"scorers: {', '.join(changed) or 'n/a'}"
            lines.append(f"  regressed: {snippet(entry)} ({counts}{scorers})")
        for entry in self.shifted:
            lines.append(f"  within variation: {snippet(entry)} ({runs(entry)})")
        return lines


def bucket_cases(
    cases_a: list[dict[str, Any]], cases_b: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """``(regressed, improved, unchanged_pass, unchanged_fail)`` of
    :func:`compare_cases`; errored and unmatched cases are left out."""
    c = compare_cases(cases_a, cases_b)
    return c.regressed, c.improved, c.unchanged_pass, c.unchanged_fail


def summary_version(run: dict[str, Any]) -> int:
    """``eval_runs.summary_version``; 1 for a run persisted before 1.89.0."""
    value = run.get("summary_version")
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 1


#: SQL true for a run whose recorded gate did not reject it. A run never gated
#: counts as accepted; ``json_valid`` guards rows whose metadata is malformed.
_ACCEPTED_SQL = (
    "COALESCE(CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.gate_outcome') "
    "END, 'passed') = 'passed'"
)


def load_run(
    run_ref: str, *, db_path: str | Path | None = None, accepted_only: bool = False
) -> dict[str, Any]:
    """Load one persisted eval run as ``{"run": {...}, "cases": [...]}``.

    ``run_ref`` is a ``run_id`` (exact) or a ``run_name`` (the most recent
    run with that name wins — so ``--eval-baseline main`` selects the last
    persisted run named ``main``). Raises :class:`EvalError` when not found.

    ``accepted_only=True`` makes a *name* lookup skip runs whose recorded gate
    was ``failed`` or ``invalid``, so a regression can never become the next
    baseline just by being the newest run with that name (1.89.0). An exact
    ``run_id`` is always honoured.

    A case someone marked right or wrong in the Local UI has ``human_passed``
    (1 or 0), ``human_note`` and, when its trace is still there, ``tool_calls``
    (1.114.0), so the whole result can be handed to ``calibrate_judge``.
    """
    from fastaiagent._internal.config import get_config
    from fastaiagent.ui.db import init_local_db

    resolved = Path(db_path) if db_path is not None else Path(get_config().local_db_path)
    if not resolved.exists():
        raise EvalError(f"No local eval DB at {resolved} — nothing has been persisted yet")
    db = init_local_db(resolved)
    try:
        row = db.fetchone("SELECT * FROM eval_runs WHERE run_id = ?", (run_ref,))
        if row is None:
            accepted = f" AND {_ACCEPTED_SQL}" if accepted_only else ""
            row = db.fetchone(
                f"SELECT * FROM eval_runs WHERE run_name = ?{accepted} "
                "ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (run_ref,),
            )
        if row is None:
            which = "latest accepted run_name" if accepted_only else "latest run_name"
            raise EvalError(f"Eval run {run_ref!r} not found (tried run_id, then {which})")
        cases = db.fetchall(
            "SELECT * FROM eval_cases WHERE run_id = ? ORDER BY ordinal",
            (row["run_id"],),
        )
        unpacked = [_unpack(dict(c), _JSON_CASE_KEYS) for c in cases]
        labelled = [c for c in unpacked if c.get("human_passed") is not None]
        if labelled:
            from fastaiagent.eval._tool_text import tool_calls_by_trace

            calls = tool_calls_by_trace(db, [c["trace_id"] for c in labelled if c["trace_id"]])
            for case in labelled:
                case["tool_calls"] = calls.get(case["trace_id"])
        return {"run": _unpack(dict(row), _JSON_RUN_KEYS), "cases": unpacked}
    finally:
        db.close()


def compare_runs(
    baseline: str | dict[str, Any],
    current: str | dict[str, Any],
    *,
    db_path: str | Path | None = None,
) -> RunComparison:
    """Compare two persisted runs (baseline first). Accepts run refs (see
    :func:`load_run`) or already-loaded ``{"run", "cases"}`` dicts.

    When either run was made with ``repeats=N``, dataset rows are compared by how
    many of their repeats passed (:func:`compare_rows`, 1.114.0), so the counts
    are rows and a move the same agent makes between two runs is in ``shifted``.
    """
    a = load_run(baseline, db_path=db_path) if isinstance(baseline, str) else baseline
    b = load_run(current, db_path=db_path) if isinstance(current, str) else current
    repeats_a, repeats_b = run_repeats(a["run"]), run_repeats(b["run"])
    if repeats_a > 1 or repeats_b > 1:
        cmp = compare_rows(group_rows(a["cases"], repeats_a), group_rows(b["cases"], repeats_b))
    else:
        cmp = compare_cases(a["cases"], b["cases"])
    rate_a = summarize_cases(a["cases"])["case_pass_rate"]
    rate_b = summarize_cases(b["cases"])["case_pass_rate"]
    return RunComparison(
        run_a=a["run"],
        run_b=b["run"],
        regressed=cmp.regressed,
        improved=cmp.improved,
        unchanged_pass=cmp.unchanged_pass,
        unchanged_fail=cmp.unchanged_fail,
        pass_rate_delta=round(
            (b["run"].get("pass_rate") or 0.0) - (a["run"].get("pass_rate") or 0.0), 4
        ),
        errored=cmp.errored,
        only_in_a=cmp.only_in_a,
        only_in_b=cmp.only_in_b,
        drifted=cmp.drifted,
        case_pass_rate_delta=(
            round(rate_b - rate_a, 4) if rate_a is not None and rate_b is not None else None
        ),
        pass_rate_comparable=summary_version(a["run"]) == summary_version(b["run"]),
        shifted=cmp.shifted,
        repeats_a=repeats_a,
        repeats_b=repeats_b,
    )
