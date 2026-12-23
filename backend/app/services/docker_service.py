"""Docker integration service.

Communicates with the Docker daemon via the Docker SDK to:
 - List / inspect containers
 - Find containers matching a dvbm label
 - Stop and restart containers
 - List volumes for containers
 - Export / import volume data via temporary helper containers
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


def create_docker_client():
    """Create the Docker SDK client, honoring the configured endpoint.

    Precedence:
      1. ``DOCKER_HOST`` set in the environment -> ``docker.from_env()``
         (existing behavior; also reads DOCKER_TLS_VERIFY / DOCKER_CERT_PATH).
      2. Otherwise ``settings.DOCKER_SOCKET`` (default
         ``unix:///var/run/docker.sock``).
    """
    import docker

    from app.config import settings

    if os.environ.get("DOCKER_HOST"):
        client = docker.from_env()
        logger.info("Docker endpoint: %s (from DOCKER_HOST)", os.environ["DOCKER_HOST"])
        return client

    endpoint = settings.DOCKER_SOCKET
    client = docker.DockerClient(base_url=endpoint)
    logger.info("Docker endpoint: %s (from DOCKER_SOCKET)", endpoint)
    return client


def _load_or_create_instance_id() -> str:
    """This installation's id, created once in DATA_DIR.

    A file rather than a settings row: settings are exported, imported into
    other installations and wiped by a reset, any of which would let two
    instances share an id. Created with O_EXCL so concurrent processes agree.
    """
    import uuid

    from app.config import settings

    path = settings.DATA_DIR / ".instance_id"
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(50):
            value = path.read_text().strip()
            if value:
                return value
            time.sleep(0.02)  # the creating process is still writing it
        raise RuntimeError(f"{path} is empty")
    value = uuid.uuid4().hex
    with os.fdopen(fd, "w") as fh:
        fh.write(value)
    return value


class DockerService:
    """Wrapper around the Docker SDK client."""

    # Short TTL cache for the container listing. GET /api/jobs calls this on
    # every request and several pages poll that endpoint, so without a cache
    # each poll is a full list-with-attrs against the daemon.
    _LIST_CACHE_TTL = 3.0

    def __init__(self) -> None:
        self._client = None
        self._list_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._list_lock = threading.Lock()

    @property
    def client(self):
        if self._client is None:
            try:
                self._client = create_docker_client()
            except Exception as exc:
                logger.warning("Docker not available: %s", exc)
        return self._client

    # ------------------------------------------------------------------
    # Container helpers
    # ------------------------------------------------------------------

    def list_containers(self, all: bool = True, strict: bool = False) -> list[dict[str, Any]]:
        """Return simplified container info dicts (cached for _LIST_CACHE_TTL).

        With *strict*, an unreachable daemon or a failed listing raises
        RuntimeError instead of returning [].
        """
        if not self.client:
            if strict:
                raise RuntimeError("Docker is not available")
            return []

        if all:
            with self._list_lock:
                cached = self._list_cache
                if cached and (time.monotonic() - cached[0]) < self._LIST_CACHE_TTL:
                    return cached[1]

        try:
            containers = self.client.containers.list(all=all)
            result = [self._container_to_dict(c) for c in containers]
        except Exception as exc:
            logger.error("Failed to list containers: %s", exc)
            if strict:
                raise RuntimeError(f"Could not list containers: {exc}") from exc
            return []

        if all:
            with self._list_lock:
                self._list_cache = (time.monotonic(), result)
        return result

    def invalidate_container_cache(self) -> None:
        """Drop the cached listing after an operation that changes container state."""
        with self._list_lock:
            self._list_cache = None

    def find_containers_by_label(
        self, label_key: str, label_value: str, strict: bool = False
    ) -> list[dict[str, Any]]:
        """Find containers with a specific label key=value.

        With *strict*, an unreachable daemon or a failed listing raises
        RuntimeError instead of returning [] (which would read as "none").
        """
        if not self.client:
            if strict:
                raise RuntimeError("Docker is not available")
            return []
        try:
            containers = self.client.containers.list(
                all=True,
                filters={"label": f"{label_key}={label_value}"},
            )
            return [self._container_to_dict(c) for c in containers]
        except Exception as exc:
            logger.error("Failed to find containers by label: %s", exc)
            if strict:
                raise RuntimeError(f"Could not list containers by label: {exc}") from exc
            return []

    def running_containers_using_volume(self, volume_name: str) -> list[dict[str, Any]]:
        """Running containers that mount *volume_name*, whatever their labels.

        Fails closed: raises RuntimeError if Docker cannot be asked, so a
        caller about to overwrite the volume never mistakes an error for
        "nobody uses it".
        """
        if not self.client:
            raise RuntimeError("Docker is not available")
        try:
            containers = self.client.containers.list(
                all=False, filters={"volume": volume_name}
            )
            return [self._container_to_dict(c) for c in containers]
        except Exception as exc:
            logger.error("Failed to list containers using volume %s: %s", volume_name, exc)
            raise RuntimeError(
                f"Could not list containers using volume {volume_name}: {exc}"
            ) from exc

    def stop_containers(self, container_ids: list[str], timeout: int = 30) -> list[str]:
        """Stop containers by ID. Returns list of successfully stopped IDs.

        Raises RuntimeError if any container could not be stopped: backing up a
        volume while its container is still writing to it produces an archive
        that typically restores as a corrupt database.
        """
        stopped: list[str] = []
        failed: list[str] = []
        if not self.client:
            return stopped
        for cid in container_ids:
            try:
                container = self.client.containers.get(cid)
                if container.status == "running":
                    container.stop(timeout=timeout)
                    stopped.append(cid)
                    logger.info("Stopped container %s", cid)
            except Exception as exc:
                logger.error("Failed to stop container %s: %s", cid, exc)
                failed.append(cid)
        self.invalidate_container_cache()
        if failed:
            # Restart whatever we already stopped so we do not leave the user's
            # containers down after aborting.
            if stopped:
                self.start_containers(stopped)
            raise RuntimeError(
                f"Could not stop container(s): {', '.join(failed)}. "
                "Aborting to avoid taking a backup of live, in-use volumes."
            )
        return stopped

    def start_containers(self, container_ids: list[str]) -> list[str]:
        """Start containers by ID. Returns list of successfully started IDs."""
        started = []
        if not self.client:
            return started
        for cid in container_ids:
            try:
                container = self.client.containers.get(cid)
                if container.status != "running":
                    container.start()
                    started.append(cid)
                    logger.info("Started container %s", cid)
            except Exception as exc:
                logger.error("Failed to start container %s: %s", cid, exc)
        self.invalidate_container_cache()
        return started

    def get_container_volumes(self, container_id: str) -> list[dict[str, str]]:
        """Return list of named volume mounts for a container."""
        if not self.client:
            return []
        try:
            container = self.client.containers.get(container_id)
            mounts = container.attrs.get("Mounts", [])
            volumes = []
            for m in mounts:
                if m.get("Type") == "volume":
                    volumes.append({
                        "name": m.get("Name", ""),
                        "source": m.get("Source", ""),
                        "destination": m.get("Destination", ""),
                    })
            return volumes
        except Exception as exc:
            logger.error("Failed to get volumes for container %s: %s", container_id, exc)
            return []

    def get_volume_path(self, volume_name: str) -> str | None:
        """Get the host-side path of a Docker volume."""
        if not self.client:
            return None
        try:
            vol = self.client.volumes.get(volume_name)
            return vol.attrs.get("Mountpoint")
        except Exception as exc:
            logger.error("Failed to get volume path for %s: %s", volume_name, exc)
            return None

    def volume_exists(self, volume_name: str) -> bool:
        """True if a volume named *volume_name* exists.

        Raises RuntimeError when Docker is unreachable or the answer is unknown:
        callers use this to refuse overwriting, so "unknown" must not read as
        "does not exist".
        """
        if not self.client:
            raise RuntimeError("Docker is not available")
        import docker

        try:
            self.client.volumes.get(volume_name)
            return True
        except docker.errors.NotFound:
            return False
        except Exception as exc:
            raise RuntimeError(f"Could not check whether volume {volume_name} exists: {exc}")

    def create_volume(self, volume_name: str, labels: dict[str, str] | None = None) -> dict[str, str]:
        """Create a new named volume and return its labels as Docker reports them.

        Docker's create call returns an existing volume of the same name
        without error, so existence is checked first. That check and the
        create are not atomic: callers compare the returned labels with the
        ones they asked for to be sure the volume is the one they created.
        """
        if self.volume_exists(volume_name):
            raise RuntimeError(f"volume {volume_name} already exists")
        self.client.volumes.create(name=volume_name, labels=labels or {})
        actual = self.client.volumes.get(volume_name).attrs.get("Labels") or {}
        logger.info("Created volume %s", volume_name)
        return dict(actual)

    def remove_volume_if_labelled(self, volume_name: str, key: str, value: str) -> bool:
        """Remove *volume_name* only if it carries label *key*=*value*.

        Used to clean up after a killed restore: the label marks the volumes
        that restore created, so nothing else is ever removed.
        """
        if not self.client:
            return False
        import docker

        try:
            vol = self.client.volumes.get(volume_name)
        except docker.errors.NotFound:
            return False
        if (vol.attrs.get("Labels") or {}).get(key) != value:
            return False
        vol.remove(force=True)
        logger.info("Removed incomplete volume %s", volume_name)
        return True

    # ------------------------------------------------------------------
    # Volume export / import (works from inside a container)
    # ------------------------------------------------------------------

    HELPER_IMAGE = "alpine:3.20"
    # Every helper container is labelled as a DVBM helper, with this
    # installation's id and the run that owns it ("backup-<record id>" or
    # "restore-<task id>"). Cleanup after a killed run removes only helpers
    # with all three matching: never another run's, and never one belonging to
    # another DVBM instance using the same Docker daemon.
    HELPER_LABEL = "dvbm.helper"
    INSTANCE_LABEL = "dvbm.instance"
    OWNER_LABEL = "dvbm.helper-task"
    _instance_id: str | None = None

    def instance_id(self) -> str:
        """This installation's id: random, created once, kept in settings."""
        if DockerService._instance_id is None:
            DockerService._instance_id = _load_or_create_instance_id()
        return DockerService._instance_id

    def _helper_labels(self, owner: str | None) -> dict[str, str]:
        return {
            self.HELPER_LABEL: "1",
            self.INSTANCE_LABEL: self.instance_id(),
            self.OWNER_LABEL: owner or "",
        }

    def remove_helpers_using(self, volume_names, owner: str) -> list[str]:
        """Force-remove this instance's helpers owned by *owner* that mount any of *volume_names*.

        Used before a killed or failed run is reported, so no orphaned helper
        is still writing to (or holding) the volumes. Returns removed ids.
        """
        names = set(volume_names or [])
        if not self.client or not names or not owner:
            return []
        removed: list[str] = []
        try:
            helpers = self.client.containers.list(
                all=True,
                filters={"label": [
                    f"{self.HELPER_LABEL}=1",
                    f"{self.INSTANCE_LABEL}={self.instance_id()}",
                    f"{self.OWNER_LABEL}={owner}",
                ]},
            )
        except Exception as exc:
            logger.error("Could not list helper containers: %s", exc)
            return removed
        for c in helpers:
            labels = c.labels or {}
            # Checked again here rather than trusting the daemon's filter.
            if (labels.get(self.HELPER_LABEL) != "1"
                    or labels.get(self.INSTANCE_LABEL) != self.instance_id()
                    or labels.get(self.OWNER_LABEL) != owner):
                continue
            mounts = c.attrs.get("Mounts", []) or []
            if not any(m.get("Type") == "volume" and m.get("Name") in names for m in mounts):
                continue
            try:
                c.remove(force=True)
                removed.append(c.short_id)
                logger.warning("Removed orphaned helper container %s (%s)", c.short_id, owner)
            except Exception as exc:
                logger.error("Could not remove helper container %s: %s", c.short_id, exc)
        return removed

    def _ensure_helper_image(self) -> None:
        """Pull the helper image if it isn't already present."""
        if not self.client:
            return
        try:
            self.client.images.get(self.HELPER_IMAGE)
        except Exception:
            logger.info("Pulling helper image %s ...", self.HELPER_IMAGE)
            self.client.images.pull(*self.HELPER_IMAGE.split(":"))

    def export_volume(self, volume_name: str, dest_dir: str, owner: str | None = None) -> str | None:
        """Export a named Docker volume to *dest_dir*/<volume_name>.tar.

        Spins up a temporary ``alpine`` container that mounts the volume
        read-only and streams its contents back as a tar archive via the
        Docker ``get_archive`` API.  This works even when dvbm
        itself is running inside a container (i.e. no host filesystem
        access).

        The tar is kept as Docker produced it, never extracted, so ownership,
        permissions, symlinks and special files survive exactly.

        Returns the tar's path, or None when Docker is unavailable. Raises on
        failure, with the reason in the exception.
        """
        if not self.client:
            return None

        import docker

        # Mounting a volume that does not exist silently creates an empty one,
        # which would then be recorded as a successful backup of nothing.
        try:
            self.client.volumes.get(volume_name)
        except docker.errors.NotFound:
            raise RuntimeError(f"volume {volume_name} does not exist")

        container = None
        out_path = os.path.join(dest_dir, f"{volume_name}.tar")

        try:
            self._ensure_helper_image()

            # Create (don't start) a disposable container with the volume mounted
            container = self.client.containers.create(
                self.HELPER_IMAGE,
                labels=self._helper_labels(owner),
                command="true",
                volumes={volume_name: {"bind": "/volume_data", "mode": "ro"}},
            )

            # Streamed to disk: a multi-GB volume must not be held in RAM.
            bits, _stat = container.get_archive("/volume_data/.")
            with open(out_path, "wb") as fh:
                for chunk in bits:
                    fh.write(chunk)

            logger.info("Exported volume %s -> %s", volume_name, out_path)
            return out_path

        except Exception as exc:
            logger.error("Failed to export volume %s: %s", volume_name, exc)
            # A partial tar must not be mistaken for a complete export.
            try:
                os.unlink(out_path)
            except FileNotFoundError:
                pass
            raise
        finally:
            if container:
                try:
                    container.remove(force=True)
                except Exception:
                    pass

    def import_volume(
        self,
        volume_name: str,
        source_tar: str,
        root: tuple[int, int, int] | None = None,
        owner: str | None = None,
    ) -> bool:
        """Replace a named Docker volume's contents with *source_tar*.

        *source_tar* holds the volume's contents rooted at ".", as produced by
        tar_utils.split_archive. It must be complete before this is called: the
        volume is cleared first, and there is no going back from that.
        *root* is the (uid, gid, mode) to give the volume's top directory.

        Spins up a temporary ``alpine`` container with the volume mounted
        read-write, clears existing data, and uploads the tar into it via
        ``put_archive``. The Docker daemon does the extraction, keeping the
        ownership and permissions recorded in the tar.
        """
        if not self.client:
            return False

        import tarfile

        container = None
        try:
            with tarfile.open(source_tar) as tar:
                has_data = any(member.name != "." for member in tar)

            self._ensure_helper_image()

            # Clear existing volume data with a disposable container. It exits
            # non-zero (raising here) unless the volume is really empty, so new
            # data is never mixed with what could not be removed.
            self.client.containers.run(
                self.HELPER_IMAGE,
                labels=self._helper_labels(owner),
                command=[
                    "sh", "-c",
                    "find /volume_data -mindepth 1 -maxdepth 1 -exec rm -rf {} +; "
                    'left=$(ls -A /volume_data) && [ -z "$left" ]',
                ],
                volumes={volume_name: {"bind": "/volume_data", "mode": "rw"}},
                remove=True,
            )

            # Create (don't start) a helper container with the volume mounted.
            # Keeping the container in "created" state ensures the volume
            # mount is active for put_archive (same pattern as export_volume).
            container = self.client.containers.create(
                self.HELPER_IMAGE,
                labels=self._helper_labels(owner),
                command="true",
                volumes={volume_name: {"bind": "/volume_data", "mode": "rw"}},
            )

            # Upload into the volume via the helper container. Passing the
            # file object streams it instead of copying it into memory.
            with open(source_tar, "rb") as fh:
                container.put_archive("/volume_data", fh)

            if root is not None:
                uid, gid, mode = (int(v) for v in root)
                self.client.containers.run(
                    self.HELPER_IMAGE,
                    labels=self._helper_labels(owner),
                    command=["sh", "-c", f"chown {uid}:{gid} /volume_data && chmod {mode:o} /volume_data"],
                    volumes={volume_name: {"bind": "/volume_data", "mode": "rw"}},
                    remove=True,
                )

            # Verify data was written by checking the volume
            verify = self.client.containers.run(
                self.HELPER_IMAGE,
                labels=self._helper_labels(owner),
                command=["sh", "-c", "ls -A /volume_data | head -5"],
                volumes={volume_name: {"bind": "/volume_data", "mode": "ro"}},
                remove=True,
            )
            if has_data and not (verify or b"").strip():
                logger.warning("Volume %s appears empty after import", volume_name)
                return False

            logger.info("Imported %s -> volume %s", source_tar, volume_name)
            return True

        except Exception as exc:
            logger.error("Failed to import into volume %s: %s", volume_name, exc)
            return False
        finally:
            if container:
                try:
                    container.remove(force=True)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _container_to_dict(container) -> dict[str, Any]:
        mounts = container.attrs.get("Mounts", [])
        volume_names = [
            m.get("Name", m.get("Source", ""))
            for m in mounts
            if m.get("Type") == "volume"
        ]
        name = container.name or ""
        if name.startswith("/"):
            name = name[1:]
        return {
            "id": container.short_id,
            "name": name,
            "image": container.image.tags[0] if container.image.tags else str(container.image.id)[:12],
            "status": container.status,
            "labels": dict(container.labels or {}),
            "volumes": volume_names,
        }


docker_service = DockerService()
