"""Synthetic background protocol and launch lifecycle; never run a sensor/UAC."""
import json
import os
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from image_archiver import background_sensor as bg, coretemp_plugin as cp, sensor_broker as broker
from image_archiver.sensor_elevation import ElevationCancelled
from image_archiver.util import sha256_file

SESSION = 'a' * 32


def status(**changes):
    value = dict(protocol=1, session=SESSION, state='ready', sequence=1,
                 timestamp_unix_ms=time.time_ns() // 1000000, active_clients=1,
                 window_hidden_requested=True, close_requested=False)
    value.update(changes)
    return value


def callback(**changes):
    value = dict(protocol=1, session=SESSION, callback_id='b' * 32, sequence=1,
                 timestamp_unix_ms=time.time_ns() // 1000000, status='available',
                 cpus=1, cores=1, version=1, temperature=[55], tjmax=[100],
                 fahrenheit=False, delta=False, power_supported=False, tdp_supported=False)
    value.update(changes)
    return value


@pytest.mark.parametrize('changes', [dict(protocol=True), dict(state='draining'),
    dict(session='b' * 32), dict(window_hidden_requested=False), dict(close_requested=True),
    dict(sequence=True), dict(active_clients=0), dict(active_clients=17),
    dict(timestamp_unix_ms=1), dict(sequence=0)])
def test_invalid_or_unready_status_fails_closed(changes):
    with pytest.raises((ValueError, OSError)):
        broker.validate_status(status(**changes), SESSION)


@pytest.mark.parametrize('terminal', ['draining', 'stopped'])
def test_previous_bundle_can_retire_after_confirmed_host_exit(tmp_path, monkeypatch, terminal):
    broker.write_active(tmp_path, SESSION, 'OLD', 'launched')
    plugin = tmp_path / SESSION / 'Plugins/ImageArchiverBridge'
    plugin.mkdir(parents=True)
    (plugin / 'host.lease').write_bytes(b'1')
    (plugin / 'status.json').write_text(json.dumps(status(state=terminal)))
    monkeypatch.setattr(broker, 'lease_locked', lambda _: False)
    assert broker.active_record(tmp_path, 'NEW') is None
    monkeypatch.setattr(broker, 'lease_locked', lambda _: True)
    with pytest.raises(OSError, match='版本不同'):
        broker.active_record(tmp_path, 'NEW')


def test_ambiguous_or_abnormal_exit_is_not_retried(tmp_path, monkeypatch):
    broker.write_active(tmp_path, SESSION, 'X', 'preparing')
    with pytest.raises(OSError, match='尚未确认'):
        broker.active_record(tmp_path, 'X')
    broker.write_active(tmp_path, SESSION, 'X', 'launched')
    plugin = tmp_path / SESSION / 'Plugins/ImageArchiverBridge'
    plugin.mkdir(parents=True)
    (plugin / 'host.lease').write_bytes(b'1')
    (plugin / 'status.json').write_text(json.dumps(status()))
    monkeypatch.setattr(broker, 'lease_locked', lambda _: False)
    with pytest.raises(OSError, match='异常退出'):
        broker.active_record(tmp_path, 'X')
    broker.write_active(tmp_path, SESSION, 'X', 'not_launched')
    assert broker.active_record(tmp_path, 'OTHER') is None
    assert len(list(tmp_path.glob('active.previous-*.json'))) == 2


