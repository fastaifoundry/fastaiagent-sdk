"""A replay rerun that fails says why (1.115.0).

``POST /api/replay/forks/{id}/rerun`` and ``fastaiagent replay fork`` explained only a
``ReplayError``. A rerun a guardrail blocked, or one with no API key, was "Internal Server
Error" in the UI and some 200 lines of traceback in the terminal. And a guardrail written
with ``fn=`` blocked every rerun, also under ``fastaiagent ui --agent``, which has the
function. The model here is a real local HTTP server; live:
``tests/e2e/test_replay_rerun_failure_live.py``.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import fastaiagent as fa  # noqa: E402
from fastaiagent.agent.middleware import AgentMiddleware  # noqa: E402
from fastaiagent.guardrail import (  # noqa: E402
    Guardrail,
    GuardrailBlockedError,
    GuardrailPosition,
    GuardrailResult,
    GuardrailType,
)
from fastaiagent.trace import Replay  # noqa: E402
from tests._sse_provider import Reply, SSEProvider  # noqa: E402

KEY = "sk-test-rerun-failure-0123456789abcdef"
INPUT, OUTPUT = GuardrailPosition.input, GuardrailPosition.output
ANSWER = "You get a discount."


def _answer(text: str = ANSWER) -> Reply:
    return Reply(body={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


@pytest.fixture
def model(isolated_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastaiagent.trace import otel

    monkeypatch.setenv("FASTAIAGENT_ALLOW_PRIVATE_NETWORKS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.delenv("FASTAIAGENT_UI_PROVIDER_ERRORS", raising=False)
    monkeypatch.delenv("FASTAIAGENT_REPLAY_TOOL_POLICY", raising=False)
    otel.reset()
    server = SSEProvider().start()
    server.script(_answer())
    yield server
    server.stop()
    otel.reset()


def _agent(model: SSEProvider, *guardrails: Guardrail, **more: Any) -> fa.Agent:
    return fa.Agent(
        name="shop",
        system_prompt="You are a shop assistant.",
        llm=fa.LLMClient(
            provider="openai", model="gpt-5.4-mini", base_url=f"{model.url}/v1", max_retries=0
        ),
        guardrails=list(guardrails),
        **more,
    )


class Own:
    """A check written as a function, which counts its calls."""

    def __init__(self, passed: bool = True) -> None:
        self.passed, self.calls = passed, 0

    def __call__(self, value: Any) -> GuardrailResult:
        self.calls += 1
        return GuardrailResult(passed=self.passed, message="" if self.passed else "not today")


def _run(agent: fa.Agent) -> str:
    from fastaiagent.trace import otel

    trace_id = agent.run("Hello").trace_id
    otel.get_tracer_provider().force_flush()
    assert trace_id
    return trace_id


def _rerun(db: Path, trace_id: str, *runners: Any, **changes: Any) -> Any:
    """Fork, change and rerun over the UI's own server, as the dialog does."""
    from fastaiagent.ui.server import build_app

    ui = TestClient(
        build_app(db_path=str(db), no_auth=True, runners=runners), raise_server_exceptions=False
    )
    fork = ui.post(f"/api/replay/{trace_id}/fork", json={"step": 0}).json()["fork_id"]
    if changes:
        assert ui.patch(f"/api/replay/forks/{fork}", json=changes).status_code == 200
    return ui.post(f"/api/replay/forks/{fork}/rerun", json={})


def _cli(db: Path, trace_id: str, *args: str) -> Any:
    from fastaiagent.cli.main import app

    return CliRunner().invoke(app, ["replay", "fork", trace_id, "--db", str(db), *args])


# ── The reason ────────────────────────────────────────────────────────────────


def test_a_rule_that_blocks_the_rerun_is_named(isolated_local_db: Path, model: Any) -> None:
    rule = Guardrail(
        name="no_refund",
        guardrail_type=GuardrailType.regex,
        position=INPUT,
        config={"pattern": "refund", "should_match": False},
    )
    trace_id = _run(_agent(model, rule))

    answer = _rerun(isolated_local_db, trace_id, input="I want a refund")
    assert answer.status_code == 400
    why = answer.json()["detail"]
    assert why == "The rerun was blocked by guardrail 'no_refund': Pattern matched: refund"

    shown = _cli(isolated_local_db, trace_id, "--input", "I want a refund")
    assert shown.exit_code == 1 and isinstance(shown.exception, SystemExit)
    assert " ".join(shown.output.split()) == why


def test_a_check_with_no_message_is_not_named_twice(isolated_local_db: Path, model: Any) -> None:
    agent = _agent(model, Guardrail(name="quiet", position=INPUT, fn=Own()))
    trace_id = _run(agent)
    agent.guardrails[0].fn = lambda value: GuardrailResult(passed=False)
    answer = _rerun(isolated_local_db, trace_id, agent)
    assert answer.json()["detail"] == "The rerun was blocked by guardrail 'quiet'."


@pytest.mark.parametrize("position", [INPUT, OUTPUT])
def test_a_function_the_trace_does_not_have(
    position: GuardrailPosition, isolated_local_db: Path, model: Any
) -> None:
    trace_id = _run(_agent(model, Guardrail(name="my_rule", position=position, fn=Own())))

    answer = _rerun(isolated_local_db, trace_id)
    assert answer.status_code == 400
    why = answer.json()["detail"]
    assert "guardrail 'my_rule' could not run" in why
    assert "fastaiagent ui --agent app.py:my_agent" in why

    shown = _cli(isolated_local_db, trace_id)
    assert shown.exit_code == 1 and " ".join(shown.output.split()) == why


