"""Trace dashboard endpoints."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from fastaiagent._internal.storage import saved_text_patterns
from fastaiagent.trace.normalize import _SPAN_KIND_MAP
from fastaiagent.trace.provenance import non_production_filter
from fastaiagent.trace.top_steps import (
    START_MISSING_SQL,
    TRACE_STATUS_SQL,
    run_status,
    run_step_sql,
    run_steps,
    start_missing,
    top_steps,
)
from fastaiagent.ui.deps import (
    get_context,
    project_filter,
    require_session,
    trace_in_project,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["traces"])


class TraceRow(BaseModel):
    trace_id: str
    name: str
    start_time: str
    end_time: str | None
    status: str
    span_count: int
    duration_ms: int | None
    agent_name: str | None = None
    thread_id: str | None = None
    total_cost_usd: float | None = None
    # False: a model call has no price, so ``total_cost_usd`` misses it, or is
    # null when no call has one (1.115.0). The UI puts "≥" before the sum.
    cost_known: bool = True
    total_tokens: int | None = None
    runner_type: str = "agent"
    runner_name: str | None = None
    # The source framework of the run, drawn from the
    # ``fastaiagent.framework`` attribute on the root span (stamped by
    # ``enable_otel_capture()`` for a captured framework). Powers the FA /
    # LC / CA / PA badge in the Traces list and the framework filter.
    framework: str | None = None
    # Where the run came from, drawn from the ``fastaiagent.source`` attribute
    # on the root span. Playground runs set it to "playground"; without it
    # surfaced here there is no way to tell an experiment apart from a
    # production run in the Traces list, despite the Playground docs promising
    # exactly that.
    source: str | None = None
    # Whether this trace is starred (present in ``trace_favorites``). Drives the
    # filled star in the Traces list — without it the toggle is write-only and
    # the UI shows no state.
    favorited: bool = False
    # Whether this trace has a (non-blank) note in ``trace_notes`` (1.89.0).
    # Noted traces are what ``curate_from_traces(filter="noted")`` reads.
    noted: bool = False
    # The step that started the run is not stored and what is stored is not a
    # whole run (1.115.0): it was killed or is still going, or a single step ran
    # inside an app's own request span. ``status`` says nothing sure then, so the
    # UI shows "Start not saved" in place of a green OK.
    start_missing: bool = False


class TracesPage(BaseModel):
    rows: list[TraceRow]
    total: int
    page: int
    page_size: int


class SpanRow(BaseModel):
    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    start_time: str
    end_time: str
    status: str
    attributes: dict[str, Any]
    events: list[dict[str, Any]]
    guardrail: dict[str, Any] | None = None
    """For a ``guardrail.*`` span: what the check decided, from its local event
    row (1.89.0): ``event_id``, ``outcome``, ``effect``, ``blocking``,
    ``final_reason``. A guardrail span's OTel status is ERROR for any verdict
    that is not a pass, a ``warn`` included; this says what it did."""


class SpanTreeNode(BaseModel):
    span: SpanRow
    children: list[SpanTreeNode]


SpanTreeNode.model_rebuild()


def _ms(start: str, end: str) -> int | None:
    try:
        a = datetime.fromisoformat(start)
        b = datetime.fromisoformat(end)
        return int((b - a).total_seconds() * 1000)
    except (ValueError, TypeError):
        return None


def _row_attrs(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("attributes") or "{}"
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _summarize_trace(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate a trace's span rows into the fields the UI card needs."""
    agent_name: str | None = None
    thread_id: str | None = None
    start_time = ""
    end_time = ""
    from fastaiagent.ui.attrs import attr

    runner_type: str | None = None
    runner_name: str | None = None
    framework: str | None = None
    source: str | None = None
    for sp in spans:
        attrs = _row_attrs(sp)
        span_name = sp.get("name") or ""
        if framework is None:
            fw = attr(attrs, "framework")
            if fw:
                framework = str(fw)
        if source is None:
            src = attr(attrs, "source")
            if src:
                source = str(src)
        if runner_type is None:
            explicit = attr(attrs, "runner.type")
            # An OpenInference-classified span carries its kind directly. Map it
            # through the same table the write-time normalizer and the control
            # plane use, so a GUARDRAIL/EVALUATOR span is labelled identically
            # everywhere. Needed because the normalizer only runs under
            # enable_otel_capture(), so natively emitted spans reach here with
            # no fastaiagent.runner.type — and would otherwise fall through the
            # name-prefix checks to the model's "agent" default.
            kind = attrs.get("openinference.span.kind") if attrs else None
            mapped_kind = _SPAN_KIND_MAP.get(str(kind).upper()) if kind else None
            if explicit:
                runner_type = str(explicit)
            elif mapped_kind:
                runner_type = mapped_kind
            elif span_name.startswith("chain."):
                runner_type = "chain"
            elif span_name.startswith("swarm."):
                runner_type = "swarm"
            elif span_name.startswith("supervisor."):
                runner_type = "supervisor"
            elif span_name.startswith("playground."):
                # A Prompt Playground run (1.89.0). Traces written before the
                # Playground root stamped ``fastaiagent.runner.type`` fell
                # through to the "agent" default and were badged AGENT.
                runner_type = "playground"
            elif span_name.startswith("retrieval."):
                # A KB search span. It stamps ``runner.type=retrieval`` itself;
                # the prefix covers a span that lost the attribute.
                runner_type = "retrieval"
            elif span_name.startswith("agent."):
                runner_type = "agent"
        if runner_name is None and runner_type:
            runner_name = attr(attrs, f"{runner_type}.name") or attr(attrs, "agent.name")
        if agent_name is None:
            agent_name = attr(attrs, "agent.name")
        if thread_id is None:
            thread_id = attr(attrs, "thread.id") or attr(attrs, "agent.thread_id")
        if not start_time or (sp.get("start_time") and sp["start_time"] < start_time):
            start_time = sp.get("start_time", "")
        if sp.get("end_time", "") > end_time:
            end_time = sp["end_time"]
    # Per-call spans are the truth; the root's agent.tokens_used roll-up is
    # used only when no span carries per-call numbers. Both used to be added,
    # so every agent trace reported twice its tokens (1.89.0).
    from fastaiagent.ui.trace_cost import rollup_spans

    rollup = rollup_spans(spans)
    return {
        "agent_name": agent_name,
        "thread_id": thread_id,
        "total_cost_usd": rollup.cost_usd or None,
        "cost_known": not rollup.unpriced,
        "total_tokens": rollup.tokens,
        "start_time": start_time,
        "end_time": end_time,
        "root_name": next((s["name"] for s in run_steps(spans) if s.get("name")), ""),
        "status": run_status(spans),
        "start_missing": start_missing(spans),
        "runner_type": runner_type or "agent",
        "runner_name": runner_name or agent_name,
        "framework": framework,
        "source": source,
    }


