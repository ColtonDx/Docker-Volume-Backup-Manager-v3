import { useQuery } from "@tanstack/react-query";
import { Download, Loader2 } from "lucide-react";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { fetchDownloads } from "@/api";
import type { DownloadProgress } from "@/api/types";
import { describeDownload, downloadPercent, isActiveDownload } from "@/lib/restoreActivity";

/** Poll fast while something is moving, slowly otherwise (a download started in another tab). */
export const DOWNLOADS_ACTIVE_POLL_MS = 1000;
export const DOWNLOADS_IDLE_POLL_MS = 5000;

const BADGES: Record<DownloadProgress["state"], { status: "pending" | "running" | "success" | "error" | "warning"; label: string }> = {
  connecting: { status: "pending", label: "Connecting" },
  streaming: { status: "running", label: "Downloading" },
  completed: { status: "success", label: "Completed" },
  failed: { status: "error", label: "Failed" },
  cancelled: { status: "warning", label: "Cancelled" },
};

/** One download: what it is, its state, and a progress bar while it runs. */
export function DownloadRow({ download }: { download: DownloadProgress }) {
  const active = isActiveDownload(download);
  const pct = downloadPercent(download);
  const badge = BADGES[download.state];
  return (
    <div className="flex items-start gap-3 min-w-0" data-testid={`download-${download.id}`}>
      {active ? (
        <Loader2 className="h-4 w-4 mt-0.5 shrink-0 animate-spin text-primary" aria-hidden />
      ) : (
        <Download className="h-4 w-4 mt-0.5 shrink-0 text-muted-foreground" aria-hidden />
      )}
      <div className="min-w-0 flex-1 space-y-1.5">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="text-sm font-medium">Download of backup #{download.backup_id}</span>
          <StatusBadge status={badge.status} label={badge.label} />
        </div>
        <p className="text-xs text-muted-foreground font-mono [overflow-wrap:anywhere]">{download.filename}</p>
        {active && (
          <Progress
            value={pct ?? 100}
            aria-label={`Download of backup #${download.backup_id}`}
            className={`h-2 ${pct === null ? "animate-pulse" : ""}`}
          />
        )}
        <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {download.state === "failed" && download.error ? download.error : describeDownload(download)}
        </p>
      </div>
    </div>
  );
}

/** Downloads in the job queue: shown only while there is one running or just finished. */
export function DownloadQueue() {
  const { data: downloads = [] } = useQuery({
    queryKey: ["downloads"],
    queryFn: fetchDownloads,
    refetchInterval: (query) =>
      query.state.data?.some(isActiveDownload) ? DOWNLOADS_ACTIVE_POLL_MS : DOWNLOADS_IDLE_POLL_MS,
  });

  if (downloads.length === 0) return null;

  return (
    <Card className="glass-panel border-border animate-fade-in mt-6">
      <CardHeader className="border-b border-border py-4">
        <CardTitle className="text-base flex items-center gap-2">
          <Download className="h-4 w-4" /> Downloads
        </CardTitle>
      </CardHeader>
      <CardContent className="p-4 space-y-4" role="status" aria-live="polite">
        {downloads.map((d) => (
          <DownloadRow key={d.id} download={d} />
        ))}
      </CardContent>
    </Card>
  );
}
