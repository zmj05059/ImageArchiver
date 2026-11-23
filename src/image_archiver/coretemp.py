"""Read the documented Core Temp shared-memory protocol, without shipping its SDK.

Protocol reference: https://www.alcpu.com/CoreTemp/developers.html
No driver, DLL, process or mapping is created by sampling. The provider does not
publish an acquisition timestamp; read time is never presented as sensor age.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any


class _SharedData(ctypes.LittleEndianStructure):
    _pack_ = 4
    _fields_ = [
        ("load", ctypes.c_uint32 * 256), ("tjmax", ctypes.c_uint32 * 128),
        ("cores", ctypes.c_uint32), ("cpus", ctypes.c_uint32),
        ("temperature", ctypes.c_float * 256), ("vid", ctypes.c_float),
        ("speed", ctypes.c_float), ("bus_speed", ctypes.c_float),
        ("multiplier", ctypes.c_float), ("name", ctypes.c_char * 100),
        ("fahrenheit", ctypes.c_uint8), ("delta", ctypes.c_uint8),
    ]


class _SharedDataEx(ctypes.LittleEndianStructure):
    _pack_ = 4
    # In v1 the final two bytes are padding; in v2 they are feature flags.
    _fields_ = _SharedData._fields_ + [
        ("tdp_supported", ctypes.c_uint8), ("power_supported", ctypes.c_uint8),
        ("version", ctypes.c_uint32), ("tdp", ctypes.c_uint32 * 128),
        ("power", ctypes.c_float * 128), ("multipliers", ctypes.c_float * 256),
    ]


LEGACY_SIZE = ctypes.sizeof(_SharedData)
EXTENDED_SIZE = ctypes.sizeof(_SharedDataEx)
PROVIDER = "Core Temp shared memory"


def _number(value: float, low: float, high: float) -> float | None:
    return round(float(value), 4) if math.isfinite(value) and low <= value <= high else None


def empty_coretemp(status: str, message: str) -> dict[str, Any]:
    return {"coretemp_status": status, "coretemp_message": message,
            "coretemp_freshness": "unavailable", "coretemp_read_ns": None,
            "coretemp_unchanged_seconds": None, "cpu_core_temperatures_c": [],
            "coretemp_temperature_c": None, "cpu_vid_v": None,
            "cpu_power_w": None, "cpu_package_power_w": [],
            "cpu_frequency_mhz": None, "cpu_bus_frequency_mhz": None,
            "cpu_multiplier": None, "cpu_tdp_w": [], "coretemp_cpu_name": None,
            "coretemp_struct_version": None, "coretemp_core_count": None,
            "coretemp_cpu_count": None}


def parse_shared_data(raw: bytes, *, extended: bool) -> dict[str, Any]:
    """Pure bounded decoder. Unsupported/partial packets never produce zeros."""
    required = EXTENDED_SIZE if extended else LEGACY_SIZE
    if len(raw) != required:
        raise ValueError(f"Core Temp data size {len(raw)}; expected {required}")
    data = (_SharedDataEx if extended else _SharedData).from_buffer_copy(raw)
    version = int(data.version) if extended else 1
    if extended and version != 2:
        # Future layouts are documented as extensible, but need explicit testing.
        raise ValueError(f"Unsupported Core Temp structure version: {version}")
    cpus, cores = int(data.cpus), int(data.cores)
    if not 1 <= cpus <= 128 or not 1 <= cores <= 256 or cpus * cores > 256:
        raise ValueError("Invalid Core Temp CPU/core count")
    flags = [data.fahrenheit, data.delta]
    if extended:
        flags += [data.tdp_supported, data.power_supported]
    if any(flag not in (0, 1) for flag in flags):
        raise ValueError("Invalid Core Temp boolean flags")
    result = empty_coretemp("available", "已连接；VID 是请求电压，不是实测供电电压")
    temperatures: list[float | None] = []
    for index in range(cpus * cores):
        temperature = float(data.temperature[index])
        if data.delta:
            limit = float(data.tjmax[index // cores])
            # SDK displays both TjMax and temperatures in the selected unit.
            limit_c = (limit - 32) * 5 / 9 if data.fahrenheit else limit
            if not math.isfinite(temperature) or temperature < 0 or not 40 <= limit_c <= 150:
                temperatures.append(None)
                continue
            temperature = limit - temperature
        if data.fahrenheit:
            temperature = (temperature - 32) * 5 / 9
        temperatures.append(_number(temperature, -20, 150))
    usable = [value for value in temperatures if value is not None]
    power = []
    tdp = []
    if extended:
        if data.power_supported:
            power = [_number(float(data.power[i]), 0, 10000) for i in range(cpus)]
        if data.tdp_supported:
            tdp = [_number(float(data.tdp[i]), 1, 10000) for i in range(cpus)]
    result.update({
        "coretemp_temperature_c": max(usable) if usable else None,
        "cpu_core_temperatures_c": temperatures,
        "cpu_vid_v": _number(float(data.vid), 0.05, 5),
        "cpu_frequency_mhz": _number(float(data.speed), 1, 20000),
        "cpu_bus_frequency_mhz": _number(float(data.bus_speed), 1, 2000),
        "cpu_multiplier": _number(float(data.multiplier), 0.1, 1000),
        "cpu_package_power_w": power,
        "cpu_power_w": round(sum(power), 4) if power and all(v is not None for v in power) else None,
        "cpu_tdp_w": tdp,
        "coretemp_cpu_name": bytes(data.name).split(b"\0", 1)[0].decode("ascii", errors="replace"),
        "coretemp_struct_version": version, "coretemp_core_count": cores,
        "coretemp_cpu_count": cpus, "coretemp_freshness": "read_time_only",
    })
    if not usable:
        result["coretemp_status"] = "limited"
        result["coretemp_message"] = "共享内存已连接，但没有有效 CPU 温度"
    return result


def _kernel_api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenFileMappingW.restype = wintypes.HANDLE
    kernel.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel.MapViewOfFile.restype = ctypes.c_void_p
    kernel.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    kernel.UnmapViewOfFile.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _read_mapping(name: str, size: int) -> bytes:
    """Open existing, map a bounded read-only view, and always release both."""
    if os.name != "nt":
        raise FileNotFoundError("Core Temp shared memory is Windows-only")
    kernel = _kernel_api()
    handle = kernel.OpenFileMappingW(4, False, name)  # FILE_MAP_READ
    if not handle:
        code = ctypes.get_last_error()
        if code in (2, 3):
            raise FileNotFoundError("Core Temp shared memory is not running/enabled")
        raise ctypes.WinError(code)
    view = None
    try:
        view = kernel.MapViewOfFile(handle, 4, 0, 0, size)
        if not view:
            raise ctypes.WinError(ctypes.get_last_error())
        # There is no writer lock or sequence counter in this SDK. Bounded
        # double reads reject obvious tearing, but cannot prove atomicity.
        for _ in range(3):
            first = ctypes.string_at(view, size)
            second = ctypes.string_at(view, size)
            if first == second:
                return second
        raise ValueError("Core Temp snapshot changed while being read")
    finally:
        if view:
            kernel.UnmapViewOfFile(view)
        kernel.CloseHandle(handle)


class CoreTempReader:
    """No persistent handles. Unchanging packets expire conservatively."""

    def __init__(self, *, stale_after: float = 180.0) -> None:
        if not math.isfinite(stale_after) or stale_after < 10:
            raise ValueError("Invalid Core Temp stale threshold")
        self.stale_after = float(stale_after)
        self._last_raw: bytes | None = None
        self._last_changed = 0.0

    def reset(self) -> None:
        self._last_raw = None
        self._last_changed = 0.0

    def sample(self) -> dict[str, Any]:
        try:
            try:
                raw = _read_mapping("CoreTempMappingObjectEx", EXTENDED_SIZE)
                extended = True
            except FileNotFoundError:
                raw = _read_mapping("CoreTempMappingObject", LEGACY_SIZE)
                extended = False
            result = parse_shared_data(raw, extended=extended)
            now = time.monotonic()
            if raw != self._last_raw:
                self._last_raw, self._last_changed = raw, now
            unchanged = max(0.0, now - self._last_changed)
            if unchanged >= self.stale_after:
                result = empty_coretemp("stale_possible", "共享数据长期未变化，已隐藏读数；可能稳定，也可能采集已停止")
            result["coretemp_unchanged_seconds"] = round(unchanged, 1)
            result["coretemp_read_ns"] = time.time_ns()
            return result
        except FileNotFoundError:
            self.reset()
            return empty_coretemp("unavailable", "未找到 Core Temp 共享内存；请手动启动可信副本并启用共享内存")
        except PermissionError:
            self.reset()
            return empty_coretemp("access_denied", "Core Temp 共享内存权限不足；不会自动提权")
        except (OSError, ValueError, OverflowError) as exc:
            self.reset()
            return empty_coretemp("invalid_data", f"Core Temp 读数不可用：{exc}")


def validate_coretemp_executable(path: str | Path) -> dict[str, Any]:
    """Explicit-operation check, never run from the periodic sensor sampler."""
    if os.name != "nt":
        raise OSError("Core Temp requires Windows")
    candidate = Path(str(path).strip().strip('"')).expanduser()
    if not candidate.is_absolute() or candidate.suffix.lower() != ".exe":
        raise ValueError("请选择 Core Temp EXE 的完整路径")
    candidate = candidate.resolve(strict=True)
    if not candidate.is_file() or candidate.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Core Temp EXE 大小或文件类型不正确")
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    environment = os.environ.copy()
    environment["IMAGEARCHIVER_CORETEMP_VERIFY_PATH"] = str(candidate)
    # A host running PowerShell 7 can export incompatible module directories to
    # a frozen app. Restrict this check to Windows' own trusted 5.1 modules.
    environment["PSModulePath"] = str(powershell.parent / "Modules")
    command = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "$p=$env:IMAGEARCHIVER_CORETEMP_VERIFY_PATH; "
        "$s=Get-AuthenticodeSignature -LiteralPath $p; $v=(Get-Item -LiteralPath $p).VersionInfo; "
        "[pscustomobject]@{status=[string]$s.Status; signer=[string]$s.SignerCertificate.Subject; "
        "company=[string]$v.CompanyName; version=[string]$v.FileVersion; "
        "sha256=(Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash} | ConvertTo-Json -Compress"
    )
    result = subprocess.run([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                            env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise OSError("无法核实 Core Temp 签名；没有启动程序")
    data = json.loads(result.stdout.decode("utf-8-sig"))
    if (data.get("status") != "Valid" or data.get("company") != "ALCPU"
            or not re.search(r"(?:^|,\s*)CN=ALCPU(?:,|$)", str(data.get("signer", "")))):
        raise ValueError(f"Core Temp 签名或发布者验证失败（{data.get('status')}）；没有启动程序")
    data["path"] = str(candidate)
    return data


_start_lock = threading.Lock()
_started_process: subprocess.Popen | None = None


def start_coretemp(path: str | Path) -> dict[str, Any]:
    """User-action-only launch; no elevation, settings edits, or forced shutdown.

    Core Temp is an independent provider and may load its own vendor driver.
    A required administrator prompt is reported for the user to handle manually.
    """
    global _started_process
    with _start_lock:
        if _started_process is not None and _started_process.poll() is None:
            return {"status": "already_started", "pid": _started_process.pid}
        identity = validate_coretemp_executable(path)
        # Recheck bytes immediately before launch; the signature check is not a
        # guarantee against a privileged adversary replacing the file later.
        from .util import sha256_file
        if sha256_file(Path(identity["path"])) != identity["sha256"].upper():
            raise ValueError("Core Temp 在签名校验后发生变化；没有启动程序")
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        try:
            _started_process = subprocess.Popen([identity["path"]], cwd=str(Path(identity["path"]).parent),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                startupinfo=startup)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 740:
                return {"status": "requires_elevation", "path": identity["path"],
                        "message": "可信 Core Temp 需要管理员权限，请右键该程序以管理员身份运行；主归档程序不需要因此提权"}
            raise
        return {"status": "started", "pid": _started_process.pid, "identity": identity,
                "message": "Core Temp 独立运行；关闭本程序监控不会结束用户的 Core Temp"}
