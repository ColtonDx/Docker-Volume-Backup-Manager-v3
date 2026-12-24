import json
import os
import re
from datetime import datetime, timezone
from typing import List

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth import (
    create_download_ticket,
    get_current_user,
    peek_download_ticket,
    redeem_download_ticket_claim,
    security,
)
from app.config import settings
from app.database import SessionLocal, get_db
from app.models import BackupJob, BackupRecord, LogEntry
from app.services.backup_claims import (
    REASON_GONE,
    REASON_RESTORING,
    claim_failure_reason,
    claim_for_delete,
    is_claimed,
    queue_restore_task,
    release_claim,
)
from app.schemas import BackupRecordOut, RestoreRequest
from app.services.backup_service import (
    RESTORE_NO_LABEL_MESSAGE,
    RESTORE_NO_VOLUMES_MESSAGE,
    STORAGE_GONE_MESSAGE,
    archive_name_pattern,
    backup_service,
    describe_volume_map,
    restore_label,
)
from app.services.restore_targets import RestoreTargetError, validate_volume_map
from app.services.download_progress import (
    CANCELLED,
    COMPLETED,
    FAILED,
    DownloadProgress,
    download_id_for_ticket,
    download_tracker,
)
from app.services.storage_service import ArchiveStream, archive_not_found_entry, storage_service

router = APIRouter(dependencies=[Depends(get_current_user)])
# The archive download is reached by browser navigation, which cannot send the
# bearer header, so it authenticates itself (header or one-time ticket) and
# lives on a router without the blanket dependency.
download_router = APIRouter()

# Statuses whose archive exists and can be downloaded.
_DOWNLOADABLE = ("success", "warning")


@router.get("", response_model=List[BackupRecordOut])
def list_backups(
    job_id: int | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(100, le=500),
    offset: int = Query(0),
    db: Session = Depends(get_db),
):
    q = db.query(BackupRecord).order_by(BackupRecord.started_at.desc())
    if job_id is not None:
        q = q.filter(BackupRecord.job_id == job_id)
    if status is not None:
        q = q.filter(BackupRecord.status == status)
    return q.offset(offset).limit(limit).all()


@router.get("/{backup_id}", response_model=BackupRecordOut)
def get_backup(backup_id: int, db: Session = Depends(get_db)):
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")
    return record


@router.post("/{backup_id}/restore")
def restore_backup(
    backup_id: int,
    body: RestoreRequest | None = None,
    db: Session = Depends(get_db),
):
    """Restore a backup record.

    No body (or ``{"target": "original"}``) restores over the original volumes,
    as before. ``{"target": "new", "volume_map": {"<volume>": "<new name>"}}``
    restores into new volumes, which must not exist yet; containers using the
    original volumes are not touched.
    """
    from app.services.docker_service import docker_service

    body = body or RestoreRequest()
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")
    if record.status != "success":
        raise HTTPException(
            status_code=400,
            detail="Can only restore from successful backups",
        )
    if record.storage_path and record.storage is None:
        raise HTTPException(status_code=409, detail=STORAGE_GONE_MESSAGE)

    volume_map: dict[str, str] = {}
    try:
        recorded = json.loads(record.volumes_backed_up or "[]")
    except (json.JSONDecodeError, TypeError):
        recorded = []
    if body.target == "original":
        if restore_label(record) is None:
            raise HTTPException(status_code=409, detail=RESTORE_NO_LABEL_MESSAGE)
        # Without a volume list the archive alone would decide which volumes
        # are wiped and overwritten.
        if not recorded:
            raise HTTPException(status_code=409, detail=RESTORE_NO_VOLUMES_MESSAGE)
    else:
        try:
            volume_map = validate_volume_map(
                body.volume_map, recorded, docker_service.volume_exists
            )
        except RestoreTargetError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        except RuntimeError as exc:
            # Docker unreachable: existence is unknown, so refuse.
            raise HTTPException(status_code=503, detail=str(exc))

    # One conditional INSERT: it does nothing if the record has been deleted
    # or a deletion of it has started since the checks above.
    task_id = queue_restore_task(
        db,
        backup_id=backup_id,
        job_name=record.display_job_name or None,
        target=body.target,
        volume_map=json.dumps(volume_map) if volume_map else None,
    )
    if task_id is None:
        if is_claimed(db, backup_id):
            raise HTTPException(status_code=409, detail="This backup is being deleted")
        raise HTTPException(status_code=404, detail="Backup record not found")

    backup_service.restore_backup(backup_id, task_id)
    if body.target == "new":
        message = (
            f"Restore initiated from backup #{backup_id} into new volume(s): "
            f"{describe_volume_map(volume_map)}"
        )
    else:
        message = f"Restore initiated from backup #{backup_id}"
    return {
        "message": message,
        "restore_id": task_id,
        "target": body.target,
        "volume_map": volume_map,
    }


