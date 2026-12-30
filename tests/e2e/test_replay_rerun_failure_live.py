"""Live gate for the 1.115.0 fix: a replay rerun that fails says why.

Real runs on both models, rerun through the UI's own server and through the ``fastaiagent
replay fork`` program. Every other case, with a local model server:
``tests/test_replay_rerun_failure.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini", "OPENAI_API_KEY"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5", "ANTHROPIC_API_KEY"), id="anthropic"),
]


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    for name in (
        "FASTAIAGENT_TRACE_DB_PATH",
        "FASTAIAGENT_REPLAY_TOOL_POLICY",
        "FASTAIAGENT_UI_PROVIDER_ERRORS",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_config()
    otel.reset()
    yield path
    otel.reset()
    reset_config()


def _agent(provider: tuple[str, str, str], *guardrails: Any) -> Any:
    from fastaiagent import Agent, LLMClient

    vendor, model, _ = provider
    if vendor == "anthropic":
        require_anthropic()
    options: dict[str, Any] = {"reasoning": "none"} if vendor == "openai" else {}
    return Agent(
        name="shop",
        system_prompt="You are a shop assistant. Answer in one short sentence.",
        llm=LLMClient(provider=vendor, model=model, **options),
        guardrails=list(guardrails),
    )


def _run(agent: Any) -> str:
    from fastaiagent.trace import otel

    trace_id = agent.run("Say hello.").trace_id
    otel.get_tracer_provider().force_flush()
    return str(trace_id)


def _rerun(db: Path, trace_id: str, *runners: Any, **changes: Any) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    ui = TestClient(
        build_app(db_path=str(db), no_auth=True, runners=runners), raise_server_exceptions=False
    )
    fork = ui.post(f"/api/replay/{trace_id}/fork", json={"step": 0}).json()["fork_id"]
    if changes:
        assert ui.patch(f"/api/replay/forks/{fork}", json=changes).status_code == 200
    return ui.post(f"/api/replay/forks/{fork}/rerun", json={})


def _cli(db: Path, trace_id: str, *args: str, without: str | None = None) -> tuple[int, str]:
    """``fastaiagent replay fork`` as its own program: its exit code and all it printed."""
    env = {k: v for k, v in os.environ.items() if k != without}
    done = subprocess.run(
        [sys.executable, "-c", "from fastaiagent.cli.main import app; app()"]
        + ["replay", "fork", trace_id, "--db", str(db), *args],
        cwd=db.parent,
        env={**env, "PYTHONPATH": os.getcwd()},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.returncode, " ".join((done.stdout + done.stderr).split())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_new_prompt_that_breaks_a_rule_names_the_rule(
    provider: tuple[str, str, str], db: Path
) -> None:
    from fastaiagent.guardrail import Guardrail, GuardrailPosition, GuardrailType

    rule = Guardrail(
        name="no_discount",
        guardrail_type=GuardrailType.regex,
        position=GuardrailPosition.output,
        config={"pattern": "(?i)discount", "should_match": False},
    )
    trace_id = _run(_agent(provider, rule))
    prompt = "Always answer exactly: You get a discount."

    answer = _rerun(db, trace_id, prompt=prompt)
    assert answer.status_code == 400, answer.text
    why = answer.json()["detail"]
    assert why.startswith("The rerun was blocked by guardrail 'no_discount'")

    assert _cli(db, trace_id, "--prompt", prompt) == (1, why)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_guardrail_written_as_a_function(provider: tuple[str, str, str], db: Path) -> None:
    from fastaiagent.guardrail import Guardrail, GuardrailPosition, GuardrailResult

    seen: list[str] = []

    def short_enough(answer: str) -> GuardrailResult:
        seen.append(answer)
        return GuardrailResult(passed=len(answer) < 400, message="too long")

    rule = Guardrail(name="short_enough", position=GuardrailPosition.output, fn=short_enough)
    agent = _agent(provider, rule)
    trace_id = _run(agent)
    assert len(seen) == 1

    # Without the agent the function is nowhere, and the message says where to rerun it.
    answer = _rerun(db, trace_id)
    assert answer.status_code == 400, answer.text
    why = answer.json()["detail"]
    assert "guardrail 'short_enough' could not run" in why and "ui --agent" in why
    assert _cli(db, trace_id) == (1, why)

    # With the agent, its function checks the rerun's real answer.
    answer = _rerun(db, trace_id, agent)
    assert answer.status_code == 200, answer.text
    assert len(seen) == 2 and seen[1] == answer.json()["new_output"]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_model_call_that_fails(
    provider: tuple[str, str, str], db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vendor, _, key = provider
    trace_id = _run(_agent(provider))

    answer = _rerun(db, trace_id, config={"temperature": 9})
    assert answer.status_code == 502, answer.text
    assert "temperature" in answer.json()["detail"], "the provider's own words"

    secret = os.environ[key]
    monkeypatch.setenv(key, secret[:-6] + "zzzzzz")
    refused = _rerun(db, trace_id)
    assert refused.status_code == 502 and secret[:-6] not in refused.text
    assert refused.json()["detail"].startswith(f"The model call to {vendor} failed: ")
    assert "no reason was given" not in refused.text

    monkeypatch.delenv(key)
    answer = _rerun(db, trace_id)
    assert answer.status_code == 502 and key in answer.json()["detail"], answer.text
    assert _cli(db, trace_id, without=key) == (1, answer.json()["detail"])
