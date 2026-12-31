"""Eval runs endpoints.

A read surface over ``eval_runs`` + ``eval_cases``. Each eval run also
drills into the ``spans`` table (via ``eval_cases.trace_id``) to aggregate
cost and latency, so the UI can show cost-per-run + avg case latency
without any extra bookkeeping at write time.

Two actions: ``POST /{run_id}/rerun`` repeats a run the UI started (1.108.0), and
``PUT /{run_id}/cases/{case_id}/label`` stores a person's verdict on a case (1.114.0).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from fastaiagent._internal.storage import saved_text_patterns
from fastaiagent.ui.deps import get_context, project_filter, require_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/evals", tags=["evals"])


def _unpack(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key in (
        "scorers",
        "metadata",
        "per_scorer",
        "input",
        "expected_output",
        "actual_output",
    ):
        if key in out and isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key])
            except json.JSONDecodeError:
                logger.debug("Failed to parse JSON for eval field %r", key, exc_info=True)
    return out


def _delta(a: dict[str, Any], b: dict[str, Any], key: str) -> float | None:
    """``b[key] - a[key]``; ``None`` when either side is unknown."""
    va, vb = a.get(key), b.get(key)
    if va is None or vb is None:
        return None
    return round(float(vb) - float(va), 8)


def _gate_of(run: dict[str, Any]) -> dict[str, Any] | None:
    """The Agent-CI evidence recorded on a run (E10, 1.89.0), or ``None``.

    Read from ``metadata``: the outcome and thresholds the gate demanded, the
    per-threshold checks with their actual values, the error-rate bound, the
    baseline comparison and git provenance. Every part is optional.
    """
    meta = run.get("metadata")
    if not isinstance(meta, dict) or "gate_outcome" not in meta:
        return None
    return {
        "outcome": meta.get("gate_outcome"),
        "thresholds": meta.get("thresholds") or {},
        "checks": meta.get("gate_checks") or [],
        "error": meta.get("gate_error"),
        "invalid_reasons": meta.get("gate_invalid_reasons") or [],
        "baseline": (
            {**(meta.get("baseline") or {}), **(meta.get("gate_baseline") or {})}
            if meta.get("baseline")
            else None
        ),
        "git_sha": meta.get("git_sha"),
        "git_branch": meta.get("git_branch"),
    }


def _run_with_aggregates(db: Any, run: dict[str, Any], *, project_id: str = "") -> dict[str, Any]:
    """Decorate a run row with cost_usd + avg_latency_ms derived from its cases."""
    from fastaiagent.ui.trace_cost import sum_rollups, trace_rollups

    pid_extra = "AND project_id = ?" if project_id else ""
    pid_params: tuple = (project_id,) if project_id else ()
    case_rows = db.fetchall(
        f"SELECT trace_id, scoring_trace_id FROM eval_cases WHERE run_id = ? {pid_extra}",
        (run["run_id"], *pid_params),
    )
    agent_ids = [r["trace_id"] for r in case_rows if r["trace_id"]]
    scoring_ids = [r["scoring_trace_id"] for r in case_rows if r["scoring_trace_id"]]
    # 1.89.0: cost lives on the child llm.* spans; reading the root span only
    # made every run's cost 0 ("—"). The judges' spend is the eval cost, kept
    # apart from the agent's.
    rollups = trace_rollups(db, [*agent_ids, *scoring_ids], project_id=project_id)
    agent_cost, agent_known, latency = sum_rollups(rollups, agent_ids)
    eval_cost, eval_known, _ = sum_rollups(rollups, scoring_ids)
    out = dict(run)
    out["agent_cost_usd"] = agent_cost
    out["agent_cost_known"] = agent_known
    out["eval_cost_usd"] = eval_cost
    out["eval_cost_known"] = eval_known
    out["cost_usd"] = round(agent_cost, 6) if agent_cost is not None else 0.0
    out["avg_latency_ms"] = round(latency, 2) if latency is not None else 0.0
    out["traced_case_count"] = len(agent_ids)
    if out.get("case_count") is None:
        # A row written by an SDK older than 1.89.0 into this database has no
        # case columns: count its stored cases. ``case_count`` used to be
        # pass_count + fail_count, which counted verdicts, not cases.
        out.update(_case_columns(db, run["run_id"], project_id=project_id))
    return out


def _add_case_facts(db: Any, cases: list[dict[str, Any]], *, project_id: str = "") -> None:
    """Give each case what its agent run took and cost (1.108.0).

    Read from the case's trace, the way the run's totals are: ``latency_ms`` is
    the trace's root span, ``cost_usd`` and ``tokens`` the sum of its model
    calls. ``None`` when the case has no trace (it errored before one started,
    or the trace was deleted); ``cost_known`` is False when a model call in the
    trace could not be priced, so the cost shown is a lower bound.
    """
    from fastaiagent.ui.trace_cost import trace_rollups

    rollups = trace_rollups(
        db, [c["trace_id"] for c in cases if c.get("trace_id")], project_id=project_id
    )
    for case in cases:
        rollup = rollups.get(case.get("trace_id") or "")
        duration = rollup.duration_ms if rollup else None
        case["latency_ms"] = round(duration, 2) if duration is not None else None
        case["cost_usd"] = rollup.cost_usd if rollup else None
        case["cost_known"] = bool(rollup and rollup.cost_known)
        case["tokens"] = rollup.tokens if rollup else None


def _case_columns(db: Any, run_id: str, *, project_id: str = "") -> dict[str, Any]:
    from fastaiagent.eval.compare import summarize_cases

    pid_extra = "AND project_id = ?" if project_id else ""
    rows = db.fetchall(
        f"SELECT error, per_scorer FROM eval_cases WHERE run_id = ? {pid_extra}",
        (run_id, *((project_id,) if project_id else ())),
    )
    cases = []
    for r in rows:
        try:
            per = json.loads(r.get("per_scorer") or "{}")
        except (ValueError, TypeError):
            per = {}
        cases.append({"error": r.get("error"), "per_scorer": per})
    s = summarize_cases(cases)
    return {k: v for k, v in s.items() if k.startswith("case_")}


def _scorer_summary(cases: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per-scorer {pass, fail, errored, skipped} counts across a run's cases.

    ``errored`` and ``skipped`` (1.89.0) were counted as fails.
    """
    from fastaiagent.eval.scorer import verdict_outcome

    keys = {"passed": "pass", "failed": "fail", "errored": "errored", "skipped": "skipped"}
    summary: dict[str, dict[str, int]] = {}
    for case in cases:
        per = case.get("per_scorer") or {}
        if not isinstance(per, dict):
            continue
        for scorer, result in per.items():
            bucket = summary.setdefault(scorer, {"pass": 0, "fail": 0, "errored": 0, "skipped": 0})
            bucket[keys[verdict_outcome(result)]] += 1
    return summary


