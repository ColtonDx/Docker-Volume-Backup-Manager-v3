import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const api = vi.hoisted(() => ({
  fetchJobs: vi.fn(),
  acknowledgeJobAttention: vi.fn(async () => ({ message: "Job 'db' resumed" })),
}));
vi.mock("@/api", () => api);

import { AttentionBanner } from "./AttentionBanner";

function renderBanner(jobId?: number) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AttentionBanner jobId={jobId} />
    </QueryClientProvider>,
  );
}

describe("AttentionBanner", () => {
  beforeEach(() => {
    api.fetchJobs.mockResolvedValue([
      { id: 1, name: "web", attention_reason: null },
      { id: 2, name: "db", attention_reason: "A restore from backup #7 left volume(s) db incomplete." },
    ]);
    api.acknowledgeJobAttention.mockClear();
  });

  it("shows flagged jobs and resumes one", async () => {
    renderBanner();
    expect(await screen.findByText("db needs attention")).toBeTruthy();
    expect(screen.queryByText("web needs attention")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "I've fixed it, resume" }));
    await waitFor(() => expect(api.acknowledgeJobAttention).toHaveBeenCalled());
    expect(api.acknowledgeJobAttention).toHaveBeenCalledWith(2, expect.anything());
  });

  it("shows nothing for a healthy job", async () => {
    const { container } = renderBanner(1);
    await waitFor(() => expect(api.fetchJobs).toHaveBeenCalled());
    expect(container.textContent).toBe("");
  });
});
