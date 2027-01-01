"""Live gate for the 1.115.0 fix: an HTTP 200 that holds only an error fails the run.

OpenRouter documents such a reply, and a provider cannot be made to fail on demand. So a relay
passes on real OpenAI and Anthropic replies and puts that error in place of the ones named in
``errors``. Every shape and provider: ``tests/test_error_in_reply.py``.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

ERROR = {"id": "gen-1", "error": {"code": 502, "message": "Provider returned error"}}
CLIENTS: dict[str, dict[str, Any]] = {
    "openai": {"provider": "openai", "model": "gpt-5.4-mini"},
    "responses": {"provider": "openai", "model": "gpt-5.4-mini", "api": "responses"},
    "anthropic": {"provider": "anthropic", "model": "claude-haiku-5-5"},
}
HOW = ["run", "stream"]
QUESTION = "Refund 20 dollars for order A17."


class _Relay(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        import httpx

        sent = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls += 1  # type: ignore[attr-defined]
        status, body, kind = 200, json.dumps(ERROR).encode(), "application/json"
        if self.server.calls not in self.server.errors:  # type: ignore[attr-defined]
            provider = "anthropic" if self.path.endswith("/messages") else "openai"
            kept = ("authorization", "x-api-key", "anthropic-version", "content-type")
            answer = httpx.post(
                f"https://api.{provider}.com{self.path}",
                content=sent,
                headers={k: v for k, v in self.headers.items() if k.lower() in kept},
                timeout=60,
            )
            status, body, kind = answer.status_code, answer.content, answer.headers["content-type"]
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def relay(project_local_db: Path) -> Iterator[Any]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    server: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    server.calls, server.errors = 0, set()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
    fa.disconnect()


def _agent(relay: Any, name: str, refunds: list[Any], **options: Any) -> Any:
    if name == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    def refund(order: str, amount: float) -> str:
        """Refund an order."""
        refunds.append((order, amount))
        return f"refunded {amount} for {order}"

    client = CLIENTS[name]
    llm = fa.LLMClient(
        **client,
        base_url=f"http://127.0.0.1:{relay.server_port}/v1",
        api_key=os.environ[f"{client['provider'].upper()}_API_KEY"],
        **options,
    )
    return fa.Agent(
        name="sdk-error-in-reply",
        system_prompt="You are a shop assistant. Answer in one short sentence.",
        tools=[fa.FunctionTool(name="refund", fn=refund)],
        memory=fa.AgentMemory(),
        llm=llm,
    )


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_the_run_fails_with_the_providers_error(name: str, how: str, relay: Any) -> None:
    """The refund is made, and then the reply that would say so is an error."""
    from fastaiagent._internal.errors import LLMProviderError
    from fastaiagent.trace import TraceStore

    refunds: list[Any] = []
    relay.errors = {2}
    agent = _agent(relay, name, refunds)
    with pytest.raises(LLMProviderError, match="Provider returned error") as caught:
        getattr(agent, how)(QUESTION)
    assert (caught.value.status_code, relay.calls, len(refunds)) == (502, 2, 1)
    assert agent.memory.get_context() == []
    (summary,) = TraceStore().list_traces(last_hours=None)
    assert summary.status == "ERROR"


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("name", CLIENTS)
def test_a_retry_gives_the_answer(name: str, how: str, relay: Any) -> None:
    refunds: list[Any] = []
    relay.errors = {2}
    result = getattr(_agent(relay, name, refunds, max_retries=1), how)(QUESTION)
    assert result.status == "completed" and result.output.strip()
    assert (relay.calls, len(refunds)) == (3, 1)


@pytest.mark.parametrize("how", HOW)
def test_the_plane_stores_the_run_as_failed(how: str, relay: Any) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal.errors import LLMProviderError
    from fastaiagent._platform.api import get_platform_api
    from fastaiagent.trace import TraceStore

    connect: dict[str, Any] = {
        "api_key": os.environ["FASTAIAGENT_API_KEY"],
        "target": os.environ["FASTAIAGENT_TARGET"],
        "auto_register": False,
    }
    fa.connect(**connect)
    relay.errors = {2}
    with pytest.raises(LLMProviderError):
        getattr(_agent(relay, "openai", []), how)(QUESTION)
    fa.disconnect()

    (summary,) = TraceStore().list_traces(last_hours=None)
    fa.connect(**connect)
    there: dict[str, Any] = {}
    for _ in range(20):
        try:
            there = get_platform_api().get(f"/public/v1/traces/{summary.trace_id}")
            if len(there["spans"]) == summary.span_count:
                break
        except Exception:  # noqa: BLE001 — not stored yet
            pass
        time.sleep(1)
    assert there["status"] in ("error", "failed")
    assert "Provider returned error" in json.dumps(there["error"])