def _fts_available(db: Any) -> bool:
    """Has the v6 ``span_fts`` virtual table been created on this DB?

    Returns False on legacy DBs (pre-v6) and on builds of SQLite that
    didn't have FTS5 compiled in. The route falls back to LIKE-on-JSON
    in that case.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='span_fts'")
    return bool(rows)


def _fts_query(q: str) -> str:
    """Translate a free-text search box into a safe FTS5 MATCH query.

    Tokens are quoted to neutralise FTS metacharacters (``*``, ``"``,
    ``NEAR``, ``-``, ``^``) so user input can't break the parser.
    Multiple tokens are AND-ed (FTS5 default), which matches the
    "search box" mental model the UI users expect.
    """
    tokens = [t for t in q.split() if t]
    if not tokens:
        return ""
    return " ".join('"' + t.replace('"', '""') + '"' for t in tokens)


#: A trace "has a note" only when the note is not blank. A blank row (written
#: before 1.89.0, when saving an empty note stored it) is no note.
_NOTED_SQL = (
    "EXISTS (SELECT 1 FROM trace_notes tn WHERE tn.trace_id = spans.trace_id "
    "AND TRIM(COALESCE(tn.note, '')) <> '')"
)

#: How many trace ids one ``IN (...)`` span fetch binds; under SQLite's
#: historical 999-variable limit with room for the project filter.
_SPAN_FETCH_BATCH = 400


def _any_span_attr_equals(keys: tuple[str, ...]) -> str:
    """SQL: some span of the trace has one of ``keys`` equal to the bound value.

    Binds one ``?`` per key. A cheap SQL **superset** of the Python check in
    ``list_traces`` (the summary reads the first span carrying the key, and a
    match there implies a match here), so it narrows the candidates before
    the per-trace summary and never drops a trace that check would keep.
    """
    ors = " OR ".join(f"json_extract(f.attributes, '$.\"{k}\"') = ?" for k in keys)
    return (
        "EXISTS (SELECT 1 FROM spans f WHERE f.trace_id = spans.trace_id "
        f"AND CASE WHEN json_valid(f.attributes) THEN ({ors}) END)"
    )


def _attr_variants(key: str) -> tuple[str, ...]:
    """The prefix variants :func:`fastaiagent.ui.attrs.attr` reads."""
    return (f"fastaiagent.{key}", key, f"fastai.{key}")


def _spans_by_trace(
    db: Any, trace_ids: list[str], pid_clause: str, pid_params: tuple[Any, ...]
) -> dict[str, list[dict[str, Any]]]:
    """Every span of ``trace_ids``, grouped by trace, each list in start order."""
    out: dict[str, list[dict[str, Any]]] = {tid: [] for tid in trace_ids}
    for i in range(0, len(trace_ids), _SPAN_FETCH_BATCH):
        chunk = trace_ids[i : i + _SPAN_FETCH_BATCH]
        placeholders = ",".join("?" * len(chunk))
        rows = db.fetchall(
            f"SELECT * FROM spans WHERE trace_id IN ({placeholders}) {pid_clause} "
            "ORDER BY start_time",
            (*chunk, *pid_params),
        )
        for r in rows:
            out.setdefault(r["trace_id"], []).append(r)
    return out


@router.get("/traces", response_model=TracesPage)
def list_traces(
    request: Request,
    _user: str = Depends(require_session),
    agent: str | None = Query(default=None),
    trace_status: str | None = Query(default=None, alias="status"),
    q: str | None = Query(default=None, description="Full-text match across span content"),
    thread_id: str | None = Query(default=None),
    runner_type: str | None = Query(
        default=None,
        pattern=(
            "^(agent|chain|swarm|supervisor|playground|retrieval"
            "|llm|tool|embedding|reranker|guardrail|evaluator)$"
        ),
        description=(
            "Filter by the trace's runner type, as the list's ``runner_type`` "
            "column reports it (agent, chain, swarm, supervisor, playground, "
            "retrieval, …)."
        ),
    ),
    runner_name: str | None = Query(
        default=None,
        description="Filter by specific chain/swarm/supervisor name (pairs with runner_type).",
    ),
    framework: str | None = Query(
        default=None,
        # Open-ended slug, not a fixed enum — new frameworks (LangSmith,
        # AutoGen, anything we wrap in the future) should filter without
        # a code change. Pattern is just "non-empty plausible identifier"
        # so we don't open the door to LIKE-injection in callers that
        # later interpolate this value.
        pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$",
        description=(
            "Filter by source framework, drawn from the "
            "``fastaiagent.framework`` attribute on the root span. "
            "Free-text — any value that OTel capture or a custom "
            "instrumentation has stamped on a trace."
        ),
    ),
    source: str | None = Query(
        default=None,
        # Same shape rule as ``framework`` — open-ended slug, validated so a
        # caller that later interpolates it can't smuggle LIKE wildcards.
        pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$",
        description=(
            "Filter by where the run originated, drawn from the "
            "``fastaiagent.source`` attribute on the root span. "
            "Prompt Playground runs are stamped ``playground``, so "
            "``?source=playground`` separates experiments from real traffic."
        ),
    ),
    exclude_experiments: bool = Query(
        default=False,
        description=(
            "Hide replay, Playground, learn and eval traces. The list shows "
            "everything by default: it is the raw record."
        ),
    ),
    production_only: bool = Query(
        default=False,
        description=(
            "The Traces page's Production filter: the same as "
            "``exclude_experiments`` (either one hides experiments)."
        ),
    ),
    noted: bool | None = Query(
        default=None,
        description=(
            "``true``: only traces with a non-blank note; ``false``: only "
            'traces without one. The notes ``curate_from_traces(filter="noted")`` '
            "reads."
        ),
    ),
    min_duration_ms: int | None = Query(default=None),
    max_duration_ms: int | None = Query(default=None),
    min_cost: float | None = Query(default=None),
    max_cost: float | None = Query(default=None),
    min_tokens: int | None = Query(default=None),
    since: str | None = Query(default=None, description="ISO timestamp lower bound"),
    until: str | None = Query(default=None, description="ISO timestamp upper bound"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
) -> TracesPage:
    ctx = get_context(request)
    db = ctx.db()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if ctx.project_id:
            clauses.append("spans.project_id = ?")
            params.append(ctx.project_id)
        if since:
            clauses.append("spans.start_time >= ?")
            params.append(since)
        if until:
            clauses.append("spans.start_time <= ?")
            params.append(until)
        if trace_status:
            # The trace's status is its root span's (1.89.0). Matching any span
            # listed a run that completed after a ``warn`` guardrail (an ERROR
            # guardrail span) as failing. ``OK`` includes ``UNSET``, as the
            # status badge renders it, and leaves out what the badge calls
            # "Start not saved" (1.115.0).
            wanted = ("OK", "UNSET") if trace_status == "OK" else (trace_status,)
            is_wanted = f"{TRACE_STATUS_SQL} IN ({','.join('?' * len(wanted))})"
            if trace_status == "OK":
                is_wanted += f" AND NOT {START_MISSING_SQL}"
            clauses.append(
                "spans.trace_id IN (SELECT spans.trace_id FROM spans "
                f"GROUP BY spans.trace_id HAVING {is_wanted})"
            )
            params.extend(wanted)
        if framework:
            # Push the framework filter into SQL so pagination / count
            # reflect the filtered set instead of the unfiltered total.
            # JSON1 (``json_extract``) is in every modern SQLite build;
            # fall back to LIKE on the raw JSON blob when it isn't
            # available (e.g. very old SQLite). The EXISTS sub-query
            # only checks the root span (or the top steps, without one)
            # since that's where the integration handlers stamp the attribute.
            clauses.append(
                f"""EXISTS (
                    SELECT 1 FROM spans root
                    WHERE root.trace_id = spans.trace_id
                      AND {run_step_sql("root")}
                      AND (
                          json_extract(root.attributes,
                                       '$."fastaiagent.framework"') = ?
                          OR root.attributes LIKE ?
                      )
                )"""
            )
            params.append(framework)
            params.append(f'%"fastaiagent.framework": "{framework}"%')
        if source:
            # In SQL (1.89.0), like ``framework``: filtering after the query
            # left ``total`` counting every trace, so the page said "4 traces"
            # over a list of 2. Any span of the trace may carry the source.
            clauses.append(
                """EXISTS (
                    SELECT 1 FROM spans src
                    WHERE src.trace_id = spans.trace_id
                      AND src.attributes LIKE '%fastaiagent.source%'
                      AND CASE WHEN json_valid(src.attributes)
                          THEN json_extract(src.attributes, '$."fastaiagent.source"') END = ?
                )"""
            )
            params.append(source)
        if exclude_experiments or production_only:
            np_clause, np_params = non_production_filter(column="spans.trace_id")
            clauses.append(np_clause.removeprefix("AND "))
            params.extend(np_params)
        if noted is not None:
            clauses.append(_NOTED_SQL if noted else f"NOT {_NOTED_SQL}")
        # Narrow the candidates for the per-trace filters below in SQL. These
        # are supersets of the Python checks, never stricter than them.
        if agent:
            keys = _attr_variants("agent.name")
            clauses.append(_any_span_attr_equals(keys))
            params.extend([agent] * len(keys))
        if thread_id:
            keys = _attr_variants("thread.id") + _attr_variants("agent.thread_id")
            clauses.append(_any_span_attr_equals(keys))
            params.extend([thread_id] * len(keys))

        # Search path. Prefer FTS5 (v6+) — it's an index lookup, scales
        # to millions of spans. Fall back to LIKE on the JSON blob for
        # legacy DBs or SQLite builds without FTS5 compiled in.
        join_sql = ""
        if q:
            fts_query = _fts_query(q)
            if fts_query and _fts_available(db):
                join_sql = "JOIN span_fts ON span_fts.span_id = spans.span_id"
                clauses.append("span_fts MATCH ?")
                params.append(fts_query)
            else:
                patterns = saved_text_patterns(q)
                one_of = " OR ".join(
                    f"spans.{column} LIKE ? ESCAPE '\\'"
                    for column in ("name", "attributes", "events")
                    for _ in patterns
                )
                clauses.append(f"({one_of})")
                params.extend(patterns * 3)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # ``is_fav`` (0/1) lets favorited traces float to the top across all
        # pages — a starred old trace still lands on page 1 — and doubles as
        # the per-row ``favorited`` flag so no second query is needed.
        trace_rows = db.fetchall(
            f"""SELECT spans.trace_id AS trace_id, MAX(spans.start_time) AS latest,
                   EXISTS(
                       SELECT 1 FROM trace_favorites tf
                       WHERE tf.trace_id = spans.trace_id
                   ) AS is_fav,
                   {_NOTED_SQL} AS is_noted
               FROM spans
               {join_sql}
               {where_sql}
               GROUP BY spans.trace_id
               ORDER BY is_fav DESC, latest DESC""",
            tuple(params),
        )

        def keep(summary: dict[str, Any], duration: int | None) -> bool:
            """The filters that need the per-trace summary (cost, runner, …)."""
            if agent and summary["agent_name"] != agent:
                return False
            if thread_id and summary["thread_id"] != thread_id:
                return False
            if runner_type and summary["runner_type"] != runner_type:
                return False
            if runner_name and summary["runner_name"] != runner_name:
                return False
            if min_duration_ms is not None and (duration is None or duration < min_duration_ms):
                return False
            if max_duration_ms is not None and (duration is None or duration > max_duration_ms):
                return False
            cost = summary["total_cost_usd"]
            if min_cost is not None and (cost is None or cost < min_cost):
                return False
            if max_cost is not None and (cost is None or cost > max_cost):
                return False
            tokens = summary["total_tokens"]
            if min_tokens is not None and (tokens is None or tokens < min_tokens):
                return False
            return True

        summary_filtered = bool(
            agent
            or thread_id
            or runner_type
            or runner_name
            or min_duration_ms is not None
            or max_duration_ms is not None
            or min_cost is not None
            or max_cost is not None
            or min_tokens is not None
        )
        offset = (page - 1) * page_size
        # Without a summary filter SQL already decided the set: count it and
        # summarise only the page. With one, ``total`` is counted after the
        # filter (1.89.0). It was counted before, so "12 traces" headed a page
        # of 3, and a later page could come back empty while matches remained.
        if summary_filtered:
            candidates = trace_rows
        else:
            candidates = trace_rows[offset : offset + page_size]

        out: list[TraceRow] = []
        matched = 0
        # Reuse the outer project filter so the inner per-trace SELECT is
        # also scoped — defense in depth even though the outer query has
        # already narrowed the trace_ids to this project.
        inner_pid_clause, inner_pid_params = project_filter(ctx)
        for start in range(0, len(candidates), _SPAN_FETCH_BATCH):
            batch = candidates[start : start + _SPAN_FETCH_BATCH]
            spans_by_trace = _spans_by_trace(
                db, [r["trace_id"] for r in batch], inner_pid_clause, inner_pid_params
            )
            for row in batch:
                spans = spans_by_trace.get(row["trace_id"], [])
                summary = _summarize_trace(spans)
                duration = _ms(summary["start_time"], summary["end_time"])
                if summary_filtered:
                    if not keep(summary, duration):
                        continue
                    matched += 1
                    if not (offset < matched <= offset + page_size):
                        continue
                out.append(
                    TraceRow(
                        trace_id=row["trace_id"],
                        name=summary["root_name"] or row["trace_id"],
                        start_time=summary["start_time"],
                        end_time=summary["end_time"] or None,
                        status=summary["status"],
                        span_count=len(spans),
                        duration_ms=duration,
                        agent_name=summary["agent_name"],
                        thread_id=summary["thread_id"],
                        total_cost_usd=summary["total_cost_usd"],
                        cost_known=summary["cost_known"],
                        total_tokens=summary["total_tokens"],
                        runner_type=summary["runner_type"],
                        runner_name=summary["runner_name"],
                        framework=summary["framework"],
                        source=summary["source"],
                        favorited=bool(row["is_fav"]),
                        noted=bool(row["is_noted"]),
                        start_missing=summary["start_missing"],
                    )
                )
        total = matched if summary_filtered else len(trace_rows)
        return TracesPage(rows=out, total=total, page=page, page_size=page_size)
    finally:
        db.close()


@router.get("/traces/threads")
def list_threads(request: Request, _user: str = Depends(require_session)) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        from fastaiagent.ui.attrs import attr

        rows = db.fetchall(
            f"SELECT trace_id, attributes FROM spans WHERE {run_step_sql()} {pid_clause}",
            tuple(pid_params),
        )
        groups: dict[str, list[str]] = {}
        for row in rows:
            attrs = _row_attrs(row)
            tid = attr(attrs, "thread.id") or attr(attrs, "agent.thread_id")
            if not tid:
                continue
            ids = groups.setdefault(tid, [])
            if row["trace_id"] not in ids:
                ids.append(row["trace_id"])
        return {"threads": [{"thread_id": k, "trace_ids": v} for k, v in groups.items()]}
    finally:
        db.close()


#: Outputs beside ``trace.replay._OUTPUT_ATTR_KEYS``: a failed tool, a Decisions
#: API answer, a Playground run, recalled memory, and the two names of a trace
#: imported from another framework.
_MORE_OUTPUT_KEYS = (
    "tool.error",
    "decision.answers",
    "playground.output",
    "memory.snippets",
    "gen_ai.response.text",
    "gen_ai.completion",
)


def _span_duration_ms(span: SpanRow) -> int | None:
    return _ms(span.start_time, span.end_time)


def _without_call_ids(value: Any) -> Any:
    """``value`` without tool-call ids. A chain's output lists its tool calls."""
    if isinstance(value, dict):
        return {k: _without_call_ids(v) for k, v in value.items() if k != "tool_call_id"}
    if isinstance(value, list):
        return [_without_call_ids(v) for v in value]
    return value


