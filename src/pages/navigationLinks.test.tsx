import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import type { ReactNode } from "react";
import type { BackupRecord, DashboardStats, JobDetailStats } from "@/api/types";

const api = vi.hoisted(() => ({
  fetchDashboard: vi.fn(),
  fetchJobStats: vi.fn(),
  fetchBackups: vi.fn(),
  fetchJobs: vi.fn(),
  restoreBackup: vi.fn(),
  deleteBackup: vi.fn(),
  importBackups: vi.fn(),
}));
vi.mock("@/api", () => api);

import Dashboard from "./Dashboard";
import JobDetail from "./JobDetail";
import Restore from "./Restore";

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

function renderAt(path: string, routes: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          {routes}
          <Route path="*" element={null} />
        </Routes>
        <LocationProbe />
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

  it("does not link a failed backup, which has no restore entry", async () => {
    api.fetchJobStats.mockResolvedValue(stats);
    renderAt("/jobs/3", <Route path="/jobs/:id" element={<JobDetail />} />);

    await screen.findByText("failed_vol");
    expect(screen.queryByRole("link", { name: /backup #22/ })).toBeNull();
  });
});

describe("Restore page backup target", () => {
  beforeEach(() => {
    api.fetchBackups.mockImplementation((params?: { status?: string }) =>
      Promise.resolve(
        params?.status === "success"
          ? [record({ id: 31 }), record({ id: 32, started_at: "2026-12-02T10:00:00Z" })]
          : [],
      ),
    );
    api.fetchJobs.mockResolvedValue([]);
  });

  it("highlights and focuses the backup named in the URL", async () => {
    renderAt("/restore?backup=31", <Route path="/restore" element={<Restore />} />);

    const row = await screen.findByText("#31").then((cell) => cell.closest("tr")!);
    expect(row.getAttribute("id")).toBe("backup-row-31");
    expect(row.getAttribute("aria-current")).toBe("true");
    expect(document.activeElement).toBe(row);

    const other = screen.getByText("#32").closest("tr")!;
    expect(other.hasAttribute("aria-current")).toBe(false);
  });

  it("keeps the row's Restore and Delete buttons working without navigating", async () => {
    renderAt("/restore?backup=31", <Route path="/restore" element={<Restore />} />);

    const row = await screen.findByText("#31").then((cell) => cell.closest("tr")!);
    fireEvent.click(within(row).getByRole("button", { name: /Restore/ }));
    expect((await screen.findByRole("alertdialog")).textContent).toContain("Restore Backup");
    expect(screen.getByTestId("location").textContent).toContain("/restore?backup=31");
    expect(api.restoreBackup).not.toHaveBeenCalled();
  });
});
