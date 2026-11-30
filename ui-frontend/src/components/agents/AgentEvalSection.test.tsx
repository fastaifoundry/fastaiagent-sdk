import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderWithProviders } from "@/test/utils";
import { AgentEvalSection } from "./AgentEvalSection";

/**
 * The Agent page's Evaluation tab (1.108.0): the agent's own eval runs, asked
 * for by agent name and without dataset checks or AutoLLM candidates. The
 * api.ts boundary (fetch) is the only mock surface.
 */

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

function stubApi(rows: Record<string, unknown>[], total = rows.length) {
  const urls: string[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = typeof input === "string" ? input : (input as Request).url;
    urls.push(url);
    if (url.includes("/api/evals/trend")) return json({ points: [] });
    if (url.includes("/api/evals?")) return json({ rows, total, page: 1, page_size: 10 });
    return json({});
  });
  return urls;
}

const RUN = {
  run_id: "r1",
  run_name: "nightly",
  dataset_name: "orders.jsonl",
  agent_name: "support",
  agent_version: null,
  scorers: ["contains"],
  started_at: "2026-11-30T10:00:00+00:00",
  finished_at: "2026-11-30T10:00:05+00:00",
  pass_count: 9,
  fail_count: 1,
  pass_rate: 0.9,
  metadata: { gate_outcome: "failed" },
  kind: "pytest",
  case_count: 10,
  case_pass_count: 8,
  case_fail_count: 1,
  case_error_count: 1,
  case_pass_rate: 0.8889,
};

afterEach(() => vi.restoreAllMocks());

describe("AgentEvalSection", () => {
  it("asks for this agent's runs, leaving out dataset checks and AutoLLM candidates", async () => {
    const urls = stubApi([RUN]);
    renderWithProviders(<AgentEvalSection agentName="support" />);

    await screen.findByTestId("agent-eval-row-r1");
    const list = new URL(urls.find((u) => u.includes("/api/evals?"))!, "http://x");
    expect(list.searchParams.get("agent")).toBe("support");
    expect(list.searchParams.get("exclude_kind")).toBe("ui-echo,optimize");
    const trend = new URL(urls.find((u) => u.includes("/api/evals/trend"))!, "http://x");
    expect(trend.searchParams.get("agent")).toBe("support");
    expect(trend.searchParams.get("include")).toBeNull();
  });

  it("shows cases first, the errored count and the gate for each run", async () => {
    stubApi([RUN], 14);
    renderWithProviders(<AgentEvalSection agentName="support" />);

    const row = await screen.findByTestId("agent-eval-row-r1");
    expect(row).toHaveTextContent("nightly");
    expect(row).toHaveTextContent("orders.jsonl");
    expect(row).toHaveTextContent("89% (8/9)");
    expect(within(row).getByText("failed")).toBeInTheDocument();
    expect(within(row).getAllByRole("cell")[3]).toHaveTextContent("1");
    expect(screen.getByText("Latest eval runs (1 of 14)")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "All runs" })).toHaveAttribute(
      "href",
      "/evals?q=support"
    );
  });

  it("says how to get a first run when there is none", async () => {
    stubApi([]);
    renderWithProviders(<AgentEvalSection agentName="support" />);

    expect(await screen.findByText("No eval runs for this agent yet")).toBeInTheDocument();
    expect(screen.getByText(/press Run eval/)).toBeInTheDocument();
  });
});
