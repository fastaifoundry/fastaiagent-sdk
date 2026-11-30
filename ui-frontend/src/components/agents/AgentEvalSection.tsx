/**
 * The Agent page's Evaluation tab (1.108.0): this agent's quality over time and
 * its latest eval runs. The page showed runs, latency and cost, and nothing
 * about how well the agent answers; the runs list could already filter by
 * agent (`/api/evals?agent=`), and nothing used it.
 *
 * Dataset checks (echo) and AutoLLM candidate runs are left out, as on the
 * Eval Runs trend: neither measures the agent as it stands.
 */
import { Link, useNavigate } from "react-router-dom";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { EmptyState } from "@/components/shared/EmptyState";
import { TableSkeleton } from "@/components/shared/LoadingSkeleton";
import { Timestamp } from "@/components/shared/Timestamp";
import { GateBadge } from "@/components/evals/AgentCiPanel";
import { QualityTrendChart } from "@/components/evals/QualityTrendChart";
import { useEvalRuns, useEvalTrend } from "@/hooks/use-evals";
import { caseCounts, formatRate, KIND_LABEL } from "@/lib/evalDisplay";

const RECENT = 10;
const NOT_A_MEASURE = "ui-echo,optimize";

export function AgentEvalSection({ agentName }: { agentName: string }) {
  const navigate = useNavigate();
  const runs = useEvalRuns({
    agent: agentName,
    exclude_kind: NOT_A_MEASURE,
    page: 1,
    page_size: RECENT,
  });
  const trend = useEvalTrend(null, false, agentName);

  if (runs.isLoading) return <TableSkeleton rows={4} />;
  const rows = runs.data?.rows ?? [];
  const total = runs.data?.total ?? 0;

  if (rows.length === 0) {
    return (
      <EmptyState
        title="No eval runs for this agent yet"
        description={
          'Score it on a dataset with evaluate(agent.run, "cases.jsonl", scorers=["contains"]), ' +
          "or open a dataset and press Run eval. A run appears here when it names this agent."
        }
      />
    );
  }

  return (
    <div className="space-y-4" data-testid="agent-eval-section">
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">Quality trend</CardTitle>
        </CardHeader>
        <CardContent>
          <QualityTrendChart points={trend.data?.points ?? []} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="flex flex-row items-center justify-between pb-2">
          <CardTitle className="text-sm">
            Latest eval runs{total > rows.length ? ` (${rows.length} of ${total})` : ""}
          </CardTitle>
          <Link
            to={`/evals?q=${encodeURIComponent(agentName)}`}
            className="text-xs text-muted-foreground underline hover:text-foreground"
          >
            All runs
          </Link>
        </CardHeader>
        <CardContent className="p-0">
          <Table>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead>Run</TableHead>
                <TableHead>Dataset</TableHead>
                <TableHead className="w-[150px]">Cases passed</TableHead>
                <TableHead className="w-[80px]">Errored</TableHead>
                <TableHead className="w-[90px]">Gate</TableHead>
                <TableHead className="w-[120px]">Started</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => {
                const c = caseCounts(row);
                const gate =
                  row.gate?.outcome ??
                  (typeof row.metadata?.gate_outcome === "string"
                    ? row.metadata.gate_outcome
                    : null);
                return (
                  <TableRow
                    key={row.run_id}
                    className="cursor-pointer"
                    onClick={() => navigate(`/evals/${row.run_id}`)}
                    data-testid={`agent-eval-row-${row.run_id}`}
                  >
                    <TableCell className="font-medium">
                      {row.run_name || row.run_id}
                      {row.kind && (
                        <span className="ml-2 rounded-sm bg-muted px-1 py-px font-mono text-[10px] font-normal text-muted-foreground">
                          {KIND_LABEL[row.kind] ?? row.kind}
                        </span>
                      )}
                    </TableCell>
                    <TableCell className="text-sm text-muted-foreground">
                      {row.dataset_name ?? "—"}
                    </TableCell>
                    <TableCell className="font-mono text-xs tabular-nums">
                      {formatRate(row.case_pass_rate)}{" "}
                      <span className="text-muted-foreground">
                        ({c.passed}/{c.passed + c.failed})
                      </span>
                    </TableCell>
                    <TableCell className="font-mono text-xs tabular-nums text-muted-foreground">
                      {c.errored || "—"}
                    </TableCell>
                    <TableCell>
                      <GateBadge outcome={gate} />
                    </TableCell>
                    <TableCell>
                      <Timestamp iso={row.started_at} />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
