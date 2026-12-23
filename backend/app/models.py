from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    BigInteger,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Storage Backends
# ---------------------------------------------------------------------------
class StorageBackend(Base):
    __tablename__ = "storage_backends"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)  # localfs | s3 | ftp | rclone
    # Type-specific config stored as JSON-encoded text
    config_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------
class Schedule(Base):
    __tablename__ = "schedules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    cron = Column(String, nullable=False)
    description = Column(String, nullable=True)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# Retention Policies
# ---------------------------------------------------------------------------
class RetentionPolicy(Base):
    __tablename__ = "retention_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=True)
    retention_days = Column(Integer, nullable=False)
    min_backups = Column(Integer, default=1)
    max_backups = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# Backup Jobs
# ---------------------------------------------------------------------------
class BackupJob(Base):
    __tablename__ = "backup_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False, unique=True)
    label_key = Column(String, nullable=False, default="dvbm.job")
    label_value = Column(String, nullable=False, default="")
    storage_id = Column(Integer, ForeignKey("storage_backends.id"), nullable=False)
    schedule_id = Column(Integer, ForeignKey("schedules.id", ondelete="SET NULL"), nullable=True)
    retention_id = Column(Integer, ForeignKey("retention_policies.id"), nullable=True)
    enabled = Column(Boolean, default=True)
    # Per-job timeout in seconds. NULL means use the JOB_TIMEOUT_SECONDS global default.
    timeout_seconds = Column(Integer, nullable=True)
    # Set when a restore left this job's volumes incomplete. While set,
    # scheduled backups and retention are paused for the job (so a backup of
    # broken data cannot rotate out the good backups) until the user confirms
    # it has been fixed. NULL for healthy jobs.
    attention_reason = Column(Text, nullable=True)
    attention_since = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    storage = relationship("StorageBackend", lazy="joined")
    schedule = relationship("Schedule", lazy="joined")
    retention = relationship("RetentionPolicy", lazy="joined")


# ---------------------------------------------------------------------------
# Backup Records  (history of executed backups)
# ---------------------------------------------------------------------------
class BackupRecord(Base):
    __tablename__ = "backup_records"
    __table_args__ = (
        # job_id: filtered in almost every query
        # started_at: ordered/filtered in date-range queries
        Index("ix_backup_records_job_id", "job_id"),
        Index("ix_backup_records_started_at", "started_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # NULL once the job has been deleted: the record (and its archive) is kept
    # so it can still be restored, and job_name says where it came from.
    job_id = Column(Integer, ForeignKey("backup_jobs.id", ondelete="SET NULL"), nullable=True)
    # Name of the job when the backup was taken. The live job name is preferred
    # while the job exists; this is what history shows after it is deleted.
    job_name = Column(String, nullable=True)
    # Storage backend the archive was written to. Restores and deletes use it
    # rather than the job's current storage, which may have changed since, and
    # it keeps the archive reachable after the job is gone.
    storage_id = Column(Integer, ForeignKey("storage_backends.id", ondelete="SET NULL"), nullable=True)
    # The job's effective container label at backup time. A restore after the
    # job is deleted uses it to stop the right containers.
    label_key = Column(String, nullable=True)
    label_value = Column(String, nullable=True)
    status = Column(String, nullable=False)  # running | success | error | warning
    size_bytes = Column(BigInteger, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    file_path = Column(String, nullable=True)  # local temp path (may be cleaned up)
    storage_path = Column(String, nullable=True)  # remote/final path
    started_at = Column(DateTime, nullable=False, default=_utcnow)
    completed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)
    # JSON-encoded lists. While a backup runs, volumes_backed_up is NULL until
    # its volumes are exported and the containers it stopped are started again.
    containers_stopped = Column(Text, nullable=True)
    volumes_backed_up = Column(Text, nullable=True)

    job = relationship("BackupJob", lazy="joined")
    storage = relationship("StorageBackend")

    @property
    def display_job_name(self) -> str:
        """Live job name if the job still exists, else the name stored at backup time."""
        if self.job is not None:
            return self.job.name
        return self.job_name or ""


# ---------------------------------------------------------------------------
# Restore Tasks
# ---------------------------------------------------------------------------
class RestoreTask(Base):
    """One requested restore, from queued to its final result.

    Shown in the job queue while queued or running, and kept afterwards as the
    restore's history. A new table, so Base.metadata.create_all adds it to
    existing databases without a migration.
    """

    __tablename__ = "restore_tasks"
    __table_args__ = (
        Index("ix_restore_tasks_status", "status"),
        Index("ix_restore_tasks_created_at", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # NULL once the backup record is deleted: the task stays as history, and a
    # reused record id can never be mistaken for the one restored.
    backup_id = Column(
        Integer, ForeignKey("backup_records.id", ondelete="SET NULL"), nullable=True
    )
    job_name = Column(String, nullable=True)
    target = Column(String, nullable=False, default="original")  # original | new
    # JSON object {volume in the archive: new volume name}; empty for "original".
    volume_map = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="queued")  # queued | running | success | warning | error
    # What the restore is doing right now, e.g. "Fetching archive".
    stage = Column(String, nullable=True)
    message = Column(Text, nullable=True)
    # JSON list of container names a restore to the original volumes stopped,
    # written before stopping them, so they can be restarted if the worker is
    # killed (timeout) or the application restarts mid-restore.
    containers_stopped = Column(Text, nullable=True)
    # JSON list of the volumes this restore is about to write into, set just
    # before the first import. Tells a killed restore's cleanup which volumes
    # may be half-written and which orphaned helpers to remove.
    volumes_touched = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)


class BackupDeleteClaim(Base):
    """Marks a backup record whose deletion is in progress.

    Deleting a record (by hand or by retention) first inserts this row, in a
    single statement that fails if a restore of the record is queued or
    running; a restore is only queued by a single statement that fails if a
    claim exists. SQLite serialises the two, across processes (retention also
    runs in the backup worker), so a delete can never slip in between a
    restore's checks and its start. Claims are cleared at startup.
    """

    __tablename__ = "backup_delete_claims"

    backup_id = Column(
        Integer, ForeignKey("backup_records.id", ondelete="CASCADE"), primary_key=True
    )
    created_at = Column(DateTime, default=_utcnow)


# ---------------------------------------------------------------------------
# Log Entries
# ---------------------------------------------------------------------------
class LogEntry(Base):
    __tablename__ = "log_entries"
    __table_args__ = (
        # created_at: ordered in every log query
        # job_name: filtered on the logs page and in per-job stats
        Index("ix_log_entries_created_at", "created_at"),
        Index("ix_log_entries_job_name", "job_name"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    level = Column(String, nullable=False)  # info | success | warning | error
    job_name = Column(String, nullable=True)
    message = Column(String, nullable=False)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)


# ---------------------------------------------------------------------------
# Notification Channels
# ---------------------------------------------------------------------------
class NotificationChannel(Base):
    __tablename__ = "notification_channels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)  # email | slack | discord | gotify | ntfy | webhook
    config_json = Column(Text, nullable=False, default="{}")
    events_json = Column(Text, nullable=False, default="[]")  # ["failure","warning","success"]
    enabled = Column(Boolean, default=True)
    last_triggered_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


# ---------------------------------------------------------------------------
# Settings (key-value store)
# ---------------------------------------------------------------------------
class Setting(Base):
    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)  # JSON-encoded
