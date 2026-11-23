"""Durable, non-destructive acceptance driver for the sealed Windows release.

This is test instrumentation, not application code. Only the frozen executable
performs archive operations. Never deletes sources, deliveries or checkpoints.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import time
import traceback


GIB = 1024**3
ATTRIBUTE_MASK = 0x3127
EXPECTED_EXE = "7A3EC1C02DD4FA19E163403E8C21516D486DD44D81FA2189ADEF6D58B1F16746"


def now():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest().upper()


def live_process_stamp(pid):
    """PID reuse-safe identity, using read-only Win32 process queries."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # Process no longer exists.
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return None
        values = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(v) for v in values)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def metadata(path):
    stat = path.stat(follow_symlinks=False)
    if stat.st_file_attributes & 0x400:
        raise RuntimeError(f"Reparse points not accepted in acceptance fixture: {path}")
    return {"kind": "dir" if path.is_dir() else "file", "size": stat.st_size if path.is_file() else 0,
            "creation_ns": stat.st_birthtime_ns, "mtime_ns": stat.st_mtime_ns,
            "attributes": stat.st_file_attributes}


def inventory(root):
    result = {".": metadata(root)}
    def fail(exc):
        raise exc
    for current, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        for name in sorted(dirs + files):
            path = Path(current) / name
            result[path.relative_to(root).as_posix()] = metadata(path)
    return result


def tree_size(root):
    total = 0
    if root.exists():
        for current, _, files in os.walk(root):
            for name in files:
                try:
                    total += (Path(current) / name).stat().st_size
                except FileNotFoundError:  # Product can retire owned scratch during sampling.
                    pass
    return total


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD),
                *[(name, ctypes.c_ulonglong) for name in
                  ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "extended")]]


class SystemSampler:
    def __init__(self):
        self.previous = None
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
        self.kernel.GetSystemTimes.argtypes = [ctypes.POINTER(wintypes.FILETIME)] * 3

    def sample(self):
        memory = MemoryStatus()
        memory.length = ctypes.sizeof(memory)
        result = {}
        if self.kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
            result.update(system_ram_total=memory.total, system_ram_available=memory.available,
                          system_ram_used=memory.total-memory.available)
        values = [wintypes.FILETIME() for _ in range(3)]
        if self.kernel.GetSystemTimes(*(ctypes.byref(v) for v in values)):
            current = [(v.dwHighDateTime << 32) | v.dwLowDateTime for v in values]
            if self.previous:
                differences = [a-b for a, b in zip(current, self.previous)]
                total = differences[1] + differences[2]
                if total > 0:
                    result["system_cpu_percent"] = round(100*(1-differences[0]/total), 2)
            self.previous = current
        return result


