"""Headless GUI presenter checks; never launch Tk, Core Temp, or an archive job."""
from __future__ import annotations

import queue
import threading

import pytest

from image_archiver import coretemp_plugin, gui


class Variable:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Presenter:
    _start_coretemp = gui.ImageArchiverApp._start_coretemp
    _auto_start_coretemp = gui.ImageArchiverApp._auto_start_coretemp
    _toggle_monitor = gui.ImageArchiverApp._toggle_monitor
    _handle_sensor_action = gui.ImageArchiverApp._handle_sensor_action
    _refresh_sensor_hint = gui.ImageArchiverApp._refresh_sensor_hint
    _handle_hardware = gui.ImageArchiverApp._handle_hardware
    _update_cpu_monitor = gui.ImageArchiverApp._update_cpu_monitor

    def __init__(self):
        self.monitor_var = Variable(True)
        self.monitor_enabled = threading.Event()
        self.monitor_enabled.set()
        self.monitor_stop = threading.Event()
        self.monitor_detached = False
        self.hardware_sampler = None
        self._coretemp_launch_pending = False
        self._coretemp_startup_attempted = False
        self._coretemp_launch_cancel = threading.Event()
        self.close_pending = False
        self._coretemp_action_result = None
        self._last_coretemp_data = {}
        self.events = queue.Queue()
        self.logs = []
        for name in ("sensor_hint", "sensor_status", "metrics", "temperatures",
                     "floating_metrics", "floating_temperatures", "floating_status"):
            setattr(self, name + "_var", Variable())

    def _save_settings(self):
        pass

    def _append_log(self, message, level="info"):
        self.logs.append((message, level))


@pytest.mark.parametrize("status", ["error", "requires_elevation", "another_session_running"])
def test_launch_failure_remains_visible_after_unavailable_samples(status):
    app = Presenter()
    app._handle_sensor_action({"status": status, "message": "具体启动失败原因"})
    for _ in range(3):
        app._handle_hardware({"cpu_percent": 25, "coretemp_status": "unavailable",
                              "coretemp_message": "尚未启动"})
    assert app.sensor_hint_var.get() == "具体启动失败原因"
    assert "具体启动失败原因" in app.sensor_status_var.get()
    assert "具体启动失败原因" in app.floating_status_var.get()
    assert "CPU 25.0%" in app.metrics_var.get()
    assert app.logs == [("具体启动失败原因", "error")]


@pytest.mark.parametrize("status", ["available", "limited"])
def test_valid_callback_supersedes_error_then_stale_clears_display(status):
    app = Presenter()
    app._handle_sensor_action({"status": "error", "message": "旧错误"})
    app._handle_hardware({"coretemp_status": status, "coretemp_message": "新回调",
                          "cpu_temperature_c": 61, "cpu_vid_v": 1.1234,
                          "cpu_frequency_mhz": 3200})
    assert app.sensor_hint_var.get() == "新回调"
    assert "旧错误" not in app.sensor_status_var.get()
    assert "CPU 61.0°C" in app.temperatures_var.get()
    assert "VID 1.123 V（请求值）" in app.temperatures_var.get()
    assert "实测电压 不可用" in app.temperatures_var.get()
    assert "功率 不可用" in app.temperatures_var.get()
    app._handle_hardware(coretemp_plugin.empty_coretemp("stale", "旧读数已清除"))
    assert app.sensor_hint_var.get() == "旧读数已清除"
    assert "CPU 不可用" in app.temperatures_var.get()
    assert "VID 不可用" in app.temperatures_var.get()
    assert "主频 不可用" in app.temperatures_var.get()


def test_vid_small_changes_are_visible_and_never_shown_as_vcore():
    app = Presenter()
    outputs = []
    for vid in (1.123, 1.137):
        app._handle_hardware({"coretemp_status": "available", "cpu_vid_v": vid})
        outputs.append(app.temperatures_var.get())
    assert "VID 1.123 V（请求值）" in outputs[0]
    assert "VID 1.137 V（请求值）" in outputs[1]
    assert all("实测电压 不可用" in text for text in outputs)


