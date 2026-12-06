"""Restore tasks: the restores shown in the job queue, and their results."""

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import RestoreTask
from app.schemas import RestoreTaskOut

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


@router.get("/{restore_id}", response_model=RestoreTaskOut)
def get_restore(restore_id: int, db: Session = Depends(get_db)):
    task = db.get(RestoreTask, restore_id)
    if not task:
        raise HTTPException(status_code=404, detail="Restore not found")
    return task