def _span_output_signature(span: SpanRow) -> str:
    """What a span produced, as text that is equal for equal results.

    The names are the ones the SDK writes (``trace.replay._OUTPUT_ATTR_KEYS``).
    Until 1.115.0 this read only ``gen_ai.response.text``, ``gen_ai.completion``,
    ``tool.output`` and ``output``, which our own spans do not have, so two
    different answers compared as ``same``. What differs in every run is left
    out: tool-call ids, and of an error its time, traceback and request id.
    """
    from fastaiagent.trace.replay import (
        _OUTPUT_ATTR_KEYS,
        _called_tools,
        _canonical,
        _loads_if_json,
    )
    from fastaiagent.ui.attrs import attr
    from fastaiagent.ui.llm_errors import without_request_ids

    values = {key: attr(span.attributes, key) for key in {*_OUTPUT_ATTR_KEYS, *_MORE_OUTPUT_KEYS}}
    calls = values.pop("gen_ai.response.tool_calls", None)
    produced = {
        key: _without_call_ids(_loads_if_json(v))
        for key, v in values.items()
        if v not in (None, "")
    }
    if calls:
        produced["tool_calls"] = _called_tools({"gen_ai.response.tool_calls": calls})
    events = [
        (
            event.get("name"),
            {
                key: without_request_ids(v) if isinstance(v, str) else v
                for key, v in dict(event.get("attributes") or {}).items()
                if key != "exception.stacktrace"
            },
        )
        for event in span.events
        if isinstance(event, dict)
    ]
    return _canonical({"produced": produced, "events": events, "status": span.status})


