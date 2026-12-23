"""Backup execution service.

Orchestrates the full backup/restore lifecycle:
 1. Find containers with matching label
 2. Collect their volume info
 3. Stop containers
 4. Export the volumes, then start the containers again
 5. Create tar.gz archive of volumes
 6. Upload to storage backend
 7. Record result + write log
 8. Send notifications
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import re
import shutil
import tarfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _compress_level(db=None) -> int:
    """gzip level for backup archives.

    Level 9 (tarfile's default) is markedly slower for a few percent of size on
    already-compressed data. The default_compression setting was read but never
    actually applied to the archive.
    """
    from app.config import settings
    from app.models import Setting

    choice = settings.DEFAULT_COMPRESSION or "gzip"
    if db is not None:
        try:
            row = db.get(Setting, "default_compression")
            if row is not None and row.value is not None:
                choice = json.loads(row.value)
        except Exception as exc:
            logger.debug("Could not read default_compression setting: %s", exc)

    mapping = {"none": 1, "fast": 1, "gzip": 6, "balanced": 6, "max": 9, "best": 9}
    return mapping.get(str(choice).strip().lower(), 6)


def _verify_backups_enabled(db) -> bool:
    """Read the verify_backups setting (defaults to on).

    Setting values are JSON-encoded by the settings router.
    """
    from app.models import Setting

    try:
        row = db.get(Setting, "verify_backups")
    except Exception as exc:
        logger.warning("Could not read verify_backups setting: %s", exc)
        return True
    if row is None or row.value is None:
        return True
    try:
        return bool(json.loads(row.value))
    except (json.JSONDecodeError, TypeError):
        return str(row.value).strip().lower() not in ("false", "0", "no", "off")


def restore_label(record) -> tuple[str, str] | None:
    """The container label a restore of *record* must stop containers by.

    While the job exists its current label is used, as before. Once the job is
    deleted, the label stored on the record at backup time is used. Returns
    None when the job is gone and the record has no stored label: guessing
    (e.g. from the job name) could miss containers still using the volumes,
    which the restore would then overwrite under them.
    """
    from app.config import settings

    job = record.job
    if job is not None:
        return (job.label_key or settings.DOCKER_LABEL_KEY, job.label_value or job.name)
    if record.label_key and record.label_value:
        return (record.label_key, record.label_value)
    return None


STORAGE_GONE_MESSAGE = (
    "The storage backend this backup was written to has been deleted, so it "
    "cannot be restored from here."
)

RESTORE_NO_LABEL_MESSAGE = (
    "This backup's job has been deleted and the backup does not record which "
    "containers use its volumes, so it cannot be restored safely here. Re-create "
    "the job with the same name and label, or restore the archive manually."
)

RESTORE_NO_VOLUMES_MESSAGE = (
    "This backup does not record which volumes it holds (it was imported from "
    "storage), so restoring over the original volumes could overwrite volumes it "
    "was never meant to touch. Restore it into new volumes instead, naming the "
    "volumes to take from the archive, or download the archive."
)

# Waits between attempts to read an uploaded archive's size. Short, and given up
# after VERIFY_RETRY_SECONDS, because other jobs wait for this one meanwhile.
VERIFY_RETRY_DELAYS = (2, 5)
VERIFY_RETRY_SECONDS = 60

ARCHIVE_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"


def archive_name(job_name: str, when: datetime) -> str:
    """File name of a job's backup archive: ``<job name>_<YYYYMMDD_HHMMSS>.tar.gz``.

    Raises ValueError if the job's name would make it more than a file name.
    """
    from app.services.storage_service import StorageService

    name = f"{job_name}_{when.strftime(ARCHIVE_TIMESTAMP_FORMAT)}.tar.gz"
    try:
        StorageService.check_file_name(name)
    except ValueError as exc:
        raise ValueError(f"{exc}. Rename the job to back it up.") from exc
    return name


def archive_name_pattern(job_name: str):
    """Regex matching exactly the archive names :func:`archive_name` gives *job_name*.

    A bare ``<job name>_`` prefix also matches other jobs' archives (job "app"
    would take "app_db_..."), so listings must use this. Groups are the
    timestamp's year, month, day, hour, minute and second.
    """
    return re.compile(
        rf"^{re.escape(job_name)}_(\d{{4}})(\d{{2}})(\d{{2}})_(\d{{2}})(\d{{2}})(\d{{2}})\.tar\.gz$"
    )


# ----------------------------------------------------------------------------
# Subprocess entry points
# ----------------------------------------------------------------------------
# Backup/restore work runs in a separate process (spawn) so a job that exceeds
# its timeout can be forcibly killed — a thread cannot. These must be module
# level so the spawn start method can import them by name. Each rebuilds its own
# DB/Docker state from the fresh interpreter.

def _run_backup_entry(job_id: int, record_id: int | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    from app.services.backup_service import backup_service
    backup_service._run_backup(job_id, record_id)


def _run_restore_entry(backup_id: int, task_id: int | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    from app.services.backup_service import backup_service
    backup_service._run_restore(backup_id, task_id)


# Label on volumes a restore-to-new created, holding its RestoreTask id, so a
# killed or interrupted restore's incomplete volumes can be removed without any
# risk of touching a volume it did not create.
RESTORE_TASK_LABEL = "dvbm.restore-task"


def remove_new_volumes(volume_names, task_id: int) -> tuple[list[str], list[str]]:
    """Remove new volumes created by restore task *task_id*.

    A volume is only removed if it carries this task's RESTORE_TASK_LABEL, so
    an unlabelled volume, or one from another task, is never touched. DVBM
    helper containers mounting it are removed first (a killed or timed-out
    import can leave one holding the volume). Returns (removed, leftovers):
    leftovers are volumes that could not be removed and must be named to the
    user.
    """
    from app.services.docker_service import docker_service

    removed: list[str] = []
    leftovers: list[str] = []
    for dest in volume_names:
        try:
            docker_service.remove_helpers_using([dest], f"restore-{task_id}")
            if docker_service.remove_volume_if_labelled(dest, RESTORE_TASK_LABEL, str(task_id)):
                removed.append(dest)
        except Exception as exc:
            logger.warning("Could not remove incomplete volume %s: %s", dest, exc)
            leftovers.append(dest)
    return removed, leftovers


def flag_jobs_for_attention(db, volumes, primary_job_id: int | None, reason: str) -> list[str]:
    """Pause scheduled backups and retention for jobs whose volumes are incomplete.

    The jobs are the restored record's own job plus any job whose backups
    include one of *volumes*. A backup of a half-restored volume would
    otherwise run on schedule and let retention delete the good backups.
    Returns the names of the jobs paused (already-paused ones included).
    """
    from app.models import BackupJob, BackupRecord

    wanted = set(volumes or [])
    ids: set[int] = set()
    if primary_job_id is not None:
        ids.add(primary_job_id)
    if wanted:
        rows = (
            db.query(BackupRecord.job_id, BackupRecord.volumes_backed_up)
            .filter(BackupRecord.job_id.isnot(None))
            .distinct()
            .all()
        )
        for job_id, vols in rows:
            if wanted & set(_json_list(vols)):
                ids.add(job_id)
    if not ids:
        return []
    names = []
    now = datetime.now(timezone.utc)
    for job in db.query(BackupJob).filter(BackupJob.id.in_(ids)).order_by(BackupJob.name).all():
        if not job.attention_reason:
            job.attention_reason = reason
            job.attention_since = now
        names.append(job.name)
    db.commit()
    return names


def _json_list(value) -> list[str]:
    try:
        data = json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(v) for v in data] if isinstance(data, list) else []


def _leftover_note(leftovers: list[str]) -> str:
    return (
        f" Could not remove the incomplete new volume(s) {', '.join(leftovers)}; "
        "remove them by hand."
    )


def describe_volume_map(volume_map: dict[str, str]) -> str:
    """``a -> b, c -> d``, for logs and messages about a restore to new volumes."""
    return ", ".join(f"{src} -> {dest}" for src, dest in volume_map.items())


class BackupService:
    """Manages backup and restore operations."""

    def __init__(self) -> None:
        from app.config import settings
        # Semaphore limits how many backup/restore threads run simultaneously.
        # Default is 1 (sequential).
        self._semaphore = threading.Semaphore(settings.MAX_CONCURRENT_BACKUPS)
        # Volumes of every waiting and running backup or restore, in the order
        # they were asked for (see _exclusive). None: not known.
        self._claims: dict[object, set[str] | None] = {}
        self._claims_changed = threading.Condition()
        # Tracks job IDs waiting for the semaphore (not yet running).
        self._queued: set[int] = set()
        # Job IDs whose backup holds the semaphore (worker starting or running).
        self._active: set[int] = set()
        self._queue_lock = threading.Lock()

    @property
    def queued_job_ids(self) -> frozenset[int]:
        with self._queue_lock:
            return frozenset(self._queued)

    def job_activity(self, job_id: int) -> str | None:
        """Return "running" or "queued" if this process has a backup in flight
        for the job, else None."""
        with self._queue_lock:
            if job_id in self._active:
                return "running"
            if job_id in self._queued:
                return "queued"
        return None

    def run_backup(self, job_id: int) -> bool:
        """Execute a backup for the given job. Runs in a background thread.

        Returns False, and starts nothing, if a backup of this job is already
        queued or running.
        """
        with self._queue_lock:
            if job_id in self._queued or job_id in self._active:
                return False
            self._queued.add(job_id)
        thread = threading.Thread(target=self._do_backup, args=(job_id,), daemon=True)
        try:
            thread.start()
        except Exception:
            with self._queue_lock:
                self._queued.discard(job_id)
            raise
        return True

    def restore_backup(self, backup_id: int, task_id: int | None = None) -> None:
        """Restore from a backup record. Runs in a background thread.

        *task_id* is the RestoreTask describing the target and tracking
        progress; it waits as "queued" until the concurrency slot is free.
        """
        thread = threading.Thread(
            target=self._do_restore, args=(backup_id, task_id), daemon=True
        )
        try:
            thread.start()
        except Exception as exc:
            self._fail_unfinished_restore(
                task_id, f"Could not start the restore: {exc}", worker_cleaned_up=True
            )
            raise

    # ------------------------------------------------------------------
    # Backup execution
    # ------------------------------------------------------------------

    @contextmanager
    def _exclusive(self, volumes_of):
        """Hold a concurrency slot and the volumes *volumes_of()* names.

        Waits until no run that asked earlier works on any of the same volumes.
        Runs only ever wait for earlier ones, so they cannot deadlock. This is
        kept in memory: every worker is started from this process, which holds
        the volumes until the worker is dead, and a restart clears them.
        *volumes_of* returns None if it cannot tell; that overlaps with every run.
        """
        while True:
            volumes = volumes_of()
            ticket = object()
            with self._claims_changed:
                self._claims[ticket] = volumes
                while self._overlaps_earlier(ticket):
                    self._claims_changed.wait()
            try:
                with self._semaphore:
                    # The job's containers may have changed during the wait;
                    # if they use other volumes now, queue again with those.
                    now = volumes_of()
                    if volumes is None or (now is not None and now <= volumes):
                        yield
                        return
            finally:
                with self._claims_changed:
                    del self._claims[ticket]
                    self._claims_changed.notify_all()

    def _overlaps_earlier(self, ticket: object) -> bool:
        mine = self._claims[ticket]
        for other, volumes in self._claims.items():
            if other is ticket:
                break
            if mine is None or volumes is None or mine & volumes:
                return True
        return False

    @staticmethod
    def _backup_volumes(job_id: int) -> set[str] | None:
        """The volumes a backup of *job_id* would read now, or None if unknown."""
        from app.config import settings
        from app.database import SessionLocal
        from app.models import BackupJob
        from app.services.docker_service import docker_service

        db = SessionLocal()
        try:
            job = db.get(BackupJob, job_id)
            if job is None:
                return set()
            containers = docker_service.find_containers_by_label(
                job.label_key or settings.DOCKER_LABEL_KEY, job.label_value or job.name, strict=True
            )
            return {v for c in containers for v in c["volumes"]}
        except Exception as exc:
            logger.warning("Could not look up the volumes of job %d: %s", job_id, exc)
            return None
        finally:
            db.close()

    @staticmethod
    def _restore_volumes(backup_id: int, task_id: int | None) -> set[str] | None:
        """The volumes this restore would write to, or None if unknown."""
        from app.database import SessionLocal
        from app.models import BackupRecord, RestoreTask

        db = SessionLocal()
        try:
            task = db.get(RestoreTask, task_id) if task_id is not None else None
            if task is not None and task.target == "new":
                return set(json.loads(task.volume_map or "{}").values())
            record = db.get(BackupRecord, backup_id)
            return set(_json_list(record.volumes_backed_up)) if record is not None else set()
        except Exception as exc:
            logger.warning("Could not look up the volumes of restore %s: %s", task_id, exc)
            return None
        finally:
            db.close()

    def _do_backup(self, job_id: int) -> None:
        try:
            with self._exclusive(lambda: self._backup_volumes(job_id)):
                with self._queue_lock:
                    self._queued.discard(job_id)
                    self._active.add(job_id)
                self._run_with_timeout(job_id, kind="backup")
        finally:
            with self._queue_lock:
                self._queued.discard(job_id)
                self._active.discard(job_id)

    def _do_restore(self, backup_id: int, task_id: int | None = None) -> None:
        with self._exclusive(lambda: self._restore_volumes(backup_id, task_id)):
            try:
                self._mark_task_running(task_id)
                self._run_with_timeout(backup_id, kind="restore", task_id=task_id)
            except Exception as exc:
                logger.exception("Restore of backup %d could not be run", backup_id)
                self._fail_unfinished_restore(task_id, f"Restore could not be run: {exc}")
            finally:
                # Whatever happened above, the task must not stay queued or
                # running (a no-op when it already has a result). The worker
                # has ended by now and did its own cleanup, so this only marks
                # the task: it never removes volumes or touches containers (a
                # restore that worked but could not save its result keeps its
                # new volumes).
                self._fail_unfinished_restore(
                    task_id,
                    "the restore ended without recording a result; check its volumes",
                    worker_cleaned_up=True,
                )

    @staticmethod
    def _mark_task_running(task_id: int | None) -> None:
        """Move a restore task from queued to running once it holds the slot."""
        from app.database import SessionLocal
        from app.models import RestoreTask

        if task_id is None:
            return
        db = SessionLocal()
        try:
            task = db.get(RestoreTask, task_id)
            if task is not None and task.status == "queued":
                task.status = "running"
                task.stage = "Starting"
                task.started_at = datetime.now(timezone.utc)
                db.commit()
        except Exception as exc:
            logger.warning("Could not mark restore task %s running: %s", task_id, exc)
        finally:
            db.close()

    def _run_with_timeout(self, entity_id: int, kind: str, task_id: int | None = None) -> None:
        """Run a backup or restore in a child thread, enforcing a per-job timeout.

        Resolves timeout from (in priority order):
          1. The job's own timeout_seconds field (if set)
          2. The JOB_TIMEOUT_SECONDS global default
          3. No timeout if both are 0
        """
        from app.config import settings
        from app.database import SessionLocal
        from app.models import BackupJob

        # Resolve the timeout for this specific job
        timeout: int | None = None
        record_id: int | None = None
        if kind == "backup":
            db = SessionLocal()
            try:
                job = db.get(BackupJob, entity_id)
                if job is None:
                    logger.error("Backup job %d not found", entity_id)
                    return
                job_timeout = job.timeout_seconds
                job_name = job.name
                # Create this run's record here rather than in the worker, so
                # the parent knows its id: if the worker has to be killed, the
                # record is found by id even if the job was deleted (and the
                # record detached from it) in the meantime.
                record_id = self._create_running_record(db, job).id
            finally:
                db.close()

            raw = job_timeout if job_timeout is not None else settings.JOB_TIMEOUT_SECONDS
            timeout = raw if raw > 0 else None
        else:
            # Restore: use global default only (no per-record timeout field)
            raw = settings.JOB_TIMEOUT_SECONDS
            timeout = raw if raw > 0 else None
            job_name = f"restore-{entity_id}"

        target = _run_backup_entry if kind == "backup" else _run_restore_entry
        # spawn (not fork): forking a multithreaded process — uvicorn workers,
        # APScheduler, held locks — risks deadlocks in the child. spawn gives a
        # clean interpreter that rebuilds its own DB/Docker state.
        ctx = multiprocessing.get_context("spawn")
        args = (entity_id, record_id) if kind == "backup" else (entity_id, task_id)
        worker = ctx.Process(target=target, args=args, daemon=True)
        try:
            worker.start()
        except Exception as exc:
            logger.error("%s job %s: could not start worker process: %s", kind, job_name, exc)
            if kind == "backup":
                # Never started, so it stopped nothing.
                self._mark_backup_incomplete(
                    record_id, f"Could not start worker process: {exc}", restart_containers=False
                )
            else:
                self._fail_unfinished_restore(
                    task_id, f"Could not start worker process: {exc}", worker_cleaned_up=True
                )
            return
        worker.join(timeout)

        if worker.is_alive():
            # Exceeded its timeout. Because this is a separate process it can be
            # forcibly killed, so the concurrency slot is only released once the
            # worker is truly dead — no orphan can still be mutating containers.
            logger.error(
                "%s job %s timed out after %ds; terminating worker process",
                kind, job_name, timeout,
            )
            worker.terminate()
            worker.join(10)
            if worker.is_alive():
                worker.kill()
                worker.join()
            if kind == "backup":
                self._mark_backup_incomplete(record_id, f"Job timed out after {timeout}s")
            else:
                self._fail_unfinished_restore(task_id, f"Job timed out after {timeout}s")
        elif worker.exitcode not in (0, None):
            # Worker died abnormally (crash/OOM/kill) without recording a result.
            logger.error(
                "%s job %s worker exited abnormally (code %s)",
                kind, job_name, worker.exitcode,
            )
            if kind == "backup":
                self._mark_backup_incomplete(
                    record_id, f"Worker process exited abnormally (code {worker.exitcode})"
                )
            else:
                self._fail_unfinished_restore(
                    task_id, f"Worker process exited abnormally (code {worker.exitcode})"
                )
        elif kind == "backup":
            # Exited normally; a worker that did its job has already moved the
            # record out of 'running'. If it has not (for whatever reason), do
            # not leave a phantom running record that blocks deleting the job.
            self._mark_backup_incomplete(
                record_id, "Worker ended without recording a result", restart_containers=False
            )
        else:
            self._fail_unfinished_restore(
                task_id, "Worker ended without recording a result", worker_cleaned_up=True
            )

    @staticmethod
    def _create_running_record(db, job):
        """Insert and return the 'running' record for a new backup of *job*."""
        from app.config import settings
        from app.models import BackupRecord

        record = BackupRecord(
            job_id=job.id,
            job_name=job.name,
            storage_id=job.storage_id,
            # The effective label, so a restore after the job is deleted still
            # stops the right containers.
            label_key=job.label_key or settings.DOCKER_LABEL_KEY,
            label_value=job.label_value or job.name,
            status="running",
            started_at=datetime.now(timezone.utc),
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        return record

    def _mark_backup_incomplete(
        self, record_id: int | None, message: str, restart_containers: bool = True
    ) -> None:
        """Mark this run's record failed when its worker did not finish.

        The record is looked up by its own id, not by job, so it is still found
        if the job was deleted while the worker ran. restart_containers=False
        when the worker exited on its own: its finally block already restarted
        what it stopped, and restarting by recorded name could start containers
        the user has stopped since.
        """
        from app.database import SessionLocal
        from app.models import BackupRecord
        from app.services.notification_service import notification_service

        if record_id is None:
            return
        db = SessionLocal()
        try:
            record = db.get(BackupRecord, record_id)
            if record is not None and record.status == "running":
                names = self._containers_left_stopped(record)
                record.volumes_backed_up = None
                record.status = "error"
                record.error_message = message
                record.completed_at = datetime.now(timezone.utc)
                db.commit()
                job_name = record.display_job_name or f"record-{record_id}"
                if restart_containers:
                    self._restart_recorded_containers(names, job_name)
                notification_service.notify_event("failure", job_name, message)
        except Exception as exc:
            logger.error("Failed to mark incomplete job: %s", exc)
        finally:
            db.close()

    @staticmethod
    def _containers_left_stopped(record) -> list[str]:
        """Containers a backup that never finished may have left stopped.

        None once its volume list is saved: the worker has started them again
        by then, so one found stopped was stopped by the user.
        """
        return _json_list(record.containers_stopped) if record.volumes_backed_up is None else []

    @staticmethod
    def _restart_recorded_containers(names: list[str], job_name: str) -> None:
        """Start the containers a killed worker had stopped.

        The worker runs in a separate process so it can be forcibly terminated
        on timeout — which also means its own cleanup never runs. The containers
        it stopped are recorded before stopping precisely so the parent can
        bring them back here.
        """
        from app.services.docker_service import docker_service

        if not names:
            return
        try:
            by_name = {c["name"]: c["id"] for c in docker_service.list_containers(all=True)}
            ids = [by_name[n] for n in names if n in by_name]
            started = docker_service.start_containers(ids)
            logger.info(
                "Restarted %d container(s) left stopped by terminated job '%s'",
                len(started), job_name,
            )
        except Exception as exc:
            logger.error(
                "Could not restart containers for terminated job '%s': %s", job_name, exc
            )

    def _run_backup(self, job_id: int, record_id: int | None = None) -> None:
        from app.database import SessionLocal
        from app.models import BackupJob, BackupRecord
        from app.services.docker_service import docker_service
        from app.services.storage_service import storage_service
        from app.services.notification_service import notification_service
        from app.config import settings

        db = SessionLocal()
        start_time = time.time()
        record = None
        stopped: list[str] = []
        archive_path: Path | None = None

        try:
            job = db.get(BackupJob, job_id)
            if record_id is not None:
                # Created by the parent process (see _run_with_timeout).
                record = db.get(BackupRecord, record_id)
            if not job:
                logger.error("Backup job %d not found", job_id)
                if record is not None and record.status == "running":
                    record.status = "error"
                    record.error_message = "Job was deleted before the backup started"
                    record.completed_at = datetime.now(timezone.utc)
                    db.commit()
                return

            if record is None:
                record = self._create_running_record(db, job)

            self._log(db, "info", job.name, f"Backup job '{job.name}' started")

            # 1. Find matching containers
            label_key = job.label_key or settings.DOCKER_LABEL_KEY
            label_value = job.label_value or job.name
            containers = docker_service.find_containers_by_label(label_key, label_value)
            container_ids = [c["id"] for c in containers]

            if not containers:
                raise RuntimeError(
                    f"No containers matched label '{label_key}={label_value}'. "
                    "Ensure your containers have the correct label set."
                )

            # 2. Collect volumes from those containers
            all_volumes: list[dict[str, str]] = []
            volume_names_set: set[str] = set()
            for cid in container_ids:
                vols = docker_service.get_container_volumes(cid)
                for v in vols:
                    if v["name"] not in volume_names_set:
                        all_volumes.append(v)
                        volume_names_set.add(v["name"])

            if not all_volumes:
                raise RuntimeError(
                    f"No volumes found on containers matched by '{label_key}={label_value}'. "
                    "Ensure the containers have named volumes attached."
                )

            # Before anything is stopped: an unsafe job name is refused here.
            archive_file = archive_name(job.name, datetime.now(timezone.utc))

            # 3. Stop containers
            running = [c for c in containers if c["status"] == "running"]
            running_ids = [c["id"] for c in running]
            # Record which containers we are about to stop *before* stopping
            # them, so a crash mid-backup leaves a trail for startup recovery.
            # Only running ones: recovery starts whatever is named here, and a
            # container the user had stopped must stay stopped.
            record.containers_stopped = json.dumps([c["name"] for c in running])
            db.commit()

            stopped = docker_service.stop_containers(running_ids)
            stopped_names = [c["name"] for c in containers if c["id"] in set(stopped)]
            record.containers_stopped = json.dumps(stopped_names)
            self._log(
                db, "info", job.name,
                f"Stopped {len(stopped)} container(s): {', '.join(stopped_names)}"
            )

            # 4. Export volumes via helper containers
            temp_dir = settings.BACKUP_TEMP_DIR
            temp_dir.mkdir(parents=True, exist_ok=True)
            archive_path = temp_dir / archive_file

            import tempfile
            from app.services.tar_utils import append_volume
            exported_volumes: list[str] = []
            failed_volumes: list[str] = []
            failure_reasons: list[str] = []
            # Stage under BACKUP_TEMP_DIR, not /tmp: every volume's export goes
            # here and would otherwise fill the container's writable layer
            # instead of the volume provisioned for it.
            with tempfile.TemporaryDirectory(prefix="bb_", dir=str(temp_dir)) as work_dir:
                exports: dict[str, str] = {}
                for vol in all_volumes:
                    try:
                        exported = docker_service.export_volume(
                            vol["name"], work_dir, owner=f"backup-{record.id}"
                        )
                        reason = None if exported else "Docker is not available"
                    except Exception as exc:
                        exported, reason = None, str(exc)
                    if exported:
                        exports[vol["name"]] = exported
                        exported_volumes.append(vol["name"])
                        logger.info("Exported volume %s to staging dir", vol["name"])
                    else:
                        failed_volumes.append(vol["name"])
                        failure_reasons.append(f"{vol['name']} ({reason})")
                        self._log(
                            db, "warning", job.name,
                            f"Could not export volume {vol['name']}", reason,
                        )

                # The data is staged, so the application can run again while the
                # archive is built and uploaded. Saving the volume list (in the
                # same commit as the log entry) tells recovery after a kill that
                # this was done: see _containers_left_stopped.
                docker_service.start_containers(stopped)
                stopped = []
                record.volumes_backed_up = json.dumps(exported_volumes)
                self._log(
                    db, "info", job.name,
                    f"Restarted {len(stopped_names)} container(s)"
                )

                if not exported_volumes:
                    raise RuntimeError(
                        "No volumes could be exported "
                        f"({len(failed_volumes)} failed) — refusing to record an empty backup"
                    )

                # 5. Create the archive
                with tarfile.open(
                    str(archive_path), "w:gz", compresslevel=_compress_level(db)
                ) as tar:
                    for vol_name in exported_volumes:
                        append_volume(tar, exports[vol_name], vol_name)
                        # Free the staged copy as soon as it is in the archive.
                        os.unlink(exports[vol_name])
                        logger.info("Added volume %s to archive", vol_name)

            archive_size = archive_path.stat().st_size if archive_path.exists() else 0

            # 6. Upload to storage
            storage = job.storage
            storage_config = json.loads(storage.config_json or "{}")
            remote_path = storage_service.upload(
                storage.type, storage_config, str(archive_path), archive_file
            )

            # 6b. Verify the uploaded object exists and matches the local size.
            # Without this a truncated transfer is still recorded as success.
            unverified: str | None = None
            if _verify_backups_enabled(db):
                unverified = self._verify_upload(
                    db, job.name, storage.type, storage_config,
                    remote_path, archive_size,
                )

            # 7. Update record
            duration = time.time() - start_time
            # A backup missing some of its volumes is not a clean success.
            record.status = "warning" if failed_volumes else "success"
            record.size_bytes = archive_size
            record.duration_seconds = round(duration, 2)
            # The temp archive is always removed in the finally block, so
            # file_path records where the archive actually lives (localfs moves
            # it to its final location; other backends leave nothing local).
            record.file_path = remote_path if storage.type == "localfs" else None
            record.storage_path = remote_path
            record.completed_at = datetime.now(timezone.utc)
            record.volumes_backed_up = json.dumps(exported_volumes)
            # An unverified upload stays a "success": the archive is probably
            # fine, and a "warning" backup could not be restored.
            problems = []
            if failed_volumes:
                problems.append(f"Volumes not backed up: {'; '.join(failure_reasons)}")
            if unverified:
                problems.append(f"Not verified: {unverified}")
            if problems:
                record.error_message = " | ".join(problems)
            db.commit()

            size_str = self._format_size(archive_size)
            dur_str = f"{duration:.0f}s"
            if failed_volumes:
                self._log(
                    db, "warning", job.name,
                    f"Backup completed with {len(failed_volumes)} volume(s) missing",
                    f"Size: {size_str} | Duration: {dur_str} | Storage: {storage.name} | "
                    f"Failed: {'; '.join(failure_reasons)}"
                )
                notification_service.notify_event(
                    "failure", job.name,
                    f"Backup incomplete — could not export: {', '.join(failed_volumes)}",
                )
            else:
                self._log(
                    db, "success", job.name,
                    "Backup completed, but not verified" if unverified
                    else "Backup completed successfully",
                    f"Size: {size_str} | Duration: {dur_str} | Storage: {storage.name}"
                )
                # 8. Notify
                note = f" (not verified: {unverified})" if unverified else ""
                notification_service.notify_event(
                    "success", job.name, f"Backup completed: {size_str}{note}"
                )

            # 9. Apply retention policy if one is linked to this job
            if job.retention_id:
                try:
                    from app.services.rotation_service import rotation_service
                    rotation_service.apply_policy(job.retention_id)
                    self._log(db, "info", job.name, "Retention policy applied after backup")
                except Exception as ret_exc:
                    logger.warning("Retention cleanup failed after backup: %s", ret_exc)
                    self._log(db, "warning", job.name, f"Retention cleanup failed: {ret_exc}")

        except Exception as exc:
            logger.exception("Backup job %d failed", job_id)
            # The failure may itself have been a DB error, which leaves the
            # session unusable — roll back before touching it again, otherwise
            # every statement below raises PendingRollbackError and the error
            # record is never written at all.
            try:
                db.rollback()
            except Exception as rb_exc:
                logger.warning("Rollback after backup failure failed: %s", rb_exc)

            job_name = "unknown"
            try:
                # The parent-created record may not have been loaded yet if the
                # failure came first; find it by id so it is still marked.
                rid = record.id if record is not None else record_id
                if rid is not None:
                    record = db.get(BackupRecord, rid)
                j = db.get(BackupJob, job_id)
                if j:
                    job_name = j.name
            except Exception:
                logger.debug("Could not resolve job name for job %d", job_id, exc_info=True)

            try:
                if record is not None:
                    record.volumes_backed_up = None
                    record.status = "error"
                    record.error_message = str(exc)
                    record.completed_at = datetime.now(timezone.utc)
                    record.duration_seconds = round(time.time() - start_time, 2)
                    db.commit()
            except Exception as db_exc:
                logger.error("Could not write error record for job %d: %s", job_id, db_exc)

            # Logging and notifying must not be able to suppress the restart
            # of the user's containers in the finally block below.
            try:
                self._log(db, "error", job_name, f"Backup failed: {exc}")
            except Exception as log_exc:
                logger.error("Could not write failure log entry: %s", log_exc)
            try:
                notification_service.notify_event("failure", job_name, str(exc))
            except Exception as notify_exc:
                logger.error("Failure notification failed: %s", notify_exc)

        finally:
            # Restarting the user's containers is the one thing that must always
            # happen — a failure anywhere above must not leave them stopped.
            if stopped:
                try:
                    docker_service.start_containers(stopped)
                    logger.info("Restarted %d container(s) after backup failure", len(stopped))
                except Exception as restart_exc:
                    logger.error("Failed to restart containers after backup: %s", restart_exc)

            # Never leave the archive behind: a failed upload otherwise leaks a
            # full-size file every run until the temp volume is full.
            if archive_path is not None:
                try:
                    Path(archive_path).unlink(missing_ok=True)
                except Exception as cleanup_exc:
                    logger.warning("Could not remove temp archive %s: %s", archive_path, cleanup_exc)

            db.close()

    def _verify_upload(
        self, db, job_name: str, storage_type: str, storage_config: dict,
        remote_path: str, expected_size: int,
    ) -> str | None:
        """Confirm the uploaded object exists and matches the local archive size.

        Raises RuntimeError if it is missing or has another size, so the record
        is not written as success. Returns None when verified, or the reason
        when the size could not be read.
        """
        from app.services.storage_service import storage_service

        remote_size = None
        reason = "the storage backend does not report file sizes"
        started = time.monotonic()
        for delay in (*VERIFY_RETRY_DELAYS, None):
            try:
                remote_size = storage_service.remote_size(storage_type, storage_config, remote_path)
                break
            except Exception as exc:
                logger.warning("Could not check uploaded archive %s: %s", remote_path, exc)
                if delay is not None and time.monotonic() - started < VERIFY_RETRY_SECONDS:
                    time.sleep(delay)
                    continue
                if isinstance(exc, FileNotFoundError):
                    raise RuntimeError(
                        f"Upload verification failed: no archive found at {remote_path}"
                    ) from exc
                reason = f"could not read the uploaded archive's size: {exc}"
                break
        if remote_size is None:
            self._log(db, "warning", job_name, f"Backup not verified: {reason}")
            return reason
        if remote_size != expected_size:
            raise RuntimeError(
                f"Upload verification failed: remote object is {remote_size} bytes, "
                f"expected {expected_size}"
            )
        self._log(
            db, "info", job_name,
            f"Upload verified: {self._format_size(remote_size)} on remote",
        )
        return None

    # ------------------------------------------------------------------
    # Restore execution
    # ------------------------------------------------------------------

    def _run_restore(self, backup_id: int, task_id: int | None = None) -> None:
        """Restore *backup_id*, as described by RestoreTask *task_id*.

        Without a task (older callers) this is a restore to the original
        volumes. With one, the task says the target and is kept current, so the
        job queue shows its stage and final result.

        Target "original" stops the containers using the volumes, overwrites
        the volumes and, only if every volume was restored, restarts the
        containers. If it fails after a volume may have been written, the
        containers stay stopped (starting them on half-written volumes can do
        more damage), the task names them and the incomplete volumes, and the
        affected jobs are paused until the user confirms the fix. If it fails
        before any volume was written, the data is intact and the containers
        are restarted.

        Target "new" creates the new volumes named in the task's volume_map and
        imports into those only: no container is stopped and no existing volume
        is touched.
        """
        from app.database import SessionLocal
        from app.models import BackupRecord, RestoreTask
        from app.services.docker_service import docker_service
        from app.services.storage_service import storage_service
        from app.services.notification_service import notification_service
        from app.config import settings

        db = SessionLocal()
        stopped: list[str] = []
        stopped_names: list[str] = []
        local_archive: Path | None = None
        job_name = "System"
        task = None
        record = None
        new_target = False
        volume_map: dict[str, str] = {}
        created_volumes: list[str] = []
        target_desc = ""
        owner = f"restore-{task_id}" if task_id is not None else f"restore-backup-{backup_id}"
        # Volumes about to be written (set before the first import) and those
        # fully restored. touched - done may be half-written.
        progress: dict = {"touched": [], "done": set()}
        # Set once the restore has done its work, before the result is saved:
        # (status, message). If saving fails, the result is retried and
        # nothing is undone (new volumes kept, containers restarted).
        final: tuple[str, str] | None = None
        leave_stopped = False  # original target: keep containers down

        try:
            if task_id is not None:
                task = db.get(RestoreTask, task_id)
                if task is not None:
                    new_target = task.target == "new"
                    if new_target:
                        volume_map = json.loads(task.volume_map or "{}")
                    self._set_task(
                        db, task, status="running", stage="Starting",
                        started_at=task.started_at or datetime.now(timezone.utc),
                    )

            record = db.get(BackupRecord, backup_id)
            if not record:
                logger.error("Backup record %d not found", backup_id)
                if task is not None:
                    self._set_task(
                        db, task, status="error", stage=None,
                        message=f"Backup record #{backup_id} not found",
                        completed_at=datetime.now(timezone.utc),
                    )
                return

            # The job may have been deleted since; its records are kept, with
            # the job's name, label and storage stored on the record itself.
            job_name = record.display_job_name or "unknown"
            if task is not None and not task.job_name:
                self._set_task(db, task, job_name=job_name)

            if new_target:
                if task_id is None:
                    raise RuntimeError("A restore to new volumes needs a restore task")
                if not volume_map:
                    raise RuntimeError("No new volume names were given for this restore")
                target_desc = describe_volume_map(volume_map)
                self._log(
                    db, "info", job_name,
                    f"Restore started from backup #{backup_id} into new volume(s): {target_desc}",
                )
                label = None
            else:
                label = restore_label(record)
                if label is None:
                    raise RuntimeError(RESTORE_NO_LABEL_MESSAGE)
                # Only volumes this record actually backed up are restored.
                # Without a list, a crafted, corrupt or mismatched archive
                # could name any volume on the host and import_volume would
                # wipe it, so a record without one is refused here.
                expected = set(_json_list(record.volumes_backed_up))
                if not expected:
                    raise RuntimeError(RESTORE_NO_VOLUMES_MESSAGE)
                self._log(db, "info", job_name, f"Restore started from backup #{backup_id}")

            # 1. Download archive from storage
            self._set_stage(db, task, "Fetching archive from storage")
            temp_dir = settings.BACKUP_TEMP_DIR
            temp_dir.mkdir(parents=True, exist_ok=True)
            suffix = f"_{task_id}" if task_id is not None else ""
            local_archive = temp_dir / f"restore_{backup_id}{suffix}.tar.gz"

            if record.storage_path:
                # Only the record's own storage: the job's current one is not
                # where this archive was written.
                storage = record.storage
                if storage is None:
                    raise RuntimeError(STORAGE_GONE_MESSAGE)
                storage_config = json.loads(storage.config_json or "{}")
                storage_service.download(
                    storage.type, storage_config, record.storage_path, str(local_archive)
                )
            elif record.file_path and os.path.exists(record.file_path):
                shutil.copy2(record.file_path, str(local_archive))
            else:
                raise FileNotFoundError("No backup archive found for restore")

            if new_target:
                # Containers using the original volumes are left alone.
                def _prepare_new_volumes() -> None:
                    # Checked again here, under the concurrency slot, in case a
                    # volume of that name appeared since the request.
                    for dest in volume_map.values():
                        if docker_service.volume_exists(dest):
                            raise RuntimeError(
                                f"A volume named {dest} already exists; it was not "
                                "touched and nothing was restored"
                            )
                    for dest in volume_map.values():
                        labels = docker_service.create_volume(
                            dest,
                            labels={
                                "dvbm.restored-from-backup": str(backup_id),
                                RESTORE_TASK_LABEL: str(task_id),
                            },
                        )
                        # The existence check and the create are not atomic:
                        # if a volume of this name appeared in between, Docker
                        # hands back that one. Only a volume carrying this
                        # task's label is ours to write to (or remove).
                        if labels.get(RESTORE_TASK_LABEL) != str(task_id):
                            raise RuntimeError(
                                f"A volume named {dest} appeared while the restore was "
                                "creating it; it was not touched"
                            )
                        created_volumes.append(dest)

                failed = self._import_archive(
                    db, task, job_name, local_archive,
                    wanted=set(volume_map),
                    recorded=set(_json_list(record.volumes_backed_up)),
                    dest_for=volume_map.__getitem__,
                    unexpected_message="Not restoring volume(s) not selected for this restore",
                    before_import=_prepare_new_volumes,
                    owner=owner,
                    progress=progress,
                )
                failed_dests = [volume_map[v] for v in failed]
                # A new volume whose import failed is incomplete. Removed only
                # through its task label, after any helper still holding it.
                _removed, leftovers = remove_new_volumes(failed_dests, task_id)
                for dest in failed_dests:
                    created_volumes.remove(dest)

                if failed:
                    msg = (
                        "Restore partially failed: could not import into new volume(s): "
                        + ", ".join(failed_dests)
                        + ". Restored: "
                        + (describe_volume_map({k: v for k, v in volume_map.items() if k not in failed}) or "none")
                        + "."
                    )
                    if leftovers:
                        msg += _leftover_note(leftovers)
                    # What was restored is complete and kept.
                    final = ("warning", msg)
                    self._finish_task(db, task, "warning", msg)
                    self._log(db, "warning", job_name, msg)
                    notification_service.notify_event("failure", job_name, msg)
                else:
                    msg = f"Restore completed from backup #{backup_id} into new volume(s): {target_desc}"
                    final = ("success", msg)
                    self._finish_task(db, task, "success", msg)
                    self._log(db, "success", job_name, msg)
                    notification_service.notify_event("success", job_name, msg)
                return

            # 2. Stop containers, once the archive has been checked: a bad or
            # incomplete one is refused while the application still runs.
            def _stop_containers() -> None:
                nonlocal stopped, stopped_names
                self._set_stage(db, task, "Stopping containers")
                label_key, label_value = label
                # Every lookup is strict: a Docker error must abort the restore
                # here, before anything is stopped or written, rather than read
                # as "no containers" and overwrite a volume still in use.
                try:
                    containers = docker_service.find_containers_by_label(
                        label_key, label_value, strict=True
                    )
                    running = {c["id"]: c["name"] for c in containers if c["status"] == "running"}
                    # Also the containers this backup stopped, by name: they used these
                    # volumes then, and still may if their label has changed since.
                    try:
                        recorded_names = set(json.loads(record.containers_stopped or "[]"))
                    except (json.JSONDecodeError, TypeError):
                        recorded_names = set()
                    if recorded_names:
                        # all=False: only running containers, and not served from the
                        # list cache, so the status is current.
                        for c in docker_service.list_containers(all=False, strict=True):
                            if c["name"] in recorded_names and c["id"] not in running:
                                running[c["id"]] = c["name"]
                    # And any running container that mounts a volume about to be
                    # overwritten, labelled or not.
                    for vol in sorted(expected):
                        for c in docker_service.running_containers_using_volume(vol):
                            if c["id"] not in running:
                                running[c["id"]] = c["name"]
                except Exception as exc:
                    raise RuntimeError(
                        "Could not check which containers use the volumes, so nothing "
                        f"was stopped or restored: {exc}"
                    ) from exc
                # Recorded before stopping (and required: it raises rather than
                # stop anything unrecorded), so a killed worker's containers are
                # known to the parent and at startup.
                stopped_names = sorted(running.values())
                self._set_task(db, task, containers_stopped=json.dumps(stopped_names))
                stopped = docker_service.stop_containers(list(running))

            # 3. Split the archive per volume and import via helper containers,
            # scoped to the record's volume list (checked non-empty above).
            failed_volumes = self._import_archive(
                db, task, job_name, local_archive,
                wanted=expected,
                recorded=expected,
                dest_for=lambda v: v,
                unexpected_message="Skipping volume(s) not listed in this backup record",
                before_import=_stop_containers,
                owner=owner,
                progress=progress,
            )

            if failed_volumes:
                # A failed import may have cleared its volume first.
                leave_stopped = True
                msg = self._incomplete_original_restore(
                    db, record, task, job_name, owner, stopped_names, progress,
                    "Restore partially failed: could not import volume(s): "
                    + ", ".join(failed_volumes) + ".",
                )
                self._finish_task(db, task, "error", msg)
                self._log(db, "error", job_name, msg)
                notification_service.notify_event("failure", job_name, msg)
            else:
                final = ("success", f"Restore completed from backup #{backup_id}")
                self._finish_task(db, task, "success", f"Restore completed from backup #{backup_id}")
                self._log(db, "success", job_name, f"Restore completed from backup #{backup_id}")
                notification_service.notify_event("success", job_name, f"Restore completed from backup #{backup_id}")

        except Exception as exc:
            logger.exception("Restore from backup %d failed", backup_id)
            try:
                db.rollback()
            except Exception as rb_exc:
                logger.warning("Rollback after restore failure failed: %s", rb_exc)

            if final is not None:
                # The work is done; only saving the result failed. Nothing is
                # undone (new volumes are kept, containers restart).
                self._retry_final(db, task, job_name, backup_id, final, exc)
            else:
                leftovers: list[str] = []
                if created_volumes:
                    # New volumes from a failed restore are incomplete or
                    # unverified. Removed only through this task's label.
                    _removed, leftovers = remove_new_volumes(created_volumes, task_id)
                if new_target and target_desc:
                    msg = f"Restore into new volume(s) {target_desc} failed: {exc}."
                    if leftovers:
                        msg += _leftover_note(leftovers)
                elif progress["touched"]:
                    leave_stopped = True
                    try:
                        msg = self._incomplete_original_restore(
                            db, record, task, job_name, owner, stopped_names, progress,
                            f"Restore failed: {exc}.",
                        )
                    except Exception as inner:
                        logger.error("Could not describe the incomplete restore: %s", inner)
                        msg = (
                            f"Restore failed: {exc}. Volumes may be incomplete; "
                            f"containers left stopped: {', '.join(stopped_names) or 'none'}."
                        )
                else:
                    msg = f"Restore failed: {exc}."
                    if stopped:
                        msg += (
                            " No volume had been written to, so the data is unchanged "
                            "and the containers were restarted."
                        )
                try:
                    self._finish_task(db, task, "error", msg)
                except Exception as task_exc:
                    logger.error("Could not record restore failure on its task: %s", task_exc)
                try:
                    self._log(db, "error", job_name, msg)
                except Exception as log_exc:
                    logger.error("Could not write restore failure log: %s", log_exc)
                try:
                    notification_service.notify_event("failure", job_name, msg)
                except Exception as notify_exc:
                    logger.error("Restore failure notification failed: %s", notify_exc)
        finally:
            # Containers come back up only when no volume is left half-written.
            if stopped and not leave_stopped:
                # First any helper a timed-out import call left behind, so the
                # application does not start while one still writes its volume.
                try:
                    docker_service.remove_helpers_using(progress["touched"], owner)
                except Exception as helper_exc:
                    logger.error("Could not remove leftover helpers: %s", helper_exc)
                try:
                    docker_service.start_containers(stopped)
                    logger.info("Restarted %d container(s) after restore", len(stopped))
                except Exception as restart_exc:
                    logger.error("Failed to restart containers after restore: %s", restart_exc)

            if local_archive is not None:
                try:
                    Path(local_archive).unlink(missing_ok=True)
                except Exception as cleanup_exc:
                    logger.warning("Could not remove restore archive: %s", cleanup_exc)

            db.close()

    def _incomplete_original_restore(
        self, db, record, task, job_name: str, owner: str, stopped_names: list[str],
        progress: dict, lead: str,
    ) -> str:
        """Handle a restore to the original volumes that stopped after writing.

        Removes this restore's orphaned helpers, pauses the affected jobs and
        returns the message naming the containers left stopped and the volumes
        that may be incomplete.
        """
        from app.services.docker_service import docker_service

        incomplete = [v for v in progress["touched"] if v not in progress["done"]]
        docker_service.remove_helpers_using(incomplete, owner)
        message = lead
        if incomplete:
            message += f" Volume(s) {', '.join(incomplete)} may be incomplete."
        if stopped_names:
            message += (
                f" Containers left stopped: {', '.join(stopped_names)}. Restore again, "
                "or start them by hand once the data has been checked."
            )
        paused = flag_jobs_for_attention(
            db, incomplete, record.job_id if record is not None else None,
            f"A restore from backup #{record.id if record is not None else '?'} left "
            f"volume(s) {', '.join(incomplete)} incomplete.",
        )
        if paused:
            message += (
                f" Scheduled backups and retention are paused for job(s) {', '.join(paused)} "
                "until they are marked as fixed."
            )
        return message

    def _retry_final(self, db, task, job_name, backup_id, final, exc) -> None:
        from app.services.notification_service import notification_service

        status, msg = final
        try:
            self._finish_task(db, task, status, msg)
            self._log(db, status, job_name, msg)
            notification_service.notify_event(
                "success" if status == "success" else "failure", job_name, msg
            )
        except Exception as again:
            logger.error(
                "Restore of backup %d finished (%s) but its result could not be saved: %s / %s",
                backup_id, status, exc, again,
            )

    def _import_archive(
        self, db, task, job_name: str, local_archive: Path, *,
        wanted: set[str], recorded: set[str], dest_for, unexpected_message: str, before_import=None,
        owner: str | None = None, progress: dict | None = None,
    ) -> list[str]:
        """Split *local_archive* per volume and import each into ``dest_for(volume)``.

        The whole archive is checked before any volume is touched, and refused
        if one of *wanted* is not in it (*recorded*: the volumes the record
        lists as saved). Then *before_import* (if given) runs.
        The volumes about to be written are saved on the task (and in
        *progress*) before the first import; a failure to save that aborts
        before anything is written. Returns the archive volume names whose
        import failed.
        """
        import tempfile

        from app.config import settings
        from app.services.docker_service import docker_service
        from app.services.tar_utils import split_archive

        progress = progress if progress is not None else {"touched": [], "done": set()}
        self._set_stage(db, task, "Checking archive")
        with tempfile.TemporaryDirectory(
            prefix="bb_restore_", dir=str(settings.BACKUP_TEMP_DIR)
        ) as work_dir:
            # Checks the whole archive before any volume is touched.
            split = split_archive(str(local_archive), work_dir, wanted)

            if split.unexpected:
                self._log(
                    db, "warning", job_name,
                    f"{unexpected_message}: {', '.join(split.unexpected)}",
                )
            if split.skipped:
                self._log(
                    db, "warning", job_name,
                    f"Skipped {len(split.skipped)} device node(s) or unsupported entries in the archive",
                    ", ".join(split.skipped[:20]),
                )

            if not split.volumes:
                raise RuntimeError("Archive contains no volumes matching this backup record")

            # A volume with no entry at all must not pass as restored. Archives
            # normally hold every volume's top directory, even of an empty
            # volume, so there it was never saved. Podman's export leaves that
            # directory out for every volume: in an archive without a single
            # one, a volume the record lists as saved was empty.
            missing = sorted(wanted - split.volumes.keys())
            if missing and not split.roots and recorded.issuperset(missing):
                for vol_name in missing:
                    split.volumes[vol_name] = os.path.join(work_dir, f"{vol_name}.tar")
                    tarfile.open(split.volumes[vol_name], "w").close()
            elif missing:
                raise RuntimeError(
                    f"The archive does not contain volume(s): {', '.join(missing)}. "
                    f"What it does contain ({', '.join(sorted(split.volumes))}) can be "
                    "restored into new volumes"
                )

            if before_import is not None:
                before_import()

            touched = [dest_for(v) for v in split.volumes]
            self._set_task(db, task, volumes_touched=json.dumps(touched))
            progress["touched"] = touched

            failed: list[str] = []
            total = len(split.volumes)
            for i, (vol_name, vol_tar) in enumerate(split.volumes.items(), 1):
                dest = dest_for(vol_name)
                self._set_stage(db, task, f"Importing volume {dest} ({i}/{total})")
                ok = docker_service.import_volume(
                    dest, vol_tar, split.roots.get(vol_name), owner=owner
                )
                if ok:
                    progress["done"].add(dest)
                    logger.info("Restored volume %s into %s", vol_name, dest)
                else:
                    logger.warning("Failed to restore volume %s into %s", vol_name, dest)
                    failed.append(vol_name)
            return failed

    # ------------------------------------------------------------------
    # Restore task bookkeeping
    # ------------------------------------------------------------------

    @staticmethod
    def _set_stage(db, task, stage: str) -> None:
        """Best-effort progress note: a busy database must never abort a restore."""
        if task is None:
            return
        try:
            task.stage = stage
            db.commit()
        except Exception as exc:
            logger.warning("Could not save restore stage %r: %s", stage, exc)
            try:
                db.rollback()
            except Exception:
                pass

    @staticmethod
    def _set_task(db, task, **fields) -> None:
        """Update and commit fields on a RestoreTask (no-op without one)."""
        if task is None:
            return
        for key, value in fields.items():
            setattr(task, key, value)
        db.commit()

    def _finish_task(self, db, task, status: str, message: str) -> None:
        self._set_task(
            db, task, status=status, stage=None, message=message,
            completed_at=datetime.now(timezone.utc),
        )

    def _fail_unfinished_restore(
        self, task_id: int | None, reason: str, worker_cleaned_up: bool = False
    ) -> None:
        """Fail a restore task that is still queued or running.

        Used when the worker was killed (timeout), died, never started, or the
        application restarted under it. Its own cleanup did not run, so:

        - Restore to the original volumes, after a volume may have been
          written: the containers it stopped stay stopped (the volumes may be
          half-written, and starting an application on them can do more
          damage). This restore's orphaned helpers are removed first (one may
          still be clearing a volume); the message names the containers and the
          volumes that may be incomplete, and the affected jobs are paused.
        - Restore to the original volumes before any volume was written: the
          data is intact, so the containers it stopped are started again.
        - Restore to new volumes: the new volumes this task created (by label)
          are removed, after their orphaned helpers; any that cannot be are
          named in the message.

        *worker_cleaned_up* is True when nothing ran, or the worker exited on
        its own (its own error handling already did the cleanup); then only
        the task is marked, and nothing is removed or restarted. A no-op if
        the task already has a result.
        """
        from app.database import SessionLocal
        from app.models import BackupRecord, LogEntry, RestoreTask
        from app.services.docker_service import docker_service
        from app.services.notification_service import notification_service

        if task_id is None:
            return
        db = SessionLocal()
        try:
            task = db.get(RestoreTask, task_id)
            if task is None or task.status not in ("queued", "running"):
                return
            job_name = task.job_name or f"restore-{task_id}"
            owner = f"restore-{task_id}"
            message = f"Restore failed: {reason}."
            if not worker_cleaned_up:
                touched = _json_list(task.volumes_touched)
                if task.target == "new":
                    try:
                        vmap = json.loads(task.volume_map or "{}")
                    except (json.JSONDecodeError, TypeError):
                        vmap = {}
                    removed, leftovers = remove_new_volumes(list(vmap.values()), task_id)
                    if removed:
                        message += f" Removed the incomplete new volume(s) {', '.join(removed)}."
                    if leftovers:
                        message += _leftover_note(leftovers)
                elif touched:
                    docker_service.remove_helpers_using(touched, owner)
                    message += f" Volume(s) {', '.join(touched)} may be incomplete."
                    recorded = _json_list(task.containers_stopped)
                    running = {c["name"] for c in docker_service.list_containers(all=False)}
                    left_stopped = [n for n in recorded if n not in running]
                    if left_stopped:
                        message += (
                            f" Containers left stopped: {', '.join(left_stopped)}. Restore "
                            "again, or start them by hand once the data has been checked."
                        )
                    record = db.get(BackupRecord, task.backup_id) if task.backup_id else None
                    paused = flag_jobs_for_attention(
                        db, touched, record.job_id if record is not None else None,
                        f"A restore from backup #{task.backup_id} left volume(s) "
                        f"{', '.join(touched)} incomplete.",
                    )
                    if paused:
                        message += (
                            " Scheduled backups and retention are paused for job(s) "
                            f"{', '.join(paused)} until they are marked as fixed."
                        )
                elif names := _json_list(task.containers_stopped):
                    # Nothing was written: the data is intact, so the
                    # application can come back.
                    self._restart_recorded_containers(names, job_name)
                    message += (
                        " No volume had been written to, so the data is unchanged and "
                        "the stopped containers were started again."
                    )
            self._finish_task(db, task, "error", message)
            db.add(LogEntry(level="error", job_name=job_name, message=message))
            db.commit()
            notification_service.notify_event("failure", job_name, message)
        except Exception as exc:
            logger.error("Failed to mark unfinished restore %s: %s", task_id, exc)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _log(db, level: str, job_name: str, message: str, details: str | None = None) -> None:
        from app.models import LogEntry

        entry = LogEntry(level=level, job_name=job_name, message=message, details=details)
        db.add(entry)
        db.commit()

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes >= 1_073_741_824:
            return f"{size_bytes / 1_073_741_824:.1f} GB"
        if size_bytes >= 1_048_576:
            return f"{size_bytes / 1_048_576:.1f} MB"
        if size_bytes >= 1024:
            return f"{size_bytes / 1024:.1f} KB"
        return f"{size_bytes} B"


backup_service = BackupService()
