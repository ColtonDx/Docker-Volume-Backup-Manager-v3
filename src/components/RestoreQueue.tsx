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
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="text-muted-foreground">Backup</TableHead>
                <TableHead className="text-muted-foreground">Job</TableHead>
                <TableHead className="text-muted-foreground">Restore to</TableHead>
                <TableHead className="text-muted-foreground">Status</TableHead>
                <TableHead className="text-muted-foreground">Progress / result</TableHead>
                <TableHead className="text-muted-foreground">Started</TableHead>
                <TableHead className="text-muted-foreground">Finished</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={r.id} className="border-border" data-testid={`restore-row-${r.id}`}>
                  <TableCell className="font-mono text-sm">{r.backup_id !== null ? `#${r.backup_id}` : "—"}</TableCell>
                  <TableCell className="font-medium">{r.job_name || "—"}</TableCell>
                  <TableCell className="text-sm font-mono break-all">{describeRestoreTarget(r)}</TableCell>
                  <TableCell>
                    <StatusBadge status={r.status} />
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground max-w-[22rem]">
                    {r.status === "queued" || r.status === "running" ? r.stage || "—" : r.message || "—"}
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground">{formatDate(r.started_at)}</TableCell>
                  <TableCell className="text-sm text-muted-foreground">{formatDate(r.completed_at)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
