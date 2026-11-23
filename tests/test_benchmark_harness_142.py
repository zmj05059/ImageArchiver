"""Benchmark evidence must be bounded and never open an active manifest."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

PACKAGING = Path(__file__).parents[1] / "packaging"
sys.path.insert(0, str(PACKAGING))
SPEC = importlib.util.spec_from_file_location("benchmark_driver_142", PACKAGING / "benchmark_142.py")
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def test_stage_concurrency_counts_distinct_blocks():
    stages = [dict(name="block00000001_tar", started_ns=1, finished_ns=8),
              dict(name="block00000001_hash", started_ns=2, finished_ns=6),
              dict(name="block00000002_tar", started_ns=7, finished_ns=9)]
    result = driver.stage_concurrency(stages)
    assert result["maximum_distinct_blocks_with_overlapping_completed_stages"] == 2
    assert driver.stage_concurrency(stages[:2])["pack_stage_overlap_observed"] is False
    stages[2]["started_ns"] = 8
    assert driver.stage_concurrency(stages)["pack_stage_overlap_observed"] is False


def test_cache_sampling_never_opens_sqlite_and_bounds_entries(tmp_path, monkeypatch):
    (tmp_path / "manifest.sqlite").write_bytes(b"not a database")
    (tmp_path / "payload.tar").write_bytes(b"abcd")
    monkeypatch.setattr(driver.sqlite3, "connect", lambda *a, **kw: pytest.fail("active SQLite read"))
    full = driver.cache_snapshot([tmp_path], time_budget_seconds=10)
    assert full["complete"] and full["logical_bytes"] == 18
    limited = driver.cache_snapshot([tmp_path], max_entries=1, time_budget_seconds=10)
    assert not limited["complete"] and limited["entries_examined"] == 1
    missing = driver.cache_snapshot([tmp_path / "missing"])
    assert not missing["complete"] and missing["errors"] == 1


def make_bundle(root):
    root.mkdir()
    path = root / "manifest.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE archive_info(key TEXT, value TEXT);
            CREATE TABLE blocks(id INTEGER, raw_bytes INTEGER, status TEXT, record_json TEXT);
            CREATE TABLE stages(name TEXT, started_ns INTEGER, finished_ns INTEGER,
                elapsed_ms INTEGER, command_json TEXT, status TEXT);
        """)
        db.executemany("INSERT INTO archive_info VALUES (?,?)", [
            ("archive_id", "fixture"), ("archive_status", "verified"),
            ("options_json", '{"dictionary_mb":128,"block_workers":2}')])
        record = dict(recipe="tar-precomp-srep-7z", verified=True,
                      effective_parameters={"dictionary_mb":64, "memory_budget_mb":4096},
                      container_method="LZMA2", tar={"bytes":200}, archive={"bytes":100})
        db.execute("INSERT INTO blocks VALUES (?,?,?,?)", (1, 200, "verified", json.dumps(record)))
        db.execute("INSERT INTO stages VALUES (?,?,?,?,?,?)", ("block00000001_tar", 1, 20, 19, "[]", "completed"))
        db.commit()
    descriptor = dict(archive_id="fixture", blocks=1, format="image-archiver-blocks", version=2,
                      manifest={"bytes":path.stat().st_size, "sha256":driver.digest(path)})
    (root / "archive.json").write_text(json.dumps(descriptor), encoding="utf-8")
    return path


def test_published_evidence_requires_exit_and_closes_reader(tmp_path, monkeypatch):
    root = tmp_path / "archive.iar"
    path = make_bundle(root)
    with pytest.raises(RuntimeError, match="process completion"):
        driver.published_bundle_evidence(root, {"status":"running"})
    real_connect = sqlite3.connect
    closed = []
    class Connection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            return super().close()
    monkeypatch.setattr(driver.sqlite3, "connect", lambda *a, **kw: real_connect(*a, factory=Connection, **kw))
    evidence = driver.published_bundle_evidence(root, {"status":"passed", "exit_code":0})
    assert closed == [True]
    assert evidence["actual_dictionary_mib_values"] == [64]
    assert evidence["recorded_options"]["dictionary_mb"] == 128
    assert evidence["manifest_reader_closed"]
    # A source manifest mutation must invalidate evidence, not silently refresh it.
    with path.open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(RuntimeError, match="hash differs"):
        driver.published_bundle_evidence(root, {"status":"passed", "exit_code":0})


