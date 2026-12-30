import { cn } from "@/lib/utils";

interface Props {
  status: string;
  /** The trace's `start_missing` (1.115.0): shown in place of a green OK. */
  startMissing?: boolean;
  className?: string;
}

const START_NOT_SAVED =
  "The step that started this run is not saved here, so how it ended is not known. " +
  "The run was stopped before it finished, is still running, or was started by " +
  "your app's own request tracing.";

/**
 * Langfuse-style compact status pill: colored dot + uppercase label, tabular.
 */
export function TraceStatusBadge({ status, startMissing, className }: Props) {
  const norm = status?.toUpperCase() || "OK";
  const ok = norm === "OK" || norm === "UNSET";
  const unknown = ok && startMissing;
  const meta = unknown
    ? {
        dot: "bg-muted-foreground/50",
        text: "whitespace-nowrap text-muted-foreground",
        label: "Start not saved",
      }
    : ok
      ? { dot: "bg-fa-success", text: "text-fa-success", label: "OK" }
      : norm === "ERROR"
      ? { dot: "bg-destructive", text: "text-destructive", label: "ERROR" }
      : { dot: "bg-fa-warning", text: "text-fa-warning", label: norm };

  return (
    <span
      title={unknown ? START_NOT_SAVED : undefined}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-[10px] font-mono font-medium uppercase tracking-wider",
        className
      )}
    >
      <span className={cn("h-1.5 w-1.5 rounded-full", meta.dot)} />
      <span className={meta.text}>{meta.label}</span>
    </span>
  );
}
