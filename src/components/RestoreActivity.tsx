import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Loader2, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { Card, CardContent } from "@/components/ui/card";
import { DownloadRow, DOWNLOADS_ACTIVE_POLL_MS, DOWNLOADS_IDLE_POLL_MS } from "@/components/DownloadQueue";
import { fetchDownloads, fetchRestores } from "@/api";
import type { RestoreTask } from "@/api/types";
import { describeRestoreTarget } from "@/lib/restoreTargets";
import {
  DOWNLOAD_START_TIMEOUT_MS,
  downloadOutcome,
  isActiveDownload,
  isActiveRestore,
  restoreOutcome,
  type PendingAction,
} from "@/lib/restoreActivity";

/** Same query as the job queue's restore list, so both share one cache entry. */
const RESTORES_LIMIT = 50;
const RESTORES_ACTIVE_POLL_MS = 1000;
const RESTORES_IDLE_POLL_MS = 5000;

interface RestoreActivityProps {
  /** Restores and downloads confirmed on this page that have not ended yet. */
  pending: PendingAction[];
  /** Called once a pending action has ended (its outcome has been toasted). */
  onResolved: (key: string) => void;
}

function toastOutcome(outcome: { tone: "success" | "error" | "warning"; text: string } | null) {
  if (!outcome) return;
  if (outcome.tone === "success") toast.success(outcome.text);
  else if (outcome.tone === "error") toast.error(outcome.text);
  else toast.warning(outcome.text);
}

function StartingRow({ text, testId }: { text: string; testId: string }) {
  return (
    <div className="flex items-start gap-3 min-w-0" data-testid={testId}>
      <Loader2 className="h-4 w-4 mt-0.5 shrink-0 animate-spin text-primary" aria-hidden />
      <div className="min-w-0 flex-1 flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="text-sm font-medium">{text}</span>
        <StatusBadge status="pending" label="Starting" />
      </div>
    </div>
  );
}

function RestoreRow({ task }: { task: RestoreTask }) {
  return (
    <div className="flex items-start gap-3 min-w-0" data-testid={`active-restore-${task.id}`}>
      <Loader2 className="h-4 w-4 mt-0.5 shrink-0 animate-spin text-primary" aria-hidden />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="text-sm font-medium">
            Restoring {task.backup_id !== null ? `backup #${task.backup_id}` : "backup"}
          </span>
          <StatusBadge status={task.status === "queued" ? "queued" : "running"} />
        </div>
        <p className="text-xs text-muted-foreground font-mono [overflow-wrap:anywhere]">{describeRestoreTarget(task)}</p>
        <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {task.stage || (task.status === "queued" ? "Waiting for a free slot…" : "Working…")}
        </p>
      </div>
    </div>
  );
}

/**
 * What is restoring or downloading right now, at the top of the Restore page.
 *
 * Shows a confirmed action at once (before the server has anything to report),
 * then the server's own progress: restore tasks with their stage, downloads
 * with bytes sent. Hidden when nothing is running. When one this page started
 * ends, its row goes and a toast says how it ended.
 */
