"""In-memory progress of archive downloads, for the UI's in-progress indicator.

A browser download is invisible to the app once it starts: the page hands the
URL to the browser and the browser streams the file to disk. The download
endpoint records here how far each one has got, and the UI polls it.

Nothing is persisted: a download does not survive a restart either. Finished
downloads are kept for a short while so a page polling every second or two
still sees how each one ended.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

CONNECTING = "connecting"
STREAMING = "streaming"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"

ACTIVE_STATES = (CONNECTING, STREAMING)


def download_id_for_ticket(jti: str) -> str:
    """The progress id of a ticket download, derived from the ticket's id.

    Returned with the ticket, so the page can follow the download it starts;
    a hash, so the ticket's own id is never listed.
    """
    return hashlib.sha256(f"download:{jti}".encode()).hexdigest()[:16]


@dataclass
class DownloadProgress:
    id: str
    backup_id: int
    job_name: str
    filename: str
    total_bytes: int | None = None
    bytes_sent: int = 0
    state: str = CONNECTING
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    # Monotonic, for pruning; wall-clock times above are for display.
    _finished_mono: float | None = None
    _updated_mono: float = field(default_factory=lambda: time.monotonic())

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "backup_id": self.backup_id,
            "job_name": self.job_name,
            "filename": self.filename,
            "total_bytes": self.total_bytes,
            "bytes_sent": self.bytes_sent,
            "state": self.state,
            "error": self.error,
            "started_at": datetime.fromtimestamp(self.started_at, timezone.utc),
            "finished_at": (
                datetime.fromtimestamp(self.finished_at, timezone.utc) if self.finished_at else None
            ),
        }


class DownloadTracker:
    """Thread-safe registry of downloads: active ones and recently finished ones."""

    # How long a finished download stays listed.
    RETAIN_SECONDS = 60.0
    # Upper bound on finished entries kept, whatever their age.
    MAX_FINISHED = 50
    # An active entry with no progress for this long is dropped. The response
    # always records how a download ended, so this only guards against an
    # entry being left behind by a request that never got that far; storage
    # sockets time out long before it (StorageService.STREAM_SOCKET_TIMEOUT).
    STALE_SECONDS = 15 * 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, DownloadProgress] = {}

    def start(
        self,
        backup_id: int,
        job_name: str,
        filename: str,
        download_id: str | None = None,
    ) -> DownloadProgress:
        """Register a download that is connecting to its storage.

        A requested id already in use (the same ticket presented twice) gets
        a fresh one instead, so the second request cannot take over the first
        one's entry.
        """
        with self._lock:
            self._prune_locked()
            if not download_id or download_id in self._items:
                download_id = secrets.token_hex(8)
            item = DownloadProgress(
                id=download_id, backup_id=backup_id, job_name=job_name, filename=filename
            )
            self._items[download_id] = item
            return item

    def streaming(self, item: DownloadProgress, total_bytes: int | None) -> None:
        with self._lock:
            if item.state in ACTIVE_STATES:
                item.state = STREAMING
                item.total_bytes = total_bytes
                item._updated_mono = time.monotonic()

    def progress(self, item: DownloadProgress, bytes_sent: int) -> None:
        # A plain attribute write; the lock only keeps readers consistent.
        with self._lock:
            if item.state in ACTIVE_STATES:
                item.bytes_sent = bytes_sent
                item._updated_mono = time.monotonic()

    def finish(
        self, item: DownloadProgress, state: str, bytes_sent: int | None = None, error: str | None = None
    ) -> None:
        """Record how a download ended. Only the first outcome counts."""
        with self._lock:
            if item.state not in ACTIVE_STATES:
                return
            item.state = state
            if bytes_sent is not None:
                item.bytes_sent = bytes_sent
            item.error = error
            item.finished_at = time.time()
            item._finished_mono = time.monotonic()

    def discard(self, item: DownloadProgress) -> None:
        """Forget a request that turned out not to be a download (a refused ticket)."""
        with self._lock:
            if self._items.get(item.id) is item:
                del self._items[item.id]

    def list(self) -> list[dict]:
        """Active downloads first (oldest first), then finished ones (newest first)."""
        with self._lock:
            self._prune_locked()
            items = list(self._items.values())
            active = sorted((i for i in items if i.state in ACTIVE_STATES), key=lambda i: i.started_at)
            done = sorted(
                (i for i in items if i.state not in ACTIVE_STATES),
                key=lambda i: i.finished_at or 0,
                reverse=True,
            )
            return [i.as_dict() for i in active + done]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def _prune_locked(self) -> None:
        now = time.monotonic()
        for i in list(self._items.values()):
            if i._finished_mono is not None:
                if now - i._finished_mono > self.RETAIN_SECONDS:
                    del self._items[i.id]
            elif now - i._updated_mono > self.STALE_SECONDS:
                del self._items[i.id]
        finished = sorted(
            (i for i in self._items.values() if i._finished_mono is not None),
            key=lambda i: i._finished_mono,
        )
        for i in finished[: max(0, len(finished) - self.MAX_FINISHED)]:
            del self._items[i.id]


download_tracker = DownloadTracker()
