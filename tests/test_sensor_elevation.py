"""Fake-native coverage only: never load a Windows DLL or request real UAC."""
from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from pathlib import Path

import pytest

from image_archiver import sensor_elevation as elevation


class FakeApi:
    def __init__(self):
        self.calls = []
        self.handle = 0x123456789 if ctypes.sizeof(ctypes.c_void_p) == 8 else 12345
        self.pid = 123
        self.error = 5
        self.hr = 0
        self.launch_ok = True
        self.wait = elevation._WAIT_TIMEOUT
        self.exit_code = 0
        self.exit_ok = True
        self.close_ok = True
        self.info = None

    def CoInitializeEx(self, reserved, flags):
        self.calls.append(("initialize", reserved, flags))
        return self.hr

    def CoUninitialize(self):
        self.calls.append(("uninitialize",))

    def ShellExecuteExW(self, pointer):
        self.calls.append(("launch",))
        info = pointer._obj
        self.info = {name: getattr(info, name) for name in (
            "cbSize", "fMask", "hwnd", "lpVerb", "lpFile", "lpParameters",
            "lpDirectory", "nShow", "hInstApp", "lpIDList", "lpClass", "hkeyClass", "dwHotKey")}
        info.hProcess = self.handle
        return self.launch_ok

    def GetProcessId(self, handle):
        self.calls.append(("pid", handle))
        return self.pid

    def get_last_error(self):
        return self.error

    def WaitForSingleObject(self, handle, timeout):
        self.calls.append(("wait", handle, timeout))
        return self.wait

    def GetExitCodeProcess(self, handle, pointer):
        self.calls.append(("exit_code", handle))
        pointer._obj.value = self.exit_code
        return self.exit_ok

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return self.close_ok


