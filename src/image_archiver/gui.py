from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable

from . import __version__
from .app_icon import apply_window_icon
from .archive_api import (
    PackOptions,
    benchmark_source,
    default_benchmark_work_root,
    default_work_root,
    inspect_archive,
    pack_archive,
    restore_archive,
    validate_resource_mode,
    verify_archive,
)
from .chunked import preview_plan, resolve_bundle_output
from .coretemp_plugin import is_administrator
from .cpu_monitor import CpuMonitorWindow
from .errors import ImageArchiverError
from .gui_session import GuiSession, SHARED_PREFERENCE_KEYS
from .hardware import HardwareSampler
from .operation import OperationCancelled, OperationContext
from .paths import normalize_user_path, resolve_archive_output
from .performance import (
    DICTIONARY_SIZES_MB,
    PerformanceOptions,
    SREP_ACCELERATORS,
    available_dictionary_sizes,
    make_preset,
    parse_size,
    resource_limits,
)
from .recognizable import FIDELITY_PROFILES
from .tools import discover_toolchain
from .user_data import (
    delete_user_preset,
    export_user_backup,
    format_history_choice,
    import_user_backup,
    load_task_history,
    load_user_presets,
    record_task_finish,
    record_task_start,
    save_user_preset,
    verify_user_backup,
)
from .util import format_bytes


PRESETS = {
    "均衡推荐": "auto",
    "照片高速无损": "photo_lossless",
    "持久存储·极致压缩": "extreme_storage",
    "快速归档与恢复": "fast",
    "省时归档·外层存储": "store_outer",
    "低内存恢复": "fast_restore",
    "跨主机兼容": "compatible",
    "自定义": "custom",
}
RESOURCE_MODES = {"平衡资源": "balanced", "极致性能": "extreme"}
FIDELITY_CHOICES = {profile.label: key for key, profile in FIDELITY_PROFILES.items()}
FIDELITY_LABELS_BY_KEY = {key: profile.label for key, profile in FIDELITY_PROFILES.items()}
NTFS = {"基础（时间与属性）": "none", "附加数据流": "ads", "数据流与访问权限": "full"}
METADATA = {"保留时间与属性": "basic", "极简裸文件（保留内容与路径）": "minimal"}
RESTORE_METADATA = {"遵循归档记录": "archive", **METADATA}
MEDIA = {"原链路混合处理": "mixed", "图片／视频分组（视频原字节）": "separate"}
THEMES = {
    "电玩": ("#0e1122", "#182038", "#eef3ff", "#98a6c4", "#36f2e0", "#c22b86"),
    "iOS 清爽": ("#eef2f8", "#ffffff", "#142238", "#58687f", "#087f8c", "#0a72ef"),
}
STAGES = {
    "scan": "扫描源文件",
    "recognizable_transcode": "可辨识图像缩容",
    "block_index": "建立分块索引",
    "tar": "打包文件段",
    "precomp": "可逆预处理",
    "srep": "跨块流去重",
    "7z": "最终容器压缩",
    "seven_zip": "最终容器压缩",
    "verify": "完整逆向校验",
    "final_seal": "封装交付",
}
PIPELINE_STEPS = (
    ("scan", "① 扫描预检"),
    ("preprocess", "② 分块/预处理"),
    ("compress", "③ 去重与压缩"),
    ("verify", "④ 逆向还原校验"),
    ("deliver", "⑤ 封装交付"),
)


def _settings_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ImageArchiver" / "settings.json"


