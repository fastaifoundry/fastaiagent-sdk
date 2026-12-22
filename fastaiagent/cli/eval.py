"""CLI commands for evaluation."""

from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

eval_app = typer.Typer()
console = Console()


# Exit codes (documented contract; 2 belongs to Click for usage errors):
_EXIT_QUALITY_FAILED = 1
_EXIT_INFRA_INVALID = 3


def _err(message: str) -> None:
    """One line on stderr, ``[…]`` in paths and errors printed as written."""
    Console(stderr=True).print(message, markup=False, style="red")


@eval_app.command("run")
def run_eval(
    dataset: str = typer.Option(..., help="Path to dataset (JSONL or CSV)"),
    agent: str = typer.Option(
        ...,
        help="Agent target: 'path/to/file.py:agent' or 'pkg.module:agent' "
        "(an Agent instance or a callable)",
    ),
    scorers: str = typer.Option("exact_match", help="Comma-separated scorer names"),
    concurrency: int = typer.Option(4, help="Concurrent cases"),
    repeats: int = typer.Option(
        1,
        "--repeats",
        min=1,
        help="Run every row this many times as one run; gate with "
        "'cases.pass_all_runs=1.0' to require every row to pass every run",
    ),
    run_name: str | None = typer.Option(None, "--run-name", help="Name for the persisted run"),
    fail_under: list[str] = typer.Option(
        [],
        "--fail-under",
        help="Quality gate, repeatable: 'overall.pass_rate=0.9', "
        "'geval.avg_score=0.7', or 'exact_match=0.9' (bare = pass_rate)",
    ),
    max_error_rate: float | None = typer.Option(
        None,
        "--max-error-rate",
        help="Max fraction of infra-errored (unscored) cases before the run is INVALID (exit 3)",
    ),
    json_out: str | None = typer.Option(None, "--json", help="Write the report JSON here"),
    no_persist: bool = typer.Option(False, "--no-persist", help="Skip local.db persistence"),
    db: str | None = typer.Option(None, "--db", help="local.db path (default: from config)"),
) -> None:
    """Run an evaluation and gate on it.

    Exit codes: 0 gate passed · 1 quality gate failed · 3 run invalid
    (infra error rate exceeded / nothing scored / the dataset or the agent
    could not be loaded).
    """
    import json as _json

    from fastaiagent._internal.errors import EvalError
    from fastaiagent._internal.target import resolve_agent_fn, resolve_target
    from fastaiagent.eval.evaluate import evaluate, infer_agent_name
    from fastaiagent.eval.gate import gate
    from fastaiagent.eval.results import Scorecard

    try:
        agent_fn = resolve_agent_fn(resolve_target(agent))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except Exception as exc:
        # An agent that fails to import is no verdict: exit 3, not the
        # quality-failed 1 it shared with a traceback until 1.97.0.
        _err(f"Run INVALID — could not load the agent {agent!r}: {type(exc).__name__}: {exc}")
        raise typer.Exit(_EXIT_INFRA_INVALID) from exc

    try:
        results = evaluate(
            agent_fn,
            dataset,
            scorers=[s.strip() for s in scorers.split(",") if s.strip()],
            concurrency=concurrency,
            persist=not no_persist and db is None,
            run_name=run_name,
            run_kind="cli",
            repeats=repeats,
        )
        if not no_persist and db is not None:
            results.run_id = results.persist_local(
                db_path=db,
                run_name=run_name,
                # Attribute the evidence to a real agent (connected mode resolves
                # this name to a plane agent); None when it can't be inferred.
                agent_name=infer_agent_name(agent_fn),
            )
        report = gate(results, fail_under=list(fail_under), max_error_rate=max_error_rate)
        if results.run_id:
            # Attach the verdict to the persisted run and offer it to a connected
            # plane. The gate — not the persist — is what makes a run evidence.
            from fastaiagent.eval.results import record_gate_result

            record_gate_result(
                results.run_id,
                gate_outcome=report.outcome,
                thresholds={
                    f"{c.threshold.metric}.{c.threshold.field}": c.threshold.minimum
                    for c in report.checks
                },
                db_path=db,
                report=report,
            )
    except EvalError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(_EXIT_INFRA_INVALID) from exc
    except FileNotFoundError as exc:
        _err(f"Run INVALID — dataset not found: {exc.filename or dataset}")
        raise typer.Exit(_EXIT_INFRA_INVALID) from exc

    scorecard = Scorecard.from_eval_results(results)
    table = Table(title=f"Eval run — gate {report.outcome.upper()}")
    table.add_column("metric")
    table.add_column("avg_score", justify="right")
    table.add_column("pass_rate", justify="right")
    table.add_column("n", justify="right")
    table.add_column("errored", justify="right")
    table.add_column("n/a", justify="right")

    def fmt(v: float | None) -> str:
        return "-" if v is None else f"{v:.4f}"

    for m in scorecard.metrics:
        table.add_row(
            escape(m.name),
            fmt(m.avg_score),
            fmt(m.pass_rate),
            str(m.n),
            str(m.errored),
            str(m.skipped),
        )
    table.add_row(
        "overall (checks)",
        "-",
        fmt(scorecard.overall_pass_rate),
        str(sum(m.n for m in scorecard.metrics)),
        str(scorecard.checks_errored),
        str(scorecard.checks_skipped),
    )
    if scorecard.cases:
        table.add_row(
            "cases",
            "-",
            fmt(scorecard.cases.get("pass_rate")),
            str(scorecard.cases.get("passed", 0) + scorecard.cases.get("failed", 0)),
            str(scorecard.cases.get("errored", 0)),
            "-",
        )
    if results.repeats > 1:
        judged_rows = [r for r in results.case_pass_rates() if r is not None]
        table.add_row(
            f"rows passing all {results.repeats} runs",
            "-",
            fmt(results.pass_all_runs_rate),
            str(len(judged_rows)),
            str(len(results.case_pass_rates()) - len(judged_rows)),
            "-",
        )
    console.print(table)
    for line in report.describe():
        console.print(f"[dim]{escape(line)}[/dim]")
    if results.run_id:
        console.print(f"[dim]persisted run_id={escape(results.run_id)}[/dim]")

    if json_out:
        payload = {
            "schema_version": 1,
            "run_id": results.run_id,
            "run_name": run_name,
            "scorecard": scorecard.to_dict(),
            "repeats": results.repeats,
            "case_pass_rates": results.case_pass_rates() if results.repeats > 1 else None,
            "gate": {
                "outcome": report.outcome,
                "checks": [c.describe() for c in report.checks],
                "scored": report.scored,
                "errored": report.errored,
                "error_rate": report.error_rate,
                "max_error_rate": report.max_error_rate,
                "invalid_reasons": report.invalid_reasons,
            },
        }
        Path(json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out).write_text(_json.dumps(payload, indent=2, default=str))
        console.print(f"[dim]report written to {escape(str(json_out))}[/dim]")

    if report.outcome == "invalid":
        console.print("[red]Run INVALID — infra failures, not an agent-quality verdict.[/red]")
        raise typer.Exit(_EXIT_INFRA_INVALID)
    if report.outcome == "failed":
        console.print("[red]Quality gate FAILED.[/red]")
        raise typer.Exit(_EXIT_QUALITY_FAILED)