class Acceptance:
    def __init__(self, args):
        self.args = args
        self.report = args.report.resolve()
        self.report.mkdir(parents=True, exist_ok=True)
        self.state_path = self.report / "acceptance.json"
        config = {key: str(getattr(args, key).resolve()) for key in ("exe", "source", "output", "cache", "restore")}
        if self.state_path.exists():
            if not args.resume:
                raise RuntimeError("Existing test state: pass --resume deliberately; no automatic replacement")
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if self.state["config"] != config:
                raise RuntimeError("Resume configuration differs")
            if self.state.get("status") == "completed":
                raise RuntimeError("Historical acceptance already completed. Report is unchanged; choose a new run to revalidate current files")
            for step in self.state["steps"].values():
                if step.get("pid") and step.get("status") == "running":
                    stamp = live_process_stamp(step["pid"])
                    if stamp is not None and stamp == step.get("process_creation_time", stamp):
                        raise RuntimeError("A previously launched application is still running. Do not launch a second acceptance driver")
            # A resumed test must revalidate the delivered archive and restoration,
            # not treat an old successful result as proof of current file state.
            for key in ("inspect", "verify_full", "independent_compare"):
                if key in self.state["steps"]:
                    self.state.setdefault("previous_attempts", []).append({"step": key, **self.state["steps"].pop(key)})
            if self.state.get("error"):
                self.state.setdefault("previous_errors", []).append({"recorded_at": self.state.get("updated"), "error": self.state.pop("error")})
        else:
            if args.output.exists() or args.restore.exists() or args.cache.exists():
                raise RuntimeError("A target/cache already exists; choose new test-specific paths")
            self.state = {"config": config, "started": now(), "status": "initializing", "steps": {},
                          "environment": {"os": platform.platform(), "logical_cpus": os.cpu_count()},
                          "sampling_note": "15-second snapshots are observed lower bounds, not absolute peaks. System CPU/RAM includes other applications. No temperature probing or third-party drivers."}
        self.state["driver_pid"] = os.getpid()
        self.state["driver_started"] = now()
        self.env = os.environ.copy()
        self.env["PATH"] = str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32")
        self.env["PYTHONHOME"] = str(self.report / "nonexistent-python-home")
        self.env["PYTHONPATH"] = str(self.report / "nonexistent-python-path")
        self.env.pop("IMAGE_ARCHIVER_TEST_FAIL_AFTER", None)
        for name in ("IMAGE_ARCHIVER_7Z", "IMAGE_ARCHIVER_PRECOMP", "IMAGE_ARCHIVER_SREP"):
            self.env.pop(name, None)
        self.state["application_system_python_disabled"] = True
        self.sampler = SystemSampler()
        self.seen_stages = {}
        self.last_progress = None
        self.flush()

    def flush(self):
        self.state["updated"] = now()
        save(self.state_path, self.state)

    def sample(self, phase):
        snapshot = {"at": now(), "phase": phase, **self.sampler.sample()}
        snapshot["cache_bytes"] = tree_size(self.args.cache)
        partials = list(self.args.output.parent.glob("." + self.args.output.name + ".partial-*"))
        snapshot["delivery_bytes"] = tree_size(self.args.output) + sum(tree_size(p) for p in partials)
        snapshot["free_bytes"] = {drive: shutil.disk_usage(drive).free
                                  for drive in sorted({self.args.cache.anchor, self.args.output.anchor, self.args.restore.anchor})}
        # Verification/restoration retire their journals immediately on exit.
        # Even a short-lived reader can block Windows unlink. Observe those
        # phases through their append-only stdout, never their live databases.
        pool = self.args.cache / "pack-cache"
        manifests = [*pool.glob("job-*/manifest.sqlite"), *pool.glob("session-*/job-*/manifest.sqlite")] if phase == "pack" else ()
        for manifest in manifests:
            try:
                with closing(sqlite3.connect(manifest.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
                    db.row_factory = sqlite3.Row
                    stages = [dict(row) for row in db.execute("SELECT * FROM stages")]
                    for stage in stages:
                        self.seen_stages[str(manifest) + ":" + stage["name"]] = {"journal": str(manifest), **stage}
                    running = [row["name"] for row in stages if row["status"] == "running"]
                    if running:
                        snapshot["running_stages"] = running
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='blocks'").fetchone():
                        snapshot["blocks"] = dict(db.execute("SELECT status,COUNT(*) FROM blocks GROUP BY status").fetchall())
            except sqlite3.Error:
                pass
        if phase in ("verify_full", "restore"):
            log_name = self.state.get("steps", {}).get(phase, {}).get("stdout")
            if log_name:
                try:
                    with Path(log_name).open("rb") as log:
                        log.seek(0, os.SEEK_END)
                        log.seek(max(0, log.tell() - 4096))
                        lines = log.read(4096).decode("utf-8", "replace").splitlines()
                    if lines:
                        snapshot["latest_tool_log"] = lines[-1][-500:]
                except FileNotFoundError:
                    pass
        with (self.report / "telemetry.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
        self.state["latest_sample"] = snapshot
        peaks = self.state.setdefault("observed", {})
        for key in ("cache_bytes", "delivery_bytes", "system_ram_used", "system_cpu_percent"):
            if key in snapshot:
                peaks[key + "_max"] = max(peaks.get(key + "_max", 0), snapshot[key])
        for key in ("system_ram_available",):
            if key in snapshot:
                peaks[key + "_min"] = min(peaks.get(key + "_min", snapshot[key]), snapshot[key])
        if self.seen_stages:
            save(self.report / "stage-snapshots.json", list(self.seen_stages.values()))
        self.flush()

    def run(self, name, command, *, machine=True):
        old = self.state["steps"].get(name)
        if old and old.get("status") == "passed":
            if name == "pack":
                archive = Path(old["result"]["archive"])
                if not archive.is_file() or digest(archive) != old["result"]["sha256"].upper():
                    raise RuntimeError("Previously completed delivery is missing or changed; cannot reuse its pack result")
            if name == "restore":
                expected = self.args.restore.resolve() / self.args.source.name
                restored = Path(old["result"]["restored_root"])
                if restored.resolve() != expected or not restored.is_dir():
                    raise RuntimeError("Previously restored target is missing or differs; cannot reuse its restore result")
                if metadata(restored)["kind"] != "dir":
                    raise RuntimeError("Unsafe previously restored target")
                # A completed product restore retires its ownership checkpoint.
                # Do not call restore again and attempt to replace that tree.
                # Always read back all files via compare() before new completion.
            return old["result"]
        suffix = len(list(self.report.glob(name + "-*.stdout.log"))) + 1
        out_path = self.report / f"{name}-{suffix}.stdout.log"
        err_path = self.report / f"{name}-{suffix}.stderr.log"
        argv = [str(self.args.exe.resolve()), *map(str, command), *( ["--json"] if machine else [])]
        entry = {"command": argv, "started": now(), "status": "running",
                 "stdout": str(out_path), "stderr": str(err_path)}
        if old:
            self.state.setdefault("previous_attempts", []).append({"step": name, **old})
        self.state["steps"][name] = entry
        self.state.update(status="running", current_step=name)
        self.flush()
        started = time.monotonic()
        with out_path.open("wb") as stdout, err_path.open("wb") as stderr:
            proc = subprocess.Popen(argv, cwd=self.report, env=self.env, stdin=subprocess.DEVNULL,
                                    stdout=stdout, stderr=stderr, shell=False, creationflags=subprocess.CREATE_NO_WINDOW)
            entry["pid"] = proc.pid
            entry["process_creation_time"] = live_process_stamp(proc.pid)
            self.flush()
            while True:
                try:
                    self.sample(name)
                except Exception as exc:
                    # Observability must not abandon an active archive operation.
                    entry["telemetry_error_count"] = entry.get("telemetry_error_count", 0) + 1
                    entry["last_telemetry_error"] = repr(exc)
                    print(f"Telemetry warning during {name}: {exc!r}", flush=True)
                try:
                    proc.wait(timeout=15)
                    break
                except subprocess.TimeoutExpired:
                    pass
            entry.update(exit_code=proc.returncode, finished=now(), elapsed_seconds=round(time.monotonic()-started, 3))
        try:
            self.sample(name)
        except Exception as exc:
            entry["last_telemetry_error"] = repr(exc)
        if proc.returncode:
            entry["status"] = "failed"
            self.flush()
            raise RuntimeError(f"{name}: frozen executable returned {proc.returncode}; see {err_path}")
        raw = out_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        if machine:
            result = json.loads(text)
        else:
            starts = [m.start() for m in re.finditer(r"(?m)^\{", text)]
            if not starts:
                raise RuntimeError(f"Missing final structured result in {out_path}")
            result = json.loads(text[starts[-1]:])
        entry.update(status="passed", result=result)
        self.flush()
        return result

    def compare(self):
        self.state.update(current_step="independent_compare", status="running")
        started = time.monotonic()
        baseline = json.loads((self.report / "source-before.json").read_text(encoding="utf-8"))
        restored = self.args.restore / self.args.source.name
        source_now, actual = inventory(self.args.source), inventory(restored)
        errors, metadata_errors = [], []
        for label, rows in (("source", source_now), ("restored", actual)):
            if set(rows) != set(baseline):
                errors.append({"tree": label, "missing": sorted(set(baseline)-set(rows)), "extra": sorted(set(rows)-set(baseline))})
        with closing(sqlite3.connect((self.args.output / "manifest.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            manifest = {r["path"]: dict(r) for r in db.execute("SELECT * FROM entries")}
        if set(manifest) != set(baseline):
            errors.append({"manifest_path_set_mismatch": True})
        count, total = 0, 0
        last_sample = 0
        with (self.report / "independent-file-checks.jsonl").open("w", encoding="utf-8") as evidence:
            for name, before in sorted(baseline.items()):
                if name not in actual or name not in source_now or name not in manifest:
                    continue
                if before["kind"] == "file":
                    expected = manifest[name]["sha256"].upper()
                    source_digest = digest(self.args.source / name)
                    restored_digest = digest(restored / name)
                    ok = source_digest == restored_digest == expected and before["size"] == actual[name]["size"] == manifest[name]["size"]
                    evidence.write(json.dumps({"path": name, "bytes": before["size"], "manifest_sha256": expected,
                                               "source_sha256": source_digest, "restored_sha256": restored_digest, "passed": ok}, ensure_ascii=False) + "\n")
                    if not ok:
                        errors.append({"file_content_mismatch": name})
                    count += 1
                    total += before["size"]
                for key in ("kind", "size", "creation_ns", "mtime_ns", "attributes"):
                    a, b, c = before[key], source_now[name][key], actual[name][key]
                    if key == "attributes":
                        a, b, c = a & ATTRIBUTE_MASK, b & ATTRIBUTE_MASK, c & ATTRIBUTE_MASK
                    if a != b or a != c:
                        metadata_errors.append({"path": name, "field": key, "before": a, "source_after": b, "restored": c})
                if time.monotonic() - last_sample > 15:
                    self.state["comparison_progress"] = {"files": count, "bytes": total}
                    self.sample("independent_compare")
                    evidence.flush()
                    last_sample = time.monotonic()
            evidence.flush()
            os.fsync(evidence.fileno())
        result = {"files": count, "bytes": total, "directories_including_root": sum(r["kind"] == "dir" for r in baseline.values()),
                  "content_errors": errors, "metadata_errors": metadata_errors, "supported_attribute_mask": hex(ATTRIBUTE_MASK),
                  "elapsed_seconds": round(time.monotonic()-started, 3),
                  "status": "passed" if not errors and not metadata_errors else "failed"}
        self.state["steps"]["independent_compare"] = result
        self.flush()
        if result["status"] != "passed":
            raise RuntimeError("Independent read-back mismatch; see acceptance.json. All artifacts preserved.")

    def report_md(self):
        s = self.state
        complete = s["status"] == "completed"
        lines = ["# ImageArchiver 1.4.1 真实数据验收报告", "",
                 f"状态：{'完整流程通过' if complete else s['status']}。更新于 {s.get('updated', now())}（UTC）。", "",
                 "本报告仅根据已落盘实测证据生成；未完成步骤不计为通过。原文件未被此测试脚本删除、移动或写入。读取可能由操作系统更新最后访问时间。", "",
                 "## 数据和路径", ""]
        for key, value in s["config"].items():
            lines.append(f"- {key}: `{value}`")
        summary = s.get("source_summary", {})
        lines += ["", f"源文件：{summary.get('files', '待统计')}；逻辑大小：{summary.get('bytes', '待统计')} 字节；扩展名分布：{json.dumps(summary.get('extensions', {}), ensure_ascii=False)}。", "",
                  f"被测 EXE SHA-256：`{s.get('exe_sha256', '待核对')}`。应用调用已隔离系统 Python 搜索路径；采集脚本的开发环境不属于应用运行依赖。", "",
                  "## 实测步骤", "", "| 步骤 | 状态 | 耗时（秒） | 退出码 |", "|---|---|---:|---:|"]
        for name, step in s["steps"].items():
            lines.append(f"| {name} | {step.get('status')} | {step.get('elapsed_seconds', '运行中')} | {step.get('exit_code', '不适用')} |")
        size = s.get("delivery_bytes")
        if size is not None:
            raw = summary["bytes"]
            lines += ["", f"完整交付目录：{size:,} 字节（{size/GIB:.3f} GiB）；归档/原始逻辑大小 = {100*size/raw:.3f}%；节省 {100*(1-size/raw):.3f}%。统计包含 manifest、目录说明和所有分块，不只统计载荷。"]
        lines += ["", "## 观测与边界", "", f"15 秒采样观测值：`{json.dumps(s.get('observed', {}), ensure_ascii=False)}`。", "",
                  "- 缓存值为文件逻辑长度之和的采样峰值，不是绝对瞬时峰值、NTFS实际分配空间或硬配额；磁盘剩余空间和系统 CPU/RAM 还受其他进程影响。",
                  "- 本次基线采用 512 MiB 分块、7 线程、8192 MiB 内存策略、128 MiB 字典、压缩级别 7；相似排序关闭，Precomp intense 关闭。以 manifest 内实际参数为最终依据。",
                  "- 所有分块由打包程序执行逆链验证；另执行 verify --full、真实完整恢复及独立三方 SHA-256 比对。仅上述步骤完成后才能宣布数据验收通过。",
                  "- 基础元数据验收包含相对路径、目录、创建时间、修改时间和支持的文件属性；底层 NTFS 时间精度是 100 ns。未请求 ADS/DACL 归档，不将其列为本次大数据通过项。",
                  "- 此数据集没有子目录或空子目录，不以根目录替代空目录测试；空目录及 ADS/ACL 的既有小样本验收见最终发布报告。",
                  "- 本次没有人为耗尽磁盘、拔盘或断电；正常执行不能证明这些故障均已通过。已有受控故障注入和备用缓存管理测试必须单独引用，不能混称大数据故障恢复验收。",
                  "- 备用缓存仅用于 pack；verify/restore 当前仅支持一个缓存目录。本次 E: 容量充足，未主动添加其他磁盘写入或制造故障切换。",
                  "- 不与旧 1.4 日志直接断言速度提升：旧链路、分块和完整流程范围不同，且旧缓存已由用户清理。",
                  "- 整个 .iar 文件夹必须一起保留；无纠错冗余。完整通过后仍应保留源数据及独立备份。", "",
                  "## 原始证据", "", "acceptance.json：命令、退出码、时间和最终结果；telemetry.jsonl：资源采样；各步骤 stdout/stderr：原始工具日志；source-before.json：任务前路径/元数据；independent-file-checks.jsonl：逐文件 SHA-256；stage-snapshots.json：运行时阶段快照（仅采到的记录，不保证短阶段无遗漏）。"]
        if "error" in s:
            lines += ["", "## 未通过原因", "", "```text", s["error"], "```"]
        temp = self.report / "TEST_REPORT.md.tmp"
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.report / "TEST_REPORT.md")

    def execute(self):
        try:
            actual_hash = digest(self.args.exe)
            if actual_hash != EXPECTED_EXE:
                raise RuntimeError("Executable differs from the sealed 1.4.1 release")
            self.state["exe_sha256"] = actual_hash
            before_path = self.report / "source-before.json"
            before = json.loads(before_path.read_text(encoding="utf-8")) if before_path.exists() else inventory(self.args.source)
            if not before_path.exists():
                save(before_path, before)
            sizes = [r["size"] for r in before.values() if r["kind"] == "file"]
            self.state["source_summary"] = {"files": len(sizes), "bytes": sum(sizes),
                "directories_including_root": sum(r["kind"] == "dir" for r in before.values()),
                "extensions": dict(Counter(Path(p).suffix.lower() for p, r in before.items() if r["kind"] == "file"))}
            pack_cache = self.args.cache / "pack-cache"
            options = ["--work-dir", pack_cache, "--preset", "custom", "--cpu-threads", "7", "--memory-budget-mb", "8192",
                       "--dictionary-mb", "128", "--compression-level", "7", "--no-precomp-intense", "--srep-accelerator", "2",
                       "--chunk-size", "512m", "--volume-size", "4g", "--ntfs-metadata", "none"]
            plan = self.run("plan", ["pack", self.args.source, self.args.output, *options, "--plan"])
            restore_free = shutil.disk_usage(self.args.restore.anchor).free
            combined = sum(sizes) + plan["scratch_peak_policy_bytes"] + 2*GIB
            # These deliberately fixed test paths place cache and restored copies
            # on E:, with the archive on a distinct Z: volume, verified beforehand.
            if self.args.cache.anchor != self.args.restore.anchor or self.args.output.anchor == self.args.cache.anchor:
                raise RuntimeError("This test driver requires distinct delivery/cache volumes and shared restore/cache drive; audit a changed topology first")
            if not plan["can_start"] or restore_free < combined:
                raise RuntimeError("Combined archive + full restore lifecycle space preflight did not pass")
            self.state["restore_lifecycle_preflight"] = {"required_bytes": combined, "free_bytes": restore_free,
                                                        "includes": "full restored copy + block scratch policy + 2 GiB reserve"}
            self.report_md()
            previous = self.state["steps"].get("pack")
            jobs = [*pack_cache.glob("job-*/block-job.json"), *pack_cache.glob("session-*/job-*/block-job.json")]
            if previous and previous.get("status") != "passed" and jobs:
                if len(jobs) != 1:
                    raise RuntimeError("Ambiguous pack checkpoints; manual review required")
                command = ["pack", "--resume-job", jobs[0].parent]
            else:
                command = ["pack", self.args.source, self.args.output, *options]
            packed = self.run("pack", command)
            if not packed.get("full_verify") or packed.get("blocks", 0) < 1:
                raise RuntimeError("Pack returned no full-verified block delivery")
            self.state["delivery_bytes"] = tree_size(self.args.output)
            self.report_md()
            archive = Path(packed["archive"])
            self.run("inspect", ["inspect", archive, "--work-dir", self.args.cache / "inspect-cache"])
            verified = self.run("verify_full", ["verify", archive, "--full", "--memory-budget-mb", "8192", "--work-dir", self.args.cache / "verify-cache"], machine=False)
            if verified.get("full_test") != "passed":
                raise RuntimeError("Full verify result is not passed")
            self.report_md()
            restored = self.run("restore", ["restore", archive, self.args.restore, "--memory-budget-mb", "8192", "--work-dir", self.args.cache / "restore-cache"], machine=False)
            if restored.get("metadata_warnings"):
                raise RuntimeError("Restoration reported metadata warnings; manual review required")
            self.report_md()
            self.compare()
            self.state.update(status="completed", finished=now())
            self.state.pop("error", None)
            self.flush()
        except BaseException:
            self.state.update(status="failed", error=traceback.format_exc())
            self.flush()
            raise
        finally:
            self.report_md()


def main():
    parser = argparse.ArgumentParser()
    for name in ("exe", "source", "output", "cache", "restore", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    # Windows share-mode lock survives reconnects and prevents a second driver.
    args.report.mkdir(parents=True, exist_ok=True)
    import msvcrt
    with (args.report / "driver.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            Acceptance(args).execute()
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


if __name__ == "__main__":
    main()
