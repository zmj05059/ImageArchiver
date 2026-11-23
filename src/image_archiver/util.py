from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable

from .errors import UnsafePathError


CHUNK_SIZE = 8 * 1024 * 1024


def sha256_file(path: Path, *, cancel_check: Callable[[], None] | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_SIZE), b""):
            if cancel_check is not None:
                cancel_check()
            digest.update(block)
    return digest.hexdigest().upper()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=path.name + ".partial-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def is_ascii_path(path: Path) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def require_ascii_work_path(path: Path) -> None:
    if not is_ascii_path(path):
        raise UnsafePathError(
            f"Legacy Precomp/SREP require an ASCII-only work path; choose --work-dir accordingly: {path}"
        )


def is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def validate_pack_paths(source: Path, output: Path, work_root: Path) -> None:
    source = source.resolve()
    output = output.resolve()
    work_root = work_root.resolve()
    if not source.is_dir():
        raise UnsafePathError(f"Source directory does not exist: {source}")
    if source.parent == source:
        raise UnsafePathError("Choose a named source folder rather than a filesystem root")
    if output == source or is_relative_to(output, source):
        raise UnsafePathError("Output archive must not be inside the source directory.")
    if work_root == source or is_relative_to(work_root, source):
        raise UnsafePathError("Work directory must not be inside the source directory.")
    if output == work_root or is_relative_to(output, work_root):
        raise UnsafePathError("Output archive must not be inside the temporary work directory.")
    require_ascii_work_path(work_root)


@contextmanager
def exclusive_operation_path(path: Path):
    """Non-blocking cross-process exclusion; a crashed process releases the lock."""
    identity = hashlib.sha256(os.path.normcase(str(path.resolve())).encode("utf-8")).hexdigest()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.CreateMutexW(None, False, "Local\\ImageArchiver-" + identity)
        if not handle:
            raise UnsafePathError(f"Cannot acquire operation lock: {ctypes.WinError(ctypes.get_last_error())}")
        acquired = kernel.WaitForSingleObject(handle, 0) in (0, 0x80)
        try:
            if not acquired:
                raise UnsafePathError(f"Another operation is already using this destination/job: {path}")
            yield
        finally:
            if acquired:
                kernel.ReleaseMutex(handle)
            kernel.CloseHandle(handle)
    else:
        import fcntl

        lock_path = Path(tempfile.gettempdir()) / ("ImageArchiver-" + identity + ".lock")
        with lock_path.open("a+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UnsafePathError(f"Another operation is already using this destination/job: {path}") from exc
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def safe_remove_tree(path: Path, allowed_parent: Path) -> None:
    resolved = path.resolve()
    parent = allowed_parent.resolve()
    if resolved == parent or not is_relative_to(resolved, parent):
        raise UnsafePathError(f"Refusing to remove directory outside work root: {resolved}")
    if resolved.exists():
        shutil.rmtree(resolved)


def safe_unlink(path: Path, allowed_parent: Path) -> None:
    resolved = path.resolve()
    parent = allowed_parent.resolve()
    if not is_relative_to(resolved, parent):
        raise UnsafePathError(f"Refusing to remove file outside work root: {resolved}")
    if resolved.exists():
        resolved.unlink()


def copy_file_fsynced(source: Path, destination: Path, *, cancel_check: Callable[[], None] | None = None,
                     exclusive: bool = False) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, destination.open("xb" if exclusive else "wb") as dst:
        while block := src.read(CHUNK_SIZE):
            if cancel_check is not None:
                cancel_check()
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())


def format_bytes(value: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = float(value)
    for unit in units:
        if abs(size) < 1024 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


def tail_text(path: Path, limit: int = 12_000) -> str:
    if not path.exists():
        return ""
    data = path.read_bytes()
    data = data[-limit:]
    for encoding in ("utf-8", "gb18030", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def sanitize_command(args: Iterable[str]) -> list[str]:
    sanitized: list[str] = []
    for raw in args:
        value = str(raw)
        if re.match(r"^[A-Za-z]:[\\/]", value):
            sanitized.append(f"<absolute-path>/{Path(value).name}")
        elif value.startswith("-o") and re.match(r"^[A-Za-z]:[\\/]", value[2:]):
            sanitized.append(f"-o<absolute-path>/{Path(value[2:]).name}")
        else:
            sanitized.append(value)
    return sanitized


def temporary_directory(base: Path | None = None, prefix: str = "imagearchiver-"):
    if base is not None:
        base.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix=prefix, dir=base)
    return tempfile.TemporaryDirectory(prefix=prefix)
