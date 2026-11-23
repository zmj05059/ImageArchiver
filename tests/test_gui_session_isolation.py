from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from image_archiver import gui_session
from image_archiver.gui_session import GuiSession, TASK_SETTING_KEYS
from image_archiver.util import atomic_write_json


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_new_windows_have_unique_sessions_and_blank_task_paths(tmp_path):
    shared = tmp_path / "settings.json"
    legacy = {key: "old/path" for key in TASK_SETTING_KEYS}
    legacy.update(theme="电玩", monitor_enabled=False, future_task_path="old/future")
    atomic_write_json(shared, legacy)
    before = shared.read_bytes()
    first, second = GuiSession(shared), GuiSession(shared)
    assert first.session_id != second.session_id
    assert first.settings_path != second.settings_path
    for session in (first, second):
        assert session.initial_settings["theme"] == "电玩"
        assert session.initial_settings["monitor_enabled"] is False
        assert all(session.initial_settings[key] == "" for key in TASK_SETTING_KEYS)
        assert "future_task_path" not in session.initial_settings
    assert shared.read_bytes() == before


def test_task_paths_persist_only_in_their_own_session(tmp_path):
    shared = tmp_path / "settings.json"
    first, second = GuiSession(shared), GuiSession(shared)
    one = {key: "one/" + key for key in TASK_SETTING_KEYS}
    two = {key: "two/" + key for key in TASK_SETTING_KEYS}
    first.save(one)
    second.save(two)
    first.save(one)  # Closing the first window must not change the second.
    assert read(first.settings_path) == one
    assert read(second.settings_path) == two
    assert not shared.exists()


def test_legacy_shared_paths_remain_untouched_but_new_paths_are_private(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"source": "legacy", "theme": "电玩", "unknown": 1})
    session = GuiSession(shared)
    result = session.save({"source": "new", "future_task_path": "secret", "theme": "iOS 清爽"})
    assert result.shared_updated == ("theme",)
    assert read(shared) == {"source": "legacy", "theme": "iOS 清爽", "unknown": 1}
    assert read(session.settings_path)["source"] == "new"


def test_unchanged_window_cannot_revert_new_preferences_on_close(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"theme": "iOS 清爽", "monitor_enabled": True})
    first, second = GuiSession(shared), GuiSession(shared)
    first.save({"theme": "电玩", "monitor_enabled": True})
    result = second.save(second.initial_settings)
    assert not result.shared_updated
    assert read(shared)["theme"] == "电玩"


def test_independent_field_changes_merge_without_reverting_other_window(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"theme": "iOS 清爽", "monitor_enabled": True})
    first, second = GuiSession(shared), GuiSession(shared)
    first.save({"theme": "电玩", "monitor_enabled": True})
    result = second.save({"theme": "iOS 清爽", "monitor_enabled": False})
    assert result.shared_updated == ("monitor_enabled",)
    assert read(shared) == {"theme": "电玩", "monitor_enabled": False}


def test_conflict_keeps_local_choice_and_other_windows_shared_preference(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"cpu_threads": "0", "monitor_enabled": True})
    first, second = GuiSession(shared), GuiSession(shared)
    first.save({"cpu_threads": "4", "monitor_enabled": True})
    result = second.save({"cpu_threads": "8", "monitor_enabled": False})
    assert result.shared_conflicts == ("cpu_threads",)
    assert result.shared_updated == ("monitor_enabled",)
    assert read(shared) == {"cpu_threads": "4", "monitor_enabled": False}
    assert read(second.settings_path)["cpu_threads"] == "8"
    assert second.save({"cpu_threads": "8"}).shared_conflicts == ("cpu_threads",)


def test_own_successful_write_updates_baseline_for_later_edit_and_revert(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"cpu_threads": "0"})
    session = GuiSession(shared)
    assert session.save({"cpu_threads": "4"}).shared_updated == ("cpu_threads",)
    assert session.save({"cpu_threads": "8"}).shared_updated == ("cpu_threads",)
    assert session.save({"cpu_threads": "0"}).shared_updated == ("cpu_threads",)
    assert read(shared) == {"cpu_threads": "0"}


def test_converged_value_allows_a_later_local_edit(tmp_path):
    shared = tmp_path / "settings.json"
    first, second = GuiSession(shared), GuiSession(shared)
    first.save({"cpu_threads": "4"})
    assert second.save({"cpu_threads": "4"}).shared_conflicts == ()
    assert second.save({"cpu_threads": "8"}).shared_updated == ("cpu_threads",)


