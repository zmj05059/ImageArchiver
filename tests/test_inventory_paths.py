from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from image_archiver.errors import IntegrityError, StageError, UnsafePathError
from image_archiver.inventory import capture_parent_catalog
from image_archiver.manifest import Manifest
from image_archiver.operation import OperationContext, OperationCancelled
from image_archiver.paths import normalize_user_path, resolve_archive_output
from image_archiver.pipeline import PackOptions, inspect_archive, pack_archive, scan_source, verify_source_snapshot
from image_archiver.tools import discover_toolchain
from image_archiver.util import exclusive_operation_path, sha256_file, validate_pack_paths


def _fixture_manifest(tmp_path):
    source = tmp_path / "相册"
    (source / "空目录").mkdir(parents=True)
    (source / "原图.bin").write_bytes(b"image-source" * 100)
    manifest = Manifest(tmp_path / "manifest.sqlite")
    manifest.create(archive_id="catalog-test", root_name=source.name, options={})
    scan_source(source, manifest, ntfs_metadata="none", include_zone_identifier=False,
                context=OperationContext(echo=False))
    return source, manifest


def test_pasted_paths_and_directory_output(tmp_path):
    source = tmp_path / "源 相册"
    source.mkdir()
    destination = tmp_path / "完整目录" / "末级目录"
    assert resolve_archive_output(source, f'"{destination}"') == destination / "源 相册.7z"
    assert resolve_archive_output(source, destination.as_uri()) == destination / "源 相册.7z"
    assert resolve_archive_output(source, str(destination) + os.sep) == destination / "源 相册.7z"
    assert resolve_archive_output(source, destination / "指定.7z") == destination / "指定.7z"
    dotted = tmp_path / "目录.v1"
    dotted.mkdir()
    assert resolve_archive_output(source, dotted) == dotted / "源 相册.7z"
    assert normalize_user_path(f"'{source}'") == source
    if os.name == "nt":
        assert str(normalize_user_path("file://server/share/folder%20name")).lower() == "\\\\server\\share\\folder name"


@pytest.mark.parametrize("value", ["", "D:folder", "C:", "a\nb", '"'])
def test_ambiguous_or_invalid_paths_are_rejected(value):
    with pytest.raises(UnsafePathError):
        normalize_user_path(value)


def test_pack_workspace_output_overlap_is_rejected(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    with pytest.raises(UnsafePathError, match="temporary work"):
        validate_pack_paths(source, tmp_path / "work" / "delivery.7z", tmp_path / "work")
    with pytest.raises(UnsafePathError, match="source"):
        validate_pack_paths(source, source / "delivery.7z", tmp_path / "work")


def test_catalog_marks_only_archived_paths_and_does_not_hash_siblings(tmp_path):
    source, manifest = _fixture_manifest(tmp_path)
    sibling = tmp_path / "未归档"
    sibling.mkdir()
    (sibling / "保留.txt").write_bytes(b"sibling")
    work = tmp_path / "work"
    work.mkdir()
    (work / "cache.bin").write_bytes(b"skip")
    info = capture_parent_catalog(manifest, source, excluded=[work, manifest.path], context=OperationContext(echo=False))
    with manifest.session() as db:
        rows = {row["path"]: dict(row) for row in db.execute("SELECT * FROM parent_catalog")}
    assert rows["相册/原图.bin"]["archived"] == 1
    assert rows["相册/原图.bin"]["sha256"] == sha256_file(source / "原图.bin")
    assert rows["相册/空目录"]["archived"] == 1
    assert rows["未归档/保留.txt"]["archived"] == 0
    assert rows["未归档/保留.txt"]["sha256"] is None
    assert rows["work"]["kind"] == "excluded"
    assert "work/cache.bin" not in rows
    assert info["selected_files"] == 1
    assert info["selected_logical_bytes"] == 1200
    assert info["sibling_catalog_complete"] is True


def test_bounded_catalog_is_explicit_and_cancel_does_not_commit_success(tmp_path):
    source, manifest = _fixture_manifest(tmp_path)
    info = capture_parent_catalog(manifest, source, excluded=[], context=OperationContext(echo=False), max_sibling_entries=0)
    assert info["sibling_limit_reached"] is True
    assert info["sibling_catalog_complete"] is False
    assert info["selected_files"] == 1
    context = OperationContext(echo=False)
    context.cancel()
    with pytest.raises(OperationCancelled):
        capture_parent_catalog(manifest, source, excluded=[], context=context)


def test_snapshot_detects_added_empty_directory_and_removed_file(tmp_path):
    source, manifest = _fixture_manifest(tmp_path)
    verify_source_snapshot(source, manifest)
    (source / "新增").mkdir()
    with pytest.raises(IntegrityError, match="gained"):
        verify_source_snapshot(source, manifest)
    (source / "新增").rmdir()
    (source / "原图.bin").unlink()
    with pytest.raises(IntegrityError, match="disappeared"):
        verify_source_snapshot(source, manifest)


def test_output_lock_prevents_other_process_and_releases_after_exit(tmp_path):
    output = tmp_path / "locked.7z"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from pathlib import Path; from image_archiver.util import exclusive_operation_path; "
            "lock=exclusive_operation_path(Path(sys.argv[2])); lock.__enter__(); lock.__exit__(None,None,None)")
    args = [sys.executable, "-c", code, str(Path(__file__).resolve().parents[1] / "src"), str(output)]
    with exclusive_operation_path(output):
        process = subprocess.run(args, capture_output=True, timeout=15)
        assert process.returncode != 0
        assert b"already using" in process.stderr
    assert subprocess.run(args, capture_output=True, timeout=15).returncode == 0


