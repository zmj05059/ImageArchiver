"""Dashboard checks with no Tcl interpreter or hardware/product execution."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[4]
MODULE = ROOT / "workspaces/sensor-recovery-20261101-a66215c2/variants/cpu-monitor-2.7.2.8-20261115/src/image_archiver/cpu_monitor.py"
spec = importlib.util.spec_from_file_location("dashboard_under_test", MODULE)
monitor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = monitor
spec.loader.exec_module(monitor)


@pytest.fixture(autouse=True)
def forbid_tcl(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("The test attempted to create Tcl/Tk")
    monkeypatch.setattr(monitor.tk, "Tk", forbidden)
    monkeypatch.setattr(monitor.tk, "Tcl", forbidden)
    monkeypatch.setattr(monitor.tk.Toplevel, "__init__", forbidden)


def healthy(**overrides):
    data = dict(cpu_percent=42.5, cpu_temperature_c=67.25, cpu_frequency_mhz=4200.2,
                cpu_vid_v=1.2345, coretemp_status="available", sensor_status="limited",
                cpu_temperature_source="Core Temp plug-in callback / hottest reported core",
                memory_used=8 * 1024**3, memory_total=16 * 1024**3,
                memory_available=8 * 1024**3, coretemp_cpu_name="Example CPU",
                coretemp_message="回调正常", coretemp_callback_age_seconds=.25)
    data.update(overrides)
    return data


def test_reading_keeps_cpu_semantics_and_memory():
    reading = monitor.present_reading(healthy())
    assert (reading.load, reading.temperature, reading.frequency, reading.vid) == ("42.5", "67.2", "4200", "1.234")
    assert reading.memory == "8.0 GiB / 16.0 GiB"
    assert reading.memory_fraction == .5
    assert reading.memory_available == "可用 8.0 GiB"
    assert "实测电压  — V" in reading.detail
    assert "CPU 功率  — W" in reading.detail
    assert "非硬件采样时间" in reading.status


@pytest.mark.parametrize("invalid", [None, True, False, "52", float("nan"), float("inf"), -float("inf"), {}, 10**1000])
def test_invalid_numeric_values_clear_independently(invalid):
    reading = monitor.present_reading(healthy(cpu_percent=invalid, cpu_temperature_c=invalid,
                                             cpu_frequency_mhz=invalid, cpu_vid_v=invalid))
    assert (reading.load, reading.temperature, reading.frequency, reading.vid) == ("—",) * 4


@pytest.mark.parametrize("status", ["unavailable", "stale", "error", "pending", None])
@pytest.mark.parametrize("source", ["Core Temp plug-in callback", "CoreTemp SDK"])
def test_unhealthy_status_cannot_display_retained_sensor_numbers(status, source):
    reading = monitor.present_reading(healthy(coretemp_status=status, cpu_temperature_source=source))
    assert (reading.temperature, reading.frequency, reading.vid) == ("—",) * 3
    assert reading.load == "42.5"
    assert reading.processor == ""
    assert not reading.healthy
    assert "回调年龄" not in reading.status


def test_distinct_available_temperature_source_survives_coretemp_unavailable():
    reading = monitor.present_reading(healthy(coretemp_status="unavailable", cpu_temperature_source="Independent provider"))
    assert reading.temperature == "67.2"
    assert reading.vid == "—"


def test_disabled_monitor_clears_every_value_even_with_healthy_stale_dictionary():
    reading = monitor.present_reading(healthy(monitoring_enabled=False))
    assert (reading.load, reading.temperature, reading.frequency, reading.vid) == ("—",) * 4
    assert reading.memory_fraction is None
    assert reading.memory == "— / —"
    assert reading.badge == "监控已关闭"


@pytest.mark.parametrize("changes", [{"memory_used": 18 * 1024**3}, {"memory_used": -1},
                                    {"memory_total": 0}, {"memory_used": True}])
def test_invalid_memory_never_draws_outside_bar(changes):
    assert monitor.present_reading(healthy(**changes)).memory_fraction is None


def test_missing_followup_snapshot_does_not_retain_old_values():
    first = monitor.present_reading(healthy())
    second = monitor.present_reading({})
    assert first.temperature != "—"
    assert (second.load, second.temperature, second.frequency, second.vid) == ("—",) * 4
    assert second.memory_fraction is None


def test_malformed_disk_payload_is_bounded_and_skips_bad_values():
    reading = monitor.present_reading(healthy(disk_temperatures=["bad", {"name": "x", "temperature_c": True}, {"name": "C", "temperature_c": 40}, {"name": "ignored", "temperature_c": 50}]))
    assert "C 40.0 °C" in reading.detail
    assert "ignored" not in reading.detail
    assert "x " not in reading.detail


class Variable:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Widget:
    def __init__(self, *_args, **kwargs):
        self.options = dict(kwargs)
        self.packed = False
        self.pack_args = None
        self.bindings = {}

    def configure(self, **kwargs):
        self.options.update(kwargs)

    def pack(self, **kwargs):
        self.packed = True
        self.pack_args = kwargs

    def pack_forget(self):
        self.packed = False

    def bind(self, event, callback, **_kwargs):
        self.bindings[event] = callback

    def grid(self, **kwargs):
        self.grid_args = kwargs

    def columnconfigure(self, *_args, **_kwargs):
        pass

    def rowconfigure(self, *_args, **_kwargs):
        pass

    def winfo_width(self):
        return 400

    def delete(self, *_args):
        self.rect = None

    def create_rectangle(self, *args, **kwargs):
        self.rect = (args, kwargs)


class WindowHarness:
    # Use the actual presentation and window-control methods with fake widgets.
    _build = monitor.CpuMonitorWindow._build
    _frame = monitor.CpuMonitorWindow._frame
    _label = monitor.CpuMonitorWindow._label
    _button = monitor.CpuMonitorWindow._button
    _toggle_topmost = monitor.CpuMonitorWindow._toggle_topmost
    _toggle_compact = monitor.CpuMonitorWindow._toggle_compact
    _request_merge = monitor.CpuMonitorWindow._request_merge
    show_existing = monitor.CpuMonitorWindow.show_existing
    update_readings = monitor.CpuMonitorWindow.update_readings
    expire_if_stale = monitor.CpuMonitorWindow.expire_if_stale
    _apply_reading = monitor.CpuMonitorWindow._apply_reading
    _update_status = monitor.CpuMonitorWindow._update_status
    _draw_memory = monitor.CpuMonitorWindow._draw_memory

    def __init__(self):
        self.topmost_var = Variable(False)
        self.compact_var = Variable(False)
        self._theme_name = "iOS 清爽"
        self._styled = []
        self._wrap_labels = []
        self._value_labels = []
        self._captions = []
        self._cards = []
        self._values = {}
        self._last_reading = monitor.present_reading({})
        self._last_update_monotonic = None
        self._display_expired = False
        self._normal_geometry = "640x580+30+40"
        self.current_geometry = self._normal_geometry
        self.attribute_calls = []
        self.topmost = False
        self.lifts = 0
        self.deiconifies = 0
        self.merges = 0
        self._on_merge = self.merge
        self.tk = SimpleNamespace(getboolean=bool)

    def merge(self):
        self.merges += 1

    def attributes(self, name, *values):
        assert name == "-topmost"
        self.attribute_calls.append((name, values))
        if values:
            self.topmost = values[0]
        return self.topmost

    def lift(self):
        self.lifts += 1

    def deiconify(self):
        self.deiconifies += 1

    def geometry(self, value=None):
        if value is not None:
            self.current_geometry = value
        return self.current_geometry

    def minsize(self, width, height):
        self.minimum = (width, height)


@pytest.fixture
def window(monkeypatch):
    for widget in ("Frame", "Label", "Button", "Checkbutton", "Canvas"):
        monkeypatch.setattr(monitor.tk, widget, Widget)
    monkeypatch.setattr(monitor.tk, "StringVar", lambda _master, value: Variable(value))
    fake = WindowHarness()
    fake._build()
    return fake


def test_topmost_can_be_enabled_then_disabled_at_any_time(window):
    window.topmost_var.set(True)
    window._toggle_topmost()
    assert window.topmost is True and window.lifts == 1
    window.topmost_var.set(False)
    window._toggle_topmost()
    assert window.topmost is False and window.lifts == 1
    assert window.attribute_calls == [("-topmost", (True,)), ("-topmost", (False,))]


def test_rejected_topmost_change_reverts_checkbox_to_actual_state(window):
    def rejecting(_name, *values):
        if values:
            raise monitor.tk.TclError("denied")
        return False
    window.attributes = rejecting
    window.topmost_var.set(True)
    window._toggle_topmost()
    assert window.topmost_var.get() is False
    assert "无法切换" in window.status_label.options["text"]


def test_show_existing_raises_same_window_and_does_not_merge(window):
    window.show_existing()
    assert window.deiconifies == 1 and window.lifts == 1 and window.merges == 0


def test_merge_callback_is_single_and_returns_break(window):
    assert window._request_merge() == "break"
    assert window.merges == 1


def test_only_title_is_bound_for_double_click_not_checkboxes(window):
    bindings = [widget for widget, _role in window._styled if "<Double-Button-1>" in widget.bindings]
    assert len(bindings) == 1 and bindings[0].options["text"] == "CPU 监控"
    controls = [widget for widget, role in window._styled if role == "check"]
    assert {control.options["text"] for control in controls} == {"始终置顶", "精简视图"}
    assert all(not control.bindings for control in controls)


def test_compact_keeps_controls_and_restores_normal_position(window):
    window.compact_var.set(True)
    window._toggle_compact()
    assert not window.details_frame.packed and not window.processor_label.packed
    assert all(not caption.packed for caption in window._captions)
    assert all(widget.packed for widget, role in window._styled if role == "check")
    window.compact_var.set(False)
    window._toggle_compact()
    assert window.details_frame.packed and window.processor_label.packed
    assert window.processor_label.pack_args["before"] is window.toolbar
    assert all(caption.packed for caption in window._captions)
    assert window.current_geometry == "640x580+30+40"


def test_render_replaces_every_value_and_clears_memory_bar(window):
    window.update_readings(healthy())
    assert window._values["temperature"].get() == "67.2"
    assert window.memory_bar.rect[0] == (0, 0, 200, 4)
    window.update_readings({}, "读取失败")
    assert all(variable.get() == "—" for variable in window._values.values())
    assert window.memory_bar.rect is None
    assert window.status_label.options["text"] == "读取失败"


def test_stalled_delivery_expires_once_and_fresh_delivery_recovers(window, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    window.update_readings(healthy())
    clock[0] = 105.0
    assert window.expire_if_stale() is False
    clock[0] = 105.01
    assert window.expire_if_stale() is True
    assert all(variable.get() == "—" for variable in window._values.values())
    assert window.memory_bar.rect is None
    assert window.badge.options["text"] == "读数已过期"
    assert "旧数值已清空" in window.status_label.options["text"]
    assert window.expire_if_stale() is False
    clock[0] = 106
    window.update_readings(healthy(cpu_percent=17))
    assert window._values["load"].get() == "17.0"
    assert window.badge.options["text"] == "传感器已连接"


def test_expiry_before_any_delivery_is_noop(window):
    assert window.expire_if_stale() is False
