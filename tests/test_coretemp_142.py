from __future__ import annotations

import ctypes
import json
import mmap
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from image_archiver import coretemp
from image_archiver.hardware import HardwareSampler


def packet(*, extended=True):
    data = coretemp._SharedDataEx() if extended else coretemp._SharedData()
    data.cores, data.cpus = 2, 1
    data.temperature[0], data.temperature[1] = 57.0, 62.5
    data.tjmax[0] = 100
    data.vid, data.speed, data.bus_speed, data.multiplier = 1.25, 3400, 100, 34
    data.name = b"Test CPU"
    if extended:
        data.version = 2
        data.tdp_supported = data.power_supported = 1
        data.power[0], data.tdp[0] = 28.75, 47
    return data


def test_official_four_byte_layout():
    assert coretemp.LEGACY_SIZE == 2688
    assert coretemp.EXTENDED_SIZE == 4740
    assert coretemp._SharedDataEx.version.offset == 2688
    assert coretemp._SharedDataEx.power.offset == 3204
    assert coretemp._SharedDataEx.multipliers.offset == 3716


def test_v2_temperatures_vid_power_clock_are_separate_fields():
    result = coretemp.parse_shared_data(bytes(packet()), extended=True)
    assert result["coretemp_temperature_c"] == 62.5
    assert result["cpu_core_temperatures_c"] == [57, 62.5]
    assert result["cpu_vid_v"] == 1.25
    assert "cpu_voltage_v" not in result
    assert result["cpu_power_w"] == 28.75
    assert result["cpu_frequency_mhz"] == 3400
    assert result["cpu_tdp_w"] == [47]
    assert result["coretemp_freshness"] == "read_time_only"


def test_legacy_has_no_power_or_tdp_even_with_padding_bytes():
    raw = bytearray(bytes(packet(extended=False)))
    raw[-2:] = b"\xff\xff"
    result = coretemp.parse_shared_data(bytes(raw), extended=False)
    assert result["coretemp_struct_version"] == 1
    assert result["coretemp_temperature_c"] == 62.5
    assert result["cpu_power_w"] is None
    assert result["cpu_tdp_w"] == []


@pytest.mark.parametrize("length", [0, 2687, 4741, 5000])
def test_rejects_wrong_packet_size(length):
    with pytest.raises(ValueError, match="data size"):
        coretemp.parse_shared_data(b"\x00" * length, extended=True)


@pytest.mark.parametrize("field,value", [("version", 0), ("version", 3), ("cores", 0),
    ("cpus", 129), ("cores", 257), ("cpus", 128), ("fahrenheit", 2),
    ("delta", 2), ("tdp_supported", 2), ("power_supported", 2)])
def test_rejects_unsupported_version_counts_and_flags(field, value):
    data = packet()
    if field == "cpus" and value == 128:
        data.cores = 3
    setattr(data, field, value)
    with pytest.raises(ValueError):
        coretemp.parse_shared_data(bytes(data), extended=True)


def test_invalid_values_are_unavailable_not_fake_zero():
    data = packet()
    data.temperature[0] = float("nan")
    data.temperature[1] = float("inf")
    data.vid, data.speed, data.power[0] = -1, 0, float("nan")
    result = coretemp.parse_shared_data(bytes(data), extended=True)
    assert result["coretemp_status"] == "limited"
    assert result["coretemp_temperature_c"] is None
    assert result["cpu_vid_v"] is None
    assert result["cpu_frequency_mhz"] is None
    assert result["cpu_power_w"] is None


def test_feature_flags_gate_power_values():
    data = packet()
    data.power_supported = data.tdp_supported = 0
    result = coretemp.parse_shared_data(bytes(data), extended=True)
    assert result["cpu_power_w"] is None and result["cpu_tdp_w"] == []


def test_fahrenheit_and_delta_are_converted_not_displayed_as_raw_celsius():
    data = packet()
    data.fahrenheit = 1
    data.temperature[0] = 122
    data.temperature[1] = 140
    assert coretemp.parse_shared_data(bytes(data), extended=True)["cpu_core_temperatures_c"] == [50, 60]
    data.delta = 1
    data.tjmax[0] = 212
    data.temperature[0], data.temperature[1] = 90, 72
    assert coretemp.parse_shared_data(bytes(data), extended=True)["cpu_core_temperatures_c"] == [50, 60]
    data.tjmax[0] = 0
    assert coretemp.parse_shared_data(bytes(data), extended=True)["coretemp_temperature_c"] is None


def test_multiple_cpu_temperature_index_and_power_total():
    data = packet()
    data.cpus = 2
    data.temperature[2], data.temperature[3] = 45, 46
    data.power[1] = 10
    result = coretemp.parse_shared_data(bytes(data), extended=True)
    assert result["cpu_core_temperatures_c"] == [57, 62.5, 45, 46]
    assert result["cpu_package_power_w"] == [28.75, 10]
    assert result["cpu_power_w"] == 38.75


