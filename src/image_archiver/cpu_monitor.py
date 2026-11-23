"""A presentation-only CPU dashboard fed by the application's existing sampler.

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
        "background": "#f3f6fb", "card": "#ffffff", "text": "#172b46",
        "muted": "#62738a", "border": "#e2e8f1", "accent": "#087f8c",
        "tint": "#e7f4f5", "button": "#e9eef6", "warning": "#94620a",
    },
    "电玩": {
        "background": "#111526", "card": "#1d243a", "text": "#edf3ff",
        "muted": "#a5b2cc", "border": "#303b57", "accent": "#55decf",
        "tint": "#193b42", "button": "#2a3450", "warning": "#f3c976",
    },
}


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
    """Independent, resizable monitor with opt-in always-on-top placement."""

    def __init__(self, master: tk.Misc, on_merge: Callable[..., Any],
                 theme_name: str = "iOS 清爽") -> None:
        super().__init__(master)
        # Deliberately no transient(master): minimising the main window must not
        # hide a monitor used alongside another application.
        self._on_merge = on_merge
        self._theme_name = theme_name
        self._normal_geometry = "640x580"
        self._last_reading = present_reading({})
        self._last_update_monotonic: float | None = None
        self._display_expired = False
        self._styled: list[tuple[tk.Widget, str]] = []
        self._wrap_labels: list[tuple[tk.Label, int]] = []
        self._value_labels: list[tk.Label] = []
        self._captions: list[tk.Label] = []
        self._cards: list[tk.Frame] = []
        self._values: dict[str, tk.StringVar] = {}
        self.topmost_var = tk.BooleanVar(self, False)
        self.compact_var = tk.BooleanVar(self, False)
        self.title("ImageArchiver · CPU 监控")
        self.geometry(self._normal_geometry)
        self.minsize(440, 500)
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
        self.body = self._frame(self, padx=18, pady=14)
        self.body.pack(fill="both", expand=True)
        header = self._frame(self.body)
        header.pack(fill="x")
        title = self._label(header, text="CPU 监控", font=("Microsoft YaHei UI", 18, "bold"))
        title.pack(side="left")
        title.bind("<Double-Button-1>", self._request_merge)
        self._button(header, "返回主界面", self._request_merge).pack(side="right")
        self.processor_label = self._label(self.body, "muted", font=("Microsoft YaHei UI", 9))
        self.processor_label.pack(fill="x", pady=(3, 8))
        self._wrap_labels.append((self.processor_label, 40))
        self.toolbar = self._frame(self.body)
        self.toolbar.pack(fill="x", pady=(0, 12))
        self.badge = self._label(self.toolbar, "badge", padx=8, pady=4,
                                 font=("Microsoft YaHei UI", 9))
        self.badge.pack(side="left")
        for text, variable, command in (
            ("精简视图", self.compact_var, self._toggle_compact),
            ("始终置顶", self.topmost_var, self._toggle_topmost),
        ):
            control = tk.Checkbutton(self.toolbar, text=text, variable=variable, command=command,
                                     takefocus=True, relief="flat", borderwidth=0,
                                     padx=4, font=("Microsoft YaHei UI", 9), cursor="hand2")
            control.pack(side="right")
            self._styled.append((control, "check"))
        grid = self._frame(self.body)
        grid.pack(fill="both", expand=True)
        grid.columnconfigure((0, 1), weight=1, uniform="metric")
        grid.rowconfigure((0, 1), weight=1, uniform="metric")
        for index, (key, label, unit, caption) in enumerate((
            ("load", "CPU 使用率", "%", "系统总负载"),
            ("temperature", "CPU 温度", "°C", "传感器报告温度"),
            ("frequency", "报告频率", "MHz", "非每核有效频率"),
            ("vid", "VID 请求电压", "V", "请求值 · 非实测 Vcore"),
        )):
            card = self._frame(grid, "card", padx=12, pady=10, highlightthickness=1)
            self._cards.append(card)
            card.grid(row=index // 2, column=index % 2, sticky="nsew",
                      padx=(0, 6) if index % 2 == 0 else (6, 0), pady=(0, 6) if index < 2 else (6, 0))
            self._label(card, "card_muted", text=label, font=("Microsoft YaHei UI", 9)).pack(fill="x")
            value_row = self._frame(card, "card")
            value_row.pack(fill="x", pady=(2, 0))
            value = tk.StringVar(self, "—")
            self._values[key] = value
            label_widget = self._label(value_row, "number", textvariable=value,
                                       font=("Segoe UI", 27, "bold"))
            label_widget.pack(side="left")
            self._value_labels.append(label_widget)
            self._label(value_row, "card_muted", text=unit, font=("Segoe UI", 10)).pack(side="left", padx=5, pady=(13, 0))
            caption_label = self._label(card, "caption", text=caption, font=("Microsoft YaHei UI", 8))
            caption_label.pack(fill="x")
            self._captions.append(caption_label)
        memory = self._frame(self.body, pady=10)
        memory.pack(fill="x")
        self.memory_label = self._label(memory, font=("Microsoft YaHei UI", 9))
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
        self.status_label.pack(fill="x", pady=(8, 0))
        self._wrap_labels.append((self.status_label, 40))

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
        reading = present_reading({}, "超过 5 秒未收到新读数；旧数值已清空，等待监控恢复。")
        self._apply_reading(replace(reading, badge="读数已过期"))
        return True

    def _apply_reading(self, reading: MonitorReading) -> None:
        self._last_reading = reading
        for name, variable in self._values.items():
            variable.set(getattr(reading, name))
        self.processor_label.configure(text=reading.processor or "独立观察 · 与主界面共享读数")
        self.badge.configure(text=reading.badge)
        self.memory_label.configure(text=f"内存  {reading.memory}")
        self.available_label.configure(text=reading.memory_available)
        self.details_label.configure(text=reading.detail)
        self._update_status()
        self._draw_memory()

    def _update_status(self) -> None:
        reading = self._last_reading
        text = reading.status
        if self.compact_var.get():
            text = "精简视图 · 返回主界面可查看运行记录。" if reading.healthy else text[:110]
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
            for caption in self._captions:
                caption.pack_forget()
            for card in self._cards:
                card.configure(pady=6)
            for label in self._value_labels:
                label.configure(font=("Segoe UI", 21, "bold"))
            self.minsize(440, 360)
            self.geometry("480x390")
        else:
            self.processor_label.pack(fill="x", pady=(3, 8), before=self.toolbar)
            self.details_frame.pack(fill="x", before=self.status_label)
            for caption in self._captions:
                caption.pack(fill="x")
            for card in self._cards:
                card.configure(pady=10)
            for label in self._value_labels:
                label.configure(font=("Segoe UI", 27, "bold"))
            self.minsize(440, 500)
            self.geometry(self._normal_geometry)
        self._update_status()

    def show_existing(self) -> None:
        self.deiconify()
        self.lift()

    def _request_merge(self, _event: Any = None) -> str:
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

    def _resize(self, event: Any) -> None:
        if event.widget is not self:
            return
        for label, margin in self._wrap_labels:
            label.configure(wraplength=max(180, event.width - margin))
        self._draw_memory()

    def apply_theme(self, theme_name: str) -> None:
        self._theme_name = theme_name if theme_name in PALETTES else "iOS 清爽"
        palette = PALETTES[self._theme_name]
        self.configure(background=palette["background"])
        for widget, role in self._styled:
            background = palette["card"] if role in ("card", "card_muted", "caption", "number") else palette["background"]
            foreground = palette["muted"] if role in ("muted", "card_muted", "caption") else palette["text"]
            if role == "number":
                foreground = palette["accent"]
            if role == "badge":
                background, foreground = palette["tint"], palette["accent"]
            if role == "button":
                background = palette["button"]
                widget.configure(activebackground=palette["tint"], activeforeground=palette["accent"])
            if role == "check":
                widget.configure(selectcolor=palette["card"], activebackground=palette["background"],
                                 activeforeground=palette["text"], highlightbackground=palette["background"])
            if role == "bar":
                widget.configure(background=palette["border"])
            else:
                widget.configure(background=background)
                if isinstance(widget, (tk.Label, tk.Button, tk.Checkbutton)):
                    widget.configure(foreground=foreground)
                if role == "card":
                    widget.configure(highlightbackground=palette["border"], highlightcolor=palette["border"])
        self._draw_memory()
