import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchBackup } from "@/api";
import { ApiError } from "@/api/client";
import type { BackupRecord } from "@/api/types";
import type { BackupLinkOutcome } from "@/lib/links";

interface UseBackupLinkOptions {
  /** Backup named by ?backup=<id>, or null. */
  targetId: number | null;
  /** Changes on every navigation, so each visit to a link is resolved afresh. */
  locationKey: string;
  /** Records from the page's list queries (newest N per status). */
  backups: BackupRecord[];
  /** Both list queries have settled (data or error). */
  listsSettled: boolean;
  /** First list query error, if any. */
  listsError: Error | null;
  /** Refetch the list queries; resolves once fresh data (or an error) is in. */
  refetchLists: () => Promise<unknown>;
}

/**
 * Resolve a ?backup=<id> link on the Restore page.
 *
 * The list queries may be served from cache (the app's staleTime is 30 s), so
 * a backup that finished a moment ago can be missing. When the target is not
 * in the list, refetch the lists once for this navigation; if it is still
 * missing (older than the loaded window, failed, running or deleted), look it
 * up by id and report what it is.
 */
export function useBackupLink({
  targetId,
  locationKey,
  backups,
  listsSettled,
  listsError,
  refetchLists,
}: UseBackupLinkOptions): BackupLinkOutcome {
  const inList = targetId === null ? undefined : backups.find((b) => b.id === targetId);

  const refreshStartedFor = useRef<string | null>(null);
  const [refreshedFor, setRefreshedFor] = useState<string | null>(null);
  const refreshed = refreshedFor === locationKey;
  const needsRefresh = targetId !== null && listsSettled && !inList && !refreshed;

  useEffect(() => {
    if (!needsRefresh || refreshStartedFor.current === locationKey) return;
    refreshStartedFor.current = locationKey;
    const key = locationKey;
    refetchLists().finally(() => setRefreshedFor(key));
  }, [needsRefresh, locationKey, refetchLists]);

  const lookupEnabled = targetId !== null && refreshed && listsSettled && !inList && !listsError;
  const lookup = useQuery({
    queryKey: ["backup", targetId, locationKey],
    queryFn: () => fetchBackup(targetId as number),
    enabled: lookupEnabled,
    retry: false,
    staleTime: 0,
  });

  if (targetId === null) return { kind: "none" };
  if (inList) return { kind: "found", record: inList, added: false };
  if (listsError) return { kind: "load-error", message: listsError.message };
  if (!listsSettled || !refreshed || lookup.isPending) return { kind: "checking" };
  if (lookup.isError) {
    if (lookup.error instanceof ApiError && lookup.error.status === 404) return { kind: "not-found" };
    return { kind: "load-error", message: lookup.error.message };
  }
  const record = lookup.data;
  if (record.status === "success" || record.status === "warning") {
    return { kind: "found", record, added: true };
  }
  return { kind: "not-listed", record };
}
