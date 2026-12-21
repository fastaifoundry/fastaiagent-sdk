import { useState } from "react";
import { Check, X } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useLabelCase } from "@/hooks/use-evals";
import { ApiError } from "@/lib/api";
import { formatRate } from "@/lib/evalDisplay";
import type { EvalCaseRow, EvalLabelAgreement, EvalLabelTally, EvalToolCall } from "@/lib/types";

/** What the agent looked up before replying: a judge may have been shown this. */
export function ToolCallList({ calls }: { calls: EvalToolCall[] }) {
  if (calls.length === 0) {
    return (
      <p className="text-muted-foreground" data-testid="case-tool-calls">
        The agent called no tool before this reply.
      </p>
    );
  }
  return (
    <div className="rounded border" data-testid="case-tool-calls">
      <div className="border-b bg-muted/40 px-2 py-1 text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
        Tool calls before the reply
      </div>
      <ul className="space-y-1 p-2 font-mono">
        {calls.map((call, i) => (
          <li key={i} className="whitespace-pre-wrap break-words">
            {call.name}({JSON.stringify(call.arguments)}) →{" "}
            {call.error != null ? (
              <span className="text-muted-foreground">error: {call.error}</span>
            ) : (
              String(call.output ?? "")
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** A person's own verdict on one reply. Optional: nothing asks for it. */
export function CaseLabel({ case_ }: { case_: EvalCaseRow }) {
  const label = useLabelCase(case_.run_id);
  const [note, setNote] = useState(case_.human_note ?? "");
  const current = case_.human_passed == null ? null : Boolean(case_.human_passed);

  const save = async (passed: boolean | null) => {
    try {
      await label.mutateAsync({ caseId: case_.case_id, passed, note });
      if (passed === null) setNote("");
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : "The label could not be saved");
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-2" data-testid="case-label">
      <span className="text-muted-foreground">Your verdict on this reply</span>
      <Button
        size="sm"
        variant={current === true ? "default" : "outline"}
        aria-pressed={current === true}
        disabled={label.isPending}
        onClick={() => save(current === true ? null : true)}
      >
        <Check className="mr-1 h-3.5 w-3.5" />
        Right
      </Button>
      <Button
        size="sm"
        variant={current === false ? "destructive" : "outline"}
        aria-pressed={current === false}
        disabled={label.isPending}
        onClick={() => save(current === false ? null : false)}
      >
        <X className="mr-1 h-3.5 w-3.5" />
        Wrong
      </Button>
      {current !== null && (
        <Input
          aria-label="Why (optional)"
          placeholder="Why (optional)"
          className="h-8 w-72 text-xs"
          maxLength={4000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
          onBlur={() => note.trim() !== (case_.human_note ?? "") && save(current)}
        />
      )}
    </div>
  );
}

function tallyText(t: EvalLabelTally): string {
  if (t.judged === 0) return "no verdict on the labelled cases";
  return [
    `agrees on ${t.agreed} of ${t.judged}`,
    t.wrong_passes > 0 && `passed ${t.wrong_passes} you marked wrong`,
    t.wrong_fails > 0 && `failed ${t.wrong_fails} you marked right`,
  ]
    .filter(Boolean)
    .join(" · ");
}

/** How the run's checks compare with the labels. Shown once a case is labelled. */
export function LabelAgreement({ agreement }: { agreement: EvalLabelAgreement }) {
  const names = Object.keys(agreement.scorers);
  const { overall } = agreement;
  return (
    <div className="rounded-md border px-3 py-2 text-xs" data-testid="label-agreement">
      <div>
        <strong className="font-medium">
          Checks against your {agreement.labelled} label{agreement.labelled === 1 ? "" : "s"}:
        </strong>{" "}
        {overall.judged > 0 && `${formatRate(overall.agreed / overall.judged)} · `}
        {tallyText(overall)}
      </div>
      {names.length > 1 && (
        <ul className="mt-1 text-muted-foreground">
          {names.map((name) => (
            <li key={name}>
              <span className="font-mono">{name}</span>: {tallyText(agreement.scorers[name]!)}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
