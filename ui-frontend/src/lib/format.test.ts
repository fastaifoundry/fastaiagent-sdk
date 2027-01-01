import { describe, expect, it } from "vitest";
import {
  formatCost,
  formatDateTime,
  formatDateTimeFull,
  formatDurationMs,
  formatTimeAgo,
  formatTokens,
  shortTraceId,
  traceCostLabel,
} from "./format";

describe("formatDurationMs", () => {
  it("handles null/undefined", () => {
    expect(formatDurationMs(null)).toBe("—");
    expect(formatDurationMs(undefined)).toBe("—");
  });

  it("formats sub-ms durations", () => {
    expect(formatDurationMs(0.4)).toBe("<1ms");
  });

  it("formats ms", () => {
    expect(formatDurationMs(47)).toBe("47ms");
    expect(formatDurationMs(999)).toBe("999ms");
  });

  it("formats seconds with sensible precision", () => {
    expect(formatDurationMs(1234)).toBe("1.23s");
    expect(formatDurationMs(12345)).toBe("12.3s");
  });

  it("formats minutes + seconds", () => {
    expect(formatDurationMs(65_000)).toBe("1m 5s");
    expect(formatDurationMs(180_000)).toBe("3m 0s");
  });
});

describe("formatCost", () => {
  it("treats null and zero as dash", () => {
    expect(formatCost(null)).toBe("—");
    expect(formatCost(0)).toBe("—");
  });

  it("shows sub-cent amounts in full, with no scaled unit", () => {
    // Regression: this used to render "$0.50m" (milli-dollars), which sat
    // next to formatTokens' "M" for millions in the same metadata row and
    // could be read as $500,000.
    expect(formatCost(0.0005)).toBe("$0.000500");
    expect(formatCost(0.000313)).toBe("$0.000313");
    expect(formatCost(0.0005)).not.toContain("m");
  });

  it("floors vanishingly small amounts instead of showing $0.000000", () => {
    expect(formatCost(0.0000005)).toBe("<$0.000001");
  });

  it("formats cents with four decimals", () => {
    expect(formatCost(0.01234)).toBe("$0.0123");
  });

  it("formats dollars with two decimals", () => {
    expect(formatCost(1.5)).toBe("$1.50");
    expect(formatCost(123.456)).toBe("$123.46");
  });
});

describe("formatTokens", () => {
  it("passes through small counts", () => {
    expect(formatTokens(0)).toBe("0");
    expect(formatTokens(999)).toBe("999");
  });

  it("abbreviates thousands", () => {
    expect(formatTokens(1234)).toBe("1.2k");
  });

  it("abbreviates millions", () => {
    expect(formatTokens(1_200_000)).toBe("1.2M");
  });

  it("handles null", () => {
    expect(formatTokens(null)).toBe("—");
  });
});

describe("formatTimeAgo", () => {
  it("returns dash for empty", () => {
    expect(formatTimeAgo(null)).toBe("—");
    expect(formatTimeAgo("")).toBe("—");
  });

  it("returns 'just now' for <10s", () => {
    const now = new Date().toISOString();
    expect(formatTimeAgo(now)).toBe("just now");
  });

  it("returns seconds past for >=10s", () => {
    const iso = new Date(Date.now() - 45_000).toISOString();
    expect(formatTimeAgo(iso)).toBe("45s ago");
  });

  it("returns minutes past when appropriate", () => {
    const iso = new Date(Date.now() - 7 * 60_000).toISOString();
    expect(formatTimeAgo(iso)).toBe("7m ago");
  });

  it("returns hours past when appropriate", () => {
    const iso = new Date(Date.now() - 3 * 60 * 60_000).toISOString();
    expect(formatTimeAgo(iso)).toBe("3h ago");
  });
});

describe("formatDateTime", () => {
  // Asserted against the parsed Date rather than a literal string: the output
  // is locale- and timezone-dependent, and hardcoding "Aug 27, 21:44:53" would
  // fail on any machine (or CI runner) outside the author's timezone.
  const ISO = "2026-08-27T21:44:53+00:00";

  it("renders in the viewer's local timezone, not UTC", () => {
    const d = new Date(ISO);
    const out = formatDateTime(ISO);
    expect(out).toContain(String(d.getHours()).padStart(2, "0"));
    expect(out).toContain(String(d.getDate()).padStart(2, "0"));
  });

  it("includes seconds — traces routinely fire within the same minute", () => {
    expect(formatDateTime(ISO)).toContain("53");
  });

  it("uses 24-hour time so the column stays aligned", () => {
    expect(formatDateTime(ISO)).not.toMatch(/[ap]\.?m\.?/i);
  });

  it("handles a missing timestamp", () => {
    expect(formatDateTime(null)).toBe("—");
    expect(formatDateTime(undefined)).toBe("—");
    expect(formatDateTime("")).toBe("—");
  });

  it("passes an unparseable value through rather than showing 'Invalid Date'", () => {
    expect(formatDateTime("not-a-date")).toBe("not-a-date");
  });

  it("distinguishes two traces one second apart", () => {
    const a = formatDateTime("2026-08-27T21:44:53+00:00");
    const b = formatDateTime("2026-08-27T21:44:54+00:00");
    expect(a).not.toBe(b);
  });
});

describe("formatDateTimeFull", () => {
  it("includes the year, which the compact form omits", () => {
    expect(formatDateTimeFull("2026-08-27T21:44:53+00:00")).toContain("2026");
  });

  it("handles missing and invalid values", () => {
    expect(formatDateTimeFull(null)).toBe("—");
    expect(formatDateTimeFull("nope")).toBe("nope");
  });
});

describe("shortTraceId", () => {
  it("passes short ids through", () => {
    expect(shortTraceId("abc")).toBe("abc");
  });

  it("collapses long ids", () => {
    expect(shortTraceId("abcdef0123456789fedcba")).toBe("abcdef01…dcba");
  });
});

describe("traceCostLabel", () => {
  it("marks a sum that misses a model call with no price", () => {
    const c = traceCostLabel({ total_cost_usd: 0.0000053, cost_known: false });
    expect(c.text).toBe("≥ $0.000005");
    expect(c.title).toMatch(/at least this much/);
  });

  it("leaves a full cost, and a payload without the field, as they were", () => {
    expect(traceCostLabel({ total_cost_usd: 0.0042, cost_known: true })).toEqual({ text: "$0.0042" });
    expect(traceCostLabel({ total_cost_usd: 0.0042 })).toEqual({ text: "$0.0042" });
  });

  it("keeps the dash when there is no cost to show", () => {
    expect(traceCostLabel({ total_cost_usd: null, cost_known: false })).toEqual({ text: "—" });
    expect(traceCostLabel({ total_cost_usd: 0, cost_known: false })).toEqual({ text: "—" });
    expect(traceCostLabel({ total_cost_usd: null, cost_known: true })).toEqual({ text: "—" });
  });
});
