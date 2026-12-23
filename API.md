# Docker Volume Backup Manager — API Reference

All endpoints are prefixed with `/api`. Most endpoints require a Bearer token obtained from `/api/auth/login`.

**Base URL:** `http://<host>:8000/api`

---

## Health

### `GET /health` (also `/api/health`)

Unauthenticated liveness/readiness probe. Returns `200` when the database and scheduler are healthy, otherwise `503` with the same body shape.

```json
{
  "status": "ok",
  "database": "ok",
  "scheduler": "running",
  "version": "3.1.3",
  "report_issue_url": "https://github.com/ColtonDx/Docker-Volume-Backup-Manager-v3/issues/new"
}
```

`report_issue_url` is the target of the sidebar "Report a problem" link. It comes from the `REPORT_ISSUE_URL` environment variable; an empty string means the link is hidden.

---

## Authentication

### `POST /auth/login`

Authenticate and receive a JWT token. No auth header required.

**Request body:**
```json
{ "password": "admin" }
```

**Response `200`:**
```json
{ "token": "<jwt>" }
```

All subsequent requests must include:
```
Authorization: Bearer <token>
```

---

## Dashboard

### `GET /dashboard`

Returns aggregate stats for the UI dashboard.

**Response `200`:**
```json
{
  "total_jobs": 3,
  "active_jobs": 2,
  "storage_backends_count": 1,
  "success_rate_30d": 97.5,
  "active_alerts": 0,
  "recent_jobs": [ /* BackupRecord[] */ ],
  "upcoming_schedules": [
    { "id": 1, "name": "nightly", "cron": "0 2 * * *", "next_run": "...", "job_names": ["web"] }
  ]
}
```

---

## Backup Jobs

### `GET /jobs`

List all backup jobs with live status, matched containers, and schedule info.

**Response `200`:** `BackupJob[]`

---

### `GET /jobs/{job_id}`

Get a single backup job.

**Response `200`:** `BackupJob`  
**Response `404`:** Job not found

---

### `POST /jobs`

Create a new backup job.

**Request body:**
```json
{
  "name": "my-app",
  "label_key": "dvbm.job",
  "label_value": "my-app",
  "storage_id": 1,
  "schedule_id": 1,
  "retention_id": 1,
  "enabled": true,
  "timeout_seconds": null
}
```

`label_value` defaults to `name` if omitted. `schedule_id`, `retention_id`, and `timeout_seconds` are optional.

**Response `201`:** `BackupJob`

---

### `PUT /jobs/{job_id}`

Update an existing backup job. All fields are optional (partial update).

**Request body:** same fields as `POST /jobs`, all optional.

**Response `200`:** `BackupJob`  
**Response `404`:** Job not found

---

### `DELETE /jobs/{job_id}`

Delete a backup job. Its backup history is kept: the job's backup records are
detached (`job_id` becomes `null`) but keep the job's name, its container label
and the storage backend they were written to, so they are still listed by
`GET /backups` and can still be restored or deleted.

Kept records are no longer pruned by a retention policy (retention runs per
job). Delete them by hand on the Restore page (`DELETE /backups/{backup_id}`)
when they are no longer needed.

**Response `204`:** No content  
**Response `404`:** Job not found  
**Response `409`:** The job has a backup running or queued; wait for it to finish

---

### `POST /jobs/{job_id}/run`

Manually trigger a backup job immediately (runs in background).

**Query:** `force=true` to run a job that needs attention (see below).

**Response `200`:**
```json
{ "message": "Backup job 'my-app' triggered" }
```

**Response `409`:** The job needs attention (`attention_reason` is set) and
`force=true` was not given:
`{"detail": {"code": "job_needs_attention", "message": "..."}}`  
Or a backup of the job is already queued or running, also with `force=true`:
`{"detail": "Job 'my-app' already has a backup running, ..."}`

---

### `POST /jobs/{job_id}/acknowledge-attention`

