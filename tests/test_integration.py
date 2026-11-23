from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from image_archiver.errors import IntegrityError, StageError
from image_archiver.pipeline import (
    PackOptions,
    benchmark_source,
    inspect_archive,
    pack_archive,
    restore_archive,
    verify_archive,
)
from image_archiver.ntfs import get_dacl_sddl
from image_archiver.operation import OperationContext
from image_archiver.tools import discover_toolchain


TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.fixture(scope="module")
def toolchain():
    return discover_toolchain()


def make_source(root: Path) -> Path:
    source = root / "相册-测试"
    (source / "空目录" / "第二层").mkdir(parents=True)
    (source / "截图").mkdir()
    for index in range(8):
        (source / "截图" / f"图片-{index:02d}.png").write_bytes(TINY_PNG)
    note = source / "说明 文档.txt"
    note.write_text("无损归档\n特殊字符 [] # !\n", encoding="utf-8")
    stamp = 1_700_000_000_123_456_700
    os.utime(note, ns=(stamp, stamp))
    if os.name == "nt":
        with open(f"{note}:custom.meta", "wb") as handle:
            handle.write(b"custom-stream")
        with open(f"{note}:Zone.Identifier", "wb") as handle:
            handle.write(b"[ZoneTransfer]\r\nZoneId=3\r\n")
    return source


def test_pack_verify_inspect_restore(toolchain, tmp_path):
    source = make_source(tmp_path)
    work = tmp_path / "work"
    output = tmp_path / "deliverable.7z"
    result = pack_archive(
        toolchain=toolchain,
        source=source,
        output=output,
        work_root=work,
        options=PackOptions(ntfs_metadata="full", full_verify=True),
    )
    archive = Path(result["archive"])
    assert archive.name == "deliverable.7z"
    assert archive.is_file()
    assert Path(str(archive) + ".sha256").is_file()

    inspected = inspect_archive(toolchain, archive, work)
    assert inspected["archive"]["root_name"] == source.name
    assert inspected["entries"]["files"] == 9
    assert inspected["entries"]["streams"] == (1 if os.name == "nt" else 0)
    assert inspected["archive"]["archive_status"] == "verified"

    assert verify_archive(toolchain, archive, work, full=False)["quick_test"] == "passed"
    assert verify_archive(toolchain, archive, work, full=True)["full_test"] == "passed"

    destination = tmp_path / "恢复位置"
    restored = restore_archive(
        toolchain,
        archive,
        destination,
        work,
        restore_ads=True,
        restore_acl=True,
    )
    restored_root = Path(restored["restored_root"])
    assert restored["integrity"]["hash_mismatches"] == 0
    restored_note = restored_root / "说明 文档.txt"
    assert restored_note.read_text(encoding="utf-8").startswith("无损归档")
    if os.name == "nt":
        with open(f"{restored_note}:custom.meta", "rb") as handle:
            assert handle.read() == b"custom-stream"
        assert not Path(f"{restored_note}:Zone.Identifier").exists()
        assert get_dacl_sddl(restored_note) == get_dacl_sddl(source / "说明 文档.txt")
    assert abs(restored_note.stat().st_mtime_ns - (source / "说明 文档.txt").stat().st_mtime_ns) <= 100

    sidecar = Path(str(archive) + ".sha256")
    sidecar.write_text(f"{'0' * 64}  {archive.name}\n", encoding="ascii")
    with pytest.raises(IntegrityError):
        restore_archive(
            toolchain,
            archive,
            tmp_path / "sidecar-mismatch-restore",
            work,
            restore_ads=False,
            restore_acl=False,
        )


def test_resume_after_injected_failure(toolchain, tmp_path, monkeypatch):
    source = make_source(tmp_path)
    work = tmp_path / "resume-work"
    output = tmp_path / "resume-output.7z"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "precomp")
    with pytest.raises(StageError):
        pack_archive(
            toolchain=toolchain,
            source=source,
            output=output,
            work_root=work,
            options=PackOptions(full_verify=True, keep_work=True),
        )
    jobs = list(work.glob("job-*"))
    assert len(jobs) == 1
    assert (jobs[0] / "payload.pcf").is_file()

    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    result = pack_archive(toolchain=toolchain, resume_job=jobs[0])
    assert Path(result["archive"]).is_file()
    assert verify_archive(toolchain, Path(result["archive"]), work, full=True)["full_test"] == "passed"


