"""Deleting a job keeps its backup history (no Docker needed).

Covers DELETE /api/jobs/{id} with existing records, the 409 for a job with a
backup in flight, listing/restoring records whose job is gone, and migration 5
on a database created with the old backup_records schema.
"""

from __future__ import annotations

import json
import sqlite3
import tarfile
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event


# ----------------------------------------------------------------------
# API fixtures
# ----------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from app.auth import get_current_user
    from app.database import init_db
    from app.main import app

    init_db()
    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        # No lifespan context: the scheduler and Docker are not needed here.
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


_counter = iter(range(1, 1_000_000))


@pytest.fixture
def seeded(client):
    """A storage backend and a job with three records; removed afterwards."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, StorageBackend

    n = next(_counter)
    db = SessionLocal()
    storage = StorageBackend(
        name=f"del-store-{n}", type="localfs",
        config_json=json.dumps({"path": "/local-backups"}),
    )
    db.add(storage)
    db.commit()
    # A custom label, so a restore that guessed from the job name would miss.
    job = BackupJob(
        name=f"del-job-{n}", storage_id=storage.id,
        label_key="custom.backup", label_value=f"custom-{n}",
    )
    db.add(job)
    db.commit()

    now = datetime.now(timezone.utc)
    record_ids = []
    for i, status in enumerate(["success", "success", "error"]):
        rec = BackupRecord(
            job_id=job.id,
            job_name=job.name,
            storage_id=storage.id,
            status=status,
            started_at=now - timedelta(hours=i + 1),
            completed_at=now - timedelta(hours=i + 1) + timedelta(minutes=1),
            storage_path=f"/local-backups/{job.name}_2026120{i + 1}_120000.tar.gz",
            size_bytes=1000 + i,
            volumes_backed_up=json.dumps([f"vol-{n}"]),
            containers_stopped="[]",
        )
        db.add(rec)
        db.commit()
        record_ids.append(rec.id)

    info = {"job_id": job.id, "job_name": job.name, "storage_id": storage.id,
            "label": ("custom.backup", f"custom-{n}"), "record_ids": record_ids}
    try:
        yield info
    finally:
        db.query(BackupRecord).filter(BackupRecord.id.in_(record_ids)).delete(
            synchronize_session=False
        )
        db.query(BackupJob).filter(BackupJob.id == info["job_id"]).delete(
            synchronize_session=False
        )
        db.commit()
        db.query(BackupRecord).filter(BackupRecord.storage_id == info["storage_id"]).delete(
            synchronize_session=False
        )
        db.query(BackupJob).filter(BackupJob.storage_id == info["storage_id"]).delete(
            synchronize_session=False
        )
        db.commit()
        db.query(StorageBackend).filter(StorageBackend.id == info["storage_id"]).delete(
            synchronize_session=False
        )
        db.commit()
        db.close()


def _records(ids):
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    try:
        return [
            {"id": r.id, "job_id": r.job_id, "job_name": r.job_name, "storage_id": r.storage_id,
             "label": (r.label_key, r.label_value), "status": r.status,
             "error_message": r.error_message}
            for r in db.query(BackupRecord).filter(BackupRecord.id.in_(ids)).order_by(BackupRecord.id)
        ]
    finally:
        db.close()


# ----------------------------------------------------------------------
# DELETE /api/jobs/{id}
# ----------------------------------------------------------------------

def test_delete_job_with_records_keeps_history(client, seeded):
    res = client.delete(f"/api/jobs/{seeded['job_id']}")
    assert res.status_code == 204, res.text

    assert client.get(f"/api/jobs/{seeded['job_id']}").status_code == 404

    rows = _records(seeded["record_ids"])
    assert len(rows) == 3, "backup records were deleted with the job"
    for row in rows:
        assert row["job_id"] is None
        assert row["job_name"] == seeded["job_name"]
        assert row["storage_id"] == seeded["storage_id"]
        assert row["label"] == seeded["label"]


def test_delete_job_detaches_even_without_fk_enforcement(client, seeded):
    """The explicit detach in delete_job must not depend on PRAGMA foreign_keys."""
    from app.database import engine

    def _fk_off(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=OFF")

    event.listen(engine, "connect", _fk_off)
    engine.dispose()  # so the next checkout runs the listener
    try:
        res = client.delete(f"/api/jobs/{seeded['job_id']}")
    finally:
        event.remove(engine, "connect", _fk_off)
        engine.dispose()
    assert res.status_code == 204, res.text
    assert all(r["job_id"] is None for r in _records(seeded["record_ids"]))


def test_records_of_deleted_job_are_listed_and_restorable(client, seeded):
    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204

    listed = {b["id"]: b for b in client.get("/api/backups?limit=500").json()}
    for rid in seeded["record_ids"]:
        assert rid in listed, "a kept record is missing from GET /backups"
        assert listed[rid]["job_id"] is None
        assert listed[rid]["job_name"] == seeded["job_name"]

    one = client.get(f"/api/backups/{seeded['record_ids'][0]}")
    assert one.status_code == 200
    assert one.json()["job_name"] == seeded["job_name"]

    # The dashboard serialises the same records.
    assert client.get("/api/dashboard").status_code == 200

    with patch("app.routers.backups.backup_service.restore_backup") as restore:
        res = client.post(f"/api/backups/{seeded['record_ids'][0]}/restore")
    assert res.status_code == 200, res.text
    # The second argument is the restore task tracking it in the job queue.
    restore.assert_called_once_with(seeded["record_ids"][0], res.json()["restore_id"])


def test_restore_of_deleted_job_record_uses_record_storage(client, seeded):
    """_run_restore must find the archive through the record's own storage."""
    from app.services.backup_service import backup_service

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204

    calls = []

    def fake_download(storage_type, config, remote_path, local_path):
        calls.append((storage_type, config, remote_path))
        raise RuntimeError("stop here")

    with patch("app.services.storage_service.storage_service.download", fake_download), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(seeded["record_ids"][0])

    assert calls == [(
        "localfs", {"path": "/local-backups"},
        f"/local-backups/{seeded['job_name']}_20261201_120000.tar.gz",
    )]


