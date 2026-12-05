"""Validation for "restore to new volume" requests.

A restore into new volumes must never overwrite anything: every target name is
checked against Docker's volume-name rule and refused if a volume of that name
already exists. These checks run when the request is made and again in the
restore worker just before the volumes are created.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable, Iterable

# Docker's own rule (RestrictedNamePattern): a letter or digit, then at least
# one more of [A-Za-z0-9_.-]. So the shortest valid name is two characters.
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")
# Docker sets no limit, but the name becomes a directory under the volume root.
VOLUME_NAME_MAX = 255


class RestoreTargetError(ValueError):
    """A restore target the request cannot use. ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def volume_name_problem(name: str) -> str | None:
    """Return why *name* is not a valid Docker volume name, or None if it is."""
    if not isinstance(name, str) or not name:
        return "volume name is empty"
    if len(name) > VOLUME_NAME_MAX:
        return f"volume name is longer than {VOLUME_NAME_MAX} characters"
    if not VOLUME_NAME_RE.match(name):
        return (
            f"'{name}' is not a valid volume name: use at least two characters, "
            "starting with a letter or digit, then letters, digits, '_', '.' or '-'"
        )
    return None


def default_new_name(original: str, when: datetime | None = None) -> str:
    """Suggested name for a restored copy of *original*: ``<original>-restored-<YYYYMMDD>``."""
    stamp = (when or datetime.now(timezone.utc)).strftime("%Y%m%d")
    return f"{original}-restored-{stamp}"


def validate_volume_map(
    volume_map: dict[str, str] | None,
    recorded_volumes: Iterable[str],
    volume_exists: Callable[[str], bool],
) -> dict[str, str]:
    """Check a {volume in the archive: new volume name} mapping and return it.

    *recorded_volumes* is the backup record's volume list. When it is not
    empty, every source must be one of them; when it is empty (a record found
    by an import scan) the sources are only checked for valid names, and the
    worker refuses the restore if the archive does not contain them.

    *volume_exists* is asked about every target. Any existing volume is refused
    (status 409): this path never overwrites.
    """
    if not volume_map:
        raise RestoreTargetError("Choose at least one volume to restore and a new name for it")
    if not isinstance(volume_map, dict):
        raise RestoreTargetError("volume_map must map each volume in the backup to a new name")

    recorded = set(recorded_volumes or [])
    seen_targets: set[str] = set()
    cleaned: dict[str, str] = {}
    for source, target in volume_map.items():
        source = (source or "").strip() if isinstance(source, str) else source
        target = (target or "").strip() if isinstance(target, str) else target
        problem = volume_name_problem(source)
        if problem:
            raise RestoreTargetError(f"Source volume: {problem}")
        if source in cleaned:
            raise RestoreTargetError(f"Volume '{source}' is listed more than once")
        if recorded and source not in recorded:
            raise RestoreTargetError(
                f"Volume '{source}' is not in this backup "
                f"(it contains: {', '.join(sorted(recorded))})"
            )
        problem = volume_name_problem(target)
        if problem:
            raise RestoreTargetError(f"New volume for '{source}': {problem}")
        if target in seen_targets:
            raise RestoreTargetError(f"'{target}' is used as the new name for more than one volume")
        seen_targets.add(target)
        cleaned[source] = target

    for source, target in cleaned.items():
        if volume_exists(target):
            raise RestoreTargetError(
                f"A volume named '{target}' already exists. Restoring to a new volume "
                "never overwrites an existing one: choose another name.",
                status=409,
            )
    return cleaned
