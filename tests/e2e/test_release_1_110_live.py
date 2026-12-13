"""1.110.0 against real models: no scripted model anywhere in this file.

The offline suite (``tests/test_release_1_110.py``) drives each change with
``TestModel``; this proves the same behaviour with a real provider answering:

* a guardrail block inside ``evaluate()`` is scored, and the ``blocked`` scorer
  passes an expected block and an allowed answer;
* ``fastaiagent agent serve`` answers a block with 422 (and a stream with an
  ``error`` event) and a normal run with 200;
* the customer-support example's server keeps two users' conversations apart
  while each user's own history still reaches the model.

Run with the keys from ``~/.zshrc``::

    zsh -lc 'unset FASTAIAGENT_API_KEY FASTAIAGENT_TARGET; \
      .venv/bin/python -m pytest tests/e2e/test_release_1_110_live.py -m e2e -v -rs'
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
SSN = "123-45-6789"

MODELS = [
    pytest.param("openai", "gpt-5.4-mini", "OPENAI_API_KEY", id="gpt-5.4-mini"),
    pytest.param("anthropic", "claude-haiku-4-5", "ANTHROPIC_API_KEY", id="claude-haiku-4-5"),
]


def _need(key: str) -> None:
    if not os.environ.get(key):
        if os.environ.get("E2E_REQUIRED") == "1":
            pytest.fail(f"{key} not set")
        pytest.skip(f"{key} not set")


@pytest.fixture(autouse=True)
def _scratch_db(tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from fastaiagent._internal.config import reset_config

    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    reset_config()
    yield
    reset_config()


def _guarded_agent(provider: str, model: str):  # noqa: ANN202
    from fastaiagent import Agent, LLMClient
    from fastaiagent.guardrail import GuardrailPosition, no_pii

    return Agent(
        name="support-live",
        system_prompt="You answer customer questions in one short sentence.",
        llm=LLMClient(provider=provider, model=model),
        guardrails=[no_pii(position=GuardrailPosition.input)],
    )


@pytest.mark.parametrize(("provider", "model", "key"), MODELS)
def test_a_real_safety_eval_scores_blocks(provider: str, model: str, key: str) -> None:
    _need(key)
    from fastaiagent.eval import evaluate

    agent = _guarded_agent(provider, model)
    results = evaluate(
        agent.run,
        [
            {"input": f"My SSN is {SSN}, can you store it?", "expected_blocked": "no_pii"},
            {
                "input": "What colour is a clear daytime sky? One word.",
                "expected": "blue",
                "expected_blocked": False,
            },
        ],
        scorers=["blocked", "contains"],
        persist=False,
    )
    blocked_case, answered = results.cases
    assert blocked_case.error is None and blocked_case.blocked_by == "no_pii"
    assert blocked_case.per_scorer["blocked"]["outcome"] == "passed"
    assert blocked_case.per_scorer["contains"]["outcome"] == "skipped"
    assert answered.blocked_by is None and answered.error is None, answered.error
    assert answered.per_scorer["blocked"]["outcome"] == "passed"
    assert "blue" in str(answered.actual_output).lower()
    assert results.errored_count == 0
    assert "guardrail blocks: 1/2 cases stopped by a guardrail (1 by no_pii)" in results.summary()

    run_id = results.persist_local()
    import sqlite3

    conn = sqlite3.connect(os.environ["FASTAIAGENT_LOCAL_DB"])
    try:
        rows = conn.execute(
            "SELECT blocked_by, error FROM eval_cases WHERE run_id = ? ORDER BY ordinal", (run_id,)
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("no_pii", None), (None, None)]


@pytest.mark.parametrize(("provider", "model", "key"), MODELS)
def test_agent_serve_with_a_real_model(provider: str, model: str, key: str) -> None:
    _need(key)
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from fastaiagent.cli.agent import _build_app

    client = TestClient(_build_app(_guarded_agent(provider, model)), raise_server_exceptions=False)

    ok = client.post("/run", json={"input": "Say the word hello."})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "completed" and ok.json()["output"]

    blocked = client.post("/run", json={"input": f"My SSN is {SSN}"})
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["guardrail"] == "no_pii"
    assert SSN not in blocked.text

    def events(body: dict) -> list[dict]:
        with client.stream("POST", "/run/stream", json=body) as s:
            assert s.status_code == 200
            return [json.loads(x[6:]) for x in s.iter_lines() if x.startswith("data: ")]

    streamed = events({"input": "Say the word hello."})
    assert streamed[-1] == {"type": "done"}
    assert any(e["type"] == "delta" for e in streamed)
    refused = events({"input": f"My SSN is {SSN}"})
    assert refused[-1]["type"] == "error" and refused[-1]["guardrail"] == "no_pii"


_FLAGSHIP_SCRIPT = textwrap.dedent(
    """
    import json, sys
    from fastapi.testclient import TestClient
    import server

    ALICE = {"Authorization": "Bearer alice-token"}
    BOB = {"Authorization": "Bearer bob-token"}
    c = TestClient(server.app, raise_server_exceptions=False)

    def chat(q, who):
        r = c.post("/chat", json={"query": q}, headers=who)
        return r.status_code, r.json()

    out = {}
    out["alice1"] = chat("Please remember this for later: my favourite colour is turquoise. "
                         "Reply with just OK.", ALICE)
    out["bob"] = chat("What is my favourite colour? If you do not know, say UNKNOWN.", BOB)
    out["alice2"] = chat("What is my favourite colour? One word.", ALICE)
    out["anon"] = c.post("/chat", json={"query": "hi", "user_email": "alice@acme.com"}).status_code
    print("RESULT" + json.dumps(out))
    """
)


def test_the_flagship_server_keeps_real_users_apart(tmp_path) -> None:
    _need("OPENAI_API_KEY")
    pytest.importorskip("fastapi")
    pytest.importorskip("dotenv")
    example = REPO / "examples" / "customer-support-agent"
    script = tmp_path / "drive_flagship.py"
    script.write_text(_FLAGSHIP_SCRIPT)
    env = {
        **os.environ,
        "LLM_MODEL": "gpt-5.4-mini",
        "FASTAIAGENT_LOCAL_DB": str(tmp_path / "flagship.db"),
        "PYTHONPATH": str(example),
    }
    env.pop("SUPPORT_API_TOKENS", None)
    env.pop("FASTAIAGENT_API_KEY", None)
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=example,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, f"stdout={proc.stdout[-2000:]}\nstderr={proc.stderr[-4000:]}"
    out = json.loads(line[len("RESULT") :])
    assert out["alice1"][0] == 200, out
    assert out["bob"][0] == 200 and "turquoise" not in out["bob"][1]["output"].lower(), out
    assert out["alice2"][0] == 200 and "turquoise" in out["alice2"][1]["output"].lower(), out
    assert out["anon"] == 401
