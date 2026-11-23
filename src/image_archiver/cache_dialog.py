"""Backup-cache editor. Only Apply changes settings; it never creates/deletes caches."""
from __future__ import annotations

import os
from pathlib import Path
import queue
import shutil
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .errors import ImageArchiverError
from .paths import normalize_user_path
from .storage import existing_parent, volume_key
from .util import format_bytes, require_ascii_work_path


def normalize_cache_paths(values) -> list[str]:
    """Stable lexical deduplication, with no directory access or creation."""
    result, seen = [], set()
    for value in values:
        if not str(value).strip():
            continue
        path = Path(os.path.abspath(normalize_user_path(value)))
        require_ascii_work_path(path)
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            result.append(str(path))
    return result


def cache_hints(paths: list[str], primary: str, stop: threading.Event) -> list[str]:
    """Read-only, best-effort local volume snapshot, called off the Tk thread."""
    seen, result = {}, []
    if primary.strip():
        try:
            first = normalize_user_path(primary)
            if first.is_absolute() and not first.drive.startswith("\\\\"):
                seen[volume_key(first)] = "主缓存"
        except (OSError, ValueError, ImageArchiverError):
            pass
    for index, value in enumerate(paths):
        if stop.is_set():
            break
        try:
            path = Path(normalize_cache_paths([value])[0])
            if path.drive.startswith("\\\\"):
                result.append("网络路径；容量请运行空间预检")
                continue
            if not Path(path.anchor).exists():
                result.append("磁盘未连接；执行前重新检查")
                continue
            key = volume_key(path)
            free = format_bytes(shutil.disk_usage(existing_parent(path)).free)
            if key in seen:
                result.append(f"与{seen[key]}同卷；共享可用 {free}")
            else:
                result.append(f"可用 {free}；目录" + ("已存在" if path.is_dir() else "将在任务中创建"))
            seen.setdefault(key, f"备用 {index + 1}")
        except (OSError, ValueError, ImageArchiverError, IndexError):
            result.append("暂不可用或路径无效；请检查路径")
    return result


