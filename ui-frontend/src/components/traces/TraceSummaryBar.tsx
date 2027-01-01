import { Link } from "react-router-dom";
import { Copy, MessagesSquare } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { TraceStatusBadge } from "./TraceStatusBadge";
import { WorkflowBadge } from "./WorkflowBadge";
import { copyToClipboard, formatDurationMs, formatTokens, traceCostLabel } from "@/lib/format";
import type { TraceDetail } from "@/lib/types";
import { Timestamp } from "@/components/shared/Timestamp";

interface Props {
  trace: TraceDetail;
  duration_ms: number | null;
}

function Stat({ label, value, title }: { label: string; value: string; title?: string }) {
  return (
    <div className="flex flex-col" title={title}>
      <span className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
        {label}
      </span>
      <span className="text-sm font-mono tabular-nums">{value}</span>
    </div>
  );
}

export function TraceSummaryBar({ trace, duration_ms }: Props) {
  const cost = traceCostLabel(trace);
  return (
    <div className="flex flex-wrap items-center justify-between gap-4 rounded-md border bg-card px-4 py-3">
      <div className="flex flex-wrap items-center gap-6">
        <div className="flex flex-col">
          <div className="flex items-center gap-2">
            <span className="font-mono text-sm">{trace.trace_id}</span>
            <Button
              variant="ghost"
              size="icon"
              className="h-6 w-6"
              onClick={async () => {
                try {
                  await copyToClipboard(trace.trace_id);
                  toast.success("Trace ID copied");
                } catch {
                  toast.error("Copy failed");
                }
              }}
            >
              <Copy className="h-3 w-3" />
            </Button>
          </div>
          <span className="text-xs text-muted-foreground">
            started <Timestamp iso={trace.start_time} />
          </span>
        </div>
        <TraceStatusBadge status={trace.status} startMissing={trace.start_missing} />
        <WorkflowBadge
          type={trace.runner_type}
          name={trace.runner_name ?? trace.agent_name}
          variant="full"
        />
        {trace.thread_id && (
          <Link
            to={`/threads/${encodeURIComponent(trace.thread_id)}`}
            className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs font-mono text-muted-foreground hover:border-primary hover:text-primary"
          >
            <MessagesSquare className="h-3 w-3" />
            thread {trace.thread_id.slice(0, 10)}
          </Link>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-8">
        <Stat label="Agent" value={trace.agent_name ?? "—"} />
        <Stat label="Duration" value={formatDurationMs(duration_ms)} />
        <Stat label="Spans" value={String(trace.span_count)} />
        <Stat label="Tokens" value={formatTokens(trace.total_tokens)} />
        <Stat label="Cost" value={cost.text} title={cost.title} />
      </div>
    </div>
  );
}
