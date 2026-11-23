from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from image_archiver.hardware import HardwareSampler, _ProbeClient
from image_archiver.coretemp import empty_coretemp


@pytest.fixture
def sampler(monkeypatch):
    monkeypatch.setattr(HardwareSampler, "_verify_probe_integrity", lambda self: None)
    value = HardwareSampler(enable_lhm=True)
    monkeypatch.setattr(value, "_probe_nvidia", lambda: [])
    monkeypatch.setattr(value._coretemp, "sample", lambda: empty_coretemp("unavailable", "test"))
    yield value
    value.close()


def sensor(kind, name, value, sensor_type="Temperature"):
    return {"HardwareType": kind, "Hardware": kind, "Sensor": name, "SensorType": sensor_type,
            "Value": value, "Provider": "test provider"}


def test_invalid_readings_and_thermal_margin_are_not_shown_as_temperature(sampler, monkeypatch):
    rows = [sensor("Cpu", "Core", 62.0), sensor("Cpu", "Distance to TjMax", 90.0),
            sensor("Cpu", "Bad", float("nan")), sensor("Cpu", "Bad", float("inf")),
            sensor("Cpu", "Bad", True), sensor("GpuNvidia", "Core", 45.0),
            sensor("Storage", "Temperature", 35.0), sensor("Cpu", "Core", 1.1, "Voltage")]
    monkeypatch.setattr(sampler, "_probe_lhm", lambda: (rows, "ok"))
    monkeypatch.setattr(sampler, "_probe_nvidia", lambda: pytest.fail("duplicate GPU provider should not run"))
    result = sampler._sample_sensors()
    assert result["cpu_temperature_c"] == 62.0
    assert result["gpu_temperature_c"] == 45.0
    assert result["cpu_voltage_v"] == 1.1
    assert result["cpu_temperature_source"] == "test provider / Core"
    assert result["disk_temperatures"][0]["provider"] == "test provider"
    assert result["sensor_limited"] is False


