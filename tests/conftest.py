"""Shared test fixtures for the FastAIAgent SDK test suite."""

from __future__ import annotations

import gc
import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from fastaiagent.llm.client import LLMClient, LLMResponse
from fastaiagent.llm.message import ToolCall


@pytest.fixture
def temp_dir(tmp_path: Path) -> Path:
    """Provide a temporary directory for test data."""
    return tmp_path


class _CapturedRequest(dict):  # type: ignore[type-arg]
    """One request the server received.

    A plain ``dict`` of ``method``, ``path``, ``headers`` and ``body`` (the parsed JSON, or
    ``None``), so it can be ``json.dumps``-ed, as several tests do. ``.raw`` holds the bytes as
    sent — a multipart upload is not JSON — and is an attribute, not a key, for that reason.
    """

    raw: bytes = b""


class CaptureServer:
    """A real localhost HTTP server that records requests and returns
    programmable status codes.

    Used to exercise :class:`fastaiagent.trace.platform_export.PlatformSpanExporter`
    against a real socket with real ``httpx`` — **no mocking**. Status codes are
    served from a queue (one per request); when the queue drains it returns 200,
    so a default server is a happy-path platform. ``set_status_sequence([...])``
    scripts transient failures (e.g. ``[500, 500, 200]`` to drive a retry).

    ``set_response_sequence([...])`` (1.89.0) scripts whole responses — status,
    body and content type — so the same real socket can stand in for an LLM
    provider: an error body that echoes a key, or an SSE stream
    (``content_type="text/event-stream"`` with ``data: ...`` lines). Scripted
    responses are served before any scripted status codes.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._status_codes: list[int] = []
        self._responses: list[tuple[int, bytes, str, dict[str, str]]] = []
        self._lock = threading.Lock()
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        #: Seconds each request is held before it is answered — widens a race
        #: window so a concurrency test reproduces every time.
        self.delay = 0.0

    def set_status_sequence(self, codes: list[int]) -> None:
        with self._lock:
            self._status_codes = list(codes)

    def set_response_sequence(self, responses: list[tuple[Any, ...]]) -> None:
        """Serve these ``(status, body[, content_type[, headers]])`` responses in order.

        A ``dict``/``list`` body is sent as JSON; ``str``/``bytes`` as given.
        The content type defaults to ``application/json``. ``headers`` (1.91.0)
        adds response headers — a ``Retry-After`` on a 429, say.
        """
        scripted: list[tuple[int, bytes, str, dict[str, str]]] = []
        for entry in responses:
            status, body = entry[0], entry[1]
            content_type = entry[2] if len(entry) > 2 else "application/json"
            headers = dict(entry[3]) if len(entry) > 3 else {}
            if isinstance(body, (dict, list)):
                raw = json.dumps(body).encode()
            elif isinstance(body, str):
                raw = body.encode()
            else:
                raw = bytes(body)
            scripted.append((status, raw, content_type, headers))
        with self._lock:
            self._responses = scripted

    def _next_response(self) -> tuple[int, bytes, str, dict[str, str]]:
        with self._lock:
            if self._responses:
                return self._responses.pop(0)
            code = self._status_codes.pop(0) if self._status_codes else 200
        payload = b'{"ingested": 0}' if 200 <= code < 300 else b'{"error": "scripted failure"}'
        return code, payload, "application/json", {}

    def _next_status(self) -> int:
        with self._lock:
            return self._status_codes.pop(0) if self._status_codes else 200

    @property
    def ingest_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"].endswith("/traces/ingest")]

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> CaptureServer:
        capture = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence stderr noise
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except Exception:
                    body = None
                entry = _CapturedRequest(
                    method=self.command, path=self.path, headers=dict(self.headers), body=body
                )
                entry.raw = raw
                with capture._lock:
                    capture.requests.append(entry)
                if capture.delay:
                    time.sleep(capture.delay)
                code, payload, content_type, extra_headers = capture._next_response()
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                for name, value in extra_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            # BaseHTTPRequestHandler dispatches by exact method name — these
            # must stay do_POST/do_GET (N815 mixedCase is unavoidable here).
            do_POST = _handle  # noqa: N815
            do_GET = _handle  # noqa: N815 — also answers /auth/check if a test connects
            do_PATCH = _handle  # noqa: N815
            do_DELETE = _handle  # noqa: N815

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _close_forgotten_databases() -> Iterator[None]:
    """The suite ran out of open files on macOS. Each test has its own ``local.db``: the
    guardrail event writer keeps one open per path, and Python closes a SQLite connection
    that nobody closed only when its garbage collector runs."""
    yield
    if os.path.isdir("/dev/fd") and len(os.listdir("/dev/fd")) > 128:
        from fastaiagent.ui import events

        events._reset_writers()
        gc.collect()


@pytest.fixture(autouse=True)
def _allow_testserver_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the UI's N16 Host-allowlist accept Starlette's ``TestClient`` default
    ``Host: testserver``. Real deployments never set this, so production stays
    restricted to loopback hosts."""
    existing = os.environ.get("FASTAIAGENT_UI_ALLOWED_HOSTS", "")
    value = f"{existing},testserver" if existing else "testserver"
    monkeypatch.setenv("FASTAIAGENT_UI_ALLOWED_HOSTS", value)