def _classify_match(
    span_a: SpanRow,
    span_b: SpanRow,
    duration_a: int | None,
    duration_b: int | None,
) -> tuple[str, int | None, bool]:
    """Return ``(match, delta_ms, output_changed)`` for two same-named spans.

    ``match`` is one of ``same``, ``slower``, ``faster``, ``different_output``.
    A duration delta beats an output diff when both apply because latency
    regressions usually want eyeballs first. ``output_changed`` says whether the
    output differs either way (1.115.0): real model calls often differ by more
    than 20% in time, and that alone hid a different answer.
    """
    output_changed = _span_output_signature(span_a) != _span_output_signature(span_b)
    delta: int | None = None
    if duration_a is not None and duration_b is not None:
        delta = duration_b - duration_a
        larger = max(abs(duration_a), abs(duration_b), 1)
        significant = abs(delta) > 500 or abs(delta) / larger > 0.20
        if significant:
            return ("slower" if delta > 0 else "faster"), delta, output_changed
    return ("different_output" if output_changed else "same"), delta, output_changed


def _span_summary_dict(span: SpanRow, duration_ms: int | None) -> dict[str, Any]:
    return {
        "span_id": span.span_id,
        "name": span.name,
        "status": span.status,
        "start_time": span.start_time,
        "end_time": span.end_time,
        "duration_ms": duration_ms,
    }