export function RestoreActivity({ pending, onResolved }: RestoreActivityProps) {
  const pendingDownloads = pending.some((p) => p.kind === "download");
  const pendingRestores = pending.some((p) => p.kind === "restore");

  const { data: downloads = [], dataUpdatedAt: downloadsUpdatedAt } = useQuery({
    queryKey: ["downloads"],
    queryFn: fetchDownloads,
    refetchInterval: (query) =>
      pendingDownloads || query.state.data?.some(isActiveDownload) ? DOWNLOADS_ACTIVE_POLL_MS : DOWNLOADS_IDLE_POLL_MS,
  });
  const { data: restores = [] } = useQuery({
    queryKey: ["restores"],
    queryFn: () => fetchRestores({ limit: RESTORES_LIMIT }),
    refetchInterval: (query) =>
      pendingRestores || query.state.data?.some(isActiveRestore) ? RESTORES_ACTIVE_POLL_MS : RESTORES_IDLE_POLL_MS,
  });

  // Resolve pending actions that have ended. A ref guards against toasting twice
  // before the parent has dropped the action.
  const resolved = useRef(new Set<string>());
  useEffect(() => {
    for (const p of pending) {
      if (resolved.current.has(p.key)) continue;
      if (p.kind === "download" && p.issuedAt !== undefined) {
        const entry = p.downloadId ? downloads.find((d) => d.id === p.downloadId) : undefined;
        if (entry && !isActiveDownload(entry)) {
          resolved.current.add(p.key);
          toastOutcome(downloadOutcome(entry));
          onResolved(p.key);
        } else if (!entry && p.issuedAt !== undefined && Date.now() - p.issuedAt > DOWNLOAD_START_TIMEOUT_MS) {
          resolved.current.add(p.key);
          toast.warning(
            `The download of backup #${p.backupId} did not start. Check your browser's downloads, then try again.`,
          );
          onResolved(p.key);
        }
      } else if (p.kind === "restore" && p.restoreId !== undefined) {
        const task = restores.find((r) => r.id === p.restoreId);
        if (task && !isActiveRestore(task)) {
          resolved.current.add(p.key);
          toastOutcome(restoreOutcome(task));
          onResolved(p.key);
        }
      }
    }
    // downloadsUpdatedAt: re-check the start timeout on every poll, even when nothing changed.
  }, [pending, downloads, restores, onResolved, downloadsUpdatedAt]);

  // Once a confirmed action is under way (the dialog has closed), make sure the
  // panel is on screen: on a phone the row the user tapped can be far below it.
  const panel = useRef<HTMLDivElement>(null);
  const underWay = pending
    .filter((p) => (p.kind === "restore" ? p.restoreId !== undefined : p.issuedAt !== undefined))
    .map((p) => p.key)
    .join(",");
  const shownFor = useRef("");
  useEffect(() => {
    if (!underWay || underWay === shownFor.current) return;
    shownFor.current = underWay;
    // After the dialog has closed and released the page's scroll lock.
    const t = window.setTimeout(() => panel.current?.scrollIntoView?.({ block: "nearest", behavior: "smooth" }), 250);
    return () => window.clearTimeout(t);
  }, [underWay]);

  const activeDownloads = downloads.filter(isActiveDownload);
  const activeRestores = restores.filter(isActiveRestore);

  // Confirmed here but not (yet) reported by the server as running.
  const startingRestores = pending.filter(
    (p): p is Extract<PendingAction, { kind: "restore" }> =>
      p.kind === "restore" &&
      !resolved.current.has(p.key) &&
      (p.restoreId === undefined || !restores.some((r) => r.id === p.restoreId)),
  );
  const startingDownloads = pending.filter(
    (p): p is Extract<PendingAction, { kind: "download" }> =>
      p.kind === "download" &&
      !resolved.current.has(p.key) &&
      (p.downloadId === undefined || !downloads.some((d) => d.id === p.downloadId)),
  );

  const empty =
    activeDownloads.length === 0 &&
    activeRestores.length === 0 &&
    startingRestores.length === 0 &&
    startingDownloads.length === 0;
  if (empty) return null;

  return (
    <Card ref={panel} className="glass-panel border-border animate-fade-in mb-4 scroll-mt-4" data-testid="restore-activity">
      <CardContent className="p-4 space-y-4" role="status" aria-live="polite">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm font-semibold flex items-center gap-2">
            <RotateCcw className="h-4 w-4" /> In progress
          </p>
          <Link to="/active-jobs" className="text-xs text-primary hover:underline">
            Open Job Queue
          </Link>
        </div>
        {startingRestores.map((p) => (
          <StartingRow key={p.key} testId={`starting-${p.key}`} text={`Starting restore of backup #${p.backupId}…`} />
        ))}
        {activeRestores.map((t) => (
          <RestoreRow key={t.id} task={t} />
        ))}
        {startingDownloads.map((p) => (
          <StartingRow
            key={p.key}
            testId={`starting-${p.key}`}
            text={
              p.issuedAt === undefined
                ? `Preparing download of backup #${p.backupId}…`
                : `Waiting for the browser to start downloading backup #${p.backupId}…`
            }
          />
        ))}
        {activeDownloads.map((d) => (
          <DownloadRow key={d.id} download={d} />
        ))}
      </CardContent>
    </Card>
  );
}
