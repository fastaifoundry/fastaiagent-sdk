"""Live gate for the 1.115.0 fix: a tool call cut off at ``max_tokens`` fails the run.

Real models are asked for an email that is longer than ``max_tokens``, with an email tool that has
ordinary optional arguments. Before, Claude "sent" it several times with an empty body, OpenAI ended
in a ``JSONDecodeError`` or used up ``max_iterations``, and streams could end as "completed" with no
answer. Every combination: ``tests/test_cut_off_tool_call.py``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

MODELS = {
    "chat": ("openai", "gpt-5.4-mini"),
    "responses": ("openai", "gpt-5.4-mini"),
    "anthropic": ("anthropic", "claude-haiku-5-5"),
}
LONG = "Send ana@example.com an email with a detailed 800 word summary of the benefits of trees."
SHORT = "Send ana@example.com an email that says the meeting is at 10."


def _agent(api: str, sent: list[Any], max_tokens: int) -> Any:
    require_env()
    provider, model = MODELS[api]
    if provider == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    def send_email(to: str, subject: str = "", body: str = "") -> str:
        """Send an email."""
        sent.append((to, body))
        return "sent"

    options: dict[str, Any] = {"api": "responses"} if api == "responses" else {}
    return fa.Agent(
        name="sdk-cut-off",
        system_prompt="Do the task with your tool, then say in one sentence what you did.",
        tools=[fa.FunctionTool(name="send_email", fn=send_email)],
        llm=fa.LLMClient(provider=provider, model=model, max_tokens=max_tokens, **options),
    )


@pytest.mark.parametrize("how", ["run", "stream"])
@pytest.mark.parametrize("api", MODELS)
def test_the_run_fails_and_nothing_is_sent(api: str, how: str, project_local_db: Path) -> None:
    from fastaiagent._internal.errors import LLMError
    from fastaiagent.trace import TraceStore

    sent: list[Any] = []
    with pytest.raises(LLMError, match="token limit.*'send_email'.*Raise max_tokens"):
        getattr(_agent(api, sent, max_tokens=300), how)(LONG)
    assert sent == []

    (summary,) = TraceStore().list_traces(last_hours=None)
    assert summary.status == "ERROR"
    spans = TraceStore().get_trace(summary.trace_id).spans
    (call,) = [s for s in spans if s.name.startswith("llm.")]
    assert call.attributes["gen_ai.usage.output_tokens"] > 200
    assert call.attributes["fastaiagent.cost.total_usd"] > 0


@pytest.mark.parametrize("how", ["run", "stream"])
@pytest.mark.parametrize("api", MODELS)
def test_an_email_that_fits_is_sent(api: str, how: str, project_local_db: Path) -> None:
    sent: list[Any] = []
    result = getattr(_agent(api, sent, max_tokens=1000), how)(SHORT)
    assert result.status == "completed" and result.output
    assert len(sent) == 1 and sent[0][0] == "ana@example.com" and "10" in sent[0][1]


@pytest.mark.parametrize("api", ["chat", "anthropic"])
def test_the_plane_stores_the_run_as_failed(api: str, project_local_db: Path) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal.errors import LLMError
    from fastaiagent._platform.api import get_platform_api
    from fastaiagent.trace import TraceStore

    connect: dict[str, Any] = {
        "api_key": os.environ["FASTAIAGENT_API_KEY"],
        "target": os.environ["FASTAIAGENT_TARGET"],
        "auto_register": False,
    }
    fa.connect(**connect)
    with pytest.raises(LLMError):
        _agent(api, [], max_tokens=300).run(LONG)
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
    fa.disconnect()
    assert there["status"] in ("error", "failed")
    assert "cut off at the token limit" in json.dumps(there["error"])
