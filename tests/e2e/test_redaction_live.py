"""Live gate for the 1.115.0 fix: a ``RedactionPolicy`` masks every place it promises to.

Real models, a real plane read back, and the real Local UI app. A direct call is traced by
OpenInference; Claude is called through Anthropic's OpenAI-compatible endpoint, so the same
library traces both. Every field, mode and way out: ``tests/test_redaction_coverage.py``.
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
CARD = "4111-1111-1111-4242"  # a test number
PATTERN = r"\b\d{4}-\d{4}-\d{4}-\d{4}\b"


@pytest.fixture(autouse=True)
def local_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel, set_redaction_policy

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield path
    set_redaction_policy(None)
    fa.disconnect()
    reset_config()
    otel.reset()


def _policy(mode: str) -> None:
    from fastaiagent.trace import RedactionPolicy, set_redaction_policy

    set_redaction_policy(
        RedactionPolicy(patterns=(PATTERN,), replacement="[CARD]", mode=mode)  # type: ignore[arg-type]
    )


def _llm(provider: tuple[str, str]) -> Any:
    import fastaiagent as fa

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        return fa.LLMClient(provider=vendor, model=model)
    return fa.LLMClient(provider=vendor, model=model, reasoning="none")


def _direct_call(provider: tuple[str, str]) -> None:
    """A call without our agent, traced by a third-party library."""
    import openai
    from openinference.instrumentation.openai import OpenAIInstrumentor

    import fastaiagent as fa

    vendor, model = provider
    client = openai.OpenAI()
    if vendor == "anthropic":
        require_anthropic()
        key = os.environ["ANTHROPIC_API_KEY"]
        client = openai.OpenAI(base_url="https://api.anthropic.com/v1/", api_key=key)
    fa.enable_otel_capture()
    instrumentor = OpenAIInstrumentor()
    instrumentor.instrument(tracer_provider=fa.trace.otel.get_tracer_provider())
    try:
        text = f"Repeat this test number exactly: {CARD}"
        answer = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": text}], max_completion_tokens=2000
        )
    finally:
        instrumentor.uninstrument()
        fa.disable_otel_capture()
    assert answer.choices[0].message.content


def _failing_checkout(provider: tuple[str, str]) -> None:
    """An agent runs, then the code around it fails with the card in the error."""
    import fastaiagent as fa
    from fastaiagent.trace import trace_context

    agent = fa.Agent(name="sdk-redaction", system_prompt="Answer in one word.", llm=_llm(provider))
    with pytest.raises(ValueError), trace_context("checkout"):
        assert agent.run(f"My card is {CARD}. Say ok.").output
        raise ValueError(f"card {CARD} was declined")


def _spans(db_path: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(db_path) as db:
        return db.execute("SELECT trace_id, attributes, events FROM spans").fetchall()


def _on_the_plane(trace_id: str) -> str:
    url = f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/traces/{trace_id}"
    for _ in range(12):
        answer = httpx.get(
            url, headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]}, timeout=20
        )
        if answer.status_code != 429:  # the key's rate limit
            break
        time.sleep(1.5)
    assert answer.status_code == 200
    return answer.text


def _ui(db_path: Path, trace_id: str, *, mask: bool) -> str:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    client = TestClient(build_app(db_path=str(db_path), no_auth=True))
    suffix = "?redact=true" if mask else ""
    pages = [client.get(f"/api/traces/{trace_id}{part}{suffix}") for part in ("", "/spans")]
    assert [p.status_code for p in pages] == [200, 200]
    return "".join(p.text for p in pages)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("record", [_direct_call, _failing_checkout], ids=["direct-call", "error"])
def test_masked_in_every_copy(provider: tuple[str, str], record: Any, local_db: Path) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent.trace import add_exporter

    pytest.importorskip("openinference.instrumentation.openai")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    _policy("capture")
    memory = InMemorySpanExporter()
    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        auto_register=False,
    )
    add_exporter(memory)
    record(provider)
    fa.trace.otel.get_tracer_provider().force_flush()
    fa.disconnect()

    rows = _spans(local_db)
    exported = json.dumps(
        [
            [dict(s.attributes or {}), [dict(e.attributes or {}) for e in s.events], str(s.status)]
            for s in memory.get_finished_spans()
        ],
        default=str,
    )
    copies = {"local.db": json.dumps(rows), "exporter": exported}
    copies["plane"] = _on_the_plane(rows[0][0])
    for name, copy in copies.items():
        assert CARD not in copy, name
        assert "[CARD]" in copy, f"{name}: masked, not dropped"


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("record", [_direct_call, _failing_checkout], ids=["direct-call", "error"])
def test_mask_secrets_in_the_local_ui(
    provider: tuple[str, str], record: Any, local_db: Path
) -> None:
    pytest.importorskip("openinference.instrumentation.openai")
    _policy("read")
    record(provider)
    trace_id = _spans(local_db)[0][0]

    assert CARD in _ui(local_db, trace_id, mask=False)
    masked = _ui(local_db, trace_id, mask=True)
    assert CARD not in masked
    assert "[CARD]" in masked


@pytest.mark.parametrize("provider", PROVIDERS)
def test_mask_secrets_on_the_guardrail_page(provider: tuple[str, str], local_db: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import fastaiagent as fa
    from fastaiagent.guardrail import Guardrail, GuardrailResult
    from fastaiagent.ui.server import build_app

    def no_cards(text: str) -> GuardrailResult:
        return GuardrailResult(passed=CARD not in text, message=f"the reply quotes {CARD}")

    _policy("read")
    agent = fa.Agent(
        name="sdk-redaction",
        system_prompt="Repeat the number you are given, exactly.",
        llm=_llm(provider),
        guardrails=[Guardrail(name="no-cards", position="output", fn=no_cards)],
    )
    with pytest.raises(fa.GuardrailBlockedError):
        agent.run(f"Test number: {CARD}")
    with sqlite3.connect(local_db) as db:
        (event_id,) = db.execute("SELECT event_id FROM guardrail_events").fetchone()
    client = TestClient(build_app(db_path=str(local_db), no_auth=True))

    assert CARD in client.get(f"/api/guardrail-events/{event_id}").text
    masked = client.get(f"/api/guardrail-events/{event_id}?redact=true").text
    assert CARD not in masked
    assert "[CARD]" in masked
