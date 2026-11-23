"""Frozen-driver checks only: no product EXE, backend, or real freeze invocation."""
import importlib.util
import json
import os
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location("frozen_driver_27", Path(__file__).parents[1] / "packaging" / "accept_frozen.py")
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def test_basic_metadata_includes_files_directories_and_root(tmp_path):
    root = tmp_path / "fixture"
    (root / "空目录").mkdir(parents=True)
    file = root / "file.dat"
    file.write_bytes(b"fixture")
    expected = driver.basic_metadata(root)
    assert set(expected) == {".", "空目录", "file.dat"}
    assert expected["."]["kind"] == "directory"
    assert expected["file.dat"]["kind"] == "file"
    assert expected["file.dat"]["mtime_ns"] == file.stat().st_mtime_ns
    result = driver.assert_basic_metadata(root, expected)
    assert result["entries_checked"] == 3 and result["mismatches"] == 0
    assert result["windows_creation_and_attributes"] == (os.name == "nt")


def test_basic_metadata_rejects_changed_timestamp(tmp_path):
    file = tmp_path / "file.dat"
    file.write_bytes(b"unchanged content")
    expected = driver.basic_metadata(tmp_path)
    before = file.stat()
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns - 1000000000))
    with pytest.raises(AssertionError, match="Basic metadata mismatch"):
        driver.assert_basic_metadata(tmp_path, expected)


def test_basic_metadata_rejects_unexpected_empty_directory(tmp_path):
    expected = driver.basic_metadata(tmp_path)
    (tmp_path / "extra-empty").mkdir()
    with pytest.raises(AssertionError, match="path set differs"):
        driver.assert_basic_metadata(tmp_path, expected)


@pytest.mark.skipif(os.name != "nt", reason="Windows generated-fixture attribute condition")
def test_nondefault_fixture_attributes_are_independently_checked(tmp_path):
    file = tmp_path / "generated.dat"
    file.write_bytes(b"generated test data")
    driver.set_generated_fixture_attributes(file, 0x22)  # HIDDEN | ARCHIVE, no read-only cleanup side effect.
    expected = driver.basic_metadata(tmp_path)
    assert expected["generated.dat"]["attributes"] == 0x22
    assert expected["generated.dat"]["creation_ns"] is not None
    driver.set_generated_fixture_attributes(file, 0x20)
    with pytest.raises(AssertionError, match="Basic metadata mismatch"):
        driver.assert_basic_metadata(tmp_path, expected)


def test_extreme_restore_fault_is_resumed_with_same_mode_and_preserved_evidence(tmp_path):
    destination = tmp_path / "restored"
    saved = {"manifest_sha256": "A" * 64, "completed_blocks": [1]}
    calls = []
    snapshot = tmp_path / "27-extreme-restore-interrupted-checkpoint.json"
    result = {"restored_root": str(destination / "source"), "metadata_warnings": []}

    def run(command, **kwargs):
        calls.append((list(command), kwargs))
        if kwargs.get("expected_failure"):
            checkpoint = destination / ".ImageArchiverRestore-test" / "restore.json"
            checkpoint.parent.mkdir(parents=True)
            checkpoint.write_text(json.dumps(saved), encoding="utf-8")
            return None
        assert snapshot.is_file(), "Failure snapshot must be durable before resume"
        assert json.loads(snapshot.read_text(encoding="utf-8"))["checkpoint"] == saved
        return result

    actual, evidence = driver.restore_extreme_with_resume(run, tmp_path / "archive.iar", destination, tmp_path)
    assert actual is result
    assert len(calls) == 2 and calls[0][0] == calls[1][0]
    assert calls[0][1] == {"expected_failure": "restore_block_committed"}
    assert calls[1][1] == {}
    assert calls[0][0][-4:] == ["--resource-mode", "extreme", "--memory-budget-mb", "2048"]
    assert evidence["completed_blocks_before_resume"] == [1]
    assert evidence["checkpoint_snapshot"] == str(snapshot)
    assert snapshot.is_file()


@pytest.mark.parametrize("completed", [None, [], "1", [0], [True]])
def test_extreme_restore_does_not_claim_resume_without_valid_durable_commit(tmp_path, completed):
    destination = tmp_path / "restored"
    calls = []

    def run(command, **kwargs):
        calls.append(kwargs)
        checkpoint = destination / ".ImageArchiverRestore-test" / "restore.json"
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps({"completed_blocks": completed}), encoding="utf-8")

    with pytest.raises(AssertionError, match="durable block commit|Invalid completed block"):
        driver.restore_extreme_with_resume(run, tmp_path / "archive.iar", destination, tmp_path)
    assert len(calls) == 1
