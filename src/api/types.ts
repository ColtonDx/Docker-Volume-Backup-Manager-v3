/* ---------------------------------------------------------------
 * TypeScript types matching backend Pydantic schemas
 * --------------------------------------------------------------- */

// Auth
export interface LoginRequest {
  password: string;
}

export interface TokenResponse {
  token: string;
}

// Storage Backends
export interface StorageBackendConfig {
  path?: string;
  bucket?: string;
  region?: string;
  access_key_id?: string;
  secret_access_key?: string;
  endpoint_url?: string;
  host?: string;
  port?: number;
  username?: string;
  password?: string;
  use_tls?: boolean;
  use_sftp?: boolean;
  remote_name?: string;
  flags?: string;
  [key: string]: unknown;
}

export interface StorageBackend {
  id: number;
  name: string;
  type: "localfs" | "s3" | "ftp" | "rclone";
  config: StorageBackendConfig;
  created_at: string;
  updated_at: string;
}

export interface StorageBackendCreate {
  name: string;
  type: string;
  config: StorageBackendConfig;
}

export interface StorageBackendUpdate {
  name?: string;
  type?: string;
  config?: StorageBackendConfig;
}

// Schedules
export interface Schedule {
  id: number;
  name: string;
  cron: string;
  description: string | null;
  enabled: boolean;
  job_count: number;
  created_at: string;
  updated_at: string;
}

export interface ScheduleCreate {
  name: string;
  cron: string;
  description?: string;
  enabled?: boolean;
}

export interface ScheduleUpdate {
  name?: string;
  cron?: string;
  description?: string;
  enabled?: boolean;
}

// Retention Policies
export interface RetentionPolicy {
  id: number;
  name: string;
  description: string | null;
  retention_days: number;
  min_backups: number;
  max_backups: number | null;
  job_count: number;
  created_at: string;
  updated_at: string;
}

export interface RetentionPolicyCreate {
  name: string;
  description?: string;
  retention_days: number;
  min_backups?: number;
  max_backups?: number;
}

export interface RetentionPolicyUpdate {
  name?: string;
  description?: string;
  retention_days?: number;
  min_backups?: number;
  max_backups?: number;
}

// Backup Jobs
export interface BackupJob {
  id: number;
  name: string;
  label_key: string;
  label_value: string;
  label: string;
  enabled: boolean;
  storage: StorageBackend | null;
  schedule: Schedule | null;
  retention: RetentionPolicy | null;
  containers: string[];
  status: "active" | "running" | "queued" | "error" | "idle";
  last_run: string | null;
  next_run: string | null;
  /** Set when a restore left this job's volumes incomplete; scheduled backups
   * and retention are paused until acknowledged. */
  attention_reason?: string | null;
  attention_since?: string | null;
  created_at: string;
  updated_at: string;
}

export interface BackupJobCreate {
  name: string;
  label_key?: string;
  label_value?: string;
  storage_id: number;
  schedule_id?: number | null;
  retention_id?: number | null;
  enabled?: boolean;
}

export interface BackupJobUpdate {
  name?: string;
  label_key?: string;
  label_value?: string;
  storage_id?: number;
  schedule_id?: number | null;
  retention_id?: number | null;
  enabled?: boolean;
}

// Backup Records
export interface BackupRecord {
  id: number;
  /** null once the job has been deleted; job_name still names it. */
  job_id: number | null;
  job_name: string;
  status: "running" | "success" | "error" | "warning";
  size_bytes: number | null;
  duration_seconds: number | null;
  file_path: string | null;
  storage_path: string | null;
  started_at: string;
  completed_at: string | null;
  error_message: string | null;
  containers_stopped: string[];
  volumes_backed_up: string[];
}

// Log Entries
export interface LogEntry {
  id: number;
  level: "info" | "success" | "warning" | "error";
  job_name: string | null;
  message: string;
  details: string | null;
  created_at: string;
}

// Notification Channels
export interface NotificationChannel {
  id: number;
  name: string;
  type: "email" | "slack" | "discord" | "gotify" | "ntfy" | "webhook";
  config: Record<string, unknown>;
  events: string[];
  enabled: boolean;
  last_triggered_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface NotificationChannelCreate {
  name: string;
  type: string;
  config: Record<string, unknown>;
  events: string[];
  enabled?: boolean;
}

export interface NotificationChannelUpdate {
  name?: string;
  type?: string;
  config?: Record<string, unknown>;
  events?: string[];
  enabled?: boolean;
}

// Settings
export interface SettingsBundle {
  settings: Record<string, unknown>;
}

export interface RcloneStatus {
  config_path: string;
  file_exists: boolean;
  source: "ui" | "file" | "none";
  file_differs_from_saved: boolean;
  remotes: string[];
  error?: string | null;
  modified?: string | null;
}

// Dashboard
export interface DashboardStats {
  total_jobs: number;
  active_jobs: number;
  total_storage_used_bytes: number;
  storage_backends_count: number;
  success_rate_30d: number;
  active_alerts: number;
  recent_jobs: BackupRecord[];
  upcoming_schedules: Array<{
    id: number;
    name: string;
    cron: string;
    description: string | null;
    next_run: string | null;
    job_names: string[];
  }>;
  storage_usage: Array<{
    name: string;
    used: number;
    total: number;
  }>;
}

// Generic message response
export interface MessageResponse {
  message: string;
}

// Restores
export type RestoreTarget = "original" | "new";

export interface RestoreRequest {
  target: RestoreTarget;
  /** Volume in the backup -> new volume name. Required for target "new". */
  volume_map?: Record<string, string>;
}

export interface RestoreResponse extends MessageResponse {
  restore_id: number;
  target: RestoreTarget;
  volume_map: Record<string, string>;
}

export interface RestoreTask {
  id: number;
  /** null once the backup record has been deleted. */
  backup_id: number | null;
  job_name: string;
  target: RestoreTarget;
  volume_map: Record<string, string>;
  status: "queued" | "running" | "success" | "warning" | "error";
  stage: string | null;
  message: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
}

export interface DownloadTicket {
  url: string;
  expires_in: number;
  /** Id of this download in GET /restores/downloads once the browser starts it. */
  download_id: string | null;
}

export type DownloadState = "connecting" | "streaming" | "completed" | "failed" | "cancelled";

/** An archive download being streamed to a browser, or one that ended in the last minute. */
export interface DownloadProgress {
  id: string;
  backup_id: number;
  job_name: string;
  filename: string;
  /** From the storage when it reports a size, else the recorded backup size; null if neither. */
  total_bytes: number | null;
  bytes_sent: number;
  state: DownloadState;
  error: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface TestResponse {
  success: boolean;
  message: string;
}

export interface DeleteBackupResponse {
  archive_deleted: boolean;
  /** True when the archive was left in place because its storage backend was deleted. */
  storage_missing: boolean;
}

export interface ImportBackupsResponse {
  imported: number;
  skipped: number;
  total_found: number;
  message: string;
}

export interface JobDetailStats {
  job: BackupJob;
  success_rate_30d: number;
  total_backups: number;
  total_size_bytes: number;
  avg_duration_seconds: number | null;
  errors_24h: number;
  recent_backups: BackupRecord[];
  logs: LogEntry[];
  schedule_info: { name: string; cron: string; next_run: string | null } | null;
}