def test_saved_values_and_initial_snapshot_do_not_alias_caller_data(tmp_path):
    initial = {"theme": "电玩", "source": "do-not-restore"}
    session = GuiSession(tmp_path / "settings.json", initial=initial)
    initial["theme"] = "changed"
    returned = session.initial_settings
    returned["theme"] = "changed again"
    assert session.initial_settings["theme"] == "电玩"
    assert session.initial_settings["source"] == ""


@pytest.mark.parametrize(
    "raw", [b"broken", b"[]", b"null", b"\xff", b" " * (1024 * 1024 + 1)],
    ids=["broken-json", "list", "null", "non-utf8", "oversize"],
)
def test_invalid_shared_settings_are_preserved_while_session_can_save(tmp_path, raw):
    shared = tmp_path / "settings.json"
    shared.write_bytes(raw)
    session = GuiSession(shared)
    result = session.save({"theme": "电玩", "source": "new"})
    assert result.shared_error
    assert shared.read_bytes() == raw
    assert read(session.settings_path)["source"] == "new"


def test_failed_shared_write_does_not_advance_cas_baseline(tmp_path, monkeypatch):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"cpu_threads": "0"})
    session = GuiSession(shared)
    real_write = gui_session.atomic_write_json

    def fail_shared(path, value):
        if path == shared:
            raise OSError("simulated shared write failure")
        return real_write(path, value)

    monkeypatch.setattr(gui_session, "atomic_write_json", fail_shared)
    result = session.save({"cpu_threads": "4", "source": "local"})
    assert result.shared_error == "simulated shared write failure"
    assert read(session.settings_path)["source"] == "local"
    monkeypatch.setattr(gui_session, "atomic_write_json", real_write)
    assert session.save({"cpu_threads": "4"}).shared_updated == ("cpu_threads",)


def test_real_cross_process_lock_contention_preserves_local_session(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"theme": "iOS 清爽"})
    source = Path(gui_session.__file__).parents[1]
    script = (
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from image_archiver.util import exclusive_operation_path\n"
        "with exclusive_operation_path(Path(sys.argv[2])):\n"
        " print('locked', flush=True)\n sys.stdin.readline()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script, str(source), str(shared)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert child.stdout.readline().strip() == "locked"
        session = GuiSession(shared)
        result = session.save({"theme": "电玩", "source": "local"})
        assert result.shared_error
        assert read(shared) == {"theme": "iOS 清爽"}
        assert read(session.settings_path)["source"] == "local"
    finally:
        child.communicate("release\n", timeout=10)
    assert child.returncode == 0
    assert session.save({"theme": "电玩"}).shared_updated == ("theme",)


def test_session_creation_refuses_collision_without_overwriting(tmp_path, monkeypatch):
    class SameUUID:
        hex = "a" * 32

    monkeypatch.setattr(gui_session.uuid, "uuid4", lambda: SameUUID())
    first = GuiSession(tmp_path / "settings.json")
    first.save({"source": "retained"})
    with pytest.raises(FileExistsError):
        GuiSession(tmp_path / "settings.json")
    assert read(first.settings_path) == {"source": "retained"}


def test_two_processes_keep_tasks_private_and_merge_different_preferences(tmp_path):
    shared = tmp_path / "settings.json"
    atomic_write_json(shared, {"theme": "iOS 清爽", "monitor_enabled": True})
    first = GuiSession(shared)
    source = Path(gui_session.__file__).parents[1]
    script = (
        "import json, sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from image_archiver.gui_session import GuiSession\n"
        "session = GuiSession(Path(sys.argv[2]))\n"
        "print(str(session.settings_path), flush=True)\n"
        "sys.stdin.readline()\n"
        "values = session.initial_settings\n"
        "values.update(source='child-only', monitor_enabled=False)\n"
        "result = session.save(values)\n"
        "assert result.shared_error is None, result\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script, str(source), str(shared)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        second_path = Path(child.stdout.readline().strip())
        assert second_path.is_file()
        first.save({"theme": "电玩", "monitor_enabled": True, "source": "parent-only"})
    finally:
        _, errors = child.communicate("save\n", timeout=10)
    assert child.returncode == 0, errors
    assert read(shared) == {"theme": "电玩", "monitor_enabled": False}
    assert read(first.settings_path)["source"] == "parent-only"
    assert read(second_path)["source"] == "child-only"


def test_session_does_not_change_environment_or_create_task_directories(tmp_path):
    before = dict(os.environ)
    task = tmp_path / "not-created-task"
    session = GuiSession(tmp_path / "settings.json")
    session.save({"work": str(task), "source": str(task / "source")})
    assert dict(os.environ) == before
    assert not task.exists()
