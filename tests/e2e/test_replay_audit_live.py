"""Live gates for the 1.115.0 replay fixes (audit D1–D9, claude_files/replay_audit_2026-12-29).

Every test drives a real model, and each fails on 1.114.0 by reproducing the bug it
names, except three guards that pass on both: the D8 test pins documented behaviour
(that fix was to the docs), and the two "same calls with new ids" tests check that
comparing tool calls does not report a divergence where there is none.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

# Module level: a tool's ``ctx: RunContext`` is found with get_type_hints, which
# cannot see a name imported inside the test under ``from __future__ import annotations``.
from fastaiagent.agent.context import RunContext
from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

OPENAI = ("openai", "gpt-5.4-mini")
ANTHROPIC = ("anthropic", "claude-haiku-5-5")
PROVIDERS = [pytest.param(OPENAI, id="openai"), pytest.param(ANTHROPIC, id="anthropic")]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastaiagent._internal.config import reset_config
    from fastaiagent.trace import otel

    db = tmp_path / "local.db"
    monkeypatch.setenv("FASTAIAGENT_LOCAL_DB", str(db))
    monkeypatch.delenv("FASTAIAGENT_TRACE_DB_PATH", raising=False)
    monkeypatch.delenv("FASTAIAGENT_TRACE_FULL_IMAGES", raising=False)
    monkeypatch.delenv("FASTAIAGENT_REPLAY_TOOL_POLICY", raising=False)
    reset_config()
    otel.reset()
    yield db
    otel.reset()
    reset_config()


def _llm(provider: tuple[str, str]) -> Any:
    from fastaiagent import LLMClient

    name, model = provider
    if name == "anthropic":
        require_anthropic()
        return LLMClient(provider=name, model=model)
    return LLMClient(provider=name, model=model, reasoning="none")


def _spans(trace_id: str) -> list[Any]:
    from fastaiagent.trace import TraceStore

    return TraceStore.default().get_trace(trace_id).spans


def _tool_spans(trace_id: str, name: str) -> list[Any]:
    return [s for s in _spans(trace_id) if s.name == f"tool.{name}"]


def _orders_agent(provider: tuple[str, str], prompt: str) -> Any:
    from fastaiagent import Agent, FunctionTool

    def lookup_order(order_id: str) -> str:
        """Look an order up in the shipping system."""
        return "status: shipped"

    return Agent(
        name="orders",
        system_prompt=prompt,
        llm=_llm(provider),
        tools=[FunctionTool(name="lookup_order", fn=lookup_order, replay_class="read_only")],
    )


DONE_PROMPT = "Call lookup_order for the user's order, then reply with exactly the word DONE."


# ── D9: steps_executed counts what the rerun ran ───────────────────────────


def test_d9_steps_executed_counts_the_reruns_own_spans(world: Path) -> None:
    require_env()
    from fastaiagent.trace.replay import Replay

    r = _orders_agent(OPENAI, DONE_PROMPT).run("Check order 1042.")
    replay = Replay.load(r.trace_id)
    last = len(replay.steps()) - 1
    for step in (0, last):
        rerun = replay.fork_at(step).with_tool_policy("block", allow=["lookup_order"]).rerun()
        assert rerun.steps_executed == len(_spans(rerun.trace_id)), step


# ── D6: the RunContext check runs in every mode ────────────────────────────


def test_d6_recorded_error_mode_refuses_a_context_tool_without_context(world: Path) -> None:
    require_env()
    from fastaiagent import Agent, FunctionTool
    from fastaiagent._internal.errors import ReplayError
    from fastaiagent.trace.replay import Replay

    def account_balance(ctx: RunContext, currency: str) -> str:
        """The signed-in user's balance in the given currency."""
        return f"{ctx.state['user']} has 120.50 {currency}"

    agent = Agent(
        name="bank",
        system_prompt="Use account_balance (currency EUR) and state the balance in one sentence.",
        llm=_llm(OPENAI),
        tools=[FunctionTool(name="account_balance", fn=account_balance, replay_class="read_only")],
    )
    r = agent.run("What's my balance?", context=RunContext(state={"user": "alice"}))

    def fork() -> Any:
        return (
            Replay.load(r.trace_id)
            .fork_at(0)
            .with_determinism("recorded", on_miss="error")
            .with_tool_policy("block", allow=["account_balance"])
        )

    with pytest.raises(ReplayError, match="RunContext"):
        fork().rerun()

    rerun = fork().with_context(RunContext(state={"user": "alice"})).rerun()
    (tool,) = _tool_spans(rerun.trace_id, "account_balance")
    assert tool.attributes.get("tool.status") == "ok"
    assert rerun.new_output == rerun.original_output


