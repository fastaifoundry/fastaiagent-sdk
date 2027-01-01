"""Live gate for the 1.115.0 fix: a thread's page and a prompt's page show only that name's runs.

Real runs on OpenAI and Claude, with names that differ by one character, by case, or that JSON
escapes. Every name and page: ``tests/test_similar_names.py``.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

THREADS = ["user_1", "user-1", "chat-AbC9", "chat-abc9", "müller-7", "team/5"]
PROMPTS = ["order_bot", "order-bot", "réponse"]


@pytest.mark.parametrize(
    ("provider", "model"), [("openai", "gpt-5.4-mini"), ("anthropic", "claude-haiku-5-5")]
)
def test_similar_names_are_kept_apart(provider: str, model: str, project_local_db: Path) -> None:
    require_env()
    require_anthropic()
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    import fastaiagent as fa
    from fastaiagent.prompt import PromptRegistry
    from fastaiagent.trace import trace_context
    from fastaiagent.ui.server import build_app

    llm = fa.LLMClient(provider=provider, model=model)
    desk = fa.Agent(name="desk", system_prompt="Answer in one word.", llm=llm)
    threads: dict[str, list[str | None]] = {}
    for thread_id in THREADS:
        with trace_context("chat turn") as span:
            span.set_attribute("thread.id", thread_id)
            threads[thread_id] = [desk.run("Say hello").trace_id]
    registry, prompts = PromptRegistry(), {}
    for name in PROMPTS:
        registry.register(name, "Answer in one word.")
        agent = fa.Agent(name="desk", system_prompt=registry.load(name), llm=llm)
        prompts[name] = [agent.run("Say hello").trace_id]

    app = build_app(db_path=str(project_local_db), no_auth=True)
    ui = TestClient(app, base_url="http://127.0.0.1")

    def of_thread(thread_id: str) -> list[str]:
        page = ui.get("/api/threads/" + quote(thread_id, safe="")).json()
        return [trace["trace_id"] for trace in page["traces"]]

    assert {t: of_thread(t) for t in THREADS} == threads
    assert {
        n: ui.get(f"/api/prompts/{quote(n, safe='')}/lineage").json()["trace_ids"] for n in PROMPTS
    } == prompts
