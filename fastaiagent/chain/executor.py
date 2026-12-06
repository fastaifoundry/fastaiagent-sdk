"""Chain state-machine executor with cycles, parallel, HITL, and checkpointing."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from fastaiagent._internal.errors import (
    ChainCycleError,
    ChainError,
    ChainResumeError,
    ChainRoutingError,
)
from fastaiagent.agent.run_control import check_stopped
from fastaiagent.chain.checkpoint import Checkpoint
from fastaiagent.chain.idempotent import bind_cache, unbind_cache
from fastaiagent.chain.interrupt import (
    InterruptSignal,
    Resume,
    _agent_path,
    _resume_value,
)
from fastaiagent.chain.interrupt import (
    _execution_id as _execution_id_var,
)
from fastaiagent.chain.node import Edge, NodeConfig, NodeType
from fastaiagent.chain.state import ChainState
from fastaiagent.chain.validator import unmarked_loop_error
from fastaiagent.checkpointers.protocol import Checkpointer, PendingInterrupt

logger = logging.getLogger(__name__)


class RunRecord:
    """The steps a run already took, for a resume or a fork to walk again (1.106.0).

    A resume used to restart at "the node after the last checkpoint" in graph order. That
    is the node the run took only when the chain is a straight line: a run that had routed
    to one branch resumed into another, a sibling still waiting after an approval never
    ran, and a loop that failed at the start of a pass restarted with a fresh count, each
    reported ``completed``.

    Now the executor walks the chain from the top as it did the first time. For each step
    in the record it takes the saved result and state in place of running the node, and
    routes from them exactly as the run did: same branch, same fan-out, same loop count.
    Where the record ends the walk goes live, and the chain carries on from where the run
    really was.

    ``steps`` are the run's completed top-level node checkpoints, oldest first. The walk
    and the record must agree step by step; when they do not (the chain's nodes or edges
    changed since the run) it raises ``ChainResumeError`` rather than guess.
    """

    def __init__(
        self,
        steps: list[Checkpoint],
        *,
        resume_value: Resume | None = None,
        patch: dict[str, Any] | None = None,
        expect_live: str | None = None,
        on_live: Callable[[], None] | None = None,
    ) -> None:
        self.steps = list(steps)
        self._next = 0
        self.resume_value = resume_value  # for the first node that runs live
        self.patch = patch  # ``modified_state`` / fork changes, applied when going live
        self.expect_live = expect_live  # the node that paused, which must run first
        self.on_live = on_live  # a fork writes its origin row here, before any live step
        self.switched = False
        self.live: list[str] = []  # nodes this walk ran for real, in order

    def take(self, node_id: str) -> Checkpoint | None:
        """The recorded step for ``node_id``, or ``None`` once the record is used up."""
        if self._next >= len(self.steps):
            return None
        step = self.steps[self._next]
        if step.node_id != node_id:
            raise ChainResumeError(
                f"Cannot continue execution '{step.execution_id}': its record says step "
                f"{self._next + 1} ran node '{step.node_id}', but the chain now runs "
                f"'{node_id}' there. The chain's nodes or edges changed since the run, so "
                "its record cannot be followed. Fork it from an earlier step "
                "(chain.fork(execution_id, checkpoint_id=...)) or start a new run."
            )
        self._next += 1
        return step

    def go_live(self, node_id: str, state: ChainState) -> Resume | None:
        """Called before the first node that runs for real. Returns its resume value."""
        self.switched = True
        if self.expect_live is not None and node_id != self.expect_live:
            raise ChainResumeError(
                f"Cannot resume: the run paused at node '{self.expect_live}', but walking "
                f"its record reaches '{node_id}' first. The chain's nodes or edges changed "
                "since the run paused."
            )
        if self.patch:
            state.update(self.patch)
        if self.on_live is not None:
            self.on_live()
        return self.resume_value


def _recorded_result(step: Checkpoint) -> Any:
    """A step's saved result, as ``node_results`` holds it after a resume (1.95.0)."""
    return dict(step.node_output)


