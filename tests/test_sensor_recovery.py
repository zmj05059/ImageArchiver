"""Recovery uses fixture generations only; no product process or UAC is run."""
import json
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from image_archiver import background_sensor as bg, coretemp_plugin as cp, sensor_broker as broker
from test_background_sensor import prepared, status, callback, SESSION


def old_generation(prepared, monkeypatch, *, live=False, state='error', supported=True):
    identity = bg._bundle(cp)[2]
    plugin = prepared.root / SESSION / 'Plugins/ImageArchiverBridge'
    plugin.mkdir(parents=True)
    (plugin / 'bridge-session.json').write_text(json.dumps({'schema': 2, 'session': SESSION, 'background': True}))
    (plugin / 'host.lease').write_bytes(b'1')
    (plugin / 'status.json').write_text(json.dumps(status(state=state, recovery_supported=supported, callback_id='b' * 32)))
    (plugin / 'sample.json').write_text(json.dumps(callback(timestamp_unix_ms=1)))
    broker.write_active(prepared.root, SESSION, identity, 'launched')
    monkeypatch.setattr(broker, 'lease_locked', lambda _: live)
    return plugin, identity


def install_old_client(plugin):
    client = SimpleNamespace(closed=False, ready=lambda: False)
    def close(): client.closed = True
    client.close = close
    current = {'id': SESSION, 'path': plugin / 'sample.json', 'client': client,
               'process': SimpleNamespace(poll=lambda: None)}
    cp._session = current
    return current, client


