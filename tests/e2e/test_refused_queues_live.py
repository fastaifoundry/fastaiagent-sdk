"""Live gate for the 1.115.0 fix of the checkpoint, approval and eval queues.

Real models and a real plane: each cause is made by a run, followed by a healthy one that
must arrive. Offline cases, and what must not be lost: ``tests/test_refused_queues.py``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
ANTHROPIC = ("anthropic", "claude-haiku-5-5")
#: What another system leaves when it cuts text in the middle of an emoji.
HALF = str(json.loads('"Great service \\ud83d"'))


@pytest.fixture(autouse=True)
def _connected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent._internal import outbox
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.setattr(outbox, "_named", set())
    fa.disconnect()
    reset_config()
    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        export_traces=False,
        auto_register=False,
    )
    yield
    fa.disconnect()
    reset_config()


def _llm(provider: tuple[str, str]) -> Any:
    from fastaiagent import LLMClient

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()
        return LLMClient(provider=vendor, model=model)
    return LLMClient(provider=vendor, model=model, reasoning="none")


def _plane(method: str, path: str, **kwargs: Any) -> httpx.Response:
    for _ in range(10):
        answer = httpx.request(
            method,
            f"{os.environ['FASTAIAGENT_TARGET'].rstrip('/')}/public/v1/{path}",
            headers={"X-API-Key": os.environ["FASTAIAGENT_API_KEY"]},
            timeout=20,
            **kwargs,
        )
        if answer.status_code != 429:  # the key's rate limit, shared with the SDK's own calls
            break
        time.sleep(1.5)
    return answer


def _holds(path: str, key: str, item: dict[str, Any]) -> bool:
    """Whether the plane already has ``item``: it counts a second copy as 0 new ones."""
    answer = _plane("POST", path, json={key: [item]})
    assert answer.status_code == 201, answer.text[:200]
    return bool(answer.json() == {"ingested": 0})


def _said(caplog: pytest.LogCaptureFixture, logger: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == logger and r.levelno >= 30]


def _name(what: str) -> str:
    return f"sdk-queues-{what}-{uuid.uuid4().hex[:8]}"


# ── checkpoints ────────────────────────────────────────────────────────────


def _scored_run(provider: tuple[str, str], db: Path, run: str, value: Any) -> None:
    """A chain: a real agent answers, then a tool scores the answer."""
    import fastaiagent as fa

    def score(text: str = "") -> dict[str, Any]:
        """Score the answer."""
        return {"score": value, "label": "NaN"}

    chain = fa.Chain(
        "sdk-queues-chain",
        checkpoint_enabled=True,
        checkpointer=fa.SQLiteCheckpointer(db_path=str(db)),
    )
    agent = fa.Agent(name="sdk-queues-ask", system_prompt="Answer in one word.", llm=_llm(provider))
    chain.add_node("ask", agent=agent)
    chain.add_node("score", tool=fa.FunctionTool(name="score", fn=score))
    chain.connect("ask", "score")
    assert chain.execute({"input": "Say ok"}, execution_id=run).status == "completed"


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("value", [float("nan"), HALF], ids=["nan", "half-emoji"])
def test_later_runs_can_be_restored_after_a_bad_checkpoint(
    provider: tuple[str, str], value: Any, tmp_path: Path
) -> None:
    from fastaiagent import SQLiteCheckpointer
    from fastaiagent.checkpointers import platform_replica

    bad, later = _name("bad"), _name("later")
    _scored_run(provider, tmp_path / "ckpt.db", bad, value)
    _scored_run(provider, tmp_path / "ckpt.db", later, 0.5)
    _drain_checkpoints(tmp_path / "ckpt.db")

    for run in (bad, later):
        assert _plane("GET", f"checkpoints/{run}/latest").json()["step_type"] == "run_end"

    # Restored on another machine, the run has the number it saved, not a text.
    other = SQLiteCheckpointer(db_path=str(tmp_path / "other-machine.db"))
    other.setup()
    restored = platform_replica.restore_from_plane(other, bad)
    assert restored is not None
    found = _find(restored.state_snapshot, "score")
    assert found, restored.state_snapshot
    assert _find(restored.state_snapshot, "label") == ["NaN"] * len(found)
    if isinstance(value, float):
        assert all(isinstance(v, float) and math.isnan(v) for v in found), found
    else:
        assert set(found) == {"Great service \ufffd"}


def _drain_checkpoints(db: Path) -> None:
    """Until nothing waits: a write starts a sender of its own, and only one runs at a time."""
    from fastaiagent import SQLiteCheckpointer
    from fastaiagent.checkpointers import platform_replica

    store = SQLiteCheckpointer(db_path=str(db))
    deadline = time.monotonic() + 15
    while store.fetch_unsynced(1) and time.monotonic() < deadline:
        platform_replica.drain_all_sync()
        time.sleep(0.1)
    assert store.fetch_unsynced(1) == []


def _find(value: Any, key: str) -> list[Any]:
    if isinstance(value, dict):
        own = [value[key]] if key in value and not isinstance(value[key], dict) else []
        return own + [hit for v in value.values() for hit in _find(v, key)]
    if isinstance(value, list):
        return [hit for v in value for hit in _find(v, key)]
    return []


# ── approvals ──────────────────────────────────────────────────────────────


def _pause(provider: tuple[str, str], tmp_path: Path, run: str, reason: str) -> Any:
    """A real agent calls a tool that asks a person first."""
    import fastaiagent as fa

    def refund(amount: int) -> str:
        """Refund a customer."""
        fa.interrupt(reason=reason, context={"amount": amount})
        return "refunded"

    agent = fa.Agent(
        name="sdk-queues-refund",
        system_prompt="Use the refund tool for every refund.",
        llm=_llm(provider),
        tools=[fa.FunctionTool(name="refund", fn=refund)],
        checkpointer=fa.SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db")),
    )
    assert agent.run("Refund 50 dollars.", execution_id=run).status == "paused"
    return agent


def _events(tmp_path: Path) -> dict[tuple[str, str], tuple[int, dict[str, Any]]]:
    """``{(run, type): (synced, the event as sent)}`` after a drain."""
    from fastaiagent.trace.hitl_export import HitlEventStore, get_hitl_exporter

    get_hitl_exporter().export([])
    store = HitlEventStore()
    rows = store._db.fetchall("SELECT * FROM hitl_events ORDER BY created_at")
    store.close()
    return {
        (r["run_id"], r["event_type"]): (r["synced"], HitlEventStore._row_to_event(r).to_wire())
        for r in rows
    }


@pytest.mark.parametrize("provider", PROVIDERS)
def test_later_approvals_arrive_after_a_reason_with_a_zero_byte(
    provider: tuple[str, str], tmp_path: Path
) -> None:
    bad, later = _name("bad"), _name("later")
    _pause(provider, tmp_path, bad, "Refund for \x00 order 7")
    _pause(provider, tmp_path, later, "manager approval")
    events = _events(tmp_path)
    assert [synced for synced, _ in events.values()] == [1, 1]
    assert events[(bad, "paused")][1]["reason"] == "Refund for \ufffd order 7"
    for _, event in events.values():
        assert _holds("hitl/events", "events", event)


def test_an_approval_the_plane_refuses_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fastaiagent import Resume
    from fastaiagent._internal.async_utils import run_sync

    bad, later = _name("bad"), _name("later")
    agent = _pause(ANTHROPIC, tmp_path, bad, "manager approval")
    with caplog.at_level(logging.WARNING, logger="fastaiagent.trace.hitl_export"):
        approved = Resume(approved=True, metadata={"resolver": "r" * 300})
        assert run_sync(agent.aresume(bad, resume_value=approved)).status == "completed"
        _pause(ANTHROPIC, tmp_path, later, "manager approval")
        events = _events(tmp_path)

    assert {k: synced for k, (synced, _) in events.items()} == {
        (bad, "paused"): 1,
        (bad, "resolved"): 2,  # not sent, and not claimed to be
        (later, "paused"): 1,
    }
    said = _said(caplog, "fastaiagent.trace.hitl_export")
    assert len(said) == 1 and bad in said[0] and "resolver" in said[0], said


def test_a_wrong_key_and_an_outage_lose_no_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastaiagent.client import _connection
    from fastaiagent.trace.hitl_export import HitlEventExporter

    monkeypatch.setattr(HitlEventExporter, "_BACKOFF_BASE", 0.0)
    key, target = _connection.api_key, _connection.target
    runs = [_name("kept") for _ in range(2)]
    _connection.target = "http://127.0.0.1:9"
    for run in runs:
        _pause(ANTHROPIC, tmp_path, run, "manager approval")
    assert [synced for synced, _ in _events(tmp_path).values()] == [0, 0]

    _connection.target, _connection.api_key = target, "fa_k_not_a_key"
    assert [synced for synced, _ in _events(tmp_path).values()] == [0, 0]

    _connection.api_key = key
    events = _events(tmp_path)
    assert [synced for synced, _ in events.values()] == [1, 1]
    for _, event in events.values():
        assert _holds("hitl/events", "events", event)


# ── eval results ───────────────────────────────────────────────────────────


def _evaluated(provider: tuple[str, str], name: str, reason: str) -> str:
    """A real agent is evaluated by a scorer that quotes a customer comment."""
    from fastaiagent import Agent
    from fastaiagent.eval import Scorer, evaluate
    from fastaiagent.eval.results import record_gate_result
    from fastaiagent.eval.scorer import ScorerResult

    class Tone(Scorer):
        name = "tone"

        def score(self, *args: Any, **kwargs: Any) -> ScorerResult:
            return ScorerResult(score=1.0, passed=True, reason=reason)

    agent = Agent(name="sdk-queues-eval", system_prompt="Answer in one word.", llm=_llm(provider))
    run = evaluate(
        lambda q: agent.run(q).output,
        [{"input": "Say ok", "expected_output": "ok"}],
        scorers=[Tone()],
        run_name=name,
    )
    record_gate_result(run.run_id, gate_outcome="passed")
    return str(run.run_id)


def _drain_evals(tmp_path: Path) -> dict[str, int]:
    from fastaiagent.eval.platform_export import _drain_lock, _draining, get_eval_exporter

    get_eval_exporter().export([])
    while True:  # recording a verdict started a drain of its own
        with _drain_lock:
            if not _draining:
                break
    with sqlite3.connect(tmp_path / "local.db") as db:
        return dict(db.execute("SELECT run_id, synced FROM eval_runs").fetchall())


def _run_on_plane(run_id: str) -> bool:
    from fastaiagent.eval.platform_export import build_payloads

    return _holds("eval/runs/ingest", "runs", build_payloads(run_id=run_id)[0])


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("reason", [HALF, "Great \x00 service"], ids=["half-emoji", "zero-byte"])
def test_later_eval_runs_arrive_after_a_bad_reason(
    provider: tuple[str, str], reason: str, tmp_path: Path
) -> None:
    bad = _evaluated(provider, _name("bad"), reason)
    later = _evaluated(provider, _name("later"), "fine")
    assert _drain_evals(tmp_path) == {bad: 1, later: 1}
    assert _run_on_plane(bad) and _run_on_plane(later)


def test_later_eval_runs_arrive_after_a_name_the_plane_cannot_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fastaiagent.eval.platform_export import EvalRunExporter

    monkeypatch.setattr(EvalRunExporter, "_BACKOFF_BASE", 0.0)
    with caplog.at_level(logging.WARNING, logger="fastaiagent.eval.platform_export"):
        bad = _evaluated(ANTHROPIC, _name("long") + "-" + "n" * 300, "fine")
        later = _evaluated(ANTHROPIC, _name("later"), "fine")
        assert _drain_evals(tmp_path) == {bad: 0, later: 1}
    assert _run_on_plane(later)
    said = _said(caplog, "fastaiagent.eval.platform_export")
    assert len(said) == 1 and bad in said[0] and "HTTP 500" in said[0], said
