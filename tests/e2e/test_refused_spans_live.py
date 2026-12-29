"""Live gate for the 1.115.0 queue fix: one bad span no longer stops all later traces.

Real models. The first test reads what is sent at a local HTTP server, so it runs
without a plane; the others read the traces back from a real plane through its API.
Offline cases, and what must *not* be set aside: ``tests/test_refused_spans.py``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

OPENAI = ("openai", "gpt-5.4-mini")
ANTHROPIC = ("anthropic", "claude-haiku-5-5")
PROVIDERS = [pytest.param(OPENAI, id="openai"), pytest.param(ANTHROPIC, id="anthropic")]

#: The plane refuses a request body over 50 MB (``max_request_body_mb``).
MB = 1024 * 1024


@pytest.fixture(autouse=True)
def _private_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.delenv("FASTAIAGENT_TRACE_PAYLOADS", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield
    fa.disconnect()
    otel.reset()
    reset_config()


def _agent(provider: tuple[str, str], name: str, **kwargs: Any) -> Any:
    from fastaiagent import Agent, LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        llm = LLMClient(provider=vendor, model=model)
    else:
        llm = LLMClient(provider=vendor, model=model, reasoning="none")
    kwargs.setdefault("system_prompt", "Answer in one word.")
    return Agent(name=f"sdk-refused-{name}", llm=llm, **kwargs)


def _cut_comment(provider: tuple[str, str]) -> None:
    """A tool returns text another system cut in the middle of an emoji."""
    from fastaiagent import FunctionTool

    def fetch_comment(comment_id: int) -> str:
        """Fetch a customer comment."""
        return str(json.loads('"Great service \\ud83d"'))

    agent = _agent(
        provider,
        "comment",
        system_prompt="Call fetch_comment, then say in one word if the comment is positive.",
        tools=[FunctionTool(name="fetch_comment", fn=fetch_comment)],
    )
    # The run itself fails on such text today: the model request cannot carry it either.
    with contextlib.suppress(UnicodeEncodeError):
        agent.run("Check comment 7.")


def _nan_tag(provider: tuple[str, str]) -> None:
    _agent(provider, "scored").run("Say ok.", metadata={"score": float("nan")})


CAUSES = {"half-an-emoji": (_cut_comment, "\ufffd"), "nan": (_nan_tag, "NaN")}


def _flush() -> None:
    from fastaiagent.client import _connection

    _connection._platform_processor.force_flush(60_000)


@pytest.mark.parametrize("cause", list(CAUSES))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_span_json_cannot_carry_does_not_stop_the_next_run(
    provider: tuple[str, str], cause: str, capture_server: Any
) -> None:
    require_env()
    import fastaiagent as fa

    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    bad_run, replaced_by = CAUSES[cause]
    bad_run(provider)
    later = _agent(provider, "later").run("Say ok.")
    _flush()

    spans = [s for r in capture_server.ingest_requests for s in r["body"]["spans"]]
    assert later.trace_id in {s["trace_id"] for s in spans}
    odd = [s for s in spans if s["trace_id"] != later.trace_id]
    assert replaced_by in json.dumps(odd, ensure_ascii=False)


def _connect() -> tuple[str, dict[str, str]]:
    require_env()
    require_platform()
    import fastaiagent as fa

    target = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    key = os.environ["FASTAIAGENT_API_KEY"]
    fa.connect(api_key=key, target=target)
    return target, {"X-API-Key": key}


def _on_plane(target: str, headers: dict[str, str], trace_id: str) -> bool:
    deadline = time.time() + 15
    while True:
        answer = httpx.get(f"{target}/public/v1/traces/{trace_id}", headers=headers, timeout=30)
        if answer.status_code == 200:
            return True
        if time.time() > deadline:
            return False
        time.sleep(0.5)


def _waiting() -> int:
    from fastaiagent.trace import TraceStore

    return TraceStore().count_unsynced()


@pytest.mark.parametrize("cause", list(CAUSES))
def test_the_plane_gets_both_runs(cause: str) -> None:
    from fastaiagent.trace import TraceStore

    target, headers = _connect()
    CAUSES[cause][0](OPENAI)
    later = _agent(OPENAI, "later").run("Say ok.")
    _flush()
    assert _waiting() == 0
    traces = {t.trace_id for t in TraceStore().list_traces()}
    assert len(traces) == 2 and later.trace_id in traces
    assert all(_on_plane(target, headers, t) for t in traces)


def _plain_span(name: str, size: int) -> str:
    from fastaiagent.trace import trace_context

    with trace_context(name) as span:
        span.set_attribute("tool.result", "x" * size)
        return format(span.get_span_context().trace_id, "032x")


def test_the_plane_gets_a_backlog_that_is_too_big_for_one_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fastaiagent.client import _connection

    target, headers = _connect()
    monkeypatch.setattr(_connection, "target", "http://127.0.0.1:9")  # an outage
    during = _agent(OPENAI, "during").run("Say ok.")
    backlog = [_plain_span("sdk-refused-backlog", 6 * MB) for _ in range(10)]
    _flush()
    assert _waiting() == 12

    monkeypatch.setattr(_connection, "target", target)  # and it is over
    with caplog.at_level(logging.WARNING, logger="fastaiagent.trace.platform_export"):
        later = _agent(OPENAI, "later").run("Say ok.")
        _flush()
    assert _waiting() == 0
    assert "The plane refused" not in caplog.text
    for trace_id in (during.trace_id, later.trace_id, backlog[0], backlog[-1]):
        assert _on_plane(target, headers, trace_id)


def test_the_plane_gets_everything_but_the_span_it_refuses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastaiagent.trace import TraceStore

    target, headers = _connect()
    with caplog.at_level(logging.WARNING, logger="fastaiagent.trace.platform_export"):
        too_big = _plain_span("sdk-refused-too-big", 51 * MB)
        later = _agent(OPENAI, "later").run("Say ok.")
        _flush()
    assert _waiting() == 0
    assert _on_plane(target, headers, later.trace_id)
    answer = httpx.get(f"{target}/public/v1/traces/{too_big}", headers=headers, timeout=30)
    assert answer.status_code == 404
    assert "They will not be sent again" in caplog.text and too_big in caplog.text
    assert len(TraceStore().get_trace(too_big).spans) == 1  # still here
