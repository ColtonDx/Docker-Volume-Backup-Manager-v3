/**
 * API functions – thin wrappers around the fetch client.
 */
import { api, setToken } from "./client";
import type {
  BackupJob,
  BackupJobCreate,
  BackupJobUpdate,
  BackupRecord,
  DashboardStats,
  ImportBackupsResponse,
  DeleteBackupResponse,
  DownloadTicket,
  JobDetailStats,
  LogEntry,
  MessageResponse,
  RestoreRequest,
  RestoreResponse,
  RestoreTask,
  DownloadProgress,
  NotificationChannel,
  NotificationChannelCreate,
  NotificationChannelUpdate,
  RetentionPolicy,
  RetentionPolicyCreate,
  RetentionPolicyUpdate,
  Schedule,
  ScheduleCreate,
  ScheduleUpdate,
  SettingsBundle,
  RcloneStatus,
  StorageBackend,
  StorageBackendCreate,
  StorageBackendUpdate,
  TestResponse,
  TokenResponse,
} from "./types";

// Re-export for convenience
export { setToken } from "./client";
export type * from "./types";

// ---- Auth ---------------------------------------------------------------
export async function login(password: string): Promise<string> {
  const res = await api.post<TokenResponse>("/auth/login", { password });
  setToken(res.token);
  return res.token;
}

export async function logout() {
  // Revoke server-side (invalidates all tokens) while the token is still set,
  // then clear it locally. Best-effort: still clear even if the request fails.
  try {
    await api.post("/auth/logout");
  } catch {
    // ignore – log out locally regardless
  }
  setToken(null);
}

// ---- Dashboard ----------------------------------------------------------
export const fetchDashboard = () => api.get<DashboardStats>("/dashboard");

// ---- Backup Jobs --------------------------------------------------------
export const fetchJobs = () => api.get<BackupJob[]>("/jobs");
export const fetchJob = (id: number) => api.get<BackupJob>(`/jobs/${id}`);
export const fetchJobStats = (id: number) => api.get<JobDetailStats>(`/jobs/${id}/stats`);
export const createJob = (data: BackupJobCreate) => api.post<BackupJob>("/jobs", data);
export const updateJob = (id: number, data: BackupJobUpdate) => api.put<BackupJob>(`/jobs/${id}`, data);
export const deleteJob = (id: number) => api.delete<void>(`/jobs/${id}`);
/** `force` confirms running a job that needs attention (otherwise 409). */
export const runJob = (id: number, force = false) =>
  api.post<MessageResponse>(`/jobs/${id}/run${force ? "?force=true" : ""}`);
export const acknowledgeJobAttention = (id: number) =>
  api.post<MessageResponse>(`/jobs/${id}/acknowledge-attention`);
export const pauseJob = (id: number) => api.post<MessageResponse>(`/jobs/${id}/pause`);
export const resumeJob = (id: number) => api.post<MessageResponse>(`/jobs/${id}/resume`);

// ---- Schedules ----------------------------------------------------------
export const fetchSchedules = () => api.get<Schedule[]>("/schedules");
export const fetchSchedule = (id: number) => api.get<Schedule>(`/schedules/${id}`);
export const createSchedule = (data: ScheduleCreate) => api.post<Schedule>("/schedules", data);
export const updateSchedule = (id: number, data: ScheduleUpdate) => api.put<Schedule>(`/schedules/${id}`, data);
export const deleteSchedule = (id: number) => api.delete<void>(`/schedules/${id}`);

// ---- Storage Backends ---------------------------------------------------
export const fetchStorages = () => api.get<StorageBackend[]>("/storages");
export const fetchStorage = (id: number) => api.get<StorageBackend>(`/storages/${id}`);
export const createStorage = (data: StorageBackendCreate) => api.post<StorageBackend>("/storages", data);
/** `force` confirms a change of location while backups are recorded on the storage (otherwise 409). */
export const updateStorage = (id: number, data: StorageBackendUpdate, force = false) =>
  api.put<StorageBackend>(`/storages/${id}${force ? "?force=true" : ""}`, data);
export const deleteStorage = (id: number, force = false) =>
  api.delete<void>(`/storages/${id}${force ? "?force=true" : ""}`);
export const testStorage = (id: number) => api.post<TestResponse>(`/storages/${id}/test`);
export const fetchRcloneRemotes = () => api.get<{ remotes: string[]; error?: string }>("/storages/rclone/remotes");

