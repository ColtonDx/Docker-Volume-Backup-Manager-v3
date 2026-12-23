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
from pathlib import Path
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


def _job(job_id):
    from app.database import SessionLocal
    from app.models import BackupJob

    db = SessionLocal()
    try:
        job = db.get(BackupJob, job_id)
        db.expunge(job)
        return job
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
    """Records what the restore asks Docker to do; models volume labels and helpers."""

    def __init__(self, existing=(), fail_import=(), helpers=None, stuck=()):
        # name -> labels
        self.existing = {n: {} for n in existing} if not isinstance(existing, dict) else dict(existing)
        self.fail_import = set(fail_import)
        # helper id -> (owner, volumes it mounts): orphans left by a killed import
        self.helpers = dict(helpers or {})
        self.import_owners = {}
        self.all_containers = []  # what list_containers(all=True) returns
        self.stuck = set(stuck)  # volumes whose removal fails
        self.created, self.removed, self.imported, self.stopped = [], [], {}, []
        self.started, self.removed_helpers = [], []
        # volume -> running containers mounting it (labelled or not)
        self.volume_users: dict = {}
        # set to an exception to make every container listing fail
        self.list_error: Exception | None = None

    def volume_exists(self, name):
        return name in self.existing

    def create_volume(self, name, labels=None):
        assert name not in self.existing
        self.existing[name] = dict(labels or {})
        self.created.append((name, dict(labels or {})))
        return dict(self.existing[name])

    def remove_helpers_using(self, names, owner):
        names = set(names or [])
        gone = [h for h, (who, vols) in self.helpers.items() if who == owner and vols & names]
        for h in gone:
            del self.helpers[h]
        self.removed_helpers.extend(gone)
        return gone

    def remove_volume_if_labelled(self, name, key, value):
        if name not in self.existing or self.existing[name].get(key) != value:
            return False
        if name in self.stuck or any(name in vols for _who, vols in self.helpers.values()):
            raise RuntimeError(f"volume {name} is in use")
        del self.existing[name]
        self.removed.append(name)
        return True

    def import_volume(self, name, tar_path, root=None, owner=None):
        self.import_owners[name] = owner
        with tarfile.open(tar_path) as t:
            self.imported[name] = sorted(m.name for m in t.getmembers() if m.isfile())
        return name not in self.fail_import

    def find_containers_by_label(self, *a, **k):
        if self.list_error is not None:
            raise self.list_error
        return [{"id": "c1", "name": "app", "status": "running"}]

    def list_containers(self, all=True, strict=False):
        return list(self.all_containers) if all else []

    def running_containers_using_volume(self, name):
        if self.list_error is not None:
            raise self.list_error
        return list(self.volume_users.get(name, []))

    def stop_containers(self, ids, *a, **k):
        self.stopped.extend(ids)
        return list(ids)

    def start_containers(self, ids):
        self.started.extend(ids)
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


def test_original_restore_reports_a_volume_missing_from_the_archive(seeded):
    """It used to be left out silently, and the restore said success."""
    _make_archive(seeded["archive"], {"db": {"dump.sql": b"select 1;\n"}})
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)

    task = _task(tid)
    assert task.status == "error" and "does not contain volume(s): files" in task.message
    assert fake.stopped == [] and fake.imported == {}


@pytest.mark.parametrize("engine", ["docker", "podman"])
def test_original_restore_accepts_an_empty_volume(seeded, engine):
    """Docker's export holds an empty volume's top directory; Podman's leaves
    the top directory out for every volume, so the empty one has no entry."""
    _make_archive(seeded["archive"], {"db": {"dump.sql": b"select 1;\n"}, "files": {}})
    if engine == "podman":
        with tarfile.open(seeded["archive"], "w:gz") as tar:
            info = tarfile.TarInfo("db/dump.sql")
            tar.addfile(info)
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)

    assert _task(tid).status == "success", _task(tid).message
    assert fake.imported == {"db": ["dump.sql"], "files": []}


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


def test_worker_refuses_a_volume_created_by_someone_else_meanwhile(seeded):
    """Docker returns an existing volume from create; its label shows it is not ours."""
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"})
    fake = FakeDocker()
    real_create = fake.create_volume

    def racing_create(name, labels=None):
        if name == "files-copy":
            fake.existing[name] = {"dvbm.restore-task": "999999"}
            return dict(fake.existing[name])
        return real_create(name, labels)

    fake.create_volume = racing_create
    _run(seeded["record"], tid, fake)
    task = _task(tid)
    assert task.status == "error" and "appeared while the restore was creating it" in task.message
    assert fake.existing["files-copy"] == {"dvbm.restore-task": "999999"}
    assert "files-copy" not in fake.removed and "files-copy" not in fake.imported
    assert fake.removed == ["db-copy"]  # ours, created just before


def test_worker_removes_helper_holding_a_failed_new_volume(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"})
    fake = FakeDocker(fail_import={"files-copy"}, helpers={"h1": (f"restore-{tid}", {"files-copy"})})
    _run(seeded["record"], tid, fake)
    assert fake.removed_helpers == ["h1"] and fake.removed == ["files-copy"]
    assert _task(tid).status == "warning"
    assert "Could not remove" not in _task(tid).message


def test_worker_lists_new_volumes_it_could_not_remove(seeded):
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"})
    fake = FakeDocker(fail_import={"files-copy"}, stuck={"files-copy"})
    _run(seeded["record"], tid, fake)
    task = _task(tid)
    assert task.status == "warning"
    assert "Could not remove the incomplete new volume(s) files-copy" in task.message
    assert _logs(seeded["job_name"])[-1] == ("warning", task.message)

    tid = _queue_task(seeded["record"], volume_map={"db": "db2-copy"})
    fake = FakeDocker(stuck={"db2-copy"})

    def boom(*a, **k):
        raise RuntimeError("daemon went away")

    fake.import_volume = boom
    _run(seeded["record"], tid, fake)
    task = _task(tid)
    assert task.status == "error"
    assert "Could not remove the incomplete new volume(s) db2-copy" in task.message


def test_worker_original_target_records_and_stops_containers(seeded):
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)
    assert fake.stopped == ["c1"]
    assert set(fake.imported) == {"db", "files"}
    task = _task(tid)
    assert task.status == "success" and json.loads(task.containers_stopped) == ["app"]
    assert json.loads(task.volumes_touched) == ["db", "files"]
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


def _set_running(task_id, **fields):
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    t = db.get(RestoreTask, task_id)
    t.status = "running"
    for k, v in fields.items():
        setattr(t, k, v)
    db.commit()
    db.close()


def test_killed_restore_to_original_leaves_containers_stopped(seeded):
    """A timed-out restore must not start the application on half-wiped volumes."""
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    _set_running(tid, containers_stopped=json.dumps(["app"]), volumes_touched=json.dumps(["db", "files"]))
    # This restore's orphaned helper still clearing "db", and another run's
    # helper on the same volume (never ours to remove).
    fake = FakeDocker(existing={"db", "files"}, helpers={
        "h-db": (f"restore-{tid}", {"db"}),
        "h-other": ("restore-999999", {"db"}),
    })
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event") as notify:
        backup_service._fail_unfinished_restore(tid, "Job timed out after 5s")

    assert fake.started == []
    assert fake.removed_helpers == ["h-db"] and "h-other" in fake.helpers
    task = _task(tid)
    assert task.status == "error" and task.stage is None
    assert "timed out" in task.message
    assert "Containers left stopped: app" in task.message
    assert "db, files may be incomplete" in task.message
    assert f"paused for job(s) {seeded['job_name']}" in task.message
    assert _job(seeded["job"]).attention_reason
    level, msg = _logs(seeded["job_name"])[-1]
    assert level == "error" and msg == task.message
    notify.assert_called_once_with("failure", seeded["job_name"], task.message)


