from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from image_archiver.archive_api import PackOptions, pack_archive, verify_archive, restore_archive, inspect_archive
from image_archiver.chunked import _entry_path, _open_bundle, preview_plan
from image_archiver.errors import ImageArchiverError, IntegrityError
from image_archiver.operation import OperationContext
from image_archiver.storage import MIB, volume_key, space_plan
from image_archiver.tools import discover_toolchain
from image_archiver.util import sha256_file


def options(**kwargs):
    return PackOptions(cpu_threads=1, memory_budget_mb=512, dictionary_mb=8, precomp_intense=False,
                       chunk_size_bytes=MIB, **kwargs)


def source_at(tmp_path):
    source = tmp_path / "图片源"
    (source / "空目录" / "空").mkdir(parents=True)
    (source / "图片.bin").write_bytes(os.urandom(1100000))
    (source / "空文件.txt").touch()
    (source / "说明.txt").write_text("源字节不可改变\n", encoding="utf-8")
    return source


def test_blocks_roundtrip_and_resume(tmp_path, monkeypatch):
    chain = discover_toolchain()
    source = source_at(tmp_path)
    original = sha256_file(source / "图片.bin")
    output, work = tmp_path / "delivery.iar", tmp_path / "work"
    context = OperationContext(echo=False)
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "block_committed")
    with pytest.raises(ImageArchiverError, match="Injected test failure after stage block_committed") as interrupted:
        pack_archive(toolchain=chain, source=source, output=output, work_root=work, options=options(), context=context)
    assert "Resume with" in str(interrupted.value)
    assert not output.exists()
    job = next(work.glob("session-*/job-*"))
    part = next(tmp_path.glob(".delivery.iar.partial-*/parts/00000001.7z"))
    first_hash, first_mtime = sha256_file(part), part.stat().st_mtime_ns
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    result = pack_archive(toolchain=chain, resume_job=job, context=context)
    assert result["blocks"] == 2
    final_part = output / "parts" / "00000001.7z"
    assert sha256_file(final_part) == first_hash
    assert final_part.stat().st_mtime_ns == first_mtime
    archive = Path(result["archive"])
    assert inspect_archive(chain, archive, work)["entries"]["files"] == 3
    assert verify_archive(chain, archive, work, full=True, context=context)["full_test"] == "passed"
    destination = tmp_path / "恢复"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "restore_block_committed")
    with pytest.raises(ImageArchiverError, match="checkpoint preserved"):
        restore_archive(chain, archive, destination, work, restore_ads=False, restore_acl=False, context=context)
    assert not (destination / source.name).exists()
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    restored = restore_archive(chain, archive, destination, work, restore_ads=False, restore_acl=False, context=context)
    root = Path(restored["restored_root"])
    assert sha256_file(root / "图片.bin") == original == sha256_file(source / "图片.bin")
    assert (root / "空目录" / "空").is_dir()
    assert (root / "空文件.txt").stat().st_size == 0
    assert pack_archive(toolchain=chain, resume_job=job, context=context)["sha256"] == result["sha256"]
    with final_part.open("r+b") as handle:
        handle.seek(30)
        handle.write(b"BROKEN")
    with pytest.raises(IntegrityError, match="SHA-256 mismatch"):
        verify_archive(chain, archive, work, full=False, context=context)


@pytest.mark.parametrize("name", ["../x", "x/../a", "/x", "C:/x", "x\\..\\a", "x//a", "CON", "dir/a.", "dir/a ", "a:stream", "./x"])
def test_unsafe_manifest_paths(name):
    with pytest.raises(IntegrityError):
        _entry_path(name)


def test_path_index_accepts_sqlite_rows_and_rejects_missing_root(tmp_path):
    from image_archiver.chunked import _validate_path_index
    from image_archiver.manifest import Manifest
    manifest = Manifest(tmp_path / "index.sqlite")
    manifest.create(archive_id="test", root_name="source", options={})
    with pytest.raises(IntegrityError, match="Missing root"):
        _validate_path_index(manifest)
    with manifest.session() as connection:
        connection.execute("INSERT INTO entries(path,kind,size,creation_ns,access_ns,mtime_ns,attributes) VALUES('.', 'dir', 0, 0, 0, 0, 0)")
    _validate_path_index(manifest)


def test_space_plan_deduplicates_volumes(tmp_path):
    roots = [tmp_path / "a", tmp_path / "b"]
    plan = space_plan(100*MIB, 100, tmp_path / "out.iar", roots, 16*MIB)
    assert not plan["cache_pools"][0]["duplicate_volume"]
    assert plan["cache_pools"][1]["duplicate_volume"]
    assert all(p["same_as_output"] for p in plan["cache_pools"])


def test_plan_is_read_only(tmp_path):
    source = source_at(tmp_path)
    work, output = tmp_path / "cache", tmp_path / "delivery.iar"
    result = preview_plan(source, output, [work], MIB)
    assert result["source_bytes"] > MIB
    assert not work.exists() and not output.exists()


def test_cache_failover_only_retries_current_block(tmp_path, monkeypatch):
    from image_archiver import chunked
    from image_archiver.errors import ResourceLimitError
    chain = discover_toolchain()
    source = tmp_path / "source"
    source.mkdir()
    (source / "small.bin").write_bytes(b"abc"*1000)
    first, second = tmp_path / "first", tmp_path / "second"
    original = chunked._encode_block
    seen = []
    def encode(*args, **kwargs):
        work = args[3]
        seen.append(work.parent)
        if len(seen) == 1:
            (work / "payload.tar").write_bytes(b"partial")
            raise ResourceLimitError("simulated cache pressure")
        return original(*args, **kwargs)
    monkeypatch.setattr(chunked, "_encode_block", encode)
    result = pack_archive(toolchain=chain, source=source, output=tmp_path / "out.iar", work_root=first,
                          options=options(cache_roots=(str(first), str(second))), context=OperationContext(echo=False))
    assert [path.parent for path in seen] == [first, second]
    assert all(path.name.startswith("session-") for path in seen)
    assert result["full_verify"]
    assert not list(first.glob("session-*/ia-block-*")) and not list(second.glob("session-*/ia-block-*"))


