"""CLI commands for traces."""

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

traces_app = typer.Typer()
console = Console()


@traces_app.command("list")
def list_traces(last_hours: int = typer.Option(24, help="Show traces from last N hours")) -> None:
    """List recent traces."""
    from fastaiagent.trace.storage import TraceStore

    store = TraceStore()
    traces = store.list_traces(last_hours=last_hours)

    if not traces:
        console.print("[dim]No traces found.[/dim]")
        return

    table = Table(title="Recent Traces")
    # The full id: replay, export and export-trace look a trace up by it, and a
    # 12-character prefix found nothing (1.95.0).
    table.add_column("Trace ID", style="cyan", no_wrap=True, min_width=32)
    table.add_column("Name")
    table.add_column("Status")
    table.add_column("Spans", justify="right")
    table.add_column("Time")

    for t in traces:
        # A trace is named after the agent or chain that ran: the user's text.
        table.add_row(
            escape(t.trace_id),
            escape(t.name),
            escape(t.status),
            str(t.span_count),
            escape(t.start_time[:19]),
        )

    console.print(table)
    store.close()


@traces_app.command("export")
def export_trace(
    trace_id: str = typer.Argument(..., help="Trace ID to export"),
    format: str = typer.Option("json", help="Export format (json)"),
) -> None:
    """Export a trace."""
    from fastaiagent.trace.storage import TraceStore

    # JSON is the only format; ``--format csv`` printed JSON and exited 0 (1.97.0).
    if format != "json":
        raise typer.BadParameter(
            f"unsupported format {format!r}; only 'json'", param_hint="--format"
        )
    store = TraceStore()
    exported = store.export(trace_id, format=format)
    # Plain text, so ``> trace.json`` is valid JSON: Rich wraps long strings
    # at the terminal width, which broke it (1.95.0).
    typer.echo(exported)
    store.close()