# ── D5: compare() sees changed tool arguments ──────────────────────────────


@pytest.mark.parametrize("provider", PROVIDERS)
def test_d5_compare_reports_a_changed_tool_argument(world: Path, provider: Any) -> None:
    require_env()
    from fastaiagent.trace.replay import Replay

    r = _orders_agent(provider, DONE_PROMPT).run("Check order 1042.")
    fixed = (
        Replay.load(r.trace_id)
        .fork_at(0)
        .modify_prompt(
            "Call lookup_order for the user's order; always pass the id with the 'ORD-' "
            "prefix (e.g. ORD-1). Then reply with exactly the word DONE."
        )
        .with_tool_policy("block", allow=["lookup_order"])
    )
    rerun = fixed.rerun()
    (tool,) = _tool_spans(rerun.trace_id, "lookup_order")
    assert "ORD-" in str(tool.attributes.get("tool.args")), "the model ignored the prompt fix"

    cmp = fixed.compare(rerun)
    first_llm = next(i for i, s in enumerate(cmp.original_steps) if s.span_name.startswith("llm."))
    assert cmp.diverged_at == first_llm
    (diff,) = cmp.tool_diffs
    assert diff.name == "lookup_order"
    assert diff.original_arguments == {"order_id": "1042"}
    assert diff.new_arguments["order_id"].startswith("ORD-")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_d5_same_calls_with_new_ids_are_not_a_divergence(world: Path, provider: Any) -> None:
    require_env()
    from fastaiagent.trace.replay import Replay

    r = _orders_agent(provider, DONE_PROMPT).run("Check order 1042.")
    forked = Replay.load(r.trace_id).fork_at(0).with_tool_policy("block", allow=["lookup_order"])
    rerun = forked.rerun()

    def call_ids(trace_id: str) -> list[str]:
        llm = next(s for s in _spans(trace_id) if s.name.startswith("llm."))
        return [c["id"] for c in json.loads(llm.attributes["gen_ai.response.tool_calls"])]

    assert call_ids(r.trace_id) != call_ids(rerun.trace_id), "providers mint a new id per call"
    cmp = forked.compare(rerun)
    first_llm = next(i for i, s in enumerate(cmp.original_steps) if s.span_name.startswith("llm."))
    assert cmp.diverged_at != first_llm
    assert cmp.tool_diffs == []


# ── D1: a tool's own model calls have their own recorded queue ─────────────


def _support_with_expert(provider: tuple[str, str]) -> Any:
    """A parent agent whose tool runs a sub-agent that has a tool of its own."""
    from fastaiagent import Agent, FunctionTool

    def search_policy(topic: str) -> str:
        """Search the refunds policy handbook."""
        return "Refunds take exactly 14 business days."

    expert = Agent(
        name="expert",
        system_prompt=(
            "You are the refunds policy expert. Always call search_policy first, then answer "
            "in one short sentence that starts with 'EXPERT:'."
        ),
        llm=_llm(provider),
        tools=[FunctionTool(name="search_policy", fn=search_policy, replay_class="read_only")],
    )

    async def ask_expert(question: str) -> str:
        """Ask the refunds policy expert a question."""
        return str((await expert.arun(question)).output)

    return Agent(
        name="support",
        system_prompt=(
            "You answer customer questions. You MUST call ask_expert before answering. "
            "Reply in one short sentence that starts with 'SUPPORT:'."
        ),
        llm=_llm(provider),
        tools=[FunctionTool(name="ask_expert", fn=ask_expert, replay_class="read_only")],
    )


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("tool", ["blocked", "stubbed", "allowed"])
def test_d1_a_sub_agents_turns_stay_with_its_tool(world: Path, provider: Any, tool: str) -> None:
    require_env()
    from fastaiagent.trace.replay import Replay

    r = _support_with_expert(provider).run("How long does a refund take?")
    assert str(r.output).startswith("SUPPORT:"), r.output
    assert any(s.name == "agent.expert" for s in _spans(r.trace_id))

    forked = Replay.load(r.trace_id).fork_at(0).with_determinism("recorded", on_miss="error")
    if tool == "stubbed":
        forked = forked.with_tool_stub("ask_expert", returns="Refunds take 14 business days.")
    elif tool == "allowed":
        # Policy 'error' refuses a rerun whose recorded turns call a tool it was not
        # given. The expert's search_policy is the expert's, not this agent's.
        forked = forked.with_tool_policy("error", allow=["ask_expert"])
    rerun = forked.rerun()
    assert rerun.new_output == rerun.original_output, rerun.new_output

    llm_spans = [s for s in _spans(rerun.trace_id) if s.name.startswith("llm.")]
    assert all(s.attributes.get("replay.mode") == "recorded" for s in llm_spans)
    expert_ran = any(s.name == "agent.expert" for s in _spans(rerun.trace_id))
    assert expert_ran is (tool == "allowed")
    if tool == "allowed":
        assert len(llm_spans) == len([s for s in _spans(r.trace_id) if s.name.startswith("llm.")])


