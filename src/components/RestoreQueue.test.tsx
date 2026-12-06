import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { RestoreTask } from "@/api/types";

const tasks: RestoreTask[] = [
  {
    id: 3, backup_id: 9, job_name: "app", target: "new", volume_map: { db: "db-copy" },
    status: "running", stage: "Importing volume db-copy (1/1)", message: null,
    created_at: "2026-12-05T12:00:00Z", started_at: "2026-12-05T12:00:01Z", completed_at: null,
  },
  {
    id: 2, backup_id: 8, job_name: "app", target: "original", volume_map: {},
    status: "error", stage: null, message: "Restore failed: archive missing",
    created_at: "2026-12-05T11:00:00Z", started_at: "2026-12-05T11:00:01Z", completed_at: "2026-12-05T11:00:05Z",
  },
];

vi.mock("@/api", () => ({ fetchRestores: vi.fn(async () => tasks) }));

import { RestoreQueue } from "./RestoreQueue";
import { describeRestoreTarget } from "@/lib/restoreTargets";

describe("RestoreQueue", () => {
  it("describes targets", () => {
    expect(describeRestoreTarget({ target: "original", volume_map: {} })).toBe("Original volumes");
    expect(describeRestoreTarget({ target: "new", volume_map: { a: "b", c: "d" } })).toBe("New: a → b, c → d");
  });

  it("shows running restores with their stage and finished ones with their result", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RestoreQueue />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("Importing volume db-copy (1/1)")).toBeTruthy();
    expect(screen.getByText("New: db → db-copy")).toBeTruthy();
    expect(screen.getByText("Running")).toBeTruthy();
    expect(screen.getByText("Restore failed: archive missing")).toBeTruthy();
    expect(screen.getByText("Error")).toBeTruthy();
  });
});
