"""Restore to a new volume, and archive download, against real Docker volumes.

Restore-to-new must produce new volumes holding exactly the archive's contents
while the original volumes and the containers using them are left alone; a
download must return the stored archive byte for byte.
"""

from __future__ import annotations

import json
import time
import uuid
from unittest.mock import patch

import pytest

from .harness import WORKLOAD_IMAGE
from .test_backup_restore import BACKENDS, LABEL_KEY, run_backup


@pytest.fixture(scope="module")
def api(app_env):
    from fastapi.testclient import TestClient

    from app.auth import get_current_user
    from app.main import app

    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def auth_headers():
    from app.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token()}"}


def _new_volume_name(env, suffix):
    """A target name inside the harness namespace, removed at teardown."""
    name = env.name(f"{suffix}-{uuid.uuid4().hex[:4]}")
    env._volumes.append(name)
    return name


def _queue_task(record_id, volume_map, target="new"):
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    try:
        task = RestoreTask(
            backup_id=record_id, target=target, status="queued",
            volume_map=json.dumps(volume_map) if volume_map else None,
        )
        db.add(task)
        db.commit()
        return task.id
    finally:
        db.close()


def _task(task_id):
    from app.database import SessionLocal
    from app.models import RestoreTask

    db = SessionLocal()
    try:
        task = db.get(RestoreTask, task_id)
        db.expunge(task)
        return task
    finally:
        db.close()


def _logs(job_name):
    from app.database import SessionLocal
    from app.models import LogEntry

    db = SessionLocal()
    try:
        rows = db.query(LogEntry).filter(LogEntry.job_name == job_name).order_by(LogEntry.id)
        return [(r.level, r.message) for r in rows]
    finally:
        db.close()


def _container_state(container):
    container.reload()
    state = container.attrs["State"]
    return container.status, state.get("StartedAt"), state.get("Pid")


