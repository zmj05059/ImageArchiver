from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from image_archiver import block_scheduler, chunked
from image_archiver.block_scheduler import ordered_batch, reserve_batch, worker_policy
from image_archiver.errors import ImageArchiverError
from image_archiver.operation import OperationContext
from image_archiver.performance import PerformanceOptions, ResourceSnapshot
from image_archiver.resource_mode import ResourceModeController, extreme_memory_reserve_mb, validate_resource_mode
from image_archiver.storage import MIB, scratch_budget


HOST = ResourceSnapshot(8, 32768, 24576)
COPY = PerformanceOptions(cpu_threads=7, memory_budget_mb=8192, compression_level=0, precomp_intense=False)


@pytest.mark.parametrize("mode", [None, "", "fast", "extreme_storage", 1, True])
def test_unknown_resource_mode_is_rejected(mode):
    with pytest.raises(ImageArchiverError, match="Resource mode"):
        validate_resource_mode(mode)


def test_balanced_worker_policy_retains_legacy_result():
    default = worker_policy(0, COPY, resources=HOST)
    explicit = worker_policy(0, COPY, resources=HOST, resource_mode="balanced")
    assert default == explicit
    assert default[0] == 2 and default[1].cpu_threads == 3
    assert default[1].memory_budget_mb == 4096


@pytest.mark.parametrize("cores,expected", [(1, 1), (2, 1), (4, 3), (8, 4), (16, 4)])
def test_extreme_starts_at_most_four_and_keeps_cpu_room(cores, expected):
    host = ResourceSnapshot(cores, 32768, 24576)
    perf = PerformanceOptions(memory_budget_mb=8192, compression_level=0)
    workers, actual, policy = worker_policy(0, perf, resources=host, resource_mode="extreme")
    assert workers == expected and actual.cpu_threads == 1
    assert policy["resource_worker_ceiling"] <= min(6, max(1, cores - 1))
    assert policy["aggregate_srep_budget_mb"] <= 8192
    assert policy["aggregate_host_admission_mb"] <= policy["safe_host_memory_mb"]
    assert policy["reserve_memory_mb"] == 4916


@pytest.mark.parametrize("requested", [1, 2, 3, 4, 6, 8])
def test_explicit_workers_are_an_upper_bound(requested):
    controller = ResourceModeController("extreme", requested)
    workers, _, policy = worker_policy(requested, COPY, resources=HOST,
                                       resource_mode="extreme", controller=controller)
    assert workers <= requested
    assert policy["resource_worker_ceiling"] <= requested


@pytest.mark.parametrize("level,dictionary", [(0, 0), (5, 16), (9, 128)])
def test_resource_mode_preserves_frozen_data_parameters(level, dictionary):
    selected = PerformanceOptions(7, 8192, dictionary, level, False, True, 4)
    workers, actual, policy = worker_policy(0, selected, resources=HOST, resource_mode="extreme")
    for field in ("dictionary_mb", "compression_level", "solid", "precomp_intense", "srep_accelerator"):
        assert getattr(actual, field) == getattr(selected, field)
    assert actual.cpu_threads == 1
    assert actual.memory_budget_mb * workers <= selected.memory_budget_mb


def test_extreme_decode_admits_archive_dictionary_separately():
    workers, actual, policy = worker_policy(0, PerformanceOptions(cpu_threads=1, memory_budget_mb=1024, dictionary_mb=8),
        resources=HOST, decoding=True, decoder_mb=1024, resource_mode="extreme")
    assert workers == 4 and actual.memory_budget_mb == 256
    assert policy["decoder_dictionary_mb"] == 1024
    assert policy["aggregate_host_admission_mb"] == 4 * (1024 + 256)
    with pytest.raises(ImageArchiverError, match="No block worker"):
        worker_policy(0, PerformanceOptions(memory_budget_mb=1024),
            resources=ResourceSnapshot(8, 32768, 5400), decoding=True, decoder_mb=1024, resource_mode="extreme")


