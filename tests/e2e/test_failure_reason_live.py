"""Live gate for the 1.115.0 fix: a failed step keeps its reason when only its status has it.

Real models, a real plane read back, and the real Local UI app. The OpenAI Agents SDK, whose
OpenInference tracer writes only the status text, is where users meet it; its test needs
``openai-agents`` and ``openinference-instrumentation-openai-agents``, which are not in the
``dev`` extra. Every other case: ``tests/test_failure_reason.py``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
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
REASON = "otel.status_description"


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    fa.disconnect()
    reset_config()
    otel.reset()


def _connect() -> None:
    import fastaiagent as fa

    key, target = os.environ["FASTAIAGENT_API_KEY"], os.environ["FASTAIAGENT_TARGET"]
    fa.connect(api_key=key, target=target, auto_register=False)


def _failed(db_path: Path) -> list[tuple[str, str, dict[str, Any]]]:
    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            "SELECT trace_id, name, attributes FROM spans WHERE status = 'ERROR'"
        ).fetchall()
    return [(trace_id, name, json.loads(attributes)) for trace_id, name, attributes in rows]


def _on_the_plane(trace_id: str) -> dict[str, Any]:
    url = f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/traces/{trace_id}"
    for _ in range(12):
        answer = httpx.get(
            url, headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]}, timeout=20
        )
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    assert answer.status_code == 200
    return answer.json()


@pytest.mark.parametrize("payloads", ["1", "0"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_your_own_failed_step(
    provider: tuple[str, str], payloads: str, local_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_platform()
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from opentelemetry.trace import Status, StatusCode

    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.ui.server import build_app

    vendor, model = provider
    options: dict[str, Any] = {"reasoning": "none"}
    if vendor == "anthropic":
        require_anthropic()
        options = {}
    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", payloads)
    reset_config()
    _connect()
    agent = fa.Agent(name="sdk-reason", llm=fa.LLMClient(provider=vendor, model=model, **options))
    with fa.trace_context("charge_card") as span:
        assert agent.run("Say ok.").output
        span.set_status(Status(StatusCode.ERROR, "card service answered: declined"))
    fa.disconnect()

    ((trace_id, name, step),) = _failed(local_db)
    assert (name, step[REASON]) == ("charge_card", "card service answered: declined")
    client = TestClient(build_app(db_path=str(local_db), no_auth=True))
    assert "answered: declined" in client.get(f"/api/traces/{trace_id}/spans").text
    plane = _on_the_plane(trace_id)
    assert plane["status"] == "failed"
    assert ("answered: declined" in json.dumps(plane)) is (payloads == "1")


def test_the_openai_agents_sdk(local_db: Path) -> None:
    require_platform()
    agents = pytest.importorskip("agents", reason="openai-agents is not installed")
    tracer = pytest.importorskip(
        "openinference.instrumentation.openai_agents",
        reason="openinference-instrumentation-openai-agents is not installed",
    )
    import fastaiagent as fa

    # With its default error handler that SDK writes "Error details are redacted" itself.
    @agents.function_tool(failure_error_function=lambda ctx, error: "The lookup failed.")
    def lookup(order_id: str) -> str:
        """Look up an order."""
        raise RuntimeError("warehouse 7 is closed")

    _connect()
    fa.enable_otel_capture()
    instrumentor = tracer.OpenAIAgentsInstrumentor()
    instrumentor.instrument(tracer_provider=fa.trace.otel.get_tracer_provider())
    try:
        shop = agents.Agent(
            name="shop",
            instructions="Call lookup once, then answer.",
            model="gpt-5.4-mini",
            tools=[lookup],
        )
        assert agents.Runner.run_sync(shop, "Where is order 42?").final_output
        with pytest.raises(Exception, match="no-such-model"):
            agents.Runner.run_sync(agents.Agent(name="shop", model="no-such-model"), "hi")
    finally:
        instrumentor.uninstrument()
        fa.disable_otel_capture()
    fa.disconnect()

    failed = _failed(local_db)
    assert len(failed) >= 4, failed  # the tool; the reply, the agent and the run without a model
    assert all(step.get(REASON) for _, _, step in failed), failed
    tool = next((t, step) for t, name, step in failed if name == "lookup")
    assert "warehouse 7 is closed" in tool[1][REASON]
    assert any("no-such-model" in step[REASON] for _, _, step in failed)
    assert "warehouse 7 is closed" in json.dumps(_on_the_plane(tool[0]))
