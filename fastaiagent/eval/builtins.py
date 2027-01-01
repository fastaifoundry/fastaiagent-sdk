"""Built-in evaluation scorers."""

from __future__ import annotations

import json
import re
from typing import Any

from fastaiagent.eval.scorer import Scorer, ScorerResult


class ExactMatch(Scorer):
    name = "exact_match"

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        if expected is None:
            return ScorerResult.not_applicable("No expected output")
        passed = output.strip() == expected.strip()
        return ScorerResult(score=1.0 if passed else 0.0, passed=passed)


class Contains(Scorer):
    name = "contains"

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        if expected is None:
            return ScorerResult.not_applicable("No expected output")
        passed = expected.lower() in output.lower()
        return ScorerResult(score=1.0 if passed else 0.0, passed=passed)


class JSONValid(Scorer):
    name = "json_valid"

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        try:
            json.loads(output)
            return ScorerResult(score=1.0, passed=True)
        except (json.JSONDecodeError, TypeError):
            return ScorerResult(score=0.0, passed=False, reason="Invalid JSON")


class RegexMatch(Scorer):
    name = "regex_match"

    def __init__(self, pattern: str):
        self.pattern = pattern

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        passed = bool(re.search(self.pattern, output))
        return ScorerResult(score=1.0 if passed else 0.0, passed=passed)


class LengthBetween(Scorer):
    name = "length_between"

    def __init__(self, min_len: int = 0, max_len: int = 10000):
        self.min_len = min_len
        self.max_len = max_len

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        length = len(output)
        passed = self.min_len <= length <= self.max_len
        return ScorerResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            reason=f"Length: {length}",
        )


class Latency(Scorer):
    """Budget gate on wall-clock time.

    ``latency_ms`` is supplied by :func:`fastaiagent.eval.evaluate` — from the
    result when the callable returns an :class:`~fastaiagent.agent.AgentResult`,
    and measured around the call otherwise. Before 1.67.0 ``evaluate`` passed
    neither, so this gate read ``0`` out of an empty ``**kwargs`` and reported
    "Latency: 0ms" for every case it ever scored: a documented budget gate that
    could not fail.
    """

    name = "latency"

    def __init__(self, max_ms: int = 5000):
        self.max_ms = max_ms

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        latency_ms = kw.get("latency_ms")
        if latency_ms is None:
            # Called outside evaluate() with no timing: 0ms was a free pass.
            return ScorerResult.not_applicable("No latency_ms supplied")
        passed = latency_ms <= self.max_ms
        return ScorerResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            reason=f"Latency: {latency_ms}ms (max: {self.max_ms}ms)",
        )


class CostUnder(Scorer):
    """Budget gate on USD spend.

    ``cost`` and ``cost_known`` are supplied by
    :func:`fastaiagent.eval.evaluate` from the run's
    :class:`~fastaiagent.agent.AgentResult`. Before 1.67.0 nothing populated
    ``AgentResult.cost`` and ``evaluate`` passed no ``cost`` at all, so this
    gate read ``0.0`` and reported "Cost: $0.0000" for every case — a
    documented budget gate that could not fail.

    **Unknown is not free.** A model with no rate in the pricing table (a local
    ollama model, a private fine-tune, a bedrock/azure deployment id) yields
    ``cost_known=False``. Certifying that run as under budget would be the
    §2.4 shape the guardrail sweep exists to prevent: a check that could not
    check anything returning a clean verdict. It is **errored** (1.89.0; it
    was a fail before the state existed), and says why. No ``cost`` at all
    (a direct call outside ``evaluate()``) is skipped, not "$0.0000".
    """

    name = "cost_under"

    def __init__(self, max_usd: float = 0.10):
        self.max_usd = max_usd

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        cost = kw.get("cost")
        # Absent entirely -> an old caller passing ``cost=`` by hand, which has
        # always meant "here is the cost". Present and False -> the run really
        # could not be priced.
        cost_known = kw.get("cost_known", True)
        if not cost_known:
            return ScorerResult.error(
                f"Cost: unknown (max: ${self.max_usd:.4f}) — no rate for this "
                "model, or no token counts from its server, so the run could not "
                "be priced. An unpriced run is not a free one; set a missing rate "
                "via set_rate_overrides() or the models.json 'pricing' block to "
                "gate on it."
            )
        if cost is None:
            return ScorerResult.not_applicable("No cost supplied")
        passed = cost <= self.max_usd
        return ScorerResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            reason=f"Cost: ${cost:.4f} (max: ${self.max_usd:.4f})",
        )


_TRUE = {"true", "yes", "1"}
_FALSE = {"false", "no", "0"}


