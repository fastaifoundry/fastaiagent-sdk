"""``fastaiagent push`` — register agents defined in a module with the plane.

The deploy-time / CI counterpart to auto-registration: point it at a module
that *defines* agents (not one that runs them) and it pushes each as a governed
console object. Replaces hand-written ``httpx.post(...)`` registration.

    fastaiagent push --module my_app.agents
    fastaiagent push --module my_app.agents --dry-run   # preview payloads
"""

from __future__ import annotations

import json
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from fastaiagent._internal.target import import_dotted

console = Console()


def _discover_agents(module: Any) -> list[Any]:
    """Collect the distinct agents defined at module scope.

    A ``Supervisor`` contributes its lead (the agent its run registers, with the
    ``delegate_to_*`` tools; none with ``routing="decisions"``, which runs no lead)
    and its workers' agents; a ``Swarm`` its members. Until 1.99.0 only bare
    ``Agent`` objects were found, so a team defined at module scope registered
    its workers at best and never its lead.
    """
    from fastaiagent.agent.agent import Agent
    from fastaiagent.agent.swarm import Swarm
    from fastaiagent.agent.team import Supervisor

    found: list[Any] = []
    seen: set[int] = set()

    def add(agent: Agent) -> None:
        if id(agent) not in seen:
            seen.add(id(agent))
            found.append(agent)

    for value in vars(module).values():
        if isinstance(value, Agent):
            add(value)
        elif isinstance(value, Supervisor):
            if value.routing == "tools":
                add(value._build_inner_agent())
            for worker in value.workers:
                add(worker.agent)
        elif isinstance(value, Swarm):
            for member in value.agents.values():
                add(member)
    return found


def push(
    module: str = typer.Option(
        ...,
        "--module",
        "-m",
        help="Importable module that defines your agents, e.g. my_app.agents.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the payloads that would be pushed, without contacting the plane.",
    ),
    api_key: str | None = typer.Option(None, "--api-key", help="Override the saved API key."),
    target: str | None = typer.Option(None, "--target", help="Override the saved platform URL."),
) -> None:
    """Register every agent defined in ``--module`` with the plane."""
    from fastaiagent.cli.auth import _load_saved_credentials

    # Import the module first so its agents exist. Do NOT rely on the module
    # calling connect() — we own the connection here.
    try:
        mod = import_dotted(module)
    except Exception as err:
        console.print(
            f"[red]Could not import module[/red] {escape(repr(module))}: {escape(str(err))}"
        )
        raise typer.Exit(code=1) from err

    agents = _discover_agents(mod)
    if not agents:
        console.print(
            f"[yellow]No agents found in[/yellow] {escape(repr(module))}. "
            "Define module-level `fa.Agent(...)`, `fa.Supervisor(...)` or "
            "`fa.Swarm(...)` objects there."
        )
        raise typer.Exit(code=1)

    if dry_run:
        # stdout is one JSON array of the request bodies; the notes go to stderr.
        # Rich wrapped the JSON at the terminal width, inside its strings, and
        # mixed the notes in, so it never parsed (1.97.0).
        notes = Console(stderr=True)
        notes.print(f"[bold]Dry run[/bold] — {len(agents)} agent(s) in {escape(repr(module))}:")
        for agent in agents:
            notes.print(f"[cyan]{escape(agent.name)}[/cyan] → POST /public/v1/sdk/agents")
        typer.echo(json.dumps([agent.to_dict() for agent in agents], indent=2, default=str))
        return

    # Connect with auto_register OFF so we push explicitly, once, per agent —
    # a deterministic result table rather than implicit flush side effects.
    creds = _load_saved_credentials()
    resolved_key = api_key or creds.get("api_key")
    resolved_target = target or creds.get("target")
    if not resolved_key:
        console.print("[red]No API key.[/red] Run `fastaiagent connect` first or pass --api-key.")
        raise typer.Exit(code=1)

    from fastaiagent import client as _client

    try:
        _client.connect(
            api_key=resolved_key,
            target=resolved_target,
            project=creds.get("project"),
            auto_register=False,
        )
    except Exception as err:
        console.print(f"[red]Connection failed:[/red] {escape(str(err))}")
        raise typer.Exit(code=1) from err

    table = Table(title=f"Pushed {len(agents)} agent(s) from {escape(module)}")
    table.add_column("Agent")
    table.add_column("ID")
    table.add_column("Ver")
    table.add_column("Console URL")

    failures = 0
    for agent in agents:
        try:
            result = agent.push()
            table.add_row(
                escape(result.name),
                escape(result.agent_id or "—"),
                escape(str(result.version or "—")),
                escape(result.url or "—"),
            )
        except Exception as err:
            failures += 1
            table.add_row(escape(agent.name), "[red]failed[/red]", "—", escape(str(err)))

    console.print(table)
    if failures:
        console.print(f"[red]{failures} agent(s) failed to register.[/red]")
        raise typer.Exit(code=1)
    console.print("[green]✓[/green] All agents registered.")


def register_push_command(app: typer.Typer) -> None:
    """Attach ``fastaiagent push`` to the root CLI app."""
    app.command(
        name="push",
        help="Register agents defined in a module with the plane (--module).",
    )(push)
