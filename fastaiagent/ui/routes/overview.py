"""Overview / home dashboard endpoint."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from fastaiagent.trace.provenance import non_production_filter
from fastaiagent.trace.storage import TraceStore
from fastaiagent.trace.top_steps import START_MISSING_SQL
from fastaiagent.ui.deps import get_context, project_filter, require_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["overview"])

#: Run kinds that measure an agent's quality. A dataset check (``ui-echo``)
#: runs an echo agent, and an AutoLLM candidate (``optimize``) is an
#: experiment; neither belongs in the headline.
_QUALITY_KINDS = ("evaluate", "cli", "pytest", "ui")


def _eval_week(
    db: Any, week_ago: str, pid_clause: str, pid_params: Any, project_id: str
) -> dict[str, Any]:
    """The last week's eval health, cases first (D14, 1.89.0).

    ``avg_pass_rate_last_7d`` averaged the checks rate of every run, dataset
    checks and AutoLLM candidates included. This takes the **latest** run per
    dataset among quality kinds and averages their case pass rates. A run whose
    recorded gate is ``invalid`` (an outage) is skipped: counted in
    ``eval_gate_failures_7d`` and ``eval_runs_excluded_7d``, not in the rate.
    """
    rows = db.fetchall(
        f"""SELECT run_id, dataset_name, run_name, kind, started_at, case_pass_rate,
                  case_count, metadata
           FROM eval_runs WHERE started_at >= ? {pid_clause}
           ORDER BY started_at DESC""",
        (week_ago, *pid_params),
    )
    latest: dict[str, float] = {}
    counted = excluded = gate_failures = 0
    for r in rows:
        try:
            meta = json.loads(r.get("metadata") or "{}")
        except (TypeError, ValueError):
            meta = {}
        kind = r.get("kind")
        if kind is not None and kind not in _QUALITY_KINDS:
            excluded += 1
            continue
        outcome = meta.get("gate_outcome") if isinstance(meta, dict) else None
        if outcome in ("failed", "invalid"):
            gate_failures += 1
        if outcome == "invalid":
            # An outage is not a quality reading: it is reported as a gate
            # failure above and must not drag the headline (nor raise the
            # below-70% alarm); the dataset's last valid run stands.
            excluded += 1
            continue
        counted += 1
        rate = r.get("case_pass_rate")
        if rate is None and r.get("case_count") is None:
            from fastaiagent.ui.routes.evals import _case_columns

            rate = _case_columns(db, r["run_id"], project_id=project_id)["case_pass_rate"]
        key = r.get("dataset_name") or r.get("run_name") or r["run_id"]
        if rate is not None and key not in latest:
            latest[key] = float(rate)
    return {
        "eval_case_pass_rate_7d": (
            round(sum(latest.values()) / len(latest), 4) if latest else None
        ),
        "eval_datasets_7d": len(latest),
        "eval_runs_counted_7d": counted,
        "eval_runs_excluded_7d": excluded,
        "eval_gate_failures_7d": gate_failures,
    }


@router.get("/overview")
def overview(
    request: Request,
    _user: str = Depends(require_session),
    include_experiments: bool = Query(
        default=False,
        description="Count replay, Playground, learn and eval traces as production.",
    ),
) -> dict[str, Any]:
    ctx = get_context(request)
    pid_clause, pid_params = project_filter(ctx)
    # Experiments are not production traffic (1.89.0): an interrupted replay
    # used to show up here as a failing production trace.
    np_clause, np_params = non_production_filter(include=include_experiments)
    db = ctx.db()
    try:
        now = datetime.now(tz=timezone.utc)
        day_ago = (now - timedelta(hours=24)).isoformat()
        week_ago = (now - timedelta(days=7)).isoformat()

        total_day = db.fetchone(
            f"SELECT COUNT(DISTINCT trace_id) AS n FROM spans "
            f"WHERE start_time >= ? {pid_clause} {np_clause}",
            (day_ago, *pid_params, *np_params),
        )
        only_clause, only_params = non_production_filter(mode="only")
        experiments_day = db.fetchone(
            f"SELECT COUNT(DISTINCT trace_id) AS n FROM spans "
            f"WHERE start_time >= ? {pid_clause} {only_clause}",
            (day_ago, *pid_params, *only_params),
        )
        # Only OTel ERROR status counts as failing. UNSET (the default when a
        # successful span never sets a status) is *not* a failure — this mirrors
        # how the trace-detail page renders UNSET as OK. Treating ``!= 'OK'`` as
        # failing previously flagged every clean run as failed.
        # And only the **root** span (1.89.0): a run that completed after a
        # ``warn`` guardrail has an ERROR guardrail span under an UNSET root.
        # The trace's status is worked out as in the list, so a failed run whose
        # root is not stored counts too (1.115.0).
        failing_day = db.fetchone(
            f"""SELECT COUNT(*) AS n FROM (
                 SELECT trace_id FROM spans WHERE trace_id IN (
                   SELECT trace_id FROM spans
                   WHERE status = 'ERROR' AND start_time >= ? {pid_clause} {np_clause})
                 GROUP BY trace_id
                 HAVING MIN(start_time) >= ? AND {TraceStore.TRACE_STATUS_SQL} = 'ERROR')""",
            (day_ago, *pid_params, *np_params, day_ago),
        )
        runs_week = db.fetchone(
            f"SELECT COUNT(*) AS n FROM eval_runs WHERE started_at >= ? {pid_clause}",
            (week_ago, *pid_params),
        )
        avg_pass = db.fetchone(
            f"SELECT AVG(pass_rate) AS pr FROM eval_runs WHERE started_at >= ? {pid_clause}",
            (week_ago, *pid_params),
        )
        # GROUP BY trace_id queries can't take a WHERE on project_id without
        # a clause — inject it via the same helper at the outermost WHERE.
        where_for_recent = (
            "WHERE project_id = ?" if ctx.project_id else ""
        )
        # A trace is named by its root span, not by whichever of its span names
        # sorts first: Home listed ``agent.alpha`` for a swarm run whose root was
        # ``swarm.pair``. This was the third hand-written copy of that aggregate
        # and the last one anybody thought to check, so it now shares
        # ``TraceStore``'s expression rather than repeating it.
        recent_traces = db.fetchall(
            f"""SELECT trace_id, {TraceStore.TRACE_NAME_SQL} AS name,
                      MIN(start_time) AS start_time,
                      {TraceStore.TRACE_STATUS_SQL} AS status,
                      {START_MISSING_SQL} AS start_missing
               FROM spans
               WHERE trace_id IN (
                 SELECT trace_id FROM spans
                 WHERE 1=1 {pid_clause} {np_clause}
                 GROUP BY trace_id ORDER BY MIN(start_time) DESC LIMIT 5) {pid_clause}
               GROUP BY trace_id
               ORDER BY start_time DESC""",
            (*pid_params, *np_params, *pid_params),
        )
        recent_runs = db.fetchall(
            f"""SELECT run_id, run_name, dataset_name, pass_rate, started_at,
                      kind, case_pass_rate,
                      CASE WHEN json_valid(metadata)
                           THEN json_extract(metadata, '$.gate_outcome') END AS gate_outcome
               FROM eval_runs
               {where_for_recent}
               ORDER BY started_at DESC
               LIMIT 5""",
            (ctx.project_id,) if ctx.project_id else (),
        )
        eval_week = _eval_week(db, week_ago, pid_clause, pid_params, ctx.project_id)
        prompt_changes = db.fetchall(
            f"""SELECT slug, version, created_at
               FROM prompt_versions
               WHERE created_at >= ? {pid_clause}
               ORDER BY created_at DESC
               LIMIT 10""",
            (week_ago, *pid_params),
        )
        recent_errors = db.fetchall(
            f"""SELECT trace_id, name, start_time, status, attributes
               FROM spans
               WHERE status = 'ERROR' AND start_time >= ? {pid_clause} {np_clause}
               ORDER BY start_time DESC
               LIMIT 10""",
            (day_ago, *pid_params, *np_params),
        )
        from fastaiagent.ui.attrs import attr

        agents_with_errors: dict[str, int] = {}
        for row in recent_errors:
            attrs_raw = row.get("attributes") or "{}"
            try:
                attrs = json.loads(attrs_raw)
            except json.JSONDecodeError:
                attrs = {}
            name = attr(attrs, "agent.name")
            if name:
                agents_with_errors[name] = agents_with_errors.get(name, 0) + 1

        # Phase 10 — durability KPIs for the Home page.
        pending_approvals = db.fetchone(
            f"SELECT COUNT(*) AS n FROM pending_interrupts {where_for_recent}",
            (ctx.project_id,) if ctx.project_id else (),
        )
        failed_executions = db.fetchone(
            f"""SELECT COUNT(DISTINCT execution_id) AS n FROM checkpoints
               WHERE status IN ('failed', 'interrupted') {pid_clause}""",
            tuple(pid_params),
        )

        return {
            "traces_last_24h": total_day["n"] if total_day else 0,
            "experiments_last_24h": experiments_day["n"] if experiments_day else 0,
            "experiments_included": include_experiments,
            "failing_traces_last_24h": failing_day["n"] if failing_day else 0,
            "eval_runs_last_7d": runs_week["n"] if runs_week else 0,
            "avg_pass_rate_last_7d": (avg_pass["pr"] or 0.0) if avg_pass else 0.0,
            **eval_week,
            "pending_approvals_count": (pending_approvals["n"] if pending_approvals else 0),
            "failed_executions_count": (failed_executions["n"] if failed_executions else 0),
            "recent_traces": [
                {**r, "start_missing": bool(r["start_missing"])} for r in recent_traces
            ],
            "recent_eval_runs": recent_runs,
            "prompt_changes_last_7d": prompt_changes,
            "agents_with_errors": [
                {"agent_name": k, "error_count": v}
                for k, v in sorted(agents_with_errors.items(), key=lambda kv: -kv[1])
            ],
        }
    finally:
        db.close()