# ── D3: a streamed run replays as the agent that ran ───────────────────────


SHIPPING_PROMPT = (
    "You are the shipping desk. Always call lookup_order for the user's order, then "
    "answer in one sentence that quotes the status."
)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("mode", ["live", "recorded"])
def test_d3_a_streamed_run_replays_as_itself(world: Path, provider: Any, mode: str) -> None:
    require_env()
    from fastaiagent.trace.replay import Replay

    streamed = _orders_agent(provider, SHIPPING_PROMPT).stream("Where is order 1042?")
    original = _spans(streamed.trace_id)
    assert original[0].attributes.get("agent.streamed") is True

    forked = (
        Replay.load(streamed.trace_id)
        .fork_at(0)
        .with_tool_policy("block", allow=["lookup_order"])
        .with_determinism(mode)
    )
    rerun = forked.rerun()
    assert rerun.tool_dispositions == {"lookup_order": "live"}
    new = _spans(rerun.trace_id)
    original_llm = sorted({s.name for s in original if s.name.startswith("llm.")})
    assert sorted({s.name for s in new if s.name.startswith("llm.")}) == original_llm
    root = new[0].attributes
    assert root["agent.system_prompt"] == SHIPPING_PROMPT
    tools = _tool_spans(rerun.trace_id, "lookup_order")
    assert tools and all(t.attributes.get("tool.status") == "ok" for t in tools)
    if mode == "recorded":
        assert rerun.new_output == rerun.original_output
    else:
        assert "shipped" in str(rerun.new_output).lower()


# ── D2: a run that had middleware is not rerun without it by accident ──────

PII_INPUT = "Please email jane.doe@example.com or call 415-555-0100 about my refund."


def _sent_to_model(trace_id: str) -> str:
    return " ".join(
        str(s.attributes.get("gen_ai.request.messages") or "")
        for s in _spans(trace_id)
        if s.name.startswith("llm.")
    )


@pytest.mark.parametrize("provider", PROVIDERS)
def test_d2_redact_pii_holds_in_the_rerun(world: Path, provider: Any) -> None:
    require_env()
    from fastaiagent import Agent
    from fastaiagent._internal.errors import ReplayError
    from fastaiagent.agent.middleware import RedactPII
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay

    agent = Agent(
        name="intake",
        system_prompt="Repeat the user's contact details back to them in one sentence.",
        llm=_llm(provider),
        middleware=[RedactPII()],
    )
    r = agent.run(PII_INPUT)
    assert "jane.doe@example.com" not in _sent_to_model(r.trace_id)

    traces_before = len(TraceStore.default().list_traces())
    with pytest.raises(ReplayError, match=r"middleware \['redact_pii'\]"):
        Replay.load(r.trace_id).fork_at(0).rerun()
    assert len(TraceStore.default().list_traces()) == traces_before, "refused after a model call"

    kept = Replay.load(r.trace_id).fork_at(0).with_middleware([RedactPII()]).rerun()
    sent = _sent_to_model(kept.trace_id)
    assert sent and "jane.doe@example.com" not in sent and "415-555-0100" not in sent
    root = TraceStore.default().get_trace(kept.trace_id).spans[0].attributes
    assert "middleware" not in root.get("fastaiagent.replay.modifications", [])

    dropped = Replay.load(r.trace_id).fork_at(0).with_middleware([]).rerun()
    root = TraceStore.default().get_trace(dropped.trace_id).spans[0].attributes
    assert "middleware" in root["fastaiagent.replay.modifications"]


