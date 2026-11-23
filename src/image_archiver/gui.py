from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from .cpu_monitor import CpuMonitorWindow
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from . import __version__
from .app_icon import apply_window_icon
from .errors import ImageArchiverError
from .hardware import HardwareSampler
from .coretemp_plugin import is_administrator
from .operation import OperationCancelled, OperationContext
from .paths import normalize_user_path, resolve_archive_output
from .performance import DICTIONARY_SIZES_MB, SREP_ACCELERATORS, PerformanceOptions, make_preset, parse_size, resource_limits, available_dictionary_sizes
from .archive_api import PackOptions, benchmark_source, default_benchmark_work_root, default_work_root, inspect_archive, pack_archive, restore_archive, verify_archive, validate_resource_mode
from .chunked import resolve_bundle_output, preview_plan
from .tools import discover_toolchain
from .util import atomic_write_json, format_bytes
from .gui_session import GuiSession, SHARED_PREFERENCE_KEYS


PRESETS = {"均衡推荐": "auto", "持久存储·极致压缩": "extreme_storage", "快速归档与恢复": "fast", "省时归档·外层存储": "store_outer", "低内存恢复": "fast_restore", "跨主机兼容": "compatible", "自定义": "custom"}
RESOURCE_MODES = {"平衡资源": "balanced", "极致性能": "extreme"}
NTFS = {"基础（时间与属性）": "none", "附加数据流": "ads", "数据流与访问权限": "full"}
METADATA = {"保留时间与属性": "basic", "极简裸文件（保留内容与路径）": "minimal"}
RESTORE_METADATA = {"遵循归档记录": "archive", **METADATA}
MEDIA = {"原链路混合处理": "mixed", "图片／视频分组（视频原字节）": "separate"}
THEMES = {
    "电玩": ("#100d28", "#21183f", "#f3edff", "#bab0db", "#35f2df", "#bb287f"),
    "iOS 清爽": ("#f2f2f7", "#ffffff", "#18202e", "#596477", "#007aff", "#007aff"),
}
STAGES = {"tar": "打包文件", "precomp": "可逆预处理", "srep": "跨文件去重", "7z": "最终压缩",
          "seven_zip": "最终压缩", "scan": "扫描源文件", "verify": "完整校验", "final_seal": "封装交付"}


def _settings_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ImageArchiver" / "settings.json"


