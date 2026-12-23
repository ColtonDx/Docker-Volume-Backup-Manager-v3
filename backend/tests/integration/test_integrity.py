"""Data integrity: the failure modes that previously produced silent data loss.

Each test here corresponds to a real defect. They exist to make sure a backup
that reports success can actually be restored, and that a backup that cannot be
restored never reports success.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from .harness import wait_for
from .test_backup_restore import LABEL_KEY, run_backup, run_restore

pytestmark = pytest.mark.integration


def test_total_export_failure_is_not_recorded_as_success(
    env, make_storage, make_job, localfs_config
):
    """When no volume can be exported, the job fails.

    Previously this produced a valid ~100 byte archive, a nonzero size, and a
    "success" record that the Restore page would happily offer.
    """
    from app.services import docker_service as docker_module

    job_name = f"allfail-{env.run_id}"
    vol = env.create_volume("allfail-vol", {"f.txt": "data"})
    env.create_workload(
        "allfail-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )

    storage = make_storage(f"allfail-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    with patch.object(
        docker_module.docker_service, "export_volume", return_value=None
    ):
        record = run_backup(job.id)

    assert record.status == "error", (
        f"a backup with zero exported volumes reported {record.status!r}"
    )
    assert "no volumes could be exported" in (record.error_message or "").lower()


def test_partial_export_failure_is_recorded_as_warning(
    env, make_storage, make_job, localfs_config
):
    """When some volumes fail, the record says so and lists only what was saved."""
    from app.services import docker_service as docker_module

    job_name = f"partial-{env.run_id}"
    vol_ok = env.create_volume("partial-ok", {"good.txt": "saved"})
    vol_bad = env.create_volume("partial-bad", {"bad.txt": "lost"})
    env.create_workload(
        "partial-app",
        volumes={vol_ok: "/data/ok", vol_bad: "/data/bad"},
        labels={LABEL_KEY: job_name},
    )

    storage = make_storage(f"partial-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    real_export = docker_module.docker_service.export_volume

    def flaky_export(volume_name, dest_dir, **kwargs):
        if volume_name == vol_bad:
            return None
        return real_export(volume_name, dest_dir, **kwargs)

    with patch.object(
        docker_module.docker_service, "export_volume", side_effect=flaky_export
    ):
        record = run_backup(job.id)

    assert record.status == "warning", (
        f"a backup missing a volume reported {record.status!r}, not 'warning'"
    )
    assert json.loads(record.volumes_backed_up) == [vol_ok]
    assert vol_bad in (record.error_message or "")


def test_failed_export_does_not_leave_an_empty_directory(
    env, make_storage, make_job, localfs_config
):
    """A volume that fails to export contributes nothing to the archive.

    export_volume creates its output directory before attempting the export, so
    a failure used to leave an empty directory that was indistinguishable from
    a genuinely empty volume.
    """
    from app.services import docker_service as docker_module

    job_name = f"emptydir-{env.run_id}"
    vol_ok = env.create_volume("emptydir-ok", {"good.txt": "saved"})
    vol_bad = env.create_volume("emptydir-bad", {"bad.txt": "lost"})
    env.create_workload(
        "emptydir-app",
        volumes={vol_ok: "/data/ok", vol_bad: "/data/bad"},
        labels={LABEL_KEY: job_name},
    )
    storage = make_storage(f"emptydir-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    real_export = docker_module.docker_service.export_volume

    def flaky_export(volume_name, dest_dir, **kwargs):
        if volume_name == vol_bad:
            # Mimic a real failure: the helper container errors after the
            # output directory has already been created.
            import os

            os.makedirs(os.path.join(dest_dir, volume_name), exist_ok=True)
            raise RuntimeError("simulated docker failure")
        return real_export(volume_name, dest_dir, **kwargs)

    with patch.object(
        docker_module.docker_service, "export_volume", side_effect=flaky_export
    ):
        record = run_backup(job.id)

    # Whatever the outcome, the failed volume must not appear in the archive.
    archive = Path(record.storage_path) if record.storage_path else None
    if archive and archive.exists():
        with tarfile.open(archive) as tar:
            top_level = {n.split("/")[0] for n in tar.getnames() if n.strip("./")}
        assert vol_bad not in top_level, (
            "a volume that failed to export appears in the archive"
        )
    # The reason must reach the user, not only the container log.
    assert "simulated docker failure" in (record.error_message or "")


def test_truncated_upload_is_caught_by_verification(
    env, make_storage, make_job, localfs_config
):
    """A remote object that does not match the local archive fails the backup."""
    from app.services import storage_service as storage_module

    job_name = f"truncated-{env.run_id}"
    vol = env.create_volume("truncated-vol", {"f.txt": "data" * 500})
    env.create_workload(
        "truncated-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"trunc-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    # Patch the handler registry, which is what dispatch actually calls —
    # patching the class attribute has no effect, since the registry captured
    # the function object at import time.
    handlers = storage_module._HANDLERS["localfs"]
    original = handlers["size"]
    handlers["size"] = lambda config, path: 12
    try:
        record = run_backup(job.id)
    finally:
        handlers["size"] = original

    assert record.status == "error", (
        f"a truncated upload reported {record.status!r}"
    )
    assert "verification failed" in (record.error_message or "").lower()


def test_restore_ignores_volumes_not_in_the_record(
    env, make_storage, make_job, localfs_config
):
    """A volume named in the archive but not on the record is not restored.

    import_volume clears the target volume before writing, so honouring an
    arbitrary directory name in the archive would let a tampered or corrupt
    archive wipe an unrelated volume.
    """
    job_name = f"scoped-{env.run_id}"

    vol = env.create_volume("scoped-vol", {"mine.txt": "backed up"})
    bystander = env.create_volume("scoped-bystander", {"precious.txt": "do not touch"})
    env.create_workload(
        "scoped-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"scoped-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    # Rewrite the archive so it also contains a directory named after the
    # bystander volume — the shape of a tampered or mislabelled archive.
    archive = Path(record.storage_path)
    extract_dir = env.tmp_path / "repack"
    extract_dir.mkdir(exist_ok=True)
    with tarfile.open(archive) as tar:
        tar.extractall(extract_dir, filter="data")

    injected = extract_dir / bystander
    injected.mkdir(parents=True, exist_ok=True)
    (injected / "malicious.txt").write_text("should never be written")

    with tarfile.open(archive, "w:gz") as tar:
        for child in extract_dir.iterdir():
            tar.add(child, arcname=child.name)

    run_restore(record.id)

    assert env.read_volume(bystander) == {"precious.txt": "do not touch"}, (
        "restore wrote into a volume that was not part of the backup record"
    )
    assert env.read_volume(vol) == {"mine.txt": "backed up"}


def test_restore_rejects_path_traversal_in_archive(
    env, make_storage, make_job, localfs_config, tmp_path
):
    """An archive containing ../ members does not escape the staging directory."""
    job_name = f"traversal-{env.run_id}"

    vol = env.create_volume("traversal-vol", {"f.txt": "data"})
    env.create_workload(
        "traversal-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"trav-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    # Repack with a traversal member alongside the legitimate volume dir.
    archive = Path(record.storage_path)
    extract_dir = env.tmp_path / "trav"
    extract_dir.mkdir(exist_ok=True)
    with tarfile.open(archive) as tar:
        tar.extractall(extract_dir, filter="data")

    payload = tmp_path / "payload.txt"
    payload.write_text("escaped")
    canary = Path("/tmp") / f"dvbm-traversal-canary-{env.run_id}"
    if canary.exists():
        canary.unlink()

    with tarfile.open(archive, "w:gz") as tar:
        for child in extract_dir.iterdir():
            tar.add(child, arcname=child.name)
        tar.add(payload, arcname=f"../../../../../..{canary}")

    # The restore may fail; what matters is that nothing was written outside.
    try:
        run_restore(record.id)
    except Exception:
        pass

    assert not canary.exists(), (
        f"path traversal in a restore archive wrote to {canary}"
    )


def test_restore_rejects_write_through_symlink(
    env, make_storage, make_job, localfs_config, tmp_path
):
    """A member placed beneath a symlink is refused before any volume is touched.

    Absolute symlinks are legitimate volume contents and are restored as-is,
    so the danger is a later member that would be written *through* one.
    """
    job_name = f"symwrite-{env.run_id}"
    original = {"f.txt": "untouched"}
    vol = env.create_volume("symwrite-vol", original)
    env.create_workload(
        "symwrite-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"symw-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    payload = tmp_path / "payload.txt"
    payload.write_text("escaped")
    archive = Path(record.storage_path)
    with tarfile.open(archive) as tar:
        members = [(m, tar.extractfile(m).read() if m.isreg() else None) for m in tar]
    with tarfile.open(archive, "w:gz") as tar:
        for m, data in members:
            tar.addfile(m, io.BytesIO(data) if data is not None else None)
        link = tarfile.TarInfo(f"{vol}/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc"
        tar.addfile(link)
        tar.add(payload, arcname=f"{vol}/escape/dvbm-canary")

    run_restore(record.id)

    assert env.read_volume(vol) == original, (
        "a restore of an unsafe archive modified the volume"
    )


def test_export_of_missing_volume_does_not_create_it(env):
    """Mounting a volume that does not exist silently creates an empty one."""
    import docker

    from app.services.docker_service import docker_service

    missing = env.name("never-created")
    with pytest.raises(RuntimeError, match="does not exist"):
        docker_service.export_volume(missing, str(env.tmp_path))

    with pytest.raises(docker.errors.NotFound):
        env.client.volumes.get(missing)


def test_interrupted_job_is_recovered_on_startup(
    env, make_storage, make_job, localfs_config, db
):
    """A record left 'running' by a crash is failed and its containers restarted."""
    import app.main as main_module
    from app.models import BackupRecord

    job_name = f"interrupted-{env.run_id}"
    vol = env.create_volume("interrupted-vol", {"f.txt": "data"})
    container = env.create_workload(
        "interrupted-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"int-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    # Simulate the state a crash mid-backup leaves behind: the container is
    # stopped and a record is stuck in "running" naming it.
    container.stop(timeout=10)
    assert env.container_status(container) != "running"

    from datetime import datetime, timezone

    stale = BackupRecord(
        job_id=job.id,
        status="running",
        started_at=datetime.now(timezone.utc),
        containers_stopped=json.dumps([container.name]),
    )
    db.add(stale)
    db.commit()
    stale_id = stale.id

    main_module._recover_interrupted_jobs()

    db.expire_all()
    recovered = db.get(BackupRecord, stale_id)
    assert recovered.status == "error", "interrupted record was not failed on startup"
    assert "restart" in (recovered.error_message or "").lower()
    assert env.container_status(container) == "running", (
        "container left stopped by an interrupted job was not restarted"
    )


def test_terminated_worker_still_restarts_containers(
    env, make_storage, make_job, localfs_config, db
):
    """A job whose worker process is killed does not leave containers stopped.

    Backup work runs in a separate process so a timeout can forcibly kill it.
    That kill also skips the worker's own cleanup, so the parent must restart
    the containers from what the record says were stopped.
    """
    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    job_name = f"killed-{env.run_id}"
    vol = env.create_volume("killed-vol", {"f.txt": "data"})
    container = env.create_workload(
        "killed-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"killed-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    # The state a terminated worker leaves behind: containers stopped, and a
    # record still marked running that names them.
    container.stop(timeout=10)
    assert env.container_status(container) != "running"

    from datetime import datetime, timezone

    record = BackupRecord(
        job_id=job.id,
        status="running",
        started_at=datetime.now(timezone.utc),
        containers_stopped=json.dumps([container.name]),
    )
    db.add(record)
    db.commit()
    record_id = record.id

    backup_service._mark_backup_incomplete(record_id, "Job timed out after 1s")

    db.expire_all()
    updated = db.get(BackupRecord, record_id)
    assert updated.status == "error"
    assert env.container_status(container) == "running", (
        "containers were left stopped after the worker process was terminated"
    )


def test_timeout_during_the_upload_does_not_start_containers_again(env, make_storage, make_job, db):
    """The real worker process, killed while its upload hangs: the containers
    are running by then, and one the user stopped meanwhile stays stopped."""
    import socket
    import threading

    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    job_name = f"hung-{env.run_id}"
    vol = env.create_volume("hung-vol", {"f.txt": "data"})
    container = env.create_workload("hung-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name})
    with socket.create_server(("127.0.0.1", 0)) as silent:  # an FTP server that never answers
        storage = make_storage(f"hung-store-{env.run_id}", "ftp", {
            "host": "127.0.0.1", "port": silent.getsockname()[1], "username": "u", "password": "p",
            "path": "/",
        })
        job = make_job(job_name, storage, LABEL_KEY, job_name, timeout_seconds=20)
        run = threading.Thread(target=backup_service._run_with_timeout, args=(job.id, "backup"))
        run.start()

        def exported():
            db.expire_all()
            record = db.query(BackupRecord).filter_by(job_id=job.id).one_or_none()
            return record is not None and record.volumes_backed_up

        wait_for(exported, timeout=19, interval=0.1, what="the volumes to be exported")
        assert env.container_status(container) == "running"
        container.stop(timeout=10)
        run.join(40)

    db.expire_all()
    record = db.query(BackupRecord).filter_by(job_id=job.id).one()
    assert record.status == "error" and "timed out" in record.error_message
    assert json.loads(record.containers_stopped) == [container.name]
    assert env.container_status(container) == "exited"


def test_a_job_on_a_volume_in_use_waits_until_the_other_worker_is_dead(
    env, make_storage, make_job, db
):
    """Real worker processes and two slots: the first run hangs and is killed at
    its timeout; the second, on the same volume, starts only then."""
    import socket
    import threading

    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    vol = env.create_volume("shared-vol", {"f.txt": "data"})
    jobs = []
    with socket.create_server(("127.0.0.1", 0)) as silent, \
         patch.object(backup_service, "_semaphore", threading.Semaphore(2)):
        storage = make_storage(f"shared-store-{env.run_id}", "ftp", {
            "host": "127.0.0.1", "port": silent.getsockname()[1], "username": "u", "password": "p",
            "path": "/",
        })
        for n in (1, 2):
            name = f"shared{n}-{env.run_id}"
            env.create_workload(f"shared-app{n}", volumes={vol: "/data"}, labels={LABEL_KEY: name})
            jobs.append(make_job(name, storage, LABEL_KEY, name, timeout_seconds=8).id)

        def records(job_id):
            db.expire_all()
            return db.query(BackupRecord).filter_by(job_id=job_id).all()

        backup_service.run_backup(jobs[0])
        wait_for(lambda: records(jobs[0]), timeout=10, interval=0.1, what="the first run")
        backup_service.run_backup(jobs[0])  # already running
        backup_service.run_backup(jobs[1])
        wait_for(
            lambda: backup_service.job_activity(jobs[1]) is None and records(jobs[1]),
            timeout=60, what="both runs to end",
        )

    first, second = records(jobs[0]), records(jobs[1])
    assert len(first) == 1 and len(second) == 1
    assert "timed out" in first[0].error_message
    assert second[0].started_at >= first[0].completed_at


def test_killed_worker_record_is_found_after_job_delete(
    env, make_storage, make_job, localfs_config, db
):
    """A run's record is found by id even if its job was deleted mid-run.

    Deleting the job detaches the in-flight record (job_id NULL); the parent
    must still mark it failed and restart the containers it stopped.
    """
    from datetime import datetime, timezone

    from app.models import BackupRecord
    from app.services.backup_service import backup_service

    job_name = f"killed-del-{env.run_id}"
    vol = env.create_volume("killed-del-vol", {"f.txt": "data"})
    container = env.create_workload(
        "killed-del-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"killed-del-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    container.stop(timeout=10)
    record = BackupRecord(
        job_id=None,  # detached: the job was deleted while the worker ran
        job_name=job_name,
        status="running",
        started_at=datetime.now(timezone.utc),
        containers_stopped=json.dumps([container.name]),
    )
    db.add(record)
    db.commit()
    record_id = record.id
    assert job.id  # job row exists only for cleanup bookkeeping

    backup_service._mark_backup_incomplete(record_id, "Job timed out after 1s")

    db.expire_all()
    assert db.get(BackupRecord, record_id).status == "error"
    assert env.container_status(container) == "running"


def test_imported_backup_without_a_volume_list_is_not_restored_over_volumes(
    env, make_storage, make_job, localfs_config, db
):
    """Records from archive discovery have no volume list: no original restore.

    POST /api/backups/import creates records with volumes_backed_up="[]" because
    it only sees a filename. Restoring one over the original volumes would let
    the archive alone decide which volumes are wiped, so the restore is refused
    before any container is stopped or any volume written. (Restoring such a
    record into new volumes, with the volumes named by the user, still works.)
    """
    from app.models import BackupRecord

    job_name = f"imported-{env.run_id}"
    vol = env.create_volume("imported-vol", {"data.txt": "from an imported archive"})
    container = env.create_workload(
        "imported-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name}
    )
    storage = make_storage(f"imp-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)

    record = run_backup(job.id)
    assert record.status == "success", record.error_message

    # Re-create the record the way the import endpoint does: no volume list.
    imported = BackupRecord(
        job_id=job.id,
        # As POST /api/backups/import writes it: the record names its storage.
        job_name=job.name,
        storage_id=job.storage_id,
        label_key=job.label_key,
        label_value=job.label_value,
        status="success",
        size_bytes=record.size_bytes,
        storage_path=record.storage_path,
        started_at=record.started_at,
        completed_at=record.completed_at,
        containers_stopped="[]",
        volumes_backed_up="[]",
    )
    db.add(imported)
    db.commit()
    imported_id = imported.id

    changed = {"data.txt": "changed since the backup"}
    env.write_volume(vol, changed)
    assert env.read_volume(vol) == changed

    run_restore(imported_id)

    assert env.read_volume(vol) == changed, "a record without a volume list overwrote a volume"
    assert env.container_status(container) == "running"


def test_import_of_an_empty_volume_empties_it_and_succeeds(env, tmp_path):
    """An empty volume is a valid backup: restoring it must not read as a failure."""
    from app.services.docker_service import docker_service

    vol = env.create_volume("empty-vol", {"later.txt": "x", ".hidden": "x", "..odd": "x", "d/f": "x"})
    source = tmp_path / "empty.tar"
    with tarfile.open(source, "w") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)

    assert docker_service.import_volume(vol, str(source)) is True
    assert env.read_volume(vol) == {}


def test_backup_and_restore_of_an_empty_volume(env, make_storage, make_job, localfs_config):
    """Empty when backed up means empty after a restore, not "missing"."""
    from app.database import SessionLocal
    from app.models import LogEntry

    job_name = f"empty-{env.run_id}"
    empty = env.create_volume("rt-empty")
    full = env.create_volume("rt-full", {"keep.txt": "x"})
    env.create_workload("rt-app", volumes={empty: "/e", full: "/f"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"empty-store-{env.run_id}", "localfs", localfs_config)
    record = run_backup(make_job(job_name, storage, LABEL_KEY, job_name).id)
    assert record.status == "success", record.error_message

    env.write_volume(empty, {"later.txt": "x"})
    run_restore(record.id)
    assert env.read_volume(empty) == {} and env.read_volume(full) == {"keep.txt": "x"}
    session = SessionLocal()
    last = session.query(LogEntry).filter_by(job_name=job_name).order_by(LogEntry.id.desc()).first()
    session.close()
    assert last.level == "success", last.message


def test_restore_does_not_import_over_a_volume_it_could_not_empty(
    env, make_storage, make_job, localfs_config, db
):
    """Old and new files must never be mixed."""
    from app.models import LogEntry
    from app.services.docker_service import docker_service

    job_name = f"noclear-{env.run_id}"
    vol = env.create_volume("noclear-vol", {"old.txt": "old"})
    env.create_workload("noclear-app", volumes={vol: "/data"}, labels={LABEL_KEY: job_name})
    storage = make_storage(f"noclear-store-{env.run_id}", "localfs", localfs_config)
    job = make_job(job_name, storage, LABEL_KEY, job_name)
    record = run_backup(job.id)
    env.write_volume(vol, {"newer.txt": "newer"})

    containers = docker_service.client.containers
    real_run = type(containers).run

    def read_only_clear(self, image, command=None, **kwargs):
        if "rm -rf" in str(command):
            kwargs["volumes"] = {vol: {"bind": "/volume_data", "mode": "ro"}}
        return real_run(self, image, command, **kwargs)

    with patch.object(type(containers), "run", read_only_clear):
        run_restore(record.id)

    messages = [e.message for e in db.query(LogEntry).filter(
        LogEntry.job_name == job_name, LogEntry.level == "error")]
    assert any("could not import volume(s)" in m for m in messages), messages
    assert env.read_volume(vol) == {"old.txt": "old", "newer.txt": "newer"}