def test_killed_restore_before_any_write_restarts_containers(seeded):
    """Killed while downloading or checking the archive: the data is intact."""
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    _set_running(tid, containers_stopped=json.dumps(["app"]))
    fake = FakeDocker()
    fake.all_containers = [{"id": "c1", "name": "app"}]
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._fail_unfinished_restore(tid, "Job timed out after 5s")
    assert fake.started == ["c1"]
    message = _task(tid).message
    assert "data is unchanged" in message and "started again" in message
    assert _job(seeded["job"]).attention_reason is None


def test_killed_restore_to_new_removes_only_its_own_volumes(seeded):
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy", "files": "files-copy"},
                      job_name=seeded["job_name"])
    _set_running(tid)
    fake = FakeDocker(
        existing={
            "db-copy": {"dvbm.restore-task": str(tid)},
            # Same name as a target, but another task's (or a user's) volume.
            "files-copy": {"dvbm.restore-task": "999999"},
        },
        helpers={"h": (f"restore-{tid}", {"db-copy"})},
    )
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._fail_unfinished_restore(tid, "Job timed out after 5s")
    assert fake.removed == ["db-copy"] and fake.removed_helpers == ["h"]
    assert "files-copy" in fake.existing
    assert "Removed the incomplete new volume(s) db-copy" in _task(tid).message


def test_killed_restore_to_new_lists_volumes_it_could_not_remove(seeded):
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy"}, job_name=seeded["job_name"])
    _set_running(tid)
    fake = FakeDocker(existing={"db-copy": {"dvbm.restore-task": str(tid)}}, stuck={"db-copy"})
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._fail_unfinished_restore(tid, "Job timed out after 5s")
    assert "Could not remove the incomplete new volume(s) db-copy" in _task(tid).message


def test_startup_marks_interrupted_restores_failed_without_restarting(seeded):
    from app.main import _recover_interrupted_restores

    queued = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    original = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    _set_running(original, containers_stopped=json.dumps(["app"]), volumes_touched=json.dumps(["db"]))
    new = _queue_task(seeded["record"], target="new", volume_map={"db": "db-copy"},
                      job_name=seeded["job_name"])
    _set_running(new)

    fake = FakeDocker(existing={"db": {}, "db-copy": {"dvbm.restore-task": str(new)}},
                      helpers={"h": (f"restore-{original}", {"db"}), "x": ("backup-1", {"db"})})
    with patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        _recover_interrupted_restores()
    assert fake.started == []
    assert fake.removed_helpers == ["h"] and "x" in fake.helpers
    assert fake.removed == ["db-copy"]
    assert "before it started" in _task(queued).message
    assert "Containers left stopped: app" in _task(original).message
    assert "Removed the incomplete new volume(s) db-copy" in _task(new).message
    assert all(_task(t).status == "error" for t in (queued, original, new))


def test_do_restore_exception_marks_error_and_frees_the_slot(seeded):
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker()
    with patch.object(backup_service, "_run_with_timeout", side_effect=RuntimeError("boom")), \
         patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._do_restore(seeded["record"], tid)
    task = _task(tid)
    assert task.status == "error" and "boom" in task.message
    assert backup_service._semaphore.acquire(blocking=False)
    backup_service._semaphore.release()


def test_do_restore_never_leaves_a_task_running(seeded):
    """Even if the worker path returns without recording anything."""
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    with patch.object(backup_service, "_run_with_timeout", return_value=None), \
         patch("app.services.docker_service.docker_service", FakeDocker()), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._do_restore(seeded["record"], tid)
    assert _task(tid).status == "error"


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
# Download progress (the UI's in-progress indicator)
# ----------------------------------------------------------------------

@pytest.fixture
def tracker():
    from app.services.download_progress import download_tracker

    download_tracker.clear()
    yield download_tracker
    download_tracker.clear()


def _downloads(app_client, auth_headers):
    res = app_client.get("/api/restores/downloads", headers=auth_headers)
    assert res.status_code == 200, res.text
    return res.json()


def _run_download(path, headers, on_body=None, receive_disconnect=False):
    """Drive the app directly, so the test sees each body message as it is sent."""
    import anyio

    from app.main import app

    async def run():
        async def receive():
            if receive_disconnect:
                await anyio.sleep_forever()
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.body" and on_body is not None:
                on_body(message)

        query = path.split("?", 1)[1].encode() if "?" in path else b""
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path.split("?", 1)[0], "raw_path": path.split("?", 1)[0].encode(),
            "query_string": query, "root_path": "",
            "headers": [(b"host", b"testserver")] + [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        with anyio.fail_after(30):
            await app(scope, receive, send)

    anyio.run(run)


def test_downloads_list_requires_auth(app_client):
    assert app_client.get("/api/restores/downloads").status_code == 401


def test_ticket_download_is_listed_under_the_tickets_download_id(app_client, auth_headers, seeded, tracker):
    res = app_client.post(f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers)
    body = res.json()
    assert isinstance(body["download_id"], str) and body["download_id"]
    assert _downloads(app_client, auth_headers) == []  # nothing until the browser asks

    assert app_client.get(body["url"]).status_code == 200
    [entry] = _downloads(app_client, auth_headers)
    size = len(seeded["bytes"])
    assert entry["id"] == body["download_id"]
    assert entry["backup_id"] == seeded["record"]
    assert entry["filename"] == seeded["archive"].name
    assert entry["state"] == "completed"
    assert entry["bytes_sent"] == entry["total_bytes"] == size
    assert entry["finished_at"] is not None and entry["error"] is None


def test_download_progress_updates_while_streaming(app_client, auth_headers, seeded, tracker, monkeypatch):
    from app.services.storage_service import ArchiveStream

    monkeypatch.setattr(ArchiveStream, "CHUNK_SIZE", 50)
    size = len(seeded["bytes"])
    assert size > 150
    seen = []

    def on_body(message):
        if message.get("body"):
            [entry] = tracker.list()
            seen.append((entry["state"], entry["bytes_sent"], entry["total_bytes"]))

    _run_download(f"/api/backups/{seeded['record']}/download", auth_headers, on_body)
    # Each chunk is counted before it is sent, so the indicator never lags behind.
    assert seen[0] == ("streaming", 50, size)
    assert len(seen) == -(-size // 50)
    assert [b for _, b, _ in seen] == sorted({b for _, b, _ in seen})
    assert all(state == "streaming" for state, _, _ in seen)
    [entry] = tracker.list()
    assert entry["state"] == "completed" and entry["bytes_sent"] == size


def test_download_failure_midway_is_marked_failed(app_client, auth_headers, seeded, tracker, monkeypatch):
    import contextlib

    from app.services.storage_service import ArchiveStream, storage_service

    # The storage claims 2000 bytes but the connection ends after 500.
    stream = ArchiveStream(io.BytesIO(b"x" * 500).read, 2000, contextlib.ExitStack())
    monkeypatch.setattr(storage_service, "open_stream", lambda *a, **k: stream)
    with pytest.raises(RuntimeError):
        _run_download(f"/api/backups/{seeded['record']}/download", auth_headers)
    [entry] = tracker.list()
    assert entry["state"] == "failed"
    assert entry["bytes_sent"] == 500 and entry["total_bytes"] == 2000
    assert "expected 2000" in entry["error"]


def test_download_that_cannot_open_storage_is_marked_failed(app_client, auth_headers, seeded, tracker, monkeypatch):
    from app.services.storage_service import storage_service

    def boom(*a, **k):
        raise ConnectionError("storage unreachable")

    monkeypatch.setattr(storage_service, "open_stream", boom)
    res = app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers)
    assert res.status_code == 502
    [entry] = _downloads(app_client, auth_headers)
    assert entry["state"] == "failed" and "storage unreachable" in entry["error"]


def test_download_connecting_state_is_listed_before_any_byte(app_client, auth_headers, seeded, tracker, monkeypatch):
    """A remote backend can take seconds to find the archive: that wait is visible."""
    from app.services.storage_service import ArchiveStream, storage_service

    states = []

    def slow_open(*a, **k):
        states.append([e["state"] for e in tracker.list()])
        return ArchiveStream.from_local_file(str(seeded["archive"]))

    monkeypatch.setattr(storage_service, "open_stream", slow_open)
    assert app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers).status_code == 200
    assert states == [["connecting"]]


