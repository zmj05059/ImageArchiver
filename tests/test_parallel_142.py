from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_archiver import chunked
from image_archiver.archive_api import ArchiveOptions, pack_archive, restore_archive, verify_archive
from image_archiver.block_scheduler import ordered_batch, reserve_batch, worker_policy
from image_archiver.errors import ImageArchiverError
from image_archiver.manifest import Manifest
from image_archiver.operation import OperationContext, OperationCancelled
from image_archiver.performance import PerformanceOptions, ResourceSnapshot
from image_archiver.storage import MIB, scratch_budget
from image_archiver.tools import discover_toolchain
from image_archiver.util import sha256_file


@pytest.mark.parametrize("requested,expected", [(0, 2), (2, 2), (1, 1)])
def test_decoder_workers_ignore_encoder_sentinel(requested, expected):
    resources = ResourceSnapshot(8, 32768, 16384)
    workers, actual, report = worker_policy(requested,
        PerformanceOptions(cpu_threads=1, memory_budget_mb=8192, dictionary_mb=8),
        decoding=True, decoder_mb=128, resources=resources)
    assert workers == expected
    assert actual.memory_budget_mb * workers <= report["global_memory_budget_mb"]
    assert actual.cpu_threads * workers <= 7


def test_decoder_workers_share_srep_cap_and_host_dictionary_admission():
    workers, actual, policy = worker_policy(8, PerformanceOptions(memory_budget_mb=1024),
        decoding=True, decoder_mb=128, resources=ResourceSnapshot(8, 32768, 16384))
    assert workers == 4  # Four SREP allowances of 256; host must admit 4 * 384.
    assert actual.memory_budget_mb == 256
    assert policy["aggregate_srep_budget_mb"] == 1024
    assert policy["aggregate_host_admission_mb"] == 1536
    assert policy["aggregate_host_admission_mb"] <= policy["safe_host_memory_mb"]
    with pytest.raises(ImageArchiverError, match="No block worker"):
        worker_policy(2, PerformanceOptions(memory_budget_mb=256), decoding=True, decoder_mb=128,
                      resources=ResourceSnapshot(8, 32768, 400))


def test_legacy_256_decode_policy_keeps_exact_srep_argument_on_capable_host():
    workers, actual, policy = worker_policy(2, PerformanceOptions(memory_budget_mb=256),
        decoding=True, decoder_mb=128, resources=ResourceSnapshot(8, 32768, 16384))
    assert workers == 1  # Do not silently multiply the caller's SREP budget.
    assert actual.srep_restore_args() == ["-d", "-mem256mb"]
    assert policy["requested_memory_budget_mb"] == policy["aggregate_srep_budget_mb"] == 256
    assert policy["per_worker_decoder_requirement_mb"] == 384
    assert policy["aggregate_host_admission_mb"] == 384
    assert policy["global_memory_budget_mb"] == 256  # Compatibility key: SREP policy, not a hard process cap.
    assert "SREP" in policy["memory_policy_scope"]


def test_decoder_peak_is_max_of_sequential_stages_not_sum():
    # Safe host memory is 385 MiB; 128 dictionary + 256 allowance fits one
    # decoder, whereas the incorrect 256 + 384 stage sum would reject it.
    workers, actual, policy = worker_policy(2, PerformanceOptions(memory_budget_mb=256),
        decoding=True, decoder_mb=128, resources=ResourceSnapshot(8, 32768, 513))
    assert workers == 1 and actual.memory_budget_mb == 256
    assert policy["safe_host_memory_mb"] == 385
    assert policy["aggregate_host_admission_mb"] == 384
    with pytest.raises(ImageArchiverError, match="No block worker"):
        worker_policy(1, PerformanceOptions(memory_budget_mb=256), decoding=True, decoder_mb=128,
                      resources=ResourceSnapshot(8, 32768, 511))


def test_pack_worker_memory_and_threads_are_not_multiplied():
    workers, actual, report = worker_policy(2,
        PerformanceOptions(cpu_threads=4, memory_budget_mb=2048, dictionary_mb=16),
        resources=ResourceSnapshot(8, 32768, 16384))
    assert workers == 2
    assert actual.cpu_threads == 2 and actual.memory_budget_mb == 1024
    assert actual.dictionary_mb == 16
    assert actual.estimated_seven_zip_memory_mb() <= actual.memory_budget_mb
    assert report["resource_policy_is_hard_limit"] is False


