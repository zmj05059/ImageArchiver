"""A presentation-only CPU dashboard and floating HUD fed by the existing sampler.

Importing this module never creates a Tcl interpreter, samples hardware or starts
an authorization flow. All window operations run on the application's Tk thread.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
import time
import tkinter as tk
from typing import Any, Callable, Mapping


PALETTES = {
    "iOS 清爽": {
        "background": "#eef2f8",
        "card": "#ffffff",
        "hud_bg": "#f7f9fc",
        "text": "#13233a",
        "muted": "#5b6d85",
        "border": "#d9e2ef",
        "accent": "#087f8c",
        "accent_alt": "#2563eb",
        "tint": "#e3f3f5",
        "button": "#e4ebf5",
        "warning": "#d97706",
        "danger": "#dc2626",
        "ok": "#0d9488",
        "grid": "#e6edf7",
    },
    "电玩": {
        "background": "#0d111f",
        "card": "#171e33",
        "hud_bg": "#101628",
        "text": "#eef4ff",
        "muted": "#95a4c2",
        "border": "#283454",
        "accent": "#38f2e0",
        "accent_alt": "#7c9bff",
        "tint": "#15363f",
        "button": "#222d4a",
        "warning": "#f5b841",
        "danger": "#ff5c7c",
        "ok": "#2ee59d",
        "grid": "#202a45",
    },
}

_HISTORY_LIMIT = 48
_HUD_ALPHAS = (0.92, 0.78, 1.0)


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if math.isfinite(result) and low <= result <= high else None


def _value(value: Any, low: float, high: float, digits: int = 1) -> str:
    number = _number(value, low, high)
    return "—" if number is None else f"{number:.{digits}f}"


def _text(value: Any, limit: int = 180) -> str:
    return " ".join(str(value or "").split())[:limit]


def _gib(value: Any) -> str:
    number = _number(value, 0, 2**64)
    return "—" if number is None else f"{number / (1024**3):.1f} GiB"


def _parse_float(display: str) -> float | None:
    if not display or display == "—":
        return None
    try:
        val = float(display)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _thermal_color(palette: Mapping[str, str], temp_c: float | None) -> str:
    if temp_c is None:
        return palette["accent"]
    if temp_c >= 85.0:
        return palette.get("danger", palette["accent"])
    if temp_c >= 70.0:
        return palette.get("warning", palette["accent"])
    return palette.get("ok", palette["accent"])


def _load_color(palette: Mapping[str, str], load_pct: float | None) -> str:
    if load_pct is None:
        return palette["accent"]
    if load_pct >= 90.0:
        return palette.get("danger", palette["accent"])
    if load_pct >= 72.0:
        return palette.get("warning", palette["accent"])
    return palette["accent"]


def _draw_sparkline(
    canvas: Any,
    loads: list[float | None],
    temps: list[float | None],
    palette: Mapping[str, str],
    *,
    height: int = 58,
    mini: bool = False,
) -> None:
    """Draw dual CPU load & temperature history curves when full Canvas API exists."""
    if canvas is None:
        return
    canvas.delete("all")
    if not hasattr(canvas, "create_line"):
        return
    width = max(60, int(canvas.winfo_width() or 240))
    h = max(22, height)
    pad_y = 3 if mini else 6
    usable_h = max(10, h - pad_y * 2)

    if not mini:
        for frac in (0.25, 0.5, 0.75):
            y = pad_y + usable_h * frac
            canvas.create_line(0, y, width, y, fill=palette.get("grid", palette["border"]), width=1)

    def plot_series(series: list[float | None], scale_max: float, color: str, fill_area: bool = False) -> None:
        valid_points: list[tuple[float, float]] = []
        n = max(2, _HISTORY_LIMIT if not mini else 24)
        tail = series[-n:]
        step = width / float(max(1, n - 1))
        offset = n - len(tail)
        for idx, val in enumerate(tail):
            if val is None:
                continue
            clamped = max(0.0, min(1.0, val / scale_max))
            x = (offset + idx) * step
            y = pad_y + usable_h * (1.0 - clamped)
            valid_points.append((x, y))
        if len(valid_points) >= 2:
            if fill_area and hasattr(canvas, "create_polygon") and not mini:
                poly = [valid_points[0][0], h - pad_y]
                for px, py in valid_points:
                    poly.extend((px, py))
                poly.extend((valid_points[-1][0], h - pad_y))
                canvas.create_polygon(*poly, fill=palette["tint"], outline="")
            flat = [coord for pt in valid_points for coord in pt]
            canvas.create_line(*flat, fill=color, width=2)
        elif len(valid_points) == 1:
            px, py = valid_points[0]
            canvas.create_rectangle(px - 2, py - 2, px + 2, py + 2, fill=color, outline="")

    plot_series(loads, 100.0, palette["accent"], fill_area=True)
    plot_series(temps, 105.0, palette.get("warning", palette["accent_alt"]), fill_area=False)


@dataclass(frozen=True)
class MonitorReading:
    load: str
    temperature: str
    frequency: str
    vid: str
    memory: str
    memory_available: str
    memory_fraction: float | None
    processor: str
    badge: str
    healthy: bool
    detail: str
    status: str


def present_reading(data: Mapping[str, Any], status_text: str = "") -> MonitorReading:
    """Make a complete replacement view; missing/invalid values never carry over.

    Core Temp fields are usable only with a healthy reader status. VID remains a
    requested voltage, and frequency is the reported clock, not an effective
    per-core measurement. A separate sensor source can still supply temperature.
    """
    enabled = data.get("monitoring_enabled") is not False
    coretemp_ok = enabled and data.get("coretemp_status") in ("available", "limited")
    sensor_ok = enabled and data.get("sensor_status") in ("available", "limited")
    temperature_source = str(data.get("cpu_temperature_source") or "").casefold()
    temperature_is_coretemp = "coretemp" in temperature_source.replace(" ", "")
    temperature_ok = coretemp_ok or (sensor_ok and not temperature_is_coretemp)
    temperature = data.get("cpu_temperature_c") if temperature_ok else None
    total = _number(data.get("memory_total"), 1, 2**64) if enabled else None
    used = _number(data.get("memory_used"), 0, total) if total is not None else None
    available = _number(data.get("memory_available"), 0, total) if total is not None else None
    fraction = used / total if used is not None and total is not None else None
    memory = f"{_gib(used)} / {_gib(total)}"
    if coretemp_ok:
        badge = "传感器已连接" if data.get("coretemp_status") == "available" else "部分参数可用"
    elif not enabled:
        badge = "监控已关闭"
    else:
        badge = "等待传感器"
    gpu = _value(data.get("gpu_temperature_c") if sensor_ok else None, -100, 250)
    voltage = _value(data.get("cpu_voltage_v") if sensor_ok else None, 0, 10, 3)
    power = _value(data.get("cpu_power_w") if coretemp_ok else None, 0, 10000)
    disk_items = data.get("disk_temperatures", []) if sensor_ok else []
    disks = []
    if isinstance(disk_items, (list, tuple)):
        for item in disk_items[:3]:
            if not isinstance(item, Mapping):
                continue
            reading = _value(item.get("temperature_c"), -100, 250)
            if reading != "—":
                disks.append(f"{_text(item.get('name'), 24) or '磁盘'} {reading} °C")
    detail = (f"GPU  {gpu} °C     实测电压  {voltage} V     CPU 功率  {power} W\n"
              f"磁盘  {'  ·  '.join(disks) if disks else '未提供温度读数'}")
    message = _text(status_text, 1000) or _text(data.get("coretemp_message"), 1000)
    if not message:
        message = "等待硬件读数；传感器授权请使用主界面按钮。"
    age = _number(data.get("coretemp_callback_age_seconds"), 0, 86400) if coretemp_ok else None
    if age is not None:
        message += f"  回调年龄 {age:.1f} 秒（非硬件采样时间）。"
    return MonitorReading(
        load=_value(data.get("cpu_percent") if enabled else None, 0, 100),
        temperature=_value(temperature, -100, 250),
        frequency=_value(data.get("cpu_frequency_mhz") if coretemp_ok else None, 1, 20000, 0),
        vid=_value(data.get("cpu_vid_v") if coretemp_ok else None, .05, 5, 3),
        memory=memory, memory_available=f"可用 {_gib(available)}",
        memory_fraction=fraction,
        processor=_text(data.get("coretemp_cpu_name"), 100) if coretemp_ok else "",
        badge=badge, healthy=coretemp_ok, detail=detail, status=message,
    )


class CpuMonitorWindow(tk.Toplevel):
    """Independent, resizable monitor with opt-in always-on-top and floating HUD overlay."""

    def __init__(self, master: tk.Misc, on_merge: Callable[..., Any],
                 theme_name: str = "iOS 清爽") -> None:
        super().__init__(master)
        # Deliberately no transient(master): minimising the main window must not
        # hide a monitor used alongside another application.
        self._on_merge = on_merge
        self._theme_name = theme_name
        self._normal_geometry = "660x610"
        self._last_reading = present_reading({})
        self._last_update_monotonic: float | None = None
        self._display_expired = False
        self._styled: list[tuple[tk.Widget, str]] = []
        self._wrap_labels: list[tuple[tk.Label, int]] = []
        self._value_labels: list[tk.Label] = []
        self._captions: list[tk.Label] = []
        self._cards: list[tk.Frame] = []
        self._card_bars: dict[str, tk.Canvas] = {}
        self._values: dict[str, tk.StringVar] = {}
        self._history_load: list[float | None] = []
        self._history_temp: list[float | None] = []
        self._hud_mode = False
        self._alpha_index = 0
        self._pre_hud_topmost = False
        self._drag_origin: tuple[int, int] | None = None
        self._resize_job: str | None = None
        self._last_size: tuple[int, int] = (0, 0)
        self.topmost_var = tk.BooleanVar(self, False)
        self.compact_var = tk.BooleanVar(self, False)
        self.title("ImageArchiver · CPU 监控")
        self.geometry(self._normal_geometry)
        self.minsize(450, 510)
        self.protocol("WM_DELETE_WINDOW", self._request_merge)
        self.bind("<Escape>", self._request_merge)
        self.bind("<Configure>", self._resize, add="+")
        self._build()
        self.apply_theme(theme_name)
        self.update_readings({})

    def _frame(self, parent: tk.Misc, role: str = "background", **kwargs: Any) -> tk.Frame:
        widget = tk.Frame(parent, **kwargs)
        self._styled.append((widget, role))
        return widget

    def _label(self, parent: tk.Misc, role: str = "background", **kwargs: Any) -> tk.Label:
        widget = tk.Label(parent, anchor="w", justify="left", borderwidth=0, **kwargs)
        self._styled.append((widget, role))
        return widget

    def _button(self, parent: tk.Misc, text: str, command: Callable[..., Any]) -> tk.Button:
        widget = tk.Button(parent, text=text, command=command, relief="flat", borderwidth=0,
                           padx=10, pady=5, cursor="hand2", takefocus=True,
                           font=("Microsoft YaHei UI", 9))
        self._styled.append((widget, "button"))
        return widget

    def _build(self) -> None:
        self._card_bars = {}
        self._history_load = []
        self._history_temp = []
        self._hud_mode = False
        self._alpha_index = 0

        # Standard / Compact Dashboard Container
        self.body = self._frame(self, padx=18, pady=14)
        self.body.pack(fill="both", expand=True)
        header = self._frame(self.body)
        header.pack(fill="x")
        title = self._label(header, text="CPU 监控", font=("Microsoft YaHei UI", 17, "bold"))
        title.pack(side="left")
        title.bind("<Double-Button-1>", self._request_merge)
        self._button(header, "返回主界面", self._request_merge).pack(side="right")
        hud_toggle = getattr(self, "_enter_hud", self._request_merge)
        self._button(header, "悬浮小窗 ◰", hud_toggle).pack(side="right", padx=(0, 8))

        self.processor_label = self._label(self.body, "muted", font=("Microsoft YaHei UI", 9))
        self.processor_label.pack(fill="x", pady=(4, 8))
        self._wrap_labels.append((self.processor_label, 40))

        self.toolbar = self._frame(self.body)
        self.toolbar.pack(fill="x", pady=(0, 10))
        self.badge = self._label(self.toolbar, "badge", padx=10, pady=4,
                                 font=("Microsoft YaHei UI", 9, "bold"))
        self.badge.pack(side="left")
        for text, variable, command in (
            ("精简视图", self.compact_var, self._toggle_compact),
            ("始终置顶", self.topmost_var, self._toggle_topmost),
        ):
            control = tk.Checkbutton(self.toolbar, text=text, variable=variable, command=command,
                                     takefocus=True, relief="flat", borderwidth=0,
                                     padx=6, font=("Microsoft YaHei UI", 9), cursor="hand2")
            control.pack(side="right")
            self._styled.append((control, "check"))

        # Live Trend Sparkline Card
        self.trend_card = self._frame(self.body, "card", padx=12, pady=8, highlightthickness=1)
        self.trend_card.pack(fill="x", pady=(0, 10))
        trend_head = self._frame(self.trend_card, "card")
        trend_head.pack(fill="x")
        self._label(trend_head, "card_muted", text="实时性能趋势（近 48 次采样）",
                    font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.trend_legend = self._label(trend_head, "caption", text="━ 负载 %    ━ 温度 °C",
                                        font=("Microsoft YaHei UI", 8))
        self.trend_legend.pack(side="right")
        self.trend_canvas = tk.Canvas(self.trend_card, height=56, borderwidth=0, highlightthickness=0)
        self.trend_canvas.pack(fill="x", pady=(4, 0))
        self._styled.append((self.trend_canvas, "card_canvas"))

        # 2x2 Metric Grid with Per-Card Dynamic Bars
        grid = self._frame(self.body)
        grid.pack(fill="both", expand=True)
        grid.columnconfigure((0, 1), weight=1, uniform="metric")
        grid.rowconfigure((0, 1), weight=1, uniform="metric")
        for index, (key, label, unit, caption) in enumerate((
            ("load", "CPU 使用率", "%", "系统总逻辑负载"),
            ("temperature", "CPU 温度", "°C", "传感器报告核心温度"),
            ("frequency", "报告主频", "MHz", "实时时钟 · 非每核有效频率"),
            ("vid", "VID 请求电压", "V", "CPU 请求值 · 非实测 Vcore"),
        )):
            card = self._frame(grid, "card", padx=14, pady=10, highlightthickness=1)
            self._cards.append(card)
            card.grid(row=index // 2, column=index % 2, sticky="nsew",
                      padx=(0, 6) if index % 2 == 0 else (6, 0), pady=(0, 6) if index < 2 else (6, 0))
            self._label(card, "card_muted", text=label, font=("Microsoft YaHei UI", 9)).pack(fill="x")
            value_row = self._frame(card, "card")
            value_row.pack(fill="x", pady=(2, 4))
            value = tk.StringVar(self, "—")
            self._values[key] = value
            label_widget = self._label(value_row, "number", textvariable=value,
                                       font=("Segoe UI", 26, "bold"))
            label_widget.pack(side="left")
            self._value_labels.append(label_widget)
            self._label(value_row, "card_muted", text=unit, font=("Segoe UI", 10)).pack(side="left", padx=5, pady=(12, 0))
            mini_bar = tk.Canvas(card, height=3, borderwidth=0, highlightthickness=0)
            mini_bar.pack(fill="x", pady=(0, 4))
            self._styled.append((mini_bar, "bar"))
            self._card_bars[key] = mini_bar
            caption_label = self._label(card, "caption", text=caption, font=("Microsoft YaHei UI", 8))
            caption_label.pack(fill="x")
            self._captions.append(caption_label)

        memory = self._frame(self.body, pady=8)
        memory.pack(fill="x")
        self.memory_label = self._label(memory, font=("Microsoft YaHei UI", 9, "bold"))
        self.memory_label.pack(side="left")
        self.available_label = self._label(memory, "muted", font=("Microsoft YaHei UI", 9))
        self.available_label.pack(side="right")
        self.memory_bar = tk.Canvas(self.body, height=4, borderwidth=0, highlightthickness=0)
        self.memory_bar.pack(fill="x")
        self._styled.append((self.memory_bar, "bar"))

        self.details_frame = self._frame(self.body, pady=8)
        self.details_frame.pack(fill="x")
        self.details_label = self._label(self.details_frame, "muted", font=("Microsoft YaHei UI", 9))
        self.details_label.pack(fill="x")
        self._wrap_labels.append((self.details_label, 40))

        self.status_label = self._label(self.body, "muted", font=("Microsoft YaHei UI", 8))
        self.status_label.pack(fill="x", pady=(6, 0))
        self._wrap_labels.append((self.status_label, 40))

        # Floating Performance HUD Overlay Container (packed only when HUD mode is active)
        self.hud_frame = self._frame(self, "hud_card", padx=12, pady=8, highlightthickness=1)
        hud_top = self._frame(self.hud_frame, "hud_card")
        hud_top.pack(fill="x")
        self.hud_dot = self._label(hud_top, "hud_accent", text="● PERF HUD",
                                   font=("Consolas", 9, "bold"))
        self.hud_dot.pack(side="left", padx=(0, 8))
        self.hud_primary_var = tk.StringVar(self, "CPU —%  |  — °C  |  — MHz")
        self.hud_primary = self._label(hud_top, "hud_text", textvariable=self.hud_primary_var,
                                       font=("Segoe UI Semibold", 11, "bold"))
        self.hud_primary.pack(side="left")

        exit_hud = getattr(self, "_exit_hud", self._request_merge)
        cycle_alpha = getattr(self, "_cycle_hud_alpha", self._request_merge)
        self._button(hud_top, "×", self._request_merge).pack(side="right", padx=(4, 0))
        self._button(hud_top, "标准窗", exit_hud).pack(side="right", padx=(4, 0))
        self.hud_alpha_btn = self._button(hud_top, "92%", cycle_alpha)
        self.hud_alpha_btn.pack(side="right")

        hud_bottom = self._frame(self.hud_frame, "hud_card")
        hud_bottom.pack(fill="x", pady=(5, 0))
        self.hud_spark = tk.Canvas(hud_bottom, height=22, width=150, borderwidth=0, highlightthickness=0)
        self.hud_spark.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self._styled.append((self.hud_spark, "hud_canvas"))
        self.hud_secondary_var = tk.StringVar(self, "RAM — / —  ·  等待传感器")
        self.hud_secondary = self._label(hud_bottom, "hud_muted", textvariable=self.hud_secondary_var,
                                         font=("Microsoft YaHei UI", 8))
        self.hud_secondary.pack(side="right")

        drag_start = getattr(self, "_start_hud_drag", None)
        drag_move = getattr(self, "_do_hud_drag", None)
        if drag_start and drag_move:
            for drag_widget in (self.hud_frame, hud_top, hud_bottom, self.hud_dot, self.hud_primary, self.hud_secondary, self.hud_spark):
                drag_widget.bind("<ButtonPress-1>", drag_start)
                drag_widget.bind("<B1-Motion>", drag_move)

    def _start_hud_drag(self, event: Any) -> None:
        self._drag_origin = (int(getattr(event, "x_root", 0)), int(getattr(event, "y_root", 0)),
                             int(self.winfo_x()), int(self.winfo_y()))

    def _do_hud_drag(self, event: Any) -> None:
        origin = getattr(self, "_drag_origin", None)
        if not origin:
            return
        dx = int(getattr(event, "x_root", 0)) - origin[0]
        dy = int(getattr(event, "y_root", 0)) - origin[1]
        self.geometry(f"+{origin[2] + dx}+{origin[3] + dy}")

    def _enter_hud(self) -> None:
        if getattr(self, "_hud_mode", False):
            return
        if not self.compact_var.get():
            self._normal_geometry = self.geometry()
        self._hud_mode = True
        self._pre_hud_topmost = bool(self.topmost_var.get())
        self.body.pack_forget()
        self.hud_frame.pack(fill="both", expand=True)
        self.minsize(390, 74)
        try:
            self.overrideredirect(True)
        except (AttributeError, tk.TclError):
            pass
        if not self.topmost_var.get():
            self.topmost_var.set(True)
            self._toggle_topmost()
        self._apply_hud_alpha()
        self.geometry("475x78")
        self._draw_memory()

    def _exit_hud(self) -> None:
        if not getattr(self, "_hud_mode", False):
            return
        self._hud_mode = False
        self.hud_frame.pack_forget()
        try:
            self.overrideredirect(False)
        except (AttributeError, tk.TclError):
            pass
        try:
            self.attributes("-alpha", 1.0)
        except (AssertionError, AttributeError, tk.TclError):
            pass
        self.body.pack(fill="both", expand=True)
        if not self._pre_hud_topmost and self.topmost_var.get():
            self.topmost_var.set(False)
            self._toggle_topmost()
        if self.compact_var.get():
            self.minsize(440, 380)
            self.geometry("490x410")
        else:
            self.minsize(450, 510)
            self.geometry(self._normal_geometry)
        self._draw_memory()

    def _cycle_hud_alpha(self) -> None:
        self._alpha_index = (getattr(self, "_alpha_index", 0) + 1) % len(_HUD_ALPHAS)
        self._apply_hud_alpha()

    def _apply_hud_alpha(self) -> None:
        alpha = _HUD_ALPHAS[getattr(self, "_alpha_index", 0) % len(_HUD_ALPHAS)]
        if hasattr(self, "hud_alpha_btn"):
            self.hud_alpha_btn.configure(text=f"{int(round(alpha * 100))}%")
        try:
            self.attributes("-alpha", alpha)
        except (AssertionError, AttributeError, tk.TclError):
            pass

    def update_readings(self, data: Mapping[str, Any], status_text: str = "") -> None:
        self._last_update_monotonic = time.monotonic()
        self._display_expired = False
        self._apply_reading(present_reading(data, status_text))

    def expire_if_stale(self) -> bool:
        """Clear a stalled view; the main GUI calls this from its existing clock.

        This measures delivery to the UI, not hardware acquisition time. No extra
        timer, sampler or polling worker is owned by this window.
        """
        updated = self._last_update_monotonic
        if updated is None or self._display_expired or time.monotonic() - updated <= 5.0:
            return False
        self._display_expired = True
        if hasattr(self, "_history_load"):
            self._history_load.clear()
            self._history_temp.clear()
        reading = present_reading({}, "超过 5 秒未收到新读数；旧数值已清空，等待监控恢复。")
        self._apply_reading(replace(reading, badge="读数已过期"))
        return True

    def _apply_reading(self, reading: MonitorReading) -> None:
        self._last_reading = reading
        for name, variable in self._values.items():
            variable.set(getattr(reading, name))
        load_num = _parse_float(reading.load)
        temp_num = _parse_float(reading.temperature)
        history_load = getattr(self, "_history_load", None)
        history_temp = getattr(self, "_history_temp", None)
        if history_load is not None and history_temp is not None:
            if load_num is None and temp_num is None:
                history_load.clear()
                history_temp.clear()
            else:
                history_load.append(load_num)
                history_temp.append(temp_num)
                if len(history_load) > _HISTORY_LIMIT:
                    del history_load[:-_HISTORY_LIMIT]
                if len(history_temp) > _HISTORY_LIMIT:
                    del history_temp[:-_HISTORY_LIMIT]
        self.processor_label.configure(text=reading.processor or "独立性能监视器 · 与主界面共享低开销采样流")
        self.badge.configure(text=reading.badge)
        self.memory_label.configure(text=f"内存  {reading.memory}")
        self.available_label.configure(text=reading.memory_available)
        self.details_label.configure(text=reading.detail)
        if hasattr(self, "hud_primary_var"):
            freq_txt = f"{reading.frequency} MHz" if reading.frequency != "—" else "— MHz"
            self.hud_primary_var.set(f"CPU {reading.load}%  ·  {reading.temperature}°C  ·  {freq_txt}")
            self.hud_secondary_var.set(f"RAM {reading.memory}  ·  {reading.badge}")
        self._update_status()
        self._draw_memory()

    def _update_status(self) -> None:
        reading = self._last_reading
        text = reading.status
        if self.compact_var.get():
            text = "精简视图 · 可随时切换置顶或悬浮小窗；返回主界面查看完整日志。" if reading.healthy else text[:110]
        else:
            # Full diagnostics remain in the main window's saved run log.
            text = text[:240] + ("…" if len(text) > 240 else "")
        self.status_label.configure(text=text)

    def _toggle_topmost(self) -> None:
        enabled = bool(self.topmost_var.get())
        try:
            self.attributes("-topmost", enabled)
            if enabled:
                self.lift()
        except tk.TclError:
            # Keep the checkbox truthful if the window manager rejects a change.
            try:
                self.topmost_var.set(bool(self.tk.getboolean(self.attributes("-topmost"))))
            except tk.TclError:
                self.topmost_var.set(False)
            self.status_label.configure(text="无法切换置顶状态，请重新尝试。")

    def _toggle_compact(self) -> None:
        compact = bool(self.compact_var.get())
        if compact:
            self._normal_geometry = self.geometry()
            self.details_frame.pack_forget()
            self.processor_label.pack_forget()
            if hasattr(self, "trend_card"):
                self.trend_card.pack_forget()
            for caption in self._captions:
                caption.pack_forget()
            for card in self._cards:
                card.configure(pady=6)
            for label in self._value_labels:
                label.configure(font=("Segoe UI", 21, "bold"))
            self.minsize(440, 360)
            self.geometry("480x390")
        else:
            self.processor_label.pack(fill="x", pady=(4, 8), before=self.toolbar)
            if hasattr(self, "trend_card"):
                self.trend_card.pack(fill="x", pady=(0, 10), after=self.toolbar)
            self.details_frame.pack(fill="x", before=self.status_label)
            for caption in self._captions:
                caption.pack(fill="x")
            for card in self._cards:
                card.configure(pady=10)
            for label in self._value_labels:
                label.configure(font=("Segoe UI", 26, "bold"))
            self.minsize(450, 510)
            self.geometry(self._normal_geometry)
        self._update_status()

    def show_existing(self) -> None:
        self.deiconify()
        self.lift()

    def _request_merge(self, _event: Any = None) -> str:
        if getattr(self, "_hud_mode", False):
            try:
                self.overrideredirect(False)
                self.attributes("-alpha", 1.0)
            except (AssertionError, AttributeError, tk.TclError):
                pass
        self._on_merge()
        return "break"

    def _draw_memory(self) -> None:
        palette = PALETTES.get(self._theme_name, PALETTES["iOS 清爽"])
        width = max(1, self.memory_bar.winfo_width())
        self.memory_bar.delete("all")
        fraction = self._last_reading.memory_fraction
        if fraction is not None:
            self.memory_bar.create_rectangle(0, 0, width * fraction, 4,
                                             fill=palette["accent"], outline="")
        card_bars = getattr(self, "_card_bars", None)
        if card_bars:
            load_v = _parse_float(self._last_reading.load)
            temp_v = _parse_float(self._last_reading.temperature)
            freq_v = _parse_float(self._last_reading.frequency)
            vid_v = _parse_float(self._last_reading.vid)
            specs = (
                ("load", None if load_v is None else min(1.0, max(0.0, load_v / 100.0)), _load_color(palette, load_v)),
                ("temperature", None if temp_v is None else min(1.0, max(0.0, temp_v / 105.0)), _thermal_color(palette, temp_v)),
                ("frequency", None if freq_v is None else min(1.0, max(0.0, freq_v / 5500.0)), palette.get("accent_alt", palette["accent"])),
                ("vid", None if vid_v is None else min(1.0, max(0.0, vid_v / 1.6)), palette["accent"]),
            )
            for key, ratio, color in specs:
                bar = card_bars.get(key)
                if bar is not None:
                    bar.delete("all")
                    if ratio is not None:
                        bw = max(1, bar.winfo_width())
                        bar.create_rectangle(0, 0, bw * ratio, 3, fill=color, outline="")
        loads = getattr(self, "_history_load", [])
        temps = getattr(self, "_history_temp", [])
        if hasattr(self, "trend_canvas"):
            _draw_sparkline(self.trend_canvas, loads, temps, palette, height=56, mini=False)
        if hasattr(self, "hud_spark"):
            _draw_sparkline(self.hud_spark, loads, temps, palette, height=22, mini=True)

    def _resize(self, event: Any) -> None:
        if event.widget is not self:
            return
        new_size = (int(event.width), int(event.height))
        if abs(new_size[0] - self._last_size[0]) < 2 and abs(new_size[1] - self._last_size[1]) < 2:
            return
        self._last_size = new_size
        if getattr(self, "_resize_job", None):
            try:
                self.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.after(30, lambda w=new_size[0]: self._apply_debounced_resize(w))

    def _apply_debounced_resize(self, width: int) -> None:
        self._resize_job = None
        for label, margin in self._wrap_labels:
            label.configure(wraplength=max(180, width - margin))
        self._draw_memory()

    def apply_theme(self, theme_name: str) -> None:
        self._theme_name = theme_name if theme_name in PALETTES else "iOS 清爽"
        palette = PALETTES[self._theme_name]
        self.configure(background=palette["background"])
        for widget, role in self._styled:
            background = palette["background"]
            foreground = palette["text"]
            if role in ("card", "card_muted", "caption", "number", "card_canvas"):
                background = palette["card"]
            elif role in ("hud_card", "hud_text", "hud_muted", "hud_accent", "hud_canvas"):
                background = palette.get("hud_bg", palette["card"])
            if role in ("muted", "card_muted", "caption", "hud_muted"):
                foreground = palette["muted"]
            elif role in ("number", "hud_accent"):
                foreground = palette["accent"]
            elif role == "badge":
                background, foreground = palette["tint"], palette["accent"]
            elif role == "button":
                background = palette["button"]
                widget.configure(activebackground=palette["tint"], activeforeground=palette["accent"])
            elif role == "check":
                widget.configure(selectcolor=palette["card"], activebackground=palette["background"],
                                 activeforeground=palette["text"], highlightbackground=palette["background"])
            if role == "bar":
                widget.configure(background=palette["border"])
            elif role in ("card_canvas", "hud_canvas"):
                widget.configure(background=background)
            else:
                widget.configure(background=background)
                if isinstance(widget, (tk.Label, tk.Button, tk.Checkbutton)):
                    widget.configure(foreground=foreground)
                if role in ("card", "hud_card"):
                    border = palette["accent"] if role == "hud_card" else palette["border"]
                    widget.configure(highlightbackground=border, highlightcolor=border)
        self._draw_memory()