def _fake_download(storage_type, config, remote_path, local_path):
    """An archive holding the volumes of the record stored at *remote_path*."""
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    volumes = db.query(BackupRecord).filter_by(storage_path=remote_path).first().volumes_backed_up
    db.close()
    with tarfile.open(local_path, "w:gz") as tar:
        for name in json.loads(volumes):
            root = tarfile.TarInfo(name)
            root.type = tarfile.DIRTYPE
            tar.addfile(root)


def test_restore_of_deleted_job_uses_stored_custom_label(client, seeded):
    """With the job gone, the restore stops containers by the label stored on
    the record, not by a guess from the job name."""
    from app.services.backup_service import backup_service

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204

    looked_up = []

    def fake_find(key, value, **kw):
        looked_up.append((key, value))
        raise RuntimeError("stop here")

    with patch("app.services.storage_service.storage_service.download", _fake_download), \
         patch("app.services.docker_service.docker_service.find_containers_by_label", fake_find), \
         patch("app.services.docker_service.docker_service.stop_containers") as stop, \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(seeded["record_ids"][0])

    assert looked_up == [seeded["label"]]
    stop.assert_not_called()


def test_restore_after_label_change_and_delete_uses_current_label(client, seeded):
    """The job's label changed after the backups ran; deleting the job stores
    the label the containers carry now, and the restore stops by that one."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord
    from app.services.backup_service import backup_service

    db = SessionLocal()
    db.query(BackupRecord).filter(BackupRecord.id.in_(seeded["record_ids"])).update(
        {BackupRecord.label_key: "old.key", BackupRecord.label_value: "old-value"},
        synchronize_session=False,
    )
    job = db.get(BackupJob, seeded["job_id"])
    job.label_value = "relabelled"
    db.commit()
    db.close()

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    assert all(r["label"] == ("custom.backup", "relabelled") for r in _records(seeded["record_ids"]))

    looked_up = []

    def fake_find(key, value, **kw):
        looked_up.append((key, value))
        raise RuntimeError("stop here")

    with patch("app.services.storage_service.storage_service.download", _fake_download), \
         patch("app.services.docker_service.docker_service.find_containers_by_label", fake_find), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(seeded["record_ids"][0])
    assert looked_up == [("custom.backup", "relabelled")]


def test_restore_also_stops_recorded_containers(client, seeded):
    """Running containers named in containers_stopped are stopped too (union
    with the label match, de-duplicated) and restarted afterwards."""
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    rid = seeded["record_ids"][0]
    db = SessionLocal()
    db.get(BackupRecord, rid).containers_stopped = json.dumps(["app-a", "app-b", "app-gone"])
    db.commit()
    db.close()

    by_label = [
        {"id": "bb", "name": "app-b", "status": "running"},
        {"id": "dd", "name": "labelled-stopped", "status": "exited"},
    ]
    running = [
        {"id": "aa", "name": "app-a", "status": "running"},
        {"id": "bb", "name": "app-b", "status": "running"},
        {"id": "zz", "name": "unrelated", "status": "running"},
    ]
    with patch("app.services.storage_service.storage_service.download", _fake_download), \
         patch("app.services.docker_service.docker_service.find_containers_by_label",
               return_value=by_label), \
         patch("app.services.docker_service.docker_service.import_volume", return_value=True), \
         patch("app.services.docker_service.docker_service.list_containers",
               return_value=running) as list_containers, \
         patch("app.services.docker_service.docker_service.running_containers_using_volume",
               return_value=[]), \
         patch("app.services.docker_service.docker_service.stop_containers",
               side_effect=lambda ids: list(ids)) as stop, \
         patch("app.services.docker_service.docker_service.start_containers") as start, \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(rid)

    list_containers.assert_called_once_with(all=False, strict=True)
    stop.assert_called_once_with(["bb", "aa"])
    start.assert_called_once_with(["bb", "aa"])


def test_restore_of_detached_record_without_label_is_refused(client, seeded):
    """No stored label and no job: refuse rather than guess the containers."""
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    rid = seeded["record_ids"][0]
    db = SessionLocal()
    rec = db.get(BackupRecord, rid)
    rec.label_key = None
    rec.label_value = None
    db.commit()
    db.close()

    with patch("app.routers.backups.backup_service.restore_backup") as restore:
        res = client.post(f"/api/backups/{rid}/restore")
    assert res.status_code == 409
    assert "cannot be restored safely" in res.json()["detail"]
    restore.assert_not_called()

    # The worker refuses too, before downloading or touching any container.
    with patch("app.services.storage_service.storage_service.download") as download, \
         patch("app.services.docker_service.docker_service.find_containers_by_label") as find, \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(rid)
    download.assert_not_called()
    find.assert_not_called()


def test_delete_job_with_running_record_is_refused(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    rec = db.get(BackupRecord, seeded["record_ids"][0])
    rec.status = "running"
    db.commit()
    db.close()

    res = client.delete(f"/api/jobs/{seeded['job_id']}")
    assert res.status_code == 409
    assert "running" in res.json()["detail"]
    assert client.get(f"/api/jobs/{seeded['job_id']}").status_code == 200
    assert all(r["job_id"] == seeded["job_id"] for r in _records(seeded["record_ids"]))


def test_delete_job_with_queued_backup_is_refused(client, seeded):
    from app.services.backup_service import backup_service

    with backup_service._queue_lock:
        backup_service._queued.add(seeded["job_id"])
    try:
        res = client.delete(f"/api/jobs/{seeded['job_id']}")
    finally:
        with backup_service._queue_lock:
            backup_service._queued.discard(seeded["job_id"])
    assert res.status_code == 409
    assert "queued" in res.json()["detail"]


def test_delete_job_while_worker_active_is_refused(client, seeded):
    from app.services.backup_service import backup_service

    with backup_service._queue_lock:
        backup_service._active.add(seeded["job_id"])
    try:
        res = client.delete(f"/api/jobs/{seeded['job_id']}")
    finally:
        with backup_service._queue_lock:
            backup_service._active.discard(seeded["job_id"])
    assert res.status_code == 409


# ----------------------------------------------------------------------
# A run's record is created by the parent and found by id
# ----------------------------------------------------------------------

class _FakeProcess:
    def __init__(self, exitcode, start_error=None):
        self.exitcode = exitcode
        self._start_error = start_error

    def start(self):
        if self._start_error is not None:
            raise self._start_error

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False


def _fake_ctx(exitcode, calls, before_exit=None, start_error=None):
    class _Ctx:
        def Process(self, target, args, daemon):  # noqa: N802 - mirrors multiprocessing
            calls.append(args)
            if before_exit:
                before_exit(args)
            return _FakeProcess(exitcode, start_error)
    return _Ctx()


def _finish_record(args):
    """What a worker that did its job leaves behind."""
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    rec = db.get(BackupRecord, args[1])
    rec.status = "success"
    db.commit()
    db.close()


def test_parent_creates_running_record_and_passes_its_id(client, seeded):
    from app.services.backup_service import backup_service

    calls = []
    with patch("app.services.backup_service.multiprocessing.get_context",
               return_value=_fake_ctx(0, calls, _finish_record)):
        backup_service._run_with_timeout(seeded["job_id"], kind="backup")

    assert len(calls) == 1
    job_id, record_id = calls[0]
    assert job_id == seeded["job_id"]
    seeded["record_ids"].append(record_id)
    (row,) = _records([record_id])
    assert row["status"] == "success", "a finished worker's result was overwritten"
    assert row["job_name"] == seeded["job_name"]
    assert row["storage_id"] == seeded["storage_id"]
    assert row["label"] == seeded["label"]


def test_worker_exiting_0_without_result_does_not_leave_running_record(client, seeded):
    from app.services.backup_service import backup_service

    calls = []
    with patch("app.services.backup_service.multiprocessing.get_context",
               return_value=_fake_ctx(0, calls)), \
         patch.object(backup_service, "_restart_recorded_containers") as restart, \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_with_timeout(seeded["job_id"], kind="backup")

    record_id = calls[0][1]
    seeded["record_ids"].append(record_id)
    (row,) = _records([record_id])
    assert row["status"] == "error"
    assert row["error_message"] == "Worker ended without recording a result"
    # The worker's own finally restarted what it stopped; restarting again by
    # recorded name could start containers the user has stopped since.
    restart.assert_not_called()
    # And the job is deletable again.
    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204


def test_worker_start_failure_marks_record_failed(client, seeded):
    from app.services.backup_service import backup_service

    calls = []
    with patch("app.services.backup_service.multiprocessing.get_context",
               return_value=_fake_ctx(None, calls, start_error=OSError("no spawn"))), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_with_timeout(seeded["job_id"], kind="backup")  # must not raise

    record_id = calls[0][1]
    seeded["record_ids"].append(record_id)
    (row,) = _records([record_id])
    assert row["status"] == "error"
    assert "Could not start worker process: no spawn" in row["error_message"]


def test_worker_failure_before_loading_record_still_marks_it(client, seeded):
    """An exception before the parent-created record is loaded (here: the
    first DB read fails) must still mark that record, found by id."""
    from sqlalchemy.orm import Session

    from app.database import SessionLocal
    from app.models import BackupJob
    from app.services.backup_service import backup_service

    db = SessionLocal()
    record_id = backup_service._create_running_record(db, db.get(BackupJob, seeded["job_id"])).id
    db.close()
    seeded["record_ids"].append(record_id)

    real_get = Session.get
    state = {"failed": False}

    def flaky_get(self, *args, **kwargs):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("database hiccup")
        return real_get(self, *args, **kwargs)

    with patch.object(Session, "get", flaky_get), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_backup(seeded["job_id"], record_id)

    (row,) = _records([record_id])
    assert row["status"] == "error"
    assert "database hiccup" in row["error_message"]


def test_crashed_worker_record_is_marked_after_job_was_deleted(client, seeded):
    """The job is deleted (record detached) while the worker runs; the parent
    must still mark this run's record failed and restart its containers."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord
    from app.services.backup_service import backup_service

    def delete_job_mid_run(args):
        # What delete_job does, bypassing its in-flight check to model the race.
        db = SessionLocal()
        db.query(BackupRecord).filter(BackupRecord.job_id == args[0]).update(
            {BackupRecord.job_id: None}, synchronize_session=False
        )
        db.query(BackupJob).filter(BackupJob.id == args[0]).delete(synchronize_session=False)
        db.commit()
        db.close()

    calls = []
    with patch("app.services.backup_service.multiprocessing.get_context",
               return_value=_fake_ctx(1, calls, delete_job_mid_run)), \
         patch.object(backup_service, "_restart_recorded_containers") as restart, \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_with_timeout(seeded["job_id"], kind="backup")

    record_id = calls[0][1]
    seeded["record_ids"].append(record_id)
    (row,) = _records([record_id])
    assert row["job_id"] is None
    assert row["status"] == "error"
    assert "exited abnormally" in row["error_message"]
    restart.assert_called_once()


