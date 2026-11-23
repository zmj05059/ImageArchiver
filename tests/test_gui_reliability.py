import tkinter as tk
import gc

import pytest

from image_archiver.gui import ImageArchiverApp
from image_archiver.operation import OperationContext


@pytest.fixture
def app(gui_app):
    result = gui_app
    result.task_summary = None
    result.source_var.set("")
    result.output_var.set("")
    result.bench_source_var.set("")
    result.bench_output_var.set("")
    result.preset_var.set("均衡推荐")
    result._preset_selected()
    yield result


def test_preset_and_custom_snapshot(app):
    app.preset_var.set("跨主机兼容")
    app._preset_selected()
    assert app._performance().dictionary_mb == 8
    assert app.dictionary_mb_var.get() == "8"
    app.cpu_threads_var.set("1")
    assert app.preset_var.get() == "自定义"
    app.task_summary = {"7-Zip parameters": "task snapshot"}
    app.dictionary_mb_var.set("invalid")
    app._refresh_effective_parameters()
    assert "task snapshot" in str([app.effective_tree.item(i, "values") for i in app.effective_tree.get_children()])


def test_progress_is_coalesced_and_logs_bounded(app):
    for index in range(10000):
        app._enqueue_event({"event": "stage_progress", "completed": index})
    assert app.events.empty()
    assert app.latest["progress"]["completed"] == 9999
    for _ in range(12):
        app._append_log("x" * 40000)
    assert app.log.count("1.0", "end", "chars")[0] <= 300000


def test_restore_captures_tk_values_on_main_thread(app, monkeypatch, tmp_path):
    archive = tmp_path / "a.7z"
    archive.write_bytes(b"dummy")
    app.archive_var.set(str(archive))
    app.restore_dest_var.set(str(tmp_path / "restored"))
    captured = {}
    monkeypatch.setattr(app, "_run_task", lambda label, function, **kw: captured.update(function=function))
    monkeypatch.setattr("image_archiver.gui.discover_toolchain", lambda: None)
    monkeypatch.setattr("image_archiver.gui.restore_archive", lambda *args, **kw: kw)
    app.restore_ads_var.set(True)
    app.restore_acl_var.set(False)
    app._start_restore()
    app.restore_ads_var.set(False)
    app.restore_acl_var.set(True)
    result = captured["function"](OperationContext())
    assert result["restore_ads"] is True
    assert result["restore_acl"] is False


def test_blank_paths_rejected_without_work(app, monkeypatch):
    errors = []
    monkeypatch.setattr(app, "_input_error", lambda exc: errors.append(str(exc)))
    app._start_pack()
    app._start_benchmark()
    assert len(errors) == 2
    assert not app._busy()


def test_restore_does_not_claim_encoding_dictionary_applied(app):
    app.preset_var.set("自定义")
    app.dictionary_mb_var.set("invalid encoding value")
    app.memory_mb_var.set("256")
    value = app._restore_performance()
    summary = app._restore_summary(value)
    assert "-mem256mb" in summary["SREP 恢复参数"]
    assert "由已有归档决定" in summary["7-Zip 恢复字典"]