def test_corruption_is_detected(toolchain, tmp_path):
    source = make_source(tmp_path)
    work = tmp_path / "corrupt-work"
    result = pack_archive(
        toolchain=toolchain,
        source=source,
        output=tmp_path / "healthy.7z",
        work_root=work,
        options=PackOptions(full_verify=False),
    )
    archive = Path(result["archive"])
    corrupt = tmp_path / "corrupt.7z"
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    corrupt.write_bytes(data)
    with pytest.raises((IntegrityError, StageError)):
        verify_archive(toolchain, corrupt, work, full=False)


def test_benchmark_has_all_profiles(toolchain, tmp_path):
    source = make_source(tmp_path)
    report = benchmark_source(toolchain, source, tmp_path / "bench-output", tmp_path / "bench-work")
    assert {item["name"] for item in report["results"]} == {
        "tar_7z",
        "tar_srep_7z",
        "tar_precomp_7z",
        "tar_precomp_srep_7z",
    }
    assert all(Path(item["archive"]).is_file() for item in report["results"])


def test_verified_volume_delivery_round_trip(toolchain, tmp_path):
    source = tmp_path / "volume-source"
    source.mkdir()
    payload = source / "payload.bin"
    payload.write_bytes(os.urandom(2_300_000))
    work = tmp_path / "volume-work"
    output = tmp_path / "delivery.7z"
    result = pack_archive(
        toolchain=toolchain,
        source=source,
        output=output,
        work_root=work,
        options=PackOptions(
            full_verify=True,
            cpu_threads=2,
            memory_budget_mb=512,
            dictionary_mb=16,
            compression_level=7,
            srep_accelerator=1,
            volume_size_bytes=1024 * 1024,
        ),
    )
    descriptor = Path(result["volume_descriptor"])
    assert not output.exists()
    assert descriptor.is_file()
    assert len(result["volumes"]) >= 2
    volume_data = json.loads(descriptor.read_text(encoding="utf-8"))
    assert volume_data["archive_sha256"] == result["sha256"]

    inspected = inspect_archive(toolchain, descriptor, work)
    tool_parameters = {row["name"]: json.loads(row["parameters_json"]) for row in inspected["tools"]}
    assert "-mmt=2" in tool_parameters["7-Zip"]
    assert "-md=16m" in tool_parameters["7-Zip"]
    assert "-mem512mb" in tool_parameters["SREP"]
    assert verify_archive(toolchain, descriptor, work, full=True)["full_test"] == "passed"

    destination = tmp_path / "volume-restore"
    restored = restore_archive(
        toolchain,
        descriptor,
        destination,
        work,
        restore_ads=False,
        restore_acl=False,
    )
    restored_payload = Path(restored["restored_root"]) / payload.name
    assert restored_payload.read_bytes() == payload.read_bytes()

    corrupt_part = Path(result["volumes"][-1])
    corrupt_data = bytearray(corrupt_part.read_bytes())
    corrupt_data[len(corrupt_data) // 2] ^= 0xFF
    corrupt_part.write_bytes(corrupt_data)
    with pytest.raises(IntegrityError):
        verify_archive(toolchain, descriptor, work, full=False)


def test_callback_cancellation_preserves_resumable_job(toolchain, tmp_path):
    source = make_source(tmp_path)
    work = tmp_path / "cancel-work"
    output = tmp_path / "cancel-output.7z"
    context = OperationContext(echo=False)

    def cancel_at_precomp(event):
        if event.get("event") == "stage_started" and event.get("stage") == "precomp":
            context.cancel()

    context.callback = cancel_at_precomp
    with pytest.raises(StageError, match="Resume with"):
        pack_archive(
            toolchain=toolchain,
            source=source,
            output=output,
            work_root=work,
            options=PackOptions(full_verify=True, keep_work=True),
            context=context,
        )
    jobs = list(work.glob("job-*"))
    assert len(jobs) == 1
    result = pack_archive(toolchain=toolchain, resume_job=jobs[0], context=OperationContext(echo=False))
    assert Path(result["archive"]).is_file()
