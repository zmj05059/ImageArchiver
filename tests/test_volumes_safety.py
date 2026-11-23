from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from image_archiver import volumes
from image_archiver.errors import IntegrityError, UnsafePathError
from image_archiver.operation import OperationCancelled, OperationContext


MIB = 1024 * 1024


def _legacy_delivery(root: Path, payload: bytes = b"legacy bytes"):
    archive = root / "album.7z"
    part = root / "album.7z.001"
    part.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest().upper()
    data = {"format": volumes.VOLUME_FORMAT, "format_version": 1, "archive_name": archive.name, "archive_size": len(payload), "archive_sha256": digest, "volume_size": MIB, "parts": [{"name": part.name, "size": len(payload), "sha256": digest}]}
    descriptor = volumes.descriptor_path_for(archive)
    descriptor.write_text(json.dumps(data), encoding="utf-8")
    sidecar = Path(str(descriptor) + ".sha256")
    sidecar.write_text(hashlib.sha256(descriptor.read_bytes()).hexdigest(), encoding="ascii")
    return archive, descriptor, part, data


def test_legacy_descriptor_and_first_part_round_trip(tmp_path):
    _, descriptor, part, data = _legacy_delivery(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    assert volumes.load_descriptor(part)[1] == data
    with volumes.materialized_archive(descriptor, work) as archive:
        assert archive.read_bytes() == b"legacy bytes"
    assert list(work.iterdir()) == []


def test_successful_overwrite_preserves_legacy_and_first_volume(tmp_path):
    archive, descriptor, legacy_part, _ = _legacy_delivery(tmp_path)
    original_descriptor = descriptor.read_bytes()
    payload = b"new data!" * 160_000
    archive.write_bytes(payload)
    result = volumes.split_archive(archive, MIB, overwrite=True)
    assert not archive.exists()
    assert legacy_part.read_bytes() == b"legacy bytes"
    assert Path(result["retained_previous_descriptor"]).read_bytes() == original_descriptor
    first = Path(result["volumes"][0])
    assert first.name != legacy_part.name
    assert volumes.load_descriptor(first)[1]["archive_sha256"] == hashlib.sha256(payload).hexdigest().upper()
    work = tmp_path / "work"
    work.mkdir()
    with volumes.materialized_archive(first, work) as restored:
        assert restored.read_bytes() == payload
    with volumes.materialized_archive(Path(result["retained_previous_descriptor"]), work) as restored:
        assert restored.read_bytes() == b"legacy bytes"
    with volumes.materialized_archive(legacy_part, work) as restored:
        assert restored.read_bytes() == b"legacy bytes"


@pytest.mark.parametrize("failure", ["cancel_first_part", "write_descriptor", "commit_descriptor"])
def test_failure_retains_old_delivery_and_cleans_only_new_generation(tmp_path, monkeypatch, failure):
    archive, descriptor, old_part, _ = _legacy_delivery(tmp_path)
    sidecar = Path(str(descriptor) + ".sha256")
    old_bytes = descriptor.read_bytes(), sidecar.read_bytes(), old_part.read_bytes()
    archive.write_bytes(b"new data" * 300_000)
    before = set(tmp_path.iterdir())
    context = OperationContext(echo=False)
    if failure == "cancel_first_part":
        context.callback = lambda event: context.cancel() if event.get("event") == "stage_progress" else None
    elif failure == "write_descriptor":
        original_write = volumes._write_new
        def failed_write(path, data, created):
            original_write(path, data, created)
            raise OSError("injected descriptor write failure")
        monkeypatch.setattr(volumes, "_write_new", failed_write)
    else:
        original_replace = volumes.os.replace
        def failed_replace(source, target):
            if Path(target) == descriptor:
                raise OSError("injected descriptor commit failure")
            return original_replace(source, target)
        monkeypatch.setattr(volumes.os, "replace", failed_replace)
    with pytest.raises((OSError, OperationCancelled)):
        volumes.split_archive(archive, MIB, context=context, overwrite=True)
    assert old_bytes == (descriptor.read_bytes(), sidecar.read_bytes(), old_part.read_bytes())
    assert archive.exists()
    assert set(tmp_path.iterdir()) - before == {Path(str(archive) + ".volumes.lock")}
    assert volumes.load_descriptor(descriptor)[1]["archive_size"] == len(b"legacy bytes")


def test_sidecar_commit_failure_keeps_valid_new_delivery(tmp_path, monkeypatch):
    archive, descriptor, _, _ = _legacy_delivery(tmp_path)
    archive.write_bytes(b"new data" * 200_000)
    sidecar = Path(str(descriptor) + ".sha256")
    original_replace = volumes.os.replace
    def failed_replace(source, target):
        if Path(target) == sidecar:
            raise OSError("injected sidecar failure")
        return original_replace(source, target)
    monkeypatch.setattr(volumes.os, "replace", failed_replace)
    result = volumes.split_archive(archive, MIB, overwrite=True)
    assert result["warnings"]
    assert volumes.load_descriptor(descriptor)[1]["archive_sha256"] == result["sha256"]
    assert not sidecar.exists()


@pytest.mark.parametrize("mutation", [
    lambda data: data.update(archive_size=-1),
    lambda data: data.update(archive_size=True),
    lambda data: data.update(archive_size=2**80),
    lambda data: data.update(archive_sha256="z" * 64),
    lambda data: data.update(parts=["not a record"]),
    lambda data: data["parts"][0].update(name="../escape"),
    lambda data: data["parts"][0].update(name="C:alternate"),
    lambda data: data["parts"][0].update(name="NUL.txt"),
    lambda data: data["parts"][0].update(name="trailing."),
    lambda data: data["parts"][0].update(name="bad\x00name"),
    lambda data: data["parts"][0].update(size=1.5),
    lambda data: data["parts"].append(copy.deepcopy(data["parts"][0])),
])
def test_untrusted_descriptor_rejected(tmp_path, mutation):
    _, descriptor, _, data = _legacy_delivery(tmp_path)
    Path(str(descriptor) + ".sha256").unlink()
    mutation(data)
    descriptor.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises((IntegrityError, UnsafePathError)):
        volumes.load_descriptor(descriptor)


def test_more_than_999_parts_is_valid_and_numeric_order_preserved(tmp_path):
    _, descriptor, _, data = _legacy_delivery(tmp_path)
    Path(str(descriptor) + ".sha256").unlink()
    data["parts"] = [{"name": f"album.7z.{index:03d}", "size": 1, "sha256": "A" * 64} for index in range(1, 1002)]
    data["archive_size"] = 1001
    descriptor.write_text(json.dumps(data), encoding="utf-8")
    loaded = volumes.load_descriptor(descriptor)[1]
    assert loaded["parts"][999]["name"] == "album.7z.1000"


def test_reconstruction_cancellation_cleans_partial_output(tmp_path):
    _, descriptor, _, _ = _legacy_delivery(tmp_path, b"x" * MIB)
    work = tmp_path / "work"
    work.mkdir()
    context = OperationContext(echo=False)
    context.callback = lambda event: context.cancel() if event.get("event") == "stage_progress" else None
    # A cancellation arriving after a single part is read must still take effect.
    with pytest.raises(OperationCancelled):
        with volumes.materialized_archive(descriptor, work, context=context):
            pytest.fail("Cancelled reconstruction must not yield an output")
    assert list(work.iterdir()) == []


def test_regular_file_rejects_reparse_attribute(tmp_path, monkeypatch):
    part = tmp_path / "part.001"
    part.write_bytes(b"data")
    real = part.lstat()
    class ReparseStat:
        st_mode = real.st_mode
        st_file_attributes = 0x400
    monkeypatch.setattr(Path, "lstat", lambda self: ReparseStat())
    with pytest.raises(UnsafePathError, match="reparse"):
        volumes._regular_file(part)


def test_same_delivery_resume_is_idempotent_without_overwrite(tmp_path):
    archive, descriptor, part, _ = _legacy_delivery(tmp_path)
    archive.write_bytes(b"legacy bytes")
    original = descriptor.read_bytes()
    result = volumes.split_archive(archive, MIB)
    assert result["reused"] is True
    assert result["volumes"] == [str(part)]
    assert descriptor.read_bytes() == original
    assert not archive.exists()


def test_same_size_corrupt_old_part_is_not_reused_or_deleted(tmp_path):
    archive, descriptor, part, _ = _legacy_delivery(tmp_path)
    archive.write_bytes(b"legacy bytes")
    part.write_bytes(b"broken bytes")
    with pytest.raises(UnsafePathError, match="already exists"):
        volumes.split_archive(archive, MIB)
    assert part.read_bytes() == b"broken bytes"
    assert archive.exists()
