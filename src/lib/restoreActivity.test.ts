import { describe, it, expect } from "vitest";
import type { DownloadProgress, RestoreTask } from "@/api/types";
import {
  busyBackups,
  describeDownload,
  downloadOutcome,
  downloadPercent,
  restoreOutcome,
  type PendingAction,
} from "./restoreActivity";

const MB = 1_048_576;

function dl(patch: Partial<DownloadProgress> = {}): DownloadProgress {
  return {
    id: "d1", backup_id: 7, job_name: "app", filename: "app_1.tar.gz",
    total_bytes: 4 * MB, bytes_sent: MB, state: "streaming", error: null,
    started_at: "2026-12-20T12:00:00Z", finished_at: null, ...patch,
  };
}

function task(patch: Partial<RestoreTask> = {}): RestoreTask {
  return {
    id: 3, backup_id: 7, job_name: "app", target: "original", volume_map: {},
    status: "running", stage: "Importing volume db (1/1)", message: null,
    created_at: "2026-12-20T12:00:00Z", started_at: "2026-12-20T12:00:01Z", completed_at: null, ...patch,
  };
}

describe("download progress text", () => {
  it("shows bytes and a percentage when the size is known", () => {
    expect(downloadPercent(dl())).toBe(25);
    expect(describeDownload(dl())).toBe("1.0 MB of 4.0 MB (25%)");
  });

  it("shows bytes only when the size is unknown", () => {
    expect(downloadPercent(dl({ total_bytes: null }))).toBeNull();
    expect(describeDownload(dl({ total_bytes: null }))).toBe("1.0 MB sent");
  });

  it("never claims 100% before the download has completed", () => {
    // The total can be the recorded size, an estimate.
    expect(downloadPercent(dl({ bytes_sent: 5 * MB }))).toBe(99);
    expect(downloadPercent(dl({ bytes_sent: 4 * MB, state: "completed" }))).toBe(100);
  });

  it("says when it is still reaching the storage", () => {
    expect(describeDownload(dl({ state: "connecting", bytes_sent: 0, total_bytes: null }))).toBe("Connecting to storage…");
  });
});

describe("outcomes", () => {
  it("describes how a download ended", () => {
    expect(downloadOutcome(dl({ state: "completed", bytes_sent: 4 * MB }))).toEqual({
      tone: "success", text: "Backup #7 downloaded (4.0 MB)",
    });
    expect(downloadOutcome(dl({ state: "failed", error: "rclone cat failed" }))?.tone).toBe("error");
    expect(downloadOutcome(dl({ state: "failed", error: "rclone cat failed" }))?.text).toMatch(/rclone cat failed/);
    expect(downloadOutcome(dl({ state: "cancelled" }))?.tone).toBe("warning");
    expect(downloadOutcome(dl())).toBeNull();
  });

  it("describes how a restore ended", () => {
    expect(restoreOutcome(task({ status: "success", message: "Restored 1 volume" }))).toEqual({
      tone: "success", text: "Restored 1 volume",
    });
    expect(restoreOutcome(task({ status: "error", message: null }))?.text).toBe("Restore from backup #7 failed");
    expect(restoreOutcome(task())).toBeNull();
  });
});

describe("busyBackups", () => {
  it("marks backups with a confirmed, running or downloading action", () => {
    const pending: PendingAction[] = [
      { key: "a", kind: "restore", backupId: 1 },
      { key: "b", kind: "download", backupId: 2, downloadId: "gone", issuedAt: 0 },
      { key: "c", kind: "restore", backupId: 3, restoreId: 30 },
    ];
    const busy = busyBackups(
      pending,
      [task({ id: 30, backup_id: 3, status: "success" }), task({ id: 40, backup_id: 4 })],
      [dl({ id: "gone", backup_id: 2, state: "completed" }), dl({ id: "x", backup_id: 5 })],
    );
    expect(busy.get(1)).toBe("Starting");
    expect(busy.has(2)).toBe(false); // its download has ended
    expect(busy.has(3)).toBe(false); // its restore has ended
    expect(busy.get(4)).toBe("Restoring");
    expect(busy.get(5)).toBe("Downloading 25%");
  });
});