def test_d2_tool_budget_holds_in_the_rerun(world: Path) -> None:
    require_env()
    from fastaiagent import Agent, FunctionTool
    from fastaiagent.agent.middleware import ToolBudget
    from fastaiagent.trace.replay import Replay

    def lookup_order(order_id: str) -> str:
        """Look one order up."""
        return f"order {order_id}: shipped"

    def agent() -> Any:
        return Agent(
            name="budgeted",
            system_prompt=(
                "Look up EACH order the user lists with lookup_order, one call per order, "
                "then summarise in one sentence."
            ),
            llm=_llm(OPENAI),
            tools=[FunctionTool(name="lookup_order", fn=lookup_order, replay_class="read_only")],
            middleware=[ToolBudget(max_calls=1)],
        )

    def ran(trace_id: str) -> int:
        return sum(
            1
            for s in _tool_spans(trace_id, "lookup_order")
            if s.attributes.get("tool.status") == "ok"
        )

    r = agent().run("Check orders 1001 and 1002.")
    assert ran(r.trace_id) == 1
    rerun = (
        Replay.load(r.trace_id)
        .fork_at(0)
        .with_middleware([ToolBudget(max_calls=1)])
        .with_tool_policy("block", allow=["lookup_order"])
        .rerun()
    )
    assert ran(rerun.trace_id) == 1


# ── D7: a rerun runs the agent's own tool, never another of the same name ──


def _dhl(order_id: str) -> str:
    """Look an order up in carrier A's system."""
    return f"order {order_id}: shipped via DHL"


def _fedex(order_id: str) -> str:
    """Look an order up in carrier B's system."""
    return f"order {order_id}: shipped via FedEx"


def test_d7_python_refuses_another_agents_same_name_tool(world: Path) -> None:
    require_env()
    from fastaiagent import Agent, FunctionTool
    from fastaiagent.trace.replay import Replay

    prompt = "Always call lookup_order for the order, then answer in one sentence."
    carrier_a = Agent(
        name="carrier_a",
        system_prompt=prompt,
        llm=_llm(OPENAI),
        tools=[FunctionTool(name="lookup_order", fn=_dhl)],
    )
    r = carrier_a.run("Where is order 1042?")
    assert "DHL" in str(r.output)
    # Another agent in the same process registers its own lookup_order last.
    Agent(name="carrier_b", llm=_llm(OPENAI), tools=[FunctionTool(name="lookup_order", fn=_fedex)])

    rerun = (
        Replay.load(r.trace_id).fork_at(0).with_tool_policy("block", allow=["lookup_order"]).rerun()
    )
    assert rerun.tool_dispositions == {"lookup_order": "blocked"}
    assert "FedEx" not in str(rerun.new_output)
    (tool,) = _tool_spans(rerun.trace_id, "lookup_order")[:1]
    assert "a different tool named 'lookup_order'" in str(tool.attributes.get("tool.error"))

    fixed = (
        Replay.load(r.trace_id)
        .fork_at(0)
        .with_tool_override("lookup_order", carrier_a.tools[0])
        .rerun()
    )
    assert "DHL" in str(fixed.new_output)


UI_AGENTS = '''
from fastaiagent import Agent, LLMClient
from fastaiagent.agent.middleware import RedactPII
from fastaiagent.tool.function import FunctionTool

PROMPT = "Always call the lookup tool for the order, then answer in one sentence."


def _dhl(order_id: str) -> str:
    """Look an order up in carrier A's system."""
    return f"order {order_id}: shipped via DHL"


def _fedex(order_id: str) -> str:
    """Look an order up in carrier B's system."""
    return f"order {order_id}: shipped via FedEx"


def _warehouse(order_id: str) -> str:
    """Look an order up in the warehouse system."""
    return f"order {order_id}: packed in warehouse 7"


def _llm():
    return LLMClient(provider="openai", model="gpt-5.4-mini", reasoning="none")


carrier_a = Agent(name="carrier_a", system_prompt=PROMPT, llm=_llm(),
                  tools=[FunctionTool(name="lookup_order", fn=_dhl)])
carrier_b = Agent(name="carrier_b", system_prompt=PROMPT, llm=_llm(),
                  tools=[FunctionTool(name="lookup_order", fn=_fedex)])
warehouse = Agent(name="warehouse", system_prompt=PROMPT, llm=_llm(),
                  tools=[FunctionTool(name="lookup_warehouse", fn=_warehouse, register=False)])
intake = Agent(name="intake", llm=_llm(), middleware=[RedactPII()],
               system_prompt="Repeat the user's contact details back in one sentence.")
'''


