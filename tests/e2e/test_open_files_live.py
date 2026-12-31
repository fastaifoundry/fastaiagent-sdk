"""Live gate for the 1.115.0 fix: a program that stays up does not run out of open files.

Real models. Each run on a new thread, as in many web servers, kept its database connections
open for good. So did a program connected to a plane that uses checkpoints. Every other case:
``tests/test_ended_threads_close_databases.py``.
"""

from __future__ import annotations

import gc
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
RUNS = 6


@pytest.fixture(autouse=True)
def _own_database(project_local_db: Path) -> Iterator[None]:
    import fastaiagent as fa

    require_env()
    fa.disconnect()
    yield
    fa.disconnect()


def _open_databases() -> int:
    gc.collect()  # one that nobody holds is closed here
    return sum(isinstance(thing, sqlite3.Connection) for thing in gc.get_objects())


def _agent(provider: tuple[str, str], store: Any) -> Any:
    import fastaiagent as fa

    vendor, model = provider
    if vendor == "anthropic":
        require_anthropic()

    def order(order_id: str) -> str:
        """Look up an order."""
        return f"order {order_id} has shipped"

    return fa.Agent(
        name="sdk-open-files",
        system_prompt="Look the order up, then answer in one short sentence.",
        llm=fa.LLMClient(provider=vendor, model=model),
        tools=[fa.FunctionTool(name="order", fn=order)],
        checkpointer=store,
    )


@pytest.mark.parametrize("provider", PROVIDERS)
def test_each_run_on_a_new_thread(provider: tuple[str, str], tmp_path: Path) -> None:
    import fastaiagent as fa

    agent = _agent(provider, fa.SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db")))
    statuses, opened = [], []
    for i in range(RUNS):
        thread = threading.Thread(
            target=lambda i=i: statuses.append(
                agent.run(f"Where is order {i}?", execution_id=f"r{i}").status
            )
        )
        thread.start()
        thread.join()
        opened.append(_open_databases())
    assert statuses == ["completed"] * RUNS
    assert opened[-1] <= opened[1] + 2, opened  # it was two more for each run


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_connected_program_with_checkpoints(provider: tuple[str, str], tmp_path: Path) -> None:
    require_platform()
    import fastaiagent as fa

    store = fa.SQLiteCheckpointer(db_path=str(tmp_path / "ckpt.db"))
    agent = _agent(provider, store)
    fa.connect(
        api_key=os.environ["FASTAIAGENT_API_KEY"],
        target=os.environ["FASTAIAGENT_TARGET"],
        export_traces=False,
        auto_register=False,
    )
    opened = []
    for i in range(RUNS):
        run = f"sdk-open-files-{os.getpid()}-{provider[0]}-{i}"
        assert agent.run(f"Where is order {i}?", execution_id=run).status == "completed"
        end = time.monotonic() + 30
        while store.fetch_unsynced(10):  # each one reaches the plane
            assert time.monotonic() < end, "not sent"
            time.sleep(0.2)
        opened.append(_open_databases())
    assert opened[-1] <= opened[1] + 2, opened  # it was about three more for each run
