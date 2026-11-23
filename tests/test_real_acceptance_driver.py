"""Lightweight safety regressions for the acceptance instrumentation only.

All subprocesses and OS process probes are fake. No archives are created and no
user dataset, running job, or release artifact is opened by these tests.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def driver(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "packaging" / "accept_real_dataset.py"
    spec = importlib.util.spec_from_file_location("real_acceptance_driver_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SystemSampler", lambda: SimpleNamespace(sample=lambda: {}))
    # A failed assertion must never fall through to a real application launch.
    monkeypatch.setattr(module.subprocess, "Popen", Mock(side_effect=AssertionError("Unexpected real subprocess")))
    monkeypatch.setattr(module, "live_process_stamp", Mock(side_effect=AssertionError("Unexpected real process query")))
    return module


@pytest.fixture
def args(tmp_path):
    return SimpleNamespace(
        exe=tmp_path / "not-a-real-executable.exe",
        source=tmp_path / "source",
        output=tmp_path / "output.iar",
        cache=tmp_path / "cache",
        restore=tmp_path / "restore",
        report=tmp_path / "report",
        resume=False,
    )


def write_state(args, *, status, steps):
    args.report.mkdir()
    state = {
        "config": {key: str(getattr(args, key).resolve())
                   for key in ("exe", "source", "output", "cache", "restore")},
        "status": status,
        "steps": steps,
        "started": "2026-09-01T00:00:00+00:00",
        "updated": "2026-09-01T01:00:00+00:00",
    }
    path = args.report / "acceptance.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_completed_resume_is_rejected_without_changing_history(driver, args):
    state_path = write_state(args, status="completed", steps={})
    report_path = args.report / "TEST_REPORT.md"
    report_path.write_text("Historical acceptance result.\n", encoding="utf-8")
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
              for path in (state_path, report_path)}
    args.resume = True

    with pytest.raises(RuntimeError, match="Historical acceptance already completed"):
        driver.Acceptance(args)

    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before} == before
    driver.live_process_stamp.assert_not_called()
    driver.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("recorded_stamp", [123456789, None])
def test_resume_refuses_still_running_application(driver, args, recorded_stamp):
    step = {"status": "running", "pid": 24680}
    if recorded_stamp is not None:
        step["process_creation_time"] = recorded_stamp
    state_path = write_state(args, status="failed", steps={"pack": step})
    before = state_path.read_bytes(), state_path.stat().st_mtime_ns
    args.resume = True
    driver.live_process_stamp.side_effect = None
    driver.live_process_stamp.return_value = 123456789

    with pytest.raises(RuntimeError, match="previously launched application is still running"):
        driver.Acceptance(args)

    assert (state_path.read_bytes(), state_path.stat().st_mtime_ns) == before
    driver.live_process_stamp.assert_called_once_with(24680)
    driver.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("artifact_exists", [False, True], ids=["missing", "changed"])
def test_passed_pack_result_cannot_reuse_missing_or_changed_delivery(driver, args, artifact_exists):
    acceptance = driver.Acceptance(args)
    archive = args.output / "archive.json"
    if artifact_exists:
        archive.parent.mkdir()
        archive.write_text('{"changed": true}', encoding="utf-8")
    old = {"status": "passed", "result": {"archive": str(archive), "sha256": "A" * 64}}
    acceptance.state["steps"]["pack"] = old

    with pytest.raises(RuntimeError, match="delivery is missing or changed"):
        acceptance.run("pack", ["pack", args.source, args.output])

    assert acceptance.state["steps"]["pack"] == old
    driver.subprocess.Popen.assert_not_called()
    assert not list(args.report.glob("pack-*.stdout.log"))


def test_resume_keeps_successful_restore_evidence_but_rechecks_verification(driver, args):
    restored = args.restore / args.source.name
    restored.mkdir(parents=True)
    restore_step = {
        "status": "passed",
        "finished": "2026-09-01T00:55:00+00:00",
        "result": {"restored_root": str(restored), "metadata_warnings": []},
    }
    historical_check = {"status": "passed", "result": {"historical": True}}
    write_state(args, status="failed", steps={
        "restore": restore_step,
        "inspect": historical_check,
        "verify_full": historical_check,
        "independent_compare": {"status": "passed", "files": 1},
    })
    args.resume = True

    acceptance = driver.Acceptance(args)

    assert acceptance.state["steps"]["restore"] == restore_step
    assert "inspect" not in acceptance.state["steps"]
    assert "verify_full" not in acceptance.state["steps"]
    assert "independent_compare" not in acceptance.state["steps"]
    assert acceptance.state["status"] != "completed"
    driver.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "wrong-path"])
def test_passed_restore_reuse_rejects_missing_or_mismatched_root(driver, args, case):
    acceptance = driver.Acceptance(args)
    expected_root = args.restore / args.source.name
    recorded_root = expected_root
    if case == "wrong-path":
        expected_root.mkdir(parents=True)
        recorded_root = args.report / "unrelated-restored-tree"
        recorded_root.mkdir()
    old = {"status": "passed", "result": {"restored_root": str(recorded_root)}}
    acceptance.state["steps"]["restore"] = old

    with pytest.raises(RuntimeError):
        acceptance.run("restore", ["restore", args.output / "archive.json", args.restore])

    assert acceptance.state["status"] != "completed"
    driver.subprocess.Popen.assert_not_called()
    assert not list(args.report.glob("restore-*.stdout.log"))


def test_independent_compare_rehashes_even_when_old_comparison_passed(driver, args, monkeypatch):
    acceptance = driver.Acceptance(args)
    acceptance.state["steps"]["independent_compare"] = {"status": "passed", "files": 1}
    record = {"kind": "dir", "size": 0, "creation_ns": 100,
              "mtime_ns": 200, "attributes": 0x10}
    baseline = {".": record, "image.bin": {**record, "kind": "file", "size": 1, "attributes": 0x20}}
    (args.report / "source-before.json").write_text(json.dumps(baseline), encoding="utf-8")
    args.output.mkdir()
    with driver.sqlite3.connect(args.output / "manifest.sqlite") as db:
        db.execute("CREATE TABLE entries(path TEXT, kind TEXT, size INTEGER, sha256 TEXT)")
        db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?)", [
            (".", "dir", 0, None),
            ("image.bin", "file", 1, "A" * 64),
        ])
    db.close()
    monkeypatch.setattr(driver, "inventory", Mock(return_value=baseline))
    hashes = Mock(side_effect=["A" * 64, "B" * 64])
    monkeypatch.setattr(driver, "digest", hashes)
    monkeypatch.setattr(acceptance, "sample", Mock())

    with pytest.raises(RuntimeError, match="Independent read-back mismatch"):
        acceptance.compare()

    assert hashes.call_count == 2
    assert hashes.call_args_list[0].args == (args.source / "image.bin",)
    assert hashes.call_args_list[1].args == (args.restore / args.source.name / "image.bin",)
    result = acceptance.state["steps"]["independent_compare"]
    assert result["status"] == "failed"
    assert result["content_errors"] == [{"file_content_mismatch": "image.bin"}]
    driver.subprocess.Popen.assert_not_called()


def test_telemetry_failure_does_not_abandon_waiting_for_application(driver, args, monkeypatch):
    acceptance = driver.Acceptance(args)
    sample = Mock(side_effect=OSError("Simulated transient telemetry failure"))
    monkeypatch.setattr(acceptance, "sample", sample)
    process = SimpleNamespace(pid=24680, returncode=None)
    waits = []

    def wait(*, timeout):
        waits.append(timeout)
        if len(waits) == 1:
            raise driver.subprocess.TimeoutExpired("fake-application", timeout)
        process.returncode = 0
        return 0

    process.wait = wait

    def launch(argv, **kwargs):
        assert argv[0] == str(args.exe.resolve())
        assert kwargs["shell"] is False
        assert kwargs["stdin"] == driver.subprocess.DEVNULL
        kwargs["stdout"].write(b'{"ok": true}\n')
        return process

    popen = Mock(side_effect=launch)
    monkeypatch.setattr(driver.subprocess, "Popen", popen)
    driver.live_process_stamp.side_effect = None
    driver.live_process_stamp.return_value = 123456789

    assert acceptance.run("fake_step", ["inspect", "fake-archive.json"]) == {"ok": True}

    assert waits == [15, 15]
    assert sample.call_count == 3  # Two supervision samples and the final sample.
    popen.assert_called_once()
    step = acceptance.state["steps"]["fake_step"]
    assert step["exit_code"] == 0
    assert step["status"] == "passed"
    assert step["telemetry_error_count"] == 2
    assert "Simulated transient telemetry failure" in step["last_telemetry_error"]
    persisted = json.loads(acceptance.state_path.read_text(encoding="utf-8"))
    assert persisted["steps"]["fake_step"]["status"] == "passed"


@pytest.mark.parametrize("phase", ["verify_full", "restore"])
def test_sampling_never_opens_retiring_operation_journals(driver, args, monkeypatch, phase):
    acceptance = driver.Acceptance(args)
    journal = args.cache / "verify-cache" / "verify-blocks-fixture" / "manifest.sqlite"
    journal.parent.mkdir(parents=True)
    journal.touch()
    log = args.report / "step.stdout.log"
    log.write_text("[30] block2_restore_precomp ...\n", encoding="utf-8")
    acceptance.state["steps"][phase] = {"stdout": str(log)}
    connect = Mock(side_effect=AssertionError("Live journal must not be opened"))
    monkeypatch.setattr(driver.sqlite3, "connect", connect)

    acceptance.sample(phase)

    connect.assert_not_called()
    assert acceptance.state["latest_sample"]["latest_tool_log"] == "[30] block2_restore_precomp ..."


@pytest.mark.parametrize("session", [None, "session-" + "a" * 32])
def test_pack_sampling_explicitly_closes_sqlite_readers(driver, args, monkeypatch, session):
    acceptance = driver.Acceptance(args)
    pool = args.cache / "pack-cache"
    root = pool / session if session else pool
    journal = root / "job-fixture" / "manifest.sqlite"
    journal.parent.mkdir(parents=True)
    connection = driver.sqlite3.connect(journal)
    connection.execute("CREATE TABLE stages (name TEXT, status TEXT)")
    connection.execute("INSERT INTO stages VALUES ('scan', 'completed')")
    connection.commit()
    connection.close()
    original = driver.sqlite3.connect
    opened = []

    def connect(*positional, **keywords):
        reader = original(*positional, **keywords)
        opened.append(reader)
        return reader

    monkeypatch.setattr(driver.sqlite3, "connect", connect)
    acceptance.sample("pack")

    assert len(opened) == 1
    with pytest.raises(driver.sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
