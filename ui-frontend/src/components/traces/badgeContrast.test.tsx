import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { AgentToolsSection } from "@/components/agents/AgentToolsSection";
import { WorkflowBadge } from "./WorkflowBadge";

const css = readFileSync(resolve(process.cwd(), "src/index.css"), "utf8");

/** The colours of one block of index.css, by name: `:root` is New light, `.dark` New dark. */
function colours(selector: string): Record<string, string> {
  const start = css.indexOf(`\n${selector} {`);
  const block = css.slice(start, css.indexOf("\n}", start));
  return Object.fromEntries(
    [...block.matchAll(/--([\w-]+):\s*(#[0-9a-f]{6});/g)].map((m) => [m[1], m[2]])
  );
}

const rgb = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));

function luminance(c: number[]): number {
  const [r, g, b] = c.map((v) =>
    v / 255 <= 0.03928 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4
  );
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** Contrast of a badge: its text colour on a 10% tint of the same colour, over a card. */
function contrast(badge: HTMLElement, theme: Record<string, string>): number {
  const name = /(?:^|\s)text-((?:fa-)?[a-z]+)(?:\s|$)/.exec(badge.className)?.[1] ?? "";
  expect(badge.className).toContain(`bg-${name}/10`);
  const text = rgb(theme[name]);
  const card = rgb(theme.card);
  const [low, high] = [luminance(text), luminance(text.map((v, i) => 0.1 * v + 0.9 * card[i]))].sort(
    (a, b) => a - b
  );
  return (high + 0.05) / (low + 0.05);
}

describe("badge colours in the New look (1.115.0)", () => {
  // Both used the hover-surface colour as text: 1.1 to 1, almost invisible.
  it.each([
    ["light", ":root"],
    ["dark", ".dark"],
  ])("the CHAIN badge and the MCP label are readable in %s", (_, selector) => {
    render(<WorkflowBadge type="chain" />);
    render(
      <AgentToolsSection
        data={{
          agent_name: "a",
          registered: [{ name: "search", origin: "mcp", description: "", used: false }],
          used: [],
        }}
      />
    );
    const theme = colours(selector);
    expect(contrast(screen.getByTitle("chain"), theme)).toBeGreaterThan(4.5);
    expect(contrast(screen.getByTitle("Origin: mcp"), theme)).toBeGreaterThan(4.5);
  });
});
