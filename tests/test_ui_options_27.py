from __future__ import annotations

from types import SimpleNamespace

import pytest

from image_archiver import archive_api, cli, gui
from image_archiver.errors import ImageArchiverError
from image_archiver.operation import OperationContext
from image_archiver.performance import PerformanceOptions, ResourceSnapshot, make_preset


class Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


@pytest.mark.parametrize("command", [["pack", "src", "out"], ["verify", "archive"], ["restore", "archive", "dest"]])
@pytest.mark.parametrize("mode,expected", [("balanced", 1), ("extreme", 0)])
def test_cli_mode_defaults_keep_legacy_default_but_enable_extreme_auto(command, mode, expected):
    parser = cli.build_parser()
    args = parser.parse_args([*command, "--resource-mode", mode])
    assert cli._block_workers_from_args(args) == expected
    assert cli._block_workers_from_args(parser.parse_args([*command, "--resource-mode", mode, "--block-workers", "3"])) == 3
    assert cli._block_workers_from_args(parser.parse_args(command)) == 1


def test_resource_mode_is_not_a_compression_preset(monkeypatch):
    resources = ResourceSnapshot(8, 32768, 16384)
    monkeypatch.setattr(cli, "make_preset", lambda name: make_preset(name, resources))
    parser = cli.build_parser()
    balanced = parser.parse_args(["pack", "src", "out", "--preset", "compatible"])
    extreme = parser.parse_args(["pack", "src", "out", "--preset", "compatible", "--resource-mode", "extreme"])
    assert cli._performance_from_args(balanced) == cli._performance_from_args(extreme)
    assert "resource_mode" not in cli._performance_from_args(extreme).as_dict()
    assert archive_api.ArchiveOptions(**{}).resource_mode == "balanced"


@pytest.mark.parametrize("mode", [None, "", "fast", "extreme_storage", True, 1])
def test_invalid_resource_modes_fail(mode):
    with pytest.raises(ImageArchiverError, match="Resource mode"):
        archive_api.validate_resource_mode(mode)


@pytest.mark.parametrize("operation", ["verify", "restore"])
def test_decode_api_forwards_resource_mode_and_preserves_performance(monkeypatch, tmp_path, operation):
    from image_archiver import operation_leases
    monkeypatch.setattr(operation_leases, "user_coordination_root", lambda: tmp_path / "coordination")
    monkeypatch.setattr(archive_api.chunked, "bundle_root", lambda path: tmp_path)
    performance = PerformanceOptions(cpu_threads=1, dictionary_mb=8, memory_budget_mb=256)
    monkeypatch.setattr(archive_api.chunked, operation + "_blocks", lambda *args, **kwargs: kwargs)
    kwargs = dict(performance=performance, block_workers=0, resource_mode="extreme")
    if operation == "verify":
        result = archive_api.verify_archive(None, tmp_path / "bundle.iar", tmp_path / "cache", full=True, **kwargs)
    else:
        result = archive_api.restore_archive(None, tmp_path / "bundle.iar", tmp_path / "restored", tmp_path / "cache",
                                             restore_ads=False, restore_acl=False, **kwargs)
    assert result["resource_mode"] == "extreme" and result["block_workers"] == 0
    assert result["performance"] is performance


def test_pack_api_preserves_mode_and_selected_compression(monkeypatch, tmp_path):
    from image_archiver import operation_leases
    monkeypatch.setattr(operation_leases, "user_coordination_root", lambda: tmp_path / "coordination")
    selected = PerformanceOptions(cpu_threads=1, memory_budget_mb=1024, dictionary_mb=16,
                                  compression_level=3, precomp_intense=False)
    monkeypatch.setattr(PerformanceOptions, "resolved", lambda self: self)
    monkeypatch.setattr(archive_api.chunked, "pack_blocks", lambda **kwargs: kwargs)
    options = archive_api.ArchiveOptions(**selected.as_dict(), resource_mode="extreme", block_workers=0)
    result = archive_api.pack_archive(toolchain=None, source=tmp_path / "source", output=tmp_path / "out.iar",
                                     work_root=tmp_path / "work", options=options)
    assert result["options"] is options and options.resource_mode == "extreme"
    assert options.performance() == selected


