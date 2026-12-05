"""Restore targets ("Restore to"), archive download and restore tasks — no Docker.

Covers volume-name validation, refusing existing volumes, multi-volume
mapping, the restore API (old and new request shapes), the restore worker's
new-volume path against a mocked Docker service, restore tasks in the queue
(including a failed restore through the real spawn worker), and the download
endpoint's streaming, headers, auth and logging.
"""

from __future__ import annotations

import io
import json
import os
import stat
import tarfile
import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pytest


# ----------------------------------------------------------------------
# Volume names and mappings
# ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ["ab", "data", "app_data-1.v2", "A0", "0vol", "x" * 255])
def test_valid_volume_names(name):
    from app.services.restore_targets import volume_name_problem

    assert volume_name_problem(name) is None


@pytest.mark.parametrize(
    "name",
    ["", "a", "-vol", "_vol", ".vol", "vol/x", "../vol", "vol name", "vol:1", "völ", "x" * 256],
)
def test_invalid_volume_names(name):
    from app.services.restore_targets import volume_name_problem

    assert volume_name_problem(name) is not None


def test_default_new_name():
    from app.services.restore_targets import default_new_name, volume_name_problem

    name = default_new_name("app_data", datetime(2026, 12, 5, tzinfo=timezone.utc))
    assert name == "app_data-restored-20261205"
    assert volume_name_problem(name) is None


def test_multi_volume_mapping_is_accepted():
    from app.services.restore_targets import validate_volume_map

    asked = []

    def exists(name):
        asked.append(name)
        return False

    result = validate_volume_map(
        {"db": "db-copy", "files": " files-copy "}, ["db", "files"], exists
    )
    assert result == {"db": "db-copy", "files": "files-copy"}
    assert sorted(asked) == ["db-copy", "files-copy"]


def test_mapping_a_subset_of_volumes_is_accepted():
    from app.services.restore_targets import validate_volume_map

    assert validate_volume_map({"db": "db-copy"}, ["db", "files"], lambda n: False) == {
        "db": "db-copy"
    }


def test_existing_target_is_refused_with_409():
    from app.services.restore_targets import RestoreTargetError, validate_volume_map

    with pytest.raises(RestoreTargetError) as err:
        validate_volume_map({"db": "taken"}, ["db"], lambda n: n == "taken")
    assert err.value.status == 409
    assert "already exists" in str(err.value)


def test_mapping_onto_the_original_volume_is_refused():
    """The original still exists, so "new" can never overwrite it."""
    from app.services.restore_targets import RestoreTargetError, validate_volume_map

    with pytest.raises(RestoreTargetError) as err:
        validate_volume_map({"db": "db"}, ["db"], lambda n: n == "db")
    assert err.value.status == 409


@pytest.mark.parametrize(
    "mapping,recorded,fragment",
    [
        ({}, ["db"], "at least one"),
        (None, ["db"], "at least one"),
        ({"db": "bad name"}, ["db"], "not a valid volume name"),
        ({"db": "x"}, ["db"], "not a valid volume name"),
        ({"other": "other-copy"}, ["db"], "not in this backup"),
        ({"db": "same", "files": "same"}, ["db", "files"], "more than one"),
        ({"../etc": "copy"}, [], "Source volume"),
    ],
)
def test_bad_mappings_are_refused_with_422(mapping, recorded, fragment):
    from app.services.restore_targets import RestoreTargetError, validate_volume_map

    with pytest.raises(RestoreTargetError) as err:
        validate_volume_map(mapping, recorded, lambda n: False)
    assert err.value.status == 422
    assert fragment in str(err.value)


def test_record_without_volume_list_accepts_named_sources():
    """Imported records list no volumes; the worker checks the archive instead."""
    from app.services.restore_targets import validate_volume_map

    assert validate_volume_map({"db": "db-copy"}, [], lambda n: False) == {"db": "db-copy"}


def test_existence_is_not_checked_until_all_names_are_valid():
    from app.services.restore_targets import RestoreTargetError, validate_volume_map

    asked = []
    with pytest.raises(RestoreTargetError):
        validate_volume_map({"a1": "ok-name", "b1": "bad name"}, [], lambda n: asked.append(n))
    assert asked == []