def _archive_filename(record: BackupRecord) -> str:
    """The archive's own file name, safe for a Content-Disposition header."""
    path = record.storage_path or record.file_path or ""
    name = re.split(r"[/:\\]", path)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    if not name or name in (".", ".."):
        name = f"backup-{record.id}.tar.gz"
    return name


def _downloadable_record(db: Session, backup_id: int) -> BackupRecord:
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")
    if record.status not in _DOWNLOADABLE:
        raise HTTPException(status_code=400, detail="Only completed backups can be downloaded")
    if record.storage_path and record.storage is None:
        raise HTTPException(status_code=409, detail=STORAGE_GONE_MESSAGE)
    if not record.storage_path and not (record.file_path and os.path.isfile(record.file_path)):
        raise HTTPException(status_code=404, detail="No backup archive found for this record")
    return record


@router.post("/{backup_id}/download-ticket")
def create_backup_download_ticket(backup_id: int, db: Session = Depends(get_db)):
    """A one-time URL for downloading this backup's archive in the browser.

    Valid for 60 seconds and one use; revoked by logout like any token.
    """
    _downloadable_record(db, backup_id)
    ticket = create_download_ticket(backup_id)
    # Not used up by peeking; its id names the download's progress entry.
    claim = peek_download_ticket(ticket, backup_id)
    return {
        "url": f"/api/backups/{backup_id}/download?ticket={ticket}",
        "expires_in": 60,
        "download_id": download_id_for_ticket(claim[0]) if claim else None,
    }


class _LoggedDownload:
    """Reads an ArchiveStream and logs, exactly once, how the download ended.

    Also reports its progress (bytes sent so far, and how it ended) to the
    download tracker, which the UI polls.
    """

    def __init__(
        self,
        stream: ArchiveStream,
        job_name: str,
        backup_id: int,
        filename: str,
        progress: DownloadProgress | None = None,
    ) -> None:
        self.stream = stream
        self._job_name = job_name
        self._backup_id = backup_id
        self._filename = filename
        self._progress = progress
        self._error: Exception | None = None
        self._finished = False

    def chunks(self):
        try:
            for chunk in self.stream:
                if self._progress is not None:
                    download_tracker.progress(self._progress, self.stream.bytes_read)
                yield chunk
        except Exception as exc:
            self._error = exc
            raise
        finally:
            self.finish()

    def finish(self) -> None:
        """Close the stream (killing rclone, closing S3/SFTP/FTP connections) and log.

        Idempotent: called when the generator ends, and again by the response
        whatever happened, including a client that disconnected mid-stream.
        """
        if self._finished:
            return
        self._finished = True
        self.stream.close()
        error = None
        if self.stream.completed:
            state = COMPLETED
            level, message = "success", (
                f"Download completed for backup #{self._backup_id} ({self._filename}, "
                f"{backup_service._format_size(self.stream.bytes_read)})"
            )
        elif self._error is not None:
            state, error = FAILED, str(self._error)
            level, message = "error", f"Download of backup #{self._backup_id} failed: {self._error}"
        else:
            state = CANCELLED
            level, message = "warning", (
                f"Download of backup #{self._backup_id} did not complete "
                "(connection closed early)"
            )
        if self._progress is not None:
            download_tracker.finish(self._progress, state, self.stream.bytes_read, error)
        _write_log(level, self._job_name, message)


