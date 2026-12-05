import json
import os
import re
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth import create_download_ticket, get_current_user, redeem_download_ticket, security
from app.config import settings
from app.database import SessionLocal, get_db
from app.models import BackupJob, BackupRecord, LogEntry, RestoreTask
from app.schemas import BackupRecordOut, RestoreRequest
from app.services.backup_service import (
    RESTORE_NO_LABEL_MESSAGE,
    STORAGE_GONE_MESSAGE,
    backup_service,
    describe_volume_map,
    restore_label,
)
from app.services.restore_targets import RestoreTargetError, validate_volume_map
from app.services.storage_service import ArchiveStream, storage_service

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
    if body.target == "original":
        if restore_label(record) is None:
            raise HTTPException(status_code=409, detail=RESTORE_NO_LABEL_MESSAGE)
    else:
        try:
            recorded = json.loads(record.volumes_backed_up or "[]")
        except (json.JSONDecodeError, TypeError):
            recorded = []
        try:
            volume_map = validate_volume_map(
                body.volume_map, recorded, docker_service.volume_exists
            )
        except RestoreTargetError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        except RuntimeError as exc:
            # Docker unreachable: existence is unknown, so refuse.
            raise HTTPException(status_code=503, detail=str(exc))

    task = RestoreTask(
        backup_id=backup_id,
        job_name=record.display_job_name or None,
        target=body.target,
        volume_map=json.dumps(volume_map) if volume_map else None,
        status="queued",
        stage="Waiting for a free slot",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    backup_service.restore_backup(backup_id, task.id)
    if body.target == "new":
        message = (
            f"Restore initiated from backup #{backup_id} into new volume(s): "
            f"{describe_volume_map(volume_map)}"
        )
    else:
        message = f"Restore initiated from backup #{backup_id}"
    return {
        "message": message,
        "restore_id": task.id,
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
    return {"url": f"/api/backups/{backup_id}/download?ticket={ticket}", "expires_in": 60}


def _download_auth(
    backup_id: int,
    ticket: str | None = Query(None),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> str:
    """Same permission as restore: a valid session token, or a ticket for this backup."""
    if credentials is not None:
        return get_current_user(credentials)
    if ticket and redeem_download_ticket(ticket, backup_id):
        return "admin"
    raise HTTPException(
        status_code=401,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


class _LoggedDownload:
    """Wraps an ArchiveStream and logs how the download ended."""

    def __init__(self, stream: ArchiveStream, job_name: str, backup_id: int, filename: str) -> None:
        self._stream = stream
        self._job_name = job_name
        self._backup_id = backup_id
        self._filename = filename

    def __iter__(self):
        error: Exception | None = None
        try:
            yield from self._stream
        except Exception as exc:
            error = exc
            raise
        finally:
            self._stream.close()
            if self._stream.completed:
                level, message = "success", (
                    f"Download completed for backup #{self._backup_id} ({self._filename}, "
                    f"{backup_service._format_size(self._stream.bytes_read)})"
                )
            elif error is not None:
                level, message = "error", f"Download of backup #{self._backup_id} failed: {error}"
            else:
                level, message = "warning", (
                    f"Download of backup #{self._backup_id} did not complete "
                    "(connection closed early)"
                )
            _write_log(level, self._job_name, message)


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
    _user: str = Depends(_download_auth),
    db: Session = Depends(get_db),
):
    """Stream the backup archive exactly as stored (never loaded into memory).

    Archives are gzip-compressed tars; DVBM does not encrypt them, so the
    bytes sent are the stored archive unchanged. Should archive encryption be
    added, this endpoint is meant to keep sending the stored (encrypted) bytes,
    never a decrypted copy.
    """
    record = _downloadable_record(db, backup_id)
    job_name = record.display_job_name or "unknown"
    filename = _archive_filename(record)

    try:
        if record.storage_path:
            storage = record.storage
            config = json.loads(storage.config_json or "{}")
            stream = storage_service.open_stream(storage.type, config, record.storage_path)
        else:
            stream = ArchiveStream.from_local_file(record.file_path)
    except FileNotFoundError:
        _write_log("error", job_name, f"Download of backup #{backup_id} failed: archive not found on storage")
        raise HTTPException(status_code=404, detail="Backup archive not found on storage")
    except Exception as exc:
        _write_log("error", job_name, f"Download of backup #{backup_id} failed: {exc}")
        raise HTTPException(status_code=502, detail=f"Could not read the archive from storage: {exc}")

    _write_log("info", job_name, f"Download started for backup #{backup_id} ({filename})")
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if stream.size is not None:
        headers["Content-Length"] = str(stream.size)
    return StreamingResponse(
        _LoggedDownload(stream, job_name, backup_id, filename),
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

    active_restore = (
        db.query(RestoreTask.id)
        .filter(RestoreTask.backup_id == backup_id, RestoreTask.status.in_(("queued", "running")))
        .first()
    )
    if active_restore is not None:
        raise HTTPException(
            status_code=409,
            detail="A restore from this backup is queued or running. Wait for it to finish before deleting it.",
        )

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
                storage_service.delete_remote(storage.type, config, record.storage_path)
            except Exception as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to delete file from storage: {exc}",
                )
            archive_deleted = True

    db.delete(record)
    db.commit()
    return {"archive_deleted": archive_deleted, "storage_missing": storage_missing}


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

    try:
        files = storage_service.list_files(storage.type, config, prefix=f"{job.name}_")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to list files: {exc}")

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

    # Pattern: {job_name}_{YYYYMMDD_HHMMSS}.tar.gz
    pattern = re.compile(
        rf"^{re.escape(job.name)}_(\d{{4}})(\d{{2}})(\d{{2}})_(\d{{2}})(\d{{2}})(\d{{2}})\.tar\.gz$"
    )

    imported = 0
    skipped = 0
    for f in files:
        if f["path"] in existing_paths:
            skipped += 1
            continue

        # Try to parse timestamp from filename
        m = pattern.match(f["name"])
        if m:
            y, mo, d, h, mi, s = (int(x) for x in m.groups())
            try:
                ts = datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
            except ValueError:
                ts = datetime.now(timezone.utc)
        else:
            # Non-standard name but still matches prefix + .tar.gz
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
