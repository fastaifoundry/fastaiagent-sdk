"""Agent Replay endpoints — wraps Replay / ForkedReplay with server-side fork state."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from fastaiagent._internal.errors import ReplayError
from fastaiagent.multimodal.format import resolve_wire_markers as _resolve_modify_input
from fastaiagent.trace.replay import Replay
from fastaiagent.trace.storage import TraceStore
from fastaiagent.ui.deps import get_context, require_session, trace_in_project

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/replay", tags=["replay"])


def _safe_regression_path(db_dir: Path, dataset_path: str | None) -> Path:
    """Resolve the regression-test JSONL target, contained to the project dir.

    security_audit_2 N6: ``dataset_path`` used to be written verbatim
    (``Path(body.dataset_path)``), so a caller could append attacker-shaped JSON
    to any writable path (``~/.zshrc`` etc.). We now require it to resolve inside
    the project's ``.fastaiagent`` directory and to be a ``.jsonl`` file — the
    same containment posture the sibling dataset/playground/kb routes use. The
    default (no ``dataset_path``) is unchanged, so the UI is unaffected.
    """
    if not dataset_path:
        # In the datasets folder (1.89.0), so the Datasets page lists it and
        # "Run eval" can use it; it used to land beside local.db, where no
        # page showed it. A file already at the old path is not moved.
        from fastaiagent.ui.routes.datasets import _datasets_dir

        return _datasets_dir(str(db_dir / "local.db")) / "regression_tests.jsonl"
    base = db_dir.resolve()
    # A leading ``/`` in dataset_path makes ``base / dataset_path`` absolute, so
    # ``resolve()`` + ``is_relative_to`` rejects both absolute paths and ``../``.
    candidate = (base / dataset_path).resolve()
    if not candidate.is_relative_to(base):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "dataset_path must stay within the project directory",
        )
    if candidate.suffix != ".jsonl":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "dataset_path must be a .jsonl file"
        )
    return candidate

# Server-side cache of fork state, keyed by fork_id. One UI is one process, so
# in-memory is fine.
_forks: dict[str, Any] = {}
_forks_lock = threading.Lock()


def _register_fork(forked: Any) -> str:
    fork_id = uuid.uuid4().hex
    with _forks_lock:
        _forks[fork_id] = forked
    return fork_id


def _get_fork(fork_id: str) -> Any:
    with _forks_lock:
        if fork_id not in _forks:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Fork '{fork_id}' not found")
        return _forks[fork_id]


def _require_trace(ctx: Any, trace_id: str) -> None:
    """404 for a trace of another project, as its own page answers (1.115.0)."""
    db = ctx.db()
    try:
        if not trace_in_project(db, ctx, trace_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found")
    finally:
        db.close()


def _replay_for(ctx: Any, trace_id: str) -> Replay:
    _require_trace(ctx, trace_id)
    store = TraceStore(db_path=ctx.db_path)
    try:
        return Replay.load(trace_id, store=store)
    except Exception as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{trace_id}' not found: {e}") from e


@router.get("/{trace_id}")
def load_replay(
    request: Request,
    trace_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    from fastaiagent.trace.replay import recorded_middleware

    ctx = get_context(request)
    replay = _replay_for(ctx, trace_id)
    return {
        "steps": [s.model_dump() for s in replay.steps()],
        "tools": _tool_choices(replay, ctx),
        # 1.115.0: the middleware the run had, and whether this UI's registered
        # agent supplies it. When it does not, a rerun needs "without middleware".
        "middleware": {
            "recorded": recorded_middleware(replay._trace),
            "supplied": _trace_agent(replay, ctx) is not None,
        },
    }


def _trace_agent(replay: Replay, ctx: Any) -> Any | None:
    """The registered agent (``ui --agent``) that ran this trace, matched by name.

    A rerun takes its tools from it (1.115.0). Before, the tool list read every
    runner's tools, the first of a name winning, and the rerun ran the global
    registry's, the last of a name winning: with two agents that each have a
    ``lookup_order``, one agent's rerun ran the other's, and a tool built with
    ``register=False`` showed as runnable and then had no function.
    """
    from fastaiagent.ui.routes.agents import _live_agent

    root = next((s for s in replay._trace.spans if not s.parent_span_id), None)
    name = (root.attributes or {}).get("agent.name") if root is not None else None
    if not name:
        return None
    agent = _live_agent(getattr(ctx, "runners", None) or {}, str(name))
    return agent if agent is not None and hasattr(agent, "tools") else None


def _agent_tools(agent: Any | None) -> dict[str, Any] | None:
    if agent is None:
        return None
    return {getattr(t, "name", ""): t for t in getattr(agent, "tools", None) or []}


def _tool_choices(replay: Replay, ctx: Any) -> list[dict[str, Any]]:
    """The original agent's tools, and what a rerun could do with each (1.89.0).

    ``live_available``: the rerun has the function to run, by the same rule the
    rerun applies (the registered agent's own tool, else a registry tool that
    matches the recorded one); ``live_unavailable_reason`` says why not when a
    tool of that name exists but is not the recorded one (1.115.0).
    ``endpoint_from_trace``: a REST/MCP tool whose endpoint the trace recorded;
    running it calls that endpoint for real. ``credentials_redacted``: its auth
    headers were redacted, so a live call from the trace would be
    unauthenticated.
    """
    from fastaiagent.tool.rest import RESTTool
    from fastaiagent.trace.replay import _live_function

    root = next((s for s in replay._trace.spans if not s.parent_span_id), None)
    raw = (root.attributes or {}).get("agent.tools") if root is not None else None
    try:
        specs = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except json.JSONDecodeError:
        specs = []
    own_tools = _agent_tools(_trace_agent(replay, ctx))
    out: list[dict[str, Any]] = []
    for spec in specs if isinstance(specs, list) else []:
        if not isinstance(spec, dict) or not spec.get("name"):
            continue
        name = str(spec["name"])
        tool_type = spec.get("tool_type", "function")
        live, reason = _live_function(name, spec, own_tools)
        headers = (spec.get("config") or {}).get("headers") or {}
        out.append(
            {
                "name": name,
                "tool_type": tool_type,
                "origin": spec.get("origin"),
                "replay_class": spec.get("replay_class"),
                "live_available": live is not None,
                "live_unavailable_reason": reason,
                "endpoint_from_trace": tool_type in ("rest_api", "mcp"),
                "credentials_redacted": isinstance(headers, dict)
                and RESTTool._REDACTED_HEADER_VALUE in headers.values(),
            }
        )
    return out


class ForkRequest(BaseModel):
    step: int


@router.post("/{trace_id}/fork")
def fork(
    request: Request,
    trace_id: str,
    body: ForkRequest,
    _user: str = Depends(require_session),
) -> dict[str, str]:
    ctx = get_context(request)
    replay = _replay_for(ctx, trace_id)
    try:
        forked = replay.fork_at(body.step)
    except ReplayError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    forked._surface = "ui"
    # Allowed tools run as the registered agent's own, and the rerun has its
    # middleware and guardrail functions (1.115.0), see _trace_agent. Without a
    # registered agent a run that had middleware is refused unless the user ticks
    # "without middleware".
    agent = _trace_agent(replay, ctx)
    forked._agent_tools = _agent_tools(agent)
    if agent is not None:
        forked.with_middleware(getattr(agent, "middleware", None) or [])
        forked._agent_guardrails = list(getattr(agent, "guardrails", None) or [])
    # The rerun's trace goes to the store this UI reads (1.89.0). Under
    # ``fastaiagent ui --db X`` it used to go to the tracer's configured store,
    # so compare found nothing and reported the rerun as failed.
    forked.with_trace_db(ctx.db_path)
    fork_id = _register_fork(forked)
    return {"fork_id": fork_id}


class ModifyRequest(BaseModel):
    """Modifications to apply to a forked replay before rerun.

    ``input`` accepts the same shapes as :py:meth:`Agent.run`:

    * ``str`` — text-only replacement
    * ``dict`` — legacy ``{"input": "..."}`` form
    * ``list[dict]`` — multimodal: each part is one of
      ``{"type": "text", "text": "..."}``,
      ``{"type": "image", "data_base64": "...", "media_type": "image/jpeg"}``,
      ``{"type": "pdf", "data_base64": "..."}``

    ``tool_overrides`` (v1.14.1+) maps tool name → canned response. Each
    entry installs a stub :class:`FunctionTool` via
    :meth:`ForkedReplay.with_tool_override` so the next rerun's LLM
    receives the canned value in place of calling the original tool.

    ``tool_response`` is the deprecated v1.13 field. It silently
    dropped its payload for agent reruns (it was routed to
    ``modify_state`` which the agent path never reads). For backwards
    compatibility we accept it but log a warning and route nothing —
    callers should migrate to ``tool_overrides``.
    """

    prompt: str | None = None
    input: dict[str, Any] | list[dict[str, Any]] | str | None = None
    tool_overrides: dict[str, Any] | None = None
    tool_response: dict[str, Any] | None = None  # deprecated, see docstring
    config: dict[str, Any] | None = None
    state: dict[str, Any] | None = None
    # 1.89.0: how the rerun runs, and what it may execute.
    determinism: Literal["live", "recorded", "deterministic"] | None = None
    on_miss: Literal["live", "error"] | None = None
    tool_policy: Literal["block", "error", "live"] | None = None
    allow_tools: list[str] | None = None
    # 1.115.0: rerun a run that had middleware without it, on purpose. Only
    # needed when no registered agent of the trace's name supplies its own.
    without_middleware: bool | None = None


@router.patch("/forks/{fork_id}")
def modify_fork(
    fork_id: str,
    body: ModifyRequest,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    forked = _get_fork(fork_id)
    deprecation_warnings: list[str] = []

    if body.prompt is not None:
        forked.modify_prompt(body.prompt)
    if body.input is not None:
        forked.modify_input(_resolve_modify_input(body.input))
    if body.tool_overrides:
        # Stubs, never registered globally (1.89.0): a stub built here used to
        # take over the real tool for every later fork and Agent.from_dict.
        for tool_name, response_value in body.tool_overrides.items():
            forked.with_tool_stub(tool_name, response_value)
    if body.determinism is not None:
        forked.with_determinism(body.determinism, on_miss=body.on_miss or "live")
    if body.tool_policy is not None or body.allow_tools is not None:
        forked.with_tool_policy(
            body.tool_policy or forked._tool_policy, allow=body.allow_tools or ()
        )
    if body.tool_response is not None:
        # Deprecated: pre-v1.14.1 the UI sent this and the route silently
        # dropped it (routed to modify_state which agent rerun ignores).
        # Surface the breakage so callers migrate to ``tool_overrides``.
        msg = (
            "ModifyRequest.tool_response is deprecated and was a no-op for agent "
            "reruns. Use tool_overrides={'<tool_name>': <canned_response>} instead."
        )
        logger.warning(msg)
        deprecation_warnings.append(msg)
    if body.config is not None:
        try:
            forked.modify_config(**body.config)
        except TypeError as e:  # a key AgentConfig does not have (1.111.0)
            # 422 as a number: Starlette renamed the constant, and both names
            # are not in every version the ui extra allows.
            raise HTTPException(422, str(e)) from e
    if body.state is not None:
        forked.modify_state(body.state)
    if body.without_middleware:
        forked.with_middleware([])

    response: dict[str, Any] = {"fork_id": fork_id, "status": "modified"}
    if deprecation_warnings:
        response["deprecation_warnings"] = deprecation_warnings
    return response


def _rerun_failed(exc: Exception, forked: Any) -> HTTPException:
    """The answer for a rerun that failed: why, in one message (1.115.0).

    A reason from the model provider is hidden under
    ``FASTAIAGENT_UI_PROVIDER_ERRORS=redacted``, as in the Playground. What is not
    shown is logged, with an id to find it by.
    """
    from fastaiagent.ui.llm_errors import describe_rerun_failure, errors_redacted
    from fastaiagent.ui.routes.playground import _scrubbed_traceback

    known = describe_rerun_failure(exc, forked)
    if known is not None and not (known[0] == 502 and errors_redacted()):
        return HTTPException(*known)
    log_id = uuid.uuid4().hex
    logger.warning("Replay rerun failed (id=%s)\n%s", log_id, _scrubbed_traceback(exc, None))
    what = "The rerun failed" if known is None else "The model call failed"
    return HTTPException(
        500 if known is None else known[0],
        f"{what}. The reason is in the log of the program that runs this UI (id {log_id}).",
    )


@router.post("/forks/{fork_id}/rerun")
async def rerun_fork(
    fork_id: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    forked = _get_fork(fork_id)
    try:
        result = await forked.arerun()
    except Exception as e:
        raise _rerun_failed(e, forked) from e
    forked._ui_reruns = {*getattr(forked, "_ui_reruns", ()), result.trace_id}
    return {
        "fork_id": fork_id,
        "new_trace_id": result.trace_id,
        "new_output": result.new_output,
        "original_output": result.original_output,
        "steps_executed": result.steps_executed,
        # 1.89.0
        "source": "replay",
        "determinism": result.determinism,
        "tool_policy": forked._tool_policy,
        "tool_dispositions": result.tool_dispositions,
        "blocked_tool_calls": result.blocked_tool_calls,
        "exported": result.exported,
    }


@router.get("/forks/{fork_id}/compare")
def compare_fork(
    fork_id: str,
    against: str,
    request: Request,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    ctx = get_context(request)
    forked = _get_fork(fork_id)
    # This fork's own rerun is filed under the project of the folder the UI runs
    # in, which can differ from the one it is limited to.
    if against not in getattr(forked, "_ui_reruns", ()):
        _require_trace(ctx, against)
    store = TraceStore(db_path=ctx.db_path)
    try:
        new_trace = store.get_trace(against)
    except Exception as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Trace '{against}' not found: {e}") from e
    # Build a ReplayResult-like object so compare() can reload the new trace.
    from fastaiagent.trace.replay import ReplayResult

    res = ReplayResult(
        original_output=None,
        new_output=None,
        trace_id=new_trace.trace_id,
        steps_executed=len(new_trace.spans),
    )
    comparison = forked.compare(res, store=store)
    dumped: dict[str, Any] = comparison.model_dump()
    return dumped


class SaveTestRequest(BaseModel):
    dataset_path: str | None = None
    input: str
    expected_output: str
    # v1.14.1+: the rerun's trace_id (the *fixed* run). The original
    # failure's id is read from the fork's source trace automatically.
    # Kept named ``trace_id`` for backwards compat with v1.13/v1.14.0
    # callers.
    trace_id: str | None = None
    fork_step: int | None = None
    modifications: dict[str, Any] | None = None


@router.post("/forks/{fork_id}/save-as-test")
def save_as_test(
    fork_id: str,
    body: SaveTestRequest,
    request: Request,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    forked = _get_fork(fork_id)
    ctx = get_context(request)
    db_dir = Path(ctx.db_path).parent
    path = _safe_regression_path(db_dir, body.dataset_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)

    # v1.14.1 schema: trace_id = the rerun's id (the fixed run), and
    # source_trace_id = the failure that motivated this regression case.
    # Pre-v1.14.1 the route wrote source_trace_id INTO the trace_id field,
    # losing the link to the actual rerun — fixed here.
    source_trace_id = getattr(getattr(forked, "_trace", None), "trace_id", None)
    fixed_trace_id = body.trace_id  # the rerun's id, supplied by the UI
    fork_step = (
        body.fork_step if body.fork_step is not None else getattr(forked, "_fork_point", None)
    )
    record: dict[str, Any] = {
        "input": body.input,
        "expected_output": body.expected_output,
        "trace_id": fixed_trace_id,
        "source_trace_id": source_trace_id,
        "fixed_trace_id": fixed_trace_id,
        "fork_step": fork_step,
        "modifications": body.modifications or {},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with path.open("a") as f:
        f.write(json.dumps(record) + "\n")
    return {"path": str(path)}


# Test helper — used by the test suite to drain stale forks.
def _clear_forks_for_tests() -> None:
    with _forks_lock:
        _forks.clear()


__all__ = ["router", "_clear_forks_for_tests"]
