"""Checks that must be able to fail: the upload check and the volume import."""

from __future__ import annotations

import io
import json
import tarfile
from ftplib import error_perm
from unittest.mock import MagicMock, patch

import pytest

from app.services.storage_service import StorageService, storage_service


class _BackupDocker:
    """One running container with one volume."""

    def find_containers_by_label(self, *a, **k):
        return [{"id": "c1", "name": "app", "status": "running"}]

    def get_container_volumes(self, cid):
        return [{"name": "db"}]

    def stop_containers(self, ids, *a, **k):
        return list(ids)

    def start_containers(self, ids):
        return list(ids)

    def export_volume(self, name, dest_dir, owner=None):
        out = f"{dest_dir}/{name}.tar"
        _write_tar(out, {"dump.sql": b"select 1;"})
        return out


def _write_tar(path, files):
    with tarfile.open(path, "w") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


@pytest.fixture
def backup(tmp_path, monkeypatch):
    """Run one localfs backup with the size lookup replaced; returns (record, logs, notify)."""
    from app.config import settings
    from app.database import SessionLocal, init_db
    from app.models import BackupJob, BackupRecord, LogEntry, StorageBackend
    from app.services import backup_service as module

    init_db()
    root = tmp_path / "local-backups"
    monkeypatch.setattr(StorageService, "LOCALFS_ROOTS", (str(root),))
    monkeypatch.setattr(settings, "BACKUP_TEMP_DIR", tmp_path / "staging")
    monkeypatch.setattr(module, "VERIFY_RETRY_DELAYS", (0, 0), raising=False)
    db = SessionLocal()
    storage = StorageBackend(name=f"s-{tmp_path}", type="localfs", config_json=json.dumps({"path": str(root)}))
    db.add(storage)
    db.commit()
    job = BackupJob(name="checkjob", storage_id=storage.id, label_key="dvbm.job", label_value="checkjob")
    db.add(job)
    db.commit()

    def run(size):
        with patch("app.services.docker_service.docker_service", _BackupDocker()), \
             patch.dict("app.services.storage_service._HANDLERS", {
                 "localfs": {**module_handlers(), "size": size}}), \
             patch("app.services.notification_service.notification_service.notify_event") as notify:
            module.backup_service._run_backup(job.id)
        db.expire_all()
        record = db.query(BackupRecord).filter(BackupRecord.job_id == job.id).one()
        logs = db.query(LogEntry).filter(LogEntry.job_name == "checkjob").all()
        return record, logs, notify

    try:
        yield run
    finally:
        db.rollback()
        db.query(LogEntry).filter(LogEntry.job_name == "checkjob").delete()
        db.query(BackupRecord).filter(BackupRecord.job_id == job.id).delete()
        db.delete(job)
        db.commit()
        db.delete(storage)
        db.commit()
        db.close()


def module_handlers():
    from app.services.storage_service import _HANDLERS

    return _HANDLERS["localfs"]


def test_verified_backup_has_no_message(backup):
    record, _logs, _notify = backup(StorageService._localfs_size)
    assert (record.status, record.error_message) == ("success", None)


@pytest.mark.parametrize("size", [
    MagicMock(side_effect=FileNotFoundError("gone")),
    MagicMock(return_value=1),
])
def test_missing_or_short_upload_fails_the_backup(backup, size):
    record, _logs, _notify = backup(size)
    assert record.status == "error"
    assert "Upload verification failed" in record.error_message


@pytest.mark.parametrize("size,reason", [
    (MagicMock(side_effect=OSError("connection reset")), "connection reset"),
    (MagicMock(return_value=-1), "does not report"),
])
def test_unreadable_size_is_a_restorable_backup_that_says_not_verified(backup, size, reason):
    record, logs, notify = backup(size)
    # "warning" backups cannot be restored, and the archive may well be fine.
    assert record.status == "success"
    assert record.error_message.startswith("Not verified: ") and reason in record.error_message
    assert any(e.level == "warning" and reason in e.message for e in logs)
    assert not any("Upload verified" in e.message for e in logs)
    assert "not verified" in notify.call_args.args[2]


