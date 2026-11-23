"""CLI acceptance contract with fake hardware, process launch and clock only."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from image_archiver import cli, coretemp_plugin, hardware


def valid_sample(**changes):
    return {"coretemp_status": "available", "coretemp_temperature_c": 55.0,
            "cpu_vid_v": 1.15, "cpu_frequency_mhz": 3200.0,
            "coretemp_message": "fresh callback", **changes}


@pytest.fixture
def fake_hardware(monkeypatch):
    state = SimpleNamespace(now=100.0, sleeps=[], samples=[valid_sample()], calls=0,
                            constructor_error=None, sample_error=None)
    state.close = Mock()
    state.admin = Mock(return_value=False)
    state.launch = Mock(return_value={"status": "started", "pid": 123})

    def sample():
        state.calls += 1
        if state.sample_error:
            raise state.sample_error
        return state.samples.pop(0) if len(state.samples) > 1 else state.samples[0]

    def construct(**kwargs):
        if state.constructor_error:
            raise state.constructor_error
        return SimpleNamespace(sample=sample, close=state.close)

    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds

    state.constructor = Mock(side_effect=construct)
    state.toolchain = Mock(side_effect=AssertionError("Archiver backends must not be discovered"))
    state.process = Mock(side_effect=AssertionError("Tests must not start any real process"))
    monkeypatch.setattr(hardware, "HardwareSampler", state.constructor)
    monkeypatch.setattr(coretemp_plugin, "is_administrator", state.admin)
    monkeypatch.setattr(coretemp_plugin, "start_coretemp", state.launch)
    monkeypatch.setattr(cli, "_toolchain", state.toolchain)
    monkeypatch.setattr(cli.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(coretemp_plugin.subprocess, "Popen", state.process)
    yield state
    state.process.assert_not_called()
    state.toolchain.assert_not_called()


def invoke(capsys, *args):
    code = cli.main(["hardware-status", *args])
    output = capsys.readouterr()
    assert output.err == ""
    return code, json.loads(output.out)


def test_default_reads_json_without_elevation_or_launch(fake_hardware, capsys):
    code, result = invoke(capsys)
    assert code == 0 and result["ok"] is True
    assert result["is_administrator"] is False
    assert result["read_scope"] == "current_process_coretemp_session_only"
    assert result["launch"] == {"status": "not_requested"}
    assert result["sample"] == valid_sample()
    assert result["missing_fields"] == [] and result["wait_seconds"] == 0
    fake_hardware.launch.assert_not_called()
    fake_hardware.constructor.assert_called_once_with(enabled=True, enable_lhm=False)
    fake_hardware.close.assert_called_once()
    assert fake_hardware.calls == 1 and fake_hardware.sleeps == []


def test_fresh_command_cannot_claim_existing_gui_callback(monkeypatch, capsys):
    monkeypatch.setattr(coretemp_plugin, "_session", None)
    monkeypatch.setattr(hardware.HardwareSampler, "_probe_nvidia", lambda self: [])
    monkeypatch.setattr(coretemp_plugin.subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected launch"))
    code, result = invoke(capsys)
    assert code == 2 and result["ok"] is False
    assert result["read_scope"] == "current_process_coretemp_session_only"
    assert result["sample"]["coretemp_status"] == "unavailable"


def test_explicit_json_option_does_not_trigger_pack_shorthand(fake_hardware, capsys):
    assert invoke(capsys, "--json")[0] == 0
    fake_hardware.launch.assert_not_called()


def test_explicit_start_without_admin_fails_without_attempt_or_wait(fake_hardware, capsys):
    code, result = invoke(capsys, "--start-coretemp", "--wait-seconds", "30")
    assert code == 2 and result["reason"] == "administrator_required"
    assert result["launch"]["status"] == "requires_elevation" and result["sample"] is None
    assert "no elevation" in result["message"]
    fake_hardware.launch.assert_not_called()
    fake_hardware.constructor.assert_not_called()
    assert fake_hardware.sleeps == []


@pytest.mark.parametrize("status", ["started", "already_started"])
def test_only_explicit_admin_start_calls_plugin_launcher(fake_hardware, capsys, status):
    fake_hardware.admin.return_value = True
    fake_hardware.launch.return_value = {"status": status}
    code, result = invoke(capsys, "--start-coretemp")
    assert code == 0 and result["launch"]["status"] == status
    fake_hardware.launch.assert_called_once_with()
    fake_hardware.close.assert_called_once()


@pytest.mark.parametrize("outcome", [
    {"status": "requires_elevation", "message": "current token cannot start"},
    {"status": "error", "message": "bundle mismatch"},
    OSError("launch failed"),
])
def test_launch_failure_keeps_json_evidence_and_does_not_retry(fake_hardware, capsys, outcome):
    fake_hardware.admin.return_value = True
    if isinstance(outcome, Exception):
        fake_hardware.launch.side_effect = outcome
    else:
        fake_hardware.launch.return_value = outcome
    code, result = invoke(capsys, "--start-coretemp", "--wait-seconds", "30")
    assert code == 2 and result["reason"] == "coretemp_launch_failed"
    assert result["launch"]["message"] and result["sample"] is None
    fake_hardware.launch.assert_called_once_with()
    fake_hardware.constructor.assert_not_called()
    assert fake_hardware.sleeps == []


@pytest.mark.parametrize("field,value", [
    ("coretemp_temperature_c", None), ("coretemp_temperature_c", float("nan")),
    ("coretemp_temperature_c", -21), ("coretemp_temperature_c", 151),
    ("cpu_vid_v", None), ("cpu_vid_v", True), ("cpu_vid_v", 0),
    ("cpu_frequency_mhz", None), ("cpu_frequency_mhz", "3200"),
    ("cpu_frequency_mhz", float("inf")), ("cpu_frequency_mhz", 0),
])
def test_missing_or_invalid_required_reading_is_not_success(fake_hardware, capsys, field, value):
    fake_hardware.samples = [valid_sample(**{field: value})]
    code, result = invoke(capsys)
    assert code == 2 and result["ok"] is False
    assert result["reason"] == "coretemp_readings_unavailable"
    assert result["missing_fields"] == [field] and field in result["message"]
    assert fake_hardware.calls == 1 and fake_hardware.sleeps == []
    fake_hardware.close.assert_called_once()


def test_zero_celsius_is_a_valid_temperature(fake_hardware, capsys):
    fake_hardware.samples = [valid_sample(coretemp_temperature_c=0)]
    assert invoke(capsys)[0] == 0


def test_stale_status_rejects_even_numeric_old_values(fake_hardware, capsys):
    fake_hardware.samples = [valid_sample(coretemp_status="stale")]
    code, result = invoke(capsys)
    assert code == 2 and "status=stale" in result["message"]


def test_unavailable_readonly_snapshot_is_still_returned_as_json(fake_hardware, capsys):
    fake_hardware.samples = [{"coretemp_status": "unavailable", "coretemp_message": "not started"}]
    code, result = invoke(capsys)
    assert code == 2 and len(result["missing_fields"]) == 3
    assert result["sample"]["coretemp_message"] == "not started"
    fake_hardware.launch.assert_not_called()


def test_wait_stops_on_first_valid_callback_without_relaunch(fake_hardware, capsys):
    fake_hardware.samples = [valid_sample(cpu_vid_v=None), valid_sample()]
    code, result = invoke(capsys, "--wait-seconds", "30")
    assert code == 0 and result["waited_seconds"] == 0.25
    assert fake_hardware.calls == 2 and fake_hardware.sleeps == [0.25]
    fake_hardware.launch.assert_not_called()


def test_wait_budget_is_bounded_and_final_sleep_is_clamped(fake_hardware, capsys):
    fake_hardware.samples = [valid_sample(cpu_vid_v=None)]
    code, result = invoke(capsys, "--wait-seconds", "0.6")
    assert code == 2 and result["waited_seconds"] == pytest.approx(0.6)
    assert fake_hardware.calls == 3
    assert fake_hardware.sleeps == pytest.approx([0.25, 0.25, 0.1])
    fake_hardware.close.assert_called_once()


@pytest.mark.parametrize("seconds", ["-1", "30.001", "31", "nan", "inf", "-inf", "bad"])
def test_wait_rejects_out_of_range_and_nonfinite_values(fake_hardware, capsys, seconds):
    with pytest.raises(SystemExit) as exc:
        cli.main(["hardware-status", "--wait-seconds", seconds])
    assert exc.value.code == 2
    assert "0 to 30" in capsys.readouterr().err or seconds == "-inf"
    fake_hardware.constructor.assert_not_called()
    fake_hardware.launch.assert_not_called()


@pytest.mark.parametrize("seconds", ["0", "0.125", "30"])
def test_wait_accepts_both_endpoints_and_fraction(fake_hardware, capsys, seconds):
    code, result = invoke(capsys, "--wait-seconds", seconds)
    assert code == 0 and result["wait_seconds"] == float(seconds)


@pytest.mark.parametrize("where", ["constructor", "sample"])
def test_sampling_errors_are_json_and_release_owned_sampler(fake_hardware, capsys, where):
    setattr(fake_hardware, where + "_error", OSError("read unavailable"))
    code, result = invoke(capsys)
    assert code == 2 and result["reason"] == "sensor_sample_failed"
    assert "read unavailable" in result["message"]
    if where == "sample":
        fake_hardware.close.assert_called_once()
    else:
        fake_hardware.close.assert_not_called()


def test_interruption_releases_sampler_and_preserves_cli_exit_code(fake_hardware, capsys):
    fake_hardware.sample_error = KeyboardInterrupt()
    assert cli.main(["hardware-status"]) == 130
    assert "interrupted by user" in capsys.readouterr().err
    fake_hardware.close.assert_called_once()
