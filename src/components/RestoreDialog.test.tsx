import { describe, it, expect, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RestoreDialog } from "./RestoreDialog";
import type { BackupRecord } from "@/api/types";
import { defaultNewName } from "@/lib/restoreTargets";

const backup: BackupRecord = {
  id: 42,
  job_id: 1,
  job_name: "app",
  status: "success",
  size_bytes: 1024,
  duration_seconds: 2,
  file_path: null,
  storage_path: "/local-backups/app_20261205_120000.tar.gz",
  started_at: "2026-12-05T12:00:00Z",
  completed_at: "2026-12-05T12:00:02Z",
  error_message: null,
  containers_stopped: ["app"],
  volumes_backed_up: ["db", "files"],
};

function setup(record: BackupRecord = backup) {
  const onRestore = vi.fn();
  const onDownload = vi.fn();
  const onClose = vi.fn();
  render(<RestoreDialog backup={record} onClose={onClose} onRestore={onRestore} onDownload={onDownload} />);
  return { onRestore, onDownload, onClose };
}

describe("RestoreDialog", () => {
  it("defaults to the original volumes, with the overwrite warning", () => {
    const { onRestore } = setup();
    expect(screen.getByRole("alert").textContent).toMatch(/overwrite current volume data/);
    fireEvent.click(screen.getByRole("button", { name: /Restore and overwrite/ }));
    expect(onRestore).toHaveBeenCalledWith(42, { target: "original" });
  });

  it("maps every volume to a new name with sensible defaults", () => {
    const { onRestore } = setup();
    fireEvent.click(screen.getByLabelText(/^New volumes/));
    expect((screen.getByLabelText("New volume name for db") as HTMLInputElement).value).toBe(defaultNewName("db"));
    fireEvent.change(screen.getByLabelText("New volume name for files"), { target: { value: "files-copy" } });
    fireEvent.click(screen.getByRole("button", { name: /Restore to new volumes/ }));
    expect(onRestore).toHaveBeenCalledWith(42, {
      target: "new",
      volume_map: { db: defaultNewName("db"), "files": "files-copy" },
    });
  });

  it("blocks invalid names", () => {
    const { onRestore } = setup();
    fireEvent.click(screen.getByLabelText(/^New volumes/));
    fireEvent.change(screen.getByLabelText("New volume name for db"), { target: { value: "no spaces" } });
    expect(screen.getByText(/letter or digit/)).toBeTruthy();
    const submit = screen.getByRole("button", { name: /Restore to new volumes/ });
    expect((submit as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(submit);
    expect(onRestore).not.toHaveBeenCalled();
  });

  it("can leave a volume out", () => {
    const { onRestore } = setup();
    fireEvent.click(screen.getByLabelText(/^New volumes/));
    fireEvent.click(screen.getByRole("checkbox", { name: "Restore files" }));
    fireEvent.click(screen.getByRole("button", { name: /Restore to new volume$/ }));
    expect(onRestore).toHaveBeenCalledWith(42, { target: "new", volume_map: { db: defaultNewName("db") } });
  });

  it("asks for the volume name when the backup does not list its volumes", () => {
    const { onRestore } = setup({ ...backup, volumes_backed_up: [] });
    // "New volume" is already selected: the original volumes are not offered.
    fireEvent.change(screen.getByLabelText("Volume in backup"), { target: { value: "legacy" } });
    fireEvent.click(screen.getByRole("button", { name: /Restore to new volume/ }));
    expect(onRestore).toHaveBeenCalledWith(42, { target: "new", volume_map: { legacy: defaultNewName("legacy") } });
  });

  it("disables the original volumes when the backup does not list its volumes", () => {
    const { onRestore } = setup({ ...backup, volumes_backed_up: [] });
    const original = screen.getByRole("radio", { name: /^Original volume/ });
    expect((original as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole("radio", { name: /^New volume/ }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText(/no record of which volumes it holds/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Restore and overwrite/ })).toBeNull();
    fireEvent.click(original);
    expect(screen.queryByRole("button", { name: /Restore and overwrite/ })).toBeNull();
    expect(onRestore).not.toHaveBeenCalled();
  });

  it("keeps the dialog open with a pending button until the restore has started", async () => {
    let resolve!: () => void;
    const onRestore = vi.fn(() => new Promise<void>((r) => { resolve = r; }));
    const onClose = vi.fn();
    render(<RestoreDialog backup={backup} onClose={onClose} onRestore={onRestore} onDownload={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: /Restore and overwrite/ }));
    const button = screen.getByRole("button", { name: /Starting…/ }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(button.getAttribute("aria-busy")).toBe("true");
    // A second click while starting does not send a second restore.
    fireEvent.click(button);
    expect(onRestore).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    await act(async () => resolve());
    expect(onClose).toHaveBeenCalled();
  });

  it("stays open to retry when starting fails", async () => {
    const onDownload = vi.fn(() => Promise.reject(new Error("nope")));
    const onClose = vi.fn();
    render(<RestoreDialog backup={backup} onClose={onClose} onRestore={vi.fn()} onDownload={onDownload} />);
    fireEvent.click(screen.getByLabelText(/^Download/));
    fireEvent.click(screen.getByRole("button", { name: /^Download$/ }));
    expect(screen.getByRole("button", { name: /Starting…/ })).toBeTruthy();
    await waitFor(() => expect(screen.getByRole("button", { name: /^Download$/ })).toBeTruthy());
    expect(onClose).not.toHaveBeenCalled();
  });

  it("downloads", () => {
    const { onDownload, onRestore } = setup();
    fireEvent.click(screen.getByLabelText(/^Download/));
    fireEvent.click(screen.getByRole("button", { name: /^Download$/ }));
    expect(onDownload).toHaveBeenCalledWith(42);
    expect(onRestore).not.toHaveBeenCalled();
  });
});
