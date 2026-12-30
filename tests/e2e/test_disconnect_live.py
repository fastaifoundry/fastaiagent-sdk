"""Live gate for the 1.115.0 fix: ``disconnect()`` after an outage.

Real models and a real plane, reached through a small local proxy that can be down. What
waits is counted and read back from the plane. Offline cases, and a plane that stays down:
``tests/test_disconnect_sends_all.py``.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


def _ask(method: str, path: str, **kwargs: Any) -> httpx.Response:
    target = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    headers = {"X-API-Key": os.environ["FASTAIAGENT_API_KEY"], **kwargs.pop("headers", {})}
    for _ in range(12):
        answer = httpx.request(method, target + path, headers=headers, timeout=20, **kwargs)
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    return answer


class _Proxy:
    """Hands every request to the real plane, or answers 503 while ``down``."""

    def __init__(self) -> None:
        self.down = False
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _handle(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                code, answer = 503, b"{}"
                if not proxy.down:
                    keep = ("content-type", "user-agent", "x-faa-protocol")
                    headers = {k: v for k, v in self.headers.items() if k.lower() in keep}
                    reply = _ask(self.command, self.path, content=body, headers=headers)
                    code, answer = reply.status_code, reply.content
                self.send_response(code)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            do_GET = do_POST = _handle  # noqa: N815

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Proxy]:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    server = _Proxy()
    fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"], target=server.url, auto_register=False)
    yield server
    fa.disconnect()
    server.close()
    reset_config()
    otel.reset()


def _llm(provider: tuple[str, str]) -> Any:
    from fastaiagent import LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        return LLMClient(provider=vendor, model=model)
    return LLMClient(provider=vendor, model=model, reasoning="none")


def _record_all(provider: tuple[str, str], tmp_path: Path) -> tuple[str, str, str]:
    """An agent pauses for an approval, is approved, and is evaluated."""
    import asyncio

    import fastaiagent as fa
    from fastaiagent.eval import evaluate
    from fastaiagent.eval.results import record_gate_result

    def refund(amount: int) -> str:
        """Refund a customer."""
        fa.interrupt(reason="manager approval", context={"amount": amount})
        return "refunded"

    agent = fa.Agent(
        name="sdk-disconnect",
        system_prompt="Use the refund tool for every refund, then answer in one word.",
        llm=_llm(provider),
        tools=[fa.FunctionTool(name="refund", fn=refund)],
        checkpointer=fa.SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db")),
    )
    run_id = f"sdk-disconnect-{uuid.uuid4().hex[:8]}"
    assert agent.run("Refund 50 dollars.", execution_id=run_id).status == "paused"
    done = asyncio.run(agent.aresume(run_id, resume_value=fa.Resume(approved=True)))
    assert done.status == "completed"

    plain = fa.Agent(name="sdk-disconnect", system_prompt="One word.", llm=_llm(provider))
    case = {"input": "Say ok", "expected_output": "ok"}
    run = evaluate(lambda q: plain.run(q).output, [case], scorers=["exact_match"], run_name=run_id)
    record_gate_result(run.run_id, gate_outcome="passed")
    return str(done.trace_id), run_id, str(run.run_id)


def _waiting(tmp_path: Path) -> dict[str, int]:
    with sqlite3.connect(tmp_path / "local.db") as db:
        return {
            table: db.execute(f"SELECT count(*) FROM {table} WHERE synced = 0").fetchone()[0]
            for table in ("spans", "hitl_events", "eval_runs")
        }


def _plane_has(tmp_path: Path, trace_id: str, run_id: str, eval_id: str) -> None:
    from fastaiagent.eval.platform_export import build_payloads
    from fastaiagent.trace.hitl_export import HitlEventStore

    assert _ask("GET", f"/public/v1/traces/{trace_id}").status_code == 200
    # The plane counts a second copy of what it has as 0 new ones.
    store = HitlEventStore()
    rows = store._db.fetchall("SELECT * FROM hitl_events WHERE run_id = ?", (run_id,))
    events = [store._row_to_event(r).to_wire() for r in rows]
    store.close()
    assert [e["event_type"] for e in events] == ["paused", "resolved"]
    again = _ask("POST", "/public/v1/hitl/events", json={"events": events})
    assert again.json() == {"ingested": 0}
    runs = build_payloads(run_id=eval_id)
    again = _ask("POST", "/public/v1/eval/runs/ingest", json={"runs": runs})
    assert again.json() == {"ingested": 0}


def _wait_for_background_tries() -> None:
    from fastaiagent.trace import otel

    otel.get_tracer_provider().force_flush()
    for thread in threading.enumerate():
        if "_kick_drain" in thread.name:
            thread.join(30)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_what_waits_after_an_outage_reaches_the_plane(
    provider: tuple[str, str], tmp_path: Path, proxy: _Proxy
) -> None:
    import fastaiagent as fa

    proxy.down = True
    ids = _record_all(provider, tmp_path)
    _wait_for_background_tries()
    assert all(_waiting(tmp_path).values()), "each was tried, and waits"

    proxy.down = False
    fa.disconnect()
    assert _waiting(tmp_path) == {"spans": 0, "hitl_events": 0, "eval_runs": 0}
    _plane_has(tmp_path, *ids)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_what_is_recorded_just_before_reaches_the_plane(
    provider: tuple[str, str], tmp_path: Path, proxy: _Proxy
) -> None:
    import fastaiagent as fa

    ids = _record_all(provider, tmp_path)
    fa.disconnect()
    assert _waiting(tmp_path) == {"spans": 0, "hitl_events": 0, "eval_runs": 0}
    _plane_has(tmp_path, *ids)


def test_an_outage_that_lasts_loses_nothing(tmp_path: Path, proxy: _Proxy) -> None:
    import fastaiagent as fa

    proxy.down = True
    ids = _record_all(("openai", "gpt-5.4-mini"), tmp_path)
    fa.disconnect()
    assert all(_waiting(tmp_path).values())

    proxy.down = False
    fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"], target=proxy.url, auto_register=False)
    fa.disconnect()  # no agent runs in between
    assert _waiting(tmp_path) == {"spans": 0, "hitl_events": 0, "eval_runs": 0}
    _plane_has(tmp_path, *ids)