def test_size_lookup_is_retried(backup):
    calls = []

    def flaky(config, path):
        calls.append(path)
        if len(calls) < 3:
            raise OSError("connection reset")
        return StorageService._localfs_size(config, path)

    record, _logs, _notify = backup(flaky)
    assert (record.status, record.error_message, len(calls)) == ("success", None, 3)


# --- telling "missing" from "could not check", per backend -----------------

def _s3_error(status):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "HeadObject")


@pytest.mark.parametrize("status,missing", [(404, True), (403, False)])
def test_s3_missing_object(status, missing):
    client = MagicMock()
    client.head_object.side_effect = _s3_error(status)
    with patch.object(StorageService, "_s3_client", return_value=client), pytest.raises(Exception) as err:
        storage_service.remote_size("s3", {"bucket": "b"}, "s3://b/x.tar.gz")
    assert isinstance(err.value, FileNotFoundError) is missing


@pytest.mark.parametrize("listing,missing", [
    (["other.tar.gz"], True),
    (["x.tar.gz"], False),  # there, but SIZE is refused
    ([], False),  # some servers hide the contents of an upload-only folder
])
def test_ftp_missing_file(listing, missing):
    ftp = MagicMock()
    ftp.size.side_effect = error_perm("550 no")
    ftp.nlst.return_value = listing
    with patch.object(StorageService, "_ftp_open", return_value=ftp), pytest.raises(Exception) as err:
        storage_service.remote_size("ftp", {}, "/backups/x.tar.gz")
    assert isinstance(err.value, FileNotFoundError) is missing
    # Many servers refuse SIZE in the default ASCII mode.
    ftp.voidcmd.assert_called_once_with("TYPE I")


def _rclone(*results):
    return patch("app.services.storage_service.subprocess.run", side_effect=[
        MagicMock(returncode=code, stdout=json.dumps(out), stderr="rclone says no") for code, out in results
    ])


def test_rclone_missing_file_is_confirmed_by_its_folder():
    with _rclone((3, []), (0, [{"Name": "other", "Size": 1}])), pytest.raises(FileNotFoundError):
        storage_service.remote_size("rclone", {}, "r:dir/x.tar.gz")


def test_rclone_uses_the_folder_listing_when_the_file_itself_cannot_be_read():
    with _rclone((3, []), (0, [{"Name": "x.tar.gz", "Size": 7}])):
        assert storage_service.remote_size("rclone", {}, "r:dir/x.tar.gz") == 7


def test_rclone_other_errors_are_not_reported_as_missing():
    with _rclone((3, []), (1, [])), pytest.raises(RuntimeError, match="rclone says no"):
        storage_service.remote_size("rclone", {}, "r:dir/x.tar.gz")


# --- volume import ---------------------------------------------------------

def _import(tmp_path, files, listing=b"", clear_error=None):
    """import_volume against a mocked daemon; returns (result, helper container)."""
    from app.services.docker_service import DockerService

    source = tmp_path / "vol.tar"
    _write_tar(source, files)

    def run(image, command=None, **kwargs):
        if "rm -rf" in command[-1] and clear_error is not None:
            raise clear_error
        return listing if "ls -A" in command[-1] else b""

    svc = DockerService()
    svc._client = MagicMock()
    svc._client.containers.run.side_effect = run
    with patch.object(DockerService, "instance_id", return_value="i"):
        return svc.import_volume("vol", str(source)), svc._client.containers.create.return_value


def test_import_stops_when_the_volume_cannot_be_emptied(tmp_path):
    ok, helper = _import(tmp_path, {"f": b"new"}, listing=b"f\n", clear_error=RuntimeError("busy"))
    assert ok is False
    helper.put_archive.assert_not_called()


def test_import_of_an_empty_volume_succeeds(tmp_path):
    ok, _helper = _import(tmp_path, {})
    assert ok is True


def test_import_that_leaves_a_volume_empty_fails_when_the_archive_has_data(tmp_path):
    ok, _helper = _import(tmp_path, {"f": b"new"})
    assert ok is False