def test_legacy_operations_reject_extreme_without_changing_encoding(monkeypatch, tmp_path):
    from image_archiver import operation_leases
    monkeypatch.setattr(operation_leases, "user_coordination_root", lambda: tmp_path / "coordination")
    monkeypatch.setattr(archive_api.chunked, "bundle_root", lambda path: None)
    calls = [
        lambda: archive_api.pack_archive(toolchain=None, source=tmp_path / "source", output=tmp_path / "a.7z",
            work_root=tmp_path / "cache", options=archive_api.ArchiveOptions(
            archive_mode="legacy", resource_mode="extreme")),
        lambda: archive_api.verify_archive(None, tmp_path / "a.7z", tmp_path / "cache", full=True, resource_mode="extreme"),
        lambda: archive_api.restore_archive(None, tmp_path / "a.7z", tmp_path / "restored", tmp_path / "cache", restore_ads=False,
                                            restore_acl=False, resource_mode="extreme"),
    ]
    for call in calls:
        with pytest.raises(ImageArchiverError, match="Extreme resource mode requires block format"):
            call()


@pytest.mark.parametrize("command", ["pack", "verify", "restore", "plan"])
def test_cli_forwards_mode_to_all_supported_operations(monkeypatch, tmp_path, command):
    monkeypatch.setattr(cli, "_toolchain", lambda args: None)
    monkeypatch.setattr(cli, "_performance_from_args", lambda args: PerformanceOptions())
    parser = cli.build_parser()
    source, output = tmp_path / "source", tmp_path / "out"
    source.mkdir()
    if command in ("pack", "plan"):
        argv = ["pack", str(source), str(output)]
        monkeypatch.setattr(cli, "pack_archive", lambda **kwargs: kwargs)
        if command == "plan":
            argv += ["--plan"]
            monkeypatch.setattr(archive_api.chunked, "preview_plan", lambda *args, **kwargs: kwargs)
    else:
        argv = [command, str(output)] + ([str(tmp_path / "restore")] if command == "restore" else [])
        monkeypatch.setattr(cli, command + "_archive", lambda *args, **kwargs: kwargs)
    result = cli._run(parser.parse_args([*argv, "--work-dir", str(tmp_path / "work"), "--resource-mode", "extreme"]))
    if command == "pack":
        assert result["options"].resource_mode == "extreme" and result["options"].block_workers == 0
    else:
        assert result["resource_mode"] == "extreme" and result["block_workers"] == 0


