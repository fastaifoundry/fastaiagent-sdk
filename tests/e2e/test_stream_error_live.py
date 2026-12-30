"""Live gate for the 1.115.0 fix: a provider's error inside a stream fails the run.

A provider cannot be made to fail on demand, so a relay passes on the start of a real OpenAI or
Anthropic reply and then sends the error that provider documents. Groq does send a real one: when
its model calls a tool although ``tool_choice`` is ``none``. Every combination:
``tests/test_stream_error.py``.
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

MODELS = {"openai": "gpt-5.4-mini", "anthropic": "claude-haiku-5-5"}
ERRORS = {
    "openai": 'data: {"error": {"message": "Try later", "type": "server_error"}}',
    "anthropic": "event: error\n"
    'data: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}',
}
#: What the last event passed on holds: a piece of the answer, or of a tool call's arguments.
HOLDS = {
    "text": ('"content":"', '"text_delta"'),
    "tool": ('"arguments":"', '"input_json_delta"'),
}
QUESTION = "How many lamps are left?"


class _Relay(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:  # noqa: N802
        import httpx

        provider = "anthropic" if self.path.endswith("/messages") else "openai"
        kept = ("authorization", "x-api-key", "anthropic-version", "content-type")
        answer = httpx.post(
            f"https://api.{provider}.com{self.path}",
            content=self.rfile.read(int(self.headers["Content-Length"])),
            headers={k: v for k, v in self.headers.items() if k.lower() in kept},
            timeout=60,
        )
        body = answer.text
        cuts: list[str] = self.server.cuts  # type: ignore[attr-defined]
        self.server.calls += 1  # type: ignore[attr-defined]
        if cuts and answer.status_code == 200:
            body = _cut(body, provider, cuts.pop(0))
        self.send_response(answer.status_code)
        self.send_header("Content-Type", answer.headers["content-type"])
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())


def _cut(body: str, provider: str, after: str) -> str:
    """The reply up to its second piece of ``after``, and then the provider's error."""
    passed: list[str] = []
    if after != "start":
        pieces = 0
        for event in body.split("\n\n"):
            passed.append(event)
            compact = event.replace('": "', '":"')
            held = any(m in compact for m in HOLDS[after])
            pieces += held and '"arguments":""' not in compact and '"content":""' not in compact
            if pieces == 2:
                break
        assert pieces == 2, f"the reply is too short to cut:\n{body[:500]}"
    return "\n\n".join([*passed, ERRORS[provider]]) + "\n\n"


@pytest.fixture
def relay(project_local_db: Path) -> Iterator[Any]:
    require_env()
    import fastaiagent as fa

    fa.disconnect()
    server: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    server.cuts, server.calls = [], 0
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
    fa.disconnect()


def _llm(relay: Any, provider: str, **options: Any) -> Any:
    if provider == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    return fa.LLMClient(
        provider=provider,
        model=MODELS[provider],
        base_url=f"http://127.0.0.1:{relay.server_port}/v1",
        api_key=os.environ[f"{provider.upper()}_API_KEY"],
        **options,
    )


def _agent(llm: Any, ran: list[str], **options: Any) -> Any:
    import fastaiagent as fa

    def stock(item: str = "everything") -> str:
        """How many of an item are in stock."""
        ran.append(item)
        return "7 in stock"

    return fa.Agent(
        name="sdk-stream-error",
        system_prompt="Use the stock tool with the item asked for, then answer in one sentence.",
        tools=[fa.FunctionTool(name="stock", fn=stock)],
        llm=llm,
        **options,
    )


@pytest.mark.parametrize("provider", MODELS)
def test_a_reply_that_fails_halfway_fails_the_run(provider: str, relay: Any) -> None:
    from fastaiagent._internal.errors import LLMProviderError
    from fastaiagent.agent.memory import AgentMemory
    from fastaiagent.trace import TraceStore

    # The first reply asks for the tool, the second is the answer.
    ran: list[str] = []
    relay.cuts = ["tool"]
    with pytest.raises(LLMProviderError, match="stream error") as caught:
        _agent(_llm(relay, provider), ran).stream(QUESTION)
    assert caught.value.status_code == (529 if provider == "anthropic" else 500)
    assert (relay.calls, ran) == (1, []), "a tool call cut off halfway must not run"

    import fastaiagent as fa

    memory = AgentMemory()
    teller = fa.Agent(name="sdk-stream-error", llm=_llm(relay, provider), memory=memory)
    relay.cuts = ["text"]
    with pytest.raises(LLMProviderError, match="stream error"):
        teller.stream("Count from 1 to 30 in words.")
    assert memory.get_context() == []
    summaries = TraceStore().list_traces(last_hours=None)
    assert [s.status for s in summaries] == ["ERROR", "ERROR"]


@pytest.mark.parametrize("how", ["max_retries", "fallbacks"])
@pytest.mark.parametrize("provider", MODELS)
def test_another_try_gives_the_whole_answer(provider: str, how: str, relay: Any) -> None:
    ran: list[str] = []
    relay.cuts = ["start"]
    option: Any = 1 if how == "max_retries" else [_llm(relay, provider)]
    result = _agent(_llm(relay, provider, **{how: option}), ran).stream(QUESTION)
    assert "7" in result.output or "seven" in result.output.lower()
    assert relay.calls == 3 and len(ran) == 1 and "lamp" in ran[0].lower()
    assert result.cost_known and result.cost > 0


@pytest.mark.skipif(not os.environ.get("GROQ_API_KEY"), reason="GROQ_API_KEY not set")
def test_groqs_own_error_is_raised(project_local_db: Path) -> None:
    """CI has no Groq key. ``run()`` always raised this one; ``stream()`` said "completed"."""
    import fastaiagent as fa
    from fastaiagent._internal.errors import LLMProviderError

    ran: list[str] = []
    llm = fa.LLMClient(provider="groq", model="openai/gpt-oss-120b", max_retries=2)
    agent = _agent(llm, ran, config=fa.AgentConfig(tool_choice="none"))
    for _ in range(3):
        try:
            result = agent.stream(QUESTION)
        except LLMProviderError as error:
            assert (error.status_code, error.provider_code) == (400, "tool_use_failed")
            assert "stream error" in str(error) and ran == []
            return
        assert result.output, "completed, and without an answer"
    pytest.skip("the model did not call the tool in three tries, so Groq sent no error")


@pytest.mark.parametrize("provider", MODELS)
def test_the_plane_stores_the_run_as_failed(provider: str, relay: Any) -> None:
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
    relay.cuts = ["tool"]
    with pytest.raises(LLMProviderError):
        _agent(_llm(relay, provider), []).stream(QUESTION)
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
    said = "Overloaded" if provider == "anthropic" else "Try later"
    assert there["status"] in ("error", "failed") and said in json.dumps(there["error"])
