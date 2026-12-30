"""A ``RedactionPolicy`` masks every place it promises to (1.115.0).

Four were missed, each found with a card number and a real run:

* the numbered message fields third-party tracing writes
  (``llm.input_messages.0.message.content``): readable in ``local.db``, in an added
  exporter and on the plane;
* the text of an error, in ``local.db`` and with **Mask secrets** on in the Local UI;
* a list under a masked field, in ``local.db`` and in an added exporter;
* everything on the guardrail page, with **Mask secrets** on.

What must not change: nothing without a policy, a policy given its own shorter list of
fields, and which mode masks what.

Real tracer, SQLite, senders, HTTP server and UI app. On real models and a real plane:
``tests/e2e/test_redaction_live.py``.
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
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

import fastaiagent as fa  # noqa: E402
from fastaiagent.trace import add_exporter, otel, trace_context  # noqa: E402
from fastaiagent.trace.redaction import (  # noqa: E402
    SENSITIVE_ATTR_KEYS,
    SENSITIVE_ATTR_PREFIXES,
    RedactionPolicy,
    set_redaction_policy,
)
from fastaiagent.ui.server import build_app  # noqa: E402
from tests.conftest import CaptureServer  # noqa: E402

CARD = "4111-1111-1111-4242"
PATTERN = r"\b\d{4}-\d{4}-\d{4}-\d{4}\b"
FAMILIES = [f"{prefix}0.message.content" for prefix in SENSITIVE_ATTR_PREFIXES]


@pytest.fixture(autouse=True)
def _own_state(isolated_local_db: Path) -> Iterator[None]:
    fa.disconnect()
    otel.reset()
    set_redaction_policy(None)
    yield
    set_redaction_policy(None)
    fa.disconnect()
    otel.reset()


def _policy(mode: str = "capture", **kwargs: Any) -> None:
    set_redaction_policy(
        RedactionPolicy(patterns=(PATTERN,), replacement="[CARD]", mode=mode, **kwargs)  # type: ignore[arg-type]
    )


class _Copies:
    """One trace as ``local.db``, an added exporter and the plane hold it."""

    def __init__(self, db_path: Path, server: CaptureServer) -> None:
        self._db_path, self._server, self._memory = db_path, server, InMemorySpanExporter()
        fa.connect(api_key="k", target=server.url, auto_register=False)
        add_exporter(self._memory)
        self.trace_id = ""

    def record(self, error: str | None = None, **attributes: Any) -> _Copies:
        try:
            with trace_context("checkout") as span:
                self.trace_id = format(span.get_span_context().trace_id, "032x")
                for key, value in attributes.items():
                    span.set_attribute(key, value)
                if error:
                    raise ValueError(error)
        except ValueError:
            pass
        otel.get_tracer_provider().force_flush()
        return self

    @property
    def local(self) -> dict[str, Any]:
        with sqlite3.connect(self._db_path) as db:
            attributes, events = db.execute("SELECT attributes, events FROM spans").fetchone()
        return {"attributes": json.loads(attributes), "events": json.loads(events)}

    @property
    def plane(self) -> dict[str, Any]:
        sent = [r for r in self._server.requests if r["path"].endswith("/traces/ingest")]
        span = json.loads(sent[0].raw)["spans"][0]  # type: ignore[attr-defined]
        return {"attributes": span["attributes"], "events": span["events"]}

    @property
    def exporter(self) -> dict[str, Any]:
        (span,) = self._memory.get_finished_spans()
        events = [{"attributes": dict(e.attributes or {})} for e in span.events]
        return {
            "attributes": dict(span.attributes or {}),
            "events": events,
            "status": span.status.description,
        }

    def ui(self, *, mask: bool) -> list[Any]:
        client = TestClient(build_app(db_path=str(self._db_path), no_auth=True))
        path = f"/api/traces/{self.trace_id}"
        suffix = "?redact=true" if mask else ""
        page, tree = client.get(path + suffix).json(), client.get(f"{path}/spans{suffix}").json()
        spans = [page["spans"][0], tree["tree"]["span"]]
        return [{"attributes": s["attributes"], "events": s["events"]} for s in spans]


@pytest.fixture
def copies(isolated_local_db: Path, capture_server: CaptureServer) -> _Copies:
    return _Copies(isolated_local_db, capture_server)


def _has_card(copy: Any) -> bool:
    return CARD in json.dumps(copy, default=str)


# --- every way out, for every family ------------------------------------------


@pytest.mark.parametrize("key", [*FAMILIES, "gen_ai.request.messages"])
@pytest.mark.parametrize("value", [f"card {CARD}", (f"card {CARD}", "other")], ids=["text", "list"])
def test_capture_masks_a_field_everywhere(copies: _Copies, key: str, value: Any) -> None:
    _policy()
    copies.record(**{key: value, "gen_ai.request.model": "m"})

    for name in ("local", "exporter", "plane"):
        copy = getattr(copies, name)
        assert not _has_card(copy), name
        assert "[CARD]" in json.dumps(copy["attributes"][key]), f"{name}: masked, not dropped"
        assert copy["attributes"]["gen_ai.request.model"] == "m"


def test_capture_masks_error_text_everywhere(copies: _Copies) -> None:
    _policy()
    copies.record(error=f"card {CARD} was declined")

    for name in ("local", "exporter", "plane"):
        copy = getattr(copies, name)
        assert not _has_card(copy), name
        error = copy["events"][0]["attributes"]
        assert error["exception.message"] == "card [CARD] was declined", name
        assert error["exception.type"] == "ValueError", name
        assert "Traceback" in error["exception.stacktrace"], name


@pytest.mark.parametrize("key", FAMILIES)
@pytest.mark.parametrize("mode", ["read", "both"])
def test_mask_secrets_covers_the_trace_page(copies: _Copies, key: str, mode: str) -> None:
    copies.record(error=f"card {CARD} was declined", **{key: f"card {CARD}"})
    _policy(mode)

    assert _has_card(copies.local), "recorded before the policy: storage is not rewritten"
    for shown in copies.ui(mask=True):
        assert not _has_card(shown)
        assert shown["attributes"][key] == "card [CARD]"
        assert shown["events"][0]["attributes"]["exception.type"] == "ValueError"
    for shown in copies.ui(mask=False):
        assert _has_card(shown), "the switch is off"


def test_a_waiting_trace_is_masked_when_it_goes_out(
    isolated_local_db: Path, capture_server: CaptureServer
) -> None:
    copies = _Copies(isolated_local_db, capture_server)
    capture_server.set_status_sequence([503] * 50)  # down until the test says otherwise
    copies.record(error=f"card {CARD}", **{FAMILIES[0]: f"card {CARD}"})
    assert _has_card(copies.local)
    capture_server.requests.clear()
    capture_server.set_status_sequence([])

    _policy()
    fa.disconnect()

    assert "[CARD]" in json.dumps(copies.plane)
    assert not _has_card(copies.plane)


# --- what must not change -----------------------------------------------------


def test_nothing_changes_without_a_policy(copies: _Copies) -> None:
    text = f"card {CARD}"
    copies.record(error=text, **{FAMILIES[0]: text, "tool.input": [text]})

    for name in ("local", "exporter", "plane"):
        copy = getattr(copies, name)
        assert copy["attributes"][FAMILIES[0]] == text, name
        assert list(copy["attributes"]["tool.input"]) == [text], name
        assert copy["events"][0]["attributes"]["exception.message"] == text, name


@pytest.mark.parametrize("mode", ["off", "read"])
def test_modes_that_do_not_mask_on_capture_still_do_not(copies: _Copies, mode: str) -> None:
    _policy(mode)
    copies.record(error=f"card {CARD}", **{FAMILIES[0]: f"card {CARD}"})

    for name in ("local", "exporter", "plane"):
        assert _has_card(getattr(copies, name)["attributes"]), name
        assert _has_card(getattr(copies, name)["events"]), name


def test_capture_only_leaves_the_switch_without_effect(copies: _Copies) -> None:
    copies.record(error=f"card {CARD}", **{FAMILIES[0]: f"card {CARD}"})
    _policy("capture")

    assert all(_has_card(shown) for shown in copies.ui(mask=True))


@pytest.mark.parametrize("keys", [frozenset({"my.note"}), ["my.note"]], ids=["set", "list"])
def test_a_shorter_list_of_fields_covers_only_those(copies: _Copies, keys: Any) -> None:
    _policy("both", apply_to_keys=keys)
    text = f"card {CARD}"
    copies.record(error=text, **{"my.note": text, FAMILIES[0]: text, "tool.input": text})

    local = copies.local
    assert local["attributes"] == {
        **local["attributes"],
        "my.note": "card [CARD]",
        FAMILIES[0]: text,
        "tool.input": text,
    }
    assert local["events"][0]["attributes"]["exception.message"] == text
    assert not _has_card(copies.plane["events"]), "error text was always masked on the way out"


def test_a_longer_list_of_fields_still_covers_the_rest(copies: _Copies) -> None:
    _policy(apply_to_keys=SENSITIVE_ATTR_KEYS | {"my.note"})
    text = f"card {CARD}"
    copies.record(error=text, **{"my.note": text, FAMILIES[0]: text})

    for name in ("local", "exporter", "plane"):
        assert not _has_card(getattr(copies, name)), name


def test_a_shorter_list_can_name_the_error_text(copies: _Copies) -> None:
    _policy(apply_to_keys=frozenset({"exception.message"}))
    copies.record(error=f"card {CARD}")

    error = copies.local["events"][0]["attributes"]
    assert error["exception.message"] == "card [CARD]"
    assert CARD in error["exception.stacktrace"]


def test_the_payload_switch_still_drops_before_masking(
    copies: _Copies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_TRACE_PAYLOADS", "0")
    reset_config()
    _policy()
    copies.record(error=f"card {CARD}", **{FAMILIES[0]: f"card {CARD}"})

    for name in ("exporter", "plane"):
        copy = getattr(copies, name)
        assert FAMILIES[0] not in copy["attributes"], name
        assert "exception.message" not in copy["events"][0]["attributes"], name
    assert copies.local["attributes"][FAMILIES[0]] == "card [CARD]"


# --- the guardrail page -------------------------------------------------------


def _blocked_run(db_path: Path) -> tuple[TestClient, str]:
    """An agent blocked by a rule whose reason quotes the card."""
    from fastaiagent.guardrail import Guardrail, GuardrailResult
    from fastaiagent.testing import TestModel

    def no_cards(text: str) -> GuardrailResult:
        return GuardrailResult(passed=False, message=f"found card {CARD}", metadata={"hit": CARD})

    agent = fa.Agent(
        name="shop",
        system_prompt="Help.",
        llm=TestModel(response="ok"),
        guardrails=[Guardrail(name="no-cards", position="input", fn=no_cards)],
    )
    with pytest.raises(fa.GuardrailBlockedError):
        agent.run(f"My card is {CARD}")
    client = TestClient(build_app(db_path=str(db_path), no_auth=True))
    with sqlite3.connect(db_path) as db:
        (event_id,) = db.execute("SELECT event_id FROM guardrail_events").fetchone()
    return client, f"/api/guardrail-events/{event_id}"


@pytest.mark.parametrize("mode", ["read", "both"])
def test_mask_secrets_covers_the_guardrail_page(isolated_local_db: Path, mode: str) -> None:
    client, path = _blocked_run(isolated_local_db)
    plain = client.get(path).json()
    _policy(mode)

    masked = client.get(f"{path}?redact=true").json()

    assert _has_card(plain["judged"]) and _has_card(plain["event"])
    assert not _has_card(masked)
    assert masked["judged"]["text"] == "My card is [CARD]"
    assert masked["event"]["message"] == "found card [CARD]"
    assert client.get(path).json() == plain, "the switch is off"
    # Everything that is not text is as it was: ids, times, outcome, the rule.
    assert json.loads(json.dumps(plain).replace(CARD, "[CARD]")) == masked


def test_mask_secrets_covers_the_scores_card(isolated_local_db: Path) -> None:
    """The card under the trace: guardrail messages, and the eval cases of this trace."""
    from fastaiagent.eval import evaluate

    client, _ = _blocked_run(isolated_local_db)
    with sqlite3.connect(isolated_local_db) as db:
        (trace_id,) = db.execute("SELECT trace_id FROM guardrail_events").fetchone()
        case = {"input": f"My card is {CARD}", "expected_output": CARD}
        evaluate(lambda _: f"It is {CARD}", [case], scorers=["exact_match"])
        db.execute("UPDATE eval_cases SET trace_id = ?", (trace_id,))
    path = f"/api/traces/{trace_id}/scores"
    plain = client.get(path).json()
    _policy("read")

    masked = client.get(f"{path}?redact=true").json()

    assert _has_card(plain["guardrail_events"]) and _has_card(plain["eval_cases"])
    assert masked["guardrail_events"][0]["message"] == "found card [CARD]"
    assert masked["eval_cases"][0]["expected_output"] == "[CARD]"
    assert client.get(path).json() == plain, "the switch is off"
    # Everything that is not text is as it was: ids, times, scores.
    assert json.loads(json.dumps(plain).replace(CARD, "[CARD]")) == masked


@pytest.mark.parametrize("mode", [None, "off", "capture"])
def test_the_guardrail_page_without_a_read_policy(
    isolated_local_db: Path, mode: str | None
) -> None:
    client, path = _blocked_run(isolated_local_db)
    plain = client.get(path).json()
    if mode:
        _policy(mode)

    assert client.get(f"{path}?redact=true").json() == plain
