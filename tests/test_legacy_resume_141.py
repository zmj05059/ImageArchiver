from __future__ import annotations

import io
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import image_archiver.pipeline as pipeline
from image_archiver.constants import MANIFEST_NAME, PAYLOAD_PCF, PAYLOAD_TAR, RESTORE_README_NAME, WORK_ARCHIVE_NAME
from image_archiver.errors import IntegrityError, StageError
from image_archiver.manifest import Manifest
from image_archiver.operation import OperationContext
from image_archiver.tools import discover_toolchain
from image_archiver.util import sha256_file


@pytest.fixture(scope="module")
def toolchain():
    return discover_toolchain()


def source_tree(tmp_path: Path) -> Path:
    source = tmp_path / "photo-source"
    (source / "空目录" / "second").mkdir(parents=True)
    (source / "原始名称.bin").write_bytes(b"original-photo-bytes\0" * 300)
    return source


def small_options() -> pipeline.PackOptions:
    return pipeline.PackOptions(full_verify=True, keep_work=True, precomp_intense=False,
                                dictionary_mb=4, cpu_threads=1, memory_budget_mb=256)


@pytest.mark.parametrize("stop_after", ["outer_7z", "roundtrip_restore_srep", "roundtrip_restore_precomp", "seal_manifest"])
def test_resume_keeps_completed_compression_and_reverse_checkpoints(toolchain, tmp_path, monkeypatch, stop_after):
    source = source_tree(tmp_path)
    original_hash = sha256_file(source / "原始名称.bin")
    work, output = tmp_path / "work", tmp_path / "archive.7z"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", stop_after)
    with pytest.raises(StageError, match="Resume with"):
        pipeline.pack_archive(toolchain=toolchain, source=source, output=output, work_root=work,
                              options=small_options(), context=OperationContext(echo=False))
    job = next(work.glob("job-*"))
    # Model the failed legacy Precomp output without modifying any real photo job.
    if stop_after == "roundtrip_restore_srep":
        (job / "roundtrip" / PAYLOAD_TAR).write_bytes(b"untrusted partial TAR")
    events = []
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    result = pipeline.pack_archive(toolchain=toolchain, resume_job=job,
                                   context=OperationContext(echo=False, callback=events.append))
    started = {event.get("stage") for event in events if event["event"] == "stage_started"}
    assert "outer_7z" not in started
    if stop_after in {"roundtrip_restore_srep", "roundtrip_restore_precomp", "seal_manifest"}:
        assert "roundtrip_extract_7z" not in started
        assert "roundtrip_restore_srep" not in started
    if stop_after in {"roundtrip_restore_precomp", "seal_manifest"}:
        assert "roundtrip_restore_precomp" not in started
    assert "roundtrip_extract_tar" not in started
    assert sha256_file(source / "原始名称.bin") == original_hash
    assert not (job / "roundtrip").exists()
    assert pipeline.verify_archive(toolchain, Path(result["archive"]), work, full=True,
                                   context=OperationContext(echo=False))["full_test"] == "passed"


def test_legacy_metadata_update_without_hash_does_not_recompress(toolchain, tmp_path, monkeypatch):
    source = source_tree(tmp_path)
    work = tmp_path / "work"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "outer_7z")
    with pytest.raises(StageError):
        pipeline.pack_archive(toolchain=toolchain, source=source, output=tmp_path / "archive.7z", work_root=work,
                              options=small_options(), context=OperationContext(echo=False))
    job = next(work.glob("job-*"))
    manifest = Manifest(job / MANIFEST_NAME)
    readme = job / RESTORE_README_NAME
    pipeline._write_restore_readme(readme, manifest.info())
    pipeline._embed_manifest(toolchain, job / WORK_ARCHIVE_NAME, manifest.path, readme, job,
                             OperationContext(echo=False))
    assert sha256_file(job / WORK_ARCHIVE_NAME) != manifest.stage("outer_7z")["output_sha256"]
    original_stream = pipeline._archived_payload_sha256
    streamed = []

    def track_stream(*args):
        streamed.append(True)
        return original_stream(*args)

    monkeypatch.setattr(pipeline, "_archived_payload_sha256", track_stream)
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    events = []
    pipeline.pack_archive(toolchain=toolchain, resume_job=job,
                          context=OperationContext(echo=False, callback=events.append))
    assert streamed == [True]
    assert not any(event.get("stage") == "outer_7z" and event["event"] == "stage_started" for event in events)