def test_download_size_unknown_uses_recorded_size_as_estimate(app_client, auth_headers, seeded, tracker, monkeypatch):
    import contextlib

    from app.services.storage_service import ArchiveStream, storage_service

    data = seeded["bytes"]
    stream = ArchiveStream(io.BytesIO(data).read, None, contextlib.ExitStack())
    monkeypatch.setattr(storage_service, "open_stream", lambda *a, **k: stream)
    res = app_client.get(f"/api/backups/{seeded['record']}/download", headers=auth_headers)
    assert res.status_code == 200 and res.content == data
    assert "content-length" not in res.headers or res.headers["content-length"] == str(len(data))
    [entry] = _downloads(app_client, auth_headers)
    assert entry["total_bytes"] == len(data) and entry["state"] == "completed"


def test_replayed_ticket_leaves_the_first_download_alone(app_client, auth_headers, seeded, tracker):
    body = app_client.post(f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers).json()
    assert app_client.get(body["url"]).status_code == 200
    assert app_client.get(body["url"]).status_code == 401
    [entry] = _downloads(app_client, auth_headers)
    assert entry["id"] == body["download_id"] and entry["state"] == "completed"


def test_tracker_keeps_finished_downloads_briefly(monkeypatch):
    from app.services import download_progress as dp

    clock = {"t": 1000.0}
    monkeypatch.setattr(dp.time, "monotonic", lambda: clock["t"])
    t = dp.DownloadTracker()
    a = t.start(1, "job", "a.tar.gz", "same")
    b = t.start(2, "job", "b.tar.gz", "same")
    assert a.id == "same" and b.id != "same"  # an id in use is never shared
    t.streaming(a, 100)
    t.progress(a, 40)
    t.finish(a, dp.CANCELLED, 40)
    t.finish(a, dp.COMPLETED, 100)  # only the first outcome counts
    t.progress(a, 90)
    assert [(e["id"], e["state"], e["bytes_sent"]) for e in t.list()] == [
        (b.id, "connecting", 0),
        ("same", "cancelled", 40),
    ]
    clock["t"] += t.RETAIN_SECONDS + 1
    assert [e["id"] for e in t.list()] == [b.id]  # finished one gone, active one kept
    clock["t"] += t.STALE_SECONDS
    assert t.list() == []  # an active entry left behind does not stay forever


def test_tracker_caps_finished_entries():
    from app.services import download_progress as dp

    t = dp.DownloadTracker()
    for n in range(t.MAX_FINISHED + 5):
        item = t.start(n, "job", "x.tar.gz")
        t.finish(item, dp.COMPLETED, 1)
    assert len(t.list()) == t.MAX_FINISHED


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


# ----------------------------------------------------------------------
# Round 2: request shape, duplicates, delete/restore exclusion, retention
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    "payload",
    [
        {"volume_map": {"db": "db-copy"}},
        {"target": "original", "volume_map": {"db": "db-copy"}},
        {"target": "original", "volume_map": {}},
    ],
)
def test_volume_map_with_original_target_is_refused(app_client, auth_headers, seeded, payload):
    with patch("app.routers.backups.backup_service.restore_backup") as run:
        res = app_client.post(f"/api/backups/{seeded['record']}/restore", json=payload, headers=auth_headers)
    assert res.status_code == 422, res.text
    run.assert_not_called()


def test_sources_that_only_differ_by_whitespace_are_duplicates():
    from app.services.restore_targets import RestoreTargetError, validate_volume_map

    with pytest.raises(RestoreTargetError) as err:
        validate_volume_map({" db": "a-copy", "db": "b-copy"}, ["db"], lambda n: False)
    assert err.value.status == 422 and "more than once" in str(err.value)
    with pytest.raises(RestoreTargetError) as err:
        validate_volume_map({"db": "copy ", "files": " copy"}, ["db", "files"], lambda n: False)
    assert err.value.status == 422


def test_restore_is_refused_while_the_backup_is_being_deleted(app_client, auth_headers, seeded):
    from app.database import SessionLocal
    from app.services.backup_claims import claim_for_delete, queue_restore_task, release_claim

    db = SessionLocal()
    try:
        assert claim_for_delete(db, seeded["record"])
        assert queue_restore_task(db, backup_id=seeded["record"], job_name="x",
                                  target="original", volume_map=None) is None
        with patch("app.routers.backups.backup_service.restore_backup") as run:
            res = app_client.post(f"/api/backups/{seeded['record']}/restore", headers=auth_headers)
        assert res.status_code == 409 and "being deleted" in res.text
        run.assert_not_called()
        assert not claim_for_delete(db, seeded["record"])  # one claim at a time
    finally:
        release_claim(db, seeded["record"])
        db.close()


def test_delete_is_refused_while_a_restore_is_queued(app_client, auth_headers, seeded):
    from app.database import SessionLocal
    from app.services.backup_claims import claim_for_delete

    _queue_task(seeded["record"], target="original")
    db = SessionLocal()
    try:
        assert not claim_for_delete(db, seeded["record"])
    finally:
        db.close()
    res = app_client.delete(f"/api/backups/{seeded['record']}", headers=auth_headers)
    assert res.status_code == 409 and "restore" in res.text
    assert seeded["archive"].exists()


def test_failed_remote_delete_releases_the_claim(app_client, auth_headers, seeded):
    from app.database import SessionLocal
    from app.services.backup_claims import is_claimed

    with patch("app.routers.backups.storage_service.delete_remote", side_effect=OSError("nope")):
        res = app_client.delete(f"/api/backups/{seeded['record']}", headers=auth_headers)
    assert res.status_code == 500
    db = SessionLocal()
    try:
        assert not is_claimed(db, seeded["record"])
    finally:
        db.close()