def test_benchmark_owned_run_records_result(tmp_path):
    state = {}
    result = driver.run_step([sys.executable, "-I", "-c", 'print("{\\"passed\\":true}")'],
        os.environ.copy(), [], tmp_path, "probe", state, lambda: None, resources=True)
    assert result == {"passed": True}
    assert state["probe"]["status"] == "passed"
    assert state["probe"]["exit_code"] == 0


def test_video_separate_is_explicit_and_lossless():
    assert driver.CASE_MEDIA_POLICY["new-512-video-separate"] == "separate"
    assert driver.CASES["new-512-video-separate"] == ("new", 512, 1, 7, False)
    assert driver.CASE_MEDIA_POLICY["new-512-store-parallel2-separated"] == "separate"
    assert driver.CASES["new-512-store-parallel2-separated"] == ("new", 512, 2, 0, False)


@pytest.mark.parametrize("workers", [2, 3, 4, 6])
def test_controlled_cases_only_differ_in_workers(workers):
    name = f"new-512-store-parallel{workers}-separated"
    assert name in driver.LIFECYCLE_CASES
    assert driver.CASES[name] == ("new", 512, workers, 0, False)
    assert driver.CASE_MEDIA_POLICY[name] == "separate"


def specs():
    records = [{"relative": "photos/a.jpg", "bytes": 6*driver.GIB}]
    return [driver.case_space_spec(str(n), records, n) for n in (2, 3, 4, 6)]


def budget(tmp_path, *, same=False, states=None, free=1000*driver.GIB, sample=0, policies=None):
    run, cache = tmp_path / "run", tmp_path / "cache"
    return driver.lifecycle_budget(policies or specs(), run, cache, states=states,
        sample_bytes=sample, key_for=lambda path: "shared" if same else path.name,
        free_for=lambda path: free)


def test_lifecycle_sequential_scratch_and_all_retained_outputs(tmp_path):
    policies = specs()
    result = budget(tmp_path, sample=6*driver.GIB)
    assert result["passed"]
    run, cache = result["volumes"]["run"], result["volumes"]["cache"]
    assert cache["scratch_bytes"] == 37.5*driver.GIB
    assert cache["required_bytes"] == 43.5*driver.GIB
    assert run["future_retained_bytes"] == 6*driver.GIB + sum(p["delivery_bytes"] + 7*driver.GIB for p in policies)
    assert result["space_is_reserved"] is False
    assert sum(p["decode_scratch_bytes"] for p in policies) > cache["scratch_bytes"]


def test_same_volume_aliases_add_demands_not_free_space(tmp_path):
    split = budget(tmp_path)
    combined = budget(tmp_path, same=True)
    assert len(combined["volumes"]) == 1
    row = combined["volumes"]["shared"]
    assert row["required_bytes"] == sum(r["required_bytes"] for r in split["volumes"].values()) - 2*driver.GIB
    assert not budget(tmp_path, same=True, free=row["required_bytes"]-1)["passed"]


def test_fresh_budget_only_excludes_validated_existing_outputs(tmp_path):
    fresh = budget(tmp_path)
    accepted = budget(tmp_path, states={"2": {"pack_validated": True, "restore_validated": True}})
    assert fresh["volumes"]["run"]["required_bytes"] - accepted["volumes"]["run"]["required_bytes"] == specs()[0]["delivery_bytes"] + 6*driver.GIB
    # An exit status without semantic acceptance cannot reduce future capacity.
    unvalidated = budget(tmp_path, states={"2": {"steps": {"pack": {"status": "passed"}}}})
    assert unvalidated == fresh
    assert not budget(tmp_path, free=1)["passed"]
    for status in ("failed", "unsupported"):
        with pytest.raises(RuntimeError, match="cannot be credited"):
            budget(tmp_path, states={"2": {"status": status}})


def test_decoder_policy_survives_encoder_reduction(tmp_path):
    policy = specs()[-1]
    original_decode = policy["decode_scratch_bytes"]
    driver.merge_frozen_plan(policy, dict(can_start=True, source_bytes=6*driver.GIB,
        chunk_bytes=512*driver.MIB, delivery_budget_bytes=1,
        scratch_peak_policy_bytes=100, aggregate_scratch_policy_bytes=200))
    assert policy["decode_scratch_bytes"] == original_decode
    result = budget(tmp_path, policies=[policy], states={"6": {"pack_validated": True}})
    assert result["volumes"]["cache"]["scratch_bytes"] == original_decode


@pytest.mark.parametrize("change", [{"can_start": False}, {"source_bytes": 2},
    {"chunk_bytes": 1024}, {"delivery_budget_bytes": -1}, {"aggregate_scratch_policy_bytes": True}])