def test_delivery_totals_and_corrupt_final_seal_resume(tmp_path):
    source, _ = _fixture_manifest(tmp_path)
    toolchain = discover_toolchain()
    output = tmp_path / "deliver" / "archive.7z"
    work = tmp_path / "work"
    result = pack_archive(toolchain=toolchain, source=source, output=output, work_root=work,
                          options=PackOptions(full_verify=False, keep_work=True, precomp_intense=False,
                                              dictionary_mb=4, cpu_threads=1), context=OperationContext(echo=False))
    assert result["delivered_bytes"] == sum(path.stat().st_size for path in output.parent.iterdir() if path.is_file())
    assert "LZMA2" in result["container_method"]
    with closing(sqlite3.connect(result["catalog"])) as db:
        total = db.execute("SELECT value FROM delivery_info WHERE key='delivered_bytes_including_reports'").fetchone()[0]
        assert int(total) == result["delivered_bytes"]
    assert "完整逆链验证: False" in Path(result["report"]).read_text(encoding="utf-8")
    inspected = inspect_archive(toolchain, output, work, context=OperationContext(echo=False))
    assert inspected["archive"]["archive_status"] == "container-tested"
    job = Path(result["job_dir"])
    work_archive = job / "archive.7z"
    # Read the actual constant, so the failure targets the sealed container rather than a guessed path.
    from image_archiver.constants import WORK_ARCHIVE_NAME
    work_archive = job / WORK_ARCHIVE_NAME
    data = bytearray(work_archive.read_bytes())
    data[0] ^= 0xFF
    work_archive.write_bytes(data)
    resumed = pack_archive(toolchain=toolchain, resume_job=job, context=OperationContext(echo=False))
    assert resumed["archive"] == str(output)
    assert sha256_file(output) == resumed["sha256"]


def test_resume_after_publish_rename_before_sidecar(tmp_path, monkeypatch):
    import image_archiver.pipeline as pipeline

    source, _ = _fixture_manifest(tmp_path)
    toolchain = discover_toolchain()
    output = tmp_path / "delivered.7z"
    work = tmp_path / "work"
    original_write = pipeline.atomic_write_text

    def fail_sidecar(path, text):
        if path == Path(str(output) + ".sha256"):
            raise OSError("simulated sidecar failure after archive rename")
        return original_write(path, text)

    monkeypatch.setattr(pipeline, "atomic_write_text", fail_sidecar)
    with pytest.raises(StageError, match="simulated sidecar"):
        pack_archive(toolchain=toolchain, source=source, output=output, work_root=work,
                     options=PackOptions(full_verify=False, keep_work=True, precomp_intense=False,
                                         dictionary_mb=4, cpu_threads=1), context=OperationContext(echo=False))
    assert output.is_file()
    job = next(work.glob("job-*"))
    marker = json.loads((job / "publication.json").read_text(encoding="utf-8"))
    assert marker["sha256"] == sha256_file(output)
    monkeypatch.setattr(pipeline, "atomic_write_text", original_write)
    result = pack_archive(toolchain=toolchain, resume_job=job, context=OperationContext(echo=False))
    assert Path(result["report"]).is_file()
