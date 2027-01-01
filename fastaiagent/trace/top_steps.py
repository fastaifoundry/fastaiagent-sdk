"""Which spans of a trace stand for its run (1.115.0).

A run is read from its root span, the one with no parent. The root can be
missing from ``local.db``:

- the process was killed, or the run is still going. A span is written when it
  ends, and the root ends last.
- the run was started inside a span the SDK does not store: an app with its own
  OpenTelemetry request tracing, or a caller in another process.

A trace with no root is read from its **top steps**, the spans whose parent is
not stored. Every reader used to look for "no parent" by itself, and each got
such a trace wrong: steps left out, a failed run shown as OK, no run counted, and
nothing removed by ``traces purge --older-than-days``.

Each rule is here twice, for loaded spans and as SQL. ``tests/test_top_steps.py``
holds the two to the same answers.

The control plane has its own copy of :func:`run_status` (``_outcome_without_root``
in its ``backend/app/api/public_sdk_connect.py``, since 0.21.0). If you change that
rule, tell the plane team: no test holds the two together.
"""

from __future__ import annotations

from typing import Any

#: The SDK's own runs. One is stored only once that run has ended, so it says how
#: the run went. Not decided by ``fastaiagent.runner.type``: a captured framework
#: puts ``chain`` on the steps inside its runs too.
_RUN_PREFIXES = ("agent.", "chain.", "swarm.", "supervisor.", "playground.")


def _get(span: Any, key: str) -> Any:
    return span.get(key) if isinstance(span, dict) else getattr(span, key, None)


def _name(span: Any) -> str:
    return str(_get(span, "name") or _get(span, "span_name") or "")


def _is_guardrail(span: Any) -> bool:
    return _name(span).startswith("guardrail.")


def is_whole_run(span: Any) -> bool:
    """Whether the span is an agent, chain, swarm, supervisor or Playground run."""
    return _name(span).startswith(_RUN_PREFIXES)


def top_steps(spans: list[Any]) -> list[Any]:
    """The spans whose parent is not among ``spans``, in the order given."""
    ids = {_get(s, "span_id") for s in spans}
    return [s for s in spans if (_get(s, "parent_span_id") or None) not in ids]


def run_steps(spans: list[Any]) -> list[Any]:
    """The spans that stand for the run: its root, else its top steps."""
    return [s for s in spans if not _get(s, "parent_span_id")] or top_steps(spans)


def run_root(spans: list[Any]) -> Any | None:
    """The root span, else the first top step if it is a whole run, else ``None``."""
    steps = run_steps(spans)
    if steps and (not _get(steps[0], "parent_span_id") or is_whole_run(steps[0])):
        return steps[0]
    return None


def run_status(spans: list[Any]) -> str:
    """``ERROR`` if any of the :func:`run_steps` failed, else the first one's status.

    Without a root, a guardrail span is left out while there is any other step:
    it is ERROR for a ``warn`` too, which lets the run go on.
    """
    steps = run_steps(spans)
    if steps and _get(steps[0], "parent_span_id"):
        steps = [s for s in steps if not _is_guardrail(s)] or steps
    statuses = [str(_get(s, "status") or "OK") for s in steps]
    return "ERROR" if "ERROR" in statuses else (statuses[0] if statuses else "OK")


def start_missing(spans: list[Any]) -> bool:
    """Whether the run's first step is not stored, so how it went is not known.

    A killed run looks like this, and so does a model call, tool, search or check
    that ran by itself inside an app's own request span: what is stored cannot
    tell the two apart. ``False`` when every top step is a whole run, which is also
    all that is stored of a chain killed before its next agent's first call ended.
    """
    steps = run_steps(spans)
    return bool(
        steps and _get(steps[0], "parent_span_id") and not all(is_whole_run(s) for s in steps)
    )


# ── The same rules in SQL ───────────────────────────────────────────────────
# ``t`` is the name or alias of the ``spans`` table in the query around it.


def root_sql(t: str = "spans") -> str:
    return f"({t}.parent_span_id IS NULL OR {t}.parent_span_id = '')"


def top_step_sql(t: str = "spans") -> str:
    """:func:`top_steps`: one lookup in the primary-key index per span with a parent.

    By span id only, so the row is not read. A child has its parent's trace id.
    """
    return (
        f"({root_sql(t)} OR NOT EXISTS "
        f"(SELECT 1 FROM spans AS up_ WHERE up_.span_id = {t}.parent_span_id))"
    )


def run_step_sql(t: str = "spans") -> str:
    """:func:`run_steps`: the second lookup runs only for a span with a missing parent."""
    return (
        f"({root_sql(t)} OR ({top_step_sql(t)} AND NOT EXISTS "
        f"(SELECT 1 FROM spans AS root_ WHERE root_.trace_id = {t}.trace_id "
        f"AND {root_sql('root_')})))"
    )


def _whole_run_sql(t: str) -> str:
    return "(" + " OR ".join(f"{t}.name LIKE '{p}%'" for p in _RUN_PREFIXES) + ")"


# For a query over ``spans`` grouped by ``trace_id``.

_FIRST_TOP = (
    f"MIN(CASE WHEN {top_step_sql()} "
    "THEN COALESCE(spans.start_time, '') || '|' || COALESCE(spans.name, '') END)"
)

#: The root's name, else the first top step's.
TRACE_NAME_SQL = (
    f"COALESCE(MIN(CASE WHEN {root_sql()} THEN spans.name END), "
    f"substr({_FIRST_TOP}, instr({_FIRST_TOP}, '|') + 1), MIN(spans.name))"
)

#: :func:`run_status`. ``MIN`` puts ERROR before OK and UNSET, and a guardrail
#: span, marked 2, after any other step.
TRACE_STATUS_SQL = (
    f"COALESCE(MIN(CASE WHEN {root_sql()} THEN spans.status END), "
    f"substr(MIN(CASE WHEN {top_step_sql()} THEN "
    "CASE WHEN spans.name LIKE 'guardrail.%' THEN '2' ELSE '1' END || spans.status END), 2), "
    "MIN(spans.status))"
)

#: :func:`start_missing`, as 0 or 1.
START_MISSING_SQL = (
    f"(MAX(CASE WHEN {root_sql()} THEN 1 ELSE 0 END) = 0 AND "
    f"MAX(CASE WHEN {top_step_sql()} AND NOT {_whole_run_sql('spans')} THEN 1 ELSE 0 END) = 1)"
)
