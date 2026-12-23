import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import type { ReactNode } from "react";
import type { BackupRecord, DashboardStats, JobDetailStats } from "@/api/types";

const api = vi.hoisted(() => ({
  fetchDashboard: vi.fn(),
  fetchJobStats: vi.fn(),
  fetchBackups: vi.fn(),
  fetchBackup: vi.fn(),
  fetchJobs: vi.fn(),
  restoreBackup: vi.fn(),
  deleteBackup: vi.fn(),
  importBackups: vi.fn(),
  acknowledgeJobAttention: vi.fn(),
  createDownloadTicket: vi.fn(),
  fetchDownloads: vi.fn(async () => []),
  fetchRestores: vi.fn(async () => []),
}));
vi.mock("@/api", () => api);

import Dashboard from "./Dashboard";
import JobDetail from "./JobDetail";
import Restore from "./Restore";
import { ApiError } from "@/api/client";

function record(overrides: Partial<BackupRecord>): BackupRecord {
  return {
    id: 1,
    job_id: 3,
    job_name: "web-data",
    status: "success",
    size_bytes: 2_097_152,
    duration_seconds: 12,
    file_path: null,
    storage_path: "web-data_20261201.tar.gz",
    started_at: "2026-12-01T10:00:00Z",
    completed_at: "2026-12-01T10:00:12Z",
    error_message: null,
    containers_stopped: ["web"],
    volumes_backed_up: ["web_data"],
    ...overrides,
  };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location">{loc.pathname + loc.search}</div>;
}

let navigateTo: (to: string) => void = () => {};
function NavigateHandle() {
  const navigate = useNavigate();
  navigateTo = navigate;
  return null;
}

function newClient() {
  // Same staleTime as the app, so cached lists are served without refetching.
  return new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
}

function renderAt(path: string, routes: ReactNode, client: QueryClient = newClient()) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          {routes}
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
        <NavigateHandle />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("Dashboard recent backups", () => {
  const stats: DashboardStats = {
    total_jobs: 2,
    active_jobs: 2,
    total_storage_used_bytes: 0,
    storage_backends_count: 1,
    success_rate_30d: 100,
    active_alerts: 0,
    recent_jobs: [
      record({ id: 10, job_id: 3, job_name: "web-data" }),
      record({ id: 11, job_id: null, job_name: "old-job" }),
    ],
    upcoming_schedules: [],
    storage_usage: [],
  };

  it("links a job name to that job's page and navigates on click", async () => {
    api.fetchDashboard.mockResolvedValue(stats);
    renderAt("/", <Route path="/" element={<Dashboard />} />);

    const link = await screen.findByRole("link", { name: "web-data" });
    expect(link.getAttribute("href")).toBe("/jobs/3");

    fireEvent.click(link);
    expect(screen.getByTestId("location").textContent).toContain("/jobs/3");
  });

  it("does not link a deleted job", async () => {
    api.fetchDashboard.mockResolvedValue(stats);
    renderAt("/", <Route path="/" element={<Dashboard />} />);

    await screen.findByText("old-job");
    expect(screen.queryByRole("link", { name: /old-job/ })).toBeNull();
    expect(screen.getByText("(job deleted)")).toBeTruthy();
  });
});

