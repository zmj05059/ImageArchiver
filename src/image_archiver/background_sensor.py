"""GUI-owned clients of a private background host, with explicit UAC only.

The shipped legacy bundle and externally started Core Temp are never adopted.
Each GUI holds a client lease; the new in-process bridge performs its own
window hiding and normal exit after the final lease closes. No client sends
window messages, enumerates HWNDs, reopens a PID, or kills any host.
"""
from __future__ import annotations

import configparser
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import sensor_broker as broker
from .tools import resource_root
from .util import sha256_file


# Snapshot and advance only while holding coretemp_plugin._session_lock. A
# release also invalidates requests that have not installed a session yet.
_release_epoch = 0


def _configure_background(runtime: Path) -> None:
    ini = runtime / 'CoreTemp.ini'
    parser = configparser.ConfigParser(interpolation=None, delimiters=('=',),
                                      inline_comment_prefixes=(';',))
    parser.optionxform = str
    parser.read_string(ini.read_text(encoding='utf-8-sig'))
    if not parser.has_section('Display'):
        parser.add_section('Display')
    values = {'Minimized': '1', 'HideTaskbarButton': '1', 'CloseToSystray': '0'}
    for key, value in values.items():
        for old in list(parser['Display']):
            if old.casefold() == key.casefold():
                parser.remove_option('Display', old)
        parser.set('Display', key, value)
    # All original configuration was validated by _configure_runtime first.
    text = '\n'.join(line for section in parser.sections() for line in (
        '[' + section + ']', *(key + '=' + value.rstrip(';').rstrip() + ';'
                              for key, value in parser.items(section, raw=True)), ''))
    ini.write_text(text, encoding='utf-8')
    with (runtime / 'background-startup-receipt.json').open('x', encoding='utf-8') as stream:
        json.dump({'protocol': 1, 'configured_display': values,
                   'effective_ini_sha256': sha256_file(ini),
                   'first_frame_or_tray_suppression_verified': False,
                   'native_lifecycle_verified': False}, stream, indent=2)


def _bundle(cp) -> tuple[Path, dict, str]:
    source = broker.safe_path(resource_root() / 'tools/coretemp-background')
    lock = source / 'bundle.lock.json'
    with broker.safe_path(lock).open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError('后台传感器组件清单过大')
    manifest = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(manifest, dict) or manifest.get('purpose') != 'background_sensor_v2':
        raise ValueError('缺少经过准备的后台传感器组件，未启动旧版可见宿主')
    entries = cp.verify_bundle(source)
    return source, entries, sha256_file(lock)


def _launch(executable: Path, elevate: bool):
    if elevate:
        from .sensor_elevation import launch_elevated_sensor
        return launch_elevated_sensor(executable, show_window=False)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    return subprocess.Popen([str(executable)], cwd=str(executable.parent),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, startupinfo=startup)


