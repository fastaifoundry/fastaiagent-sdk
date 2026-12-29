"""``TraceData.publish()`` sends what the automatic export sends (1.115.0).

It posted the stored spans as they were, so ``FASTAIAGENT_TRACE_PAYLOADS=0`` and an
installed redaction policy held content back on the automatic path and not on this one.

The first test compares the two paths as they arrive at a real local HTTP server, so a
filter added to one of them alone fails it. Real agents, spans and exporter; the model
is the SDK's offline ``FunctionModel``. On real models and a real plane:
``tests/e2e/test_publish_privacy_live.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent import Agent, FunctionTool
from fastaiagent._internal.config import reset_config
from fastaiagent.client import _connection
from fastaiagent.testing import FunctionModel
from fastaiagent.trace import TraceStore
from fastaiagent.trace.otel import reset as reset_tracer
from fastaiagent.trace.redaction import RedactionPolicy, set_redaction_policy
from fastaiagent.trace.storage import SpanData, TraceData

CARD = "4111 1111 1111 1111"
PROMPT = "INTERNAL-RULE-7: be brief."


@pytest.fixture(autouse=True)
def _private_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_PAYLOADS", raising=False)
    # The background export sends only when a test flushes it, never on its timer.
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "600000")
    reset_config()
    reset_tracer()
    yield
    set_redaction_policy(None)
    fa.disconnect()
    reset_tracer()
    reset_config()


def _agent(*, tool_fails: bool = False) -> Agent:
    """Its content goes through every channel: prompt, input, tool arguments and result, output."""

    def look_up(card: str) -> str:
        """Look a card up."""
        if tool_fails:
            raise ValueError(f"no such card {card}")
        return f"card {card} is active"

    turns = {"n": 0}

    def reply(_messages: Any) -> Any:
        turns["n"] += 1
        call = [{"name": "look_up", "arguments": {"card": CARD}}]
        return ("", call) if turns["n"] == 1 else f"done with {CARD}"

    return Agent(
        name="support",
        system_prompt=PROMPT,
        llm=FunctionModel(reply),
        tools=[FunctionTool(name="look_up", fn=look_up)],
    )


def _broken() -> Agent:
    """The content is in the exception a span event records."""

    def reply(_messages: Any) -> Any:
        raise RuntimeError(f"provider refused: {CARD}")

    return Agent(name="support", system_prompt=PROMPT, llm=FunctionModel(reply))


RUNS = {"ok": _agent, "tool-fails": lambda: _agent(tool_fails=True), "run-fails": _broken}


def _run(kind: str) -> str:
    try:
        RUNS[kind]().run(f"My card is {CARD}")
    except RuntimeError:
        assert kind == "run-fails"
    (trace,) = TraceStore().list_traces()
    return trace.trace_id


def _sent(server: Any) -> dict[str, Any]:
    return {s["span_id"]: s for r in server.ingest_requests for s in r["body"]["spans"]}


@pytest.mark.parametrize("masking", [False, True], ids=["no-policy", "masking"])
@pytest.mark.parametrize("payloads", ["1", "0"], ids=["payloads-on", "payloads-off"])
@pytest.mark.parametrize("kind", list(RUNS))
def test_publish_sends_what_the_automatic_export_sends(
    kind: str,
    payloads: str,
    masking: bool,
    capture_server: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    trace_id = _run(kind)
    # Set after the run, so local.db holds the full content and only sending can filter it.
    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", payloads)
    if masking:
        set_redaction_policy(RedactionPolicy(patterns=(CARD,)))
    _connection._platform_processor.force_flush()
    automatic = _sent(capture_server)
    capture_server.requests.clear()

    trace = TraceStore().get_trace(trace_id)
    trace.publish()
    published = _sent(capture_server)

    assert len(published) == len(trace.spans) >= 1
    assert published == automatic
    assert (CARD in json.dumps(published)) is (payloads == "1" and not masking)
    assert (PROMPT in json.dumps(published)) is (payloads == "1")
    assert CARD in json.dumps([s.model_dump() for s in TraceStore().get_trace(trace_id).spans])


def test_a_trace_made_offline_is_filtered_when_published(
    capture_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason ``publish()`` exists: the run is older than the connection."""
    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
    trace_id = _run("ok")
    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    TraceStore().get_trace(trace_id).publish()

    sent = _sent(capture_server)
    assert CARD not in json.dumps(sent) and PROMPT not in json.dumps(sent)
    root = next(s for s in sent.values() if s["parent_span_id"] is None)
    assert root["name"] == "agent.support"
    assert root["attributes"]["agent.name"] == "support"  # structure still goes


def test_a_key_in_an_old_error_is_not_published(capture_server: Any) -> None:
    """Rows stored before 1.89.0 were not scrubbed when written."""
    key = "sk-proj-" + "a1B2c3D4" * 5
    event = {"name": "exception", "attributes": {"exception.message": f"bad key {key}"}}
    trace = TraceData(
        trace_id="t1",
        spans=[SpanData(span_id="s1", trace_id="t1", name="llm.openai", events=[event])],
    )
    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    trace.publish()
    sent = json.dumps(_sent(capture_server))
    assert "bad key" in sent
    assert key not in sent


def test_the_documented_backfill_loop_leaves_replays_out() -> None:
    from fastaiagent.trace.provenance import provenance_scope

    _agent().run("hi")
    with provenance_scope("replay"):
        _agent().run("hi")
    store = TraceStore()
    assert len(store.list_traces(limit=100)) == 2
    assert len(store.list_traces(limit=100, exclude_sources=True)) == 1
