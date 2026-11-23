"""User-requested elevation of one already prepared private Core Temp host.

This module never launches anything on import. Call the launcher only from the
explicit permission-button worker, after validating the private sensor bundle.
It neither elevates the GUI nor accepts a command line, and never kills a host.

Windows API contracts:
https://learn.microsoft.com/en-us/windows/win32/api/shellapi/nf-shellapi-shellexecuteexw
https://learn.microsoft.com/en-us/windows/win32/api/shellapi/ns-shellapi-shellexecuteinfow
https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getexitcodeprocess
"""
from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from pathlib import Path


_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_NOASYNC = 0x00000100
_SEE_MASK_FLAG_NO_UI = 0x00000400
_COINIT_APARTMENTTHREADED = 0x2
_COINIT_DISABLE_OLE1DDE = 0x4
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_WAIT_FAILED = 0xFFFFFFFF
_ERROR_CANCELLED = 1223
_ERROR_INVALID_HANDLE = 6


class _IconOrMonitor(ctypes.Union):
    _fields_ = [("hIcon", wintypes.HANDLE), ("hMonitor", wintypes.HANDLE)]


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("iconOrMonitor", _IconOrMonitor),
        ("hProcess", wintypes.HANDLE),
    ]


def _windows_error(code: int, message: str) -> OSError:
    error = OSError(code, f"{message} (Windows error {code})")
    error.winerror = code
    return error


class ElevationCancelled(OSError):
    """The user cancelled Windows' consent or credential dialog."""

    def __init__(self) -> None:
        super().__init__(_ERROR_CANCELLED, "CPU sensor permission request cancelled")
        self.winerror = _ERROR_CANCELLED


class _WindowsApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("CPU sensor elevation is available only on Windows")
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        ole = ctypes.WinDLL("ole32", use_last_error=True)

        self.ShellExecuteExW = shell.ShellExecuteExW
        self.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
        self.ShellExecuteExW.restype = wintypes.BOOL
        self.GetProcessId = kernel.GetProcessId
        self.GetProcessId.argtypes = [wintypes.HANDLE]
        self.GetProcessId.restype = wintypes.DWORD
        self.WaitForSingleObject = kernel.WaitForSingleObject
        self.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.WaitForSingleObject.restype = wintypes.DWORD
        self.GetExitCodeProcess = kernel.GetExitCodeProcess
        self.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.GetExitCodeProcess.restype = wintypes.BOOL
        self.CloseHandle = kernel.CloseHandle
        self.CloseHandle.argtypes = [wintypes.HANDLE]
        self.CloseHandle.restype = wintypes.BOOL
        self.CoInitializeEx = ole.CoInitializeEx
        self.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self.CoInitializeEx.restype = wintypes.LONG
        self.CoUninitialize = ole.CoUninitialize
        self.CoUninitialize.argtypes = []
        self.CoUninitialize.restype = None
        self.get_last_error = ctypes.get_last_error


def _native_api():
    return _WindowsApi()


class _ElevatedSensorProcess:
    """Observe only the retained launch handle; a recycled PID is never opened."""

    def __init__(self, api, handle: int, pid: int) -> None:
        self.pid = pid
        self._api = api
        self._handle = handle
        self._lock = threading.Lock()
        self._returncode: int | None = None
        self._poll_error: tuple[int, str] | None = None

    def _close_handle(self) -> None:
        handle, self._handle = self._handle, None
        if handle and not self._api.CloseHandle(handle):
            raise _windows_error(self._api.get_last_error() or _ERROR_INVALID_HANDLE,
                                 "Unable to close sensor process handle")

    def poll(self) -> int | None:
        with self._lock:
            if self._poll_error is not None:
                code, message = self._poll_error
                error = OSError(code, message)
                error.winerror = code
                raise error
            if self._handle is None:
                return self._returncode
            try:
                wait = self._api.WaitForSingleObject(self._handle, 0)
                if wait == _WAIT_TIMEOUT:
                    return None
                if wait != _WAIT_OBJECT_0:
                    code = self._api.get_last_error() if wait == _WAIT_FAILED else _ERROR_INVALID_HANDLE
                    raise _windows_error(code or _ERROR_INVALID_HANDLE,
                                         "Unable to query sensor process lifetime")
                code = wintypes.DWORD()
                if not self._api.GetExitCodeProcess(self._handle, ctypes.byref(code)):
                    raise _windows_error(self._api.get_last_error() or _ERROR_INVALID_HANDLE,
                                         "Unable to read sensor process exit code")
                # The handle is signalled: even exit code 259 means it exited.
                self._returncode = int(code.value)
                self._close_handle()
                return self._returncode
            except BaseException as exc:
                # Never retain/re-raise an exception object: each monitoring
                # poll would extend its traceback and retain worker frames.
                self._poll_error = (getattr(exc, "winerror", None) or _ERROR_INVALID_HANDLE,
                                    str(getattr(exc, "strerror", None) or exc))
                try:
                    self._close_handle()
                except OSError:
                    pass  # Preserve the original query error; never reopen a PID.
                raise

    def __del__(self) -> None:
        try:
            with self._lock:
                self._close_handle()
        except Exception:
            pass  # Destruction relinquishes observation, never terminates the host.


