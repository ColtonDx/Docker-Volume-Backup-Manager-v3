"""Restore tasks: the restores shown in the job queue, and their results.

Also lists archive downloads in progress, which are restores to the user's own
computer and are otherwise invisible to the app once the browser takes over.
"""

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import RestoreTask
from app.schemas import DownloadProgressOut, RestoreTaskOut
from app.services.download_progress import download_tracker

router = APIRouter(dependencies=[Depends(get_current_user)])

ACTIVE_STATUSES = ("queued", "running")


@router.get("", response_model=List[RestoreTaskOut])
def list_restores(
    active: bool = Query(False, description="Only queued and running restores"),
    backup_id: int | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """Restores, newest first: queued and running ones, then finished ones."""
    q = db.query(RestoreTask)
    if active:
        q = q.filter(RestoreTask.status.in_(ACTIVE_STATUSES))
    if backup_id is not None:
        q = q.filter(RestoreTask.backup_id == backup_id)
    return q.order_by(RestoreTask.created_at.desc(), RestoreTask.id.desc()).limit(limit).all()


@router.get("/downloads", response_model=List[DownloadProgressOut])
def list_downloads():
    """Archive downloads: in progress (oldest first), then ones that ended in the last minute.

    Kept in memory only; progress is the number of bytes handed to the
    connection, so it can run slightly ahead of what the browser has saved.
    """
    return download_tracker.list()


@router.get("/{restore_id}", response_model=RestoreTaskOut)
def get_restore(restore_id: int, db: Session = Depends(get_db)):
    task = db.get(RestoreTask, restore_id)
    if not task:
        raise HTTPException(status_code=404, detail="Restore not found")
    return task