Confirm that a job flagged after an incomplete restore has been fixed. Clears
`attention_reason` / `attention_since` and resumes its scheduled backups and
retention.

A job is flagged when a restore to the original volumes stops after a volume
may have been written. Jobs flagged are the restored backup's job and any job
whose backups include one of the incomplete volumes. While flagged, scheduled
backups are skipped and retention deletes nothing for the job (a backup of
broken data could otherwise rotate out the good backups); `GET /jobs` and
`GET /jobs/{id}` show the reason, and manual runs need `force=true`.

**Response `200`:** `{ "message": "Job 'my-app' resumed" }`

---

### `POST /jobs/{job_id}/pause`

Disable a job (stops scheduled runs).

**Response `200`:**
```json
{ "message": "Job 'my-app' paused" }
```

---

### `POST /jobs/{job_id}/resume`

Re-enable a paused job.

**Response `200`:**
```json
{ "message": "Job 'my-app' resumed" }
```

---

### `GET /jobs/{job_id}/stats`

Detailed stats for a single job: success rate, backup history, recent logs, next scheduled run.

**Response `200`:**
```json
{
  "job": { /* BackupJob */ },
  "success_rate_30d": 95.0,
  "total_backups": 42,
  "total_size_bytes": 1073741824,
  "avg_duration_seconds": 12.4,
  "errors_24h": 0,
  "recent_backups": [ /* BackupRecord[] (last 20) */ ],
  "logs": [ /* LogEntry[] (last 50) */ ],
  "schedule_info": { "name": "nightly", "cron": "0 2 * * *", "next_run": "..." }
}
```

---

## Schedules

### `GET /schedules`

List all cron schedules.

**Response `200`:** `Schedule[]`

---

### `GET /schedules/{schedule_id}`

Get a single schedule.

**Response `200`:** `Schedule`  
**Response `404`:** Schedule not found

---

### `POST /schedules`

Create a schedule. `cron` uses standard 5-field cron syntax (`min hour day month weekday`).

**Request body:**
```json
{
  "name": "nightly",
  "cron": "0 2 * * *",
  "description": "Every night at 2am",
  "enabled": true
}
```

**Response `201`:** `Schedule`

---

### `PUT /schedules/{schedule_id}`

Update a schedule. All fields optional.

**Response `200`:** `Schedule`  
**Response `404`:** Schedule not found

---

### `DELETE /schedules/{schedule_id}`

Delete a schedule. Any jobs linked to it are detached (they become manual-only).

**Response `204`:** No content  
**Response `404`:** Schedule not found

---

## Storage Backends

Supported types: `localfs`, `s3`, `ftp`, `sftp`, `rclone`

### `GET /storages`

List all storage backends.

**Response `200`:** `StorageBackend[]`

---

### `GET /storages/rclone/remotes`

List configured rclone remotes from the rclone binary.

**Response `200`:**
```json
{ "remotes": ["myremote", "gdrive"] }
```

---

### `GET /storages/{storage_id}`

Get a single storage backend.

**Response `200`:** `StorageBackend`  
**Response `404`:** Not found

---

### `POST /storages`

Create a storage backend.

**Request body:**
```json
{
  "name": "my-s3",
  "type": "s3",
  "config": {
    "bucket": "my-bucket",
    "region": "us-east-1",
    "access_key": "...",
    "secret_key": "...",
    "prefix": "backups/"
  }
}
```

**Config fields by type:**

| Type | Required fields | Optional fields |
|------|----------------|-----------------|
| `localfs` | `path` | — |
| `s3` | `bucket`, `access_key`, `secret_key` | `region`, `endpoint`, `prefix` |
| `ftp` | `host`, `user`, `password` | `port` (default 21), `path` |
| `sftp` | `host`, `user` | `password`, `key_path`, `port` (default 22), `path` |
| `rclone` | `remote` | `path`, `flags` |