def test_pointer_backup_read_is_bounded_and_never_overwrites_large_record(tmp_path):
    pointer = tmp_path / 'active.json'
    pointer.write_bytes(b'x' * (broker.MAX_JSON_BYTES + 1))
    with pytest.raises(ValueError, match='过大'):
        broker.write_active(tmp_path, SESSION, 'X', 'preparing')
    assert pointer.stat().st_size == broker.MAX_JSON_BYTES + 1
    assert not list(tmp_path.glob('active.previous-*'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows lease API')
def test_attachment_cannot_recreate_a_missing_admission_gate(tmp_path):
    import uuid
    session = uuid.uuid4().hex
    (tmp_path / 'host.lease').write_bytes(b'1')
    (tmp_path / 'status.json').write_text(json.dumps(status(session=session)))
    with pytest.raises(OSError):
        broker.SensorClient.join(tmp_path, session)
    assert not (tmp_path / 'clients').exists()
    with pytest.raises(OSError):
        broker.SessionGate(session)


@pytest.mark.skipif(os.name != 'nt', reason='Windows lease API')
def test_clients_hold_independent_leases_and_close_does_not_close_other_client(tmp_path):
    import msvcrt
    (tmp_path / 'host.lease').write_bytes(b'1')
    with (tmp_path / 'host.lease').open('r+b', buffering=0) as host:
        msvcrt.locking(host.fileno(), msvcrt.LK_NBLCK, 1)
        first = broker.SensorClient.join(tmp_path, SESSION, preparing=True)
        second = None
        try:
            (tmp_path / 'status.json').write_text(json.dumps(status()))
            second = broker.SensorClient.join(tmp_path, SESSION)
            assert first.ready() and second.ready()
            first.close()
            assert not broker.lease_locked(tmp_path / 'clients' / (first.client_id + '.lease'))
            assert second.ready()
            assert broker.lease_locked(tmp_path / 'clients' / (second.client_id + '.lease'))
            (tmp_path / 'status.json').write_text(json.dumps(status(state='draining')))
            with pytest.raises(OSError):
                broker.SensorClient.join(tmp_path, SESSION)
        finally:
            first.close()
            if second is not None:
                second.close()
        assert len(list((tmp_path / 'clients').iterdir())) == 2  # Historical leases retained.


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    resource = tmp_path / 'resources'
    source = resource / 'tools/coretemp-background'
    for name in cp.REQUIRED_BUNDLE_FILES:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b'synthetic, never execute')
    (source / 'CoreTemp.ini').write_text('[General]\nPlugins=1;\n[Display]\nFahr=0;\n')
    entries = {name: sha256_file(source / name) for name in cp.REQUIRED_BUNDLE_FILES}
    (source / 'bundle.lock.json').write_text(json.dumps({'purpose': 'background_sensor_v2', 'files': entries}))
    root = tmp_path / 'broker'
    clients, launches = [], []

    class Client:
        def __init__(self, plugin, session, **kwargs):
            self.plugin, self.session, self.closed = plugin, session, False
            clients.append(self)

        def close(self): self.closed = True
        def ready(self): return not self.closed

    def launch(executable, elevate):
        launches.append((executable, elevate))
        plugin = executable.parent / 'Plugins/ImageArchiverBridge'
        session = executable.parent.name
        (plugin / 'status.json').write_text(json.dumps(status(session=session)))
        (plugin / 'sample.json').write_text(json.dumps(callback(session=session)))
        return SimpleNamespace(pid=123, poll=lambda: None)

    monkeypatch.setattr(bg, 'resource_root', lambda: resource)
    monkeypatch.setattr(broker, 'broker_root', lambda: root)
    monkeypatch.setattr(broker.SensorClient, 'join', Client)
    monkeypatch.setattr(cp, '_session', None)
    monkeypatch.setattr(cp, '_launch_lock', threading.Lock())
    monkeypatch.setattr(cp, '_start_mutex', nullcontext)
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: None)
    monkeypatch.setattr(cp, 'is_administrator', lambda: False)
    monkeypatch.setattr(bg, '_launch', launch)
    monkeypatch.setattr(broker, 'lease_locked', lambda _: True)
    yield SimpleNamespace(root=root, source=source, entries=entries, clients=clients, launches=launches)
    bg.release_background_sensor()