def _wait_task(api, restore_id, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = api.get(f"/api/restores/{restore_id}").json()
        if task["status"] not in ("queued", "running"):
            return task
        time.sleep(0.5)
    raise TimeoutError(f"restore {restore_id} did not finish")


def test_restore_to_new_volumes_leaves_originals_and_containers_alone(
    env, make_storage, make_job, localfs_config
):
    """Two volumes restored into two new ones; the originals keep their *current* data."""
    from app.services.backup_service import backup_service

    job_name = f"rtnew-{env.run_id}"
    at_backup_a = {"db/dump.sql": "create table t;\n", "conf.ini": "[a]\nx=1\n"}
    at_backup_b = {"uploads/img.bin": "z" * 5000, "notes.txt": "first\n"}
    vol_a = env.create_volume("rtnew-a", at_backup_a)
    vol_b = env.create_volume("rtnew-b", at_backup_b)
    container = env.create_workload(
        "rtnew-app", volumes={vol_a: "/a", vol_b: "/b"}, labels={LABEL_KEY: job_name}
    )

    storage = make_storage(f"store-rtnew-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    # The originals move on after the backup; restore-to-new must not roll them back.
    env.write_volume(vol_a, {"conf.ini": "[a]\nx=2\n", "after.txt": "written later\n"})
    current_a = env.read_volume(vol_a)
    current_b = env.read_volume(vol_b)
    before = _container_state(container)
    assert before[0] == "running"

    new_a = _new_volume_name(env, "copy-a")
    new_b = _new_volume_name(env, "copy-b")
    task_id = _queue_task(record.id, {vol_a: new_a, vol_b: new_b})
    backup_service._run_restore(record.id, task_id)

    task = _task(task_id)
    assert task.status == "success", task.message
    assert env.read_volume(new_a) == at_backup_a
    assert env.read_volume(new_b) == at_backup_b
    assert env.read_volume(vol_a) == current_a, "original volume was modified"
    assert env.read_volume(vol_b) == current_b, "original volume was modified"
    # Same start time and PID: the container was never stopped or restarted.
    assert _container_state(container) == before

    labels = env.client.volumes.get(new_a).attrs.get("Labels") or {}
    assert labels.get("dvbm.restored-from-backup") == str(record.id)
    assert labels.get("dvbm.restore-task") == str(task_id)

    logs = _logs(job_name)
    assert logs[-1][0] == "success" and new_a in logs[-1][1] and new_b in logs[-1][1]
    assert any(lvl == "info" and new_a in msg for lvl, msg in logs)


def test_restore_to_new_never_overwrites_an_existing_volume(
    env, make_storage, make_job, localfs_config
):
    from app.services.backup_service import backup_service

    job_name = f"rtexist-{env.run_id}"
    vol = env.create_volume("rtexist-src", {"data.txt": "from backup\n"})
    env.create_workload("rtexist-app", volumes={vol: "/d"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"store-rtexist-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    # Appears after the request was validated: the worker must still refuse.
    occupied = env.create_volume("rtexist-occupied", {"keep.txt": "someone else's data\n"})
    task_id = _queue_task(record.id, {vol: occupied})
    backup_service._run_restore(record.id, task_id)

    task = _task(task_id)
    assert task.status == "error" and "already exists" in task.message
    assert env.read_volume(occupied) == {"keep.txt": "someone else's data\n"}
    assert _logs(job_name)[-1][0] == "error"


def test_restore_to_new_through_the_api_and_queue(
    api, env, make_storage, make_job, localfs_config
):
    """POST -> queued task -> real spawn worker -> success, visible in /api/restores."""
    job_name = f"rtapi-{env.run_id}"
    original = {"app.db": "rows\n" * 50}
    vol = env.create_volume("rtapi-src", original)
    container = env.create_workload("rtapi-app", volumes={vol: "/d"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"store-rtapi-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message
    before = _container_state(container)

    occupied = env.create_volume("rtapi-occupied")
    refused = api.post(
        f"/api/backups/{record.id}/restore",
        json={"target": "new", "volume_map": {vol: occupied}},
    )
    assert refused.status_code == 409

    target = _new_volume_name(env, "rtapi-copy")
    res = api.post(
        f"/api/backups/{record.id}/restore",
        json={"target": "new", "volume_map": {vol: target}},
    )
    assert res.status_code == 200, res.text
    restore_id = res.json()["restore_id"]
    queued = api.get("/api/restores?limit=200").json()
    assert restore_id in [t["id"] for t in queued]

    task = _wait_task(api, restore_id)
    assert task["status"] == "success", task["message"]
    assert task["volume_map"] == {vol: target}
    assert env.read_volume(target) == original
    assert _container_state(container) == before


def test_failed_restore_through_the_api_finishes_as_error(
    api, env, make_storage, make_job, localfs_config
):
    """A restore whose archive is gone ends as error, and its containers keep running."""
    import os

    job_name = f"rtfail-{env.run_id}"
    vol = env.create_volume("rtfail-src", {"x.txt": "x\n"})
    container = env.create_workload("rtfail-app", volumes={vol: "/d"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"store-rtfail-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message
    os.remove(record.storage_path)

    res = api.post(f"/api/backups/{record.id}/restore")
    assert res.status_code == 200, res.text
    task = _wait_task(api, res.json()["restore_id"])
    assert task["status"] == "error"
    assert task["message"].startswith("Restore failed:")
    assert env.container_status(container) == "running"
    assert _logs(job_name)[-1][0] == "error"


@pytest.mark.parametrize("config_fixture,storage_type", BACKENDS)
def test_download_is_byte_identical_to_the_stored_archive(
    request, api, auth_headers, env, make_storage, make_job, tmp_path,
    config_fixture, storage_type,
):
    from app.services.storage_service import storage_service

    storage_config = request.getfixturevalue(config_fixture)
    job_name = f"dl-{storage_type}-{env.run_id}"
    vol = env.create_volume(f"dl-{storage_type}", {"blob.bin": "q" * 200_000, "a.txt": "a\n"})
    env.create_workload(f"dl-{storage_type}-app", volumes={vol: "/d"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"store-dl-{storage_type}-{env.run_id}", storage_type, storage_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    stored = tmp_path / "stored.tar.gz"
    storage_service.download(storage_type, storage_config, record.storage_path, str(stored))

    ticket_url = api.post(
        f"/api/backups/{record.id}/download-ticket", headers=auth_headers
    ).json()["url"]
    api.app.dependency_overrides.clear()  # the ticket alone must be enough
    try:
        res = api.get(ticket_url)
    finally:
        from app.auth import get_current_user

        api.app.dependency_overrides[get_current_user] = lambda: "admin"
    assert res.status_code == 200, res.text
    assert res.content == stored.read_bytes()
    assert len(res.content) == record.size_bytes
    assert res.headers["content-type"] == "application/gzip"
    assert res.headers["content-disposition"].endswith('.tar.gz"')
    assert _logs(job_name)[-1][0] == "success"


# ----------------------------------------------------------------------
# Killed restores, helper orphans and volume labels (real Docker)
# ----------------------------------------------------------------------

def _orphan_helper(env, volume, owner, instance=None):
    """A running container labelled like a DVBM helper left by a killed worker."""
    from app.services.docker_service import docker_service

    labels = docker_service._helper_labels(owner)
    if instance is not None:
        labels[docker_service.INSTANCE_LABEL] = instance

    container = env.client.containers.create(
        WORKLOAD_IMAGE,
        command=["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1; done'],
        name=env.name(f"orphan-{uuid.uuid4().hex[:4]}"),
        labels=labels,
        volumes={volume: {"bind": "/volume_data", "mode": "rw"}},
    )
    env._containers.append(container)
    container.start()
    return container


def _gone(client, container_id):
    import docker

    try:
        client.containers.get(container_id)
        return False
    except docker.errors.NotFound:
        return True


def test_killed_restore_to_original_leaves_app_stopped_and_removes_orphan_helper(env, db):
    from app.models import RestoreTask
    from app.services.backup_service import backup_service

    vol = env.create_volume("killed-orig", {"half.txt": "partly restored\n"})
    app_container = env.create_workload(
        "killed-app", volumes={vol: "/d"}, labels={LABEL_KEY: f"killed-{env.run_id}"}, running=False
    )
    task = RestoreTask(
        backup_id=None, job_name=f"killed-{env.run_id}", target="original", status="running",
        containers_stopped=json.dumps([app_container.name]), volumes_touched=json.dumps([vol]),
    )
    db.add(task)
    db.commit()
    helper = _orphan_helper(env, vol, f"restore-{task.id}")
    # Same volume, but another run's helper, and this task's id on another
    # DVBM instance: neither is ours to remove.
    other_run = _orphan_helper(env, vol, "backup-424242")
    other_instance = _orphan_helper(env, vol, f"restore-{task.id}", instance="another-instance")

    backup_service._fail_unfinished_restore(task.id, "Job timed out after 1s")

    assert _gone(env.client, helper.id), "orphaned helper was left running"
    assert not _gone(env.client, other_run.id), "another run's helper was removed"
    assert not _gone(env.client, other_instance.id), "another instance's helper was removed"
    assert env.container_status(app_container) != "running", "container was restarted"
    env.client.volumes.get(vol)  # the volume itself is left for the user
    final = _task(task.id)
    assert final.status == "error"
    assert app_container.name in final.message and vol in final.message
    assert _logs(f"killed-{env.run_id}")[-1][0] == "error"
    db.delete(db.get(RestoreTask, task.id))
    db.commit()


def test_new_volume_cleanup_removes_helper_then_only_its_own_volume(env):
    from app.services.backup_service import RESTORE_TASK_LABEL, remove_new_volumes
    from app.services.docker_service import docker_service

    ours = _new_volume_name(env, "ours")
    labels = docker_service.create_volume(ours, labels={RESTORE_TASK_LABEL: "4242"})
    assert labels[RESTORE_TASK_LABEL] == "4242"
    helper = _orphan_helper(env, ours, "restore-4242")

    foreign = _new_volume_name(env, "foreign")
    env.client.volumes.create(name=foreign, labels={RESTORE_TASK_LABEL: "1"})
    unlabelled = env.create_volume("unlabelled")

    removed, leftovers = remove_new_volumes([ours, foreign, unlabelled], 4242)
    assert removed == [ours] and leftovers == []
    assert _gone(env.client, helper.id)
    assert not docker_service.volume_exists(ours)
    assert docker_service.volume_exists(foreign)
    assert docker_service.volume_exists(unlabelled)


def test_create_volume_reports_labels_of_an_existing_volume_created_in_between(env):
    """The TOCTOU window: Docker returns the existing volume, with its own labels."""
    from app.services.backup_service import RESTORE_TASK_LABEL
    from app.services.docker_service import docker_service

    name = _new_volume_name(env, "toctou")
    env.client.volumes.create(name=name, labels={RESTORE_TASK_LABEL: "1"})
    with patch.object(docker_service, "volume_exists", return_value=False):
        labels = docker_service.create_volume(name, labels={RESTORE_TASK_LABEL: "2"})
    assert labels[RESTORE_TASK_LABEL] == "1"


def test_new_volume_held_by_another_instance_is_reported_not_forced(env):
    from app.services.backup_service import RESTORE_TASK_LABEL, remove_new_volumes
    from app.services.docker_service import docker_service

    ours = _new_volume_name(env, "held")
    docker_service.create_volume(ours, labels={RESTORE_TASK_LABEL: "4343"})
    foreign_helper = _orphan_helper(env, ours, "restore-4343", instance="another-instance")

    removed, leftovers = remove_new_volumes([ours], 4343)
    assert removed == [] and leftovers == [ours]
    assert not _gone(env.client, foreign_helper.id)
    assert docker_service.volume_exists(ours)


def test_original_restore_failing_after_a_write_leaves_the_app_stopped(
    env, make_storage, make_job, localfs_config
):
    """Real Docker: the second volume's import fails, so the app stays down and the job pauses."""
    from app.database import SessionLocal
    from app.models import BackupJob
    from app.services.backup_service import backup_service
    from app.services.docker_service import docker_service

    job_name = f"rtpart-{env.run_id}"
    vol_a = env.create_volume("rtpart-a", {"a.txt": "A\n"})
    vol_b = env.create_volume("rtpart-b", {"b.txt": "B\n"})
    container = env.create_workload(
        "rtpart-app", volumes={vol_a: "/a", vol_b: "/b"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"store-rtpart-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    task_id = _queue_task(record.id, None, target="original")
    real_import = docker_service.import_volume

    def fail_b(name, tar, root=None, owner=None):
        if name == vol_b:
            return False
        return real_import(name, tar, root, owner=owner)

    with patch.object(docker_service, "import_volume", side_effect=fail_b):
        backup_service._run_restore(record.id, task_id)

    assert env.container_status(container) != "running", "app restarted on an incomplete volume"
    task = _task(task_id)
    assert task.status == "error"
    assert f"Volume(s) {vol_b} may be incomplete" in task.message
    assert container.name in task.message
    db = SessionLocal()
    try:
        assert db.get(BackupJob, job.id).attention_reason
    finally:
        db.close()