A `localfs` `path` must be `/local-backups` or a directory under it, and must
not be, contain or sit inside the staging directory (`BACKUP_TEMP_DIR`,
`/backups` by default), whose archives are deleted after every run. A backup to
a storage whose path breaks this rule (one saved by an earlier version) fails.

**Response `201`:** `StorageBackend`  
**Response `409`:** Name already in use  
**Response `422`:** `localfs` path outside `/local-backups`, or overlapping the staging directory

---

### `PUT /storages/{storage_id}`

Update a storage backend. All fields optional.

**Query params:**

| Param | Type | Description |
|-------|------|-------------|
| `force` | bool | Save although existing backups will be looked for at a new location (default `false`) |

Changing the `type`, the S3 bucket or endpoint URL, or the FTP/SFTP host or port
changes where DVBM looks for the backups already recorded on this storage. Use
`force=true` only if the archives are at the new location too, under the same
names. Backups recorded with the old S3 bucket then point at the new one. Other
fields (credentials, name, folder, prefix, rclone remote) never ask: each backup
record keeps its own folder and remote.

**Response `200`:** `StorageBackend`  
**Response `404`:** Not found  
**Response `409`:** Name conflict (`detail` is a message string), or, without
`force`, backups are recorded on the storage and its location changes:
```json
{
  "detail": {
    "code": "storage_location_changed",
    "backup_count": 3,
    "message": "Storage backend 'nas' has 3 recorded backup(s), and this change ..."
  }
}
```
**Response `422`:** `type` or `config` given and the result is a `localfs` path that is not allowed (as for `POST`)

---

### `DELETE /storages/{storage_id}`

Delete a storage backend. Backup records that pointed at it are detached
(`storage_id` set to `null`); they stay in history.

**Query params:**

| Param | Type | Description |
|-------|------|-------------|
| `force` | bool | Delete even though restorable backups are stored on it (default `false`) |

Restorable backups are records with status `success` or `warning` and a
`storage_path`. With `force=true` they stay listed in history but can no longer
be restored from DVBM; the archives themselves are not deleted.

**Response `204`:** No content  
**Response `404`:** Not found  
**Response `409`:** A job still uses the backend (`detail` is a message string;
`force` does not override this), or, without `force`, restorable backups are
stored on it:
```json
{
  "detail": {
    "code": "storage_has_backups",
    "backup_count": 3,
    "message": "Storage backend 'nas' holds 3 recorded backup(s). ..."
  }
}
```

---

### `POST /storages/{storage_id}/test`

Test connectivity to a storage backend.

**Response `200`:**
```json
{ "success": true, "message": "Connection successful" }
```

---

## Retention Policies

### `GET /rotations`

List all retention policies.

**Response `200`:** `RetentionPolicy[]`

---

### `GET /rotations/{policy_id}`

Get a single policy.

**Response `200`:** `RetentionPolicy`  
**Response `404`:** Not found

---

### `POST /rotations`

Create a retention policy.

**Request body:**
```json
{
  "name": "keep-30d",
  "description": "Keep backups for 30 days",
  "retention_days": 30,
  "min_backups": 3,
  "max_backups": 50
}
```

`min_backups` defaults to `1`. `max_backups` is optional (no hard cap if omitted).

**Response `201`:** `RetentionPolicy`

---

### `PUT /rotations/{policy_id}`

Update a retention policy. All fields optional.

**Response `200`:** `RetentionPolicy`  
**Response `404`:** Not found

---

### `DELETE /rotations/{policy_id}`

Delete a retention policy.

**Response `204`:** No content  
**Response `404`:** Not found

---

### `POST /rotations/{policy_id}/run`

Manually trigger retention cleanup for a policy right now.

**Response `200`:**
```json
{ "message": "Cleanup complete. Removed 3 backup(s)." }
```

---

## Backup Records

### `GET /backups`

List backup records, newest first.

**Query params:**

