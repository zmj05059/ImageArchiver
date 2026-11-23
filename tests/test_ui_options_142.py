from pathlib import Path

import pytest


def test_effective_decoder_policy_is_visible_in_gui(gui_app):
    app = gui_app
    previous = app.task_summary
    try:
        app._handle_operation_event({"event": "effective_parameters", "message": "decoder policy",
            "requested_block_workers": 2, "effective_block_workers": 1,
            "aggregate_srep_budget_mb": 256, "per_worker_srep_budget_mb": 256,
            "decoder_dictionary_mb": 16, "per_worker_decoder_requirement_mb": 272,
            "aggregate_host_admission_mb": 272, "safe_host_memory_mb": 4096})
        rows = [app.effective_tree.item(item, "values") for item in app.effective_tree.get_children()]
        assert ("每块 SREP 预算 MiB", "256") in rows
        assert ("每块固有解码需求 MiB", "272") in rows
        assert ("本批合计内存准入估算 MiB", "272") in rows
        assert "当前生效资源策略" in app.log.get("1.0", "end")
    finally:
        app.task_summary = previous
        app._refresh_effective_parameters()

from image_archiver.archive_api import validate_block_workers
from image_archiver.cli import build_parser, _performance_from_args
from image_archiver.errors import ImageArchiverError
from image_archiver.operation import OperationContext
from image_archiver.performance import PerformanceOptions, ResourceSnapshot, make_preset


def test_outer_copy_has_no_fake_dictionary(monkeypatch):
    monkeypatch.setattr("image_archiver.performance.os.cpu_count", lambda: 8)
    value = make_preset("store_outer", ResourceSnapshot(8, 32768, 16000))
    value.validate_resources(ResourceSnapshot(8, 32768, 16000))
    assert value.seven_zip_args() == ["-t7z", "-mx=0", "-mmt=7"]
    assert value.effective_dictionary_mb() == 0
    assert value.estimated_seven_zip_memory_mb() == 0
    assert value.precomp_args() == ["-cn"]
    assert "-m3f" in value.srep_args()
    assert "not used" in value.effective_summary()["7-Zip dictionary"]
    args = build_parser().parse_args(["pack", "src", "out", "--preset", "store_outer"])
    assert _performance_from_args(args).compression_level == 0


@pytest.mark.parametrize("value", [-1, 9, True, "2", None])
def test_worker_count_rejects_invalid(value):
    with pytest.raises(ImageArchiverError):
        validate_block_workers(value)


def test_new_cli_flags_are_explicit():
    parser = build_parser()
    args = parser.parse_args(["pack", "src", "out", "--block-workers", "2", "--metadata-policy", "minimal",
                              "--media-policy", "separate", "--compression-level", "0"])
    assert args.block_workers == 2 and args.metadata_policy == "minimal" and args.media_policy == "separate"
    assert args.compression_level == 0
    assert parser.parse_args(["restore", "archive", "dest"]).metadata_policy == "archive"


def test_detached_monitor_reuses_sampler_and_merges(gui_app, monkeypatch):
    app = gui_app
    monkeypatch.setattr(app, "_save_settings", lambda: None)
    monkeypatch.setattr(app, "iconify", lambda: None)
    monkeypatch.setattr(app, "deiconify", lambda: None)
    monkeypatch.setattr(app, "lift", lambda: None)
    app.monitor_var.set(True)
    app._toggle_monitor()
    try:
        app._detach_monitor()
        first = app.monitor_window
        first.withdraw()
        assert app.monitor_detached and app.monitor_enabled.is_set()
        assert not app.monitor_var.get()
        app._handle_hardware({"cpu_percent": 25, "cpu_temperature_c": 50, "cpu_vid_v": 1.05,
                              "cpu_power_w": 15, "cpu_frequency_mhz": 2000})
        assert "25.0%" in app.floating_metrics_var.get()
        assert "25.0%" not in app.metrics_var.get()
        assert "VID" in app.floating_temperatures_var.get()
        app._detach_monitor()
        assert app.monitor_window is first
        app.monitor_var.set(True)
        app._toggle_monitor()
        app._handle_hardware({"cpu_percent": 30})
        assert "30.0%" in app.metrics_var.get()
        app._merge_monitor()
        assert app.monitor_window is None and not app.monitor_detached
        assert app.monitor_var.get() and app.monitor_enabled.is_set()
        app.monitor_var.set(False)
        app._toggle_monitor()
        assert not app.monitor_enabled.is_set()
    finally:
        if app.monitor_window is not None:
            app._merge_monitor()
        app.monitor_var.set(True)
        app._toggle_monitor()
        app.withdraw()


def test_restore_snapshots_workers_and_minimal_policy(gui_app, monkeypatch, tmp_path):
    app = gui_app
    archive = tmp_path / "archive.json"
    archive.write_text("{}")
    app.archive_var.set(str(archive))
    app.restore_dest_var.set(str(tmp_path / "restored"))
    app.block_workers_var.set("2")
    app.restore_metadata_var.set("极简裸文件（保留内容与路径）")
    app.restore_ads_var.set(True)
    app.restore_acl_var.set(True)
    captured = {}
    monkeypatch.setattr(app, "_run_task", lambda label, function, **kw: captured.update(function=function))
    monkeypatch.setattr("image_archiver.gui.discover_toolchain", lambda: None)
    monkeypatch.setattr("image_archiver.gui.restore_archive", lambda *args, **kw: kw)
    try:
        app._start_restore()
        app.block_workers_var.set("1")
        app.restore_metadata_var.set("遵循归档记录")
        result = captured["function"](OperationContext())
        assert result["block_workers"] == 2 and result["metadata_policy"] == "minimal"
        assert not result["restore_ads"] and not result["restore_acl"]
    finally:
        app.block_workers_var.set("0")
        app.restore_metadata_var.set("遵循归档记录")
        app.restore_acl_var.set(False)
