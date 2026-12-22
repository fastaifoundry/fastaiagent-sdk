import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes, useLocation } from "react-router-dom";
import { renderWithProviders } from "@/test/utils";
import { EvalRunDetailPage } from "./EvalRunDetailPage";
import type { EvalCaseRow, EvalRunDetail, EvalRunRow } from "@/lib/types";

function run(over: Partial<EvalRunRow> = {}): EvalRunRow {
  return {
    run_id: "r1",
    run_name: "nightly",
    dataset_name: "qa.jsonl",
    agent_name: "support",
    agent_version: null,
    scorers: ["exact_match", "judge"],
    started_at: "2026-10-14T10:00:00+00:00",
    finished_at: "2026-10-14T10:01:05+00:00",
    pass_count: 16,
    fail_count: 4,
    pass_rate: 0.8,
    metadata: {},
    kind: "evaluate",
    summary_version: 2,
    case_count: 10,
    case_pass_count: 6,
    case_fail_count: 2,
    case_error_count: 2,
    case_pass_rate: 0.75,
    check_error_count: 1,
    check_skip_count: 4,
    agent_cost_usd: 0.0123,
    agent_cost_known: true,
    eval_cost_usd: 0.004,
    eval_cost_known: false,
    cost_usd: 0.0123,
    avg_latency_ms: 2100,
    scorer_summary: {
      exact_match: { pass: 7, fail: 2, errored: 0, skipped: 1 },
      judge: { pass: 9, fail: 2, errored: 1, skipped: 3 },
    },
    gate: null,
    ...over,
  };
}

const CASE: EvalCaseRow = {
  case_id: "c1",
  run_id: "r1",
  ordinal: 0,
  input: "hi",
  expected_output: "hello",
  actual_output: "hello",
  trace_id: "t1",
  per_scorer: { exact_match: { passed: true, score: 1 } },
  error: null,
  scoring_trace_id: "st1",
};

/** api.ts boundary (fetch) is the only mock surface. */
function mockRun(detail: EvalRunDetail) {
  return vi.spyOn(globalThis, "fetch").mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify(detail), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    )
  );
}

function renderPage() {
  return renderWithProviders(
    <Routes>
      <Route path="/evals/:runId" element={<EvalRunDetailPage />} />
    </Routes>,
    { route: "/evals/r1" }
  );
}

function stat(label: string): HTMLElement {
  const el = document.querySelector<HTMLElement>(`[data-stat="${label}"]`);
  if (!el) throw new Error(`no stat ${label}`);
  return el;
}

describe("EvalRunDetailPage headline", () => {
  it("shows cases first, then checks, from the run row (not the filtered list)", async () => {
    // Only one case is in the (filtered) list; the run row says 2 errored.
    mockRun({ run: run(), cases: [CASE], total_cases: 10 });
    renderPage();
    await screen.findByTestId("eval-headline");

    expect(stat("Cases passed")).toHaveTextContent("75%");
    expect(stat("Cases passed")).toHaveTextContent("6/8");
    expect(stat("Failed")).toHaveTextContent("2");
    expect(stat("Errored")).toHaveTextContent("2");
    expect(stat("Checks")).toHaveTextContent("80%");
    expect(stat("Checks")).toHaveTextContent("16/20 · 4 n/a · 1 errored");
    expect(stat("Checks").getAttribute("title")).toMatch(/--eval-fail-under/);
    expect(stat("Agent cost")).toHaveTextContent("$0.0123");
    expect(stat("Eval cost")).toHaveTextContent("partial");
    expect(stat("Started")).toHaveTextContent("took 1m 5s");
    // The case-list chip also reads the run row.
    expect(screen.getByText("2 errored")).toBeInTheDocument();
  });

  it("renders — for a null rate and an untraced cost, never 0%", async () => {
    mockRun({
      run: run({
        case_pass_rate: null,
        pass_rate: null,
        case_pass_count: 0,
        case_fail_count: 0,
        case_error_count: 3,
        agent_cost_usd: null,
        agent_cost_known: false,
        eval_cost_usd: null,
        eval_cost_known: false,
      }),
      cases: [],
      total_cases: 3,
    });
    renderPage();
    await screen.findByTestId("eval-headline");
    expect(within(stat("Cases passed")).getByText("—")).toBeInTheDocument();
    expect(within(stat("Checks")).getByText("—")).toBeInTheDocument();
    expect(stat("Cases passed")).not.toHaveTextContent("0%");
    const agentValue = within(stat("Agent cost")).getByText("—");
    expect(agentValue.getAttribute("title")).toMatch(/not traced/);
    expect(within(stat("Eval cost")).getByText("—")).toBeInTheDocument();
  });

  it("shows scorer chips with errored and n/a counts", async () => {
    mockRun({ run: run(), cases: [CASE], total_cases: 10 });
    renderPage();
    const chips = await screen.findByTestId("scorer-chips");
    expect(chips).toHaveTextContent("judge9/11· 1 errored · 3 n/a");
    expect(chips).toHaveTextContent("exact_match7/9· 1 n/a");
  });

  it("explains a dataset check and a run stored under the old rules", async () => {
    mockRun({
      run: run({ kind: "ui-echo", agent_name: "editor-echo", summary_version: null }),
      cases: [CASE],
      total_cases: 1,
    });
    renderPage();
    expect(await screen.findByTestId("echo-banner")).toHaveTextContent(
      "Dataset check — not a model evaluation."
    );
    expect(screen.getByTestId("legacy-banner")).toHaveTextContent(/stored before 1.89/);
  });

  it("shows no banners for a current evaluate run", async () => {
    mockRun({ run: run(), cases: [CASE], total_cases: 1 });
    renderPage();
    await screen.findByTestId("eval-headline");
    expect(screen.queryByTestId("echo-banner")).toBeNull();
    expect(screen.queryByTestId("legacy-banner")).toBeNull();
    expect(screen.queryByTestId("agent-ci-panel")).toBeNull();
  });

  it("shows the gate panel, scorer configuration and hardening when recorded", async () => {
    mockRun({
      run: run({
        gate: { outcome: "failed", checks: [], thresholds: { "overall.pass_rate": 0.9 } },
        metadata: {
          scorer_config: {
            judge: { type: "LLMJudge", criteria: "helpfulness", scale: "1-5", model: "gpt-4o" },
          },
          hardening: {
            model: "gpt-4o",
            failure_count: 2,
            recommendations: [
              { target: "system_prompt", recommendation: "Ask for the order id", rationale: "Two cases lacked it" },
            ],
          },
        },
      }),
      cases: [CASE],
      total_cases: 1,
    });
    renderPage();
    const panel = await screen.findByTestId("agent-ci-panel");
    expect(within(panel).getByText("failed")).toBeInTheDocument();
    const config = screen.getByTestId("scorer-config-card");
    expect(config).toHaveTextContent("helpfulness");
    expect(config).toHaveTextContent("LLMJudge");
    const hardening = screen.getByTestId("hardening-card");
    expect(hardening).toHaveTextContent("Ask for the order id");
    expect(hardening).toHaveTextContent("2 failures analysed");
  });
});

