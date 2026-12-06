"""Everything user code is told to import has a public import path (1.111.0).

The 2026-12 skills audit found the skill telling coding assistants to import 15
exceptions from ``fastaiagent._internal.errors`` (the only place they lived), and
four built-in scorers (``RegexMatch`` the one that must be built by hand) importable
only from ``fastaiagent.eval.builtins``.
"""

from __future__ import annotations

import inspect

import fastaiagent
from fastaiagent._internal import errors
from fastaiagent.eval import builtins as eval_builtins


def _classes(module, base: type) -> dict[str, type]:
    return {
        name: obj
        for name, obj in vars(module).items()
        if inspect.isclass(obj)
        and issubclass(obj, base)
        and obj.__module__ == module.__name__
        and not name.startswith("_")
    }


def test_every_sdk_exception_is_exported_from_fastaiagent() -> None:
    found = _classes(errors, BaseException)
    assert "MaxIterationsError" in found  # the sweep sees the module's classes
    for name, cls in found.items():
        assert getattr(fastaiagent, name, None) is cls, f"fastaiagent.{name} is not exported"
        assert name in fastaiagent.__all__, f"{name} missing from fastaiagent.__all__"


def test_every_builtin_scorer_is_exported_from_fastaiagent_eval() -> None:
    import fastaiagent.eval as fa_eval
    from fastaiagent.eval.scorer import Scorer

    found = _classes(eval_builtins, Scorer)
    assert {"RegexMatch", "LengthBetween", "Latency", "CostUnder"} <= set(found)
    for name, cls in found.items():
        assert getattr(fa_eval, name, None) is cls, f"fastaiagent.eval.{name} is not exported"
        assert name in fa_eval.__all__


def test_a_public_exception_catches_what_a_real_run_raises() -> None:
    """A tool loop that never ends raises the exception the public name catches."""
    import pytest

    from fastaiagent import Agent, AgentConfig, FunctionTool, MaxIterationsError
    from fastaiagent.testing.models import FunctionModel

    def again() -> str:
        return "again"

    agent = Agent(
        name="loops",
        llm=FunctionModel(lambda messages: ("", [{"name": "again", "arguments": {}}])),
        tools=[FunctionTool(name="again", fn=again)],
        config=AgentConfig(max_iterations=2),
    )
    with pytest.raises(MaxIterationsError):
        agent.run("go")
