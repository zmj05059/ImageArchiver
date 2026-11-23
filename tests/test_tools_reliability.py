import json
from pathlib import Path

import pytest

from image_archiver.errors import ToolchainError
from image_archiver import tools


def test_explicit_missing_tool_never_falls_back(tmp_path):
    with pytest.raises(ToolchainError):
        tools.discover_toolchain(seven_zip=tmp_path / "missing.exe")


def test_bundled_hash_mismatch_never_falls_back(monkeypatch):
    lock = tools._load_lock()
    lock["tools"]["seven_zip"]["sha256"] = "0" * 64
    monkeypatch.setattr(tools, "_load_lock", lambda: lock)
    with pytest.raises(ToolchainError, match="hash mismatch"):
        tools.discover_toolchain()


def test_bundled_dll_hash_verified(monkeypatch):
    lock = tools._load_lock()
    lock["tools"]["seven_zip"]["dll_sha256"] = "0" * 64
    monkeypatch.setattr(tools, "_load_lock", lambda: lock)
    with pytest.raises(ToolchainError, match="7z.dll"):
        tools.discover_toolchain()
