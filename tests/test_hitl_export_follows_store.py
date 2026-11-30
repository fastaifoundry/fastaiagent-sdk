"""The approval-event drain reads the store the process is configured for (1.108.0).

``HitlEventExporter`` opens its store on the first drain and kept it for good.
A pause or a resolution is written through a short-lived store at the path the
config names *now*, so once that path changed the drain kept reading the old
file and never saw a new event: nothing was sent, with no error and no warning.

A process changes its store when it calls ``reset_config()`` after changing
``FASTAIAGENT_LOCAL_DB``. The test suite does that for every test, which is how
this showed: a drain thread from one test that passed the connected check just
before that test's teardown reopened the store afterwards, on that test's
database, and the next test's events were never drained.
``test_a_chain_refuses_a_rejected_approval`` then waited ten seconds for a
ledger that stayed empty (ubuntu 3.10 in 1.104.0, macOS 3.10 in 1.108.0).

Real exporter, real SQLite files, the HTTP stand-in for the plane. No mocks.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

import fastaiagent
from fastaiagent._internal.config import reset_config
from fastaiagent.trace.hitl_export import (
    get_hitl_exporter,
    record_pause_event,
    record_resolution_event,
)
from tests._governance_plane import GovPlane, reset_connection, serve


def _drained(plane: GovPlane, run_id: str, expect: int, seconds: float = 5.0) -> list[str]:
    """Drain until ``expect`` events for ``run_id`` reach the plane, or time out."""
    deadline = time.monotonic() + seconds
    while len(plane.ledger(run_id)) < expect and time.monotonic() < deadline:
        get_hitl_exporter().export([])
        time.sleep(0.05)
    return [e["event_type"] for e in plane.ledger(run_id)]


def test_the_drain_follows_the_configured_store(
    isolated_local_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serve() as (plane, url):
        fastaiagent.connect(api_key="fa_k_gov_test", target=url)
        try:
            record_pause_event(run_id="run-a", kind="approval")
            assert _drained(plane, "run-a", 1) == ["paused"]

            # The process moves to another store; the exporter is not shut down.
            monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "second.db"))
            reset_config()

            record_pause_event(run_id="run-b", kind="approval")
            record_resolution_event(run_id="run-b", kind="approval", approved=False)
            assert _drained(plane, "run-b", 2) == ["paused", "resolved"], (
                "the drain kept reading the first store"
            )
        finally:
            reset_connection()
            reset_config()


def test_an_unchanged_store_is_opened_once(isolated_local_db: Path) -> None:
    """The fix must not reopen the store on every drain."""
    with serve() as (plane, url):
        fastaiagent.connect(api_key="fa_k_gov_test", target=url)
        try:
            exporter = get_hitl_exporter()
            record_pause_event(run_id="run-a", kind="approval")
            assert _drained(plane, "run-a", 1) == ["paused"]
            first = exporter._store
            exporter.export([])
            assert exporter._store is first
        finally:
            reset_connection()