def test_corrupt_reverse_checkpoint_is_never_reused(toolchain, tmp_path, monkeypatch):
    source = source_tree(tmp_path)
    work = tmp_path / "work"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "roundtrip_restore_srep")
    with pytest.raises(StageError):
        pipeline.pack_archive(toolchain=toolchain, source=source, output=tmp_path / "archive.7z", work_root=work,
                              options=small_options(), context=OperationContext(echo=False))
    job = next(work.glob("job-*"))
    pcf = job / "roundtrip" / PAYLOAD_PCF
    data = bytearray(pcf.read_bytes())
    data[-1] ^= 0xFF
    pcf.write_bytes(data)
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    events = []
    pipeline.pack_archive(toolchain=toolchain, resume_job=job,
                          context=OperationContext(echo=False, callback=events.append))
    started = {event.get("stage") for event in events if event["event"] == "stage_started"}
    assert "roundtrip_restore_srep" in started
    assert "outer_7z" not in started


def test_metadata_update_budgets_entire_container_before_launch(tmp_path, monkeypatch):
    archive, manifest, readme = tmp_path / "archive.7z", tmp_path / MANIFEST_NAME, tmp_path / RESTORE_README_NAME
    archive.write_bytes(b"archive")
    manifest.write_bytes(b"manifest")
    readme.write_bytes(b"readme")
    monkeypatch.setattr(pipeline.shutil, "disk_usage", lambda path: SimpleNamespace(free=512 * 1024 * 1024))
    monkeypatch.setattr(pipeline, "_run_raw", lambda *args, **kwargs: pytest.fail("must reject before launching 7z u"))
    with pytest.raises(StageError, match="full-container temporary copy"):
        pipeline._embed_manifest(SimpleNamespace(), archive, manifest, readme, tmp_path)
    assert archive.read_bytes() == b"archive"


def test_forecast_includes_reverse_and_update_and_warns_not_guarantee():
    report = pipeline.legacy_space_forecast(54 * 1024**3, full_verify=True, split_delivery=True)
    assert report["kind"] == "planning-estimate-not-guarantee"
    assert "reverse_precomp" in report["phases"]
    assert report["work_peak_bytes"] > max(report["phases"].values())
    assert report["output_additional_bytes"] > report["phases"]["metadata_update"]
    assert "exceed" in report["warning"]


def test_ads_budget_is_enforced_before_reading_stream(tmp_path, monkeypatch):
    source = source_tree(tmp_path)
    manifest = Manifest(tmp_path / MANIFEST_NAME)
    manifest.create(archive_id="test", root_name=source.name, options={})
    monkeypatch.setattr(pipeline, "enumerate_named_streams", lambda path: [("metadata", 9)])
    monkeypatch.setattr(pipeline, "read_named_stream", lambda *args: pytest.fail("must not allocate oversized ADS"))
    with pytest.raises(pipeline.ImageArchiverError, match="8-byte memory budget"):
        pipeline.scan_source(source, manifest, ntfs_metadata="ads", include_zone_identifier=False,
                             max_stream_bytes_total=8, context=OperationContext(echo=False))


def test_ads_budget_counts_all_streams(tmp_path, monkeypatch):
    source = source_tree(tmp_path)
    manifest = Manifest(tmp_path / MANIFEST_NAME)
    manifest.create(archive_id="test", root_name=source.name, options={})
    monkeypatch.setattr(pipeline, "enumerate_named_streams", lambda path: [("one", 5), ("two", 5)])
    reads = []

    def read_stream(path, name):
        reads.append(name)
        return b"12345"

    monkeypatch.setattr(pipeline, "read_named_stream", read_stream)
    with pytest.raises(pipeline.ImageArchiverError, match="8-byte memory budget"):
        pipeline.scan_source(source, manifest, ntfs_metadata="ads", include_zone_identifier=False,
                             max_stream_bytes_total=8, context=OperationContext(echo=False))
    assert reads == ["one"]


@pytest.mark.parametrize("defect", ["missing-empty-directory", "wrong-bytes", "extra-file"])
def test_streaming_tar_comparison_rejects_missing_dirs_and_content_errors(tmp_path, defect):
    source = source_tree(tmp_path)
    manifest = Manifest(tmp_path / MANIFEST_NAME)
    manifest.create(archive_id="test", root_name=source.name, options={})
    pipeline.scan_source(source, manifest, ntfs_metadata="none", include_zone_identifier=False,
                          context=OperationContext(echo=False))
    tar = tmp_path / "test.tar"
    with tarfile.open(tar, "w") as archive:
        for path in [source, *source.rglob("*")]:
            if defect == "missing-empty-directory" and path.name == "second":
                continue
            if defect == "wrong-bytes" and path.is_file():
                info = archive.gettarinfo(str(path), arcname=path.relative_to(source.parent).as_posix())
                archive.addfile(info, io.BytesIO(b"x" * info.size))
            else:
                archive.add(path, arcname=path.relative_to(source.parent).as_posix(), recursive=False)
        if defect == "extra-file":
            archive.addfile(tarfile.TarInfo(source.name + "/extra.bin"), io.BytesIO(b""))
    with pytest.raises(IntegrityError):
        pipeline.compare_tar_content(manifest, tar, OperationContext(echo=False))