def test_explicit_retry_enables_monitor_and_does_not_duplicate_pending_launch(monkeypatch):
    app = Presenter()
    app.monitor_var.set(False)
    app._toggle_monitor()
    app._handle_sensor_action({"status": "error", "message": "旧错误"})
    launches = []

    class DeferredThread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            launches.append(self.target)

    monkeypatch.setattr(gui.threading, "Thread", DeferredThread)
    monkeypatch.setattr(coretemp_plugin, "start_coretemp",
                        lambda **kwargs: {"status": "requires_elevation", "message": "没有管理员权限；未提权"})
    app._start_coretemp()
    app._start_coretemp()
    assert app.monitor_var.get() and app.monitor_enabled.is_set()
    assert len(launches) == 1
    assert "正在检查" in app.sensor_hint_var.get()
    assert "旧错误" not in app.sensor_hint_var.get()
    launches[0]()  # Fake launch result only; no native host or UAC.
    kind, result = app.events.get_nowait()
    assert kind == "sensor_action"
    app._handle_sensor_action(result)
    assert not app._coretemp_launch_pending
    assert app.sensor_hint_var.get() == "没有管理员权限；未提权"


def test_launch_exception_is_reported_and_survives_background_refresh(monkeypatch):
    app = Presenter()

    class InlineThread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    def fail_launch(**kwargs):
        raise OSError("bundle cannot be read")

    monkeypatch.setattr(gui.threading, "Thread", InlineThread)
    monkeypatch.setattr(coretemp_plugin, "start_coretemp", fail_launch)
    app._start_coretemp()
    _, result = app.events.get_nowait()
    app._handle_sensor_action(result)
    app._handle_hardware({"coretemp_status": "unavailable"})
    assert "bundle cannot be read" in app.sensor_hint_var.get()


def test_disabled_monitor_ignores_old_samples_without_touching_host():
    app = Presenter()
    app.monitor_var.set(False)
    app._toggle_monitor()
    app._handle_hardware({"coretemp_status": "available", "coretemp_message": "迟到回调",
                          "cpu_temperature_c": 60})
    assert "硬件监控已关闭" in app.sensor_hint_var.get()
    assert "60" not in app.temperatures_var.get()
    app.monitor_var.set(True)
    app._toggle_monitor()
    assert "迟到回调" not in app.sensor_hint_var.get()


def test_admin_startup_attempts_once_and_preserves_error(monkeypatch):
    app = Presenter()
    calls = []
    monkeypatch.setattr(gui, "is_administrator", lambda: True)
    def start(**kwargs):
        calls.append(kwargs)
        return {"status": "another_session_running", "message": "已有外部宿主"}
    monkeypatch.setattr(coretemp_plugin, "start_coretemp", start)
    class InlineThread:
        def __init__(self, *, target, **kwargs): self.target = target
        def start(self): self.target()
    monkeypatch.setattr(gui.threading, "Thread", InlineThread)
    app._auto_start_coretemp()
    _, result = app.events.get_nowait()
    app._handle_sensor_action(result)
    app._auto_start_coretemp()
    app._handle_hardware({"coretemp_status": "unavailable"})
    assert len(calls) == 1 and calls[0]["show_window"] is False
    assert calls[0]["allow_elevation"] is False
    assert not calls[0]["cancel_event"].is_set()
    assert "已有外部宿主" in app.sensor_hint_var.get()


@pytest.mark.parametrize("reason", ["disabled", "closing", "closed", "pending"])
def test_startup_respects_monitor_and_lifecycle(monkeypatch, reason):
    app = Presenter()
    monkeypatch.setattr(gui, "is_administrator", lambda: True)
    monkeypatch.setattr(gui.threading, "Thread", lambda **kwargs: pytest.fail("no launch"))
    if reason == "disabled":
        app.monitor_var.set(False)
        app._toggle_monitor()
    elif reason == "closing": app.close_pending = True
    elif reason == "closed": app.monitor_stop.set()
    else: app._coretemp_launch_pending = True
    app._auto_start_coretemp()
    assert app.monitor_var.get() is (reason != "disabled")
    # Enabling later does not silently retry the opening attempt.
    app.monitor_var.set(True)
    app.monitor_enabled.set()
    app.close_pending = False
    app.monitor_stop.clear()
    app._coretemp_launch_pending = False
    app._auto_start_coretemp()


