import type { BackupRecord } from "@/api/types";

/** Route of a backup job's detail page (the page the Jobs list opens). */
export function jobDetailPath(jobId: number): string {
  return `/jobs/${jobId}`;
}

/** Query parameter the Restore page reads to scroll to and highlight one backup. */
export const RESTORE_BACKUP_PARAM = "backup";

/** Only completed backups (success or warning) are listed on the Restore page. */
export function isRestorable(record: Pick<BackupRecord, "status">): boolean {
  return record.status === "success" || record.status === "warning";
}

/**
 * Route to a backup's entry on the Restore page, or null when the backup is
 * not restorable (still running or failed) and so has no entry there.
 */
export function backupRestorePath(record: Pick<BackupRecord, "id" | "status">): string | null {
  if (!isRestorable(record)) return null;
  return `/restore?${RESTORE_BACKUP_PARAM}=${record.id}`;
}

/** Parse the backup id from the Restore page's query string; null if absent or invalid. */
export function parseBackupParam(value: string | null): number | null {
  if (!value || !/^\d+$/.test(value)) return null;
  const id = Number(value);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

/** DOM id of a backup's row on the Restore page. */
export function backupRowId(id: number): string {
  return `backup-row-${id}`;
}
