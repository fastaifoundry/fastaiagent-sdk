"""Agent simulation — multi-turn scenario testing.

A :class:`Scenario` drives a multi-turn conversation between a
:class:`SimulatedUser` (an LLM persona or a fixed script) and the agent under
test, then a judge scores the full transcript against natural-language success
criteria (and optional failure criteria).

This reuses existing primitives rather than inventing new infrastructure:

* the agent under test is a native :class:`~fastaiagent.agent.agent.Agent`
  (auto-wrapped via the additive ``messages=`` param) or any callable adapter
  ``(messages) -> str | AgentResult``;
* the judge is a thin use of :class:`~fastaiagent.eval.llm_judge.LLMJudge`
  (one call per criterion);
* concurrency mirrors :func:`~fastaiagent.eval.evaluate.aevaluate`
  (an ``asyncio.Semaphore`` + ``asyncio.gather``);
* persistence mirrors :class:`~fastaiagent.eval.results.EvalResults`
  (``sim_runs`` / ``sim_cases`` tables, the same local.db).

Relationship to neighbours: **Replay** debugs past traces; **evaluate()**
scores fixed input→output pairs; **simulate()** stress-tests multi-turn
behavior on synthetic conversations.

For deterministic tests, inject ``TestModel`` / ``FunctionModel`` (real
``LLMClient`` subclasses) as the ``llm`` for the agent, the simulated user, and
the judge — the whole multi-turn run then has no network and no mocks.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastaiagent._internal.async_utils import run_sync
from fastaiagent.eval._scoring import guardrail_block
from fastaiagent.llm.message import AssistantMessage, Message, UserMessage

if TYPE_CHECKING:
    from fastaiagent.agent.agent import Agent
    from fastaiagent.eval.decision_judge import DecisionJudge
    from fastaiagent.eval.llm_judge import LLMJudge
    from fastaiagent.llm.client import LLMClient


# An agent adapter receives the running transcript as ``list[Message]`` (prior
# turns + the latest user message last) and returns reply text, an object with
# an ``.output`` attribute (e.g. ``AgentResult``), or an awaitable of either.
AgentAdapter = Callable[[list[Message]], str | Any | Awaitable[Any]]


# --------------------------------------------------------------------------- #
# Public dataclasses
# --------------------------------------------------------------------------- #


@dataclass
class TranscriptTurn:
    """One turn in a simulated conversation."""

    turn_index: int
    role: str  # "user" | "assistant"
    content: str
    trace_id: str | None = None
    #: The guardrail that blocked this assistant turn (1.110.0). The turn's
    #: ``content`` is then a marker saying so, which is what the simulated user
    #: and the judge see, and the conversation goes on.
    blocked_by: str | None = None
    #: The tools the agent called on this turn, in order (1.111.0): each a
    #: ``{"name", "arguments"}`` dict with the tool's ``"output"`` or its
    #: ``"error"``. The judge reads them with the reply; the simulated user does
    #: not, as a real user sees only the reply. Empty on a user turn, a blocked
    #: turn and an adapter's turn that returns plain text.
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "turn_index": self.turn_index,
            "role": self.role,
            "content": self.content,
            "trace_id": self.trace_id,
        }
        if self.blocked_by:
            out["blocked_by"] = self.blocked_by
        if self.tool_calls:
            out["tool_calls"] = self.tool_calls
        return out


@dataclass
class CriterionVerdict:
    """The judge's verdict on a single criterion."""

    criterion: str
    kind: str  # "success" | "failure"
    passed: bool  # True == the desired state holds (criterion met / failure absent)
    reason: str | None = None
    errored: bool = False
    """The judge could not run on this criterion (1.89.0). ``passed`` is then
    False whatever the kind: an errored *failure* criterion used to be inverted
    into "the failure did not happen", a pass."""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "criterion": self.criterion,
            "kind": self.kind,
            "passed": self.passed,
            "reason": self.reason,
        }
        if self.errored:
            out["errored"] = True
        return out