describe("EvalRunDetailPage run again (1.108.0)", () => {
  const REQUEST = {
    dataset: "orders",
    agent_name: "support",
    mode: "agent" as const,
    scorers: ["contains"],
  };

  function LocationProbe() {
    const location = useLocation();
    return <div data-testid="location">{location.pathname + location.search}</div>;
  }

  function renderWithCompare() {
    return renderWithProviders(
      <Routes>
        <Route path="/evals/:runId" element={<EvalRunDetailPage />} />
        <Route path="/evals/compare" element={<LocationProbe />} />
      </Routes>,
      { route: "/evals/r1" }
    );
  }

  it("repeats a UI-started run and opens Compare on the pair", async () => {
    const posts: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : (input as Request).url;
      const isPost = (init?.method ?? "GET").toUpperCase() === "POST";
      if (isPost) posts.push(url);
      const body = isPost
        ? { run_id: "r2", rerun_of: "r1" }
        : { run: run({ metadata: { run_request: REQUEST } }), cases: [CASE], total_cases: 1 };
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    renderWithCompare();

    await userEvent.setup().click(await screen.findByRole("button", { name: "Run again" }));

    expect(await screen.findByTestId("location")).toHaveTextContent("/evals/compare?a=r1&b=r2");
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatch(/\/api\/evals\/r1\/rerun$/);
  });

  it("offers no Run again for a run that was not started from the UI", async () => {
    mockRun({ run: run(), cases: [CASE], total_cases: 1 });
    renderPage();
    await screen.findByText("hi");
    expect(screen.queryByRole("button", { name: "Run again" })).toBeNull();
  });

  it("links a repeat back to the run it repeats", async () => {
    mockRun({
      run: run({ metadata: { run_request: REQUEST, rerun_of: "r0-abcdefgh" } }),
      cases: [CASE],
      total_cases: 1,
    });
    renderPage();
    const banner = await screen.findByTestId("rerun-banner");
    expect(within(banner).getByRole("link", { name: "run r0-abcde" })).toHaveAttribute(
      "href",
      "/evals/r0-abcdefgh"
    );
    expect(within(banner).getByRole("link", { name: "Compare the two" })).toHaveAttribute(
      "href",
      "/evals/compare?a=r0-abcdefgh&b=r1"
    );
  });
});