def _align_spans(spans_a: list[SpanRow], spans_b: list[SpanRow]) -> list[dict[str, Any]]:
    """Pair spans across two traces by name, then surface unmatched extras.

    Algorithm (per the Sprint 3 spec):
      1. Match by ``span.name`` first — same name in both traces lines up
         regardless of position.
      2. When a name appears multiple times on one side, pair occurrences in
         order (1st-A with 1st-B, 2nd-A with 2nd-B, etc).
      3. Spans only in A → ``new_in_a``; spans only in B → ``new_in_b``.

    The ordinal ``index`` reflects the row's position in the alignment
    table, not the original span position in either trace.
    """
    from collections import defaultdict

    by_name_a: dict[str, list[SpanRow]] = defaultdict(list)
    by_name_b: dict[str, list[SpanRow]] = defaultdict(list)
    for s in spans_a:
        by_name_a[s.name].append(s)
    for s in spans_b:
        by_name_b[s.name].append(s)

    rows: list[dict[str, Any]] = []
    consumed_b: set[str] = set()
    # Walk trace A's spans in order so the row order matches the user's
    # mental model of "what happened in A, in order."
    for span_a in spans_a:
        bucket = by_name_b.get(span_a.name) or []
        # Consume the next unmatched B span with the same name.
        match_b: SpanRow | None = None
        for cand in bucket:
            if cand.span_id not in consumed_b:
                match_b = cand
                consumed_b.add(cand.span_id)
                break
        duration_a = _span_duration_ms(span_a)
        if match_b is None:
            rows.append(
                {
                    "index": len(rows),
                    "span_a": _span_summary_dict(span_a, duration_a),
                    "span_b": None,
                    "match": "new_in_a",
                    "delta_ms": None,
                    "output_changed": None,
                }
            )
            continue
        duration_b = _span_duration_ms(match_b)
        match_kind, delta_ms, output_changed = _classify_match(
            span_a, match_b, duration_a, duration_b
        )
        rows.append(
            {
                "index": len(rows),
                "span_a": _span_summary_dict(span_a, duration_a),
                "span_b": _span_summary_dict(match_b, duration_b),
                "match": match_kind,
                "delta_ms": delta_ms,
                "output_changed": output_changed,
            }
        )
    # Trail B-only spans in original B order so a "new tool call appended at
    # the end" reads naturally.
    for span_b in spans_b:
        if span_b.span_id in consumed_b:
            continue
        duration_b = _span_duration_ms(span_b)
        rows.append(
            {
                "index": len(rows),
                "span_a": None,
                "span_b": _span_summary_dict(span_b, duration_b),
                "match": "new_in_b",
                "delta_ms": None,
                "output_changed": None,
            }
        )
    return rows


