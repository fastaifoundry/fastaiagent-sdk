"""Search finds what a trace holds (1.115.0; schema v33).

The Local UI's search box read the first attribute of a short list, as stored. Never found: a
direct model call's reply, a knowledge base query, the input of a chain with no agent, a tool's
error and, in a value saved as JSON (model messages, tool arguments), a word after a line break or
with a letter outside English. ``TraceStore.search()`` missed such letters everywhere, and read
``_`` and ``%`` as wildcards.

Real SQLite files, the real UI app and the real store. On both models:
``tests/e2e/test_search_live.py``.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from fastaiagent._internal.storage import SQLiteHelper  # noqa: E402
from fastaiagent.trace.replay import _INPUT_ATTR_KEYS, _OUTPUT_ATTR_KEYS  # noqa: E402
from fastaiagent.trace.storage import TraceStore  # noqa: E402
from fastaiagent.ui import db as ui_db  # noqa: E402
from fastaiagent.ui.db import CURRENT_SCHEMA_VERSION, init_local_db  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402

SPAN_IO = Path(__file__).parent.parent / "ui-frontend" / "src" / "lib" / "span-io.ts"
#: Shown as a step's output, but a number or a fixed word, not text.
NOT_TEXT = {
    "retrieval.result_count",
    "memory.scores",
    "memory.rendered_count",
    "memory.deduped_count",
    "memory.message_count",
    "memory.action",
}


def _save(db: SQLiteHelper, trace: str, attributes: Any, name: str = "step") -> None:
    db.execute(
        "INSERT INTO spans"
        " (span_id, trace_id, name, start_time, end_time, status, attributes, events)"
        " VALUES (?, ?, ?, '2026-12-30T10:00:00', '2026-12-30T10:00:01', 'OK', ?, '[]')",
        (
            f"s-{trace}",
            trace,
            name,
            attributes if isinstance(attributes, str | None) else json.dumps(attributes),
        ),
    )


def _box(path: Path, words: str) -> set[str]:
    """What the Local UI's search box lists."""
    with TestClient(build_app(db_path=str(path), no_auth=True)) as ui:
        reply = ui.get("/api/traces", params={"q": words, "page_size": 200})
        assert reply.status_code == 200
        return {row["trace_id"] for row in reply.json()["rows"]}


def _store(path: Path, words: str) -> set[str]:
    return {t.trace_id for t in TraceStore(db_path=str(path)).search(words)}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    init_local_db(tmp_path / "local.db").close()
    return tmp_path / "local.db"


def _without_index(path: Path) -> None:
    """What a file looks like when SQLite has no full-text search."""
    db = SQLiteHelper(path)
    for trigger in ("spans_fts_ai", "spans_fts_au", "spans_fts_ad"):
        db.execute(f"DROP TRIGGER {trigger}")
    db.execute("DROP TABLE span_fts")
    db.close()


def _at_v32(path: Path) -> SQLiteHelper:
    """A file whose index is the one 1.114.0 built."""
    db = init_local_db(path)
    ui_db._v10_widen_span_fts(db)
    ui_db._v27_scope_span_fts_update_trigger(db)
    db.execute("PRAGMA user_version = 32")
    return db


def _page_keys() -> set[str]:
    """What the trace page shows as a step's Input and Output."""
    return set(re.findall(r'^  "([^"]+)",$', SPAN_IO.read_text(encoding="utf-8"), re.M))


# --- every place a step's text is saved -----------------------------------------------------


def test_every_input_and_output_of_a_step_is_found(path: Path) -> None:
    shown = _page_keys()
    assert {"gen_ai.response.content", "memory.query"} <= shown, "span-io.ts was not read"
    keys = sorted(
        (shown | _INPUT_ATTR_KEYS | _OUTPUT_ATTR_KEYS) - NOT_TEXT
        | {
            "tool.error",
            "fastaiagent.decision.input",
            "fastaiagent.decision.questions",
            "fastaiagent.decision.answers",
        }
    )
    db = init_local_db(path)
    for i, key in enumerate(keys):
        text = f"lamp{i} théière{i}"
        value = text if i % 2 else json.dumps([{"role": "user", "content": text}])
        # Beside ``tool.args``, which the old index took instead of anything after it.
        _save(db, key, {"tool.args": "{}", "tool.result": "ok", key: value})
    db.close()

    for i, key in enumerate(keys):
        assert _box(path, f"lamp{i}") == {key}
        assert _box(path, f"théière{i}") == {key}
        assert key in _store(path, f"théière{i}")


def test_a_word_is_found_however_it_was_saved(path: Path) -> None:
    db = init_local_db(path)
    tool_reply = json.dumps({"place": "entrepôt", "note": "first line\nmarigold"})
    _save(
        db,
        "messages",
        {
            "gen_ai.request.messages": json.dumps(
                [
                    {"role": "user", "content": "Order note:\nteapot broken\n退款 Straße"},
                    {"role": "tool", "content": tool_reply},
                ]
            )
        },
    )
    _save(db, "plain", {"agent.input": "Où est ma Théière ?"})
    db.close()

    for word in ("teapot", "退款", "Straße", "entrepôt", "marigold", "order"):
        assert _box(path, word) == {"messages"}, word
    # The index ignores case and accents, in any language.
    assert _box(path, "THÉIÈRE") == _box(path, "theiere") == {"plain"}
    for word in ("退款", "Straße", "entrepôt", "teapo"):
        assert _store(path, word) == {"messages"}, word
    # Still one word each: a value's own names are found, a part of a word is not.
    assert _box(path, "place") == {"messages"}
    assert _box(path, "teapo") == set()


