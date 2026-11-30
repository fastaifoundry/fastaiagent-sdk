import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "@/test/utils";
import { SaveAsTestDialog } from "./SaveAsTestDialog";

/**
 * A regression case saved from Replay links to the rerun that fixed it
 * (1.107.0). The route has taken the rerun's trace id since 1.14.1, but the
 * dialog never sent one, so every case saved from the UI had an empty
 * ``trace_id`` and ``fixed_trace_id``. The api.ts boundary (fetch) is the only
 * mock surface.
 */

function stubApi() {
  const bodies: Record<string, unknown>[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = typeof input === "string" ? input : (input as Request).url;
    if (url.endsWith("/api/replay/forks/f1/save-as-test")) {
      bodies.push(JSON.parse(String(init?.body)));
    }
    return new Response(JSON.stringify({ path: "/p/regression_tests.jsonl" }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  });
  return bodies;
}

function renderDialog(rerunTraceId?: string | null) {
  renderWithProviders(
    <SaveAsTestDialog
      open
      onOpenChange={() => {}}
      forkId="f1"
      originalInput="refund?"
      originalOutput="REFUND_OK"
      rerunTraceId={rerunTraceId}
    />
  );
}

afterEach(() => vi.restoreAllMocks());

describe("SaveAsTestDialog", () => {
  it("sends the rerun's trace id with the case", async () => {
    const bodies = stubApi();
    renderDialog("rerun-trace-1");

    await userEvent.setup().click(screen.getByRole("button", { name: /Save test case/ }));

    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({
      input: "refund?",
      expected_output: "REFUND_OK",
      trace_id: "rerun-trace-1",
    });
  });

  it("sends no trace id when the rerun produced no trace", async () => {
    const bodies = stubApi();
    renderDialog(null);

    await userEvent.setup().click(screen.getByRole("button", { name: /Save test case/ }));

    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({ input: "refund?", expected_output: "REFUND_OK" });
  });
});