def _case_outcome(case: dict[str, Any]) -> str:
    """'errored' for infra-failed (unscored) cases, else 'passed'/'failed'.

    Before the ``error`` column existed (schema v16) an errored case rendered
    as "passed" — an outage could look green. Logic lives in
    ``fastaiagent.eval.compare.case_outcome`` (shared with pytest/CLI gating).
    """
    from fastaiagent.eval.compare import case_outcome

    return case_outcome(case)


@router.get("")
def list_runs(
    request: Request,
    _user: str = Depends(require_session),
    dataset: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    kind: str | None = Query(
        default=None,
        description=(
            "Comma-separated run kinds to keep: evaluate, cli, pytest, optimize, ui, "
            "ui-echo. ``evaluate`` also matches runs recorded before kinds existed."
        ),
    ),
    exclude_kind: str | None = Query(default=None, description="Comma-separated kinds to drop."),
    q: str | None = Query(default=None, description="Substring of run, dataset or agent name."),
    gate: str | None = Query(
        default=None,
        pattern="^(passed|failed|invalid|none)(,(passed|failed|invalid|none))*$",
        description="Comma-separated recorded gate outcomes; ``none`` = never gated.",
    ),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if dataset:
            clauses.append("dataset_name = ?")
            params.append(dataset)
        if agent:
            clauses.append("agent_name = ?")
            params.append(agent)
        for value, negate in ((kind, False), (exclude_kind, True)):
            kinds = [k.strip() for k in (value or "").split(",") if k.strip()]
            if kinds:
                cond = f"kind IN ({','.join('?' * len(kinds))})"
                if "evaluate" in kinds:
                    cond = f"({cond} OR kind IS NULL)"
                clauses.append(f"NOT {cond}" if negate else cond)
                params.extend(kinds)
        if q:
            clauses.append(
                "(run_name LIKE ? ESCAPE '\\' OR dataset_name LIKE ? ESCAPE '\\'"
                " OR agent_name LIKE ? ESCAPE '\\')"
            )
            # The first pattern is the text itself, with ``_`` and ``%`` as plain
            # characters; the others are for JSON columns.
            params.extend([saved_text_patterns(q)[0]] * 3)
        if gate:
            outcome_sql = (
                "CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.gate_outcome') END"
            )
            wanted = [g for g in gate.split(",") if g]
            named = [g for g in wanted if g != "none"]
            parts = [f"{outcome_sql} IS NULL"] if "none" in wanted else []
            if named:
                parts.append(f"{outcome_sql} IN ({','.join('?' * len(named))})")
                params.extend(named)
            clauses.append(f"({' OR '.join(parts)})")
        if ctx.project_id:
            clauses.append("project_id = ?")
            params.append(ctx.project_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total_row = db.fetchone(f"SELECT COUNT(*) AS n FROM eval_runs {where_sql}", tuple(params))
        total = int((total_row or {}).get("n") or 0)
        rows = db.fetchall(
            f"""SELECT * FROM eval_runs {where_sql}
                ORDER BY started_at DESC
                LIMIT ? OFFSET ?""",
            tuple(params) + (page_size, (page - 1) * page_size),
        )
        enriched = [_run_with_aggregates(db, _unpack(r), project_id=ctx.project_id) for r in rows]
        return {
            "rows": enriched,
            "total": total,
            "page": page,
            "page_size": page_size,
        }
    finally:
        db.close()


@router.get("/trend")
def trend(
    request: Request,
    dataset: str | None = Query(default=None),
    agent: str | None = Query(
        default=None, description="Only runs of this agent (1.108.0), for the Agent page."
    ),
    include: str | None = Query(
        default=None,
        pattern="^all$",
        description="``all`` keeps dataset checks (ui-echo) and AutoLLM candidate runs.",
    ),
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Quality over time, one series per dataset (1.89.0).

    Each point carries the **cases** rate (``case_pass_rate``) first and the
    checks rate (``pass_rate``) second. A dataset check (``ui-echo``, an echo
    agent) and an AutoLLM candidate run are not quality measurements of the
    agent, so they are left out unless ``include=all``. The series key is the
    dataset, or the run name for a pytest session.
    """
    ctx = get_context(request)
    db = ctx.db()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if dataset:
            clauses.append("dataset_name = ?")
            params.append(dataset)
        if agent:
            clauses.append("agent_name = ?")
            params.append(agent)
        if include != "all":
            clauses.append("(kind IS NULL OR kind NOT IN ('ui-echo', 'optimize'))")
        if ctx.project_id:
            clauses.append("project_id = ?")
            params.append(ctx.project_id)
        clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = db.fetchall(
            f"""SELECT * FROM eval_runs {clause} ORDER BY started_at ASC""",
            tuple(params),
        )
        points = []
        for r in rows:
            run = _unpack(r)
            if run.get("case_count") is None:
                run.update(_case_columns(db, run["run_id"], project_id=ctx.project_id))
            raw_meta = run.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            points.append(
                {
                    "started_at": run.get("started_at"),
                    "run_id": run.get("run_id"),
                    "run_name": run.get("run_name"),
                    "kind": run.get("kind"),
                    "dataset_name": run.get("dataset_name"),
                    "series": (
                        run.get("run_name")
                        if run.get("kind") == "pytest"
                        else run.get("dataset_name") or run.get("run_name")
                    ),
                    "case_pass_rate": run.get("case_pass_rate"),
                    "pass_rate": run.get("pass_rate"),
                    "gate_outcome": meta.get("gate_outcome"),
                }
            )
        return {"points": points}
    finally:
        db.close()


@router.get("/compare")
def compare(
    request: Request,
    a: str,
    b: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Compare two eval runs case-by-case.

    Cases are matched by ``ordinal`` when both runs hold the same input there
    and by ``input`` otherwise, so runs that share a dataset but reordered
    cases still align. Each
    regressed / improved entry includes a ``scorer_deltas`` list so the UI
    can highlight *which scorer* changed on that case.
    """
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:

        def get_run(run_id: str) -> dict[str, Any]:
            row = db.fetchone(
                f"SELECT * FROM eval_runs WHERE run_id = ? {pid_clause}",
                (run_id, *pid_params),
            )
            if row is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"Eval run '{run_id}' not found")
            return _run_with_aggregates(db, _unpack(row), project_id=ctx.project_id)

        def get_cases(run_id: str) -> list[dict[str, Any]]:
            return [
                _unpack(r)
                for r in db.fetchall(
                    f"""SELECT * FROM eval_cases
                       WHERE run_id = ? {pid_clause}
                       ORDER BY ordinal""",
                    (run_id, *pid_params),
                )
            ]

        from fastaiagent.eval.compare import align_rows, compare_runs, group_rows, run_repeats

        run_a = get_run(a)
        run_b = get_run(b)
        cases_a, cases_b = get_cases(a), get_cases(b)

        # Matching (ordinal-first, input fallback) + bucketing live in
        # fastaiagent.eval.compare, shared with the pytest plugin and CLI.
        cmp = compare_runs({"run": run_a, "cases": cases_a}, {"run": run_b, "cases": cases_b})

        # 1.108.0: say when the two runs were not asked the same thing. A case
        # only one run has is already listed; a matched case whose expected
        # answer was edited between the runs was compared without a word.
        def expected_of(case: dict[str, Any]) -> str:
            return json.dumps(case.get("expected_output"), sort_keys=True, default=str)

        row_pairs = align_rows(
            group_rows(cases_a, run_repeats(run_a)), group_rows(cases_b, run_repeats(run_b))
        )[0]
        expected_changed = sum(
            1 for ra, rb in row_pairs if expected_of(ra[0]) != expected_of(rb[0])
        )
        version_a, version_b = run_a.get("agent_version"), run_b.get("agent_version")

        return {
            "run_a": run_a,
            "run_b": run_b,
            "expected_changed": expected_changed,
            # True only when both runs recorded the agent's fingerprint and it
            # is the same: the difference between them is not the agent's code.
            "same_agent_version": bool(version_a) and version_a == version_b,
            "regressed": cmp.regressed,
            "improved": cmp.improved,
            "unchanged_pass": cmp.unchanged_pass,
            "unchanged_fail": cmp.unchanged_fail,
            # 1.89.0: what used to be dropped silently.
            "errored": cmp.errored,
            "only_in_a": cmp.only_in_a,
            "only_in_b": cmp.only_in_b,
            "drifted": cmp.drifted,
            # 1.114.0: with repeats, the buckets hold dataset rows and ``shifted``
            # the ones that moved no more than an unchanged agent does.
            "shifted": cmp.shifted,
            "by_row": cmp.by_row,
            "case_pass_rate_delta": cmp.case_pass_rate_delta,
            "pass_rate_comparable": cmp.pass_rate_comparable,
            # None when either run has no checks rate (nothing applied): the
            # library keeps 0.0 for its float callers, the UI must not read
            # that as "no change" (1.89.0).
            "pass_rate_delta": (
                cmp.pass_rate_delta
                if run_a.get("pass_rate") is not None and run_b.get("pass_rate") is not None
                else None
            ),
            "cost_delta_usd": round(
                (run_b.get("cost_usd") or 0.0) - (run_a.get("cost_usd") or 0.0),
                6,
            ),
            "agent_cost_delta_usd": _delta(run_a, run_b, "agent_cost_usd"),
            "eval_cost_delta_usd": _delta(run_a, run_b, "eval_cost_usd"),
        }
    finally:
        db.close()


@router.post("/{run_id}/rerun")
def rerun(
    request: Request,
    run_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Run a UI-started eval again and return the new run (1.108.0).

    Repeats the request the run kept (``metadata.run_request``): the same
    dataset file as it is now, the same registered agent as this server loaded
    it, the same scorers. The new run records ``rerun_of``. A run started from
    code, the CLI or pytest has no stored request (its scorers and agent live in
    that code), so it is refused with the reason: 409.
    """
    from fastaiagent.ui.routes.datasets import RunEvalBody, run_eval_on_dataset

    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        row = db.fetchone(
            f"SELECT * FROM eval_runs WHERE run_id = ? {pid_clause}", (run_id, *pid_params)
        )
    finally:
        db.close()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Eval run '{run_id}' not found")
    meta = _unpack(row).get("metadata")
    saved = meta.get("run_request") if isinstance(meta, dict) else None
    if not isinstance(saved, dict) or not saved.get("dataset"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This run was not started from the Local UI, so the UI has neither its scorers "
            "nor its agent. Run it again where it ran: your code, `fastaiagent eval run` or "
            "pytest.",
        )
    body = RunEvalBody(
        agent_name=saved.get("agent_name"),
        mode="echo" if saved.get("mode") == "echo" else None,
        scorers=saved.get("scorers") or ["exact_match"],
        run_name=saved.get("run_name"),
        repeats=saved.get("repeats") or 1,
    )
    result = run_eval_on_dataset(request, str(saved["dataset"]), body, _user, rerun_of=run_id)
    return {**result.model_dump(), "rerun_of": run_id}


@router.get("/{run_id}/cases/{case_id}/media/{idx}")
def get_case_media(
    request: Request,
    run_id: str,
    case_id: str,
    idx: int,
    _user: str = Depends(require_session),
) -> Any:
    """A case image's or PDF's thumbnail (JPEG), from ``eval_case_media``.

    Only the thumbnail is stored (1.89.0); the case itself holds a descriptor
    (type, media type, size, sha256), never the original bytes.
    """
    from fastapi.responses import Response

    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        owner = db.fetchone(
            f"SELECT case_id FROM eval_cases WHERE case_id = ? AND run_id = ? {pid_clause}",
            (case_id, run_id, *pid_params),
        )
        row = (
            db.fetchone(
                "SELECT thumbnail FROM eval_case_media WHERE case_id = ? AND idx = ?",
                (case_id, idx),
            )
            if owner
            else None
        )
        if row is None or not row.get("thumbnail"):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No thumbnail for this case item")
        return Response(content=row["thumbnail"], media_type="image/jpeg")
    finally:
        db.close()


def _rows_of(run: dict[str, Any], cases: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """A repeated run's dataset rows with how many repeats passed (1.114.0).

    ``None`` for a run that ran each row once. Counted over every case, so a
    filter on the page does not change a row's numbers.
    """
    from fastaiagent.eval.compare import group_rows, row_tally, run_repeats

    repeats = run_repeats(run)
    if repeats <= 1:
        return None
    return [
        {"row": i, "case_ids": [c["case_id"] for c in row], **row_tally(row)}
        for i, row in enumerate(group_rows(cases, repeats))
    ]


class CaseLabelBody(BaseModel):
    passed: bool | None
    """Whether the reply is right, in the person's own judgement. ``null`` clears the label."""
    note: str | None = Field(default=None, max_length=4000)


@router.put("/{run_id}/cases/{case_id}/label")
def label_case(
    request: Request,
    run_id: str,
    case_id: str,
    body: CaseLabelBody,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Store a person's verdict on one case, or clear it (1.114.0).

    It never changes the case's own verdicts or the run's pass rate: it is what
    those are checked against. Local only, it is not part of the platform export.
    """
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        found = db.fetchone(
            f"SELECT case_id, error FROM eval_cases WHERE case_id = ? AND run_id = ? {pid_clause}",
            (case_id, run_id, *pid_params),
        )
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Case '{case_id}' not found")
        if body.passed is not None and found["error"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "The agent failed on this case, so there is no reply to judge",
            )
        note = (body.note or "").strip() or None
        labelled = body.passed is not None
        db.execute(
            "UPDATE eval_cases SET human_passed = ?, human_note = ?, human_labeled_at = ? "
            "WHERE case_id = ?",
            (
                int(body.passed) if body.passed is not None else None,
                note if labelled else None,
                datetime.now(tz=timezone.utc).isoformat() if labelled else None,
                case_id,
            ),
        )
        return {
            "case_id": case_id,
            "human_passed": body.passed,
            "human_note": note if labelled else None,
        }
    finally:
        db.close()


@router.get("/{run_id}")
def get_run(
    request: Request,
    run_id: str,
    _user: str = Depends(require_session),
    scorer: str | None = Query(
        default=None,
        description="Only include cases that have this scorer.",
    ),
    outcome: str | None = Query(
        default=None,
        pattern="^(passed|failed|errored)$",
        description="Filter cases by overall outcome.",
    ),
    q: str | None = Query(
        default=None,
        description="Substring match across input/expected/actual.",
    ),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        run_row = db.fetchone(
            f"SELECT * FROM eval_runs WHERE run_id = ? {pid_clause}",
            (run_id, *pid_params),
        )
        if run_row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Eval run '{run_id}' not found")
        case_rows = db.fetchall(
            f"""SELECT * FROM eval_cases
               WHERE run_id = ? {pid_clause}
               ORDER BY ordinal""",
            (run_id, *pid_params),
        )
        all_cases = [_unpack(c) for c in case_rows]
        _add_case_facts(db, all_cases, project_id=ctx.project_id)
        from fastaiagent.eval.calibration import label_agreement

        # Scorer-summary is over ALL cases, not the filtered subset, so the
        # header stat doesn't shift as the user filters.
        summary = _scorer_summary(all_cases)

        def keep(case: dict[str, Any]) -> bool:
            if scorer and scorer not in (case.get("per_scorer") or {}):
                return False
            if outcome and _case_outcome(case) != outcome:
                return False
            if q:
                needle = q.lower()
                hay = (
                    json.dumps(case.get("input") or "")
                    + json.dumps(case.get("expected_output") or "")
                    + json.dumps(case.get("actual_output") or "")
                ).lower()
                if needle not in hay:
                    return False
            return True

        filtered = [c for c in all_cases if keep(c)]
        # What each case's tools returned: a judge may have been shown it, and a
        # person judging the reply needs it as much (1.114.0). ``None``: not known.
        from fastaiagent.eval._tool_text import tool_calls_by_trace

        calls = tool_calls_by_trace(db, [c["trace_id"] for c in filtered if c.get("trace_id")])
        for case in filtered:
            case["tool_calls"] = calls.get(case.get("trace_id") or "")
        enriched = _run_with_aggregates(db, _unpack(run_row), project_id=ctx.project_id)
        enriched["scorer_summary"] = summary
        enriched["gate"] = _gate_of(enriched)
        return {
            "run": enriched,
            "cases": filtered,
            "total_cases": len(all_cases),
            "rows": _rows_of(enriched, all_cases),
            "label_agreement": label_agreement(all_cases),
        }
    finally:
        db.close()