@traces_app.command("prune")
def prune_acked(
    older_than_days: int | None = typer.Option(
        None,
        "--older-than-days",
        help="Only delete spans older than this many days. Omit to prune every one the plane has.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Delete spans the plane already has from local.db to reclaim space.

    Removes only spans the plane confirmed it received. A span that never
    reached a plane (local-only, offline, or dropped from the re-send queue)
    is kept, since this is its only copy, and so is everything recorded before
    1.97.0. Complements ``purge`` (which deletes by trace scope).
    """
    from fastaiagent.trace.storage import TraceStore

    store = TraceStore()
    scope = (
        f"spans the plane already has, older than {older_than_days} day(s),"
        if older_than_days is not None
        else "every span the plane already has"
    )
    if not yes:
        confirm = typer.confirm(f"Delete {scope} from local.db?")
        if not confirm:
            console.print("[dim]Aborted.[/dim]")
            store.close()
            return
    deleted = store.prune_acked(older_than_days=older_than_days)
    console.print(f"[green]✓[/green] Pruned {deleted} span(s) the plane already has.")
    store.close()


@traces_app.command("scrub-secrets")
def scrub_secrets_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would change without writing anything."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Remove credentials from spans an older SDK stored in local.db.

    Since 1.89.0 a guardrail's ``llm`` config never carries a key, and a
    provider error that echoes one is scrubbed before it is stored. Rows
    written earlier can still hold one, in ``agent.guardrails`` or in an
    exception event. This rewrites them in place.

    It cannot recall what was already sent to the plane. When the report
    counts already-sent spans, rotate the keys involved. It also counts the
    spans that may have been sent: rotate those keys too if this project was
    ever connected to a control plane.
    """
    from fastaiagent._internal.config import get_config
    from fastaiagent.trace.secret_scrub import scrub_stored_spans

    db_path = get_config().resolved_trace_db_path
    preview = scrub_stored_spans(db_path, dry_run=True)
    if preview.spans_changed == 0:
        console.print(f"[green]✓[/green] No credentials found in {preview.spans_scanned} span(s).")
        if not dry_run:
            # One an earlier scrub removed can still be in the file (1.115.0).
            _say_not_erased(scrub_stored_spans(db_path).not_erased)
        return
    console.print(
        f"{preview.spans_changed} span(s) in {preview.traces_changed} trace(s) of "
        f"{escape(str(db_path))} "
        f"hold a credential."
    )
    if preview.already_sent:
        console.print(
            f"[yellow]{preview.already_sent} of them were already sent to the control plane. "
            f"Scrubbing local.db cannot recall those copies: rotate the keys involved.[/yellow]"
        )
    if preview.maybe_sent:
        console.print(
            f"[yellow]{preview.maybe_sent} of them may have been sent: local.db does not show "
            f"whether they were. If this project was ever connected to a control plane, "
            f"rotate the keys involved.[/yellow]"
        )
    if dry_run:
        console.print("[dim]Dry run: nothing written.[/dim]")
        return
    if not yes and not typer.confirm("Scrub them now?"):
        console.print("[dim]Aborted.[/dim]")
        raise typer.Exit(code=1)
    report = scrub_stored_spans(db_path)
    console.print(f"[green]✓[/green] Scrubbed {report.spans_changed} span(s).")
    _say_not_erased(report.not_erased)


def _say_not_erased(reason: str | None) -> None:
    if reason:
        console.print(
            f"[yellow]The file was not fully cleaned ({escape(reason)}): what was deleted may "
            f"still be readable in it. Close the programs that use it and run this again."
            f"[/yellow]"
        )


@traces_app.command("purge")
def purge_traces(
    older_than_days: int | None = typer.Option(
        None,
        "--older-than-days",
        help="Only delete traces whose root span started this many days "
        "ago or more. Omit to delete all traces.",
    ),
    attachments: bool = typer.Option(
        False,
        "--attachments",
        help="Also delete attachments: their thumbnails, and the originals "
        "kept when ``trace_full_images`` was on (BLOBs in local.db before "
        "1.115.0, files beside it since), and those of traces already deleted. "
        "Without this flag, attachments are kept.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip the interactive confirmation prompt.",
    ),
) -> None:
    """Delete trace data from local.db.

    Closes security_review_1.md L6: traces capture user prompts and LLM
    output verbatim — including any PII the user typed — and image /
    PDF attachments live in the same DB. Operators occasionally need a
    way to scrub older history before sharing a project directory or
    cutting a backup. ``fastaiagent traces purge`` is that knob.

    A trace's notes, favorite and guardrail events go with it. The file is then
    rebuilt, so that nothing deleted can be read in it. For a file over about
    500 MB, stop your agents first: they wait while it is rebuilt.

    Examples:
        # Delete every trace older than 30 days, including attachments.
        fastaiagent traces purge --older-than-days 30 --attachments

        # Wipe everything (with prompt).
        fastaiagent traces purge --attachments

        # Same, scriptable.
        fastaiagent traces purge --attachments -y
    """
    from datetime import datetime, timedelta, timezone

    from fastaiagent._internal.config import get_config
    from fastaiagent._internal.storage import SQLiteHelper
    from fastaiagent.trace.attachments import (
        count_orphaned_attachments,
        delete_attachments,
        delete_orphaned_attachments,
    )
    from fastaiagent.trace.top_steps import run_step_sql
    from fastaiagent.ui.events import delete_guardrail_events

    db_path = get_config().resolved_trace_db_path
    cutoff: str | None = None
    if older_than_days is not None:
        if older_than_days < 0:
            console.print("[red]--older-than-days must be >= 0[/red]")
            raise typer.Exit(code=2)
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(days=older_than_days)).isoformat()

    with SQLiteHelper(db_path) as db:
        # Identify the affected trace_ids first so the user sees a
        # concrete count before we start deleting.
        if cutoff is None:
            scope_clause = ""
            scope_params: tuple = ()
        else:
            # A trace is "old" if its root span started before the cutoff, or
            # its earliest stored span when the root is not here: a killed run
            # was never deleted (1.115.0). Sub-spans inherit.
            scope_clause = (
                " WHERE trace_id IN ("
                "   SELECT s_.trace_id FROM spans AS s_"
                f"   WHERE s_.start_time < ? AND {run_step_sql('s_')}"
                " )"
            )
            scope_params = (cutoff,)
        affected = db.fetchall(
            f"SELECT DISTINCT trace_id FROM spans{scope_clause}",
            scope_params,
        )
        n_traces = len(affected)
        # An older SDK's file may not have these tables yet.
        tables = {r["name"] for r in db.fetchall("SELECT name FROM sqlite_master")}
        has_images = "trace_attachments" in tables
        # Notes and favorites go with their trace, and so do those an earlier
        # purge left behind (1.115.0): no page shows them.
        marks: dict[str, tuple[str, tuple[str, ...]]] = {}
        for table, stamp in (("trace_notes", "updated_at"), ("trace_favorites", "created_at")):
            if table in tables:
                gone = f"{stamp} < ? AND trace_id NOT IN (SELECT DISTINCT trace_id FROM spans)"
                marks[table] = (
                    (f"{scope_clause} OR ({gone})", (*scope_params, cutoff)) if cutoff else ("", ())
                )
        left_behind = any(
            db.fetchone(f"SELECT 1 FROM {table}{where} LIMIT 1", params)
            for table, (where, params) in marks.items()
        ) or (attachments and has_images and count_orphaned_attachments(db) > 0)
        if n_traces == 0 and not left_behind:
            console.print("[dim]No matching traces.[/dim]")
            # What an earlier purge deleted can still be in the file (1.115.0).
            _say_not_erased(db.erase_deleted(rebuild=True))
            if attachments and has_images:
                _say_recent_attachments_stay(count_orphaned_attachments(db, grace_seconds=0))
            return

        what = "traces" if cutoff is None else f"traces older than {older_than_days} day(s)"
        also = " plus their attachments" if attachments else ""
        if not yes:
            scope = f"{n_traces} {what}{also}" if n_traces else _LEFT_BEHIND
            confirm = typer.confirm(f"Delete {scope} from {db_path}?")
            if not confirm:
                console.print("[yellow]Aborted.[/yellow]")
                raise typer.Exit(code=1)

        # Delete in order: attachments → notes → guardrail events → spans. The
        # guardrail rows go by the trace ids collected above: selecting them
        # through ``spans`` after the spans were gone removed none (1.89.0),
        # leaving judged payloads, which can hold PII, behind.
        if n_traces and attachments and has_images:
            # Rows, then the kept copies (files beside local.db since
            # 1.115.0) that no remaining row refers to.
            delete_attachments(db, scope_clause, scope_params)
        for table, (where, params) in marks.items():
            db.execute(f"DELETE FROM {table}{where}", params)
        delete_guardrail_events(
            db,
            [r["trace_id"] for r in affected],
            orphans_before=cutoff,
            everything=cutoff is None,
        )
        db.execute(
            f"DELETE FROM spans{scope_clause}",
            scope_params,
        )
        if attachments and has_images:
            delete_orphaned_attachments(db)
        kept = count_orphaned_attachments(db, grace_seconds=0) if has_images else 0
        not_erased = db.erase_deleted(rebuild=True)
    done = f"{n_traces} {what}{also}" if n_traces else _LEFT_BEHIND
    console.print(f"[green]\N{CHECK MARK} Deleted {done}.[/green]")
    if attachments:
        _say_recent_attachments_stay(kept)
    elif kept:
        # The same scope: without it, the command would delete every trace.
        scope = "" if older_than_days is None else f" --older-than-days {older_than_days}"
        console.print(
            f"[yellow]Kept {kept} attachment(s) of deleted traces. To delete them too: "
            f"fastaiagent traces purge{scope} --attachments[/yellow]"
        )
    _say_not_erased(not_erased)


_LEFT_BEHIND = "what deleted traces left behind"


def _say_recent_attachments_stay(kept: int) -> None:
    if kept:
        console.print(
            f"[dim]Kept {kept} attachment(s) saved in the last hour: a run in progress may "
            f"need them. Run this again later to delete them.[/dim]"
        )
