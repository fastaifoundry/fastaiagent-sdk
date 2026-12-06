"""A misspelt keyword is an error, not a silently ignored setting (1.111.0).

Found by the 2026-12 skills audit: coding assistants guess keyword names, and two
of the SDK's most-used constructors accepted any guess without a word.

* ``AgentConfig(max_steps=6)`` / ``AgentConfig(max_cost=0.05)`` built a config with
  no limit at all (pydantic's default ``extra="ignore"``): a run limit that does
  not limit, the worst way for a safety control to fail.
* ``LLMClient(modle="gpt-5-mini")`` ran the default model; ``tempature=0`` was
  dropped. ``**kwargs`` existed only to carry Bedrock's ``region``, which is now a
  real parameter.

``Agent.from_dict`` stays tolerant: a payload from the plane or another SDK version
may carry a config key this version does not know, and failing the pull over it
would be worse than dropping it with a warning.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import BaseModel, ValidationError

from fastaiagent import Agent, AgentConfig, LLMClient


@pytest.mark.parametrize(
    "guess",
    [
        {"max_steps": 6},
        {"max_cost": 0.05},
        {"timeout": 30},
        {"max_tokens_total": 1000},
    ],
)
def test_agent_config_refuses_a_guessed_keyword(guess: dict) -> None:
    with pytest.raises(ValidationError) as err:
        AgentConfig(**guess)
    assert next(iter(guess)) in str(err.value)


def test_agent_config_still_takes_every_real_field() -> None:
    cfg = AgentConfig(
        max_iterations=6,
        timeout_seconds=30,
        max_total_tokens=1000,
        max_cost_usd=0.05,
        tool_choice="auto",
        temperature=0,
        max_tokens=200,
        parallel_tools=True,
        max_parallel_tools=2,
        output_retries=1,
        guardrail_retries=0,
        strict_output=False,
        output_mode="auto",
    )
    assert (cfg.max_iterations, cfg.timeout_seconds, cfg.max_cost_usd) == (6, 30, 0.05)


def _agent(**kw) -> Agent:
    return Agent(
        name="kw-audit",
        system_prompt="s",
        llm=LLMClient(provider="openai", model="gpt-5-mini", api_key="k"),
        **kw,
    )


def test_from_dict_round_trips_an_agent_with_limits() -> None:
    agent = _agent(config=AgentConfig(max_iterations=4, max_cost_usd=0.5))
    back = Agent.from_dict(agent.to_dict())
    assert back.config.max_iterations == 4
    assert back.config.max_cost_usd == 0.5


def test_from_dict_takes_the_response_format_to_dict_adds(caplog) -> None:
    class Answer(BaseModel):
        text: str

    data = _agent(output_type=Answer).to_dict()
    assert "response_format" in data["config"]
    with caplog.at_level(logging.WARNING, logger="fastaiagent.agent.agent"):
        back = Agent.from_dict(data)
    assert back.config.max_iterations == 10
    assert not [r for r in caplog.records if "not known" in r.getMessage()]


def test_from_dict_drops_an_unknown_config_key_with_a_warning(caplog) -> None:
    data = _agent().to_dict()
    data["config"]["a_key_from_a_newer_sdk"] = True
    data["config"]["max_iterations"] = 3
    with caplog.at_level(logging.WARNING, logger="fastaiagent.agent.agent"):
        back = Agent.from_dict(data)
    assert back.config.max_iterations == 3
    warned = [r.getMessage() for r in caplog.records if "not known" in r.getMessage()]
    assert warned and "a_key_from_a_newer_sdk" in warned[0]


@pytest.mark.parametrize("guess", [{"modle": "gpt-5-mini"}, {"tempature": 0}, {"timeout": 5}])
def test_llm_client_refuses_a_guessed_keyword(guess: dict) -> None:
    with pytest.raises(TypeError) as err:
        LLMClient(provider="openai", model="gpt-5-mini", api_key="k", **guess)
    assert next(iter(guess)) in str(err.value)


def test_llm_client_region_is_a_parameter() -> None:
    client = LLMClient(provider="bedrock", model="m", region="eu-west-1")
    assert client.region == "eu-west-1"
    assert LLMClient.from_dict(client.to_dict()).region == "eu-west-1"
    assert LLMClient(provider="openai", model="gpt-5-mini", api_key="k").region is None


@pytest.mark.parametrize("provider", ["anthropic", "bedrock", "ollama"])
def test_a_provider_that_cannot_serve_the_default_model_needs_one(provider: str) -> None:
    """``LLMClient(provider="anthropic")`` used to build a client whose model was the
    OpenAI id ``gpt-4o-mini``: it failed only at the first call, with "model not found"."""
    with pytest.raises(ValueError, match="needs model="):
        LLMClient(provider=provider)
    with pytest.raises(ValueError, match="needs model="):
        LLMClient.from_dict({"provider": provider})
    assert LLMClient(provider=provider, model="m").model == "m"


@pytest.mark.parametrize("provider", ["openai", "azure", "custom"])
def test_an_openai_compatible_provider_keeps_the_default(provider: str) -> None:
    """An Azure deployment or an OpenAI-compatible gateway may serve ``gpt-4o-mini``."""
    client = LLMClient(provider=provider, base_url="https://gw.example/v1", api_key="k")
    assert client.model == "gpt-4o-mini"


def test_from_dict_without_a_model_gives_a_preset_its_own_default(monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "k")
    assert LLMClient.from_dict({"provider": "groq"}).model == LLMClient(provider="groq").model
    assert LLMClient.from_dict({"provider": "groq"}).model != "gpt-4o-mini"


def test_a_shareable_llm_config_still_builds_a_client() -> None:
    """Guardrail and chain-decision configs are ``LLMClient(**cfg)`` over the
    allowlist; every allowlisted field must still be a constructor parameter."""
    import inspect

    from fastaiagent._internal.scrub import LLM_CONFIG_FIELDS

    params = set(inspect.signature(LLMClient.__init__).parameters)
    assert LLM_CONFIG_FIELDS <= params, sorted(LLM_CONFIG_FIELDS - params)


def _recorded_agent_trace():
    import json

    from fastaiagent.trace.storage import SpanData, TraceData

    root = SpanData(
        span_id="root",
        trace_id="t-config",
        name="agent.bot",
        start_time="2026-12-05T00:00:00Z",
        end_time="2026-12-05T00:00:01Z",
        attributes={
            "agent.name": "bot",
            "agent.input": "hi",
            "agent.output": "hello",
            "agent.config": json.dumps({"max_iterations": 5, "temperature": 0.9}),
            "agent.tools": "[]",
            "agent.guardrails": "[]",
            "agent.llm.config": json.dumps({"provider": "openai", "model": "gpt-5-mini"}),
        },
    )
    return TraceData(
        trace_id="t-config",
        name="bot",
        start_time=root.start_time,
        end_time=root.end_time,
        spans=[root],
    )


@pytest.mark.parametrize("guess", ["model", "max_steps", "tempature"])
def test_a_replay_fork_refuses_a_config_key_agent_config_does_not_have(guess: str) -> None:
    """``modify_config(model="gpt-5")`` reran on the recorded model: the key went into
    the rebuilt agent's config, which dropped it, and the comparison looked real."""
    from fastaiagent.trace.replay import Replay

    forked = Replay(_recorded_agent_trace()).fork_at(0)
    with pytest.raises(TypeError, match=rf"\['{guess}'\].*It takes: .*max_iterations"):
        forked.modify_config(**{guess: 1})


def test_a_replay_fork_config_change_reaches_the_rebuilt_agent() -> None:
    from fastaiagent.trace.replay import Replay

    forked = Replay(_recorded_agent_trace()).fork_at(0).modify_config(max_iterations=2)
    agent_dict = forked._build_agent_dict(_recorded_agent_trace().spans[0])
    forked._apply_agent_modifications(agent_dict)
    config = Agent.from_dict(agent_dict).config
    assert (config.max_iterations, config.temperature) == (2, 0.9)