def test_delete_and_restore_never_both_win(seeded):
    """Race the two single-statement guards from separate threads and sessions."""
    from sqlalchemy.exc import OperationalError

    from app.database import SessionLocal
    from app.models import RestoreTask
    from app.services.backup_claims import claim_for_delete, queue_restore_task, release_claim

    for _ in range(25):
        results = {}
        start = threading.Barrier(2)

        def claim():
            db = SessionLocal()
            try:
                start.wait()
                results["claim"] = claim_for_delete(db, seeded["record"])
            except OperationalError:
                results["claim"] = False
            finally:
                db.close()

        def queue():
            db = SessionLocal()
            try:
                start.wait()
                results["task"] = queue_restore_task(
                    db, backup_id=seeded["record"], job_name="race", target="original", volume_map=None
                )
            except OperationalError:
                results["task"] = None
            finally:
                db.close()

        threads = [threading.Thread(target=claim), threading.Thread(target=queue)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not (results["claim"] and results["task"] is not None), results

        db = SessionLocal()
        try:
            release_claim(db, seeded["record"])
            db.query(RestoreTask).filter(RestoreTask.backup_id == seeded["record"]).delete()
            db.commit()
        finally:
            db.close()


def test_retention_keeps_records_with_an_active_restore(seeded):
    from datetime import timedelta

    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, RetentionPolicy
    from app.services.rotation_service import rotation_service

    db = SessionLocal()
    policy = RetentionPolicy(name=f"rt-pol-{seeded['record']}", retention_days=3650,
                             min_backups=1, max_backups=1)
    db.add(policy)
    db.commit()
    job = db.get(BackupJob, seeded["job"])
    job.retention_id = policy.id
    old_ids = []
    for days in (10, 20):
        rec = BackupRecord(
            job_id=job.id, job_name=job.name, storage_id=seeded["storage"], status="success",
            storage_path=f"/nowhere/{job.name}_{days}.tar.gz",
            started_at=datetime.now(timezone.utc) - timedelta(days=days),
            containers_stopped="[]", volumes_backed_up="[]",
        )
        db.add(rec)
        db.commit()
        old_ids.append(rec.id)
    policy_id = policy.id
    db.close()

    busy, free = old_ids
    _queue_task(busy, target="original")
    try:
        with patch("app.services.storage_service.storage_service.delete_remote") as delete_remote:
            removed = rotation_service.apply_policy(policy_id)
        assert removed == 1
        assert [c.args[2] for c in delete_remote.call_args_list] == [f"/nowhere/{seeded['job_name']}_20.tar.gz"]
        db = SessionLocal()
        assert db.get(BackupRecord, busy) is not None
        assert db.get(BackupRecord, free) is None
        assert db.get(BackupRecord, seeded["record"]) is not None
        db.close()
    finally:
        from app.models import RestoreTask

        db = SessionLocal()
        db.query(RestoreTask).filter(RestoreTask.backup_id == busy).delete()
        db.query(BackupRecord).filter(BackupRecord.id.in_(old_ids)).delete()
        db.get(BackupJob, seeded["job"]).retention_id = None
        db.commit()
        db.query(RetentionPolicy).filter(RetentionPolicy.id == policy_id).delete()
        db.commit()
        db.close()


# ----------------------------------------------------------------------
# Round 2: tickets are not burned by failed requests
# ----------------------------------------------------------------------

def test_ticket_survives_a_404(app_client, auth_headers, seeded):
    url = app_client.post(
        f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers
    ).json()["url"]
    moved = seeded["archive"].with_suffix(".moved")
    seeded["archive"].rename(moved)
    assert app_client.get(url).status_code == 404
    moved.rename(seeded["archive"])
    res = app_client.get(url)
    assert res.status_code == 200 and res.content == seeded["bytes"]
    assert app_client.get(url).status_code == 401


def test_ticket_survives_a_refused_record(app_client, auth_headers, seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord

    url = app_client.post(
        f"/api/backups/{seeded['record']}/download-ticket", headers=auth_headers
    ).json()["url"]
    db = SessionLocal()
    db.get(BackupRecord, seeded["record"]).status = "error"
    db.commit()
    assert app_client.get(url).status_code == 400
    db.get(BackupRecord, seeded["record"]).status = "success"
    db.commit()
    db.close()
    assert app_client.get(url).status_code == 200


# ----------------------------------------------------------------------
# Round 2: download cleanup on disconnect
# ----------------------------------------------------------------------

def _endless_stream():
    import contextlib

    from app.services.storage_service import ArchiveStream

    closed = threading.Event()
    stack = contextlib.ExitStack()
    stack.callback(closed.set)
    stream = ArchiveStream(lambda n: b"x" * n, 512 * 1024 * 1024, stack)
    return stream, closed


@pytest.mark.parametrize("how", ["disconnect-message", "send-fails"])
def test_download_disconnect_closes_the_stream_and_logs(seeded, auth_headers, monkeypatch, how):
    import anyio
    from starlette.requests import ClientDisconnect

    from app.main import app
    from app.services.download_progress import download_tracker
    from app.services.storage_service import storage_service

    download_tracker.clear()
    stream, closed = _endless_stream()
    monkeypatch.setattr(storage_service, "open_stream", lambda *a, **k: stream)

    async def run():
        first_body = anyio.Event()
        calls = {"receive": 0, "bodies": 0}

        async def receive():
            calls["receive"] += 1
            if calls["receive"] == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            await first_body.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                calls["bodies"] += 1
                first_body.set()
                if how == "send-fails" and calls["bodies"] > 1:
                    raise OSError("client went away")

        path = f"/api/backups/{seeded['record']}/download"
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3" if how == "disconnect-message" else "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"host", b"testserver"), (b"authorization", auth_headers["Authorization"].encode())],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        with anyio.fail_after(30):
            try:
                await app(scope, receive, send)
            except (OSError, ClientDisconnect):
                pass  # the server's concern; what matters is the cleanup below

    anyio.run(run)
    assert closed.is_set(), "the archive stream was not closed"
    assert not stream.completed
    level, msg = _logs(seeded["job_name"])[-1]
    assert level == "warning" and "did not complete" in msg
    # The in-progress indicator clears: the download shows as cancelled.
    entry = next(e for e in download_tracker.list() if e["backup_id"] == seeded["record"])
    assert entry["state"] == "cancelled" and 0 < entry["bytes_sent"] < stream.size


def test_rclone_stream_close_kills_rclone(tmp_path, monkeypatch):
    from app.config import settings
    from app.services.storage_service import ArchiveStream, storage_service

    pidfile = tmp_path / "pid"
    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = lsjson ]; then echo \'[{"Size": 999999999999}]\'; exit 0; fi\n'
        f'echo $$ > "{pidfile}"; exec yes\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(settings, "RCLONE_BINARY", str(fake))
    monkeypatch.setattr(ArchiveStream, "CHUNK_SIZE", 4096)

    stream = storage_service.open_stream("rclone", {}, "remote:x.tar.gz")
    it = iter(stream)
    assert next(it)
    pid = int(pidfile.read_text())
    stream.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_s3_stream_close_midway_closes_the_body(monkeypatch):
    from app.services.storage_service import ArchiveStream, StorageService, storage_service

    body = io.BytesIO(b"y" * 10000)

    class Client:
        def get_object(self, Bucket, Key):
            return {"Body": body, "ContentLength": 10000}

    monkeypatch.setattr(StorageService, "_s3_client", staticmethod(lambda config: Client()))
    monkeypatch.setattr(ArchiveStream, "CHUNK_SIZE", 100)
    stream = storage_service.open_stream("s3", {"bucket": "b"}, "s3://b/x.tar.gz")
    assert next(iter(stream))
    stream.close()
    assert body.closed


# ----------------------------------------------------------------------
# Round 3: original restores that fail on their own
# ----------------------------------------------------------------------

def test_original_partial_failure_leaves_containers_stopped_and_pauses_the_job(seeded):
    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"}, fail_import={"files"},
                      helpers={"h": (f"restore-{tid}", {"files"}), "other": ("backup-999999", {"files"})})
    _run(seeded["record"], tid, fake)

    assert fake.stopped == ["c1"] and fake.started == []
    assert fake.import_owners == {"db": f"restore-{tid}", "files": f"restore-{tid}"}
    assert fake.removed_helpers == ["h"] and "other" in fake.helpers
    task = _task(tid)
    assert task.status == "error"
    assert "Volume(s) files may be incomplete" in task.message
    assert "db" not in task.message.split("may be incomplete")[0].split("Volume(s)")[1]
    assert "Containers left stopped: app" in task.message
    assert _job(seeded["job"]).attention_reason
    assert _logs(seeded["job_name"])[-1] == ("error", task.message)


def test_original_exception_between_volumes_leaves_containers_stopped(seeded):
    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"})
    real_import = fake.import_volume

    def second_fails(name, tar_path, root=None, owner=None):
        if name == "files":
            raise RuntimeError("daemon went away")
        return real_import(name, tar_path, root, owner)

    fake.import_volume = second_fails
    _run(seeded["record"], tid, fake)
    assert fake.started == []
    task = _task(tid)
    assert task.status == "error" and "daemon went away" in task.message
    assert "Volume(s) files may be incomplete" in task.message
    assert "Containers left stopped: app" in task.message
    assert _job(seeded["job"]).attention_reason


