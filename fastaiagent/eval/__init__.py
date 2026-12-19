"""Evaluation framework with scorers, LLM judge, and dataset support."""

from typing import Any

from fastaiagent.eval.curate import curate_from_traces
from fastaiagent.eval.dataset import Dataset
from fastaiagent.eval.decision_judge import DecisionJudge
from fastaiagent.eval.evaluate import evaluate
from fastaiagent.eval.llm_judge import GEval, LLMJudge

# Pytest plugin decorators are an *optional* surface — the eval
# framework itself works without pytest, but the ``@case`` / ``@dataset``
# decorators below need it. Older versions imported the plugin
# unconditionally, which made plain ``import fastaiagent`` raise
# ``ModuleNotFoundError: No module named 'pytest'`` on any install
# without pytest available (the typical production server).
# We now expose stubs that raise a helpful ImportError only if the
# decorator is actually called.
try:
    from fastaiagent.eval.pytest_plugin import case
    from fastaiagent.eval.pytest_plugin import dataset as pytest_dataset
except ImportError:  # pragma: no cover — exercised by subprocess test

    def _missing_pytest(*_args: Any, **_kwargs: Any) -> Any:
        raise ImportError(
            "fastaiagent.eval.case / fastaiagent.eval.pytest_dataset require "
            "``pytest``, which is not a fastaiagent dependency. Install it "
            "with `pip install pytest`."
        )

    case = _missing_pytest  # type: ignore[assignment]
    pytest_dataset = _missing_pytest  # type: ignore[assignment]

from fastaiagent.eval.agent_metrics import Hallucination, ReflectionQuality, TaskCompletion

# The built-in scorers, by class (1.111.0). By name ("exact_match", "contains" ...)
# they always worked; ``RegexMatch`` takes a pattern, so it is instance-only and
# had no public import path before.
from fastaiagent.eval.builtins import (
    Blocked,
    Contains,
    CostUnder,
    ExactMatch,
    JSONValid,
    Latency,
    LengthBetween,
    RegexMatch,
    RouteMatch,
)
from fastaiagent.eval.calibration import CalibrationReport, acalibrate_judge, calibrate_judge
from fastaiagent.eval.compare import RunComparison, compare_runs, load_run
from fastaiagent.eval.gate import GateReport, gate
from fastaiagent.eval.harden import HardeningReport, Recommendation, aharden, harden
from fastaiagent.eval.rag import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness
from fastaiagent.eval.results import EvalResults, MetricSummary, Scorecard, record_gate_result
from fastaiagent.eval.safety import (
    Bias,
    OpenAIModeration,
    PIILeakage,
    PromptInjection,
    Toxicity,
)
from fastaiagent.eval.scorer import Scorer, ScorerResult
from fastaiagent.eval.session import (
    ConversationCoherence,
    ConversationRelevancy,
    GoalCompletion,
    KnowledgeRetention,
    RoleAdherence,
)
from fastaiagent.eval.similarity import (
    BLEUScore,
    LevenshteinDistance,
    ROUGEScore,
    SemanticSimilarity,
)
from fastaiagent.eval.simulate import (
    Scenario,
    SimulatedUser,
    SimulationResult,
    SimulationResults,
    agenerate_scenarios,
    asimulate,
    generate_scenarios,
    simulate,
)
from fastaiagent.eval.trajectory import (
    CycleEfficiency,
    PathCorrectness,
    StepEfficiency,
    ToolCallCorrectness,
    ToolUsageAccuracy,
)

__all__ = [
    # Core
    "evaluate",
    "Dataset",
    "curate_from_traces",
    # Records a gate verdict on a persisted run; a connected plane receives a
    # run only once this has been called (the CLI and pytest plugin call it).
    "record_gate_result",
    "Scorer",
    "ScorerResult",
    "EvalResults",
    "LLMJudge",
    "GEval",
    "DecisionJudge",
    "Scorecard",
    "MetricSummary",
    # Built-in scorers
    "ExactMatch",
    "Contains",
    "JSONValid",
    "RegexMatch",
    "LengthBetween",
    "Latency",
    "CostUnder",
    "Blocked",
    "RouteMatch",
    # Agent CI: gates + baseline comparison
    "gate",
    "GateReport",
    # Checking an LLM judge against labelled answers (1.113.0)
    "calibrate_judge",
    "acalibrate_judge",
    "CalibrationReport",
    "compare_runs",
    "load_run",
    "RunComparison",
    # Simulation
    "simulate",
    "asimulate",
    "Scenario",
    "SimulatedUser",
    "SimulationResult",
    "SimulationResults",
    "generate_scenarios",
    "agenerate_scenarios",
    # Agent hardening
    "harden",
    "aharden",
    "HardeningReport",
    "Recommendation",
    # Agent-eval metrics
    "TaskCompletion",
    "Hallucination",
    "ReflectionQuality",
    # Pytest plugin decorators
    "case",
    "pytest_dataset",
    # RAG
    "Faithfulness",
    "AnswerRelevancy",
    "ContextPrecision",
    "ContextRecall",
    # Safety
    "Toxicity",
    "Bias",
    "PIILeakage",
    "PromptInjection",
    "OpenAIModeration",
    # Similarity & NLP
    "SemanticSimilarity",
    "BLEUScore",
    "ROUGEScore",
    "LevenshteinDistance",
    # Trajectory (instantiate + call .score(...) directly; not string-resolvable)
    "ToolUsageAccuracy",
    "StepEfficiency",
    "PathCorrectness",
    "CycleEfficiency",
    "ToolCallCorrectness",
    # Session / multi-turn (instantiate + call .score(...) directly)
    "ConversationCoherence",
    "GoalCompletion",
    "KnowledgeRetention",
    "RoleAdherence",
    "ConversationRelevancy",
]
