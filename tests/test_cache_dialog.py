from pathlib import Path
import threading

import pytest

from image_archiver.cache_dialog import CacheDirectoryDialog, cache_hints, normalize_cache_paths
from image_archiver.errors import ImageArchiverError


def test_cache_path_normalization_is_stable_and_read_only(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    paths = normalize_cache_paths([f'"{first}"', str(second), str(first / "."), ""])
    assert paths == [str(first), str(second)]
    assert not first.exists() and not second.exists()


@pytest.mark.parametrize("path", ["D:relative", "E:/bad|path", "C:/bad\npath", "E:/缓存"])
def test_cache_editor_rejects_ambiguous_or_incompatible_paths(path):
    with pytest.raises(ImageArchiverError):
        normalize_cache_paths([path])


def test_cache_hints_distinguish_shared_volume_without_creating_folders(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    hints = cache_hints([str(first), str(second)], str(tmp_path / "primary"), threading.Event())
    assert all("主缓存同卷" in value for value in hints)
    assert not first.exists() and not second.exists()


def test_cancelled_cache_probe_does_not_scan(tmp_path):
    stop = threading.Event()
    stop.set()
    assert cache_hints([str(tmp_path)], "", stop) == []


def test_cache_dialog_add_duplicate_reorder_remove_and_apply(gui_app, tmp_path, monkeypatch):
    saved = []
    a, b, c = [str(tmp_path / name) for name in ("a", "b", "c")]
    dialog = CacheDirectoryDialog(gui_app, a, "", saved.append)
    try:
        monkeypatch.setattr("image_archiver.cache_dialog.filedialog.askdirectory", lambda **_: b)
        dialog.add_folder()
        dialog.add_path(c)
        dialog.add_path(b)
        assert dialog.paths == [a, b, c]
        dialog.tree.selection_set("2")
        dialog.move_selected(-1)
        assert dialog.paths == [a, c, b]
        dialog.tree.selection_set("0")
        dialog.remove_selected()
        assert dialog.paths == [c, b]
        assert not saved
        dialog.apply()
        assert saved == [f"{c} | {b}"]
        assert all(not Path(value).exists() for value in (a, b, c))
    finally:
        if dialog.winfo_exists():
            dialog.destroy()


def test_cache_dialog_cancel_discards_draft(gui_app, tmp_path):
    saved = []
    dialog = CacheDirectoryDialog(gui_app, str(tmp_path / "first"), "", saved.append)
    dialog.add_path(str(tmp_path / "second"))
    dialog.destroy()
    assert saved == []


def test_cache_dialog_drops_stale_volume_snapshot(gui_app, tmp_path):
    dialog = CacheDirectoryDialog(gui_app, str(tmp_path / "first"), "", lambda _: None)
    try:
        generation = dialog.generation
        dialog.add_path(str(tmp_path / "second"))
        dialog.result_queue.put((generation, ["STALE VOLUME"]))
        dialog.poll_probe()
        assert "旧磁盘快照已丢弃" in dialog.status.get()
        assert "STALE VOLUME" not in str([dialog.tree.item(item) for item in dialog.tree.get_children()])
    finally:
        dialog.destroy()


def test_cache_dialog_cancelled_folder_picker_does_not_edit(gui_app, monkeypatch):
    dialog = CacheDirectoryDialog(gui_app, "", "", lambda _: None)
    try:
        monkeypatch.setattr("image_archiver.cache_dialog.filedialog.askdirectory", lambda **_: "")
        dialog.add_folder()
        assert dialog.paths == []
        dialog.apply()
    finally:
        if dialog.winfo_exists():
            dialog.destroy()