def _load_settings() -> dict[str, Any]:
    try:
        with _settings_path().open('rb') as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return {}
        value = json.loads(raw.decode('utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class ImageArchiverApp(tk.Tk):
    """Tk is confined to the main thread; workers receive immutable task inputs."""

    def __init__(self, *, start_monitor: bool = True) -> None:
        super().__init__()
        apply_window_icon(self)
        self.title(f"ImageArchiver {__version__} · 无损冷归档")
        self.geometry(f"{min(1120, self.winfo_screenwidth()-70)}x{min(780, self.winfo_screenheight()-100)}")
        self.minsize(800, 600)
        self.option_add("*Font", ("Microsoft YaHei UI", 10))
        self.gui_session = None
        self._settings_warning = None
        try:
            self.gui_session = GuiSession(_settings_path())
            self.settings = self.gui_session.initial_settings
            self.title(f"ImageArchiver {__version__} · 无损冷归档 · 窗口 {self.gui_session.session_id[:6]}")
        except (OSError, ValueError) as exc:
            # An unwritable preferences folder cannot disable archive work or
            # make this window fall back to publishing shared task paths.
            self.settings = {k: v for k, v in _load_settings().items() if k in SHARED_PREFERENCE_KEYS}
            self._settings_warning = '本窗口设置无法保存，将仅保留在内存中：' + str(exc)
        self.page_canvases: list[tk.Canvas] = []
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=512)
        self.latest: dict[str, Any] = {}
        self.latest_lock = threading.Lock()
        self.worker: threading.Thread | None = None
        self.hardware_sampler: HardwareSampler | None = None
        self._coretemp_launch_pending = False
        self._coretemp_startup_attempted = False
        self._coretemp_launch_cancel = threading.Event()
        self._coretemp_action_result: dict[str, Any] | None = None
        self._last_coretemp_data: dict[str, Any] = {}
        self.monitor_window: tk.Toplevel | None = None
        self.monitor_detached = False
        self.context: OperationContext | None = None
        self.monitor_stop = threading.Event()
        self.monitor_enabled = threading.Event()
        self.detail_output = threading.Event()
        self.close_pending = False
        self.started_at: float | None = None
        self.task_summary: dict[str, str] | None = None
        self.last_result: dict[str, Any] = {}
        self.last_ui_latency: dict[str, Any] = {}
        self._loading = True
        self._make_variables()
        if self.monitor_var.get():
            self.monitor_enabled.set()
        self._build_ui()
        self._loading = False
        self._apply_theme()
        self._preset_selected()
        self._refresh_effective_parameters()
        self._preview_output()
        self._mode_controls()
        if self._settings_warning:
            self._append_log(self._settings_warning, 'error')
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Control-Return>", lambda _: self._start_pack())
        self.bind("<Escape>", lambda _: self._cancel())
        self.after(100, self._drain_events)
        self._ui_latency_due = time.monotonic() + 0.1
        self.after(100, self._sample_ui_latency)
        self.after(500, self._update_clock)
        if start_monitor:
            threading.Thread(target=self._monitor_loop, name="hardware-monitor", daemon=True).start()
            self.after(250, self._auto_start_coretemp)

    def _make_variables(self) -> None:
        self.saved_vars: dict[str, tk.Variable] = {}
        def variable(name: str, default: Any, kind=tk.StringVar):
            value = self.settings.get(name, default)
            if kind is tk.BooleanVar and type(value) is not bool:
                value = default
            result = kind(self, value=value)
            self.saved_vars[name] = result
            return result
        for name in ("source", "output", "work", "archive", "restore_dest", "operation_work", "bench_source", "bench_output", "bench_work"):
            setattr(self, name + "_var", variable(name, ""))
        self.theme_var = variable("theme", "iOS 清爽")
        if self.theme_var.get() not in THEMES:
            self.theme_var.set("iOS 清爽")
        self.preset_var = variable("preset", "均衡推荐")
        if self.preset_var.get() not in PRESETS:
            self.preset_var.set("均衡推荐")
        self.resource_mode_var = variable("resource_mode", "平衡资源")
        if self.resource_mode_var.get() not in RESOURCE_MODES:
            self.resource_mode_var.set("平衡资源")
        self.ntfs_var = variable("ntfs_policy", "基础（时间与属性）")
        if self.ntfs_var.get() not in NTFS:
            self.ntfs_var.set("基础（时间与属性）")
        for name, default in (("cpu_threads", 0), ("memory_mb", 0), ("dictionary_mb", 0), ("level", 9), ("srep_accel", 2)):
            # StringVar deliberately permits partial numeric input without Tcl exceptions.
            setattr(self, name + "_var", variable(name, str(default)))
        self.volume_size_var = variable("volume_size", "0")
        self.chunk_size_var = variable("chunk_size", "512m")
        self.cache_extra_var = variable("cache_extra", "")
        self.mode_var = variable("archive_mode", "分块安全模式（推荐）")
        if self.mode_var.get() not in ("分块安全模式（推荐）", "旧版单体 7z"):
            self.mode_var.set("分块安全模式（推荐）")
        self.similarity_var = variable("similarity_order", False, tk.BooleanVar)
        self.block_workers_var = variable("block_workers", "0")
        self.metadata_policy_var = variable("metadata_policy", "保留时间与属性")
        self.restore_metadata_var = variable("restore_metadata_policy", "遵循归档记录")
        self.media_policy_var = variable("media_policy", "原链路混合处理")
        for value, choices, default in ((self.metadata_policy_var, METADATA, "保留时间与属性"),
                                         (self.restore_metadata_var, RESTORE_METADATA, "遵循归档记录"),
                                         (self.media_policy_var, MEDIA, "原链路混合处理")):
            if value.get() not in choices:
                value.set(default)
        self.monitor_var = variable("monitor_enabled", True, tk.BooleanVar)
        self.forecast_var = tk.StringVar(value="运行空间预检后显示缓存峰值与交付空间预算；预算不等于预留空间。")
        self.eta_var = tk.StringVar(value="剩余时间：待完成首块后估算")
        for name, default in (("zone", False), ("full_verify", True), ("keep_work", False), ("solid", True),
                              ("precomp_intense", True), ("restore_ads", True), ("restore_acl", False)):
            setattr(self, name + "_var", variable(name, default, tk.BooleanVar))
        self.overwrite_var = tk.BooleanVar(value=False)  # Never persist destructive consent.
        self.detail_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="就绪")
        self.stage_var = tk.StringVar(value="选择源目录和保存位置即可开始")
        self.elapsed_var = tk.StringVar(value="00:00:00")
        self.output_preview_var = tk.StringVar()
        self.parameters_status_var = tk.StringVar(value="下次任务参数预览")
        self.metrics_var = tk.StringVar(value="CPU —    内存 —    可用内存 —")
        self.temperatures_var = tk.StringVar(value="CPU 温度 —    GPU 温度 —    硬盘温度 —")
        self.sensor_status_var = tk.StringVar(value="CPU/内存监控已准备；普通权限下可点击按钮为内置传感器授权")
        self.sensor_hint_var = tk.StringVar(value="CPU 温度 / VID / 频率：启动传感器后等待读数；普通权限下点击会请求 Windows UAC 授权。")
        self.floating_metrics_var = tk.StringVar(value="等待硬件读数")
        self.floating_temperatures_var = tk.StringVar(value="")
        self.floating_status_var = tk.StringVar(value="双击此窗口回到主界面；关闭窗口也会合并。")
        for name in ("cpu_threads", "memory_mb", "dictionary_mb", "level", "srep_accel", "solid", "precomp_intense"):
            getattr(self, name + "_var").trace_add("write", self._custom_changed)
        for var in (self.preset_var, self.volume_size_var, self.full_verify_var):
            var.trace_add("write", lambda *_: self._refresh_effective_parameters())
        for var in (self.resource_mode_var, self.block_workers_var, self.metadata_policy_var, self.media_policy_var, self.similarity_var, self.chunk_size_var):
            var.trace_add("write", lambda *_: self._refresh_effective_parameters())
        for var in (self.source_var, self.output_var):
            var.trace_add("write", lambda *_: self._preview_output())
        self.mode_var.trace_add("write", lambda *_: (self._preview_output(), self._mode_controls()))

    def _build_ui(self) -> None:
        header = ttk.Frame(self, padding=(16, 10))
        header.pack(fill="x")
        ttk.Label(header, text="无损冷归档", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text=f"  {__version__}", style="Muted.TLabel").pack(side="left")
        theme = ttk.Combobox(header, textvariable=self.theme_var, values=list(THEMES), state="readonly", width=12)
        theme.pack(side="right")
        theme.bind("<<ComboboxSelected>>", lambda _: self._apply_theme())
        ttk.Label(header, text="主题  ").pack(side="right")
        self.arcade_strip = tk.Canvas(self, height=22, highlightthickness=0)
        self.arcade_strip.pack(fill="x", padx=16)
        self.arcade_strip.bind("<Configure>", lambda _: self._draw_arcade_strip())
        metrics = self.metrics_frame = ttk.Frame(self, padding=(16, 0, 16, 8))
        metrics.pack(fill="x")
        ttk.Checkbutton(metrics, text="硬件监控", variable=self.monitor_var, command=self._toggle_monitor).pack(side="right")
        self.main_metric_labels = [ttk.Label(metrics, textvariable=self.metrics_var),
                                  ttk.Label(metrics, textvariable=self.temperatures_var, style="Muted.TLabel", wraplength=990)]
        for label in self.main_metric_labels:
            label.pack(anchor="w")
            label.bind("<Double-Button-1>", self._detach_monitor)
        sensor_row = ttk.Frame(metrics)
        sensor_row.pack(fill="x", pady=(4, 0))
        sensor_button = ttk.Button(sensor_row, text="启动内置传感器" if is_administrator() else "授权并启动传感器", command=self._start_coretemp)
        sensor_button.pack(side="right", padx=(8, 0))
        sensor_hint = ttk.Label(sensor_row, textvariable=self.sensor_hint_var, style="Muted.TLabel", wraplength=760)
        sensor_hint.pack(side="left", fill="x", expand=True)
        sensor_row.bind("<Configure>", lambda event: sensor_hint.configure(
            wraplength=max(200, event.width - sensor_button.winfo_reqwidth() - 12)))
        metrics.bind("<Double-Button-1>", self._detach_monitor)
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=16)
        self.task_buttons: list[ttk.Button] = []
        self.pack_tab = self._tab("归档")
        self._path_row(self.pack_tab, "源目录", self.source_var, "directory")
        self._path_row(self.pack_tab, "保存位置", self.output_var, "output")
        self._path_row(self.pack_tab, "缓存目录", self.work_var, "directory")
        mode_row = ttk.Frame(self.pack_tab)
        mode_row.pack(fill="x", pady=4)
        ttk.Label(mode_row, text="归档模式", width=10).pack(side="left")
        ttk.Combobox(mode_row, textvariable=self.mode_var, values=["分块安全模式（推荐）", "旧版单体 7z"], state="readonly", width=27).pack(side="left")
        ttk.Label(mode_row, text="  .iar 是完整目录集合，迁移时请整体复制。", style="Muted.TLabel").pack(side="left")
        self._path_row(self.pack_tab, "备用缓存", self.cache_extra_var, "cache_add")
        ttk.Label(self.pack_tab, text="管理备用缓存可添加多个目录并调整顺序；也可用 | 分隔路径。仅在块边界或当前块安全重试时切换。", style="Muted.TLabel").pack(anchor="w")
        ttk.Label(self.pack_tab, textvariable=self.forecast_var, style="Muted.TLabel", wraplength=960).pack(anchor="w", pady=4)
        ttk.Label(self.pack_tab, textvariable=self.output_preview_var, style="Muted.TLabel", wraplength=980).pack(anchor="w", pady=(2, 6))
        ttk.Label(self.pack_tab, text="基础模式记录父目录辅助索引（大目录可能限时截断）；极简模式跳过它。同级目录内容不归档。", style="Muted.TLabel").pack(anchor="w")
        line = ttk.Frame(self.pack_tab)
        line.pack(fill="x", pady=8)
        self.full_check = ttk.Checkbutton(line, text="完整还原校验", variable=self.full_verify_var)
        self.full_check.pack(side="left")
        self.keep_check = ttk.Checkbutton(line, text="旧单体保留中间文件", variable=self.keep_work_var)
        self.keep_check.pack(side="left", padx=12)
        self.overwrite_check = ttk.Checkbutton(line, text="旧单体替换同名归档", variable=self.overwrite_var)
        self.overwrite_check.pack(side="left")
        self._buttons(self.pack_tab, [("开始归档", self._start_pack), ("空间预检", self._start_plan), ("继续中断作业…", self._resume_pack)])
        recovery = self._tab("恢复与验证")
        self._path_row(recovery, "归档文件", self.archive_var, "archive")
        self._path_row(recovery, "恢复到", self.restore_dest_var, "directory")
        self._path_row(recovery, "缓存目录", self.operation_work_var, "directory")
        row = ttk.Frame(recovery)
        row.pack(fill="x", pady=8)
        ttk.Checkbutton(row, text="恢复附加数据流", variable=self.restore_ads_var).pack(side="left")
        ttk.Checkbutton(row, text="恢复访问权限（可能需要权限）", variable=self.restore_acl_var).pack(side="left", padx=12)
        ttk.Combobox(recovery, textvariable=self.restore_metadata_var, values=list(RESTORE_METADATA), state="readonly", width=35).pack(anchor="w", pady=4)
        ttk.Label(recovery, text="极简只还原原始字节与路径，不恢复文件系统时间／属性／数据流／权限；文件内 EXIF、ICC、音视频轨道不变。", style="Muted.TLabel").pack(anchor="w")
        ttk.Label(recovery, text="分块归档选 .iar 内的 archive.json；旧分卷选 .volumes.json 或首卷。恢复中断后选相同归档和目标再次恢复。", style="Muted.TLabel").pack(anchor="w")
        self._buttons(recovery, [("恢复文件", self._start_restore), ("完整验证", lambda: self._start_verify(True)),
                                 ("快速检查", lambda: self._start_verify(False)), ("查看清单", self._start_inspect)])
        settings = self._tab("性能与高级设置")
        row = ttk.Frame(settings)
        row.pack(fill="x")
        ttk.Label(row, text="压缩预设  ").pack(side="left")
        preset = ttk.Combobox(row, textvariable=self.preset_var, values=list(PRESETS), state="readonly", width=16)
        preset.pack(side="left")
        preset.bind("<<ComboboxSelected>>", lambda _: self._preset_selected())
        ttk.Label(row, text="  按任务开始时的可用资源选择；不是实测最优值。", style="Muted.TLabel").pack(side="left")
        resource_row = ttk.Frame(settings)
        resource_row.pack(fill="x", pady=(6, 0))
        ttk.Label(resource_row, text="资源模式  ").pack(side="left")
        ttk.Combobox(resource_row, textvariable=self.resource_mode_var, values=list(RESOURCE_MODES),
                     state="readonly", width=16).pack(side="left")
        ttk.Label(resource_row, text="  适用于分块归档／完整验证／恢复；压缩参数保持所选预设。", style="Muted.TLabel").pack(side="left")
        body = ttk.Frame(settings)
        body.pack(fill="both", expand=True, pady=8)
        manual = ttk.Frame(body)
        manual.pack(side="left", fill="y", padx=(0, 12))
        controls = [("并行块数", self.block_workers_var, list(range(0, 9))),
                    ("7-Zip 线程", self.cpu_threads_var, [0, *range(1, (os.cpu_count() or 1)+1)]),
                    ("内存策略 MiB", self.memory_mb_var, [0, *resource_limits()["memory_choices_mb"]]),
                    ("字典 MiB", self.dictionary_mb_var, [0, *DICTIONARY_SIZES_MB]),
                    ("压缩等级", self.level_var, list(range(0, 10))),
                    ("SREP 加速", self.srep_accel_var, list(SREP_ACCELERATORS)),
                    ("交付单块/分卷", self.volume_size_var, ["0", "700m", "2g", "4g"]),
                    ("原始分块目标", self.chunk_size_var, ["64m", "128m", "256m", "512m", "1g", "2g", "4g", "8g"])]
        self.parameter_controls = {}
        for label, var, values in controls:
            row = ttk.Frame(manual)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label, width=14).pack(side="left")
            control = ttk.Combobox(row, textvariable=var, values=values, width=12)
            control.pack(side="left")
            self.parameter_controls[label] = control
        ttk.Checkbutton(manual, text="固实压缩", variable=self.solid_var).pack(anchor="w")
        ttk.Checkbutton(manual, text="Precomp 深度扫描（更慢）", variable=self.precomp_intense_var).pack(anchor="w")
        ttk.Checkbutton(manual, text="视觉相似排序（实验性，分块模式）", variable=self.similarity_var).pack(anchor="w")
        ttk.Combobox(manual, textvariable=self.ntfs_var, values=list(NTFS), state="readonly", width=27).pack(anchor="w", pady=4)
        ttk.Checkbutton(manual, text="包含下载来源标记", variable=self.zone_var).pack(anchor="w")
        ttk.Combobox(manual, textvariable=self.metadata_policy_var, values=list(METADATA), state="readonly", width=32).pack(anchor="w", pady=4)
        ttk.Combobox(manual, textvariable=self.media_policy_var, values=list(MEDIA), state="readonly", width=32).pack(anchor="w", pady=4)
        table = ttk.Frame(body)
        table.pack(side="left", fill="both", expand=True)
        ttk.Label(table, textvariable=self.parameters_status_var, style="Muted.TLabel").pack(anchor="w")
        self.effective_tree = ttk.Treeview(table, columns=("parameter", "value"), show="headings", height=8)
        self.effective_tree.heading("parameter", text="项目")
        self.effective_tree.heading("value", text="请求值 / 实际状态")
        self.effective_tree.column("parameter", width=145, minwidth=110, stretch=False)
        self.effective_tree.column("value", width=430)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.effective_tree.yview)
        scroll.pack(side="right", fill="y")
        self.effective_tree.configure(yscrollcommand=scroll.set)
        self.effective_tree.pack(fill="both", expand=True)
        ttk.Label(settings, text="并行块数 0 = 按资源模式自动；极致性能自动上限 6，非零值为上限。资源压力时仅减少后续准入；总线程／内存和磁盘预算仍有效。旧单体请选平衡资源。", style="Muted.TLabel").pack(anchor="w")
        coretemp = ttk.LabelFrame(settings, text="内置 Core Temp 传感器", padding=8)
        coretemp.pack(fill="x", pady=8)
        permission = "当前为管理员" if is_administrator() else "点击后通过 Windows UAC 为传感器授权，主界面保持当前权限"
        ttk.Label(coretemp, text=f"Core Temp 64 位 · 插件回调 · {permission}").pack(side="left", fill="x", expand=True)
        ttk.Button(coretemp, text="启动内置传感器" if is_administrator() else "授权并启动传感器", command=self._start_coretemp).pack(side="left")
        bench = self._tab("基准测试")
        self._path_row(bench, "样本目录", self.bench_source_var, "directory")
        self._path_row(bench, "结果目录", self.bench_output_var, "directory")
        self._path_row(bench, "缓存目录", self.bench_work_var, "directory")
        ttk.Label(bench, text="比较四种链路的体积和编码耗时；建议先选小型代表性样本。完整恢复性能请另做恢复测试。", style="Muted.TLabel", wraplength=970).pack(anchor="w", pady=8)
        self._buttons(bench, [("运行基准测试", self._start_benchmark)])
        about = self._tab("关于")
        self.about_text = tk.Text(about, wrap="word", relief="flat", height=9, padx=10, pady=8)
        scrollbar = ttk.Scrollbar(about, command=self.about_text.yview)
        scrollbar.pack(side="right", fill="y")
        self.about_text.configure(yscrollcommand=scrollbar.set)
        self.about_text.pack(fill="both", expand=True)
        from .help_text import ABOUT_TEXT
        self.about_text.insert("end", f"ImageArchiver {__version__} · 无损冷归档\n\n" + ABOUT_TEXT)
        self.about_text.configure(state="disabled")
        ttk.Label(about, textvariable=self.sensor_status_var, wraplength=980, style="Muted.TLabel").pack(anchor="w", pady=5)
        footer = ttk.Frame(self, padding=(16, 8, 16, 10))
        # Reserve status/cancel space first; the page then receives the remainder.
        footer.pack(side="bottom", fill="x", before=self.tabs)
        row = ttk.Frame(footer)
        row.pack(fill="x")
        ttk.Label(row, textvariable=self.status_var).pack(side="left")
        ttk.Label(row, textvariable=self.elapsed_var, style="Muted.TLabel").pack(side="left", padx=16)
        ttk.Label(row, textvariable=self.eta_var, style="Muted.TLabel").pack(side="left")
        self.cancel_button = ttk.Button(row, text="安全取消", command=self._cancel, state="disabled")
        self.cancel_button.pack(side="right")
        ttk.Checkbutton(row, text="详细输出", variable=self.detail_var, command=self._toggle_details).pack(side="right", padx=10)
        ttk.Button(row, text="保存运行记录…", command=self._export_log).pack(side="right")
        ttk.Label(footer, textvariable=self.stage_var, style="Muted.TLabel", wraplength=1020).pack(anchor="w", pady=3)
        self.progress = ttk.Progressbar(footer, mode="determinate")
        self.progress.pack(fill="x", pady=(0, 5))
        self.log = tk.Text(footer, height=5, wrap="word", relief="flat", padx=8, pady=5, state="disabled")
        self.log.pack(fill="x")

    def _tab(self, title: str) -> ttk.Frame:
        outer = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(outer, text=title)
        area = ttk.Frame(outer)
        area.pack(fill="both", expand=True)
        canvas = tk.Canvas(area, highlightthickness=0, width=1, height=1)
        scrollbar = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        frame = ttk.Frame(canvas)
        item = canvas.create_window(0, 0, window=frame, anchor="nw")
        def layout(event=None):
            width = max(1, canvas.winfo_width())
            for widget in frame.winfo_children():
                if isinstance(widget, ttk.Label):
                    widget.configure(wraplength=max(150, width-10))
            canvas.itemconfigure(item, width=width, height=max(canvas.winfo_height(), frame.winfo_reqheight()))
            canvas.configure(scrollregion=canvas.bbox("all"))
        canvas.bind("<Configure>", layout)
        frame.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        frame._outer, frame._scroll_area = outer, area
        self.page_canvases.append(canvas)
        return frame

    def _path_row(self, parent, label, variable, kind) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text=label, width=10).pack(side="left")
        ttk.Entry(row, textvariable=variable).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="管理备用缓存…" if kind == "cache_add" else "选择…", command=lambda: self._choose(variable, kind)).pack(side="left", padx=(8, 0))

    def _buttons(self, parent, actions) -> None:
        row = ttk.Frame(parent._outer)
        row.pack(side="bottom", fill="x", pady=(8, 0), before=parent._scroll_area)
        for index, (label, callback) in enumerate(actions):
            button = ttk.Button(row, text=label, command=callback, style="Accent.TButton" if index == 0 else "TButton")
            button.pack(side="left", padx=(0, 8))
            self.task_buttons.append(button)

    def _apply_theme(self) -> None:
        bg, panel, text, muted, accent, button = THEMES[self.theme_var.get()]
        style = ttk.Style(self)
        style.theme_use("clam")
        self.configure(background=bg)
        style.configure(".", background=bg, foreground=text, fieldbackground=panel, bordercolor=bg)
        style.configure("TLabel", background=bg, foreground=text)
        style.configure("Muted.TLabel", foreground=muted)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("TButton", background=panel, foreground=text, padding=(12, 5))
        style.map("TButton", foreground=[("disabled", muted)], background=[("active", bg)])
        style.configure("TCheckbutton", background=bg, foreground=text)
        style.map("TCheckbutton", background=[("disabled", bg), ("active", bg)],
                  foreground=[("disabled", muted), ("active", text)])
        style.configure("Accent.TButton", background=button, foreground="white")
        style.map("Accent.TButton", background=[("active", accent)], foreground=[("disabled", muted), ("active", bg if self.theme_var.get() == "电玩" else "white")])
        style.configure("TNotebook.Tab", padding=(16, 7), background=bg, foreground=muted)
        style.map("TNotebook.Tab", background=[("selected", panel)], foreground=[("selected", text)])
        for widget in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(widget, fieldbackground=panel, foreground=text, insertcolor=text, padding=4)
            style.map(widget, fieldbackground=[("readonly", panel)], foreground=[("readonly", text)])
        style.configure("Treeview", background=panel, fieldbackground=panel, foreground=text, rowheight=25)
        style.configure("Treeview.Heading", background=panel, foreground=accent if self.theme_var.get() == "电玩" else text)
        style.configure("Horizontal.TProgressbar", background=accent, troughcolor=panel)
        for widget in (self.log, self.about_text):
            widget.configure(bg=panel, fg=text, insertbackground=text, selectbackground=button, selectforeground="white")
        for canvas in self.page_canvases:
            canvas.configure(bg=bg)
        self.log.tag_configure("error", foreground="#f05b78" if self.theme_var.get() == "电玩" else "#af2547")
        self._draw_arcade_strip()
        window = getattr(self, "monitor_window", None)
        if window is not None and window.winfo_exists():
            window.apply_theme(self.theme_var.get())

    def _draw_arcade_strip(self) -> None:
        if not hasattr(self, "arcade_strip"):
            return
        canvas = self.arcade_strip
        canvas.delete("all")
        bg, panel, text, muted, accent, button = THEMES[self.theme_var.get()]
        canvas.configure(bg=bg)
        width = max(200, canvas.winfo_width())
        if self.theme_var.get() == "电玩":
            colors = ["#35f2df", "#63a6ff", "#a17cff", "#fb66bf", "#ffd45d"]
            canvas.create_text(4, 9, text="ARCADE  /  ARCHIVE VAULT", anchor="w", fill=accent, font=("Consolas", 10, "bold"))
            for index, color in enumerate(colors):
                x = width - 112 + index * 22
                canvas.create_rectangle(x, 3, x+15, 15, fill=color, outline="")
            canvas.create_line(230, 10, max(230, width-126), 10, fill="#523566", width=2)
        else:
            canvas.create_line(0, 10, width, 10, fill="#d8dce5")

    def _choose(self, variable, kind) -> None:
        if kind == "cache_add":
            from .cache_dialog import CacheDirectoryDialog
            def apply_cache(value):
                variable.set(value)
                self.forecast_var.set("备用缓存列表已修改，请重新运行空间预检。正在运行的任务参数不变。")
                self._save_settings()
            CacheDirectoryDialog(self, variable.get(), self.work_var.get(), apply_cache)
            return
        if kind == "archive":
            selected = filedialog.askopenfilename(parent=self, filetypes=[("归档或分卷", "*.7z *.001 *.json"), ("全部文件", "*.*")])
        else:
            selected = filedialog.askdirectory(parent=self, mustexist=kind != "output", title="选择保存目录" if kind == "output" else "选择目录")
        if selected:
            variable.set(selected)

    def _preview_output(self) -> None:
        if not hasattr(self, "output_preview_var"):
            return
        try:
            source = normalize_user_path(self.source_var.get())
            path = (resolve_bundle_output(source, self.output_var.get()) if self.mode_var.get().startswith("分块")
                    else resolve_archive_output(source, self.output_var.get()))
            self.output_preview_var.set(f"将保存为：{path}" + (" / archive.json（完整目录集合）" if self.mode_var.get().startswith("分块") else ""))
        except (OSError, ValueError, ImageArchiverError):
            self.output_preview_var.set("保存位置填目录或明确的 .iar 名称（旧模式 .7z）；自动使用源目录名。缓存留空则自动选择。")

    def _custom_changed(self, *_args) -> None:
        if not self._loading:
            self.preset_var.set("自定义")
            self._refresh_effective_parameters()

    def _mode_controls(self) -> None:
        if not hasattr(self, "full_check"):
            return
        blocks = self.mode_var.get().startswith("分块")
        if blocks:
            self.full_verify_var.set(True)
            self.keep_work_var.set(False)
            self.overwrite_var.set(False)
        elif self.block_workers_var.get() == "0":
            self.block_workers_var.set("1")
        for control in (self.full_check, self.keep_check, self.overwrite_check):
            control.configure(state="disabled" if blocks else "normal")

    def _preset_selected(self) -> None:
        if self.preset_var.get() == "自定义":
            return
        try:
            value = make_preset(PRESETS[self.preset_var.get()])
            self._loading = True
            for name, parameter in (("cpu_threads", "cpu_threads"), ("memory_mb", "memory_budget_mb"),
                                    ("dictionary_mb", "dictionary_mb"), ("level", "compression_level"),
                                    ("srep_accel", "srep_accelerator"), ("solid", "solid"), ("precomp_intense", "precomp_intense")):
                getattr(self, name + "_var").set(getattr(value, parameter))
        except (ImageArchiverError, ValueError):
            pass
        finally:
            self._loading = False
        self._refresh_effective_parameters()

    def _performance(self) -> PerformanceOptions:
        if self.preset_var.get() != "自定义":
            value = make_preset(PRESETS[self.preset_var.get()])
        else:
            value = PerformanceOptions(int(self.cpu_threads_var.get()), int(self.memory_mb_var.get()),
                                       int(self.dictionary_mb_var.get()), int(self.level_var.get()),
                                       self.solid_var.get(), self.precomp_intense_var.get(), int(self.srep_accel_var.get()))
        value.validate()
        return value

    def _refresh_effective_parameters(self) -> None:
        if self._loading or not hasattr(self, "effective_tree"):
            return
        self.effective_tree.delete(*self.effective_tree.get_children())
        try:
            summary = self.task_summary or self._performance().effective_summary()
            limits = resource_limits()
            self.parameter_controls["内存策略 MiB"].configure(values=[0, *limits["memory_choices_mb"]])
            fitting = available_dictionary_sizes(int(self.cpu_threads_var.get()), int(self.memory_mb_var.get()), int(self.level_var.get()))
            self.parameter_controls["字典 MiB"].configure(values=[0, *fitting])
            self.parameters_status_var.set("运行中：启动时参数（编辑仅用于下次任务）" if self.task_summary else "下次任务请求参数 · 实际字典见完成结果")
            labels = {"CPU threads": "7-Zip 线程", "Memory policy": "内存策略", "7-Zip dictionary": "请求字典",
                      "Memory policy scope": "内存策略范围", "CPU parameter scope": "线程设置范围",
                      "7-Zip estimated memory": "编码内存估算", "7-Zip parameters": "7-Zip 请求参数",
                      "7-Zip decoder dictionary": "恢复字典需求", "Precomp parameters": "Precomp 参数", "SREP parameters": "SREP 参数"}
            for key, value in summary.items():
                if key == "Memory policy scope":
                    value = "用于预算与 SREP 参数；不是整个程序的内存硬上限"
                elif key == "CPU parameter scope":
                    value = "仅向 7-Zip 请求线程数；不绑定核心、不限制其他阶段"
                else:
                    value = str(value).replace("about ", "约 ").replace(" plus decoder overhead", "，另需解码开销")
                    value = {"automatic": "自动", "7-Zip automatic": "7-Zip 自动选择",
                             "tool-managed": "由工具管理", "tool-managed; no hard cap": "由工具管理；非硬上限"}.get(value, value)
                self.effective_tree.insert("", "end", values=(labels.get(key, key), value))
            volume = parse_size(self.volume_size_var.get())
            self.effective_tree.insert("", "end", values=("下次交付分卷", format_bytes(volume) if volume else "不分卷"))
            if self.last_result.get("container_method"):
                self.effective_tree.insert("", "end", values=("上次容器实际方法", self.last_result["container_method"]))
            self.effective_tree.insert("", "end", values=("当前可用 / 总内存", f"{limits['available_memory_mb']} / {limits['total_memory_mb']} MiB"))
            self.effective_tree.insert("", "end", values=("内存预算建议上限", f"{limits['max_memory_budget_mb']} MiB（启动时复检）"))
            self.effective_tree.insert("", "end", values=("格式 / 排序", self.mode_var.get() + ("；视觉相似排序" if self.similarity_var.get() else "；原路径排序")))
            if not self.task_summary:
                self.effective_tree.insert("", "end", values=("资源模式", self.resource_mode_var.get()))
                self.effective_tree.insert("", "end", values=("并行块请求", "自动（启动时资源检查）" if self._block_workers() == 0 else str(self._block_workers())))
                self.effective_tree.insert("", "end", values=("文件系统元数据", self.metadata_policy_var.get()))
                self.effective_tree.insert("", "end", values=("媒体策略", self.media_policy_var.get()))
            if int(self.dictionary_mb_var.get()) * 1024**2 > parse_size(self.chunk_size_var.get()) and self.mode_var.get().startswith("分块"):
                self.effective_tree.insert("", "end", values=("字典提示", "请求字典大于原始块目标，收益受限；必要时增加块目标并重新预检"))
        except (ValueError, tk.TclError, ImageArchiverError) as exc:
            self.effective_tree.insert("", "end", values=("待修正", str(exc)))

    def _start_pack(self) -> None:
        try:
            source = normalize_user_path(self.source_var.get())
            mode = "blocks" if self.mode_var.get().startswith("分块") else "legacy"
            output = (resolve_bundle_output(source, self.output_var.get()) if mode == "blocks"
                      else resolve_archive_output(source, self.output_var.get()))
            work = normalize_user_path(self.work_var.get()) if self.work_var.get().strip() else default_work_root(output)
            if not source.is_dir():
                raise ImageArchiverError("源目录不存在")
            performance = self._performance()
            minimal = METADATA[self.metadata_policy_var.get()] == "minimal"
            options = PackOptions(ntfs_metadata="none" if minimal else NTFS[self.ntfs_var.get()], include_zone_identifier=False if minimal else self.zone_var.get(),
                                  full_verify=self.full_verify_var.get(), keep_work=self.keep_work_var.get(), overwrite=self.overwrite_var.get(),
                                  **performance.as_dict(), volume_size_bytes=parse_size(self.volume_size_var.get()),
                                  archive_mode=mode, chunk_size_bytes=parse_size(self.chunk_size_var.get()),
                                  cache_roots=tuple(str(p) for p in self._cache_roots(work)) if self.cache_extra_var.get().strip() else (),
                                  similarity_order=self.similarity_var.get(), block_workers=self._block_workers(),
                                  resource_mode=self._resource_mode(),
                                  metadata_policy=METADATA[self.metadata_policy_var.get()], media_policy=MEDIA[self.media_policy_var.get()])
        except (OSError, ValueError, tk.TclError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task("归档压缩", lambda ctx: pack_archive(toolchain=discover_toolchain(), source=source, output=output,
                       work_root=work, options=options, context=ctx),
                       parameters={**performance.effective_summary(), "并行块请求": str(options.block_workers),
                                   "资源模式": self.resource_mode_var.get(),
                                   "元数据策略": options.metadata_policy, "媒体策略": options.media_policy})

    def _block_workers(self) -> int:
        from .archive_api import validate_block_workers
        return validate_block_workers(int(self.block_workers_var.get()))

    def _resource_mode(self) -> str:
        return validate_resource_mode(RESOURCE_MODES.get(self.resource_mode_var.get()))

    def _cache_roots(self, primary: Path) -> list[Path]:
        return [primary, *[normalize_user_path(p.strip()) for p in self.cache_extra_var.get().split("|") if p.strip()]]

    def _start_plan(self) -> None:
        try:
            if not self.mode_var.get().startswith("分块"):
                raise ImageArchiverError("空间预检面向分块模式；旧单体模式会在任务开始及各阶段单独检查。")
            source = normalize_user_path(self.source_var.get())
            output = resolve_bundle_output(source, self.output_var.get())
            work = normalize_user_path(self.work_var.get()) if self.work_var.get().strip() else default_work_root(output)
            roots, chunk = self._cache_roots(work), parse_size(self.chunk_size_var.get())
            workers, performance = self._block_workers(), self._performance()
            resource_mode = self._resource_mode()
        except (OSError, ValueError, ImageArchiverError) as exc:
            return self._input_error(exc)
        def plan(ctx):
            result = preview_plan(source, output, roots, chunk, ctx, block_workers=workers, performance=performance,
                                  resource_mode=resource_mode)
            ctx.emit("space_forecast", "空间预检完成", plan=result)
            return result
        self._run_task("空间预检", plan, parameters={"操作": "只读扫描源大小；不读取图片内容或执行压缩"})

    def _resume_pack(self) -> None:
        if self._busy():
            return
        selected = filedialog.askdirectory(parent=self, title="选择保留的 job-UUID 作业目录", mustexist=True)
        if selected:
            try:
                roots = self._cache_roots(normalize_user_path(self.work_var.get())) if self.work_var.get().strip() else None
            except ImageArchiverError as exc:
                return self._input_error(exc)
            self._run_task("继续中断作业", lambda ctx: pack_archive(toolchain=discover_toolchain(), resume_job=Path(selected), context=ctx, cache_roots=roots),
                           parameters={"资源模式": "沿用检查点记录；旧检查点为平衡资源", "编码设置": "沿用检查点记录"})

    def _operation_paths(self, *, require_destination=False):
        archive = normalize_user_path(self.archive_var.get())
        work = normalize_user_path(self.operation_work_var.get()) if self.operation_work_var.get().strip() else default_work_root(archive)
        destination = normalize_user_path(self.restore_dest_var.get()) if require_destination else None
        if not archive.is_file() and not (archive.is_dir() and (archive / "archive.json").is_file()):
            raise ImageArchiverError("请选择存在的归档、分卷描述文件或首卷")
        return archive, work, destination

    def _start_verify(self, full: bool) -> None:
        try:
            archive, work, _ = self._operation_paths()
            performance = self._restore_performance()
            workers = self._block_workers()
            resource_mode = self._resource_mode()
        except (OSError, ValueError, tk.TclError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task("完整验证" if full else "快速检查", lambda ctx: verify_archive(discover_toolchain(), archive, work,
                       full=full, performance=performance, context=ctx, block_workers=workers, resource_mode=resource_mode),
                       parameters={**self._restore_summary(performance), "并行块请求": str(workers), "资源模式": resource_mode} if full else {"检查方式": "容器哈希检查；不还原文件", "编码设置": "不适用于此任务", "资源模式": "快速检查不启用并行解码"})

    def _start_restore(self) -> None:
        try:
            archive, work, destination = self._operation_paths(require_destination=True)
            performance = self._restore_performance()
            ads, acl = self.restore_ads_var.get(), self.restore_acl_var.get()
            workers = self._block_workers()
            resource_mode = self._resource_mode()
            metadata = RESTORE_METADATA[self.restore_metadata_var.get()]
            if metadata == "minimal":
                ads = acl = False
        except (OSError, ValueError, tk.TclError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task("恢复文件", lambda ctx: restore_archive(discover_toolchain(), archive, destination, work,
                       restore_ads=ads, restore_acl=acl, performance=performance, context=ctx, block_workers=workers,
                       metadata_policy=metadata, resource_mode=resource_mode), parameters={**self._restore_summary(performance), "并行块请求": str(workers), "资源模式": resource_mode, "恢复元数据": metadata})

    def _restore_performance(self) -> PerformanceOptions:
        memory = (int(self.memory_mb_var.get()) if self.preset_var.get() == "自定义"
                  else make_preset(PRESETS[self.preset_var.get()]).memory_budget_mb)
        # Only SREP's decoder memory policy is controllable here. Existing 7z
        # dictionary/threads are not rewritten by a restoration preset.
        value = PerformanceOptions(cpu_threads=1, memory_budget_mb=memory, dictionary_mb=8)
        value.validate()
        return value

    @staticmethod
    def _restore_summary(performance: PerformanceOptions) -> dict[str, str]:
        return {"7-Zip 恢复字典": "由已有归档决定；当前编码预设不能降低它",
                "7-Zip 线程": "解码器管理；不应用编码线程设置",
                "SREP 恢复参数": " ".join(performance.srep_restore_args()),
                "内存策略范围": "SREP总预算按块分配；另验归档字典+余量与主机可用内存，非整个恢复进程上限"}

    def _start_inspect(self) -> None:
        try:
            archive, work, _ = self._operation_paths()
        except (OSError, ValueError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task("查看清单", lambda ctx: inspect_archive(discover_toolchain(), archive, work, context=ctx))

    def _start_benchmark(self) -> None:
        try:
            source = normalize_user_path(self.bench_source_var.get())
            output = normalize_user_path(self.bench_output_var.get())
            work = normalize_user_path(self.bench_work_var.get()) if self.bench_work_var.get().strip() else default_benchmark_work_root(output)
            performance = self._performance()
            if not source.is_dir():
                raise ImageArchiverError("样本目录不存在")
        except (OSError, ValueError, tk.TclError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task("基准测试", lambda ctx: benchmark_source(discover_toolchain(), source, output, work, performance=performance, context=ctx), performance=performance)

    def _input_error(self, exc) -> None:
        messagebox.showerror("请检查输入", str(exc), parent=self)

    def _busy(self) -> bool:
        return self.started_at is not None

    def _enqueue_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("event", ""))
        if kind == "tool_output" and not self.detail_output.is_set():
            return
        if kind.endswith("progress"):
            with self.latest_lock:
                self.latest["progress"] = event
            return
        # A full queue applies backpressure only to important messages. Raw output is expendable.
        if kind == "tool_output":
            try:
                self.events.put_nowait(("event", event))
            except queue.Full:
                pass
        else:
            self.events.put(("event", event))

    def _run_task(self, label: str, function: Callable, *, performance: PerformanceOptions | None = None,
                  parameters: dict[str, str] | None = None) -> None:
        if self._busy():
            return
        self.context = OperationContext(callback=self._enqueue_event, echo=False)
        context = self.context
        self.last_ui_latency = {}
        self.task_summary = parameters or (performance.effective_summary() if performance else {"作业参数": "采用已有作业或归档记录"})
        self._refresh_effective_parameters()
        self._save_settings()
        self.started_at = time.monotonic()
        self.eta_var.set("剩余时间：待完成首块后估算")
        self.status_var.set(label)
        self.stage_var.set("检查输入与工具完整性…")
        self.cancel_button.configure(state="normal")
        for button in self.task_buttons:
            button.configure(state="disabled")
        self.progress.configure(mode="indeterminate")
        self.progress.start(80)
        self._append_log(f"开始：{label}\n" + json.dumps(self.task_summary, ensure_ascii=False))
        def target():
            try:
                result = function(context)
                self.events.put(("result", (label, result)))
            except Exception as exc:
                self.events.put(("error", (label, exc)))
        self.worker = threading.Thread(target=target, name="archive-worker", daemon=True)
        self.worker.start()

    def _cancel(self) -> None:
        if self.context and self._busy():
            self.context.cancel()
            self.cancel_button.configure(state="disabled")
            self.status_var.set("正在安全取消")
            self.stage_var.set("等待当前阶段停止；未完成作业将保留以供续作。")

    def _sample_ui_latency(self) -> None:
        now = time.monotonic()
        delay = max(0.0, now - self._ui_latency_due)
        if self.context is not None and self._busy():
            self.context.record_ui_latency(delay)
        self._ui_latency_due = now + 0.1
        self.after(100, self._sample_ui_latency)

    def _drain_events(self) -> None:
        deadline = time.monotonic() + 0.025
        with self.latest_lock:
            latest, self.latest = self.latest, {}
        if "hardware" in latest:
            self._handle_hardware(latest["hardware"])
        if "progress" in latest and self._busy():
            self._handle_operation_event(latest["progress"])
        while time.monotonic() < deadline:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "event":
                self._handle_operation_event(value)
            elif kind in {"result", "error"}:
                self._finish_task(kind, *value)
            elif kind == "sensor_action":
                self._handle_sensor_action(value)
        if self.close_pending and not self._busy():
            self.destroy()
            return
        self.after(100, self._drain_events)

    def _handle_operation_event(self, event) -> None:
        kind, message = str(event.get("event", "")), str(event.get("message", ""))
        if kind == "space_forecast" and event.get("plan"):
            plan = event["plan"]
            text = (f"空间预算：每块缓存策略 {format_bytes(plan['scratch_peak_policy_bytes'])}；"
                    f"并行合计 {format_bytes(plan.get('aggregate_scratch_policy_bytes', plan['scratch_peak_policy_bytes']))}；"
                    f"可行并发 {plan.get('effective_block_workers', 1)}；交付预算 {format_bytes(plan['delivery_budget_bytes'])}；"
                    f"目标可用 {format_bytes(plan['output_free_bytes'])}；块目标 {format_bytes(plan['chunk_bytes'])}。"
                    + ("预检通过（未预留磁盘空间）" if plan['can_start'] else "当前预算不通过；任务可尝试缩小块或请调整目录"))
            self.forecast_var.set(text)
            self._append_log(text)
        if kind == "parallel_batch":
            active = event.get("active_block_workers")
            if active is not None:
                self.task_summary = {**(self.task_summary or {}), "当前批次并行块数": str(active)}
                self._refresh_effective_parameters()
        if kind == "effective_parameters":
            names = {"requested_block_workers": "并行块请求", "effective_block_workers": "资源允许并行块数",
                     "global_cpu_threads": "本批总线程预算", "per_worker_cpu_threads": "每块线程请求",
                     "requested_memory_budget_mb": "内存策略原请求 MiB（0自动）",
                     "aggregate_srep_budget_mb": "本批 SREP 合计预算 MiB",
                     "per_worker_srep_budget_mb": "每块 SREP 预算 MiB",
                     "decoder_dictionary_mb": "归档固有字典 MiB",
                     "decoder_safety_allowance_mb": "每块解码安全余量 MiB",
                     "per_worker_decoder_requirement_mb": "每块固有解码需求 MiB",
                     "per_worker_host_admission_mb": "每块主机内存准入估算 MiB",
                     "aggregate_host_admission_mb": "本批合计内存准入估算 MiB",
                     "safe_host_memory_mb": "当前安全可用内存 MiB",
                     "resource_mode": "资源模式", "resource_worker_ceiling": "资源模式并发上限",
                     "resource_target_workers": "当前目标并发", "resource_adjustment_reason": "调度调整原因",
                     "reserve_memory_mb": "保留系统内存 MiB", "available_memory_mb": "当前可用内存 MiB",
                     "resource_probe_enabled": "吞吐升档探测"}
            actual = {label: str(event[key]) for key, label in names.items() if key in event}
            actual["预算边界"] = ("SREP预算在块间分摊；字典+余量按主机内存另验；非硬内存上限"
                                    if "decoder_dictionary_mb" in event else "全局策略在块间分摊；非硬内存上限")
            self.task_summary = {**(self.task_summary or {}), **actual}
            self._refresh_effective_parameters()
            self._append_log("当前生效资源策略：" + json.dumps(actual, ensure_ascii=False))
        if event.get("eta_seconds") is not None:
            eta = max(0, int(event["eta_seconds"]))
            self.eta_var.set(f"剩余估算 ~{eta//3600:02d}:{eta//60%60:02d}:{eta%60:02d}（按已完成块）")
        if kind == "operation_started" and event.get("effective_parameters"):
            self.task_summary = dict(event["effective_parameters"])
            self._refresh_effective_parameters()
        if kind == "tool_output":
            self._append_log(message, timestamp=False)
            return
        if kind.endswith("progress"):
            completed, total = event.get("completed", event.get("completed_bytes")), event.get("total", event.get("total_bytes"))
            if isinstance(completed, (int, float)) and isinstance(total, (int, float)) and total > 0:
                self.progress.stop()
                self.progress.configure(mode="determinate", value=min(100, 100 * completed / total))
                self.stage_var.set(f"{message} · 当前阶段 {completed:,} / {total:,}")
            else:
                stage = str(event.get("stage", ""))
                self.stage_var.set(f"{STAGES.get(stage, stage)} 运行中 · 该工具不提供可靠百分比")
            return  # Heartbeats are status, never repeated log lines.
        if kind == "stage_started":
            self.progress.stop()
            self.progress.configure(mode="indeterminate")
            self.progress.start(80)
        if message:
            self.stage_var.set(message[:500])
            self._append_log(message, "error" if kind == "stage_failed" else "info")

    def _finish_task(self, kind, label, value) -> None:
        self._update_clock()
        self.last_ui_latency = self.context.ui_latency_summary() if self.context else {}
        self._append_log("界面事件循环延迟（不等于鼠标／浏览器延迟）：" + json.dumps(self.last_ui_latency, ensure_ascii=False))
        self.started_at = None
        self.task_summary = None
        self.progress.stop()
        self.progress.configure(mode="determinate", value=100 if kind == "result" else 0)
        self.cancel_button.configure(state="disabled")
        for button in self.task_buttons:
            button.configure(state="normal")
        if kind == "result":
            self.last_result = {**value, "gui_event_loop_latency": self.last_ui_latency}
            self.status_var.set("已完成")
            self.stage_var.set(f"{label}完成 · 结果见运行记录")
            self._append_log(json.dumps(self.last_result, ensure_ascii=False, indent=2, default=str))
            if value.get("archive") or value.get("volume_descriptor"):
                self.archive_var.set(value.get("volume_descriptor") or value["archive"])
        else:
            cancelled = isinstance(value, OperationCancelled) or bool(self.context and self.context.cancel_event.is_set())
            self.status_var.set("已取消" if cancelled else "未完成")
            self.stage_var.set(str(value)[:500])
            self._append_log(f"{label}未完成：{value}", "error")
            if not self.close_pending and not cancelled:
                messagebox.showerror("任务未完成", str(value), parent=self)
        self._refresh_effective_parameters()

    def _append_log(self, text, tag="info", *, timestamp=True) -> None:
        if not str(text).strip():
            return
        self.log.configure(state="normal")
        display = str(text).rstrip()
        if len(display) > 32000:
            display = display[:32000] + "\n[界面摘要截断；完整内容请查看作业日志或清单]"
        self.log.insert("end", (time.strftime("[%H:%M:%S] ") if timestamp else "") + display + "\n", tag)
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > 2500:
            self.log.delete("1.0", f"{lines - 2000}.0")
        count = self.log.count("1.0", "end", "chars")[0]
        if count > 300000:
            self.log.delete("1.0", f"1.0+{count-250000}c")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _toggle_details(self) -> None:
        self.detail_output.set() if self.detail_var.get() else self.detail_output.clear()

    def _export_log(self) -> None:
        selected = filedialog.asksaveasfilename(parent=self, defaultextension=".txt", initialfile="ImageArchiver-run.txt")
        if selected:
            try:
                Path(selected).write_text(self.log.get("1.0", "end"), encoding="utf-8")
            except OSError as exc:
                self._input_error(exc)

    def _monitor_loop(self) -> None:
        sampler = None
        try:
            sampler = HardwareSampler(enabled=self.monitor_enabled.is_set())
            self.hardware_sampler = sampler
            while not self.monitor_stop.is_set():
                enabled = self.monitor_enabled.is_set()
                if hasattr(sampler, "set_enabled"):
                    sampler.set_enabled(enabled)
                if not enabled:
                    self.monitor_stop.wait(0.5)
                    continue
                sampler.set_active(bool(self.worker and self.worker.is_alive()))
                data = sampler.sample()
                with self.latest_lock:
                    self.latest["hardware"] = data
                self.monitor_stop.wait(1)
        except Exception as exc:
            with self.latest_lock:
                self.latest["hardware"] = {"sensor_provider": f"监控不可用：{exc}"}
        finally:
            if sampler is not None:
                sampler.close()
            self.hardware_sampler = None

    def _toggle_monitor(self) -> None:
        # One sampler serves either/both views; disabling the embedded view
        # must not stop an explicitly detached monitor.
        enabled = self.monitor_var.get() or self.monitor_detached
        self.monitor_enabled.set() if enabled else self.monitor_enabled.clear()
        if not enabled:
            self._coretemp_launch_cancel.set()
        if self.monitor_var.get():
            self._last_coretemp_data = {}
            self.sensor_status_var.set("监控重新启用，等待新读数")
        else:
            self.metrics_var.set("主界面监控已关闭" + ("；独立监控窗口仍在运行" if self.monitor_detached else "；不再采样 CPU、内存与温度"))
            self.temperatures_var.set("双击此区域可打开独立监控窗口")
            self.sensor_status_var.set("独立窗口与主界面共用一个采样器" if self.monitor_detached else "监控关闭后会停止后台探针；不影响归档与恢复")
        self._refresh_sensor_hint()
        sampler = self.hardware_sampler
        if sampler is not None:
            threading.Thread(target=lambda: sampler.set_enabled(self.monitor_enabled.is_set()),
                             name="monitor-toggle", daemon=True).start()
        self._save_settings()

    def _detach_monitor(self, event=None):
        if self.monitor_window is not None and self.monitor_window.winfo_exists():
            self.monitor_window.show_existing()
            return "break"
        window = CpuMonitorWindow(self, on_merge=self._merge_monitor,
                                  theme_name=self.theme_var.get())
        self.monitor_window = window
        self.monitor_detached = True
        apply_window_icon(window)
        window.title(f"ImageArchiver {__version__} · CPU 监控")
        # Wait for the next shared sample instead of replaying an old snapshot.
        window.update_readings({}, self.sensor_hint_var.get())
        self.monitor_var.set(False)
        self._toggle_monitor()
        self.iconify()
        window.show_existing()
        return "break"

    def _update_cpu_monitor(self, data, status_text="") -> None:
        window = getattr(self, "monitor_window", None)
        if window is not None and window.winfo_exists():
            window.update_readings(data, status_text)

    def _merge_monitor(self, event=None):
        window, self.monitor_window = self.monitor_window, None
        self.monitor_detached = False
        if window is not None and window.winfo_exists():
            window.destroy()
        self.monitor_var.set(True)
        self._toggle_monitor()
        self.deiconify()
        self.lift()
        return "break"

    def _auto_start_coretemp(self) -> None:
        # One attempt per GUI lifetime. Never turn a saved disabled monitor on,
        # retry a failed launch, or restart a companion the user has stopped.
        if self._coretemp_startup_attempted:
            return
        self._coretemp_startup_attempted = True
        if (self.monitor_stop.is_set() or self.close_pending
                or not self.monitor_enabled.is_set() or self._coretemp_launch_pending):
            return
        # A second window may join the private host without another UAC request.
        # Autostart only attaches; creating the first host requires the button.
        self._start_coretemp(automatic=True)

    def _start_coretemp(self, *, automatic: bool = False) -> None:
        if getattr(self, "_coretemp_launch_pending", False):
            return
        if self.monitor_stop.is_set() or self.close_pending:
            return
        self._coretemp_startup_attempted = True
        if automatic and not self.monitor_enabled.is_set():
            return
        self._coretemp_launch_pending = True
        cancel_event = self._coretemp_launch_cancel = threading.Event()
        self._coretemp_action_result = None
        self._last_coretemp_data = {}
        if not automatic and not self.monitor_var.get():
            self.monitor_var.set(True)
            self._toggle_monitor()
        self._refresh_sensor_hint()
        self.sensor_status_var.set(self.sensor_hint_var.get())
        self._update_cpu_monitor({}, self.sensor_hint_var.get())
        self._save_settings()
        def launch():
            try:
                from .coretemp_plugin import start_coretemp
                result = start_coretemp(cancel_event=cancel_event, show_window=False,
                                        allow_elevation=not automatic, background=True,
                                        attach_only=automatic)
            except Exception as exc:
                result = {"status": "error", "message": f"Core Temp 启动未确认，请检查提示与已有传感器窗口：{exc}"}
            if not self.monitor_stop.is_set():
                self.events.put(("sensor_action", result))
        threading.Thread(target=launch, name="coretemp-launch", daemon=True).start()

    def _handle_sensor_action(self, result) -> None:
        self._coretemp_launch_pending = False
        self._coretemp_action_result = dict(result)
        self._refresh_sensor_hint()
        message = str(result.get("message", result))
        self.sensor_status_var.set(message)
        self.floating_status_var.set(message)
        self._update_cpu_monitor({}, message)
        self._append_log(message, "info" if result.get("status") in {"started", "already_started", "cancelled", "uac_cancelled"} else "error")

    def _refresh_sensor_hint(self) -> None:
        # Launch failures must survive ordinary "not started" samples. Only a
        # new attempt or a validated callback supersedes that failure.
        data = self._last_coretemp_data
        action = self._coretemp_action_result
        if not self.monitor_enabled.is_set():
            hint = "硬件监控已关闭；点击传感器按钮可重新启用。后台采集按归档窗口的生命周期管理；若 Windows 授权框已打开，可在其中取消。"
        elif self._coretemp_launch_pending:
            hint = ("正在检查并启动内置 Core Temp，随后等待插件回调。" if is_administrator() else
                    "正在检查并准备内置传感器；请处理 Windows UAC 授权提示，可选择取消。归档主界面保持原权限。")
        elif action and action.get("status") not in {"started", "already_started"}:
            hint = str(action.get("message", "传感器启动未完成，请重试并检查提示。"))
        else:
            hint = str(data.get("coretemp_message") or (action or {}).get("message") or
                       "请点击传感器按钮，普通权限下需在 Windows UAC 中确认；启动后等待插件读数。")
        self.sensor_hint_var.set(hint)

    def _handle_hardware(self, data) -> None:
        if not self.monitor_enabled.is_set():
            return
        self._last_coretemp_data = dict(data)
        if data.get("coretemp_status") in {"available", "limited"}:
            self._coretemp_action_result = None
        self._refresh_sensor_hint()
        def fmt(key, unit, digits=1):
            value = data.get(key)
            return f"{value:.{digits}f}{unit}" if isinstance(value, (float, int)) else "不可用"
        def size(key):
            return format_bytes(data[key]) if isinstance(data.get(key), (float, int)) else "—"
        metrics = f"CPU {fmt('cpu_percent', '%')}    内存已用 {size('memory_used')} / {size('memory_total')}    可用 {size('memory_available')}"
        disks = data.get("disk_temperatures", [])
        disk_text = "；".join(f"{item.get('name', '磁盘')} {item.get('temperature_c')}°C" for item in disks) or "不可用"
        temperatures = (f"CPU {fmt('cpu_temperature_c', '°C')}    VID {fmt('cpu_vid_v', ' V', 3)}（请求值）"
                        f"    功率 {fmt('cpu_power_w', ' W')}    主频 {fmt('cpu_frequency_mhz', ' MHz')}\n"
                        f"实测电压 {fmt('cpu_voltage_v', ' V', 3)}    GPU {fmt('gpu_temperature_c', '°C')}    磁盘 {disk_text[:160]}")
        diagnostics = data.get("sensor_diagnostics", "")
        status = (str(data.get("sensor_provider", "")) + " · " + str(data.get("coretemp_message", "")) + " · " + str(diagnostics) +
                  f" · Core Temp 回调年龄 {data.get('coretemp_callback_age_seconds', '—')} 秒（不是硬件采样时间）")[:1600]
        status = self.sensor_hint_var.get() + "\n" + status
        self.floating_metrics_var.set(metrics)
        self.floating_temperatures_var.set(temperatures)
        self.floating_status_var.set(status)
        self._update_cpu_monitor(data, status)
        if self.monitor_var.get():
            self.metrics_var.set(metrics)
            self.temperatures_var.set(temperatures)
            self.sensor_status_var.set(status)

    def _update_clock(self) -> None:
        window = getattr(self, "monitor_window", None)
        if window is not None and window.winfo_exists():
            window.expire_if_stale()
        if self.started_at is not None:
            seconds = int(time.monotonic() - self.started_at)
            self.elapsed_var.set(f"{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d}")
        # Scheduled only here; task completion computes elapsed without starting an extra timer.
        if not self.close_pending:
            if getattr(self, "_clock_after", None):
                self.after_cancel(self._clock_after)
            self._clock_after = self.after(500, self._update_clock)

    def _save_settings(self) -> None:
        try:
            session = getattr(self, 'gui_session', None)
            if session is not None:
                session.save({key: var.get() for key, var in self.saved_vars.items()})
        except (OSError, ValueError, tk.TclError):
            pass  # A preferences failure cannot invalidate completed archive data.

    def _on_close(self) -> None:
        if self._busy():
            if not messagebox.askyesno("任务仍在运行", "安全取消并保留作业后关闭？", parent=self):
                return
            self.close_pending = True
            self._coretemp_launch_cancel.set()
            self._cancel()
            return
        self._save_settings()
        self.destroy()

    def destroy(self) -> None:
        self.monitor_stop.set()
        self._coretemp_launch_cancel.set()
        from .background_sensor import release_background_sensor
        release_background_sensor()
        sampler = self.hardware_sampler
        if sampler is not None:
            sampler.close()
        for pending in self.tk.call("after", "info"):
            self.after_cancel(pending)
        super().destroy()


def main() -> int:
    try:
        app = ImageArchiverApp()
        app.mainloop()
        return 0
    except Exception as exc:
        try:
            messagebox.showerror("ImageArchiver 启动失败", str(exc))
        except Exception:
            pass
        return 2
