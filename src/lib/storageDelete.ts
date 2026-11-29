import { ApiError } from "@/api/client";

/**
 * If deleting a storage backend was refused because restorable backups are
 * still stored on it, return how many; otherwise null.
 */
export function storageBackupConflictCount(err: unknown): number | null {
  if (!(err instanceof ApiError) || err.status !== 409) return null;
  const detail = err.detail as { code?: unknown; backup_count?: unknown } | null;
  if (!detail || typeof detail !== "object" || detail.code !== "storage_has_backups") return null;
  return typeof detail.backup_count === "number" ? detail.backup_count : null;
}
