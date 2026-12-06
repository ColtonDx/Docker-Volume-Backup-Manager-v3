"""Keep backup deletion and restore queueing from overlapping.

A backup must not be deleted (by hand or by retention) while a restore of it
is queued or running, and a restore must not be queued once a deletion has
started. Each side is a single INSERT ... SELECT ... WHERE statement whose
condition reads the other side's rows. SQLite runs write statements one at a
time across every connection and process, so whichever comes second sees the
first and inserts nothing. Retention runs in the backup worker process as well
as the API process, so a lock in Python would not be enough.

A claim normally lives for the seconds a remote delete takes and is released
on every exit. One left behind by a killed process (a retention run in a
backup worker that hit its timeout, say) expires after CLAIM_TTL, so it cannot
block restores or deletes of that backup until the next restart.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import DateTime, Integer, String, Text, and_, delete, exists, insert, literal, select
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)

ACTIVE_RESTORE_STATUSES = ("queued", "running")
CLAIM_TTL = timedelta(minutes=30)

REASON_RESTORING = "a restore from it is queued or running"
REASON_DELETING = "it is already being deleted"
REASON_GONE = "it no longer exists"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _live_claim_exists(backup_id: int):
    from app.models import BackupDeleteClaim

    return exists().where(
        and_(
            BackupDeleteClaim.backup_id == backup_id,
            BackupDeleteClaim.created_at >= literal(_now() - CLAIM_TTL, DateTime()),
        )
    )


def _active_restore_exists(backup_id: int):
    from app.models import RestoreTask

    return exists().where(
        and_(
            RestoreTask.backup_id == backup_id,
            RestoreTask.status.in_(ACTIVE_RESTORE_STATUSES),
        )
    )


def has_active_restore(db, backup_id: int) -> bool:
    return bool(db.execute(select(_active_restore_exists(backup_id))).scalar())


def claim_for_delete(db, backup_id: int) -> bool:
    """Mark *backup_id* as being deleted. False if a restore of it is queued or
    running, it is already being deleted, or it no longer exists.

    Commits the session first, so the statement runs on current data.
    """
    from app.models import BackupDeleteClaim, BackupRecord

    db.commit()
    # An expired claim belongs to a process that died; it no longer counts.
    db.execute(
        delete(BackupDeleteClaim.__table__).where(
            and_(
                BackupDeleteClaim.backup_id == backup_id,
                BackupDeleteClaim.created_at < literal(_now() - CLAIM_TTL, DateTime()),
            )
        )
    )
    db.commit()
    condition = and_(
        exists().where(BackupRecord.id == backup_id),
        ~_active_restore_exists(backup_id),
    )
    stmt = insert(BackupDeleteClaim.__table__).from_select(
        ["backup_id", "created_at"],
        select(
            literal(backup_id, Integer()),
            literal(_now(), DateTime()),
        ).where(condition),
    )
    try:
        result = db.execute(stmt)
        db.commit()
    except IntegrityError:
        db.rollback()  # already claimed
        return False
    return result.rowcount == 1


def release_claim(db, backup_id: int) -> None:
    """Drop the claim after a deletion that did not go ahead."""
    from app.models import BackupDeleteClaim

    db.execute(delete(BackupDeleteClaim.__table__).where(BackupDeleteClaim.backup_id == backup_id))
    db.commit()


def is_claimed(db, backup_id: int) -> bool:
    """True if a deletion of *backup_id* is in progress (an unexpired claim)."""
    return bool(db.execute(select(_live_claim_exists(backup_id))).scalar())


def claim_failure_reason(db, backup_id: int) -> str:
    """Why claim_for_delete just returned False, for logs and API errors."""
    from app.models import BackupRecord

    db.rollback()
    if has_active_restore(db, backup_id):
        return REASON_RESTORING
    if is_claimed(db, backup_id):
        return REASON_DELETING
    if db.get(BackupRecord, backup_id) is None:
        return REASON_GONE
    return REASON_DELETING


def clear_all_claims(db) -> int:
    """At startup: no deletion survives a restart, so any claim is stale."""
    from app.models import BackupDeleteClaim

    result = db.execute(delete(BackupDeleteClaim.__table__))
    db.commit()
    return result.rowcount or 0


def queue_restore_task(
    db, *, backup_id: int, job_name: str | None, target: str, volume_map: str | None,
) -> int | None:
    """Insert a queued RestoreTask, only if the record is a successful backup
    that is not being deleted. Returns the task id, or None if it was not
    inserted. Commits.
    """
    from app.models import BackupRecord, RestoreTask

    db.commit()
    condition = and_(
        exists().where(and_(BackupRecord.id == backup_id, BackupRecord.status == "success")),
        ~_live_claim_exists(backup_id),
    )
    stmt = insert(RestoreTask.__table__).from_select(
        ["backup_id", "job_name", "target", "volume_map", "status", "stage", "created_at"],
        select(
            literal(backup_id, Integer()),
            literal(job_name, String()),
            literal(target, String()),
            literal(volume_map, Text()),
            literal("queued", String()),
            literal("Waiting for a free slot", String()),
            literal(_now(), DateTime()),
        ).where(condition),
    )
    result = db.execute(stmt)
    db.commit()
    if result.rowcount != 1:
        return None
    return int(result.lastrowid)
