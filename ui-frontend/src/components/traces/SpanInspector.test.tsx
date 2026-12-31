import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/test/utils";
import { SpanInspector } from "./SpanInspector";
import type { SpanRow } from "@/lib/types";

function step(attributes: Record<string, unknown>): SpanRow {
  return {
    span_id: "00000000000000a1",
    trace_id: "0000000000000000000000000000000b",
    parent_span_id: null,
    name: "lookup",
    start_time: "2026-12-31T10:00:00Z",
    end_time: "2026-12-31T10:00:01Z",
    status: "ERROR",
    attributes,
    events: [],
  } as SpanRow;
}

describe("SpanInspector", () => {
  it("shows why a step failed when only its status text says so", () => {
    renderWithProviders(
      <SpanInspector
        span={step({ "otel.status_description": "warehouse 7 is closed" })}
      />
    );
    expect(screen.getByTestId("span-failure-reason")).toHaveTextContent(
      "warehouse 7 is closed"
    );
  });

  it("shows nothing extra for any other step", () => {
    renderWithProviders(<SpanInspector span={step({ "tool.name": "lookup" })} />);
    expect(screen.queryByTestId("span-failure-reason")).toBeNull();
  });
});