@pytest.fixture(autouse=True)
def no_real_native_calls(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Real Windows API loading is forbidden in this test module")
    monkeypatch.setattr(ctypes, "WinDLL", forbidden, raising=False)


@pytest.fixture
def launch(tmp_path, monkeypatch):
    path = tmp_path / "private session with spaces" / "Core Temp64.exe"
    path.parent.mkdir()
    path.write_bytes(b"synthetic fixture, never executable")
    api = FakeApi()
    monkeypatch.setattr(elevation, "_native_api", lambda: api)
    return path, api


@pytest.mark.parametrize("show_window,expected", [(True, 1), (False, 0)])
def test_request_uses_only_fixed_executable_and_retained_handle(launch, show_window, expected):
    path, api = launch
    process = elevation.launch_elevated_sensor(path, show_window=show_window, owner_hwnd=456)
    assert api.info == {
        "cbSize": ctypes.sizeof(elevation._ShellExecuteInfo), "fMask": 0x540,
        "hwnd": 456, "lpVerb": "runas", "lpFile": str(path), "lpParameters": None,
        "lpDirectory": str(path.parent), "nShow": expected, "hInstApp": None,
        "lpIDList": None, "lpClass": None, "hkeyClass": None, "dwHotKey": 0,
    }
    assert api.calls == [("initialize", None, 6), ("launch",), ("pid", api.handle), ("uninitialize",)]
    assert process.pid == 123
    assert process.poll() is None
    assert api.calls[-1] == ("wait", api.handle, 0)
    assert not any(call[0] == "exit_code" for call in api.calls)
    assert not hasattr(process, "kill") and not hasattr(process, "terminate")
    process.__del__()
    assert api.calls[-1] == ("close", api.handle)


def test_structure_uses_native_pointer_width():
    if ctypes.sizeof(wintypes.DWORD) != 4:
        pytest.skip("Windows ABI structure size applies only to 32-bit DWORD platforms")
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    assert ctypes.sizeof(wintypes.HANDLE) == pointer_size
    assert ctypes.sizeof(elevation._ShellExecuteInfo) == (112 if pointer_size == 8 else 60)
    assert elevation._ShellExecuteInfo.hProcess.offset == (104 if pointer_size == 8 else 56)


@pytest.mark.parametrize("path", [Path("Core Temp64.exe"), Path("relative/Core Temp64.exe")])
def test_relative_paths_rejected_before_native_loading(launch, path):
    _, api = launch
    with pytest.raises(ValueError, match="absolute"):
        elevation.launch_elevated_sensor(path)
    assert api.calls == []


def test_other_executable_and_missing_file_rejected_before_native_loading(launch):
    path, api = launch
    wrong = path.with_name("other.exe")
    wrong.write_bytes(b"synthetic")
    for target in (wrong, path.parent / "absent" / "Core Temp64.exe"):
        with pytest.raises(ValueError):
            elevation.launch_elevated_sensor(target)
    assert api.calls == []


@pytest.mark.parametrize("owner", [-1, True, "123", 1 << (ctypes.sizeof(wintypes.HWND) * 8)])
def test_invalid_owner_window_rejected_before_native_loading(launch, owner):
    path, api = launch
    with pytest.raises(ValueError, match="window handle"):
        elevation.launch_elevated_sensor(path, owner_hwnd=owner)
    assert api.calls == []


@pytest.mark.parametrize("hr", [0, 1])
def test_com_success_including_s_false_is_balanced(launch, hr):
    path, api = launch
    api.hr = hr
    process = elevation.launch_elevated_sensor(path)
    assert api.info["hwnd"] is None
    assert api.calls.count(("uninitialize",)) == 1
    process.__del__()


@pytest.mark.parametrize("hr", [0x80010106, -2147417850])
def test_incompatible_com_apartment_never_launches_or_uninitializes(launch, hr):
    path, api = launch
    api.hr = hr
    with pytest.raises(OSError) as error:
        elevation.launch_elevated_sensor(path)
    assert error.value.winerror == 0x80010106
    assert api.calls == [("initialize", None, 6)]


@pytest.mark.parametrize("error_code,exception", [(1223, elevation.ElevationCancelled), (5, OSError)])
def test_failed_uac_request_closes_any_returned_handle_without_retry(launch, error_code, exception):
    path, api = launch
    api.launch_ok = False
    api.error = error_code
    with pytest.raises(exception) as error:
        elevation.launch_elevated_sensor(path)
    assert error.value.winerror == error_code
    assert api.calls == [("initialize", None, 6), ("launch",), ("close", api.handle), ("uninitialize",)]


def test_success_with_null_handle_is_not_accepted_or_retried(launch):
    path, api = launch
    api.handle = None
    with pytest.raises(OSError) as error:
        elevation.launch_elevated_sensor(path)
    assert error.value.winerror == 6
    assert api.calls == [("initialize", None, 6), ("launch",), ("uninitialize",)]


def test_pid_query_failure_closes_handle(launch):
    path, api = launch
    api.pid = 0
    with pytest.raises(OSError, match="identify"):
        elevation.launch_elevated_sensor(path)
    assert api.calls[-2:] == [("close", api.handle), ("uninitialize",)]


@pytest.mark.parametrize("exit_code", [0, 7, 259])
def test_signalled_handle_returns_actual_exit_code_and_closes_once(launch, exit_code):
    path, api = launch
    process = elevation.launch_elevated_sensor(path)
    api.wait = elevation._WAIT_OBJECT_0
    api.exit_code = exit_code
    assert process.poll() == exit_code
    calls = list(api.calls)
    assert process.poll() == exit_code
    process.__del__()
    assert api.calls == calls
    assert calls[-3:] == [("wait", api.handle, 0), ("exit_code", api.handle), ("close", api.handle)]


@pytest.mark.parametrize("wait,exit_ok", [(elevation._WAIT_FAILED, True), (128, True), (0, False)])
def test_poll_failure_closes_handle_and_stays_failed_without_pid_reopen(launch, wait, exit_ok):
    path, api = launch
    process = elevation.launch_elevated_sensor(path)
    api.wait, api.exit_ok = wait, exit_ok
    with pytest.raises(OSError) as first:
        process.poll()
    calls = list(api.calls)
    with pytest.raises(OSError) as second:
        process.poll()
    assert first.value is not second.value
    assert str(first.value) == str(second.value)
    assert first.value.winerror == second.value.winerror
    for _ in range(50):
        with pytest.raises(OSError) as again:
            process.poll()
        assert again.value is not second.value
        assert str(again.value) == str(first.value)
    assert isinstance(process._poll_error, tuple)
    process.__del__()
    assert api.calls == calls
    assert calls[-1] == ("close", api.handle)


def test_concurrent_pollers_close_exited_process_once(launch):
    path, api = launch
    process = elevation.launch_elevated_sensor(path)
    api.wait = elevation._WAIT_OBJECT_0
    start = threading.Barrier(8)
    results = []

    def poll():
        start.wait(timeout=5)
        results.append(process.poll())

    threads = [threading.Thread(target=poll) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert results == [0] * 8
    assert api.calls.count(("close", api.handle)) == 1
    assert api.calls.count(("wait", api.handle, 0)) == 1


def test_close_failure_is_not_reported_as_success_or_retried(launch):
    path, api = launch
    process = elevation.launch_elevated_sensor(path)
    api.wait = elevation._WAIT_OBJECT_0
    api.close_ok = False
    with pytest.raises(OSError, match="close"):
        process.poll()
    with pytest.raises(OSError, match="close"):
        process.poll()
    process.__del__()
    assert api.calls.count(("close", api.handle)) == 1
