"""Live gate for the 1.115.0 fix: Compare traces sees that an answer changed.

Real runs on both models, compared through the UI's own server. Every kind of run, with a
scripted model: ``tests/test_compare_real_runs.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    path = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(path))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    reset_config()
    otel.reset()
    yield path
    otel.reset()
    reset_config()


def _agent(provider: tuple[str, str], prompt: str, *tools: Any, **llm: Any) -> Any:
    from fastaiagent import Agent, LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
    options: dict[str, Any] = {"reasoning": "none"} if vendor == "openai" else {}
    return Agent(
        name="shop",
        system_prompt=prompt,
        llm=LLMClient(provider=vendor, model=model, **{**options, **llm}),
        tools=list(tools),
    )


def _order_status(order_id: str) -> str:
    """Look up the status of an order by its id."""
    return f"Order {order_id} ships on Friday."


def _changed(db: Path, first: Callable[[], Any], second: Callable[[], Any]) -> dict[str, bool]:
    """``{span: its output changed}`` for the traces of two runs."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.trace import TraceStore, otel
    from fastaiagent.ui.server import build_app

    seen: list[str] = []
    for run in (first, second):
        run()
        otel.get_tracer_provider().force_flush()
        listed = TraceStore(db_path=str(db)).list_traces()
        seen.append(next(t.trace_id for t in listed if t.trace_id not in seen))
    ui = TestClient(build_app(db_path=str(db), no_auth=True))
    body = ui.get("/api/traces/compare", params={"a": seen[0], "b": seen[1]}).json()
    out: dict[str, bool] = {}
    for row in body["alignment"]:
        assert row["span_a"] and row["span_b"], row
        assert row["match"] in ("slower", "faster") or (
            (row["match"] == "different_output") == row["output_changed"]
        ), row
        name = row["span_a"]["name"]
        out[name] = out.get(name, False) or row["output_changed"]
    return out


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_new_prompt_with_another_answer(provider: tuple[str, str], db: Path) -> None:
    approved = _agent(provider, "Reply with exactly: refund approved")
    denied = _agent(provider, "Reply with exactly: refund denied")
    changed = _changed(db, lambda: approved.run("order 1"), lambda: denied.run("order 1"))
    assert len(changed) == 2 and all(changed.values()), changed

    again = _changed(db, lambda: approved.run("order 1"), lambda: approved.run("order 1"))
    assert not any(again.values()), again


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_tool_called_for_another_order(provider: tuple[str, str], db: Path) -> None:
    from fastaiagent import FunctionTool

    tool = FunctionTool(name="order_status", fn=_order_status, register=False)
    prompt = "Always call the tool once. Then reply with exactly: done"
    agent = _agent(provider, prompt, tool)
    first, second = "Where is order 1042?", "Where is order 77?"

    changed = _changed(db, lambda: agent.run(first), lambda: agent.run(second))
    llm = next(name for name in changed if name.startswith("llm."))
    assert changed["tool.order_status"] and changed[llm], changed

    again = _changed(db, lambda: agent.run(first), lambda: agent.run(first))
    assert not again["tool.order_status"], again


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_same_failure_twice(provider: tuple[str, str], db: Path) -> None:
    """The provider's answer carries a request id, and the error a time: neither is a change."""
    from fastaiagent._internal.errors import LLMProviderError

    refused = _agent(provider, "Be brief.", temperature=9)
    fine = _agent(provider, "Reply with exactly: ok")

    def fail() -> None:
        with pytest.raises(LLMProviderError):
            refused.run("hi")

    same = _changed(db, fail, fail)
    assert len(same) == 2 and not any(same.values()), same
    changed = _changed(db, fail, lambda: fine.run("hi"))
    assert len(changed) == 2 and all(changed.values()), changed