def test_reader_falls_back_only_if_mapping_absent(monkeypatch):
    calls = []
    def read(name, size):
        calls.append((name, size))
        if name.endswith("Ex"):
            raise FileNotFoundError()
        return bytes(packet(extended=False))
    monkeypatch.setattr(coretemp, "_read_mapping", read)
    assert coretemp.CoreTempReader().sample()["coretemp_struct_version"] == 1
    assert calls == [("CoreTempMappingObjectEx", 4740), ("CoreTempMappingObject", 2688)]


def test_corrupt_extended_does_not_mask_error_with_legacy(monkeypatch):
    calls = []
    def read(name, size):
        calls.append(name)
        return b"\0" * size
    monkeypatch.setattr(coretemp, "_read_mapping", read)
    assert coretemp.CoreTempReader().sample()["coretemp_status"] == "invalid_data"
    assert len(calls) == 1


@pytest.mark.parametrize("error,status", [(FileNotFoundError(), "unavailable"),
    (PermissionError(), "access_denied"), (ValueError("torn"), "invalid_data")])
def test_error_clears_values_and_retained_packet(monkeypatch, error, status):
    reader = coretemp.CoreTempReader()
    monkeypatch.setattr(coretemp, "_read_mapping", lambda *_: bytes(packet()))
    assert reader.sample()["coretemp_temperature_c"] == 62.5
    def bad(*_):
        raise error
    monkeypatch.setattr(coretemp, "_read_mapping", bad)
    result = reader.sample()
    assert result["coretemp_status"] == status
    assert result["coretemp_temperature_c"] is None
    assert reader._last_raw is None


def test_unchanging_packet_is_hidden_then_recovers_when_changed(monkeypatch):
    data, clock = packet(), [100.0]
    monkeypatch.setattr(coretemp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(coretemp, "_read_mapping", lambda *_: bytes(data))
    reader = coretemp.CoreTempReader(stale_after=10)
    assert reader.sample()["coretemp_temperature_c"] == 62.5
    clock[0] = 110
    result = reader.sample()
    assert result["coretemp_status"] == "stale_possible"
    assert result["cpu_frequency_mhz"] is None
    assert result["coretemp_unchanged_seconds"] == 10
    data.temperature[1] = 63
    assert reader.sample()["coretemp_temperature_c"] == 63


class FakeKernel:
    def __init__(self, *, view=22):
        self.calls, self.view = [], view
    def OpenFileMappingW(self, *args):
        self.calls.append(("open", args))
        return 11
    def MapViewOfFile(self, *args):
        self.calls.append(("map", args))
        return self.view
    def UnmapViewOfFile(self, *args):
        self.calls.append(("unmap", args))
        return 1
    def CloseHandle(self, *args):
        self.calls.append(("close", args))
        return 1


@pytest.mark.skipif(os.name != "nt", reason="Windows mapping API")
def test_read_mapping_has_read_only_access_bounded_size_and_no_handle_leak(monkeypatch):
    kernel = FakeKernel()
    monkeypatch.setattr(coretemp, "_kernel_api", lambda: kernel)
    monkeypatch.setattr(coretemp.ctypes, "string_at", lambda view, size: b"x" * size)
    assert coretemp._read_mapping("synthetic", 4740) == b"x" * 4740
    assert kernel.calls == [("open", (4, False, "synthetic")),
        ("map", (11, 4, 0, 0, 4740)), ("unmap", (22,)), ("close", (11,))]


@pytest.mark.skipif(os.name != "nt", reason="Windows mapping API")
def test_torn_read_retries_are_bounded_and_both_handles_close(monkeypatch):
    kernel, reads = FakeKernel(), []
    monkeypatch.setattr(coretemp, "_kernel_api", lambda: kernel)
    def read(*_):
        reads.append(1)
        return bytes([len(reads)])
    monkeypatch.setattr(coretemp.ctypes, "string_at", read)
    with pytest.raises(ValueError, match="changed"):
        coretemp._read_mapping("synthetic", 4740)
    assert len(reads) == 6
    assert kernel.calls[-2:] == [("unmap", (22,)), ("close", (11,))]


@pytest.mark.skipif(os.name != "nt", reason="Windows mapping API")
def test_mapping_failure_releases_handle_without_unmap(monkeypatch):
    kernel = FakeKernel(view=None)
    monkeypatch.setattr(coretemp, "_kernel_api", lambda: kernel)
    with pytest.raises(OSError):
        coretemp._read_mapping("synthetic", 4740)
    assert kernel.calls[-1] == ("close", (11,))
    assert not any(call[0] == "unmap" for call in kernel.calls)


@pytest.mark.skipif(os.name != "nt", reason="Real Windows synthetic named mapping")
def test_native_mapping_repeated_read_and_release():
    name = "ImageArchiverCoreTempTest-" + uuid.uuid4().hex
    raw = bytes(packet())
    with mmap.mmap(-1, len(raw), tagname=name) as mapping:
        mapping.write(raw)
        for _ in range(100):
            assert coretemp._read_mapping(name, len(raw)) == raw
    # No retained reader handle may keep the test mapping alive after its writer closes.
    with pytest.raises(FileNotFoundError):
        coretemp._read_mapping(name, len(raw))


def make_sampler(monkeypatch):
    monkeypatch.setattr(HardwareSampler, "_verify_probe_integrity", lambda self: None)
    value = HardwareSampler()
    monkeypatch.setattr(value, "_probe_lhm", lambda: ([], "unavailable"))
    monkeypatch.setattr(value, "_probe_nvidia", lambda: [])
    return value


def test_coretemp_throttle_separate_from_slow_providers_and_disable(monkeypatch):
    sampler, clock, calls = make_sampler(monkeypatch), [100.0], []
    monkeypatch.setattr(coretemp.time, "monotonic", lambda: clock[0])
    def sample():
        calls.append(1)
        return coretemp.parse_shared_data(bytes(packet()), extended=True)
    monkeypatch.setattr(sampler._coretemp, "sample", sample)
    sampler.set_active(True)
    try:
        result = sampler.sample()
        assert result["cpu_temperature_c"] == 62.5
        assert result["cpu_voltage_v"] is None and result["cpu_vid_v"] == 1.25
        assert result["sensor_poll_seconds"] == 30
        assert result["coretemp_poll_seconds"] == 2
        clock[0] = 101
        sampler.sample()
        assert len(calls) == 1
        clock[0] = 102
        sampler.sample()
        assert len(calls) == 2
        sampler.set_enabled(False)
        assert sampler.sample()["cpu_vid_v"] is None
        assert len(calls) == 2
    finally:
        sampler.close()


def test_aida_records_not_used_even_if_external_helper_is_obsolete(monkeypatch):
    sampler = make_sampler(monkeypatch)
    monkeypatch.setattr(sampler, "_probe_lhm", lambda: ([{"HardwareType": "Cpu", "SensorType": "Temperature",
        "Sensor": "CPU", "Value": 67.0, "Provider": "AIDA64 shared memory"}], "test"))
    try:
        assert sampler._sample_sensors()["cpu_temperature_c"] is None
    finally:
        sampler.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows signature operation")
def test_signature_check_is_explicit_uses_literal_path_and_trusted_modules(tmp_path, monkeypatch):
    exe = tmp_path / "Core Temp 中文.exe"
    exe.write_bytes(b"fake; never executed")
    captured = []
    identity = {"status": "Valid", "company": "ALCPU", "signer": "CN=ALCPU, O=ALCPU", "sha256": "a" * 64}
    def run(args, **kwargs):
        captured.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, json.dumps(identity).encode(), b"")
    monkeypatch.setattr(coretemp.subprocess, "run", run)
    assert coretemp.validate_coretemp_executable(exe)["path"] == str(exe.resolve())
    args, kwargs = captured[0]
    assert str(exe) not in args[-1]
    assert "-LiteralPath $p" in args[-1]
    assert kwargs["env"]["IMAGEARCHIVER_CORETEMP_VERIFY_PATH"] == str(exe.resolve())
    assert kwargs["env"]["PSModulePath"].endswith("WindowsPowerShell\\v1.0\\Modules")
    identity["status"] = "HashMismatch"
    with pytest.raises(ValueError, match="HashMismatch"):
        coretemp.validate_coretemp_executable(exe)