# ----------------------------------------------------------------------
# API fixtures
# ----------------------------------------------------------------------

@pytest.fixture(scope="module")
def app_client():
    from fastapi.testclient import TestClient

    from app.database import init_db
    from app.main import app

    init_db()
    # No lifespan: no scheduler, no Docker.
    yield TestClient(app)


@pytest.fixture
def auth_headers():
    from app.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token()}"}


@pytest.fixture
def archive_dir(tmp_path, monkeypatch):
    from app.services.storage_service import StorageService

    root = tmp_path / "local-backups"
    root.mkdir()
    monkeypatch.setattr(StorageService, "LOCALFS_ROOTS", (str(root),))
    return root


def _make_archive(path, volumes: dict[str, dict[str, bytes]]) -> bytes:
    """Write a backup-shaped .tar.gz (one top-level dir per volume)."""
    with tarfile.open(path, "w:gz") as tar:
        for vol, files in volumes.items():
            info = tarfile.TarInfo(vol)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
            for rel, data in files.items():
                info = tarfile.TarInfo(f"{vol}/{rel}")
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
    return path.read_bytes()


_n = iter(range(1, 1_000_000))


@pytest.fixture
def seeded(app_client, archive_dir):
    """A localfs storage, a job and a success record whose archive exists."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, LogEntry, RestoreTask, StorageBackend

    n = next(_n)
    db = SessionLocal()
    storage = StorageBackend(
        name=f"rt-store-{n}", type="localfs", config_json=json.dumps({"path": str(archive_dir)})
    )
    db.add(storage)
    db.commit()
    job = BackupJob(name=f"rt-job-{n}", storage_id=storage.id, label_key="dvbm.job", label_value=f"rt-{n}")
    db.add(job)
    db.commit()
    archive = archive_dir / f"{job.name}_20261205_120000.tar.gz"
    data = _make_archive(
        archive,
        {"db": {"dump.sql": b"select 1;\n"}, "files": {"a/b.txt": b"hello\n" * 100}},
    )
    record = BackupRecord(
        job_id=job.id, job_name=job.name, storage_id=storage.id,
        label_key="dvbm.job", label_value=f"rt-{n}", status="success",
        size_bytes=len(data), storage_path=str(archive),
        started_at=datetime.now(timezone.utc), completed_at=datetime.now(timezone.utc),
        containers_stopped="[]", volumes_backed_up=json.dumps(["db", "files"]),
    )
    db.add(record)
    db.commit()
    ids = {"record": record.id, "job": job.id, "storage": storage.id, "job_name": job.name}
    db.close()
    yield {**ids, "archive": archive, "bytes": data}

    db = SessionLocal()
    try:
        db.query(RestoreTask).filter(RestoreTask.backup_id == ids["record"]).delete()
        db.query(LogEntry).filter(LogEntry.job_name == ids["job_name"]).delete()
        db.query(BackupRecord).filter(BackupRecord.id == ids["record"]).delete()
        db.query(BackupJob).filter(BackupJob.id == ids["job"]).delete()
        db.query(StorageBackend).filter(StorageBackend.id == ids["storage"]).delete()
        db.commit()
    finally:
        db.close()


def _logs(job_name):
    from app.database import SessionLocal
    from app.models import LogEntry

    db = SessionLocal()
    try:
        rows = db.query(LogEntry).filter(LogEntry.job_name == job_name).order_by(LogEntry.id).all()
        return [(r.level, r.message) for r in rows]
    finally:
        db.close()


def _task(task_id):
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    try:
        t = db.get(RestoreTask, task_id)
        db.expunge(t)
        return t
    finally:
        db.close()


# ----------------------------------------------------------------------
# POST /api/backups/{id}/restore
# ----------------------------------------------------------------------

def test_restore_without_body_still_restores_to_original(app_client, auth_headers, seeded):
    """Existing clients send no body; behaviour and message are unchanged."""
    with patch("app.routers.backups.backup_service.restore_backup") as run:
        res = app_client.post(f"/api/backups/{seeded['record']}/restore", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["message"] == f"Restore initiated from backup #{seeded['record']}"
    assert body["target"] == "original"
    run.assert_called_once_with(seeded["record"], body["restore_id"])
    task = _task(body["restore_id"])
    assert (task.target, task.status, task.volume_map) == ("original", "queued", None)


def test_restore_to_new_volumes_queues_a_task_with_the_mapping(app_client, auth_headers, seeded):
    mapping = {"db": "db-restored-20261205", "files": "files-restored-20261205"}
    with patch("app.routers.backups.backup_service.restore_backup") as run, \
         patch("app.services.docker_service.docker_service.volume_exists", return_value=False):
        res = app_client.post(
            f"/api/backups/{seeded['record']}/restore",
            json={"target": "new", "volume_map": mapping},
            headers=auth_headers,
        )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["volume_map"] == mapping
    assert "db -> db-restored-20261205" in body["message"]
    run.assert_called_once()
    task = _task(body["restore_id"])
    assert task.target == "new" and json.loads(task.volume_map) == mapping


@pytest.mark.parametrize(
    "payload,exists,status",
    [
        ({"target": "new", "volume_map": {"db": "bad name"}}, False, 422),
        ({"target": "new", "volume_map": {}}, False, 422),
        ({"target": "new"}, False, 422),
        ({"target": "new", "volume_map": {"nope": "nope-copy"}}, False, 422),
        ({"target": "new", "volume_map": {"db": "already-there"}}, True, 409),
        ({"target": "elsewhere"}, False, 422),
    ],
)
def test_restore_to_new_rejections_queue_nothing(app_client, auth_headers, seeded, payload, exists, status):
    from app.database import SessionLocal
    from app.models import RestoreTask

    with patch("app.routers.backups.backup_service.restore_backup") as run, \
         patch("app.services.docker_service.docker_service.volume_exists", return_value=exists):
        res = app_client.post(
            f"/api/backups/{seeded['record']}/restore", json=payload, headers=auth_headers
        )
    assert res.status_code == status, res.text
    run.assert_not_called()
    db = SessionLocal()
    try:
        assert db.query(RestoreTask).filter(RestoreTask.backup_id == seeded["record"]).count() == 0
    finally:
        db.close()


def test_restore_to_new_refuses_when_docker_cannot_say(app_client, auth_headers, seeded):
    with patch("app.routers.backups.backup_service.restore_backup") as run, \
         patch(
             "app.services.docker_service.docker_service.volume_exists",
             side_effect=RuntimeError("Docker is not available"),
         ):
        res = app_client.post(
            f"/api/backups/{seeded['record']}/restore",
            json={"target": "new", "volume_map": {"db": "db-copy"}},
            headers=auth_headers,
        )
    assert res.status_code == 503
    run.assert_not_called()


def test_restore_to_new_works_without_a_container_label(app_client, auth_headers, seeded):
    """No containers are stopped, so a record with no known label can still go to new volumes."""
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    rec = db.get(BackupRecord, seeded["record"])
    rec.job_id = None
    rec.label_key = rec.label_value = None
    db.commit()
    db.close()

    with patch("app.routers.backups.backup_service.restore_backup"), \
         patch("app.services.docker_service.docker_service.volume_exists", return_value=False):
        original = app_client.post(f"/api/backups/{seeded['record']}/restore", headers=auth_headers)
        new = app_client.post(
            f"/api/backups/{seeded['record']}/restore",
            json={"target": "new", "volume_map": {"db": "db-copy"}},
            headers=auth_headers,
        )
    assert original.status_code == 409
    assert new.status_code == 200, new.text


def test_restore_requires_auth(app_client, seeded):
    with patch("app.routers.backups.backup_service.restore_backup") as run:
        res = app_client.post(
            f"/api/backups/{seeded['record']}/restore",
            json={"target": "new", "volume_map": {"db": "db-copy"}},
        )
    assert res.status_code == 401
    run.assert_not_called()


def test_restores_list_and_delete_guard(app_client, auth_headers, seeded):
    with patch("app.routers.backups.backup_service.restore_backup"):
        rid = app_client.post(
            f"/api/backups/{seeded['record']}/restore", headers=auth_headers
        ).json()["restore_id"]

    active = app_client.get("/api/restores?active=true", headers=auth_headers).json()
    assert rid in [t["id"] for t in active]
    one = app_client.get(f"/api/restores/{rid}", headers=auth_headers).json()
    assert one["status"] == "queued" and one["backup_id"] == seeded["record"]
    assert one["job_name"] == seeded["job_name"]

    # The archive must not be deleted out from under a queued restore.
    res = app_client.delete(f"/api/backups/{seeded['record']}", headers=auth_headers)
    assert res.status_code == 409
    assert seeded["archive"].exists()

    assert app_client.get("/api/restores").status_code == 401


# ----------------------------------------------------------------------
# Restore worker, new-volume path (Docker mocked)
# ----------------------------------------------------------------------

class FakeDocker:
    """Records what the restore asks Docker to do."""

    def __init__(self, existing=(), fail_import=()):
        self.existing = set(existing)
        self.fail_import = set(fail_import)
        self.created, self.removed, self.imported, self.stopped = [], [], {}, []

    def volume_exists(self, name):
        return name in self.existing

    def create_volume(self, name, labels=None):
        assert name not in self.existing
        self.existing.add(name)
        self.created.append((name, dict(labels or {})))

    def remove_volume(self, name):
        self.existing.discard(name)
        self.removed.append(name)

    def import_volume(self, name, tar_path, root=None):
        with tarfile.open(tar_path) as t:
            self.imported[name] = sorted(m.name for m in t.getmembers() if m.isfile())
        return name not in self.fail_import

    def find_containers_by_label(self, *a, **k):
        return [{"id": "c1", "name": "app", "status": "running"}]

    def list_containers(self, *a, **k):
        return []

    def stop_containers(self, ids, *a, **k):
        self.stopped.extend(ids)
        return list(ids)

    def start_containers(self, ids):
        return list(ids)


def _queue_task(record_id, target="new", volume_map=None, job_name=None):
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    try:
        t = RestoreTask(
            backup_id=record_id, target=target, job_name=job_name,
            volume_map=json.dumps(volume_map) if volume_map else None, status="queued",
        )
        db.add(t)
        db.commit()
        return t.id
    finally:
        db.close()


def _run(record_id, task_id, fake):
    from app.services.backup_service import backup_service

    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_restore(record_id, task_id)


def test_worker_restores_into_new_volumes_without_touching_containers(seeded):
    mapping = {"db": "db-copy", "files": "files-copy"}
    tid = _queue_task(seeded["record"], volume_map=mapping)
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)

    assert fake.stopped == []
    assert [c[0] for c in fake.created] == ["db-copy", "files-copy"]
    assert fake.created[0][1]["dvbm.restore-task"] == str(tid)
    assert fake.imported == {"db-copy": ["dump.sql"], "files-copy": ["a/b.txt"]}
    assert "db" not in fake.imported and "files" not in fake.imported
    task = _task(tid)
    assert task.status == "success" and task.stage is None and task.completed_at
    levels = _logs(seeded["job_name"])
    assert levels[0][0] == "info" and "into new volume(s): db -> db-copy, files -> files-copy" in levels[0][1]
    assert levels[-1][0] == "success" and "files -> files-copy" in levels[-1][1]


def test_worker_restores_only_the_mapped_subset(seeded):
    tid = _queue_task(seeded["record"], volume_map={"files": "files-copy"})
    fake = FakeDocker()
    _run(seeded["record"], tid, fake)
    assert list(fake.imported) == ["files-copy"]
    assert _task(tid).status == "success"


def test_worker_refuses_a_target_that_appeared_since_the_request(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "taken"})
    fake = FakeDocker(existing={"taken"})
    _run(seeded["record"], tid, fake)

    assert fake.created == [] and fake.imported == {} and fake.removed == []
    task = _task(tid)
    assert task.status == "error" and "taken already exists" in task.message
    level, msg = _logs(seeded["job_name"])[-1]
    assert level == "error" and "db -> db-copy" in msg


def test_worker_refuses_volumes_missing_from_the_archive(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "ghost": "ghost-copy"})
    fake = FakeDocker()
    _run(seeded["record"], tid, fake)
    assert fake.created == []
    assert _task(tid).status == "error"
    assert "does not contain volume(s): ghost" in _task(tid).message


def test_worker_partial_failure_is_a_warning_and_removes_the_incomplete_volume(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"})
    fake = FakeDocker(fail_import={"files-copy"})
    _run(seeded["record"], tid, fake)

    assert fake.removed == ["files-copy"]
    assert "db-copy" in fake.existing
    task = _task(tid)
    assert task.status == "warning"
    level, msg = _logs(seeded["job_name"])[-1]
    assert level == "warning" and "files-copy" in msg and "db -> db-copy" in msg


def test_worker_failure_after_creating_volumes_removes_them(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"})
    fake = FakeDocker()

    def boom(*a, **k):
        raise RuntimeError("daemon went away")

    fake.import_volume = boom
    _run(seeded["record"], tid, fake)
    assert sorted(fake.removed) == ["db-copy", "files-copy"]
    assert _task(tid).status == "error"
    assert _logs(seeded["job_name"])[-1][0] == "error"


def test_worker_original_target_records_and_stops_containers(seeded):
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)
    assert fake.stopped == ["c1"]
    assert set(fake.imported) == {"db", "files"}
    task = _task(tid)
    assert task.status == "success" and json.loads(task.containers_stopped) == ["app"]
    levels = [lvl for lvl, _ in _logs(seeded["job_name"])]
    assert levels[0] == "info" and levels[-1] == "success"


def test_worker_failed_restore_records_error(seeded):
    seeded["archive"].unlink()
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker()
    _run(seeded["record"], tid, fake)
    task = _task(tid)
    assert task.status == "error" and task.message.startswith("Restore failed:")
    assert fake.stopped == []
    assert _logs(seeded["job_name"])[-1][0] == "error"


def test_worker_without_task_keeps_old_behaviour(seeded):
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], None, fake)
    assert set(fake.imported) == {"db", "files"} and fake.stopped == ["c1"]


# ----------------------------------------------------------------------
# Queue: semaphore, running state, worker death
# ----------------------------------------------------------------------

def test_restore_waits_in_the_queue_for_the_semaphore(seeded):
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    ran = threading.Event()

    def in_thread(entity_id, kind, task_id=None):
        # Stand-in for the spawn worker: same code, this process (so the mock applies).
        assert kind == "restore"
        assert _task(task_id).status == "running"
        _run(entity_id, task_id, fake)
        ran.set()

    slots = backup_service._semaphore._value
    for _ in range(slots):
        backup_service._semaphore.acquire()
    try:
        with patch.object(backup_service, "_run_with_timeout", side_effect=in_thread):
            backup_service.restore_backup(seeded["record"], tid)
            time.sleep(0.3)
            assert _task(tid).status == "queued"
            backup_service._semaphore.release()
            assert ran.wait(10)
    finally:
        for _ in range(slots - 1):
            backup_service._semaphore.release()
    assert _task(tid).status == "success"


def test_failed_restore_through_the_real_worker_process(seeded):
    """The spawn worker reports a failure on the task, and the parent leaves it as error."""
    from app.services.backup_service import backup_service

    seeded["archive"].unlink()
    tid = _queue_task(seeded["record"], target="new", volume_map={"db": "db-copy"},
                      job_name=seeded["job_name"])
    with patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._do_restore(seeded["record"], tid)
    task = _task(tid)
    assert task.status == "error", task.message
    assert task.started_at is not None and task.completed_at is not None
    assert _logs(seeded["job_name"])[-1][0] == "error"


def test_killed_worker_marks_task_failed_and_restarts_containers(seeded):
    from app.database import SessionLocal
    from app.models import RestoreTask
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    db = SessionLocal()
    t = db.get(RestoreTask, tid)
    t.status, t.containers_stopped = "running", json.dumps(["app"])
    db.commit()
    db.close()

    fake = FakeDocker()
    fake.list_containers = lambda *a, **k: [{"id": "c1", "name": "app"}]
    started = []
    fake.start_containers = lambda ids: started.extend(ids) or ids
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._mark_restore_incomplete(tid, "Job timed out after 5s")
    assert started == ["c1"]
    task = _task(tid)
    assert task.status == "error" and "timed out" in task.message
    assert _logs(seeded["job_name"])[-1][0] == "error"


def test_startup_marks_interrupted_restores_failed(seeded):
    from app.database import SessionLocal
    from app.main import _recover_interrupted_restores
    from app.models import RestoreTask

    queued = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    running = _queue_task(seeded["record"], target="new", volume_map={"db": "db-copy"},
                          job_name=seeded["job_name"])
    db = SessionLocal()
    db.get(RestoreTask, running).status = "running"
    db.commit()
    db.close()

    removed = []

    class Fake(FakeDocker):
        def remove_volume_if_labelled(self, name, key, value):
            if key == "dvbm.restore-task" and value == str(running):
                removed.append(name)
                return True
            return False

    with patch("app.services.docker_service.docker_service", Fake()):
        _recover_interrupted_restores()
    assert _task(queued).status == "error"
    assert _task(running).status == "error"
    assert removed == ["db-copy"]
    assert "removed incomplete new volume(s): db-copy" in _task(running).message


# ----------------------------------------------------------------------
# Download
# ----------------------------------------------------------------------

def test_download_streams_the_stored_archive_with_headers(app_client, auth_headers, seeded):
    res = app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.content == seeded["bytes"]
    assert res.headers["content-type"] == "application/gzip"
    assert res.headers["content-length"] == str(len(seeded["bytes"]))
    assert res.headers["content-disposition"] == (
        f'attachment; filename="{seeded["archive"].name}"'
    )
    assert res.headers["cache-control"] == "no-store"
    levels = _logs(seeded["job_name"])
    assert levels[-2][0] == "info" and "Download started" in levels[-2][1]
    assert levels[-1][0] == "success" and "Download completed" in levels[-1][1]


def test_download_requires_auth(app_client, seeded):
    assert app_client.get(f"/api/backups/{seeded['record']}/download").status_code == 401
    bad = {"Authorization": "Bearer not-a-token"}
    assert app_client.get(f"/api/backups/{seeded['record']}/download", headers=bad).status_code == 401
    assert app_client.post(f"/api/backups/{seeded['record']}/download-ticket").status_code == 401


def test_download_ticket_is_single_use_and_scoped(app_client, auth_headers, seeded):
    res = app_client.post(f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers)
    assert res.status_code == 200
    url = res.json()["url"]
    ticket = url.split("ticket=", 1)[1]

    # Not a session token.
    assert app_client.get("/api/backups", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401
    # Not valid for another backup.
    assert app_client.get(f"/api/backups/{seeded['record'] + 1}/download?ticket={ticket}").status_code == 401

    first = app_client.get(url)
    assert first.status_code == 200 and first.content == seeded["bytes"]
    assert app_client.get(url).status_code == 401


def test_download_ticket_revoked_by_logout(app_client, auth_headers, seeded):
    from app.auth import token_version_store

    url = app_client.post(
        f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers
    ).json()["url"]
    token_version_store.bump()
    assert app_client.get(url).status_code == 401


def test_download_of_missing_archive_is_404_and_logged(app_client, auth_headers, seeded):
    seeded["archive"].unlink()
    res = app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers)
    assert res.status_code == 404
    assert _logs(seeded["job_name"])[-1][0] == "error"


def test_download_refuses_failed_backups(app_client, auth_headers, seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    db.get(BackupRecord, seeded["record"]).status = "error"
    db.commit()
    db.close()
    res = app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers)
    assert res.status_code == 400


def test_archive_filename_is_header_safe():
    from types import SimpleNamespace

    from app.routers.backups import _archive_filename

    rec = SimpleNamespace(id=7, storage_path='remote:dir/we"ird\r\nname.tar.gz', file_path=None)
    assert _archive_filename(rec) == "we_ird__name.tar.gz"
    rec = SimpleNamespace(id=7, storage_path="s3://bucket/prefix/job_1.tar.gz", file_path=None)
    assert _archive_filename(rec) == "job_1.tar.gz"
    rec = SimpleNamespace(id=7, storage_path="", file_path=None)
    assert _archive_filename(rec) == "backup-7.tar.gz"


# ----------------------------------------------------------------------
# ArchiveStream and per-backend streams
# ----------------------------------------------------------------------

def test_archive_stream_reads_in_bounded_chunks(tmp_path, monkeypatch):
    from app.services.storage_service import ArchiveStream

    monkeypatch.setattr(ArchiveStream, "CHUNK_SIZE", 1000)
    path = tmp_path / "a.bin"
    path.write_bytes(os.urandom(4500))
    stream = ArchiveStream.from_local_file(str(path))
    chunks = list(stream)
    assert [len(c) for c in chunks] == [1000, 1000, 1000, 1000, 500]
    assert b"".join(chunks) == path.read_bytes() and stream.completed


def test_archive_stream_rejects_a_short_read():
    import contextlib

    from app.services.storage_service import ArchiveStream

    stream = ArchiveStream(io.BytesIO(b"x" * 10).read, 20, contextlib.ExitStack())
    with pytest.raises(RuntimeError, match="expected 20"):
        list(stream)
    assert not stream.completed


def test_s3_stream_uses_get_object_body(monkeypatch):
    from app.services.storage_service import StorageService, storage_service

    body = io.BytesIO(b"s3-archive-bytes")
    calls = {}

    class Client:
        def get_object(self, Bucket, Key):
            calls["args"] = (Bucket, Key)
            return {"Body": body, "ContentLength": 16}

    monkeypatch.setattr(StorageService, "_s3_client", staticmethod(lambda config: Client()))
    stream = storage_service.open_stream("s3", {"bucket": "b"}, "s3://b/p/x.tar.gz")
    assert b"".join(stream) == b"s3-archive-bytes"
    assert calls["args"] == ("b", "p/x.tar.gz")
    assert body.closed


def test_rclone_stream_pipes_rclone_cat(tmp_path, monkeypatch):
    from app.config import settings
    from app.services.storage_service import storage_service

    payload = tmp_path / "payload.bin"
    payload.write_bytes(os.urandom(3 * 1024 * 1024 + 17))
    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = lsjson ]; then echo \'[{{"Size": {payload.stat().st_size}}}]\'; exit 0; fi\n'
        f'if [ "$1" = cat ] && [ "$2" = "remote:dir/x.tar.gz" ]; then cat "{payload}"; exit 0; fi\n'
        "echo unexpected >&2; exit 3\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(settings, "RCLONE_BINARY", str(fake))

    stream = storage_service.open_stream("rclone", {}, "remote:dir/x.tar.gz")
    assert stream.size == payload.stat().st_size
    assert b"".join(stream) == payload.read_bytes()
    assert stream.completed


def test_rclone_stream_failure_raises(tmp_path, monkeypatch):
    from app.config import settings
    from app.services.storage_service import storage_service

    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = lsjson ]; then echo \'[{"Size": 5}]\'; exit 0; fi\n'
        "printf abc; echo 'boom' >&2; exit 1\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(settings, "RCLONE_BINARY", str(fake))

    stream = storage_service.open_stream("rclone", {}, "remote:x.tar.gz")
    with pytest.raises(RuntimeError, match="boom"):
        list(stream)


def test_deleting_a_backup_keeps_its_finished_restores_as_history(app_client, auth_headers, seeded):
    tid = _queue_task(seeded["record"], target="original")
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    db.get(RestoreTask, tid).status = "success"
    db.commit()
    db.close()

    res = app_client.delete(f"/api/backups/{seeded['record']}", headers=auth_headers)
    assert res.status_code == 200, res.text
    task = _task(tid)
    assert task.backup_id is None and task.status == "success"
    db = SessionLocal()
    db.query(RestoreTask).filter(RestoreTask.id == tid).delete()
    db.commit()
    db.close()