def test_active_job_throttles_polling_and_failed_poll_clears_cached_sensor(sampler, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("image_archiver.hardware.time.monotonic", lambda: clock[0])
    calls = []

    def probe():
        calls.append(clock[0])
        return ([sensor("Cpu", "Core", 60.0)] if len(calls) == 1 else [], "offline")

    monkeypatch.setattr(sampler, "_probe_lhm", probe)
    assert sampler.sample()["cpu_temperature_c"] == 60.0
    sampler.set_active(True)
    clock[0] = 111.0
    cached = sampler.sample(sensor_interval=1)
    assert len(calls) == 1
    assert cached["sensor_poll_seconds"] == 30.0
    assert cached["sensor_age_seconds"] == 11.0
    clock[0] = 130.0
    assert sampler.sample()["cpu_temperature_c"] is None
    assert len(calls) == 2
    sampler.close()
    assert sampler.sample()["sensor_status"] == "unavailable"
    assert len(calls) == 2


def test_probe_integrity_covers_dependencies_and_rejects_partial_lock(tmp_path, monkeypatch):
    root = tmp_path / "tools" / "hardware"
    root.mkdir(parents=True)
    files = {"HardwareProbe.exe": b"probe", "LibreHardwareMonitorLib.dll": b"lhm", "dependency.dll": b"dependency"}
    for name, contents in files.items():
        (root / name).write_bytes(contents)
    hashes = {name: hashlib.sha256(contents).hexdigest() for name, contents in files.items()}
    lock = root / "hardware.lock.json"
    lock.write_text(json.dumps({"files": hashes}), encoding="utf-8")
    monkeypatch.setattr("image_archiver.hardware.resource_root", lambda: tmp_path)
    value = HardwareSampler(enable_lhm=True)
    try:
        assert value._probe_integrity is None
        hashes.pop("dependency.dll")
        lock.write_text(json.dumps({"files": hashes}), encoding="utf-8")
        assert "incomplete" in value._verify_probe_integrity()
        hashes["dependency.dll"] = "0" * 64
        lock.write_text(json.dumps({"files": hashes}), encoding="utf-8")
        assert "mismatch" in value._verify_probe_integrity()
    finally:
        value.close()


def _fake_helper(monkeypatch, code):
    original = subprocess.Popen

    def launch(args, **kwargs):
        return original([sys.executable, "-u", "-c", code], **kwargs)

    monkeypatch.setattr("image_archiver.hardware.subprocess.Popen", launch)


def test_persistent_helper_reuses_process_and_closes(monkeypatch, tmp_path):
    _fake_helper(monkeypatch, "import sys,json\nfor line in sys.stdin:\n if line.strip()=='quit': break\n print(json.dumps({'protocol':1,'ok':True,'sensors':[]}), flush=True)")
    client = _ProbeClient(tmp_path / "probe.exe")
    try:
        assert client.request(timeout=5)["ok"]
        process = client.process
        assert client.request(timeout=5)["ok"]
        assert client.process is process
    finally:
        client.close()
    assert process.poll() is not None
    assert client.process is None


def test_stalled_helper_is_killed_with_bounded_wait(monkeypatch, tmp_path):
    _fake_helper(monkeypatch, "import time; time.sleep(60)")
    client = _ProbeClient(tmp_path / "probe.exe")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            client.request(timeout=0.3)
        assert time.monotonic() - started < 4
        assert client.process is None
    finally:
        client.close()


def test_failed_backend_uses_backoff_instead_of_restarting_each_sample(sampler, monkeypatch, tmp_path):
    executable = tmp_path / "probe.exe"
    executable.write_bytes(b"not executed")
    sampler._probe = executable
    calls = []

    class BrokenProbe:
        def __init__(self, path):
            calls.append(path)

        def request(self):
            raise OSError("backend unavailable")

        def close(self):
            pass

    monkeypatch.setattr("image_archiver.hardware._ProbeClient", BrokenProbe)
    assert sampler._probe_lhm()[0] == []
    assert sampler._probe_lhm()[0] == []
    assert len(calls) == 1


def test_close_interrupts_in_flight_probe_without_leaving_process(monkeypatch, tmp_path):
    import threading

    _fake_helper(monkeypatch, "import time; time.sleep(60)")
    client = _ProbeClient(tmp_path / "probe.exe")
    errors = []

    def request():
        try:
            client.request(timeout=10)
        except OSError as exc:
            errors.append(exc)

    worker = threading.Thread(target=request)
    worker.start()
    deadline = time.monotonic() + 5
    while client.process is None and time.monotonic() < deadline:
        time.sleep(0.01)
    process = client.process
    client.close()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert errors
    assert process is not None and process.poll() is not None


def test_disabled_sampler_does_not_poll_even_lightweight_cpu_and_memory(sampler, monkeypatch):
    sampler.set_enabled(False)
    monkeypatch.setattr(sampler, "_cpu_percent", lambda: pytest.fail("CPU must not be sampled while disabled"))
    monkeypatch.setattr(sampler, "_memory", lambda: pytest.fail("memory must not be sampled while disabled"))
    monkeypatch.setattr(sampler, "_sample_sensors", lambda: pytest.fail("sensors must not be sampled while disabled"))
    result = sampler.sample()
    assert result["sensor_status"] == "disabled"
    assert result["monitoring_enabled"] is False
    assert result["cpu_percent"] is None
    assert result["sensor_age_seconds"] is None


def test_disabled_sampler_can_resume_without_stale_temperature(sampler, monkeypatch):
    rows = [sensor("Cpu", "Package", 72.0)]
    monkeypatch.setattr(sampler, "_probe_lhm", lambda: (rows, "test"))
    assert sampler.sample()["cpu_temperature_c"] == 72.0
    sampler.set_enabled(False)
    assert sampler.sample()["cpu_temperature_c"] is None
    rows.clear()
    sampler.set_enabled(True)
    assert sampler.sample()["cpu_temperature_c"] is None
    assert sampler.enabled
    sampler.close()
    sampler.set_enabled(True)
    assert not sampler.enabled


def test_disable_interrupts_in_flight_helper_and_drops_late_reading(sampler, monkeypatch, tmp_path):
    import threading

    _fake_helper(monkeypatch, "import time; time.sleep(60)")
    executable = tmp_path / "probe.exe"
    executable.write_bytes(b"not executed")
    sampler._probe = executable
    results = []
    worker = threading.Thread(target=lambda: results.append(sampler.sample()))
    worker.start()
    deadline = time.monotonic() + 5
    while (sampler._probe_client is None or sampler._probe_client.process is None) and time.monotonic() < deadline:
        time.sleep(0.01)
    client = sampler._probe_client
    process = client.process
    sampler.set_enabled(False)
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert process.poll() is not None
    assert sampler._probe_client is None
    assert results[0]["monitoring_enabled"] is False
    assert results[0]["cpu_temperature_c"] is None


def test_cpu_vid_is_not_claimed_as_measured_cpu_voltage(sampler, monkeypatch):
    monkeypatch.setattr(sampler, "_probe_lhm", lambda: ([sensor("Cpu", "Core VID", 1.3, "Voltage")], "test"))
    assert sampler.sample()["cpu_voltage_v"] is None


def test_native_backend_builds_without_retired_aida_provider(tmp_path):
    """Compile the real helper without running any native sensor/driver code."""
    compiler = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    root = Path(__file__).resolve().parents[1]
    library = root / "tools/hardware/LibreHardwareMonitorLib.dll"
    if os.name != "nt" or not compiler.is_file() or not library.is_file():
        pytest.skip("Windows .NET Framework compiler and bundled LHM required")
    source = root / "hardware_probe/HardwareProbe.cs"
    assert "Aida64" not in source.read_text(encoding="utf-8")
    assert "AIDA64_SensorValues" not in source.read_text(encoding="utf-8")
    executable = tmp_path / "HardwareProbe.exe"
    compiled = subprocess.run([str(compiler), "/nologo", "/platform:x64", "/target:exe",
        f"/out:{executable}", f"/reference:{library}", "/reference:System.Web.Extensions.dll", "/reference:System.Management.dll",
        str(source)], capture_output=True, timeout=30)
    assert compiled.returncode == 0, compiled.stdout.decode(errors="replace") + compiled.stderr.decode(errors="replace")
    assert executable.is_file()
