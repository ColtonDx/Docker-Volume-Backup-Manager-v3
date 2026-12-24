"""A storage with recorded backups does not quietly move away from them."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services.storage_service import StorageService, storage_service

SID = 870001
S3 = {"bucket": "old", "endpoint_url": "https://s3.example.test", "region": "us-east-1", "secret_access_key": "k"}
SFTP = {"host": "nas.example.test", "port": 22, "path": "/backups", "use_sftp": True, "password": "p"}


@pytest.fixture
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
    from app.database import SessionLocal
    from app.models import BackupJob, BackupRecord, LogEntry, RetentionPolicy, StorageBackend

    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.query(BackupRecord).filter(BackupRecord.storage_id == SID).delete()
        session.query(LogEntry).filter(LogEntry.job_name == "locjob").delete()
        for model in (BackupJob, RetentionPolicy, StorageBackend):
            session.query(model).filter(model.id == SID).delete()
        session.commit()
        session.close()


def _seed(db, kind, config, paths=("s3://old/x.tar.gz",), status="success"):
    """A storage with one backup per path, oldest last, under a policy that keeps one."""
    from app.models import BackupJob, BackupRecord, RetentionPolicy, StorageBackend

    db.add(StorageBackend(id=SID, name="loc-store", type=kind, config_json=json.dumps(config)))
    db.add(RetentionPolicy(id=SID, name="loc-policy", retention_days=1, min_backups=1))
    db.commit()
    db.add(BackupJob(id=SID, name="locjob", storage_id=SID, retention_id=SID, label_key="k", label_value="v"))
    db.commit()
    now = datetime.now(timezone.utc)
    records = [
        BackupRecord(job_id=SID, storage_id=SID, status=status, storage_path=p, started_at=now - timedelta(days=9 * i))
        for i, p in enumerate(paths)
    ]
    db.add_all(records)
    db.commit()
    return [r.id for r in records]


def _put(client, config, kind=None, **params):
    body = {"config": config, **({"type": kind} if kind else {})}
    return client.put(f"/api/storages/{SID}", json=body, params=params)


def _config(db):
    from app.models import StorageBackend

    db.expire_all()
    return json.loads(db.get(StorageBackend, SID).config_json)


def _paths(db):
    from app.models import BackupRecord

    db.expire_all()
    return [r.storage_path for r in db.query(BackupRecord).filter(BackupRecord.storage_id == SID)]


def _warnings(db):
    from app.models import LogEntry

    db.expire_all()
    return [(e.message, e.details) for e in db.query(LogEntry).filter_by(job_name="locjob", level="warning")]


@pytest.mark.parametrize("kind,config,change", [
    ("s3", S3, {"bucket": "new"}),
    ("s3", S3, {"endpoint_url": "https://other.example.test"}),
    ("s3", S3, {"endpoint_url": ""}),
    ("ftp", SFTP, {"host": "new.example.test"}),
    ("ftp", SFTP, {"port": 2222}),
])
def test_moving_a_storage_with_backups_asks_first(client, db, kind, config, change):
    _seed(db, kind, config)
    res = _put(client, {**config, **change})
    assert res.status_code == 409
    detail = res.json()["detail"]
    assert (detail["code"], detail["backup_count"]) == ("storage_location_changed", 1)
    assert "loc-store" in detail["message"]
    assert _config(db) == config
    assert _put(client, {**config, **change}, force=True).status_code == 200
    assert _config(db) == {**config, **change}


def test_changing_the_type_asks_first(client, db):
    _seed(db, "s3", S3)
    assert _put(client, {"remote_name": "r"}, "rclone").status_code == 409


def test_a_running_backup_counts(client, db):
    _seed(db, "s3", S3, paths=[None], status="running")
    assert _put(client, {**S3, "bucket": "new"}).status_code == 409


@pytest.mark.parametrize("kind,config,change", [
    ("s3", S3, {"secret_access_key": "new", "region": "eu-west-1", "prefix": "sub"}),
    ("s3", S3, {"endpoint_url": "https://s3.example.test/"}),
    ("ftp", SFTP, {"password": "new", "path": "/elsewhere"}),
    ("ftp", {**SFTP, "port": None}, {"port": 22}),
    ("rclone", {"remote_name": "r", "path": "a"}, {"path": "b", "flags": "--transfers=2"}),
])
def test_changes_that_keep_the_backups_reachable_do_not_ask(client, db, kind, config, change):
    _seed(db, kind, config)
    assert _put(client, {**config, **change}).status_code == 200


def test_a_storage_without_archives_does_not_ask(client, db):
    _seed(db, "s3", S3, paths=[None], status="error")
    assert _put(client, {**S3, "bucket": "new"}).status_code == 200


def test_backups_follow_a_confirmed_bucket(client, db):
    _seed(db, "s3", S3, paths=["s3://old/sub/x.tar.gz", "s3://older/y.tar.gz"])
    assert _put(client, {**S3, "bucket": "new"}, force=True).status_code == 200
    assert _paths(db) == ["s3://new/sub/x.tar.gz", "s3://older/y.tar.gz"]


# --- config import ---------------------------------------------------------

def _import(client, config):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("storage_backends.json", json.dumps([
            {"id": SID, "name": "imported", "type": "s3", "config_json": json.dumps(config)}]))
    return client.post("/api/settings/import", files={"file": ("c.zip", buf.getvalue(), "application/zip")})


def test_import_does_not_move_a_storage_away_from_its_backups(client, db):
    _seed(db, "s3", S3)
    res = _import(client, {**S3, "bucket": "new"})
    assert res.status_code == 409
    assert "'loc-store' (1 backup(s))" in res.json()["detail"]
    assert _config(db) == S3
    assert _import(client, {**S3, "secret_access_key": "new"}).status_code == 200


def test_import_into_an_empty_instance_works(client, db):
    assert _import(client, S3).status_code == 200
    assert _config(db) == S3


# --- deleting a backup whose archive is gone -------------------------------

def _s3_client(head_status):
    from botocore.exceptions import ClientError

    client = MagicMock()
    if head_status != 200:
        client.head_object.side_effect = ClientError(
            {"Error": {}, "ResponseMetadata": {"HTTPStatusCode": head_status}}, "HeadObject")
    return patch.object(StorageService, "_s3_client", return_value=client), client


@pytest.mark.parametrize("head_status,found", [(200, True), (404, False), (403, True)])
def test_s3_delete_says_when_there_was_nothing(head_status, found):
    patched, client = _s3_client(head_status)
    with patched:
        assert storage_service.delete_remote("s3", S3, "s3://old/x.tar.gz") is found
    client.delete_object.assert_called_once_with(Bucket="old", Key="x.tar.gz")


def test_manual_delete_warns_about_a_missing_archive(client, db):
    (rid,) = _seed(db, "s3", S3)
    with _s3_client(404)[0]:
        res = client.delete(f"/api/backups/{rid}")
    assert res.json() == {"archive_deleted": False, "storage_missing": False}
    assert _paths(db) == []
    ((message, details),) = _warnings(db)
    assert message == f"Backup #{rid} removed, but its archive was not found on storage 'loc-store'"
    assert "s3://old/x.tar.gz" in details


def test_retention_warns_about_a_missing_archive(client, db):
    from app.services.rotation_service import rotation_service

    _, old = _seed(db, "s3", S3, paths=["s3://old/new.tar.gz", "s3://old/aged.tar.gz"])
    with _s3_client(404)[0]:
        assert rotation_service.apply_policy(SID) == 1
    ((message, details),) = _warnings(db)
    assert message.startswith(f"Backup #{old} removed") and "aged.tar.gz" in details


def test_retention_says_when_a_delete_failed(client, db):
    """The other backends raise for a missing file; the record stays, visibly."""
    from app.services.rotation_service import rotation_service

    _seed(db, "ftp", SFTP, paths=["/backups/new.tar.gz", "/backups/aged.tar.gz"])
    with patch.object(storage_service, "delete_remote", side_effect=FileNotFoundError(2, "No such file")):
        assert rotation_service.apply_policy(SID) == 0
    ((message, details),) = _warnings(db)
    assert message == "Retention: 1 archive(s) could not be deleted, their records are kept"
    assert "aged.tar.gz" in details and "No such file" in details
