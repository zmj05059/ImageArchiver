"""Exercise the real GUI event methods without constructing Tk or a sampler."""
from types import SimpleNamespace
import threading

from image_archiver import gui


class Variable:
    def __init__(self, value): self.value = value
    def get(self): return self.value
    def set(self, value): self.value = value


class Window:
    instances = []
    def __init__(self, master, on_merge, theme_name):
        self.master = master
        self.on_merge = on_merge
        self.theme_name = theme_name
        self.exists = True
        self.readings = []
        self.shows = 0
        self.__class__.instances.append(self)
    def winfo_exists(self): return self.exists
    def title(self, value): self.window_title = value
    def update_readings(self, data, status): self.readings.append((dict(data), status))
    def show_existing(self): self.shows += 1
    def destroy(self): self.exists = False


class App:
    _detach_monitor = gui.ImageArchiverApp._detach_monitor
    _merge_monitor = gui.ImageArchiverApp._merge_monitor
    _toggle_monitor = gui.ImageArchiverApp._toggle_monitor
    _refresh_sensor_hint = gui.ImageArchiverApp._refresh_sensor_hint
    _update_cpu_monitor = gui.ImageArchiverApp._update_cpu_monitor
    _handle_hardware = gui.ImageArchiverApp._handle_hardware
    _handle_sensor_action = gui.ImageArchiverApp._handle_sensor_action

    def __init__(self):
        self.monitor_window = None
        self.monitor_detached = False
        self.monitor_enabled = threading.Event()
        self.monitor_enabled.set()
        self.monitor_var = Variable(True)
        self.theme_var = Variable('iOS 清爽')
        self.hardware_sampler = None
        self._coretemp_launch_cancel = threading.Event()
        self._coretemp_action_result = None
        self._coretemp_launch_pending = False
        self._last_coretemp_data = {}
        self.minimized = False
        self.saved = 0
        for name in ('metrics', 'temperatures', 'sensor_status', 'sensor_hint',
                     'floating_metrics', 'floating_temperatures', 'floating_status'):
            setattr(self, name + '_var', Variable(''))
    def _save_settings(self): self.saved += 1
    def iconify(self): self.minimized = True
    def deiconify(self): self.minimized = False
    def lift(self): pass
    def _append_log(self, *args): pass


def install(monkeypatch):
    Window.instances = []
    monkeypatch.setattr(gui, 'CpuMonitorWindow', Window)
    monkeypatch.setattr(gui, 'apply_window_icon', lambda window: None)
    def forbidden(*args, **kwargs):
        raise AssertionError('detaching must not create a sampler or authorization action')
    monkeypatch.setattr(gui, 'HardwareSampler', forbidden)
    monkeypatch.setattr(gui.ImageArchiverApp, '_start_coretemp', forbidden)
    return App()


def test_double_click_reuses_single_window_and_keeps_monitor_enabled(monkeypatch):
    app = install(monkeypatch)
    assert app._detach_monitor() == 'break'
    first = app.monitor_window
    assert app.monitor_detached and app.minimized
    assert app.monitor_enabled.is_set() and not app.monitor_var.get()
    assert first.readings[0][0] == {}
    assert '2.7.2.8' in first.window_title
    assert app._detach_monitor() == 'break'
    assert app.monitor_window is first and len(Window.instances) == 1
    assert first.shows == 2
    assert not app._coretemp_launch_cancel.is_set()


def test_close_returns_to_parent_and_new_open_is_empty(monkeypatch):
    app = install(monkeypatch)
    app._detach_monitor()
    first = app.monitor_window
    first.on_merge()
    assert not first.exists and app.monitor_window is None
    assert not app.monitor_detached and not app.minimized
    assert app.monitor_var.get() and app.monitor_enabled.is_set()
    app._detach_monitor()
    assert app.monitor_window is not first
    assert app.monitor_window.readings == [({}, app.sensor_hint_var.get())]


def test_shared_samples_and_errors_reach_window_without_second_sampler(monkeypatch):
    app = install(monkeypatch)
    app._detach_monitor()
    data = {'cpu_percent': 42, 'cpu_temperature_c': 65, 'cpu_vid_v': 1.12,
            'cpu_frequency_mhz': 3200, 'coretemp_status': 'available',
            'coretemp_message': 'fresh callback'}
    app._handle_hardware(data)
    assert app.monitor_window.readings[-1][0] == data
    app._handle_sensor_action({'status': 'error', 'message': 'authorization unavailable'})
    assert app.monitor_window.readings[-1] == ({}, 'authorization unavailable')
    app._handle_hardware({'coretemp_status': 'stale'})
    assert app.monitor_window.readings[-1][0] == {'coretemp_status': 'stale'}


def test_hidden_or_destroyed_window_is_not_updated(monkeypatch):
    app = install(monkeypatch)
    app._update_cpu_monitor({'cpu_percent': 30}, 'no window')
    app._detach_monitor()
    window = app.monitor_window
    before = len(window.readings)
    window.destroy()
    app._update_cpu_monitor({'cpu_percent': 60}, 'destroyed')
    assert len(window.readings) == before


def test_disabled_updates_are_ignored(monkeypatch):
    app = install(monkeypatch)
    app._detach_monitor()
    before = len(app.monitor_window.readings)
    app.monitor_enabled.clear()
    app._handle_hardware({'cpu_percent': 80})
    assert len(app.monitor_window.readings) == before