| Param | Type | Description |
|-------|------|-------------|
| `job_id` | int | Filter by job |
| `status` | string | `success`, `error`, `warning`, `running` |
| `limit` | int | Max results (default `100`, max `500`) |
| `offset` | int | Pagination offset |

**Response `200`:** `BackupRecord[]`

---

### `GET /backups/{backup_id}`

Get a single backup record.

**Response `200`:** `BackupRecord`  
**Response `404`:** Not found

---

### `POST /backups/{backup_id}/restore`

Restore a backup record. Only works on `status = "success"` records. The
restore is queued (it shares the backup concurrency limit) and runs in the
background; follow it with `GET /restores/{restore_id}`.

**Request body (optional):**
```json
{ "target": "original" }
```
```json
{ "target": "new", "volume_map": { "app_db": "app_db-restored-20261205" } }
```

- No body, or `"target": "original"`: overwrite the original volumes (the
  behaviour of earlier versions; existing clients need no change).
- `"target": "new"`: restore into new volumes. `volume_map` maps each volume in
  the backup to restore to a new volume name (a subset is allowed). Names must
  follow Docker's rule (`[A-Za-z0-9][A-Za-z0-9_.-]+`, at most 255 characters)
  and must not exist yet: an existing volume is never overwritten this way. No
  container is stopped or touched. Records found by an import scan do not list
  their volumes; for those, name the volume as it appears in the archive, and
  the restore fails before creating anything if the archive does not contain it.

**Response `200`:**
```json
{
  "message": "Restore initiated from backup #42",
  "restore_id": 7,
  "target": "original",
  "volume_map": {}
}
```

**Response `400`:** Not a successful backup  
**Response `404`:** Not found  
**Response `409`:** Target `original` only: the backup's job was deleted and
the record has no stored container label, so the containers to stop cannot be
determined safely; or the record has no volume list (it was found by an import
scan), so the volumes to overwrite cannot be determined safely (restore it with
`"target": "new"` instead). Any target: the storage backend the archive was written to
has been deleted, or the backup is being deleted. Target `new`: a volume with
one of the new names already exists  
**Response `422`:** Invalid `target`; `volume_map` sent without `"target": "new"`
(it is never ignored, so a mistaken request cannot overwrite the originals); or
a missing, invalid or duplicated volume name (names are compared after
trimming spaces)  
**Response `503`:** Target `new`: Docker could not be asked whether the volume exists

A restore to the original volumes stops the containers matching the job's label
(or, once the job is deleted, the label stored on the record), any running
containers the backup itself stopped (`containers_stopped`), and any other
running container that mounts one of the record's volumes, labelled or not; it
restarts exactly those afterwards. If Docker returns an error while these are
looked up, the archive is damaged, or one of the record's volumes is not in it,
the restore ends as `error` before any container is stopped or any volume
written. A restore to new volumes creates them (labelled
`dvbm.restored-from-backup=<backup id>` and `dvbm.restore-task=<restore id>`),
imports into them, and removes any it created if the restore fails. Only volumes
carrying that restore's own `dvbm.restore-task` label are ever removed; any it
cannot remove are named in the restore's result.

A restore to the original volumes restarts its containers only if every volume
was restored. If it fails, is killed (timeout), its worker dies, or the
application restarts during it, it ends as `error` and:

- after a volume may have been written: the containers it stopped are **left
  stopped**, because the volumes may be half-written. This restore's own helper
  containers still using them are removed. The result names the containers and
  the volumes that may be incomplete (restore again, or start the containers by
  hand once the data has been checked), and the affected jobs are flagged as
  needing attention (see `POST /jobs/{job_id}/acknowledge-attention`).
- before any volume was written (e.g. while downloading or checking the
  archive): the data is unchanged and the containers are started again.

A restore to new volumes that fails or is killed removes the new volumes it
created (after its own helpers still using them).

Helper containers are labelled with this installation's id and the run that
owns them; cleanup never removes another run's or another installation's
helper.