describe("Job detail backup history", () => {
  const stats: JobDetailStats = {
    job: {
      id: 3,
      name: "web-data",
      label_key: "dvbm.job",
      label_value: "web-data",
      label: "dvbm.job=web-data",
      enabled: true,
      storage: null,
      schedule: null,
      retention: null,
      containers: ["web"],
      status: "active",
      last_run: null,
      next_run: null,
      created_at: "2026-11-01T00:00:00Z",
      updated_at: "2026-11-01T00:00:00Z",
    },
    success_rate_30d: 50,
    total_backups: 2,
    total_size_bytes: 0,
    avg_duration_seconds: null,
    errors_24h: 1,
    recent_backups: [
      record({ id: 21, status: "success" }),
      record({ id: 22, status: "error", volumes_backed_up: ["failed_vol"] }),
      record({ id: 23, status: "warning", volumes_backed_up: ["warn_vol"] }),
    ],
    logs: [],
    schedule_info: null,
  };

  it("opens a completed backup on the Restore page", async () => {
    api.fetchJobStats.mockResolvedValue(stats);
    renderAt("/jobs/3", <Route path="/jobs/:id" element={<JobDetail />} />);

    const link = await screen.findByRole("link", { name: /Open backup #21 on the Restore page/ });
    expect(link.getAttribute("href")).toBe("/restore?backup=21");

    // A real anchor, so it is in the tab order and opens with Enter.
    expect(link.tagName).toBe("A");
    link.focus();
    expect(document.activeElement).toBe(link);
    fireEvent.click(link);
    expect(screen.getByTestId("location").textContent).toContain("/restore?backup=21");
  });

  it("does not link failed or warning backups, which cannot be restored", async () => {
    api.fetchJobStats.mockResolvedValue(stats);
    renderAt("/jobs/3", <Route path="/jobs/:id" element={<JobDetail />} />);

    await screen.findByText("failed_vol");
    expect(screen.queryByRole("link", { name: /backup #22/ })).toBeNull();
    // Warning backups cannot be restored by the backend either.
    expect(screen.queryByRole("link", { name: /backup #23/ })).toBeNull();
    expect(screen.getAllByRole("link")).toHaveLength(1);
  });
});

describe("Restore page backup link", () => {
  const listed = [record({ id: 31 }), record({ id: 32, started_at: "2026-12-02T10:00:00Z" })];
  const warning = [record({ id: 40, status: "warning", started_at: "2026-11-30T10:00:00Z" })];

  function serveLists(success: BackupRecord[], warn: BackupRecord[] = warning) {
    api.fetchBackups.mockImplementation((params?: { status?: string }) =>
      Promise.resolve(params?.status === "success" ? success : warn),
    );
  }

  const restoreRoute = <Route path="/restore" element={<Restore />} />;
  const notice = () => screen.queryByTestId("backup-link-notice");
  const rowOf = (id: number) => document.getElementById(`backup-row-${id}`);

  beforeEach(() => {
    serveLists(listed);
    api.fetchJobs.mockResolvedValue([]);
  });

  it("highlights and focuses the backup named in the URL", async () => {
    renderAt("/restore?backup=31", restoreRoute);

    await waitFor(() => expect(document.activeElement).toBe(rowOf(31)));
    expect(rowOf(31)!.getAttribute("aria-current")).toBe("true");
    expect(rowOf(32)!.hasAttribute("aria-current")).toBe(false);
    expect(notice()).toBeNull();
    expect(api.fetchBackup).not.toHaveBeenCalled();
  });

  it("refetches a cached list that lacks a just-finished backup before deciding", async () => {
    const client = newClient();
    client.setQueryData(["backups", "success"], listed);
    client.setQueryData(["backups", "warning"], warning);
    const fresh = record({ id: 35, started_at: "2026-12-05T10:00:00Z" });
    serveLists([fresh, ...listed]);

    renderAt("/restore?backup=35", restoreRoute, client);

    await waitFor(() => expect(document.activeElement).toBe(rowOf(35)));
    expect(api.fetchBackups).toHaveBeenCalledWith(expect.objectContaining({ status: "success" }));
    expect(api.fetchBackup).not.toHaveBeenCalled();
    expect(notice()).toBeNull();
  });

  it("fetches a backup outside the loaded window by id and adds it to the list", async () => {
    api.fetchBackup.mockResolvedValue(record({ id: 7, started_at: "2025-01-01T10:00:00Z" }));
    renderAt("/restore?backup=7", restoreRoute);

    await waitFor(() => expect(document.activeElement).toBe(rowOf(7)));
    expect(api.fetchBackup).toHaveBeenCalledWith(7);
    expect(notice()!.textContent).toContain("older than the newest 500");
    expect(within(rowOf(7)!).getByRole("button", { name: /Restore/ }).hasAttribute("disabled")).toBe(false);
  });

  it("says when the backup does not exist", async () => {
    api.fetchBackup.mockRejectedValue(new ApiError(404, "Backup record not found"));
    renderAt("/restore?backup=99", restoreRoute);

    await waitFor(() => expect(notice()!.textContent).toBe("Backup #99 was not found. It may have been deleted."));
  });

  it("says when the backup failed", async () => {
    api.fetchBackup.mockResolvedValue(record({ id: 50, status: "error", error_message: "volume busy" }));
    renderAt("/restore?backup=50", restoreRoute);

    await waitFor(() =>
      expect(notice()!.textContent).toBe("Backup #50 failed, so there is no archive to restore: volume busy"),
    );
    expect(rowOf(50)).toBeNull();
  });

  it("shows why a successful backup is not verified and keeps it restorable", async () => {
    api.fetchBackup.mockResolvedValue(record({ id: 8, error_message: "Not verified: connection reset" }));
    renderAt("/restore?backup=8", restoreRoute);

    await waitFor(() => expect(rowOf(8)).not.toBeNull());
    expect(rowOf(8)!.textContent).toContain("Not verified: connection reset");
    expect(within(rowOf(8)!).getByRole("button", { name: /Restore/ }).hasAttribute("disabled")).toBe(false);
  });

  it("explains that a warning backup cannot be restored and disables its Restore button", async () => {
    renderAt("/restore?backup=40", restoreRoute);

    await waitFor(() => expect(document.activeElement).toBe(rowOf(40)));
    expect(notice()!.textContent).toContain("finished with warnings and cannot be restored");
    const button = within(rowOf(40)!).getByRole("button", { name: /Restore/ });
    expect(button.hasAttribute("disabled")).toBe(true);
    expect(rowOf(40)!.textContent).toContain("only successful backups can be restored");
    // Successful rows keep a working Restore button that opens its dialog.
    fireEvent.click(within(rowOf(31)!).getByRole("button", { name: /Restore/ }));
    expect((await screen.findByRole("alertdialog")).textContent).toContain("Restore Backup");
  });

  it("reports a list loading error instead of claiming the backup is not restorable", async () => {
    api.fetchBackups.mockImplementation((params?: { status?: string }) =>
      params?.status === "success" ? Promise.resolve(listed) : Promise.reject(new Error("Request failed: 500")),
    );
    renderAt("/restore?backup=77", restoreRoute);

    await waitFor(() =>
      expect(notice()!.textContent).toBe(
        "Could not load the backup list, so backup #77 cannot be shown: Request failed: 500",
      ),
    );
    expect(api.fetchBackup).not.toHaveBeenCalled();
  });

  it("refocuses when the same backup is linked again after another", async () => {
    renderAt("/restore?backup=31", restoreRoute);
    await waitFor(() => expect(document.activeElement).toBe(rowOf(31)));

    act(() => navigateTo("/restore?backup=32"));
    await waitFor(() => expect(document.activeElement).toBe(rowOf(32)));

    act(() => navigateTo("/restore?backup=31"));
    await waitFor(() => expect(document.activeElement).toBe(rowOf(31)));

    // Following a link to the same backup again (a new navigation) refocuses it.
    act(() => (document.activeElement as HTMLElement).blur());
    expect(document.activeElement).not.toBe(rowOf(31));
    act(() => navigateTo("/restore?backup=31"));
    await waitFor(() => expect(document.activeElement).toBe(rowOf(31)));
  });
});
