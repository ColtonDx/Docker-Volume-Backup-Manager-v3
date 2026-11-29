import json
import re
from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import BackupJob, BackupRecord, LogEntry
from app.schemas import BackupRecordOut
from app.services.backup_service import (
    RESTORE_NO_LABEL_MESSAGE,
    STORAGE_GONE_MESSAGE,
    backup_service,
    restore_label,
)
from app.services.storage_service import storage_service

router = APIRouter(dependencies=[Depends(get_current_user)])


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
def restore_backup(backup_id: int, db: Session = Depends(get_db)):
    """Restore volumes from a backup record."""
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")
    if record.status != "success":
        raise HTTPException(
            status_code=400,
            detail="Can only restore from successful backups",
        )
    if restore_label(record) is None:
        raise HTTPException(status_code=409, detail=RESTORE_NO_LABEL_MESSAGE)
    if record.storage_path and record.storage is None:
        raise HTTPException(status_code=409, detail=STORAGE_GONE_MESSAGE)

    backup_service.restore_backup(backup_id)
    return {"message": f"Restore initiated from backup #{backup_id}"}


@router.delete("/{backup_id}")
def delete_backup(backup_id: int, db: Session = Depends(get_db)):
    """Delete a backup record and, where its storage backend still exists, its archive.

    Returns whether the archive was deleted, and whether it was left in place
    because its storage backend no longer exists.
    """
    record = db.get(BackupRecord, backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup record not found")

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