def start_background_sensor(*, cancel_event: threading.Event | None = None,
                            allow_elevation: bool = False,
                            attach_only: bool = False,
                            _expected_release_epoch: int | None = None) -> dict:
    from . import coretemp_plugin as cp
    from .sensor_elevation import ElevationCancelled

    with cp._session_lock:
        request_epoch = (_release_epoch if _expected_release_epoch is None
                         else _expected_release_epoch)

    def cancelled():
        # The final checks run under _session_lock, making cancellation and
        # lease installation one atomic decision relative to release().
        return (_release_epoch != request_epoch or
                (cancel_event is not None and cancel_event.is_set()))

    def cancellation():
        return {'status': 'cancelled', 'message': '本窗口的传感器请求已取消；准备现场保留。'}

    if cancelled():
        return cancellation()
    if not cp._launch_lock.acquire(blocking=False):
        return {'status': 'startup_busy', 'message': '本窗口正在准备传感器，请等待当前请求完成。'}
    client = None
    try:
        with cp._session_lock:
            current = cp._session
        source, entries, identity = _bundle(cp)
        root = broker.broker_root()
        with cp._start_mutex():
            if cancelled():
                return cancellation()
            explicit = allow_elevation is True and attach_only is not True
            active = broker.active_record(root, identity, recover_exited=explicit)
            if active is not None:
                plugin, session = active
                try:
                    status_value = broker.read_json(plugin / 'status.json')
                    healthy = broker.sample_ready(plugin, session, status_value=status_value)
                except (OSError, ValueError, TypeError, RecursionError):
                    healthy = False
                if not healthy:
                    # A live process alone is not a healthy sensor. Keep this
                    # client's old lease until a replacement is joined, so a
                    # transient read failure cannot accidentally retire a host.
                    if not explicit:
                        return {'status': 'recovery_required', 'message': '后台传感器读数尚未就绪或已失效；未自动重启，请点击授权按钮恢复。'}
                    if current is not None and current.get('id') == session and time.monotonic() - current.get('started_at_monotonic', float('-inf')) < 10:
                        return {'status': 'startup_pending', 'message': '后台传感器刚启动，正在等待读数；本次未重复请求授权。'}
                    if cancelled():
                        return cancellation()
                    if broker.request_recovery(plugin, session, root, identity):
                        deadline = time.monotonic() + 5
                        while broker.lease_locked(plugin / 'host.lease'):
                            if cancelled():
                                return cancellation()
                            if time.monotonic() >= deadline:
                                return {'status': 'recovery_pending', 'message': '已请求后台组件正常退出，但尚未确认退出；未启动重复宿主。请稍后再次点击授权按钮。'}
                            if cancel_event is None:
                                time.sleep(.1)
                            else:
                                cancel_event.wait(.1)
                        # Never infer process exit from a status word. Recheck
                        # the actual released lease plus a fresh process guard.
                        active = broker.active_record(root, identity, recover_exited=True)
                        if active is not None:
                            raise OSError('后台传感器退出未确认；未启动重复宿主')
                    else:
                        healthy = True
                if healthy:
                    if current is not None and current.get('id') == session:
                        try:
                            connected = current['process'].poll() is None and current.get('client') is not None and current['client'].ready()
                        except (OSError, ValueError, TypeError, RecursionError):
                            connected = False
                        if connected:
                            return {'status': 'already_started', 'session': session,
                                    'message': '本窗口已连接后台传感器，读数有效。'}
                    client = broker.SensorClient.join(plugin, session)
                    with cp._session_lock:
                        if cancelled():
                            return cancellation()
                        previous = cp._session
                        cp._session = {'id': session, 'path': plugin / 'sample.json',
                                       'process': broker.SharedSensorProcess(client), 'client': client}
                        client = None  # Session now owns the lease.
                    if previous is not None and previous.get('client') is not None:
                        previous['client'].close()
                    return {'status': 'already_started', 'session': session,
                            'message': '已连接后台传感器；本窗口的任务和读数状态独立。'}
            if attach_only:
                return {'status': 'requires_elevation',
                        'message': '后台传感器尚未启动；点击“授权并启动传感器”后处理 Windows 授权提示。'}
            elevate = not cp.is_administrator()
            if not explicit:
                return {'status': 'requires_elevation', 'message': '请点击传感器按钮授权；未自动请求权限。'}
            existing = cp._existing_coretemp()
            if existing is not None:
                return existing
            session = uuid.uuid4().hex
            runtime = broker.safe_path(root / session)
            runtime.mkdir(parents=True, exist_ok=False)
            for name, expected in entries.items():
                if cancelled():
                    return cancellation()
                target = broker.safe_path(runtime / name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as output, (source / name).open('rb') as original:
                    shutil.copyfileobj(original, output)
                if sha256_file(target) != expected.upper():
                    raise ValueError('后台传感器私有副本校验失败')
            cp._configure_runtime(runtime, entries['CoreTemp.ini'], show_window=False)
            _configure_background(runtime)
            plugin = runtime / 'Plugins/ImageArchiverBridge'
            with (plugin / 'bridge-session.json').open('x', encoding='utf-8') as stream:
                json.dump({'schema': 2, 'session': session, 'background': True}, stream)
            with (plugin / 'host.lease').open('xb') as stream:
                stream.write(b'1')
                stream.flush()
                os.fsync(stream.fileno())
            client = broker.SensorClient.join(plugin, session, preparing=True)
            if cancelled():
                return cancellation()
            existing = cp._existing_coretemp()
            if existing is not None:
                return existing
            broker.write_active(root, session, identity, 'preparing')
            # Only a known cancellation proves that a failed ShellExecute did
            # not create a host. Other failures retain 'preparing' and block
            # retries until the uncertain launch has been reviewed.
            if cancelled():
                broker.write_active(root, session, identity, 'not_launched')
                return cancellation()
            try:
                process = _launch(runtime / 'Core Temp64.exe', elevate)
            except ElevationCancelled:
                broker.write_active(root, session, identity, 'not_launched')
                return {'status': 'uac_cancelled', 'message': '已取消 Windows 授权，未自动重试；归档仍可正常使用。'}
            broker.write_active(root, session, identity, 'launched')
            with cp._session_lock:
                if cancelled():
                    return {'status': 'cancelled', 'message': '授权已返回，本窗口已释放传感器连接；私有采集组件将按客户生命周期正常退出。'}
                previous = cp._session
                cp._session = {'id': session, 'path': plugin / 'sample.json',
                               'process': process, 'client': client,
                               'started_at_monotonic': time.monotonic()}
                client = None
            if previous is not None and previous.get('client') is not None:
                previous['client'].close()
            return {'status': 'started', 'session': session, 'elevation_requested': elevate,
                    'message': '后台传感器已启动，等待隐藏状态及插件回调确认；归档主界面保持原权限。'}
    except cp._StartMutexError as exc:
        return {'status': exc.status, 'message': str(exc)}
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        return {'status': 'error', 'message': '后台传感器尚未确认，未重复启动：' + str(exc)}
    finally:
        if client is not None:
            client.close()
        cp._launch_lock.release()


def refresh_background_attachment() -> dict | None:
    """Follow a new ready generation only; never request UAC or stop a host.

    The monitor calls this after detecting missing/stale readings. A failed
    attachment leaves the old client in place. Only a successful replacement
    releases this window's old lease; other windows remain independent.
    """
    from . import coretemp_plugin as cp
    with cp._session_lock:
        current = cp._session
        request_epoch = _release_epoch
    if current is None or current.get('client') is None:
        return None
    try:
        pointer = broker.read_json(broker.broker_root() / 'active.json')
        if (type(pointer.get('protocol')) is not int or pointer['protocol'] != 1 or
                pointer.get('phase') != 'launched'):
            return None
        session = broker._session_id(pointer.get('session'))
        if current is not None and current.get('id') == session:
            return None
        return start_background_sensor(allow_elevation=False, attach_only=True,
                                       _expected_release_epoch=request_epoch)
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def release_background_sensor() -> None:
    """Close only this GUI's client lease; never control another process."""
    from . import coretemp_plugin as cp
    global _release_epoch
    client = None
    with cp._session_lock:
        # Advance even when a launch/join has not installed its client yet.
        _release_epoch += 1
        current = cp._session
        if current is not None and current.get('client') is not None:
            client = current['client']
            cp._session = None
    if client is not None:
        client.close()
