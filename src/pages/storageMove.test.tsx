import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const api = vi.hoisted(() => ({
  fetchStorages: vi.fn(),
  createStorage: vi.fn(),
  updateStorage: vi.fn(),
  deleteStorage: vi.fn(),
  testStorage: vi.fn(),
  fetchRcloneRemotes: vi.fn(),
}));
vi.mock("@/api", () => api);

import Storages from "./Storages";
import { ApiError } from "@/api/client";

const config = { bucket: "old", region: "us-east-1" };
const moved = { name: "nas", type: "s3", config: { ...config, bucket: "new" } };

async function saveWithNewBucket() {
  render(<QueryClientProvider client={new QueryClient()}><Storages /></QueryClientProvider>);
  fireEvent.keyDown(await screen.findByLabelText("Storage actions"), { key: "Enter" });
  fireEvent.click(await screen.findByText("Edit"));
  fireEvent.change(await screen.findByDisplayValue("old"), { target: { value: "new" } });
  fireEvent.click(screen.getByText("Save Changes"));
  await screen.findByText("Are the Backups at the New Location Too?");
}

describe("moving a storage that holds backups", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    api.fetchStorages.mockResolvedValue([{ id: 4, name: "nas", type: "s3", config, created_at: "2026-12-01T10:00:00Z" }]);
    api.updateStorage.mockRejectedValueOnce(
      new ApiError(409, { code: "storage_location_changed", backup_count: 3, message: "moved" }),
    );
  });

  it("saves the same change once the user says the backups are there too", async () => {
    await saveWithNewBucket();
    screen.getByText(/has 3 recorded backups/);
    expect(api.updateStorage).toHaveBeenLastCalledWith(4, moved, false);
    api.updateStorage.mockResolvedValue({});
    fireEvent.click(screen.getByText("They Are There Too, Save"));
    await waitFor(() => expect(api.updateStorage).toHaveBeenLastCalledWith(4, moved, true));
  });

  it("saves nothing on cancel", async () => {
    await saveWithNewBucket();
    fireEvent.click(screen.getByText("Cancel"));
    await waitFor(() => expect(screen.queryByText(/recorded backups/)).toBeNull());
    expect(api.updateStorage).toHaveBeenCalledTimes(1);
  });
});
