import { useQuery } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fetchRestores } from "@/api";
import { describeRestoreTarget } from "@/lib/restoreTargets";

/** How many finished restores to keep showing under the active ones. */
const RECENT = 10;

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

/** Restores in the job queue: queued and running first, then the latest results. */
export function RestoreQueue() {
  const { data: restores = [], isLoading } = useQuery({
    queryKey: ["restores"],
    queryFn: () => fetchRestores({ limit: 50 }),
    refetchInterval: (query) =>
      query.state.data?.some((r) => r.status === "queued" || r.status === "running") ? 2000 : 5000,
  });

  const active = restores.filter((r) => r.status === "queued" || r.status === "running");
  const finished = restores.filter((r) => r.status !== "queued" && r.status !== "running").slice(0, RECENT);
  const rows = [...active, ...finished];

  return (
    <Card className="glass-panel border-border animate-fade-in mt-6">
      <CardHeader className="border-b border-border py-4">
        <CardTitle className="text-base flex items-center gap-2">
          <RotateCcw className="h-4 w-4" /> Restores
        </CardTitle>
      </CardHeader>
      <CardContent className="p-0">
        {isLoading ? (
          <div className="p-6 text-center text-muted-foreground">Loading...</div>
        ) : rows.length === 0 ? (
          <div className="p-6 text-center text-muted-foreground text-sm">No restores yet.</div>
        ) : (
          <Table>
            {/* On phones each restore is stacked as a compact block instead of a row of columns. */}
            <TableHeader className="max-sm:hidden">
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="text-muted-foreground hidden md:table-cell">Backup</TableHead>
                <TableHead className="text-muted-foreground">Job</TableHead>
                <TableHead className="text-muted-foreground hidden md:table-cell">Restore to</TableHead>
                <TableHead className="text-muted-foreground">Status</TableHead>
                <TableHead className="text-muted-foreground">Progress / result</TableHead>
                <TableHead className="text-muted-foreground hidden xl:table-cell">Started</TableHead>
                <TableHead className="text-muted-foreground hidden xl:table-cell">Finished</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.id} className="border-border max-sm:flex max-sm:flex-wrap max-sm:items-start" data-testid={`restore-row-${r.id}`}>
                  <TableCell className="font-mono text-sm hidden md:table-cell">{r.backup_id !== null ? `#${r.backup_id}` : "—"}</TableCell>
                  <TableCell className="font-medium max-sm:block max-sm:min-w-0 max-sm:flex-1 max-sm:pb-1">
                    {r.job_name || "—"}
                    {/* Columns hidden on narrow screens are summarised in the visible cells. */}
                    <p className="md:hidden mt-1 text-xs font-normal font-mono text-muted-foreground [overflow-wrap:anywhere]">
                      {r.backup_id !== null ? `#${r.backup_id}` : "—"} → {describeRestoreTarget(r)}
                    </p>
                  </TableCell>
                  <TableCell className="text-sm font-mono break-all hidden md:table-cell">{describeRestoreTarget(r)}</TableCell>
                  <TableCell className="max-sm:block max-sm:pb-1">
                    <StatusBadge status={r.status} />
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground max-w-[22rem] [overflow-wrap:anywhere] max-sm:block max-sm:max-w-none max-sm:basis-full max-sm:pt-0">
                    <span>{r.status === "queued" || r.status === "running" ? r.stage || "—" : r.message || "—"}</span>
                    <p className="xl:hidden mt-1 text-xs">
                      {formatDate(r.started_at)} – {formatDate(r.completed_at)}
                    </p>
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground hidden xl:table-cell">{formatDate(r.started_at)}</TableCell>
                  <TableCell className="text-sm text-muted-foreground hidden xl:table-cell">{formatDate(r.completed_at)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
