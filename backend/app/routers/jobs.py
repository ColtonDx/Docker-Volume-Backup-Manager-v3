import logging
from datetime import datetime, timedelta, timezone
from typing import List

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, case
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import BackupJob, BackupRecord, LogEntry
from app.schemas import BackupJobCreate, BackupJobOut, BackupJobUpdate, JobDetailStats
from app.services.backup_service import backup_service
from app.services.docker_service import docker_service
from app.services.scheduler_service import scheduler_service

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])


def _enrich_job(
    job: BackupJob,
    db: Session,
    all_containers: list[dict] | None = None,
    last_records: dict[int, BackupRecord] | None = None,
) -> dict:
    """Add dynamic fields like matched containers, status, last/next run.

    When called from list_jobs, all_containers and last_records are pre-fetched
    in bulk (one Docker call + one DB query for the whole list). When called for
    a single job these are None and the individual lookups are performed instead.
    """
    label_key = job.label_key or "dvbm.job"
    label_value = job.label_value or job.name

    if all_containers is not None:
        # Match from the pre-fetched list — no Docker call needed
        container_names = [
            c["name"] for c in all_containers
            if c.get("labels", {}).get(label_key) == label_value
        ]
    else:
        containers = docker_service.find_containers_by_label(label_key, label_value)
        container_names = [c["name"] for c in containers]

    # Determine status from most recent backup record
    if last_records is not None:
        last_record: BackupRecord | None = last_records.get(job.id)
    else:
        last_record = (
            db.query(BackupRecord)
            .filter(BackupRecord.job_id == job.id)
            .order_by(BackupRecord.started_at.desc())
            .first()
        )
    if last_record:
        if last_record.status == "running":
            status = "running"
        elif last_record.status == "error":
            status = "error"
        else:
            status = "active" if job.enabled else "idle"
        last_run = last_record.started_at.isoformat() if last_record.started_at else None
    else:
        status = "active" if job.enabled else "idle"
        last_run = None

    # Next run from schedule
    next_run: str | None = None
    if job.schedule and job.schedule.cron and job.enabled:
        next_run = f"Scheduled ({job.schedule.cron})"

    return {
        "id": job.id,
        "name": job.name,
        "label_key": label_key,
        "label_value": label_value,
        "label": f"{label_key}={label_value}",
        "enabled": job.enabled,
        "timeout_seconds": job.timeout_seconds,
        "storage": job.storage,
        "schedule": job.schedule,
        "retention": job.retention,
        "containers": container_names,
        "status": status,
        "last_run": last_run,
        "next_run": next_run,
        "attention_reason": job.attention_reason,
        "attention_since": job.attention_since,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


@router.get("", response_model=List[BackupJobOut])
def list_jobs(db: Session = Depends(get_db)):
    jobs = db.query(BackupJob).all()
    if not jobs:
        return []

    # One Docker call for all containers (instead of one per job)
    all_containers = docker_service.list_containers(all=True)

    # One DB query for the most recent backup record per job (instead of one per job)
    subq = (
        db.query(
            BackupRecord.job_id,
            func.max(BackupRecord.started_at).label("max_started"),
        )
        .group_by(BackupRecord.job_id)
        .subquery()
    )
    last_records: dict[int, BackupRecord] = {
        r.job_id: r
        for r in db.query(BackupRecord).join(
            subq,
            (BackupRecord.job_id == subq.c.job_id)
            & (BackupRecord.started_at == subq.c.max_started),
        ).all()
    }

    queued_ids = backup_service.queued_job_ids

    results = []
    for j in jobs:
        enriched = _enrich_job(j, db, all_containers, last_records)
        if j.id in queued_ids and enriched["status"] not in ("running",):
            enriched["status"] = "queued"
        results.append(enriched)
    return results


@router.get("/{job_id}", response_model=BackupJobOut)
def get_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _enrich_job(job, db)


@router.post("", response_model=BackupJobOut, status_code=201)
def create_job(body: BackupJobCreate, db: Session = Depends(get_db)):
    if db.query(BackupJob).filter(BackupJob.name == body.name).first():
        raise HTTPException(status_code=409, detail=f"A job named '{body.name}' already exists")
    job = BackupJob(
        name=body.name,
        label_key=body.label_key,
        label_value=body.label_value or body.name,
        storage_id=body.storage_id,
        schedule_id=body.schedule_id,
        retention_id=body.retention_id,
        enabled=body.enabled,
        timeout_seconds=body.timeout_seconds,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    scheduler_service.sync_jobs()
    return _enrich_job(job, db)


@router.put("/{job_id}", response_model=BackupJobOut)
def update_job(job_id: int, body: BackupJobUpdate, db: Session = Depends(get_db)):
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if body.name is not None and body.name != job.name:
        if db.query(BackupJob).filter(BackupJob.name == body.name).first():
            raise HTTPException(status_code=409, detail=f"A job named '{body.name}' already exists")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(job, field, value)
    db.commit()
    db.refresh(job)
    scheduler_service.sync_jobs()
    return _enrich_job(job, db)


@router.delete("/{job_id}", status_code=204)
def delete_job(job_id: int, db: Session = Depends(get_db)):
    """Delete a job, keeping its backup history.

    Its backup records are detached (job_id set to NULL) rather than deleted, so
    the archives stay listed and restorable; each record keeps the job's name
    and the storage backend it was written to.
    """
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    activity = backup_service.job_activity(job.id)
    if activity is None:
        has_running_record = (
            db.query(BackupRecord.id)
            .filter(BackupRecord.job_id == job.id, BackupRecord.status == "running")
            .first()
            is not None
        )
        if has_running_record:
            activity = "running"
    if activity is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Job '{job.name}' has a backup {activity}. "
                "Wait for it to finish before deleting the job."
            ),
        )

    # Detach explicitly rather than relying on ON DELETE SET NULL, so this
    # works whether or not foreign key enforcement is on for the connection.
    db.query(BackupRecord).filter(BackupRecord.job_id == job.id).update(
        {
            BackupRecord.job_id: None,
            BackupRecord.job_name: job.name,
            # storage_id is left as is: every record already names the backend
            # its archive is on, and NULL means that backend was deleted.
            # Restores use these to stop the right containers once the job is
            # gone: the job's label as it is now, which is what the containers
            # carry now, not the one stored when each backup ran.
            BackupRecord.label_key: job.label_key or settings.DOCKER_LABEL_KEY,
            BackupRecord.label_value: job.label_value or job.name,
        },
        synchronize_session=False,
    )
    db.delete(job)
    db.commit()
    logger.info("Deleted job '%s'; its backup history was kept", job.name)
    scheduler_service.sync_jobs()


