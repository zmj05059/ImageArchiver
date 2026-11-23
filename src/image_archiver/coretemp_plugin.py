"""Core Temp's in-process plug-in callback, relayed through bounded atomic JSON.

No named shared-memory mapping is opened. Sampling never launches a process.
The user-supplied complete Core Temp binary is preserved in the personal bundle.
"""
from __future__ import annotations

import ctypes
import configparser
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import psutil
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .tools import resource_root
from .util import sha256_file

PROVIDER = "Core Temp plug-in callback"
MAX_PACKET_BYTES = 65536
REQUIRED_BUNDLE_FILES = frozenset({"Core Temp64.exe", "CoreTemp.ini", *(
    "Plugins/ImageArchiverBridge/" + name for name in (
        "ImageArchiverBridge.dll", "Plugin.cfg", "CoreTempPluginProxy.dll",
        "PluginNetInterface-x64.dll", "PluginNetInterface-x86.dll", "SDK-License.txt"))})
_session_lock = threading.Lock()
_launch_lock = threading.Lock()
_session: dict[str, Any] | None = None
# Independent of installation and LOCALAPPDATA: private runtime roots must not
# let two ImageArchiver processes race to launch the machine's sensor host.
_START_MUTEX_NAME = r"Global\ImageArchiver.CoreTemp.Start.v1"


def empty_coretemp(status: str, message: str) -> dict[str, Any]:
    return {"coretemp_status": status, "coretemp_message": message,
            "coretemp_freshness": "unavailable", "coretemp_read_ns": None,
            "coretemp_unchanged_seconds": None, "coretemp_callback_age_seconds": None,
            "cpu_core_temperatures_c": [], "coretemp_temperature_c": None,
            "cpu_vid_v": None, "cpu_power_w": None, "cpu_package_power_w": [],
            "cpu_frequency_mhz": None, "cpu_bus_frequency_mhz": None,
            "cpu_multiplier": None, "cpu_tdp_w": [], "coretemp_cpu_name": None,
            "coretemp_struct_version": None, "coretemp_core_count": None,
            "coretemp_cpu_count": None}


def is_administrator() -> bool:
    try:
        return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4) if math.isfinite(value) and low <= value <= high else None