def test_a_missing_api_key_is_named(
    isolated_local_db: Path, model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_id = _run(_agent(model))
    monkeypatch.delenv("OPENAI_API_KEY")

    answer = _rerun(isolated_local_db, trace_id)
    assert answer.status_code == 502
    why = answer.json()["detail"]
    assert why.startswith("The model call to openai failed: No API key for provider 'openai'.")
    assert "OPENAI_API_KEY" in why and "Example" not in why

    shown = _cli(isolated_local_db, trace_id)
    assert shown.exit_code == 1 and " ".join(shown.output.split()) == why


REFUSED = {"error": {"message": f"Incorrect API key provided: {KEY}. See req_abc123."}}


def test_the_providers_reason_is_shown_without_the_key(isolated_local_db: Path, model: Any) -> None:
    trace_id = _run(_agent(model))
    model.script(Reply(status=401, body=REFUSED))

    answer = _rerun(isolated_local_db, trace_id)
    assert answer.status_code == 502
    assert "The model call to openai failed: Incorrect API key provided" in answer.text
    assert KEY not in answer.text and "req_abc123" not in answer.text


def test_the_providers_reason_can_be_hidden(
    isolated_local_db: Path,
    model: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    trace_id = _run(_agent(model))
    model.script(Reply(status=401, body=REFUSED))
    monkeypatch.setenv("FASTAIAGENT_UI_PROVIDER_ERRORS", "redacted")

    with caplog.at_level(logging.WARNING, logger="fastaiagent.ui.routes.replay"):
        answer = _rerun(isolated_local_db, trace_id)
    assert answer.status_code == 502 and "Incorrect" not in answer.text
    log_id = answer.json()["detail"].split("(id ")[1].rstrip(").")
    assert log_id in caplog.text and "Incorrect" in caplog.text and KEY not in caplog.text


def test_a_model_server_that_is_not_running(isolated_local_db: Path, model: Any) -> None:
    trace_id = _run(_agent(model))
    model.stop()
    answer = _rerun(isolated_local_db, trace_id)
    assert answer.status_code == 502 and "Could not connect" in answer.json()["detail"]


def test_an_unexpected_error_points_at_the_log(
    isolated_local_db: Path, model: Any, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(AgentMiddleware):
        fail = False

        async def before_model(self, ctx: Any, messages: Any) -> Any:
            if self.fail:
                raise ValueError("the budget table is missing")
            return messages

    broken = Broken()
    agent = _agent(model, middleware=[broken])
    trace_id = _run(agent)
    broken.fail = True

    with caplog.at_level(logging.WARNING, logger="fastaiagent.ui.routes.replay"):
        answer = _rerun(isolated_local_db, trace_id, agent)
    assert answer.status_code == 500 and "budget table" not in answer.text
    log_id = answer.json()["detail"].split("(id ")[1].rstrip(").")
    assert log_id in caplog.text and "the budget table is missing" in caplog.text


def test_python_still_gets_the_guardrails_own_error(model: Any) -> None:
    trace_id = _run(_agent(model, Guardrail(name="my_rule", position=INPUT, fn=Own())))
    with pytest.raises(GuardrailBlockedError) as caught:
        Replay.load(trace_id).fork_at(0).rerun()
    assert caught.value.guardrail_name == "my_rule" and caught.value.results[-1].errored


# ── The function of the agent the UI was started with ─────────────────────────


def test_the_registered_agents_function_checks_the_rerun(
    isolated_local_db: Path, model: Any
) -> None:
    own = Own()
    agent = _agent(model, Guardrail(name="my_rule", position=OUTPUT, fn=own))
    trace_id = _run(agent)

    answer = _rerun(isolated_local_db, trace_id, agent)
    assert answer.status_code == 200 and answer.json()["new_output"] == ANSWER
    assert own.calls == 2, "once for the run, once for the rerun"

    own.passed = False
    answer = _rerun(isolated_local_db, trace_id, agent)
    assert answer.status_code == 400
    assert answer.json()["detail"] == "The rerun was blocked by guardrail 'my_rule': not today"


def test_two_rules_of_one_name_keep_their_own_function(isolated_local_db: Path, model: Any) -> None:
    question, reply, second_reply = Own(), Own(), Own()
    agent = _agent(
        model,
        Guardrail(name="rule", position=OUTPUT, fn=reply),
        Guardrail(name="rule", position=INPUT, fn=question),
        Guardrail(name="rule", position=OUTPUT, fn=second_reply),
    )
    trace_id = _run(agent)
    assert _rerun(isolated_local_db, trace_id, agent).status_code == 200
    assert (question.calls, reply.calls, second_reply.calls) == (2, 2, 2)


def test_only_the_function_is_taken_the_recorded_settings_stay(
    isolated_local_db: Path, model: Any
) -> None:
    trace_id = _run(
        _agent(model, Guardrail(name="r", position=OUTPUT, fn=Own(False), action="warn"))
    )
    stricter = _agent(model, Guardrail(name="r", position=OUTPUT, fn=Own(False), action="block"))
    assert _rerun(isolated_local_db, trace_id, stricter).status_code == 200


def test_another_agents_function_is_not_used(isolated_local_db: Path, model: Any) -> None:
    trace_id = _run(_agent(model, Guardrail(name="my_rule", position=OUTPUT, fn=Own())))
    theirs = Own()
    other = _agent(model, Guardrail(name="my_rule", position=OUTPUT, fn=theirs))
    other.name = "billing"
    answer = _rerun(isolated_local_db, trace_id, other)
    assert answer.status_code == 400 and "could not run" in answer.json()["detail"]
    assert theirs.calls == 0
