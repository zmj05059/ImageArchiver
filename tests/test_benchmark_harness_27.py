"""Adaptive frozen acceptance remains bounded by the maximum resource policy.

These tests use synthetic CLI results and small temporary files only. They never
launch ImageArchiver or inspect an actual source, restore, or archive database.
"""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


PACKAGING = Path(__file__).parents[1] / "packaging"
sys.path.insert(0, str(PACKAGING))
SPEC = importlib.util.spec_from_file_location("benchmark_driver_27", PACKAGING / "benchmark_142.py")
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)
ADAPTIVE = "new-512-store-adaptive-separated"
HELP = "--compression-level {0,1,7} --media-policy --block-workers --resource-mode {balanced,extreme}"


def evidence(*, workers=0, mode="extreme"):
    options = dict(archive_mode="blocks", block_workers=workers, chunk_size_bytes=512*driver.MIB,
        compression_level=0, dictionary_mb=0, cpu_threads=7, memory_budget_mb=8192,
        media_policy="separate", metadata_policy="basic", ntfs_metadata="none", full_verify=True,
        precomp_intense=False, similarity_order=False, srep_accelerator=2)
    if mode != "absent":
        options["resource_mode"] = mode
    return dict(status="recorded", recorded_options=options,
                blocks=[dict(container_method="Copy", recipe="tar-precomp-srep-7z", fallback_reason=None,
                             effective_parameters={"dictionary_mb":0}) for _ in range(12)])


def validate(value, *, workers=0, mode="extreme"):
    driver.validate_experiment_evidence(value, workers=workers, cpu_threads=7,
        memory_mib=8192, minimum_blocks=12, resource_mode=mode)


def test_adaptive_case_is_separate_from_fixed_compression_policy():
    assert driver.CASES[ADAPTIVE] == ("new", 512, 0, 0, False)
    assert ADAPTIVE in driver.LIFECYCLE_CASES
    assert driver.CASE_MEDIA_POLICY[ADAPTIVE] == "separate"
    assert driver.case_resource_mode(ADAPTIVE) == "extreme"
    assert driver.case_worker_arguments(ADAPTIVE, HELP) == ["--block-workers", "0", "--resource-mode", "extreme"]


@pytest.mark.parametrize("workers", [2, 3, 4, 6])
def test_fixed_cases_keep_frozen_b_arguments_and_absent_mode_semantics(workers):
    name = f"new-512-store-parallel{workers}-separated"
    assert driver.case_resource_mode(name) == "balanced"
    assert driver.case_worker_arguments(name, HELP) == ["--block-workers", str(workers)]
    validate(evidence(workers=workers, mode="absent"), workers=workers, mode="balanced")
    validate(evidence(workers=workers, mode="balanced"), workers=workers, mode="balanced")
    with pytest.raises(RuntimeError, match="controlled"):
        validate(evidence(workers=workers), workers=workers, mode="balanced")


@pytest.mark.parametrize("help_text", ["", "--block-workers", "--resource-mode {balanced,extreme}"])
def test_adaptive_never_silently_substitutes_old_cli(help_text):
    with pytest.raises(RuntimeError, match="requires"):
        driver.case_worker_arguments(ADAPTIVE, help_text)


@pytest.mark.parametrize("mode", ["absent", "balanced", None, "unknown"])
def test_adaptive_evidence_requires_explicit_extreme_mode(mode):
    with pytest.raises(RuntimeError, match="controlled"):
        validate(evidence(mode=mode))


@pytest.mark.parametrize("workers", [False, 4, 6])
def test_adaptive_evidence_requires_integer_auto_worker_request(workers):
    with pytest.raises(RuntimeError, match="controlled"):
        validate(evidence(workers=workers))


def test_adaptive_mode_preserves_integrity_and_parameter_checks():
    good = evidence()
    validate(good)
    good["blocks"][4]["effective_parameters"]["dictionary_mb"] = 128
    with pytest.raises(RuntimeError, match="controlled"):
        validate(good)
    with pytest.raises(ValueError, match="resource mode"):
        validate(evidence(), mode="unsupported")


def maximum_spec():
    return driver.case_space_spec("images-"+ADAPTIVE,
        [{"relative":"a.jpg", "bytes":6*driver.GIB}], 0,
        maximum_workers=driver.ADAPTIVE_MAXIMUM_WORKERS)


def test_adaptive_budgets_six_encoders_and_decoders_not_initial_four(tmp_path):
    spec = maximum_spec()
    assert spec["requested_decode_workers"] == 0
    assert spec["maximum_decode_workers"] == 6
    assert spec["encode_scratch_bytes"] == spec["decode_scratch_bytes"] == 37.5*driver.GIB
    driver.merge_frozen_plan(spec, dict(can_start=True, source_bytes=6*driver.GIB,
        chunk_bytes=512*driver.MIB, delivery_budget_bytes=1,
        scratch_peak_policy_bytes=25*driver.GIB//4,
        aggregate_scratch_policy_bytes=25*driver.GIB))
    assert spec["encode_scratch_bytes"] == spec["decode_scratch_bytes"] == 37.5*driver.GIB
    # A completed pack still leaves the full future decoder allowance, not the
    # initial four-worker plan or zero because the runtime request is automatic.
    result = driver.lifecycle_budget([spec], tmp_path / "run", tmp_path / "cache",
        states={spec["case_id"]:{"pack_validated":True}},
        key_for=lambda p:p.name, free_for=lambda p:30*driver.GIB)
    assert result["volumes"]["cache"]["required_bytes"] == 40.5*driver.GIB
    assert not result["passed"]


