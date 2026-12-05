/**
 * "Restore to" helpers. The rules mirror backend/app/services/restore_targets.py;
 * the backend checks again (and refuses existing volumes), this only gives
 * early feedback in the dialog.
 */

import type { RestoreTask } from "@/api/types";

/** Docker's volume-name rule: a letter or digit, then one or more of [A-Za-z0-9_.-]. */
const VOLUME_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]+$/;
const VOLUME_NAME_MAX = 255;

/** Why `name` is not a valid Docker volume name, or null if it is. */
export function volumeNameProblem(name: string): string | null {
  if (!name) return "Enter a volume name";
  if (name.length > VOLUME_NAME_MAX) return `At most ${VOLUME_NAME_MAX} characters`;
  if (!VOLUME_NAME_RE.test(name)) {
    return "At least two characters: a letter or digit first, then letters, digits, _ . or -";
  }
  return null;
}

/** `<original>-restored-<YYYYMMDD>`, using the local date. */
export function defaultNewName(original: string, when: Date = new Date()): string {
  const y = when.getFullYear();
  const m = String(when.getMonth() + 1).padStart(2, "0");
  const d = String(when.getDate()).padStart(2, "0");
  return `${original}-restored-${y}${m}${d}`;
}

export interface VolumeTargetRow {
  /** Volume name inside the backup. */
  source: string;
  /** New volume to create. */
  target: string;
  include: boolean;
}

export interface VolumeMapResult {
  map: Record<string, string>;
  /** Problems keyed by row index ("source" problems are prefixed). */
  errors: Record<number, string>;
}

/** Turn the dialog rows into a volume_map, collecting per-row problems. */
export function buildVolumeMap(rows: VolumeTargetRow[]): VolumeMapResult {
  const map: Record<string, string> = {};
  const errors: Record<number, string> = {};
  const seen = new Map<string, number>();
  rows.forEach((row, i) => {
    if (!row.include) return;
    const source = row.source.trim();
    const target = row.target.trim();
    const sourceProblem = volumeNameProblem(source);
    if (sourceProblem) {
      errors[i] = `Volume in backup: ${sourceProblem}`;
      return;
    }
    if (source in map) {
      errors[i] = `"${source}" is listed twice`;
      return;
    }
    const problem = volumeNameProblem(target);
    if (problem) {
      errors[i] = problem;
      return;
    }
    if (seen.has(target)) {
      errors[i] = `"${target}" is already used for another volume`;
      return;
    }
    seen.set(target, i);
    map[source] = target;
  });
  return { map, errors };
}

/** "Original volumes" or "New: a → b, c → d", for the job queue. */
export function describeRestoreTarget(task: Pick<RestoreTask, "target" | "volume_map">): string {
  if (task.target === "new") {
    const pairs = Object.entries(task.volume_map).map(([src, dest]) => `${src} → ${dest}`);
    return pairs.length ? `New: ${pairs.join(", ")}` : "New volume";
  }
  return "Original volumes";
}
