"""Read-only icon validation and mocked window application; no GUI is opened."""
from io import BytesIO
import hashlib
from pathlib import Path, PureWindowsPath
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from image_archiver import app_icon


ROOT = Path(__file__).resolve().parents[1]
ICON = ROOT / "packaging" / "assets" / "ImageArchiver.ico"


def test_supplied_icon_is_preserved_and_all_embedded_images_decode():
    data = ICON.read_bytes()
    assert hashlib.sha256(data).hexdigest().upper() == "D15E1C0AB609CC785815127B098B9DC2CDA663961C3A4987A31C24A70FA385F0"
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind) == (0, 1) and count > 0
    assert 6 + count * 16 <= len(data)
    for index in range(count):
        width, height, colors, zero, planes, depth, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        assert zero == 0 and length > 0
        assert 6 + count * 16 <= offset < offset + length <= len(data)
    with Image.open(BytesIO(data)) as icon:
        assert icon.format == "ICO" and len(icon.ico.entry) == count
        for index, header in enumerate(icon.ico.entry):
            frame = icon.ico.frame(index)
            frame.load()
            assert frame.size == (header.width, header.height)


def test_icon_path_resolves_from_source_and_frozen_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert app_icon.application_icon_path() == ICON
    frozen = tmp_path / "portable" / "_internal"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen), raising=False)
    assert app_icon.application_icon_path() == frozen / "packaging" / "assets" / "ImageArchiver.ico"


def test_tk_receives_user_icon_as_default_for_root_and_descendants(monkeypatch):
    monkeypatch.setattr(app_icon, "IS_WINDOWS", True)
    monkeypatch.setattr(app_icon, "application_icon_path", lambda: ICON)
    window = SimpleNamespace(iconbitmap=Mock())
    assert app_icon.apply_window_icon(window)
    window.iconbitmap.assert_called_once_with(default=str(ICON))


@pytest.mark.parametrize("failure", [OSError("unavailable"), app_icon.tk.TclError("icon unavailable")])
def test_icon_loading_failure_does_not_block_app_startup(monkeypatch, failure):
    monkeypatch.setattr(app_icon, "IS_WINDOWS", True)
    monkeypatch.setattr(app_icon, "application_icon_path", lambda: ICON)
    assert not app_icon.apply_window_icon(SimpleNamespace(iconbitmap=Mock(side_effect=failure)))


def test_missing_icon_does_not_call_tk(monkeypatch, tmp_path):
    monkeypatch.setattr(app_icon, "IS_WINDOWS", True)
    monkeypatch.setattr(app_icon, "application_icon_path", lambda: tmp_path / "missing.ico")
    window = SimpleNamespace(iconbitmap=Mock())
    assert not app_icon.apply_window_icon(window)
    window.iconbitmap.assert_not_called()


@pytest.mark.parametrize("name", ["ImageArchiver.spec", "ImageArchiverGUI.spec"])
def test_specs_embed_the_same_icon_that_is_packaged_for_tk(monkeypatch, name):
    # Evaluate only configuration with inert PyInstaller stand-ins, never build.
    import PyInstaller.utils.hooks
    monkeypatch.setattr(PyInstaller.utils.hooks, "copy_metadata", lambda name: [])
    observed = {}

    def analysis(*args, **kwargs):
        observed["data"] = kwargs["datas"]
        return SimpleNamespace(pure=[], scripts=[], binaries=[], datas=kwargs["datas"])

    def executable(*args, **kwargs):
        observed["icon"] = kwargs["icon"]
        return object()

    namespace = {"SPECPATH": str(ROOT), "Analysis": analysis, "PYZ": lambda *args, **kwargs: object(),
                 "EXE": executable, "COLLECT": lambda *args, **kwargs: object()}
    exec(compile((ROOT / name).read_text(encoding="utf-8"), name, "exec"), namespace)
    # PyInstaller accepts a string or list and generates a list in its spec.
    icons = observed["icon"]
    assert isinstance(icons, (str, list))
    icons = [icons] if isinstance(icons, str) else icons
    assert [Path(icon) for icon in icons] == [ICON]
    assert (ICON, PureWindowsPath("packaging/assets")) in [
        (Path(source), PureWindowsPath(destination))
        for source, destination in observed["data"]
    ]
