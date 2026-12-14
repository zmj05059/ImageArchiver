"""Per-window settings, with conflict-aware sharing of non-task preferences.

New windows deliberately do not restore task paths from the legacy shared file.
Those old fields are left on disk, but newly entered paths are written only to
the current window's session. Session files are retained when a window closes.
This module does not create task work directories or alter process environment.
"""

from __future__ import annotations

import copy
import json
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import ImageArchiverError
from .util import atomic_write_json, exclusive_operation_path


TASK_SETTING_KEYS = frozenset({
    "source", "output", "work", "archive", "restore_dest", "operation_work",
    "bench_source", "bench_output", "bench_work", "cache_extra",
})

# Opt in explicitly: a future task-path setting must not become shared merely
# because it has not yet been added to TASK_SETTING_KEYS.
SHARED_PREFERENCE_KEYS = frozenset({
    "theme", "preset", "resource_mode", "ntfs_policy", "cpu_threads",
    "memory_mb", "dictionary_mb", "level", "srep_accel", "volume_size",
    "chunk_size", "archive_mode", "similarity_order", "block_workers",
    "metadata_policy", "restore_metadata_policy", "media_policy",
    "monitor_enabled", "zone", "full_verify", "keep_work", "solid",
    "precomp_intense", "restore_ads", "restore_acl", "footer_view_mode",
})

_MAX_SETTINGS_BYTES = 1024 * 1024
_MISSING = object()


@dataclass(frozen=True)
class GuiSessionSaveResult:
    session_path: Path
    shared_updated: tuple[str, ...] = ()
    shared_conflicts: tuple[str, ...] = ()
    shared_error: str | None = None


def _settings_copy(values: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(values)
    if any(not isinstance(key, str) for key in result):
        raise ValueError("Settings keys must be strings")
    serialized = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"
    if len(serialized.encode("utf-8")) > _MAX_SETTINGS_BYTES:
        raise ValueError("Settings exceed the size limit")
    return copy.deepcopy(result)


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            data = handle.read(_MAX_SETTINGS_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(data) > _MAX_SETTINGS_BYTES:
        raise ValueError("Shared settings exceed the size limit")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Shared settings must contain an object")
    return _settings_copy(value)


class GuiSession:
    """Own one window's paths and merge only its changed shared preferences.

    ``initial`` may supply an already-read shared snapshot, including an empty
    one. It never restores task paths. ``save`` writes the independent session
    first. Shared-lock contention, invalid shared JSON and preference conflicts
    leave that session intact and are returned to the caller without blocking.

    Each preference starts with the launch snapshot as its CAS baseline. Only
    a successful save (or another writer reaching the same value) advances that
    preference's baseline, so this window can edit it repeatedly without an
    older window overwriting somebody else's newer choice on close.
    """

    def __init__(self, shared_settings_path: Path, initial: Mapping[str, Any] | None = None) -> None:
        self.shared_settings_path = Path(shared_settings_path).absolute()
        if initial is None:
            try:
                snapshot = _read_settings(self.shared_settings_path)
            except (OSError, ValueError):
                snapshot = {}
        else:
            snapshot = _settings_copy(initial)
        self._expected = {
            key: copy.deepcopy(value) for key, value in snapshot.items()
            if key in SHARED_PREFERENCE_KEYS
        }
        self._initial = copy.deepcopy(self._expected)
        self._initial.update({key: "" for key in TASK_SETTING_KEYS})
        self.session_id = uuid.uuid4().hex
        self.session_root = self.shared_settings_path.parent / "GuiSessions" / self.session_id
        # Never reuse an existing window's directory, even after a UUID collision.
        self.session_root.mkdir(parents=True, exist_ok=False)
        self.settings_path = self.session_root / "settings.json"
        self._save_lock = threading.RLock()
        atomic_write_json(self.settings_path, self._initial)

    @property
    def initial_settings(self) -> dict[str, Any]:
        return copy.deepcopy(self._initial)

    def save(self, values: Mapping[str, Any]) -> GuiSessionSaveResult:
        local = _settings_copy(values)
        with self._save_lock:
            atomic_write_json(self.settings_path, local)
            changed: list[str] = []
            conflicts: list[str] = []
            accepted: dict[str, Any] = {}
            try:
                with exclusive_operation_path(self.shared_settings_path):
                    current = _read_settings(self.shared_settings_path)
                    for key in sorted(SHARED_PREFERENCE_KEYS.intersection(local)):
                        desired = local[key]
                        expected = self._expected.get(key, _MISSING)
                        if desired == expected:
                            continue  # Closing an unchanged window cannot revert another one.
                        existing = current.get(key, _MISSING)
                        if existing != expected and existing != desired:
                            conflicts.append(key)
                            continue
                        accepted[key] = copy.deepcopy(desired)
                        if existing != desired:
                            current[key] = copy.deepcopy(desired)
                            changed.append(key)
                    if changed:
                        # Preserve unknown/legacy fields without publishing new task paths.
                        _settings_copy(current)
                        atomic_write_json(self.shared_settings_path, current)
                    self._expected.update(accepted)
            except (OSError, ValueError, ImageArchiverError) as exc:
                return GuiSessionSaveResult(
                    self.settings_path, shared_conflicts=tuple(conflicts),
                    shared_error=str(exc),
                )
            return GuiSessionSaveResult(
                self.settings_path, tuple(changed), tuple(conflicts),
            )
