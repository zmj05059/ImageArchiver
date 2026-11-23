"""Cooperative, per-user cross-process claims for archive operations.

The registry lock only protects admission. Each admitted operation keeps an OS
byte-range lock on its own record; process death releases that lock. Old records
are deliberately retained and are never reclaimed using a PID or a timeout.
This coordinates current clients, not arbitrary programs or older releases.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import UnsafePathError


MAX_RECORDS = 4096
MAX_RECORD_BYTES = 1024 * 1024
MAX_CLAIMS = 128
MAX_PATH_COMPONENTS = 256
MAX_ACTIVE_RECORD_BYTES = 16 * 1024 * 1024
_LOCAL_GUARD = threading.Lock()
_RECORD_NAME = re.compile(r"lease-[0-9a-f]{32}\.json\Z")


def user_coordination_root() -> Path:
    """Return the real user's coordination root, without creating anything.

    LOCALAPPDATA/TEMP/HOME overrides used by isolated GUI launches must never
    partition coordination between two processes belonging to the same user.
    """
    if os.name != "nt":
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/share/ImageArchiver/Coordination-v1"
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("data1", wintypes.DWORD), ("data2", wintypes.WORD),
                    ("data3", wintypes.WORD), ("data4", ctypes.c_ubyte * 8)]

    folder_id = GUID.from_buffer_copy(uuid.UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091").bytes_le)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    shell.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                                         wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    shell.SHGetKnownFolderPath.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    pointer = ctypes.c_void_p()
    result = shell.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(pointer))
    if result != 0 or not pointer.value:
        raise UnsafePathError("Cannot locate the real user's operation coordination directory")
    try:
        return Path(ctypes.wstring_at(pointer)) / "ImageArchiver/Coordination-v1"
    finally:
        ole.CoTaskMemFree(pointer)


def _normal_parts(path: Path) -> tuple[str, ...]:
    return tuple(os.path.normcase(part) for part in path.parts)


def _checked_path(value: Path) -> tuple[Path, list[dict]]:
    """Check existing ancestors before resolving; retain physical anchors.

    Resolving first would hide junctions/symlinks. File IDs additionally expose
    supported drive aliases/hardlinks even when their spelled paths differ.
    Missing suffixes use their existing parent as their physical anchor.
    """
    lexical = Path(value)
    if len(lexical.parts) > MAX_PATH_COMPONENTS or len(str(lexical)) > 32767:
        raise UnsafePathError("Path identity exceeds the bounded coordination envelope")
    if os.name == "nt":
        # Windows abspath can silently strip trailing dots/spaces, including on
        # nonexistent components. Reject those spellings BEFORE normalizing.
        for part in lexical.parts:
            if part == lexical.anchor or part in {".", ".."}:
                continue
            if (part.endswith((" ", ".")) or ":" in part
                    or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])", part.split(".")[0])):
                raise UnsafePathError(f"Ambiguous Windows path spelling: {lexical}")
    raw = Path(os.path.abspath(os.fspath(lexical)))
    for item in (*reversed(raw.parents), raw):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UnsafePathError(f"Cannot establish path identity: {item}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise UnsafePathError(f"Reparse/symlink paths cannot be coordinated safely: {item}")
        if item != raw and not stat.S_ISDIR(info.st_mode):
            raise UnsafePathError(f"A path ancestor is not a directory: {item}")
    canonical = raw.resolve(strict=False)
    anchors = []
    for item in (canonical, *canonical.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UnsafePathError(f"Cannot establish path identity: {item}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise UnsafePathError(f"Path changed into a reparse point: {item}")
        if not info.st_ino:
            raise UnsafePathError(f"Filesystem does not expose a stable path identity: {item}")
        anchors.append({"id": [int(info.st_dev), int(info.st_ino)],
                        "suffix": list(_normal_parts(canonical.relative_to(item)))})
    if not anchors:
        raise UnsafePathError(f"No existing ancestor identifies this path: {raw}")
    return canonical, anchors


@dataclass(frozen=True)
class PathClaim:
    path: Path
    mode: str
    scope: str = "tree"
    role: str = "data"

    def record(self) -> dict:
        if self.mode not in {"read", "write", "pool"} or self.scope not in {"tree", "family"}:
            raise UnsafePathError("Invalid operation path claim")
        path, anchors = _checked_path(self.path)
        return {"path": str(path), "parts": list(_normal_parts(path)), "anchors": anchors,
                "mode": self.mode, "scope": self.scope, "role": self.role}


def _prefix(left, right) -> bool:
    return len(left) <= len(right) and list(right[:len(left)]) == list(left)


def _regions_overlap(left, ls, right, rs) -> bool:
    if _prefix(left, right) or _prefix(right, left):
        return True
    # A legacy delivery family reserves x.7z and x.7z.* siblings (sidecars,
    # volumes, immutable generations and publication partials), not x.7z2.
    if ls == "family" and left:
        if len(right) >= len(left) and list(left[:-1]) == list(right[:len(left)-1]):
            if right[len(left)-1].startswith(left[-1] + "."):
                return True
    if rs == "family" and right:
        return _regions_overlap(right, rs, left, "tree")
    return False


def _overlap(a: dict, b: dict) -> bool:
    if _regions_overlap(a["parts"], a["scope"], b["parts"], b["scope"]):
        return True
    # Include all physical anchors so e.g. a SUBST drive and its real path,
    # or hardlinked existing files, cannot silently create independent leases.
    for left in a["anchors"]:
        for right in b["anchors"]:
            if left["id"] == right["id"] and _regions_overlap(
                    left["suffix"], a["scope"], right["suffix"], b["scope"]):
                return True
    return False


def _conflict(a: dict, b: dict) -> bool:
    if a["mode"] == "pool" or b["mode"] == "pool":
        pool, owned = (a, b) if a["mode"] == "pool" else (b, a)
        if owned["mode"] == "write" and owned["role"] in {"cache", "job"}:
            pairs = [(pool["parts"], owned["parts"])]
            pairs.extend((left["suffix"], right["suffix"]) for left in pool["anchors"]
                         for right in owned["anchors"] if left["id"] == right["id"])
            if any(len(parent) < len(child) and _prefix(parent, child) for parent, child in pairs):
                return False  # Share the pool, never another task's exact/subordinate scratch.
    return not (a["mode"] == b["mode"] and a["mode"] in {"read", "pool"}) and _overlap(a, b)


def _lock(handle) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        import errno
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return False
        raise UnsafePathError(f"Cannot query an operation lease lock: {exc}") from exc


def _unlock(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _open_record(path: Path, *, new: bool = False):
    _checked_path(path)
    handle = path.open("x+b" if new else "r+b", buffering=0)
    try:
        actual, current = os.fstat(handle.fileno()), path.lstat()
        if (not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino) !=
                (current.st_dev, current.st_ino) or
                getattr(current, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(current.st_mode)):
            raise UnsafePathError("Operation registry file identity changed while opening")
        return handle
    except BaseException:
        handle.close()
        raise


@contextmanager
def _registry_guard(root: Path):
    with _LOCAL_GUARD:
        _checked_path(root)
        root.mkdir(parents=True, exist_ok=True)
        _checked_path(root)
        guard = root / "registry.lock"
        try:
            handle = _open_record(guard, new=True)
            handle.write(b"0")
        except FileExistsError:
            handle = _open_record(guard)
        with handle:
            deadline = time.monotonic() + 10
            while not _lock(handle):
                if time.monotonic() >= deadline:
                    raise UnsafePathError("Operation admission is busy; no task was started")
                time.sleep(0.02)
            try:
                yield
            finally:
                _unlock(handle)


def _validate_saved(value) -> list[dict]:
    if not isinstance(value, dict) or value.get("version") != 1:
        raise UnsafePathError("An active operation has an unreadable lease")
    claims = value.get("claims")
    if not isinstance(claims, list) or not 0 < len(claims) <= MAX_CLAIMS:
        raise UnsafePathError("An active operation has invalid path claims")
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"path", "parts", "anchors", "mode", "scope", "role"}:
            raise UnsafePathError("An active operation has invalid path claims")
        if (claim["mode"] not in {"read", "write", "pool"} or claim["scope"] not in {"tree", "family"}
                or not isinstance(claim["path"], str) or not isinstance(claim["role"], str)
                or len(claim["path"]) > 32767
                or not isinstance(claim["parts"], list) or not 0 < len(claim["parts"]) <= MAX_PATH_COMPONENTS
                or not all(isinstance(p, str) and len(p) <= 32767 for p in claim["parts"])
                or not isinstance(claim["anchors"], list) or not 0 < len(claim["anchors"]) <= MAX_PATH_COMPONENTS):
            raise UnsafePathError("An active operation has invalid path claims")
        for anchor in claim["anchors"]:
            if (not isinstance(anchor, dict) or set(anchor) != {"id", "suffix"}
                    or not isinstance(anchor["id"], list) or len(anchor["id"]) != 2
                    or not all(type(v) is int for v in anchor["id"]) or not anchor["id"][1]
                    or not isinstance(anchor["suffix"], list)
                    or len(anchor["suffix"]) > MAX_PATH_COMPONENTS
                    or not all(isinstance(v, str) and len(v) <= 32767 for v in anchor["suffix"])):
                raise UnsafePathError("An active operation has invalid physical path identities")
    return claims


class OperationLease:
    def __init__(self, claims, *, registry: Path | None = None):
        self.claims = list(claims)
        self.id = uuid.uuid4().hex
        self.root = registry if registry is not None else user_coordination_root() / "operation-leases"
        self.handle = None
        self.path = self.root / f"lease-{self.id}.json"

    def _checked_claim_records(self, claims) -> list[dict]:
        if not 0 < len(claims) <= MAX_CLAIMS:
            raise UnsafePathError("Operation has too many or no path claims")
        records = [claim.record() for claim in claims]
        registry = PathClaim(self.root, "write", role="coordination").record()
        for record in records:
            # Admission itself writes this tree. It must never be part of a
            # source, delivery, restore target or cache pool. Use physical
            # anchors too, so a second drive spelling cannot bypass the guard.
            if _overlap(record, registry):
                raise UnsafePathError(f"This operation's input/output/cache intersects its coordination registry: {record['path']} / {registry['path']}")
        return records

    def _admit(self, claims) -> None:
        records = self._checked_claim_records(claims)
        for index, left in enumerate(records):
            for right in records[index+1:]:
                # A cache pool contains our own scoped scratch/job, but must not
                # overlap our source/archive or delivery/restore destination.
                if left["mode"] == "pool" or right["mode"] == "pool":
                    pool, other = (left, right) if left["mode"] == "pool" else (right, left)
                    if other["mode"] == "pool" or (other["mode"] == "write" and other["role"] in {"cache", "job"}):
                        continue
                if _conflict(left, right):
                    raise UnsafePathError(f"This operation's input/output/cache paths overlap: {left['path']} / {right['path']}")
        count = 0
        active_bytes = 0
        for path in self.root.iterdir():
            if path.name == "registry.lock":
                continue
            count += 1
            if count > MAX_RECORDS:
                raise UnsafePathError("Operation lease inventory exceeds the bounded scan; evidence was preserved")
            if not _RECORD_NAME.fullmatch(path.name):
                raise UnsafePathError(f"Unrecognized operation registry entry: {path.name}")
            if path == self.path:
                continue
            with _open_record(path) as handle:
                if _lock(handle):
                    _unlock(handle)  # Closed/crashed lease: keep evidence, ignore its old claims.
                    continue
                handle.seek(1)
                raw = handle.read(MAX_RECORD_BYTES + 1)
                active_bytes += len(raw)
                if len(raw) > MAX_RECORD_BYTES:
                    raise UnsafePathError("Active operation lease exceeds the bounded read")
                if active_bytes > MAX_ACTIVE_RECORD_BYTES:
                    raise UnsafePathError("Active operation leases exceed the bounded total read")
                try:
                    other = _validate_saved(json.loads(raw))
                except (ValueError, UnicodeError, TypeError) as exc:
                    raise UnsafePathError("An active operation lease cannot be read safely") from exc
                for proposed in records:
                    for held in other:
                        if _conflict(proposed, held):
                            raise UnsafePathError(f"Another window/task is using an overlapping path: {proposed['path']} / {held['path']}")
        raw = json.dumps({"version": 1, "lease_id": self.id, "claims": records}, ensure_ascii=True).encode("utf-8")
        if len(raw) > MAX_RECORD_BYTES:
            raise UnsafePathError("Operation lease exceeds the bounded record size")
        if self.handle is None:
            self.handle = _open_record(self.path, new=True)
            self.handle.write(b"0")
            if not _lock(self.handle):
                self.handle.close()
                self.handle = None
                raise UnsafePathError("Cannot hold the newly created operation lease")
        self.handle.seek(1)
        self.handle.write(raw)
        self.handle.truncate()
        os.fsync(self.handle.fileno())

    def __enter__(self):
        try:
            # Check before even creating the registry directory or lock file.
            # _admit repeats it under the guard using fresh path identities.
            self._checked_claim_records(self.claims)
            with _registry_guard(self.root):
                self._admit(self.claims)
            return self
        except BaseException:
            self.close()
            raise

    def add_claims(self, claims) -> None:
        if self.handle is None:
            raise UnsafePathError("Operation lease is not held")
        updated = [*self.claims, *claims]
        self._checked_claim_records(updated)
        with _registry_guard(self.root):
            self._admit(updated)
        self.claims = updated

    def close(self):
        if self.handle is not None:
            self.handle.close()  # The OS releases ownership; the record remains.
            self.handle = None

    def __exit__(self, *args):
        self.close()
