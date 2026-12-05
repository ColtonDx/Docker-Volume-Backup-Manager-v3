import { describe, it, expect } from "vitest";
import { backupRestorePath, backupRowId, isRestorable, jobDetailPath, parseBackupParam } from "./links";

describe("jobDetailPath", () => {
  it("points at the job detail route the Jobs list opens", () => {
    expect(jobDetailPath(7)).toBe("/jobs/7");
  });
});

describe("backupRestorePath", () => {
  it("links completed backups to their Restore page entry", () => {
    expect(backupRestorePath({ id: 42, status: "success" })).toBe("/restore?backup=42");
    expect(backupRestorePath({ id: 43, status: "warning" })).toBe("/restore?backup=43");
  });
  it("has no target for backups that are not restorable", () => {
    expect(backupRestorePath({ id: 1, status: "error" })).toBeNull();
    expect(backupRestorePath({ id: 2, status: "running" })).toBeNull();
    expect(isRestorable({ status: "error" })).toBe(false);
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
