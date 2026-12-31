"""Live gate for the 1.115.0 fix: with tracing off, no result carries a trace id.

Real OpenAI and Claude models. ``agent.stream()``, a simulation and a runner tool job reported 32
zeros; the first reached the control plane through a gated evaluation. With tracing on, every id
opens a saved trace. Every way of running: ``tests/test_tracing_off_trace_id.py``.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

MODELS = {"openai": "gpt-5.4-mini", "anthropic": "claude-haiku-5-5"}
PROVIDERS = pytest.mark.parametrize("provider", list(MODELS))
TRACING = pytest.mark.parametrize("tracing", ["on", "off"])
ASK = "Say hello."


@pytest.fixture
def db(project_local_db: Path, tracing: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    require_anthropic()
    import fastaiagent as fa
    from fastaiagent._internal.config import reset_config
    from fastaiagent.eval.platform_export import get_eval_exporter
    from fastaiagent.trace import otel

    if tracing == "off":
        monkeypatch.setenv("FASTAIAGENT_TRACE_ENABLED", "0")
    reset_config()
    otel.reset()
    fa.disconnect()
    # The sender keeps the store it opened first; each test has its own local.db.
    get_eval_exporter().shutdown()
    yield project_local_db
    fa.disconnect()
    get_eval_exporter().shutdown()


def _llm(provider: str) -> Any:
    import fastaiagent as fa

    return fa.LLMClient(provider=provider, model=MODELS[provider])


def _agent(provider: str, name: str = "sdk-ids") -> Any:
    import fastaiagent as fa

    return fa.Agent(name=name, system_prompt="Answer in one word.", llm=_llm(provider))


def _supervisor(provider: str) -> Any:
    from fastaiagent.agent import Supervisor, Worker

    worker = Worker(agent=_agent(provider, "greeter"), role="greeter", description="says hello")
    return Supervisor(name="sdk-ids-lead", llm=_llm(provider), workers=[worker])


def _swarm(provider: str) -> Any:
    from fastaiagent.agent import Swarm

    return Swarm(
        name="sdk-ids-team",
        agents=[_agent(provider, "first"), _agent(provider, "second")],
        entrypoint="first",
        handoffs={"first": ["second"], "second": []},
    )


def _simulation(provider: str) -> str | None:
    from fastaiagent.eval.llm_judge import LLMJudge
    from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate

    scenario = Scenario(
        name="late parcel",
        user=SimulatedUser(script=["Where is parcel 42?"]),
        success_criteria=["The agent answers"],
        max_turns=2,
    )
    (result,) = simulate(
        scenario, _agent(provider), judge=LLMJudge(llm=_llm(provider)), persist=False
    ).results
    assert result.error is None
    return result.trace_id


WAYS: dict[str, Callable[[str], str | None]] = {
    "agent.run": lambda p: _agent(p).run(ASK).trace_id,
    "agent.arun": lambda p: asyncio.run(_agent(p).arun(ASK)).trace_id,
    "agent.stream": lambda p: _agent(p).stream(ASK).trace_id,
    "supervisor.stream": lambda p: _supervisor(p).stream(ASK).trace_id,
    "swarm.stream": lambda p: _swarm(p).stream(ASK).trace_id,
    "simulation": _simulation,
}


@TRACING
@PROVIDERS
def test_a_trace_id_is_real_or_none(provider: str, tracing: str, db: Path) -> None:
    from fastaiagent.trace import TraceStore

    ids = {way: call(provider) for way, call in WAYS.items()}
    if tracing == "off":
        assert ids == dict.fromkeys(WAYS)
        return
    store = TraceStore(db_path=str(db))
    assert all(ids.values()), ids
    assert all(store.get_trace(trace_id).spans for trace_id in ids.values())


@pytest.mark.parametrize("tracing", ["off"])
@PROVIDERS
def test_the_control_plane_gets_no_fake_id(provider: str, tracing: str, db: Path) -> None:
    """A gated evaluation over ``agent.stream()``: what is sent, and that the plane took it."""
    require_platform()
    import fastaiagent as fa
    from fastaiagent.eval import evaluate
    from fastaiagent.eval.gate import gate
    from fastaiagent.eval.platform_export import build_payloads
    from fastaiagent.eval.results import record_gate_result

    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        auto_register=False,
    )
    results = evaluate(
        _agent(provider).stream,
        [{"input": ASK, "expected": "Hello"}],
        scorers=["exact_match"],
        run_name=f"sdk-ids-{uuid.uuid4().hex[:8]}",
    )
    verdict = gate(results, fail_under=["exact_match.pass_rate=0.0"])
    record_gate_result(results.run_id, gate_outcome=verdict.outcome)
    (payload,) = build_payloads(run_id=results.run_id, db_path=str(db))
    assert [case["trace_id"] for case in payload["cases"]] == [None]

    fa.disconnect()  # sends what is queued
    deadline = time.monotonic() + 20
    synced: tuple[Any, ...] | None = None
    while synced != (1,) and time.monotonic() < deadline:
        with sqlite3.connect(db) as conn:
            synced = conn.execute(
                "SELECT synced FROM eval_runs WHERE run_id = ?", (results.run_id,)
            ).fetchone()
        time.sleep(0.5)
    assert synced == (1,), "the plane did not confirm the evaluation"
