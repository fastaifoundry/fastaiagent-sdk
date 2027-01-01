"""What a value you give a step is saved as, and the SQL the docs give to find it (1.115.0).

A list was saved as Python text, which no JSON tool reads; a dict was dropped. On real models
and a real plane: ``tests/e2e/test_step_attributes_live.py``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from fastaiagent.trace import otel, trace_context
from fastaiagent.trace.redaction import RedactionPolicy, set_redaction_policy
from fastaiagent.trace.span import (
    set_fastaiagent_attributes,
    set_genai_attributes,
    set_template_kind,
)

DOCS = Path(__file__).resolve().parent.parent / "docs"


@pytest.fixture(autouse=True)
def fresh_tracing(isolated_local_db: Any) -> Iterator[None]:
    otel.reset()
    yield
    set_redaction_policy(None)
    otel.reset()


def _saved(tmp_path: Path) -> dict[str, Any]:
    with sqlite3.connect(tmp_path / "local.db") as db:
        ((attributes,),) = db.execute("SELECT attributes FROM spans").fetchall()
    return json.loads(attributes)


@pytest.mark.parametrize(
    "value",
    [
        ["vip", "it's late", 'say "hi"'],
        [1, 2.5, True, None],
        [],
        {"region": "eu", "sizes": [1, 2]},
        {},
        [{"name": "Müller"}],
    ],
)
def test_a_list_or_dict_is_saved_as_json(tmp_path: Path, value: Any) -> None:
    with trace_context("checkout", given=value):
        pass
    saved = _saved(tmp_path)["given"]
    assert isinstance(saved, str)
    assert json.loads(saved) == value


def test_letters_stay_readable(tmp_path: Path) -> None:
    with trace_context("checkout", customer=["Müller", "東京"]):
        pass
    assert _saved(tmp_path)["customer"] == '["Müller", "東京"]'


def test_other_values_are_saved_as_before(tmp_path: Path) -> None:
    with trace_context("checkout", text="['a']", count=3, share=0.5, on=True, pair=("a", "b")):
        pass
    saved = _saved(tmp_path)
    assert (saved["text"], saved["count"], saved["share"], saved["on"]) == ("['a']", 3, 0.5, True)
    assert saved["pair"] == ["a", "b"]


def test_every_helper_saves_json(tmp_path: Path) -> None:
    with trace_context("checkout") as span:
        set_fastaiagent_attributes(span, **{"research.topics": ["a", "b"]})
        set_genai_attributes(span, finish_reasons=["stop"])
        span.set_attribute("plain", ["a", "b"])
    saved = _saved(tmp_path)
    assert saved["fastaiagent.research.topics"] == '["a", "b"]'
    assert saved["gen_ai.response.finish_reasons"] == '["stop"]'
    assert saved["plain"] == ["a", "b"]  # OpenTelemetry's own call, as the docs say


def _loop() -> list[Any]:
    loop: list[Any] = ["a"]
    loop.append(loop)
    return loop


@pytest.mark.parametrize(
    ("value", "holds"),
    [([date(2026, 12, 31)], "2026-12-31"), ({("a", "b"): 1}, "('a', 'b')"), (_loop(), "[...]")],
)
def test_a_value_json_cannot_hold_does_not_break_the_step(
    tmp_path: Path, value: Any, holds: str
) -> None:
    ran = False
    with trace_context("checkout", given=value):
        ran = True
    assert ran
    assert holds in _saved(tmp_path)["given"]


def test_a_dict_under_a_payload_key_follows_the_privacy_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dict used to be dropped, so nothing had to hide it. Now the settings do."""
    sent = InMemorySpanExporter()
    otel.add_span_processor(SimpleSpanProcessor(otel._EgressFilteredExporter(sent)))
    given = {"input.value": {"q": "mail ann@example.com"}, "region": {"name": "eu"}}

    set_redaction_policy(RedactionPolicy(patterns=[r"\S+@\S+\.com"], mode="capture"))
    with trace_context("masked", **given):
        pass
    set_redaction_policy(None)
    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
    with trace_context("held back", **given):
        pass

    with sqlite3.connect(tmp_path / "local.db") as db:
        stored = {
            name: json.loads(attributes)
            for name, attributes in db.execute("SELECT name, attributes FROM spans")
        }
    assert "ann@example.com" not in stored["masked"]["input.value"]
    assert json.loads(stored["masked"]["input.value"])["q"].startswith("mail ")
    assert json.loads(stored["held back"]["input.value"]) == given["input.value"]  # local copy

    masked, held_back = (dict(span.attributes or {}) for span in sent.get_finished_spans())
    assert "ann@example.com" not in str(masked["input.value"])
    assert "input.value" not in held_back
    assert json.loads(str(held_back["region"])) == {"name": "eu"}


def _documented_queries() -> list[Any]:
    """Every SQL block in the docs that finds a template's traces."""
    found = []
    for page in sorted(DOCS.rglob("*.md")):
        for sql in re.findall(r"```sql\n(.*?)```", page.read_text(encoding="utf-8"), re.S):
            if "fastaiagent.template.kind" in sql:
                found.append(pytest.param(sql, id=page.relative_to(DOCS).as_posix()))
    return found


def test_the_docs_have_the_template_query() -> None:
    assert "tracing/index.md" in [case.id for case in _documented_queries()]


@pytest.mark.parametrize("sql", _documented_queries())
def test_the_documented_query_finds_the_trace(tmp_path: Path, sql: str) -> None:
    kinds = re.findall(r"= '([\w-]+)'", sql)
    assert len(kinds) == 1
    for kind, topic in ((kinds[0], "solar power"), ("another-template", "wind power")):
        with trace_context("session") as span:
            set_template_kind(span, kind)
            span.set_attribute("fastaiagent.research.topic", topic)
    with sqlite3.connect(tmp_path / "local.db") as db:
        rows = db.execute(sql).fetchall()
    assert [row[1] for row in rows] == ["solar power"]