def test_low_ram_host_uses_proportional_reserve():
    host = ResourceSnapshot(2, 2048, 1536)
    assert extreme_memory_reserve_mb(host) == 512
    workers, actual, policy = worker_policy(0, PerformanceOptions(memory_budget_mb=1024, compression_level=0),
                                          resources=host, resource_mode="extreme")
    assert workers == 1 and actual.memory_budget_mb == 1024
    assert policy["safe_host_memory_mb"] == 1024


def test_missing_native_ram_counters_never_probe_up():
    host = ResourceSnapshot(8, 2048, 1024, "conservative fallback")
    workers, _, policy = worker_policy(0, COPY, resources=host, resource_mode="extreme")
    assert workers == 1 and not policy["resource_probe_enabled"]


def test_gui_pressure_changes_only_the_next_admission():
    feedback = {"gui_feedback_available": True, "gui_lag_ms": 0}
    context = SimpleNamespace(resource_feedback_snapshot=lambda: dict(feedback))
    controller = ResourceModeController("extreme", 0, context=context)
    first, parameters, _ = worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    feedback["gui_lag_ms"] = 400
    assert first == 4 and parameters.cpu_threads == 1  # Existing immutable batch policy is unchanged.
    second, next_parameters, policy = worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    assert second == 3 and next_parameters.cpu_threads == 1
    assert "GUI delay" in policy["resource_adjustment_reason"]
    assert not policy["resource_probe_enabled"]
    feedback["gui_lag_ms"] = 0
    assert worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)[0] == 3


def test_unavailable_gui_feedback_is_not_reported_as_measured_health():
    controller = ResourceModeController("extreme", 0, context=OperationContext(echo=False))
    _, _, policy = worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    assert policy["gui_feedback_available"] is False


def _complete(controller, workers, seconds=4.0, size_per_worker=64 * MIB, full=True):
    return controller.finish_batch(workers * size_per_worker, seconds, workers, full_batch=full,
                                   block_sizes=[size_per_worker] * workers, nominal_block_bytes=size_per_worker)


def test_upward_probe_requires_two_large_full_batches_and_stops_on_worse_rate():
    controller = ResourceModeController("extreme", 0)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    _complete(controller, 4)
    assert controller.target == 4
    _complete(controller, 4)
    assert controller.target == 5
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    _complete(controller, 5, seconds=6)
    _complete(controller, 5, seconds=6)
    assert controller.target == 4 and not controller.probe_enabled
    for _ in range(5):
        _complete(controller, 4)
    assert controller.target == 4


@pytest.mark.parametrize("kwargs", [{"full": False}, {"size_per_worker": MIB}, {"seconds": 0.25}])
def test_tail_tiny_or_short_batches_never_justify_increasing_workers(kwargs):
    controller = ResourceModeController("extreme", 0)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    for _ in range(4):
        result = _complete(controller, 4, **kwargs)
        assert not result["batch_probe_sample_eligible"]
    assert controller.target == 4


def test_positive_probe_never_exceeds_six_workers():
    controller = ResourceModeController("extreme", 8)
    for expected in (4, 5, 6):
        workers, _, _ = worker_policy(8, COPY, resources=HOST, resource_mode="extreme", controller=controller)
        assert workers == expected
        _complete(controller, workers)
        _complete(controller, workers)
    assert controller.target == 6 and not controller.probe_enabled


def test_full_worker_count_with_short_tail_block_never_becomes_probe_evidence():
    controller = ResourceModeController("extreme", 0)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    _complete(controller, 4)
    sizes = [64 * MIB, 64 * MIB, 64 * MIB, 32 * MIB]
    result = controller.finish_batch(sum(sizes), 2.0, 4, full_batch=True,
                                    block_sizes=sizes, nominal_block_bytes=64 * MIB)
    assert not result["batch_probe_sample_eligible"] and controller.target == 4
    _complete(controller, 4)
    assert controller.target == 4  # The short batch also broke the consecutive sample window.


