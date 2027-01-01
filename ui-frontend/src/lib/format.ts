/**
 * Small formatters shared across trace / eval / guardrail surfaces.
 * Keep logic here so display stays consistent.
 */

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null) return "—";
  if (ms < 1) return "<1ms";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)}s`;
  const m = Math.floor(s / 60);
  const rem = Math.round(s - m * 60);
  return `${m}m ${rem}s`;
}

/**
 * Format a USD cost.
 *
 * Sub-cent values are shown in full rather than scaled. The previous
 * `$0.31m` (milli-dollars) collided with `formatTokens`' `M` for millions in
 * the same metadata row, so a third of a cent could read as $310,000. Extra
 * decimals are cheap; an ambiguous unit is not.
 */
export function formatCost(usd: number | null | undefined): string {
  if (usd == null || usd === 0) return "—";
  if (usd < 0.000001) return "<$0.000001";
  if (usd < 0.001) return `$${usd.toFixed(6)}`;
  if (usd < 1) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

/**
 * A trace's cost. `cost_known: false` means a model call had no price: the sum
 * misses it, so it reads "≥" (1.115.0). A cost that is not known at all is "—".
 */
export function traceCostLabel(trace: { total_cost_usd: number | null; cost_known?: boolean }): {
  text: string;
  title?: string;
} {
  const text = formatCost(trace.total_cost_usd);
  if (!trace.total_cost_usd || trace.cost_known !== false) return { text };
  return { text: `≥ ${text}`, title: "at least this much: a model call had no price" };
}

export function formatTokens(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

export function formatTimeAgo(iso: string | null | undefined): string {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const diff = Date.now() - then;
  const sec = Math.max(0, Math.round(diff / 1000));
  if (sec < 10) return "just now";
  if (sec < 60) return `${sec}s ago`;
  const min = Math.round(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hr = Math.round(min / 60);
  if (hr < 24) return `${hr}h ago`;
  const days = Math.round(hr / 24);
  if (days < 7) return `${days}d ago`;
  return new Date(iso).toLocaleDateString();
}

/**
 * Absolute local timestamp, compact enough for a table column.
 *
 * Deliberately separate from `formatTimeAgo` rather than replacing it: that
 * helper is shared by ~25 surfaces (evals, guardrails, KB, agents, playground…)
 * and changing it would silently restyle all of them.
 *
 * Seconds are included because traces frequently fire within the same minute —
 * minute precision would render consecutive runs as identical timestamps.
 *
 * The stored value carries a UTC offset (…+00:00), so this renders in the
 * viewer's local timezone, which is what you want when correlating a run
 * against something else that happened on this machine.
 */
export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

/** Full local timestamp for tooltips — includes the year and timezone name. */
export function formatDateTimeFull(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    dateStyle: "full",
    timeStyle: "long",
  });
}

export function shortTraceId(id: string): string {
  return id.length <= 10 ? id : `${id.slice(0, 8)}…${id.slice(-4)}`;
}

export function copyToClipboard(text: string): Promise<void> {
  if (typeof navigator === "undefined" || !navigator.clipboard) {
    return Promise.reject(new Error("Clipboard unavailable"));
  }
  return navigator.clipboard.writeText(text);
}
