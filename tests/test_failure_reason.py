"""A failed step keeps its reason when only its status text holds it (1.115.0).

A span can say why it failed in a recorded exception or in the text of its OTel status.
Only the first was stored. OpenInference's tracer for the OpenAI Agents SDK writes only the
second, so its failed steps had no reason in ``local.db``, in the Local UI or on the plane.

Real tracer, SQLite, senders, HTTP server and UI app. On real models and a real plane:
``tests/e2e/test_failure_reason_live.py``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)
from opentelemetry.trace import Status, StatusCode  # noqa: E402

import fastaiagent as fa  # noqa: E402
from fastaiagent.guardrail import Guardrail, GuardrailResult  # noqa: E402
from fastaiagent.testing import TestModel  # noqa: E402
from fastaiagent.trace import add_exporter, otel, trace_context  # noqa: E402
from fastaiagent.trace.redaction import RedactionPolicy, set_redaction_policy  # noqa: E402
from fastaiagent.trace.storage import LocalStorageProcessor  # noqa: E402
from fastaiagent.ui.server import build_app  # noqa: E402
from tests.conftest import CaptureServer  # noqa: E402

REASON = "otel.status_description"
CARD = "4111-1111-1111-4242"
PATTERN = r"\b\d{4}-\d{4}-\d{4}-\d{4}\b"


@pytest.fixture(autouse=True)
def db_path(isolated_local_db: Path) -> Iterator[Path]:
    fa.disconnect()
    otel.reset()
    set_redaction_policy(None)
    yield isolated_local_db
    set_redaction_policy(None)
    fa.disconnect()
    otel.reset()


def _fail(text: str | None, code: StatusCode = StatusCode.ERROR, **attributes: Any) -> str:
    with trace_context("charge_card") as span:
        for key, value in attributes.items():
            span.set_attribute(key, value)
        span.set_status(Status(code, text))
        trace_id = format(span.get_span_context().trace_id, "032x")
    otel.get_tracer_provider().force_flush()
    return trace_id


def _stored(db_path: Path) -> dict[str, dict[str, Any]]:
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT name, status, attributes, events FROM spans").fetchall()
    return {n: {"status": s, **json.loads(a), "events": json.loads(e)} for n, s, a, e in rows}


def _sent(server: CaptureServer) -> dict[str, Any]:
    ingest = [r for r in server.requests if r["path"].endswith("/traces/ingest")]
    (span,) = json.loads(ingest[0].raw)["spans"]  # type: ignore[attr-defined]
    return span


# --- saved --------------------------------------------------------------------


def test_the_status_text_is_saved(db_path: Path) -> None:
    _fail("card service answered: declined")
    step = _stored(db_path)["charge_card"]
    assert step["status"] == "ERROR"
    assert step[REASON] == "card service answered: declined"


@pytest.mark.parametrize("normalize", [True, False])
def test_the_status_text_of_another_tracer_is_saved(db_path: Path, normalize: bool) -> None:
    """Its own provider and scope, as OpenInference has them."""
    from fastaiagent.trace.storage import set_normalize_enabled

    provider = TracerProvider()
    provider.add_span_processor(LocalStorageProcessor())
    set_normalize_enabled(normalize)
    try:
        tracer = provider.get_tracer("openinference.instrumentation.openai_agents")
        with tracer.start_as_current_span("lookup") as span:
            span.set_attribute("openinference.span.kind", "TOOL")
            span.set_status(Status(StatusCode.ERROR, "Error running tool: warehouse 7 is closed"))
    finally:
        set_normalize_enabled(False)
    assert _stored(db_path)["lookup"][REASON] == "Error running tool: warehouse 7 is closed"


def test_the_page_and_the_export_have_it(db_path: Path) -> None:
    trace_id = _fail("card service answered: declined")
    client = TestClient(build_app(db_path=str(db_path), no_auth=True))
    page = client.get(f"/api/traces/{trace_id}/spans").json()
    assert page["tree"]["span"]["attributes"][REASON] == "card service answered: declined"
    exported = fa.TraceStore().get_trace(trace_id).model_dump_json()
    assert "card service answered: declined" in exported


# --- not saved: the reason is there already, or there is none -------------------


def test_a_recorded_exception_is_not_repeated(db_path: Path) -> None:
    with pytest.raises(ValueError), trace_context("checkout"):
        raise ValueError("declined")
    step = _stored(db_path)["checkout"]
    assert step["events"][0]["attributes"]["exception.message"] == "declined"
    assert REASON not in step


def test_a_guardrail_keeps_its_reason_on_its_own_page(db_path: Path) -> None:
    rule = Guardrail(
        name="no_refunds",
        position="output",
        blocking=True,
        fn=lambda text: GuardrailResult(passed=False, message="no refund wording"),
    )
    with pytest.raises(Exception, match="no refund wording"):
        fa.Agent(name="a", llm=TestModel(response="hi"), guardrails=[rule]).run("hello")
    steps = _stored(db_path)
    assert steps["guardrail.no_refunds"]["status"] == "ERROR"
    assert not any(REASON in step for step in steps.values())
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT message FROM guardrail_events").fetchone() == (
            "no refund wording",
        )


def test_a_step_that_did_not_fail_is_unchanged(db_path: Path) -> None:
    fa.Agent(name="a", llm=TestModel(response="hi")).run("hello")
    _fail(None, StatusCode.OK)
    steps = _stored(db_path)
    assert len(steps) >= 3
    assert not any(REASON in step for step in steps.values())


def test_a_failure_without_a_text_is_unchanged(db_path: Path) -> None:
    _fail(None)
    step = _stored(db_path)["charge_card"]
    assert step["status"] == "ERROR"
    assert REASON not in step


def test_a_value_the_tracer_set_itself_is_kept(db_path: Path) -> None:
    _fail("from the status", **{REASON: "from the tracer"})
    assert _stored(db_path)["charge_card"][REASON] == "from the tracer"


# --- what leaves the machine ----------------------------------------------------


def test_the_plane_gets_it(capture_server: CaptureServer) -> None:
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _fail("card service answered: declined")
    span = _sent(capture_server)
    assert span["status"] == "ERROR"
    assert span["attributes"][REASON] == "card service answered: declined"


def test_the_payload_switch_holds_it_back(
    db_path: Path, capture_server: CaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
    reset_config()
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _fail(f"card {CARD} was declined")
    span = _sent(capture_server)
    assert span["status"] == "ERROR"
    assert REASON not in span["attributes"]
    assert CARD not in json.dumps(span)
    assert _stored(db_path)["charge_card"][REASON] == f"card {CARD} was declined"


def test_an_added_exporter_gets_what_it_got() -> None:
    memory = InMemorySpanExporter()
    otel.get_tracer_provider()
    add_exporter(memory)
    _fail("declined")
    (span,) = memory.get_finished_spans()
    assert span.status.description == "declined"
    assert REASON not in (span.attributes or {})


def test_a_key_in_the_text_is_masked(
    db_path: Path, capture_server: CaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "a-private-value-of-mine")
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _fail("refused a-private-value-of-mine and sk-proj-" + "a1B2" * 12)
    for text in (
        _stored(db_path)["charge_card"][REASON],
        _sent(capture_server)["attributes"][REASON],
    ):
        assert text.count("[REDACTED]") == 2, text
        assert "a1B2" not in text and "private-value" not in text


def test_half_an_emoji_does_not_stop_the_trace(
    db_path: Path, capture_server: CaptureServer
) -> None:
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _fail("declined \ud83d")
    assert _stored(db_path)["charge_card"][REASON] == "declined \ud83d"
    assert _sent(capture_server)["attributes"][REASON] == "declined \ufffd"


# --- a RedactionPolicy ------------------------------------------------------------


def _policy(mode: str, **kwargs: Any) -> None:
    policy = RedactionPolicy(patterns=(PATTERN,), replacement="[CARD]", mode=mode, **kwargs)  # type: ignore[arg-type]
    set_redaction_policy(policy)


def test_a_policy_masks_it(db_path: Path, capture_server: CaptureServer) -> None:
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _policy("capture")
    _fail(f"card {CARD} was declined")
    assert _stored(db_path)["charge_card"][REASON] == "card [CARD] was declined"
    assert _sent(capture_server)["attributes"][REASON] == "card [CARD] was declined"


def test_mask_secrets_covers_it_on_the_trace_page(db_path: Path) -> None:
    trace_id = _fail(f"card {CARD} was declined")
    _policy("read")
    client = TestClient(build_app(db_path=str(db_path), no_auth=True))
    for part in ("", "/spans"):
        assert CARD in client.get(f"/api/traces/{trace_id}{part}").text
        masked = client.get(f"/api/traces/{trace_id}{part}?redact=true").text
        assert "card [CARD] was declined" in masked and CARD not in masked


@pytest.mark.parametrize(("keys", "local"), [({"my.note"}, CARD), ({REASON}, "[CARD]")])
def test_a_shorter_list_of_fields_works_as_for_an_exception(
    keys: set[str], local: str, db_path: Path, capture_server: CaptureServer
) -> None:
    """In ``local.db`` only when the list names it; on the way out always."""
    fa.connect(api_key="k", target=capture_server.url, auto_register=False)
    _policy("capture", apply_to_keys=frozenset(keys))
    _fail(f"card {CARD}")
    assert _stored(db_path)["charge_card"][REASON] == f"card {local}"
    assert _sent(capture_server)["attributes"][REASON] == "card [CARD]"
