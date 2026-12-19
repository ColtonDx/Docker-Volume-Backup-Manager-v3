"""Config export/import keeps backup_jobs.timeout_seconds (no Docker needed)."""

from __future__ import annotations

import io
import json
import zipfile

import pytest


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from app.auth import get_current_user
    from app.database import init_db
    from app.main import app

    init_db()
    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


_n = iter(range(1, 1_000_000))


@pytest.fixture(scope="module")
def localfs_root(tmp_path_factory):
    return tmp_path_factory.mktemp("exp-local")


@pytest.fixture(autouse=True)
def _localfs_roots(localfs_root, monkeypatch):
    """Pin the allowed localfs roots: the import validates storage paths."""
    from app.services.storage_service import StorageService

    monkeypatch.setattr(StorageService, "LOCALFS_ROOTS", (str(localfs_root),))


# ----------------------------------------------------------------------
# Config export / import: backup_jobs.timeout_seconds
# ----------------------------------------------------------------------

def _make_job(timeout):
    from app.database import SessionLocal
    from app.models import BackupJob, StorageBackend
    from app.services.storage_service import StorageService

    n = next(_n)
    db = SessionLocal()
    try:
        storage = StorageBackend(name=f"exp-store-{n}", type="localfs", config_json=json.dumps({"path": f"{StorageService.LOCALFS_ROOTS[0]}/x"}))
        db.add(storage)
        db.commit()
        job = BackupJob(name=f"exp-job-{n}", storage_id=storage.id, timeout_seconds=timeout)
        db.add(job)
        db.commit()
        return job.id
    finally:
        db.close()


def _job_timeout(job_id):
    from app.database import SessionLocal
    from app.models import BackupJob

    db = SessionLocal()
    try:
        job = db.get(BackupJob, job_id)
        return None if job is None else job.timeout_seconds
    finally:
        db.close()


def _set_job_timeout(job_id, value):
    from app.database import SessionLocal
    from app.models import BackupJob

    db = SessionLocal()
    try:
        db.get(BackupJob, job_id).timeout_seconds = value
        db.commit()
    finally:
        db.close()


def _delete_job(job_id):
    from app.database import SessionLocal
    from app.models import BackupJob

    db = SessionLocal()
    try:
        db.delete(db.get(BackupJob, job_id))
        db.commit()
    finally:
        db.close()


def _export(client) -> dict[str, bytes]:
    resp = client.get("/api/settings/export")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        files = {name: zf.read(name) for name in zf.namelist()}
    # The database is shared with other test modules; import only this
    # module's storages so their rows (and paths) cannot fail the import.
    storages = json.loads(files["storage_backends.json"])
    files["storage_backends.json"] = json.dumps(
        [s for s in storages if s["name"].startswith("exp-store-")]
    ).encode()
    return files


def _import(client, files: dict[str, bytes]):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    resp = client.post(
        "/api/settings/import",
        files={"file": ("config.zip", buf.getvalue(), "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_export_import_round_trips_timeout_seconds(client):
    with_timeout = _make_job(1800)
    no_timeout = _make_job(0)       # 0 = never time out (distinct from unset)
    default = _make_job(None)       # None = global default

    files = _export(client)
    jobs = {j["id"]: j for j in json.loads(files["backup_jobs.json"])}
    assert jobs[with_timeout]["timeout_seconds"] == 1800
    assert jobs[no_timeout]["timeout_seconds"] == 0
    assert jobs[default]["timeout_seconds"] is None

    # Existing rows are updated from the export...
    _set_job_timeout(with_timeout, 60)
    _import(client, files)
    assert _job_timeout(with_timeout) == 1800
    assert _job_timeout(no_timeout) == 0
    assert _job_timeout(default) is None

    # ...and recreated rows get it too.
    _delete_job(with_timeout)
    _import(client, files)
    assert _job_timeout(with_timeout) == 1800


def test_import_of_older_export_without_timeout(client):
    existing = _make_job(900)
    files = _export(client)
    old_jobs = json.loads(files["backup_jobs.json"])
    for j in old_jobs:
        j.pop("timeout_seconds", None)
    files["backup_jobs.json"] = json.dumps(old_jobs).encode()

    # An existing job keeps its timeout; a recreated one gets the default.
    _import(client, files)
    assert _job_timeout(existing) == 900
    _delete_job(existing)
    _import(client, files)
    assert _job_timeout(existing) is None
