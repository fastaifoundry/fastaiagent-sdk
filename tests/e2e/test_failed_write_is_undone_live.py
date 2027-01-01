"""Live gate for the 1.116.0 fix: traces still go out after ``local.db`` was busy.

Real models, default settings and a local HTTP server as the plane. Another program holds
``local.db`` for longer than the sender waits, while the sender marks a run as sent. Then
another run is saved during the next send. The sender was stuck from there on: it sent the
first run again and again, and no later one. Every other case:
``tests/test_failed_write_is_undone.py``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import CaptureServer
from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


class _Plane(CaptureServer):
    """Does something while it holds a request with traces, before it answers."""

    meanwhile: Callable[[], Any] | None = None

    def _next_response(self) -> tuple[int, bytes, str, dict[str, str]]:
        if self.meanwhile is not None and self.requests[-1]["path"].endswith("/traces/ingest"):
            do, self.meanwhile = self.meanwhile, None
            do()
        return super()._next_response()

    def traces(self) -> set[str]:
        return {s["trace_id"] for r in self.ingest_requests for s in r["body"]["spans"]}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_traces_go_out_after_a_busy_moment(
    provider: tuple[str, str], project_local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_env()
    if provider[0] == "anthropic":
        require_anthropic()

    import fastaiagent as fa
    from fastaiagent.client import _connection
    from fastaiagent.trace import otel

    # The sender's own timer stays out of it: the test says when to send.
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "600000")
    fa.disconnect()
    otel.reset()
    plane = _Plane()
    plane.start()
    other = sqlite3.connect(project_local_db, isolation_level=None, check_same_thread=False)
    try:
        fa.connect(api_key="k", target=plane.url, auto_register=False, export_checkpoints=False)
        extra: dict[str, Any] = {"reasoning": "none"} if provider[0] == "openai" else {}
        agent = fa.Agent(
            name="busy-db",
            system_prompt="Answer in one word.",
            llm=fa.LLMClient(provider=provider[0], model=provider[1], **extra),
        )

        def run() -> str:
            return str(agent.run("Say ok").trace_id)

        sender = _connection._platform_exporter
        assert sender is not None
        sender._get_store()

        runs = [run()]
        plane.meanwhile = lambda: other.execute("BEGIN IMMEDIATE")
        sender.export([])  # waits 5 seconds to mark the run as sent, then gives up
        other.execute("COMMIT")

        plane.meanwhile = lambda: runs.append(run())
        sender.export([])
        assert len(runs) == 2, "a run was saved during the send"

        runs.append(run())
        sender.export([])
        assert plane.traces() == set(runs), "before disconnect()"
        left = other.execute("SELECT count(*) FROM spans WHERE synced = 0").fetchone()
        assert left == (0,)
    finally:
        fa.disconnect()
        other.close()
        plane.stop()
        otel.reset()