def test_corrupt_archive_is_refused_before_containers_are_stopped(seeded):
    seeded["archive"].write_bytes(b"not a tar.gz at all")
    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)
    assert fake.stopped == [] and fake.imported == {}
    assert _task(tid).status == "error"


def test_original_failure_before_any_write_restarts_containers(seeded):
    """The volumes about to be written cannot be saved: stopped, but nothing imported."""
    from app.services.backup_service import BackupService, backup_service

    def set_task(db, task, **fields):
        if "volumes_touched" in fields:
            raise RuntimeError("database is locked")
        BackupService._set_task(db, task, **fields)

    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"})
    with patch.object(backup_service, "_set_task", set_task):
        _run(seeded["record"], tid, fake)
    assert fake.stopped == ["c1"] and fake.started == ["c1"]
    assert fake.imported == {}
    task = _task(tid)
    assert task.status == "error" and "data is unchanged" in task.message
    assert _job(seeded["job"]).attention_reason is None


def test_original_full_success_restarts_and_does_not_pause(seeded):
    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)
    assert fake.started == ["c1"]
    assert _task(tid).status == "success"
    assert _job(seeded["job"]).attention_reason is None


def test_stage_updates_are_best_effort():
    from types import SimpleNamespace

    from app.services.backup_service import BackupService

    class LockedDB:
        rolled_back = False

        def commit(self):
            raise RuntimeError("database is locked")

        def rollback(self):
            LockedDB.rolled_back = True

    BackupService._set_stage(LockedDB(), SimpleNamespace(stage=None), "Importing volume x (1/2)")
    assert LockedDB.rolled_back


# ----------------------------------------------------------------------
# Round 3: jobs needing attention
# ----------------------------------------------------------------------

def _flag(job_id, reason="A restore from backup #1 left volume(s) db incomplete."):
    from app.database import SessionLocal
    from app.models import BackupJob

    db = SessionLocal()
    job = db.get(BackupJob, job_id)
    job.attention_reason = reason
    job.attention_since = datetime.now(timezone.utc)
    db.commit()
    db.close()


def test_flag_jobs_for_attention_finds_jobs_by_volume(seeded):
    from app.database import SessionLocal
    from app.services.backup_service import flag_jobs_for_attention

    db = SessionLocal()
    try:
        assert flag_jobs_for_attention(db, ["files"], None, "why") == [seeded["job_name"]]
        assert flag_jobs_for_attention(db, ["unrelated-volume"], None, "why") == []
    finally:
        db.close()
    assert _job(seeded["job"]).attention_reason == "why"


def test_run_now_warns_for_a_job_needing_attention(app_client, auth_headers, seeded):
    with patch("app.routers.jobs.backup_service.run_backup") as run:
        assert app_client.post(f"/api/jobs/{seeded['job']}/run", headers=auth_headers).status_code == 200
        _flag(seeded["job"])
        res = app_client.post(f"/api/jobs/{seeded['job']}/run", headers=auth_headers)
        assert res.status_code == 409
        assert res.json()["detail"]["code"] == "job_needs_attention"
        assert run.call_count == 1
        res = app_client.post(f"/api/jobs/{seeded['job']}/run?force=true", headers=auth_headers)
        assert res.status_code == 200 and run.call_count == 2


def test_acknowledge_attention_resumes_the_job(app_client, auth_headers, seeded):
    _flag(seeded["job"])
    with patch("app.routers.jobs.docker_service.find_containers_by_label", return_value=[]):
        job = app_client.get(f"/api/jobs/{seeded['job']}", headers=auth_headers).json()
    assert job["attention_reason"].startswith("A restore from backup #1")
    res = app_client.post(f"/api/jobs/{seeded['job']}/acknowledge-attention", headers=auth_headers)
    assert res.status_code == 200
    assert _job(seeded["job"]).attention_reason is None
    assert _logs(seeded["job_name"])[-1][1].startswith("Marked as fixed")


def test_scheduled_backup_is_skipped_for_a_job_needing_attention(seeded):
    from app.services.scheduler_service import SchedulerService

    with patch("app.services.backup_service.backup_service.run_backup") as run:
        SchedulerService._run_backup(seeded["job"])
        assert run.call_count == 1
        _flag(seeded["job"])
        SchedulerService._run_backup(seeded["job"])
        assert run.call_count == 1
    assert _logs(seeded["job_name"])[-1][0] == "warning"


def _retention_setup(seeded, ages=(10, 20)):
    from datetime import timedelta

    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, RetentionPolicy

    db = SessionLocal()
    policy = RetentionPolicy(name=f"rt-pol-{seeded['record']}-{next(_n)}", retention_days=3650,
                             min_backups=1, max_backups=1)
    db.add(policy)
    db.commit()
    db.get(BackupJob, seeded["job"]).retention_id = policy.id
    ids = []
    for days in ages:
        rec = BackupRecord(
            job_id=seeded["job"], job_name=seeded["job_name"], storage_id=seeded["storage"],
            status="success", storage_path=f"/nowhere/{seeded['job_name']}_{days}.tar.gz",
            started_at=datetime.now(timezone.utc) - timedelta(days=days),
            containers_stopped="[]", volumes_backed_up="[]",
        )
        db.add(rec)
        db.commit()
        ids.append(rec.id)
    policy_id = policy.id
    db.close()
    return policy_id, ids


def _retention_teardown(seeded, policy_id, ids):
    from app.database import SessionLocal
    from app.models import BackupDeleteClaim, BackupJob, BackupRecord, RetentionPolicy

    db = SessionLocal()
    db.query(BackupDeleteClaim).filter(BackupDeleteClaim.backup_id.in_(ids)).delete()
    db.query(BackupRecord).filter(BackupRecord.id.in_(ids)).delete()
    db.get(BackupJob, seeded["job"]).retention_id = None
    db.commit()
    db.query(RetentionPolicy).filter(RetentionPolicy.id == policy_id).delete()
    db.commit()
    db.close()


def test_retention_is_paused_for_a_job_needing_attention(seeded):
    from app.services.rotation_service import rotation_service

    policy_id, ids = _retention_setup(seeded)
    try:
        _flag(seeded["job"])
        with patch("app.services.storage_service.storage_service.delete_remote") as delete_remote:
            assert rotation_service.apply_policy(policy_id) == 0
        delete_remote.assert_not_called()
        assert any(
            lvl == "warning" and "Retention skipped" in m for lvl, m in _logs(seeded["job_name"])
        )
    finally:
        _retention_teardown(seeded, policy_id, ids)


# ----------------------------------------------------------------------
# Round 3: claims never leak
# ----------------------------------------------------------------------

def _age_claim(backup_id, minutes):
    from datetime import timedelta

    from app.database import SessionLocal
    from app.models import BackupDeleteClaim

    db = SessionLocal()
    claim = db.get(BackupDeleteClaim, backup_id)
    claim.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db.commit()
    db.close()


def test_delete_releases_its_claim_on_any_failure(app_client, auth_headers, seeded):
    from sqlalchemy.orm import Session

    from app.database import SessionLocal
    from app.services.backup_claims import is_claimed

    with patch("app.routers.backups.storage_service.delete_remote"), \
         patch.object(Session, "delete", side_effect=RuntimeError("db exploded")):
        with pytest.raises(RuntimeError):
            app_client.delete(f"/api/backups/{seeded['record']}", headers=auth_headers)
    db = SessionLocal()
    try:
        assert not is_claimed(db, seeded["record"])
    finally:
        db.close()


