"""A thread's page and a prompt's page show the runs of exactly that name (1.115.0).

Both looked the name up as text inside the saved JSON. ``_`` stood for any character, so thread
``user_1`` also showed the runs of ``user-1``; upper and lower case were the same; and a name that
JSON escapes, ``müller-7`` or ``say "hi"``, showed nothing. A thread id with a slash was a 404. The
Traces list and the prompts list always compared exactly, so the UI disagreed with itself: every
check here is also made against the list.

Also here: the search box of the evaluations page, and filters that ``TraceStore.search()`` does
not have. No mocks: real spans in ``local.db``, read through the Local UI's routes, and the real
``openai`` client on :mod:`tests._sse_provider`.
Real models: ``tests/e2e/test_similar_names_live.py``.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

import fastaiagent as fa
from fastaiagent._internal.storage import SQLiteHelper
from fastaiagent.eval import evaluate
from fastaiagent.prompt import PromptRegistry
from fastaiagent.trace import TraceStore, trace_context
from tests._sse_provider import Reply, SSEProvider

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent.ui.server import build_app  # noqa: E402

THREADS = [
    "user_1",
    "user-1",
    "userA1",
    "chat-AbC9",
    "chat-abc9",
    "müller-7",
    "Müller-7",
    "日本 🙂",
    "order 100%",
    "order 100x",
    'say "hi"',
    "back\\slash",
    "team/5",
    "team/5/",
    "a?b#c&d=e",
]
#: The names of a thread's attribute, today's and those of older releases.
THREAD_KEYS = ["fastaiagent.thread.id", "thread.id", "agent.thread_id"]
PROMPTS = ["order_bot", "order-bot", "Order_bot", "réponse", "100% sure", 'the "best"']


def _ui(db: Path, project_id: str = "") -> TestClient:
    app = build_app(db_path=str(db), no_auth=True, project_id=project_id)
    return TestClient(app, base_url="http://127.0.0.1")


def _turn(thread_id: Any, key: str = "thread.id") -> str:
    with trace_context("chat turn") as span:
        span.set_attribute(key, thread_id)
        return format(span.get_span_context().trace_id, "032x")


def _thread_page(ui: TestClient, thread_id: str) -> list[str]:
    answer = ui.get("/api/threads/" + quote(thread_id, safe=""))
    assert answer.status_code == 200, f"{thread_id!r}: {answer.text}"
    assert answer.json()["thread_id"] == thread_id
    return sorted(t["trace_id"] for t in answer.json()["traces"])


def _traces_list(ui: TestClient, thread_id: str) -> list[str]:
    rows = ui.get("/api/traces", params={"thread_id": thread_id}).json()["rows"]
    return sorted(r["trace_id"] for r in rows)


@pytest.mark.parametrize("project_id", ["", "test-proj"], ids=["all", "one project"])
@pytest.mark.parametrize("key", THREAD_KEYS)
def test_a_thread_page_shows_that_thread_only(
    key: str, project_id: str, project_local_db: Path
) -> None:
    runs = {t: sorted(_turn(t, key) for _ in range(2)) for t in THREADS}
    ui = _ui(project_local_db, project_id)
    assert {t: _thread_page(ui, t) for t in THREADS} == runs
    assert {t: _traces_list(ui, t) for t in THREADS} == runs


def test_a_thread_nobody_used_is_empty(project_local_db: Path) -> None:
    _turn("user_1")
    ui = _ui(project_local_db)
    for unknown in ("user", "user_", "user_11", "%", "_", "%user_1%", 'user_1"', "thread.id"):
        assert _thread_page(ui, unknown) == []


def test_a_step_with_broken_attributes_is_skipped(project_local_db: Path) -> None:
    good, broken = _turn("user_1"), _turn("user_1")
    with SQLiteHelper(project_local_db) as db:
        db.execute(
            "UPDATE spans SET attributes = ? WHERE trace_id = ?",
            ('{"thread.id": "user_1", ', broken),
        )
    assert _thread_page(_ui(project_local_db), "user_1") == [good]


def _whole(text: str) -> Reply:
    message = {"role": "assistant", "content": text}
    return Reply(
        body={
            "id": "c1",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-5.4-mini",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }
    )


def test_a_prompt_page_shows_that_prompt_only(project_local_db: Path) -> None:
    server = SSEProvider().start()
    server.script(_whole("Hello!"))
    try:
        registry, runs, evals = PromptRegistry(), {}, {}
        for name in PROMPTS:
            registry.register(name, "Answer in one word.")
            llm = fa.LLMClient(
                provider="openai", model="gpt-5.4-mini", api_key="k", base_url=server.url + "/v1"
            )
            agent = fa.Agent(name="desk", system_prompt=registry.load(name), llm=llm)
            single = agent.run("Say hello").trace_id
            checked = evaluate(
                agent.run,
                [{"input": "Say hello", "expected": "Hello!"}],
                scorers=["exact_match"],
                run_name=name,
            )
            runs[name] = sorted([single, checked.cases[0].trace_id])
            evals[name] = [checked.run_id]
    finally:
        server.stop()

    ui = _ui(project_local_db)
    pages = {n: ui.get(f"/api/prompts/{quote(n, safe='')}/lineage").json() for n in PROMPTS}
    assert {n: sorted(page["trace_ids"]) for n, page in pages.items()} == runs
    assert {n: page["eval_run_ids"] for n, page in pages.items()} == evals
    listed = {r["name"]: r["linked_trace_count"] for r in ui.get("/api/prompts").json()["rows"]}
    assert listed == {n: len(ids) for n, ids in runs.items()}


def test_the_evaluations_search_box_takes_the_text_as_typed(project_local_db: Path) -> None:
    for name in ("run_1", "run-1", "100% check", "back\\slash", "Réponse"):
        rows = [{"input": "a", "expected": "x"}]
        evaluate(lambda _: "x", rows, scorers=["exact_match"], run_name=name)
    ui = _ui(project_local_db)

    def found(text: str) -> set[str]:
        return {r["run_name"] for r in ui.get("/api/evals", params={"q": text}).json()["rows"]}

    assert found("run_1") == {"run_1"}
    assert found("RUN") == {"run_1", "run-1"}, "part of a name, in any case, as before"
    assert found("%") == {"100% check"}
    assert found("_") == {"run_1"}
    assert found("\\") == {"back\\slash"}
    assert found("éponse") == {"Réponse"}


@pytest.mark.parametrize("text", ["hello", None])
def test_search_says_that_it_ignores_a_filter(text: str | None, project_local_db: Path) -> None:
    with trace_context("hello") as span:
        span.set_attribute("note", json.dumps({"a": "hello"}))
    store = TraceStore()
    with pytest.warns(UserWarning, match=r"search\(\) ignores unknown filters: \['last_hours'\]"):
        filtered = store.search(text, last_hours=0)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        plain = store.search(text)
    assert [t.trace_id for t in filtered] == [t.trace_id for t in plain]
    assert len(plain) == 1