class CacheDirectoryDialog(tk.Toplevel):
    def __init__(self, parent, initial: str, primary: str, on_apply):
        super().__init__(parent)
        self.title("管理备用缓存")
        self.transient(parent)
        self.geometry("860x500")
        self.minsize(640, 360)
        self.configure(background=ttk.Style(self).lookup("TFrame", "background"))
        self.paths = [p.strip() for p in initial.split("|") if p.strip()]
        self.primary, self.on_apply = primary, on_apply
        self.result_queue = queue.Queue(maxsize=1)
        self.stop_probe = threading.Event()
        self.probe = None
        self.generation = 0
        self.poll_id = None
        self.draft = tk.StringVar(self)
        self.status = tk.StringVar(self, "主缓存优先；备用目录从上到下使用。移除只修改列表，不删除磁盘文件。")
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="主缓存：" + (primary or "由任务自动选择"), wraplength=800).grid(row=0, column=0, sticky="w")
        ttk.Label(body, text="点击“添加目录”可反复选择不同硬盘；也可粘贴路径后“加入列表”。").grid(row=1, column=0, sticky="w", pady=(4, 8))
        table = ttk.Frame(body)
        table.grid(row=2, column=0, sticky="nsew")
        self.tree = ttk.Treeview(table, columns=("order", "path", "status"), show="headings", selectmode="browse", height=8)
        for key, title, width in (("order", "优先级", 60), ("path", "备用缓存目录", 370), ("status", "磁盘快照（非容量预留）", 300)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=45, stretch=key != "order")
        scrollbar = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        entry_row = ttk.Frame(body)
        entry_row.grid(row=3, column=0, sticky="ew", pady=8)
        ttk.Entry(entry_row, textvariable=self.draft).pack(side="left", fill="x", expand=True)
        ttk.Button(entry_row, text="加入列表", command=self.add_typed).pack(side="left", padx=(8, 0))
        actions = ttk.Frame(body)
        actions.grid(row=4, column=0, sticky="ew")
        for label, callback in (("添加目录…", self.add_folder), ("移除", self.remove_selected),
                                ("上移", lambda: self.move_selected(-1)), ("下移", lambda: self.move_selected(1)),
                                ("检查磁盘", self.start_probe)):
            ttk.Button(actions, text=label, command=callback).pack(side="left", padx=(0, 6))
        ttk.Label(body, textvariable=self.status, wraplength=800).grid(row=5, column=0, sticky="w", pady=(8, 0))
        footer = ttk.Frame(self, padding=(12, 8))
        footer.pack(side="bottom", fill="x", before=body)
        ttk.Label(footer, text="应用到下次归档或续作；不改变正在运行的任务。").pack(side="left")
        ttk.Button(footer, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(footer, text="应用", command=self.apply, style="Accent.TButton").pack(side="right", padx=8)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _: self.destroy())
        self.refresh()
        self.grab_set()

    def refresh(self, selected: int | None = None):
        self.generation += 1
        self.tree.delete(*self.tree.get_children())
        for index, value in enumerate(self.paths):
            self.tree.insert("", "end", iid=str(index), values=(index + 1, value, "点击检查磁盘；容量以任务预检为准"))
        if selected is not None and self.paths:
            item = str(min(selected, len(self.paths) - 1))
            self.tree.selection_set(item)
            self.tree.see(item)

    def add_path(self, value: str):
        try:
            candidate = normalize_cache_paths([value])
            if not candidate:
                raise ImageArchiverError("请先输入一个缓存目录。")
            updated = normalize_cache_paths([*self.paths, *candidate])
        except (OSError, ValueError, ImageArchiverError) as exc:
            messagebox.showerror("缓存目录未添加", f"请使用明确盘符和英文缓存目录，例如 D:\\IAWork。\n{exc}", parent=self)
            return
        added = len(updated) > len(self.paths)
        self.paths = updated
        self.refresh(len(updated) - 1)
        self.status.set("目录已加入；可继续添加，最后点击应用。" if added else "此目录已在列表中，无需重复添加。")

    def add_folder(self):
        selected = filedialog.askdirectory(parent=self, title="添加一个备用缓存目录；可重复添加", mustexist=True)
        if selected:
            self.add_path(selected)

    def add_typed(self):
        self.add_path(self.draft.get())

    def remove_selected(self):
        selection = self.tree.selection()
        if selection:
            index = int(selection[0])
            self.paths.pop(index)
            self.refresh(index)
            self.status.set("已从待应用列表移除；磁盘上的目录和文件未改动。")

    def move_selected(self, delta: int):
        selection = self.tree.selection()
        if selection:
            index, target = int(selection[0]), int(selection[0]) + delta
            if 0 <= target < len(self.paths):
                self.paths[index], self.paths[target] = self.paths[target], self.paths[index]
                self.refresh(target)

    def start_probe(self):
        if self.probe is not None and self.probe.is_alive():
            self.status.set("磁盘检查仍在后台进行；可以继续编辑或直接应用。")
            return
        paths, primary, generation = list(self.paths), self.primary, self.generation
        result_queue, stop = self.result_queue, self.stop_probe
        while not result_queue.empty():
            result_queue.get_nowait()
        def read():
            values = cache_hints(paths, primary, stop)
            if not stop.is_set():
                result_queue.put((generation, values))
        self.probe = threading.Thread(target=read, name="cache-volume-snapshot", daemon=True)
        self.probe.start()
        self.status.set("正在后台读取磁盘快照，不创建文件；暂不可用的设备可稍后重新检查。")
        if self.poll_id is None:
            self.poll_id = self.after(100, self.poll_probe)

    def poll_probe(self):
        self.poll_id = None
        try:
            generation, values = self.result_queue.get_nowait()
        except queue.Empty:
            if self.probe is not None and self.probe.is_alive():
                self.poll_id = self.after(100, self.poll_probe)
            return
        if generation == self.generation:
            for index, value in enumerate(values):
                self.tree.set(str(index), "status", value)
            self.status.set("同卷目录共享容量，不能相加；此快照不替代任务开始前的空间预检。")
        else:
            self.status.set("列表已变更，旧磁盘快照已丢弃；可重新检查。")

    def apply(self):
        try:
            values = normalize_cache_paths(self.paths)
        except (OSError, ValueError, ImageArchiverError) as exc:
            messagebox.showerror("缓存列表未应用", str(exc), parent=self)
            return
        self.on_apply(" | ".join(values))
        self.destroy()

    def destroy(self):
        self.stop_probe.set()
        if self.poll_id is not None:
            self.after_cancel(self.poll_id)
            self.poll_id = None
        super().destroy()
