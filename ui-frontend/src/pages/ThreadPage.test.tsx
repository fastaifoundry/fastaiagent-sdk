import { describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { renderWithProviders } from "@/test/utils";
import { ThreadPage } from "./ThreadPage";

/** api.ts boundary (fetch) is the only mock surface. */
function mockThread() {
  return vi.spyOn(globalThis, "fetch").mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify({ thread_id: "x", traces: [] }), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    )
  );
}

describe("ThreadPage", () => {
  // The Traces list links to /threads/<encoded id>. The router decodes the id, so the page
  // has to encode it again: "a?b" asked for thread "a", and "100%" was not a valid address.
  it.each(["user_1", "müller-7", "team/5", "order 100%", "a?b#c", 'say "hi"'])(
    "asks for exactly the thread %s",
    async (id) => {
      const fetched = mockThread();
      renderWithProviders(
        <Routes>
          <Route path="/threads/:threadId" element={<ThreadPage />} />
        </Routes>,
        { route: `/threads/${encodeURIComponent(id)}` }
      );

      expect(await screen.findByText(`Thread ${id}`)).toBeInTheDocument();
      await waitFor(() => expect(fetched).toHaveBeenCalled());
      expect(String(fetched.mock.calls[0][0])).toMatch(
        new RegExp(`/threads/${encodeURIComponent(id).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`)
      );
    }
  );
});
