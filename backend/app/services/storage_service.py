"""Storage backend service.

Handles uploading / downloading / deleting backup archives to different
storage targets: local filesystem, S3, FTP/SFTP, and rclone remotes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class ArchiveStream:
    """A remote archive opened for reading, yielded in fixed-size chunks.

    Holds at most one chunk in memory. The underlying connection is released
    when iteration ends, fails, or :meth:`close` is called. If the size is
    known and the bytes read do not match it, iteration raises rather than
    ending quietly, so a truncated transfer is never passed off as complete.
    """

    CHUNK_SIZE = 1024 * 1024

    def __init__(
        self,
        read,
        size: int | None,
        stack: contextlib.ExitStack,
        finish=None,
    ) -> None:
        self._read = read
        self.size = size
        self._stack = stack
        self._finish = finish
        self._closed = False
        self.bytes_read = 0
        self.completed = False

    def __iter__(self):
        try:
            while True:
                chunk = self._read(self.CHUNK_SIZE)
                if not chunk:
                    break
                self.bytes_read += len(chunk)
                yield chunk
            if self._finish is not None:
                self._finish()
            if self.size is not None and self.bytes_read != self.size:
                raise RuntimeError(
                    f"archive stream ended after {self.bytes_read} bytes, expected {self.size}"
                )
            self.completed = True
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._stack.close()
        except Exception as exc:
            logger.warning("Error closing archive stream: %s", exc)

    def __del__(self) -> None:  # a response that never started iterating
        try:
            self.close()
        except Exception:
            pass

    @classmethod
    def from_local_file(cls, path: str) -> "ArchiveStream":
        stack = contextlib.ExitStack()
        try:
            fh = stack.enter_context(open(path, "rb"))
            size = os.fstat(fh.fileno()).st_size
        except BaseException:
            stack.close()
            raise
        return cls(fh.read, size, stack)


class StorageService:
    """Unified interface for backup storage backends."""

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

    def upload(self, backend_type: str, config: dict[str, Any], local_path: str, remote_name: str) -> str:
        """Upload a file to the configured storage. Returns the remote path/key."""
        self.check_file_name(remote_name)
        handler = self._get_handler(backend_type)
        return handler["upload"](config, local_path, remote_name)

    @staticmethod
    def check_file_name(name: str) -> None:
        """Raise ValueError unless *name* is a plain file name.

        Every backend appends it to the storage's folder, so a separator in it
        could lead outside that folder.
        """
        if name in ("", ".", "..") or re.search(r"[/\\\0]", name):
            raise ValueError(f"{name!r} is not a plain file name")

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    def download(self, backend_type: str, config: dict[str, Any], remote_path: str, local_path: str) -> str:
        """Download a file from storage. Returns the local path."""
        handler = self._get_handler(backend_type)
        return handler["download"](config, remote_path, local_path)

    def open_stream(
        self, backend_type: str, config: dict[str, Any], remote_path: str
    ) -> "ArchiveStream":
        """Open a remote object for streaming without copying it locally.

        The connection is made (and the object found) before this returns, so
        a missing object or unreachable backend raises here rather than
        partway through a response. Iterate the result for chunks; close it
        when done.
        """
        handler = self._get_handler(backend_type)
        if "stream" not in handler:
            raise NotImplementedError(f"streaming not supported for {backend_type}")
        return handler["stream"](config, remote_path)

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    def delete_remote(self, backend_type: str, config: dict[str, Any], remote_path: str) -> bool:
        """Delete a remote object. Raises on failure so callers can react.

        Returns False if the backend accepted the delete although there was no
        such object (S3 does); the other backends raise for that.
        """
        handler = self._get_handler(backend_type)
        return handler["delete"](config, remote_path)

    # ------------------------------------------------------------------
    # Remote size (upload verification)
    # ------------------------------------------------------------------

    def remote_size(self, backend_type: str, config: dict[str, Any], remote_path: str) -> int | None:
        """Return the size in bytes of a remote object, or None if the backend reports none.

        Raises FileNotFoundError if the object is not there, and any other
        exception if the backend could not be asked, so a failed check is never
        mistaken for an answer.
        """
        handler = self._get_handler(backend_type)
        if "size" not in handler:
            return None
        size = handler["size"](config, remote_path)
        # rclone reports -1 for remotes that do not know an object's size.
        return size if size >= 0 else None

    # ------------------------------------------------------------------
    # Test connection
    # ------------------------------------------------------------------

    def test_connection(self, backend_type: str, config: dict[str, Any]) -> tuple[bool, str]:
        handler = self._get_handler(backend_type)
        return handler["test"](config)

    # ------------------------------------------------------------------
    # List files
    # ------------------------------------------------------------------

    def list_files(
        self,
        backend_type: str,
        config: dict[str, Any],
        prefix: str = "",
        suffix: str = ".tar.gz",
    ) -> list[dict[str, Any]]:
        """List files on the storage backend. Returns list of {name, size, path}.

        suffix filters by file extension (default ".tar.gz"; pass ".zip" for config backups).
        """
        handler = self._get_handler(backend_type)
        if "list" not in handler:
            raise NotImplementedError(f"list_files not supported for {backend_type}")
        return handler["list"](config, prefix, suffix)

    # ------------------------------------------------------------------
    # Handler registry (built once as a class-level constant)
    # ------------------------------------------------------------------

    def _get_handler(self, backend_type: str) -> dict:
        if backend_type not in _HANDLERS:
            raise ValueError(f"Unsupported storage backend type: {backend_type}")
        return _HANDLERS[backend_type]

    # ==================================================================
    # Connection helpers
    # ==================================================================

    @staticmethod
    def _s3_client(config: dict):
        """Return a boto3 S3 client configured from the storage backend config."""
        import boto3
        return boto3.client(
            "s3",
            region_name=config.get("region", "us-east-1"),
            aws_access_key_id=config.get("access_key_id"),
            aws_secret_access_key=config.get("secret_access_key"),
            endpoint_url=config.get("endpoint_url") or None,
        )

    # Host keys accepted on first use are recorded here so later connections
    # are pinned to the same server.
    KNOWN_HOSTS_PATH = "known_hosts"

    @staticmethod
    def _known_hosts_file() -> Path:
        from app.config import settings

        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        return settings.DATA_DIR / StorageService.KNOWN_HOSTS_PATH

    @staticmethod
    def _verify_host_key(transport, host: str, port: int, expected_fingerprint: str = "") -> None:
        """Verify the server's host key against a pin or the known_hosts file.

        Raw paramiko Transport does no host key checking at all, which lets any
        machine on the path impersonate the backup server and collect the
        password plus every archive.
        """
        import base64
        import hashlib

        key = transport.get_remote_server_key()
        fingerprint = "SHA256:" + base64.b64encode(
            hashlib.sha256(key.asbytes()).digest()
        ).decode().rstrip("=")

        if expected_fingerprint:
            if fingerprint != expected_fingerprint.strip():
                raise RuntimeError(
                    f"SFTP host key mismatch for {host}:{port} — expected "
                    f"{expected_fingerprint.strip()}, got {fingerprint}"
                )
            return

        # Trust-on-first-use: remember the key and require it to match later.
        entry_host = f"[{host}]:{port}" if port != 22 else host
        store = StorageService._known_hosts_file()
        known: dict[str, str] = {}
        if store.is_file():
            for line in store.read_text().splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2:
                    known[parts[0]] = parts[1].strip()

        seen = known.get(entry_host)
        if seen is None:
            with store.open("a") as fh:
                fh.write(f"{entry_host} {fingerprint}\n")
            logger.warning("Pinned new SFTP host key for %s: %s", entry_host, fingerprint)
        elif seen != fingerprint:
            raise RuntimeError(
                f"SFTP host key for {entry_host} changed (was {seen}, now {fingerprint}). "
                "If this is expected, remove the entry from the known_hosts file in DATA_DIR."
            )

    @staticmethod
    @contextlib.contextmanager
    def _sftp_connect(config: dict):
        """Context manager that yields a connected paramiko SFTPClient."""
        import paramiko
        host = config["host"]
        port = int(config.get("port", 22))
        transport = paramiko.Transport((host, port))
        try:
            transport.start_client(timeout=30)
            StorageService._verify_host_key(
                transport, host, port, config.get("host_key_fingerprint", "")
            )
            transport.auth_password(
                username=config.get("username", ""),
                password=config.get("password", ""),
            )
            sftp = paramiko.SFTPClient.from_transport(transport)
            try:
                yield sftp
            finally:
                sftp.close()
        finally:
            transport.close()

    @staticmethod
    def _ftp_open(config: dict, timeout: float | None = None):
        """Return a connected, logged-in FTP/FTP_TLS client."""
        from ftplib import FTP, FTP_TLS
        ftp_class = FTP_TLS if config.get("use_tls", False) else FTP
        ftp = ftp_class()
        if timeout is None:
            ftp.connect(config["host"], config.get("port", 21))
        else:
            ftp.connect(config["host"], config.get("port", 21), timeout=timeout)
        try:
            ftp.login(config.get("username", ""), config.get("password", ""))
            if config.get("use_tls"):
                ftp.prot_p()
        except BaseException:
            ftp.close()
            raise
        return ftp

    @staticmethod
    @contextlib.contextmanager
    def _ftp_connect(config: dict):
        """Context manager that yields a connected FTP/FTP_TLS client."""
        ftp = StorageService._ftp_open(config)
        try:
            yield ftp
        finally:
            try:
                ftp.quit()
            except Exception:
                pass

    # ==================================================================
    # Local FS
    # ==================================================================

    # Local filesystem backends are confined to these roots so an operator
    # cannot point one at /etc. /backups is not one of them: it is the
    # default BACKUP_TEMP_DIR, which is swept on startup and whose archives
    # are deleted after every run.
    LOCALFS_ROOTS = ("/local-backups",)

    @staticmethod
    def _localfs_resolve(path: str) -> str:
        """Resolve *path* and verify it sits under an allowed root."""
        resolved = os.path.realpath(path)
        for root in StorageService.LOCALFS_ROOTS:
            root_real = os.path.realpath(root)
            if resolved == root_real or resolved.startswith(root_real + os.sep):
                return resolved
        message = (
            f"Local path '{path}' is outside the allowed roots "
            f"({', '.join(StorageService.LOCALFS_ROOTS)})"
        )
        if resolved == "/backups" or resolved.startswith("/backups/"):
            message += (
                ". /backups is the temporary staging directory and no longer holds "
                "backups: move this storage and its archives to /local-backups"
            )
        raise ValueError(message)

    @staticmethod
    def localfs_temp_overlap_error(path: str) -> str | None:
        """Why *path* cannot hold backups because it overlaps BACKUP_TEMP_DIR, or None.

        The temp directory's archives are deleted after every run and on
        startup, so a storage that is, contains or sits inside it loses every
        backup written to it.
        """
        from app.config import settings

        temp_dir = os.path.realpath(str(settings.BACKUP_TEMP_DIR))
        resolved = os.path.realpath(path)
        if (
            resolved == temp_dir
            or resolved.startswith(temp_dir + os.sep)
            or temp_dir.startswith(resolved + os.sep)
        ):
            return (
                f"Local path '{path}' overlaps the temporary staging directory "
                f"{settings.BACKUP_TEMP_DIR}, whose archives are deleted after every "
                "backup. Use a directory under /local-backups instead (bind-mount a "
                "host directory there) and move any existing archives into it."
            )
        return None

    @staticmethod
    def validate_localfs_path(path: str) -> str:
        """Resolve a localfs storage path, raising ValueError if it cannot hold backups."""
        problem = StorageService.localfs_temp_overlap_error(path)
        if problem:
            raise ValueError(problem)
        return StorageService._localfs_resolve(path)

    @staticmethod
    def _localfs_size(config: dict, remote_path: str) -> int:
        return os.path.getsize(StorageService._localfs_resolve(remote_path))

    @staticmethod
    def _localfs_upload(config: dict, local_path: str, remote_name: str) -> str:
        # Refused rather than "already in place": the temp archive is deleted
        # after the run, so the backup would be recorded but gone.
        dest_dir = StorageService.validate_localfs_path(config.get("path", "/local-backups"))
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, remote_name)
        shutil.move(local_path, dest)
        logger.info("Local FS: moved %s -> %s", local_path, dest)
        return dest

    @staticmethod
    def _localfs_download(config: dict, remote_path: str, local_path: str) -> str:
        if os.path.abspath(remote_path) == os.path.abspath(local_path):
            return local_path
        shutil.copy2(remote_path, local_path)
        return local_path

    @staticmethod
    def _localfs_delete(config: dict, remote_path: str) -> bool:
        # Raises on failure: silently returning False caused retention to drop
        # the DB row while leaving the file on disk forever.
        os.remove(StorageService._localfs_resolve(remote_path))
        return True

    @staticmethod
    def _localfs_stream(config: dict, remote_path: str) -> ArchiveStream:
        return ArchiveStream.from_local_file(StorageService._localfs_resolve(remote_path))


    @staticmethod
    def _localfs_test(config: dict) -> tuple[bool, str]:
        # Default must match _localfs_upload/_localfs_list so the connection
        # test validates the same directory backups are actually written to.
        path = config.get("path", "/local-backups")
        try:
            path = StorageService.validate_localfs_path(path)
            os.makedirs(path, exist_ok=True)
            test_file = os.path.join(path, ".dvbm-test")
            Path(test_file).touch()
            os.remove(test_file)
            return True, f"Local path '{path}' is writable"
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def _localfs_list(config: dict, prefix: str = "", suffix: str = ".tar.gz") -> list[dict]:
        base = config.get("path", "/local-backups")
        results = []
        if not os.path.isdir(base):
            return results
        for name in os.listdir(base):
            full = os.path.join(base, name)
            if not os.path.isfile(full):
                continue
            if prefix and not name.startswith(prefix):
                continue
            if not name.endswith(suffix):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            results.append({"name": name, "size": size, "path": full})
        return results

    # ==================================================================
    # S3
    # ==================================================================

    @staticmethod
    def _s3_upload(config: dict, local_path: str, remote_name: str) -> str:
        client = StorageService._s3_client(config)
        bucket = config["bucket"]
        key = f"{config.get('prefix', '').strip('/')}/{remote_name}".lstrip("/")
        client.upload_file(local_path, bucket, key)
        logger.info("S3: uploaded %s -> s3://%s/%s", local_path, bucket, key)
        return f"s3://{bucket}/{key}"

    @staticmethod
    def _s3_download(config: dict, remote_path: str, local_path: str) -> str:
        client = StorageService._s3_client(config)
        bucket = config["bucket"]
        key = remote_path.replace(f"s3://{bucket}/", "")
        client.download_file(bucket, key, local_path)
        return local_path

    @staticmethod
    def _s3_delete(config: dict, remote_path: str) -> bool:
        # Raises on failure so retention keeps the DB row and can retry,
        # rather than orphaning the object in the bucket.
        client = StorageService._s3_client(config)
        bucket = config["bucket"]
        key = remote_path.replace(f"s3://{bucket}/", "")
        # S3 reports deleting a missing object as success, so ask first.
        from botocore.exceptions import ClientError

        found = True
        try:
            StorageService._s3_size(config, remote_path, client)
        except FileNotFoundError:
            found = False
        except ClientError:
            pass  # the credentials may delete but not read: the delete decides
        client.delete_object(Bucket=bucket, Key=key)
        return found

    @staticmethod
    def _s3_stream(config: dict, remote_path: str) -> ArchiveStream:
        client = StorageService._s3_client(config)
        bucket = config["bucket"]
        key = remote_path.replace(f"s3://{bucket}/", "")
        obj = client.get_object(Bucket=bucket, Key=key)
        body = obj["Body"]
        stack = contextlib.ExitStack()
        stack.callback(body.close)
        size = obj.get("ContentLength")
        return ArchiveStream(body.read, int(size) if size is not None else None, stack)

    @staticmethod
    def _s3_size(config: dict, remote_path: str, client=None) -> int:
        client = client or StorageService._s3_client(config)
        bucket = config["bucket"]
        key = remote_path.replace(f"s3://{bucket}/", "")
        from botocore.exceptions import ClientError

        try:
            return int(client.head_object(Bucket=bucket, Key=key)["ContentLength"])
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                raise FileNotFoundError(f"no object at {remote_path}") from exc
            raise


    @staticmethod
    def _s3_test(config: dict) -> tuple[bool, str]:
        try:
            client = StorageService._s3_client(config)
            bucket = config.get("bucket", "")
            client.head_bucket(Bucket=bucket)
            return True, f"S3 bucket '{bucket}' is accessible"
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def _s3_list(config: dict, prefix: str = "", suffix: str = ".tar.gz") -> list[dict]:
        client = StorageService._s3_client(config)
        bucket = config["bucket"]
        s3_prefix = config.get("prefix", "").strip("/")
        if prefix:
            s3_prefix = f"{s3_prefix}/{prefix}" if s3_prefix else prefix
        results = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=s3_prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                name = key.rsplit("/", 1)[-1]
                if not name.endswith(suffix):
                    continue
                results.append({
                    "name": name,
                    "size": obj.get("Size", 0),
                    "path": f"s3://{bucket}/{key}",
                })
        return results

    # ==================================================================
    # FTP / SFTP
    # ==================================================================

    @staticmethod
    def _ftp_upload(config: dict, local_path: str, remote_name: str) -> str:
        use_sftp = config.get("use_sftp", False)
        remote_dir = config.get("path", "/backups")
        remote_full = f"{remote_dir}/{remote_name}"

        if use_sftp:
            with StorageService._sftp_connect(config) as sftp:
                try:
                    sftp.stat(remote_dir)
                except FileNotFoundError:
                    sftp.mkdir(remote_dir)
                sftp.put(local_path, remote_full)
        else:
            with StorageService._ftp_connect(config) as ftp:
                try:
                    ftp.cwd(remote_dir)
                except Exception:
                    ftp.mkd(remote_dir)
                    ftp.cwd(remote_dir)
                with open(local_path, "rb") as f:
                    ftp.storbinary(f"STOR {remote_name}", f)

        logger.info("FTP: uploaded %s -> %s", local_path, remote_full)
        return remote_full

    @staticmethod
    def _ftp_download(config: dict, remote_path: str, local_path: str) -> str:
        use_sftp = config.get("use_sftp", False)

        if use_sftp:
            with StorageService._sftp_connect(config) as sftp:
                sftp.get(remote_path, local_path)
        else:
            with StorageService._ftp_connect(config) as ftp:
                with open(local_path, "wb") as f:
                    ftp.retrbinary(f"RETR {remote_path}", f.write)

        return local_path

    @staticmethod
    def _ftp_delete(config: dict, remote_path: str) -> bool:
        # Raises on failure — see _s3_delete.
        use_sftp = config.get("use_sftp", False)
        if use_sftp:
            with StorageService._sftp_connect(config) as sftp:
                sftp.remove(remote_path)
        else:
            with StorageService._ftp_connect(config) as ftp:
                ftp.delete(remote_path)
        return True

    # Idle limit for a streamed download's sockets, so a stalled server cannot
    # hold a request (and its worker thread) forever.
    STREAM_SOCKET_TIMEOUT = 120

    @staticmethod
    def _ftp_stream(config: dict, remote_path: str) -> ArchiveStream:
        import ssl

        timeout = StorageService.STREAM_SOCKET_TIMEOUT
        stack = contextlib.ExitStack()
        try:
            if config.get("use_sftp", False):
                sftp = stack.enter_context(StorageService._sftp_connect(config))
                sftp.get_channel().settimeout(timeout)
                size = int(sftp.stat(remote_path).st_size)
                fh = stack.enter_context(sftp.open(remote_path, "rb"))
                return ArchiveStream(fh.read, size, stack)

            ftp = StorageService._ftp_open(config, timeout=timeout)
            state = {"complete": False}

            def _close_control() -> None:
                if state["complete"]:
                    try:
                        ftp.quit()
                        return
                    except Exception:
                        pass
                # Aborted transfer: the server is still busy with the RETR and
                # would only answer QUIT after it (up to the socket timeout).
                # Drop the connection instead.
                ftp.close()

            stack.callback(_close_control)
            ftp.voidcmd("TYPE I")
            try:
                size = ftp.size(remote_path)
            except Exception:
                size = None
            conn = ftp.transfercmd(f"RETR {remote_path}")
            conn.settimeout(timeout)
            stack.callback(conn.close)

            def _finish() -> None:
                # As ftplib.retrbinary does: shut TLS down cleanly before
                # closing, or an FTPS server reports the transfer as failed.
                if isinstance(conn, ssl.SSLSocket):
                    conn.unwrap()
                conn.close()
                ftp.voidresp()
                state["complete"] = True

            return ArchiveStream(conn.recv, int(size) if size is not None else None, stack, _finish)
        except BaseException:
            stack.close()
            raise

    @staticmethod
    def _ftp_size(config: dict, remote_path: str) -> int:
        if config.get("use_sftp", False):
            with StorageService._sftp_connect(config) as sftp:
                return int(sftp.stat(remote_path).st_size)
        from ftplib import error_perm, error_temp

        with StorageService._ftp_connect(config) as ftp:
            ftp.voidcmd("TYPE I")  # many servers refuse SIZE in ASCII mode
            try:
                size = ftp.size(remote_path)
            except (error_perm, error_temp) as exc:
                # "No such file" or "SIZE not allowed": the folder tells which.
                folder, _, name = remote_path.rpartition("/")
                ftp.cwd(folder or "/")
                names = [n.rsplit("/", 1)[-1] for n in ftp.nlst()]
                if names and name not in names:
                    raise FileNotFoundError(f"no file at {remote_path}") from exc
                raise
            if size is None:
                raise RuntimeError("FTP server did not report a size")
            return int(size)


    @staticmethod
    def _ftp_test(config: dict) -> tuple[bool, str]:
        try:
            use_sftp = config.get("use_sftp", False)
            if use_sftp:
                with StorageService._sftp_connect(config) as sftp:
                    sftp.listdir(".")
                return True, f"SFTP connection to {config['host']} successful"
            else:
                with StorageService._ftp_connect(config) as ftp:
                    ftp.nlst()
                return True, f"FTP connection to {config['host']} successful"
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def _ftp_list(config: dict, prefix: str = "", suffix: str = ".tar.gz") -> list[dict]:
        use_sftp = config.get("use_sftp", False)
        remote_dir = config.get("path", "/backups")
        results = []

        if use_sftp:
            with StorageService._sftp_connect(config) as sftp:
                for attr in sftp.listdir_attr(remote_dir):
                    if not attr.filename.endswith(suffix):
                        continue
                    if prefix and not attr.filename.startswith(prefix):
                        continue
                    results.append({
                        "name": attr.filename,
                        "size": attr.st_size or 0,
                        "path": f"{remote_dir}/{attr.filename}",
                    })
        else:
            with StorageService._ftp_connect(config) as ftp:
                entries = []
                ftp.retrlines(f"LIST {remote_dir}", entries.append)
                for entry in entries:
                    parts = entry.split(None, 8)
                    if len(parts) < 9:
                        continue
                    name = parts[8]
                    if not name.endswith(suffix):
                        continue
                    if prefix and not name.startswith(prefix):
                        continue
                    try:
                        size = int(parts[4])
                    except (ValueError, IndexError):
                        size = 0
                    results.append({
                        "name": name,
                        "size": size,
                        "path": f"{remote_dir}/{name}",
                    })

        return results

    # ==================================================================
    # Rclone
    # ==================================================================

    # The extra-flags field is free text in the UI and goes straight into
    # rclone's argv. An allowlist is used rather than a denylist: blocking only
    # --config still permits --log-file (writes attacker-controlled content to
    # any path the process can reach) and --dump, among others.
    _ALLOWED_RCLONE_FLAG = re.compile(
        r"^--(transfers|checkers|bwlimit|retries|low-level-retries|timeout|"
        r"contimeout|multi-thread-streams|multi-thread-cutoff|s3-chunk-size|"
        r"drive-chunk-size|buffer-size|tpslimit|order-by|fast-list|"
        r"ignore-checksum|no-check-certificate|size-only|checksum|update)"
        r"(=[A-Za-z0-9._:+-]+)?$"
    )

    @staticmethod
    def _rclone_extra_flags(config: dict) -> list[str]:
        """Parse the storage's extra rclone flags safely.

        Uses shlex so quoted arguments are handled correctly, then validates
        each token against an allowlist of transfer-tuning flags.
        """
        import shlex

        raw = config.get("flags", "") or ""
        if not raw.strip():
            return []
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid rclone flags: {exc}")
        # Values may be attached (--bwlimit=1M) or separate (--bwlimit 1M), so
        # a bare token following an allowed flag is treated as its value.
        expect_value = False
        for tok in tokens:
            if expect_value and not tok.startswith("-"):
                expect_value = False
                continue
            match = StorageService._ALLOWED_RCLONE_FLAG.match(tok)
            if not match:
                raise ValueError(
                    f"rclone flag '{tok}' is not permitted. Allowed flags are "
                    "limited to transfer tuning options such as --transfers=4 "
                    "or --bwlimit=10M."
                )
            # No "=value" attached, so the next token may be this flag's value.
            expect_value = "=" not in tok
        return tokens

    @staticmethod
    def _rclone_upload(config: dict, local_path: str, remote_name: str) -> str:
        from app.config import settings

        remote = config.get("remote_name", "")
        remote_dir = config.get("path", "").rstrip("/")
        dest = f"{remote}:{remote_dir}/{remote_name}"
        cmd = [settings.RCLONE_BINARY, "copyto", local_path, dest, "--config", settings.RCLONE_CONFIG]
        cmd.extend(StorageService._rclone_extra_flags(config))
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"rclone upload failed: {result.stderr}")
        logger.info("Rclone: uploaded %s -> %s", local_path, dest)
        return dest

    @staticmethod
    def _rclone_download(config: dict, remote_path: str, local_path: str) -> str:
        from app.config import settings

        cmd = [settings.RCLONE_BINARY, "copyto", remote_path, local_path, "--config", settings.RCLONE_CONFIG]
        cmd.extend(StorageService._rclone_extra_flags(config))
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"rclone download failed: {result.stderr}")
        # Verify the file was actually downloaded
        if not os.path.exists(local_path) or os.path.getsize(local_path) == 0:
            raise RuntimeError(f"rclone download produced empty or missing file: {local_path}")
        return local_path

    @staticmethod
    def _rclone_delete(config: dict, remote_path: str) -> bool:
        from app.config import settings

        # Raises on failure — see _s3_delete.
        cmd = [settings.RCLONE_BINARY, "deletefile", remote_path, "--config", settings.RCLONE_CONFIG]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(f"rclone delete failed: {result.stderr.strip()}")
        return True

    @staticmethod
    def _rclone_stream(config: dict, remote_path: str) -> ArchiveStream:
        import tempfile

        from app.config import settings

        # Also confirms the object exists before any response is started.
        size = StorageService._rclone_size(config, remote_path)
        cmd = [settings.RCLONE_BINARY, "cat", remote_path, "--config", settings.RCLONE_CONFIG]
        cmd.extend(StorageService._rclone_extra_flags(config))

        stack = contextlib.ExitStack()
        try:
            # stderr to a file, not a pipe: an unread pipe can fill and stall rclone.
            errf = stack.enter_context(tempfile.TemporaryFile())
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
        except BaseException:
            stack.close()
            raise

        def _stop() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stdout:
                proc.stdout.close()

        stack.callback(_stop)

        def _finish() -> None:
            if proc.wait() != 0:
                errf.seek(0)
                raise RuntimeError(
                    f"rclone cat failed: {errf.read().decode(errors='replace').strip()}"
                )

        return ArchiveStream(proc.stdout.read, size, stack, _finish)

    @staticmethod
    def _rclone_size(config: dict, remote_path: str) -> int:
        from app.config import settings

        def _lsjson(target: str) -> list[dict]:
            cmd = [settings.RCLONE_BINARY, "lsjson", target, "--config", settings.RCLONE_CONFIG]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode in (3, 4):  # directory / file not found
                return []
            if result.returncode != 0:
                raise RuntimeError(f"rclone lsjson failed: {result.stderr.strip()}")
            return json.loads(result.stdout or "[]")

        entries = _lsjson(remote_path)
        if not entries:
            # Credentials that may list but not read look the same as a missing
            # object here, so the folder has the last word.
            folder, _, name = remote_path.rpartition("/")
            entries = [e for e in _lsjson(folder) if e["Name"] == name] if folder else []
        if not entries:
            raise FileNotFoundError(f"rclone reported no object at {remote_path}")
        return int(entries[0]["Size"])


    @staticmethod
    def _rclone_test(config: dict) -> tuple[bool, str]:
        from app.config import settings

        try:
            remote = config.get("remote_name", "")
            cmd = [settings.RCLONE_BINARY, "lsd", f"{remote}:", "--config", settings.RCLONE_CONFIG]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode == 0:
                return True, f"Rclone remote '{remote}' is accessible"
            return False, result.stderr.strip()
        except Exception as exc:
            return False, str(exc)

    @staticmethod
    def _rclone_list(config: dict, prefix: str = "", suffix: str = ".tar.gz") -> list[dict]:
        import json as _json

        from app.config import settings

        remote = config.get("remote_name", "")
        remote_dir = config.get("path", "").rstrip("/")
        target = f"{remote}:{remote_dir}" if remote_dir else f"{remote}:"
        cmd = [
            settings.RCLONE_BINARY, "lsjson", target,
            "--config", settings.RCLONE_CONFIG,
            "--no-modtime",
        ]
        cmd.extend(StorageService._rclone_extra_flags(config))
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"rclone lsjson failed: {result.stderr}")

        items = _json.loads(result.stdout)
        results = []
        for item in items:
            if item.get("IsDir"):
                continue
            name = item.get("Name", "")
            if not name.endswith(suffix):
                continue
            if prefix and not name.startswith(prefix):
                continue
            path_part = f"{remote_dir}/{name}" if remote_dir else name
            results.append({
                "name": name,
                "size": item.get("Size", 0),
                "path": f"{remote}:{path_part}",
            })
        return results


# The config fields existing backups are found through: change one and their
# records point somewhere else. Folders, the S3 prefix and the rclone remote are
# not listed because each record's storage_path already holds them.
_LOCATION_FIELDS: dict[str, tuple[str, ...]] = {
    "s3": ("endpoint_url", "bucket"),
    "ftp": ("host", "port"),
}


def storage_location(backend_type: str, config: dict[str, Any]) -> tuple[str, ...]:
    """Where a storage's existing backups are looked for, in a form that can be compared."""
    if backend_type == "ftp" and not config.get("port"):
        config = {**config, "port": 22 if config.get("use_sftp") else 21}
    fields = _LOCATION_FIELDS.get(backend_type, ())
    return (backend_type, *(str(config.get(f) or "").strip().rstrip("/") for f in fields))


