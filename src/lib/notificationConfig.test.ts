import { describe, expect, it } from "vitest";
import { configForEdit, configForSave, parseAddressList, SECRET_SENTINEL } from "./notificationConfig";

describe("parseAddressList", () => {
  it("splits strings and lists", () => {
    expect(parseAddressList("a@example.test, b@example.test;c@example.test ")).toEqual([
      "a@example.test", "b@example.test", "c@example.test",
    ]);
    expect(parseAddressList(["a@example.test", "b@example.test, c@example.test"])).toEqual([
      "a@example.test", "b@example.test", "c@example.test",
    ]);
    expect(parseAddressList(undefined)).toEqual([]);
  });
});

describe("email config", () => {
  it("moves legacy UI keys to the canonical ones when editing", () => {
    const edit = configForEdit("email", {
      smtp_host: "smtp.example.test", from_email: "dvbm@example.test", to_emails: "alice@example.test, jsmith@example.test",
    });
    expect(edit.from_address).toBe("dvbm@example.test");
    expect(edit.to_addresses).toBe("alice@example.test, jsmith@example.test");
    expect(edit).not.toHaveProperty("from_email");
    expect(edit).not.toHaveProperty("to_emails");
  });

  it("prefers canonical keys over legacy ones", () => {
    const edit = configForEdit("email", { from_address: "new@example.test", from_email: "old@example.test", smtp_user: "jsmith" });
    expect(edit.from_address).toBe("new@example.test");
    expect(edit.smtp_username).toBe("jsmith");
  });

  it("saves recipients as a list and keeps the masked password as-is", () => {
    const saved = configForSave("email", {
      smtp_host: "smtp.example.test", from_address: "dvbm@example.test",
      to_addresses: "alice@example.test, jsmith@example.test", smtp_username: "demo-user", smtp_password: SECRET_SENTINEL,
    });
    expect(saved.to_addresses).toEqual(["alice@example.test", "jsmith@example.test"]);
    expect(saved.smtp_password).toBe(SECRET_SENTINEL);
  });
});

describe("webhook config", () => {
  it("defaults the method to POST and parses headers", () => {
    const saved = configForSave("webhook", { url: "https://hooks.example.test/x", headers: '{"X-Token": "abc"}' });
    expect(saved.method).toBe("POST");
    expect(saved.headers).toEqual({ "X-Token": "abc" });
  });

  it("keeps a masked headers value so the stored one is preserved", () => {
    expect(configForSave("webhook", { method: "PATCH", headers: SECRET_SENTINEL }).headers).toBe(SECRET_SENTINEL);
  });

  it("rejects invalid headers and methods", () => {
    expect(() => configForSave("webhook", { headers: "not json" })).toThrow(/JSON object/);
    expect(() => configForSave("webhook", { headers: "[1]" })).toThrow(/JSON object/);
    expect(() => configForSave("webhook", { method: "DELETE" })).toThrow(/Unsupported/);
  });

  it("shows stored header objects as JSON text", () => {
    expect(configForEdit("webhook", { headers: { A: "b" } }).headers).toBe('{"A":"b"}');
  });
});