@pytest.fixture
def capture_server() -> Any:
    """A started :class:`CaptureServer`, stopped on teardown."""
    server = CaptureServer().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def official_mcp_server() -> Any:
    """A real MCP server (official ``mcp`` library, streamable HTTP); see
    ``tests/_mcp_servers.py``."""
    pytest.importorskip("mcp")
    from tests._mcp_servers import OfficialMCPServer

    with OfficialMCPServer() as server:
        yield server


@pytest.fixture
def isolated_local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Point all local storage at a fresh per-test SQLite file + a fixed project.

    Sets ``FASTAIAGENT_LOCAL_DB`` to a temp file, clears the cached config, and
    pins ``project_id`` so seeded rows and the exporter's drain filter agree.
    """
    from fastaiagent._internal import instance as _instance
    from fastaiagent._internal import project as _project
    from fastaiagent._internal.config import reset_config

    db_path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    reset_config()
    _project.set_project_id("test-proj")
    _instance.reset_for_testing()  # drop any cached instance_id from a prior temp DB
    try:
        yield db_path
    finally:
        _instance.reset_for_testing()
        _project.reset_for_testing()
        reset_config()


@pytest.fixture
def project_local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """``isolated_local_db``, but inside a ``.fastaiagent`` folder, with tracing
    writing to it.

    The Local UI finds a project's datasets beside its db only when the db sits
    in ``.fastaiagent``; anywhere else it falls back to the working directory.
    A test that drives the UI's dataset routes over real traces needs both.
    """
    from fastaiagent._internal import instance as _instance
    from fastaiagent._internal import project as _project
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    db_path = tmp_path / ".fastaiagent" / "local.db"
    db_path.parent.mkdir()
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db_path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_ENABLED", raising=False)
    reset_config()
    _project.set_project_id("test-proj")
    _instance.reset_for_testing()
    otel.reset()
    try:
        yield db_path
    finally:
        otel.reset()
        _instance.reset_for_testing()
        _project.reset_for_testing()
        reset_config()


@pytest.fixture
def trace_export_on() -> Any:
    """Put the process in the state ``connect()`` leaves it in with trace export on.

    Since 1.95.0 a span is queued for the plane (``synced=0``) only then. The
    exporter's processor is real but not attached to a provider, so nothing
    drains mid-test and a test reads exactly what was written.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from fastaiagent.client import _connection
    from fastaiagent.trace.platform_export import PlatformSpanExporter

    saved = (_connection.api_key, _connection._platform_processor)
    processor = BatchSpanProcessor(PlatformSpanExporter())
    _connection.api_key = "fa_k_test"
    _connection._platform_processor = processor
    try:
        yield
    finally:
        _connection.api_key, _connection._platform_processor = saved
        processor.shutdown()