def test_start_prepares_private_background_configuration_and_keeps_sealed_source(prepared):
    result = bg.start_background_sensor(allow_elevation=True)
    assert result['status'] == 'started'
    exe, elevated = prepared.launches[0]
    assert elevated and exe.name == 'Core Temp64.exe'
    runtime = exe.parent
    plugin = runtime / 'Plugins/ImageArchiverBridge'
    assert (plugin / 'host.lease').read_bytes() == b'1'
    assert json.loads((plugin / 'bridge-session.json').read_text()) == {
        'schema': 2, 'session': result['session'], 'background': True}
    ini = (runtime / 'CoreTemp.ini').read_text()
    assert 'Minimized=1;' in ini and 'CloseToSystray=0;' in ini and 'HideTaskbarButton=1;' in ini
    assert all(sha256_file(prepared.source / name) == value for name, value in prepared.entries.items())
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'already_started'
    assert len(prepared.launches) == 1
    bg.release_background_sensor()
    assert prepared.clients[0].closed and cp._session is None


def test_automatic_attach_does_not_launch_or_request_uac(prepared):
    assert bg.start_background_sensor(attach_only=True)['status'] == 'requires_elevation'
    assert not prepared.launches and not prepared.clients
    assert not prepared.root.exists()
    assert bg.start_background_sensor()['status'] == 'requires_elevation'
    assert not prepared.root.exists()


def test_existing_broker_attach_needs_no_process_query_or_uac(prepared, monkeypatch):
    plugin = prepared.root / SESSION / 'Plugins/ImageArchiverBridge'
    plugin.mkdir(parents=True)
    (plugin / 'status.json').write_text(json.dumps(status()))
    (plugin / 'sample.json').write_text(json.dumps(callback()))
    monkeypatch.setattr(broker, 'active_record', lambda *_, **__: (plugin, SESSION))
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: pytest.fail('Do not query or control an existing host'))
    assert bg.start_background_sensor(attach_only=True)['status'] == 'already_started'
    assert not prepared.launches
    assert isinstance(cp._session['process'], broker.SharedSensorProcess)
    assert cp._session['client'] is prepared.clients[0]


def test_cancelled_uac_releases_client_and_allows_only_explicit_retry(prepared, monkeypatch):
    def cancel(*_): raise ElevationCancelled()
    monkeypatch.setattr(bg, '_launch', cancel)
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'uac_cancelled'
    assert prepared.clients[0].closed and cp._session is None
    assert json.loads((prepared.root / 'active.json').read_text())['phase'] == 'not_launched'
    assert bg.start_background_sensor(attach_only=True)['status'] == 'requires_elevation'


def test_uncertain_launch_failure_is_preserved_and_blocks_second_launch(prepared, monkeypatch):
    calls = []
    def fail(*_):
        calls.append(1)
        raise OSError('launch returned no identity')
    monkeypatch.setattr(bg, '_launch', fail)
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'error'
    assert json.loads((prepared.root / 'active.json').read_text())['phase'] == 'preparing'
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'error'
    assert calls == [1] and prepared.clients[0].closed


def test_late_consent_after_window_close_releases_own_client(prepared, monkeypatch):
    cancel = threading.Event()
    def launch(*_):
        cancel.set()
        bg.release_background_sensor()
        return SimpleNamespace(pid=123, poll=lambda: None)
    monkeypatch.setattr(bg, '_launch', launch)
    assert bg.start_background_sensor(allow_elevation=True, cancel_event=cancel)['status'] == 'cancelled'
    assert prepared.clients[0].closed and cp._session is None


@pytest.mark.parametrize('error', [OSError('not hidden'), ValueError('broken status'), TypeError('bad type')])
def test_first_launch_and_attached_readers_reject_unready_or_bad_status(prepared, error):
    bg.start_background_sensor(allow_elevation=True)
    def bad(): raise error
    cp._session['client'].ready = bad
    reader = cp.CoreTempReader()
    for _ in range(2):
        result = reader.sample()
        assert result['cpu_vid_v'] is None and result['coretemp_temperature_c'] is None
        assert result['coretemp_status'] == 'unavailable'
    cp._session['process'] = broker.SharedSensorProcess(cp._session['client'])
    assert reader.sample()['coretemp_status'] == 'unavailable'


def test_external_coretemp_is_never_adopted_or_relaunched(prepared, monkeypatch):
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: {'status': 'another_session_running'})
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'another_session_running'
    assert not prepared.launches and not prepared.clients
