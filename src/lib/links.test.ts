import { describe, it, expect } from "vitest";
import type { BackupRecord } from "@/api/types";
import {
  backupLinkNotice,
  backupRestorePath,
  backupRowId,
  isRestorable,
  jobDetailPath,
  parseBackupParam,
} from "./links";

function rec(overrides: Partial<BackupRecord>): BackupRecord {
  return {
    id: 1, job_id: 1, job_name: "web-data", status: "success", size_bytes: null,
    duration_seconds: null, file_path: null, storage_path: null,
    started_at: "2026-12-01T00:00:00Z", completed_at: null, error_message: null,
    containers_stopped: [], volumes_backed_up: [], ...overrides,
  };
}

describe("jobDetailPath", () => {
  it("points at the job detail route the Jobs list opens", () => {
    expect(jobDetailPath(7)).toBe("/jobs/7");
  });
});

describe("backupRestorePath", () => {
  it("links successful backups to their Restore page entry", () => {
    expect(backupRestorePath({ id: 42, status: "success" })).toBe("/restore?backup=42");
  });
  it("has no target for backups the backend will not restore", () => {
    expect(backupRestorePath({ id: 43, status: "warning" })).toBeNull();
    expect(backupRestorePath({ id: 1, status: "error" })).toBeNull();
    expect(backupRestorePath({ id: 2, status: "running" })).toBeNull();
  });
});

describe("isRestorable", () => {
  it("matches the backend rule: only status success restores", () => {
    expect(isRestorable({ status: "success" })).toBe(true);
    expect(isRestorable({ status: "warning" })).toBe(false);
    expect(isRestorable({ status: "error" })).toBe(false);
    expect(isRestorable({ status: "running" })).toBe(false);
  });
});

describe("parseBackupParam", () => {
  it("accepts a positive integer id", () => {
    expect(parseBackupParam("42")).toBe(42);
  });
  it("rejects missing or malformed values", () => {
    expect(parseBackupParam(null)).toBeNull();
    expect(parseBackupParam("")).toBeNull();
    expect(parseBackupParam("0")).toBeNull();
    expect(parseBackupParam("-3")).toBeNull();
    expect(parseBackupParam("4.5")).toBeNull();
    expect(parseBackupParam("abc")).toBeNull();
    expect(parseBackupParam("99999999999999999999")).toBeNull();
  });
});

describe("backupRowId", () => {
  it("is stable per backup", () => {
    expect(backupRowId(5)).toBe("backup-row-5");
  });
});

describe("backupLinkNotice", () => {
  it("says nothing while checking or for a listed successful backup", () => {
    expect(backupLinkNotice(1, { kind: "checking" })).toBeNull();
    expect(backupLinkNotice(1, { kind: "found", record: rec({ id: 1 }), added: false })).toBeNull();
  });
  it("words each outcome by the backup's real state", () => {
    expect(backupLinkNotice(5, { kind: "not-found" })).toEqual({
      tone: "error", text: "Backup #5 was not found. It may have been deleted.",
    });
    expect(backupLinkNotice(5, { kind: "not-listed", record: rec({ status: "error" }) })!.text).toBe(
      "Backup #5 failed, so there is no archive to restore.",
    );
    expect(backupLinkNotice(5, { kind: "not-listed", record: rec({ status: "running" }) })!.text).toBe(
      "Backup #5 is still running. It can be restored once it completes successfully.",
    );
    expect(backupLinkNotice(5, { kind: "found", record: rec({ status: "warning" }), added: false })).toEqual({
      tone: "warning",
      text: "Backup #5 finished with warnings and cannot be restored; only successful backups can be restored.",
    });
    expect(backupLinkNotice(5, { kind: "found", record: rec({}), added: true })!.text).toContain(
      "older than the newest 500",
    );
    expect(backupLinkNotice(5, { kind: "load-error", message: "boom" })).toEqual({
      tone: "error", text: "Could not load the backup list, so backup #5 cannot be shown: boom",
    });
  });
});