def test_worker_marks_parent_record_failed_if_job_is_gone(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupJob
    from app.services.backup_service import backup_service

    db = SessionLocal()
    job = db.get(BackupJob, seeded["job_id"])
    record_id = backup_service._create_running_record(db, job).id
    db.close()
    seeded["record_ids"].append(record_id)

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 409  # record running

    db = SessionLocal()
    db.query(BackupJob).filter(BackupJob.id == seeded["job_id"]).delete(synchronize_session=False)
    db.commit()
    db.close()

    backup_service._run_backup(seeded["job_id"], record_id)
    (row,) = _records([record_id])
    assert row["status"] == "error"
    assert "deleted" in row["error_message"]


# ----------------------------------------------------------------------
# Storage deletion and import with kept history
# ----------------------------------------------------------------------

def test_delete_storage_used_by_job_is_refused(client, seeded):
    res = client.delete(f"/api/storages/{seeded['storage_id']}")
    assert res.status_code == 409
    assert seeded["job_name"] in res.json()["detail"]


def test_delete_storage_with_kept_history_is_refused(client, seeded):
    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204

    res = client.delete(f"/api/storages/{seeded['storage_id']}")
    assert res.status_code == 409
    detail = res.json()["detail"]
    # Only the two successful records hold an archive; the error row does not count.
    assert detail["code"] == "storage_has_backups"
    assert detail["backup_count"] == 2
    assert "no longer be restored" in detail["message"]

    # Once the restorable records are deleted, the backend can go; the error
    # row stays in history, detached from it.
    with patch("app.services.storage_service.storage_service.delete_remote"):
        for rid in seeded["record_ids"][:2]:
            res = client.delete(f"/api/backups/{rid}")
            assert res.status_code == 200
            assert res.json() == {"archive_deleted": True, "storage_missing": False}
    assert client.delete(f"/api/storages/{seeded['storage_id']}").status_code == 204
    (row,) = _records([seeded["record_ids"][2]])
    assert row["storage_id"] is None and row["status"] == "error"


def test_delete_storage_with_only_failed_records_is_allowed(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    db = SessionLocal()
    db.query(BackupRecord).filter(BackupRecord.id.in_(seeded["record_ids"])).update(
        {BackupRecord.status: "error"}, synchronize_session=False
    )
    db.commit()
    db.close()

    assert client.delete(f"/api/storages/{seeded['storage_id']}").status_code == 204
    assert all(r["storage_id"] is None for r in _records(seeded["record_ids"]))


def test_force_delete_storage_detaches_restorable_records(client, seeded):
    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204

    res = client.delete(f"/api/storages/{seeded['storage_id']}?force=true")
    assert res.status_code == 204, res.text

    rows = _records(seeded["record_ids"])
    assert len(rows) == 3, "force delete removed history"
    assert all(r["storage_id"] is None for r in rows)

    listed = {b["id"] for b in client.get("/api/backups?limit=500").json()}
    assert set(seeded["record_ids"]) <= listed

    # They can no longer be restored, and say why.
    res = client.post(f"/api/backups/{seeded['record_ids'][0]}/restore")
    assert res.status_code == 409
    assert "storage backend" in res.json()["detail"]

    # Deleting such a record only removes the row (nothing to delete remotely).
    with patch("app.services.storage_service.storage_service.delete_remote") as rm:
        res = client.delete(f"/api/backups/{seeded['record_ids'][0]}")
    assert res.status_code == 200
    assert res.json() == {"archive_deleted": False, "storage_missing": True}
    rm.assert_not_called()

    # A record without an archive: nothing deleted, and its storage is not "missing".
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    db.get(BackupRecord, seeded["record_ids"][2]).storage_path = None
    db.commit()
    db.close()
    res = client.delete(f"/api/backups/{seeded['record_ids'][2]}")
    assert res.json() == {"archive_deleted": False, "storage_missing": False}


def test_delete_job_does_not_reattach_records_to_its_current_storage(client, seeded):
    """Records detached from a force-deleted backend stay unrestorable; deleting
    the job must not point them at the job's current (different) storage."""
    from app.database import SessionLocal
    from app.models import BackupRecord

    rid = seeded["record_ids"][0]
    db = SessionLocal()
    db.get(BackupRecord, rid).storage_id = None  # as a forced storage delete leaves it
    db.commit()
    db.close()

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    (row,) = _records([rid])
    assert row["storage_id"] is None


def test_delete_storage_with_running_backup_is_refused_even_with_force(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    db = SessionLocal()
    db.get(BackupRecord, seeded["record_ids"][2]).status = "running"
    db.commit()
    db.close()

    for url in (f"/api/storages/{seeded['storage_id']}",
                f"/api/storages/{seeded['storage_id']}?force=true"):
        res = client.delete(url)
        assert res.status_code == 409
        assert "still running" in res.json()["detail"]
    assert all(r["storage_id"] == seeded["storage_id"] for r in _records(seeded["record_ids"]))


def test_force_does_not_override_jobs_using_storage(client, seeded):
    res = client.delete(f"/api/storages/{seeded['storage_id']}?force=true")
    assert res.status_code == 409
    assert seeded["job_name"] in res.json()["detail"]


def _import_with_files(client, job_id, paths):
    files = [{"path": p, "name": p.rsplit("/", 1)[-1], "size": 10} for p in paths]
    with patch("app.services.storage_service.storage_service.list_files", return_value=files):
        res = client.post(f"/api/backups/import?job_id={job_id}")
    assert res.status_code == 200, res.text
    return res.json()


def test_import_skips_kept_archives_of_same_job_on_same_storage(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupJob

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    db = SessionLocal()
    job = BackupJob(name=seeded["job_name"], storage_id=seeded["storage_id"],
                    label_key="dvbm.job", label_value="")
    db.add(job)
    db.commit()
    new_id = job.id
    db.close()

    paths = [f"/local-backups/{seeded['job_name']}_20261201_120000.tar.gz"]
    out = _import_with_files(client, new_id, paths)
    assert (out["imported"], out["skipped"]) == (0, 1)


def test_import_on_other_storage_is_not_deduped_against_kept_history(client, seeded):
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, StorageBackend

    assert client.delete(f"/api/jobs/{seeded['job_id']}").status_code == 204
    db = SessionLocal()
    other = StorageBackend(name=f"other-{seeded['job_id']}", type="localfs",
                           config_json=json.dumps({"path": "/local-backups"}))
    db.add(other)
    db.commit()
    job = BackupJob(name=seeded["job_name"], storage_id=other.id,
                    label_key="dvbm.job", label_value="")
    db.add(job)
    db.commit()
    new_id, other_id = job.id, other.id
    db.close()

    try:
        paths = [f"/local-backups/{seeded['job_name']}_20261201_120000.tar.gz"]
        out = _import_with_files(client, new_id, paths)
        assert (out["imported"], out["skipped"]) == (1, 0)
        db = SessionLocal()
        rec = db.query(BackupRecord).filter(BackupRecord.job_id == new_id).one()
        assert (rec.storage_id, rec.label_key, rec.label_value) == (
            other_id, "dvbm.job", seeded["job_name"]
        )
        db.close()
    finally:
        db = SessionLocal()
        db.query(BackupRecord).filter(BackupRecord.job_id == new_id).delete(
            synchronize_session=False
        )
        db.query(BackupJob).filter(BackupJob.id == new_id).delete(synchronize_session=False)
        db.commit()
        db.query(StorageBackend).filter(StorageBackend.id == other_id).delete(
            synchronize_session=False
        )
        db.commit()
        db.close()


def test_new_records_store_job_name_and_storage(client, seeded):
    """_run_backup fills job_name/storage_id on the record it creates."""
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    with patch(
        "app.services.docker_service.docker_service.find_containers_by_label",
        return_value=[],
    ), patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_backup(seeded["job_id"])

    db = SessionLocal()
    try:
        rec = (
            db.query(BackupRecord)
            .filter(BackupRecord.job_id == seeded["job_id"])
            .order_by(BackupRecord.id.desc())
            .first()
        )
        seeded["record_ids"].append(rec.id)
        assert rec.status == "error"  # no matching containers
        assert rec.job_name == seeded["job_name"]
        assert rec.storage_id == seeded["storage_id"]
        assert (rec.label_key, rec.label_value) == seeded["label"]
    finally:
        db.close()


# ----------------------------------------------------------------------
# Migration 5 on an old-schema database
# ----------------------------------------------------------------------

_OLD_RECORDS_DDL = """
CREATE TABLE backup_records (
    id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    status VARCHAR NOT NULL,
    size_bytes BIGINT,
    duration_seconds FLOAT,
    file_path VARCHAR,
    storage_path VARCHAR,
    started_at DATETIME NOT NULL,
    completed_at DATETIME,
    error_message TEXT,
    containers_stopped TEXT,
    volumes_backed_up TEXT,
    PRIMARY KEY (id),
    FOREIGN KEY(job_id) REFERENCES backup_jobs (id)
)
"""


def _fk_engine(path):
    eng = create_engine(f"sqlite:///{path}")

    @event.listens_for(eng, "connect")
    def _pragmas(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return eng


def _make_old_db(path):
    """A database as the previous release left it: migrations 1-4 applied and
    backup_records with the old NOT NULL job_id, plus one orphan record whose
    job had been deleted while foreign keys were not enforced."""
    from app import models  # noqa: F401
    from app.database import Base, MIGRATIONS

    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()

    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE backup_records")
    conn.execute(_OLD_RECORDS_DDL)
    conn.execute("CREATE INDEX ix_backup_records_job_id ON backup_records (job_id)")
    conn.execute("CREATE INDEX ix_backup_records_started_at ON backup_records (started_at)")
    conn.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
        "description TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    for version, desc, _fn in MIGRATIONS:
        if version <= 4:
            conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?, '2026-01-01T00:00:00')",
                (version, desc),
            )
    conn.execute("INSERT INTO storage_backends (id, name, type, config_json) VALUES (1, 's1', 'localfs', '{}')")
    conn.execute("INSERT INTO storage_backends (id, name, type, config_json) VALUES (2, 's2', 'localfs', '{}')")
    conn.execute(
        "INSERT INTO backup_jobs (id, name, label_key, label_value, storage_id, enabled) "
        "VALUES (1, 'web', 'dvbm.job', '', 1, 1)"  # empty value: the job name is used
    )
    conn.execute(
        "INSERT INTO backup_jobs (id, name, label_key, label_value, storage_id, enabled) "
        "VALUES (2, 'db', 'custom.key', 'db-custom', 2, 1)"
    )
    rows = [
        (1, 1, "success", 111, "/b/web_1.tar.gz", "2026-01-01 01:00:00", '["c1"]', '["v1"]'),
        (2, 1, "error", None, None, "2026-01-02 01:00:00", "[]", "[]"),
        (3, 2, "success", 333, "/b/db_1.tar.gz", "2026-01-03 01:00:00", '["c2"]', '["v2"]'),
        (4, 2, "warning", 444, "/b/db_2.tar.gz", "2026-01-04 01:00:00", "[]", '["v2"]'),
        # Orphan: job 99 was deleted by an older version without FK enforcement.
        (5, 99, "success", 555, "/b/gone_1.tar.gz", "2026-01-05 01:00:00", "[]", '["v9"]'),
    ]
    conn.executemany(
        "INSERT INTO backup_records (id, job_id, status, size_bytes, storage_path, "
        "started_at, containers_stopped, volumes_backed_up) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return rows


_LINK_COLS = "id, job_id, job_name, storage_id, label_key, label_value"


def _linked(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT {_LINK_COLS} FROM backup_records ORDER BY id").fetchall()
    finally:
        conn.close()


def _dump_records(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT id, status, size_bytes, storage_path, started_at, "
            "containers_stopped, volumes_backed_up FROM backup_records ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_migration_preserves_rows_on_old_schema(tmp_path):
    from app.database import _run_migrations

    path = tmp_path / "old.db"
    _make_old_db(str(path))
    before = _dump_records(str(path))

    eng = _fk_engine(str(path))
    _run_migrations(eng)
    eng.dispose()

    assert _dump_records(str(path)) == before, "row data changed during the rebuild"

    conn = sqlite3.connect(str(path))
    try:
        cols = {r[1]: r for r in conn.execute("PRAGMA table_info(backup_records)")}
        assert "job_name" in cols and "storage_id" in cols
        assert cols["job_id"][3] == 0, "job_id is still NOT NULL"

        fks = {r[3]: r for r in conn.execute("PRAGMA foreign_key_list(backup_records)")}
        assert fks["job_id"][2] == "backup_jobs" and fks["job_id"][6] == "SET NULL"
        assert fks["storage_id"][2] == "storage_backends" and fks["storage_id"][6] == "SET NULL"

        indexes = {r[1] for r in conn.execute("PRAGMA index_list(backup_records)")}
        assert {"ix_backup_records_job_id", "ix_backup_records_started_at"} <= indexes

        assert _linked(str(path)) == [
            (1, 1, "web", 1, "dvbm.job", "web"),
            (2, 1, "web", 1, "dvbm.job", "web"),
            (3, 2, "db", 2, "custom.key", "db-custom"),
            (4, 2, "db", 2, "custom.key", "db-custom"),
            (5, None, None, None, None, None),  # orphan kept, now detached
        ]

        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert 5 in {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = 'backup_records__m005'"
        ).fetchone()[0] == 0

        # With the new schema the database itself detaches records too.
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM backup_jobs WHERE id = 2")
        conn.commit()
        assert conn.execute(
            "SELECT id, job_id, job_name FROM backup_records WHERE id IN (3, 4) ORDER BY id"
        ).fetchall() == [(3, None, "db"), (4, None, "db")]
    finally:
        conn.close()


def test_migration_is_idempotent(tmp_path):
    from app.database import _m005_keep_history_on_job_delete

    path = tmp_path / "old.db"
    _make_old_db(str(path))
    eng = _fk_engine(str(path))
    with eng.connect() as conn:
        _m005_keep_history_on_job_delete(conn)
        first = (_dump_records(str(path)), _linked(str(path)))
        _m005_keep_history_on_job_delete(conn)
    eng.dispose()
    assert (_dump_records(str(path)), _linked(str(path))) == first
    assert first[1][2] == (3, 2, "db", 2, "custom.key", "db-custom")


def _assert_old_table_intact(path, before):
    assert _dump_records(path) == before
    conn = sqlite3.connect(path)
    try:
        cols = {r[1]: r for r in conn.execute("PRAGMA table_info(backup_records)")}
        assert "job_name" not in cols and "label_key" not in cols
        assert cols["job_id"][3] == 1, "job_id is no longer NOT NULL: the old table is gone"
        assert conn.execute(
            "SELECT job_id FROM backup_records ORDER BY id"
        ).fetchall() == [(1,), (1,), (2,), (2,), (99,)]
        assert 5 not in {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = 'backup_records__m005'"
        ).fetchone()[0] == 0
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(backup_records)")}
        assert {"ix_backup_records_job_id", "ix_backup_records_started_at"} <= indexes
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0  # fresh conn default
    finally:
        conn.close()


def test_migration_failure_during_copy_leaves_old_table_intact(tmp_path):
    from app import database

    path = tmp_path / "old.db"
    _make_old_db(str(path))
    before = _dump_records(str(path))

    eng = _fk_engine(str(path))
    # An extra NOT NULL column the copy does not fill: the INSERT fails.
    broken = database._M005_BACKUP_RECORDS_DDL.replace(
        "volumes_backed_up TEXT,", "volumes_backed_up TEXT, bogus INTEGER NOT NULL,"
    )
    with patch.object(database, "_M005_BACKUP_RECORDS_DDL", broken):
        with pytest.raises(Exception):
            database._run_migrations(eng)
    eng.dispose()

    _assert_old_table_intact(str(path), before)


def test_migration_failure_after_drop_and_rename_rolls_back(tmp_path):
    """A failure after the old table was dropped and the new one renamed into
    place (here: recreating an index) must still restore the old table."""
    from app import database

    path = tmp_path / "old.db"
    _make_old_db(str(path))
    before = _dump_records(str(path))

    real_extras = database._m005_saved_extras

    def extras_with_bad_index(cur):
        return real_extras(cur) + [
            "CREATE INDEX ix_bad ON backup_records (no_such_column)"
        ]

    eng = _fk_engine(str(path))
    with patch.object(database, "_m005_saved_extras", extras_with_bad_index):
        with pytest.raises(Exception, match="no_such_column"):
            database._run_migrations(eng)

    # The connection the migration used must have foreign keys back on.
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    eng.dispose()

    _assert_old_table_intact(str(path), before)

    # And a later start, without the fault, completes the migration.
    eng = _fk_engine(str(path))
    database._run_migrations(eng)
    eng.dispose()
    assert _dump_records(str(path)) == before
    assert _linked(str(path))[0] == (1, 1, "web", 1, "dvbm.job", "web")


def test_fresh_schema_needs_no_rebuild(tmp_path):
    from app import models  # noqa: F401
    from app.database import Base, _m005_records_needs_rebuild

    path = tmp_path / "fresh.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()

    conn = sqlite3.connect(str(path))
    try:
        assert _m005_records_needs_rebuild(conn.cursor()) is False
    finally:
        conn.close()


# ----------------------------------------------------------------------
# SQLCipher connections may be closed on another thread
# ----------------------------------------------------------------------

def test_sqlcipher_connection_can_close_on_another_thread(tmp_path):
    pytest.importorskip("sqlcipher3")
    from app.database import _sqlcipher_creator

    creator = _sqlcipher_creator(str(tmp_path / "enc.db"), "test-passphrase")
    conn = creator()
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()

    errors = []

    def _close():
        try:
            conn.close()
        except Exception as exc:  # pragma: no cover - the failure case
            errors.append(exc)

    t = threading.Thread(target=_close)
    t.start()
    t.join()
    assert errors == []