def _trace_payload(trace_id: str, span_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Shared shape for the ``trace_a`` / ``trace_b`` halves of the response."""
    spans = [_row_to_span(r) for r in span_rows]
    summary = _summarize_trace(span_rows)
    duration = _ms(summary["start_time"], summary["end_time"])
    return {
        "trace_id": trace_id,
        "name": summary["root_name"] or trace_id,
        "status": summary["status"],
        "start_time": summary["start_time"],
        "end_time": summary["end_time"] or None,
        "agent_name": summary["agent_name"],
        "thread_id": summary["thread_id"],
        "total_cost_usd": summary["total_cost_usd"],
        "total_tokens": summary["total_tokens"],
        "span_count": len(spans),
        "duration_ms": duration,
        "runner_type": summary["runner_type"],
        "runner_name": summary["runner_name"],
        "spans": [s.model_dump() for s in spans],
    }


@router.get("/traces/compare")
def compare_traces(
    request: Request,
    a: str,
    b: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Side-by-side comparison of two traces.

    Returns the full payload for each trace (so the page renders without
    extra round-trips), the alignment table, and summary deltas. Both
    traces are project-scoped — querying for a trace from another
    project returns 404.
    """
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:

        def fetch(trace_id: str) -> list[dict[str, Any]]:
            rows = db.fetchall(
                f"SELECT * FROM spans WHERE trace_id = ? {pid_clause} ORDER BY start_time",
                (trace_id, *pid_params),
            )
            return rows

        rows_a = fetch(a)
        rows_b = fetch(b)
        if not rows_a:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{a}' not found")
        if not rows_b:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{b}' not found")

        trace_a = _trace_payload(a, rows_a)
        trace_b = _trace_payload(b, rows_b)
        spans_a = [_row_to_span(r) for r in rows_a]
        spans_b = [_row_to_span(r) for r in rows_b]
        alignment = _align_spans(spans_a, spans_b)

        # Deltas — ``b - a`` so positive means "B grew." None on either
        # side propagates to None so the UI can render "—" rather than 0.
        def maybe_diff(x: float | None, y: float | None) -> float | None:
            if x is None or y is None:
                return None
            return y - x

        time_apart_seconds: float | None = None
        if trace_a["start_time"] and trace_b["start_time"]:
            try:
                ta = datetime.fromisoformat(trace_a["start_time"])
                tb = datetime.fromisoformat(trace_b["start_time"])
                time_apart_seconds = abs((tb - ta).total_seconds())
            except (TypeError, ValueError):
                time_apart_seconds = None

        summary = {
            "duration_delta_ms": maybe_diff(trace_a["duration_ms"], trace_b["duration_ms"]),
            "tokens_delta": maybe_diff(trace_a["total_tokens"], trace_b["total_tokens"]),
            "cost_delta_usd": maybe_diff(trace_a["total_cost_usd"], trace_b["total_cost_usd"]),
            "spans_delta": trace_b["span_count"] - trace_a["span_count"],
            "time_apart_seconds": time_apart_seconds,
        }

        return {
            "trace_a": trace_a,
            "trace_b": trace_b,
            "alignment": alignment,
            "summary": summary,
        }
    finally:
        db.close()


@router.get("/traces/{trace_id}/scores")
def get_trace_scores(
    request: Request,
    trace_id: str,
    redact: bool = Query(False, description="Apply read-mode redaction (see /traces/{id})."),
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Return every score-ish artifact that points at this trace.

    - Guardrail events where ``guardrail_events.trace_id == trace_id``.
    - Eval cases where ``eval_cases.trace_id == trace_id`` (joined with
      their run for context).
    """
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    pid_clause_c, _ = project_filter(ctx, alias="c")
    try:
        guardrail_rows = db.fetchall(
            f"""SELECT event_id, guardrail_name, guardrail_type, position,
                      outcome, score, message, agent_name, timestamp,
                      effect, final_reason
               FROM guardrail_events
               WHERE trace_id = ? {pid_clause}
               ORDER BY timestamp""",
            (trace_id, *pid_params),
        )
        eval_rows = db.fetchall(
            f"""SELECT c.case_id, c.run_id, c.ordinal, c.per_scorer,
                      c.input, c.expected_output, c.actual_output,
                      r.run_name, r.dataset_name, r.started_at
               FROM eval_cases c
               LEFT JOIN eval_runs r ON c.run_id = r.run_id
               WHERE c.trace_id = ? {pid_clause_c}
               ORDER BY r.started_at DESC""",
            (trace_id, *pid_params),
        )
        for row in eval_rows:
            for key in ("per_scorer", "input", "expected_output", "actual_output"):
                if row.get(key):
                    try:
                        row[key] = json.loads(row[key])
                    except json.JSONDecodeError:
                        logger.debug(
                            "Failed to parse JSON for eval case field %r",
                            key,
                            exc_info=True,
                        )
        # 1.89.0: this trace may be the *scoring* of an eval case (its judge
        # calls), or a simulated conversation; both used to be unexplained.
        scoring_rows = db.fetchall(
            f"""SELECT c.case_id, c.run_id, c.ordinal, c.per_scorer, c.trace_id,
                      r.run_name, r.dataset_name, r.started_at
               FROM eval_cases c
               LEFT JOIN eval_runs r ON c.run_id = r.run_id
               WHERE c.scoring_trace_id = ? {pid_clause_c}""",
            (trace_id, *pid_params),
        )
        for row in scoring_rows:
            try:
                row["per_scorer"] = json.loads(row.get("per_scorer") or "{}")
            except json.JSONDecodeError:
                row["per_scorer"] = {}
        sim_rows = db.fetchall(
            f"""SELECT c.case_id, c.run_id, c.ordinal, c.scenario_name, c.passed,
                      c.per_criterion, c.error, r.run_name, r.started_at
               FROM sim_cases c
               LEFT JOIN sim_runs r ON c.run_id = r.run_id
               WHERE c.trace_id = ? {pid_clause_c}""",
            (trace_id, *pid_params),
        )
        for row in sim_rows:
            try:
                row["per_criterion"] = json.loads(row.get("per_criterion") or "[]")
            except json.JSONDecodeError:
                row["per_criterion"] = []
        if redact:
            from fastaiagent.trace.redaction import _read_redact_fields

            _read_redact_fields(guardrail_rows, ("message", "final_reason"))
            _read_redact_fields(
                (*eval_rows, *scoring_rows),
                ("input", "expected_output", "actual_output", "per_scorer"),
            )
            _read_redact_fields(sim_rows, ("per_criterion", "error"))
        return {
            "trace_id": trace_id,
            "guardrail_events": guardrail_rows,
            "eval_cases": eval_rows,
            "eval_scoring": scoring_rows,
            "simulation_cases": sim_rows,
        }
    finally:
        db.close()


@router.get("/threads/{thread_id}")
def get_thread(
    request: Request,
    thread_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """List every trace sharing ``thread_id``, newest first, with summaries."""
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        # Accept every prefix variant so traces from older SDK releases still
        # surface here. Three LIKEs rather than one regex — SQLite LIKE is
        # cheap on the small tables this tool targets.
        trace_rows = db.fetchall(
            f"""SELECT DISTINCT trace_id
               FROM spans
               WHERE (attributes LIKE ?
                  OR attributes LIKE ?
                  OR attributes LIKE ?) {pid_clause}""",
            (
                f'%"fastaiagent.thread.id": "{thread_id}"%',
                f'%"thread.id": "{thread_id}"%',
                f'%"agent.thread_id": "{thread_id}"%',
                *pid_params,
            ),
        )
        out: list[dict[str, Any]] = []
        for row in trace_rows:
            spans = db.fetchall(
                f"SELECT * FROM spans WHERE trace_id = ? {pid_clause} ORDER BY start_time",
                (row["trace_id"], *pid_params),
            )
            summary = _summarize_trace(spans)
            duration = _ms(summary["start_time"], summary["end_time"])
            out.append(
                {
                    "trace_id": row["trace_id"],
                    "name": summary["root_name"] or row["trace_id"],
                    "start_time": summary["start_time"],
                    "end_time": summary["end_time"] or None,
                    "status": summary["status"],
                    "start_missing": summary["start_missing"],
                    "span_count": len(spans),
                    "duration_ms": duration,
                    "agent_name": summary["agent_name"],
                    "thread_id": summary["thread_id"],
                    "total_cost_usd": summary["total_cost_usd"],
                    "total_tokens": summary["total_tokens"],
                    "runner_type": summary["runner_type"],
                    "runner_name": summary["runner_name"],
                }
            )
        out.sort(key=lambda r: r["start_time"], reverse=True)
        return {"thread_id": thread_id, "traces": out}
    finally:
        db.close()


def _maybe_redact_span(span: SpanRow, redact: bool) -> SpanRow:
    """Apply read-mode redaction to a span's attributes and error text if requested.

    No-op when ``redact=False`` or no policy is installed. When the
    installed policy's ``mode`` is ``"capture"`` (only), this call still
    no-ops at read time per the policy's contract — see
    :func:`fastaiagent.trace.redaction._read_redact`.
    """
    if not redact:
        return span
    from fastaiagent.trace.redaction import _read_redact, _read_redact_events

    span.attributes = _read_redact(span.attributes)
    span.events = _read_redact_events(span.events)
    return span


@router.get("/traces/{trace_id}")
def get_trace(
    request: Request,
    trace_id: str,
    redact: bool = Query(
        False,
        description=(
            "When true, apply read-mode redaction to span attributes. "
            "Honored only if a policy with mode in {'read', 'both'} is installed "
            "via fastaiagent.trace.set_redaction_policy()."
        ),
    ),
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    try:
        if ctx.project_id:
            rows = db.fetchall(
                "SELECT * FROM spans WHERE trace_id = ? AND project_id = ? ORDER BY start_time",
                (trace_id, ctx.project_id),
            )
        else:
            rows = db.fetchall(
                "SELECT * FROM spans WHERE trace_id = ? ORDER BY start_time",
                (trace_id,),
            )
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        spans = _enrich(
            [_maybe_redact_span(_row_to_span(r), redact) for r in rows],
            _guardrail_verdicts(db, trace_id),
        )
        summary = _summarize_trace(rows)
        return {
            "trace_id": trace_id,
            "name": summary["root_name"] or trace_id,
            "status": summary["status"],
            "start_missing": summary["start_missing"],
            "start_time": summary["start_time"],
            "end_time": summary["end_time"],
            "agent_name": summary["agent_name"],
            "thread_id": summary["thread_id"],
            "total_cost_usd": summary["total_cost_usd"],
            "cost_known": summary["cost_known"],
            "total_tokens": summary["total_tokens"],
            "span_count": len(spans),
            "runner_type": summary["runner_type"],
            "runner_name": summary["runner_name"],
            # Additive: surface the framework slug (already computed by
            # ``_summarize_trace`` from the root span's ``fastaiagent.framework``)
            # on the detail payload too, so the FA/LC/CA badge can show on the
            # trace page — not just the Traces list. Harmless extra JSON key.
            "framework": summary["framework"],
            # Where the run came from (``fastaiagent.source``: playground,
            # replay, kb_search, …), as the list row reports it (1.89.0).
            "source": summary["source"],
            # The trace's note, ``{"text", "updated_at"}``, or None (1.89.0).
            "note": _read_note(db, trace_id),
            "spans": [s.model_dump() for s in spans],
        }
    finally:
        db.close()


@router.get("/traces/{trace_id}/spans")
def get_spans(
    request: Request,
    trace_id: str,
    redact: bool = Query(False, description="Apply read-mode redaction (see /traces/{id})."),
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    pid_clause, pid_params = project_filter(ctx)
    try:
        rows = db.fetchall(
            f"SELECT * FROM spans WHERE trace_id = ? {pid_clause} ORDER BY start_time",
            (trace_id, *pid_params),
        )
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        verdicts = _guardrail_verdicts(db, trace_id)
        first, *others = _build_trees(rows, verdicts, redact=redact)
        # ``other_trees`` (1.115.0): the steps whose parent is not stored, after
        # the first. Empty for a trace with its root. They used to be left out.
        return {"tree": first.model_dump(), "other_trees": [t.model_dump() for t in others]}
    finally:
        db.close()


@router.get("/traces/{trace_id}/spans/{span_id}/attachments")
def list_span_attachments(
    request: Request,
    trace_id: str,
    span_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Return the attachment metadata for a span (no binary payload).

    Frontend uses this to render thumbnail tiles in the trace inspector;
    each row's ``attachment_id`` is then passed to the binary endpoint
    below for the thumbnail or full image bytes.
    """
    from fastaiagent.trace.attachments import list_attachments_for_span

    ctx = get_context(request)
    db = ctx.db()
    try:
        records = list_attachments_for_span(
            db=db,
            trace_id=trace_id,
            span_id=span_id,
            project_id=ctx.project_id or None,
        )
        return {
            "attachments": [
                {
                    "attachment_id": r.attachment_id,
                    "media_type": r.media_type,
                    "size_bytes": r.size_bytes,
                    "metadata": r.metadata,
                    "has_full_data": r.has_original(),
                    "created_at": r.created_at,
                }
                for r in records
            ]
        }
    finally:
        db.close()


@router.get("/traces/{trace_id}/spans/{span_id}/attachments/{attachment_id}")
def get_span_attachment(
    request: Request,
    trace_id: str,
    span_id: str,
    attachment_id: str,
    full: bool = Query(default=False, description="Return original bytes when available."),
    _user: str = Depends(require_session),
) -> Any:
    """Stream the binary payload (thumbnail by default, original when ?full=1).

    The thumbnail is always available for image / PDF attachments — PDFs
    render as a JPEG of page 1. ``full=1`` returns ``full_data`` when the
    SDK was running with ``trace_full_images=True``; otherwise 404.
    """
    from fastapi.responses import Response

    from fastaiagent.trace.attachments import get_attachment

    ctx = get_context(request)
    db = ctx.db()
    try:
        record = get_attachment(
            db=db,
            attachment_id=attachment_id,
            project_id=ctx.project_id or None,
        )
        if record is None or record.trace_id != trace_id or record.span_id != span_id:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"Attachment '{attachment_id}' not found on span '{span_id}'",
            )
        if full:
            original = record.original_bytes()
            if original is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    "full_data not stored — set fastaiagent.config.trace_full_images = True "
                    "(or FASTAIAGENT_TRACE_FULL_IMAGES=1) before the run",
                )
            return Response(content=original, media_type=record.media_type)
        if record.thumbnail is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no thumbnail for this attachment")
        return Response(content=record.thumbnail, media_type="image/jpeg")
    finally:
        db.close()