// ---- Retention Policies -------------------------------------------------
export const fetchRotations = () => api.get<RetentionPolicy[]>("/rotations");
export const fetchRotation = (id: number) => api.get<RetentionPolicy>(`/rotations/${id}`);
export const createRotation = (data: RetentionPolicyCreate) => api.post<RetentionPolicy>("/rotations", data);
export const updateRotation = (id: number, data: RetentionPolicyUpdate) => api.put<RetentionPolicy>(`/rotations/${id}`, data);
export const deleteRotation = (id: number) => api.delete<void>(`/rotations/${id}`);
export const runCleanup = (id: number) => api.post<MessageResponse>(`/rotations/${id}/run`);

// ---- Backup Records -----------------------------------------------------
export const fetchBackups = (params?: { job_id?: number; status?: string; limit?: number; offset?: number }) => {
  const q = new URLSearchParams();
  if (params?.job_id) q.set("job_id", String(params.job_id));
  if (params?.status) q.set("status", params.status);
  if (params?.limit) q.set("limit", String(params.limit));
  if (params?.offset) q.set("offset", String(params.offset));
  const qs = q.toString();
  return api.get<BackupRecord[]>(`/backups${qs ? `?${qs}` : ""}`);
};
export const fetchBackup = (id: number) => api.get<BackupRecord>(`/backups/${id}`);
/** Without a body this restores over the original volumes, as before. */
export const restoreBackup = (id: number, body?: RestoreRequest) =>
  api.post<RestoreResponse>(`/backups/${id}/restore`, body);
export const createDownloadTicket = (id: number) =>
  api.post<DownloadTicket>(`/backups/${id}/download-ticket`);

// ---- Restores (job queue) -----------------------------------------------
export const fetchRestores = (params?: { active?: boolean; limit?: number }) => {
  const q = new URLSearchParams();
  if (params?.active) q.set("active", "true");
  if (params?.limit) q.set("limit", String(params.limit));
  const qs = q.toString();
  return api.get<RestoreTask[]>(`/restores${qs ? `?${qs}` : ""}`);
};
/** Archive downloads in progress, then ones that ended in the last minute. */
export const fetchDownloads = () => api.get<DownloadProgress[]>("/restores/downloads");
export const deleteBackup = (id: number) => api.delete<DeleteBackupResponse>(`/backups/${id}`);
export const importBackups = (jobId: number) => api.post<ImportBackupsResponse>(`/backups/import?job_id=${jobId}`);

// ---- Logs ---------------------------------------------------------------
export const fetchLogs = (params?: { level?: string; job_name?: string; search?: string; limit?: number }) => {
  const q = new URLSearchParams();
  if (params?.level && params.level !== "all") q.set("level", params.level);
  if (params?.job_name) q.set("job_name", params.job_name);
  if (params?.search) q.set("search", params.search);
  if (params?.limit) q.set("limit", String(params.limit));
  const qs = q.toString();
  return api.get<LogEntry[]>(`/logs${qs ? `?${qs}` : ""}`);
};
export const clearLogs = (level?: string) => {
  const q = level ? `?level=${level}` : "";
  return api.delete<void>(`/logs${q}`);
};

// ---- Notifications ------------------------------------------------------
export const fetchNotifications = () => api.get<NotificationChannel[]>("/notifications");
export const fetchNotification = (id: number) => api.get<NotificationChannel>(`/notifications/${id}`);
export const createNotification = (data: NotificationChannelCreate) => api.post<NotificationChannel>("/notifications", data);
export const updateNotification = (id: number, data: NotificationChannelUpdate) => api.put<NotificationChannel>(`/notifications/${id}`, data);
export const deleteNotification = (id: number) => api.delete<void>(`/notifications/${id}`);
export const testNotification = (id: number) => api.post<TestResponse>(`/notifications/${id}/test`);

// ---- Settings -----------------------------------------------------------
export const fetchSettings = () => api.get<SettingsBundle>("/settings");
export const updateSettings = (settings: Record<string, unknown>, overwriteRcloneConfig = false) =>
  api.put<SettingsBundle>("/settings", { settings, overwrite_rclone_config: overwriteRcloneConfig });
export const fetchRcloneStatus = () => api.get<RcloneStatus>("/settings/rclone/status");
export const resetSettings = () => api.post<SettingsBundle>("/settings/reset");
export const triggerConfigBackup = () => api.post<MessageResponse>("/settings/config-backup/run");