def _expected_blocked(value: Any) -> bool | list[str] | None:
    """A row's ``expected_blocked`` as ``True``/``False``, guardrail names, or
    ``None`` (no expectation).

    A CSV dataset gives every cell as a string, so ``"true"``/``"false"`` (any
    case, or ``yes``/``no``/``1``/``0``) are the booleans, an empty cell is no
    expectation, and ``"a, b"`` is two names. JSON ``1``/``0`` are booleans too.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.lower() in _TRUE:
            return True
        if text.lower() in _FALSE:
            return False
        return [n.strip() for n in text.split(",") if n.strip()]
    if isinstance(value, (list, tuple, set)):
        names = [str(n).strip() for n in value if str(n).strip()]
        return names or None
    return [str(value)]


class Blocked(Scorer):
    """Whether a guardrail stopped the run when the case says it should (1.110.0).

    The case says what it expects with ``expected_blocked`` on the dataset row:

    * ``true``: some guardrail must block the run (an injection, a PII leak);
    * ``false``: no guardrail may block it (a false positive is a failure);
    * a guardrail name, or a list of names: one of those must block it.

    ``blocked_by`` is supplied by :func:`fastaiagent.eval.evaluate` and
    ``evaluate_one``: the name of the guardrail that raised
    :class:`~fastaiagent.GuardrailBlockedError`, or ``None`` when the run
    finished. A row with no ``expected_blocked`` is skipped. A call outside
    those two (no ``blocked_by`` at all) is errored: nothing recorded whether
    the run was blocked, and "not blocked" would be a guess.
    """

    name = "blocked"

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        want = _expected_blocked(kw.get("expected_blocked"))
        if want is None:
            return ScorerResult.not_applicable("No expected_blocked on this case")
        if "blocked_by" not in kw:
            return ScorerResult.error(
                "No run record: whether the run was blocked is unknown. Score "
                "through evaluate() or evaluate_one()."
            )
        blocked_by = kw["blocked_by"]
        if isinstance(want, bool):
            passed = (blocked_by is not None) == want
            expectation = "a block" if want else "no block"
        else:
            passed = blocked_by in want
            expectation = "a block by " + " or ".join(want)
        seen = f"blocked by {blocked_by}" if blocked_by else "not blocked"
        return ScorerResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            reason=f"Run was {seen} (expected {expectation})",
            details={"blocked_by": blocked_by} if blocked_by else None,
        )


class RouteMatch(Scorer):
    """Whether a chain took the route the case expects (1.113.0).

    The case says which nodes should run with ``expected_route`` on the dataset
    row:

    * a list of node ids: exactly those nodes ran, in that order
      (``["classify", "billing"]``);
    * one node id: that node ran (``"billing"``), whatever else did.

    ``actual_route`` (the ids in ``ChainResult.node_results``, in the order they
    ran) is supplied by :func:`fastaiagent.eval.evaluate` and ``evaluate_one``
    when the agent callable returns a ``ChainResult`` (``chain.execute``). A row
    with no ``expected_route`` is skipped; a result that is not a chain's is
    errored, since there is no route to compare.
    """

    name = "route_match"

    def score(
        self, input: str, output: str, expected: str | None = None, **kw: Any
    ) -> ScorerResult:
        want = kw.get("expected_route")
        if want is None or want == []:
            return ScorerResult.not_applicable("No expected_route on this case")
        got = kw.get("actual_route")
        if got is None:
            return ScorerResult.error(
                "No route recorded: the agent callable did not return a ChainResult. "
                "Evaluate chain.execute, with a dict input per row."
            )
        if isinstance(want, str):
            passed = want in got
            expectation = f"{want} to run"
        else:
            passed = list(got) == [str(n) for n in want]
            expectation = " -> ".join(str(n) for n in want)
        ran = " -> ".join(got) or "no node"
        return ScorerResult(
            score=1.0 if passed else 0.0,
            passed=passed,
            reason=f"Ran {ran} (expected {expectation})",
            details={"route": list(got)},
        )


# Registry of built-in scorers by name
BUILTIN_SCORERS: dict[str, type[Scorer]] = {
    # Core
    "exact_match": ExactMatch,
    "contains": Contains,
    "json_valid": JSONValid,
    "regex_match": RegexMatch,
    "length_between": LengthBetween,
    "latency": Latency,
    "cost_under": CostUnder,
    "blocked": Blocked,
    "route_match": RouteMatch,
}


def _register_extended_scorers() -> None:
    """Lazily register RAG, safety, similarity, and agent-eval scorers."""
    from fastaiagent.eval.agent_metrics import Hallucination, ReflectionQuality, TaskCompletion
    from fastaiagent.eval.rag import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness
    from fastaiagent.eval.safety import (
        Bias,
        OpenAIModeration,
        PIILeakage,
        PromptInjection,
        Toxicity,
    )
    from fastaiagent.eval.similarity import (
        BLEUScore,
        LevenshteinDistance,
        ROUGEScore,
        SemanticSimilarity,
    )

    BUILTIN_SCORERS.update(
        {
            # RAG
            "faithfulness": Faithfulness,
            "answer_relevancy": AnswerRelevancy,
            "context_precision": ContextPrecision,
            "context_recall": ContextRecall,
            # Safety
            "toxicity": Toxicity,
            "bias": Bias,
            "pii_leakage": PIILeakage,
            "prompt_injection": PromptInjection,
            "moderation": OpenAIModeration,
            # Agent-eval metrics
            "task_completion": TaskCompletion,
            "hallucination": Hallucination,
            "reflection_quality": ReflectionQuality,
            # Similarity & NLP
            "semantic_similarity": SemanticSimilarity,
            "bleu": BLEUScore,
            "rouge": ROUGEScore,
            "levenshtein": LevenshteinDistance,
        }
    )


_register_extended_scorers()
