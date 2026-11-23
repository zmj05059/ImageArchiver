from __future__ import annotations

import ctypes
import csv
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .coretemp_plugin import CoreTempReader, PROVIDER as CORETEMP_PROVIDER, empty_coretemp, start_coretemp
from .tools import resource_root
from .util import sha256_file


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _filetime_value(value: wintypes.FILETIME) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


class _ProbeClient:
    """One low-priority helper, request-driven; stalled native calls are killable."""

    def __init__(self, executable: Path) -> None:
        self.executable = executable
        self.process: subprocess.Popen[str] | None = None
        self.responses: queue.Queue[str | None] = queue.Queue(maxsize=2)
        self.closed = threading.Event()
        self._lifecycle_lock = threading.Lock()

    def _read(self, process: subprocess.Popen[str], responses: queue.Queue[str | None]) -> None:
        try:
            assert process.stdout is not None
            while True:
                line = process.stdout.readline(1_048_577)
                if not line or len(line) > 1_048_576:
                    break
                try:
                    responses.put_nowait(line)
                except queue.Full:
                    break
        except (OSError, ValueError):
            pass
        finally:
            try:
                responses.put_nowait(None)
            except queue.Full:
                pass

    def request(self, timeout: float = 12.0) -> dict[str, Any]:
        with self._lifecycle_lock:
            if self.closed.is_set():
                raise OSError("Hardware monitor closed")
            if self.process is None:
                self.responses = queue.Queue(maxsize=2)
                self.process = subprocess.Popen(
                    [str(self.executable), "--serve", "--parent", str(os.getpid())],
                    cwd=self.executable.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
                )
                threading.Thread(target=self._read, args=(self.process, self.responses), daemon=True, name="sensor-response").start()
            process = self.process
        assert process.stdin is not None
        try:
            process.stdin.write("sample\n")
            process.stdin.flush()
        except ValueError as exc:
            raise OSError("Hardware monitor closed") from exc
        deadline = time.monotonic() + timeout
        while not self.closed.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise TimeoutError("Sensor probe timed out")
            try:
                line = self.responses.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                raise OSError("Sensor probe exited before responding")
            data = json.loads(line)
            if not isinstance(data, dict) or data.get("protocol") != 1:
                raise ValueError("Unsupported sensor probe protocol")
            return data
        raise OSError("Hardware monitor closed")

    def close(self) -> None:
        self.closed.set()
        with self._lifecycle_lock:
            process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                if process.stdin is not None:
                    try:
                        process.stdin.write("quit\n")
                        process.stdin.flush()
                    except (OSError, ValueError):
                        pass
                try:
                    process.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass


