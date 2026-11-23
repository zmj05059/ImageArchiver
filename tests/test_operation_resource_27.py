from __future__ import annotations

import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from image_archiver.operation import OperationContext
from image_archiver.runner import _creation_flags, run_capture


def test_feedback_measures_stall_and_consumes_only_batch_peak(monkeypatch):
    import image_archiver.operation as operation
    clock = [100.0]
    monkeypatch.setattr(operation.time, "monotonic", lambda: clock[0])
    ctx = OperationContext()
    assert ctx.resource_feedback_snapshot()["gui_feedback_available"] is False
    ctx.record_ui_latency(.4)
    ctx.record_ui_latency(.001)
    assert ctx.resource_feedback_snapshot()["gui_lag_ms"] == 400
    assert ctx.resource_feedback_snapshot()["gui_lag_ms"] == 0
    clock[0] += 2
    assert ctx.resource_feedback_snapshot()["gui_lag_ms"] == 1900
    assert ctx.ui_latency_summary()["maximum_ms"] == 400


def test_feedback_histogram_bounded_and_invalid_observers_ignored():
    ctx = OperationContext()
    for value in [None, "bad", float("inf"), float("nan")]:
        ctx.record_ui_latency(value)
    for n in range(20000):
        ctx.record_ui_latency(n / 1000)
    summary = ctx.ui_latency_summary()
    assert summary["samples"] == 20000
    assert summary["p95_upper_bound_ms"] is None
    assert summary["maximum_ms"] == 19999
    assert len(ctx._ui_histogram) <= 1002


def test_feedback_p95_upper_bound_does_not_round_down():
    ctx = OperationContext()
    for _ in range(95):
        ctx.record_ui_latency(.006)
    for _ in range(5):
        ctx.record_ui_latency(.4)
    assert ctx.ui_latency_summary()["p95_upper_bound_ms"] == 10


@pytest.mark.skipif(os.name != "nt", reason="Windows priority contract")
def test_backend_is_below_normal_without_changing_parent(tmp_path):
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.GetPriorityClass.argtypes = [ctypes.c_void_p]
    before = kernel.GetPriorityClass(kernel.GetCurrentProcess())
    command = ("import ctypes; k=ctypes.windll.kernel32; "
               "k.GetCurrentProcess.restype=ctypes.c_void_p; "
               "k.GetPriorityClass.argtypes=[ctypes.c_void_p]; "
               "print(k.GetPriorityClass(k.GetCurrentProcess()))")
    _, code, stdout, _ = run_capture(Path(sys.executable), ["-c", command],
        cwd=tmp_path, context=OperationContext(echo=False, resource_mode="extreme"), timeout=10)
    assert code == 0 and int(stdout) == subprocess.BELOW_NORMAL_PRIORITY_CLASS
    assert kernel.GetPriorityClass(kernel.GetCurrentProcess()) == before
    assert not (_creation_flags(show_console=False) & subprocess.BELOW_NORMAL_PRIORITY_CLASS)


@pytest.mark.parametrize("kind", ["pack", "resume", "verify", "restore", "inspect", "benchmark"])
def test_reused_extreme_context_does_not_leak_backend_priority_to_legacy(kind, tmp_path, monkeypatch):
    import json
    from image_archiver import archive_api as api
    from image_archiver import operation_leases
    from image_archiver.performance import PerformanceOptions
    monkeypatch.setattr(operation_leases, "user_coordination_root", lambda: tmp_path / "coordination")
    source, archive, cache = tmp_path / "source", tmp_path / "a.7z", tmp_path / "cache"
    ctx = OperationContext(echo=False, resource_mode="extreme")
    selected = PerformanceOptions(cpu_threads=1, memory_budget_mb=512, dictionary_mb=8)
    monkeypatch.setattr(api.chunked, "bundle_root", lambda path: None)
    def legacy_call(*args, **kwargs):
        assert kwargs["context"] is ctx
        return kwargs["context"].resource_mode
    for name in ("pack_archive", "verify_archive", "restore_archive", "inspect_archive", "benchmark_source"):
        monkeypatch.setattr(api.legacy, name, legacy_call)
    if kind == "pack":
        result = api.pack_archive(toolchain=None, source=source, output=archive, work_root=cache,
            context=ctx, options=api.ArchiveOptions(archive_mode="legacy", **selected.as_dict()))
    elif kind == "resume":
        job = tmp_path / "legacy-job"
        job.mkdir()
        (job / "job.json").write_text(json.dumps({"source": str(source), "output": str(archive)}))
        result = api.pack_archive(toolchain=None, resume_job=job, context=ctx)
    elif kind == "verify":
        result = api.verify_archive(None, archive, cache, full=True, context=ctx)
    elif kind == "restore":
        result = api.restore_archive(None, archive, tmp_path / "restored", cache,
            restore_ads=False, restore_acl=False, context=ctx)
    elif kind == "inspect":
        result = api.inspect_archive(None, archive, cache, context=ctx)
    else:
        result = api.benchmark_source(None, source, tmp_path / "results", cache, context=ctx, performance=selected)
    assert result == "balanced"