def _load_settings() -> dict[str, Any]:
    try:
        with _settings_path().open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return {}
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class ImageArchiverApp(tk.Tk):
    """Tk is confined to the main thread; workers receive immutable task inputs."""

    def __init__(self, *, start_monitor: bool = True) -> None:
        super().__init__()
        apply_window_icon(self)
        self.title(f"ImageArchiver {__version__} · 冷归档工作台")
        self.geometry(f"{min(1160, self.winfo_screenwidth() - 64)}x{min(820, self.winfo_screenheight() - 84)}")
        self.minsize(840, 620)
        self.option_add("*Font", ("Microsoft YaHei UI", 10))
        self.gui_session = None
        self._settings_warning = None
        try:
            self.gui_session = GuiSession(_settings_path())
            self.settings = self.gui_session.initial_settings
            self.title(f"ImageArchiver {__version__} · 冷归档工作台 · 窗口 {self.gui_session.session_id[:6]}")
        except (OSError, ValueError) as exc:
            self.settings = {k: v for k, v in _load_settings().items() if k in SHARED_PREFERENCE_KEYS}
            self._settings_warning = "本窗口设置无法保存，将仅保留在内存中：" + str(exc)

        self.page_canvases: list[tk.Canvas] = []
        self._canvas_layouts: list[Callable[[], None]] = []
        self._strip_resize_job: str | None = None
        self._strip_last_width = 0
        self._stepper_last_width = 0
        self._stepper_resize_job: str | None = None
        self._inline_last_width = 0
        self._inline_bar_ratios: tuple[float | None, float | None, float | None] = (None, None, None)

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
        self._active_history_id: str = ""
        self._reuse_lookup: dict[str, dict[str, Any]] = {}
        self._pipeline_step_index = -1
        self._pipeline_done = False
        self._pipeline_failed = False

        self._loading = True
        self._make_variables()
        if self.monitor_var.get():
            self.monitor_enabled.set()
        if self.footer_view_var.get() == "detail":
            self.detail_var.set(True)
            self.detail_output.set()
        self._build_ui()
        self._loading = False
        self._apply_theme()
        self._preset_selected()
        self._refresh_effective_parameters()
        self._preview_output()
        self._mode_controls()
        self._update_fidelity_banner()
        self._refresh_reuse_catalog()
        self._switch_footer_view(self.footer_view_var.get())
        if self._settings_warning:
            self._append_log(self._settings_warning, "error")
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

    def _data_dir(self) -> Path:
        return _settings_path().parent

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
            setattr(self, name + "_var", variable(name, str(default)))
        self.volume_size_var = variable("volume_size", "0")
        self.chunk_size_var = variable("chunk_size", "512m")
        self.cache_extra_var = variable("cache_extra", "")
        self.mode_var = variable("archive_mode", "分块安全模式（推荐）")
        if self.mode_var.get() not in ("分块安全模式（推荐）", "旧版单体 7z"):
            self.mode_var.set("分块安全模式（推荐）")
        # Always start explicitly in strict lossless mode on a fresh window.
        self.fidelity_var = tk.StringVar(self, value=FIDELITY_LABELS_BY_KEY["lossless"])
        self.similarity_var = variable("similarity_order", False, tk.BooleanVar)
        self.block_workers_var = variable("block_workers", "0")
        self.metadata_policy_var = variable("metadata_policy", "保留时间与属性")
        self.restore_metadata_var = variable("restore_metadata_policy", "遵循归档记录")
        self.media_policy_var = variable("media_policy", "原链路混合处理")
        for value, choices, default in (
            (self.metadata_policy_var, METADATA, "保留时间与属性"),
            (self.restore_metadata_var, RESTORE_METADATA, "遵循归档记录"),
            (self.media_policy_var, MEDIA, "原链路混合处理"),
        ):
            if value.get() not in choices:
                value.set(default)
        self.monitor_var = variable("monitor_enabled", True, tk.BooleanVar)
        self.footer_view_var = variable("footer_view_mode", "visual")
        if self.footer_view_var.get() not in ("visual", "detail"):
            self.footer_view_var.set("visual")

        self.forecast_var = tk.StringVar(value="空间预检：执行「空间预检」可测算缓存峰值、可行并发与目标卷容量（仅测算，不占用磁盘）。")
        self.eta_var = tk.StringVar(value="剩余时间：待完成首块后估算")
        for name, default in (
            ("zone", False), ("full_verify", True), ("keep_work", False), ("solid", True),
            ("precomp_intense", True), ("restore_ads", True), ("restore_acl", False),
        ):
            setattr(self, name + "_var", variable(name, default, tk.BooleanVar))
        self.overwrite_var = tk.BooleanVar(value=False)
        self.detail_var = tk.BooleanVar(value=self.footer_view_var.get() == "detail")

        self.reuse_choice_var = tk.StringVar(value="")
        self.reuse_paths_var = tk.BooleanVar(value=True)
        self.reuse_hint_var = tk.StringVar(value="尚未记录历史任务；完成或启动一次任务后，下次打开即可一键复用配置。")
        self.fidelity_notice_var = tk.StringVar(value="")
        self.backup_status_var = tk.StringVar(value="支持将用户偏好、自定义预设与历史运行账本打包为带 SHA-256 校验的 ZIP 备份包。")

        self.status_var = tk.StringVar(value="就绪")
        self.stage_var = tk.StringVar(value="选择源目录与保存位置，或点击上方「一键复用上次配置」即可开始")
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

        # Visual footer dashboard live variables
        self.vis_blocks_var = tk.StringVar(value="待命 · 0 / 0 块")
        self.vis_concurrency_var = tk.StringVar(value="并发 — · 平衡资源")
        self.vis_volume_var = tk.StringVar(value="数据量 —")
        self.vis_milestone_var = tk.StringVar(value="等待任务启动")

        for name in ("cpu_threads", "memory_mb", "dictionary_mb", "level", "srep_accel", "solid", "precomp_intense"):
            getattr(self, name + "_var").trace_add("write", self._custom_changed)
        for var in (self.preset_var, self.volume_size_var, self.full_verify_var, self.fidelity_var):
            var.trace_add("write", lambda *_: (self._update_fidelity_banner(), self._refresh_effective_parameters()))
        for var in (self.resource_mode_var, self.block_workers_var, self.metadata_policy_var, self.media_policy_var, self.similarity_var, self.chunk_size_var):
            var.trace_add("write", lambda *_: self._refresh_effective_parameters())
        for var in (self.source_var, self.output_var):
            var.trace_add("write", lambda *_: self._preview_output())
        self.mode_var.trace_add("write", lambda *_: (self._preview_output(), self._mode_controls()))

    def _build_ui(self) -> None:
        # ── Top Brand & Theme Header ──
        header = ttk.Frame(self, padding=(16, 8, 16, 4))
        header.pack(fill="x")
        ttk.Label(header, text="ImageArchiver 冷归档工作台", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text=f"  v{__version__}", style="Muted.TLabel").pack(side="left", pady=(4, 0))
        theme = ttk.Combobox(header, textvariable=self.theme_var, values=list(THEMES), state="readonly", width=11)
        theme.pack(side="right")
        theme.bind("<<ComboboxSelected>>", lambda _: self._apply_theme())
        ttk.Label(header, text="界面主题  ", style="Muted.TLabel").pack(side="right")

        self.arcade_strip = tk.Canvas(self, height=16, highlightthickness=0)
        self.arcade_strip.pack(fill="x", padx=16)
        self.arcade_strip.bind("<Configure>", self._on_strip_configure)

        # ── Graphical Hardware Telemetry Bar (Fixed geometry structure to prevent vertical layout jitter) ──
        metrics = self.metrics_frame = ttk.Frame(self, padding=(16, 4, 16, 6))
        metrics.pack(fill="x")
        top_ctrl = ttk.Frame(metrics)
        top_ctrl.pack(fill="x")
        self.detach_btn = ttk.Button(top_ctrl, text="悬浮性能窗 ↗", command=self._detach_monitor)
        self.detach_btn.pack(side="right", padx=(6, 0))
        ttk.Checkbutton(top_ctrl, text="启用硬件监控", variable=self.monitor_var, command=self._toggle_monitor).pack(side="right", padx=(6, 0))
        self.sensor_button = ttk.Button(
            top_ctrl,
            text="启动内置传感器" if is_administrator() else "授权并启动传感器",
            command=self._start_coretemp,
        )
        self.sensor_button.pack(side="right", padx=(6, 0))

        self.inline_telemetry_canvas = tk.Canvas(top_ctrl, height=22, width=320, highlightthickness=0)
        self.inline_telemetry_canvas.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.inline_telemetry_canvas.bind("<Double-Button-1>", self._detach_monitor)
        self.inline_telemetry_canvas.bind("<Configure>", self._on_inline_canvas_configure)

        self.main_metric_labels = [
            ttk.Label(metrics, textvariable=self.metrics_var, font=("Microsoft YaHei UI", 9, "bold")),
            ttk.Label(metrics, textvariable=self.temperatures_var, style="Muted.TLabel"),
        ]
        for label in self.main_metric_labels:
            label.pack(anchor="w", fill="x")
            label.bind("<Double-Button-1>", self._detach_monitor)
        ttk.Label(metrics, textvariable=self.sensor_hint_var, style="Muted.TLabel").pack(anchor="w", fill="x", pady=(2, 0))
        metrics.bind("<Double-Button-1>", self._detach_monitor)

        # ── Main Feature Tabs ──
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=16, pady=(2, 0))
        self.tabs.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.task_buttons: list[ttk.Button] = []

        # Tab 1: 归档
        self.pack_tab = self._tab("归档任务")
        reuse_bar = ttk.LabelFrame(self.pack_tab, text="快速预设与上次配置一键复用", padding=(10, 6))
        reuse_bar.pack(fill="x", pady=(0, 8))
        reuse_top = ttk.Frame(reuse_bar)
        reuse_top.pack(fill="x")
        self.reuse_last_btn = ttk.Button(reuse_top, text="⚡ 一键复用上次配置", style="Accent.TButton", command=self._apply_last_history)
        self.reuse_last_btn.pack(side="left", padx=(0, 8))
        self.reuse_combo = ttk.Combobox(reuse_top, textvariable=self.reuse_choice_var, state="readonly", width=42)
        self.reuse_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(reuse_top, text="应用所选", command=self._apply_selected_reuse).pack(side="left", padx=(0, 6))
        ttk.Button(reuse_top, text="保存为预设…", command=self._prompt_save_preset).pack(side="left", padx=(0, 6))
        ttk.Checkbutton(reuse_top, text="连同目录路径填入", variable=self.reuse_paths_var).pack(side="left")
        ttk.Label(reuse_bar, textvariable=self.reuse_hint_var, style="Muted.TLabel").pack(anchor="w", pady=(4, 0))

        self._path_row(self.pack_tab, "源目录", self.source_var, "directory")
        self._path_row(self.pack_tab, "保存位置", self.output_var, "output")
        self._path_row(self.pack_tab, "主缓存目录", self.work_var, "directory")
        self._path_row(self.pack_tab, "备用缓存池", self.cache_extra_var, "cache_add")

        cfg_frame = ttk.LabelFrame(self.pack_tab, text="归档形态与保真缩容策略", padding=(10, 6))
        cfg_frame.pack(fill="x", pady=6)
        mode_row = ttk.Frame(cfg_frame)
        mode_row.pack(fill="x", pady=2)
        ttk.Label(mode_row, text="归档容器", width=11).pack(side="left")
        ttk.Combobox(mode_row, textvariable=self.mode_var, values=["分块安全模式（推荐）", "旧版单体 7z"], state="readonly", width=25).pack(side="left")
        ttk.Label(mode_row, text="  .iar 为独立校验分块目录集，支持断点续作与并行恢复；迁移时请整体复制。", style="Muted.TLabel").pack(side="left")

        fidelity_row = ttk.Frame(cfg_frame)
        fidelity_row.pack(fill="x", pady=(5, 2))
        ttk.Label(fidelity_row, text="保真与缩容", width=11).pack(side="left")
        fidelity_combo = ttk.Combobox(fidelity_row, textvariable=self.fidelity_var, values=list(FIDELITY_CHOICES), state="readonly", width=44)
        fidelity_combo.pack(side="left")
        ttk.Label(fidelity_row, text="  原件永久只读不修改", style="Muted.TLabel").pack(side="left")
        self.fidelity_notice_label = ttk.Label(cfg_frame, textvariable=self.fidelity_notice_var, style="Warning.TLabel")
        self.fidelity_notice_label.pack(anchor="w", pady=(3, 0))

        ttk.Label(self.pack_tab, textvariable=self.output_preview_var, style="Muted.TLabel").pack(anchor="w", pady=(4, 2))
        ttk.Label(self.pack_tab, textvariable=self.forecast_var, style="Muted.TLabel").pack(anchor="w", pady=2)

        line = ttk.Frame(self.pack_tab)
        line.pack(fill="x", pady=6)
        self.full_check = ttk.Checkbutton(line, text="完整逆向还原校验（分块模式强制开启）", variable=self.full_verify_var)
        self.full_check.pack(side="left")
        self.keep_check = ttk.Checkbutton(line, text="旧单体保留中间文件", variable=self.keep_work_var)
        self.keep_check.pack(side="left", padx=12)
        self.overwrite_check = ttk.Checkbutton(line, text="旧单体替换同名归档", variable=self.overwrite_var)
        self.overwrite_check.pack(side="left")
        self._buttons(self.pack_tab, [("开始归档", self._start_pack), ("空间预检", self._start_plan), ("继续中断作业…", self._resume_pack)])

        # Tab 2: 恢复与验证
        recovery = self._tab("恢复与验证")
        ttk.Label(
            recovery,
            text="从已有归档执行容器快速检查、逐块全量逆向验证或完整还原。分块归档请选择 .iar 目录内的 archive.json；旧版分卷请选择 .volumes.json 或 .001 首卷。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 8))
        self._path_row(recovery, "归档文件", self.archive_var, "archive")
        self._path_row(recovery, "恢复目标", self.restore_dest_var, "directory")
        self._path_row(recovery, "解码缓存", self.operation_work_var, "directory")
        rec_opt = ttk.LabelFrame(recovery, text="文件系统元数据恢复选项", padding=(10, 8))
        rec_opt.pack(fill="x", pady=8)
        row = ttk.Frame(rec_opt)
        row.pack(fill="x", pady=(0, 6))
        ttk.Checkbutton(row, text="恢复 NTFS 附加数据流 (ADS)", variable=self.restore_ads_var).pack(side="left")
        ttk.Checkbutton(row, text="恢复访问控制权限 (DACL，需对应权限)", variable=self.restore_acl_var).pack(side="left", padx=14)
        meta_row = ttk.Frame(rec_opt)
        meta_row.pack(fill="x")
        ttk.Label(meta_row, text="元数据策略", width=11).pack(side="left")
        ttk.Combobox(meta_row, textvariable=self.restore_metadata_var, values=list(RESTORE_METADATA), state="readonly", width=34).pack(side="left")
        ttk.Label(
            rec_opt,
            text="说明：极简策略仅还原文件字节与目录树，跳过文件系统时间戳与权限，图片内嵌 EXIF/ICC 与音视频轨道不受影响。恢复若中途中断，重新指定相同归档与目标即可续作。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(6, 0))
        self._buttons(
            recovery,
            [
                ("恢复文件", self._start_restore),
                ("完整验证", lambda: self._start_verify(True)),
                ("快速检查", lambda: self._start_verify(False)),
                ("查看清单", self._start_inspect),
            ],
        )

        # Tab 3: 性能与高级设置
        settings = self._tab("性能与高级设置")
        top_presets = ttk.LabelFrame(settings, text="压缩预设与动态资源调度", padding=(10, 6))
        top_presets.pack(fill="x", pady=(0, 6))
        row = ttk.Frame(top_presets)
        row.pack(fill="x")
        ttk.Label(row, text="压缩预设", width=10).pack(side="left")
        preset = ttk.Combobox(row, textvariable=self.preset_var, values=list(PRESETS), state="readonly", width=18)
        preset.pack(side="left")
        preset.bind("<<ComboboxSelected>>", lambda _: self._preset_selected())
        ttk.Label(row, text="  海量照片无损归档推荐「照片高速无损」，兼顾 ~23% 无损极限与多核高并发吞吐。", style="Muted.TLabel").pack(side="left")
        resource_row = ttk.Frame(top_presets)
        resource_row.pack(fill="x", pady=(5, 0))
        ttk.Label(resource_row, text="资源模式", width=10).pack(side="left")
        ttk.Combobox(resource_row, textvariable=self.resource_mode_var, values=list(RESOURCE_MODES), state="readonly", width=18).pack(side="left")
        ttk.Label(resource_row, text="  极致性能自动扩展至最高 6 路并发，按实时可用内存与交互余量在批次边界自适应调度。", style="Muted.TLabel").pack(side="left")

        body = ttk.Frame(settings)
        body.pack(fill="both", expand=True, pady=4)
        manual = ttk.LabelFrame(body, text="精细编码与分块参数", padding=(10, 6))
        manual.pack(side="left", fill="y", padx=(0, 12))
        controls = [
            ("并行块数", self.block_workers_var, list(range(0, 9))),
            ("7-Zip 线程", self.cpu_threads_var, [0, *range(1, (os.cpu_count() or 1) + 1)]),
            ("内存策略 MiB", self.memory_mb_var, [0, *resource_limits()["memory_choices_mb"]]),
            ("字典 MiB", self.dictionary_mb_var, [0, *DICTIONARY_SIZES_MB]),
            ("压缩等级", self.level_var, list(range(0, 10))),
            ("SREP 加速", self.srep_accel_var, list(SREP_ACCELERATORS)),
            ("交付单块/分卷", self.volume_size_var, ["0", "700m", "2g", "4g"]),
            ("原始分块目标", self.chunk_size_var, ["64m", "128m", "256m", "512m", "1g", "2g", "4g", "8g"]),
        ]
        self.parameter_controls = {}
        for label, var, values in controls:
            r = ttk.Frame(manual)
            r.pack(fill="x", pady=1)
            ttk.Label(r, text=label, width=13).pack(side="left")
            control = ttk.Combobox(r, textvariable=var, values=values, width=12)
            control.pack(side="left")
            self.parameter_controls[label] = control
        ttk.Checkbutton(manual, text="7-Zip 固实压缩", variable=self.solid_var).pack(anchor="w", pady=(3, 0))
        ttk.Checkbutton(manual, text="Precomp 深度扫描（耗时显著增加）", variable=self.precomp_intense_var).pack(anchor="w")
        ttk.Checkbutton(manual, text="视觉相似排序（实验性 · 分块模式）", variable=self.similarity_var).pack(anchor="w")
        ttk.Combobox(manual, textvariable=self.ntfs_var, values=list(NTFS), state="readonly", width=28).pack(anchor="w", pady=3)
        ttk.Checkbutton(manual, text="包含下载来源标记 (Zone.Identifier)", variable=self.zone_var).pack(anchor="w")
        ttk.Combobox(manual, textvariable=self.metadata_policy_var, values=list(METADATA), state="readonly", width=30).pack(anchor="w", pady=3)
        ttk.Combobox(manual, textvariable=self.media_policy_var, values=list(MEDIA), state="readonly", width=30).pack(anchor="w", pady=2)

        table = ttk.LabelFrame(body, text="生效参数与资源准入状态", padding=(8, 6))
        table.pack(side="left", fill="both", expand=True)
        ttk.Label(table, textvariable=self.parameters_status_var, style="Muted.TLabel").pack(anchor="w", pady=(0, 4))
        self.effective_tree = ttk.Treeview(table, columns=("parameter", "value"), show="headings", height=9)
        self.effective_tree.heading("parameter", text="项目")
        self.effective_tree.heading("value", text="请求值 / 实际生效状态")
        self.effective_tree.column("parameter", width=150, minwidth=115, stretch=False)
        self.effective_tree.column("value", width=430)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.effective_tree.yview)
        scroll.pack(side="right", fill="y")
        self.effective_tree.configure(yscrollcommand=scroll.set)
        self.effective_tree.pack(fill="both", expand=True)

        coretemp = ttk.LabelFrame(settings, text="内置 Core Temp 硬件传感器桥接", padding=(10, 6))
        coretemp.pack(fill="x", pady=(6, 0))
        permission = "当前为管理员权限" if is_administrator() else "按需通过 Windows UAC 为后台传感器桥授权，主程序保持普通权限"
        ttk.Label(coretemp, text=f"Core Temp 64 位托管回调 · {permission}").pack(side="left", fill="x", expand=True)
        ttk.Button(coretemp, text="独立悬浮监控窗 ↗", command=self._detach_monitor).pack(side="right", padx=(6, 0))
        ttk.Button(coretemp, text="启动内置传感器" if is_administrator() else "授权并启动传感器", command=self._start_coretemp).pack(side="right")

        # Tab 4: 预设与数据备份
        backup_tab = self._tab("预设与数据备份")
        backup_box = ttk.LabelFrame(backup_tab, text="用户偏好与历史运行关键数据备份 / 恢复", padding=(10, 8))
        backup_box.pack(fill="x", pady=(0, 8))
        ttk.Label(backup_box, textvariable=self.backup_status_var, style="Muted.TLabel").pack(anchor="w", pady=(0, 6))
        b_btns = ttk.Frame(backup_box)
        b_btns.pack(fill="x")
        ttk.Button(b_btns, text="导出数据备份包 (.zip)…", style="Accent.TButton", command=self._export_user_data).pack(side="left", padx=(0, 8))
        ttk.Button(b_btns, text="从备份包导入恢复…", command=self._import_user_data).pack(side="left", padx=(0, 8))
        ttk.Button(b_btns, text="校验备份包完整性…", command=self._verify_user_data).pack(side="left", padx=(0, 8))
        ttk.Button(b_btns, text="刷新列表", command=self._refresh_reuse_catalog).pack(side="right")

        preset_box = ttk.LabelFrame(backup_tab, text="已保存的一键预设与历史运行账本（选中后可直接复用配置）", padding=(10, 8))
        preset_box.pack(fill="both", expand=True)
        p_actions = ttk.Frame(preset_box)
        p_actions.pack(fill="x", pady=(0, 6))
        ttk.Button(p_actions, text="复用选中项配置并跳至归档页", style="Accent.TButton", command=self._apply_tree_selection).pack(side="left", padx=(0, 8))
        ttk.Button(p_actions, text="保存当前配置为新预设…", command=self._prompt_save_preset).pack(side="left", padx=(0, 8))
        ttk.Button(p_actions, text="删除选中的自定义预设", command=self._delete_selected_preset).pack(side="left")

        self.history_tree = ttk.Treeview(
            preset_box,
            columns=("kind", "time", "name", "preset", "metrics", "status"),
            show="headings",
            height=9,
        )
        for col, title_txt, w in (
            ("kind", "类型", 78),
            ("time", "记录时间", 138),
            ("name", "名称 / 源目录", 195),
            ("preset", "预设 / 保真策略", 215),
            ("metrics", "体积与节省率 / 耗时", 230),
            ("status", "状态", 78),
        ):
            self.history_tree.heading(col, text=title_txt)
            self.history_tree.column(col, width=w, minwidth=60)
        h_scroll = ttk.Scrollbar(preset_box, orient="vertical", command=self.history_tree.yview)
        h_scroll.pack(side="right", fill="y")
        self.history_tree.configure(yscrollcommand=h_scroll.set)
        self.history_tree.pack(fill="both", expand=True)
        self.history_tree.bind("<Double-Button-1>", lambda _: self._apply_tree_selection())

        # Tab 5: 基准测试
        bench = self._tab("基准测试")
        ttk.Label(
            bench,
            text="在小型代表性样本上实测对比四条无损压缩链路的编码耗时与产物体积。评估确认满意参数后，可回到「性能与高级设置」应用并保存为常用预设。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 8))
        self._path_row(bench, "样本目录", self.bench_source_var, "directory")
        self._path_row(bench, "结果目录", self.bench_output_var, "directory")
        self._path_row(bench, "测试缓存", self.bench_work_var, "directory")
        self._buttons(bench, [("运行基准测试", self._start_benchmark)])

        # Tab 6: 关于
        about = self._tab("关于与运维说明")
        self.about_text = tk.Text(about, wrap="word", relief="flat", height=11, padx=12, pady=10)
        scrollbar = ttk.Scrollbar(about, command=self.about_text.yview)
        scrollbar.pack(side="right", fill="y")
        self.about_text.configure(yscrollcommand=scrollbar.set)
        self.about_text.pack(fill="both", expand=True)
        from .help_text import ABOUT_TEXT
        self.about_text.insert("end", f"ImageArchiver {__version__} · 冷归档与高压缩留证工作台\n\n" + ABOUT_TEXT)
        self.about_text.configure(state="disabled")
        ttk.Label(about, textvariable=self.sensor_status_var, style="Muted.TLabel").pack(anchor="w", pady=5)

        # ── Dual-Mode Execution Footer: Visual Mode vs Detailed Command Output Mode ──
        footer = ttk.Frame(self, padding=(16, 6, 16, 10))
        footer.pack(side="bottom", fill="x", before=self.tabs)
        top_bar = ttk.Frame(footer)
        top_bar.pack(fill="x")
        ttk.Label(top_bar, textvariable=self.status_var, font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Label(top_bar, textvariable=self.elapsed_var, style="Muted.TLabel").pack(side="left", padx=12)
        ttk.Label(top_bar, textvariable=self.eta_var, style="Muted.TLabel").pack(side="left")

        self.cancel_button = ttk.Button(top_bar, text="安全取消", command=self._cancel, state="disabled")
        self.cancel_button.pack(side="right")
        ttk.Button(top_bar, text="保存运行记录…", command=self._export_log).pack(side="right", padx=(6, 8))
        self.btn_detail_mode = ttk.Button(top_bar, text="详细信息模式", command=lambda: self._switch_footer_view("detail"))
        self.btn_detail_mode.pack(side="right", padx=(2, 0))
        self.btn_visual_mode = ttk.Button(top_bar, text="可视化模式", command=lambda: self._switch_footer_view("visual"))
        self.btn_visual_mode.pack(side="right", padx=(6, 2))

        ttk.Label(footer, textvariable=self.stage_var, style="Muted.TLabel").pack(anchor="w", fill="x", pady=(3, 3))
        self.progress = ttk.Progressbar(footer, mode="determinate")
        self.progress.pack(fill="x", pady=(0, 6))

        self.footer_deck = ttk.Frame(footer)
        self.footer_deck.pack(fill="x")

        # Mode A: Visual Dashboard Panel
        self.visual_panel = ttk.Frame(self.footer_deck)
        self.stepper_canvas = tk.Canvas(self.visual_panel, height=34, highlightthickness=0)
        self.stepper_canvas.pack(fill="x", pady=(0, 6))
        self.stepper_canvas.bind("<Configure>", self._on_stepper_configure)

        cards_row = ttk.Frame(self.visual_panel)
        cards_row.pack(fill="x")
        cards_row.columnconfigure((0, 1, 2, 3), weight=1, uniform="viscard")
        self._visual_cards: list[tk.Frame] = []
        self._visual_labels: list[tuple[tk.Label, str]] = []
        for idx, (caption, var) in enumerate((
            ("分块与阶段进度", self.vis_blocks_var),
            ("并发与资源策略", self.vis_concurrency_var),
            ("数据规模与缩容", self.vis_volume_var),
            ("最近执行里程碑", self.vis_milestone_var),
        )):
            card = tk.Frame(cards_row, padx=10, pady=6, highlightthickness=1)
            card.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 4, 0 if idx == 3 else 4))
            cap_lbl = tk.Label(card, text=caption, anchor="w", font=("Microsoft YaHei UI", 8))
            cap_lbl.pack(fill="x")
            val_lbl = tk.Label(card, textvariable=var, anchor="w", font=("Microsoft YaHei UI", 9, "bold"))
            val_lbl.pack(fill="x", pady=(2, 0))
            self._visual_cards.append(card)
            self._visual_labels.append((cap_lbl, "muted"))
            self._visual_labels.append((val_lbl, "text"))

        # Mode B: Detailed Command & Subprocess Output Panel
        self.detail_panel = ttk.Frame(self.footer_deck)
        detail_bar = ttk.Frame(self.detail_panel)
        detail_bar.pack(fill="x", pady=(0, 3))
        ttk.Checkbutton(
            detail_bar,
            text="实时捕获底层工具命令行与标准输出流 (7-Zip / Precomp / SREP)",
            variable=self.detail_var,
            command=self._toggle_details,
        ).pack(side="left")
        ttk.Button(detail_bar, text="复制全部输出", command=self._copy_log).pack(side="right")

        log_wrap = ttk.Frame(self.detail_panel)
        log_wrap.pack(fill="x")
        self.log = tk.Text(
            log_wrap,
            height=6,
            wrap="word",
            relief="flat",
            padx=8,
            pady=5,
            font=("Consolas", 9),
            state="disabled",
        )
        log_scroll = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log.yview)
        log_scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=log_scroll.set)
        self.log.pack(side="left", fill="x", expand=True)

    def _switch_footer_view(self, mode: str) -> None:
        selected = "detail" if mode == "detail" else "visual"
        self.footer_view_var.set(selected)
        if selected == "detail":
            self.visual_panel.pack_forget()
            self.detail_panel.pack(fill="x")
            if not self.detail_var.get():
                self.detail_var.set(True)
                self._toggle_details()
            self.btn_detail_mode.configure(style="Accent.TButton")
            self.btn_visual_mode.configure(style="TButton")
        else:
            self.detail_panel.pack_forget()
            self.visual_panel.pack(fill="x")
            self.btn_visual_mode.configure(style="Accent.TButton")
            self.btn_detail_mode.configure(style="TButton")
            self._draw_pipeline_stepper()
        self._save_settings()

    def _copy_log(self) -> None:
        try:
            content = self.log.get("1.0", "end-1c")
            self.clipboard_clear()
            self.clipboard_append(content)
            self.stage_var.set("已复制详细输出记录到剪贴板")
        except tk.TclError:
            pass

    def _tab(self, title: str) -> ttk.Frame:
        outer = ttk.Frame(self.tabs, padding=(12, 10))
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

        state = {"last_size": (0, 0), "job": None, "frame_job": None}

        def apply_wrap_and_region() -> None:
            state["job"] = None
            if not canvas.winfo_exists():
                return
            w = max(1, canvas.winfo_width())
            h = max(1, canvas.winfo_height())
            wrap = max(180, w - 16)
            for widget in frame.winfo_children():
                if isinstance(widget, ttk.Label):
                    widget.configure(wraplength=wrap)
                elif isinstance(widget, ttk.LabelFrame):
                    for sub in widget.winfo_children():
                        if isinstance(sub, ttk.Label):
                            sub.configure(wraplength=max(160, wrap - 24))
            canvas.itemconfigure(item, width=w, height=max(h, frame.winfo_reqheight()))
            canvas.configure(scrollregion=canvas.bbox("all"))

        def on_canvas_configure(event) -> None:
            new_size = (int(event.width), int(event.height))
            if abs(new_size[0] - state["last_size"][0]) < 2 and abs(new_size[1] - state["last_size"][1]) < 2:
                return
            width_changed = abs(new_size[0] - state["last_size"][0]) >= 2
            state["last_size"] = new_size
            if width_changed:
                canvas.itemconfigure(item, width=max(1, new_size[0]))
            if state["job"] is not None:
                try:
                    self.after_cancel(state["job"])
                except tk.TclError:
                    pass
            state["job"] = self.after(40, apply_wrap_and_region)

        def on_frame_configure(_event) -> None:
            if state["frame_job"] is not None:
                return
            def sync_region() -> None:
                state["frame_job"] = None
                if canvas.winfo_exists():
                    canvas.configure(scrollregion=canvas.bbox("all"))
            state["frame_job"] = self.after(45, sync_region)

        canvas.bind("<Configure>", on_canvas_configure)
        frame.bind("<Configure>", on_frame_configure)
        canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        frame._outer, frame._scroll_area = outer, area
        self.page_canvases.append(canvas)
        self._canvas_layouts.append(apply_wrap_and_region)
        return frame

    def _on_tab_changed(self, _event=None) -> None:
        try:
            idx = self.tabs.index(self.tabs.select())
            if 0 <= idx < len(self._canvas_layouts):
                self.after_idle(self._canvas_layouts[idx])
        except (tk.TclError, ValueError):
            pass

    def _on_strip_configure(self, event) -> None:
        w = int(event.width)
        if abs(w - self._strip_last_width) < 3:
            return
        self._strip_last_width = w
        if self._strip_resize_job:
            try:
                self.after_cancel(self._strip_resize_job)
            except tk.TclError:
                pass
        self._strip_resize_job = self.after(35, self._draw_arcade_strip)

    def _on_stepper_configure(self, event) -> None:
        w = int(event.width)
        if abs(w - self._stepper_last_width) < 3:
            return
        self._stepper_last_width = w
        if self._stepper_resize_job:
            try:
                self.after_cancel(self._stepper_resize_job)
            except tk.TclError:
                pass
        self._stepper_resize_job = self.after(35, self._draw_pipeline_stepper)

    def _on_inline_canvas_configure(self, event) -> None:
        w = int(event.width)
        if abs(w - self._inline_last_width) < 4:
            return
        self._inline_last_width = w
        self._draw_inline_telemetry(*self._inline_bar_ratios)

    def _path_row(self, parent, label, variable, kind) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=3)
        ttk.Label(row, text=label, width=11).pack(side="left")
        ttk.Entry(row, textvariable=variable).pack(side="left", fill="x", expand=True)
        ttk.Button(
            row,
            text="管理备用缓存…" if kind == "cache_add" else "浏览…",
            command=lambda: self._choose(variable, kind),
        ).pack(side="left", padx=(8, 0))

    def _buttons(self, parent, actions) -> None:
        row = ttk.Frame(parent._outer)
        row.pack(side="bottom", fill="x", pady=(8, 0), before=parent._scroll_area)
        for index, (label, callback) in enumerate(actions):
            button = ttk.Button(row, text=label, command=callback, style="Accent.TButton" if index == 0 else "TButton")
            button.pack(side="left", padx=(0, 8))
            self.task_buttons.append(button)

    def _apply_theme(self) -> None:
        bg, panel, text, muted, accent, button = THEMES[self.theme_var.get()]
        is_arcade = self.theme_var.get() == "电玩"
        border = "#283454" if is_arcade else "#d5dfec"
        warn_fg = "#f5b841" if is_arcade else "#b45309"
        style = ttk.Style(self)
        style.theme_use("clam")
        self.configure(background=bg)
        style.configure(".", background=bg, foreground=text, fieldbackground=panel, bordercolor=border)
        style.configure("TFrame", background=bg)
        style.configure("TLabelframe", background=bg, foreground=accent if is_arcade else text, bordercolor=border)
        style.configure("TLabelframe.Label", background=bg, foreground=accent if is_arcade else text, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TLabel", background=bg, foreground=text)
        style.configure("Muted.TLabel", background=bg, foreground=muted)
        style.configure("Warning.TLabel", background=bg, foreground=warn_fg, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Title.TLabel", background=bg, foreground=text, font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("TButton", background=panel, foreground=text, padding=(11, 5), bordercolor=border)
        style.map("TButton", foreground=[("disabled", muted)], background=[("active", border)])
        style.configure("TCheckbutton", background=bg, foreground=text)
        style.map("TCheckbutton", background=[("disabled", bg), ("active", bg)], foreground=[("disabled", muted), ("active", text)])
        style.configure("Accent.TButton", background=button, foreground="white", padding=(12, 5))
        style.map(
            "Accent.TButton",
            background=[("active", accent)],
            foreground=[("disabled", muted), ("active", bg if is_arcade else "white")],
        )
        style.configure("TNotebook", background=bg, bordercolor=border)
        style.configure("TNotebook.Tab", padding=(14, 6), background=bg, foreground=muted)
        style.map("TNotebook.Tab", background=[("selected", panel)], foreground=[("selected", text)])
        for widget in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(widget, fieldbackground=panel, foreground=text, insertcolor=text, padding=4, bordercolor=border)
            style.map(widget, fieldbackground=[("readonly", panel)], foreground=[("readonly", text)])
        style.configure("Treeview", background=panel, fieldbackground=panel, foreground=text, rowheight=25, bordercolor=border)
        style.configure("Treeview.Heading", background=panel, foreground=accent if is_arcade else text, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Horizontal.TProgressbar", background=accent, troughcolor=panel)
        for widget in (self.log, self.about_text):
            widget.configure(bg=panel, fg=text, insertbackground=text, selectbackground=button, selectforeground="white")
        for canvas in self.page_canvases:
            canvas.configure(bg=bg)
        for card in getattr(self, "_visual_cards", ()):
            card.configure(bg=panel, highlightbackground=border, highlightcolor=border)
        for lbl, role in getattr(self, "_visual_labels", ()):
            lbl.configure(bg=panel, fg=muted if role == "muted" else text)
        self.log.tag_configure("error", foreground="#ff5c7c" if is_arcade else "#c81e3a")
        self._draw_arcade_strip()
        self._draw_inline_telemetry(*self._inline_bar_ratios)
        self._draw_pipeline_stepper()
        window = getattr(self, "monitor_window", None)
        if window is not None and window.winfo_exists():
            window.apply_theme(self.theme_var.get())

    def _draw_arcade_strip(self) -> None:
        self._strip_resize_job = None
        if not hasattr(self, "arcade_strip"):
            return
        canvas = self.arcade_strip
        canvas.delete("all")
        bg, _panel, _text, _muted, accent, _button = THEMES[self.theme_var.get()]
        canvas.configure(bg=bg)
        width = max(200, canvas.winfo_width())
        if self.theme_var.get() == "电玩":
            colors = ["#36f2e0", "#63a6ff", "#a17cff", "#fb66bf", "#ffd45d"]
            canvas.create_text(4, 8, text="ARCADE  //  COLD ARCHIVE & TELEMETRY VAULT", anchor="w", fill=accent, font=("Consolas", 9, "bold"))
            for index, color in enumerate(colors):
                x = width - 110 + index * 22
                canvas.create_rectangle(x, 3, x + 14, 13, fill=color, outline="")
            canvas.create_line(295, 8, max(295, width - 124), 8, fill="#382c5c", width=2)
        else:
            canvas.create_line(0, 8, width, 8, fill="#d5dfec", width=1)

    def _draw_inline_telemetry(self, cpu_ratio: float | None, temp_ratio: float | None, mem_ratio: float | None) -> None:
        self._inline_bar_ratios = (cpu_ratio, temp_ratio, mem_ratio)
        canvas = getattr(self, "inline_telemetry_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        bg, panel, text, muted, accent, _button = THEMES[self.theme_var.get()]
        is_arcade = self.theme_var.get() == "电玩"
        track = "#25304d" if is_arcade else "#dce5f2"
        canvas.configure(bg=bg)
        w = max(210, canvas.winfo_width())
        if self.monitor_detached and not self.monitor_var.get():
            canvas.create_rectangle(0, 2, min(w - 4, 380), 20, fill=panel, outline=accent)
            canvas.create_text(10, 11, text="● 独立悬浮性能监控窗运行中（双击此处可置前显示）", anchor="w", fill=accent, font=("Microsoft YaHei UI", 8, "bold"))
            return
        seg_w = max(65, min(145, (w - 24) // 3))
        items = (
            ("CPU", cpu_ratio, "#ff5c7c" if (cpu_ratio or 0) >= 0.9 else ("#f5b841" if (cpu_ratio or 0) >= 0.75 else accent)),
            ("温度", temp_ratio, "#ff5c7c" if (temp_ratio or 0) >= 0.82 else ("#f5b841" if (temp_ratio or 0) >= 0.67 else ("#2ee59d" if is_arcade else "#0d9488"))),
            ("内存", mem_ratio, "#63a6ff" if is_arcade else "#2563eb"),
        )
        for idx, (tag_name, ratio, bar_color) in enumerate(items):
            x0 = idx * (seg_w + 10)
            canvas.create_text(x0, 11, text=tag_name, anchor="w", fill=muted, font=("Microsoft YaHei UI", 8))
            bx0 = x0 + 30
            bx1 = x0 + seg_w
            canvas.create_rectangle(bx0, 7, bx1, 15, fill=track, outline="")
            if ratio is not None:
                clamped = max(0.0, min(1.0, ratio))
                canvas.create_rectangle(bx0, 7, bx0 + (bx1 - bx0) * clamped, 15, fill=bar_color, outline="")

    def _draw_pipeline_stepper(self) -> None:
        self._stepper_resize_job = None
        canvas = getattr(self, "stepper_canvas", None)
        if canvas is None:
            return
        canvas.delete("all")
        bg, panel, text, muted, accent, button = THEMES[self.theme_var.get()]
        is_arcade = self.theme_var.get() == "电玩"
        border = "#2a3759" if is_arcade else "#d3deed"
        done_bg = "#143d3b" if is_arcade else "#dcfce7"
        done_fg = "#2ee59d" if is_arcade else "#15803d"
        fail_bg = "#451a2b" if is_arcade else "#fee2e2"
        fail_fg = "#ff5c7c" if is_arcade else "#b91c1c"
        canvas.configure(bg=bg)
        w = max(420, canvas.winfo_width())
        n = len(PIPELINE_STEPS)
        gap = 8
        pill_w = (w - gap * (n - 1)) / n
        for idx, (_key, title_txt) in enumerate(PIPELINE_STEPS):
            x0 = idx * (pill_w + gap)
            x1 = x0 + pill_w
            if self._pipeline_done or (self._pipeline_step_index > idx):
                fill, fg, outline = done_bg, done_fg, done_fg
                label = title_txt + " ✓"
            elif self._pipeline_step_index == idx:
                if self._pipeline_failed:
                    fill, fg, outline = fail_bg, fail_fg, fail_fg
                    label = title_txt + " !"
                else:
                    fill, fg, outline = button, "white", accent
                    label = "● " + title_txt
            else:
                fill, fg, outline = panel, muted, border
                label = title_txt
            canvas.create_rectangle(x0, 3, x1, 31, fill=fill, outline=outline, width=1)
            canvas.create_text((x0 + x1) / 2, 17, text=label, fill=fg, font=("Microsoft YaHei UI", 9, "bold"))

    # ── Quick Preset & History Reuse / User Backup Methods ──

    def _collect_current_config(self) -> dict[str, Any]:
        snap = {key: var.get() for key, var in self.saved_vars.items()}
        snap["fidelity_mode"] = self._fidelity_mode()
        return snap

    def _apply_config_snapshot(self, config: dict[str, Any], *, include_paths: bool = True) -> None:
        if self._busy():
            messagebox.showinfo("任务运行中", "当前任务正在运行，请待任务结束后再套用预设。", parent=self)
            return
        path_keys = {"source", "output", "work", "cache_extra", "archive", "restore_dest", "operation_work", "bench_source", "bench_output", "bench_work"}
        self._loading = True
        try:
            if "preset" in config and config["preset"] in PRESETS:
                self.preset_var.set(config["preset"])
            for key, value in config.items():
                if not include_paths and key in path_keys:
                    continue
                if key == "fidelity_mode":
                    label = FIDELITY_LABELS_BY_KEY.get(str(value), FIDELITY_LABELS_BY_KEY["lossless"])
                    self.fidelity_var.set(label)
                    continue
                var = self.saved_vars.get(key)
                if var is None:
                    continue
                if isinstance(var, tk.BooleanVar):
                    if isinstance(value, bool):
                        var.set(value)
                else:
                    var.set(str(value))
            # Validate enum choices against tampered snapshots
            for var, choices, default in (
                (self.preset_var, PRESETS, "均衡推荐"),
                (self.resource_mode_var, RESOURCE_MODES, "平衡资源"),
                (self.ntfs_var, NTFS, "基础（时间与属性）"),
                (self.metadata_policy_var, METADATA, "保留时间与属性"),
                (self.restore_metadata_var, RESTORE_METADATA, "遵循归档记录"),
                (self.media_policy_var, MEDIA, "原链路混合处理"),
            ):
                if var.get() not in choices:
                    var.set(default)
            if self.mode_var.get() not in ("分块安全模式（推荐）", "旧版单体 7z"):
                self.mode_var.set("分块安全模式（推荐）")
        finally:
            self._loading = False
        if self.preset_var.get() != "自定义":
            self._preset_selected()
        self._mode_controls()
        self._update_fidelity_banner()
        self._preview_output()
        self._refresh_effective_parameters()
        self._save_settings()
        scope_note = "（含目录路径与高级性能参数）" if include_paths else "（仅归档选项与高级性能参数，保留当前路径）"
        self.stage_var.set(f"已一键套用配置{scope_note}")

    def _refresh_reuse_catalog(self) -> None:
        if not hasattr(self, "reuse_combo"):
            return
        data_dir = self._data_dir()
        presets = load_user_presets(data_dir)
        history = load_task_history(data_dir)
        choices: list[str] = []
        lookup: dict[str, dict[str, Any]] = {}

        if hasattr(self, "history_tree"):
            self.history_tree.delete(*self.history_tree.get_children())

        for p in presets:
            name = str(p.get("name", ""))
            cfg = p.get("config", {})
            fid = FIDELITY_LABELS_BY_KEY.get(str(cfg.get("fidelity_mode", "lossless")), "严格无损")[:12]
            label = f"[预设] {name} · {cfg.get('preset', '均衡推荐')} · {fid}"
            choices.append(label)
            lookup[label] = {"kind": "preset", "name": name, "config": cfg}
            if hasattr(self, "history_tree"):
                iid = f"preset::{name}"
                self.history_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=("自定义预设", p.get("updated_at", ""), name, f"{cfg.get('preset', '')} / {fid}", "点击或双击即可套用", "已保存"),
                )
                lookup[iid] = {"kind": "preset", "name": name, "config": cfg}

        for idx, item in enumerate(history):
            cfg = item.get("config", {})
            if not isinstance(cfg, dict):
                continue
            label = format_history_choice(item)
            if label in lookup:
                label = f"{label} #{idx + 1}"
            choices.append(label)
            lookup[label] = {"kind": "history", "config": cfg}
            if hasattr(self, "history_tree"):
                metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
                m_parts = []
                if isinstance(metrics.get("archive_bytes"), int):
                    m_parts.append(format_bytes(metrics["archive_bytes"]))
                if isinstance(metrics.get("space_saving_pct"), (int, float)):
                    m_parts.append(f"省 {metrics['space_saving_pct']}%")
                if isinstance(metrics.get("elapsed_seconds"), (int, float)):
                    m_parts.append(f"{metrics['elapsed_seconds']:.1f}s")
                fid = FIDELITY_LABELS_BY_KEY.get(str(item.get("fidelity_mode", "lossless")), "严格无损")[:12]
                iid = f"hist::{item.get('id', idx)}"
                self.history_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(
                        item.get("operation", "任务"),
                        item.get("recorded_at", ""),
                        item.get("source_label") or "—",
                        f"{item.get('preset_label', '')} / {fid}",
                        " · ".join(m_parts) or "—",
                        {"completed": "已完成", "cancelled": "已取消", "failed": "未完成", "running": "已记录"}.get(str(item.get("status", "")), "已记录"),
                    ),
                )
                lookup[iid] = {"kind": "history", "config": cfg}

        self._reuse_lookup = lookup
        self.reuse_combo.configure(values=choices)
        if choices:
            if self.reuse_choice_var.get() not in lookup:
                self.reuse_choice_var.set(choices[0])
            if history:
                last = history[0]
                self.reuse_hint_var.set(
                    f"最近记录：{last.get('recorded_at', '')} · {last.get('operation', '')}（{last.get('source_label') or '无路径'} · {last.get('preset_label', '')}）"
                )
                self.reuse_last_btn.configure(state="normal")
            else:
                self.reuse_hint_var.set(f"已加载 {len(presets)} 个自定义预设；点击「应用所选」即可一键填入。")
                self.reuse_last_btn.configure(state="normal")
        else:
            self.reuse_choice_var.set("")
            self.reuse_hint_var.set("暂无历史任务或自定义预设；执行一次任务或点击「保存为预设…」后即可一键复用。")
            self.reuse_last_btn.configure(state="disabled")

    def _apply_last_history(self) -> None:
        history = load_task_history(self._data_dir())
        if history and isinstance(history[0].get("config"), dict):
            self._apply_config_snapshot(history[0]["config"], include_paths=bool(self.reuse_paths_var.get()))
            return
        presets = load_user_presets(self._data_dir())
        if presets and isinstance(presets[0].get("config"), dict):
            self._apply_config_snapshot(presets[0]["config"], include_paths=bool(self.reuse_paths_var.get()))

    def _apply_selected_reuse(self) -> None:
        entry = self._reuse_lookup.get(self.reuse_choice_var.get())
        if not entry:
            return
        self._apply_config_snapshot(entry["config"], include_paths=bool(self.reuse_paths_var.get()))

    def _apply_tree_selection(self) -> None:
        if not hasattr(self, "history_tree"):
            return
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("请选择条目", "请先在列表中选中一条自定义预设或历史任务记录。", parent=self)
            return
        entry = self._reuse_lookup.get(selected[0])
        if entry:
            self._apply_config_snapshot(entry["config"], include_paths=bool(self.reuse_paths_var.get()))
            self.tabs.select(0)

    def _prompt_save_preset(self) -> None:
        name = simpledialog.askstring("保存一键预设", "请输入预设方案名称（例如：手机照片月度归档 / 车机极限缩容）：", parent=self)
        if not name or not name.strip():
            return
        try:
            entry = save_user_preset(
                self._data_dir(),
                name,
                self._collect_current_config(),
                include_paths=bool(self.reuse_paths_var.get()),
            )
            self._refresh_reuse_catalog()
            self.backup_status_var.set(f"已保存预设「{entry['name']}」（更新于 {entry['updated_at']}）。")
        except (OSError, ImageArchiverError) as exc:
            self._input_error(exc)

    def _delete_selected_preset(self) -> None:
        if not hasattr(self, "history_tree"):
            return
        selected = self.history_tree.selection()
        if not selected:
            messagebox.showinfo("请选择预设", "请在列表中选中一条类型为「自定义预设」的记录。", parent=self)
            return
        entry = self._reuse_lookup.get(selected[0])
        if not entry or entry.get("kind") != "preset":
            messagebox.showinfo("仅限删除自定义预设", "历史运行账本用于审计追溯；请选择「自定义预设」条目进行删除。", parent=self)
            return
        if delete_user_preset(self._data_dir(), entry["name"]):
            self._refresh_reuse_catalog()
            self.backup_status_var.set(f"已删除自定义预设「{entry['name']}」。")

    def _export_user_data(self) -> None:
        self._save_settings()
        default_name = time.strftime("ImageArchiver-userdata-backup-%Y%m%d-%H%M%S.zip")
        target = filedialog.asksaveasfilename(
            parent=self,
            title="导出偏好与历史关键数据备份",
            defaultextension=".zip",
            initialfile=default_name,
            filetypes=[("ImageArchiver 数据备份包", "*.zip")],
        )
        if not target:
            return
        try:
            receipt = export_user_backup(self._data_dir(), Path(target))
            counts = receipt["counts"]
            msg = (
                f"备份已生成并校验通过：{receipt['backup_path']}（{format_bytes(receipt['bytes'])}） · "
                f"偏好 {counts['preferences']} 项 / 预设 {counts['user_presets']} 个 / 历史运行 {counts['history_runs']} 条"
            )
            self.backup_status_var.set(msg)
            self._append_log(msg)
            messagebox.showinfo("备份成功", msg + f"\nSHA-256: {receipt['sha256']}", parent=self)
        except (OSError, ValueError, ImageArchiverError) as exc:
            self._input_error(exc)

    def _verify_user_data(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self,
            title="选择要校验的数据备份包",
            filetypes=[("ImageArchiver 数据备份包", "*.zip"), ("全部文件", "*.*")],
        )
        if not selected:
            return
        try:
            info = verify_user_backup(Path(selected))
            counts = info["counts"]
            msg = (
                f"备份包 SHA-256 完整性校验通过（创建于 {info['created_at']}，版本 {info['app_version']}）："
                f"偏好 {counts.get('preferences', 0)} 项，预设 {counts.get('user_presets', 0)} 个，历史 {counts.get('history_runs', 0)} 条。"
            )
            self.backup_status_var.set(msg)
            messagebox.showinfo("校验通过", msg, parent=self)
        except (OSError, ValueError, ImageArchiverError) as exc:
            self._input_error(exc)

    def _import_user_data(self) -> None:
        if self._busy():
            messagebox.showinfo("任务运行中", "请待当前任务完成后再导入备份数据。", parent=self)
            return
        selected = filedialog.askopenfilename(
            parent=self,
            title="选择要导入恢复的数据备份包",
            filetypes=[("ImageArchiver 数据备份包", "*.zip"), ("全部文件", "*.*")],
        )
        if not selected:
            return
        try:
            summary = import_user_backup(self._data_dir(), Path(selected), merge=True)
            shared = _load_settings()
            self._apply_config_snapshot(shared, include_paths=False)
            if "theme" in shared and shared["theme"] in THEMES:
                self.theme_var.set(shared["theme"])
                self._apply_theme()
            self._refresh_reuse_catalog()
            msg = (
                f"已从备份（{summary['backup_created_at']}）成功恢复：偏好 {summary['restored_preferences']} 项，"
                f"当前可用预设 {summary['total_presets']} 个，历史运行账本 {summary['total_history_runs']} 条。"
            )
            self.backup_status_var.set(msg)
            self._append_log(msg)
            messagebox.showinfo("导入恢复完成", msg, parent=self)
        except (OSError, ValueError, ImageArchiverError) as exc:
            self._input_error(exc)

    # ── Core Controls & Options ──

    def _fidelity_mode(self) -> str:
        var = getattr(self, "fidelity_var", None)
        if var is None:
            return "lossless"
        return FIDELITY_CHOICES.get(var.get(), "lossless")

    def _update_fidelity_banner(self) -> None:
        if not hasattr(self, "fidelity_notice_var"):
            return
        key = self._fidelity_mode()
        profile = FIDELITY_PROFILES[key]
        if profile.lossless:
            self.fidelity_notice_var.set("")
        else:
            self.fidelity_notice_var.set(
                f"⚠ 当前已选显式有损缩容（{profile.codec} 长边≤{profile.max_side}px, Q{profile.quality}）："
                "原件在源盘保持 100% 只读不修改；归档内保存高压缩可辨识副本并生成 FIDELITY_LEDGER.json 双哈希审计账本。"
            )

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
            path = (
                resolve_bundle_output(source, self.output_var.get())
                if self.mode_var.get().startswith("分块")
                else resolve_archive_output(source, self.output_var.get())
            )
            self.output_preview_var.set(
                f"交付路径预览：{path}" + (" / archive.json（完整分块交付目录集）" if self.mode_var.get().startswith("分块") else "")
            )
        except (OSError, ValueError, ImageArchiverError):
            self.output_preview_var.set("交付路径预览：填写保存目录或明确的 .iar 名称（旧单体为 .7z），留空文件名时自动采用源目录名；主缓存留空将自动分配。")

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
        else:
            if self.block_workers_var.get() == "0":
                self.block_workers_var.set("1")
            if self._fidelity_mode() != "lossless":
                self.fidelity_var.set(FIDELITY_LABELS_BY_KEY["lossless"])
        for control in (self.full_check, self.keep_check, self.overwrite_check):
            control.configure(state="disabled" if blocks else "normal")

    def _preset_selected(self) -> None:
        if self.preset_var.get() == "自定义":
            return
        try:
            value = make_preset(PRESETS[self.preset_var.get()])
            self._loading = True
            for name, parameter in (
                ("cpu_threads", "cpu_threads"),
                ("memory_mb", "memory_budget_mb"),
                ("dictionary_mb", "dictionary_mb"),
                ("level", "compression_level"),
                ("srep_accel", "srep_accelerator"),
                ("solid", "solid"),
                ("precomp_intense", "precomp_intense"),
            ):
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
            value = PerformanceOptions(
                int(self.cpu_threads_var.get()),
                int(self.memory_mb_var.get()),
                int(self.dictionary_mb_var.get()),
                int(self.level_var.get()),
                self.solid_var.get(),
                self.precomp_intense_var.get(),
                int(self.srep_accel_var.get()),
            )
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
            self.parameters_status_var.set("运行中：启动时参数（当前编辑仅作用于下次任务）" if self.task_summary else "下次任务请求参数预览 · 实际容器字典见完成结果")
            labels = {
                "CPU threads": "7-Zip 线程",
                "Memory policy": "内存策略",
                "7-Zip dictionary": "请求字典",
                "Memory policy scope": "内存策略范围",
                "CPU parameter scope": "线程设置范围",
                "7-Zip estimated memory": "编码内存估算",
                "7-Zip parameters": "7-Zip 请求参数",
                "7-Zip decoder dictionary": "恢复字典需求",
                "Precomp parameters": "Precomp 参数",
                "SREP parameters": "SREP 参数",
            }
            for key, value in summary.items():
                if key == "Memory policy scope":
                    value = "用于预算与 SREP 参数；不是整个程序的内存硬上限"
                elif key == "CPU parameter scope":
                    value = "仅向 7-Zip 请求线程数；不绑定核心、不限制其他阶段"
                else:
                    value = str(value).replace("about ", "约 ").replace(" plus decoder overhead", "，另需解码开销")
                    value = {
                        "automatic": "自动",
                        "7-Zip automatic": "7-Zip 自动选择",
                        "tool-managed": "由工具管理",
                        "tool-managed; no hard cap": "由工具管理；非硬上限",
                    }.get(value, value)
                self.effective_tree.insert("", "end", values=(labels.get(key, key), value))
            volume = parse_size(self.volume_size_var.get())
            self.effective_tree.insert("", "end", values=("下次交付分卷", format_bytes(volume) if volume else "不分卷"))
            if self.last_result.get("container_method"):
                self.effective_tree.insert("", "end", values=("上次容器实际方法", self.last_result["container_method"]))
            self.effective_tree.insert("", "end", values=("当前可用 / 总内存", f"{limits['available_memory_mb']} / {limits['total_memory_mb']} MiB"))
            self.effective_tree.insert("", "end", values=("内存预算建议上限", f"{limits['max_memory_budget_mb']} MiB（启动时复检）"))
            self.effective_tree.insert("", "end", values=("格式 / 排序", self.mode_var.get() + ("；视觉相似排序" if self.similarity_var.get() else "；原路径排序")))
            if not self.task_summary:
                self.effective_tree.insert("", "end", values=("保真与缩容策略", FIDELITY_LABELS_BY_KEY.get(self._fidelity_mode(), "严格无损")))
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
            output = (
                resolve_bundle_output(source, self.output_var.get())
                if mode == "blocks"
                else resolve_archive_output(source, self.output_var.get())
            )
            work = normalize_user_path(self.work_var.get()) if self.work_var.get().strip() else default_work_root(output)
            if not source.is_dir():
                raise ImageArchiverError("源目录不存在")
            performance = self._performance()
            minimal = METADATA[self.metadata_policy_var.get()] == "minimal"
            fidelity_mode = gui_fidelity if (gui_fidelity := getattr(self, "_fidelity_mode", lambda: "lossless")()) else "lossless"
            options = PackOptions(
                ntfs_metadata="none" if (minimal or fidelity_mode != "lossless") else NTFS[self.ntfs_var.get()],
                include_zone_identifier=False if (minimal or fidelity_mode != "lossless") else self.zone_var.get(),
                full_verify=self.full_verify_var.get(),
                keep_work=self.keep_work_var.get(),
                overwrite=self.overwrite_var.get(),
                **performance.as_dict(),
                volume_size_bytes=parse_size(self.volume_size_var.get()),
                archive_mode=mode,
                chunk_size_bytes=parse_size(self.chunk_size_var.get()),
                cache_roots=tuple(str(p) for p in self._cache_roots(work)) if self.cache_extra_var.get().strip() else (),
                similarity_order=self.similarity_var.get(),
                block_workers=self._block_workers(),
                resource_mode=self._resource_mode(),
                metadata_policy=METADATA[self.metadata_policy_var.get()],
                media_policy=MEDIA[self.media_policy_var.get()],
                fidelity_mode=fidelity_mode,
            )
        except (OSError, ValueError, tk.TclError, ImageArchiverError) as exc:
            return self._input_error(exc)
        self._run_task(
            "归档压缩",
            lambda ctx: pack_archive(toolchain=discover_toolchain(), source=source, output=output, work_root=work, options=options, context=ctx),
            parameters={
                **performance.effective_summary(),
                "并行块请求": str(options.block_workers),
                "资源模式": self.resource_mode_var.get(),
                "保真策略": FIDELITY_LABELS_BY_KEY.get(fidelity_mode, fidelity_mode),
                "元数据策略": options.metadata_policy,
                "媒体策略": options.media_policy,
            },
        )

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
            result = preview_plan(
                source, output, roots, chunk, ctx, block_workers=workers, performance=performance, resource_mode=resource_mode
            )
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
            self._run_task(
                "继续中断作业",
                lambda ctx: pack_archive(toolchain=discover_toolchain(), resume_job=Path(selected), context=ctx, cache_roots=roots),
                parameters={"资源模式": "沿用检查点记录；旧检查点为平衡资源", "编码设置": "沿用检查点记录"},
            )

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
        self._run_task(
            "完整验证" if full else "快速检查",
            lambda ctx: verify_archive(
                discover_toolchain(), archive, work, full=full, performance=performance, context=ctx, block_workers=workers, resource_mode=resource_mode
            ),
            parameters={**self._restore_summary(performance), "并行块请求": str(workers), "资源模式": resource_mode}
            if full
            else {"检查方式": "容器哈希检查；不还原文件", "编码设置": "不适用于此任务", "资源模式": "快速检查不启用并行解码"},
        )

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
        self._run_task(
            "恢复文件",
            lambda ctx: restore_archive(
                discover_toolchain(),
                archive,
                destination,
                work,
                restore_ads=ads,
                restore_acl=acl,
                performance=performance,
                context=ctx,
                block_workers=workers,
                metadata_policy=metadata,
                resource_mode=resource_mode,
            ),
            parameters={**self._restore_summary(performance), "并行块请求": str(workers), "资源模式": resource_mode, "恢复元数据": metadata},
        )

    def _restore_performance(self) -> PerformanceOptions:
        memory = int(self.memory_mb_var.get()) if self.preset_var.get() == "自定义" else make_preset(PRESETS[self.preset_var.get()]).memory_budget_mb
        value = PerformanceOptions(cpu_threads=1, memory_budget_mb=memory, dictionary_mb=8)
        value.validate()
        return value

    @staticmethod
    def _restore_summary(performance: PerformanceOptions) -> dict[str, str]:
        return {
            "7-Zip 恢复字典": "由已有归档决定；当前编码预设不能降低它",
            "7-Zip 线程": "解码器管理；不应用编码线程设置",
            "SREP 恢复参数": " ".join(performance.srep_restore_args()),
            "内存策略范围": "SREP总预算按块分配；另验归档字典+余量与主机可用内存，非整个恢复进程上限",
        }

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
        if kind == "tool_output":
            try:
                self.events.put_nowait(("event", event))
            except queue.Full:
                pass
        else:
            self.events.put(("event", event))

    def _run_task(
        self,
        label: str,
        function: Callable,
        *,
        performance: PerformanceOptions | None = None,
        parameters: dict[str, str] | None = None,
    ) -> None:
        if self._busy():
            return
        self.context = OperationContext(callback=self._enqueue_event, echo=False)
        context = self.context
        self.last_ui_latency = {}
        self.task_summary = parameters or (performance.effective_summary() if performance else {"作业参数": "采用已有作业或归档记录"})
        self._refresh_effective_parameters()
        self._save_settings()
        if label in {"归档压缩", "恢复文件", "完整验证", "基准测试"}:
            self._active_history_id = record_task_start(self._data_dir(), label, self._collect_current_config())
            self._refresh_reuse_catalog()
        else:
            self._active_history_id = ""
        self.started_at = time.monotonic()
        self._pipeline_step_index = 0
        self._pipeline_done = False
        self._pipeline_failed = False
        self.vis_blocks_var.set(f"{label} · 准备中")
        self.vis_concurrency_var.set(f"{self.resource_mode_var.get()} · 待准入")
        self.vis_volume_var.set(FIDELITY_LABELS_BY_KEY.get(self._fidelity_mode(), "严格无损")[:14])
        self.vis_milestone_var.set("正在校验工具链与目录租约…")
        self._draw_pipeline_stepper()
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
        tool_batch: list[str] = []
        while time.monotonic() < deadline:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "event":
                if isinstance(value, dict) and value.get("event") == "tool_output":
                    msg = str(value.get("message", "")).rstrip()
                    if msg.strip():
                        tool_batch.append(msg)
                else:
                    if tool_batch:
                        self._append_log("\n".join(tool_batch), timestamp=False)
                        tool_batch.clear()
                    self._handle_operation_event(value)
            elif kind in {"result", "error"}:
                if tool_batch:
                    self._append_log("\n".join(tool_batch), timestamp=False)
                    tool_batch.clear()
                self._finish_task(kind, *value)
            elif kind == "sensor_action":
                self._handle_sensor_action(value)
        if tool_batch:
            self._append_log("\n".join(tool_batch), timestamp=False)
        if self.close_pending and not self._busy():
            self.destroy()
            return
        self.after(100, self._drain_events)

    def _advance_visual_stepper(self, stage_text: str) -> None:
        s = stage_text.lower()
        idx = getattr(self, "_pipeline_step_index", 0)
        if any(k in s for k in ("scan", "预检", "扫描", "block_index", "片段索引")):
            idx = max(idx, 0)
        elif any(k in s for k in ("recognizable", "可辨识", "tar", "precomp")):
            idx = max(idx, 1)
        elif any(k in s for k in ("srep", "outer_7z", "video_7z", "raw_7z", "recognizable_7z", "7z")):
            idx = max(idx, 2)
        elif any(k in s for k in ("verify", "restore", "校验", "还原", "检查")):
            idx = max(idx, 3)
        elif any(k in s for k in ("deliver", "seal", "封装", "完成交付", "published")):
            idx = max(idx, 4)
        if idx != getattr(self, "_pipeline_step_index", -1):
            self._pipeline_step_index = idx
            if hasattr(self, "_draw_pipeline_stepper"):
                self._draw_pipeline_stepper()

    def _handle_operation_event(self, event) -> None:
        kind, message = str(event.get("event", "")), str(event.get("message", ""))
        if kind == "space_forecast" and event.get("plan"):
            plan = event["plan"]
            text = (
                f"空间预算：每块缓存策略 {format_bytes(plan['scratch_peak_policy_bytes'])}；"
                f"并行合计 {format_bytes(plan.get('aggregate_scratch_policy_bytes', plan['scratch_peak_policy_bytes']))}；"
                f"可行并发 {plan.get('effective_block_workers', 1)}；交付预算 {format_bytes(plan['delivery_budget_bytes'])}；"
                f"目标可用 {format_bytes(plan['output_free_bytes'])}；块目标 {format_bytes(plan['chunk_bytes'])}。"
                + ("预检通过（未预留磁盘空间）" if plan["can_start"] else "当前预算不通过；任务可尝试缩小块或请调整目录")
            )
            self.forecast_var.set(text)
            if hasattr(self, "vis_volume_var") and isinstance(plan.get("source_bytes"), int):
                self.vis_volume_var.set(f"源规模 {format_bytes(plan['source_bytes'])}")
            self._append_log(text)
        if kind == "parallel_batch":
            active = event.get("active_block_workers")
            if active is not None:
                self.task_summary = {**(self.task_summary or {}), "当前批次并行块数": str(active)}
                if hasattr(self, "vis_concurrency_var"):
                    mode_txt = (self.task_summary or {}).get("资源模式", "balanced")
                    self.vis_concurrency_var.set(f"{active} 路并行运行中 · {mode_txt}")
                self._refresh_effective_parameters()
        if kind == "effective_parameters":
            names = {
                "requested_block_workers": "并行块请求",
                "effective_block_workers": "资源允许并行块数",
                "global_cpu_threads": "本批总线程预算",
                "per_worker_cpu_threads": "每块线程请求",
                "requested_memory_budget_mb": "内存策略原请求 MiB（0自动）",
                "aggregate_srep_budget_mb": "本批 SREP 合计预算 MiB",
                "per_worker_srep_budget_mb": "每块 SREP 预算 MiB",
                "decoder_dictionary_mb": "归档固有字典 MiB",
                "decoder_safety_allowance_mb": "每块解码安全余量 MiB",
                "per_worker_decoder_requirement_mb": "每块固有解码需求 MiB",
                "per_worker_host_admission_mb": "每块主机内存准入估算 MiB",
                "aggregate_host_admission_mb": "本批合计内存准入估算 MiB",
                "safe_host_memory_mb": "当前安全可用内存 MiB",
                "resource_mode": "资源模式",
                "resource_worker_ceiling": "资源模式并发上限",
                "resource_target_workers": "当前目标并发",
                "resource_adjustment_reason": "调度调整原因",
                "reserve_memory_mb": "保留系统内存 MiB",
                "available_memory_mb": "当前可用内存 MiB",
                "resource_probe_enabled": "吞吐升档探测",
            }
            actual = {label: str(event[key]) for key, label in names.items() if key in event}
            actual["预算边界"] = (
                "SREP预算在块间分摊；字典+余量按主机内存另验；非硬内存上限"
                if "decoder_dictionary_mb" in event
                else "全局策略在块间分摊；非硬内存上限"
            )
            self.task_summary = {**(self.task_summary or {}), **actual}
            if hasattr(self, "vis_concurrency_var"):
                eff_w = actual.get("资源允许并行块数", "1")
                rmode = actual.get("资源模式", "balanced")
                self.vis_concurrency_var.set(f"准入 {eff_w} 路并发 · {rmode}")
            self._refresh_effective_parameters()
            self._append_log("当前生效资源策略：" + json.dumps(actual, ensure_ascii=False))
        if event.get("eta_seconds") is not None and hasattr(self, "eta_var"):
            eta = max(0, int(event["eta_seconds"]))
            self.eta_var.set(f"剩余估算 ~{eta // 3600:02d}:{eta // 60 % 60:02d}:{eta % 60:02d}（按已完成块）")
        if kind == "operation_started" and event.get("effective_parameters"):
            self.task_summary = dict(event["effective_parameters"])
            self._refresh_effective_parameters()
        if kind == "tool_output":
            self._append_log(message, timestamp=False)
            return
        if hasattr(self, "_advance_visual_stepper"):
            self._advance_visual_stepper(f"{kind} {event.get('stage', '')} {message}")
        if kind.endswith("progress"):
            completed = event.get("completed", event.get("completed_bytes"))
            total = event.get("total", event.get("total_bytes"))
            if isinstance(completed, (int, float)) and isinstance(total, (int, float)) and total > 0:
                if hasattr(self, "progress"):
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=min(100, 100 * completed / total))
                self.stage_var.set(f"{message} · 当前阶段 {completed:,} / {total:,}")
                if hasattr(self, "vis_blocks_var"):
                    pct = min(100.0, 100.0 * completed / total)
                    self.vis_blocks_var.set(f"{int(completed)} / {int(total)} ({pct:.1f}%)")
                if hasattr(self, "vis_volume_var") and isinstance(event.get("completed_bytes"), int) and isinstance(event.get("total_bytes"), int):
                    self.vis_volume_var.set(f"{format_bytes(event['completed_bytes'])} / {format_bytes(event['total_bytes'])}")
            else:
                stage = str(event.get("stage", ""))
                self.stage_var.set(f"{STAGES.get(stage, stage)} 运行中 · 正在处理数据流")
            return
        if kind == "stage_started" and hasattr(self, "progress"):
            self.progress.stop()
            self.progress.configure(mode="indeterminate")
            self.progress.start(80)
        if message:
            self.stage_var.set(message[:500])
            if hasattr(self, "vis_milestone_var"):
                self.vis_milestone_var.set(message[:46])
            self._append_log(message, "error" if kind == "stage_failed" else "info")

    def _finish_task(self, kind, label, value) -> None:
        elapsed = (time.monotonic() - self.started_at) if getattr(self, "started_at", None) is not None else None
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
        history_id = getattr(self, "_active_history_id", "")
        if kind == "result":
            self.last_result = {**value, "gui_event_loop_latency": self.last_ui_latency}
            self.status_var.set("已完成")
            self.stage_var.set(f"{label}完成 · 结果见下方运行摘要与记录")
            self._append_log(json.dumps(self.last_result, ensure_ascii=False, indent=2, default=str))
            if value.get("archive") or value.get("volume_descriptor"):
                self.archive_var.set(value.get("volume_descriptor") or value["archive"])
            if hasattr(self, "vis_blocks_var"):
                self._pipeline_step_index = len(PIPELINE_STEPS) - 1
                self._pipeline_done = True
                self._pipeline_failed = False
                if isinstance(value.get("blocks"), int):
                    self.vis_blocks_var.set(f"全部完成 · {value['blocks']} / {value['blocks']} 块 ✓")
                else:
                    self.vis_blocks_var.set(f"{label} · 已完成 ✓")
                src_b = (value.get("fidelity_summary") or {}).get("original_bytes") or (value.get("source_summary") or {}).get("bytes")
                out_b = value.get("bytes")
                if isinstance(src_b, int) and isinstance(out_b, int) and src_b > 0:
                    pct = 100.0 * (1.0 - out_b / src_b)
                    self.vis_volume_var.set(f"{format_bytes(src_b)} → {format_bytes(out_b)} (省 {pct:.1f}%)")
                self.vis_milestone_var.set(f"{label}已通过完整性核验")
                self._draw_pipeline_stepper()
            if history_id and hasattr(self, "_data_dir"):
                record_task_finish(self._data_dir(), history_id, "completed", self.last_result, elapsed_seconds=elapsed)
                self._refresh_reuse_catalog()
        else:
            cancelled = isinstance(value, OperationCancelled) or bool(self.context and self.context.cancel_event.is_set())
            self.status_var.set("已取消" if cancelled else "未完成")
            self.stage_var.set(str(value)[:500])
            self._append_log(f"{label}未完成：{value}", "error")
            if hasattr(self, "vis_milestone_var"):
                self._pipeline_failed = not cancelled
                self.vis_milestone_var.set("已安全暂停并保留检查点" if cancelled else f"中止：{str(value)[:34]}")
                self._draw_pipeline_stepper()
            if history_id and hasattr(self, "_data_dir"):
                record_task_finish(
                    self._data_dir(),
                    history_id,
                    "cancelled" if cancelled else "failed",
                    elapsed_seconds=elapsed,
                    error_message=str(value),
                )
                self._refresh_reuse_catalog()
            if not self.close_pending and not cancelled:
                messagebox.showerror("任务未完成", str(value), parent=self)
        self._active_history_id = ""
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
            self.log.delete("1.0", f"1.0+{count - 250000}c")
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
        enabled = self.monitor_var.get() or self.monitor_detached
        self.monitor_enabled.set() if enabled else self.monitor_enabled.clear()
        if not enabled:
            self._coretemp_launch_cancel.set()
        if self.monitor_var.get():
            self._last_coretemp_data = {}
            self.sensor_status_var.set("监控重新启用，等待新读数")
        else:
            self.metrics_var.set("主界面监控已关闭" + ("；独立监控窗口仍在运行" if self.monitor_detached else "；不再采样 CPU、内存与温度"))
            self.temperatures_var.set("双击此区域或点击「悬浮性能窗」可打开独立监控窗口")
            self.sensor_status_var.set("独立窗口与主界面共用一个采样器" if self.monitor_detached else "监控关闭后会停止后台探针；不影响归档与恢复")
            if hasattr(self, "_draw_inline_telemetry"):
                self._draw_inline_telemetry(None, None, None)
        self._refresh_sensor_hint()
        sampler = self.hardware_sampler
        if sampler is not None:
            threading.Thread(
                target=lambda: sampler.set_enabled(self.monitor_enabled.is_set()),
                name="monitor-toggle",
                daemon=True,
            ).start()
        self._save_settings()

    def _detach_monitor(self, event=None):
        if self.monitor_window is not None and self.monitor_window.winfo_exists():
            self.monitor_window.show_existing()
            return "break"
        window = CpuMonitorWindow(self, on_merge=self._merge_monitor, theme_name=self.theme_var.get())
        self.monitor_window = window
        self.monitor_detached = True
        apply_window_icon(window)
        window.title(f"ImageArchiver {__version__} · CPU 监控")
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
        if self._coretemp_startup_attempted:
            return
        self._coretemp_startup_attempted = True
        if self.monitor_stop.is_set() or self.close_pending or not self.monitor_enabled.is_set() or self._coretemp_launch_pending:
            return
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
                result = start_coretemp(
                    cancel_event=cancel_event,
                    show_window=False,
                    allow_elevation=not automatic,
                    background=True,
                    attach_only=automatic,
                )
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
        data = self._last_coretemp_data
        action = self._coretemp_action_result
        if not self.monitor_enabled.is_set():
            hint = "硬件监控已关闭；点击传感器按钮可重新启用。后台采集按归档窗口的生命周期管理；若 Windows 授权框已打开，可在其中取消。"
        elif self._coretemp_launch_pending:
            hint = (
                "正在检查并启动内置 Core Temp，随后等待插件回调。"
                if is_administrator()
                else "正在检查并准备内置传感器；请处理 Windows UAC 授权提示，可选择取消。归档主界面保持原权限。"
            )
        elif action and action.get("status") not in {"started", "already_started"}:
            hint = str(action.get("message", "传感器启动未完成，请重试并检查提示。"))
        else:
            hint = str(
                data.get("coretemp_message")
                or (action or {}).get("message")
                or "请点击传感器按钮，普通权限下需在 Windows UAC 中确认；启动后等待插件读数。"
            )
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
            return f"{value:.{digits}f}{unit}" if isinstance(value, (float, int)) and not isinstance(value, bool) else "不可用"

        def size(key):
            value = data.get(key)
            return format_bytes(value) if isinstance(value, (float, int)) and not isinstance(value, bool) else "—"

        metrics = f"CPU {fmt('cpu_percent', '%')}    内存已用 {size('memory_used')} / {size('memory_total')}    可用 {size('memory_available')}"
        disks = data.get("disk_temperatures", [])
        disk_text = "；".join(f"{item.get('name', '磁盘')} {item.get('temperature_c')}°C" for item in disks if isinstance(item, dict)) or "不可用"
        temperatures = (
            f"CPU {fmt('cpu_temperature_c', '°C')}    VID {fmt('cpu_vid_v', ' V', 3)}（请求值）"
            f"    功率 {fmt('cpu_power_w', ' W')}    主频 {fmt('cpu_frequency_mhz', ' MHz')}    "
            f"实测电压 {fmt('cpu_voltage_v', ' V', 3)}    GPU {fmt('gpu_temperature_c', '°C')}    磁盘 {disk_text[:120]}"
        )
        diagnostics = data.get("sensor_diagnostics", "")
        status = (
            str(data.get("sensor_provider", ""))
            + " · "
            + str(data.get("coretemp_message", ""))
            + " · "
            + str(diagnostics)
            + f" · Core Temp 回调年龄 {data.get('coretemp_callback_age_seconds', '—')} 秒（不是硬件采样时间）"
        )[:1600]
        status = self.sensor_hint_var.get() + "\n" + status
        self.floating_metrics_var.set(metrics)
        self.floating_temperatures_var.set(temperatures)
        self.floating_status_var.set(status)
        self._update_cpu_monitor(data, status)
        if self.monitor_var.get():
            self.metrics_var.set(metrics)
            self.temperatures_var.set(temperatures)
            self.sensor_status_var.set(status)
            if hasattr(self, "_draw_inline_telemetry"):
                cpu_v = data.get("cpu_percent")
                temp_v = data.get("cpu_temperature_c")
                mem_u, mem_t = data.get("memory_used"), data.get("memory_total")
                r_cpu = float(cpu_v) / 100.0 if isinstance(cpu_v, (int, float)) and not isinstance(cpu_v, bool) else None
                r_tmp = float(temp_v) / 105.0 if isinstance(temp_v, (int, float)) and not isinstance(temp_v, bool) else None
                r_mem = (
                    float(mem_u) / float(mem_t)
                    if isinstance(mem_u, (int, float)) and isinstance(mem_t, (int, float)) and mem_t > 0
                    else None
                )
                self._draw_inline_telemetry(r_cpu, r_tmp, r_mem)

    def _update_clock(self) -> None:
        window = getattr(self, "monitor_window", None)
        if window is not None and window.winfo_exists():
            window.expire_if_stale()
        if self.started_at is not None:
            seconds = int(time.monotonic() - self.started_at)
            self.elapsed_var.set(f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}")
        if not self.close_pending:
            if getattr(self, "_clock_after", None):
                self.after_cancel(self._clock_after)
            self._clock_after = self.after(500, self._update_clock)

    def _save_settings(self) -> None:
        try:
            session = getattr(self, "gui_session", None)
            if session is not None:
                session.save({key: var.get() for key, var in self.saved_vars.items()})
        except (OSError, ValueError, tk.TclError):
            pass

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
