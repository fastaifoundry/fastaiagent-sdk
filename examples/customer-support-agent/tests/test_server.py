"""
server.py over HTTP, two users, no live model.

The model is the SDK's ``FunctionModel``: it records the conversation each call
was sent, so the test can assert what reached the model. Run from the example
directory (needs fastapi):

    pytest tests/
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

_HERE = Path(__file__).resolve().parent.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

ALICE = {"Authorization": "Bearer alice-token"}
BOB = {"Authorization": "Bearer bob-token"}


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("SUPPORT_API_TOKENS", raising=False)
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(tmp_path / "local.db"))
    import server
    from fastapi.testclient import TestClient

    from fastaiagent.testing import FunctionModel

    seen: list[str] = []

    def respond(messages):
        text = "\n".join(str(m.content) for m in messages)
        seen.append(text)
        last = str(messages[-1].content)
        if "boom" in last:
            raise RuntimeError("db password=hunter2 at /srv/secret.db")
        if "leak" in last:
            return "Write to carol@example.com"
        return "Noted."

    monkeypatch.setattr(server.agent, "llm", FunctionModel(respond))
    with TestClient(server.app, raise_server_exceptions=False) as client:
        yield client, seen


def test_two_users_do_not_share_a_conversation(served) -> None:
    client, seen = served
    assert (
        client.post("/chat", json={"query": "my card ends 4242"}, headers=ALICE).status_code == 200
    )
    assert client.post("/chat", json={"query": "hi, I am bob"}, headers=BOB).status_code == 200
    assert "4242" not in seen[-1]
    # Alice's own next turn still carries her history.
    assert client.post("/chat", json={"query": "and my order?"}, headers=ALICE).status_code == 200
    assert "4242" in seen[-1]
    assert "bob" not in seen[-1]


def test_identity_comes_from_the_token_not_the_body(served) -> None:
    client, _ = served
    r = client.post("/chat", json={"query": "hi", "user_email": "alice@acme.com"})
    assert r.status_code == 401


def test_a_guardrail_block_is_a_422_naming_the_guardrail(served) -> None:
    client, _ = served
    r = client.post("/chat", json={"query": "leak it"}, headers=ALICE)
    assert r.status_code == 422
    assert r.json()["error"] == "guardrail_blocked"
    assert "carol@example.com" not in r.text


def test_an_internal_error_does_not_reach_the_client(served) -> None:
    client, _ = served
    r = client.post("/chat", json={"query": "boom"}, headers=ALICE)
    assert r.status_code == 500
    assert "hunter2" not in r.text and "/srv" not in r.text
