import { describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import { storageBackupConflictCount } from "./storageDelete";

describe("storageBackupConflictCount", () => {
  it("returns the count for a storage_has_backups conflict", () => {
    const err = new ApiError(409, { code: "storage_has_backups", backup_count: 3, message: "held" });
    expect(storageBackupConflictCount(err)).toBe(3);
    expect(err.message).toBe("held");
  });

  it("tells a refused change of location from a refused delete", () => {
    const err = new ApiError(409, { code: "storage_location_changed", backup_count: 2, message: "moved" });
    expect(storageBackupConflictCount(err, "storage_location_changed")).toBe(2);
    expect(storageBackupConflictCount(err)).toBeNull();
  });

  it("ignores other conflicts and errors", () => {
    expect(storageBackupConflictCount(new ApiError(409, "used by 1 job(s): web"))).toBeNull();
    expect(storageBackupConflictCount(new ApiError(500, { code: "storage_has_backups", backup_count: 1 }))).toBeNull();
    expect(storageBackupConflictCount(new Error("boom"))).toBeNull();
  });

  it("uses a string detail as the message", () => {
    expect(new ApiError(404, "Storage backend not found").message).toBe("Storage backend not found");
  });
});
