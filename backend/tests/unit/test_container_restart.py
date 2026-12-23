"""Only containers a backup stopped itself may be started again."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest


class _Docker:
    """A running "app" and an "extra" the user has stopped, both matching the job."""

    def __init__(self):
        self.status = {"app": "running", "extra": "exited"}

    def list_containers(self, *a, **k):
        return [{"id": n, "name": n, "status": s} for n, s in self.status.items()]

    find_containers_by_label = list_containers

    def get_container_volumes(self, cid):
        return [{"name": "db"}]

    def stop_containers(self, ids, *a, **k):
        stopped = [i for i in ids if self.status[i] == "running"]
        self.status.update(dict.fromkeys(stopped, "exited"))
        return stopped

    def start_containers(self, ids):
        self.status.update(dict.fromkeys(ids, "running"))
        return list(ids)

    def export_volume(self, name, dest_dir, owner=None):
        raise RuntimeError("no export")


@pytest.fixture
def job_id():
    from app.database import SessionLocal, init_db
    from app.models import BackupJob, BackupRecord, StorageBackend

    init_db()
    db = SessionLocal()
    storage = StorageBackend(name="restart-store", type="localfs", config_json="{}")
    db.add(storage)
    db.commit()
    job = BackupJob(name="restartjob", storage_id=storage.id, label_key="dvbm.job", label_value="restartjob")
    db.add(job)
    db.commit()
    try:
        yield job.id
    finally:
        db.query(BackupRecord).filter(BackupRecord.job_id == job.id).delete()
        db.delete(job)
        db.commit()
        db.delete(storage)
        db.commit()
        db.close()


class _Killed(BaseException):
    """Ends the worker without running its error handling."""


@pytest.mark.parametrize("recovery", ["startup", "timeout"])
def test_recovery_does_not_start_a_container_the_user_had_stopped(job_id, recovery):
    import app.main as main_module
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    docker = _Docker()
    recorded = []

    def stop_then_die(ids, *a, **k):
        db = SessionLocal()
        recorded.append(db.query(BackupRecord).filter(BackupRecord.job_id == job_id).one().containers_stopped)
        db.close()
        _Docker.stop_containers(docker, ids)
        raise _Killed

    with patch("app.services.docker_service.docker_service", docker), \
         patch("app.services.notification_service.notification_service.notify_event"):
        with patch.object(docker, "stop_containers", stop_then_die), pytest.raises(_Killed):
            backup_service._run_backup(job_id)
        assert docker.status == {"app": "exited", "extra": "exited"}

        db = SessionLocal()
        record_id = db.query(BackupRecord).filter(BackupRecord.job_id == job_id).one().id
        db.close()
        if recovery == "startup":
            main_module._recover_interrupted_jobs()
        else:
            backup_service._mark_backup_incomplete(record_id, "Job timed out after 1s")

    # Recorded before stopping, so a crash in between is covered too.
    assert json.loads(recorded[0]) == ["app"]
    assert docker.status == {"app": "running", "extra": "exited"}


def test_record_drops_a_container_that_stopped_on_its_own_first(job_id):
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    docker = _Docker()
    with patch("app.services.docker_service.docker_service", docker), \
         patch.object(docker, "stop_containers", lambda ids: []), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_backup(job_id)
    db = SessionLocal()
    record = db.query(BackupRecord).filter(BackupRecord.job_id == job_id).one()
    assert json.loads(record.containers_stopped) == []
    db.close()
