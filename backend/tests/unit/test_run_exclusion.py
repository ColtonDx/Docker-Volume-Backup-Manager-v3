"""One run per job at a time, and never two runs on the same volume."""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest


@pytest.fixture
def service():
    """A service with three slots whose jobs' volumes and workers are faked.

    ``volumes[job_id]`` is what the job's containers use; a run lasts until
    ``finish(job_id)``. Restores are keyed by backup id in the same way.
    """
    from app.services.backup_service import BackupService

    svc = BackupService()
    svc._semaphore = threading.Semaphore(3)
    svc.volumes, svc.started, svc.done = {}, [], {}

    def run(entity_id, kind, task_id=None):
        svc.started.append(entity_id)
        assert svc.done.setdefault(entity_id, threading.Event()).wait(10)
        if entity_id == 666:
            raise RuntimeError("worker could not be run")

    svc.finish = lambda i: svc.done.setdefault(i, threading.Event()).set()
    with patch.object(svc, "_run_with_timeout", run), \
         patch.object(svc, "_backup_volumes", lambda i: svc.volumes[i]), \
         patch.object(svc, "_restore_volumes", lambda i, task_id: svc.volumes[i]):
        yield svc
        for i in svc.volumes:
            svc.finish(i)
        _wait(lambda: not svc._claims)


def _wait(check):
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _settled(svc, *expected):
    """Exactly *expected* have started, in order, and nothing else follows."""
    _wait(lambda: len(svc.started) >= len(expected))
    time.sleep(0.1)
    assert svc.started == list(expected)


def test_a_job_runs_once_at_a_time(service):
    service.volumes = {1: {"db"}, 2: {"db"}}
    assert service.run_backup(1)
    _settled(service, 1)
    assert not service.run_backup(1)  # running
    assert service.run_backup(2)
    assert not service.run_backup(2)  # queued behind 1
    service.finish(1)
    _settled(service, 1, 2)
    _wait(lambda: service.job_activity(1) is None)
    assert service.run_backup(1)


def test_runs_on_the_same_volume_wait_and_others_do_not(service):
    service.volumes = {1: {"db", "files"}, 2: {"files"}, 3: {"other"}, 4: {"files", "x"}}
    service.run_backup(1)
    _settled(service, 1)
    service.restore_backup(2)
    _wait(lambda: len(service._claims) == 2)
    service.run_backup(4)
    service.run_backup(3)
    _settled(service, 1, 3)
    service.finish(1)
    _settled(service, 1, 3, 2)  # the restore asked first
    service.finish(2)
    _settled(service, 1, 3, 2, 4)


def test_unknown_volumes_wait_for_everything(service):
    service.volumes = {1: {"db"}, 2: None, 3: {"other"}}
    service.run_backup(1)
    _settled(service, 1)
    service.run_backup(2)
    _wait(lambda: len(service._claims) == 2)
    service.run_backup(3)
    _settled(service, 1)
    service.finish(1)
    _settled(service, 1, 2)
    service.finish(2)
    _settled(service, 1, 2, 3)


def test_volumes_that_changed_during_the_wait_are_claimed(service):
    service.volumes = {1: {"db"}, 2: {"db"}, 3: {"new"}}
    service.run_backup(1)
    service.run_backup(3)
    _wait(lambda: len(service.started) == 2)
    service.run_backup(2)
    _wait(lambda: len(service._claims) == 3)
    service.volumes[2] = {"new"}  # its container was re-created meanwhile
    service.finish(1)
    time.sleep(0.1)
    assert 2 not in service.started
    service.finish(3)
    _wait(lambda: 2 in service.started)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_failed_run_leaves_nothing_locked(service):
    service.volumes = {666: {"db"}, 2: {"db"}}
    service.run_backup(666)
    service.run_backup(2)
    service.finish(666)
    _wait(lambda: 2 in service.started)
    assert service.job_activity(666) is None


@pytest.fixture
def job():
    from app.database import SessionLocal, init_db
    from app.models import BackupJob, LogEntry, StorageBackend

    init_db()
    db = SessionLocal()
    storage = StorageBackend(name="once-store", type="localfs", config_json="{}")
    db.add(storage)
    db.commit()
    row = BackupJob(name="oncejob", storage_id=storage.id, label_key="dvbm.job", label_value="oncejob")
    db.add(row)
    db.commit()
    yield row, db
    db.query(LogEntry).filter_by(job_name="oncejob").delete()
    db.delete(row)
    db.commit()
    db.delete(storage)
    db.commit()
    db.close()


def test_second_run_is_refused_or_skipped_with_a_message(job):
    from fastapi.testclient import TestClient

    from app.auth import create_access_token
    from app.main import app
    from app.models import LogEntry
    from app.services.backup_service import backup_service
    from app.services.scheduler_service import SchedulerService

    row, db = job
    with patch.object(backup_service, "_active", {row.id}), \
         patch.object(backup_service, "_do_backup") as run:
        res = TestClient(app).post(
            f"/api/jobs/{row.id}/run?force=true",
            headers={"Authorization": f"Bearer {create_access_token()}"},
        )
        SchedulerService._run_backup(row.id)
    run.assert_not_called()
    assert res.status_code == 409
    assert res.json()["detail"].startswith("Job 'oncejob' already has a backup running")
    entry = db.query(LogEntry).filter_by(job_name="oncejob").one()
    assert entry.level == "warning" and "Scheduled backup skipped" in entry.message
