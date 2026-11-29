"""Chain validation and cycle detection."""

from __future__ import annotations

import re

from fastaiagent.chain.node import Edge, NodeConfig, NodeType


def detect_cycles(nodes: list[NodeConfig], edges: list[Edge]) -> list[list[str]]:
    """Find all cycles in the chain graph. Returns list of node-id cycles."""
    adj: dict[str, list[str]] = {n.id: [] for n in nodes}
    for e in edges:
        if e.source in adj:
            adj[e.source].append(e.target)

    cycles: list[list[str]] = []
    visited: set[str] = set()
    rec_stack: set[str] = set()

    def dfs(node: str, path: list[str]) -> None:
        visited.add(node)
        rec_stack.add(node)
        path.append(node)
        for neighbor in adj.get(node, []):
            if neighbor not in visited:
                dfs(neighbor, path)
            elif neighbor in rec_stack:
                cycle_start = path.index(neighbor)
                cycles.append(path[cycle_start:] + [neighbor])
        path.pop()
        rec_stack.discard(node)

    for node in adj:
        if node not in visited:
            dfs(node, [])

    return cycles


def _payload_errors(node: NodeConfig) -> list[str]:
    """What is missing from this node for it to be able to run at all.

    Kept as its own function because it is a per-node question, and because the
    list has to stay in step with ``executor._execute_node``: every raise there
    has an entry here, and a node type with nothing to require has none.

    Wording note — these strings must not contain the words "handle" or
    "default", which name the *routing* findings a caller may filter on.
    """
    errors: list[str] = []
    if "agent_input" in node.config and node.type != NodeType.agent:
        errors.append(
            f"Node '{node.id}' has input= but is a {node.type.value} node; input= is read "
            f"by agent nodes only (a tool node uses input_mapping=, a transformer template=)."
        )
    if node.type == NodeType.agent:
        if node.agent is None:
            errors.append(
                f"Node '{node.id}' is an agent node with no agent attached. "
                f"Pass chain.add_node('{node.id}', agent=<Agent>) — or pass tool=, "
                f"which makes it a tool node."
            )
    elif node.type == NodeType.tool:
        if node.tool is None:
            errors.append(
                f"Node '{node.id}' is a tool node with no tool attached. "
                f"Pass chain.add_node('{node.id}', tool=FunctionTool(name=..., fn=...))."
            )
    elif node.type == NodeType.transformer:
        if not node.config.get("template"):
            errors.append(
                f"Node '{node.id}' is a transformer with no template, so it can only "
                f"produce an empty string. Pass template='...'."
            )
    elif node.type == NodeType.parallel:
        if not node.config.get("agents"):
            errors.append(
                f"Node '{node.id}' is a parallel node with no children. Pass agents=[<Agent>, ...]."
            )
    elif node.type == NodeType.condition:
        if not node.config.get("conditions") and not node.config.get("decision"):
            errors.append(
                f"Node '{node.id}' is a condition node with no conditions, so it "
                f"decides nothing. Pass conditions=[...] or decision=Choice(...)."
            )
    return errors


def unmarked_loop_error(nodes: list[NodeConfig], edges: list[Edge]) -> str | None:
    """The error for a loop drawn with ordinary edges, or ``None`` when there is none.

    The executor orders nodes by the non-cyclic edges, so a back edge with neither
    ``max_iterations`` nor ``exit_condition`` was never followed: the nodes ran once, or
    (when every node sat on the loop) not at all, and the run still said "completed".
    ``validate()`` reports it, and since 1.106.0 a run raises it before any node runs.
    """
    node_ids = {n.id for n in nodes}
    following: dict[str, list[str]] = {n.id: [] for n in nodes}
    for e in edges:
        if not e.is_cyclic and e.source in node_ids and e.target in node_ids:
            following[e.source].append(e.target)

    def reaches(start: str, goal: str) -> bool:
        seen: set[str] = set()
        todo = list(following[start])
        while todo:
            nid = todo.pop()
            if nid == goal:
                return True
            if nid not in seen:
                seen.add(nid)
                todo.extend(following[nid])
        return False

    # Only the nodes ON a loop, not the ones after it that are merely blocked by it.
    on_loop = sorted(nid for nid in following if reaches(nid, nid))
    if not on_loop:
        return None
    return (
        f"Nodes {on_loop} form a loop through ordinary edges, which is never followed. "
        "Mark the edge that goes back with connect(..., max_iterations=N) "
        "(and exit_condition= to leave early)."
    )


