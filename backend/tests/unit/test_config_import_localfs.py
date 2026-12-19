"""Config import refuses local filesystem storages that could not keep their backups."""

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


_n = iter(range(900_000, 1_000_000))


def _zip(files: dict[str, object]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, json.dumps(data))
    return buf.getvalue()


def _import(client, files: dict[str, object]):
    return client.post(
        "/api/settings/import",
        files={"file": ("config.zip", _zip(files), "application/zip")},
    )


def _storage(storage_id: int, path: str) -> dict:
    return {
        "id": storage_id,
        "name": f"imp-store-{storage_id}",
        "type": "localfs",
        "config_json": json.dumps({"path": path}),
    }


def _get_storage(storage_id: int):
    from app.database import SessionLocal
    from app.models import StorageBackend

    db = SessionLocal()
    try:
        row = db.get(StorageBackend, storage_id)
        return None if row is None else (row.name, row.config_json)
    finally:
        db.close()


def _delete_storage(storage_id: int) -> None:
    from app.database import SessionLocal
    from app.models import StorageBackend

    db = SessionLocal()
    try:
        row = db.get(StorageBackend, storage_id)
        if row is not None:
            db.delete(row)
            db.commit()
    finally:
        db.close()


def _bad_paths():
    from app.config import settings

    temp = str(settings.BACKUP_TEMP_DIR)
    return [temp, f"{temp}/sub", "/backups", "/etc"]


@pytest.mark.parametrize("which", range(4))
def test_import_refuses_a_localfs_storage_that_cannot_keep_backups(client, which):
    bad = _bad_paths()[which]
    sid = next(_n)
    schedule_id = next(_n)
    resp = _import(client, {
        "storage_backends.json": [_storage(sid, bad)],
        "schedules.json": [{"id": schedule_id, "name": f"imp-sched-{schedule_id}", "cron": "0 3 * * *"}],
    })
    assert resp.status_code == 400, resp.text
    assert f"imp-store-{sid}" in resp.json()["detail"]
    # Nothing in the file was applied.
    assert _get_storage(sid) is None
    from app.database import SessionLocal
    from app.models import Schedule

    db = SessionLocal()
    try:
        assert db.get(Schedule, schedule_id) is None
    finally:
        db.close()


def test_import_does_not_overwrite_an_existing_storage_with_a_bad_path(client):
    sid = next(_n)
    try:
        assert _import(client, {"storage_backends.json": [_storage(sid, "/local-backups/ok")]}).status_code == 200
        before = _get_storage(sid)
        resp = _import(client, {"storage_backends.json": [_storage(sid, _bad_paths()[0])]})
        assert resp.status_code == 400, resp.text
        assert _get_storage(sid) == before
    finally:
        _delete_storage(sid)


def test_import_accepts_valid_localfs_and_other_storage_types(client):
    sid, other = next(_n), next(_n)
    try:
        resp = _import(client, {"storage_backends.json": [
            _storage(sid, "/local-backups/app"),
            {"id": other, "name": f"imp-store-{other}", "type": "s3", "config_json": json.dumps({"bucket": "b"})},
        ]})
        assert resp.status_code == 200, resp.text
        assert resp.json()["imported"]["storage_backends"] == 2
    finally:
        _delete_storage(sid)
        _delete_storage(other)