@eval_app.command("compare")
def compare_evals(
    baseline: str = typer.Argument(..., help="Baseline run: run_id or run_name (latest wins)"),
    current: str = typer.Argument(..., help="Current run: run_id or run_name (latest wins)"),
    tolerance: float = typer.Option(
        0.0, "--tolerance", help="Allowed overall pass-rate drop before failing"
    ),
    fail_on_regression: bool = typer.Option(
        True,
        "--fail-on-regression/--no-fail-on-regression",
        help="Exit 1 when pass-rate drops more than --tolerance",
    ),
    db: str | None = typer.Option(None, "--db", help="local.db path (default: from config)"),
) -> None:
    """Compare two persisted eval runs (baseline first).

    Exit codes: 0 no regression · 1 regression beyond tolerance.
    """
    from fastaiagent._internal.errors import EvalError
    from fastaiagent.eval.compare import compare_runs

    try:
        comparison = compare_runs(baseline, current, db_path=db)
    except EvalError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(_EXIT_INFRA_INVALID) from exc

    table = Table(title="Eval run comparison")
    table.add_column("metric")
    table.add_column("value", justify="right")

    def rate(value: Any) -> str:
        return f"{value:.4f}" if isinstance(value, (int, float)) else "n/a"

    table.add_row("baseline pass_rate (checks)", rate(comparison.run_a.get("pass_rate")))
    table.add_row("current pass_rate (checks)", rate(comparison.run_b.get("pass_rate")))
    table.add_row("delta", f"{comparison.pass_rate_delta:+.4f}")
    if comparison.case_pass_rate_delta is not None:
        table.add_row("cases pass_rate delta", f"{comparison.case_pass_rate_delta:+.4f}")
    # A repeated run is compared per dataset row (1.114.0).
    unit = "rows" if comparison.by_row else "cases"
    table.add_row(f"regressed {unit}", str(len(comparison.regressed)))
    table.add_row(f"improved {unit}", str(len(comparison.improved)))
    if comparison.by_row:
        table.add_row("within run-to-run variation", str(len(comparison.shifted)))
    table.add_row("unchanged pass/fail", f"{comparison.unchanged_pass}/{comparison.unchanged_fail}")
    table.add_row("errored (either run)", str(len(comparison.errored)))
    table.add_row(
        "only in baseline / current", f"{len(comparison.only_in_a)}/{len(comparison.only_in_b)}"
    )
    # Not computed for repeated runs: "0" would read as checked and clean.
    drift = "not compared" if comparison.by_row else str(len(comparison.drifted))
    table.add_row("score drift", drift)
    console.print(table)
    for line in comparison.describe():
        console.print(f"[dim]{escape(line)}[/dim]")

    drop = -comparison.pass_rate_delta
    if fail_on_regression and drop > tolerance:
        console.print(
            f"[red]REGRESSION — pass-rate dropped {drop:.4f} (tolerance {tolerance}).[/red]"
        )
        if comparison.by_row and not comparison.regressed:
            console.print(
                f"[dim]No single row clearly regressed; {len(comparison.shifted)} moved a little. "
                "If that is the model varying, allow for it with --tolerance.[/dim]"
            )
        raise typer.Exit(_EXIT_QUALITY_FAILED)


