from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path

from .errors import ImageArchiverError


IS_WINDOWS = os.name == "nt"
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_NORMAL = 0x00000080
SETTABLE_ATTRIBUTE_MASK = (
    0x00000001  # READONLY
    | 0x00000002  # HIDDEN
    | 0x00000004  # SYSTEM
    | 0x00000020  # ARCHIVE
    | 0x00000100  # TEMPORARY
    | 0x00001000  # OFFLINE
    | 0x00002000  # NOT_CONTENT_INDEXED
)


def _win_path(path: Path) -> str:
    value = str(path.resolve())
    if value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


if IS_WINDOWS:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class WIN32_FIND_STREAM_DATA(ctypes.Structure):
        _fields_ = [("StreamSize", ctypes.c_longlong), ("cStreamName", wintypes.WCHAR * 296)]

    kernel32.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    kernel32.FindFirstStreamW.restype = wintypes.HANDLE
    kernel32.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.FindNextStreamW.restype = wintypes.BOOL
    kernel32.FindClose.argtypes = [wintypes.HANDLE]
    kernel32.FindClose.restype = wintypes.BOOL
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)]
    kernel32.SetFileTime.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.SetFileAttributesW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    advapi32.SetFileSecurityW.restype = wintypes.BOOL


def is_reparse_point(stat_result: os.stat_result) -> bool:
    return bool(getattr(stat_result, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def enumerate_named_streams(path: Path) -> list[tuple[str, int]]:
    """Return NTFS named data streams as (name, size), excluding the default stream."""
    if not IS_WINDOWS:
        return []
    data = WIN32_FIND_STREAM_DATA()
    invalid = wintypes.HANDLE(-1).value
    handle = kernel32.FindFirstStreamW(_win_path(path), 0, ctypes.byref(data), 0)
    if handle == invalid:
        error = ctypes.get_last_error()
        if error in (2, 38):
            return []
        raise OSError(error, f"FindFirstStreamW failed for {path}")
    result: list[tuple[str, int]] = []
    try:
        while True:
            raw = data.cStreamName
            if raw and raw != "::$DATA" and raw.endswith(":$DATA"):
                result.append((raw[1:-6], int(data.StreamSize)))
            if not kernel32.FindNextStreamW(handle, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error == 38:
                    break
                raise OSError(error, f"FindNextStreamW failed for {path}")
    finally:
        kernel32.FindClose(handle)
    return result


def read_named_stream(path: Path, name: str) -> bytes:
    validate_stream_name(name)
    with open(f"{path}:{name}", "rb") as handle:
        return handle.read()


def write_named_stream(path: Path, name: str, data: bytes) -> None:
    validate_stream_name(name)
    with open(f"{path}:{name}", "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    with open(f"{path}:{name}", "rb") as handle:
        if handle.read(len(data) + 1) != data:
            raise ImageArchiverError("NTFS stream read-back verification failed")


def validate_stream_name(name: str) -> None:
    if (not isinstance(name, str) or not name or name.upper() == "$DATA"
            or any(ord(c) < 32 or c in ':\\/\0' for c in name)):
        raise ImageArchiverError("Unsafe NTFS stream name; refusing main-stream aliases or path delimiters")


def get_dacl_sddl(path: Path) -> str | None:
    if not IS_WINDOWS:
        return None
    SE_FILE_OBJECT = 1
    DACL_SECURITY_INFORMATION = 0x00000004
    descriptor = ctypes.c_void_p()
    code = advapi32.GetNamedSecurityInfoW(
        _win_path(path),
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if code:
        raise OSError(code, f"GetNamedSecurityInfoW failed for {path}")
    text = wintypes.LPWSTR()
    try:
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, DACL_SECURITY_INFORMATION, ctypes.byref(text), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return text.value
    finally:
        if text:
            kernel32.LocalFree(text)
        if descriptor:
            kernel32.LocalFree(descriptor)


def set_dacl_sddl(path: Path, sddl: str) -> None:
    if not IS_WINDOWS or not sddl:
        return
    DACL_SECURITY_INFORMATION = 0x00000004
    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not advapi32.SetFileSecurityW(_win_path(path), DACL_SECURITY_INFORMATION, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.LocalFree(descriptor)


def _filetime_from_ns(value_ns: int) -> FILETIME:
    value = value_ns // 100 + 116_444_736_000_000_000
    return FILETIME(value & 0xFFFFFFFF, value >> 32)


def set_file_times(path: Path, creation_ns: int, access_ns: int, write_ns: int, is_directory: bool) -> None:
    if not IS_WINDOWS:
        os.utime(path, ns=(access_ns, write_ns), follow_symlinks=False)
        return
    FILE_WRITE_ATTRIBUTES = 0x0100
    FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000 if is_directory else 0
    invalid = wintypes.HANDLE(-1).value
    handle = kernel32.CreateFileW(
        _win_path(path), FILE_WRITE_ATTRIBUTES, FILE_SHARE_ALL, None, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None
    )
    if handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    creation = _filetime_from_ns(creation_ns)
    access = _filetime_from_ns(access_ns)
    write = _filetime_from_ns(write_ns)
    try:
        if not kernel32.SetFileTime(handle, ctypes.byref(creation), ctypes.byref(access), ctypes.byref(write)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


def set_file_attributes(path: Path, attributes: int) -> None:
    if not IS_WINDOWS:
        return
    value = attributes & SETTABLE_ATTRIBUTE_MASK
    if value == 0:
        value = FILE_ATTRIBUTE_NORMAL
    if not kernel32.SetFileAttributesW(_win_path(path), value):
        raise ctypes.WinError(ctypes.get_last_error())


def restore_ntfs_metadata(
    path: Path,
    *,
    kind: str,
    creation_ns: int,
    access_ns: int,
    mtime_ns: int,
    attributes: int,
    dacl_sddl: str | None,
    restore_acl: bool,
) -> list[str]:
    warnings: list[str] = []
    try:
        set_file_times(path, creation_ns, access_ns, mtime_ns, kind == "dir")
    except OSError as exc:
        warnings.append(f"time metadata: {path}: {exc}")
    if restore_acl and dacl_sddl:
        try:
            set_dacl_sddl(path, dacl_sddl)
        except OSError as exc:
            warnings.append(f"DACL metadata: {path}: {exc}")
    try:
        set_file_attributes(path, attributes)
    except OSError as exc:
        warnings.append(f"file attributes: {path}: {exc}")
    return warnings
