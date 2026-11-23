from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from image_archiver import coretemp_plugin as bridge
from image_archiver.hardware import HardwareSampler
from image_archiver.util import sha256_file


def packet(**updates):
    value = dict(protocol=1, session="test-session", sequence=1, callback_id="a" * 32,
        timestamp_unix_ms=1_000_000, status="available", cpus=1, cores=2,
        version=1, temperature=[55, 61], tjmax=[100], fahrenheit=False,
        delta=False, vid=1.1234, speed=3200, bus_speed=100, multiplier=32,
        name="synthetic CPU", power_supported=False, tdp_supported=False,
        power=[], tdp=[])
    value.update(updates)
    return value


def decode(value):
    return bridge.parse_callback(value, session="test-session", now_ms=1_001_000)


def test_callback_vid_and_frequency_are_distinct_from_actual_voltage():
    result = decode(packet())
    assert result["coretemp_temperature_c"] == 61
    assert result["cpu_vid_v"] == 1.1234
    assert result["cpu_frequency_mhz"] == 3200
    assert "cpu_voltage_v" not in result
    assert result["cpu_power_w"] is None
    assert result["coretemp_callback_age_seconds"] == 1
    assert result["coretemp_freshness"] == "plugin_callback_time"


def test_celsius_delta_converts_corresponding_package_tjmax():
    result = decode(packet(cpus=2, cores=1, temperature=[10, 20], tjmax=[100, 90], delta=True))
    assert result["cpu_core_temperatures_c"] == [90, 70]


def test_unverified_fahrenheit_delta_is_not_presented_as_temperature():
    result = decode(packet(temperature=[18, 36], tjmax=[212], fahrenheit=True, delta=True))
    assert result["coretemp_temperature_c"] is None
    assert result["coretemp_status"] == "limited"
    assert result["cpu_vid_v"] is not None


@pytest.mark.parametrize("updates", [
    {"protocol": True}, {"protocol": 2}, {"session": "prior-launch"},
    {"cpus": 129}, {"cores": True}, {"cores": 257}, {"version": 3},
    {"temperature": [50]}, {"tjmax": []}, {"delta": 2},
    {"timestamp_unix_ms": True}, {"sequence": -1},
    {"callback_id": ""},
])
def test_invalid_callback_rejected(updates):
    with pytest.raises(ValueError):
        decode(packet(**updates))


@pytest.mark.parametrize("stamp", [900_000, 1_004_000])
def test_stale_or_future_packet_clears_all_cpu_readings(stamp):
    result = decode(packet(timestamp_unix_ms=stamp))
    assert result["coretemp_status"] == "stale"
    assert result["coretemp_temperature_c"] is None
    assert result["cpu_vid_v"] is None and result["cpu_frequency_mhz"] is None


def test_invalid_sensor_numbers_do_not_become_zero():
    result = decode(packet(temperature=[float("nan"), True], vid=float("inf"), speed=0))
    assert result["coretemp_status"] == "limited"
    assert result["coretemp_temperature_c"] is None
    assert result["cpu_vid_v"] is None and result["cpu_frequency_mhz"] is None


def test_stop_packet_immediately_clears_values():
    result = decode(dict(protocol=1, session="test-session", status="stopped"))
    assert result["coretemp_temperature_c"] is None
    assert result["cpu_vid_v"] is None


def test_reader_rejects_replay_even_when_wall_clock_is_refreshed(tmp_path, monkeypatch):
    path = tmp_path / "sample.json"
    clock = [100.0]
    monkeypatch.setattr(bridge.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bridge.time, "time_ns", lambda: 1_001_000_000_000)
    reader = bridge.CoreTempReader(path=path, session="test-session")
    path.write_text(json.dumps(packet()))
    assert reader.sample()["coretemp_temperature_c"] == 61
    clock[0] = 111
    assert reader.sample()["coretemp_status"] == "stale"
    path.write_text(json.dumps(packet(sequence=2)))
    assert reader.sample()["coretemp_temperature_c"] == 61
    path.write_text(json.dumps(packet(sequence=1)))
    assert reader.sample()["coretemp_status"] == "invalid_data"
    # The SDK permits Stop/Start and plug-in reload within the same host session.
    path.write_text(json.dumps(packet(sequence=1, callback_id="b" * 32)))
    assert reader.sample()["coretemp_temperature_c"] == 61