@pytest.mark.skipif(os.name != "nt", reason="Windows launch operation")
def test_start_never_elevates_when_windows_requires_elevation(tmp_path, monkeypatch):
    from image_archiver.util import sha256_file
    exe = tmp_path / "Core Temp.exe"
    exe.write_bytes(b"fake; never executed")
    monkeypatch.setattr(coretemp, "_started_process", None)
    monkeypatch.setattr(coretemp, "validate_coretemp_executable", lambda p: {"path": str(exe), "sha256": sha256_file(exe)})
    calls = []
    def launch(*args, **kwargs):
        calls.append((args, kwargs))
        exc = OSError("requires elevation")
        exc.winerror = 740
        raise exc
    monkeypatch.setattr(coretemp.subprocess, "Popen", launch)
    assert coretemp.start_coretemp(exe)["status"] == "requires_elevation"
    assert len(calls) == 1
    assert calls[0][0][0] == [str(exe)]
    assert calls[0][1]["startupinfo"].wShowWindow == 0


def test_signature_change_prevents_launch(tmp_path, monkeypatch):
    exe = tmp_path / "Core Temp.exe"
    exe.write_bytes(b"fake; never executed")
    monkeypatch.setattr(coretemp, "_started_process", None)
    monkeypatch.setattr(coretemp, "validate_coretemp_executable", lambda p: {"path": str(exe), "sha256": "0" * 64})
    monkeypatch.setattr(coretemp.subprocess, "Popen", lambda *a, **k: pytest.fail("must not launch"))
    with pytest.raises(ValueError, match="签名校验后"):
        coretemp.start_coretemp(exe)
