import type { DownloadProgress, DownloadState, RestoreTask } from "@/api/types";

/**
 * A restore or download the user has just confirmed on this page.
 *
 * It is shown straight away, before the server has anything to report, and
 * is followed until the server says how it ended.
 */
export type PendingAction =
  | { key: string; kind: "restore"; backupId: number; restoreId?: number }
  | {
      key: string;
      kind: "download";
      backupId: number;
      /** Set once the download link has been issued. */
      downloadId?: string;
      /** Date.now() when the download link was issued. */
      issuedAt?: number;
    };

/**
 * A download link is valid for 60 s. If the browser has not asked for it by
 * then (a blocked pop-up, a dismissed prompt), it never will.
 */
export const DOWNLOAD_START_TIMEOUT_MS = 65_000;

export const ACTIVE_DOWNLOAD_STATES: DownloadState[] = ["connecting", "streaming"];

export function isActiveDownload(d: DownloadProgress): boolean {
  return ACTIVE_DOWNLOAD_STATES.includes(d.state);
}

export function isActiveRestore(r: RestoreTask): boolean {
  return r.status === "queued" || r.status === "running";
}

export function formatBytes(bytes: number): string {
  if (bytes >= 1_073_741_824) return `${(bytes / 1_073_741_824).toFixed(1)} GB`;
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

/** Whole-number percentage, or null when the size is unknown. */
export function downloadPercent(d: DownloadProgress): number | null {
  if (!d.total_bytes || d.total_bytes <= 0) return null;
  if (d.state === "completed") return 100;
  const pct = Math.floor((d.bytes_sent / d.total_bytes) * 100);
  // The total can be an estimate (the recorded size): never claim 100% early.
  return Math.max(0, Math.min(99, pct));
}

/** One line describing where a download has got to. */
export function describeDownload(d: DownloadProgress): string {
  if (d.state === "connecting") return "Connecting to storage…";
  const pct = downloadPercent(d);
  if (d.total_bytes && pct !== null) {
    return `${formatBytes(d.bytes_sent)} of ${formatBytes(d.total_bytes)} (${pct}%)`;
  }
  return `${formatBytes(d.bytes_sent)} sent`;
}

/** Toast for a finished download: the in-progress indicator clears, so say how it ended. */
export function downloadOutcome(d: DownloadProgress): { tone: "success" | "error" | "warning"; text: string } | null {
  switch (d.state) {
    case "completed":
      return { tone: "success", text: `Backup #${d.backup_id} downloaded (${formatBytes(d.bytes_sent)})` };
    case "failed":
      return { tone: "error", text: `Download of backup #${d.backup_id} failed${d.error ? `: ${d.error}` : ""}` };
    case "cancelled":
      return {
        tone: "warning",
        text: `Download of backup #${d.backup_id} stopped before it finished (cancelled or connection closed)`,
      };
    default:
      return null;
  }
}

/** Toast for a finished restore. */
export function restoreOutcome(r: RestoreTask): { tone: "success" | "error" | "warning"; text: string } | null {
  const backup = r.backup_id !== null ? `backup #${r.backup_id}` : "backup";
  switch (r.status) {
    case "success":
      return { tone: "success", text: r.message || `Restore from ${backup} finished` };
    case "warning":
      return { tone: "warning", text: r.message || `Restore from ${backup} finished with warnings` };
    case "error":
      return { tone: "error", text: r.message || `Restore from ${backup} failed` };
    default:
      return null;
  }
}

/**
 * Backups with a restore or download under way, and a short label for each,
 * for marking their rows in the list.
 */
export function busyBackups(
  pending: PendingAction[],
  restores: RestoreTask[],
  downloads: DownloadProgress[],
): Map<number, string> {
  const busy = new Map<number, string>();
  for (const d of downloads) {
    if (!isActiveDownload(d)) continue;
    const pct = downloadPercent(d);
    busy.set(d.backup_id, pct === null ? "Downloading" : `Downloading ${pct}%`);
  }
  for (const r of restores) {
    if (isActiveRestore(r) && r.backup_id !== null) busy.set(r.backup_id, "Restoring");
  }
  for (const p of pending) {
    if (busy.has(p.backupId)) continue;
    const ended =
      p.kind === "restore"
        ? restores.some((r) => r.id === p.restoreId && !isActiveRestore(r))
        : downloads.some((d) => d.id === p.downloadId && !isActiveDownload(d));
    if (!ended) busy.set(p.backupId, "Starting");
  }
  return busy;
}