A backup cannot be deleted, by hand or by retention, while a restore of it is
queued or running, and a restore cannot be queued once a deletion has started.
A deletion's claim is released however the delete ends; one left by a killed
process expires after 30 minutes.

---

### `POST /backups/{backup_id}/download-ticket`

Get a one-time URL for downloading the backup's archive in a browser, where the
`Authorization` header cannot be sent. The ticket in the URL is valid for 60
seconds, for this backup only, for a single download, and is revoked by logout.
It is only used up by a download that starts: a request refused with `400`,
`404` or `409` leaves it valid. Used tickets are tracked in memory per process,
like the token version, which suits the default single-worker deployment; with
several workers a ticket could be used once per worker within its 60 seconds.

**Response `200`:**
```json
{ "url": "/api/backups/42/download?ticket=eyJ...", "expires_in": 60, "download_id": "3f0c9a1b2d4e5f60" }
```

`download_id` is the id this download will have in `GET /restores/downloads`
once the browser opens the URL.

**Response `400`:** Not a completed (`success` or `warning`) backup  
**Response `404`:** Not found, or no archive recorded  
**Response `409`:** The archive's storage backend has been deleted

---

### `GET /backups/{backup_id}/download`

Stream the backup archive. Authenticate with the usual bearer token or with
`?ticket=` from `/download-ticket`. The archive is streamed from its storage
backend (local, S3, FTP/SFTP or rclone) without being copied to disk or held in
memory.

DVBM does not encrypt archives, so the bytes are exactly the archive as stored
(a gzip-compressed tar with one folder per volume). If archive encryption is
ever added, this endpoint is to keep returning the stored (encrypted) archive,
never a decrypted copy.

**Response `200`:** `application/gzip`, with
`Content-Disposition: attachment; filename="<archive name>"` and, when the
backend reports it, `Content-Length`  
**Response `401`:** No valid token or ticket  
**Response `400` / `404` / `409`:** As for `/download-ticket`; `404` also when
the archive is missing from storage  
**Response `502`:** The storage backend could not be read

Each download is logged: `info` when it starts, `success` when it completes,
`error` or `warning` if it fails or the connection closes early. Its progress
is listed by `GET /restores/downloads` while it runs.

---

### `GET /restores`

Restores, newest first (shown in the Job Queue). Query: `active=true` for only
queued and running restores, `backup_id=`, `limit=` (default 50, max 500).

**Response `200`:** `RestoreTask[]`
```json
[{
  "id": 7,
  "backup_id": 42,
  "job_name": "app",
  "target": "new",
  "volume_map": { "app_db": "app_db-restored-20261205" },
  "status": "running",
  "stage": "Importing volume app_db-restored-20261205 (1/1)",
  "message": null,
  "created_at": "2026-12-05T12:00:00",
  "started_at": "2026-12-05T12:00:01",
  "completed_at": null
}]
```

`status` is `queued`, `running`, `success`, `warning` (some volumes failed) or
`error`; `stage` describes a queued or running restore and `message` the result.
`backup_id` becomes `null` if the backup record is later deleted.

### `GET /restores/downloads`

Archive downloads (`GET /backups/{backup_id}/download`) in progress, oldest
first, then those that ended in the last minute, newest first. Kept in memory
only, so the list is empty after a restart.

**Response `200`:** `DownloadProgress[]`
```json
[{
  "id": "3f0c9a1b2d4e5f60",
  "backup_id": 42,
  "job_name": "app",
  "filename": "app_20261205_120000.tar.gz",
  "total_bytes": 314572800,
  "bytes_sent": 104857600,
  "state": "streaming",
  "error": null,
  "started_at": "2026-12-05T12:00:00Z",
  "finished_at": null
}]
```

`state` is `connecting` (reaching the storage and finding the archive),
`streaming`, `completed`, `failed` (with `error`) or `cancelled` (the connection
closed before the end). `bytes_sent` counts bytes handed to the connection, so
it can run slightly ahead of what the browser has saved. `total_bytes` is the
size reported by the storage or, when it reports none, the recorded backup
size; `null` while connecting.