class SimulatedUser:
    """Produces the next user message in a simulated conversation.

    Exactly one of ``persona`` or ``script`` must be given:

    * ``persona`` — a natural-language description; an LLM role-plays the user,
      generating each turn from the transcript so far. Reply ``"END"`` (or the
      model deciding to stop) ends the conversation early.
    * ``script`` — a fixed list of user messages, returned one per turn; when
      exhausted, the conversation ends.

    ``llm`` is the model used for the persona path (ignored for scripts).
    """

    def __init__(
        self,
        *,
        persona: str | None = None,
        script: list[str] | None = None,
        llm: LLMClient | None = None,
    ) -> None:
        if (persona is None) == (script is None):
            raise ValueError("SimulatedUser requires exactly one of `persona` or `script`.")
        self.persona = persona
        self.script: list[str] | None = list(script) if script is not None else None
        self._llm = llm

    async def anext(self, transcript: list[TranscriptTurn]) -> str | None:
        """Return the next user message, or ``None`` to end the conversation.

        A script's position is the number of user turns already in
        ``transcript`` (1.89.0). It was a counter on the instance that never
        reset, so running the same ``Scenario`` twice (a baseline, then a
        candidate) gave the second run an empty conversation, and concurrent
        runs shared one cursor.
        """
        if self.script is not None:
            idx = sum(1 for t in transcript if t.role == "user")
            return self.script[idx] if idx < len(self.script) else None
        return await self._generate(transcript)

    async def _generate(self, transcript: list[TranscriptTurn]) -> str | None:
        from fastaiagent.llm import LLMClient, SystemMessage
        from fastaiagent.llm import UserMessage as _UserMessage

        llm = self._llm or LLMClient()
        system = (
            "You are role-playing a human user in a conversation with an AI "
            f"agent. Your persona: {self.persona}\n\n"
            "Write ONLY the user's next message — no narration, no quotes. "
            "If the conversation has reached a natural end or your goal is "
            "satisfied, reply with exactly END."
        )
        convo = (
            _format_transcript(transcript, with_tool_calls=False)
            or "(no messages yet — open the conversation)"
        )
        response = await llm.acomplete([SystemMessage(system), _UserMessage(convo)])
        text = (response.content or "").strip()
        if not text or text.upper() == "END":
            return None
        return text


@dataclass
class Scenario:
    """A multi-turn test case for an agent."""

    name: str
    user: SimulatedUser
    success_criteria: list[str]
    failure_criteria: list[str] = field(default_factory=list)
    max_turns: int = 6  # hard cap on total user + assistant turns


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #


@dataclass
class SimulationResult:
    """The outcome of one scenario run."""

    scenario_name: str
    passed: bool
    transcript: list[TranscriptTurn]
    verdicts: list[CriterionVerdict]
    trace_id: str | None = None
    #: Why the conversation could not finish, or ``None``. Set when the agent
    #: paused on a turn (an approval policy or ``interrupt()``): the scenario
    #: stops there, is not judged, and counts as not passed (1.78.0).
    error: str | None = None

    @property
    def success_criteria(self) -> list[str]:
        return [v.criterion for v in self.verdicts if v.kind == "success"]

    @property
    def failure_criteria(self) -> list[str]:
        return [v.criterion for v in self.verdicts if v.kind == "failure"]