@pytest.mark.parametrize("value", [-1, 9, True, 1.5])
def test_invalid_worker_values_are_rejected(value):
    with pytest.raises(ImageArchiverError, match="workers"):
        worker_policy(value, PerformanceOptions())


def test_volume_aliases_do_not_multiply_cache_capacity(tmp_path, monkeypatch):
    from image_archiver import block_scheduler as scheduler
    needed = scratch_budget(MIB)
    monkeypatch.setattr(scheduler, "volume_key", lambda path: "output" if path.name == "destination" else "one-disk")
    monkeypatch.setattr(scheduler.shutil, "disk_usage", lambda path: SimpleNamespace(free=needed + needed // 2))
    items = [{"id": 1, "raw_bytes": MIB}, {"id": 2, "raw_bytes": MIB}]
    slots = reserve_batch(items, [tmp_path / "cache-a", tmp_path / "cache-b"],
                          tmp_path / "destination" / "archive.iar", 0, limit=2)
    assert len(slots) == 1


def test_ordered_results_even_when_second_worker_finishes_first():
    both = threading.Barrier(2)
    completion = []
    def execute(item, context):
        both.wait(timeout=5)
        if item == 1:
            time.sleep(0.1)
        completion.append(item)
        return item * 10
    with ordered_batch([1, 2], execute, OperationContext(echo=False)) as results:
        assert list(results) == [(1, 10), (2, 20)]
    assert completion == [2, 1]


def test_later_worker_failure_cancels_slow_earlier_worker_and_joins():
    both = threading.Barrier(2)
    stopped = threading.Event()
    def execute(item, context):
        both.wait(timeout=5)
        if item == 2:
            raise ImageArchiverError("injected worker failure")
        try:
            while True:
                context.check_cancelled()
                time.sleep(0.005)
        finally:
            stopped.set()
    with pytest.raises(ImageArchiverError, match="injected worker failure"):
        with ordered_batch([1, 2], execute, OperationContext(echo=False)) as results:
            list(results)
    assert stopped.is_set()


def test_consumer_error_cancels_remaining_workers():
    active = threading.Event()
    stopped = threading.Event()
    def execute(item, context):
        if item == 1:
            active.wait(timeout=5)
            return 1
        active.set()
        try:
            while True:
                context.check_cancelled()
                time.sleep(0.005)
        finally:
            stopped.set()
    with pytest.raises(RuntimeError, match="publication failed"):
        with ordered_batch([1, 2], execute, OperationContext(echo=False)) as results:
            next(results)
            raise RuntimeError("publication failed")
    assert stopped.is_set()


def test_submit_failure_stops_and_joins_already_started_worker(monkeypatch):
    from image_archiver import block_scheduler as scheduler
    real_pool = scheduler.ThreadPoolExecutor
    running, stopped = threading.Event(), threading.Event()

    class FailingSubmitPool(real_pool):
        submits = 0

        def submit(self, *args, **kwargs):
            self.submits += 1
            if self.submits == 2:
                assert running.wait(timeout=5)
                raise RuntimeError("injected OS thread creation failure")
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(scheduler, "ThreadPoolExecutor", FailingSubmitPool)

    def execute(item, context):
        running.set()
        try:
            while True:
                context.check_cancelled()
                time.sleep(0.005)
        finally:
            stopped.set()

    with pytest.raises(RuntimeError, match="thread creation failure"):
        with ordered_batch([1, 2], execute, OperationContext(echo=False)) as results:
            list(results)
    assert stopped.is_set()


def test_worker_failure_stops_actual_owned_backend_process(tmp_path, monkeypatch):
    from image_archiver import runner
    started = threading.Event()
    processes = []
    popen = runner.subprocess.Popen

    def launch(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", launch)
    journal = Manifest(tmp_path / "process.sqlite")
    journal.create(archive_id="parallel-process-test", root_name="synthetic", options={})

    def execute(item, context):
        if item == 2:
            assert started.wait(timeout=5)
            raise ImageArchiverError("injected sibling failure")
        return runner.ProcessRunner(journal, tmp_path, context=context).run(
            name="test-backend", ordinal=1, executable=Path(sys.executable),
            args=["-c", "import time; time.sleep(30)"], cwd=tmp_path)

    with pytest.raises(ImageArchiverError, match="injected sibling failure"):
        with ordered_batch([1, 2], execute, OperationContext(echo=False)) as results:
            list(results)
    assert processes and all(process.poll() is not None for process in processes)
    assert journal.stage("test-backend")["status"] == "interrupted"


def _fake_decode_setup(tmp_path, monkeypatch, available_samples):
    from image_archiver import block_scheduler as scheduler
    resources = iter(ResourceSnapshot(8, 32768, available) for available in available_samples)
    monkeypatch.setattr(scheduler, "resource_snapshot", lambda: next(resources))
    monkeypatch.setattr(chunked, "reserve_batch", lambda items, roots, output, remaining, limit: [(item, roots[0]) for item in items[:limit]])
    recorded = []

    def decode(chain, part, record, scratch, journal, performance, context, prefix):
        recorded.append((int(scratch.name), performance.memory_budget_mb))
        target = scratch / "payload.tar"
        target.write_bytes(b"synthetic decode result")
        return target

    monkeypatch.setattr(chunked, "_decode_part", decode)
    work = tmp_path / "decode"
    work.mkdir()
    journal = Manifest(work / "manifest.sqlite")
    journal.create(archive_id="budget-test", root_name="synthetic", options={})
    return work, journal, recorded


def _fake_decode_blocks(count):
    return [{"id": index, "raw_bytes": MIB, "record_json": json.dumps({"container_method": "LZMA2:27"})}
            for index in range(1, count + 1)]


def test_default_serial_decode_tolerates_available_memory_fluctuation(tmp_path, monkeypatch):
    work, journal, recorded = _fake_decode_setup(tmp_path, monkeypatch, [24000, 23900])
    result = list(chunked._decoded_blocks(None, tmp_path / "archive", _fake_decode_blocks(2),
        work, tmp_path, journal, PerformanceOptions(memory_budget_mb=0), OperationContext(echo=False), 1))
    assert [block["id"] for block, tar in result] == [1, 2]
    assert recorded == [(1, 21952), (2, 21852)]


def test_decode_reduces_workers_and_stops_below_recorded_dictionary_need(tmp_path, monkeypatch):
    work, journal, recorded = _fake_decode_setup(tmp_path, monkeypatch, [24000, 700, 300])
    committed = []
    with pytest.raises(ImageArchiverError, match="No block worker"):
        for block, tar in chunked._decoded_blocks(None, tmp_path / "archive", _fake_decode_blocks(4),
            work, tmp_path, journal, PerformanceOptions(memory_budget_mb=1024), OperationContext(echo=False), 2):
            committed.append(block["id"])
    assert committed == [1, 2, 3]
    assert sorted(recorded) == [(1, 512), (2, 512), (3, 525)]
    assert all(128 + 256 <= allowance <= 1024 for _, allowance in recorded)


def test_cleanup_sharing_retry_is_bounded(tmp_path, monkeypatch):
    calls = []
    def fail(*args):
        calls.append(args)
        exc = PermissionError("sharing conflict")
        exc.winerror = 32
        raise exc
    monkeypatch.setattr(chunked, "safe_remove_tree", fail)
    monkeypatch.setattr(chunked.time, "sleep", lambda value: None)
    with pytest.raises(ImageArchiverError, match="files retained"):
        chunked._cleanup_tree(tmp_path / "scratch", tmp_path, OperationContext(echo=False))
    assert len(calls) == 4


def test_parallel_media_archive_restore_hash_and_checkpoint(tmp_path, monkeypatch):
    """Actual pinned tools, cross-block video, empty paths, orderly pack resume."""
    source = tmp_path / "source"
    (source / "empty-dir").mkdir(parents=True)
    (source / "image.jpg").write_bytes(os.urandom(200_000))
    (source / "video.mp4").write_bytes(os.urandom(1_100_000))
    (source / "empty.dat").touch()
    original = {path.relative_to(source).as_posix(): sha256_file(path) for path in source.rglob("*") if path.is_file()}
    work, archive = tmp_path / "cache", tmp_path / "test.iar"
    chain, context = discover_toolchain(), OperationContext(echo=False)
    options = ArchiveOptions(cpu_threads=2, memory_budget_mb=1024, dictionary_mb=8, precomp_intense=False,
        chunk_size_bytes=MIB, block_workers=2, media_policy="separate", metadata_policy="minimal")
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "block_committed")
    with pytest.raises(ImageArchiverError, match="Injected test failure after stage block_committed") as interrupted:
        pack_archive(toolchain=chain, source=source, output=archive, work_root=work, options=options, context=context)
    assert "Resume with" in str(interrupted.value)
    first = next(tmp_path.glob(".test.iar.partial-*/parts/00000001.7z"))
    first_identity = sha256_file(first), first.stat().st_mtime_ns
    assert len(list(first.parent.glob("*.7z"))) == 1
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    result = pack_archive(toolchain=chain, resume_job=next(work.glob("session-*/job-*")), context=context)
    assert result["blocks"] == 3
    first = archive / "parts" / "00000001.7z"
    assert (sha256_file(first), first.stat().st_mtime_ns) == first_identity
    _, manifest, _ = chunked._open_bundle(archive, context)
    assert "parent_catalog_json" not in manifest.info()
    blocks = chunked._rows(manifest, "blocks")
    assert [json.loads(row["record_json"])["recipe"] for row in blocks] == ["tar-precomp-srep-7z", "tar-7z", "tar-7z"]
    assert all(json.loads(row["record_json"])["effective_parameters"]["memory_budget_mb"] == 512 for row in blocks)
    assert verify_archive(chain, archive, work, full=True, block_workers=2, context=context)["full_test"] == "passed"
    real_compare = chunked.compare_tree
    comparisons = []
    def counted(*args, **kwargs):
        comparisons.append(args[1])
        return real_compare(*args, **kwargs)
    monkeypatch.setattr(chunked, "compare_tree", counted)
    restored = restore_archive(chain, archive, tmp_path / "restored", work, restore_ads=False, restore_acl=False,
                               block_workers=2, context=context)
    assert len(comparisons) == 1  # No duplicate full-tree read after atomic publish.
    restored_root = Path(restored["restored_root"])
    assert {path.relative_to(restored_root).as_posix(): sha256_file(path) for path in restored_root.rglob("*") if path.is_file()} == original
    assert (restored_root / "empty-dir").is_dir()
    # Metadata-publication resume is deliberately NOT allowed to reuse an old
    # successful hash report; a tampered published file must be noticed.
    monkeypatch.setenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER", "restore_content_published")
    with pytest.raises(ImageArchiverError, match="checkpoint preserved"):
        restore_archive(chain, archive, tmp_path / "resume", work, restore_ads=False, restore_acl=False,
                        block_workers=2, context=context)
    monkeypatch.delenv("IMAGE_ARCHIVER_TEST_FAIL_AFTER")
    published = tmp_path / "resume" / source.name / "image.jpg"
    with published.open("r+b") as handle:
        handle.write(b"TAMPERED")
    with pytest.raises(ImageArchiverError, match="SHA-256 mismatch"):
        restore_archive(chain, archive, tmp_path / "resume", work, restore_ads=False, restore_acl=False,
                        block_workers=2, context=context)
    assert {path.relative_to(source).as_posix(): sha256_file(path) for path in source.rglob("*") if path.is_file()} == original
    # Keep failed decode logs/checkpoint evidence, rather than deleting the
    # explanation during exception unwinding. Never touch original inputs.
    def broken_decode(chain, part, record, scratch, journal, performance, context, prefix):
        (scratch / "logs").mkdir(exist_ok=True)
        (scratch / "logs" / "backend.stderr.log").write_text("injected decode diagnostic", encoding="utf-8")
        raise ImageArchiverError("injected decode failure")
    monkeypatch.setattr(chunked, "_decode_part", broken_decode)
    with pytest.raises(ImageArchiverError, match="diagnostics and scratch retained"):
        verify_archive(chain, archive, work, full=True, context=context)
    with pytest.raises(ImageArchiverError, match="diagnostics and scratch retained"):
        restore_archive(chain, archive, tmp_path / "failed-restore", work, restore_ads=False, restore_acl=False,
                        block_workers=2, context=context)
    assert list(work.glob("session-*/verify-blocks-*/1/logs/backend.stderr.log"))
    assert list(work.glob("session-*/restore-blocks-*/1/logs/backend.stderr.log"))
    assert list((tmp_path / "failed-restore").glob(".ImageArchiverRestore-*/restore.json"))
