"""Live gate for the 1.115.0 fix: ``metadata={...}`` given to a streamed run is saved.

Real OpenAI and Claude models. Each streamed way is compared with the same kind of run that was
not streamed, which always kept its labels. The last check reads them back from the control plane.
Every way and value type: ``tests/test_stream_metadata.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

MODELS = {"openai": "gpt-5.4-mini", "anthropic": "claude-haiku-5-5"}
PROVIDERS = pytest.mark.parametrize("provider", list(MODELS))
ASK = "Say hello."


@pytest.fixture
def db(project_local_db: Path) -> Iterator[Path]:
    require_env()
    require_anthropic()
    import fastaiagent as fa

    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _targets(provider: str) -> dict[str, Any]:
    import fastaiagent as fa
    from fastaiagent.agent import Supervisor, Swarm, Worker

    def llm() -> Any:
        return fa.LLMClient(provider=provider, model=MODELS[provider])

    def agent(name: str) -> Any:
        return fa.Agent(name=name, system_prompt="Answer in one word.", llm=llm())

    worker = Worker(agent=agent("greeter"), role="greeter", description="says hello")
    return {
        "agent": agent("sdk-desk"),
        "supervisor": Supervisor(name="sdk-desk", llm=llm(), workers=[worker]),
        "swarm": Swarm(
            name="sdk-team",
            agents=[agent("sdk-desk"), agent("sdk-second")],
            entrypoint="sdk-desk",
            handoffs={"sdk-desk": ["sdk-second"], "sdk-second": []},
        ),
    }


async def _read(events: AsyncIterator[Any]) -> None:
    async for _ in events:
        pass


WAYS: dict[str, Callable[[Any, dict[str, Any]], Any]] = {
    "arun": lambda target, labels: asyncio.run(target.arun(ASK, metadata=labels)),
    "stream": lambda target, labels: target.stream(ASK, metadata=labels),
    "astream": lambda target, labels: asyncio.run(_read(target.astream(ASK, metadata=labels))),
}
CASES = [
    (kind, way)
    for kind in ("agent", "supervisor", "swarm")
    for way in WAYS
    if (kind, way) != ("swarm", "stream")  # it has no ``metadata`` argument
]


def _labelled(spans: list[Any], name: Callable[[Any], str], value: str) -> list[str]:
    return [name(s) for s in spans if value in json.dumps(s, default=str)]


@PROVIDERS
def test_a_streamed_run_keeps_its_labels(provider: str, db: Path) -> None:
    from fastaiagent.trace import TraceStore

    store, targets = TraceStore(db_path=str(db)), _targets(provider)
    for kind, way in CASES:
        customer = f"acme-{uuid.uuid4().hex[:8]}"
        WAYS[way](targets[kind], {"customer": customer, "ticket": 4271})
        found = store.search(customer)
        assert len(found) == 1, f"{kind}.{way}: a search for the label finds the run"
        steps = {
            s.name: (
                s.attributes["fastaiagent.meta.customer"],
                s.attributes["fastaiagent.meta.ticket"],
            )
            for s in store.get_trace(found[0].trace_id).spans
            if "fastaiagent.meta.customer" in s.attributes
        }
        assert steps["agent.sdk-desk"] == (customer, 4271), f"{kind}.{way}"


@PROVIDERS
def test_the_control_plane_gets_them(provider: str, db: Path) -> None:
    require_platform()
    import fastaiagent as fa
    from fastaiagent._platform.api import get_platform_api
    from fastaiagent.trace import TraceStore

    def connect() -> None:
        fa.connect(
            api_key=os.environ["FASTAIAGENT_API_KEY"],
            target=os.environ["FASTAIAGENT_TARGET"],
            auto_register=False,
        )

    connect()
    store, targets, sent = TraceStore(db_path=str(db)), _targets(provider), {}
    for kind, way in CASES:
        customer = f"acme-{uuid.uuid4().hex[:8]}"
        WAYS[way](targets[kind], {"customer": customer})
        (trace,) = store.search(customer)
        sent[f"{kind}.{way}"] = (trace.trace_id, customer)
    fa.disconnect()  # sends what is queued
    connect()

    missing = dict(sent)
    deadline = time.monotonic() + 40
    while missing and time.monotonic() < deadline:
        for case, (trace_id, customer) in list(missing.items()):
            try:
                trace = get_platform_api().get(f"/public/v1/traces/{trace_id}")
            except Exception:  # not there yet
                continue
            if "agent.sdk-desk" in _labelled(trace["spans"], lambda s: s["name"], customer):
                del missing[case]
        time.sleep(1)
    assert not missing, "the plane has no labels for these runs"
