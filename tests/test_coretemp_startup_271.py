"""Synthetic launch coverage: never invoke a sensor host or Windows mutex API."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_archiver import coretemp_plugin as bridge
from image_archiver.util import sha256_file


class MutexApi:
    def __init__(self, *, handle=42, wait_result=0):
        self.handle, self.wait_result = handle, wait_result
        self.calls = []

    def CreateMutexW(self, security, initial_owner, name):
        self.calls.append(("create", security, initial_owner, name))
        return self.handle

    def WaitForSingleObject(self, handle, timeout):
        self.calls.append(("wait", handle, timeout))
        return self.wait_result

    def ReleaseMutex(self, handle):
        self.calls.append(("release", handle))
        return True

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return True


@pytest.fixture
def launch(tmp_path, monkeypatch):
    source = tmp_path / "resources" / "tools" / "coretemp"
    for name in sorted(bridge.REQUIRED_BUNDLE_FILES):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic component - never execute")
    (source / "CoreTemp.ini").write_text(
        "[General]\nAutoUpdateCheck=0;\nEnLog=0;\nLanguage=简体中文;\n"
        "[Display]\nFahr=0;\n", encoding="utf-8")

    def seal():
        entries = {name: sha256_file(source / name) for name in sorted(bridge.REQUIRED_BUNDLE_FILES)}
        (source / "bundle.lock.json").write_text(json.dumps({"files": entries}), encoding="utf-8")
        return entries

    entries = seal()
    api = MutexApi()
    process = SimpleNamespace(pid=123, poll=lambda: None)
    calls = []

    def popen(*args, **kwargs):
        calls.append((args, kwargs))
        return process

    monkeypatch.setattr(bridge, "_session", None)
    monkeypatch.setattr(bridge, "_launch_lock", threading.Lock())
    monkeypatch.setattr(bridge, "is_administrator", lambda: True)
    monkeypatch.setattr(bridge, "resource_root", lambda: tmp_path / "resources")
    monkeypatch.setattr(bridge, "_mutex_api", lambda: api)
    monkeypatch.setattr(bridge.psutil, "process_iter", lambda *_: [])
    monkeypatch.setattr(bridge.subprocess, "STARTUPINFO",
                        lambda: SimpleNamespace(dwFlags=0, wShowWindow=None), raising=False)
    monkeypatch.setattr(bridge.subprocess, "STARTF_USESHOWWINDOW", 1, raising=False)
    monkeypatch.setattr(bridge.subprocess, "Popen", popen)
    from image_archiver import sensor_elevation
    monkeypatch.setattr(sensor_elevation, "launch_elevated_sensor",
                        lambda *a, **k: pytest.fail("test must explicitly simulate UAC"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    return SimpleNamespace(source=source, seal=seal, entries=entries, api=api,
                           calls=calls, process=process,
                           sessions=tmp_path / "local" / "ImageArchiver" / "CoreTempSessions")


def assert_released(launch):
    assert launch.api.calls[-2:] == [("release", 42), ("close", 42)]
    assert not bridge._launch_lock.locked()


def sole_runtime(launch):
    paths = list(launch.sessions.iterdir())
    assert len(paths) == 1
    return paths[0]


def test_default_start_configures_private_copy_and_records_hashes(launch):
    original = {path.relative_to(launch.source): path.read_bytes()
                for path in launch.source.rglob("*") if path.is_file()}
    result = bridge.start_coretemp()  # Existing CLI's no-argument call remains valid.
    assert result["status"] == "started" and result["pid"] == 123
    runtime = sole_runtime(launch)
    args, kwargs = launch.calls[0]
    assert args == ([str(runtime / "Core Temp64.exe")],)
    assert kwargs["cwd"] == runtime
    assert kwargs["startupinfo"].wShowWindow == 1
    assert kwargs["startupinfo"].dwFlags & 1
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == bridge.subprocess.DEVNULL
    assert "shell" not in kwargs
    assert (runtime / "CoreTemp.ini").read_text(encoding="utf-8") == (
        "[General]\nAutoUpdateCheck=0;\nEnLog=0;\nLanguage=简体中文;\n"
        "Plugins=1;\nSingleInstance=1;\n\n[Display]\nFahr=0;\n")
    receipt = json.loads((runtime / "startup-receipt.json").read_text(encoding="utf-8"))
    assert receipt["source_ini_sha256"] == launch.entries["CoreTemp.ini"]
    assert receipt["effective_ini_sha256"] == sha256_file(runtime / "CoreTemp.ini")
    assert receipt["configured_values"] == {"General.Plugins": "1", "General.SingleInstance": "1"}
    assert receipt["changed_values"] == {
        "General.Plugins": {"before": None, "after": "1"},
        "General.SingleInstance": {"before": None, "after": "1"}}
    assert receipt["native_plugin_autostart_verified"] is False
    assert receipt["show_window_requested"] is True
    assert {path.relative_to(launch.source): path.read_bytes()
            for path in launch.source.rglob("*") if path.is_file()} == original
    for name, digest in launch.entries.items():
        if name != "CoreTemp.ini":
            assert sha256_file(runtime / name) == digest
    plugin = runtime / "Plugins" / "ImageArchiverBridge"
    assert json.loads((plugin / "bridge-session.json").read_text()) == {"session": result["session"]}
    assert bridge._session == {"id": result["session"], "path": plugin / "sample.json", "process": launch.process}
    assert launch.api.calls[:2] == [("create", None, False, r"Global\ImageArchiver.CoreTemp.Start.v1"),
                                  ("wait", 42, 0)]
    assert_released(launch)


def test_automatic_start_can_request_hidden_host(launch):
    assert bridge.start_coretemp(show_window=False)["status"] == "started"
    assert launch.calls[0][1]["startupinfo"].wShowWindow == 0
    receipt = json.loads((sole_runtime(launch) / "startup-receipt.json").read_text())
    assert receipt["show_window_requested"] is False


@pytest.mark.parametrize("value,expected_changes", [
    ("0", {"General.Plugins": {"before": "0", "after": "1"},
           "General.SingleInstance": {"before": "0", "after": "1"}}),
    ("1", {}),
])
def test_existing_ini_fields_are_preserved_and_controls_are_normalized(launch, value, expected_changes):
    (launch.source / "CoreTemp.ini").write_text(
        f"[General]\nplugins={value};\nsingleinstance={value};\nLanguage=简体中文;\n"
        "[Advanced]\nShowDTJ=0;\n", encoding="utf-8")
    entries = launch.seal()
    assert bridge.start_coretemp()["status"] == "started"
    runtime = sole_runtime(launch)
    assert (runtime / "CoreTemp.ini").read_text(encoding="utf-8") == (
        "[General]\nLanguage=简体中文;\nPlugins=1;\nSingleInstance=1;\n\n[Advanced]\nShowDTJ=0;\n")
    receipt = json.loads((runtime / "startup-receipt.json").read_text())
    assert receipt["source_ini_sha256"] == entries["CoreTemp.ini"]
    assert receipt["changed_values"] == expected_changes


def test_cancel_before_preparation_does_not_lock_copy_or_launch(launch):
    event = threading.Event()
    event.set()
    assert bridge.start_coretemp(cancel_event=event)["status"] == "cancelled"
    assert launch.api.calls == [] and launch.calls == []
    assert not launch.sessions.exists()


def test_cancel_after_bundle_validation_does_not_create_runtime(launch, monkeypatch):
    event = threading.Event()
    original_verify = bridge.verify_bundle

    def verify(*args):
        entries = original_verify(*args)
        event.set()
        return entries

    monkeypatch.setattr(bridge, "verify_bundle", verify)
    assert bridge.start_coretemp(cancel_event=event)["status"] == "cancelled"
    assert launch.calls == [] and not launch.sessions.exists()
    assert_released(launch)


def test_cancel_during_copy_retains_partial_runtime_without_launch(launch, monkeypatch):
    event = threading.Event()
    original_copy = bridge.shutil.copyfile
    copied = []

    def copy(source, destination):
        result = original_copy(source, destination)
        copied.append(destination)
        event.set()
        return result

    monkeypatch.setattr(bridge.shutil, "copyfile", copy)
    assert bridge.start_coretemp(cancel_event=event)["status"] == "cancelled"
    assert len(copied) == 1 and copied[0].is_file()
    assert launch.calls == [] and bridge._session is None
    assert sole_runtime(launch) == copied[0].parent
    assert_released(launch)


def test_cancel_immediately_before_popen_retains_diagnostic_receipt(launch, monkeypatch):
    event = threading.Event()
    scans = []

    def scan(*_):
        scans.append(True)
        if len(scans) == 3:
            event.set()
        return []

    monkeypatch.setattr(bridge.psutil, "process_iter", scan)
    assert bridge.start_coretemp(cancel_event=event)["status"] == "cancelled"
    assert len(scans) == 3 and launch.calls == []
    assert (sole_runtime(launch) / "startup-receipt.json").is_file()
    assert_released(launch)


def test_cancellation_after_createprocess_begins_does_not_kill_launched_host(launch, monkeypatch):
    event = threading.Event()

    def popen(*args, **kwargs):
        event.set()
        return launch.process  # Intentionally has no kill/terminate operation.

    monkeypatch.setattr(bridge.subprocess, "Popen", popen)
    assert bridge.start_coretemp(cancel_event=event)["status"] == "started"
    assert bridge._session["process"] is launch.process
    assert_released(launch)


def test_nonadmin_does_not_request_mutex_or_prepare_files(launch, monkeypatch):
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    assert bridge.start_coretemp()["status"] == "requires_elevation"
    assert launch.api.calls == [] and launch.calls == []
    assert not launch.sessions.exists()


@pytest.mark.parametrize("consent", [False, None, 1, "yes"])
def test_uac_requires_explicit_true_flag(launch, monkeypatch, consent):
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    assert bridge.start_coretemp(allow_elevation=consent)["status"] == "requires_elevation"
    assert launch.api.calls == [] and not launch.sessions.exists()


def test_explicit_uac_launch_owns_same_private_callback_session(launch, monkeypatch):
    from image_archiver import sensor_elevation
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    requests = []
    def approve(executable, **kwargs):
        requests.append((executable, kwargs))
        assert bridge._launch_lock.locked()
        assert bridge.start_coretemp(allow_elevation=True)["status"] == "startup_busy"
        assert sha256_file(executable) == launch.entries["Core Temp64.exe"]
        assert executable.is_absolute()
        return launch.process
    monkeypatch.setattr(sensor_elevation, "launch_elevated_sensor", approve)
    result = bridge.start_coretemp(allow_elevation=True)
    assert result["status"] == "started" and result["elevation_requested"] is True
    runtime = sole_runtime(launch)
    assert requests == [(runtime / "Core Temp64.exe", {"show_window": True})]
    assert launch.calls == []  # Never run a normal-token host then silently retry.
    assert bridge._session["process"] is launch.process
    assert bridge._session["path"] == runtime / "Plugins/ImageArchiverBridge/sample.json"
    assert bridge.start_coretemp(allow_elevation=True)["status"] == "already_started"
    assert len(requests) == 1
    assert_released(launch)


def test_administrator_explicit_click_still_uses_current_token(launch):
    assert bridge.start_coretemp(allow_elevation=True)["elevation_requested"] is False
    assert len(launch.calls) == 1
    assert_released(launch)


@pytest.mark.parametrize("kind", ["denied", "failed", "cancel_before", "cancel_during"])
def test_uac_cancellation_and_failure_have_no_automatic_retry_or_kill(launch, monkeypatch, kind):
    from image_archiver import sensor_elevation
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    event = threading.Event()
    calls = []
    if kind == "cancel_before": event.set()
    def request(*args, **kwargs):
        calls.append(True)
        if kind == "denied": raise sensor_elevation.ElevationCancelled()
        if kind == "failed": raise OSError("synthetic authorization failure")
        event.set()
        return launch.process  # No terminate/kill method deliberately.
    monkeypatch.setattr(sensor_elevation, "launch_elevated_sensor", request)
    result = bridge.start_coretemp(allow_elevation=True, cancel_event=event)
    assert result["status"] == {"denied": "uac_cancelled", "failed": "error",
                                "cancel_before": "cancelled", "cancel_during": "started"}[kind]
    assert len(calls) == (0 if kind == "cancel_before" else 1)
    assert launch.calls == []
    if kind == "cancel_during":
        assert bridge._session["process"] is launch.process
        assert "已运行" in result["message"]
    else:
        assert bridge._session is None
    if kind != "cancel_before":
        assert (sole_runtime(launch) / "startup-receipt.json").is_file()
        assert_released(launch)


def test_unknown_owned_handle_clears_readings_and_blocks_duplicate_start(launch, monkeypatch):
    def inaccessible(): raise OSError("synthetic wait failure")
    monkeypatch.setattr(bridge, "_session", {"process": SimpleNamespace(poll=inaccessible)})
    sample = bridge.CoreTempReader().sample()
    assert sample["coretemp_status"] == "unavailable"
    assert sample["coretemp_temperature_c"] is None and sample["cpu_vid_v"] is None
    assert sample["cpu_frequency_mhz"] is None
    assert bridge.start_coretemp(allow_elevation=True)["status"] == "process_check_failed"
    assert not launch.sessions.exists() and launch.calls == []


@pytest.mark.parametrize("appears_at", [1, 2, 3])
def test_explicit_uac_never_runs_if_external_host_appears_during_preparation(launch, monkeypatch, appears_at):
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    scans = []
    def scan(*args):
        scans.append(True)
        return ([SimpleNamespace(info={"name": "Core Temp64.exe"}, pid=999)]
                if len(scans) == appears_at else [])
    monkeypatch.setattr(bridge.psutil, "process_iter", scan)
    assert bridge.start_coretemp(allow_elevation=True)["status"] == "another_session_running"
    assert bridge._session is None and launch.calls == []
    assert not bridge._launch_lock.locked()


def test_own_live_session_is_reused_without_starting_or_attaching(launch, monkeypatch):
    session = {"id": "own", "path": Path("unused"), "process": launch.process}
    monkeypatch.setattr(bridge, "_session", session)
    monkeypatch.setattr(bridge, "is_administrator", lambda: pytest.fail("existing owned session needs no elevation"))
    assert bridge.start_coretemp()["status"] == "already_started"
    assert bridge._session is session
    assert launch.api.calls == [] and launch.calls == []
    assert not launch.sessions.exists()


@pytest.mark.parametrize("appears_at", [1, 2, 3])
def test_external_host_is_never_taken_over_or_duplicated(launch, monkeypatch, appears_at):
    scans = []
    external = SimpleNamespace(info={"name": "CORE TEMP64.EXE"}, pid=999)

    def scan(*_):
        scans.append(True)
        return [external] if len(scans) >= appears_at else []

    monkeypatch.setattr(bridge.psutil, "process_iter", scan)
    result = bridge.start_coretemp()
    assert result["status"] == "another_session_running" and result["pid"] == 999
    assert len(scans) == appears_at and launch.calls == [] and bridge._session is None
    assert launch.sessions.exists() is (appears_at == 3)
    if appears_at == 1:
        assert launch.api.calls == []
    else:
        assert_released(launch)


@pytest.mark.parametrize("error", [bridge.psutil.AccessDenied(pid=999), OSError("unreadable process list")])
def test_failed_process_enumeration_fails_closed(launch, monkeypatch, error):
    def scan(*_):
        raise error

    monkeypatch.setattr(bridge.psutil, "process_iter", scan)
    assert bridge.start_coretemp()["status"] == "process_check_failed"
    assert launch.calls == [] and launch.api.calls == [] and not launch.sessions.exists()


def test_inprocess_busy_start_returns_without_waiting(launch):
    assert bridge._launch_lock.acquire(blocking=False)
    try:
        assert bridge.start_coretemp()["status"] == "startup_busy"
        assert bridge._launch_lock.locked()
        assert launch.calls == [] and launch.api.calls == []
    finally:
        bridge._launch_lock.release()


@pytest.mark.parametrize("handle,wait_result,status,owned", [
    (0, 0, "startup_lock_unavailable", False),
    (42, 0x102, "startup_busy", False),
    (42, 0x80, "startup_lock_unavailable", True),
    (42, 0xFFFFFFFF, "startup_lock_unavailable", False),
])
def test_global_mutex_failures_do_not_launch_and_close_only_owned_handles(
        launch, handle, wait_result, status, owned):
    launch.api.handle, launch.api.wait_result = handle, wait_result
    assert bridge.start_coretemp()["status"] == status
    assert launch.calls == [] and not launch.sessions.exists()
    assert (("release", handle) in launch.api.calls) is owned
    assert (("close", handle) in launch.api.calls) is bool(handle)
    if handle:
        assert ("wait", handle, 0) in launch.api.calls
    assert not bridge._launch_lock.locked()


def test_mutex_identity_is_independent_of_localappdata(launch, tmp_path, monkeypatch):
    launch.api.wait_result = 0x102
    bridge.start_coretemp()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "other-local"))
    bridge.start_coretemp()
    creates = [call for call in launch.api.calls if call[0] == "create"]
    assert len(creates) == 2 and creates[0][-1] == creates[1][-1]
    assert creates[0][-1].startswith("Global\\")


def test_bundle_validation_failure_releases_both_locks(launch):
    (launch.source / "Core Temp64.exe").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="校验失败"):
        bridge.start_coretemp()
    assert launch.calls == [] and not launch.sessions.exists()
    assert_released(launch)


@pytest.mark.parametrize("failure", ["copy_error", "wrong_hash"])
def test_copy_failure_retains_evidence_and_releases_both_locks(launch, monkeypatch, failure):
    def copy(source, destination):
        destination.write_bytes(b"partial or corrupt copy")
        if failure == "copy_error":
            raise OSError("synthetic copy failure")

    monkeypatch.setattr(bridge.shutil, "copyfile", copy)
    with pytest.raises(OSError if failure == "copy_error" else ValueError):
        bridge.start_coretemp()
    assert launch.calls == [] and bridge._session is None
    assert any(path.is_file() for path in sole_runtime(launch).rglob("*"))
    assert_released(launch)


@pytest.mark.parametrize("winerror", [740, 5])
def test_popen_failure_never_retries_or_elevates(launch, monkeypatch, winerror):
    error = OSError("synthetic createprocess failure")
    error.winerror = winerror
    attempts = []

    def popen(*args, **kwargs):
        attempts.append(True)
        raise error

    monkeypatch.setattr(bridge.subprocess, "Popen", popen)
    if winerror == 740:
        assert bridge.start_coretemp()["status"] == "requires_elevation"
    else:
        with pytest.raises(OSError, match="synthetic createprocess failure"):
            bridge.start_coretemp()
    assert attempts == [True] and bridge._session is None
    assert (sole_runtime(launch) / "startup-receipt.json").is_file()
    assert_released(launch)


@pytest.mark.parametrize("ini", [
    "[Display]\nFahr=0;\n",
    "[General]\nPlugins=0;\nplugins=1;\n",
    "[General]\nPlugins=0;\nPlugins=1;\n",
    "[General]\nPlugins=0;\n[general]\nPlugins=1;\n",
    "[General]\nLanguage=first\n  second\n",
    "[DEFAULT]\nPlugins=0;\n[General]\nLanguage=en;\n",
    "invalid ini data",
])
def test_invalid_or_ambiguous_private_ini_fails_before_host_creation(launch, ini):
    (launch.source / "CoreTemp.ini").write_text(ini, encoding="utf-8")
    launch.seal()
    with pytest.raises(ValueError, match="私有配置"):
        bridge.start_coretemp()
    assert launch.calls == [] and bridge._session is None
    assert not (sole_runtime(launch) / "startup-receipt.json").exists()
    assert_released(launch)
