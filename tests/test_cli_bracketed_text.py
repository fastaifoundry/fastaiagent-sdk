"""The CLI prints text it did not write exactly as it is (1.106.0).

The CLI prints through Rich, which reads ``[word]`` as a style tag. Text the CLI does not own
(an error message, a path, an agent or prompt name, a trace's input) was printed as markup:

* ``[draft]``, ``[system]``, ``[str]`` and ``[user/u1]`` were swallowed as unknown tags,
  so ``expected list[str] in [tool.pytest]`` printed as ``expected list in``;
* a closing tag such as ``[/x]`` raised ``MarkupError``, so the command crashed with a Rich
  traceback in place of the message it was trying to show.

Each case runs a real command through Typer's runner against real SQLite, with text holding
both kinds of bracket, and checks the whole text comes out and the exit code is the intended
one. No mocks.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import fastaiagent as fa
from fastaiagent.cli import auth as auth_cli
from fastaiagent.cli.main import app
from fastaiagent.testing import TestModel

TAGS = "[draft] [/x]"  # an unknown tag (was dropped) and a closing tag (raised MarkupError)


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    """A wide terminal, so a table cell is not cut at 80 columns."""
    import importlib

    monkeypatch.setenv("COLUMNS", "400")  # consoles made per call
    for name in ("auth", "eval", "kb", "migrate", "prompts", "push", "replay", "runner", "traces"):
        module = importlib.import_module(f"fastaiagent.cli.{name}")
        for attr in ("console", "err_console"):
            if hasattr(module, attr):
                monkeypatch.setattr(getattr(module, attr), "width", 400)
    from fastaiagent.learn import cli as learn_cli

    monkeypatch.setattr(learn_cli.console, "width", 400)
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:  # click 8.2 keeps stderr apart already
        return CliRunner()


def _flat(text: str) -> str:
    """Rich wraps at the terminal width; compare the words, not the line breaks."""
    return " ".join(text.split())


def _out(result: Any) -> str:
    return _flat(result.stdout + (result.stderr or ""))


def _no_crash(result: Any) -> None:
    assert "MarkupError" not in _out(result), _out(result)
    assert not isinstance(result.exception, Exception) or isinstance(
        result.exception, SystemExit
    ), repr(result.exception)


# ── auth / runner ────────────────────────────────────────────────────────────


def test_auth_status_prints_the_target_as_it_is(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth_cli, "_CREDENTIALS_PATH", tmp_path / "credentials.toml")
    monkeypatch.setenv("FASTAIAGENT_API_KEY", "fa_k_" + "0" * 24)
    monkeypatch.setenv("FASTAIAGENT_TARGET", f"https://plane.example/{TAGS}")
    monkeypatch.setenv("FASTAIAGENT_PROJECT", "team[a]")
    result = cli.invoke(app, ["auth", "status"])
    _no_crash(result)
    assert result.exit_code == 0
    assert f"Target: https://plane.example/{TAGS}" in _out(result)
    assert "Project: team[a]" in _out(result)


def test_runner_refusal_names_the_address_as_given(cli: CliRunner) -> None:
    address = f"http://plane.example.com/{TAGS}"
    result = cli.invoke(app, ["runner", "--connect", address, "--key", "k"])
    _no_crash(result)
    assert result.exit_code == 2
    assert f"refusing to connect to {address!r} over http" in _out(result)


def test_runner_refuses_an_address_it_cannot_parse(cli: CliRunner) -> None:
    """A stray bracket in the host made ``urlparse`` raise on Python 3.11+, and the command
    died with a traceback before it could say anything. Python 3.10's parser lets it through,
    and the plain-http refusal names it instead: either way, exit 2 and the address as given."""
    result = cli.invoke(app, ["runner", "--connect", "http://plane[1].example.com", "--key", "k"])
    _no_crash(result)
    assert result.exit_code == 2
    out = _out(result)
    assert "'http://plane[1].example.com'" in out
    assert "is not a valid address" in out or "refusing to connect" in out


# ── kb / prompts ─────────────────────────────────────────────────────────────


def test_kb_add_names_a_missing_path_with_brackets(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = cli.invoke(app, ["kb", "add", f"notes{TAGS}.md"])
    _no_crash(result)
    assert result.exit_code == 1
    assert f"No such file or directory: notes{TAGS}.md" in _out(result)


def test_kb_status_names_a_missing_kb_with_brackets(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = cli.invoke(app, ["kb", "status", "--name", "team[a]"])
    _no_crash(result)
    assert result.exit_code == 1
    assert "No KB named 'team[a]'" in _out(result)


def test_prompts_list_and_diff_print_prompt_text_as_it_is(cli: CliRunner, tmp_path: Path) -> None:
    from fastaiagent.prompt import PromptRegistry

    db = str(tmp_path / "local.db")
    reg = PromptRegistry(path=db)
    reg.register("triage[v2]", "You are [system] support.")
    reg.register("triage[v2]", "You are [system] support. [/x] Be brief.")

    listed = cli.invoke(app, ["prompts", "list", "--path", db])
    _no_crash(listed)
    assert listed.exit_code == 0 and "triage[v2]" in _out(listed)

    diff = cli.invoke(app, ["prompts", "diff", "triage[v2]", "1", "2", "--path", db])
    _no_crash(diff)
    assert diff.exit_code == 0
    assert "You are [system] support. [/x] Be brief." in _out(diff)


# ── push / eval ──────────────────────────────────────────────────────────────


def test_push_shows_the_import_error_of_the_module(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = f"agents_{uuid.uuid4().hex[:8]}"
    (tmp_path / f"{module}.py").write_text(
        'raise ValueError("bad config: expected list[str] in [tool.app] [/x]")\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    result = cli.invoke(app, ["push", "--module", module])
    _no_crash(result)
    assert result.exit_code == 1
    assert "bad config: expected list[str] in [tool.app] [/x]" in _out(result)


def test_eval_compare_names_the_missing_store_path(cli: CliRunner, tmp_path: Path) -> None:
    # No "/" in a name: it is a path separator (on Windows too, where it prints as "\").
    db = tmp_path / "runs[q3]" / "[draft]local.db"
    result = cli.invoke(app, ["eval", "compare", "base", "current", "--db", str(db)])
    _no_crash(result)
    assert result.exit_code == 3  # infra-invalid, the documented code
    assert "[draft]local.db" in _out(result) and "runs[q3]" in _out(result)


# ── traces / replay ──────────────────────────────────────────────────────────


def _recorded_trace(name: str, question: str) -> str:
    from fastaiagent.trace import otel

    otel.reset()
    try:
        result = fa.Agent(name=name, llm=TestModel(response="ok")).run(question)
        otel.get_tracer_provider().force_flush()
    finally:
        otel.reset()
    assert result.trace_id
    return result.trace_id


def test_traces_list_and_replay_print_the_run_as_it_was(
    cli: CliRunner, isolated_local_db: Path
) -> None:
    trace_id = _recorded_trace("planner[draft]", f"map list[str] to {TAGS} tags")

    listed = cli.invoke(app, ["traces", "list"])
    _no_crash(listed)
    assert listed.exit_code == 0 and "planner[draft]" in _out(listed)

    shown = cli.invoke(app, ["replay", "show", trace_id])
    _no_crash(shown)
    assert shown.exit_code == 0 and "planner[draft]" in _out(shown)

    inspected = cli.invoke(app, ["replay", "inspect", trace_id, "0"])
    _no_crash(inspected)
    assert inspected.exit_code == 0
    assert f"map list[str] to {TAGS} tags" in _out(inspected)


# ── list-pending / inspect ───────────────────────────────────────────────────


def test_pending_interrupts_print_names_and_reasons_as_they_are(
    cli: CliRunner, tmp_path: Path
) -> None:
    from fastaiagent import Chain, FunctionTool
    from fastaiagent.chain.interrupt import interrupt
    from fastaiagent.chain.node import NodeType
    from fastaiagent.checkpointers import SQLiteCheckpointer

    db = str(tmp_path / "local.db")
    store = SQLiteCheckpointer(db_path=db)
    store.setup()

    def approve(amount: str) -> str:
        interrupt(reason=f"check the amount {TAGS} first", context={})
        return "ok"

    chain = Chain("review[q3]", checkpointer=store)
    chain.add_node(
        "approve",
        tool=FunctionTool(name="approve", fn=approve),
        type=NodeType.tool,
        input_mapping={"amount": "{{input.amount}}"},
    )
    paused = chain.execute({"amount": "10"}, trace=False)
    assert paused.status == "paused"
    store.close()

    pending = cli.invoke(app, ["list-pending", "--db-path", db])
    _no_crash(pending)
    assert pending.exit_code == 0
    assert "review[q3]" in _out(pending)
    assert f"check the amount {TAGS} first" in _out(pending)

    history = cli.invoke(app, ["inspect", paused.execution_id, "--db-path", db])
    _no_crash(history)
    assert history.exit_code == 0 and "interrupted" in _out(history)


# ── learn ────────────────────────────────────────────────────────────────────


def test_learn_list_prints_facts_as_they_are(cli: CliRunner, isolated_local_db: Path) -> None:
    from fastaiagent.learn.store import Fact, MemoryStore

    MemoryStore().add(Fact(scope="user", scope_id="[u1]", fact=f"prefers email {TAGS}"))
    result = cli.invoke(app, ["learn", "list", "--scope", "user", "--scope-id", "[u1]"])
    _no_crash(result)
    assert result.exit_code == 0
    assert f"prefers email {TAGS}" in _out(result) and "[u1]" in _out(result)


# ── ui --agent ───────────────────────────────────────────────────────────────


def test_ui_reports_an_agent_spec_it_cannot_load_by_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``ui --agent`` resolves each spec before the server starts and reports one it cannot
    load, then carries on. Driven through the step that does it, as starting the server would
    block the test."""
    from fastaiagent.cli import ui as ui_cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ui_cli.console, "width", 400)
    spec = "missing[x]/[/x].py:agent"
    assert ui_cli._load_runners([spec]) == []
    printed = _flat(capsys.readouterr().out)
    assert "MarkupError" not in printed
    assert f"--agent {spec}:" in printed
