"""Live gate for the 1.115.0 ``TraceData.publish()`` fix: content held back stays held back.

``publish()`` sent the full stored trace with ``FASTAIAGENT_TRACE_PAYLOADS=0`` or a
redaction policy set. Real models; the first test reads what is sent at a local HTTP
server, the second reads the trace back from a real plane through its API (its content
columns are encrypted, so a database search finds nothing either way). Each has a case
with content on, which must find the text: without it a check that cannot see the
content would pass.
"""

from __future__ import annotations

import json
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

CARD = "4111 1111 1111 1111"  # the public test number
RULE = "INTERNAL-RULE-7"

#: setting -> (card number may leave, system prompt may leave)
SETTINGS = {
    "content-on": (True, True),
    "content-off": (False, False),
    "masking": (False, True),
}


@pytest.fixture(autouse=True)
def _private_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel
    from fastaiagent.trace.redaction import set_redaction_policy

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.delenv("FASTAIAGENT_TRACE_PAYLOADS", raising=False)
    fa.disconnect()
    reset_config()
    otel.reset()
    yield
    set_redaction_policy(None)
    fa.disconnect()
    otel.reset()
    reset_config()


def _run_offline(provider: tuple[str, str]) -> str:
    """A real run made before connecting: what ``publish()`` is for."""
    from fastaiagent import Agent, LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        llm = LLMClient(provider=vendor, model=model)
    else:
        llm = LLMClient(provider=vendor, model=model, reasoning="none")
    agent = Agent(name="sdk-publish-check", system_prompt=f"{RULE}: answer in one word.", llm=llm)
    return str(agent.run(f"My test card is {CARD}. Say ok.").trace_id)


def _apply(setting: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastaiagent.trace.redaction import RedactionPolicy, set_redaction_policy

    if setting == "content-off":
        monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
    if setting == "masking":
        set_redaction_policy(RedactionPolicy(patterns=(CARD,)))


@pytest.mark.parametrize("setting", list(SETTINGS))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_publish_holds_back_what_you_switched_off(
    provider: tuple[str, str],
    setting: str,
    capture_server: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_env()
    import fastaiagent as fa
    from fastaiagent.trace import TraceStore

    trace_id = _run_offline(provider)
    _apply(setting, monkeypatch)
    fa.connect(api_key="k", target=capture_server.url, project="p", auto_register=False)
    TraceStore().get_trace(trace_id).publish()

    spans = [s for r in capture_server.ingest_requests for s in r["body"]["spans"]]
    sent = json.dumps(spans)
    assert (CARD in sent, RULE in sent) == SETTINGS[setting]
    llm = next(s for s in spans if s["name"].startswith("llm."))
    assert llm["attributes"]["gen_ai.usage.input_tokens"] > 0  # structure still goes


@pytest.mark.parametrize("setting", list(SETTINGS))
def test_the_plane_never_gets_what_you_switched_off(
    setting: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent.trace import TraceStore

    target = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    key = os.environ["FASTAIAGENT_API_KEY"]
    trace_id = _run_offline(OPENAI)
    _apply(setting, monkeypatch)
    fa.connect(api_key=key, target=target)
    TraceStore().get_trace(trace_id).publish()

    deadline = time.time() + 20
    while True:
        answer = httpx.get(
            f"{target}/public/v1/traces/{trace_id}", headers={"X-API-Key": key}, timeout=10
        )
        if answer.status_code == 200 or time.time() > deadline:
            break
        time.sleep(0.5)
    assert answer.status_code == 200, answer.text[:300]
    assert len(answer.json()["spans"]) == 2
    assert (CARD in answer.text, RULE in answer.text) == SETTINGS[setting]