def test_stale_claims_expire(seeded):
    from app.database import SessionLocal
    from app.services.backup_claims import claim_for_delete, is_claimed, queue_restore_task, release_claim

    db = SessionLocal()
    try:
        assert claim_for_delete(db, seeded["record"])
        _age_claim(seeded["record"], 29)
        assert is_claimed(db, seeded["record"])
        assert queue_restore_task(db, backup_id=seeded["record"], job_name="x",
                                  target="original", volume_map=None) is None
        _age_claim(seeded["record"], 31)
        assert not is_claimed(db, seeded["record"])
        assert claim_for_delete(db, seeded["record"])  # replaces the stale one
        release_claim(db, seeded["record"])
        assert claim_for_delete(db, seeded["record"])
        _age_claim(seeded["record"], 31)
        assert queue_restore_task(db, backup_id=seeded["record"], job_name="x",
                                  target="original", volume_map=None) is not None
    finally:
        release_claim(db, seeded["record"])
        db.close()


class _Killed(BaseException):
    """Stands in for the worker process being killed mid-retention."""


def test_killed_retention_commits_earlier_deletes_and_its_claim_expires(seeded):
    from app.database import SessionLocal
    from app.models import BackupRecord
    from app.services.backup_claims import is_claimed, queue_restore_task
    from app.services.rotation_service import rotation_service

    policy_id, ids = _retention_setup(seeded, ages=(10, 20, 30))
    newest_old, middle, oldest = ids  # all three exceed max_backups=1 (the seeded record is newest)
    calls = []

    def delete_remote(storage_type, config, path):
        calls.append(path)
        if len(calls) == 2:
            raise _Killed()

    try:
        with patch("app.services.storage_service.storage_service.delete_remote", side_effect=delete_remote):
            with pytest.raises(_Killed):
                rotation_service.apply_policy(policy_id)
        db = SessionLocal()
        try:
            # The first deletion was committed by the next record's claim.
            assert db.get(BackupRecord, newest_old) is None
            # The record being deleted when it was killed keeps its row and an
            # unexpired claim, which blocks restores...
            assert db.get(BackupRecord, middle) is not None
            assert is_claimed(db, middle)
            assert queue_restore_task(db, backup_id=middle, job_name="x",
                                      target="original", volume_map=None) is None
        finally:
            db.close()
        # ...until it expires.
        _age_claim(middle, 31)
        db = SessionLocal()
        try:
            assert queue_restore_task(db, backup_id=middle, job_name="x",
                                      target="original", volume_map=None) is not None
        finally:
            db.close()
    finally:
        from app.models import RestoreTask

        db = SessionLocal()
        db.query(RestoreTask).filter(RestoreTask.backup_id.in_(ids)).delete()
        db.commit()
        db.close()
        _retention_teardown(seeded, policy_id, ids)


def test_claim_failure_reasons(seeded):
    from app.database import SessionLocal
    from app.services.backup_claims import (
        REASON_DELETING, REASON_GONE, REASON_RESTORING, claim_failure_reason, claim_for_delete,
        release_claim,
    )

    db = SessionLocal()
    try:
        assert claim_failure_reason(db, 987654321) == REASON_GONE
        assert claim_for_delete(db, seeded["record"])
        assert claim_failure_reason(db, seeded["record"]) == REASON_DELETING
        release_claim(db, seeded["record"])
        _queue_task(seeded["record"], target="original")
        assert claim_failure_reason(db, seeded["record"]) == REASON_RESTORING
    finally:
        db.close()