class MockLLMClient(LLMClient):
    """A mock LLM client that returns predefined responses."""

    def __init__(self, responses: list[LLMResponse] | None = None):
        super().__init__(provider="mock", model="mock-model")
        self._responses = responses or [
            LLMResponse(content="Hello! How can I help?", finish_reason="stop")
        ]
        self._call_count = 0
        self._calls: list[dict] = []

    async def acomplete(self, messages, tools=None, **kwargs):
        self._calls.append({"messages": messages, "tools": tools, "kwargs": kwargs})
        if self._call_count < len(self._responses):
            response = self._responses[self._call_count]
        else:
            response = self._responses[-1]
        self._call_count += 1
        return response

    async def astream(self, messages, tools=None, **kwargs):
        """Yield stream events from the next canned response.

        Not a real token stream — we emit the full text as a single
        ``TextDelta`` plus any tool calls as paired ``ToolCallStart``/
        ``ToolCallEnd``. Good enough to exercise
        :class:`fastaiagent.agent.Swarm.astream`, middleware on the stream
        path, and anything else that consumes stream events.
        """
        from fastaiagent.llm.stream import (
            StreamDone,
            TextDelta,
            ToolCallEnd,
            ToolCallStart,
            Usage,
        )

        self._calls.append({"messages": messages, "tools": tools, "kwargs": kwargs})
        if self._call_count < len(self._responses):
            response = self._responses[self._call_count]
        else:
            response = self._responses[-1]
        self._call_count += 1

        if response.content:
            yield TextDelta(text=response.content)
        for tc in response.tool_calls:
            yield ToolCallStart(call_id=tc.id, tool_name=tc.name)
            yield ToolCallEnd(call_id=tc.id, tool_name=tc.name, arguments=dict(tc.arguments))
        usage = response.usage or {}
        yield Usage(
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
        )
        yield StreamDone()


@pytest.fixture
def mock_llm() -> MockLLMClient:
    """A mock LLM that returns a simple text response."""
    return MockLLMClient()


@pytest.fixture
def mock_llm_with_tools() -> MockLLMClient:
    """A mock LLM that makes one tool call then returns a final answer."""
    return MockLLMClient(
        responses=[
            LLMResponse(
                content=None,
                tool_calls=[ToolCall(id="call_1", name="search", arguments={"query": "test"})],
                finish_reason="tool_calls",
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            ),
            LLMResponse(
                content="Based on the search results, here is the answer.",
                finish_reason="stop",
                usage={"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            ),
        ]
    )


@pytest.fixture
def recording_middleware():
    """Factory for a middleware that records every hook invocation.

    Returns a ``(middleware, records)`` tuple. ``records`` is a dict with
    keys ``before_model``, ``after_model``, ``wrap_tool`` each mapping to
    a list of capture dicts. Tests assert on these to verify ordering and
    hook semantics.
    """
    from fastaiagent.agent.middleware import AgentMiddleware

    def _factory(name: str = "rec"):
        records: dict = {"before_model": [], "after_model": [], "wrap_tool": []}

        class _Recording(AgentMiddleware):
            def __init__(self) -> None:
                self.name = name

            async def before_model(self, ctx, messages):
                records["before_model"].append(
                    {
                        "name": self.name,
                        "turn": ctx.turn,
                        "agent_name": ctx.agent_name,
                        "message_count": len(messages),
                    }
                )
                return messages

            async def after_model(self, ctx, response):
                records["after_model"].append(
                    {
                        "name": self.name,
                        "turn": ctx.turn,
                        "content": response.content,
                    }
                )
                return response

            async def wrap_tool(self, ctx, tool, args, call_next):
                records["wrap_tool"].append(
                    {
                        "name": self.name,
                        "phase": "enter",
                        "tool": tool.name,
                        "tool_call_index": ctx.tool_call_index,
                    }
                )
                result = await call_next(tool, args)
                records["wrap_tool"].append(
                    {
                        "name": self.name,
                        "phase": "exit",
                        "tool": tool.name,
                    }
                )
                return result

        return _Recording(), records

    return _factory


@pytest.fixture
def noop_middleware():
    """A canonical no-op middleware — byte-for-byte identity on every hook."""
    from fastaiagent.agent.middleware import AgentMiddleware

    class _NoOp(AgentMiddleware):
        name = "noop"

    return _NoOp()


@pytest.fixture
def decisions_stub(monkeypatch: pytest.MonkeyPatch):
    """An in-process ``POST /v1/decisions`` stand-in (``tests/_decisions_stub.py``).

    Sets ``OPENAI_API_KEY`` to the stub key: a guardrail or decision config
    carries no credential since 1.89.0, so the key comes from the environment.
    """
    from tests._decisions_stub import STUB_KEY, started_stub

    monkeypatch.setenv("OPENAI_API_KEY", STUB_KEY)
    yield from started_stub()
