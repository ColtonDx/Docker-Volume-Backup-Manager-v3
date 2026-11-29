"""Deleting a job keeps its backup history (no Docker needed).

Covers DELETE /api/jobs/{id} with existing records, the 409 for a job with a
backup in flight, listing/restoring records whose job is gone, and migration 5
on a database created with the old backup_records schema.
"""

from __future__ import annotations

import json
import sqlite3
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
    job = BackupJob(
        name=f"del-job-{n}", storage_id=storage.id,
        label_key="dvbm.job", label_value=f"del-job-{n}",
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
            storage_path=f"/local-backups/{job.name}_{i}.tar.gz",
            size_bytes=1000 + i,
            volumes_backed_up=json.dumps([f"vol-{n}"]),
            containers_stopped="[]",
        )
        db.add(rec)
        db.commit()
        record_ids.append(rec.id)

    info = {"job_id": job.id, "job_name": job.name, "storage_id": storage.id,
            "record_ids": record_ids}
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
            {"id": r.id, "job_id": r.job_id, "job_name": r.job_name, "storage_id": r.storage_id}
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
    restore.assert_called_once_with(seeded["record_ids"][0])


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
        f"/local-backups/{seeded['job_name']}_0.tar.gz",
    )]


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
        "VALUES (1, 'web', 'dvbm.job', 'web', 1, 1)"
    )
    conn.execute(
        "INSERT INTO backup_jobs (id, name, label_key, label_value, storage_id, enabled) "
        "VALUES (2, 'db', 'dvbm.job', 'db', 2, 1)"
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

        linked = conn.execute(
            "SELECT id, job_id, job_name, storage_id FROM backup_records ORDER BY id"
        ).fetchall()
        assert linked == [
            (1, 1, "web", 1),
            (2, 1, "web", 1),
            (3, 2, "db", 2),
            (4, 2, "db", 2),
            (5, None, None, None),  # orphan kept, now detached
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
        first = _dump_records(str(path))
        _m005_keep_history_on_job_delete(conn)
    eng.dispose()
    assert _dump_records(str(path)) == first


def test_migration_failure_leaves_old_table_intact(tmp_path):
    from app import database

    path = tmp_path / "old.db"
    _make_old_db(str(path))
    before = _dump_records(str(path))

    eng = _fk_engine(str(path))
    broken = database._M005_BACKUP_RECORDS_DDL.replace("volumes_backed_up TEXT,", "volumes_backed_up TEXT, bogus,")
    broken = broken.replace("bogus,", "bogus INTEGER NOT NULL,")  # INSERT will fail on NULL
    with patch.object(database, "_M005_BACKUP_RECORDS_DDL", broken):
        with pytest.raises(Exception):
            database._run_migrations(eng)
    eng.dispose()

    assert _dump_records(str(path)) == before
    conn = sqlite3.connect(str(path))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(backup_records)")}
        assert "job_name" not in cols
        assert 5 not in {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = 'backup_records__m005'"
        ).fetchone()[0] == 0
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(backup_records)")}
        assert "ix_backup_records_job_id" in indexes
    finally:
        conn.close()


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