def test_two_connection_race_between_delete_and_restore(seeded):
    """Two engines (so two SQLite connections) on the same file, racing the guards."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import sessionmaker

    from app.config import settings
    from app.database import _set_sqlite_pragmas
    from app.models import RestoreTask
    from app.services.backup_claims import claim_for_delete, queue_restore_task, release_claim

    engines = []
    makers = []
    for _ in range(2):
        eng = create_engine(f"sqlite:///{settings.db_file_path}")
        event.listen(eng, "connect", _set_sqlite_pragmas)
        engines.append(eng)
        makers.append(sessionmaker(bind=eng))
    try:
        wins = {"claim": 0, "task": 0}
        for _ in range(30):
            results = {}
            start = threading.Barrier(2)

            def claim():
                db = makers[0]()
                try:
                    start.wait()
                    results["claim"] = claim_for_delete(db, seeded["record"])
                except OperationalError:
                    results["claim"] = False
                finally:
                    db.close()

            def queue():
                db = makers[1]()
                try:
                    start.wait()
                    results["task"] = queue_restore_task(
                        db, backup_id=seeded["record"], job_name="race",
                        target="original", volume_map=None,
                    )
                except OperationalError:
                    results["task"] = None
                finally:
                    db.close()

            threads = [threading.Thread(target=claim), threading.Thread(target=queue)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert not (results["claim"] and results["task"] is not None), results
            wins["claim"] += bool(results["claim"])
            wins["task"] += results["task"] is not None

            db = makers[0]()
            try:
                release_claim(db, seeded["record"])
                db.query(RestoreTask).filter(RestoreTask.backup_id == seeded["record"]).delete()
                db.commit()
            finally:
                db.close()
        assert wins["claim"] + wins["task"] > 0
    finally:
        for eng in engines:
            eng.dispose()


# ----------------------------------------------------------------------
# Round 3: a restore that worked but could not save its result
# ----------------------------------------------------------------------

def test_new_volume_restore_keeps_volumes_when_saving_the_result_fails(seeded):
    from app.services.backup_service import BackupService

    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy"}, job_name=seeded["job_name"])
    fake = FakeDocker()
    real_finish = BackupService._finish_task
    calls = []

    def flaky_finish(self, db, task, status, message):
        calls.append(status)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real_finish(self, db, task, status, message)

    with patch.object(BackupService, "_finish_task", flaky_finish):
        _run(seeded["record"], tid, fake)
    assert fake.removed == [] and "db-copy" in fake.existing
    assert calls == ["success", "success"]
    assert _task(tid).status == "success"


def test_safety_net_after_the_worker_never_removes_volumes(seeded):
    """The worker restored, could not save its result, and ended: the finally
    in _do_restore marks the task but keeps the new volumes."""
    from app.services.backup_service import backup_service

    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy"}, job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db-copy": {"dvbm.restore-task": str(tid)}})

    def worker_ran_but_result_lost(entity_id, kind, task_id=None):
        _set_running(task_id, volumes_touched=json.dumps(["db-copy"]))

    with patch.object(backup_service, "_run_with_timeout", side_effect=worker_ran_but_result_lost), \
         patch("app.services.docker_service.docker_service", fake), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._do_restore(seeded["record"], tid)
    assert fake.removed == [] and "db-copy" in fake.existing
    task = _task(tid)
    assert task.status == "error" and "check its volumes" in task.message


# ----------------------------------------------------------------------
# Round 3: aborted FTP downloads do not wait for QUIT
# ----------------------------------------------------------------------

class _FakeFTP:
    def __init__(self):
        self.quit_called = self.close_called = False
        self.data = io.BytesIO(b"z" * 5000)

    def voidcmd(self, cmd):
        return "200"

    def size(self, path):
        return 5000

    def transfercmd(self, cmd):
        ftp = self

        class Conn:
            def settimeout(self, t):
                pass

            def recv(self, n):
                return ftp.data.read(min(n, 1000))

            def close(self):
                pass

        return Conn()

    def voidresp(self):
        return "226"

    def quit(self):
        self.quit_called = True

    def close(self):
        self.close_called = True


@pytest.mark.parametrize("complete", [True, False])
def test_ftp_stream_quits_only_after_a_complete_transfer(monkeypatch, complete):
    from app.services.storage_service import StorageService, storage_service

    fake = _FakeFTP()
    monkeypatch.setattr(StorageService, "_ftp_open", staticmethod(lambda config, timeout=None: fake))
    stream = storage_service.open_stream("ftp", {"host": "h"}, "/backups/x.tar.gz")
    if complete:
        assert len(b"".join(stream)) == 5000
        assert fake.quit_called and not fake.close_called
    else:
        assert next(iter(stream))
        stream.close()
        assert fake.close_called and not fake.quit_called


# ----------------------------------------------------------------------
# Data safety: local storage vs the temp dir, import names, restore stops
# ----------------------------------------------------------------------

@pytest.fixture
def staging(tmp_path, monkeypatch):
    """BACKUP_TEMP_DIR inside an allowed localfs root, so only the overlap check can refuse it."""
    from app.config import settings
    from app.services.storage_service import StorageService

    root = tmp_path / "root"
    temp_dir = root / "staging"
    temp_dir.mkdir(parents=True)
    monkeypatch.setattr(StorageService, "LOCALFS_ROOTS", (str(root),))
    monkeypatch.setattr(settings, "BACKUP_TEMP_DIR", temp_dir)
    return temp_dir


def _storage_count(name):
    from app.database import SessionLocal
    from app.models import StorageBackend

    db = SessionLocal()
    try:
        return db.query(StorageBackend).filter(StorageBackend.name == name).count()
    finally:
        db.close()


@pytest.mark.parametrize("where", ["same", "inside", "parent"])
def test_localfs_storage_overlapping_the_temp_dir_is_rejected_on_create(
    app_client, auth_headers, staging, where
):
    path = {"same": staging, "inside": staging / "keep", "parent": staging.parent}[where]
    name = f"overlap-{where}-{next(_n)}"
    res = app_client.post(
        "/api/storages",
        json={"name": name, "type": "localfs", "config": {"path": str(path)}},
        headers=auth_headers,
    )
    assert res.status_code == 422, res.text
    assert "temporary staging directory" in res.json()["detail"]
    assert _storage_count(name) == 0


def test_localfs_storage_beside_the_temp_dir_is_accepted_and_cannot_move_onto_it(
    app_client, auth_headers, staging
):
    from app.database import SessionLocal
    from app.models import StorageBackend

    name = f"beside-{next(_n)}"
    good = staging.parent / "archives"
    res = app_client.post(
        "/api/storages",
        json={"name": name, "type": "localfs", "config": {"path": str(good)}},
        headers=auth_headers,
    )
    assert res.status_code == 201, res.text
    sid = res.json()["id"]
    try:
        res = app_client.put(
            f"/api/storages/{sid}",
            json={"config": {"path": str(staging / "x")}},
            headers=auth_headers,
        )
        assert res.status_code == 422, res.text
        assert json.loads(_storage_config(sid))["path"] == str(good)
    finally:
        db = SessionLocal()
        db.query(StorageBackend).filter(StorageBackend.id == sid).delete()
        db.commit()
        db.close()


def _storage_config(sid):
    from app.database import SessionLocal
    from app.models import StorageBackend

    db = SessionLocal()
    try:
        return db.get(StorageBackend, sid).config_json
    finally:
        db.close()


@pytest.mark.parametrize("path", ["/backups", "/backups/archive"])
def test_localfs_storage_under_backups_is_refused_and_points_to_local_backups(path, monkeypatch):
    """/backups is the default temp dir: it is no longer an allowed root."""
    from app.config import settings
    from app.services.storage_service import StorageService

    with pytest.raises(ValueError) as err:
        StorageService._localfs_resolve(path)
    assert "/local-backups" in str(err.value)

    # With the default temp dir it is refused as an overlap, naming the fix too.
    monkeypatch.setattr(settings, "BACKUP_TEMP_DIR", Path("/backups"))
    with pytest.raises(ValueError) as err:
        StorageService.validate_localfs_path(path)
    assert "temporary staging directory" in str(err.value)
    assert "/local-backups" in str(err.value)


def test_localfs_upload_into_the_temp_dir_is_refused(staging):
    from app.services.storage_service import storage_service

    archive = staging / "job_20261205_120000.tar.gz"
    archive.write_bytes(b"archive")
    with pytest.raises(ValueError, match="temporary staging directory"):
        storage_service.upload("localfs", {"path": str(staging)}, str(archive), archive.name)
    assert archive.read_bytes() == b"archive"


class _BackupDocker:
    """Just enough Docker for one successful-looking _run_backup."""

    def __init__(self):
        self.stopped, self.started = [], []

    def find_containers_by_label(self, *a, **k):
        return [{"id": "c1", "name": "app", "status": "running"}]

    def get_container_volumes(self, cid):
        return [{"name": "db"}]

    def stop_containers(self, ids, *a, **k):
        self.stopped.extend(ids)
        return list(ids)

    def start_containers(self, ids):
        self.started.extend(ids)
        return list(ids)

    def export_volume(self, name, dest_dir, owner=None):
        out = os.path.join(dest_dir, f"{name}.tar")
        with tarfile.open(out, "w") as tar:
            data = b"select 1;\n"
            info = tarfile.TarInfo("dump.sql")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return out


def test_backup_to_a_storage_in_the_temp_dir_fails_and_keeps_no_success(app_client, staging):
    """Before: the upload saw source == destination, the record was saved as a
    success, then the temp archive (the only copy) was deleted."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, StorageBackend
    from app.services.backup_service import backup_service

    n = next(_n)
    db = SessionLocal()
    storage = StorageBackend(name=f"tmpstore-{n}", type="localfs",
                             config_json=json.dumps({"path": str(staging)}))
    db.add(storage)
    db.commit()
    job = BackupJob(name=f"tmpjob-{n}", storage_id=storage.id, label_key="dvbm.job",
                    label_value=f"tmpjob-{n}")
    db.add(job)
    db.commit()
    job_id, storage_id = job.id, storage.id
    db.close()

    fake = _BackupDocker()
    try:
        with patch("app.services.docker_service.docker_service", fake), \
             patch("app.services.notification_service.notification_service.notify_event"):
            backup_service._run_backup(job_id)
        db = SessionLocal()
        records = db.query(BackupRecord).filter(BackupRecord.job_id == job_id).all()
        assert [r.status for r in records] == ["error"]
        assert "temporary staging directory" in records[0].error_message
        assert fake.started == ["c1"]
        db.close()
    finally:
        db = SessionLocal()
        db.query(BackupRecord).filter(BackupRecord.job_id == job_id).delete()
        db.query(BackupJob).filter(BackupJob.id == job_id).delete()
        db.query(StorageBackend).filter(StorageBackend.id == storage_id).delete()
        db.commit()
        db.close()


def test_archive_name_pattern_matches_only_the_jobs_own_names():
    from app.services.backup_service import archive_name, archive_name_pattern

    when = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
    assert archive_name_pattern("app").match(archive_name("app", when))
    assert not archive_name_pattern("app").match(archive_name("app_db", when))
    assert not archive_name_pattern("app_db").match(archive_name("app", when))
    assert not archive_name_pattern("app").match("app_old.tar.gz")
    assert not archive_name_pattern("app.x").match(archive_name("appyx", when))