def test_ordinary_startup_explains_permissions_without_launch_or_uac(monkeypatch):
    app = Presenter()
    monkeypatch.setattr(gui, "is_administrator", lambda: False)
    class InlineThread:
        def __init__(self, *, target, **kwargs): self.target = target
        def start(self): self.target()
    monkeypatch.setattr(gui.threading, "Thread", InlineThread)
    def attach(**kwargs):
        assert kwargs['attach_only'] is True and kwargs['background'] is True
        assert kwargs['allow_elevation'] is False
        return {'status': 'requires_elevation', 'message': '未连接；需点击授权，未自动提权'}
    monkeypatch.setattr(coretemp_plugin, 'start_coretemp', attach)
    app._auto_start_coretemp()
    _, result = app.events.get_nowait()
    app._handle_sensor_action(result)
    app._handle_hardware({"coretemp_status": "unavailable"})
    assert "需点击授权" in app.sensor_hint_var.get()
    assert "未自动提权" in app.sensor_hint_var.get()


def test_manual_attempt_supersedes_scheduled_autostart_and_off_latches_cancel(monkeypatch):
    app = Presenter()
    pending = []
    class DeferredThread:
        def __init__(self, *, target, **kwargs): self.target = target
        def start(self): pending.append(self.target)
    monkeypatch.setattr(gui.threading, "Thread", DeferredThread)
    def cancelled(**kwargs):
        assert kwargs["show_window"] is False and kwargs['background'] is True
        assert kwargs["cancel_event"].is_set()
        return {"status": "cancelled", "message": "已取消启动"}
    monkeypatch.setattr(coretemp_plugin, "start_coretemp", cancelled)
    app._start_coretemp()
    app._auto_start_coretemp()
    app.monitor_var.set(False)
    app._toggle_monitor()
    app.monitor_var.set(True)
    app._toggle_monitor()
    assert len(pending) == 1
    pending[0]()
    _, result = app.events.get_nowait()
    assert result["status"] == "cancelled"


def test_ordinary_click_requests_uac_once_and_cancel_stays_until_explicit_retry(monkeypatch):
    app = Presenter()
    requests, pending = [], []
    monkeypatch.setattr(gui, "is_administrator", lambda: False)
    def launch(**kwargs):
        requests.append(kwargs)
        return {"status": "uac_cancelled", "message": "已取消 Windows 授权，可再次点击"}
    monkeypatch.setattr(coretemp_plugin, "start_coretemp", launch)
    class DeferredThread:
        def __init__(self, *, target, **kwargs): self.target = target
        def start(self): pending.append(self.target)
    monkeypatch.setattr(gui.threading, "Thread", DeferredThread)
    app._auto_start_coretemp()
    assert len(pending) == 1
    pending.pop()()
    _, result = app.events.get_nowait()
    app._handle_sensor_action(result)
    assert requests.pop()['allow_elevation'] is False
    app._start_coretemp()
    app._start_coretemp()
    assert len(pending) == 1 and "UAC" in app.sensor_hint_var.get()
    pending.pop()()
    _, result = app.events.get_nowait()
    app._handle_sensor_action(result)
    assert requests[0]["allow_elevation"] is True
    assert requests[0]["show_window"] is False
    assert requests[0]['background'] is True and requests[0]['attach_only'] is False
    app._handle_hardware({"coretemp_status": "unavailable"})
    app._auto_start_coretemp()
    assert "已取消 Windows 授权" in app.sensor_hint_var.get()
    assert app.logs[-1][1] == "info" and pending == []
    app._start_coretemp()
    assert len(pending) == 1
