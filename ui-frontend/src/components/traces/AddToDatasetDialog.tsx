/**
 * "Add to dataset" for one trace (Trace detail) or several (the trace list).
 *
 * Posts the trace ids to ``/api/datasets/{name}/cases/from-traces``, which
 * appends the rows ``fastaiagent eval curate`` would write. The dialog only
 * picks the dataset and whether the agent's answer is trusted as the expected
 * output; it stays open after saving to show what was added and what was not.
 */
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { DatabaseZap, Loader2 } from "lucide-react";
import { toast } from "sonner";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ApiError } from "@/lib/api";
import { useAddTracesToDataset, useDatasets } from "@/hooks/use-datasets";
import type { AddTracesToDatasetResult } from "@/lib/types";

const NEW = "__new__";
const NAME_RE = /^[A-Za-z0-9_-]+$/;

interface Props {
  traceIds: string[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function AddToDatasetDialog({ traceIds, open, onOpenChange }: Props) {
  const datasets = useDatasets();
  const add = useAddTracesToDataset();
  const [target, setTarget] = useState("");
  const [newName, setNewName] = useState("");
  const [expected, setExpected] = useState<"output" | "review">("output");
  const [result, setResult] = useState<AddTracesToDatasetResult | null>(null);

  const names = (datasets.data ?? []).map((d) => d.name);

  // Reset when the dialog opens, and only then. Saving refreshes the dataset
  // list; resetting on that wiped the result the moment it arrived.
  useEffect(() => {
    if (!open) return;
    setResult(null);
    setNewName("");
    setExpected("output");
    setTarget("");
  }, [open]);

  // Until the user picks: the first dataset, or "New dataset…" when there is none.
  const chosen = target || names[0] || NEW;
  const creating = chosen === NEW;
  const name = creating ? newName.trim() : chosen;
  const nameOk = !!name && (!creating || (NAME_RE.test(name) && !names.includes(name)));
  const many = traceIds.length > 1;

  const handleSave = async () => {
    try {
      const res = await add.mutateAsync({
        name,
        body: { trace_ids: traceIds, expected, create: creating },
      });
      setResult(res);
      if (res.added > 0) {
        toast.success(`Added ${res.added} case${res.added === 1 ? "" : "s"} to ${res.dataset}`);
      }
    } catch (e) {
      toast.error(e instanceof ApiError ? e.message : "Could not add to the dataset");
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md" data-testid="add-to-dataset-dialog">
        <DialogHeader>
          <DialogTitle>Add to dataset</DialogTitle>
          <DialogDescription>
            {many
              ? `Adds one eval case per agent run in the ${traceIds.length} selected traces.`
              : "Adds this trace's agent run as an eval case."}{" "}
            Each case keeps a link to its trace.
          </DialogDescription>
        </DialogHeader>

        {result ? (
          <div className="space-y-3 text-sm" data-testid="add-to-dataset-result">
            <p>
              Added <strong>{result.added}</strong> case{result.added === 1 ? "" : "s"} to{" "}
              <Link className="underline" to={`/datasets/${encodeURIComponent(result.dataset)}`}>
                {result.dataset}
              </Link>{" "}
              ({result.total_cases} in total).
              {result.needs_review > 0 &&
                ` ${result.needs_review} still need${result.needs_review === 1 ? "s" : ""} an expected answer.`}
            </p>
            {result.skipped.length > 0 && (
              <div>
                <p className="font-medium">Not added ({result.skipped.length})</p>
                <ul className="mt-1 max-h-40 space-y-1 overflow-auto text-xs text-muted-foreground">
                  {result.skipped.map((s) => (
                    <li key={s.trace_id}>
                      <span className="font-mono">{s.trace_id.slice(0, 16)}</span>: {s.reason}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="add-to-dataset-target">Dataset</Label>
              <select
                id="add-to-dataset-target"
                className="h-9 w-full rounded-md border bg-background px-2 text-sm"
                value={chosen}
                onChange={(e) => setTarget(e.target.value)}
              >
                {names.map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
                <option value={NEW}>New dataset…</option>
              </select>
              {creating && (
                <>
                  <Input
                    aria-label="New dataset name"
                    placeholder="e.g. support-regressions"
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    className="font-mono text-xs"
                  />
                  {newName.trim() !== "" && !nameOk && (
                    <p className="text-xs text-destructive">
                      {names.includes(name)
                        ? "A dataset with this name exists. Pick it from the list."
                        : "Use letters, digits, - and _ only."}
                    </p>
                  )}
                </>
              )}
            </div>

            <fieldset className="space-y-2">
              <legend className="text-sm font-medium">Expected output</legend>
              <label className="flex items-start gap-2 text-sm">
                <input
                  type="radio"
                  name="add-to-dataset-expected"
                  className="mt-1"
                  checked={expected === "output"}
                  onChange={() => setExpected("output")}
                />
                <span>
                  Use the agent's answer
                  <span className="block text-xs text-muted-foreground">
                    For a run you checked and want to keep working. A run with no answer is
                    skipped.
                  </span>
                </span>
              </label>
              <label className="flex items-start gap-2 text-sm">
                <input
                  type="radio"
                  name="add-to-dataset-expected"
                  className="mt-1"
                  checked={expected === "review"}
                  onChange={() => setExpected("review")}
                />
                <span>
                  Leave it empty for review
                  <span className="block text-xs text-muted-foreground">
                    For a run that went wrong. The answer is kept beside the case so you can
                    write the right one in the dataset editor.
                  </span>
                </span>
              </label>
            </fieldset>
          </div>
        )}

        <DialogFooter>
          {result ? (
            <Button onClick={() => onOpenChange(false)}>Done</Button>
          ) : (
            <>
              <Button variant="ghost" onClick={() => onOpenChange(false)} disabled={add.isPending}>
                Cancel
              </Button>
              <Button onClick={handleSave} disabled={add.isPending || !nameOk}>
                {add.isPending ? (
                  <>
                    <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                    Adding…
                  </>
                ) : (
                  <>
                    <DatabaseZap className="mr-1.5 h-3.5 w-3.5" />
                    Add {many ? `${traceIds.length} traces` : "to dataset"}
                  </>
                )}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
