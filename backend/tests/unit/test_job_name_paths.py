"""Job names become archive file names, so they must never leave the storage folder."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

BAD_NAMES = ["../../escape", "/etc/x", "a/b", "a\\b", "", None, 7]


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


@pytest.fixture
def db(client):
    """A session, with the rows these tests may create removed afterwards."""
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, StorageBackend

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.query(BackupRecord).filter(BackupRecord.job_id.in_((880001, 880002))).delete()
        session.query(BackupJob).filter(BackupJob.id.in_((880001, 880002))).delete()
        session.query(StorageBackend).filter(StorageBackend.id == 880001).delete()
        session.commit()
        session.close()


def _import(client, names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        # A storage's name is only a label, so any name the storage form takes is fine.
        zf.writestr("storage_backends.json", json.dumps([
            {"id": 880001, "name": "NAS / attic", "type": "s3", "config_json": '{"bucket": "b"}'}]))
        zf.writestr("backup_jobs.json", json.dumps([
            {"id": 880001 + i, "name": n, "storage_id": 880001} for i, n in enumerate(names)]))
    return client.post(
        "/api/settings/import", files={"file": ("config.zip", buf.getvalue(), "application/zip")}
    )


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_import_with_an_unsafe_job_name_is_refused_as_a_whole(client, db, bad):
    from app.models import BackupJob, StorageBackend

    resp = _import(client, ["good job", bad])
    assert resp.status_code == 400, resp.text
    assert repr(bad) in resp.json()["detail"] and "backup_jobs.json" in resp.json()["detail"]
    assert db.get(BackupJob, 880001) is None
    assert db.get(StorageBackend, 880001) is None


def test_import_with_safe_names_is_accepted(client, db):
    resp = _import(client, ["good job", "app..v1_db-2"])
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("name", ["../x.tar.gz", "/etc/x.tar.gz", "a\\x.tar.gz", "..", "", "a\0b"])
@pytest.mark.parametrize("backend", ["localfs", "s3", "ftp", "rclone"])
def test_upload_refuses_a_name_that_is_not_a_plain_file_name(backend, name):
    from app.services.storage_service import _HANDLERS, storage_service

    upload = MagicMock()
    with patch.dict(_HANDLERS[backend], {"upload": upload}), pytest.raises(ValueError, match="file name"):
        storage_service.upload(backend, {}, "/tmp/x", name)
    upload.assert_not_called()


def test_archive_name_refuses_an_unsafe_job_name():
    from app.services.backup_service import archive_name

    with pytest.raises(ValueError, match="Rename the job"):
        archive_name("../x", datetime.now(timezone.utc))


def test_backup_of_an_existing_job_with_an_unsafe_name_stops_nothing(db, tmp_path, monkeypatch):
    """Such a row may already be in the database; the staged archive is a path too."""
    from app.config import settings
    from app.models import BackupJob, BackupRecord, StorageBackend
    from app.services.backup_service import backup_service

    staging = tmp_path / "a" / "staging"
    staging.mkdir(parents=True)
    monkeypatch.setattr(settings, "BACKUP_TEMP_DIR", staging)
    db.add(StorageBackend(id=880001, name="unsafe-store", type="localfs", config_json="{}"))
    db.commit()
    db.add(BackupJob(id=880001, name="../../escape", storage_id=880001))
    db.commit()

    docker = MagicMock()
    docker.find_containers_by_label.return_value = [{"id": "c", "name": "app", "status": "running"}]
    docker.get_container_volumes.return_value = [{"name": "db"}]
    with patch("app.services.docker_service.docker_service", docker), \
         patch("app.services.notification_service.notification_service.notify_event"):
        backup_service._run_backup(880001)

    record = db.query(BackupRecord).filter(BackupRecord.job_id == 880001).one()
    assert record.status == "error" and "Rename the job" in record.error_message
    docker.stop_containers.assert_not_called()
    assert [p.name for p in tmp_path.iterdir()] == ["a"]
