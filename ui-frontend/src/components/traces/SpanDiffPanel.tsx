import ReactDiffViewer, { DiffMethod } from "react-diff-viewer-continued";
import { INPUT_KEYS, OUTPUT_KEYS, tryParseJson } from "@/lib/span-io";
import type { SpanRow } from "@/lib/types";

interface Props {
  spanA: SpanRow | null;
  spanB: SpanRow | null;
}

function stringify(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** What a trace imported from another framework may use instead. */
const IMPORTED_INPUT = ["gen_ai.prompt", "fastaiagent.gen_ai.prompt"];
const IMPORTED_OUTPUT = [
  "gen_ai.response.text",
  "gen_ai.completion",
  "fastaiagent.gen_ai.response.text",
];
const DECISION_INPUT = ["fastaiagent.decision.input"];
const DECISION_OUTPUT = ["fastaiagent.decision.answers"];

/**
 * A span's input or output: the value itself when there is one, else each under
 * its name (a model turn can have text and tool calls).
 */
function project(
  span: SpanRow | null,
  keys: Iterable<string>,
  imported: string[]
): unknown {
  const attrs = span?.attributes ?? {};
  const filled = (names: Iterable<string>) =>
    [...names]
      .filter((k) => attrs[k] != null && attrs[k] !== "")
      .map((k) => [k, tryParseJson(attrs[k])] as const);
  const own = filled(keys);
  const found = own.length > 0 ? own : filled(imported).slice(0, 1);
  return found.length > 1 ? Object.fromEntries(found) : (found[0]?.[1] ?? null);
}

const projectInput = (span: SpanRow | null) =>
  project(span, [...INPUT_KEYS, ...DECISION_INPUT], IMPORTED_INPUT);
const projectOutput = (span: SpanRow | null) =>
  project(span, [...OUTPUT_KEYS, ...DECISION_OUTPUT], IMPORTED_OUTPUT);

/** Shown in their own blocks, so the attributes diff keeps to metadata. */
const PAYLOAD_KEYS = new Set([
  ...INPUT_KEYS,
  ...OUTPUT_KEYS,
  ...DECISION_INPUT,
  ...DECISION_OUTPUT,
  ...IMPORTED_INPUT,
  ...IMPORTED_OUTPUT,
]);

function projectAttributes(span: SpanRow | null): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(span?.attributes ?? {})) {
    if (!PAYLOAD_KEYS.has(k)) out[k] = v;
  }
  return out;
}

function DiffBlock({
  label,
  oldText,
  newText,
  empty,
}: {
  label: string;
  oldText: string;
  newText: string;
  empty?: string;
}) {
  if (!oldText && !newText) {
    return (
      <div className="rounded-md border bg-background">
        <div className="border-b px-3 py-1.5 text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
          {label}
        </div>
        <p className="px-3 py-2 text-[11px] italic text-muted-foreground">
          {empty ?? "Both spans are empty here."}
        </p>
      </div>
    );
  }
  if (oldText === newText) {
    // The diff viewer folds equal text away, so it could not be read (1.115.0).
    return (
      <div className="rounded-md border bg-background">
        <div className="border-b px-3 py-1.5 text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
          <span>{label}</span> <span className="normal-case">· same in both</span>
        </div>
        <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words px-3 py-2 text-[11px]">
          {newText}
        </pre>
      </div>
    );
  }
  return (
    <div className="rounded-md border bg-background">
      <div className="border-b px-3 py-1.5 text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
        {label}
      </div>
      <div className="overflow-x-auto text-xs">
        <ReactDiffViewer
          oldValue={oldText}
          newValue={newText}
          splitView
          compareMethod={DiffMethod.WORDS}
          hideLineNumbers={false}
          useDarkTheme={
            typeof document !== "undefined" &&
            document.documentElement.classList.contains("dark")
          }
          styles={{
            variables: {
              dark: {
                diffViewerBackground: "transparent",
                gutterBackground: "transparent",
              },
              light: {
                diffViewerBackground: "transparent",
                gutterBackground: "transparent",
              },
            },
            contentText: { fontSize: 11 },
            gutter: { padding: "0 6px" },
          }}
        />
      </div>
    </div>
  );
}

/**
 * Renders three diff blocks (input / output / attributes) for one row of
 * the alignment table. Either span can be null when a span is "new in A"
 * or "new in B" — the block then shows the side that has content versus
 * an empty string.
 */
export function SpanDiffPanel({ spanA, spanB }: Props) {
  return (
    <div className="space-y-3">
      <DiffBlock
        label="Input"
        oldText={stringify(projectInput(spanA))}
        newText={stringify(projectInput(spanB))}
      />
      <DiffBlock
        label="Output"
        oldText={stringify(projectOutput(spanA))}
        newText={stringify(projectOutput(spanB))}
      />
      <DiffBlock
        label="Attributes"
        oldText={stringify(projectAttributes(spanA))}
        newText={stringify(projectAttributes(spanB))}
        empty="Both spans report identical metadata."
      />
    </div>
  );
}