@router.get("/traces/{trace_id}/export")
def export_trace(
    request: Request,
    trace_id: str,
    include_attachments: bool = Query(
        False, description="Embed attachment bytes as base64 in the JSON."
    ),
    include_checkpoint_state: bool = Query(
        False,
        description="Include the full state_snapshot for each checkpoint.",
    ),
    _user: str = Depends(require_session),
) -> Any:
    """Self-contained, human-readable JSON export of a trace.

    Schema is single-sourced via :func:`fastaiagent.trace.trace_export.build_export_payload`,
    so the same shape is used by ``fastaiagent export-trace`` on the CLI.
    Attachments default to metadata-only — set ``include_attachments=true``
    to embed base64 bytes (caps streamed response at 100 MB).
    """
    import json as _json

    from fastapi.responses import Response

    from fastaiagent.trace.trace_export import build_export_payload

    ctx = get_context(request)
    db = ctx.db()
    try:
        if not trace_in_project(db, ctx, trace_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        try:
            payload = build_export_payload(
                db,
                trace_id,
                include_attachments=include_attachments,
                include_checkpoint_state=include_checkpoint_state,
            )
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found") from exc
    finally:
        db.close()

    body = _json.dumps(payload, indent=2, default=str)
    if len(body) > 100 * 1024 * 1024:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            (
                f"Export for trace '{trace_id}' would exceed the 100MB cap. "
                "Re-export without --include-attachments or filter via the CLI."
            ),
        )
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="trace-{trace_id}.json"'},
    )


class BulkDeleteRequest(BaseModel):
    trace_ids: list[str]


def _delete_traces(db: Any, trace_ids: list[str], ctx: Any | None = None) -> int:
    """Delete spans, notes, favorites, attachments and guardrail rows for the given traces.

    Only traces belonging to ``ctx``'s project are deleted (N9). ``ctx=None``
    keeps the legacy unscoped behavior for any non-UI caller.

    Returns how many traces had at least one span removed.
    """
    if not trace_ids:
        return 0
    clause, extra = project_filter(ctx) if ctx is not None else ("", ())
    deleted: list[str] = []
    for tid in trace_ids:
        before = db.fetchone(
            f"SELECT COUNT(*) AS n FROM spans WHERE trace_id = ? {clause}",
            (tid, *extra),
        )
        if not before or (before.get("n") or 0) == 0:
            continue
        db.execute("DELETE FROM spans WHERE trace_id = ?", (tid,))
        db.execute("DELETE FROM trace_notes WHERE trace_id = ?", (tid,))
        db.execute("DELETE FROM trace_favorites WHERE trace_id = ?", (tid,))
        db.execute("DELETE FROM guardrail_events WHERE trace_id = ?", (tid,))
        # Detach eval cases but keep the run — evals aren't owned by traces.
        db.execute("UPDATE eval_cases SET trace_id = NULL WHERE trace_id = ?", (tid,))
        deleted.append(tid)
    if deleted:
        # Until 1.115.0 a deleted trace's images stayed, and still opened.
        from fastaiagent.trace.attachments import delete_attachments_of

        delete_attachments_of(db, deleted)
        # Judged payloads no remaining event refers to (1.89.0).
        from fastaiagent.ui.events import gc_guardrail_payloads

        gc_guardrail_payloads(db)
        db.erase_deleted()
    return len(deleted)


