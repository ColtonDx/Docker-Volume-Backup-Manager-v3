import type { BackupJob } from "@/api/types";

type AttentionJob = Pick<BackupJob, "name" | "attention_reason">;

/** Jobs whose volumes a restore left incomplete. */
export function jobsNeedingAttention<T extends AttentionJob>(jobs: T[]): T[] {
  return jobs.filter((j) => Boolean(j.attention_reason));
}

/**
 * Before a manual backup: if any of `jobs` needs attention, ask first, since a
 * backup now may save incomplete data. Returns true to go ahead.
 */
export function confirmRunDespiteAttention(
  jobs: AttentionJob[],
  confirm: (message: string) => boolean = (m) => window.confirm(m),
): boolean {
  const flagged = jobsNeedingAttention(jobs);
  if (flagged.length === 0) return true;
  const names = flagged.map((j) => j.name).join(", ");
  return confirm(
    `${names} ${flagged.length === 1 ? "needs" : "need"} attention: a restore left volumes incomplete. ` +
      "A backup now may save incomplete data alongside your good backups. Run it anyway?",
  );
}
