import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test/utils";
import { CaseLabel, LabelAgreement, ToolCallList } from "./CaseReview";
import type { EvalCaseRow } from "@/lib/types";

const CASE: EvalCaseRow = {
  case_id: "c1",
  run_id: "r1",
  ordinal: 0,
  input: "q",
  expected_output: null,
  actual_output: "a",
  trace_id: null,
  per_scorer: {},
};

/** api.ts boundary (fetch) is the only mock surface; returns the bodies sent. */
function capturePuts() {
  const sent: { url: string; body: unknown }[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    sent.push({
      url: typeof input === "string" ? input : (input as Request).url,
      body: JSON.parse(String(init?.body ?? "null")),
    });
    return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
  });
  return sent;
}

describe("CaseLabel", () => {
  it("saves a verdict, and pressing it again clears it", async () => {
    const sent = capturePuts();
    const { unmount } = renderWithProviders(<CaseLabel case_={CASE} />);
    expect(screen.queryByLabelText("Why (optional)")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Wrong" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.url).toContain("/evals/r1/cases/c1/label");
    expect(sent[0]!.body).toEqual({ passed: false, note: "" });
    unmount();

    renderWithProviders(<CaseLabel case_={{ ...CASE, human_passed: 0, human_note: "invented" }} />);
    const wrong = screen.getByRole("button", { name: "Wrong" });
    expect(wrong).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(wrong);
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]!.body).toMatchObject({ passed: null });
  });

  it("saves a note on blur only when it changed", async () => {
    const sent = capturePuts();
    renderWithProviders(<CaseLabel case_={{ ...CASE, human_passed: 1, human_note: "ok" }} />);
    const note = screen.getByLabelText("Why (optional)");
    fireEvent.blur(note);
    expect(sent).toHaveLength(0);
    fireEvent.change(note, { target: { value: "matches the lookup" } });
    fireEvent.blur(note);
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]!.body).toEqual({ passed: true, note: "matches the lookup" });
  });
});

describe("LabelAgreement", () => {
  it("says which way the checks were wrong, per scorer when there are several", () => {
    const tally = { judged: 5, agreed: 3, wrong_passes: 2, wrong_fails: 0 };
    renderWithProviders(
      <LabelAgreement
        agreement={{
          labelled: 5,
          overall: tally,
          scorers: { judge: tally, tone: { judged: 0, agreed: 0, wrong_passes: 0, wrong_fails: 0 } },
        }}
      />
    );
    const box = screen.getByTestId("label-agreement");
    expect(box).toHaveTextContent("60% · agrees on 3 of 5 · passed 2 you marked wrong");
    expect(box).not.toHaveTextContent("you marked right");
    expect(box).toHaveTextContent("tone: no verdict on the labelled cases");
  });
});

describe("ToolCallList", () => {
  it("shows results and errors, and says so when no tool was called", () => {
    const { unmount } = renderWithProviders(<ToolCallList calls={[]} />);
    expect(screen.getByTestId("case-tool-calls")).toHaveTextContent("The agent called no tool");
    unmount();
    renderWithProviders(
      <ToolCallList
        calls={[
          { name: "order_status", arguments: { id: "A1" }, output: "shipped" },
          { name: "refund", arguments: {}, error: "denied" },
        ]}
      />
    );
    const box = screen.getByTestId("case-tool-calls");
    expect(box).toHaveTextContent('order_status({"id":"A1"}) → shipped');
    expect(box).toHaveTextContent("refund({}) → error: denied");
  });
});
