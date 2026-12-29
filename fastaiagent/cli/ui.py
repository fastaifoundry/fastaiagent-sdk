"""`fastaiagent ui` — start the local web UI or reset its password."""

from __future__ import annotations

import getpass
import logging
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

logger = logging.getLogger(__name__)

ui_app = typer.Typer(help="Local web UI for traces, prompts, evals, and guardrails.")
console = Console()


_EXTRAS_HINT = (
    "The UI requires optional dependencies. Install them with:\n\n"
    "    pip install 'fastaiagent[ui]'\n"
)

_PROJECT_NAME_HELP = (
    "Optional name to show in the UI header, e.g. 'refund-bot'. A label only: "
    "it does not change which data the UI shows."
)

# Hosts that bind to the local machine only. Anything else exposes the
# UI to the network, where plain-HTTP session cookies become sniffable.
# ``0.0.0.0`` and ``::`` are wildcard binds — *not* loopback.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_host(host: str) -> bool:
    return host.lower() in _LOOPBACK_HOSTS


def _check_bind_safety(host: str, insecure_bind: bool) -> None:
    """Refuse non-loopback bind unless ``--insecure-bind`` is set.

    Closes security_review_1.md H4: the original CLI would bind to
    ``0.0.0.0`` (or any host) silently, which combined with the
    plaintext-HTTP session cookie default leaks credentials over LAN.
    The opt-in flag forces the operator to acknowledge the risk before
    we start the server.
    """
    if _is_loopback_host(host):
        return
    if not insecure_bind:
        console.print(
            f"\n[red]Refusing to bind to {escape(repr(host))}: not a loopback address.[/red]\n"
            "[red]The Local UI is designed for single-user localhost use only.[/red]\n"
            "[red]Plain HTTP on a non-loopback address exposes your session[/red]\n"
            "[red]cookie to anyone on the network.[/red]\n\n"
            "If you understand and accept the risk (e.g., you're behind a\n"
            "TLS-terminating reverse proxy that sets ``X-Forwarded-Proto: https``),\n"
            "rerun with [bold]--insecure-bind[/bold].\n"
        )
        raise typer.Exit(code=2)
    console.print(
        f"\n[yellow]⚠️  Binding to non-loopback host {escape(repr(host))} via "
        "[bold]--insecure-bind[/bold].[/yellow]\n"
        "[yellow]Anyone on this network can now reach the UI. Use HTTPS[/yellow]\n"
        "[yellow]termination (reverse proxy advertising[/yellow]\n"
        "[yellow]``X-Forwarded-Proto: https``) so session cookies are not[/yellow]\n"
        "[yellow]sent in plaintext.[/yellow]\n"
    )


