"""Private background-sensor leases; no process launch or PID-based takeover.

The v2 bridge and every client coordinate through the same session mutex.
Windows byte-range locks belong to retained file handles and die with the
process. Historical files remain on disk and are never mistaken for live clients.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import threading
import time
import uuid
from itertools import islice
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

MAX_CLIENT_FILES = 64
MAX_ACTIVE_CLIENTS = 16
MAX_JSON_BYTES = 4096


def safe_path(path: Path) -> Path:
    path = Path(path).absolute()
    for part in (path, *path.parents):
        try:
            stat = part.lstat()
        except FileNotFoundError:
            continue
        if part.is_symlink() or getattr(stat, 'st_file_attributes', 0) & 0x400:
            raise OSError('传感器会话路径不允许链接或重解析点')
    return path


def read_json(path: Path) -> dict:
    from .atomic_json import read_shared_bytes
    raw = read_shared_bytes(safe_path(path), MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError('传感器会话记录过大')
    value = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('传感器会话记录无效')
    return value


def broker_root() -> Path:
    from .operation_leases import user_coordination_root
    if os.name != 'nt':
        raise OSError('后台传感器仅支持 Windows')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    query = kernel.ProcessIdToSessionId
    query.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    session = wintypes.DWORD()
    if not query(os.getpid(), ctypes.byref(session)):
        raise ctypes.WinError(ctypes.get_last_error())
    return safe_path(user_coordination_root() / ('sensor-session-' + str(session.value)))


def _session_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('传感器会话标识无效')
    return value


class SessionGate:
    def __init__(self, session: str, *, create: bool = False):
        self.name = 'Local\\ImageArchiver.SensorBroker.v1.' + _session_id(session)
        self._thread_lock = threading.RLock()
        self._handle = None
        if os.name != 'nt':
            raise OSError('后台传感器会话锁仅支持 Windows')
        self._api = ctypes.WinDLL('kernel32', use_last_error=True)
        api = self._api
        api.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        api.CreateMutexW.restype = wintypes.HANDLE
        api.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        api.OpenMutexW.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.ReleaseMutex.argtypes = [wintypes.HANDLE]
        api.ReleaseMutex.restype = wintypes.BOOL
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        self._handle = (api.CreateMutexW(None, False, self.name) if create else
                        api.OpenMutexW(0x00100001, False, self.name))
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    @contextmanager
    def held(self):
        with self._thread_lock:
            if self._handle is None:
                raise OSError('传感器会话锁已关闭')
            result = self._api.WaitForSingleObject(self._handle, 1000)
            owned = result in (0, 0x80)
            try:
                if result != 0:
                    raise OSError('传感器会话正在切换或锁状态异常；未请求新的授权')
                yield
            finally:
                if owned:
                    self._api.ReleaseMutex(self._handle)

    def close(self):
        with self._thread_lock:
            handle, self._handle = self._handle, None
            if handle:
                self._api.CloseHandle(handle)


def lease_locked(path: Path) -> bool:
    """Probe a fresh handle, never infer liveness from a PID or file presence."""
    import msvcrt
    path = safe_path(path)
    with path.open('r+b', buffering=0) as stream:
        if os.fstat(stream.fileno()).st_size != 1:
            raise ValueError('传感器租约文件格式错误')
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            # The CRT maps ERROR_LOCK_VIOLATION to EACCES. Confirm the Win32
            # value when supplied; an unrelated IO error must fail closed.
            if getattr(exc, 'winerror', None) == 33 or (getattr(exc, 'winerror', None) is None and exc.errno == 13):
                return True
            raise
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        return False


def validate_status(value: dict, session: str, *, now_ms: int | None = None) -> dict:
    if type(value.get('protocol')) is not int or value['protocol'] != 1 or value.get('session') != _session_id(session):
        raise ValueError('后台传感器状态不属于本会话')
    if value.get('state') != 'ready' or value.get('window_hidden_requested') is not True or value.get('close_requested') is not False:
        raise OSError('后台传感器尚未就绪或正在退出')
    stamp, sequence = value.get('timestamp_unix_ms'), value.get('sequence')
    clients = value.get('active_clients')
    if any(type(item) is not int for item in (stamp, sequence, clients)) or sequence < 1 or not 1 <= clients <= MAX_ACTIVE_CLIENTS:
        raise ValueError('后台传感器状态字段错误')
    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    if not 0 <= now - stamp <= 10000:
        raise OSError('后台传感器状态已过期')
    return value


class SensorClient:
    def __init__(self, plugin: Path, session: str, gate: SessionGate, stream, client_id: str):
        self.plugin, self.session, self.gate = plugin, session, gate
        self.client_id, self._stream = client_id, stream
        self._guard = threading.Lock()

    @classmethod
    def join(cls, plugin: Path, session: str, *, preparing: bool = False):
        import msvcrt
        plugin = safe_path(plugin)
        gate = SessionGate(session, create=preparing)
        stream = None
        try:
            with gate.held():
                if not preparing:
                    validate_status(read_json(plugin / 'status.json'), session)
                    if not lease_locked(plugin / 'host.lease'):
                        raise OSError('后台传感器已退出，未重新启动')
                clients = safe_path(plugin / 'clients')
                clients.mkdir(exist_ok=True)
                files = list(islice(clients.iterdir(), MAX_CLIENT_FILES + 1))
                if len(files) >= MAX_CLIENT_FILES:
                    raise OSError('传感器会话的历史窗口数量已达上限，请在所有窗口退出后重新启动')
                active = 0
                for path in files:
                    if not re.fullmatch('[0-9a-f]{32}\\.lease', path.name):
                        raise ValueError('传感器客户端目录包含未知文件')
                    active += int(lease_locked(path))
                if active >= MAX_ACTIVE_CLIENTS:
                    raise OSError('后台传感器已达到 16 个活动窗口上限')
                client_id = uuid.uuid4().hex
                stream = (clients / (client_id + '.lease')).open('x+b', buffering=0)
                stream.write(b'1')
                os.fsync(stream.fileno())
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return cls(plugin, session, gate, stream, client_id)
        except BaseException:
            if stream is not None:
                stream.close()
            gate.close()
            raise

    @property
    def closed(self):
        with self._guard:
            return self._stream is None

    def ready(self) -> bool:
        with self._guard:
            if self._stream is None:
                return False
            validate_status(read_json(self.plugin / 'status.json'), self.session)
            return lease_locked(self.plugin / 'host.lease')

    def close(self):
        # Releasing just this OS lease cannot terminate or control another GUI.
        with self._guard:
            stream, self._stream = self._stream, None
            if stream is not None:
                stream.close()
            self.gate.close()


class SharedSensorProcess:
    """A read-only host lease observer. It never opens or controls a process."""
    pid = None

    def __init__(self, client: SensorClient):
        self.client = client

    def poll(self):
        return None if self.client.ready() else 0


def _validate_previous_generation(plugin: Path, session: str, pointer: dict) -> dict:
    """Validate only evidence of our old generation; never execute its files."""
    if not re.fullmatch('[0-9a-fA-F]{64}', str(pointer.get('bundle_sha256', ''))):
        raise ValueError('上次后台传感器组件标识无效')
    config = read_json(plugin / 'bridge-session.json')
    if (set(config) != {'schema', 'session', 'background'} or
            type(config.get('schema')) is not int or config['schema'] != 2 or
            config.get('session') != session or config.get('background') is not True):
        raise ValueError('上次后台传感器私有会话配置不匹配')
    value = read_json(plugin / 'status.json')
    validate_status_identity(value, session)
    return value


def validate_status_identity(value: dict, session: str) -> None:
    """Accept unhealthy states for explicit recovery, never as ready samples."""
    if (type(value.get('protocol')) is not int or value['protocol'] != 1 or
            value.get('session') != _session_id(session) or
            value.get('state') not in ('ready', 'publication_pending', 'error', 'draining', 'stopped') or
            type(value.get('sequence')) is not int or value['sequence'] < 1 or
            type(value.get('timestamp_unix_ms')) is not int or value['timestamp_unix_ms'] < 1 or
            type(value.get('active_clients')) is not int or
            not 0 <= value['active_clients'] <= MAX_ACTIVE_CLIENTS or
            type(value.get('window_hidden_requested')) is not bool or
            type(value.get('close_requested')) is not bool):
        raise ValueError('后台传感器恢复记录不属于可验证的旧会话')


def validate_callback_generation(status_value: dict, callback_id: str | None) -> None:
    if 'callback_id' in status_value or status_value.get('recovery_supported') is True:
        callback = status_value.get('callback_id')
        if (not isinstance(callback, str) or not re.fullmatch('[0-9a-f]{32}', callback) or
                callback_id != callback):
            raise ValueError('后台传感器状态与读数的回调代次不一致')


def sample_ready(plugin: Path, session: str, *, status_value: dict | None = None) -> bool:
    """Require a fresh sample from the callback generation named by status.

    Legacy hosts do not publish a callback identity in status. New hosts must
    provide a valid identity and cannot pair status with a previous callback.
    """
    from . import coretemp_plugin as cp
    from .atomic_json import read_shared_bytes
    if status_value is None:
        status_value = read_json(plugin / 'status.json')
    validate_status(status_value, session)
    raw = read_shared_bytes(safe_path(plugin / 'sample.json'), cp.MAX_PACKET_BYTES + 1)
    if len(raw) > cp.MAX_PACKET_BYTES:
        raise ValueError('后台传感器回调记录过大')
    packet = json.loads(raw.decode('utf-8-sig'))
    result = cp.parse_callback(packet, session=session,
                               now_ms=time.time_ns() // 1_000_000)
    validate_callback_generation(status_value, packet.get('callback_id'))
    return result['coretemp_status'] in ('available', 'limited')


def active_record(root: Path, bundle_hash: str, *, recover_exited: bool = False) -> tuple[Path, str] | None:
    pointer = safe_path(root / 'active.json')
    if not pointer.exists():
        return None
    value = read_json(pointer)
    if type(value.get('protocol')) is not int or value['protocol'] != 1:
        raise ValueError('后台传感器记录格式无效')
    session = _session_id(value.get('session'))
    plugin = safe_path(root / session / 'Plugins/ImageArchiverBridge')
    if value.get('phase') == 'not_launched':
        return None
    if value.get('phase') != 'launched':
        raise OSError('上次传感器授权尚未确认结束，保留现场，未启动第二个宿主')
    host = plugin / 'host.lease'
    if host.exists() and not lease_locked(host):
        status = read_json(plugin / 'status.json')
        if status.get('session') == session and status.get('state') in ('draining', 'stopped'):
            return None
        if recover_exited is True:
            _validate_previous_generation(plugin, session, value)
            # The caller also holds the global start mutex and checks a fresh
            # process enumeration before creating a new verified generation.
            return None
        raise OSError('后台传感器异常退出，保留现场，未自动重启')
    if value.get('bundle_sha256') != bundle_hash:
        raise OSError('现有后台传感器版本不同，请在原窗口退出后重试')
    return plugin, session


def request_recovery(plugin: Path, session: str, root: Path, bundle_hash: str) -> bool:
    """Explicit-button request to the private bridge to close its own window.

    Return False if sampling recovered while waiting for the admission gate.
    A request is create-once evidence, never overwritten, retried or a PID command.
    The caller must hold the global start mutex and must not launch until the
    host lease is released and a fresh enumeration confirms no Core Temp exists.
    """
    gate = SessionGate(session)
    try:
        with gate.held():
            pointer = read_json(root / 'active.json')
            if (type(pointer.get('protocol')) is not int or pointer['protocol'] != 1 or
                    pointer.get('phase') != 'launched' or pointer.get('session') != session or
                    pointer.get('bundle_sha256') != bundle_hash):
                raise OSError('后台传感器会话已切换；未发送恢复请求')
            value = _validate_previous_generation(plugin, session, pointer)
            if not lease_locked(plugin / 'host.lease'):
                return True
            try:
                validate_status(value, session)
                if sample_ready(plugin, session, status_value=value):
                    return False
            except (OSError, ValueError, TypeError, RecursionError):
                pass
            callback = value.get('callback_id')
            if value.get('recovery_supported') is not True or not isinstance(callback, str) or not re.fullmatch('[0-9a-f]{32}', callback):
                raise OSError('当前后台组件不支持安全恢复；请正常退出 Core Temp 后再次点击授权按钮，旧现场会保留')
            request_path = safe_path(plugin / 'recovery-request.json')
            now = time.time_ns() // 1_000_000
            if request_path.exists():
                request = read_json(request_path)
                if (set(request) != {'protocol', 'session', 'request_id', 'requested_at_unix_ms', 'action', 'expected_callback_id'} or
                        type(request.get('protocol')) is not int or request['protocol'] != 1 or
                        request.get('session') != session or request.get('action') != 'close_for_recovery' or
                        request.get('expected_callback_id') != callback or
                        not isinstance(request.get('request_id'), str) or not re.fullmatch('[0-9a-f]{32}', request['request_id']) or
                        type(request.get('requested_at_unix_ms')) is not int or
                        not 0 <= now - request['requested_at_unix_ms'] <= 10000):
                    raise OSError('已有恢复请求未完成或已过期；现场保留，请正常退出 Core Temp 后再点击授权按钮')
                return True
            request = {'protocol': 1, 'session': session, 'request_id': uuid.uuid4().hex,
                       'requested_at_unix_ms': now, 'action': 'close_for_recovery',
                       'expected_callback_id': callback}
            with request_path.open('xb') as stream:
                stream.write((json.dumps(request, separators=(',', ':')) + '\n').encode('utf-8'))
                stream.flush()
                os.fsync(stream.fileno())
            return True
    finally:
        gate.close()


def write_active(root: Path, session: str, bundle_hash: str, phase: str) -> None:
    from .atomic_json import read_shared_bytes, write_shared_json
    if phase not in ('preparing', 'launched', 'not_launched'):
        raise ValueError('Invalid broker phase')
    root = safe_path(root)
    root.mkdir(parents=True, exist_ok=True)
    pointer = safe_path(root / 'active.json')
    if pointer.exists():
        raw = read_shared_bytes(pointer, MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError('传感器会话记录过大')
        with (root / ('active.previous-' + uuid.uuid4().hex + '.json')).open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    write_shared_json(pointer, {'protocol': 1, 'session': _session_id(session),
                                'bundle_sha256': bundle_hash, 'phase': phase},
                      max_bytes=MAX_JSON_BYTES)