@eval_app.command("export")
def export_evals_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print the exact JSON that would be sent to the plane"
    ),
    status: bool = typer.Option(
        False, "--status", help="Show the export posture and how many runs are unsynced"
    ),
    run_id: str | None = typer.Option(None, "--run-id", help="Preview one specific run"),
    limit: int = typer.Option(3, "--limit", help="How many recent runs to preview"),
    unsynced_only: bool = typer.Option(
        False, "--unsynced-only", help="Preview only runs still queued for the plane"
    ),
    db: str | None = typer.Option(None, "--db", help="local.db path (default: from config)"),
) -> None:
    """Inspect what Agent-CI evidence would leave this machine.

    Eval export sends run aggregates, the gate outcome, thresholds, git provenance
    and per-case scorer verdicts + trace_ids. It never sends case inputs or
    outputs — the plane joins content via trace ingest. ``--dry-run`` prints the
    literal payload so you can hand it to a security review.
    """
    import json as _json

    from fastaiagent.eval.platform_export import build_payloads, eval_export_enabled

    if status or not dry_run:
        from fastaiagent.client import _connection
        from fastaiagent.eval.platform_export import EvalRunStore

        table = Table(title="Eval export status")
        table.add_column("field")
        table.add_column("value", justify="right")
        table.add_row("connected", "yes" if _connection.is_connected else "no")
        table.add_row(
            "target", escape(str(_connection.target)) if _connection.is_connected else "-"
        )
        table.add_row("export enabled", "yes" if eval_export_enabled() else "no")
        try:
            store = EvalRunStore(db_path=db)
            try:
                table.add_row("runs awaiting push", str(store.count_unsynced()))
            finally:
                store.close()
        except Exception as exc:  # pragma: no cover — status must not hard-fail
            table.add_row("runs awaiting push", f"[red]unavailable: {escape(str(exc))}[/red]")
        console.print(table)
        if not dry_run:
            console.print(
                "[dim]Preview the exact payload with: fastaiagent eval export --dry-run[/dim]"
            )
            return

    payloads = build_payloads(limit=limit, run_id=run_id, db_path=db, unsynced_only=unsynced_only)
    if not payloads:
        console.print("[yellow]No eval runs to preview.[/yellow]")
        raise typer.Exit(0)
    # The payload goes to stdout as plain text, so ``> payload.json`` is valid
    # JSON: Rich wraps long strings at the terminal width, which broke it. The
    # notes go to stderr (1.95.0).
    typer.echo(_json.dumps({"runs": payloads}, indent=2))
    notes = Console(stderr=True)
    notes.print(
        f"[dim]{len(payloads)} run(s). Case inputs/outputs are absent by design — "
        "the plane joins content via trace_id.[/dim]"
    )
    ungated = [p["run_id"] for p in payloads if p.get("gate_outcome") is None]
    if ungated:
        notes.print(
            f"[yellow]Not exportable (no gate verdict recorded): {escape(', '.join(ungated))}. "
            "A run becomes evidence once record_gate_result() records its verdict; the "
            "CLI and the pytest plugin record it for you.[/yellow]"
        )