def _ensure_ui_extra() -> None:
    """Import-check the web framework; raise a friendly error if missing."""
    missing: list[str] = []
    for mod in ("fastapi", "uvicorn", "bcrypt", "itsdangerous"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        console.print(f"[red]Missing packages:[/red] {', '.join(missing)}")
        # markup=False: Rich reads ``[ui]`` as a style tag and drops it, which
        # printed ``pip install 'fastaiagent'`` — the command that does not help.
        console.print(_EXTRAS_HINT, markup=False)
        raise typer.Exit(code=2)


def _resolve_paths(db: Path | None, auth: Path | None) -> tuple[Path, Path]:
    from fastaiagent._internal.config import get_config
    from fastaiagent.ui.auth import default_auth_path

    db_path = db or Path(get_config().local_db_path)
    auth_path = auth or default_auth_path()
    return db_path, auth_path


def _bind_process_to_db(db_path: Path) -> None:
    """Make ``--db`` the store for the whole process, not only the UI's reads (1.89.0).

    ``build_app(db_path=...)`` scoped the routes, but the tracer, the
    checkpointers and every other SDK store resolved their own path from config.
    So under ``--db X`` a Playground run's trace went elsewhere (its link 404'd),
    a replay rerun landed where compare couldn't see it, and resuming an approval
    looked for its checkpoint in the wrong file and answered 409.

    Runs before user modules (``--agent``) are imported, so an agent built at
    import time also resolves to ``db_path``.
    """
    import os

    from fastaiagent._internal.config import reset_config

    resolved = str(db_path.expanduser().resolve())
    os.environ["FASTAIAGENT_LOCAL_DB"] = resolved
    for var in ("FASTAIAGENT_TRACE_DB_PATH", "FASTAIAGENT_CHECKPOINT_DB_PATH"):
        current = os.environ.get(var)
        if current and os.path.abspath(os.path.expanduser(current)) != resolved:
            console.print(
                f"[yellow]Note: --db overrides {var}={escape(current)}; this process uses "
                f"{escape(resolved)} for traces and checkpoints too.[/yellow]"
            )
        if current:
            os.environ[var] = resolved
    reset_config()
    from fastaiagent.trace import otel

    if otel._provider is not None:
        otel.reset()


def _warn_on_split_stores() -> None:
    """Without ``--db``: say so when traces would land outside the UI's store."""
    import os

    from fastaiagent._internal.config import get_config

    cfg = get_config()
    if os.path.abspath(cfg.resolved_trace_db_path) != os.path.abspath(cfg.local_db_path):
        console.print(
            f"[yellow]Note: FASTAIAGENT_TRACE_DB_PATH ({escape(str(cfg.resolved_trace_db_path))})"
            f" differs from the UI's store ({escape(str(cfg.local_db_path))}); traces this "
            "process writes "
            "will not appear in this UI.[/yellow]"
        )


def _maybe_migrate(db_path: Path) -> None:
    """Auto-migrate legacy stores into local.db on first UI start."""
    from fastaiagent.ui.migration import migrate_to_local_db

    report = migrate_to_local_db(target_db=db_path)
    if not report.nothing_to_do():
        console.print("[dim]Migrating legacy storage → local.db…[/dim]")
        if report.legacy_trace_db:
            console.print(
                f"  traces: {report.spans_migrated} spans from "
                f"{escape(str(report.legacy_trace_db))}"
            )
        if report.legacy_checkpoint_db:
            console.print(
                f"  checkpoints: {report.checkpoints_migrated} from "
                f"{escape(str(report.legacy_checkpoint_db))}"
            )
        if report.legacy_prompt_dir:
            console.print(
                f"  prompts: {report.prompts_migrated} prompts, "
                f"{report.prompt_versions_migrated} versions from "
                f"{escape(str(report.legacy_prompt_dir))}"
            )


def _prompt_first_run(auth_path: Path) -> None:
    """Interactive username/password setup written to auth.json."""
    from fastaiagent.ui.auth import create_auth_file

    console.print("[bold]FastAIAgent Local UI — first run[/bold]")
    username = typer.prompt("Set a username", default="admin")
    while True:
        password = getpass.getpass("Set a password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password == confirm and password:
            break
        console.print("[yellow]Passwords did not match or were empty — try again.[/yellow]")
    create_auth_file(username, password, path=auth_path)
    console.print(f"[green]\N{CHECK MARK} Credentials saved to {escape(str(auth_path))}[/green]")


_AGENT_HELP = (
    "Register an agent with the server so the UI can act on it, not just "
    "read its traces: 'path/to/file.py:attr' or 'pkg.module:attr'. "
    "Accepts Agent, Chain, Swarm, or Supervisor. Repeatable. Unlocks "
    "approval resume, dataset eval against a real agent, and live tool "
    "listings. The module is imported, so guard side effects with "
    '`if __name__ == "__main__":`.'
)


def _runner_kind(runner: Any) -> str:
    """Display label for a registered runner.

    Mirrors the class-name test in ``ui/routes/agents.py`` so the CLI and
    the API describe the same object the same way.
    """
    cls = type(runner).__name__.lower()
    for kind in ("supervisor", "swarm", "chain"):
        if kind in cls:
            return kind
    return "agent"


def _load_runners(specs: list[str] | None) -> list[Any]:
    """Resolve ``--agent`` specs into live runner objects.

    Every failure is reported and skipped: a typo in one target must never
    stop the UI from starting. Entries are validated against the same
    contract ``build_app(runners=...)`` enforces (``.name`` + ``.aresume``)
    *before* being handed over, because ``build_app`` raises on a bad entry
    and that would abort startup after the user has already typed a
    password.

    ``SystemExit`` is deliberately not caught — a user module calling
    ``sys.exit()`` at import time should still stop us, rather than being
    swallowed into a confusing half-started server.
    """
    if not specs:
        return []

    from fastaiagent._internal.target import resolve_target

    # Keyed by name so the summary we print matches what ``build_app``
    # will actually register — it maps by ``.name`` and the last entry wins.
    resolved: dict[str, Any] = {}
    seen: dict[str, str] = {}
    for spec in specs:
        try:
            obj = resolve_target(spec)
        except Exception as exc:  # noqa: BLE001 — one bad target must not be fatal
            console.print(f"[red]--agent {escape(spec)}: {escape(str(exc))}[/red]")
            logger.debug("Failed to resolve --agent %s", spec, exc_info=True)
            continue

        name = getattr(obj, "name", None)
        if not name or not hasattr(obj, "aresume"):
            console.print(
                f"[red]--agent {escape(spec)}: resolved to {escape(type(obj).__name__)}, "
                "which is not "
                "a runnable target. Expected an Agent, Chain, Swarm, or "
                "Supervisor (needs .name and .aresume()).[/red]"
            )
            continue

        name = str(name)
        if name in seen:
            console.print(
                f"[yellow]--agent {escape(spec)}: duplicate name {escape(repr(name))} "
                f"(already loaded from {escape(seen[name])}). The last one wins.[/yellow]"
            )
        seen[name] = spec
        resolved[name] = obj

    return list(resolved.values())


def _print_loaded_runners(runners: list[Any]) -> None:
    if not runners:
        return
    console.print(f"[green]Registered {len(runners)} target(s):[/green]")
    for r in runners:
        console.print(f"  [bold]{escape(str(r.name))}[/bold] [dim]({_runner_kind(r)})[/dim]")
    console.print(
        "[dim]Approvals can now resume, datasets can eval against these, "
        "and their tools are listed live.[/dim]"
    )


def _start_server(
    *,
    host: str,
    port: int,
    db_path: Path,
    auth_path: Path,
    no_auth: bool,
    no_open: bool,
    runners: list[Any] | None = None,
    project_name: str | None = None,
) -> None:
    import uvicorn

    from fastaiagent.ui.server import build_app

    app = build_app(
        db_path=str(db_path),
        auth_path=auth_path,
        no_auth=no_auth,
        runners=runners or None,
        project_name=project_name,
    )
    url = f"http://{host}:{port}"
    console.print(f"[bold]Starting UI on {escape(url)}[/bold]")
    if not no_open:
        try:
            import webbrowser

            webbrowser.open_new_tab(url)
        except Exception:  # noqa: BLE001
            logger.debug("Failed to open browser", exc_info=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


@ui_app.callback(invoke_without_command=True)
def default(
    ctx: typer.Context,
    host: str | None = typer.Option(
        None,
        "--host",
        help=(
            "Bind host. Defaults to fastaiagent.config.ui_host "
            "(FASTAIAGENT_UI_HOST), else 127.0.0.1."
        ),
    ),
    port: int | None = typer.Option(
        None,
        "--port",
        help=(
            "Bind port. Defaults to fastaiagent.config.ui_port (FASTAIAGENT_UI_PORT), else 7842."
        ),
    ),
    no_auth: bool = typer.Option(False, "--no-auth", help="Skip local auth (throwaway use)."),
    no_open: bool = typer.Option(False, "--no-open"),
    insecure_bind: bool = typer.Option(
        False,
        "--insecure-bind",
        help=(
            "Acknowledge that binding to a non-loopback host (e.g. 0.0.0.0) "
            "exposes the UI and its session cookie over plain HTTP. Required "
            "to start with --host pointing anywhere other than 127.0.0.1, "
            "::1, or localhost."
        ),
    ),
    db: Path | None = typer.Option(
        None,
        "--db",
        help="Override local.db path (defaults to FASTAIAGENT_LOCAL_DB).",
    ),
    auth: Path | None = typer.Option(
        None,
        "--auth-file",
        help="Override auth.json path.",
    ),
    agent: list[str] = typer.Option(None, "--agent", help=_AGENT_HELP),
    project_name: str | None = typer.Option(None, "--project-name", help=_PROJECT_NAME_HELP),
) -> None:
    """Default: start the server (equivalent to `fastaiagent ui start`)."""
    if ctx.invoked_subcommand is not None:
        return
    _run_start(
        host=host,
        port=port,
        no_auth=no_auth,
        no_open=no_open,
        insecure_bind=insecure_bind,
        db=db,
        auth=auth,
        agent=agent,
        project_name=project_name,
    )


@ui_app.command("start")
def start(
    host: str | None = typer.Option(
        None,
        "--host",
        help=(
            "Bind host. Defaults to fastaiagent.config.ui_host "
            "(FASTAIAGENT_UI_HOST), else 127.0.0.1."
        ),
    ),
    port: int | None = typer.Option(
        None,
        "--port",
        help=(
            "Bind port. Defaults to fastaiagent.config.ui_port (FASTAIAGENT_UI_PORT), else 7842."
        ),
    ),
    no_auth: bool = typer.Option(False, "--no-auth"),
    no_open: bool = typer.Option(False, "--no-open"),
    insecure_bind: bool = typer.Option(
        False,
        "--insecure-bind",
        help=(
            "Acknowledge that binding to a non-loopback host (e.g. 0.0.0.0) "
            "exposes the UI and its session cookie over plain HTTP."
        ),
    ),
    db: Path | None = typer.Option(None, "--db"),
    auth: Path | None = typer.Option(None, "--auth-file"),
    agent: list[str] = typer.Option(None, "--agent", help=_AGENT_HELP),
    project_name: str | None = typer.Option(None, "--project-name", help=_PROJECT_NAME_HELP),
) -> None:
    """Start the local web UI server."""
    _run_start(
        host=host,
        port=port,
        no_auth=no_auth,
        no_open=no_open,
        insecure_bind=insecure_bind,
        db=db,
        auth=auth,
        agent=agent,
        project_name=project_name,
    )


def _run_start(
    *,
    host: str | None,
    port: int | None,
    no_auth: bool,
    no_open: bool,
    insecure_bind: bool,
    db: Path | None,
    auth: Path | None,
    agent: list[str] | None = None,
    project_name: str | None = None,
) -> None:
    # ``ui_host``/``ui_port`` were parsed from the environment and read by
    # nothing — the CLI carried its own hard-coded typer defaults, so
    # ``FASTAIAGENT_UI_PORT=9000 fastaiagent ui`` still bound 7842. The flags are
    # now ``None``-defaulted sentinels so an explicit flag still wins.
    from fastaiagent._internal.config import get_config

    _cfg = get_config()
    host = host if host is not None else _cfg.ui_host
    port = port if port is not None else _cfg.ui_port

    _ensure_ui_extra()
    _check_bind_safety(host, insecure_bind)
    from fastaiagent.ui.auth import auth_file_exists

    db_path, auth_path = _resolve_paths(db, auth)
    if db is not None:
        _bind_process_to_db(db_path)
    else:
        _warn_on_split_stores()
    _maybe_migrate(db_path)
    if not no_auth and not auth_file_exists(auth_path):
        try:
            _prompt_first_run(auth_path)
        except (KeyboardInterrupt, EOFError):
            console.print("[red]Cancelled.[/red]")
            raise typer.Exit(code=1) from None
    # Import user modules only after the bind is cleared and credentials
    # are settled — don't execute their code for a start we're going to
    # refuse, and don't leave a half-imported module behind a Ctrl-C at
    # the password prompt.
    runners = _load_runners(agent)
    _print_loaded_runners(runners)
    _start_server(
        host=host,
        port=port,
        db_path=db_path,
        auth_path=auth_path,
        no_auth=no_auth,
        no_open=no_open,
        runners=runners,
        project_name=project_name,
    )


@ui_app.command("reset-password")
def reset_password(
    auth: Path | None = typer.Option(None, "--auth-file"),
) -> None:
    """Delete auth.json so the next `ui start` can prompt for new credentials."""
    from fastaiagent.ui.auth import default_auth_path, delete_auth_file

    target = auth or default_auth_path()
    if delete_auth_file(target):
        console.print(
            f"[green]Deleted {escape(str(target))}. Run `fastaiagent ui` to set new "
            "credentials.[/green]"
        )
    else:
        console.print(f"[dim]{escape(str(target))} did not exist; nothing to delete.[/dim]")
        sys.exit(0)