### `GET /restores/{restore_id}`

**Response `200`:** `RestoreTask`  
**Response `404`:** Not found

---

### `DELETE /backups/{backup_id}`

Delete a backup record and its archive on the storage backend. If the remote
delete fails, the record is kept and `500` is returned. If the record's storage
backend has been deleted, only the record is removed and the archive is left
where it is.

**Response `200`:**
```json
{ "archive_deleted": true, "storage_missing": false }
```
`archive_deleted` is `false` when there was no archive (e.g. a failed backup),
its storage backend no longer exists (`storage_missing: true`), or an S3 storage
did not have it; the last case is also logged as a warning.

**Response `404`:** Not found  
**Response `409`:** A restore from this backup is queued or running, or it is already being deleted  
**Response `500`:** The remote delete failed; the record is kept

---

### `POST /backups/import?job_id={job_id}`

Scan a job's storage backend for the job's existing archives and import them as backup records. Only files named exactly as the job writes them, `<job name>_<YYYYMMDD_HHMMSS>.tar.gz`, are taken, so job `app` never imports `app_db_…` archives (and its retention never deletes them). Skips archives already tracked in the database.

Imported records have no volume list (`volumes_backed_up` is `[]`), so they can be restored only with `"target": "new"`; a restore over the original volumes is refused with `409`.

**Query params:**

| Param | Type | Required |
|-------|------|----------|
| `job_id` | int | Yes |

**Response `200`:**
```json
{
  "imported": 5,
  "skipped": 2,
  "total_found": 7,
  "message": "Imported 5 backup(s), skipped 2 already known"
}
```

---

## Logs

### `GET /logs`

List log entries, newest first.

**Query params:**

| Param | Type | Description |
|-------|------|-------------|
| `level` | string | `info`, `success`, `warning`, `error` |
| `job_name` | string | Filter by job name |
| `search` | string | Substring search on message and job name |
| `limit` | int | Max results (default `200`, max `1000`) |
| `offset` | int | Pagination offset |

**Response `200`:** `LogEntry[]`

---

### `DELETE /logs`

Clear log entries.

**Query params:**

| Param | Type | Description |
|-------|------|-------------|
| `level` | string | If set, only deletes logs at this level |

**Response `204`:** No content

---

## Notification Channels

Supported types: `email`, `slack`, `discord`, `gotify`, `ntfy`, `webhook`

### `GET /notifications`

List all notification channels.

**Response `200`:** `NotificationChannel[]`

---

### `GET /notifications/{channel_id}`

Get a single channel.

**Response `200`:** `NotificationChannel`  
**Response `404`:** Not found

---

### `POST /notifications`

Create a notification channel.

**Request body:**
```json
{
  "name": "my-discord",
  "type": "discord",
  "config": {
    "webhook_url": "https://discord.com/api/webhooks/..."
  },
  "events": ["backup_success", "backup_failure"],
  "enabled": true
}
```

**Events:** `backup_success`, `backup_failure`, `backup_warning`, `restore_success`, `restore_failure`

**Config fields by type:**

| Type | Fields |
|------|--------|
| `email` | `smtp_host`, `smtp_port` (default `587`), `smtp_username`, `smtp_password`, `from_address`, `to_addresses` (list, or a comma-separated string), `use_tls` (STARTTLS, default `true`) |
| `slack` | `webhook_url` |
| `discord` | `webhook_url` |
| `gotify` | `url`, `token` |
| `ntfy` | `url`, `topic` |
| `webhook` | `url`, `method` (`POST` default, `PUT`, `PATCH` or `GET`; `GET` sends the payload as query parameters), `headers` (object) |

Older email keys are still read when the canonical ones are absent: `from_email` / `to_emails` (saved by earlier UI versions) and `from_addr` / `to_addr` / `smtp_user`.

