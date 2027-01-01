/**
 * Which span attributes hold what a step was given and what it produced, by the
 * names the SDK writes. Shared by the trace page and the comparison page, which
 * had its own list of names no SDK span has (1.115.0). Mirrored by
 * ``_INPUT_ATTR_KEYS`` / ``_OUTPUT_ATTR_KEYS`` in ``fastaiagent/trace/replay.py``.
 */
export const INPUT_KEYS = new Set([
  "gen_ai.request.messages",
  "gen_ai.request.prompt",
  "agent.input",
  "chain.input",
  "swarm.input",
  "supervisor.input",
  "tool.input",
  "tool.args",
  "retrieval.query",
  "memory.query",
  // A Playground run's root: the resolved prompt it sent (1.89.0).
  "fastaiagent.playground.input",
  "input",
]);

export const OUTPUT_KEYS = new Set([
  "gen_ai.response.content",
  "gen_ai.response.tool_calls",
  "agent.output",
  "chain.output",
  "swarm.output",
  "supervisor.output",
  "tool.output",
  "tool.result",
  "retrieval.doc_ids",
  "retrieval.result_count",
  "memory.snippets",
  "memory.scores",
  "memory.rendered_count",
  "memory.deduped_count",
  "memory.message_count",
  "memory.action",
  "memory.detail",
  "fastaiagent.playground.output",
  "output",
]);

export function tryParseJson(value: unknown): unknown {
  if (typeof value !== "string") return value;
  const trimmed = value.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return value;
  try {
    return JSON.parse(trimmed);
  } catch {
    return value;
  }
}