def test_mean_block_size_change_is_not_attributed_to_worker_count():
    controller = ResourceModeController("extreme", 0)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    _complete(controller, 4)
    _complete(controller, 4)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    for _ in range(2):
        result = _complete(controller, 5, size_per_worker=32 * MIB)
        assert not result["batch_probe_sample_eligible"]
    assert controller.target == 5 and controller.probe_enabled


def test_missing_block_dimensions_cannot_raise_workers():
    controller = ResourceModeController("extreme", 0)
    worker_policy(0, COPY, resources=HOST, resource_mode="extreme", controller=controller)
    for _ in range(2):
        result = controller.finish_batch(256 * MIB, 2.0, 4, full_batch=True)
        assert not result["batch_probe_sample_eligible"]
    assert controller.target == 4


def test_same_volume_aliases_still_share_one_cache_budget(tmp_path, monkeypatch):
    needed = scratch_budget(MIB)
    monkeypatch.setattr(block_scheduler, "volume_key", lambda path: "output" if path.name == "destination" else "cache")
    monkeypatch.setattr(block_scheduler.shutil, "disk_usage", lambda path: SimpleNamespace(free=needed + needed // 2))
    items = [{"id": index, "raw_bytes": MIB} for index in range(6)]
    selected = reserve_batch(items, [tmp_path / "cache-a", tmp_path / "cache-b"],
                             tmp_path / "destination" / "archive.iar", 0, limit=6)
    assert len(selected) == 1


def test_worker_context_carries_backend_priority_mode():
    context = OperationContext(echo=False, resource_mode="extreme")
    with ordered_batch([1, 2], lambda item, child: child.resource_mode, context) as results:
        assert list(results) == [(1, "extreme"), (2, "extreme")]


def test_decode_batches_refresh_ram_keep_dictionary_and_preserve_order_without_sqlite(tmp_path, monkeypatch):
    resources = iter([HOST, ResourceSnapshot(8, 32768, 5400), ResourceSnapshot(8, 32768, 5400)])
    monkeypatch.setattr(block_scheduler, "resource_snapshot", lambda: next(resources))
    monkeypatch.setattr(chunked, "reserve_batch", lambda items, roots, output, remaining, limit:
                        [(item, roots[0]) for item in items[:limit]])
    monkeypatch.setattr(chunked, "Manifest", lambda path: SimpleNamespace(create=lambda **kwargs: None))
    monkeypatch.setattr(chunked, "_merge_journal", lambda source, target: None)
    retired = []
    monkeypatch.setattr(chunked, "_cleanup_tree", lambda path, parent, context: retired.append(int(path.name)))
    policies, batches = [], []
    context = OperationContext(echo=False, resource_mode="extreme", callback=lambda event:
        policies.append(event) if event["event"] == "effective_parameters" else
        batches.append(event) if event["event"] == "parallel_batch" else None)
    monkeypatch.setattr(chunked, "_decode_part", lambda chain, part, record, scratch, journal, performance, child, prefix:
                        scratch / "payload.tar")
    blocks = [{"id": index, "raw_bytes": 32 * MIB,
               "record_json": json.dumps({"container_method": "LZMA2:27"})} for index in range(1, 7)]
    work = tmp_path / "decode"
    work.mkdir()
    consumed = []
    for block, _ in chunked._decoded_blocks(None, tmp_path, blocks, work, tmp_path, None,
            COPY, context, 0, resource_mode="extreme"):
        consumed.append(block["id"])
        assert block["id"] not in retired  # Scratch stays held until the consumer returns.
    assert consumed == retired == [1, 2, 3, 4, 5, 6]
    assert [event["active_block_workers"] for event in batches] == [4, 1, 1]
    assert all(event["decoder_dictionary_mb"] == 128 for event in policies)
    assert not list(tmp_path.rglob("*.sqlite"))


def test_six_extreme_workers_finish_out_of_order_but_publish_in_order():
    ready = threading.Barrier(6)
    later_done = threading.Event()
    lock = threading.Lock()
    completed = []

    def execute(item, context):
        assert context.resource_mode == "extreme"
        ready.wait(timeout=5)
        if item == 1:
            assert later_done.wait(timeout=5)
        with lock:
            completed.append(item)
            if len(completed) == 5:
                later_done.set()
        return item

    context = OperationContext(echo=False, resource_mode="extreme")
    with ordered_batch(list(range(1, 7)), execute, context) as results:
        assert list(results) == [(index, index) for index in range(1, 7)]
    assert completed[-1] == 1 and set(completed[:5]) == set(range(2, 7))


def test_sixth_worker_failure_stops_and_joins_all_five_earlier_extreme_workers():
    ready = threading.Barrier(6)
    lock = threading.Lock()
    exited = []

    def execute(item, context):
        try:
            ready.wait(timeout=5)
            if item == 6:
                raise ImageArchiverError("sixth block failed")
            while True:
                context.check_cancelled()
                time.sleep(0.001)
        finally:
            with lock:
                exited.append(item)

    context = OperationContext(echo=False, resource_mode="extreme")
    with pytest.raises(ImageArchiverError, match="sixth block failed"):
        with ordered_batch(list(range(1, 7)), execute, context) as results:
            list(results)
    assert sorted(exited) == list(range(1, 7))


def test_extreme_publication_failure_stops_and_joins_other_five_workers():
    ready = threading.Barrier(6)
    lock = threading.Lock()
    exited = []

    def execute(item, context):
        try:
            ready.wait(timeout=5)
            if item == 1:
                return item
            while True:
                context.check_cancelled()
                time.sleep(0.001)
        finally:
            with lock:
                exited.append(item)

    context = OperationContext(echo=False, resource_mode="extreme")
    with pytest.raises(RuntimeError, match="commit failed"):
        with ordered_batch(list(range(1, 7)), execute, context) as results:
            assert next(results) == (1, 1)
            raise RuntimeError("commit failed")
    assert sorted(exited) == list(range(1, 7))


def test_sixth_submit_failure_stops_and_joins_already_started_extreme_workers(monkeypatch):
    real_pool = block_scheduler.ThreadPoolExecutor
    started = threading.Event()
    lock = threading.Lock()
    active, exited = [], []

    class FailingPool(real_pool):
        submitted = 0

        def submit(self, *args, **kwargs):
            self.submitted += 1
            if self.submitted == 6:
                assert started.wait(timeout=5)
                raise RuntimeError("sixth thread creation failed")
            return super().submit(*args, **kwargs)

    monkeypatch.setattr(block_scheduler, "ThreadPoolExecutor", FailingPool)

    def execute(item, context):
        with lock:
            active.append(item)
            if len(active) == 5:
                started.set()
        try:
            while True:
                context.check_cancelled()
                time.sleep(0.001)
        finally:
            with lock:
                exited.append(item)

    context = OperationContext(echo=False, resource_mode="extreme")
    with pytest.raises(RuntimeError, match="sixth thread creation failed"):
        with ordered_batch(list(range(1, 7)), execute, context) as results:
            list(results)
    assert sorted(active) == sorted(exited) == list(range(1, 6))


def test_extreme_preview_reports_initial_and_possible_maximum_scratch(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "one.txt").write_text("planning only", encoding="utf-8")
    monkeypatch.setattr(block_scheduler, "resource_snapshot", lambda: HOST)
    monkeypatch.setattr(chunked, "space_plan", lambda *args: {"can_start": True,
        "scratch_peak_policy_bytes": 1000, "delivery_budget_bytes": 100})
    monkeypatch.setattr(chunked, "reserve_batch", lambda items, roots, output, remaining, limit:
                        [(item, roots[0]) for item in items[:limit]])
    plan = chunked.preview_plan(source, tmp_path / "out.iar", [tmp_path / "cache"], MIB,
                                block_workers=0, performance=COPY, resource_mode="extreme")
    assert plan["effective_block_workers"] == 4
    assert plan["aggregate_scratch_policy_bytes"] == 4000
    assert plan["resource_worker_ceiling"] == 6
    assert plan["maximum_aggregate_scratch_policy_bytes"] == 6000
    assert "Initial batch" in plan["resource_admission_note"]