Secret fields (`smtp_password`, `webhook_url`, `app_token`, `access_token`, and a webhook's `url` and `headers`) are returned as `********`. Sending `********` back in an update keeps the stored value.

**Response `201`:** `NotificationChannel`

---

### `PUT /notifications/{channel_id}`

Update a channel. All fields optional.

**Response `200`:** `NotificationChannel`  
**Response `404`:** Not found

---

### `DELETE /notifications/{channel_id}`

Delete a notification channel.

**Response `204`:** No content  
**Response `404`:** Not found

---

### `POST /notifications/{channel_id}/test`

Send a test notification through the channel.

**Response `200`:**
```json
{ "success": true, "message": "Test notification sent" }
```

---

## Settings

### `GET /settings`

Get all application settings as a flat key-value map.

**Response `200`:**
```json
{
  "settings": {
    "timezone": "America/New_York",
    "default_label_key": "dvbm.job",
    "rclone_enabled": false,
    "default_compression": "gzip",
    "default_encryption": "none",
    "verify_backups": true,
    "parallel_uploads": true,
    "notify_on_success": false,
    "notify_on_warning": true,
    "notify_on_failure": true,
    "log_retention_backup_days": 30,
    "log_retention_system_days": 14,
    "syslog_enabled": false,
    "instance_name": "DVBM"
  }
}
```

---

### `PUT /settings`

Update one or more settings. Send the full `settings` map or just the keys you want to change.

**Request body:**
```json
{
  "settings": {
    "timezone": "America/Chicago",
    "notify_on_failure": true
  }
}
```

Add `"overwrite_rclone_config": true` to the body to confirm replacing an existing rclone config file that was not written by Settings (for example a mounted file). Without it, saving rclone config text over such a file returns `409` and nothing is saved.

**Response `200`:** Updated `SettingsBundle` (same shape as `GET /settings`)

---

### `GET /settings/rclone/status`

Describe where the rclone config comes from. Never includes the file contents or any secret values.

**Response `200`:**
```json
{
  "config_path": "/root/.config/rclone/rclone.conf",
  "file_exists": true,
  "source": "file",
  "file_differs_from_saved": true,
  "remotes": ["myremote", "gdrive"],
  "error": null,
  "modified": "2026-11-20T10:15:00+00:00"
}
```

`source` is `ui` when config text is saved in Settings, `file` when only a file exists, and `none` otherwise.

---

### `POST /settings/reset`

Reset all settings to their defaults.

**Response `200`:** Default `SettingsBundle`

---

### `GET /settings/export`

Download all configuration (jobs, schedules, storages, retention policies, notifications, settings) as a `.zip` file.

**Response `200`:** `application/zip` file download (`dvbm_config_<timestamp>.zip`)

---

### `POST /settings/import`

Import configuration from a `.zip` file exported by `GET /settings/export`. Existing records are upserted by primary key.

**Request:** `multipart/form-data` with a `file` field containing the `.zip`. Optional query parameter `overwrite_rclone_config=true` allows imported rclone config text to replace an existing config file that was not written by Settings; otherwise that file is left unchanged and the response contains `"rclone_config_skipped": true` under `imported`.

**Response `200`:**
```json
{
  "status": "ok",
  "imported": {
    "settings": 14,
    "storage_backends": 1,
    "schedules": 2,
    "retention_policies": 1,
    "notification_channels": 2,
    "backup_jobs": 3
  }
}
```

**Response `400`:** the file is invalid and nothing is imported. This includes a local filesystem storage whose path is outside `/local-backups` or overlaps the staging directory (the same rule as `POST /storages`), and a job name that `POST /jobs` would refuse.

**Response `409`:** the file would change the location (see `PUT /storages/{storage_id}`) of an existing storage that has recorded backups. Nothing is imported; `detail` names the storages.

---

## Data Schemas

### BackupJob

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `name` | string | Job name (matches Docker label value by default) |
| `label_key` | string | Docker label key (default: `dvbm.job`) |
| `label_value` | string | Docker label value |
| `label` | string | Computed `key=value` string |
| `enabled` | bool | Whether job runs on schedule |
| `timeout_seconds` | int\|null | Per-job timeout override |
| `storage` | StorageBackend\|null | Linked storage backend |
| `schedule` | Schedule\|null | Linked cron schedule |
| `retention` | RetentionPolicy\|null | Linked retention policy |
| `containers` | string[] | Live-matched Docker container names |
| `status` | string | `idle`, `active`, `running`, `error` |
| `last_run` | string\|null | ISO datetime of last run |
| `next_run` | string\|null | Cron expression note |
| `created_at` | datetime | — |
| `updated_at` | datetime | — |

### BackupRecord

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `job_id` | int\|null | `null` once the job has been deleted |
| `job_name` | string | The job's name (kept after the job is deleted) |
| `status` | string | `success`, `error`, `warning`, `running` |
| `size_bytes` | int\|null | Archive file size |
| `duration_seconds` | float\|null | — |
| `file_path` | string\|null | Local staging path (temp) |
| `storage_path` | string\|null | Path on the storage backend |
| `started_at` | datetime | — |
| `completed_at` | datetime\|null | — |
| `error_message` | string\|null | Why the backup failed or is incomplete. On a `success`, `Not verified: <reason>` means the uploaded archive could not be checked. |
| `containers_stopped` | string[] | Container names stopped during backup |
| `volumes_backed_up` | string[] | Volume names included in archive |

### Schedule

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `name` | string | — |
| `cron` | string | 5-field cron expression |
| `description` | string\|null | — |
| `enabled` | bool | — |
| `job_count` | int | Number of jobs using this schedule |
| `created_at` | datetime | — |
| `updated_at` | datetime | — |

### StorageBackend

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `name` | string | — |
| `type` | string | `localfs`, `s3`, `ftp`, `sftp`, `rclone` |
| `config` | object | Type-specific connection config |
| `created_at` | datetime | — |
| `updated_at` | datetime | — |

### RetentionPolicy

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `name` | string | — |
| `description` | string\|null | — |
| `retention_days` | int | Delete backups older than N days |
| `min_backups` | int | Always keep at least N backups |
| `max_backups` | int\|null | Cap total backups at N |
| `job_count` | int | Number of jobs using this policy |
| `created_at` | datetime | — |
| `updated_at` | datetime | — |

### NotificationChannel

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `name` | string | — |
| `type` | string | `email`, `slack`, `discord`, `gotify`, `ntfy`, `webhook` |
| `config` | object | Type-specific config |
| `events` | string[] | Events that trigger this channel |
| `enabled` | bool | — |
| `last_triggered_at` | datetime\|null | — |
| `created_at` | datetime | — |
| `updated_at` | datetime | — |

### LogEntry

| Field | Type | Description |
|-------|------|-------------|
| `id` | int | — |
| `level` | string | `info`, `success`, `warning`, `error` |
| `job_name` | string\|null | — |
| `message` | string | — |
| `details` | string\|null | Extended detail text |
| `created_at` | datetime | — |

---

## Automation Example

```bash
BASE=http://localhost:8000/api

# 1. Authenticate
TOKEN=$(curl -s -X POST "$BASE/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"password":"admin"}' | jq -r .token)

AUTH="Authorization: Bearer $TOKEN"

# 2. List jobs
curl -s "$BASE/jobs" -H "$AUTH" | jq .

# 3. Trigger a specific job by ID
curl -s -X POST "$BASE/jobs/1/run" -H "$AUTH" | jq .

# 4. Poll for completion
curl -s "$BASE/backups?job_id=1&limit=1" -H "$AUTH" | jq '.[0].status'

# 5. List recent errors
curl -s "$BASE/logs?level=error&limit=20" -H "$AUTH" | jq .
```
