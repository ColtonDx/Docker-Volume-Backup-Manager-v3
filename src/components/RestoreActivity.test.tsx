import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { DownloadProgress, RestoreTask } from "@/api/types";
import type { PendingAction } from "@/lib/restoreActivity";

const server: { downloads: DownloadProgress[]; restores: RestoreTask[] } = { downloads: [], restores: [] };

vi.mock("@/api", () => ({
  fetchDownloads: vi.fn(async () => server.downloads),
  fetchRestores: vi.fn(async () => server.restores),
}));

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }));
vi.mock("sonner", () => ({ toast }));

import { RestoreActivity } from "./RestoreActivity";
import { DownloadQueue } from "./DownloadQueue";

const MB = 1_048_576;

function dl(patch: Partial<DownloadProgress> = {}): DownloadProgress {
  return {
    id: "d1", backup_id: 42, job_name: "app", filename: "app_20261220_120000.tar.gz",
    total_bytes: 4 * MB, bytes_sent: MB, state: "streaming", error: null,
    started_at: "2026-12-20T12:00:00Z", finished_at: null, ...patch,
  };
}

function task(patch: Partial<RestoreTask> = {}): RestoreTask {
  return {
    id: 5, backup_id: 42, job_name: "app", target: "new", volume_map: { db: "db-copy" },
    status: "running", stage: "Importing volume db-copy (1/1)", message: null,
    created_at: "2026-12-20T12:00:00Z", started_at: "2026-12-20T12:00:01Z", completed_at: null, ...patch,
  };
}

function renderActivity(pending: PendingAction[], onResolved = vi.fn()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <RestoreActivity pending={pending} onResolved={onResolved} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client, onResolved };
}

beforeEach(() => {
  server.downloads = [];
  server.restores = [];
  vi.clearAllMocks();
});

describe("RestoreActivity", () => {
  it("renders nothing when nothing is running", async () => {
    const { container } = renderActivity([]);
    await waitFor(() => expect(container.innerHTML).toBe(""));
  });

  it("shows a confirmed restore at once, before the server reports it", () => {
    renderActivity([{ key: "a", kind: "restore", backupId: 42 }]);
    // Synchronously on the first render: no wait for any request.
    expect(screen.getByText("Starting restore of backup #42…")).toBeTruthy();
    expect(screen.getByRole("status")).toBeTruthy();
  });

  it("shows a confirmed download at once, then waits for the browser", () => {
    const { rerender, client } = renderActivity([{ key: "a", kind: "download", backupId: 42 }]);
    expect(screen.getByText("Preparing download of backup #42…")).toBeTruthy();
    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <RestoreActivity
            pending={[{ key: "a", kind: "download", backupId: 42, downloadId: "d1", issuedAt: Date.now() }]}
            onResolved={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByText("Waiting for the browser to start downloading backup #42…")).toBeTruthy();
  });

  it("shows a running download with bytes sent, total and a progress bar", async () => {
    server.downloads = [dl()];
    renderActivity([{ key: "a", kind: "download", backupId: 42, downloadId: "d1", issuedAt: Date.now() }]);
    expect(await screen.findByText("1.0 MB of 4.0 MB (25%)")).toBeTruthy();
    expect(screen.getByText("app_20261220_120000.tar.gz")).toBeTruthy();
    expect(screen.getByRole("progressbar", { name: "Download of backup #42" })).toBeTruthy();
    expect(screen.queryByText(/Waiting for the browser/)).toBeNull();
  });

  it("shows downloads started elsewhere too", async () => {
    server.downloads = [dl({ id: "other", state: "connecting", bytes_sent: 0, total_bytes: null })];
    renderActivity([]);
    expect(await screen.findByText("Connecting to storage…")).toBeTruthy();
  });

  it.each([
    ["completed", "success", /Backup #42 downloaded/],
    ["failed", "error", /failed: storage unreachable/],
    ["cancelled", "warning", /stopped before it finished/],
  ] as const)("clears a %s download and says how it ended", async (state, tone, text) => {
    server.downloads = [dl({ state, error: state === "failed" ? "storage unreachable" : null, finished_at: "2026-12-20T12:01:00Z" })];
    const { onResolved, container } = renderActivity([
      { key: "a", kind: "download", backupId: 42, downloadId: "d1", issuedAt: Date.now() },
    ]);
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("a"));
    expect(toast[tone]).toHaveBeenCalledWith(expect.stringMatching(text));
    expect(toast[tone]).toHaveBeenCalledTimes(1);
    // Nothing active is left to show.
    expect(container.querySelector("[data-testid=restore-activity]")).toBeNull();
  });

  it("gives up on a download the browser never started", async () => {
    const { onResolved } = renderActivity([
      { key: "a", kind: "download", backupId: 42, downloadId: "d1", issuedAt: Date.now() - 70_000 },
    ]);
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("a"));
    expect(toast.warning).toHaveBeenCalledWith(expect.stringMatching(/did not start/));
  });

  it("shows a running restore with its stage until it finishes", async () => {
    server.restores = [task()];
    const pending: PendingAction[] = [{ key: "a", kind: "restore", backupId: 42, restoreId: 5 }];
    const { onResolved, client } = renderActivity(pending);
    expect(await screen.findByText("Importing volume db-copy (1/1)")).toBeTruthy();
    expect(screen.getByText("Restoring backup #42")).toBeTruthy();
    expect(screen.queryByText(/Starting restore/)).toBeNull();
    expect(onResolved).not.toHaveBeenCalled();

    server.restores = [task({ status: "success", message: "Restored into db-copy", stage: null })];
    await client.refetchQueries({ queryKey: ["restores"] });
    await waitFor(() => expect(onResolved).toHaveBeenCalledWith("a"));
    expect(toast.success).toHaveBeenCalledWith("Restored into db-copy");
  });
});

describe("DownloadQueue", () => {
  function renderQueue() {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <DownloadQueue />
      </QueryClientProvider>,
    );
  }

  it("is hidden when there are no downloads", async () => {
    const { container } = renderQueue();
    await waitFor(() => expect(container.innerHTML).toBe(""));
  });

  it("lists running and just-finished downloads", async () => {
    server.downloads = [dl(), dl({ id: "d2", backup_id: 7, state: "failed", error: "rclone cat failed" })];
    renderQueue();
    expect(await screen.findByText("1.0 MB of 4.0 MB (25%)")).toBeTruthy();
    expect(screen.getByText("Downloading")).toBeTruthy();
    expect(screen.getByText("Failed")).toBeTruthy();
    expect(screen.getByText("rclone cat failed")).toBeTruthy();
  });
});
