import { Link } from "react-router-dom";
import { ExternalLink } from "lucide-react";
import { cn } from "@/lib/utils";
import type { TranscriptTurn } from "@/lib/types";

/** A tool call's arguments or result, shortened as the judge is shown it. */
function clip(text: string, limit = 500): string {
  return text.length <= limit ? text : `${text.slice(0, limit)}…`;
}

/**
 * Linear chat-bubble view of a simulated conversation. Plain Tailwind divs —
 * the transcript is always linear (user ↔ assistant), so no graph library is
 * needed. Each assistant turn deep-links to its trace and lists the tools it
 * called (1.111.0), as the judge reads them.
 */
export function SimulationTranscriptView({
  transcript,
}: {
  transcript: TranscriptTurn[];
}) {
  if (!transcript.length) {
    return (
      <p className="px-2 py-4 text-xs text-muted-foreground">
        No transcript recorded.
      </p>
    );
  }

  return (
    <div className="space-y-2">
      {transcript.map((turn) => {
        const isUser = turn.role === "user";
        return (
          <div
            key={turn.turn_index}
            className={cn("flex", isUser ? "justify-start" : "justify-end")}
          >
            <div
              className={cn(
                "max-w-[80%] rounded-lg px-3 py-2 text-sm",
                isUser
                  ? "bg-muted text-foreground"
                  : "bg-primary/10 text-foreground"
              )}
            >
              <div className="mb-1 flex items-center gap-2 text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
                <span>{isUser ? "user" : "assistant"}</span>
                {turn.blocked_by && (
                  <span
                    className="rounded border px-1 normal-case tracking-normal"
                    data-testid={`turn-blocked-${turn.turn_index}`}
                  >
                    blocked by {turn.blocked_by}
                  </span>
                )}
                {turn.trace_id && (
                  <Link
                    to={`/traces/${turn.trace_id}`}
                    title="View trace"
                    className="inline-flex items-center gap-0.5 normal-case text-muted-foreground hover:text-primary"
                  >
                    view trace
                    <ExternalLink className="h-3 w-3" />
                  </Link>
                )}
              </div>
              {turn.tool_calls && turn.tool_calls.length > 0 && (
                <ul
                  className="mb-1 space-y-0.5 font-mono text-[11px] text-muted-foreground"
                  data-testid={`turn-tool-calls-${turn.turn_index}`}
                >
                  {turn.tool_calls.map((call, i) => (
                    <li key={i} className="break-words">
                      {call.name}({clip(JSON.stringify(call.arguments ?? {}))}) →{" "}
                      {call.error !== undefined
                        ? `error: ${clip(call.error)}`
                        : clip(call.output ?? "")}
                    </li>
                  ))}
                </ul>
              )}
              <div className="whitespace-pre-wrap break-words">
                {turn.content}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}