@pytest.mark.parametrize("fault", ["block_published", "bundle_published"])
def test_publication_crash_windows(tmp_path, monkeypatch, fault):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_bytes(b"preserve")
    chain = discover_toolchain()
    work = tmp_path / "work"
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", fault)
    with pytest.raises(ImageArchiverError):
        pack_archive(toolchain=chain, source=source, output=tmp_path / "out.iar", work_root=work,
                     options=options(), context=OperationContext(echo=False))
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    result = pack_archive(toolchain=chain, resume_job=next(work.glob("session-*/job-*")), context=OperationContext(echo=False))
    assert result["full_verify"]
    assert verify_archive(chain, Path(result["archive"]), work, full=True, context=OperationContext(echo=False))["full_test"] == "passed"


def test_mixed_image_formats_metadata_and_empty_archive(tmp_path):
    from PIL import Image
    chain = discover_toolchain()
    source = tmp_path / "mixed"
    source.mkdir()
    image = Image.new("RGB", (64, 64), (90, 120, 230))
    for suffix in ("png", "jpg", "gif", "webp", "bmp", "tiff"):
        image.save(source / ("原名." + suffix))
    source_hashes = {p.name: sha256_file(p) for p in source.iterdir()}
    work = tmp_path / "work"
    result = pack_archive(toolchain=chain, source=source, output=tmp_path / "mixed.iar", work_root=work,
                          options=options(), context=OperationContext(echo=False))
    restored = restore_archive(chain, Path(result["archive"]), tmp_path / "restored", work,
                               restore_ads=False, restore_acl=False, context=OperationContext(echo=False))
    assert {p.name: sha256_file(p) for p in Path(restored["restored_root"]).iterdir()} == source_hashes
    empty = tmp_path / "empty"
    empty.mkdir()
    result = pack_archive(toolchain=chain, source=empty, output=tmp_path / "empty.iar", work_root=work,
                          options=options(), context=OperationContext(echo=False))
    restored = restore_archive(chain, Path(result["archive"]), tmp_path / "empty-restored", work,
                               restore_ads=False, restore_acl=False, context=OperationContext(echo=False))
    assert list(Path(restored["restored_root"]).iterdir()) == []


@pytest.mark.parametrize("fault", ["restore_content_published", "restore_before_metadata", "restore_after_metadata"])
def test_readonly_metadata_publication_resume(tmp_path, monkeypatch, fault):
    from image_archiver.ntfs import set_file_attributes
    chain = discover_toolchain()
    source = tmp_path / "readonly-source"
    source.mkdir()
    original = source / "read-only.txt"
    original.write_bytes(b"unique precious content")
    set_file_attributes(original, 1)
    work = tmp_path / "work"
    try:
        packed = pack_archive(toolchain=chain, source=source, output=tmp_path / "readonly.iar", work_root=work,
                              options=options(), context=OperationContext(echo=False))
        monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", fault)
        with pytest.raises(ImageArchiverError):
            restore_archive(chain, Path(packed["archive"]), tmp_path / "restored", work,
                            restore_ads=False, restore_acl=False, context=OperationContext(echo=False))
        monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
        restored = restore_archive(chain, Path(packed["archive"]), tmp_path / "restored", work,
                                   restore_ads=False, restore_acl=False, context=OperationContext(echo=False))
        file = Path(restored["restored_root"]) / original.name
        assert sha256_file(file) == sha256_file(original)
        if os.name == "nt":
            assert file.stat().st_file_attributes & 1
        set_file_attributes(file, 0x80)
    finally:
        set_file_attributes(original, 0x80)


@pytest.mark.parametrize("name", ["", ":$DATA", "::$DATA", "foo:$DATA", "../x", "x\\y", "$DATA", "x\0y"])
def test_ads_cannot_alias_main_data(tmp_path, name):
    from image_archiver.ntfs import write_named_stream
    file = tmp_path / "file.txt"
    file.write_bytes(b"original")
    with pytest.raises(ImageArchiverError):
        write_named_stream(file, name, b"damaged")
    assert file.read_bytes() == b"original"


def test_expansion_fallback_is_recorded_and_reversible(tmp_path, monkeypatch):
    from image_archiver import chunked
    from image_archiver.errors import ResourceLimitError
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_bytes(b"still exact"*100)
    original_run = chunked._run
    def limited(*args, **kwargs):
        if args[1].endswith("_precomp"):
            raise ResourceLimitError("injected expansion ceiling")
        return original_run(*args, **kwargs)
    monkeypatch.setattr(chunked, "_run", limited)
    chain, work = discover_toolchain(), tmp_path / "work"
    packed = pack_archive(toolchain=chain, source=source, output=tmp_path / "out.iar", work_root=work,
                          options=options(), context=OperationContext(echo=False))
    inspected = inspect_archive(chain, Path(packed["archive"]), work)
    record = json.loads(inspected["blocks"][0]["record_json"])
    assert record["recipe"] == "tar-7z" and record["verified"]
    assert verify_archive(chain, Path(packed["archive"]), work, full=True, context=OperationContext(echo=False))["full_test"] == "passed"
