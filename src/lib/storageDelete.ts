import { ApiError } from "@/api/client";

/**
 * If deleting a storage backend, or changing its location, was refused because
 * of the backups stored on it, return how many; otherwise null.
 */
export function storageBackupConflictCount(
  err: unknown,
  code: "storage_has_backups" | "storage_location_changed" = "storage_has_backups",
): number | null {
  if (!(err instanceof ApiError) || err.status !== 409) return null;
  const detail = err.detail as { code?: unknown; backup_count?: unknown } | null;
  if (!detail || typeof detail !== "object" || detail.code !== code) return null;
  return typeof detail.backup_count === "number" ? detail.backup_count : null;
}