def test_a_changed_step_is_searched_by_its_new_text(path: Path) -> None:
    db = init_local_db(path)
    _save(db, "t", {"gen_ai.response.content": "papillon"})
    db.execute(
        "UPDATE spans SET attributes = ?", (json.dumps({"gen_ai.response.content": "forêt"}),)
    )
    db.close()
    assert _box(path, "papillon") == set()
    assert _box(path, "forêt") == {"t"}


# --- ``_`` and ``%`` are characters ---------------------------------------------------------


@pytest.mark.parametrize("index", [True, False], ids=["index", "no index"])
def test_an_underscore_or_a_percent_sign_is_itself(path: Path, index: bool) -> None:
    db = init_local_db(path)
    _save(db, "dash", {"agent.input": "order TX-7781, 100 mugs"})
    _save(db, "underscore", {"agent.input": "order TX_7781, 100% wool"})
    _save(db, "path", {"agent.input": r'open C:\temp\new and say "hi"'})
    _save(db, "named", {}, name="tool.look_up")
    _save(db, "other", {}, name="tool.lookXup")
    db.close()
    searches = [_store]
    if not index:
        _without_index(path)
        searches.append(_box)
    for find in searches:
        assert find(path, "TX_7781") == {"underscore"}
        assert find(path, "TX-7781") == {"dash"}
        assert find(path, "100%") == {"underscore"}
        assert find(path, "look_up") == {"named"}
        assert find(path, r"C:\temp\new") == {"path"}
        assert find(path, 'say "hi"') == {"path"}


def test_without_the_index_other_languages_are_found_too(path: Path) -> None:
    db = init_local_db(path)
    _save(db, "t", {"tool.args": json.dumps({"order_id": "forêt-12"})})
    db.close()
    _without_index(path)
    assert _box(path, "forêt-12") == {"t"}
    # The upgrade leaves such a file as it is.
    db = SQLiteHelper(path)
    db.execute("PRAGMA user_version = 32")
    db.close()
    db = init_local_db(path)
    assert not db.fetchall("SELECT name FROM sqlite_master WHERE name LIKE 'span%fts%'")
    db.close()
    assert _box(path, "forêt-12") == {"t"}


# --- a file from an older version -----------------------------------------------------------


def test_traces_saved_before_the_upgrade_are_found(path: Path) -> None:
    db = _at_v32(path)
    _save(db, "reply", {"gen_ai.response.content": "papillon"})
    _save(db, "question", {"agent.input": "Où est ma théière ?"})
    _save(db, "known", {"agent.input": "Where is my kettle?"})
    found = "SELECT COUNT(*) AS n FROM span_fts WHERE span_fts MATCH ?"
    assert [db.fetchone(found, (w,))["n"] for w in ("papillon", "kettle")] == [0, 1]
    db.close()

    assert _box(path, "papillon") == {"reply"}
    assert _box(path, "théière") == {"question"}
    assert _box(path, "kettle") == {"known"}

    db = init_local_db(path)
    assert db.fetchone("PRAGMA user_version") == {"user_version": CURRENT_SCHEMA_VERSION}
    assert db.fetchone("SELECT COUNT(*) AS n FROM span_fts") == {"n": 3}
    _save(db, "after", {"retrieval.query": "trombone"})
    db.close()
    assert _box(path, "trombone") == {"after"}


def test_an_unreadable_row_does_not_stop_the_upgrade(path: Path) -> None:
    db = _at_v32(path)
    for trigger in ("spans_fts_ai", "spans_fts_au"):
        db.execute(f"DROP TRIGGER {trigger}")
    for i, attributes in enumerate(
        (None, "", "not json", "[1]", r'{"agent.input": "half \ud83d"}')
    ):
        _save(db, f"odd{i}", attributes)
    _save(db, "good", {"agent.input": "teapot"})
    db.close()
    assert _box(path, "teapot") == {"good"}


def test_a_trace_deleted_after_the_upgrade_is_gone(path: Path) -> None:
    db = _at_v32(path)
    _save(db, "secret", {"agent.input": "the zanzibarword is théière"})
    for i in range(300):
        _save(db, f"t{i}", {"agent.input": f"ordinary question {i} " + "x" * 400})
    db.close()

    with TestClient(build_app(db_path=str(path), no_auth=True)) as ui:
        assert ui.delete("/api/traces/secret").status_code < 300
    assert _box(path, "zanzibarword") == _store(path, "zanzibarword") == set()
    assert sum(f.read_bytes().count(b"zanzibarword") for f in path.parent.glob("local.db*")) == 0


def test_a_program_that_starts_during_the_upgrade_waits_for_it(path: Path) -> None:
    """Rebuilding the index of a 1.6 GB file took 25 seconds; the usual wait is 5."""
    _at_v32(path).close()
    upgrading = SQLiteHelper(path)
    held = threading.Event()

    def upgrade() -> None:
        with upgrading.exclusive():
            held.set()
            time.sleep(6)

    thread = threading.Thread(target=upgrade)
    thread.start()
    held.wait()
    db = init_local_db(path)
    thread.join()
    _save(db, "t", {"gen_ai.response.content": "papillon"})
    assert db.fetchone("PRAGMA busy_timeout") == {"timeout": 5000}
    db.close()
    upgrading.close()
    assert _box(path, "papillon") == {"t"}