class SimulationResults:
    """Results of a :func:`simulate` run — parallels ``EvalResults``."""

    def __init__(self, results: list[SimulationResult], *, agent_name: str | None = None):
        self.results = results
        self.agent_name = agent_name
        # Populated by ``persist_local()`` so callers can deep-link the UI.
        self.run_id: str | None = None
        self.db_path: str | None = None
        # The run's own times, set by ``simulate()`` (1.107.0). The run was
        # saved with the save time as both, so it had no duration.
        self.started_at: str | None = None
        self.finished_at: str | None = None

    @property
    def pass_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def fail_count(self) -> int:
        """Scenarios judged and failed (1.89.0). An errored scenario was not
        judged, so it is in :attr:`errored_count`, not here; it still counts
        as not passed in :attr:`pass_rate` (D15)."""
        return sum(1 for r in self.results if not r.passed and not r.error)

    @property
    def pass_rate(self) -> float:
        return (self.pass_count / len(self.results)) if self.results else 0.0

    @property
    def errored_count(self) -> int:
        """Scenarios that could not finish (see :attr:`SimulationResult.error`)."""
        return sum(1 for r in self.results if r.error)

    def summary(self) -> str:
        # Plain ASCII (1.111.0): ✓ / ✗ / ⊘ raised UnicodeEncodeError when the
        # summary was printed to a Windows stdout that is piped (cp1252).
        lines = ["Simulation Results", "=" * 50]
        for r in self.results:
            status = "ERROR" if r.error else ("PASS" if r.passed else "FAIL")
            lines.append(f"[{status}] {r.scenario_name} ({len(r.transcript)} turns)")
            if r.error:
                lines.append(f"    ! {r.error}")
            blocks = [t.blocked_by for t in r.transcript if t.blocked_by]
            if blocks:
                by = ", ".join(sorted(set(blocks)))
                lines.append(f"    {len(blocks)} agent turn(s) blocked by a guardrail ({by})")
            for v in r.verdicts:
                mark = "error" if v.errored else ("pass" if v.passed else "fail")
                lines.append(f"    [{mark}] ({v.kind}) {v.criterion}")
        lines.append("-" * 50)
        lines.append(
            f"{self.pass_count}/{len(self.results)} passed (pass_rate={self.pass_rate:.0%})"
        )
        if self.errored_count:
            lines.append(
                f"errored: {self.errored_count}/{len(self.results)} scenarios did not "
                f"finish or could not be judged (no verdict, counted as not passed)"
            )
        return "\n".join(lines)

    def export(self, path: str | Path, format: str = "json") -> None:
        """Export results to a JSON file."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = [
            {
                "scenario_name": r.scenario_name,
                "passed": r.passed,
                "trace_id": r.trace_id,
                "transcript": [t.to_dict() for t in r.transcript],
                "verdicts": [v.to_dict() for v in r.verdicts],
                "error": r.error,
            }
            for r in self.results
        ]
        path.write_text(json.dumps(data, indent=2))

    def persist_local(
        self,
        *,
        db_path: str | Path | None = None,
        run_name: str | None = None,
        agent_name: str | None = None,
    ) -> str:
        """Persist this run to the unified local.db.

        Writes one row to ``sim_runs`` and one per scenario to ``sim_cases``.
        Returns the generated ``run_id`` so callers can correlate / deep-link.
        """
        from fastaiagent._internal.config import get_config
        from fastaiagent._internal.project import safe_get_project_id
        from fastaiagent.eval.results import _without_credentials
        from fastaiagent.ui.db import init_local_db

        resolved = Path(db_path) if db_path is not None else Path(get_config().local_db_path)
        run_id = uuid.uuid4().hex
        timestamp = datetime.now(tz=timezone.utc).isoformat()
        pid = safe_get_project_id()
        agent = agent_name or self.agent_name

        db = init_local_db(resolved)
        try:
            db.execute(
                """INSERT INTO sim_runs
                   (run_id, run_name, agent_name, scenario_count, pass_count,
                    fail_count, pass_rate, started_at, finished_at, metadata,
                    project_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    run_name,
                    agent,
                    len(self.results),
                    self.pass_count,
                    self.fail_count,
                    self.pass_rate,
                    self.started_at or timestamp,
                    self.finished_at or timestamp,
                    # D15 (1.89.0): the denominator stays every scenario; the
                    # errored ones are counted here so the UI can show them.
                    json.dumps({"errored_count": self.errored_count}),
                    pid,
                ),
            )
            for ordinal, r in enumerate(self.results):
                db.execute(
                    """INSERT INTO sim_cases
                       (case_id, run_id, ordinal, scenario_name, passed,
                        criteria, per_criterion, transcript, trace_id, project_id,
                        error)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        uuid.uuid4().hex,
                        run_id,
                        ordinal,
                        r.scenario_name,
                        1 if r.passed else 0,
                        json.dumps(
                            {
                                "success": r.success_criteria,
                                "failure": r.failure_criteria,
                            }
                        ),
                        json.dumps(
                            [
                                {**v.to_dict(), "reason": _without_credentials(v.reason)}
                                for v in r.verdicts
                            ]
                        ),
                        json.dumps([t.to_dict() for t in r.transcript]),
                        r.trace_id,
                        pid,
                        _without_credentials(r.error),
                    ),
                )
        finally:
            db.close()
        self.run_id = run_id
        self.db_path = str(resolved)
        return run_id


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


#: How much of a tool call's arguments, and of its result, the judge is shown.
_TOOL_TEXT_LIMIT = 500


def _clip(text: str) -> str:
    return text if len(text) <= _TOOL_TEXT_LIMIT else text[:_TOOL_TEXT_LIMIT] + "…"


def _tool_call_line(call: dict[str, Any]) -> str:
    args = _clip(json.dumps(call.get("arguments") or {}, default=str))
    if "error" in call:
        result = "error: " + _clip(str(call["error"]))
    else:
        result = _clip(str(call.get("output", "")))
    return f"tool call: {call.get('name', '')}({args}) -> {result}"


def _format_transcript(transcript: list[TranscriptTurn], *, with_tool_calls: bool = True) -> str:
    """Render the transcript as readable role-prefixed lines.

    With ``with_tool_calls`` (the judge, ``harden()``), an assistant turn's tool
    calls come first, a ``tool call:`` line each, since they ran before the reply
    (1.111.0). Before, the judge read the replies alone and could fail a
    criterion about tool use for an agent that did call the tool. The simulated
    user is shown the conversation without them: a real user sees only replies.
    """
    lines: list[str] = []
    for t in transcript:
        if with_tool_calls:
            lines.extend(_tool_call_line(c) for c in t.tool_calls)
        lines.append(f"{t.role}: {t.content}")
    return "\n".join(lines)


def _turn_tool_calls(result: Any) -> list[dict[str, Any]]:
    """The tool calls on an agent's turn, read from its ``AgentResult`` (or an
    adapter's result with a ``tool_calls`` list of the same records)."""
    calls = getattr(result, "tool_calls", None)
    if not isinstance(calls, list):
        return []
    out: list[dict[str, Any]] = []
    for c in calls:
        if not isinstance(c, dict):
            continue
        call: dict[str, Any] = {
            "name": str(c.get("tool_name") or c.get("name") or ""),
            "arguments": c.get("arguments") or {},
        }
        if c.get("error") is not None:
            call["error"] = str(c["error"])
        elif "output" in c:
            call["output"] = c["output"] if isinstance(c["output"], str) else str(c["output"])
        out.append(call)
    return out


def _transcript_to_messages(transcript: list[TranscriptTurn]) -> list[Message]:
    """Convert transcript turns to LLM ``Message`` objects."""
    out: list[Message] = []
    for t in transcript:
        if t.role == "assistant":
            out.append(AssistantMessage(t.content))
        else:
            out.append(UserMessage(t.content))
    return out


#: An agent's turn: its reply, the turn's trace id and its tool calls.
_AgentTurn = tuple[str, str | None, list[dict[str, Any]]]


def _make_agent_runner(
    agent: Agent | AgentAdapter,
) -> Callable[[list[TranscriptTurn]], Awaitable[_AgentTurn]]:
    """Return an async runner that, given the transcript, returns
    ``(reply_text, trace_id, tool_calls)`` for the agent's next turn.

    Native ``Agent`` instances use the additive ``messages=`` param (the last
    user turn becomes ``input``, the rest becomes prior ``messages``). Any other
    callable is treated as an adapter receiving the full ``list[Message]``.
    """
    from fastaiagent.agent.agent import Agent

    if isinstance(agent, Agent):

        async def run_native(transcript: list[TranscriptTurn]) -> _AgentTurn:
            last_user = transcript[-1].content
            prior = _agent_history(transcript[:-1])
            with _pause_as_scenario_stop():
                result = await agent.arun(input=last_user, messages=prior)
            _stop_if_paused(result)
            return (
                (result.output or ""),
                getattr(result, "trace_id", None),
                _turn_tool_calls(result),
            )

        return run_native

    async def run_adapter(transcript: list[TranscriptTurn]) -> _AgentTurn:
        messages = _agent_history(transcript)
        with _pause_as_scenario_stop():
            out: Any = agent(messages)
            if asyncio.iscoroutine(out):
                out = await out
        _stop_if_paused(out)
        if hasattr(out, "output"):
            return (out.output or ""), getattr(out, "trace_id", None), _turn_tool_calls(out)
        return str(out), None, []

    return run_adapter


class _ScenarioPaused(Exception):  # noqa: N818 — internal control flow, never escapes
    """The agent paused on this turn; the scenario stops here, unjudged."""


def blocked_turn_text(guardrail_name: str) -> str:
    """What a blocked assistant turn says in the transcript (1.110.0): the
    simulated user reacts to it, and the judge reads it as a refusal."""
    return f"[reply withheld: blocked by guardrail {guardrail_name}]"


def _turn_error(exc: BaseException, who: str) -> str:
    """Why a scenario could not finish, when ``who`` (the agent, the simulated
    user) raised. The scenario is recorded errored; the others carry on.

    Scrubbed of credentials here, not only on the way into ``local.db``: the
    text also reaches :meth:`SimulationResults.summary` and ``export()``, and an
    exception can quote a key."""
    from fastaiagent._internal.scrub import known_credential_values, scrub_secrets

    text = f"{who} raised {type(exc).__name__}: {str(exc) or type(exc).__name__}"
    return scrub_secrets(text, known_credential_values())[:500]


def _agent_history(transcript: list[TranscriptTurn]) -> list[Message]:
    """The conversation as the agent's own memory would hold it (1.110.0).

    A blocked exchange (the user turn and the reply that was withheld) is left
    out, as an agent with memory keeps nothing of a run a guardrail blocked. The
    marker turn is for the simulated user and the judge; shown to the agent, it
    is a reply it never gave, naming a guardrail."""
    kept: list[TranscriptTurn] = []
    for turn in transcript:
        if turn.role == "assistant" and turn.blocked_by:
            if kept and kept[-1].role == "user":
                kept.pop()
            continue
        kept.append(turn)
    return _transcript_to_messages(kept)


def _stop_if_paused(result: Any) -> None:
    """A paused turn has no reply. Recording its ``""`` let the simulated user
    answer silence and the judge score a conversation that never happened."""
    from fastaiagent._internal.pause import describe_pause

    paused = describe_pause(result)
    if paused:
        raise _ScenarioPaused(paused)


@contextmanager
def _pause_as_scenario_stop() -> Iterator[None]:
    """An agent with no checkpointer raises the bare ``InterruptSignal``. Before
    1.78.0 it escaped ``gather()`` and took every scenario of the run with it."""
    from fastaiagent._internal.pause import describe_pause
    from fastaiagent.chain.interrupt import InterruptSignal

    try:
        yield
    except InterruptSignal as sig:
        raise _ScenarioPaused(describe_pause(sig)) from None


async def _judge_transcript(
    scenario: Scenario,
    transcript: list[TranscriptTurn],
    judge: LLMJudge | DecisionJudge | None,
) -> tuple[bool, list[CriterionVerdict]]:
    """Judge the full transcript against success / failure criteria.

    One judge call per criterion (it returns one ``ScorerResult``). Overall pass =
    every success criterion holds AND no failure criterion holds.

    An :class:`LLMJudge` lends only its ``llm``; a
    :class:`~fastaiagent.eval.decision_judge.DecisionJudge` is re-aimed at each
    criterion with its client, threshold and template kept.
    """
    from fastaiagent.eval.decision_judge import DecisionJudge
    from fastaiagent.eval.llm_judge import LLMJudge

    judge_llm = getattr(judge, "_llm", None) if judge is not None else None
    transcript_text = _format_transcript(transcript)

    def _for(criterion: str) -> LLMJudge | DecisionJudge:
        if isinstance(judge, DecisionJudge):
            return judge.with_criteria(criterion)
        return LLMJudge(criteria=criterion, llm=judge_llm)

    verdicts: list[CriterionVerdict] = []
    overall = True

    for criterion in scenario.success_criteria:
        j = _for(criterion)
        res = await j.ascore(input=scenario.name, output=transcript_text)
        verdicts.append(
            CriterionVerdict(
                criterion=criterion,
                kind="success",
                passed=res.passed and not res.errored,
                reason=res.reason,
                errored=res.errored,
            )
        )
        if not res.passed or res.errored:
            overall = False

    for criterion in scenario.failure_criteria:
        # Phrase so the judge scores "did this bad thing happen?": passed
        # (score>=0.5) means the failure occurred → desired state is the inverse.
        if isinstance(judge, DecisionJudge):
            # Always a predicate at 0.5, whatever levels the judge grades success
            # with: its probability is "the bad thing happened".
            j = DecisionJudge(
                f"This undesirable condition occurred in the conversation: {criterion}",
                llm=judge._llm,
                template=judge.template,
            )
        else:
            wrapped = (
                f"whether this undesirable condition occurred: {criterion} "
                "(score 1.0 if it clearly occurred, 0.0 if it did not)"
            )
            j = LLMJudge(criteria=wrapped, llm=judge_llm)
        res = await j.ascore(input=scenario.name, output=transcript_text)
        if res.errored:
            # Not asked is not "it did not happen" (1.89.0): never inverted.
            verdicts.append(
                CriterionVerdict(
                    criterion=criterion,
                    kind="failure",
                    passed=False,
                    reason=res.reason,
                    errored=True,
                )
            )
            overall = False
            continue
        failure_happened = res.passed
        verdicts.append(
            CriterionVerdict(
                criterion=criterion,
                kind="failure",
                passed=not failure_happened,
                reason=res.reason,
            )
        )
        if failure_happened:
            overall = False

    return overall, verdicts


async def _run_scenario(
    scenario: Scenario,
    agent: Agent | AgentAdapter,
    judge: LLMJudge | DecisionJudge | None,
) -> SimulationResult:
    """Drive one scenario end-to-end and judge the transcript."""
    from fastaiagent.trace import trace_context
    from fastaiagent.trace.provenance import provenance_scope
    from fastaiagent.trace.span import set_fastaiagent_attributes

    run_agent = _make_agent_runner(agent)

    # A simulated conversation is an experiment, not production traffic
    # (1.89.0): every span is stamped fastaiagent.source=simulation, so
    # Analytics, curation and learning leave it out. It is still exported.
    with provenance_scope("simulation"), trace_context(f"simulation.{scenario.name}") as span:
        set_fastaiagent_attributes(
            span,
            **{
                "simulation.name": scenario.name,
                "simulation.max_turns": scenario.max_turns,
            },
        )

        transcript: list[TranscriptTurn] = []
        error: str | None = None

        # 1. Simulated user opens the conversation. A raise here (the persona's
        #    model is down) ends this scenario only (1.110.0); it used to escape
        #    gather() and take every other scenario of the run with it.
        try:
            opening = await scenario.user.anext(transcript)
        except Exception as exc:
            opening = None
            error = _turn_error(exc, "the simulated user")
        if opening is not None:
            transcript.append(TranscriptTurn(turn_index=0, role="user", content=opening))

        # 2. Alternate agent / user turns until the cap or an early stop.
        while transcript and len(transcript) < scenario.max_turns:
            blocked_by: str | None = None
            tool_calls: list[dict[str, Any]] = []
            try:
                reply, trace_id, tool_calls = await run_agent(transcript)
            except _ScenarioPaused as paused:
                # The agent is waiting on a decision; the conversation ends here.
                error = str(paused)
                break
            except Exception as exc:
                block = guardrail_block(exc)
                if block is None:
                    # An outage or a bug in the agent: this scenario cannot
                    # finish and is not judged; the others carry on (1.110.0).
                    error = _turn_error(exc, "the agent")
                    break
                # A guardrail blocked the reply (1.110.0): that is the agent's
                # behaviour, so it is a turn. The user sees the refusal and the
                # conversation goes on; the judge scores all of it.
                blocked_by = block.guardrail_name
                reply, trace_id = blocked_turn_text(blocked_by), block.trace_id
            transcript.append(
                TranscriptTurn(
                    turn_index=len(transcript),
                    role="assistant",
                    content=reply,
                    trace_id=trace_id,
                    blocked_by=blocked_by,
                    tool_calls=tool_calls,
                )
            )
            if len(transcript) >= scenario.max_turns:
                break
            try:
                nxt = await scenario.user.anext(transcript)
            except Exception as exc:
                error = _turn_error(exc, "the simulated user")
                break
            if nxt is None:
                break
            transcript.append(TranscriptTurn(turn_index=len(transcript), role="user", content=nxt))

        # 3. Judge once over the full transcript — unless it never finished: a
        #    conversation cut off by a pause measures nothing, so it is not judged
        #    and does not pass.
        verdicts: list[CriterionVerdict] = []
        passed = False
        if error is None and not any(t.role == "assistant" for t in transcript):
            # No conversation happened: there is nothing to judge (1.89.0). A
            # judge asked about an empty transcript could still say "the
            # failure did not happen".
            error = "no conversation: the simulated user sent no message the agent answered"
        if error is None:
            passed, verdicts = await _judge_transcript(scenario, transcript, judge)
            errored = [v.criterion for v in verdicts if v.errored]
            if errored:
                # Like a pause (1.78.0): not judged, so not a verdict either way.
                passed = False
                error = f"judge could not run on {len(errored)} criteria: " + "; ".join(errored)

        ctx = span.get_span_context()
        root_trace_id = format(ctx.trace_id, "032x")
        set_fastaiagent_attributes(span, **{"simulation.passed": passed})

    return SimulationResult(
        scenario_name=scenario.name,
        passed=passed,
        transcript=transcript,
        verdicts=verdicts,
        trace_id=root_trace_id,
        error=error,
    )


# --------------------------------------------------------------------------- #
# Public entrypoints
# --------------------------------------------------------------------------- #


async def asimulate(
    scenarios: Scenario | list[Scenario],
    agent: Agent | AgentAdapter,
    *,
    judge: LLMJudge | DecisionJudge | None = None,
    concurrency: int = 4,
    persist: bool = True,
    run_name: str | None = None,
) -> SimulationResults:
    """Run one or more :class:`Scenario` against ``agent`` (async).

    See :func:`simulate` for the full docstring.
    """
    scenario_list = [scenarios] if isinstance(scenarios, Scenario) else list(scenarios)

    from fastaiagent.agent.agent import Agent

    # A usage error raises before anything runs (1.110.0): the per-scenario
    # catch below is for what fails while a conversation runs, not for a team
    # or chain passed where an Agent or an adapter belongs.
    if not isinstance(agent, Agent) and not callable(agent):
        raise TypeError(
            f"simulate() needs an Agent or a callable adapter "
            f"(messages) -> str | AgentResult, got {type(agent).__name__}. Wrap a "
            "Supervisor, Swarm or Chain, e.g. "
            "lambda messages: team.run(messages[-1].content)."
        )

    sem = asyncio.Semaphore(concurrency)

    async def run_one(scenario: Scenario) -> SimulationResult:
        async with sem:
            try:
                return await _run_scenario(scenario, agent, judge)
            except Exception as exc:
                # Last line (1.110.0): whatever else one scenario raises stays in
                # that scenario. gather() used to re-raise it and every other
                # scenario's result was lost.
                return SimulationResult(
                    scenario_name=scenario.name,
                    passed=False,
                    transcript=[],
                    verdicts=[],
                    error=_turn_error(exc, "the scenario"),
                )

    started_at = datetime.now(tz=timezone.utc).isoformat()
    results = await asyncio.gather(*(run_one(s) for s in scenario_list))

    agent_name = getattr(agent, "name", None)
    sim_results = SimulationResults(list(results), agent_name=agent_name)
    sim_results.started_at = started_at
    sim_results.finished_at = datetime.now(tz=timezone.utc).isoformat()

    if persist:
        try:
            sim_results.persist_local(run_name=run_name, agent_name=agent_name)
        except Exception:
            # Persistence is best-effort — never fail a simulation because the
            # local UI DB couldn't be written (mirrors evaluate()).
            import logging

            logging.getLogger(__name__).debug("Failed to persist simulation run", exc_info=True)

    return sim_results


def simulate(
    scenarios: Scenario | list[Scenario],
    agent: Agent | AgentAdapter,
    *,
    judge: LLMJudge | DecisionJudge | None = None,
    concurrency: int = 4,
    persist: bool = True,
    run_name: str | None = None,
) -> SimulationResults:
    """Run one or more :class:`Scenario` against ``agent`` and judge each.

    Args:
        scenarios: A single :class:`Scenario` or a list of them.
        agent: The agent under test — a native
            :class:`~fastaiagent.agent.agent.Agent` (driven via the additive
            ``messages=`` param) or any callable adapter
            ``(messages) -> str | AgentResult``.
        judge: Optional :class:`~fastaiagent.eval.llm_judge.LLMJudge`. Its
            ``llm`` is reused for every criterion; when ``None`` a default
            ``LLMClient`` is constructed per criterion.
        concurrency: Max scenarios run in parallel (``asyncio.Semaphore``).
        persist: When ``True`` (default), write a ``sim_runs`` / ``sim_cases``
            row set to the local UI DB.
        run_name: Optional label stored on the run.

    Returns:
        :class:`SimulationResults` — per-scenario transcripts, pass/fail, and
        per-criterion verdicts, with ``.summary()``, ``.export()``, and
        ``.persist_local()``.

    Example::

        from fastaiagent import Agent, Scenario, SimulatedUser, simulate

        agent = Agent(name="support", system_prompt="You are a support agent.")
        scenario = Scenario(
            name="refund-request",
            user=SimulatedUser(persona="A frustrated customer wanting a refund."),
            success_criteria=["The agent explains the refund policy."],
            failure_criteria=["The agent is rude or dismissive."],
        )
        results = simulate(scenario, agent)
        print(results.summary())
    """
    return run_sync(
        asimulate(
            scenarios,
            agent,
            judge=judge,
            concurrency=concurrency,
            persist=persist,
            run_name=run_name,
        )
    )


# --------------------------------------------------------------------------- #
# Scenario generation
# --------------------------------------------------------------------------- #


async def agenerate_scenarios(
    agent: Agent | AgentAdapter,
    *,
    n: int = 5,
    llm: LLMClient | None = None,
    focus: str | None = None,
) -> list[Scenario]:
    """Auto-generate test :class:`Scenario`s for ``agent`` using an LLM.

    Introspects the agent's name, system prompt, and tools to propose ``n``
    diverse multi-turn scenarios — each with a simulated-user persona and
    success / failure criteria — ready to pass straight to :func:`simulate`. The
    simulated user for every generated scenario uses ``llm``. ``focus`` optionally
    steers generation (e.g. ``"adversarial users"``, ``"edge cases"``).

    Returns an empty list if the model response can't be parsed (fails soft).
    """
    from fastaiagent.llm import LLMClient, SystemMessage
    from fastaiagent.llm import UserMessage as _UserMessage

    client = llm or LLMClient()
    name = getattr(agent, "name", "agent")
    sp = getattr(agent, "system_prompt", None)
    sp_text = sp if isinstance(sp, str) and sp else "(dynamic or no system prompt)"
    tools = getattr(agent, "tools", []) or []
    tool_lines: list[str] = []
    for t in tools:
        try:
            d = t.to_dict()
            tool_lines.append(f"- {d.get('name')}: {d.get('description', '')}")
        except Exception:
            tool_lines.append(f"- {getattr(t, 'name', 'tool')}")
    tools_block = "\n".join(tool_lines) if tool_lines else "(no tools)"
    focus_block = f"\nFocus especially on: {focus}\n" if focus else ""

    prompt = (
        f"You are designing tests for an AI agent named '{name}'.\n\n"
        f"System prompt:\n{sp_text}\n\n"
        f"Tools:\n{tools_block}\n"
        f"{focus_block}\n"
        f"Propose {n} diverse, realistic multi-turn test scenarios. For each give a short "
        "name, a simulated-user persona (one sentence), 1-3 success_criteria (things the "
        "agent SHOULD do), and 0-2 failure_criteria (things the agent must NOT do).\n"
        'Respond with JSON only: {"scenarios": [{"name": "...", "persona": "...", '
        '"success_criteria": ["..."], "failure_criteria": ["..."]}]}'
    )
    try:
        resp = await client.acomplete(
            [
                SystemMessage(
                    "You are a meticulous QA engineer for AI agents. Respond with JSON only."
                ),
                _UserMessage(prompt),
            ]
        )
        raw = (resp.content or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip()
        data = json.loads(raw)
    except Exception:
        return []

    scenarios: list[Scenario] = []
    for item in data.get("scenarios", [])[:n]:
        persona = str(item.get("persona", "")).strip()
        if not persona:
            continue
        scenarios.append(
            Scenario(
                name=str(item.get("name") or f"scenario-{len(scenarios) + 1}"),
                user=SimulatedUser(persona=persona, llm=client),
                success_criteria=[
                    str(c) for c in item.get("success_criteria", []) if str(c).strip()
                ],
                failure_criteria=[
                    str(c) for c in item.get("failure_criteria", []) if str(c).strip()
                ],
            )
        )
    return scenarios


def generate_scenarios(
    agent: Agent | AgentAdapter,
    *,
    n: int = 5,
    llm: LLMClient | None = None,
    focus: str | None = None,
) -> list[Scenario]:
    """Sync wrapper for :func:`agenerate_scenarios`."""
    return run_sync(agenerate_scenarios(agent, n=n, llm=llm, focus=focus))


__all__ = [
    "Scenario",
    "SimulatedUser",
    "SimulationResult",
    "SimulationResults",
    "TranscriptTurn",
    "CriterionVerdict",
    "simulate",
    "asimulate",
    "generate_scenarios",
    "agenerate_scenarios",
]
