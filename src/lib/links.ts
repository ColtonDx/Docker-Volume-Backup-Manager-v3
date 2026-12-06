import type { BackupRecord } from "@/api/types";

/** Route of a backup job's detail page (the page the Jobs list opens). */
export function jobDetailPath(jobId: number): string {
  return `/jobs/${jobId}`;
}

/** Query parameter the Restore page reads to scroll to and highlight one backup. */
export const RESTORE_BACKUP_PARAM = "backup";

/**
 * Whether the backend will restore this backup: POST /backups/{id}/restore
 * accepts only status "success" (warning backups are listed on the Restore
 * page but cannot be restored).
 */
export function isRestorable(record: Pick<BackupRecord, "status">): boolean {
  return record.status === "success";
}

/** Why a listed backup cannot be restored, shown next to its disabled Restore button. */
export const WARNING_NOT_RESTORABLE_REASON = "Finished with warnings; only successful backups can be restored";

/**
 * Route to a backup's entry on the Restore page, or null when the backup
 * cannot be restored there.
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

/** Newest records per status the Restore page loads (the API's maximum page size). */
export const RESTORE_LIST_LIMIT = 500;

/** Result of resolving a ?backup=<id> link on the Restore page. */
export type BackupLinkOutcome =
  | { kind: "none" }
  | { kind: "checking" }
  /** The backup is in the list; `added` when it was fetched by id because it is older than the loaded window. */
  | { kind: "found"; record: BackupRecord; added: boolean }
  | { kind: "not-found" }
  | { kind: "not-listed"; record: BackupRecord }
  | { kind: "load-error"; message: string };

export interface BackupLinkNotice {
  tone: "info" | "warning" | "error";
  text: string;
}

/** Inline notice for a ?backup=<id> link, or null when nothing needs saying. */
export function backupLinkNotice(id: number, outcome: BackupLinkOutcome): BackupLinkNotice | null {
  switch (outcome.kind) {
    case "none":
    case "checking":
      return null;
    case "load-error":
      return { tone: "error", text: `Could not load the backup list, so backup #${id} cannot be shown: ${outcome.message}` };
    case "not-found":
      return { tone: "error", text: `Backup #${id} was not found. It may have been deleted.` };
    case "not-listed": {
      const { record } = outcome;
      if (record.status === "running") {
        return { tone: "info", text: `Backup #${id} is still running. It can be restored once it completes successfully.` };
      }
      const why = record.error_message ? `: ${record.error_message}` : ".";
      return { tone: "error", text: `Backup #${id} failed, so there is no archive to restore${why}` };
    }
    case "found": {
      const parts: string[] = [];
      if (outcome.added) {
        parts.push(`Backup #${id} is older than the newest ${RESTORE_LIST_LIMIT} backups loaded here, so it has been added to the list.`);
      }
      if (!isRestorable(outcome.record)) {
        parts.push(`Backup #${id} finished with warnings and cannot be restored; only successful backups can be restored.`);
      }
      if (parts.length === 0) return null;
      return { tone: isRestorable(outcome.record) ? "info" : "warning", text: parts.join(" ") };
    }
  }
}
