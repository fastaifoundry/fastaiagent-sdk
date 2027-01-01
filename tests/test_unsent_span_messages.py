"""What the SDK says about spans the plane never confirmed (1.115.0).

Two messages were wrong. The "buffer bound hit" warning advised ``traces prune``, which
keeps exactly those spans. And ``traces scrub-secrets`` told a project that never connected
that its spans "were already sent to the control plane".

What must never happen: ``scrub-secrets`` staying silent about a span that may have been
sent. Before 1.97.0 ``local.db`` did not record it, so those are counted as "may have been
sent", and a leaked key is not taken for safe.

Real SQLite, the real sender and the real CLI. On real models and a real plane:
``tests/e2e/test_unsent_span_messages_live.py``.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

import fastaiagent as fa
from fastaiagent.cli.main import app
from fastaiagent.trace import otel, trace_context
from fastaiagent.trace.secret_scrub import scrub_stored_spans
from fastaiagent.ui.db import CURRENT_SCHEMA_VERSION, init_local_db

KEY = "gw-env-0123456789ABCDEFenvTokenValue"
SENT = "already sent to the control plane"
MAYBE = "may have been sent"


@pytest.fixture(autouse=True)
def _own_state(isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("COLUMNS", "400")
    fa.disconnect()
    otel.reset()
    yield
    fa.disconnect()
    otel.reset()


def _cli(*args: str) -> str:
    result = CliRunner().invoke(app, ["traces", *args])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def _spans(db_path: Path) -> int:
    with sqlite3.connect(db_path) as db:
        return db.execute("SELECT count(*) FROM spans").fetchone()[0]


def _seed(db_path: Path, marks: list[int], *, schema: int = CURRENT_SCHEMA_VERSION) -> None:
    """One span per mark, each holding the key, in a file at ``schema``."""
    init_local_db(db_path).close()
    with sqlite3.connect(db_path) as db:
        for i, mark in enumerate(marks):
            db.execute(
                "INSERT INTO spans (span_id, trace_id, name, attributes, events, synced) "
                "VALUES (?, ?, 'tool.x', ?, '[]', ?)",
                (f"s{i}", f"t{i}", json.dumps({"tool.output": f"key={KEY}"}), mark),
            )
        db.execute(f"PRAGMA user_version = {schema}")


def _drop_the_mark(db_path: Path) -> None:
    """The file as it was before spans had a ``synced`` column."""
    with sqlite3.connect(db_path) as db:
        found = db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND sql LIKE '%synced%'"
        )
        for (name,) in found.fetchall():
            db.execute(f"DROP INDEX {name}")
        db.execute("ALTER TABLE spans DROP COLUMN synced")


# --- the warning -------------------------------------------------------------


def test_the_warnings_advice_frees_the_space(
    isolated_local_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{free.getsockname()[1]}"
    fa.connect(api_key="k", target=dead, auto_register=False)
    with trace_context("old-run"):
        pass
    with sqlite3.connect(isolated_local_db) as db:
        db.execute("UPDATE spans SET start_time = '2020-01-01T00:00:00+00:00'")
    with caplog.at_level(logging.WARNING, logger="fastaiagent.trace.platform_export"):
        fa.disconnect()

    warning = next(m for m in caplog.messages if "buffer bound hit" in m)
    assert "Pruned 0 span(s)" in _cli("prune", "-y")
    assert _spans(isolated_local_db) == 1

    # The command the warning names, as the user would run it.
    advised = re.search(r"`fastaiagent traces (purge --older-than-days) N`", warning)
    assert advised, warning
    _cli(*advised[1].split(), "7", "-y")
    assert _spans(isolated_local_db) == 0


# --- scrub-secrets -----------------------------------------------------------


@pytest.mark.parametrize(
    ("mark", "schema", "already", "maybe"),
    [
        pytest.param(1, CURRENT_SCHEMA_VERSION, 1, 0, id="the-plane-confirmed-it"),
        pytest.param(2, CURRENT_SCHEMA_VERSION, 0, 1, id="kept-not-confirmed"),
        pytest.param(0, CURRENT_SCHEMA_VERSION, 0, 0, id="still-waiting"),
        pytest.param(1, 30, 1, 0, id="first-version-with-exact-marks"),
        pytest.param(1, 29, 0, 1, id="not-upgraded-yet-1-said-nothing"),
        pytest.param(0, 29, 0, 0, id="not-upgraded-yet-still-waiting"),
    ],
)
def test_what_each_mark_is_reported_as(
    isolated_local_db: Path, mark: int, schema: int, already: int, maybe: int
) -> None:
    _seed(isolated_local_db, [mark], schema=schema)

    report = scrub_stored_spans(isolated_local_db, dry_run=True)
    said = _cli("scrub-secrets", "--dry-run")

    assert report.spans_changed == 1
    assert (report.already_sent, report.maybe_sent) == (already, maybe)
    assert (SENT in said, MAYBE in said) == (bool(already), bool(maybe))
    assert ("rotate the keys" in said) == bool(already or maybe)
    assert KEY not in said


def test_a_span_really_sent_before_the_upgrade_is_not_called_safe(isolated_local_db: Path) -> None:
    _seed(isolated_local_db, [1], schema=29)
    init_local_db(isolated_local_db).close()  # the upgrade

    said = _cli("scrub-secrets", "--dry-run")

    assert SENT not in said
    assert f"1 of them {MAYBE}" in said
    assert "If this project was ever connected to a control plane, rotate the keys" in said


def test_a_file_from_before_spans_were_marked(isolated_local_db: Path) -> None:
    _seed(isolated_local_db, [1], schema=10)
    _drop_the_mark(isolated_local_db)

    assert f"1 of them {MAYBE}" in _cli("scrub-secrets", "--dry-run")


def test_the_two_counts_are_separate_and_the_scrub_is_unchanged(isolated_local_db: Path) -> None:
    _seed(isolated_local_db, [1, 2, 2, 0])

    said = _cli("scrub-secrets", "-y")

    assert "4 span(s) in 4 trace(s)" in said
    assert f"1 of them were {SENT}" in said
    assert f"2 of them {MAYBE}" in said
    assert "Scrubbed 4 span(s)" in said
    with sqlite3.connect(isolated_local_db) as db:
        rows = db.execute("SELECT attributes, synced FROM spans ORDER BY span_id").fetchall()
    assert all(KEY not in attributes for attributes, _ in rows)
    assert [mark for _, mark in rows] == [1, 2, 2, 0], "scrubbing must not move a mark"


def test_a_local_only_run_is_not_reported_as_sent(isolated_local_db: Path) -> None:
    with trace_context("local-run") as span:
        span.set_attribute("tool.output", f"key={KEY}")

    said = _cli("scrub-secrets", "--dry-run")

    assert "1 span(s) in 1 trace(s)" in said
    assert SENT not in said
    assert MAYBE in said
