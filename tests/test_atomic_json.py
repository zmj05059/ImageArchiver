import os
import ctypes
from pathlib import Path

import pytest

from image_archiver.atomic_json import open_shared_binary, read_shared_bytes


def replace_like_native_publisher(staged, target):
    # .NET File.Replace uses ReplaceFile, while Python os.replace uses a
    # different Win32 rename API with different open-handle behavior.
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                wintypes.LPCWSTR, wintypes.DWORD,
                                ctypes.c_void_p, ctypes.c_void_p]
    api.ReplaceFileW.restype = wintypes.BOOL
    if not api.ReplaceFileW(str(target), str(staged), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def test_bounded_read_keeps_caller_oversize_detection(tmp_path):
    path = tmp_path / 'packet.json'
    path.write_bytes(b'x' * 100)
    assert read_shared_bytes(path, 17) == b'x' * 17
    assert read_shared_bytes(path, 0) == b''


@pytest.mark.parametrize('limit', [-1, True, 16 * 1024 * 1024 + 1, '4'])
def test_invalid_bound_fails_before_open(tmp_path, limit):
    with pytest.raises(ValueError):
        read_shared_bytes(tmp_path / 'missing', limit)


def test_missing_json_is_not_treated_as_empty(tmp_path):
    with pytest.raises(OSError):
        read_shared_bytes(tmp_path / 'missing.json', 64)


@pytest.mark.skipif(os.name != 'nt', reason='Windows sharing contract')
def test_crt_reader_blocks_atomic_replacement_on_windows(tmp_path):
    target, staged = tmp_path / 'status.json', tmp_path / 'next.json'
    target.write_bytes(b'{"sequence":1}')
    staged.write_bytes(b'{"sequence":2}')
    with target.open('rb') as stream:
        with pytest.raises(OSError) as failure:
            replace_like_native_publisher(staged, target)
        assert failure.value.winerror in (5, 32, 33)
        assert stream.read() == b'{"sequence":1}'
        assert staged.read_bytes() == b'{"sequence":2}'
    replace_like_native_publisher(staged, target)
    assert target.read_bytes() == b'{"sequence":2}'


@pytest.mark.skipif(os.name != 'nt', reason='Windows sharing contract')
def test_two_shared_readers_keep_old_complete_snapshot_during_replace(tmp_path):
    target, staged = tmp_path / 'status.json', tmp_path / 'next.json'
    target.write_bytes(b'{"sequence":1}')
    staged.write_bytes(b'{"sequence":2}')
    with open_shared_binary(target) as first, open_shared_binary(target) as second:
        replace_like_native_publisher(staged, target)
        assert first.read() == b'{"sequence":1}'
        assert second.read() == b'{"sequence":1}'
        assert read_shared_bytes(target, 1024) == b'{"sequence":2}'


def test_reader_closes_handle_when_caller_raises(tmp_path):
    target = tmp_path / 'sample.json'
    target.write_bytes(b'{}')
    with pytest.raises(RuntimeError):
        with open_shared_binary(target) as stream:
            raise RuntimeError('synthetic')
    assert stream.closed


@pytest.mark.skipif(os.name != 'nt', reason='Windows broker publication contract')
def test_broker_pointer_publishes_while_two_monitor_readers_hold_old_snapshot(tmp_path):
    import json
    from image_archiver.sensor_broker import write_active, read_json
    write_active(tmp_path, 'a' * 32, 'b' * 64, 'preparing')
    pointer = tmp_path / 'active.json'
    with open_shared_binary(pointer) as first, open_shared_binary(pointer) as second:
        write_active(tmp_path, 'a' * 32, 'b' * 64, 'launched')
        assert json.loads(first.read())['phase'] == 'preparing'
        assert json.loads(second.read())['phase'] == 'preparing'
        assert read_json(pointer)['phase'] == 'launched'
    backups = list(tmp_path.glob('active.previous-*.json'))
    assert len(backups) == 1
    assert json.loads(backups[0].read_bytes())['phase'] == 'preparing'


@pytest.mark.skipif(os.name != 'nt', reason='Windows replacement sharing contract')
def test_publisher_retains_old_and_staged_data_on_persistent_sharing_conflict(tmp_path):
    import json
    from image_archiver.atomic_json import write_shared_json
    target = tmp_path / 'active.json'
    write_shared_json(target, {'phase': 'preparing'})
    with target.open('rb'):
        with pytest.raises(OSError) as failure:
            write_shared_json(target, {'phase': 'launched'})
    assert failure.value.winerror in (32, 33)
    assert json.loads(target.read_bytes())['phase'] == 'preparing'
    pending = list(tmp_path.glob('active.json.pending-*'))
    assert len(pending) == 1 and json.loads(pending[0].read_bytes())['phase'] == 'launched'


@pytest.mark.skipif(os.name != 'nt', reason='Windows replacement sharing contract')
def test_publisher_recovers_when_short_lived_conflicting_reader_closes(tmp_path, monkeypatch):
    from image_archiver import atomic_json
    target = tmp_path / 'active.json'
    atomic_json.write_shared_json(target, {'sequence': 1})
    sleeps = []
    with target.open('rb') as old:
        def release(delay):
            sleeps.append(delay)
            old.close()
        monkeypatch.setattr(atomic_json.time, 'sleep', release)
        atomic_json.write_shared_json(target, {'sequence': 2})
    assert sleeps == [.02]
    assert b'2' in target.read_bytes()


def test_publisher_rejects_oversize_without_touching_existing_snapshot(tmp_path):
    from image_archiver.atomic_json import write_shared_json
    path = tmp_path / 'active.json'
    path.write_bytes(b'old')
    with pytest.raises(ValueError):
        write_shared_json(path, {'large': 'x' * 4096})
    assert path.read_bytes() == b'old'
    assert list(tmp_path.iterdir()) == [path]