def launch_elevated_sensor(executable: Path, *, show_window: bool = True,
                           owner_hwnd: int | None = None) -> _ElevatedSensorProcess:
    """Request UAC once for the prepared host, on the caller's button worker.

    Bundle integrity and session ownership are the caller's responsibility.
    Cancellation raises ElevationCancelled; every other error fails closed with
    no retry. A successful return means launched, not that sensor data is ready.
    The caller must keep the returned observer for the lifetime of its session.
    """
    executable = Path(executable)
    if not executable.is_absolute() or executable.name.casefold() != "core temp64.exe":
        raise ValueError("An absolute private Core Temp64.exe path is required")
    if "\0" in str(executable) or not executable.is_file():
        raise ValueError("The private Core Temp64.exe must be an existing file")
    if owner_hwnd is not None and (isinstance(owner_hwnd, bool) or
            not isinstance(owner_hwnd, int) or
            not 0 <= owner_hwnd < (1 << (8 * ctypes.sizeof(wintypes.HWND)))):
        raise ValueError("Invalid owner window handle")

    api = _native_api()
    info = _ShellExecuteInfo()
    initialized = False
    try:
        # Shell extensions can require STA. NOASYNC completes shell work before
        # this short-lived worker balances COM; it does not wait for host exit.
        hr = int(api.CoInitializeEx(None, _COINIT_APARTMENTTHREADED | _COINIT_DISABLE_OLE1DDE))
        if hr & 0x80000000:
            raise _windows_error(hr & 0xFFFFFFFF, "Unable to initialize sensor launch thread")
        initialized = True  # S_FALSE also requires one matching CoUninitialize.
        info.cbSize = ctypes.sizeof(info)
        # FLAG_NO_UI suppresses shell error dialogs, never the UAC security prompt.
        info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_NOASYNC | _SEE_MASK_FLAG_NO_UI
        info.hwnd = owner_hwnd
        info.lpVerb = "runas"
        info.lpFile = str(executable)
        info.lpParameters = None
        info.lpDirectory = str(executable.parent)
        info.nShow = 1 if show_window else 0
        if not api.ShellExecuteExW(ctypes.byref(info)):
            error = api.get_last_error()  # Save before any cleanup changes it.
            if error == _ERROR_CANCELLED:
                raise ElevationCancelled()
            raise _windows_error(error or 31, "Unable to launch the CPU sensor")
        if not info.hProcess:
            raise _windows_error(_ERROR_INVALID_HANDLE, "Sensor launch returned no process handle")
        pid = int(api.GetProcessId(info.hProcess))
        if not pid:
            raise _windows_error(api.get_last_error() or _ERROR_INVALID_HANDLE,
                                 "Unable to identify the launched sensor")
        process = _ElevatedSensorProcess(api, info.hProcess, pid)
        info.hProcess = None  # Transfer ownership only after observer construction.
        return process
    finally:
        try:
            if info.hProcess:
                api.CloseHandle(info.hProcess)
        finally:
            if initialized:
                api.CoUninitialize()
