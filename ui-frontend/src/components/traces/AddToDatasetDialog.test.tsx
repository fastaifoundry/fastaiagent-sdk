import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithProviders } from "@/test/utils";
import { AddToDatasetDialog } from "./AddToDatasetDialog";

/**
 * "Add to dataset" (1.108.0): the dialog picks a dataset and whether the
 * agent's answer is the expected output, posts the trace ids, then shows what
 * was added and what was skipped. The api.ts boundary (fetch) is the only
 * mock surface.
 */

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function stubApi(datasets: string[], result: Record<string, unknown>) {
  const posts: { url: string; body: Record<string, unknown> }[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = typeof input === "string" ? input : (input as Request).url;
    const method = (init?.method ?? "GET").toUpperCase();
    if (method === "GET" && url.endsWith("/api/datasets")) {
      // Like the server: a dataset the post created is in the list afterwards.
      const created = posts.length && typeof result.dataset === "string" ? [result.dataset] : [];
      const listed = Array.from(new Set([...created, ...datasets]));
      return json(
        listed.map((name) => ({
          name,
          case_count: 1,
          modified_at: "2026-11-30T00:00:00Z",
          created_at: "2026-11-30T00:00:00Z",
          has_multimodal: false,
        }))
      );
    }
    if (method === "POST" && url.includes("/cases/from-traces")) {
      posts.push({ url, body: JSON.parse(String(init?.body)) });
      return json(result);
    }
    return json({});
  });
  return posts;
}

function renderDialog(traceIds: string[]) {
  renderWithProviders(<AddToDatasetDialog traceIds={traceIds} open onOpenChange={() => {}} />);
}

afterEach(() => vi.restoreAllMocks());

describe("AddToDatasetDialog", () => {
  it("adds a trace to an existing dataset with the answer as expected", async () => {
    const posts = stubApi(["support"], {
      dataset: "support",
      added: 1,
      needs_review: 0,
      skipped: [],
      total_cases: 2,
    });
    renderDialog(["t1"]);

    await screen.findByRole("option", { name: "support" });
    await userEvent.setup().click(screen.getByRole("button", { name: /Add to dataset/ }));

    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toMatch(/\/api\/datasets\/support\/cases\/from-traces$/);
    expect(posts[0].body).toEqual({ trace_ids: ["t1"], expected: "output", create: false });
    expect(await screen.findByTestId("add-to-dataset-result")).toHaveTextContent(
      "Added 1 case to support (2 in total)."
    );
  });

  it("creates a new dataset in review mode and lists what was skipped", async () => {
    const user = userEvent.setup();
    const posts = stubApi([], {
      dataset: "regressions",
      added: 1,
      needs_review: 1,
      skipped: [{ trace_id: "t2-abcdef", reason: "no agent run in this trace" }],
      total_cases: 1,
    });
    renderDialog(["t1", "t2-abcdef"]);

    // No datasets yet, so the dialog opens on "New dataset…".
    const nameBox = await screen.findByLabelText("New dataset name");
    fireEvent.change(nameBox, { target: { value: "regressions" } });
    await user.click(screen.getByLabelText(/Leave it empty for review/));
    await user.click(screen.getByRole("button", { name: /Add 2 traces/ }));

    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toMatch(/\/api\/datasets\/regressions\/cases\/from-traces$/);
    expect(posts[0].body).toEqual({
      trace_ids: ["t1", "t2-abcdef"],
      expected: "review",
      create: true,
    });
    const result = await screen.findByTestId("add-to-dataset-result");
    expect(result).toHaveTextContent("1 still needs an expected answer.");
    expect(result).toHaveTextContent("t2-abcdef: no agent run in this trace");
  });

  it("keeps the result on screen when the dataset list refreshes after saving", async () => {
    // Found by driving the real UI: saving refetches the list, the new dataset
    // became the first one, and the dialog reset itself and dropped the result.
    let lists = 0;
    const posts = stubApi([], {
      dataset: "regressions",
      added: 1,
      needs_review: 0,
      skipped: [],
      total_cases: 1,
    });
    const stubbed = vi.mocked(globalThis.fetch).getMockImplementation()!;
    vi.mocked(globalThis.fetch).mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : (input as Request).url;
      if (url.endsWith("/api/datasets") && (init?.method ?? "GET").toUpperCase() === "GET") {
        lists += 1;
      }
      return stubbed(input, init);
    });
    renderDialog(["t1"]);

    fireEvent.change(await screen.findByLabelText("New dataset name"), {
      target: { value: "regressions" },
    });
    await userEvent.setup().click(screen.getByRole("button", { name: /Add to dataset/ }));

    await waitFor(() => expect(posts).toHaveLength(1));
    await waitFor(() => expect(lists).toBeGreaterThanOrEqual(2));
    expect(screen.getByTestId("add-to-dataset-result")).toHaveTextContent(
      "Added 1 case to regressions"
    );
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("will not post a name the server would refuse", async () => {
    stubApi([], {});
    renderDialog(["t1"]);

    const nameBox = await screen.findByLabelText("New dataset name");
    fireEvent.change(nameBox, { target: { value: "bad name" } });

    expect(screen.getByText("Use letters, digits, - and _ only.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Add to dataset/ })).toBeDisabled();
  });
});