def test_invalid_frozen_plan_is_rejected(change):
    plan = dict(can_start=True, source_bytes=6*driver.GIB, chunk_bytes=512*driver.MIB,
                delivery_budget_bytes=1, scratch_peak_policy_bytes=100, aggregate_scratch_policy_bytes=200)
    plan.update(change)
    with pytest.raises(RuntimeError):
        driver.merge_frozen_plan(specs()[0], plan)


def test_safe_roots_reject_existing_overlapping_executable_and_volume_roots(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    exe = tmp_path / "bin" / "program.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"fake")
    driver.validate_new_roots(source, tmp_path / "run", tmp_path / "cache", [exe])
    for run, cache in [(source, None), (source / "run", None), (tmp_path / "bin" / "run", None),
                       (tmp_path / "run", tmp_path / "run" / "cache"), (Path(tmp_path.anchor), None)]:
        with pytest.raises(ValueError):
            driver.validate_new_roots(source, run, cache, [exe])


def test_safe_absolute_rejects_reparse_ancestor_without_following(tmp_path, monkeypatch):
    root = tmp_path / "parent"
    root.mkdir()
    original = driver.meta
    def checked(path):
        if path == root:
            raise ValueError("Reparse points are not accepted")
        return original(path)
    monkeypatch.setattr(driver, "meta", checked)
    with pytest.raises(ValueError, match="Reparse"):
        driver.safe_absolute(root / "new-run")


def semantic_fixture(tmp_path):
    archive = tmp_path / "archive.iar"
    archive.mkdir()
    descriptor = archive / "archive.json"
    descriptor.write_text('{"blocks":12}', encoding="utf-8")
    restored = tmp_path / "restored"
    restored.mkdir()
    context = dict(archive=archive, restored_root=restored, source_bytes=100, source_files=2, minimum_blocks=12)
    results = {
        "pack": dict(archive=str(descriptor), full_verify=True, blocks=12, sha256=driver.digest(descriptor),
                     source_summary={"files": 2, "bytes": 100}),
        "verify_full": dict(archive=str(descriptor), quick_test="passed", full_test="passed", manifest={"files":2, "bytes":100}),
        "restore": dict(restored_root=str(restored), metadata_warnings=[],
                        integrity={"files_checked":2, "extra":0, "missing":0, "hash_mismatches":0})}
    return context, results


@pytest.mark.parametrize("name,change", [
    ("pack", {"full_verify":False}), ("pack", {"blocks":11}), ("pack", {"sha256":"0"*64}),
    ("pack", {"source_summary":{"files":1,"bytes":100}}), ("pack", {"archive":"unrelated.json"}),
    ("verify_full", {"full_test":"not-requested"}), ("verify_full", {"manifest":{"files":2,"bytes":101}}),
    ("restore", {"metadata_warnings":["failed timestamp"]}), ("restore", {"metadata_warnings":None}),
    ("restore", {"restored_root":"unrelated"}), ("restore", {"integrity":{"files_checked":2,"extra":1,"missing":0,"hash_mismatches":0}})])
def test_semantic_failures_despite_exit_zero(tmp_path, name, change):
    context, results = semantic_fixture(tmp_path)
    for stage, result in results.items():
        driver.validate_step_result(stage, result, **context)
    results[name].update(change)
    with pytest.raises(RuntimeError):
        driver.validate_step_result(name, results[name], **context)


def experiment_evidence(workers=2):
    options = dict(archive_mode="blocks", block_workers=workers, chunk_size_bytes=512*driver.MIB,
        compression_level=0, dictionary_mb=0, cpu_threads=7, memory_budget_mb=8192,
        media_policy="separate", metadata_policy="basic", ntfs_metadata="none", full_verify=True,
        precomp_intense=False, similarity_order=False, srep_accelerator=2)
    return dict(status="recorded", recorded_options=options,
                blocks=[dict(container_method="Copy", recipe="tar-precomp-srep-7z", fallback_reason=None,
                             effective_parameters={"dictionary_mb":0}) for _ in range(12)])


@pytest.mark.parametrize("mutation", ["workers", "metadata", "method", "dictionary", "blocks", "fallback", "recipe"])
def test_controlled_evidence_rejects_unintended_parameter_changes(mutation):
    evidence = experiment_evidence()
    context = dict(workers=2, cpu_threads=7, memory_mib=8192, minimum_blocks=12)
    driver.validate_experiment_evidence(evidence, **context)
    if mutation == "workers": evidence["recorded_options"]["block_workers"] = 3
    elif mutation == "metadata": evidence["recorded_options"]["metadata_policy"] = "minimal"
    elif mutation == "method": evidence["blocks"][0]["container_method"] = "LZMA2"
    elif mutation == "dictionary": evidence["blocks"][0]["effective_parameters"]["dictionary_mb"] = 64
    elif mutation == "fallback": evidence["blocks"][0]["fallback_reason"] = "expansion"
    elif mutation == "recipe": evidence["blocks"][0]["recipe"] = "tar-7z"
    else: evidence["blocks"].pop()
    with pytest.raises(RuntimeError, match="controlled"):
        driver.validate_experiment_evidence(evidence, **context)


def test_command_deadline_marks_failed_and_stops_owned_process(tmp_path, monkeypatch):
    import time
    state = {}
    owned = []
    real_popen = driver.subprocess.Popen
    def create(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        owned.append(process)
        return process
    monkeypatch.setattr(driver.subprocess, "Popen", create)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        driver.run_step([sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            os.environ.copy(), [], tmp_path, "timeout", state, lambda: None, timeout_seconds=0.1)
    assert time.monotonic() - started < 10
    assert state["timeout"]["status"] == "failed"
    # Windows may retain an exited PID while an inspection/traceback holds its
    # handle. A reaped process with an exit code is the relevant identity check.
    assert owned[0].poll() is not None
    assert state["timeout"]["exit_code"] is not None
    assert state["timeout"]["owned_process_cleanup_finished"]


def cli_setup(tmp_path, monkeypatch, extra=(), execute=False):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.jpg").write_bytes(b"a")
    exe = tmp_path / "bin" / "test.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"not executable; tests must never launch it")
    run, cache = tmp_path / "run", tmp_path / "cache"
    argv = ["benchmark", "--source", str(source), "--run-root", str(run), "--cache-root", str(cache),
        "--lifecycle-budget", "--new-exe", str(exe), "--expected-new-sha256", driver.digest(exe),
        "--cases", "new-512-store-parallel2-separated", *extra]
    if execute:
        argv.append("--execute")
    monkeypatch.setattr(sys, "argv", argv)
    return source, exe, run, cache


def test_read_only_plan_never_copies_or_launches(tmp_path, monkeypatch, capsys):
    _, _, run, cache = cli_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(driver, "prepare_sample", lambda *a: pytest.fail("copy during plan"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k: pytest.fail("product during plan"))
    assert driver.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["mode"] == "read-only-plan" and output["lifecycle_budget"] is not None
    assert not run.exists() and not cache.exists()


@pytest.mark.parametrize("extra", [
    ["--expected-new-sha256", "0"*64], ["--minimum-blocks", "12"],
    ["--cases", "new-legacy"], ["--datasets", "videos"], ["--step-timeout", "nan"]])
def test_invalid_experiment_refuses_before_copy_or_launch(tmp_path, monkeypatch, extra):
    _, _, run, cache = cli_setup(tmp_path, monkeypatch, extra, execute=True)
    monkeypatch.setattr(driver, "prepare_sample", lambda *a: pytest.fail("unexpected copy"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k: pytest.fail("unexpected product"))
    with pytest.raises(SystemExit) as error:
        driver.main()
    assert error.value.code == 2 and not run.exists() and not cache.exists()


def test_insufficient_initial_budget_refuses_without_copy(tmp_path, monkeypatch):
    _, _, run, cache = cli_setup(tmp_path, monkeypatch, execute=True)
    monkeypatch.setattr(driver.shutil, "disk_usage", lambda path: SimpleNamespace(free=1))
    monkeypatch.setattr(driver, "prepare_sample", lambda *a: pytest.fail("unexpected copy"))
    with pytest.raises(SystemExit):
        driver.main()
    assert not run.exists() and not cache.exists()


@pytest.mark.parametrize("failure", [None, "verify", "metadata", "descriptor", "runner",
                                     "space", "unsupported", "evidence", "pack", "plan", "block_count"])
def test_lifecycle_orchestration_uses_fresh_gates_and_stops_without_cleanup(tmp_path, monkeypatch, failure):
    """Mock CLI results only: never launch an ImageArchiver product or copy a source."""
    source, exe, run, cache = cli_setup(tmp_path, monkeypatch,
        ["--cases", "new-512-store-parallel2-separated,new-512-store-parallel3-separated"], execute=True)
    available = {"free": 1000*driver.GIB}
    monkeypatch.setattr(driver.shutil, "disk_usage", lambda path: SimpleNamespace(free=available["free"]))
    commands = []
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0,
        stdout="--compression-level {0,1,7} --media-policy --block-workers" if failure != "unsupported" else ""))
    def prepare(original, destination, selection):
        assert original == source
        # Return a synthetic sample identity; do not invoke copy helpers.
        return {"images": [{**row, "sha256": "A"*64, "sample_metadata": driver.meta(source / row["relative"])}
                           for row in selection["images"]]}
    monkeypatch.setattr(driver, "prepare_sample", prepare)
    def simulated(prefix, env, argv, directory, name, state, save_state, resources=False, timeout_seconds=None):
        commands.append((name, list(argv)))
        archive = directory / "archive.iar"
        descriptor = archive / "archive.json"
        if name == "space_plan":
            result = dict(can_start=failure != "plan", source_bytes=1, chunk_bytes=512*driver.MIB,
                delivery_budget_bytes=driver.GIB, scratch_peak_policy_bytes=3*driver.GIB,
                aggregate_scratch_policy_bytes=6*driver.GIB)
        elif name == "pack":
            archive.mkdir()
            descriptor.write_text('{"blocks":12}', encoding="utf-8")
            result = dict(archive=str(descriptor), blocks=13 if failure == "block_count" else 12, full_verify=failure != "pack",
                          sha256=driver.digest(descriptor), source_summary={"files":1, "bytes":1})
        elif name == "verify_full":
            result = dict(archive=str(descriptor), quick_test="passed",
                full_test="failed" if failure == "verify" else "passed", manifest={"files":1, "bytes":1})
        else:
            restored = directory / "restored" / "images"
            restored.mkdir(parents=True)
            result = dict(restored_root=str(restored), metadata_warnings=["warning"] if failure == "metadata" else [],
                          integrity={"files_checked":1,"extra":0,"missing":0,"hash_mismatches":0})
        state[name] = {"status":"passed", "exit_code":0, "result":result}
        save_state()
        return result
    monkeypatch.setattr(driver, "run_step", simulated)
    def evidence(archive, step):
        workers = 3 if "parallel3" in str(archive) else 2
        value = experiment_evidence(workers)
        if failure == "space": available["free"] = 1
        if failure == "runner": exe.write_bytes(b"changed")
        if failure == "descriptor": (archive / "archive.json").write_text("changed", encoding="utf-8")
        if failure == "evidence": value["recorded_options"]["metadata_policy"] = "minimal"
        return value
    monkeypatch.setattr(driver, "published_bundle_evidence", evidence)
    monkeypatch.setattr(driver, "compare", lambda *a: [{"passed":True,"basic_metadata_passed":True}])
    if failure:
        with pytest.raises(RuntimeError):
            driver.main()
    else:
        assert driver.main() == 0
    saved = json.loads((run / "benchmark.json").read_text(encoding="utf-8"))
    assert saved["status"] == ("failed" if failure else "completed")
    assert run.exists() and cache.exists()  # Failure never cleans retained evidence.
    if failure:
        assert len(saved["cases"]) == 1
        assert next(iter(saved["cases"].values()))["status"] == "failed"
        if failure in {"verify", "metadata", "pack", "plan", "block_count"}:
            stage = {"verify":"verify_full", "metadata":"restore", "pack":"pack", "plan":"space_plan", "block_count":"pack"}[failure]
            assert next(iter(saved["cases"].values()))["steps"][stage]["status"] == "failed"
        if failure in {"space", "runner", "descriptor", "evidence", "pack", "plan", "block_count"}:
            assert "verify_full" not in [name for name, _ in commands]
    else:
        assert len(saved["cases"]) == 2
        stages = [row["stage"] for row in saved["lifecycle_preflights"]]
        assert len(stages) == 11  # Initial copy, then plan/pack/verify/restore/compare per case.
        for name, argv in commands:
            work = Path(argv[argv.index("--work-dir")+1])
            assert cache in work.parents and run not in work.parents
            assert int(argv[argv.index("--block-workers")+1]) in (2, 3)
            if name == "pack":
                assert argv[argv.index("--compression-level")+1] == "0"
                assert argv[argv.index("--metadata-policy")+1] == "basic"


def test_legacy_read_only_interface_retains_original_coarse_budget(tmp_path, monkeypatch, capsys):
    source, exe, run, _ = cli_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--source", str(source), "--run-root", str(run),
        "--old-exe", str(exe), "--new-exe", str(exe), "--cases", "old-legacy,new-legacy"])
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k: pytest.fail("product during plan"))
    assert driver.main() == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["estimated_retained_space_bytes"] == 26 + 2*driver.GIB
    assert plan["lifecycle_budget"] is None and not run.exists()
