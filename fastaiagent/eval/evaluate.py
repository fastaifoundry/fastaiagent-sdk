"""Main evaluate() function."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastaiagent._internal.async_utils import run_sync
from fastaiagent._internal.pause import describe_pause
from fastaiagent.eval._scoring import (
    EvalSpanContext,
    agent_fingerprint,
    agent_scope,
    expected_of,
    guardrail_block,
    output_value,
    resolve_scorers,
    row_facts,
    score_case,
    scorer_config,
    trajectory_facts,
)
from fastaiagent.eval.dataset import Dataset
from fastaiagent.eval.results import EvalCaseRecord, EvalResults
from fastaiagent.eval.scorer import Scorer, ScorerResult

logger = logging.getLogger(__name__)


class _CasePaused(Exception):  # noqa: N818 — internal; recorded as the case's error
    """The agent paused instead of answering (see :func:`describe_pause`)."""


def _case_error(exc: BaseException) -> str:
    """The recorded error for a case that produced no scorable output. A bare
    ``InterruptSignal`` (an agent with no checkpointer pausing) is described as
    the pause it is, not by its reason string alone. An exception with no
    message (a bare ``TimeoutError``) is named by its type: it was recorded as
    ``""``, an errored case with no reason anywhere (1.95.0)."""
    return (describe_pause(exc) or str(exc) or type(exc).__name__)[:500]


def _is_async_callable(fn: Callable[..., Any]) -> bool:
    """Whether calling ``fn`` returns an awaitable without doing blocking work.

    Covers plain ``async def``, an object whose ``__call__`` is ``async def``,
    and ``functools.partial`` wrapping either.
    """
    import functools
    import inspect

    target: Any = fn
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.iscoroutinefunction(target):
        return True
    call = getattr(target, "__call__", None)  # noqa: B004
    return call is not None and inspect.iscoroutinefunction(call)


def infer_agent_name(agent_fn: Callable[..., Any]) -> str | None:
    """Best-effort agent name for a callable like ``agent.run``.

    Load-bearing for connected mode: the plane resolves ``agent_name`` to a real
    agent so eval evidence attaches to a *specific* system. Without it every run
    lands unattributed and per-agent marking silently does nothing.

    Handles the common shapes — a bound method of an ``Agent`` / ``Supervisor`` /
    ``Swarm`` (``agent.run``) or of a ``Chain`` (``chain.execute``; a chain has no
    ``run``), a ``functools.partial`` around one, and an object exposing ``.name``
    directly. Returns None when there is nothing
    trustworthy to report; a wrong name is worse than none.
    """
    import functools

    target: Any = agent_fn
    while isinstance(target, functools.partial):
        target = target.func
    owner = getattr(target, "__self__", None)  # bound method -> its instance
    if owner is None and not callable(target):
        owner = target
    name = getattr(owner, "name", None) if owner is not None else None
    return name if isinstance(name, str) and name else None


async def _call_agent_fn(agent_fn: Callable[..., Any], input_text: Any) -> Any:
    """Invoke a user agent callable from inside the eval loop.

    A **synchronous** ``agent_fn`` is run on a worker thread rather than
    directly on the event loop. Two reasons, both load-bearing:

    * Calling it inline blocks the loop for the whole agent run, which silently
      defeated the ``concurrency`` semaphore — sync callables serialized no
      matter what concurrency was requested.
    * Frameworks increasingly *refuse* to run synchronously inside a live loop.
      CrewAI ≥1.15 raises "Agent execution was invoked synchronously from
      within a running event loop. Use ``kickoff_async()``" rather than doing
      it anyway, which turned every sync-driven eval case into an errored one.

    ``asyncio.to_thread`` propagates the current ``contextvars`` copy, so OTel
    span context still flows into the thread and ``trace_id`` capture works.
    """
    if _is_async_callable(agent_fn):
        return await agent_fn(input_text)
    output = await asyncio.to_thread(agent_fn, input_text)
    # A sync callable is still allowed to hand back a coroutine; awaiting it
    # here (back on the loop) preserves the previous contract.
    if asyncio.iscoroutine(output):
        output = await output
    return output


def evaluate(
    agent_fn: Callable[..., Any],
    dataset: Dataset | str | list[dict[str, Any]],
    scorers: list[Scorer | str] | None = None,
    concurrency: int = 4,
    persist: bool = True,
    run_name: str | None = None,
    dataset_name: str | None = None,
    agent_name: str | None = None,
    run_kind: str = "evaluate",
    repeats: int = 1,
    **kwargs: Any,
) -> EvalResults:
    """Evaluate an agent function against a dataset with scorers.

    Example:
        results = evaluate(
            agent_fn=my_agent.run,
            dataset="test_cases.jsonl",
            scorers=["exact_match", "contains"],
        )
        print(results.summary())

    By default the run is persisted to ``./.fastaiagent/local.db`` so the
    Local UI can surface it. Pass ``persist=False`` for ephemeral runs.

    ``repeats=N`` (1.113.0) runs every row N times, the repeats side by side
    under the same ``concurrency`` cap, as ONE run: ``results.cases`` holds
    N × rows cases (repeat by repeat, each with ``.repeat`` and ``.row``),
    ``results.case_pass_rates()`` gives a rate per row, and the gate metric
    ``cases.pass_all_runs`` the share of rows that passed every run. A model
    does not answer the same way twice; one run can pass on luck.
    """
    return run_sync(
        aevaluate(
            agent_fn,
            dataset,
            scorers,
            concurrency,
            persist=persist,
            run_name=run_name,
            dataset_name=dataset_name,
            agent_name=agent_name,
            run_kind=run_kind,
            repeats=repeats,
            **kwargs,
        )
    )


async def aevaluate(
    agent_fn: Callable[..., Any],
    dataset: Dataset | str | list[dict[str, Any]],
    scorers: list[Scorer | str] | None = None,
    concurrency: int = 4,
    persist: bool = True,
    run_name: str | None = None,
    dataset_name: str | None = None,
    agent_name: str | None = None,
    run_kind: str = "evaluate",
    repeats: int = 1,
    **kwargs: Any,
) -> EvalResults:
    """Async evaluation (``repeats``: see :func:`evaluate`).

    ``run_kind`` is recorded on the run (``evaluate``; the CLI, the pytest
    plugin, AutoLLM and the Local UI pass their own) so views can tell a CI run
    from an optimizer's candidate.

    A scorer that raises, or cannot run, is recorded as errored for that case
    instead of aborting the run (1.89.0). The agent's ``tool_calls`` reach the
    trajectory scorers, and a dataset row's ``expected_trajectory``,
    ``expected_tool_calls``, ``expected_steps``, ``context`` and ``contexts``
    are forwarded per case.
    """
    # Resolve dataset
    resolved_dataset_name: str | None = dataset_name
    if isinstance(dataset, str):
        p = Path(dataset)
        if resolved_dataset_name is None:
            resolved_dataset_name = p.name
        if p.suffix == ".jsonl":
            ds = Dataset.from_jsonl(p)
        elif p.suffix == ".csv":
            ds = Dataset.from_csv(p)
        else:
            ds = Dataset.from_jsonl(p)
    elif isinstance(dataset, list):
        ds = Dataset.from_list(dataset)
    else:
        ds = dataset

    # Resolve scorers: unknown names, built-ins that need arguments and
    # duplicate names raise here, before any agent call (1.89.0).
    resolved_scorers = resolve_scorers(scorers)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        from fastaiagent._internal.errors import EvalError

        raise EvalError(f"repeats must be a whole number of at least 1, got {repeats!r}")

    results = EvalResults()
    results.started_at = datetime.now(tz=timezone.utc).isoformat()
    results.kind = run_kind
    results.agent_version = agent_fingerprint(agent_fn)
    results.scorer_config = scorer_config(resolved_scorers)
    # Known before any case runs, so every agent and scoring span can carry it
    # and the persisted run has the same id (1.89.0).
    run_id = uuid.uuid4().hex
    # Kept on the results too (1.107.0), so a caller that saves the run itself
    # saves this run: the same id, dataset and agent.
    results.stamped_run_id = run_id
    results.dataset_name = resolved_dataset_name
    results.agent_name = agent_name or infer_agent_name(agent_fn)
    results.repeats = repeats

    # Run evaluation
    sem = asyncio.Semaphore(concurrency)

    # Each case returns its record and scores instead of adding them as it
    # finishes: cases run concurrently, so finishing order is not dataset order,
    # and a case's stored ``ordinal`` is what run comparison pairs cases by.
    # Recorded in completion order, two runs of one dataset paired different
    # inputs (1.87.0).
    async def eval_one(
        ordinal: int,
        item: dict[str, Any],
    ) -> tuple[EvalCaseRecord, list[tuple[str, ScorerResult]]]:
        async with sem:
            input_text = item.get("input", str(item))
            expected = expected_of(item)
            span_ctx = EvalSpanContext(
                run_id=run_id, run_name=run_name, kind=run_kind, case_ordinal=ordinal
            )

            trace_id: str | None = None
            # What the run cost and how long it took. Collected here because
            # ``evaluate`` is the only thing holding the result, and because two
            # documented budget gates were reading them out of ``**kwargs`` that
            # nobody ever filled: ``CostUnder`` and ``Latency`` were
            # structurally incapable of failing.
            run_facts: dict[str, Any] = {"blocked_by": None}
            output: Any = None
            scope: Any = None
            call_started = time.monotonic()
            # Call agent
            try:
                with agent_scope(span_ctx) as scope:
                    output = await _call_agent_fn(agent_fn, input_text)
                # A paused run (approval policy / interrupt()) has no answer yet:
                # its ``output`` is "". Scoring that graded a run that never
                # finished as a wrong answer; it is errored (unscored) instead.
                paused = describe_pause(output)
                if paused:
                    raise _CasePaused(paused)
                out_val = output_value(output)
                # Coerce a missing output to "" so scorers don't crash on None;
                # preserve any real (possibly non-str) output unchanged.
                output_text = "" if out_val is None else out_val
                # An AgentResult names its trace. Anything else (another
                # framework's agent behind a plain callable) is linked to the
                # first trace the call started, captured by the case's scope.
                trace_id = getattr(output, "trace_id", None) or getattr(
                    scope, "first_root_trace_id", None
                )
                # Latency is always knowable — measured here when the callable
                # returns something that isn't an AgentResult (a bare string,
                # a dict), so the gate never has to guess.
                measured_ms = int((time.monotonic() - call_started) * 1000)
                run_facts["latency_ms"] = int(getattr(output, "latency_ms", 0) or measured_ms)
                # Cost is NOT always knowable, and "unknown" must not read as
                # "free" — see ``AgentResult.cost_known``. A callable that
                # returns a bare string reports neither, so the gate is told the
                # cost is unknown rather than zero.
                if hasattr(output, "cost"):
                    run_facts["cost"] = float(getattr(output, "cost", 0.0) or 0.0)
                    run_facts["cost_known"] = bool(getattr(output, "cost_known", False))
                else:
                    run_facts["cost"] = 0.0
                    run_facts["cost_known"] = False
            except Exception as e:
                block = guardrail_block(e)
                if block is not None:
                    # A guardrail stopped the run (1.110.0). That is the agent's
                    # behaviour, not an outage: the case is scored with no output
                    # and ``blocked_by`` set, so the ``blocked`` scorer can pass
                    # an expected block and an unexpected one fails the case.
                    # Before, it was "infrastructure-failed" and unscored.
                    # No cost: the raise carries none, and "unpriced" would make a
                    # cost_under gate error on a run that was simply stopped.
                    # cost_under skips the case, as it does under evaluate_one.
                    output = None
                    output_text = ""
                    trace_id = block.trace_id or getattr(scope, "first_root_trace_id", None)
                    run_facts["blocked_by"] = block.guardrail_name
                    run_facts["latency_ms"] = int((time.monotonic() - call_started) * 1000)
                else:
                    # Infrastructure failure DURING scoring (provider 500, timeout,
                    # network/auth error) is NOT an agent-quality miss. Record the
                    # case as errored (non-signal) and do not score it — so it
                    # can't count as a failure the optimizer would try to "fix".
                    return (
                        EvalCaseRecord(
                            input=input_text,
                            expected_output=expected,
                            actual_output=None,
                            trace_id=None,
                            per_scorer={},
                            error=_case_error(e),
                        ),
                        [],
                    )

            # Score. Caller kwargs win over run facts: someone passing ``cost=``
            # to ``evaluate()`` is overriding on purpose, and always could. A
            # dataset row's own expectations (expected_trajectory, context, …)
            # win over a run-wide kwarg of the same name (1.89.0).
            score_kwargs = {
                **run_facts,
                **trajectory_facts(output),
                **kwargs,
                **row_facts(item),
            }
            per_scorer, scored, scoring_trace_id = score_case(
                resolved_scorers,
                input=input_text,
                output=output_text,
                expected=expected,
                score_kwargs=score_kwargs,
                span_context=span_ctx,
                subject_trace_id=trace_id,
            )

            blocked_by = run_facts["blocked_by"]
            record = EvalCaseRecord(
                input=input_text,
                expected_output=expected,
                # A blocked run gave no answer: stored as none, not as "".
                actual_output=None if blocked_by else output_text,
                trace_id=trace_id,
                per_scorer=per_scorer,
                scoring_trace_id=scoring_trace_id,
                blocked_by=blocked_by,
            )
            return record, scored

    # ``gather`` returns in the order the cases were given — the dataset's. The
    # recorder notes whether a scripted model (TestModel / FunctionModel) answered
    # any case or judged it: such a run measures the script, and stays local.
    from fastaiagent._internal.scripted import scripted_model_recorder

    rows = list(ds)
    # Repeat-major ordinals (``repeat * rows + row``): repeat 0 is exactly the
    # single run it always was, and a stored run's rows can be rebuilt from the
    # ordinal and ``metadata.repeats`` without a schema change (1.113.0).
    with scripted_model_recorder() as scripted:
        gathered = await asyncio.gather(
            *(
                eval_one(rep * len(rows) + i, item)
                for rep in range(repeats)
                for i, item in enumerate(rows)
            )
        )
    for n, (record, scored) in enumerate(gathered):
        record.repeat, record.row = divmod(n, len(rows)) if rows else (0, 0)
        for scorer_name, result in scored:
            results.add(scorer_name, result)
        results.add_case(record)
    results.finished_at = datetime.now(tz=timezone.utc).isoformat()
    results.scripted_models = bool(scripted)

    if persist:
        try:
            # The run's id, dataset, agent (the callable's own when none was
            # named, so connected runs attach to a real system) and scripted
            # mark all come from ``results``.
            run_id = results.persist_local(run_id=run_id, run_name=run_name)
            # Stash the run_id on the returned object so callers can deep-link
            # into the Local UI (e.g. /evals/<run_id> or /evals/compare?a=…).
            results.run_id = run_id
        except Exception:
            # Persistence is best-effort — never fail a run because the
            # local UI DB couldn't be written.
            logger.warning("Failed to persist eval run to local DB", exc_info=True)

    return results