@router.post("/{job_id}/run")
def run_job_now(job_id: int, force: bool = Query(False), db: Session = Depends(get_db)):
    """Manually trigger a backup job.

    If a restore left the job's volumes incomplete (attention_reason set), a
    backup now could save broken data, so this answers 409 unless
    ``?force=true`` confirms it.
    """
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.attention_reason and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "job_needs_attention",
                "message": (
                    f"Job '{job.name}' needs attention: {job.attention_reason} "
                    "A backup now may save incomplete data. Confirm to run it anyway."
                ),
            },
        )
    if not backup_service.run_backup(job_id):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Job '{job.name}' already has a backup "
                f"{backup_service.job_activity(job_id) or 'running'}, so no second one was started."
            ),
        )
    return {"message": f"Backup job '{job.name}' triggered"}


@router.post("/{job_id}/acknowledge-attention")
def acknowledge_job_attention(job_id: int, db: Session = Depends(get_db)):
    """The user has fixed the job's volumes: resume scheduled backups and retention."""
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.attention_reason:
        job.attention_reason = None
        job.attention_since = None
        db.add(LogEntry(
            level="info", job_name=job.name,
            message="Marked as fixed: scheduled backups and retention resumed",
        ))
        db.commit()
    return {"message": f"Job '{job.name}' resumed"}


@router.post("/{job_id}/pause")
def pause_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job.enabled = False
    db.commit()
    scheduler_service.sync_jobs()
    return {"message": f"Job '{job.name}' paused"}


@router.post("/{job_id}/resume")
def resume_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job.enabled = True
    db.commit()
    scheduler_service.sync_jobs()
    return {"message": f"Job '{job.name}' resumed"}


@router.get("/{job_id}/stats", response_model=JobDetailStats)
def get_job_stats(job_id: int, db: Session = Depends(get_db)):
    """Per-job dashboard stats: success rate, backup history, schedule, logs."""
    job = db.get(BackupJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    enriched = _enrich_job(job, db)

    # SQLite returns naive datetimes, compare with naive UTC
    thirty_days_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    one_day_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)

    # All aggregated stats in a single SQL query — no Python loops over full record set
    agg = (
        db.query(
            func.count().label("total_backups"),
            func.coalesce(func.sum(BackupRecord.size_bytes), 0).label("total_size"),
            func.avg(BackupRecord.duration_seconds).label("avg_duration"),
            func.sum(case((BackupRecord.started_at >= thirty_days_ago, 1), else_=0)).label("total_recent"),
            func.sum(case((
                (BackupRecord.started_at >= thirty_days_ago) & (BackupRecord.status == "success"), 1
            ), else_=0)).label("success_recent"),
            func.sum(case((
                (BackupRecord.started_at >= one_day_ago) & BackupRecord.status.in_(["error", "warning"]), 1
            ), else_=0)).label("errors_24h"),
        )
        .filter(BackupRecord.job_id == job.id)
        .one()
    )

    total_backups = agg.total_backups or 0
    total_size = agg.total_size or 0
    avg_duration = round(float(agg.avg_duration), 1) if agg.avg_duration is not None else None
    total_recent = agg.total_recent or 0
    success_recent = agg.success_recent or 0
    errors_24h = agg.errors_24h or 0
    success_rate = round((success_recent / total_recent * 100) if total_recent > 0 else -1.0, 1)

    # Recent backup records (last 20 only — no full table scan)
    recent_backups = (
        db.query(BackupRecord)
        .filter(BackupRecord.job_id == job.id)
        .order_by(BackupRecord.started_at.desc())
        .limit(20)
        .all()
    )

    # Recent logs for this job
    logs = (
        db.query(LogEntry)
        .filter(LogEntry.job_name == job.name)
        .order_by(LogEntry.created_at.desc())
        .limit(50)
        .all()
    )

    # Schedule info
    schedule_info = None
    if job.schedule:
        next_run = None
        try:
            parts = job.schedule.cron.strip().split()
            if len(parts) == 5:
                trigger = CronTrigger(
                    minute=parts[0], hour=parts[1], day=parts[2],
                    month=parts[3], day_of_week=parts[4],
                )
                next_fire = trigger.get_next_fire_time(None, datetime.now(timezone.utc))
                if next_fire:
                    next_run = next_fire.isoformat()
        except Exception:
            logger.debug("Could not compute next run for cron %r", job.schedule.cron, exc_info=True)
        schedule_info = {
            "name": job.schedule.name,
            "cron": job.schedule.cron,
            "next_run": next_run,
        }

    return JobDetailStats(
        job=enriched,
        success_rate_30d=success_rate,
        total_backups=total_backups,
        total_size_bytes=total_size,
        avg_duration_seconds=avg_duration,
        errors_24h=errors_24h,
        recent_backups=recent_backups,
        logs=logs,
        schedule_info=schedule_info,
    )