def archive_not_found_entry(record):
    """The Logs page warning for a deleted record whose archive was not on its storage."""
    from app.models import LogEntry

    return LogEntry(
        level="warning", job_name=record.display_job_name,
        message=f"Backup #{record.id} removed, but its archive was not found on storage '{record.storage.name}'",
        details=f"Looked for {record.storage_path}. If the storage was changed since, it may be at the old location.",
    )


# Handler registry — built once at module load time (all methods are static).
_HANDLERS: dict[str, dict] = {
    "localfs": {
        "upload": StorageService._localfs_upload,
        "download": StorageService._localfs_download,
        "stream": StorageService._localfs_stream,
        "delete": StorageService._localfs_delete,
        "size": StorageService._localfs_size,
        "test": StorageService._localfs_test,
        "list": StorageService._localfs_list,
    },
    "s3": {
        "upload": StorageService._s3_upload,
        "download": StorageService._s3_download,
        "stream": StorageService._s3_stream,
        "delete": StorageService._s3_delete,
        "size": StorageService._s3_size,
        "test": StorageService._s3_test,
        "list": StorageService._s3_list,
    },
    "ftp": {
        "upload": StorageService._ftp_upload,
        "download": StorageService._ftp_download,
        "stream": StorageService._ftp_stream,
        "delete": StorageService._ftp_delete,
        "size": StorageService._ftp_size,
        "test": StorageService._ftp_test,
        "list": StorageService._ftp_list,
    },
    "rclone": {
        "upload": StorageService._rclone_upload,
        "download": StorageService._rclone_download,
        "stream": StorageService._rclone_stream,
        "delete": StorageService._rclone_delete,
        "size": StorageService._rclone_size,
        "test": StorageService._rclone_test,
        "list": StorageService._rclone_list,
    },
}

storage_service = StorageService()
