"""Sampler integration using saved synthetic callbacks, never a live broker."""
import json
from types import SimpleNamespace

import pytest

from image_archiver import background_sensor as bg, coretemp_plugin as cp
from test_coretemp_plugin_271 import packet


def attachment(path, session='a' * 32, ready=True):
    return {'id': session, 'path': path,
            'process': SimpleNamespace(poll=lambda: None),
            'client': SimpleNamespace(ready=lambda: ready)}


def write_packet(path, session='a' * 32, sequence=1, callback_id='b' * 32, *, write_status=True):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(packet(session=session, sequence=sequence,
                                     callback_id=callback_id)), encoding='utf-8')
    if write_status:
        status = dict(protocol=1, session=session, state='ready', sequence=1,
                      timestamp_unix_ms=1_000_000, active_clients=2,
                      window_hidden_requested=True, close_requested=False,
                      recovery_supported=True, callback_id=callback_id)
        (path.parent / 'status.json').write_text(json.dumps(status), encoding='utf-8')


@pytest.fixture
def isolated(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(cp.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(cp.time, 'time_ns', lambda: 1_001_000_000_000)
    monkeypatch.setattr(cp, '_session', None)
    calls = []
    monkeypatch.setattr(bg, 'refresh_background_attachment', lambda: calls.append(clock[0]))
    return clock, calls


def test_following_ready_replacement_accepts_new_generation_sequence(tmp_path, monkeypatch, isolated):
    clock, calls = isolated
    old, new = tmp_path / 'old' / 'sample.json', tmp_path / 'new' / 'sample.json'
    write_packet(old, sequence=500)
    write_packet(new, session='c' * 32)
    monkeypatch.setattr(cp, '_session', attachment(old))
    reader = cp.CoreTempReader()
    assert reader.sample()['coretemp_sequence'] == 500
    def replace():
        calls.append(clock[0])
        cp._session = attachment(new, session='c' * 32)
    monkeypatch.setattr(bg, 'refresh_background_attachment', replace)
    clock[0] = 102
    result = reader.sample()
    assert result['coretemp_sequence'] == 1
    assert result['coretemp_temperature_c'] == 61
    assert reader._last_session == ('c' * 32, 'b' * 32)


def test_attachment_check_throttled_across_callback_generation_reset(tmp_path, monkeypatch, isolated):
    clock, calls = isolated
    path = tmp_path / 'sample.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    reader = cp.CoreTempReader()
    reader.sample()
    clock[0] = 100.5
    write_packet(path, callback_id='c' * 32)
    reader.sample()
    clock[0] = 101.9
    reader.sample()
    assert calls == [100]
    clock[0] = 102
    reader.sample()
    assert calls == [100, 102]


def test_absent_or_legacy_attachment_never_checks_real_broker(tmp_path, monkeypatch, isolated):
    _, calls = isolated
    assert cp.CoreTempReader().sample()['coretemp_status'] == 'unavailable'
    path = tmp_path / 'legacy.json'
    write_packet(path)
    legacy = attachment(path)
    legacy.pop('client')
    monkeypatch.setattr(cp, '_session', legacy)
    assert cp.CoreTempReader().sample()['coretemp_status'] == 'available'
    assert not calls


def test_explicit_sample_path_does_not_refresh_global_attachment(tmp_path, monkeypatch, isolated):
    _, calls = isolated
    path = tmp_path / 'explicit.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    assert cp.CoreTempReader(path=path, session='a' * 32).sample()['coretemp_status'] == 'available'
    assert not calls


@pytest.mark.parametrize('failed_refresh', [False, True])
def test_unready_host_clears_old_values_after_refresh_failure(tmp_path, monkeypatch, isolated, failed_refresh):
    clock, _ = isolated
    path = tmp_path / 'sample.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    reader = cp.CoreTempReader()
    assert reader.sample()['coretemp_temperature_c'] == 61
    monkeypatch.setattr(cp, '_session', attachment(path, ready=False))
    if failed_refresh:
        def denied(): raise PermissionError('synthetic denied')
        monkeypatch.setattr(bg, 'refresh_background_attachment', denied)
    clock[0] = 102
    result = reader.sample()
    assert result['coretemp_status'] == 'unavailable'
    assert result['coretemp_temperature_c'] is None
    assert result['cpu_vid_v'] is None and result['cpu_frequency_mhz'] is None


def test_release_during_refresh_yields_unavailable_without_reading_old_callback(tmp_path, monkeypatch, isolated):
    path = tmp_path / 'sample.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    monkeypatch.setattr(bg, 'refresh_background_attachment', lambda: setattr(cp, '_session', None))
    result = cp.CoreTempReader().sample()
    assert result['coretemp_status'] == 'unavailable'
    assert result['coretemp_temperature_c'] is None


def test_new_start_status_rejects_old_callback_and_recovers_with_matching_packet(tmp_path, monkeypatch, isolated):
    path = tmp_path / 'sample.json'
    write_packet(path, sequence=500)
    monkeypatch.setattr(cp, '_session', attachment(path))
    reader = cp.CoreTempReader()
    assert reader.sample()['coretemp_temperature_c'] == 61
    status_path = tmp_path / 'status.json'
    status = json.loads(status_path.read_bytes())
    status['callback_id'] = 'c' * 32
    status_path.write_text(json.dumps(status))
    result = reader.sample()
    assert result['coretemp_status'] == 'invalid_data'
    assert result['coretemp_temperature_c'] is None
    assert result['cpu_vid_v'] is None and result['cpu_frequency_mhz'] is None
    write_packet(path, sequence=1, callback_id='c' * 32, write_status=False)
    assert reader.sample()['coretemp_temperature_c'] == 61
    assert reader._last_sequence == 1


@pytest.mark.parametrize('state', ['error', 'draining', 'publication_pending'])
def test_status_changes_after_client_check_clear_display(tmp_path, monkeypatch, isolated, state):
    path = tmp_path / 'sample.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    status_path = tmp_path / 'status.json'
    status = json.loads(status_path.read_bytes())
    status['state'] = state
    status_path.write_text(json.dumps(status))
    result = cp.CoreTempReader().sample()
    assert result['coretemp_status'] == 'invalid_data'
    assert result['coretemp_temperature_c'] is None


def test_slow_status_read_cannot_extend_callback_freshness(tmp_path, monkeypatch, isolated):
    from image_archiver import sensor_broker as broker
    path = tmp_path / 'sample.json'
    write_packet(path)
    monkeypatch.setattr(cp, '_session', attachment(path))
    wall = [1_001_000_000_000]
    monkeypatch.setattr(cp.time, 'time_ns', lambda: wall[0])
    original = broker.read_json
    def delayed_status(p):
        value = original(p)
        wall[0] = 1_011_000_000_000
        value['timestamp_unix_ms'] = wall[0] // 1_000_000
        return value
    monkeypatch.setattr(broker, 'read_json', delayed_status)
    result = cp.CoreTempReader().sample()
    assert result['coretemp_status'] in ('stale', 'invalid_data')
    assert result['coretemp_temperature_c'] is None
    assert result['cpu_vid_v'] is None and result['cpu_frequency_mhz'] is None