@eval_app.command("curate")
def curate_cmd(
    out: str = typer.Option(..., "--out", "-o", help="Output JSONL path"),
    filter: str = typer.Option(
        "all", "--filter", "-f", help="all | favorites | noted | guardrail | failed"
    ),
    agent: str | None = typer.Option(None, "--agent", help="Only this agent's spans"),
    since: float | None = typer.Option(None, "--since", help="Only traces from the last N hours"),
    limit: int = typer.Option(200, "--limit", help="Max traces to read (most recent first)"),
    append: bool = typer.Option(False, "--append/--no-append", help="Append to the output file"),
    output_as_expected: bool | None = typer.Option(
        None,
        "--output-as-expected/--needs-review",
        help="Override the per-filter default for expected_output",
    ),
    dedup_by: str = typer.Option("none", "--dedup-by", help="none | input"),
    db: str | None = typer.Option(None, "--db", help="local.db path (default: from config)"),
    include_experiments: bool = typer.Option(
        False,
        "--include-experiments",
        help="Also curate replay, Playground, learn and eval traces (excluded by default).",
    ),
) -> None:
    """Curate an eval dataset from captured agent traces.

    Each agent.<name> span (root, or nested inside a chain/supervisor/swarm)
    becomes one case. Good filters (all/favorites/noted) use the captured output
    as expected_output; failure filters (guardrail/failed) mark cases needs_review.
    ``guardrail`` selects runs where a rule fired (blocked, warned or filtered;
    false positives and errored checks excluded).
    """
    from fastaiagent.eval.curate import curate_from_traces
    from fastaiagent.eval.dataset import Dataset

    try:
        items = curate_from_traces(
            filter=filter,
            agent=agent,
            since_hours=since,
            limit=limit,
            mark_output_as_expected=output_as_expected,
            db_path=db,
            dedup_by=dedup_by,
            include_experiments=include_experiments,
        )
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc

    if not items:
        console.print(f"[yellow]No matching agent traces for filter '{escape(filter)}'.[/yellow]")
        raise typer.Exit(0)

    Dataset.from_list(items).to_jsonl(out, append=append)

    needs = sum(1 for it in items if it.get("needs_review"))
    table = Table(title=f"Curated {len(items)} case(s) -> {escape(str(out))}")
    table.add_column("metric")
    table.add_column("value", justify="right")
    table.add_row("filter", escape(filter))
    table.add_row("cases", str(len(items)))
    table.add_row("ready to score", str(len(items) - needs))
    table.add_row("needs review", str(needs))
    console.print(table)
    if needs:
        console.print(
            '[dim]needs_review cases have expected_output="" - fill in the gold '
            "answer before evaluating.[/dim]"
        )
    console.print(
        f'[dim]Next: evaluate(agent_fn=..., dataset="{escape(str(out))}", scorers=[...]) '
        "in Python.[/dim]"
    )