def test_reader_missing_partial_oversize_and_stopped_process(tmp_path, monkeypatch):
    path = tmp_path / "sample.json"
    reader = bridge.CoreTempReader(path=path, session="test-session")
    assert reader.sample()["coretemp_status"] == "unavailable"
    for payload in (b'{"protocol":', b"x" * (bridge.MAX_PACKET_BYTES + 1)):
        path.write_bytes(payload)
        assert reader.sample()["coretemp_status"] == "invalid_data"
    monkeypatch.setattr(bridge, "_session", {"process": type("Exited", (), {"poll": lambda self: 0})()})
    assert bridge.CoreTempReader().sample()["coretemp_status"] == "unavailable"


def test_deep_json_failure_recovers_on_next_callback(tmp_path, monkeypatch):
    path = tmp_path / "sample.json"
    path.write_text("[" * 10000 + "0" + "]" * 10000)
    monkeypatch.setattr(bridge.time, "time_ns", lambda: 1_001_000_000_000)
    reader = bridge.CoreTempReader(path=path, session="test-session")
    assert reader.sample()["coretemp_status"] == "invalid_data"
    path.write_text(json.dumps(packet()))
    assert reader.sample()["coretemp_temperature_c"] == 61


def make_bundle(root):
    files = {name: b"mock bytes - never execute" for name in bridge.REQUIRED_BUNDLE_FILES}
    for name, content in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    entries = {name: sha256_file(root / name) for name in files}
    (root / "bundle.lock.json").write_text(json.dumps({"files": entries}))
    return entries


def test_personal_bundle_checks_local_bytes_not_official_signature(tmp_path, monkeypatch):
    entries = make_bundle(tmp_path)
    monkeypatch.setattr(bridge.subprocess, "run", lambda *a, **k: pytest.fail("no signature/network check"))
    assert bridge.verify_bundle(tmp_path) == entries
    (tmp_path / "Core Temp64.exe").write_bytes(b"changed")
    with pytest.raises(ValueError, match="校验失败"):
        bridge.verify_bundle(tmp_path)


def test_bundle_path_escape_is_rejected(tmp_path):
    entries = make_bundle(tmp_path)
    entries["../outside.exe"] = "0" * 64
    (tmp_path / "bundle.lock.json").write_text(json.dumps({"files": entries}))
    with pytest.raises(ValueError):
        bridge.verify_bundle(tmp_path)


@pytest.mark.parametrize("name", sorted(bridge.REQUIRED_BUNDLE_FILES))
@pytest.mark.parametrize("missing_from", ["disk", "manifest"])
def test_incomplete_bundle_never_passes_prelaunch_validation(tmp_path, name, missing_from):
    entries = make_bundle(tmp_path)
    if missing_from == "disk":
        (tmp_path / name).unlink()
    else:
        del entries[name]
        (tmp_path / "bundle.lock.json").write_text(json.dumps({"files": entries}))
    with pytest.raises(ValueError):
        bridge.verify_bundle(tmp_path)


@pytest.mark.parametrize("content", ["[]", "null", "1"])
def test_nonobject_bundle_lock_is_rejected(tmp_path, content):
    (tmp_path / "bundle.lock.json").write_text(content)
    with pytest.raises(ValueError):
        bridge.verify_bundle(tmp_path)


def test_nonadmin_never_launches_copies_or_requests_uac(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "_session", None)
    monkeypatch.setattr(bridge, "is_administrator", lambda: False)
    monkeypatch.setattr(bridge, "verify_bundle", lambda *a: pytest.fail("no session preparation"))
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *a, **k: pytest.fail("no launch or UAC"))
    assert bridge.start_coretemp()["status"] == "requires_elevation"


def test_another_coretemp_session_is_not_duplicated_or_killed(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(bridge, "_session", None)
    monkeypatch.setattr(bridge, "is_administrator", lambda: True)
    monkeypatch.setattr(bridge.psutil, "process_iter", lambda *args: [SimpleNamespace(info={"name": "Core Temp64.exe"}, pid=321)])
    monkeypatch.setattr(bridge, "verify_bundle", lambda *a: pytest.fail("do not copy components"))
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *a, **k: pytest.fail("do not launch another host"))
    assert bridge.start_coretemp()["status"] == "another_session_running"


def test_default_sampler_does_not_use_lhm_or_shared_memory(monkeypatch):
    monkeypatch.setattr(HardwareSampler, "_verify_probe_integrity", lambda *a: pytest.fail("LHM disabled"))
    sampler = HardwareSampler()
    monkeypatch.setattr(sampler, "_probe_nvidia", lambda: [])
    monkeypatch.setattr(bridge, "_session", None)
    try:
        assert isinstance(sampler._coretemp, bridge.CoreTempReader)
        assert sampler._probe_lhm()[0] == []
        sample = sampler.sample()
        assert sample["cpu_temperature_c"] is None
        assert sample["cpu_vid_v"] is None
        assert sample["monitoring_enabled"] is True
    finally:
        sampler.close()