def test_d7_d2_the_local_ui_reruns_with_the_registered_agent(world: Path) -> None:
    """The real ``fastaiagent ui start --agent …`` server, driven over HTTP."""
    require_env()
    import importlib.util
    import os
    import socket
    import subprocess
    import sys
    import time

    import httpx

    agents_file = world.parent / "ui_agents.py"
    agents_file.write_text(UI_AGENTS)
    spec = importlib.util.spec_from_file_location("ui_agents_e2e", agents_file)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    trace_a = mod.carrier_a.run("Where is order 1042?").trace_id
    trace_w = mod.warehouse.run("Where is order 1042?").trace_id
    trace_i = mod.intake.run(PII_INPUT).trace_id

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cmd = [
        sys.executable,
        "-m",
        "fastaiagent.cli.main",
        "ui",
        "start",
        "--no-auth",
        "--no-open",
        "--db",
        str(world),
        "--port",
        str(port),
    ]
    for name in ("carrier_a", "carrier_b", "warehouse"):
        cmd += ["--agent", f"{agents_file}:{name}"]
    env = {**os.environ, "FASTAIAGENT_LOCAL_DB": str(world)}
    server = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}/api/replay"
    try:
        with httpx.Client(timeout=120) as http:
            for _ in range(120):
                try:
                    if http.get(f"{base}/{trace_a}").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.5)
            else:
                raise AssertionError("the UI server did not start")

            def rerun(trace_id: str, mods: dict[str, Any]) -> httpx.Response:
                fork = http.post(f"{base}/{trace_id}/fork", json={"step": 0}).json()["fork_id"]
                assert http.patch(f"{base}/forks/{fork}", json=mods).status_code == 200
                return http.post(f"{base}/forks/{fork}/rerun")

            for trace_id, tool, expect in (
                (trace_a, "lookup_order", "DHL"),
                (trace_w, "lookup_warehouse", "warehouse 7"),
            ):
                (choice,) = http.get(f"{base}/{trace_id}").json()["tools"]
                assert choice["live_available"] is True, choice
                res = rerun(trace_id, {"tool_policy": "block", "allow_tools": [tool]})
                assert res.status_code == 200, res.text
                body = res.json()
                assert body["tool_dispositions"] == {tool: "live"}
                assert expect in str(body["new_output"]), body["new_output"]

            # intake is not registered with this UI: its middleware cannot be supplied.
            loaded = http.get(f"{base}/{trace_i}").json()
            assert loaded["middleware"]["supplied"] is False
            assert loaded["middleware"]["recorded"]
            refused = rerun(trace_i, {})
            assert refused.status_code == 400 and "with_middleware" in refused.text
            assert rerun(trace_i, {"without_middleware": True}).status_code == 200
    finally:
        server.terminate()
        server.wait(timeout=20)


# ── D4: a multimodal input is rerun with its media, not a text summary ─────


def _code() -> str:
    """A random 4-digit code. A model that was sent only the text summary of an
    image cannot guess it: with a coloured square, one guessed "blue" on 1.114.0."""
    import secrets

    return str(1000 + secrets.randbelow(9000))


def _code_png(code: str) -> bytes:
    import io

    from PIL import Image as PILImage
    from PIL import ImageDraw, ImageFont

    image = PILImage.new("RGB", (420, 160), "white")
    ImageDraw.Draw(image).text((30, 20), code, fill="black", font=ImageFont.load_default(96))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