@pytest.fixture
def two_jobs(app_client, archive_dir):
    """Jobs "<base>" and "<base>_db" sharing one localfs storage."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, LogEntry, RetentionPolicy, StorageBackend

    n = next(_n)
    base = f"pfx{n}"
    db = SessionLocal()
    storage = StorageBackend(name=f"pfx-store-{n}", type="localfs",
                             config_json=json.dumps({"path": str(archive_dir)}))
    db.add(storage)
    db.commit()
    policy = RetentionPolicy(name=f"pfx-pol-{n}", retention_days=3650, min_backups=1, max_backups=1)
    db.add(policy)
    db.commit()
    app_job = BackupJob(name=base, storage_id=storage.id, label_key="dvbm.job",
                        label_value=base, retention_id=policy.id)
    db_job = BackupJob(name=f"{base}_db", storage_id=storage.id, label_key="dvbm.job",
                       label_value=f"{base}_db")
    db.add_all([app_job, db_job])
    db.commit()
    files = {
        "own_old": archive_dir / f"{base}_20261201_120000.tar.gz",
        "own_new": archive_dir / f"{base}_20261205_120000.tar.gz",
        "other": archive_dir / f"{base}_db_20261101_120000.tar.gz",
        "odd": archive_dir / f"{base}_manual.tar.gz",
    }
    for f in files.values():
        f.write_bytes(b"x")
    ids = {"app": app_job.id, "db": db_job.id, "storage": storage.id, "policy": policy.id}
    db.close()
    yield {**ids, "files": files, "base": base}

    db = SessionLocal()
    db.query(BackupRecord).filter(BackupRecord.job_id.in_([ids["app"], ids["db"]])).delete()
    db.query(LogEntry).filter(LogEntry.job_name.in_([base, f"{base}_db"])).delete()
    db.query(BackupJob).filter(BackupJob.id.in_([ids["app"], ids["db"]])).delete()
    db.query(RetentionPolicy).filter(RetentionPolicy.id == ids["policy"]).delete()
    db.query(StorageBackend).filter(StorageBackend.id == ids["storage"]).delete()
    db.commit()
    db.close()


def test_import_does_not_take_another_jobs_archives(app_client, auth_headers, two_jobs):
    from app.database import SessionLocal
    from app.models import BackupRecord

    res = app_client.post(f"/api/backups/import?job_id={two_jobs['app']}", headers=auth_headers)
    assert res.status_code == 200, res.text
    assert (res.json()["imported"], res.json()["total_found"]) == (2, 2)
    db = SessionLocal()
    try:
        paths = sorted(
            r.storage_path
            for r in db.query(BackupRecord).filter(BackupRecord.job_id == two_jobs["app"])
        )
    finally:
        db.close()
    files = two_jobs["files"]
    assert paths == sorted([str(files["own_old"]), str(files["own_new"])])


def test_retention_after_import_never_prunes_another_jobs_archives(
    app_client, auth_headers, two_jobs
):
    from app.services.rotation_service import rotation_service

    res = app_client.post(f"/api/backups/import?job_id={two_jobs['app']}", headers=auth_headers)
    assert res.status_code == 200, res.text
    rotation_service.apply_policy(two_jobs["policy"])
    files = two_jobs["files"]
    assert files["other"].exists(), "retention for one job deleted another job's archive"
    assert files["own_new"].exists()
    assert not files["own_old"].exists()


def _clear_volume_list(record_id):
    from app.database import SessionLocal
    from app.models import BackupRecord

    db = SessionLocal()
    db.get(BackupRecord, record_id).volumes_backed_up = "[]"
    db.commit()
    db.close()


def test_original_restore_of_a_record_without_volume_list_is_refused(
    app_client, auth_headers, seeded
):
    """Before: an empty list meant "restore whatever the archive names"."""
    _clear_volume_list(seeded["record"])
    with patch("app.routers.backups.backup_service.restore_backup") as run:
        res = app_client.post(f"/api/backups/{seeded['record']}/restore", headers=auth_headers)
    assert res.status_code == 409, res.text
    assert "into new volumes" in res.json()["detail"]
    run.assert_not_called()

    # The worker refuses too, before stopping or writing anything.
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    _run(seeded["record"], tid, fake)
    assert fake.imported == {} and fake.stopped == []
    task = _task(tid)
    assert task.status == "error" and "does not record which volumes" in task.message


def test_record_without_volume_list_can_still_restore_into_new_volumes(seeded):
    _clear_volume_list(seeded["record"])
    tid = _queue_task(seeded["record"], volume_map={"db": "db-copy"})
    fake = FakeDocker()
    _run(seeded["record"], tid, fake)
    assert set(fake.imported) == {"db-copy"} and fake.stopped == []
    assert _task(tid).status == "success"


def test_unlabelled_container_using_the_volume_is_stopped_and_restarted(seeded):
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    fake.volume_users = {
        "db": [{"id": "c9", "name": "sidecar", "status": "running"}],
        "files": [{"id": "c1", "name": "app", "status": "running"}],
    }
    _run(seeded["record"], tid, fake)
    assert sorted(fake.stopped) == ["c1", "c9"]
    assert sorted(fake.started) == ["c1", "c9"]
    task = _task(tid)
    assert task.status == "success"
    assert json.loads(task.containers_stopped) == ["app", "sidecar"]


def test_unlabelled_container_stays_stopped_after_an_incomplete_restore(seeded):
    tid = _queue_task(seeded["record"], target="original", job_name=seeded["job_name"])
    fake = FakeDocker(existing={"db", "files"}, fail_import={"files"})
    fake.volume_users = {"files": [{"id": "c9", "name": "sidecar", "status": "running"}]}
    _run(seeded["record"], tid, fake)
    assert sorted(fake.stopped) == ["c1", "c9"] and fake.started == []
    assert "sidecar" in _task(tid).message


class _ListFailsClient:
    """A Docker client whose container listing always fails."""

    class containers:  # noqa: N801 - mirrors docker.DockerClient.containers
        @staticmethod
        def list(**kwargs):
            raise RuntimeError("daemon unreachable")


def test_docker_error_while_finding_containers_aborts_restore_before_any_write(seeded):
    """Before: the listing error was swallowed as "no containers" and the
    volumes were overwritten with their containers still running."""
    from unittest.mock import MagicMock

    from app.services.docker_service import DockerService

    svc = DockerService()
    svc._client = _ListFailsClient()
    svc.import_volume = MagicMock(return_value=True)
    svc.stop_containers = MagicMock(side_effect=lambda ids, *a, **k: list(ids))
    svc.start_containers = MagicMock(return_value=[])
    tid = _queue_task(seeded["record"], target="original")
    _run(seeded["record"], tid, svc)

    svc.import_volume.assert_not_called()
    svc.stop_containers.assert_not_called()
    task = _task(tid)
    assert task.status == "error"
    assert "Could not check which containers use the volumes" in task.message
    assert "daemon unreachable" in task.message


def test_docker_error_listing_volume_users_aborts_restore(seeded):
    tid = _queue_task(seeded["record"], target="original")
    fake = FakeDocker(existing={"db", "files"})
    def broken(name):
        raise RuntimeError("volume filter failed")

    fake.running_containers_using_volume = broken
    _run(seeded["record"], tid, fake)
    assert fake.imported == {} and fake.stopped == [] and fake.started == []
    assert "volume filter failed" in _task(tid).message


def test_running_containers_using_volume_filters_by_volume_and_fails_closed():
    from unittest.mock import MagicMock

    from app.services.docker_service import DockerService

    svc = DockerService()
    client = MagicMock()
    c = MagicMock()
    c.attrs = {"Mounts": [{"Type": "volume", "Name": "db"}]}
    c.name, c.short_id, c.status, c.labels = "sidecar", "c9", "running", {}
    c.image.tags = ["img:1"]
    client.containers.list.return_value = [c]
    svc._client = client
    assert [x["name"] for x in svc.running_containers_using_volume("db")] == ["sidecar"]
    client.containers.list.assert_called_once_with(all=False, filters={"volume": "db"})

    svc._client = _ListFailsClient()
    with pytest.raises(RuntimeError, match="daemon unreachable"):
        svc.running_containers_using_volume("db")
    with pytest.raises(RuntimeError):
        svc.find_containers_by_label("k", "v", strict=True)
    with pytest.raises(RuntimeError):
        svc.list_containers(all=False, strict=True)
    assert svc.find_containers_by_label("k", "v") == []
