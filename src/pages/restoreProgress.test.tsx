import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { BackupRecord, DownloadProgress } from "@/api/types";

const api = vi.hoisted(() => ({
  fetchBackups: vi.fn(),
  fetchBackup: vi.fn(),
  fetchJobs: vi.fn(async () => []),
  restoreBackup: vi.fn(),
  deleteBackup: vi.fn(),
  importBackups: vi.fn(),
  createDownloadTicket: vi.fn(),
  fetchDownloads: vi.fn(),
  fetchRestores: vi.fn(async () => []),
}));
vi.mock("@/api", () => api);

import Restore from "./Restore";

const backup: BackupRecord = {
  id: 31, job_id: 3, job_name: "web-data", status: "success", size_bytes: 4_194_304,
  duration_seconds: 12, file_path: null, storage_path: "web-data_20261201.tar.gz",
  started_at: "2026-12-01T10:00:00Z", completed_at: "2026-12-01T10:00:12Z", error_message: null,
  containers_stopped: ["web"], volumes_backed_up: ["web_data"],
};

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/restore"]}>
        <Restore />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openDialog() {
  const row = await waitFor(() => {
    const el = document.getElementById("backup-row-31");
    expect(el).not.toBeNull();
    return el!;
  });
  fireEvent.click(within(row).getByRole("button", { name: /Restore/ }));
  return row;
}

beforeEach(() => {
  vi.clearAllMocks();
  api.fetchBackups.mockImplementation((params?: { status?: string }) =>
    Promise.resolve(params?.status === "success" ? [backup] : []),
  );
  api.fetchDownloads.mockResolvedValue([]);
});

describe("Restore page in-progress indicator", () => {
  it("shows a volume restore as starting the moment it is confirmed", async () => {
    api.restoreBackup.mockReturnValue(new Promise(() => {})); // still being queued
    renderPage();
    const row = await openDialog();
    fireEvent.click(screen.getByRole("button", { name: /Restore and overwrite/ }));

    // No server round trip needed: the button and the page both show it at once.
    expect(screen.getByRole("button", { name: /Starting…/ })).toBeTruthy();
    expect(screen.getByText("Starting restore of backup #31…")).toBeTruthy();
    expect(within(row).getByTestId("backup-busy-31").textContent).toBe("Starting");
  });

  it("follows a download from confirmation to its progress", async () => {
    let ticket!: (t: { url: string; expires_in: number; download_id: string }) => void;
    api.createDownloadTicket.mockReturnValue(new Promise((r) => { ticket = r; }));
    renderPage();
    await openDialog();
    fireEvent.click(screen.getByLabelText(/^Download/));
    fireEvent.click(screen.getByRole("button", { name: /^Download$/ }));
    expect(screen.getByText("Preparing download of backup #31…")).toBeTruthy();

    const streaming: DownloadProgress = {
      id: "d1", backup_id: 31, job_name: "web-data", filename: "web-data_20261201.tar.gz",
      total_bytes: 4_194_304, bytes_sent: 2_097_152, state: "streaming", error: null,
      started_at: "2026-12-20T12:00:00Z", finished_at: null,
    };
    api.fetchDownloads.mockResolvedValue([streaming]);
    // The test environment cannot follow the download link; only the page's indicator matters here.
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    ticket({ url: "/api/backups/31/download?ticket=t", expires_in: 60, download_id: "d1" });

    expect(await screen.findByText("2.0 MB of 4.0 MB (50%)", {}, { timeout: 3000 })).toBeTruthy();
    expect(screen.getByTestId("backup-busy-31").textContent).toBe("Downloading 50%");
    expect(click).toHaveBeenCalled();
    click.mockRestore();
  });
});
