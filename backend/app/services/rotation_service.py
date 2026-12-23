"""Rotation / retention service.

Applies retention policies by deleting old backup records and their
corresponding files from storage backends.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


class RotationService:
    """Enforces backup retention policies."""

    def apply_policy(self, policy_id: int) -> int:
        """Apply a single retention policy. Returns number of removed backups."""
        from app.database import SessionLocal
        from app.models import BackupJob, BackupRecord, RetentionPolicy, LogEntry
        from app.services.storage_service import archive_not_found_entry, storage_service
        from app.services.backup_claims import (
            REASON_RESTORING,
            claim_failure_reason,
            claim_for_delete,
            release_claim,
        )

        db = SessionLocal()
        removed = 0

        try:
            policy = db.get(RetentionPolicy, policy_id)
            if not policy:
                return 0

            # Find all jobs using this policy
            jobs = db.query(BackupJob).filter(BackupJob.retention_id == policy_id).all()

            for job in jobs:
                if job.attention_reason:
                    # A restore left this job's volumes incomplete: backups
                    # taken since may hold broken data, so the older good
                    # ones must not be rotated out until the user confirms.
                    logger.warning("Retention: skipping job %s, it needs attention", job.name)
                    db.add(LogEntry(
                        level="warning", job_name=job.name,
                        message="Retention skipped: the job needs attention after an incomplete restore",
                    ))
                    continue
                records = (
                    db.query(BackupRecord)
                    .filter(
                        BackupRecord.job_id == job.id,
                        BackupRecord.status == "success",
                    )
                    .order_by(BackupRecord.started_at.desc())
                    .all()
                )

                if not records:
                    continue

                cutoff = datetime.now(timezone.utc) - timedelta(days=policy.retention_days)

                # Never delete the last remaining backup, whatever the policy
                # says: min_backups=0 would otherwise wipe a job's entire
                # history the first time every record aged out.
                to_keep = max(policy.min_backups or 0, 1)
                kept = 0
                deleted_age = 0
                deleted_count = 0
                to_delete: list[BackupRecord] = []

                for rec in records:
                    if kept < to_keep:
                        kept += 1
                        continue
                    # If max_backups is set and we're over, delete
                    if policy.max_backups and kept >= policy.max_backups:
                        to_delete.append(("count", rec))
                        continue
                    # Delete if older than retention period
                    if rec.started_at and rec.started_at.replace(tzinfo=timezone.utc) < cutoff:
                        to_delete.append(("age", rec))
                    else:
                        kept += 1

                storage_errors = 0
                last_error = ""
                skipped_restoring = 0
                for reason, rec in to_delete:
                    # Try to delete from storage
                    # The record's own storage is where the archive was written;
                    # the job's may have changed since.
                    storage = rec.storage
                    if rec.storage_path and storage is None:
                        # Its storage backend was deleted: the archive cannot be
                        # reached, so keep the row rather than silently orphan it.
                        logger.warning(
                            "Retention: keeping backup #%s, its storage backend no longer exists",
                            rec.id,
                        )
                        continue
                    # A record being restored from is kept: the claim fails
                    # while a restore of it is queued or running, and no
                    # restore can be queued once it is held.
                    rec_id = rec.id
                    # Commits the session first, so deletions made earlier in
                    # this loop are saved even if a later one is interrupted.
                    if not claim_for_delete(db, rec_id):
                        why = claim_failure_reason(db, rec_id)
                        logger.info("Retention: keeping backup #%s, %s", rec_id, why)
                        if why == REASON_RESTORING:
                            skipped_restoring += 1
                        continue
                    if rec.storage_path and storage:
                        try:
                            config = json.loads(storage.config_json or "{}")
                            if storage_service.delete_remote(storage.type, config, rec.storage_path) is False:
                                db.add(archive_not_found_entry(rec))
                        except Exception as exc:
                            logger.warning("Failed to delete remote file %s: %s", rec.storage_path, exc)
                            storage_errors += 1
                            last_error = f"{rec.storage_path}: {exc}"
                            release_claim(db, rec_id)
                            # Keep the DB row: dropping it here would orphan the
                            # remote file with nothing left pointing at it.
                            continue

                    db.delete(rec)
                    if reason == "age":
                        deleted_age += 1
                    else:
                        deleted_count += 1
                    removed += 1

                if storage_errors:
                    db.add(LogEntry(
                        level="warning", job_name=job.name, details=last_error,
                        message=f"Retention: {storage_errors} archive(s) could not be deleted, their records are kept",
                    ))

                job_deleted = deleted_age + deleted_count
                if job_deleted > 0:
                    reasons: list[str] = []
                    if deleted_age:
                        reasons.append(f"{deleted_age} expired (older than {policy.retention_days}d)")
                    if deleted_count:
                        reasons.append(f"{deleted_count} over limit (max {policy.max_backups})")
                    details = "; ".join(reasons)
                    if skipped_restoring:
                        details += f"; {skipped_restoring} kept while a restore from them runs"
                    if storage_errors:
                        details += (
                            f"; {storage_errors} storage delete(s) failed — "
                            "records kept for retry"
                        )
                    db.add(LogEntry(
                        level="info",
                        job_name=job.name,
                        message=f"Retention: removed {job_deleted} backup(s), {kept} remaining",
                        details=details,
                    ))

            if removed > 0:
                db.add(LogEntry(
                    level="info",
                    job_name="System",
                    message=f"Retention policy '{policy.name}' complete: {removed} backup(s) removed across {len(jobs)} job(s)",
                ))
            else:
                db.add(LogEntry(
                    level="info",
                    job_name="System",
                    message=f"Retention policy '{policy.name}' ran: nothing to remove",
                ))
            db.commit()

        except Exception as exc:
            logger.exception("Failed to apply retention policy %d: %s", policy_id, exc)
            db.rollback()
        finally:
            db.close()

        return removed

    def apply_all_policies(self) -> int:
        """Apply all retention policies. Returns total removed."""
        from app.database import SessionLocal
        from app.models import RetentionPolicy

        db = SessionLocal()
        total = 0
        try:
            policies = db.query(RetentionPolicy).all()
            policy_ids = [p.id for p in policies]
        finally:
            db.close()

        for pid in policy_ids:
            total += self.apply_policy(pid)

        return total


rotation_service = RotationService()
