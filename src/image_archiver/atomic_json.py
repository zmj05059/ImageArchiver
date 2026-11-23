"""Bounded readers that allow an atomic publisher to replace its JSON file."""
from __future__ import annotations

import ctypes
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def open_shared_binary(path: Path):
    """Retain one snapshot handle, allowing Windows rename/delete sharing.

    Normal CRT opens omit FILE_SHARE_DELETE on Windows. A status publisher's
    File.Replace can then fail just because another GUI is reading the file.
    Sharing deletion keeps the old complete file available through this handle
    while the pathname atomically changes to the next complete snapshot.
    """
    if os.name != 'nt':
        with Path(path).open('rb') as stream:
            yield stream
        return
    import msvcrt
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                               wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handle = api.CreateFileW(str(Path(path).absolute()), 0x80000000, 0x7,
                             None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise
    try:
        stream = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


def read_shared_bytes(path: Path, byte_count: int) -> bytes:
    if type(byte_count) is not int or not 0 <= byte_count <= 16 * 1024 * 1024:
        raise ValueError('Invalid bounded JSON read size')
    with open_shared_binary(path) as stream:
        return stream.read(byte_count)


def _replace_snapshot(staged: Path, target: Path) -> None:
    if os.name != 'nt':
        os.replace(staged, target)
        return
    if not target.exists():
        # The caller holds the broker's start mutex. Refuse an unexpected
        # competing creation instead of replacing a file we did not observe.
        os.rename(staged, target)
        return
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                wintypes.LPCWSTR, wintypes.DWORD,
                                ctypes.c_void_p, ctypes.c_void_p]
    api.ReplaceFileW.restype = wintypes.BOOL
    if not api.ReplaceFileW(str(target), str(staged), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def write_shared_json(path: Path, value: dict, *, max_bytes: int = 4096) -> None:
    """Publish broker JSON beside shared readers; retain failed staged bytes.

    Used only for sensor coordination, not archive metadata. ReplaceFileW is
    required here: MoveFileEx (os.replace) can reject a target with open readers
    even when they share deletion. Never delete the target as a fallback.
    """
    raw = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')
    if len(raw) > max_bytes:
        raise ValueError('Sensor JSON exceeds size limit')
    path = Path(path).absolute()
    staged = path.with_name(path.name + '.pending-' + uuid.uuid4().hex)
    with staged.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    for attempt in range(3):
        try:
            _replace_snapshot(staged, path)
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (32, 33) or attempt == 2:
                raise
            time.sleep(.02)
