import { describe, it, expect } from "vitest";
import { buildVolumeMap, defaultNewName, volumeNameProblem } from "./restoreTargets";

describe("volumeNameProblem", () => {
  it.each(["ab", "app_data-1.v2", "0vol", "x".repeat(255)])("accepts %s", (name) => {
    expect(volumeNameProblem(name)).toBeNull();
  });

  it.each(["", "a", "-vol", ".vol", "vol/x", "vol name", "vol:1", "x".repeat(256)])("rejects %j", (name) => {
    expect(volumeNameProblem(name)).not.toBeNull();
  });
});

describe("defaultNewName", () => {
  it("appends -restored-<date>", () => {
    expect(defaultNewName("app_data", new Date(2026, 11, 5))).toBe("app_data-restored-20261205");
    expect(volumeNameProblem(defaultNewName("db"))).toBeNull();
  });
});

describe("buildVolumeMap", () => {
  it("maps each included volume", () => {
    const { map, errors } = buildVolumeMap([
      { source: "db", target: " db-copy ", include: true },
      { source: "files", target: "files-copy", include: true },
      { source: "cache", target: "", include: false },
    ]);
    expect(errors).toEqual({});
    expect(map).toEqual({ db: "db-copy", files: "files-copy" });
  });

  it("flags invalid and duplicate targets per row", () => {
    const { map, errors } = buildVolumeMap([
      { source: "db", target: "same", include: true },
      { source: "files", target: "same", include: true },
      { source: "logs", target: "bad name", include: true },
    ]);
    expect(map).toEqual({ db: "same" });
    expect(errors[1]).toMatch(/already used/);
    expect(errors[2]).toMatch(/letter or digit/);
  });

  it("checks a typed source name", () => {
    const { errors } = buildVolumeMap([{ source: "", target: "x-copy", include: true }]);
    expect(errors[0]).toMatch(/Volume in backup/);
  });
});