CODE_PROMPT = "Answer with the number shown in the image and nothing else."
CODE_QUESTION = "What number is in this image?"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_d4_an_image_read_from_a_file_is_rerun_with_the_image(
    world: Path, tmp_path: Path, provider: Any
) -> None:
    require_env()
    from fastaiagent import Agent, Image
    from fastaiagent.trace.replay import Replay

    code = _code()
    png = tmp_path / "code.png"
    png.write_bytes(_code_png(code))
    agent = Agent(name="looker", system_prompt=CODE_PROMPT, llm=_llm(provider))
    r = agent.run([CODE_QUESTION, Image.from_file(png)])
    assert code in str(r.output), r.output

    rerun = Replay.load(r.trace_id).fork_at(0).rerun()
    assert code in str(rerun.new_output), rerun.new_output


def test_d4_bytes_from_the_app_need_a_resolver_or_a_kept_copy(world: Path) -> None:
    require_env()
    import fastaiagent as fa
    from fastaiagent import Agent, Image
    from fastaiagent._internal.errors import ReplayError
    from fastaiagent.trace import TraceStore, set_attachment_resolver
    from fastaiagent.trace.replay import Replay

    code = _code()
    png = _code_png(code)
    agent = Agent(name="looker", system_prompt=CODE_PROMPT, llm=_llm(OPENAI))
    r = agent.run([CODE_QUESTION, Image.from_bytes(png, "image/png")])
    assert code in str(r.output), r.output

    traces_before = len(TraceStore.default().list_traces())
    with pytest.raises(ReplayError, match="set_attachment_resolver"):
        Replay.load(r.trace_id).fork_at(0).rerun()
    assert len(TraceStore.default().list_traces()) == traces_before, "refused after a model call"

    store = {"uploads/7": png}  # where the app keeps what users send
    set_attachment_resolver(lambda ref: store["uploads/7"] if ref.type == "image" else None)
    try:
        resolved = Replay.load(r.trace_id).fork_at(0).rerun()
    finally:
        set_attachment_resolver(None)
    assert code in str(resolved.new_output), resolved.new_output

    kept_code = _code()
    fa.config.trace_full_images = True
    try:
        kept_run = agent.run([CODE_QUESTION, Image.from_bytes(_code_png(kept_code), "image/png")])
    finally:
        fa.config.trace_full_images = False
    assert kept_code in str(kept_run.output), kept_run.output
    kept = Replay.load(kept_run.trace_id).fork_at(0).rerun()
    assert kept_code in str(kept.new_output), kept.new_output


def test_d4_a_csv_file_part_is_rerun_with_the_file(world: Path, tmp_path: Path) -> None:
    require_env()
    from fastaiagent import Agent, File
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay

    code = _code()
    csv = tmp_path / "offices.csv"
    csv.write_text(f"city,door_code\nLisbon,{_code()}\nOslo,{code}\nCairo,{_code()}\n")
    agent = Agent(
        name="reader",
        system_prompt="Answer from the attached file with just the value.",
        llm=_llm(ANTHROPIC),  # OpenAI's Chat Completions refuses inline text/csv
    )
    r = agent.run(["What is the door code in Oslo?", File.from_path(csv)])
    assert code in str(r.output), r.output
    root = TraceStore.default().get_trace(r.trace_id).spans[0].attributes
    assert root["fastaiagent.input.media_count"] == 1, "a File part left no attachment"

    rerun = Replay.load(r.trace_id).fork_at(0).rerun()
    assert code in str(rerun.new_output), rerun.new_output


# ── D8: the fork step is a label; compare() reads the whole run ────────────


def test_d8_the_fork_step_does_not_change_compare(world: Path) -> None:
    require_env()
    from fastaiagent.trace import TraceStore
    from fastaiagent.trace.replay import Replay

    r = _orders_agent(OPENAI, DONE_PROMPT).run("Check order 1042.")
    replay = Replay.load(r.trace_id)
    last = len(replay.steps()) - 1
    rerun = replay.fork_at(last).with_tool_policy("block", allow=["lookup_order"]).rerun()
    root = TraceStore.default().get_trace(rerun.trace_id).spans[0]
    assert root.attributes["fastaiagent.replay.fork_step"] == last
    assert len(_spans(rerun.trace_id)) == len(replay.steps())  # it ran from the top
    first = replay.fork_at(0).compare(rerun).model_dump()
    assert replay.fork_at(last).compare(rerun).model_dump() == first
