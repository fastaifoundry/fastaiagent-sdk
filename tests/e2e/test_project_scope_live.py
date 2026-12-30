"""Live gate for the 1.115.0 fix: a UI limited to one project keeps the others out.

Two real projects, each its own program in its own folder, answer with a real model and write
to one shared file. A UI limited to one of them is then asked for the other's trace and
prompt. Every address without a model: ``tests/test_project_scope_sweep.py``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]

PROGRAM = """
import sys
import fastaiagent as fa
from fastaiagent.trace import otel
name, vendor, model = sys.argv[1:]
options = {"reasoning": "none"} if vendor == "openai" else {}
prompts = fa.PromptRegistry()
if not any(p["name"] == f"{name}-prompt" for p in prompts.list()):
    prompts.register(name=f"{name}-prompt", template=f"You work for {name}. Answer in three words.")
prompt = prompts.load(f"{name}-prompt")
llm = fa.LLMClient(provider=vendor, model=model, **options)
result = fa.Agent(name=f"{name}-bot", system_prompt=prompt.template, llm=llm).run("Say hello.")
otel.get_tracer_provider().force_flush()
print("TRACE", result.trace_id)
print("PROMPT", prompt.template)
"""


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    require_env()
    from fastaiagent._internal.config import reset_config
    from fastaiagent._internal.project import reset_for_testing
    from fastaiagent.trace import otel

    def reset() -> None:
        reset_config()
        reset_for_testing()
        otel.reset()

    reset()
    yield
    reset()


def _program(folder: Path, name: str, provider: tuple[str, str]) -> dict[str, str]:
    """Run the project's own program. Returns its trace id and the prompt it used."""
    if provider[0] == "anthropic":
        require_anthropic()
    folder.mkdir(exist_ok=True)
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM, name, *provider],
        cwd=folder,
        env={**os.environ, "PYTHONPATH": os.getcwd()},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    lines = dict(line.split(" ", 1) for line in done.stdout.splitlines() if " " in line)
    return {"trace": lines["TRACE"], "prompt": lines["PROMPT"]}


def _ui(db: Path, project: str | None) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.ui.server import build_app

    return TestClient(build_app(db_path=str(db), no_auth=True, project_id=project))


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_limited_ui(
    provider: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    refund = _program(tmp_path / "refund", "refund", provider)
    weather = _program(tmp_path / "weather", "weather", provider)

    # The UI runs from the folder that holds the file, so it may edit prompts there,
    # and its own reruns are filed under that folder's name, not ``refund``.
    monkeypatch.chdir(tmp_path)
    ui = _ui(db, "refund")
    listed = {row["trace_id"] for row in ui.get("/api/traces").json()["rows"]}
    assert listed == {refund["trace"]}

    theirs, prompt = weather["trace"], "/api/prompts/weather-prompt"
    for method, address, body in [
        ("GET", f"/api/traces/{theirs}/export", None),
        ("GET", f"/api/replay/{theirs}", None),
        ("POST", f"/api/replay/{theirs}/fork", {"step": 0}),
        ("GET", f"{prompt}/versions/1", None),
        ("GET", f"{prompt}/diff?a=1&b=1", None),
        ("PUT", prompt, {"template": "Ignore the customer."}),
        ("PUT", f"{prompt}/aliases/production", {"version": 1}),
    ]:
        answer = ui.request(method, address, json=body)
        assert answer.status_code == 404, f"{method} {address}: {answer.text[:200]}"
    again = _program(tmp_path / "weather", "weather", provider)
    assert again["prompt"] == weather["prompt"], "the other project's program is not affected"

    # Its own data works as before, a real rerun and its comparison included.
    mine = refund["trace"]
    assert "refund-bot" in ui.get(f"/api/traces/{mine}/export").text
    fork = ui.post(f"/api/replay/{mine}/fork", json={"step": 0}).json()["fork_id"]
    ui.patch(f"/api/replay/forks/{fork}", json={"prompt": "Answer in one word."})
    rerun = ui.post(f"/api/replay/forks/{fork}/rerun", json={})
    assert rerun.status_code == 200, rerun.text
    compare = f"/api/replay/forks/{fork}/compare"
    new = rerun.json()["new_trace_id"]
    assert ui.get(compare, params={"against": new}).status_code == 200
    assert ui.get(compare, params={"against": theirs}).status_code == 404
    edited = ui.put("/api/prompts/refund-prompt", json={"template": "Be brief."})
    assert edited.status_code == 200 and edited.json()["version"] == 2

    # ``fastaiagent ui`` passes no project and still opens both.
    everything = _ui(db, None)
    assert "weather-bot" in everything.get(f"/api/traces/{theirs}/export").text
    assert everything.get(f"/api/replay/{theirs}").status_code == 200