def test_only_explicit_click_can_replace_confirmed_exited_error_generation(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    original = {p.name: p.read_bytes() for p in plugin.iterdir()}
    old, client = install_old_client(plugin)
    assert bg.start_background_sensor(attach_only=True)['status'] == 'error'
    assert cp._session is old and not client.closed and not prepared.launches
    result = bg.start_background_sensor(allow_elevation=True)
    assert result['status'] == 'started' and result['session'] != SESSION
    assert len(prepared.launches) == 1 and prepared.launches[0][1] is True
    assert client.closed and cp._session['id'] == result['session']
    assert original == {p.name: p.read_bytes() for p in plugin.iterdir()}
    assert list(prepared.root.glob('active.previous-*'))


def test_exited_previous_bundle_is_validated_but_never_executed(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    broker.write_active(prepared.root, SESSION, 'c' * 64, 'launched')
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'started'
    assert prepared.launches[0][0].parent.name != SESSION


@pytest.mark.parametrize('change', ['bad_config', 'bad_session', 'bad_protocol', 'bad_hash', 'missing_lease', 'preparing'])
def test_unknown_or_uncertain_old_generation_never_relaunches(prepared, monkeypatch, change):
    plugin, identity = old_generation(prepared, monkeypatch)
    if change == 'bad_config':
        (plugin / 'bridge-session.json').write_text('{}')
    elif change == 'bad_session':
        (plugin / 'status.json').write_text(json.dumps(status(session='d' * 32, state='error')))
    elif change == 'bad_protocol':
        (plugin / 'status.json').write_text(json.dumps(status(protocol=True, state='error')))
    elif change == 'bad_hash':
        broker.write_active(prepared.root, SESSION, 'invalid', 'launched')
    elif change == 'missing_lease':
        # A retained directory with no proof of the old host's lease is ambiguous.
        (plugin / 'host.lease').rename(plugin / 'retained-host.lease')
    else:
        broker.write_active(prepared.root, SESSION, identity, 'preparing')
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'error'
    assert not prepared.launches


def test_fresh_external_host_guard_blocks_dead_generation_relaunch(prepared, monkeypatch):
    old_generation(prepared, monkeypatch)
    pointer = (prepared.root / 'active.json').read_bytes()
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: {'status': 'another_session_running'})
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'another_session_running'
    assert not prepared.launches
    assert (prepared.root / 'active.json').read_bytes() == pointer


def test_admin_also_requires_explicit_click_for_recovery(prepared, monkeypatch):
    old_generation(prepared, monkeypatch)
    monkeypatch.setattr(cp, 'is_administrator', lambda: True)
    assert bg.start_background_sensor()['status'] == 'error'
    assert not prepared.launches


def test_first_retained_live_process_does_not_mask_unhealthy_status(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True, supported=False)
    old, client = install_old_client(plugin)
    result = bg.start_background_sensor(allow_elevation=True)
    assert result['status'] == 'error'
    assert '不支持安全恢复' in result['message']
    assert cp._session is old and not client.closed and not prepared.launches


@pytest.fixture
def fake_gate(monkeypatch):
    class Gate:
        def __init__(self, *_, **__): pass
        def held(self): return nullcontext()
        def close(self): pass
    monkeypatch.setattr(broker, 'SessionGate', Gate)


def test_request_is_bound_to_callback_and_create_once(prepared, monkeypatch, fake_gate):
    plugin, identity = old_generation(prepared, monkeypatch, live=True)
    assert broker.request_recovery(plugin, SESSION, prepared.root, identity)
    path = plugin / 'recovery-request.json'
    first = path.read_bytes()
    request = json.loads(first)
    assert request['session'] == SESSION and request['expected_callback_id'] == 'b' * 32
    assert request['action'] == 'close_for_recovery'
    assert broker.request_recovery(plugin, SESSION, prepared.root, identity)
    assert path.read_bytes() == first
    request['requested_at_unix_ms'] = 1
    path.write_text(json.dumps(request))
    expired = path.read_bytes()
    with pytest.raises(OSError, match='已过期'):
        broker.request_recovery(plugin, SESSION, prepared.root, identity)
    assert path.read_bytes() == expired


@pytest.mark.parametrize('bad', [dict(callback_id='x'), dict(recovery_supported=False), dict(protocol=True), dict(session='c'*32)])
def test_invalid_recovery_identity_does_not_write_request(prepared, monkeypatch, fake_gate, bad):
    plugin, identity = old_generation(prepared, monkeypatch, live=True)
    value = status(state='error', callback_id='b'*32, recovery_supported=True)
    value.update(bad)
    (plugin / 'status.json').write_text(json.dumps(value))
    with pytest.raises((OSError, ValueError)):
        broker.request_recovery(plugin, SESSION, prepared.root, identity)
    assert not (plugin / 'recovery-request.json').exists()


def test_recovered_sample_under_gate_cancels_need_to_close(prepared, monkeypatch, fake_gate):
    plugin, identity = old_generation(prepared, monkeypatch, live=True, state='ready')
    (plugin / 'sample.json').write_text(json.dumps(callback()))
    assert broker.request_recovery(plugin, SESSION, prepared.root, identity) is False
    assert not (plugin / 'recovery-request.json').exists()


def test_cooperative_close_waits_for_lease_exit_then_new_uac(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True)
    old, client = install_old_client(plugin)
    def held(path):
        return not (plugin / 'recovery-request.json').exists()
    monkeypatch.setattr(broker, 'lease_locked', held)
    result = bg.start_background_sensor(allow_elevation=True)
    assert result['status'] == 'started'
    assert (plugin / 'recovery-request.json').exists()
    assert len(prepared.launches) == 1 and client.closed


def test_live_unresponsive_host_times_out_without_duplicate_launch(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True)
    old, client = install_old_client(plugin)
    ticks = iter([0, 0, 6])
    monkeypatch.setattr(bg.time, 'monotonic', lambda: next(ticks))
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'recovery_pending'
    assert not prepared.launches and cp._session is old and not client.closed


def test_cancel_during_recovery_never_relaunches(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True)
    old, client = install_old_client(plugin)
    cancel = threading.Event()
    original = broker.request_recovery
    def request(*args):
        result = original(*args)
        cancel.set()
        return result
    monkeypatch.setattr(broker, 'request_recovery', request)
    assert bg.start_background_sensor(allow_elevation=True, cancel_event=cancel)['status'] == 'cancelled'
    assert not prepared.launches and cp._session is old and not client.closed


def test_new_ready_generation_reattaches_without_new_uac(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    new_id = 'e' * 32
    new_plugin = prepared.root / new_id / 'Plugins/ImageArchiverBridge'
    new_plugin.mkdir(parents=True)
    (new_plugin / 'host.lease').write_bytes(b'1')
    (new_plugin / 'status.json').write_text(json.dumps(status(session=new_id)))
    (new_plugin / 'sample.json').write_text(json.dumps(callback(session=new_id)))
    broker.write_active(prepared.root, new_id, bg._bundle(cp)[2], 'launched')
    monkeypatch.setattr(broker, 'lease_locked', lambda _: True)
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: pytest.fail('Attach never runs process launch guard'))
    assert bg.refresh_background_attachment()['status'] == 'already_started'
    assert cp._session['id'] == new_id and client.closed and not prepared.launches


def test_unready_new_generation_keeps_own_old_lease(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    broker.write_active(prepared.root, 'e' * 32, bg._bundle(cp)[2], 'launched')
    result = bg.refresh_background_attachment()
    assert result['status'] == 'recovery_required'
    assert cp._session is old and not client.closed and not prepared.launches


def test_same_generation_refresh_never_scans_bundle_or_probes_lease(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    monkeypatch.setattr(bg, '_bundle', lambda *_: pytest.fail('No bundle scan on stable generation'))
    monkeypatch.setattr(broker, 'lease_locked', lambda *_: pytest.fail('No lease probe on stable generation'))
    assert bg.refresh_background_attachment() is None
    assert cp._session is old and not client.closed


def test_late_external_host_guard_retains_new_preparation_and_old_pointer(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    pointer = (prepared.root / 'active.json').read_bytes()
    guards = iter([None, {'status': 'another_session_running'}])
    monkeypatch.setattr(cp, '_existing_coretemp', lambda: next(guards))
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'another_session_running'
    assert not prepared.launches and prepared.clients[0].closed
    assert (prepared.root / 'active.json').read_bytes() == pointer
    assert len([p for p in prepared.root.iterdir() if p.is_dir()]) == 2


def test_other_window_winning_start_mutex_prevents_a_second_request(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch, live=True)
    class Busy:
        def __enter__(self): raise cp._StartMutexError('startup_busy', 'Another window is recovering')
        def __exit__(self, *_): pass
    monkeypatch.setattr(cp, '_start_mutex', Busy)
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'startup_busy'
    assert not prepared.launches and not (plugin / 'recovery-request.json').exists()


def test_retained_but_stale_sample_is_not_reported_as_connected(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True, state='ready', supported=False)
    old, client = install_old_client(plugin)
    client.ready = lambda: True
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'error'
    assert not prepared.launches and cp._session is old


def test_new_generation_uac_cancellation_keeps_original_failure_evidence(prepared, monkeypatch):
    from image_archiver.sensor_elevation import ElevationCancelled
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    original = (plugin / 'status.json').read_bytes()
    def cancel(*_): raise ElevationCancelled()
    monkeypatch.setattr(bg, '_launch', cancel)
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'uac_cancelled'
    assert cp._session is old and not client.closed
    assert (plugin / 'status.json').read_bytes() == original
    assert broker.read_json(prepared.root / 'active.json')['phase'] == 'not_launched'
    assert prepared.clients[0].closed
    assert bg.refresh_background_attachment() is None


def test_unhealthy_automatic_attempt_never_writes_recovery_request(prepared, monkeypatch, fake_gate):
    plugin, _ = old_generation(prepared, monkeypatch, live=True)
    assert bg.start_background_sensor(allow_elevation=True, attach_only=True)['status'] == 'recovery_required'
    assert not (plugin / 'recovery-request.json').exists() and not prepared.launches


def test_request_refuses_changed_active_pointer_under_gate(prepared, monkeypatch, fake_gate):
    plugin, identity = old_generation(prepared, monkeypatch, live=True)
    broker.write_active(prepared.root, 'd' * 32, identity, 'launched')
    with pytest.raises(OSError, match='已切换'):
        broker.request_recovery(plugin, SESSION, prepared.root, identity)
    assert not (plugin / 'recovery-request.json').exists()


def test_native_publication_pending_state_is_recoverable_only_by_click(prepared, monkeypatch, fake_gate):
    plugin, identity = old_generation(prepared, monkeypatch, live=True, state='publication_pending')
    assert bg.start_background_sensor(attach_only=True)['status'] == 'recovery_required'
    assert not (plugin / 'recovery-request.json').exists()
    assert broker.request_recovery(plugin, SESSION, prepared.root, identity) is True


def test_generation_attachment_failure_preserves_previous_session(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    new_id = 'e' * 32
    new_plugin = prepared.root / new_id / 'Plugins/ImageArchiverBridge'
    new_plugin.mkdir(parents=True)
    (new_plugin / 'host.lease').write_bytes(b'1')
    (new_plugin / 'status.json').write_text(json.dumps(status(session=new_id)))
    (new_plugin / 'sample.json').write_text(json.dumps(callback(session=new_id)))
    broker.write_active(prepared.root, new_id, bg._bundle(cp)[2], 'launched')
    monkeypatch.setattr(broker, 'lease_locked', lambda _: True)
    def fail(*_, **__): raise OSError('Synthetic join failure')
    monkeypatch.setattr(broker.SensorClient, 'join', fail)
    assert bg.refresh_background_attachment()['status'] == 'error'
    assert cp._session is old and not client.closed and not prepared.launches


def ready_replacement(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch)
    old, client = install_old_client(plugin)
    new_id = 'e' * 32
    new_plugin = prepared.root / new_id / 'Plugins/ImageArchiverBridge'
    new_plugin.mkdir(parents=True)
    (new_plugin / 'host.lease').write_bytes(b'1')
    (new_plugin / 'status.json').write_text(json.dumps(status(session=new_id)))
    (new_plugin / 'sample.json').write_text(json.dumps(callback(session=new_id)))
    broker.write_active(prepared.root, new_id, bg._bundle(cp)[2], 'launched')
    monkeypatch.setattr(broker, 'lease_locked', lambda _: True)
    return old, client


def paused_thread_call(call):
    results, errors = [], []
    def work():
        try:
            results.append(call())
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    return worker, results, errors


@pytest.mark.parametrize('pause_at', ['pointer_snapshot', 'client_join'])
def test_release_during_refresh_never_resurrects_this_window(prepared, monkeypatch, pause_at):
    old, old_client = ready_replacement(prepared, monkeypatch)
    other_client = broker.SensorClient.join(old['path'].parent, SESSION)
    entered, proceed = threading.Event(), threading.Event()
    if pause_at == 'client_join':
        original = broker.SensorClient.join
        def join(*args, **kwargs):
            client = original(*args, **kwargs)
            entered.set()
            if not proceed.wait(5):
                raise AssertionError('Synthetic join barrier was not released')
            return client
        monkeypatch.setattr(broker.SensorClient, 'join', join)
    else:
        original = broker.read_json
        def read(path):
            value = original(path)
            if path.name == 'active.json' and not entered.is_set():
                entered.set()
                if not proceed.wait(5):
                    raise AssertionError('Synthetic pointer barrier was not released')
            return value
        monkeypatch.setattr(broker, 'read_json', read)
    worker, results, errors = paused_thread_call(bg.refresh_background_attachment)
    try:
        assert entered.wait(5)
        bg.release_background_sensor()
        assert cp._session is None and old_client.closed
    finally:
        proceed.set()
        worker.join(5)
    assert not worker.is_alive() and not errors
    assert results[0]['status'] == 'cancelled'
    assert cp._session is None and old_client.closed and not prepared.launches
    assert not other_client.closed
    assert all(client.closed for client in prepared.clients if client is not other_client)
    # A later user request gets a new release epoch and remains usable.
    assert bg.start_background_sensor(allow_elevation=True)['status'] == 'already_started'
    assert cp._session is not None and not other_client.closed


@pytest.mark.parametrize('had_previous_client', [False, True])
def test_release_during_explicit_launch_return_never_installs_new_client(prepared, monkeypatch, had_previous_client):
    old_client = None
    if had_previous_client:
        plugin, _ = old_generation(prepared, monkeypatch)
        _, old_client = install_old_client(plugin)
    entered, proceed = threading.Event(), threading.Event()
    original = bg._launch
    def launch(*args):
        result = original(*args)
        entered.set()
        if not proceed.wait(5):
            raise AssertionError('Synthetic launch barrier was not released')
        return result
    monkeypatch.setattr(bg, '_launch', launch)
    worker, results, errors = paused_thread_call(lambda: bg.start_background_sensor(allow_elevation=True))
    try:
        assert entered.wait(5)
        bg.release_background_sensor()
        assert cp._session is None
    finally:
        proceed.set()
        worker.join(5)
    assert not worker.is_alive() and not errors
    assert results[0]['status'] == 'cancelled' and cp._session is None
    assert len(prepared.launches) == 1 and all(client.closed for client in prepared.clients)
    assert old_client is None or old_client.closed
    # The already-returned fake host is never killed or marked unlaunched.
    assert broker.read_json(prepared.root / 'active.json')['phase'] == 'launched'


def test_explicit_cancel_event_during_attach_closes_only_uncommitted_client(prepared, monkeypatch):
    old, old_client = ready_replacement(prepared, monkeypatch)
    cancel = threading.Event()
    original = broker.SensorClient.join
    def join(*args, **kwargs):
        client = original(*args, **kwargs)
        cancel.set()
        return client
    monkeypatch.setattr(broker.SensorClient, 'join', join)
    result = bg.start_background_sensor(allow_elevation=True, cancel_event=cancel)
    assert result['status'] == 'cancelled'
    assert cp._session is old and not old_client.closed
    assert len(prepared.clients) == 1 and prepared.clients[0].closed
    assert not prepared.launches


def test_refresh_without_an_existing_client_is_inert(prepared, monkeypatch):
    monkeypatch.setattr(broker, 'broker_root', lambda: pytest.fail('Released windows do not inspect broker'))
    assert bg.refresh_background_attachment() is None
    assert not prepared.clients and not prepared.launches


@pytest.mark.parametrize('status_callback', [None, True, '', 'b' * 31, 'c' * 32, 'B' * 32])
def test_sample_health_refuses_missing_malformed_or_mismatched_callback(prepared, monkeypatch, status_callback):
    plugin, _ = old_generation(prepared, monkeypatch, live=True, state='ready')
    (plugin / 'sample.json').write_text(json.dumps(callback()))
    value = status(recovery_supported=True, callback_id=status_callback)
    (plugin / 'status.json').write_text(json.dumps(value))
    with pytest.raises(ValueError, match='回调代次'):
        broker.sample_ready(plugin, SESSION)
    assert bg.start_background_sensor(attach_only=True)['status'] == 'recovery_required'
    assert not prepared.clients and not prepared.launches


@pytest.mark.parametrize('new_host', [False, True])
def test_sample_health_accepts_legacy_or_matching_callback(prepared, monkeypatch, new_host):
    plugin, _ = old_generation(prepared, monkeypatch, live=True, state='ready')
    value = status()
    if new_host:
        value.update(recovery_supported=True, callback_id='b' * 32)
    (plugin / 'status.json').write_text(json.dumps(value))
    (plugin / 'sample.json').write_text(json.dumps(callback()))
    assert broker.sample_ready(plugin, SESSION)


def test_new_host_cannot_omit_callback_identity(prepared, monkeypatch):
    plugin, _ = old_generation(prepared, monkeypatch, live=True, state='ready')
    (plugin / 'sample.json').write_text(json.dumps(callback()))
    with pytest.raises(ValueError, match='回调代次'):
        broker.sample_ready(plugin, SESSION, status_value=status(recovery_supported=True))


def test_recovery_gate_does_not_treat_previous_callback_as_current_health(prepared, monkeypatch, fake_gate):
    plugin, identity = old_generation(prepared, monkeypatch, live=True, state='ready')
    (plugin / 'sample.json').write_text(json.dumps(callback(callback_id='c' * 32)))
    assert broker.request_recovery(plugin, SESSION, prepared.root, identity)
    assert broker.read_json(plugin / 'recovery-request.json')['expected_callback_id'] == 'b' * 32
