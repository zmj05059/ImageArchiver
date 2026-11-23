"""Bounded safety tests for the 1.4.2 external acceptance driver.

No user data, archiver EXEs or compression tools are started by these tests.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def driver():
    spec = importlib.util.spec_from_file_location("real142_test", Path(__file__).parents[1] / "packaging" / "accept_real_dataset_142.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def args(tmp_path, driver):
    paths = {key: tmp_path / key for key in driver.PATH_FIELDS}
    paths["output"] = tmp_path / "delivery.iar"
    paths["source"].mkdir()
    paths["exe"].write_bytes(b"not an executable")
    argv = [value for key, path in paths.items() for value in ("--" + key, str(path))]
    return driver.parser().parse_args([*argv, "--expected-version", "1.4.2", "--expected-sha256", driver.digest(paths["exe"])])


def instance(driver, args, monkeypatch):
    args.report.mkdir(exist_ok=True)
    monkeypatch.setattr(driver, "live_process_stamp", lambda pid: 123)
    return driver.Acceptance142(args)


@pytest.mark.parametrize("field", ["report", "cache", "restore", "output"])
def test_sources_never_contain_writable_roots(driver, args, field):
    setattr(args, field, args.source / ("bad.iar" if field == "output" else "bad"))
    with pytest.raises(RuntimeError, match="overlap"):
        driver.prepare_paths(args)
    assert list(args.source.iterdir()) == []


def test_new_paths_are_exclusive(driver, args):
    args.cache.mkdir()
    with pytest.raises(RuntimeError, match="must be new"):
        driver.prepare_paths(args)
    assert not args.report.exists()


def test_nested_targets_are_rejected(driver, args):
    args.restore = args.cache / "restored"
    with pytest.raises(RuntimeError, match="non-nested"):
        driver.prepare_paths(args)


def test_reparse_is_detected_before_resolution(driver, args, monkeypatch):
    original = Path.lstat
    def lstat(path):
        result = original(path)
        return SimpleNamespace(st_file_attributes=0x400) if path == args.source else result
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(RuntimeError, match="Reparse"):
        driver.safe_path(args.source / "does-not-exist")


def test_lifecycle_uses_decode_concurrency_not_reduced_pack(driver, args):
    source = 58534959975
    one = 8 * (512 * driver.MIB + 32 * driver.MIB) + 2 * driver.GIB
    plan = {"scratch_peak_policy_bytes": one, "aggregate_scratch_policy_bytes": one, "delivery_budget_bytes": 65000000000}
    result = driver.lifecycle_budget(plan, source, args,
        key_for=lambda p: "Z" if p == args.output.parent else "E", free_for=lambda p: 200 * driver.GIB)
    assert result["decode_scratch_bytes"] == 2 * one
    assert result["volumes"]["E"]["required_bytes"] == 74104216423


def test_same_volume_is_summed_and_insufficient_space_fails(driver, args):
    plan = {"scratch_peak_policy_bytes": 10, "aggregate_scratch_policy_bytes": 20, "delivery_budget_bytes": 1000}
    result = driver.lifecycle_budget(plan, 5000, args, key_for=lambda p: "one-volume", free_for=lambda p: 1)
    assert len(result["volumes"]) == 1
    assert result["volumes"]["one-volume"]["required_bytes"] == result["decode_scratch_bytes"] + 6000 + 2 * driver.GIB
    assert not result["passed"]


def test_completed_products_are_not_double_budgeted(driver, args):
    plan = {"scratch_peak_policy_bytes": 10, "aggregate_scratch_policy_bytes": 20, "delivery_budget_bytes": 1000}
    result = driver.lifecycle_budget(plan, 5000, args, packed=True, restored=True,
        key_for=lambda p: "one-volume", free_for=lambda p: 100 * driver.GIB)
    assert result["volumes"]["one-volume"]["required_bytes"] == result["decode_scratch_bytes"] + 2 * driver.GIB


def test_resume_configuration_and_active_identity(driver, args):
    config = driver.configuration(args)
    state = {"config": config, "config_hash": driver.configuration_hash(config), "status": "failed",
             "driver": {"pid": 456, "process_creation_time": 100}, "steps": {}}
    with pytest.raises(RuntimeError, match="still active"):
        driver.assert_resume_safe(state, config, stamp=lambda pid: 100)
    driver.assert_resume_safe(state, config, stamp=lambda pid: 101)  # PID reused, never kill it.
    changed = {**config, "decode_workers": 3}
    with pytest.raises(RuntimeError, match="differs"):
        driver.assert_resume_safe(state, changed, stamp=lambda pid: None)
    state["status"] = "completed"
    with pytest.raises(RuntimeError, match="immutable"):
        driver.assert_resume_safe(state, config, stamp=lambda pid: None)


def test_all_sampling_phases_avoid_sqlite(driver, args, monkeypatch):
    task = instance(driver, args, monkeypatch)
    connect = Mock(side_effect=AssertionError("No active DB access"))
    monkeypatch.setattr(driver.sqlite3, "connect", connect)
    for phase in ("plan", "pack", "verify_full", "restore", "independent_compare"):
        task.sample(phase)
    connect.assert_not_called()


def test_independent_baseline_is_hashed_and_identity_checked(driver, args, monkeypatch):
    (args.source / "a.bin").write_bytes(b"valuable bytes")
    task = instance(driver, args, monkeypatch)
    rows = task.baseline()
    assert rows["a.bin"]["sha256"] == driver.digest(args.source / "a.bin")
    assert task.baseline() == rows
    (args.report / "source-before.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="baseline"):
        task.baseline()


def comparison_fixture(driver, args):
    restored = args.restore / args.source.name
    restored.mkdir(parents=True)
    (args.source / "empty").mkdir()
    (restored / "empty").mkdir()
    (args.source / "a.bin").write_bytes(b"original")
    (restored / "a.bin").write_bytes(b"original")
    rows = driver.inventory(args.source)
    rows["a.bin"]["sha256"] = driver.digest(args.source / "a.bin")
    args.output.mkdir()
    connection = driver.sqlite3.connect(args.output / "manifest.sqlite")
    connection.execute("CREATE TABLE entries(path TEXT, kind TEXT, size INT, creation_ns INT, mtime_ns INT, attributes INT, sha256 TEXT)")
    connection.executemany("INSERT INTO entries VALUES(?,?,?,?,?,?,?)", [
        (name, row["kind"], row["size"], row["creation_ns"], row["mtime_ns"], row["attributes"], row.get("sha256"))
        for name, row in rows.items()])
    connection.commit()
    connection.close()
    descriptor = args.output / "archive.json"
    descriptor.write_text(json.dumps({"manifest": {"bytes": (args.output / "manifest.sqlite").stat().st_size,
        "sha256": driver.digest(args.output / "manifest.sqlite")}}), encoding="utf-8")
    args.descriptor_sha = driver.digest(descriptor)
    return restored, rows


def test_minimal_comparison_retains_sha_empty_dirs_and_closes_db(driver, args, monkeypatch):
    restored, rows = comparison_fixture(driver, args)
    opened, original = [], driver.sqlite3.connect
    def connect(*positional, **keywords):
        connection = original(*positional, **keywords)
        opened.append(connection)
        return connection
    monkeypatch.setattr(driver.sqlite3, "connect", connect)
    result = driver.compare_closed(args.source, restored, args.output, rows, "minimal", args.report.with_suffix(".jsonl"),
                                   expected_descriptor_sha256=args.descriptor_sha)
    assert result["files"] == 1 and result["directories_including_root"] == 2
    with pytest.raises(driver.sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


@pytest.mark.parametrize("damage", ["same-size-bytes", "missing-empty", "extra-file", "source-attributes", "manifest-kind"])
def test_independent_check_finds_damage(driver, args, damage):
    restored, rows = comparison_fixture(driver, args)
    if damage == "same-size-bytes":
        (restored / "a.bin").write_bytes(b"modified")
    elif damage == "missing-empty":
        (restored / "empty").rmdir()
    elif damage == "extra-file":
        (restored / "extra").write_bytes(b"extra")
    elif damage == "source-attributes":
        rows["a.bin"]["attributes"] ^= 0x20
    else:
        db = driver.sqlite3.connect(args.output / "manifest.sqlite")
        db.execute("UPDATE entries SET kind='dir' WHERE path='a.bin'")
        db.commit()
        db.close()
        descriptor = args.output / "archive.json"
        descriptor.write_text(json.dumps({"manifest": {"bytes": (args.output / "manifest.sqlite").stat().st_size,
            "sha256": driver.digest(args.output / "manifest.sqlite")}}), encoding="utf-8")
        args.descriptor_sha = driver.digest(descriptor)
    with pytest.raises(RuntimeError):
        driver.compare_closed(args.source, restored, args.output, rows, "minimal", args.report.with_suffix(".jsonl"),
                              expected_descriptor_sha256=args.descriptor_sha)


def test_basic_mode_checks_creation_time(driver, args):
    restored, rows = comparison_fixture(driver, args)
    row = rows["a.bin"]
    # Explicitly ensure a difference even on coarse filesystem clocks.
    os.utime(restored / "a.bin", ns=(row["mtime_ns"] + 100000, row["mtime_ns"] + 100000))
    with pytest.raises(RuntimeError, match="metadata differs"):
        driver.compare_closed(args.source, restored, args.output, rows, "basic", args.report.with_suffix(".jsonl"),
                              expected_descriptor_sha256=args.descriptor_sha)


@pytest.mark.parametrize("change", ["source-add", "restore-add", "manifest", "descriptor"])
def test_comparison_checks_trees_and_seals_again_at_end(driver, args, change):
    restored, rows = comparison_fixture(driver, args)
    def mutate(count):
        if change == "source-add":
            (args.source / "new-at-end").write_bytes(b"new")
        elif change == "restore-add":
            (restored / "new-at-end").mkdir()
        else:
            path = args.output / ("manifest.sqlite" if change == "manifest" else "archive.json")
            with path.open("ab") as stream:
                stream.write(b"changed")
    with pytest.raises(RuntimeError, match="changed"):
        driver.compare_closed(args.source, restored, args.output, rows, "minimal", args.report.with_suffix(".jsonl"),
                              mutate, expected_descriptor_sha256=args.descriptor_sha)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1"])
def test_deadline_must_be_finite_and_positive(driver, value):
    with pytest.raises(driver.argparse.ArgumentTypeError):
        driver.positive_deadline(value)


@pytest.mark.parametrize("failure", ["none", "assignment", "state-write"])
def test_owned_runner_cleans_and_handshake_follows_assignment(driver, args, monkeypatch, failure):
    task = instance(driver, args, monkeypatch)
    events = []
    class Job:
        def assign(self, process):
            events.append("assigned")
            if failure == "assignment":
                raise OSError("assignment failed")
        def close(self):
            events.append("job-closed")
    class Pipe(io.BytesIO):
        def write(self, data):
            events.append("handshake")
            process.returncode = 0
            return super().write(data)
    process = SimpleNamespace(pid=456, returncode=None, stdin=Pipe())
    process.poll = lambda: process.returncode
    process.kill = lambda: (events.append("killed"), setattr(process, "returncode", 1))
    process.wait = lambda timeout: events.append("joined")
    def popen(*positional, **keywords):
        keywords["stdout"].write(b'{"ok": true}')
        return process
    monkeypatch.setattr(driver._frozen, "_WindowsJob", Job)
    monkeypatch.setattr(driver.subprocess, "Popen", popen)
    if failure == "state-write":
        original = task.flush
        def flush():
            if task.state["steps"].get("probe", {}).get("pid") and "joined" not in events:
                raise OSError("cannot persist child identity")
            original()
        monkeypatch.setattr(task, "flush", flush)
    if failure == "none":
        assert task.run("probe", ["inspect", "fixture"]) == {"ok": True}
        assert events.index("assigned") < events.index("handshake")
    else:
        with pytest.raises(OSError):
            task.run("probe", ["inspect", "fixture"])
        assert "handshake" not in events
    assert "job-closed" in events and "joined" in events


def test_owned_runner_records_timeout_and_cleanup_failure(driver, args, monkeypatch):
    task = instance(driver, args, monkeypatch)
    args.command_timeout = 0.5
    events = []
    class Job:
        def assign(self, process):
            pass
        def close(self):
            events.append("job-close")
            raise OSError("close failed")
    process = SimpleNamespace(pid=456, returncode=None, stdin=io.BytesIO())
    process.poll = lambda: process.returncode
    process.kill = lambda: setattr(process, "returncode", 1)
    process.wait = lambda timeout: events.append("joined")
    monkeypatch.setattr(driver._frozen, "_WindowsJob", Job)
    monkeypatch.setattr(driver.subprocess, "Popen", lambda *a, **kw: process)
    ticks = iter([0, 1, 2])
    monkeypatch.setattr(driver.time, "monotonic", lambda: next(ticks))
    with pytest.raises(OSError, match="close failed"):
        task.run("probe", ["inspect", "fixture"])
    assert events == ["job-close", "joined"]
    entry = task.state["steps"]["probe"]
    assert entry["status"] == "failed" and "TimeoutError" in entry["error"]
    assert "close failed" in entry["cleanup_error"] and entry["exit_code"] == 1


@pytest.mark.parametrize("session", [None, "session-" + "a" * 32])
def test_checkpoint_requires_exact_scope_and_parameters(driver, args, monkeypatch, session):
    task = instance(driver, args, monkeypatch)
    pool = args.cache / "pack-cache"
    root = pool / session if session else pool
    job = root / "job-fixture"
    job.mkdir(parents=True)
    marker = job / "block-job.json"
    options = {"cpu_threads": 7, "memory_budget_mb": 8192, "dictionary_mb": 128, "compression_level": 7,
        "precomp_intense": False, "solid": True, "srep_accelerator": 2, "block_workers": 2,
        "metadata_policy": "basic", "media_policy": "separate", "similarity_order": False,
        "full_verify": True, "ntfs_metadata": "none", "volume_size_bytes": 4096 * driver.MIB,
        "chunk_size_bytes": 256 * driver.MIB}
    config = {"format": "image-archiver-blocks", "source": str(args.source), "output": str(args.output),
        "job_dir": str(job), "cache_roots": [str(root)], "options": options}
    driver.save(marker, config)
    assert task.checkpoint(marker) == job
    if session:
        config["cache_roots"] = [str(pool / ("session-" + "b" * 32))]
        config["known_cache_roots"] = [str(root), *config["cache_roots"]]
        driver.save(marker, config)
        assert task.checkpoint(marker) == job
    options["full_verify"] = False
    driver.save(marker, config)
    with pytest.raises(RuntimeError, match="parameters differ"):
        task.checkpoint(marker)
    config["source"] = str(args.report)
    driver.save(marker, config)
    with pytest.raises(RuntimeError, match="ownership differs"):
        task.checkpoint(marker)


@pytest.mark.parametrize("suffix", ["unowned", "session-invalid", "session-" + "a" * 31,
                                   "session-" + "a" * 32 + "/nested", "../outside"])
def test_checkpoint_cache_root_rejects_unowned_or_nested_layout(driver, args, suffix):
    pool = args.cache / "pack-cache"
    assert not driver.owned_cache_root(pool / suffix, pool)


def test_execute_resume_replans_reverifies_and_never_overwrites_restore(driver, args, monkeypatch):
    task = instance(driver, args, monkeypatch)
    args.output.mkdir()
    descriptor = args.output / "archive.json"
    descriptor.write_text("{}", encoding="utf-8")
    restored = args.restore / args.source.name
    restored.mkdir(parents=True)
    task.state["steps"] = {
        "plan": {"status": "passed", "result": {"old": True}},
        "pack": {"status": "passed", "result": {"archive": str(descriptor), "sha256": driver.digest(descriptor),
                                                   "full_verify": True, "blocks": 1}},
        "restore": {"status": "passed", "result": {"restored_root": str(restored)}}}
    monkeypatch.setattr(task, "baseline", lambda: {".": {"kind": "dir", "size": 0}})
    commands = []
    def run(name, command, **kwargs):
        commands.append(name)
        assert name not in ("pack", "restore")
        return {"version": "ImageArchiver 1.4.2", "plan": {"can_start": False},
                "inspect": {}, "verify_full": {"full_test": "passed"}}[name]
    monkeypatch.setattr(task, "run", run)
    monkeypatch.setattr(driver, "lifecycle_budget", lambda *a, **kw: {"passed": True})
    compare = Mock(return_value={"status": "passed", "files": 0})
    monkeypatch.setattr(driver, "compare_closed", compare)
    task.execute()
    assert commands == ["version", "plan", "inspect", "verify_full"]
    compare.assert_called_once()
    assert task.state["status"] == "completed"


@pytest.mark.parametrize("damage", ["pack-unverified", "pack-empty", "pack-bool-count", "pack-identity", "restore-warning"])
def test_resume_rechecks_semantic_acceptance_and_retains_rejected_results(driver, args, monkeypatch, damage):
    task = instance(driver, args, monkeypatch)
    args.output.mkdir()
    descriptor = args.output / "archive.json"
    descriptor.write_text("{}", encoding="utf-8")
    restored = args.restore / args.source.name
    restored.mkdir(parents=True)
    pack_result = {"archive": str(descriptor), "sha256": driver.digest(descriptor), "full_verify": True, "blocks": 1}
    restore_result = {"restored_root": str(restored), "metadata_warnings": []}
    if damage == "pack-unverified":
        pack_result["full_verify"] = False
    elif damage == "pack-empty":
        pack_result["blocks"] = 0
    elif damage == "pack-bool-count":
        pack_result["blocks"] = True
    elif damage == "pack-identity":
        pack_result["sha256"] = "0" * 64
    else:
        restore_result["metadata_warnings"] = ["metadata operation failed"]
    task.state["steps"] = {
        "pack": {"status": "passed", "result": pack_result, "stdout": "retained-pack.log"},
        "restore": {"status": "passed", "result": restore_result, "stdout": "retained-restore.log"}}
    monkeypatch.setattr(task, "baseline", lambda: {".": {"kind": "dir", "size": 0}})
    commands = []
    def run(name, command, **kwargs):
        commands.append(name)
        assert name not in ("pack", "restore")
        return {"version": "ImageArchiver 1.4.2", "plan": {"can_start": False},
                "inspect": {}, "verify_full": {"full_test": "passed"}}[name]
    monkeypatch.setattr(task, "run", run)
    monkeypatch.setattr(driver, "lifecycle_budget", lambda *a, **kw: {"passed": True})
    compare = Mock(side_effect=AssertionError("Rejected results must not reach final comparison"))
    monkeypatch.setattr(driver, "compare_closed", compare)
    with pytest.raises(RuntimeError):
        task.execute()
    compare.assert_not_called()
    name = "restore" if damage == "restore-warning" else "pack"
    stored = json.loads((args.report / "acceptance.json").read_text(encoding="utf-8"))
    rejected = stored["steps"][name]
    assert stored["status"] == "failed" and rejected["status"] == "failed"
    assert rejected["result"] == (restore_result if name == "restore" else pack_result)
    assert rejected["stdout"] == "retained-" + name + ".log"
    assert rejected["validation_error"]


def test_failed_fresh_plan_preserves_successful_pack_and_restore(driver, args, monkeypatch):
    task = instance(driver, args, monkeypatch)
    previous_pack = {"status": "passed", "result": {"archive": "recorded"}}
    previous_restore = {"status": "passed", "result": {"restored_root": "recorded"}}
    task.state["steps"].update(pack=previous_pack, restore=previous_restore,
                               plan={"status": "passed", "result": {"can_start": True}})
    monkeypatch.setattr(task, "baseline", lambda: {".": {"kind": "dir", "size": 0}})
    commands = []
    def run(name, *a, **kw):
        commands.append(name)
        if name == "version":
            return "ImageArchiver 1.4.2"
        assert name == "plan"
        task.state["steps"][name] = {"status": "failed", "error": "new plan failed"}
        raise RuntimeError("new plan failed")
    monkeypatch.setattr(task, "run", run)
    with pytest.raises(RuntimeError, match="new plan failed"):
        task.execute()
    assert task.state["steps"]["pack"] == previous_pack
    assert task.state["steps"]["restore"] == previous_restore
    assert commands == ["version", "plan"]
    stored = json.loads((args.report / "acceptance.json").read_text(encoding="utf-8"))
    assert stored["status"] == "failed" and stored["steps"]["pack"] == previous_pack