def parse_callback(data: dict[str, Any], *, session: str, now_ms: int,
                   max_age_seconds: float = 10) -> dict[str, Any]:
    if not isinstance(data, dict) or type(data.get("protocol")) is not int or data["protocol"] != 1:
        raise ValueError("Unsupported Core Temp bridge protocol")
    if data.get("session") != session:
        raise ValueError("Core Temp bridge session mismatch")
    if data.get("status") != "available":
        return empty_coretemp("unavailable", "Core Temp 插件已停止或尚无读数")
    callback_id = data.get("callback_id")
    if not isinstance(callback_id, str) or not re.fullmatch(r"[a-f0-9]{32}", callback_id):
        raise ValueError("Invalid Core Temp callback generation")
    stamp, sequence = data.get("timestamp_unix_ms"), data.get("sequence")
    if type(stamp) is not int or type(sequence) is not int or sequence < 1:
        raise ValueError("Invalid Core Temp callback identity")
    age = (now_ms - stamp) / 1000
    if age < -2 or age > max_age_seconds:
        return empty_coretemp("stale", "Core Temp 插件读数已过期，等待新回调")
    cpus, cores, version = data.get("cpus"), data.get("cores"), data.get("version")
    if (type(cpus) is not int or type(cores) is not int or type(version) is not int
            or not 1 <= cpus <= 128 or not 1 <= cores <= 256 or cpus * cores > 256
            or version not in (1, 2)):
        raise ValueError("Invalid Core Temp callback dimensions")
    for flag in ("fahrenheit", "delta", "power_supported", "tdp_supported"):
        if type(data.get(flag)) not in (bool, int) or data[flag] not in (0, 1):
            raise ValueError("Invalid Core Temp callback flag")
    def array(key: str, minimum: int, maximum: int) -> list:
        values = data.get(key)
        if not isinstance(values, list) or not minimum <= len(values) <= maximum:
            raise ValueError("Invalid Core Temp callback array: " + key)
        return values
    raw_temps = array("temperature", cpus * cores, 256)
    limits = array("tjmax", cpus, 128)
    temperatures = []
    for index, raw in enumerate(raw_temps[:cpus * cores]):
        value = _number(raw, -1000, 1000)
        # The v1 SDK does not document joint Fahrenheit/delta TjMax units.
        # Do not invent an absolute temperature until the native host is verified.
        if data["fahrenheit"] and data["delta"]:
            value = None
        if value is not None and data["delta"]:
            limit = _number(limits[index // cores], 0, 400)
            limit_c = (limit - 32) * 5 / 9 if limit is not None and data["fahrenheit"] else limit
            value = limit - value if limit_c is not None and 40 <= limit_c <= 150 and value >= 0 else None
        if value is not None and data["fahrenheit"]:
            value = (value - 32) * 5 / 9
        temperatures.append(_number(value, -20, 150))
    usable = [v for v in temperatures if v is not None]
    power = ([_number(v, 0, 10000) for v in array("power", cpus, 128)[:cpus]]
             if version == 2 and data["power_supported"] else [])
    tdp = ([_number(v, 1, 10000) for v in array("tdp", cpus, 128)[:cpus]]
           if version == 2 and data["tdp_supported"] else [])
    result = empty_coretemp("available" if usable else "limited", "内置 Core Temp 插件已连接；VID 为请求电压，不是实测供电电压")
    if data["fahrenheit"] and data["delta"]:
        result["coretemp_message"] += "；华氏温差组合尚未实机确认，请在 Core Temp 使用绝对摄氏温度"
    result.update({"coretemp_temperature_c": max(usable) if usable else None,
        "cpu_core_temperatures_c": temperatures, "cpu_vid_v": _number(data.get("vid"), .05, 5),
        "cpu_frequency_mhz": _number(data.get("speed"), 1, 20000),
        "cpu_bus_frequency_mhz": _number(data.get("bus_speed"), 1, 2000),
        "cpu_multiplier": _number(data.get("multiplier"), .1, 1000),
        "cpu_package_power_w": power,
        "cpu_power_w": round(sum(power), 4) if power and all(v is not None for v in power) else None,
        "cpu_tdp_w": tdp, "coretemp_cpu_name": str(data.get("name", ""))[:100],
        "coretemp_struct_version": version, "coretemp_core_count": cores, "coretemp_cpu_count": cpus,
        "coretemp_freshness": "plugin_callback_time", "coretemp_callback_age_seconds": round(max(0, age), 3),
        "coretemp_sequence": sequence, "coretemp_callback_id": callback_id,
        "coretemp_read_ns": time.time_ns()})
    return result


def verify_bundle(root: Path | None = None) -> dict[str, str]:
    root = root or resource_root() / "tools" / "coretemp"
    data = json.loads((root / "bundle.lock.json").read_text(encoding="utf-8-sig"))
    entries = data.get("files") if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not REQUIRED_BUNDLE_FILES.issubset(entries):
        raise ValueError("Core Temp 内置组件不完整")
    for name, expected in entries.items():
        if not isinstance(name, str):
            raise ValueError("Core Temp 内置组件路径无效")
        path = root / name
        if ("\\" in name or ":" in name or Path(name).is_absolute()
                or ".." in Path(name).parts or not re.fullmatch(r"[0-9a-fA-F]{64}", str(expected))
                or not path.is_file() or path.is_symlink()
                or not path.resolve().is_relative_to(root.resolve())
                or sha256_file(path) != expected.upper()):
            raise ValueError("Core Temp 内置组件校验失败：" + str(name))
    return entries


class _StartMutexError(OSError):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def _mutex_api():
    if os.name != "nt":
        raise OSError("Core Temp 启动锁仅支持 Windows")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    api.ReleaseMutex.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    return api


@contextmanager
def _start_mutex():
    """Try once, without waiting or changing ACLs; any ambiguity prevents launch."""
    api = _mutex_api()
    handle = api.CreateMutexW(None, False, _START_MUTEX_NAME)
    if not handle:
        raise _StartMutexError("startup_lock_unavailable", "无法取得传感器启动锁；未启动、未重试或修改权限。")
    owned = False
    try:
        result = api.WaitForSingleObject(handle, 0)
        if result in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED also grants ownership.
            owned = True
        if result == 0x102:  # WAIT_TIMEOUT
            raise _StartMutexError("startup_busy", "另一归档窗口正在准备传感器；本次未重复启动。")
        if result != 0:
            raise _StartMutexError("startup_lock_unavailable", "传感器启动锁状态异常；本次未启动，请检查已有宿主后手动重试。")
        yield
    finally:
        # Release only ownership acquired on this thread; always close our handle.
        try:
            if owned:
                api.ReleaseMutex(handle)
        finally:
            api.CloseHandle(handle)


def _existing_coretemp() -> dict[str, Any] | None:
    try:
        for existing in psutil.process_iter(["name"]):
            if (existing.info.get("name") or "").casefold() in {"core temp.exe", "core temp64.exe"}:
                return {"status": "another_session_running", "pid": existing.pid,
                        "message": "已有 Core Temp 在运行，当前窗口不能接管另一会话。请保留原监控窗口，或正常关闭 Core Temp 后在此启动。未启动重复实例。"}
    except (psutil.Error, OSError) as exc:
        return {"status": "process_check_failed", "message": "无法核实已有 Core Temp 进程；本次未启动：" + str(exc)}
    return None


def _configure_runtime(runtime: Path, source_ini_sha256: str, *, show_window: bool) -> None:
    """Set host defaults in a verified private copy, leaving the sealed bundle intact.

    Plugins/SingleInstance are present in the supplied host's embedded default
    INI. Their presence does not prove that this native host starts our plug-in.
    """
    ini = runtime / "CoreTemp.ini"
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",),
                                      inline_comment_prefixes=(";",), strict=True)
    parser.optionxform = str
    try:
        parser.read_string(ini.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, configparser.Error) as exc:
        raise ValueError("Core Temp 私有配置无法读取；未启动宿主") from exc
    if not parser.has_section("General") or parser.defaults():
        raise ValueError("Core Temp 私有配置缺少有效 General 节；未启动宿主")
    if len({section.casefold() for section in parser.sections()}) != len(parser.sections()):
        raise ValueError("Core Temp 私有配置包含重复节；未启动宿主")
    # Preserve all other fields and their case. Reject ambiguous duplicate names
    # even when their capitalization differs, rather than rely on host parsing.
    for section in parser.sections():
        names: set[str] = set()
        for name, value in parser.items(section, raw=True):
            if name.casefold() in names or "\n" in value or "\r" in value:
                raise ValueError("Core Temp 私有配置包含重复或多行字段；未启动宿主")
            names.add(name.casefold())
            # Host semicolon terminators may directly follow the value, unlike
            # ConfigParser's whitespace-prefixed inline comments.
            if value.endswith(";"):
                parser.set(section, name, value[:-1].rstrip())
    changes = {}
    for key in ("Plugins", "SingleInstance"):
        previous_key = next((name for name in parser["General"] if name.casefold() == key.casefold()), None)
        previous = parser["General"][previous_key] if previous_key is not None else None
        if previous_key is not None:
            parser.remove_option("General", previous_key)
        parser.set("General", key, "1")
        if previous != "1":
            changes["General." + key] = {"before": previous, "after": "1"}
    # The host's supplied format terminates values with semicolons. ConfigParser
    # is used for validation, but its generic writer would omit those terminators.
    content = "\n".join(
        line for section in parser.sections()
        for line in ["[" + section + "]", *(
            name + "=" + value + ";" for name, value in parser.items(section, raw=True)), ""])
    ini.write_text(content, encoding="utf-8")
    receipt = {"schema": 1, "created_unix_ns": time.time_ns(),
               "source_ini_sha256": source_ini_sha256.upper(),
               "effective_ini_sha256": sha256_file(ini),
               "configured_values": {"General.Plugins": "1", "General.SingleInstance": "1"},
               "changed_values": changes, "show_window_requested": bool(show_window),
               "native_plugin_autostart_verified": False}
    with (runtime / "startup-receipt.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)


def start_coretemp(*, cancel_event: threading.Event | None = None,
                   show_window: bool = True, allow_elevation: bool = False,
                   background: bool = False, attach_only: bool = False) -> dict[str, Any]:
    """Launch one private host; UAC requires an explicit user-initiated request.

    Cancellation is cooperative around preparation and immediately before
    dispatch. It cannot revoke an already displayed Windows consent dialog.
    A launched companion remains independent when monitoring is disabled.
    Autostart, CLI defaults and sampling must never request elevation.
    """
    if background:
        from .background_sensor import start_background_sensor
        return start_background_sensor(cancel_event=cancel_event,
                                       allow_elevation=allow_elevation,
                                       attach_only=attach_only)
    global _session
    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def cancellation() -> dict[str, Any]:
        return {"status": "cancelled", "message": "传感器启动已取消；已准备的文件保留，未启动宿主。"}

    if cancelled():
        return cancellation()
    if not _launch_lock.acquire(blocking=False):
        return {"status": "startup_busy", "message": "本窗口正在准备传感器；本次未重复启动。"}
    try:
        with _session_lock:
            if _session is not None:
                try:
                    running = _session["process"].poll() is None
                except OSError:
                    return {"status": "process_check_failed", "message": "无法确认本次传感器状态，未重复启动。请等待当前归档任务结束，正常退出 Core Temp 后重新打开 ImageArchiver。"}
                if running:
                    return {"status": "already_started", "pid": _session["process"].pid,
                            "message": "本次内置 Core Temp 会话已在运行"}
        elevate = not is_administrator()
        if elevate and allow_elevation is not True:
            return {"status": "requires_elevation",
                    "message": "内置传感器需要管理员权限；请点击“授权并启动传感器”并在 Windows UAC 中确认。主界面保持当前权限，未自动提权。"}
        existing = _existing_coretemp()
        if existing is not None:
            return existing
        try:
            with _start_mutex():
                if cancelled():
                    return cancellation()
                # A second GUI may have launched after our first snapshot.
                existing = _existing_coretemp()
                if existing is not None:
                    return existing
                source = resource_root() / "tools" / "coretemp"
                entries = verify_bundle(source)
                if cancelled():
                    return cancellation()
                base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ImageArchiver" / "CoreTempSessions"
                session_id = uuid.uuid4().hex
                runtime = base / session_id
                runtime.mkdir(parents=True, exist_ok=False)
                for name, expected in entries.items():
                    if cancelled():
                        return cancellation()
                    destination = runtime / name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source / name, destination)
                    if cancelled():
                        return cancellation()
                    if sha256_file(destination) != expected.upper():
                        raise ValueError("Core Temp 会话组件复制校验失败")
                if cancelled():
                    return cancellation()
                _configure_runtime(runtime, entries["CoreTemp.ini"], show_window=show_window)
                plugin = runtime / "Plugins" / "ImageArchiverBridge"
                (plugin / "bridge-session.json").write_text(json.dumps({"session": session_id}), encoding="utf-8")
                # The named mutex coordinates ImageArchiver launchers, not an
                # independently started user host. Recheck after file copying.
                existing = _existing_coretemp()
                if existing is not None:
                    return existing
                if cancelled():
                    return cancellation()
                try:
                    if elevate:
                        from .sensor_elevation import ElevationCancelled, launch_elevated_sensor
                        try:
                            process = launch_elevated_sensor(runtime / "Core Temp64.exe", show_window=show_window)
                        except ElevationCancelled:
                            return {"status": "uac_cancelled", "message": "已取消 Windows 授权，传感器未启动；归档与恢复仍可使用。需要读数时可再次点击“授权并启动传感器”。"}
                    else:
                        startup = subprocess.STARTUPINFO()
                        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                        startup.wShowWindow = 1 if show_window else 0
                        process = subprocess.Popen([str(runtime / "Core Temp64.exe")], cwd=runtime,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            startupinfo=startup)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 740:
                        return {"status": "requires_elevation", "message": "Core Temp 无法使用当前权限启动；请点击传感器按钮授权，未自动重试。"}
                    if not elevate:
                        raise
                    return {"status": "error", "message": "传感器启动未确认，未重试；请检查 Windows 权限或已有 Core Temp：" + str(exc)}
                with _session_lock:
                    _session = {"id": session_id, "path": plugin / "sample.json", "process": process}
                if cancelled():
                    # A user can disable monitoring while Windows is asking for
                    # consent. Do not claim cancellation after the host exists.
                    return {"status": "started", "pid": process.pid, "session": session_id,
                            "elevation_requested": elevate,
                            "message": "授权/启动已完成，Core Temp 已运行；监控已关闭时不显示读数。传感器程序仍独立运行，请从其托盘菜单正常退出。"}
                return {"status": "started", "pid": process.pid, "session": session_id,
                        "elevation_requested": elevate,
                        "message": "内置 Core Temp 已启动，等待插件回调；如无读数，请在 Core Temp 工具→插件管理器对 ImageArchiverBridge 执行 Enable（启用）和 Start（启动）。关闭监控不强制结束传感器程序。"}
        except _StartMutexError as exc:
            return {"status": exc.status, "message": str(exc)}
    finally:
        _launch_lock.release()


class CoreTempReader:
    def __init__(self, *, path: Path | None = None, session: str | None = None, stale_after: float = 10) -> None:
        self.path, self.session, self.stale_after = path, session, stale_after
        self._last_attachment_check = float('-inf')
        self.reset()

    def reset(self) -> None:
        self._last_session = None
        self._last_sequence = 0
        self._last_changed = 0.0

    def sample(self) -> dict[str, Any]:
        path, session = self.path, self.session
        background_session = False
        if path is None:
            # A reader can follow a replacement created by another window. It
            # never creates a host, requests UAC, or revives a released client.
            # Keep this outside _session_lock: joining takes that lock itself.
            with _session_lock:
                attached = _session is not None and _session.get('client') is not None
            now = time.monotonic()
            if attached and now - self._last_attachment_check >= 2:
                self._last_attachment_check = now
                from .background_sensor import refresh_background_attachment
                try:
                    refresh_background_attachment()
                except (OSError, ValueError, TypeError, RecursionError):
                    # Validation below still clears unavailable old readings.
                    pass
            with _session_lock:
                current = _session
                try:
                    stopped = current is None or current["process"].poll() is not None
                    background_session = current is not None and current.get('client') is not None
                    if not stopped and background_session:
                        stopped = not current['client'].ready()
                except (OSError, ValueError, TypeError, RecursionError):
                    return empty_coretemp("unavailable", "无法确认后台传感器状态，旧读数已清除；请点击“授权并启动传感器”尝试恢复。")
                if stopped:
                    return empty_coretemp("unavailable", "后台传感器尚未就绪或已退出；请点击“授权并启动传感器”尝试恢复。")
                path, session = current["path"], current["id"]
        try:
            if background_session:
                from .sensor_broker import safe_path
                path = safe_path(path)
            from .atomic_json import read_shared_bytes
            raw = read_shared_bytes(path, MAX_PACKET_BYTES + 1)
            if len(raw) > MAX_PACKET_BYTES:
                raise ValueError("Core Temp callback exceeds size limit")
            packet = json.loads(raw.decode("utf-8-sig"))
            if background_session:
                from .sensor_broker import read_json, validate_status, validate_callback_generation
                status_value = validate_status(read_json(path.parent / 'status.json'), session)
            # Check sample age after all file IO: a delayed status read must
            # not make an earlier fresh verdict survive beyond its deadline.
            result = parse_callback(packet, session=session,
                                    now_ms=time.time_ns() // 1_000_000, max_age_seconds=self.stale_after)
            if background_session:
                validate_callback_generation(status_value, result.get('coretemp_callback_id'))
            sequence = result.get("coretemp_sequence")
            now = time.monotonic()
            if sequence is not None:
                generation = (session, result["coretemp_callback_id"])
                if generation != self._last_session:
                    self.reset()
                    self._last_session = generation
                if sequence < self._last_sequence:
                    raise ValueError("Core Temp callback sequence moved backwards")
                if sequence != self._last_sequence:
                    self._last_sequence, self._last_changed = sequence, now
                elif now - self._last_changed > self.stale_after:
                    return empty_coretemp("stale", "Core Temp 插件已停止更新，旧读数已清除")
            return result
        except FileNotFoundError:
            if background_session:
                return empty_coretemp("unavailable", "等待后台传感器首个回调；暂不重复请求授权")
            return empty_coretemp("unavailable", "等待内置 Core Temp 插件首个回调；请在插件管理器对 ImageArchiverBridge 执行 Enable（启用）和 Start（启动）")
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            return empty_coretemp("invalid_data", "Core Temp 插件读数不可用：" + str(exc))