def validate_chain(nodes: list[NodeConfig], edges: list[Edge]) -> list[str]:
    """Validate chain structure. Returns list of error messages."""
    errors: list[str] = []
    node_ids = {n.id for n in nodes}

    if not nodes:
        errors.append("Chain has no nodes")
        return errors

    # Check edge targets exist
    for edge in edges:
        if edge.source not in node_ids:
            errors.append(f"Edge source '{edge.source}' not found in nodes")
        if edge.target not in node_ids:
            errors.append(f"Edge target '{edge.target}' not found in nodes")

    # Check orphan nodes (no incoming or outgoing edges).
    # A node may explicitly opt out via ``config={"reachable": False}`` —
    # used for diagnostic nodes that are intentionally disconnected.
    sources = {e.source for e in edges}
    targets = {e.target for e in edges}
    connected = sources | targets
    for node in nodes:
        if node.config.get("reachable") is False:
            continue
        if len(nodes) > 1 and node.id not in connected:
            errors.append(f"Node '{node.id}' is orphaned (no edges)")

    # Per-node payload checks — the design-time half of the 1.67.0 rule that a
    # node which cannot run must say so. The executor now raises on each of
    # these, which is the enforcement; this is the same finding reported before
    # the run starts and before the model bill.
    for node in nodes:
        errors.extend(_payload_errors(node))

    # An agent node's input= naming a node that does not exist (1.105.0): it
    # would render empty and stop the run, so say so before the run starts.
    for node in nodes:
        template = node.config.get("agent_input")
        if not isinstance(template, str):
            continue
        for ref in re.findall(r"\{\{\s*node_results\.([^.}\s]+)", template):
            if ref not in node_ids:
                errors.append(
                    f"Node '{node.id}' input= reads node_results.{ref}, but there is no node "
                    f"'{ref}' in this chain."
                )

    # Check cyclic edges have max_iterations
    for edge in edges:
        if edge.is_cyclic:
            max_iter = edge.cycle_config.get("max_iterations")
            if not max_iter or max_iter < 1:
                errors.append(
                    f"Cyclic edge {edge.source} → {edge.target} must have max_iterations >= 1"
                )

    # A loop drawn with ordinary edges (1.105.0; a run refuses it since 1.106.0).
    loop_error = unmarked_loop_error(nodes, edges)
    if loop_error:
        errors.append(loop_error)

    # Routing rules — mirror the selection logic in
    # ``executor._select_outgoing_edges`` so misconfigured chains surface
    # at validate() time instead of silently fanning out.
    node_by_id = {n.id: n for n in nodes}
    by_source: dict[str, list[Edge]] = {n.id: [] for n in nodes}
    for e in edges:
        if not e.is_cyclic and e.source in by_source:
            by_source[e.source].append(e)

    for source_id, outs in by_source.items():
        if not outs:
            continue
        source_node = node_by_id.get(source_id)

        if source_node is not None and source_node.type == NodeType.condition:
            # ``handle`` strings the node can return — every branch in its
            # conditions list plus an implicit "default".
            condition_specs = source_node.config.get("conditions", []) or []
            handles = {str(c.get("handle", "default")) for c in condition_specs}
            handles.add("default")
            if source_node.config.get("decision"):
                # A decision node returns one handle per Choice option.
                from fastaiagent.chain.decision import decision_handles

                handles |= decision_handles(source_node.config["decision"])
            covered: set[str] = {e.label for e in outs if e.label}
            uncovered = handles - covered - {"default"}
            if uncovered:
                errors.append(
                    f"Condition node '{source_id}' returns handle(s) "
                    f"{sorted(uncovered)} that no outgoing edge labels. "
                    f"Add chain.connect('{source_id}', '<target>', label='<handle>')."
                )
            if "default" not in covered and not any(not e.label for e in outs):
                errors.append(
                    f"Condition node '{source_id}' has no default edge. "
                    f"Add an unlabeled chain.connect('{source_id}', '<target>')."
                )
            continue

        # Non-condition sources: if any outgoing edge has a condition,
        # multiple unconditional siblings are ambiguous defaults.
        conditional = [e for e in outs if e.condition]
        unconditional = [e for e in outs if not e.condition]
        if conditional and len(unconditional) > 1:
            default_targets = ", ".join(e.target for e in unconditional)
            errors.append(
                f"Source '{source_id}' has {len(unconditional)} default "
                f"(unconditional) edges to [{default_targets}] alongside conditional "
                f"edges — at most one default is allowed."
            )

    return errors