def _render_template(template: str, context: dict[str, Any]) -> str:
    """Render {{path.to.value}} templates against context."""

    def replacer(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        parts = path.split(".")
        value: Any = context
        for part in parts:
            if isinstance(value, dict):
                value = value.get(part, "")
            else:
                value = ""
                break
        if not isinstance(value, str):
            import json

            try:
                return json.dumps(value, default=str)
            except Exception:
                return str(value)
        return value

    return re.sub(r"\{\{(.+?)\}\}", replacer, template)


def _evaluate_condition(expression: str, context: dict[str, Any]) -> bool:
    """Evaluate a condition expression against context.

    Supports comparison operators (``==``, ``!=``, ``>``, ``<``, ``>=``,
    ``<=``) plus the string helpers ``contains`` and ``startswith``
    documented in ``docs/chains/index.md``. Values may be ``{{state.x}}``
    templates resolved against the chain context.
    """
    rendered = _render_template(expression, context)

    # Two-word string operators take precedence — split on the keyword and
    # compare the trimmed, unquoted sides. Quotes are tolerated so users
    # can write ``state.msg contains "late"``.
    def _unquote(s: str) -> str:
        s = s.strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
            return s[1:-1]
        return s

    for keyword, op in ((" contains ", "contains"), (" startswith ", "startswith")):
        if keyword in rendered:
            left, right = rendered.split(keyword, 1)
            haystack = _unquote(left)
            needle = _unquote(right)
            if op == "contains":
                return needle in haystack
            return haystack.startswith(needle)

    # Try simple comparisons: "value >= 0.8", "status == done"
    comparisons: list[tuple[str, Callable[[str, str], bool]]] = [
        (">=", lambda a, b: float(a) >= float(b)),
        ("<=", lambda a, b: float(a) <= float(b)),
        ("!=", lambda a, b: str(a).strip() != str(b).strip()),
        ("==", lambda a, b: str(a).strip() == str(b).strip()),
        (">", lambda a, b: float(a) > float(b)),
        ("<", lambda a, b: float(a) < float(b)),
    ]
    for op, fn in comparisons:
        if op in rendered:
            parts = rendered.split(op, 1)
            if len(parts) == 2:
                try:
                    return fn(parts[0].strip(), parts[1].strip())
                except (ValueError, TypeError):
                    return False

    # Fallback: truthy check
    return bool(rendered and rendered.lower() not in ("false", "0", "none", ""))


def _select_outgoing_edges(
    node: NodeConfig,
    result: Any,
    context: dict[str, Any],
    outgoing: list[Edge],
    *,
    strict: bool = False,
) -> list[Edge]:
    """Pick which non-cyclic outgoing edges to activate after a node runs.

    Selection rules (see ``docs/chains/spec.md``):

    * ``NodeType.condition`` nodes return ``{"matched": handle}``. The
      edge whose ``label == handle`` wins; otherwise an unconditional
      edge (or one labeled ``"default"``) is the fallback.
    * For every other node type:

      - If **all** outgoing edges have ``condition=None``, every edge
        fires. This preserves the existing fan-out behavior — chains
        without ``condition=`` keywords behave exactly as before.
      - If **any** outgoing edge has a ``condition`` set, the first
        conditional edge whose expression evaluates true (in declaration
        order) wins. Unconditional siblings act as the default fallback;
        the first one is taken if no condition matched.

    When ``strict=True`` (``Chain(..., strict_routing=True)``), the
    fall-through "no edge matched" case raises ``ChainRoutingError``
    instead of silently terminating the branch.

    Returns the list of edges to follow (possibly empty, which terminates
    that branch of the chain).
    """
    if not outgoing:
        return []

    if node.type == NodeType.condition:
        handle = ""
        if isinstance(result, dict):
            handle = str(result.get("matched", ""))
        for e in outgoing:
            if e.label and e.label == handle:
                return [e]
        # Fallback: explicit "default" label, then unlabeled edge.
        for e in outgoing:
            if e.label == "default":
                return [e]
        for e in outgoing:
            if not e.label:
                return [e]
        if strict:
            raise ChainRoutingError(
                f"Condition node '{node.id}' returned handle {handle!r} but no "
                f"outgoing edge labels it and no default edge exists. "
                f"Available labels: {[e.label for e in outgoing if e.label] or '(none)'}."
            )
        return []

    conditional = [e for e in outgoing if e.condition]
    if not conditional:
        # Pure fan-out — backwards-compatible with pre-routing chains.
        return list(outgoing)

    for e in conditional:
        if e.condition and _evaluate_condition(e.condition, context):
            return [e]

    unconditional = [e for e in outgoing if not e.condition]
    if unconditional:
        return [unconditional[0]]
    if strict:
        raise ChainRoutingError(
            f"Node '{node.id}' has {len(conditional)} conditional outgoing edge(s) "
            f"and no default — none matched. Add an unlabeled "
            f"chain.connect('{node.id}', '<fallback>') to silence this error, "
            f"or disable strict_routing."
        )
    return []


async def execute_chain(
    nodes: list[NodeConfig],
    edges: list[Edge],
    initial_state: dict[str, Any],
    state_schema: dict[str, Any] | None = None,
    checkpointer: Checkpointer | None = None,
    chain_name: str = "",
    execution_id: str | None = None,
    resume_from_node: str | None = None,
    hitl_handler: Any = None,
    resume_value: Resume | None = None,
    run_context: Any | None = None,
    strict_routing: bool = False,
    middleware: list[Any] | None = None,
    initial_node_results: dict[str, Any] | None = None,
    iteration_counters: dict[str, int] | None = None,
    record: RunRecord | None = None,
    _cycle_mw_ctx: Any = None,
) -> dict[str, Any]:
    """Execute a chain as a state machine.

    ``record`` (1.106.0): the steps of the run being resumed or forked. The walk takes
    each recorded step's saved result in place of running it and goes live where the
    record ends; see :class:`RunRecord`. The first live node gets the record's resume
    value. Without a record the chain runs as it always has.

    ``iteration_counters`` (1.105.0): how many times each cyclic edge has been
    taken so far. A cycle re-enters this function, and each call used to start
    its own empty counters, so a cyclic edge's ``max_iterations`` above 1 was
    never reached: a loop whose exit condition never came true ran until
    Python's recursion limit (about 980 passes). The cycle now passes the same
    dict down. Since 1.106.0 a resume or fork walks the run's record from the top
    (``record``), so the counters are rebuilt pass by pass: a loop that pauses on
    every pass still stops at its cap instead of getting a fresh budget per resume.

    A chain whose ordinary (unmarked) edges form a loop raises ``ChainError``
    before any node runs (1.106.0): such an edge is never followed.

    ``initial_node_results`` (1.95.0): the results of nodes that already ran,
    for a resume or a fork, so a node templating ``{{node_results.<id>...}}``
    sees them.

    ``middleware`` (1.91.0, 1C): the chain's own — outermost around every agent
    node and ``wrap_tool`` around every tool node, with one ``ctx.state`` per
    middleware for this execution.

    Returns a dict with:
        output: final output value
        final_state: state dict at completion
        execution_id: for resume
        node_results: dict of node_id -> result
        status: "completed", "paused", or "rejected" (an approval gate said no)
        pending_interrupt: dict (only when status == "paused")

    ``resume_value``, when provided, is injected into the ``_resume_value``
    ContextVar for the *first* node executed (the one being resumed). It is
    cleared before subsequent nodes run so a chain that pauses again works
    cleanly.

    ``run_context`` is an optional :class:`RunContext` propagated to every
    tool and agent node so dependency-injected tools work identically
    inside a Chain and inside an Agent.
    """
    execution_id = execution_id or str(uuid.uuid4())
    state = ChainState(initial_state)
    node_results: dict[str, Any] = dict(initial_node_results or {})
    if iteration_counters is None:
        iteration_counters = {}
    node_map = {n.id: n for n in nodes}

    # Make execution_id visible to interrupt() / @idempotent.
    exec_id_token = _execution_id_var.set(execution_id)
    # Make the active checkpointer reachable by ``@idempotent`` (unless an
    # enclosing run already did — its resume re-runs this chain).
    cache_tokens = bind_cache(execution_id, checkpointer)
    # The chain's middleware: one state per middleware for this execution, and
    # a context for the tool nodes' ``wrap_tool`` (agent nodes make their own).
    mw_ctx: Any = None
    state_token: Any = None
    if _cycle_mw_ctx is not None:
        # A loop pass of a run that already opened the middleware's state:
        # reuse its context, so budgets and counters span the whole loop.
        mw_ctx = _cycle_mw_ctx
    elif middleware:
        from fastaiagent.agent.middleware import MiddlewareContext, open_container_state

        state_token = open_container_state(middleware)
        mw_ctx = MiddlewareContext(
            run_context=run_context, agent_name=chain_name, execution_id=execution_id
        )

    try:
        # A loop drawn with ordinary edges is never followed, so the run would be a
        # different graph from the one drawn, reported as "completed" (1.106.0).
        loop_error = unmarked_loop_error(nodes, edges)
        if loop_error:
            raise ChainError(f"Chain '{chain_name or 'unnamed'}' cannot run: {loop_error}")

        # Validate state against schema if provided
        if state_schema:
            state.validate(state_schema)

        # Determine execution order via topological sort (non-cyclic edges).
        # The order itself doesn't decide *which* nodes run — that is driven
        # by the ``activated`` set below, so conditional routing can skip
        # branches — but it still gives us a deterministic dependency-safe
        # walk: a node only runs after every predecessor that fed it has run.
        exec_order = _topological_sort(nodes, edges)

        # Outgoing non-cyclic edges per source, preserving declaration order
        # so routing tiebreaks ("first match wins") are deterministic.
        outgoing_by_source: dict[str, list[Edge]] = {n.id: [] for n in nodes}
        for e in edges:
            if not e.is_cyclic and e.source in outgoing_by_source:
                outgoing_by_source[e.source].append(e)

        # Nodes with no non-cyclic incoming edges are auto-activated entry
        # points — same set the previous topological loop implicitly started
        # from. Explicit ``NodeType.start`` nodes are entry points too.
        non_cyclic_in_degree: dict[str, int] = {n.id: 0 for n in nodes}
        for e in edges:
            if not e.is_cyclic and e.target in non_cyclic_in_degree:
                non_cyclic_in_degree[e.target] += 1
        activated: set[str] = {nid for nid, deg in non_cyclic_in_degree.items() if deg == 0}
        for n in nodes:
            if n.type == NodeType.start:
                activated.add(n.id)

        # If resuming, only the resume target is activated initially —
        # everything before it in ``exec_order`` is skipped.
        start_idx = 0
        if resume_from_node:
            for i, nid in enumerate(exec_order):
                if nid == resume_from_node:
                    start_idx = i
                    break
            activated = {resume_from_node}

        max_total_steps = 500
        step_count = 0
        executed: list[str] = []  # nodes run by this frame and its loop passes
        done_in_cycle: set[str] = set()  # ... of which, run by a loop pass

        for idx in range(start_idx, len(exec_order)):
            node_id = exec_order[idx]
            node = node_map.get(node_id)
            if node is None:
                continue

            # Skip nodes that no upstream branch routed to, and nodes a loop
            # pass taken from this frame has already run.
            if node_id not in activated or node_id in done_in_cycle:
                continue
            # A cancel that arrived during a blocking (sync) node lands here,
            # before the next node starts (1.93.0).
            check_stopped()

            step_count += 1
            if step_count > max_total_steps:
                name = chain_name or "unnamed"
                raise ChainError(
                    f"Chain '{name}' exceeded maximum total steps "
                    f"({max_total_steps}). This usually means cycles "
                    f"are not terminating as expected.\n"
                    f"Options:\n"
                    f"  1. Review exit_condition on cyclic edges\n"
                    f"  2. Lower max_iterations on cycles\n"
                    f"  3. Split the chain into smaller sub-chains"
                )

            # A step the run being resumed already took: its saved result and state
            # stand in for running the node, and the routing below re-makes the
            # decision the run made from them (1.106.0, ``RunRecord``).
            recorded = record.take(node_id) if record is not None else None
            if recorded is not None:
                result = _recorded_result(recorded)
                state = ChainState(recorded.state_snapshot)
                node_results[node_id] = result
                executed.append(node_id)
            else:
                # The first node a resume runs for real gets the resume value (and a
                # fork's or resume's state changes). Its input is the restored state,
                # as a resume has always given it.
                live_resume: Resume | None = None
                if record is not None and not record.switched:
                    live_resume = record.go_live(node_id, state)
                    initial_state = state.snapshot()
                elif record is None and idx == start_idx:
                    live_resume = resume_value

                # Build context for this node
                context = {
                    "input": initial_state,
                    "state": state.data,
                    "node_results": node_results,
                }

                # Execute the node, catching ``InterruptSignal`` from interrupt().
                # The first node of a resume sees ``_resume_value`` set; clear it
                # afterwards so a subsequent interrupt() call further down the
                # chain can suspend again.
                resume_token = None
                if live_resume is not None:
                    resume_token = _resume_value.set(live_resume)
                try:
                    result = await _execute_node(
                        node,
                        context,
                        state,
                        hitl_handler,
                        run_context=run_context,
                        middleware=middleware,
                        mw_ctx=mw_ctx,
                    )
                except InterruptSignal as sig:
                    if checkpointer is None:
                        # Nowhere to save the pause (``checkpoint_enabled=False``), so
                        # reporting ``paused`` would promise a resume that can never
                        # happen (audit M9). Let it rise to whatever encloses this chain
                        # and can hold it — the same rule an Agent without a
                        # checkpointer follows; at the top level the caller sees it.
                        raise
                    # Persist the suspension and bubble paused status up.
                    ap = _agent_path.get()
                    interrupt_ckpt = Checkpoint(
                        checkpoint_id=str(uuid.uuid4()),
                        chain_name=chain_name,
                        execution_id=execution_id,
                        node_id=node_id,
                        node_index=idx,
                        step_type="hitl_pause",
                        status="interrupted",
                        state_snapshot=state.snapshot(),
                        # The run's input, when this pause is its first checkpoint.
                        node_input=(
                            {"chain_input": ChainState(initial_state).snapshot()}
                            if record is None and resume_from_node is None and not executed
                            else {}
                        ),
                        iteration_counters=iteration_counters,
                        interrupt_reason=sig.reason,
                        interrupt_context=sig.context,
                        agent_path=ap,
                    )
                    pending = PendingInterrupt(
                        execution_id=execution_id,
                        chain_name=chain_name,
                        node_id=node_id,
                        reason=sig.reason,
                        context=sig.context,
                        agent_path=ap,
                    )
                    checkpointer.record_interrupt(interrupt_ckpt, pending)
                    # Best-effort: report the pause to a connected plane (no-op
                    # when not connected; never blocks/raises into the hot path).
                    try:
                        from fastaiagent.governance import hitl_kind
                        from fastaiagent.trace.hitl_export import record_pause_event

                        # ``interrupt`` for an interrupt() in user code; a managed
                        # policy pause of an agent inside this chain is ``approval``.
                        record_pause_event(
                            run_id=execution_id,
                            node=node_id,
                            reason=sig.reason,
                            chain_id=chain_name,
                            kind=hitl_kind(sig.reason),
                        )
                    except Exception:
                        logger.debug("HITL pause emit failed", exc_info=True)
                    return {
                        "output": None,
                        "final_state": state.snapshot(),
                        "execution_id": execution_id,
                        "node_results": node_results,
                        "status": "paused",
                        "pending_interrupt": {
                            "reason": sig.reason,
                            "context": sig.context,
                            "node_id": node_id,
                            "agent_path": ap,
                        },
                    }
                finally:
                    if resume_token is not None:
                        _resume_value.reset(resume_token)

                node_results[node_id] = result
                if record is not None:
                    record.live.append(node_id)

                # An approval gate that said no stops the chain here: nothing after it
                # runs (1.77.0, audit M9). Before, it recorded ``approved=False`` and
                # the chain carried on — the rejected work happened anyway unless the
                # author had wired a condition node to catch it. ``rejected`` is a
                # ChainResult status only; the run-end checkpoint still says the run
                # ended (``completed``), so nothing new crosses the wire.
                if (
                    node.type == NodeType.hitl
                    and isinstance(result, dict)
                    and not result.get("approved")
                ):
                    return {
                        "output": None,
                        "final_state": state.snapshot(),
                        "execution_id": execution_id,
                        "node_results": node_results,
                        "status": "rejected",
                        "pending_interrupt": None,
                    }

                # 2.4b (additive): the node's real output value is what an
                # output_schema validates and an output_key stores — unwrap the
                # ``{"output": ...}`` envelope tool/agent nodes return.
                out_value = result.get("output", result) if isinstance(result, dict) else result
                output_schema = node.config.get("output_schema")
                if output_schema:
                    from fastaiagent.tool.schema import validate_schema

                    violations = validate_schema(output_schema, out_value)
                    if violations:
                        raise ChainError(
                            f"Node '{node_id}' output failed output_schema: "
                            + "; ".join(v.message for v in violations)
                        )

                # Update state with result. An explicit output_key stores the node's
                # output under that key; otherwise the legacy dict-merge /
                # ``_<node_id>_output`` auto-wrap is preserved unchanged.
                output_key = node.config.get("output_key")
                if output_key:
                    state.set(output_key, out_value)
                elif isinstance(result, dict):
                    state.update(result)
                elif result is not None:
                    state.set(f"_{node_id}_output", result)

                # Validate state after update
                if state_schema:
                    state.validate(state_schema)
                # The chain's input, on the run's first step: a resume walks the
                # record from the top and must route with the input the run had.
                first_step = record is None and resume_from_node is None and not executed
                executed.append(node_id)

                # Checkpoint
                if checkpointer is not None:
                    checkpointer.put(
                        Checkpoint(
                            checkpoint_id=str(uuid.uuid4()),
                            chain_name=chain_name,
                            execution_id=execution_id,
                            node_id=node_id,
                            node_index=idx,
                            step_type="node",
                            status="completed",
                            state_snapshot=state.snapshot(),
                            node_input=(
                                {"chain_input": ChainState(initial_state).snapshot()}
                                if first_step
                                else {}
                            ),
                            node_output=(
                                {"output": result} if not isinstance(result, dict) else result
                            ),
                            iteration_counters=iteration_counters,
                        )
                    )

            # Activate the targets of every non-cyclic edge the routing
            # rules picked. Edges with no match are silently skipped so
            # the chain prunes dead branches instead of running them.
            #
            # ``context`` above was built *before* the node ran, and
            # ``ChainState.data`` returns a fresh copy — so condition
            # expressions like ``{{state.score}}`` would otherwise see
            # stale state. Refresh ``state`` (and ``node_results`` for
            # symmetry, even though it mutates in place) before edge
            # selection so a node can route on what it just wrote.
            routing_context = {
                "input": initial_state,
                "state": state.data,
                "node_results": node_results,
            }
            selected = _select_outgoing_edges(
                node,
                result,
                routing_context,
                outgoing_by_source.get(node_id, []),
                strict=strict_routing,
            )
            # Handle cyclic edges from this node. Taking one re-enters the chain
            # at the edge's target and runs it through to the end, so what lies
            # downstream of this node is that pass's to run, not this frame's.
            took_cycle = False
            for edge in edges:
                if edge.source != node_id or not edge.is_cyclic:
                    continue

                counter_key = edge.cycle_config.get(
                    "iteration_counter_key", f"cycle_{edge.source}_{edge.target}"
                )
                max_iter = edge.cycle_config.get("max_iterations", 10)
                exit_condition = edge.cycle_config.get("exit_condition")

                # The loop edge's own condition= (1.111.0): it goes back only
                # while the condition holds, as an ordinary edge is followed only
                # when its condition holds. It was ignored, so a loop meant to
                # stop on it (``{{state.tries}} < 3``) ran to its cap and raised.
                if edge.condition and not _evaluate_condition(edge.condition, routing_context):
                    continue  # not taken: proceed normally, and the pass is not counted

                iteration_counters.setdefault(counter_key, 0)
                iteration_counters[counter_key] += 1

                # Check exit condition, against what this node just wrote (the
                # same refreshed context routing uses: ``context`` predates it,
                # so an exit on ``{{state...}}`` lagged one pass behind).
                if exit_condition and _evaluate_condition(exit_condition, routing_context):
                    continue  # exit the cycle, proceed normally

                # Check max iterations
                if iteration_counters[counter_key] >= max_iter:
                    on_max = edge.cycle_config.get("on_max_reached", "error")
                    if on_max == "error":
                        src, tgt = edge.source, edge.target
                        raise ChainCycleError(
                            f"Cycle '{src}' -> '{tgt}' exceeded "
                            f"max_iterations ({max_iter}).\n"
                            f"Options:\n"
                            f"  1. Increase the limit: "
                            f"max_iterations={max_iter * 2}\n"
                            f"  2. Check the exit_condition: it never held. It is a "
                            f"template, e.g. '{{{{node_results.{src}.output}}}} startswith PASS'"
                        )
                    continue  # "continue" or "exit_to_node" — just proceed

                # Re-execute from the cycle target
                cycle_result = await execute_chain(
                    nodes=nodes,
                    edges=edges,
                    initial_state=state.snapshot(),
                    state_schema=state_schema,
                    checkpointer=checkpointer,
                    chain_name=chain_name,
                    execution_id=execution_id,
                    resume_from_node=edge.target,
                    hitl_handler=hitl_handler,
                    run_context=run_context,
                    strict_routing=strict_routing,
                    # The same dict, so the edge's cap counts the whole loop.
                    iteration_counters=iteration_counters,
                    # A resume's walk carries on through the pass.
                    record=record,
                    # The chain's middleware applies to every pass, with the
                    # state this run already opened (not a fresh one per pass).
                    middleware=middleware,
                    _cycle_mw_ctx=mw_ctx,
                    # Nodes that ran before the loop stay visible to templates.
                    initial_node_results=dict(node_results),
                )
                # If a node inside the cycle interrupted, bubble paused
                # status up — don't merge state from a partial run. A gate that
                # rejected inside the cycle stops the whole chain the same way.
                if cycle_result.get("status") in ("paused", "rejected"):
                    return cycle_result
                # Merge cycle results
                state = ChainState(cycle_result["final_state"])
                node_results.update(cycle_result["node_results"])
                # That pass ran the rest of the chain. Do not run those nodes
                # again here: a node after a retry loop ran once per pass.
                ran_in_pass = cycle_result.get("executed", [])
                done_in_cycle.update(ran_in_pass)
                executed.extend(ran_in_pass)
                took_cycle = True
                break  # only follow one cyclic edge

            # Activate the non-cyclic targets only when the loop was not taken:
            # otherwise the routing that counts is the last pass's, made there.
            if not took_cycle:
                for sel in selected:
                    activated.add(sel.target)

        # Determine final output — pick the last node in topo order that
        # actually ran (conditional routing can prune the tail), falling
        # back to chain state when nothing executed.
        output: Any = state.data
        for nid in reversed(exec_order):
            if nid in node_results:
                output = node_results[nid]
                break

        return {
            "output": output,
            "final_state": state.snapshot(),
            "execution_id": execution_id,
            "node_results": node_results,
            "executed": executed,
            "status": "completed",
            "pending_interrupt": None,
        }
    finally:
        _execution_id_var.reset(exec_id_token)
        unbind_cache(cache_tokens)
        if state_token is not None:
            from fastaiagent.agent.middleware import close_container_state

            close_container_state(state_token)


@contextmanager
def _tool_node_span(tool: Any, args: dict[str, Any]) -> Iterator[Any]:
    """A ``tool.<name>`` span for a tool node, with the attributes the agent
    loop's tool span carries (1.93.0). Tool nodes ran with no span: a chain's
    trace held only its root (and its agents), though the docs say every tool
    nests under it. ``tool.args`` / ``tool.result`` are payload-gated."""
    from fastaiagent.trace.otel import get_tracer
    from fastaiagent.trace.span import trace_payloads_enabled

    with get_tracer("fastaiagent.chain").start_as_current_span(f"tool.{tool.name}") as span:
        span.set_attribute("tool.name", tool.name)
        span.set_attribute("tool.origin", getattr(tool, "origin", "unknown"))
        span.set_attribute("fastaiagent.runner.type", "tool")
        span.set_attribute(
            "fastaiagent.tool.replay_class", getattr(tool, "replay_class", "side_effecting")
        )
        if trace_payloads_enabled():
            span.set_attribute("tool.args", json.dumps(args, default=str))
        try:
            yield span
        except Exception as e:
            span.set_attribute("tool.status", "error")
            span.set_attribute("tool.error", str(e))
            raise


def _end_tool_node_span(span: Any, result: Any) -> None:
    from fastaiagent.trace.span import trace_payloads_enabled

    if result.error is not None:
        span.set_attribute("tool.status", "error")
        span.set_attribute("tool.error", str(result.error))
        return
    span.set_attribute("tool.status", "ok")
    if trace_payloads_enabled():
        span.set_attribute("tool.result", json.dumps(result.output, default=str))


async def _execute_node(
    node: NodeConfig,
    context: dict[str, Any],
    state: ChainState,
    hitl_handler: Any = None,
    *,
    run_context: Any | None = None,
    middleware: list[Any] | None = None,
    mw_ctx: Any = None,
) -> Any:
    """Execute a single node based on its type.

    ``middleware`` / ``mw_ctx`` (1.91.0, 1C): the chain's middleware — an agent
    node runs a copy of its agent with it outermost; a tool node runs inside its
    ``wrap_tool`` onion.

    ``run_context`` is the user-supplied :class:`RunContext` from
    :meth:`Chain.execute` / :meth:`Chain.aexecute`. Passing it through to
    ``agent.arun`` and ``tool.aexecute`` lets dependency-injected tools
    work identically inside a Chain and inside an Agent.
    """
    if node.type == NodeType.agent:
        if node.agent is None:
            raise ChainError(
                f"Node '{node.id}' is an agent node with nothing attached to run. "
                f"Attach one — chain.add_node('{node.id}', agent=<Agent>) — or, if you "
                f"meant to attach a tool, pass tool= (the node type is inferred from it). "
                f"Until 1.67.0 this returned an error string as the node's output and the "
                f"run still reported status='completed'."
            )
        # Accept the same shapes ``Agent.run`` accepts so multimodal Chain
        # state can flow into a vision agent without the executor flattening
        # it. Dict inputs are still stringified for the legacy convention
        # (``chain.execute({"message": "..."})``).
        from fastaiagent.multimodal.image import Image as _MMImage
        from fastaiagent.multimodal.pdf import PDF as _MMPDF

        template = node.config.get("agent_input")
        agent_input: Any
        if isinstance(template, str):
            # ``add_node(..., input=...)`` (1.105.0): what this agent works on,
            # rendered from the run — another node's output, state, the input.
            agent_input = _render_template(template, context)
            if not agent_input.strip():
                raise ChainError(
                    f"Agent node '{node.id}' rendered an empty input from "
                    f"{template!r}. A node it reads has not run yet on this path, or "
                    f"the name is misspelled. The agent was not called."
                )
        else:
            raw_input = context.get("input", "")
            if isinstance(raw_input, (str, _MMImage, _MMPDF, list)):
                agent_input = raw_input
            else:
                agent_input = str(raw_input)
        # Agent spans nest under the chain root span — see Chain.aexecute.
        agent = node.agent._with_outer_middleware(middleware) if middleware else node.agent
        result = await agent.arun(agent_input, context=run_context)
        paused = _paused_agent_message(node.id, node.agent, result)
        if paused:
            raise ChainError(paused)
        if result.status == "cancelled":
            # The node's own run was cancelled (its execution id is visible to
            # its tools). The chain stops with it (1.93.0); before, the next
            # node ran on output="" and the chain reported ``completed``.
            from fastaiagent.agent import run_control

            top = run_control.active_control()
            if top is not None:
                top = top.root()
                top.reason = top.reason or run_control.CANCELLED
                raise run_control._RunCancelled(top)
            raise ChainError(f"Agent node '{node.id}' was cancelled; the chain stopped there.")
        return {"output": result.output, "tool_calls": result.tool_calls}

    elif node.type == NodeType.tool:
        if node.tool is None:
            raise ChainError(
                f"Node '{node.id}' is a tool node with no tool attached, so there is "
                f"nothing to run. Pass one — "
                f"chain.add_node('{node.id}', tool=FunctionTool(name=..., fn=...))."
            )
        # Resolve arguments from config template
        args = {}
        for key, template in node.config.get("input_mapping", {}).items():
            if isinstance(template, str) and "{{" in template:
                args[key] = _render_template(template, context)
            else:
                args[key] = template
        # 2.4b: optional input-schema validation at the node boundary (additive).
        input_schema = node.config.get("input_schema")
        if input_schema:
            from fastaiagent.tool.schema import validate_schema

            violations = validate_schema(input_schema, args)
            if violations:
                raise ChainError(
                    f"Node '{node.id}' input failed input_schema: "
                    + "; ".join(v.message for v in violations)
                )
        # ``ainvoke`` applies the tool's own timeout / max_retries / output_type,
        # exactly as the agent loop does. Until 1.78.0 this called ``aexecute``,
        # which deliberately skips that policy, so the same tool timed out,
        # retried and validated inside an agent and did none of it in a chain.
        with _tool_node_span(node.tool, args) as span:
            if middleware and mw_ctx is not None:
                # Inside the chain's ``wrap_tool`` onion (1.91.0, 1C; X7): a
                # middleware may time, budget, retry or answer a tool node,
                # exactly as it does an agent's tool call.
                from fastaiagent.agent.middleware import _MiddlewarePipeline

                tool = node.tool

                async def _terminal(t: Any, a: dict[str, Any]) -> Any:
                    return await t.ainvoke(a, context=run_context)

                result = await _MiddlewarePipeline(list(middleware)).invoke_tool(
                    mw_ctx, tool, args, _terminal
                )
            else:
                result = await node.tool.ainvoke(args, context=run_context)
            _end_tool_node_span(span, result)
        # A tool that *returns* an error (arguments failed validation, no function
        # attached, an MCP server answering isError) did not run, exactly like one
        # that raises. Until 1.78.0 the error was stored as the node's result, the
        # downstream nodes ran on ``output=None`` and the run reported ``completed``.
        if result.error is not None:
            raise ChainError(
                f"Tool node '{node.id}' ({node.tool.name}) failed: {result.error}. "
                f"Until 1.78.0 this was recorded as the node's result and the run "
                f"still reported status='completed'."
            )
        output = result.output
        adapter = getattr(node.tool, "_output_adapter", None)
        if getattr(node.tool, "output_type", None) is not None and adapter is not None:
            # ``output_type`` validated (and coerced) the value; chain state keeps
            # its JSON form — a model becomes a dict — because the checkpointer
            # writes state with a plain ``json.dumps``.
            output = adapter.dump_python(output, mode="json")
        return {"output": output, "error": None}

    elif node.type == NodeType.condition:
        decision = node.config.get("decision")
        if decision:
            # 1.84.0 — route on a Decisions API Choice (chain/decision.py).
            from fastaiagent.chain.decision import run_decision_condition

            return await run_decision_condition(decision, context, _render_template)
        conditions = node.config.get("conditions", [])
        if not conditions:
            raise ChainError(
                f"Condition node '{node.id}' has no conditions, so it can only ever "
                f"route one way and decides nothing. Pass conditions=[{{'expression': "
                f"'...', 'handle': '...'}}, ...] or decision=Choice(...)."
            )
        for cond in conditions:
            expr = cond.get("expression", "")
            if _evaluate_condition(expr, context):
                return {"matched": cond.get("handle", "default")}
        return {"matched": "default"}

    elif node.type == NodeType.transformer:
        template = node.config.get("template", "")
        if not template:
            raise ChainError(
                f"Transformer node '{node.id}' has no template, so its output could "
                f"only ever be the empty string. Pass template='...' (it renders "
                f"{{{{state.x}}}} / {{{{input.x}}}} against the chain's state)."
            )
        return {"output": _render_template(template, context)}

    elif node.type == NodeType.parallel:
        # Execute child agents in parallel
        child_agents = node.config.get("agents", [])
        if not child_agents:
            raise ChainError(
                f"Parallel node '{node.id}' has no children, so it fans out to nothing. "
                f"Pass agents=[<Agent>, <Agent>, ...]."
            )
        tasks = []
        runners = [child for child in child_agents if hasattr(child, "arun")]
        from fastaiagent.multimodal.image import Image as _MMImage
        from fastaiagent.multimodal.pdf import PDF as _MMPDF

        raw_parallel_input = context.get("input", "")
        if isinstance(raw_parallel_input, (str, _MMImage, _MMPDF, list)):
            parallel_input = raw_parallel_input
        else:
            parallel_input = str(raw_parallel_input)
        for child in runners:
            tasks.append(child.arun(parallel_input, context=run_context, trace=False))
        if not tasks:
            raise ChainError(
                f"Parallel node '{node.id}' has {len(child_agents)} configured "
                f"child/children and none of them exposes arun(), so nothing ran. "
                f"Its members must be Agents (or anything with an arun())."
            )

        mode = node.parallel_failure_mode

        if mode == "fail_fast":
            # asyncio.gather without return_exceptions raises the first
            # exception immediately and cancels in-flight siblings.
            try:
                results = await asyncio.gather(*tasks)
            except Exception as e:
                raise ChainError(
                    f"Parallel node '{node.id}' (fail_fast): child raised {type(e).__name__}: {e}"
                ) from e
            for child, r in zip(runners, results):
                paused = _paused_agent_message(node.id, child, r)
                if paused:
                    raise ChainError(f"Parallel node '{node.id}' (fail_fast): {paused}")
            return {
                "outputs": [{"output": getattr(r, "output", str(r))} for r in results],
            }

        # ``continue`` (default) and ``any_success`` both collect every
        # result, then differ in how they react to all-failures.
        results = await asyncio.gather(*tasks, return_exceptions=True)
        outputs: list[dict[str, Any]] = []
        for child, r in zip(runners, results):
            paused = (
                None if isinstance(r, BaseException) else _paused_agent_message(node.id, child, r)
            )
            if isinstance(r, Exception):
                outputs.append({"error": str(r)})
            elif paused:
                # A paused child did not finish; it is not a success.
                outputs.append({"error": paused})
            else:
                outputs.append({"output": getattr(r, "output", str(r))})

        if mode == "any_success":
            successes = [o for o in outputs if "error" not in o]
            if not successes:
                raise ChainError(
                    f"Parallel node '{node.id}' (any_success): every child failed "
                    f"({len(outputs)} children). Errors: "
                    f"{[o.get('error') for o in outputs]}"
                )
            return {"outputs": successes}

        return {"outputs": outputs}

    elif node.type == NodeType.hitl:
        if hitl_handler:
            approval = hitl_handler(node, context, state)
            # An ``async def`` handler returns a coroutine, which is truthy: before
            # 1.77.0 it was never awaited, so the gate approved itself and the run
            # later crashed pickling the coroutine (audit M9).
            if inspect.isawaitable(approval):
                approval = await approval
            # Anything but a yes is a no — a gate that returned None did not approve.
            return {"approved": bool(approval)}
        if node.config.get("auto_approve") is True:
            return {"approved": True, "message": "Auto-approved (auto_approve=True)"}
        raise ChainError(
            f"Approval gate '{node.id}' has no handler, so there is nobody to approve "
            f"anything. Pass one at run time — chain.execute(..., hitl_handler=fn) — or, "
            f"for a gate you genuinely want to wave through, say so on the node: "
            f"chain.add_node('{node.id}', type=NodeType.hitl, auto_approve=True). "
            f"Until 1.67.0 an unconfigured gate approved itself and reported "
            f"'Auto-approved (no HITL handler)'."
        )

    elif node.type in (NodeType.start, NodeType.end):
        return context.get("input", {})

    else:
        raise ChainError(
            f"Node '{node.id}' has node type {node.type!r}, which this executor has no "
            f"branch for, so it cannot run."
        )


def _paused_agent_message(node_id: str, agent: Any, result: Any) -> str | None:
    """Why a paused agent result cannot count as a finished node, or ``None``.

    An agent that has its **own** checkpointer does not raise when it pauses — on
    a managed approval policy or an ``interrupt()`` in one of its tools — it
    returns ``status="paused"`` with empty output. Passing that on as the node's
    output reported a step that never ran as done, and the chain carried on past
    a decision nobody had made. Since 1.74.0 ``arun()`` returns policy pauses by
    default, so this is the common case, not a corner.

    The pause is stored in the agent's checkpointer under the agent's own run id,
    so this chain cannot resume it. An agent with **no** checkpointer raises
    instead, and the chain owns and resumes that pause.
    """
    if getattr(result, "status", None) != "paused":
        return None
    reason = (getattr(result, "pending_interrupt", None) or {}).get("reason")
    run_id = getattr(result, "execution_id", None)
    return (
        f"Node '{node_id}': agent '{getattr(agent, 'name', agent)}' paused ({reason}) "
        f"on its own checkpointer, so the pause belongs to the agent and this chain "
        f"cannot resume it. Resume the agent directly with "
        f"agent.aresume({run_id!r}, resume_value=Resume(...)), or give the agent no "
        f"checkpointer so the chain's checkpointer owns the pause and chain.resume() "
        f"resolves it."
    )


def _topological_sort(nodes: list[NodeConfig], edges: list[Edge]) -> list[str]:
    """Topological sort of nodes, ignoring cyclic edges."""
    adj: dict[str, list[str]] = {n.id: [] for n in nodes}
    in_degree: dict[str, int] = {n.id: 0 for n in nodes}

    for e in edges:
        if not e.is_cyclic and e.source in adj:
            adj[e.source].append(e.target)
            in_degree[e.target] = in_degree.get(e.target, 0) + 1

    queue = [nid for nid, deg in in_degree.items() if deg == 0]
    result: list[str] = []

    while queue:
        node = queue.pop(0)
        result.append(node)
        for neighbor in adj.get(node, []):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    # Add any remaining nodes not reached (isolated or in cycles)
    remaining = [n.id for n in nodes if n.id not in result]
    result.extend(remaining)

    return result