describe("EvalRunDetailPage case time and cost (1.108.0)", () => {
  const cases: EvalCaseRow[] = [
    { ...CASE, case_id: "c0", ordinal: 0, input: "quick", latency_ms: 120, cost_usd: 0.002, cost_known: true, tokens: 900 },
    { ...CASE, case_id: "c1", ordinal: 1, input: "slow", latency_ms: 4200, cost_usd: 0.0005, cost_known: false, tokens: 300 },
    { ...CASE, case_id: "c2", ordinal: 2, input: "untraced", trace_id: null, latency_ms: null, cost_usd: null, tokens: null },
  ];

  /** The Input cell of each row, top to bottom. */
  function order(): string[] {
    return screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell")[3]?.textContent ?? "");
  }

  it("shows each case's time and cost, flags a partial cost, and a dash with no trace", async () => {
    mockRun({ run: run(), cases, total_cases: 3 });
    renderPage();
    const slow = (await screen.findByText("slow")).closest("tr")!;
    expect(slow).toHaveTextContent("4.20s");
    expect(slow).toHaveTextContent("≥ $0.000500");
    const untraced = screen.getByText("untraced").closest("tr")!;
    const cells = within(untraced).getAllByRole("cell");
    expect(cells[cells.length - 3]).toHaveTextContent("—");
    expect(cells[cells.length - 2]).toHaveTextContent("—");
  });

  it("sorts by time: slowest first, then fastest, then dataset order; no value last", async () => {
    mockRun({ run: run(), cases, total_cases: 3 });
    renderPage();
    await screen.findByText("slow");
    expect(order()).toEqual(["quick", "slow", "untraced"]);

    const user = userEvent.setup();
    const time = screen.getByRole("button", { name: "Time" });
    const timeHeader = screen.getByRole("columnheader", { name: "Time" });

    await user.click(time);
    expect(timeHeader).toHaveAttribute("aria-sort", "descending");
    expect(order()).toEqual(["slow", "quick", "untraced"]);

    await user.click(time);
    expect(timeHeader).toHaveAttribute("aria-sort", "ascending");
    expect(order()).toEqual(["quick", "slow", "untraced"]);

    await user.click(time);
    expect(timeHeader).toHaveAttribute("aria-sort", "none");
    expect(order()).toEqual(["quick", "slow", "untraced"]);
  });

  it("sorts by cost, cheapest first on the second click", async () => {
    mockRun({ run: run(), cases, total_cases: 3 });
    renderPage();
    await screen.findByText("slow");
    const user = userEvent.setup();
    const cost = screen.getByRole("button", { name: "Cost" });

    await user.click(cost);
    expect(order()).toEqual(["quick", "slow", "untraced"]);
    await user.click(cost);
    expect(order()).toEqual(["slow", "quick", "untraced"]);
  });
});

describe("EvalRunDetailPage repeated runs", () => {
  const FAILED = { exact_match: { passed: false, score: 0 } };
  const at = (id: string, ordinal: number, over: Partial<EvalCaseRow> = {}): EvalCaseRow => ({
    ...CASE,
    case_id: id,
    ordinal,
    input: ordinal % 2 ? "second question" : "first question",
    ...over,
  });

  it("shows one line per dataset row, and its runs when opened", async () => {
    mockRun({
      run: run({ metadata: { repeats: 2 } }),
      cases: [at("a1", 0), at("b1", 1), at("a2", 2, { per_scorer: FAILED }), at("b2", 3)],
      total_cases: 4,
      rows: [
        { row: 0, case_ids: ["a1", "a2"], passed: 1, judged: 2, total: 2 },
        { row: 1, case_ids: ["b1", "b2"], passed: 2, judged: 2, total: 2 },
      ],
    });
    renderPage();
    expect(await screen.findByTestId("repeated-row-0")).toHaveTextContent("1 of 2");
    expect(screen.getByTestId("repeated-row-1")).toHaveTextContent("2 of 2");
    expect(stat("Passed every run")).toHaveTextContent("1/2");
    expect(screen.queryByText("run 2")).not.toBeInTheDocument();
    await userEvent.click(screen.getAllByLabelText("Expand row")[0]!);
    expect(screen.getByText("run 1")).toBeInTheDocument();
    expect(screen.getByTestId("case-outcome-a2")).toHaveTextContent("failed");
    expect(screen.queryByTestId("case-outcome-b1")).not.toBeInTheDocument();
  });

  it("keeps a row's count when a filter hides some of its runs", async () => {
    mockRun({
      run: run({ metadata: { repeats: 2 } }),
      cases: [at("a2", 2, { per_scorer: FAILED })],
      total_cases: 4,
      rows: [
        { row: 0, case_ids: ["a1", "a2"], passed: 1, judged: 2, total: 2 },
        { row: 1, case_ids: ["b1", "b2"], passed: 2, judged: 2, total: 2 },
      ],
    });
    renderPage();
    expect(await screen.findByTestId("repeated-row-0")).toHaveTextContent("1 of 2");
    expect(screen.queryByTestId("repeated-row-1")).not.toBeInTheDocument();
    await userEvent.click(screen.getByLabelText("Expand row"));
    expect(screen.getByText("run 2")).toBeInTheDocument();
  });

  it("lists cases one by one when nothing was repeated", async () => {
    mockRun({ run: run(), cases: [CASE], total_cases: 1, rows: null });
    renderPage();
    expect(await screen.findByTestId("case-outcome-c1")).toBeInTheDocument();
    expect(stat("Failed")).toHaveTextContent("2");
  });
});