class _ArchiveResponse(StreamingResponse):
    """Streams a _LoggedDownload and always finishes it.

    Each chunk is read in a worker thread. However the response ends (done,
    failed, or the client disconnected and the response was cancelled), the
    download is finished in a shielded scope, so the underlying connection or
    rclone process is released and the outcome logged.
    """

    def __init__(self, download: _LoggedDownload, **kwargs) -> None:
        self._download = download
        super().__init__(self._chunks(), **kwargs)

    async def _chunks(self):
        gen = self._download.chunks()
        done = object()
        while True:
            chunk = await anyio.to_thread.run_sync(next, gen, done)
            if chunk is done:
                break
            yield chunk

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                except Exception:
                    pass
                await anyio.to_thread.run_sync(self._download.finish)


def _write_log(level: str, job_name: str, message: str) -> None:
    # Own session: the request's session is closed before streaming ends.
    db = SessionLocal()
    try:
        db.add(LogEntry(level=level, job_name=job_name, message=message))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


@download_router.get("/{backup_id}/download")
def download_backup(
    backup_id: int,
    ticket: str | None = Query(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
):
    """Stream the backup archive exactly as stored (never loaded into memory).

    Same permission as restore: a valid session token, or a one-time ticket
    for this backup from /download-ticket. A ticket is only used up once the
    record has been checked and the archive opened, so a 404 or 409 does not
    burn it.

    Archives are gzip-compressed tars; DVBM does not encrypt them, so the
    bytes sent are the stored archive unchanged. Should archive encryption be
    added, this endpoint is meant to keep sending the stored (encrypted) bytes,
    never a decrypted copy.
    """
    ticket_claim = None
    if credentials is not None:
        get_current_user(credentials)
    elif ticket:
        ticket_claim = peek_download_ticket(ticket, backup_id)
        if ticket_claim is None:
            raise HTTPException(status_code=401, detail="Invalid or expired download link")
    else:
        raise HTTPException(
            status_code=401, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"}
        )

    record = _downloadable_record(db, backup_id)
    job_name = record.display_job_name or "unknown"
    filename = _archive_filename(record)

    # Listed as connecting while the storage is reached and the archive found,
    # which for a remote backend can take a few seconds before any byte is sent.
    progress = download_tracker.start(
        backup_id,
        job_name,
        filename,
        download_id_for_ticket(ticket_claim[0]) if ticket_claim is not None else None,
    )
    try:
        if record.storage_path:
            storage = record.storage
            config = json.loads(storage.config_json or "{}")
            stream = storage_service.open_stream(storage.type, config, record.storage_path)
        else:
            stream = ArchiveStream.from_local_file(record.file_path)
    except FileNotFoundError:
        download_tracker.finish(progress, FAILED, error="archive not found on storage")
        _write_log("error", job_name, f"Download of backup #{backup_id} failed: archive not found on storage")
        raise HTTPException(status_code=404, detail="Backup archive not found on storage")
    except Exception as exc:
        download_tracker.finish(progress, FAILED, error=str(exc))
        _write_log("error", job_name, f"Download of backup #{backup_id} failed: {exc}")
        raise HTTPException(status_code=502, detail=f"Could not read the archive from storage: {exc}")

    if ticket_claim is not None and not redeem_download_ticket_claim(ticket_claim):
        stream.close()
        download_tracker.discard(progress)
        raise HTTPException(status_code=401, detail="This download link has already been used")

    _write_log("info", job_name, f"Download started for backup #{backup_id} ({filename})")
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if stream.size is not None:
        headers["Content-Length"] = str(stream.size)
    # Without a size from the storage, the recorded size gives the UI an
    # estimate; it is never sent as Content-Length.
    download_tracker.streaming(progress, stream.size if stream.size is not None else record.size_bytes)
    return _ArchiveResponse(
        _LoggedDownload(stream, job_name, backup_id, filename, progress),
        media_type="application/gzip",
        headers=headers,
    )


@router.delete("/{backup_id}")
def delete_backup(backup_id: int, db: Session = Depends(get_db)):
    """Delete a backup record and, where its storage backend still exists, its archive.

    Returns whether the archive was deleted, and whether it was left in place
    because its storage backend no longer exists.
    """
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")

    # Claimed in one statement that fails while a restore of this backup is
    # queued or running; restores cannot be queued while the claim exists.
    if not claim_for_delete(db, backup_id):
        why = claim_failure_reason(db, backup_id)
        if why == REASON_GONE:
            raise HTTPException(status_code=404, detail="Backup record not found")
        if why == REASON_RESTORING:
            raise HTTPException(
                status_code=409,
                detail="A restore from this backup is queued or running. Wait for it to finish before deleting it.",
            )
        raise HTTPException(status_code=409, detail="This backup is already being deleted")

    deleted = False
    try:
        record = db.get(BackupRecord, backup_id)

        # Attempt to delete the file from its storage backend before removing the DB record.
        # If the storage delete fails we abort so the user can investigate (record stays intact).
        archive_deleted = False
        storage_missing = False
        if record.storage_path:
            # The record's own storage is where the archive was written. If that
            # backend has been deleted the archive cannot be reached from here.
            storage = record.storage
            storage_missing = storage is None
            if storage:
                config = json.loads(storage.config_json or "{}")
                try:
                    found = storage_service.delete_remote(storage.type, config, record.storage_path)
                except Exception as exc:
                    raise HTTPException(
                        status_code=500,
                        detail=f"Failed to delete file from storage: {exc}",
                    )
                archive_deleted = found is not False
                if not archive_deleted:
                    db.add(archive_not_found_entry(record))

        # The claim row goes with the record (ON DELETE CASCADE).
        db.delete(record)
        db.commit()
        deleted = True
        return {"archive_deleted": archive_deleted, "storage_missing": storage_missing}
    finally:
        if not deleted:
            # Every other way out (storage error, a DB error, anything) must
            # leave the backup restorable and deletable again.
            try:
                db.rollback()
                release_claim(db, backup_id)
            except Exception:
                pass  # it expires after CLAIM_TTL


@router.post("/import")
def import_backups(job_id: int = Query(...), db: Session = Depends(get_db)):
    """Scan a job's storage backend for existing backup archives and import them as records."""
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Backup job not found")

    storage = job.storage
    if not storage:
        raise HTTPException(status_code=400, detail="Job has no storage backend configured")

    config = json.loads(storage.config_json or "{}")

    # Only this job's own archive names: the bare "<name>_" prefix also lists
    # other jobs' archives (job "app" would take "app_db_...").
    pattern = archive_name_pattern(job.name)
    try:
        files = storage_service.list_files(storage.type, config, prefix=f"{job.name}_")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to list files: {exc}")
    files = [f for f in files if pattern.match(f["name"])]

    # Get existing storage_paths to avoid duplicates
    # Include records kept from a deleted job of the same name, so re-creating
    # a job does not import its archives a second time.
    existing_paths = set(
        r[0] for r in db.query(BackupRecord.storage_path)
        .filter(
            (BackupRecord.job_id == job.id)
            | (
                BackupRecord.job_id.is_(None)
                & (BackupRecord.job_name == job.name)
                & (BackupRecord.storage_id == storage.id)
            ),
            BackupRecord.storage_path.isnot(None),
        )
        .all()
    )

    imported = 0
    skipped = 0
    for f in files:
        if f["path"] in existing_paths:
            skipped += 1
            continue

        # Timestamp from the file name (every listed name matched the pattern)
        y, mo, d, h, mi, s = (int(x) for x in pattern.match(f["name"]).groups())
        try:
            ts = datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
        except ValueError:
            ts = datetime.now(timezone.utc)

        record = BackupRecord(
            job_id=job.id,
            job_name=job.name,
            storage_id=storage.id,
            label_key=job.label_key or settings.DOCKER_LABEL_KEY,
            label_value=job.label_value or job.name,
            status="success",
            size_bytes=f.get("size"),
            duration_seconds=None,
            file_path=None,
            storage_path=f["path"],
            started_at=ts,
            completed_at=ts,
            error_message=None,
            containers_stopped="[]",
            volumes_backed_up="[]",
        )
        db.add(record)
        imported += 1

    if imported > 0:
        db.commit()

    level = "success" if imported > 0 else "info"
    log_msg = f"Import scan: {imported} backup(s) imported, {skipped} skipped, {len(files)} found on storage"
    db.add(LogEntry(level=level, job_name=job.name, message=log_msg))
    db.commit()

    return {
        "imported": imported,
        "skipped": skipped,
        "total_found": len(files),
        "message": f"Imported {imported} backup(s), skipped {skipped} already known",
    }