def test_cli_resume_keeps_saved_mode_instead_of_overwriting(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_toolchain", lambda args: None)
    monkeypatch.setattr(cli, "pack_archive", lambda **kwargs: kwargs)
    args = cli.build_parser().parse_args(["pack", "--resume-job", str(tmp_path), "--resource-mode", "extreme"])
    result = cli._run(args)
    assert result["resume_job"] == tmp_path
    assert "options" not in result and "resource_mode" not in result


def test_gui_resource_selector_is_independent_and_preset_does_not_change_it(monkeypatch):
    app = SimpleNamespace(preset_var=Value("跨主机兼容"), resource_mode_var=Value("极致性能"),
                          _refresh_effective_parameters=lambda: None)
    for name in ("cpu_threads", "memory_mb", "dictionary_mb", "level", "srep_accel", "solid", "precomp_intense"):
        setattr(app, name + "_var", Value(None))
    monkeypatch.setattr(gui, "make_preset", lambda name: make_preset(name, ResourceSnapshot(8, 32768, 16384)))
    gui.ImageArchiverApp._preset_selected(app)
    assert app.dictionary_mb_var.get() == 8
    assert app.resource_mode_var.get() == "极致性能"
    assert gui.ImageArchiverApp._resource_mode(app) == "extreme"


@pytest.mark.parametrize("operation", ["pack", "plan"])
def test_gui_pack_and_preview_snapshot_resource_mode(monkeypatch, tmp_path, operation):
    captured = {}
    app = SimpleNamespace(
        source_var=Value(str(tmp_path)), output_var=Value(str(tmp_path / "output.iar")),
        work_var=Value(str(tmp_path / "work")), mode_var=Value("分块安全模式（推荐）"),
        resource_mode_var=Value("极致性能"), metadata_policy_var=Value("保留时间与属性"),
        ntfs_var=Value("基础（时间与属性）"), zone_var=Value(False), full_verify_var=Value(True),
        keep_work_var=Value(False), overwrite_var=Value(False), volume_size_var=Value("0"),
        chunk_size_var=Value("512m"), cache_extra_var=Value(""), similarity_var=Value(False),
        media_policy_var=Value("原链路混合处理"), _block_workers=lambda: 0,
        _performance=lambda: PerformanceOptions(), _cache_roots=lambda work: [work],
        _run_task=lambda label, function, **kwargs: captured.update(function=function),
    )
    app._resource_mode = lambda: gui.ImageArchiverApp._resource_mode(app)
    monkeypatch.setattr(gui, "discover_toolchain", lambda: None)
    monkeypatch.setattr(gui, "pack_archive", lambda **kwargs: kwargs)
    monkeypatch.setattr(gui, "preview_plan", lambda *args, **kwargs: kwargs)
    getattr(gui.ImageArchiverApp, "_start_" + operation)(app)
    app.resource_mode_var.set("平衡资源")
    result = captured["function"](OperationContext())
    if operation == "pack":
        assert result["options"].resource_mode == "extreme" and result["options"].block_workers == 0
    else:
        assert result["resource_mode"] == "extreme" and result["block_workers"] == 0


@pytest.mark.parametrize("operation", ["restore", "verify"])
def test_gui_snapshots_resource_mode_before_background_work(monkeypatch, tmp_path, operation):
    captured = {}
    app = SimpleNamespace(
        resource_mode_var=Value("极致性能"), restore_ads_var=Value(False), restore_acl_var=Value(False),
        restore_metadata_var=Value("遵循归档记录"), _block_workers=lambda: 0,
        _operation_paths=lambda **kwargs: (tmp_path / "archive", tmp_path / "work", tmp_path / "restore"),
        _restore_performance=lambda: PerformanceOptions(cpu_threads=1, dictionary_mb=8, memory_budget_mb=256),
        _restore_summary=lambda performance: {},
        _run_task=lambda label, function, **kwargs: captured.update(function=function),
    )
    app._resource_mode = lambda: gui.ImageArchiverApp._resource_mode(app)
    monkeypatch.setattr(gui, "discover_toolchain", lambda: None)
    monkeypatch.setattr(gui, operation + "_archive", lambda *args, **kwargs: kwargs)
    if operation == "verify":
        gui.ImageArchiverApp._start_verify(app, True)
    else:
        gui.ImageArchiverApp._start_restore(app)
    app.resource_mode_var.set("平衡资源")
    result = captured["function"](OperationContext())
    assert result["resource_mode"] == "extreme" and result["block_workers"] == 0


def test_gui_timer_records_real_lateness_without_tk_or_synthetic_samples(monkeypatch):
    context, scheduled = OperationContext(), []
    app = SimpleNamespace(context=context, _busy=lambda: True, _ui_latency_due=10.1,
                          after=lambda delay, fn: scheduled.append((delay, fn)), _sample_ui_latency=lambda: None)
    assert context.ui_latency_summary()["samples"] == 0
    monkeypatch.setattr(gui.time, "monotonic", lambda: 10.35)
    gui.ImageArchiverApp._sample_ui_latency(app)
    assert context.ui_latency_summary()["samples"] == 1
    assert context.ui_latency_summary()["maximum_ms"] == pytest.approx(250)
    assert scheduled == [(100, app._sample_ui_latency)]
    app._busy = lambda: False
    gui.ImageArchiverApp._sample_ui_latency(app)
    assert context.ui_latency_summary()["samples"] == 1


def test_gui_completion_retains_latency_evidence_and_result_success_fields():
    context = OperationContext()
    context.record_ui_latency(0.12)
    logs = []
    no_widget = SimpleNamespace(stop=lambda: None, configure=lambda **kwargs: None)
    app = SimpleNamespace(context=context, _update_clock=lambda: None,
                          _append_log=lambda value, *args: logs.append(value),
                          _refresh_effective_parameters=lambda: None, progress=no_widget,
                          cancel_button=no_widget, task_buttons=[], status_var=Value(""), stage_var=Value(""),
                          archive_var=Value(""), close_pending=False, last_result={})
    value = {"full_test": "passed", "archive": "example/archive.json"}
    gui.ImageArchiverApp._finish_task(app, "result", "完整验证", value)
    assert value == {"full_test": "passed", "archive": "example/archive.json"}
    assert app.last_result["full_test"] == "passed"
    assert app.last_result["gui_event_loop_latency"] is app.last_ui_latency
    assert app.last_ui_latency["samples"] == 1
    assert app.status_var.get() == "已完成"
    assert any("不等于鼠标／浏览器延迟" in line for line in logs)


def test_gui_displays_mode_target_actual_and_adjustment_reason():
    app = SimpleNamespace(task_summary={}, _refresh_effective_parameters=lambda: None,
                          _append_log=lambda *args: None, stage_var=Value(""))
    gui.ImageArchiverApp._handle_operation_event(app, {
        "event": "effective_parameters", "resource_mode": "extreme", "resource_target_workers": 3,
        "resource_worker_ceiling": 6, "resource_adjustment_reason": "GUI delay", "effective_block_workers": 2,
    })
    assert app.task_summary["资源模式"] == "extreme"
    assert app.task_summary["当前目标并发"] == "3"
    assert app.task_summary["资源允许并行块数"] == "2"
    assert app.task_summary["调度调整原因"] == "GUI delay"
    gui.ImageArchiverApp._handle_operation_event(app, {"event": "parallel_batch", "active_block_workers": 1})
    assert app.task_summary["当前批次并行块数"] == "1"