def test_automatic_worker_count_cannot_accidentally_mean_zero_space():
    with pytest.raises(ValueError, match="maximum"):
        driver.case_space_spec("images-"+ADAPTIVE, [{"relative":"a.jpg", "bytes":1}], 0)


def cli_setup(tmp_path, monkeypatch, *, lifecycle=True, execute=False):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.jpg").write_bytes(b"a")
    exe = tmp_path / "bin" / "test.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"synthetic only; must never execute")
    run, cache = tmp_path / "run", tmp_path / "cache"
    argv = ["benchmark", "--source", str(source), "--run-root", str(run),
        "--new-exe", str(exe), "--expected-new-sha256", driver.digest(exe), "--cases", ADAPTIVE]
    if lifecycle:
        argv += ["--cache-root", str(cache), "--lifecycle-budget"]
    if execute:
        argv.append("--execute")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(driver.shutil, "disk_usage", lambda path:SimpleNamespace(free=1000*driver.GIB))
    return source, run, cache


def test_adaptive_requires_lifecycle_before_copy_or_product(tmp_path, monkeypatch):
    _, run, cache = cli_setup(tmp_path, monkeypatch, lifecycle=False, execute=True)
    monkeypatch.setattr(driver, "prepare_sample", lambda *a:pytest.fail("unexpected copy"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k:pytest.fail("unexpected product"))
    with pytest.raises(SystemExit) as error:
        driver.main()
    assert error.value.code == 2 and not run.exists() and not cache.exists()


def test_adaptive_read_only_plan_records_full_future_workers(tmp_path, monkeypatch, capsys):
    _, run, cache = cli_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(driver, "prepare_sample", lambda *a:pytest.fail("unexpected copy"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k:pytest.fail("unexpected product"))
    assert driver.main() == 0
    plan = json.loads(capsys.readouterr().out)
    spec = plan["case_space_policies"][0]
    assert spec["requested_decode_workers"] == 0 and spec["maximum_decode_workers"] == 6
    assert spec["encode_scratch_bytes"] > 0
    assert not run.exists() and not cache.exists()


@pytest.mark.parametrize("cases,lifecycle,frozen,target,accepted", [
    (ADAPTIVE, True, True, "8193", True),
    (ADAPTIVE, True, True, "15360", True),
    (ADAPTIVE, True, True, "16384", True),
    (ADAPTIVE, True, True, "16385", False),
    (ADAPTIVE, True, True, "0", False),
    (ADAPTIVE, True, True, "-1", False),
    (ADAPTIVE, True, True, "1.5", False),
    (ADAPTIVE, True, True, "true", False),
    (ADAPTIVE, True, True, "nan", False),
    ("new-512-store-parallel2-separated", True, True, "8192", True),
    ("new-512-store-parallel2-separated", True, True, "8193", False),
    (ADAPTIVE+",new-512-store-parallel2-separated", True, True, "8193", False),
    (ADAPTIVE, False, True, "8193", False),
    (ADAPTIVE, True, False, "8193", False),
])
def test_large_sample_target_only_for_single_frozen_adaptive_lifecycle(
        tmp_path, monkeypatch, capsys, cases, lifecycle, frozen, target, accepted):
    _, run, cache = cli_setup(tmp_path, monkeypatch, lifecycle=lifecycle, execute=not accepted)
    argv = list(sys.argv)
    argv[argv.index("--cases")+1] = cases
    if not frozen:
        argv[argv.index("--new-exe")] = "--new-python"
    argv += ["--sample-mb", target]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(driver, "prepare_sample", lambda *a:pytest.fail("unexpected copy"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k:pytest.fail("unexpected product"))
    if accepted:
        assert driver.main() == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["sample_target_mib"] == int(target)
        assert plan["sample_target_cap_mib"] == (16384 if cases == ADAPTIVE else 8192)
        if cases == ADAPTIVE:
            assert plan["case_space_policies"][0]["maximum_decode_workers"] == 6
    else:
        with pytest.raises(SystemExit) as error:
            driver.main()
        assert error.value.code == 2
    assert not run.exists() and not cache.exists()


def test_large_adaptive_plan_budgets_actual_whole_file_selection(tmp_path, monkeypatch, capsys):
    _, run, cache = cli_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--sample-mb", "15360", "--minimum-blocks", "30"])
    # Synthetic metadata only: preserve existing whole-file selection semantics,
    # and prove retained-space planning uses actual selected bytes, not target.
    actual = 15360*driver.MIB + 63*driver.MIB
    monkeypatch.setattr(driver, "select_sample", lambda *a:({"images":[{"relative":"synthetic.jpg", "bytes":actual}]}, []))
    monkeypatch.setattr(driver, "prepare_sample", lambda *a:pytest.fail("unexpected copy"))
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k:pytest.fail("unexpected product"))
    assert driver.main() == 0
    plan = json.loads(capsys.readouterr().out)
    spec = plan["case_space_policies"][0]
    assert plan["sample_bytes"] == spec["source_bytes"] == actual
    assert spec["encode_scratch_bytes"] == spec["decode_scratch_bytes"] == 75*driver.GIB//2
    assert sum(v["future_retained_bytes"] for v in plan["lifecycle_budget"]["volumes"].values()) == 2*actual + spec["delivery_bytes"] + 2*driver.GIB
    assert not run.exists() and not cache.exists()


@pytest.mark.parametrize("failure", [None, "unsupported", "balanced_evidence", "restore_metadata"])
def test_adaptive_orchestration_modes_and_maximum_budget(tmp_path, monkeypatch, failure):
    source, run, cache = cli_setup(tmp_path, monkeypatch, execute=True)
    commands = []
    monkeypatch.setattr(driver.subprocess, "run", lambda *a, **k:SimpleNamespace(returncode=0,
        stdout=HELP if failure != "unsupported" else HELP.replace("--resource-mode", "")))
    def prepare(original, destination, selection):
        assert original == source
        return {"images":[{**row, "sha256":"A"*64, "sample_metadata":driver.meta(source/row["relative"])}
                          for row in selection["images"]]}
    monkeypatch.setattr(driver, "prepare_sample", prepare)
    initial_scratch = driver.case_space_spec("initial", [{"relative":"a.jpg", "bytes":1}], 4)["encode_scratch_bytes"]
    def simulated(prefix, env, argv, directory, name, state, save_state, resources=False, **kwargs):
        commands.append((name,list(argv)))
        archive=directory/"archive.iar"
        descriptor=archive/"archive.json"
        if name == "space_plan":
            result=dict(can_start=True, source_bytes=1, chunk_bytes=512*driver.MIB,
                delivery_budget_bytes=driver.GIB, scratch_peak_policy_bytes=initial_scratch//4,
                aggregate_scratch_policy_bytes=initial_scratch)
        elif name == "pack":
            archive.mkdir()
            descriptor.write_text('{"blocks":12}',encoding="utf-8")
            result=dict(archive=str(descriptor), blocks=12, full_verify=True,
                sha256=driver.digest(descriptor), source_summary={"files":1,"bytes":1})
        elif name == "verify_full":
            result=dict(archive=str(descriptor), quick_test="passed", full_test="passed", manifest={"files":1,"bytes":1})
        else:
            restored=directory/"restored"/"images"
            restored.mkdir(parents=True)
            result=dict(restored_root=str(restored), metadata_warnings=["failed timestamp"] if failure == "restore_metadata" else [],
                integrity={"files_checked":1,"extra":0,"missing":0,"hash_mismatches":0})
        state[name]={"status":"passed","exit_code":0,"result":result}
        save_state()
        return result
    monkeypatch.setattr(driver,"run_step",simulated)
    monkeypatch.setattr(driver,"published_bundle_evidence",lambda *a:evidence(mode="balanced" if failure == "balanced_evidence" else "extreme"))
    monkeypatch.setattr(driver,"compare",lambda *a:[{"passed":True,"basic_metadata_passed":True}])
    if failure:
        with pytest.raises(RuntimeError):
            driver.main()
    else:
        assert driver.main() == 0
    saved=json.loads((run/"benchmark.json").read_text(encoding="utf-8"))
    case=next(iter(saved["cases"].values()))
    assert saved["status"] == ("failed" if failure else "completed")
    assert case["status"] == ("failed" if failure else "passed")
    assert run.exists() and cache.exists()
    assert case["requested_resource_mode"] == "extreme" and case["requested_workers"] == 0
    assert case["maximum_budgeted_workers"] == 6
    spec=saved["plan"]["case_space_policies"][0]
    assert spec["encode_scratch_bytes"] == spec["decode_scratch_bytes"] == initial_scratch*6//4
    if failure == "unsupported":
        assert commands == []
    elif failure == "balanced_evidence":
        assert [name for name,_ in commands] == ["space_plan","pack"]
        assert case["steps"]["pack"]["status"] == "failed"
    else:
        assert [name for name,_ in commands] == ["space_plan","pack","verify_full","restore"]
    for name,argv in commands:
        assert argv[argv.index("--resource-mode")+1] == "extreme"
        assert argv[argv.index("--block-workers")+1] == "0"
        if name in {"space_plan","pack"}:
            assert argv[argv.index("--compression-level")+1] == "0"
            assert argv[argv.index("--metadata-policy")+1] == "basic"
    # Keep maximum scratch until both pack and restore have been validated;
    # independent comparison then needs retained files but no future decoder.
    for check in saved["lifecycle_preflights"]:
        expected = 0 if check["stage"].endswith(":independent_compare") else spec["decode_scratch_bytes"]
        assert max(row["scratch_bytes"] for row in check["volumes"].values()) == expected
