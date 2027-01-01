"""Live gate for ``PromptRegistry.get(slug, label=...)`` (1.115.0): Deploy and Roll back in the
console decide what an agent says.

A real plane (wire v1.13) and real OpenAI and Claude models. The test does what a person does in
the console, through the same routes: save versions, deploy, roll back. Its prompts are named per
run and deleted at the end. What the plane cannot be asked to do here (go down, ignore the label)
is in ``tests/test_prompt_label.py``.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import plane_admin, require_anthropic, require_env, require_platform

pytestmark = pytest.mark.e2e

MODELS = {"openai": "gpt-5.4-mini", "anthropic": "claude-haiku-5-5"}
ASK = "Where is my order?"


def _says(word: str) -> str:
    return f"You are a support agent. Answer in one short sentence that ends with the word {word}."


class _Console:
    """One prompt on the plane, edited as its author edits it in the console."""

    def __init__(self, admin: Any, headers: dict[str, str], project_id: str) -> None:
        self.slug = f"e2e-label-{uuid.uuid4().hex[:8]}"
        self._admin, self._headers = admin, headers
        self._project = {"project_id": project_id}
        self._post("", slug=self.slug, name=self.slug, **self._project)

    def _post(self, path: str, query: dict[str, str] | None = None, **body: Any) -> dict[str, Any]:
        reply = self._admin.post(
            f"/api/v1/prompts{path}",
            params={**self._project, **(query or {})},
            headers=self._headers,
            json=body,
        )
        assert reply.status_code in (200, 201), f"{path}: {reply.status_code} {reply.text[:200]}"
        return dict(reply.json())

    def save(self, text: str, branch: str = "main") -> dict[str, Any]:
        return self.save_content({"format": "plain", "text": text}, branch)

    def save_content(self, content: dict[str, Any], branch: str = "main") -> dict[str, Any]:
        return self._post(
            f"/{self.slug}/versions", content=content, change_summary="e2e", branch=branch
        )

    def deploy(self, version: dict[str, Any], label: str = "production") -> None:
        self._post(f"/{self.slug}/deploy", version_id=version["id"], environment=label)

    def roll_back(self, label: str = "production") -> None:
        self._post(f"/{self.slug}/rollback", {"environment": label})

    def version_of(self, trace_id: str) -> str:
        """The version the plane linked the trace to, once it has the trace."""
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            reply = self._admin.get(f"/api/v1/traces/{trace_id}/spans", headers=self._headers)
            spans = reply.json() if reply.status_code == 200 else []
            linked = {s["prompt_ref"]["prompt_version_id"] for s in spans if s.get("prompt_ref")}
            if linked:
                (version_id,) = linked
                return str(version_id)
            time.sleep(1)
        raise AssertionError(f"the plane linked trace {trace_id} to no prompt version")

    def delete(self) -> None:
        gone = self._admin.delete(
            f"/api/v1/prompts/{self.slug}",
            params={**self._project, "permanent": "true"},
            headers=self._headers,
        )
        assert gone.status_code == 204, f"{self.slug} was not deleted: {gone.text[:200]}"


@pytest.fixture
def console(project_local_db: Path) -> Iterator[_Console]:
    require_env()
    require_platform()
    import fastaiagent as fa
    from fastaiagent.client import _connection

    base = os.environ["FASTAIAGENT_TARGET"].rstrip("/")
    admin, headers, _ = plane_admin(base, purpose="deploying a prompt needs a console session.")
    fa.disconnect()
    fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"], target=base, auto_register=False)
    assert _connection.project_id, "the plane did not name the key's project"
    prompt = _Console(admin, headers, _connection.project_id)
    try:
        yield prompt
    finally:
        fa.disconnect()
        prompt.delete()


@pytest.mark.parametrize("provider", list(MODELS))
def test_deploy_and_roll_back_decide_what_an_agent_says(provider: str, console: _Console) -> None:
    require_anthropic()
    import fastaiagent as fa
    from fastaiagent.prompt import PromptRegistry
    from fastaiagent.trace.platform_export import PlatformSpanExporter

    registry = PromptRegistry()

    def handle() -> tuple[str, str]:
        """An app's request handler: the prompt is asked for on each request."""
        agent = fa.Agent(
            name="e2e-label-support",
            system_prompt=registry.get(console.slug, label="production"),
            llm=fa.LLMClient(provider=provider, model=MODELS[provider]),
        )
        result = agent.run(ASK)
        PlatformSpanExporter().export([])
        return result.output, str(result.trace_id)

    v1 = console.save(_says("KIWI"))
    console.deploy(v1)
    v2 = console.save(_says("MANGO"))

    answers = []
    answers.append((handle(), "KIWI", v1))  # v2 is saved, and nobody deployed it
    assert registry.get(console.slug).version == 2  # without a label: the newest, as always
    console.deploy(v2)
    answers.append((handle(), "KIWI", v1))  # within five minutes
    registry.refresh(console.slug)
    answers.append((handle(), "MANGO", v2))
    console.roll_back()
    registry.refresh(console.slug)
    answers.append((handle(), "KIWI", v1))

    for (output, _), word, _ in answers:
        assert word in output.upper(), (output, word)
    for (_, trace_id), _, version in answers:
        assert console.version_of(trace_id) == version["id"]


def test_a_branch_version_is_linked_by_its_id(console: _Console) -> None:
    """Both versions are number 1: only the id says which one ran."""
    import fastaiagent as fa
    from fastaiagent.prompt import PromptRegistry
    from fastaiagent.trace.platform_export import PlatformSpanExporter

    main, branch = console.save(_says("KIWI")), console.save(_says("MANGO"), branch="exp")
    assert main["version"] == branch["version"] == 1
    console.deploy(branch, "staging")

    prompt = PromptRegistry().get(console.slug, label="staging")
    agent = fa.Agent(
        name="e2e-label-branch",
        system_prompt=prompt,
        llm=fa.LLMClient(provider="openai", model=MODELS["openai"]),
    )
    result = agent.run(ASK)
    PlatformSpanExporter().export([])

    assert "MANGO" in result.output.upper()
    assert console.version_of(str(result.trace_id)) == branch["id"]


def test_nothing_runs_in_the_place_of_a_deployed_text(console: _Console) -> None:
    from fastaiagent._internal.errors import PromptError, PromptNotFoundError
    from fastaiagent.prompt import PromptRegistry

    registry = PromptRegistry()
    registry.register(console.slug, "a local prompt of the same name")
    v1 = console.save(_says("KIWI"))

    with pytest.raises(PromptNotFoundError, match="not deployed anywhere"):
        registry.get(console.slug, label="production")
    console.deploy(v1, "staging")
    with pytest.raises(PromptNotFoundError, match="It is deployed to: staging"):
        registry.get(console.slug, label="production")
    assert registry.get(console.slug, label="staging").version_id == v1["id"]
    with pytest.raises(PromptNotFoundError, match="not found"):
        registry.get(f"{console.slug}-other", label="production")

    chat = console.save_content(
        {
            "format": "chat",
            "messages": [
                {"role": "system", "content": "Be kind."},
                {"type": "placeholder", "name": "conversation"},
            ],
        }
    )
    console.deploy(chat)
    with pytest.raises(PromptError, match="chat prompt"):
        registry.get(console.slug, label="production")