class HardwareSampler:
    """Native CPU/memory plus bounded, infrequent, best-effort sensor reads.

    Call sample from one monitoring thread; close may be called from another.
    set_active(True) reduces sensor polling while archive work is running.
    set_enabled(False) stops native polling and releases all helper processes.
    """

    def __init__(self, *, enabled: bool = True, enable_lhm: bool = False) -> None:
        self._last_times: tuple[int, int, int] | None = None
        self._last_sensor_sample = 0.0
        self._sensor_cache: dict[str, Any] = {}
        self._coretemp = CoreTempReader()
        self._coretemp_cache: dict[str, Any] = {}
        self._last_coretemp_sample = 0.0
        self._enable_lhm = bool(enable_lhm)
        self._active = False
        self._enabled = bool(enabled)
        self._generation = 0
        self._state_lock = threading.Lock()
        self._closed = threading.Event()
        self._retry_after = 0.0
        self._probe_error = ""
        self._probe_client: _ProbeClient | None = None
        self._fallback_process: subprocess.Popen[bytes] | None = None
        self._process_lock = threading.Lock()
        self._probe_diagnostics: list[str] = []
        self._provider_status: list[dict[str, Any]] = []
        self._nvidia_smi = shutil.which("nvidia-smi.exe") or shutil.which("nvidia-smi")
        self._probe = resource_root() / "tools" / "hardware" / "HardwareProbe.exe"
        self._probe_integrity = self._verify_probe_integrity() if self._enable_lhm else "LibreHardwareMonitor 已禁用"

    def set_active(self, active: bool) -> None:
        self._active = bool(active)

    def start_coretemp(self) -> dict[str, Any]:
        """Explicit GUI action, suitable for a worker thread, not Tk's thread."""
        return start_coretemp()

    @property
    def enabled(self) -> bool:
        return self._enabled and not self._closed.is_set()

    def set_enabled(self, enabled: bool) -> None:
        """Safe from the GUI thread; stopping an in-flight helper is bounded."""
        with self._state_lock:
            enabled = bool(enabled) and not self._closed.is_set()
            if enabled == self._enabled:
                return
            self._enabled = enabled
            self._generation += 1
            self._last_times = None
            self._last_sensor_sample = 0.0
            self._sensor_cache = {}
            self._coretemp_cache = {}
            self._last_coretemp_sample = 0.0
            self._coretemp.reset()
            self._retry_after = 0.0
            self._provider_status = []
            client, self._probe_client = self._probe_client, None
        if client is not None:
            client.close()
        if not enabled:
            self._stop_fallback()

    def _stop_fallback(self) -> None:
        with self._process_lock:
            process = self._fallback_process
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass

    def close(self) -> None:
        self._closed.set()
        self.set_enabled(False)
        self._stop_fallback()

    def _inactive_sample(self) -> dict[str, Any]:
        stopped = self._closed.is_set()
        return {"cpu_percent": None, "memory_total": None, "memory_available": None,
                "memory_used": None, "memory_percent": None, "sampled_ns": time.time_ns(),
                **self._empty_sensors("硬件监控已停止" if stopped else "硬件监控已关闭（不采样）"),
                "sensor_status": "unavailable" if stopped else "disabled", "monitoring_enabled": False,
                "sensor_age_seconds": None, "sensor_sampled_ns": None, "sensor_poll_seconds": None,
                "sensor_busy_mode": self._active}

    def sample(self, *, sensor_interval: float = 10.0) -> dict[str, Any]:
        if not self.enabled:
            return self._inactive_sample()
        generation = self._generation
        now = time.monotonic()
        interval = max(30.0 if self._active else 10.0, min(float(sensor_interval), 300.0))
        result = {
            "cpu_percent": self._cpu_percent(),
            **self._memory(),
            "sampled_ns": time.time_ns(),
            "monitoring_enabled": True,
        }
        if now - self._last_sensor_sample >= interval or not self._sensor_cache:
            sensors = self._sample_sensors()
            if generation != self._generation or not self.enabled:
                return self._inactive_sample()
            self._sensor_cache = sensors
            self._last_sensor_sample = time.monotonic()
            self._sensor_cache["sensor_sampled_ns"] = time.time_ns()
        result.update(self._sensor_cache)
        # Read only the bounded latest callback file; never launch during polling.
        now = time.monotonic()
        if now - self._last_coretemp_sample >= 2.0 or not self._coretemp_cache:
            coretemp = self._coretemp.sample()
            if generation != self._generation or not self.enabled:
                return self._inactive_sample()
            self._coretemp_cache = coretemp
            self._last_coretemp_sample = now
        result.update(self._coretemp_cache)
        result["coretemp_poll_seconds"] = 2.0
        result["coretemp_read_age_seconds"] = round(max(0.0, now - self._last_coretemp_sample), 1)
        result["sensor_provider_status"] = list(result.get("sensor_provider_status", [])) + [{
            "provider": CORETEMP_PROVIDER, "status": result.get("coretemp_status", "unavailable"),
            "read_only": True, "acquisition_time_available": False,
            "callback_time_available": result.get("coretemp_callback_age_seconds") is not None,
        }]
        result["sensor_diagnostics"] = list(result.get("sensor_diagnostics", [])) + [result["coretemp_message"]]
        if result.get("coretemp_temperature_c") is not None:
            result["cpu_temperature_c"] = result["coretemp_temperature_c"]
            result["cpu_temperature_source"] = CORETEMP_PROVIDER + " / hottest reported core"
            old = str(result.get("sensor_provider", ""))
            result["sensor_provider"] = CORETEMP_PROVIDER + (" / " + old if old else "")
            result["sensor_limited"] = not bool(result.get("disk_temperatures"))
            result["sensor_status"] = "limited" if result["sensor_limited"] else "available"
        # VID has its own field and is never assigned to cpu_voltage_v.
        if generation != self._generation or not self.enabled:
            return self._inactive_sample()
        result["sensor_age_seconds"] = round(max(0.0, time.monotonic() - self._last_sensor_sample), 1)
        result["sensor_poll_seconds"] = interval
        result["sensor_busy_mode"] = self._active
        return result

    @staticmethod
    def _empty_sensors(reason: str) -> dict[str, Any]:
        return {"cpu_temperature_c": None, "cpu_voltage_v": None, "gpu_temperature_c": None,
                "gpus": [], "disk_temperatures": [], "sensor_provider": reason,
                "sensor_limited": True, "sensor_status": "unavailable", "sensor_diagnostics": [],
                "sensor_provider_status": [], "sensor_freshness": "unavailable",
                **empty_coretemp("unavailable", reason), "coretemp_poll_seconds": None,
                "coretemp_read_age_seconds": None}

    def _cpu_percent(self) -> float | None:
        if os.name != "nt":
            return None
        idle = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        current = (_filetime_value(idle), _filetime_value(kernel), _filetime_value(user))
        previous = self._last_times
        self._last_times = current
        if previous is None:
            return 0.0
        idle_delta = current[0] - previous[0]
        total_delta = (current[1] - previous[1]) + (current[2] - previous[2])
        if total_delta <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0)), 1)

    def _memory(self) -> dict[str, int | float | None]:
        if os.name != "nt":
            return {"memory_total": None, "memory_available": None, "memory_used": None, "memory_percent": None}
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {"memory_total": None, "memory_available": None, "memory_used": None, "memory_percent": None}
        used = status.ullTotalPhys - status.ullAvailPhys
        return {
            "memory_total": int(status.ullTotalPhys),
            "memory_available": int(status.ullAvailPhys),
            "memory_used": int(used),
            "memory_percent": round(float(status.dwMemoryLoad), 1),
        }

    def _sample_sensors(self) -> dict[str, Any]:
        records, probe_status = self._probe_lhm()
        # Reject obsolete records even if an independently supplied helper is old.
        records = [row for row in records if isinstance(row, dict)
                   and "aida64" not in str(row.get("Provider", "")).casefold()]
        cpu_temps: list[tuple[float, str]] = []
        cpu_voltages: list[tuple[float, str]] = []
        gpu_temps: list[tuple[float, str]] = []
        disks: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            hardware_type = str(record.get("HardwareType", "")).casefold()
            sensor_type = str(record.get("SensorType", "")).casefold()
            value = record.get("Value")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            source = str(record.get("Provider") or probe_status)
            sensor_name = str(record.get("Sensor", ""))
            # Distance-to-TjMax is a thermal margin, not a temperature reading.
            if sensor_type == "temperature" and (not -20 <= value <= 150 or "distance" in sensor_name.casefold()):
                continue
            if hardware_type.startswith("cpu") and sensor_type == "temperature":
                cpu_temps.append((float(value), source + " / " + sensor_name))
            elif hardware_type.startswith("cpu") and sensor_type == "voltage" and 0.05 <= float(value) <= 5.0 and not re.search(r"\bvid\b", sensor_name, re.IGNORECASE):
                cpu_voltages.append((float(value), source + " / " + sensor_name))
            elif hardware_type.startswith("gpu") and sensor_type == "temperature":
                gpu_temps.append((float(value), source + " / " + sensor_name))
            elif hardware_type in {"storage", "hdd"} and sensor_type == "temperature":
                disks.append({"name": record.get("Hardware", "Disk"), "temperature_c": round(float(value), 1), "provider": source})

        # The bundled backend already uses GPU APIs: avoid a duplicate nvidia-smi process.
        nvidia = [] if gpu_temps else self._probe_nvidia()
        if nvidia:
            gpu_temps = [(item["temperature_c"], "NVIDIA SMI") for item in nvidia if item.get("temperature_c") is not None]
        sources = {str(record.get("Provider") or probe_status) for record in records if isinstance(record, dict)}
        if nvidia:
            sources.add("NVIDIA SMI")
        limited = not bool(cpu_temps and disks)
        return {
            "cpu_temperature_c": round(max(cpu_temps)[0], 1) if cpu_temps else None,
            "cpu_temperature_source": max(cpu_temps)[1] if cpu_temps else None,
            "cpu_voltage_v": round(max(cpu_voltages)[0], 3) if cpu_voltages else None,
            "cpu_voltage_source": max(cpu_voltages)[1] if cpu_voltages else None,
            "gpu_temperature_c": round(max(gpu_temps)[0], 1) if gpu_temps else None,
            "gpu_temperature_source": max(gpu_temps)[1] if gpu_temps else None,
            "gpus": nvidia,
            "disk_temperatures": disks,
            "sensor_provider": " / ".join(sorted(sources)) if sources else probe_status,
            "sensor_limited": limited,
            "sensor_status": "unavailable" if not (cpu_temps or cpu_voltages or gpu_temps or disks) else "limited" if limited else "available",
            "sensor_diagnostics": list(self._probe_diagnostics),
            "sensor_provider_status": list(self._provider_status),
            # Provider interfaces do not uniformly expose hardware acquisition timestamps.
            # sensor_sampled_ns / sensor_age_seconds describe our read, not proof of freshness.
            "sensor_freshness": "read_time_only",
        }

    def _probe_lhm(self) -> tuple[list[dict[str, Any]], str]:
        self._provider_status = []
        if not self._enable_lhm:
            self._provider_status = [{"provider": "LibreHardwareMonitor", "status": "disabled"}]
            return [], "LibreHardwareMonitor 已禁用；CPU 读数由内置 Core Temp 插件提供"
        if not self.enabled:
            return [], "硬件监控已关闭"
        if not self._probe.is_file():
            return [], "LibreHardwareMonitor backend not bundled"
        if self._probe_integrity is not None:
            return [], self._probe_integrity
        if time.monotonic() < self._retry_after:
            return [], self._probe_error
        client = None
        try:
            with self._state_lock:
                if not self.enabled:
                    return [], "硬件监控已关闭"
                if self._probe_client is None:
                    self._probe_client = _ProbeClient(self._probe)
                client = self._probe_client
            data = client.request()
            if not data.get("ok") or not isinstance(data.get("sensors"), list):
                raise ValueError(str(data.get("error") or "Invalid sensor data"))
            self._probe_diagnostics = [str(value) for value in data.get("diagnostics", [])][:20]
            statuses = data.get("provider_status", [])
            self._provider_status = [value for value in statuses[:20] if isinstance(value, dict)] if isinstance(statuses, list) else []
            return data["sensors"], "传感器未提供可用读数"
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            if client is not None:
                client.close()
            with self._state_lock:
                if self._probe_client is client:
                    self._probe_client = None
            if not self.enabled:
                return [], "硬件监控已关闭"
            self._retry_after = time.monotonic() + 60.0
            self._probe_error = f"传感器读取失败（60 秒后重试）：{exc}"
            self._probe_diagnostics = [self._probe_error]
            return [], self._probe_error

    def _verify_probe_integrity(self) -> str | None:
        root = self._probe.parent
        lock = root / "hardware.lock.json"
        if not lock.is_file():
            return "LibreHardwareMonitor integrity lock missing"
        try:
            data = json.loads(lock.read_text(encoding="utf-8"))
            entries = data.get("files")
            required = {"HardwareProbe.exe", "LibreHardwareMonitorLib.dll"} | {p.name for p in root.glob("*.dll")}
            if not isinstance(entries, dict) or not required.issubset(entries):
                return "LibreHardwareMonitor integrity lock incomplete"
            for name, expected in entries.items():
                if Path(name).name != name or not re.fullmatch(r"[A-Fa-f0-9]{64}", str(expected)):
                    return "LibreHardwareMonitor integrity lock invalid"
                path = root / name
                if not path.is_file() or sha256_file(path) != str(expected).upper():
                    return f"LibreHardwareMonitor integrity mismatch: {name}"
        except (OSError, ValueError, TypeError, AttributeError):
            return "LibreHardwareMonitor integrity lock unreadable"
        return None

    def _probe_nvidia(self) -> list[dict[str, Any]]:
        if not self._nvidia_smi or not self.enabled:
            return []
        try:
            with self._process_lock:
                if not self.enabled:
                    return []
                process = subprocess.Popen(
                    [
                        self._nvidia_smi,
                        "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total",
                        "--format=csv,noheader,nounits",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
                )
                self._fallback_process = process
            try:
                output, _ = process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=1)
                return []
            finally:
                with self._process_lock:
                    self._fallback_process = None
            if process.returncode != 0 or not self.enabled:
                return []
        except (OSError, subprocess.SubprocessError):
            return []
        values: list[dict[str, Any]] = []
        for parts in csv.reader(output.decode("utf-8", errors="replace").splitlines()):
            parts = [part.strip() for part in parts]
            if len(parts) != 5:
                continue
            try:
                temperature = float(parts[1])
                if not math.isfinite(temperature) or not -20 <= temperature <= 150:
                    continue
                def optional_number(text: str) -> float | None:
                    try:
                        value = float(text)
                        return value if math.isfinite(value) and value >= 0 else None
                    except ValueError:
                        return None
                values.append(
                    {
                        "name": parts[0],
                        "temperature_c": temperature,
                        "utilization_percent": optional_number(parts[2]),
                        "memory_used_mb": optional_number(parts[3]),
                        "memory_total_mb": optional_number(parts[4]),
                        "provider": "NVIDIA SMI",
                    }
                )
            except ValueError:
                continue
        return values
