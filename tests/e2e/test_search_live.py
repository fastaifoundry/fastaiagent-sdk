"""Live gate for the 1.115.0 fix: search finds what a trace holds, in any language.

Real runs on both models, looked up in the Local UI's search box and with
``TraceStore.search()``. Every saved place: ``tests/test_search_finds_what_is_saved.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]


def _box(db: Path, words: str) -> set[str]:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    with TestClient(build_app(db_path=str(db), no_auth=True)) as ui:
        reply = ui.get("/api/traces", params={"q": words}).json()
        return {row["trace_id"] for row in reply["rows"]}


def _store(words: str) -> set[str]:
    from fastaiagent.trace import TraceStore

    return {t.trace_id for t in TraceStore().search(words)}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_real_trace_is_found_by_any_word_in_it(
    provider: tuple[str, str], project_local_db: Path, tmp_path: Path
) -> None:
    require_env()
    if provider[0] == "anthropic":
        require_anthropic()

    import fastaiagent as fa
    from fastaiagent.chain import Chain, NodeType
    from fastaiagent.kb import LocalKB
    from fastaiagent.llm.message import SystemMessage, UserMessage
    from fastaiagent.trace import TraceStore
    from fastaiagent.ui import db as ui_db

    db = project_local_db
    # The file of an older version, whose index the first program to open it rebuilds.
    old = ui_db.init_local_db(db)
    ui_db._v10_widen_span_fts(old)
    ui_db._v27_scope_span_fts_update_trigger(old)

    def llm() -> Any:
        # At its usual temperature the OpenAI model left "butterfly" in English 9 times in 300,
        # and at 0 never: the test is about the search, not the translation.
        extra = {"reasoning": "none", "temperature": 0} if provider[0] == "openai" else {}
        return fa.LLMClient(provider=provider[0], model=provider[1], **extra)

    known: set[str] = set()

    def new_trace() -> str:
        (trace_id,) = {t.trace_id for t in TraceStore().list_traces(last_hours=None)} - known
        known.add(trace_id)
        return trace_id

    # A direct model call: a question over two lines, a reply that is nowhere else.
    llm().complete(
        [
            SystemMessage("Translate the last word into French. One word, no punctuation."),
            UserMessage("For the shop window:\nbutterfly"),
        ]
    )
    direct = new_trace()

    # An agent spoken to in French, with a tool that answers in JSON.
    def find_order(order_id: str) -> str:
        """Find where an order is."""
        return json.dumps({"order": order_id, "place": "entrepôt"})

    fa.Agent(
        name="boutique",
        system_prompt="Call find_order once, then say where the order is, in French.",
        llm=llm(),
        tools=[fa.FunctionTool(name="find_order", fn=find_order, register=False)],
    ).run("Où est ma théière ? Commande TX-7781.")
    agent = new_trace()

    # A chain with no agent, whose tool fails.
    def carrier(order: str) -> str:
        """Ask the carrier."""
        raise RuntimeError("quasarfault")

    chain = Chain("carrier-flow")
    chain.add_node(
        "ask",
        tool=fa.FunctionTool(name="carrier", fn=carrier, register=False),
        type=NodeType.tool,
        input_mapping={"order": "{{state.order}}"},
    )
    try:
        chain.execute({"order": "TX-5", "note": "fragileparcel"})
    except Exception:  # noqa: BLE001 — what the chain does with it is not tested here
        pass
    failed = new_trace()

    kb = LocalKB(name="faq", path=str(tmp_path / "kb"), search_type="keyword")
    kb.add("Returns are accepted within thirty days.")
    known.update(t.trace_id for t in TraceStore().list_traces(last_hours=None))
    kb.search("returns for a broken trombone")
    looked_up = new_trace()

    words = {
        "butterfly": direct,
        "papillon": direct,
        "théière": agent,
        "entrepôt": agent,
        "fragileparcel": failed,
        "quasarfault": failed,
        "trombone": looked_up,
    }
    in_index = "SELECT COUNT(*) AS n FROM span_fts WHERE span_fts MATCH ?"
    missed = [w for w in words if not old.fetchone(in_index, (f'"{w}"',))["n"]]
    assert {"butterfly", "papillon", "fragileparcel", "trombone"} <= set(missed)
    old.execute("PRAGMA user_version = 32")
    old.close()

    for word, trace_id in words.items():
        assert _box(db, word) == {trace_id}, word
        assert _store(word) == {trace_id}, word
    assert _store("TX-7781") == {agent}
    assert _store("TX_7781") == set()
