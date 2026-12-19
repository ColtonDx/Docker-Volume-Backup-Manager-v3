import json
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import BackupJob, BackupRecord, StorageBackend
from app.schemas import StorageBackendCreate, StorageBackendOut, StorageBackendUpdate
from app.services import rclone_config

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("", response_model=List[StorageBackendOut])
def list_storages(db: Session = Depends(get_db)):
    return db.query(StorageBackend).all()


@router.get("/rclone/remotes")
def list_rclone_remotes():
    """List configured rclone remotes by parsing `rclone listremotes`."""
    return rclone_config.list_remotes()


@router.get("/{storage_id}", response_model=StorageBackendOut)
def get_storage(storage_id: int, db: Session = Depends(get_db)):
    storage = db.get(StorageBackend, storage_id)
    if not storage:
        raise HTTPException(status_code=404, detail="Storage backend not found")
    return storage


def _check_localfs_path(storage_type: str, config: dict) -> None:
    """Refuse a local filesystem path that could not keep its backups (422)."""
    if storage_type != "localfs":
        return
    from app.services.storage_service import StorageService

    try:
        StorageService.validate_localfs_path(config.get("path") or "/local-backups")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("", response_model=StorageBackendOut, status_code=201)
def create_storage(body: StorageBackendCreate, db: Session = Depends(get_db)):
    existing = db.query(StorageBackend).filter(StorageBackend.name == body.name).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"A storage with the name '{body.name}' already exists")
    _check_localfs_path(body.type, body.config)
    storage = StorageBackend(
        name=body.name,
        type=body.type,
        config_json=json.dumps(body.config),
    )
    db.add(storage)
    db.commit()
    db.refresh(storage)
    return storage


@router.put("/{storage_id}", response_model=StorageBackendOut)
def update_storage(storage_id: int, body: StorageBackendUpdate, db: Session = Depends(get_db)):
    storage = db.get(StorageBackend, storage_id)
    if not storage:
        raise HTTPException(status_code=404, detail="Storage backend not found")
    if body.type is not None or body.config is not None:
        _check_localfs_path(
            body.type if body.type is not None else storage.type,
            body.config if body.config is not None else json.loads(storage.config_json or "{}"),
        )
    if body.name is not None:
        existing = db.query(StorageBackend).filter(
            StorageBackend.name == body.name,
            StorageBackend.id != storage_id,
        ).first()
        if existing:
            raise HTTPException(status_code=409, detail=f"A storage with the name '{body.name}' already exists")
        storage.name = body.name
    if body.type is not None:
        storage.type = body.type
    if body.config is not None:
        from app.secrets_mask import unmask_config
        existing = json.loads(storage.config_json or "{}")
        storage.config_json = json.dumps(unmask_config(body.config, existing))
    db.commit()
    db.refresh(storage)
    return storage


@router.delete("/{storage_id}", status_code=204)
def delete_storage(
    storage_id: int,
    force: bool = Query(False, description="Delete even if restorable backups are stored on it"),
    db: Session = Depends(get_db),
):
    storage = db.get(StorageBackend, storage_id)
    if not storage:
        raise HTTPException(status_code=404, detail="Storage backend not found")

    job_names = [
        name for (name,) in
        db.query(BackupJob.name).filter(BackupJob.storage_id == storage.id).order_by(BackupJob.name)
    ]
    if job_names:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Storage backend '{storage.name}' is used by "
                f"{len(job_names)} job(s): {', '.join(job_names)}. "
                "Move those jobs to another storage backend or delete them first."
            ),
        )

    # A running backup may still upload here; detaching its record now would
    # leave it a "success" that cannot be restored. force does not override.
    running = (
        db.query(BackupRecord)
        .filter(BackupRecord.storage_id == storage.id, BackupRecord.status == "running")
        .count()
    )
    if running:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A backup is still running on storage backend '{storage.name}'; "
                "wait for it to finish before deleting the backend."
            ),
        )

    # Backups with an archive on this backend (including history kept from
    # deleted jobs) can only be restored or deleted through it.
    restorable = (
        db.query(BackupRecord)
        .filter(
            BackupRecord.storage_id == storage.id,
            BackupRecord.status.in_(["success", "warning"]),
            BackupRecord.storage_path.isnot(None),
        )
        .count()
    )
    if restorable and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "storage_has_backups",
                "backup_count": restorable,
                "message": (
                    f"Storage backend '{storage.name}' holds {restorable} recorded "
                    "backup(s). Delete them on the Restore page first, or delete the "
                    "backend anyway (force=true): those backups stay in history but "
                    "can no longer be restored from DVBM. The archives themselves "
                    "are not deleted."
                ),
            },
        )

    # Detach every record from the backend (explicitly, whatever the FK pragma).
    db.query(BackupRecord).filter(BackupRecord.storage_id == storage.id).update(
        {BackupRecord.storage_id: None}, synchronize_session=False
    )
    db.delete(storage)
    db.commit()


@router.post("/{storage_id}/test")
def test_storage_connection(storage_id: int, db: Session = Depends(get_db)):
    """Test connectivity to the storage backend."""
    storage = db.get(StorageBackend, storage_id)
    if not storage:
        raise HTTPException(status_code=404, detail="Storage backend not found")

    from app.services.storage_service import storage_service
    config = json.loads(storage.config_json or "{}")
    ok, msg = storage_service.test_connection(storage.type, config)
    if not ok:
        return {"success": False, "message": msg}
    return {"success": True, "message": msg}