@router.delete("/traces/{trace_id}")
def delete_trace(
    request: Request,
    trace_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    try:
        count = _delete_traces(db, [trace_id], ctx)
        if count == 0:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        return {"deleted": count}
    finally:
        db.close()


@router.post("/traces/bulk-delete")
def bulk_delete_traces(
    request: Request,
    body: BulkDeleteRequest,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    try:
        count = _delete_traces(db, body.trace_ids, ctx)
        return {"deleted": count, "requested": len(body.trace_ids)}
    finally:
        db.close()


#: The longest note the UI accepts. A note is a reviewer's annotation, not a
#: payload store; the cap keeps one request from writing an unbounded row.
NOTE_MAX_LENGTH = 20_000


class NoteRequest(BaseModel):
    note: str = Field(max_length=NOTE_MAX_LENGTH)


def _read_note(db: Any, trace_id: str) -> dict[str, Any] | None:
    """``{"text", "updated_at"}`` for the trace's note, or None when it has none.

    A blank row (stored before 1.89.0, when saving an empty note kept it) reads
    as no note, as it does for the ``noted`` filter and for curation.
    """
    row = db.fetchone(
        "SELECT note, updated_at FROM trace_notes WHERE trace_id = ?",
        (trace_id,),
    )
    if not row or not (row.get("note") or "").strip():
        return None
    return {"text": row["note"], "updated_at": row.get("updated_at")}


@router.post("/traces/{trace_id}/notes")
def set_note(
    request: Request,
    trace_id: str,
    body: NoteRequest,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Create or replace the trace's note. An empty or blank note deletes it.

    Returns ``{"status": "ok", "note": {"text", "updated_at"} | None}``.
    """
    ctx = get_context(request)
    db = ctx.db()
    try:
        # N9: only annotate a trace owned by the caller's project.
        if not trace_in_project(db, ctx, trace_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        if not body.note.strip():
            # Saving an empty note used to store an empty row, which
            # ``curate_from_traces(filter="noted")`` then counted as noted.
            db.execute("DELETE FROM trace_notes WHERE trace_id = ?", (trace_id,))
            return {"status": "ok", "note": None}
        now = datetime.now(tz=timezone.utc).isoformat()
        db.execute(
            """INSERT INTO trace_notes (trace_id, note, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(trace_id) DO UPDATE SET
                 note = excluded.note,
                 updated_at = excluded.updated_at""",
            (trace_id, body.note, now),
        )
        return {"status": "ok", "note": {"text": body.note, "updated_at": now}}
    finally:
        db.close()


@router.delete("/traces/{trace_id}/notes")
def delete_note(
    request: Request,
    trace_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """Remove the trace's note. ``{"deleted": false}`` when it had none."""
    ctx = get_context(request)
    db = ctx.db()
    try:
        # N9: only touch a trace owned by the caller's project.
        if not trace_in_project(db, ctx, trace_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        had_note = _read_note(db, trace_id) is not None
        db.execute("DELETE FROM trace_notes WHERE trace_id = ?", (trace_id,))
        return {"deleted": had_note}
    finally:
        db.close()


@router.post("/traces/{trace_id}/favorite")
def toggle_favorite(
    request: Request,
    trace_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    db = ctx.db()
    try:
        # N9: only (un)favorite a trace owned by the caller's project.
        if not trace_in_project(db, ctx, trace_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
        existing = db.fetchone(
            "SELECT trace_id FROM trace_favorites WHERE trace_id = ?",
            (trace_id,),
        )
        if existing:
            db.execute("DELETE FROM trace_favorites WHERE trace_id = ?", (trace_id,))
            return {"favorited": False}
        db.execute(
            "INSERT INTO trace_favorites (trace_id, created_at) VALUES (?, ?)",
            (trace_id, datetime.now(tz=timezone.utc).isoformat()),
        )
        return {"favorited": True}
    finally:
        db.close()


def _row_to_span(row: dict[str, Any]) -> SpanRow:
    return SpanRow(
        span_id=row["span_id"],
        trace_id=row["trace_id"],
        parent_span_id=row.get("parent_span_id"),
        name=row.get("name") or "",
        start_time=row.get("start_time") or "",
        end_time=row.get("end_time") or "",
        status=row.get("status") or "OK",
        attributes=_row_attrs(row),
        events=json.loads(row.get("events") or "[]"),
    )


def _guardrail_verdicts(db: Any, trace_id: str) -> dict[str, dict[str, Any]]:
    """``{guardrail_span_id: verdict}`` from this trace's local event rows.

    A local-only join: it tells an observe-only or ``warn`` check from a block
    without putting a new attribute on the span (the wire stays as it is).
    """
    try:
        rows = db.fetchall(
            "SELECT event_id, guardrail_span_id, outcome, effect, final_reason, rule "
            "FROM guardrail_events WHERE trace_id = ? AND guardrail_span_id IS NOT NULL",
            (trace_id,),
        )
    except Exception:
        return {}  # a database older than v25
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            rule = json.loads(r.get("rule") or "{}")
        except (json.JSONDecodeError, TypeError):
            rule = {}
        out[r["guardrail_span_id"]] = {
            "event_id": r["event_id"],
            "outcome": r.get("outcome"),
            "effect": r.get("effect"),
            "blocking": rule.get("blocking") if isinstance(rule, dict) else None,
            "final_reason": r.get("final_reason"),
        }
    return out


def _enrich(spans: list[SpanRow], verdicts: dict[str, dict[str, Any]]) -> list[SpanRow]:
    if verdicts:
        for span in spans:
            span.guardrail = verdicts.get(span.span_id)
    return spans


def _build_trees(
    rows: list[dict[str, Any]],
    verdicts: dict[str, dict[str, Any]] | None = None,
    *,
    redact: bool = False,
) -> list[SpanTreeNode]:
    """One tree per top step, in start order; a trace with its root has one."""
    spans = _enrich([_maybe_redact_span(_row_to_span(r), redact) for r in rows], verdicts or {})
    by_id = {s.span_id: SpanTreeNode(span=s, children=[]) for s in spans}
    for span in spans:
        if span.parent_span_id and span.parent_span_id in by_id:
            by_id[span.parent_span_id].children.append(by_id[span.span_id])
    return [by_id[s.span_id] for s in top_steps(spans)] or [next(iter(by_id.values()))]
