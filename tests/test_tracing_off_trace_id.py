"""With tracing off there is no trace, so no result carries a trace id (1.115.0).

``agent.stream()``, a simulation and a runner tool job reported 32 zeros instead of ``None``. It
looks like an id: an app saved it or linked to it, and a gated evaluation over ``agent.stream()``
sent it to the control plane, where no such trace exists.

No mocks: the real ``openai`` client talks to :mod:`tests._sse_provider` over a socket.

Sweep: every way of running × tracing on/off. With tracing on, the id opens a saved trace.
Real models and the control plane: ``tests/e2e/test_tracing_off_trace_id_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import fastaiagent as fa
from fastaiagent._internal.config import reset_config
from fastaiagent.agent import Supervisor, Swarm, Worker
from fastaiagent.agent.middleware import AgentMiddleware
from fastaiagent.chain import Chain
from fastaiagent.eval import evaluate
from fastaiagent.eval.llm_judge import LLMJudge
from fastaiagent.eval.simulate import Scenario, SimulatedUser, simulate
from fastaiagent.runner.execute import execute_command
from fastaiagent.tool import FunctionTool
from fastaiagent.trace import TraceStore, otel
from tests._sse_provider import Reply, SSEProvider, openai_stream

TRACING = pytest.mark.parametrize("tracing", ["on", "off"])


@pytest.fixture(scope="module")
def running() -> Any:
    server = SSEProvider().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def server(
    running: SSEProvider, project_local_db: Path, tracing: str, monkeypatch: pytest.MonkeyPatch
) -> Any:
    for key in ("FASTAIAGENT_API_KEY", "FASTAIAGENT_TARGET"):
        monkeypatch.delenv(key, raising=False)
    if tracing == "off":
        monkeypatch.setenv("FASTAIAGENT_TRACE_ENABLED", "0")
    reset_config()
    otel.reset()
    return running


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


def _llm(server: SSEProvider) -> fa.LLMClient:
    return fa.LLMClient(
        provider="openai", model="gpt-5.4-mini", api_key="test", base_url=server.url + "/v1"
    )


def _agent(server: SSEProvider, name: str = "desk", **kwargs: Any) -> fa.Agent:
    return fa.Agent(name=name, system_prompt="Answer in one word.", llm=_llm(server), **kwargs)


def _supervisor(server: SSEProvider) -> Supervisor:
    worker = Worker(agent=_agent(server, "greeter"), role="greeter", description="says hello")
    return Supervisor(name="lead", llm=_llm(server), workers=[worker])


def _swarm(server: SSEProvider) -> Swarm:
    return Swarm(
        name="team",
        agents=[_agent(server, "first"), _agent(server, "second")],
        entrypoint="first",
        handoffs={"first": ["second"], "second": []},
    )


def _chain(server: SSEProvider) -> str | None:
    chain = Chain("greet", checkpoint_enabled=False)
    chain.add_node("hello", agent=_agent(server))
    return chain.execute({"message": "Say hello"}).trace_id


def _simulation(server: SSEProvider) -> str | None:
    """The id on the result; the one saved for the Simulations page must be the same."""
    server.script(_whole("Hello!"), _whole(json.dumps({"passed": True, "reasoning": "ok"})))
    scenario = Scenario(
        name="late parcel",
        user=SimulatedUser(script=["Where is parcel 42?"]),
        success_criteria=["The agent answers"],
        max_turns=2,
    )
    (result,) = simulate(scenario, _agent(server), judge=LLMJudge(llm=_llm(server))).results
    with sqlite3.connect(TraceStore.default()._db.db_path) as conn:
        assert conn.execute("SELECT trace_id FROM sim_cases").fetchall() == [(result.trace_id,)]
    return result.trace_id


def _runner_job(server: SSEProvider) -> str | None:
    def shout(text: str) -> str:
        return text.upper()

    FunctionTool(name="shout_1_115", fn=shout)  # registers itself for the runner
    job = {
        "tool_type": "connector",
        "connector": {"instance_id": "i-1", "action": "run", "fixed_params": {}},
        "exposed_name": "shout_1_115",
        "arguments": {"text": "hi"},
    }
    command = {"command_id": "t-1", "type": "tool_exec", "tenant": "d-1"}

    async def go() -> Any:
        return await asyncio.create_task(
            execute_command({**command, "payload": {"tool_exec": job, "hosted_server_id": "s-1"}})
        )

    done = asyncio.run(go())
    assert done.result == {"success": True, "result": "HI"}
    return done.trace_id


def _eval(way: str) -> Callable[[SSEProvider], str | None]:
    def run(server: SSEProvider) -> str | None:
        agent = _agent(server)
        (case,) = evaluate(
            lambda question: getattr(agent, way)(question),
            [{"input": "Say hello", "expected": "Hello!"}],
            scorers=["exact_match"],
            persist=False,
        ).cases
        return case.trace_id

    return run


WAYS: dict[str, Callable[[SSEProvider], str | None]] = {
    "agent.run": lambda s: _agent(s).run("Hi").trace_id,
    "agent.arun": lambda s: asyncio.run(_agent(s).arun("Hi")).trace_id,
    "agent.stream": lambda s: _agent(s).stream("Hi").trace_id,
    "supervisor.run": lambda s: _supervisor(s).run("Hi").trace_id,
    "supervisor.stream": lambda s: _supervisor(s).stream("Hi").trace_id,
    "swarm.run": lambda s: _swarm(s).run("Hi").trace_id,
    "swarm.stream": lambda s: _swarm(s).stream("Hi").trace_id,
    "chain.execute": _chain,
    "simulation": _simulation,
    "runner tool job": _runner_job,
    "eval of run": _eval("run"),
    "eval of stream": _eval("stream"),
}


@TRACING
@pytest.mark.parametrize("way", list(WAYS))
def test_a_trace_id_is_real_or_none(way: str, tracing: str, server: SSEProvider) -> None:
    server.script(
        Reply(events=openai_stream("Hel", "lo!")) if "stream" in way else _whole("Hello!")
    )
    trace_id = WAYS[way](server)
    if tracing == "off":
        assert trace_id is None
    else:
        assert trace_id and TraceStore().get_trace(trace_id).spans


@TRACING
def test_a_streamed_run_shows_its_middleware_the_same_id(tracing: str, server: SSEProvider) -> None:
    seen: list[str | None] = []

    class Note(AgentMiddleware):
        async def after_run(self, ctx: Any, result: Any) -> Any:
            seen.append(result.trace_id)
            return result

    server.script(Reply(events=openai_stream("Hello!")))
    result = _agent(server, middleware=[Note()]).stream("Hi")
    assert result.output == "Hello!"
    assert seen == [result.trace_id]
    assert (result.trace_id is None) == (tracing == "off")
