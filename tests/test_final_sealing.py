"""Synthetic-only release gate, preservation, and hostile archive checks."""
import importlib.util
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import zipfile

import pytest

SPEC = importlib.util.spec_from_file_location(
    "final_sealing", Path(__file__).parents[1] / "packaging" / "seal_final_release.py")
sealing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sealing)


def json_file(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def ref(path, role=None):
    value = {"path": str(path), "sha256": sealing.sha256(path)}
    if role:
        value["role"] = role
    return value


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    candidate = workspace / "dist" / "candidates" / sealing.VERSION / "0123abcd" / sealing.NAME
    evidence = workspace / "reports" / sealing.VERSION / "evidence"
    candidate.mkdir(parents=True)
    evidence.mkdir(parents=True)
    for name in sealing.EXES:
        (candidate / name).write_bytes(("synthetic " + name).encode())
    (candidate / "license.txt").write_bytes(b"fixture license")
    background = candidate / "_internal/tools/coretemp-background"
    package_names = ["Core Temp64.exe", "Plugins/ImageArchiverBridge/ImageArchiverBridge.dll"]
    package_names += [f"fixture-{number}.txt" for number in range(37)]
    for name in package_names:
        path = background / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(("synthetic, never run " + name).encode())
    monkeypatch.setattr(sealing, "CORE_TEMP_SHA256", sealing.sha256(background / "Core Temp64.exe"))
    background_lock = json_file(background / "bundle.lock.json", dict(
        purpose="background_sensor_v2", bridge_session_schema=2, broker_protocol=1,
        files={name: sealing.sha256(background / name) for name in package_names}))
    manifest = json_file(evidence / "candidate.json", {
        "schema": "imagearchiver.candidate-manifest.v1", "version": sealing.VERSION,
        "files": sealing.tree_manifest(candidate)})
    executables = {name: sealing.sha256(candidate / name) for name in sealing.EXES}
    gate_refs, gate_paths = {}, {}
    for gate in sealing.GATES:
        raw = []
        if gate == "source_tests":
            junit = evidence / "junit.xml"
            junit.write_text('<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0">'
                             '<testcase name="synthetic"/></testsuite></testsuites>', encoding="utf-8")
            raw = [ref(junit, "junit")]
            measurements = dict(tests=1, failures=0, errors=0, skipped=0)
        elif gate == "frozen_tests":
            records = []
            for number in range(1, 32):
                record = dict(status="completed", exit_code=0 if number <= 27 else 2)
                for stream in ("stdout", "stderr"):
                    log = evidence / f"command-{number:03d}.{stream}.log"
                    log.write_text(f"synthetic {number} {stream}", encoding="utf-8")
                    raw.append(ref(log, f"command_{number:03d}_{stream}"))
                    record[stream + "_log"] = str(log)
                records.append(record)
            report = json_file(evidence / "frozen.json", dict(
                ok=True, expected_version=sealing.VERSION, exe_sha256=executables[sealing.EXES[0]],
                records=records, frozen_resume={"restore_sha256_matched": True},
                features_27={"extreme_restore_fault_resume": "passed"}))
            raw.append(ref(report, "frozen_report"))
            measurements = dict(total=31, normal=27, expected_fault_resume=4, failures=0)
        elif gate == "final_artifacts":
            measurements = dict(file_version=sealing.VERSION, product_version=sealing.VERSION,
                                executables_checked=2, icon_sha256=sealing.ICON_SHA256,
                                coretemp_exe_sha256=sealing.CORE_TEMP_SHA256,
                                coretemp_files_checked=39, coretemp_mismatches=0,
                                pe_resource_mismatches=0, lhm_files=0,
                                background_files_checked=39, background_mismatches=0)
            raw = [ref(json_file(evidence / "artifacts.json", measurements), "artifact_inspection"),
                   ref(background_lock, "background_bundle_lock")]
        elif gate == "native_gui":
            measurements = dict(administrator=True, external_host_prestarted=False,
                                automatic_sensor_display=True, readings_changed=True,
                                temperature_c=55.5, vid_request_v=1.13, frequency_mhz=3750)
            raw = [ref(json_file(evidence / "native.json", measurements), "native_session"),
                   ref(json_file(evidence / "confirmation.json", {"synthetic_only": True}), "user_confirmation")]
        elif gate == "sensor_uac":
            measurements = dict(explicit_user_click=True, automatic_uac_requested=False,
                                gui_elevated_before=False, gui_elevated_after=False,
                                sensor_host_elevated=True, cancellation_test_passed=True,
                                cancelled_host_started=False, accepted_readings_changed=True)
            raw = [ref(json_file(evidence / f"{role}.json", {"synthetic_only": True}), role)
                   for role in ("uac_user_confirmation", "uac_cancel_observation",
                                "uac_accept_observation", "uac_process_identity")]
        elif gate == "sensor_background":
            measurements = dict.fromkeys(("explicit_click_only", "host_window_hidden_for_session",
                "unexpected_tray_ui_absent", "first_client_exit_keeps_host", "last_client_exit_requests_normal_close",
                "host_exit_confirmed", "no_forced_termination", "no_external_host_control",
                "late_consent_after_last_exit_handled", "stale_readings_cleared"), True)
            measurements.update(simultaneous_windows=2, shared_host_count=1)
            raw = [ref(json_file(evidence / f"{role}.json", {"synthetic_only": True}), role) for role in (
                "background_user_confirmation", "background_lifecycle_observation",
                "background_process_identity", "background_late_consent_observation")]
        elif gate == "multiwindow_safety":
            measurements = dict.fromkeys(("settings_isolated", "task_logs_isolated", "cancellation_isolated",
                "same_source_read_concurrency", "conflicting_writes_rejected", "overlap_rejected",
                "resume_single_writer", "abnormal_exit_releases_lease", "independent_restore_sha256_passed",
                "independent_basic_metadata_passed"), True)
            measurements.update(simultaneous_tasks=2)
            raw = [ref(json_file(evidence / f"{role}.json", {"synthetic_only": True}), role) for role in (
                "multiwindow_user_confirmation", "multiwindow_task_logs", "multiwindow_conflict_observation",
                "multiwindow_resume_observation", "multiwindow_independent_comparison")]
        else:
            measurements = dict(files_checked=5, missing=0, extra=0, hash_mismatches=0,
                                basic_metadata_mismatches=0, metadata_warnings=[])
            raw = [ref(json_file(evidence / "compare.json", measurements), "independent_comparison"),
                   ref(json_file(evidence / "gui-restore.json", {"synthetic_only": True}), "gui_restore_log")]
        gate_path = json_file(evidence / f"{gate}.json", {
            "schema": "imagearchiver.release-gate.v1", "gate": gate, "version": sealing.VERSION,
            "result": "passed", "candidate_manifest_sha256": sealing.sha256(manifest),
            "executables": executables, "measurements": measurements, "raw_evidence": raw})
        gate_paths[gate] = gate_path
        gate_refs[gate] = ref(gate_path)
    documents = []
    for role in sorted(sealing.DOCUMENT_ROLES):
        document = evidence / f"{role}.txt"
        document.write_text(f"Synthetic {role}", encoding="utf-8")
        documents.append({**ref(document), "role": role, "destination": f"reports/{role}.txt"})
    approval_data = {
        "schema": "imagearchiver.release-approval.v1", "version": sealing.VERSION,
        "release_allowed": True, "approved_by": "synthetic test fixture, not a real release",
        "approved_at": "2026-10-14T00:00:00+08:00", "gates": gate_refs, "documents": documents,
        "candidate": {"path": str(candidate), "manifest": ref(manifest), "executables": executables}}
    approval = json_file(evidence / "approval.json", approval_data)
    return SimpleNamespace(workspace=workspace, candidate=candidate, manifest=manifest, evidence=evidence,
                           approval=approval, data=approval_data, gates=gate_paths,
                           staging=workspace / "reports" / sealing.VERSION / "seal-attempt")


def validate(prepared):
    return sealing.validate_approval(prepared.workspace, prepared.candidate, prepared.approval)


def alter_gate(prepared, gate, change):
    data = sealing.read_json(prepared.gates[gate])
    change(data)
    json_file(prepared.gates[gate], data)
    prepared.data["gates"][gate] = ref(prepared.gates[gate])
    json_file(prepared.approval, prepared.data)


@pytest.mark.parametrize("name", ["../escape", "x/../escape", "C:/escape", "x\\escape",
                                "/absolute", "x//y", "AUX.txt", "file:stream", "file. "])
def test_reject_windows_path_aliases_and_traversal(name):
    with pytest.raises(ValueError):
        sealing.relative_name(name)


def test_release_boolean_alone_cannot_publish(prepared):
    prepared.data["gates"].clear()
    json_file(prepared.approval, prepared.data)
    with pytest.raises(ValueError, match="Required release gates"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert not prepared.staging.exists()
    assert not (prepared.workspace / "dist" / sealing.NAME).exists()


def test_reject_old_executable_gate_even_if_marked_passed(prepared):
    alter_gate(prepared, "native_gui", lambda data: data.update(version="2.7.1"))
    with pytest.raises(ValueError, match="Gate not passed"):
        validate(prepared)


def test_original_five_gates_do_not_approve_release_without_uac(prepared):
    del prepared.data["gates"]["sensor_uac"]
    del prepared.data["gates"]["sensor_background"]
    del prepared.data["gates"]["multiwindow_safety"]
    json_file(prepared.approval, prepared.data)
    # Historical receipts remain independently auditable; they do not satisfy
    # the new candidate's separate interactive-UAC acceptance requirement.
    for gate in prepared.data["gates"]:
        sealing.validate_gate(prepared.workspace, gate, sealing.read_json(prepared.gates[gate]),
                              sealing.sha256(prepared.manifest), prepared.data["candidate"]["executables"])
    with pytest.raises(ValueError, match="Required release gates"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert not prepared.staging.exists()
    assert not (prepared.workspace / "dist" / sealing.NAME).exists()


@pytest.mark.parametrize("key,expected", [
    ("explicit_user_click", True), ("automatic_uac_requested", False),
    ("gui_elevated_before", False), ("gui_elevated_after", False),
    ("sensor_host_elevated", True), ("cancellation_test_passed", True),
    ("cancelled_host_started", False), ("accepted_readings_changed", True),
])
@pytest.mark.parametrize("invalid", ["missing", "opposite", "integer", "string", "null"])
def test_sensor_uac_requires_each_exact_boolean(prepared, key, expected, invalid):
    def change(data):
        if invalid == "missing":
            del data["measurements"][key]
        else:
            data["measurements"][key] = {"opposite": not expected, "integer": int(expected),
                                         "string": str(expected).lower(), "null": None}[invalid]
    alter_gate(prepared, "sensor_uac", change)
    with pytest.raises(ValueError, match=f"Final sensor UAC acceptance incomplete: {key}"):
        validate(prepared)


@pytest.mark.parametrize("role", ["uac_user_confirmation", "uac_cancel_observation",
                                  "uac_accept_observation", "uac_process_identity"])
def test_sensor_uac_requires_direct_raw_evidence_for_each_role(prepared, role):
    alter_gate(prepared, "sensor_uac", lambda data: data.update(
        raw_evidence=[row for row in data["raw_evidence"] if row["role"] != role]))
    with pytest.raises(ValueError, match=role):
        validate(prepared)


@pytest.mark.parametrize("binding", ["manifest", "executables"])
def test_sensor_uac_cannot_reuse_another_candidate_acceptance(prepared, binding):
    def change(data):
        if binding == "manifest":
            data["candidate_manifest_sha256"] = "F" * 64
        else:
            data["executables"][sealing.EXES[1]] = "F" * 64
    alter_gate(prepared, "sensor_uac", change)
    with pytest.raises(ValueError, match="Gate candidate mismatch|Gate executable binding mismatch"):
        validate(prepared)


@pytest.mark.parametrize("gate", ["sensor_background", "multiwindow_safety"])
def test_old_six_gates_cannot_approve_new_scope(prepared, gate):
    del prepared.data['gates'][gate]
    json_file(prepared.approval, prepared.data)
    with pytest.raises(ValueError, match="Required release gates"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert not prepared.staging.exists()


@pytest.mark.parametrize("gate,key", [
    ("sensor_background", "host_exit_confirmed"),
    ("sensor_background", "first_client_exit_keeps_host"),
    ("sensor_background", "no_external_host_control"),
    ("sensor_background", "late_consent_after_last_exit_handled"),
    ("multiwindow_safety", "conflicting_writes_rejected"),
    ("multiwindow_safety", "resume_single_writer"),
    ("multiwindow_safety", "independent_restore_sha256_passed"),
])
@pytest.mark.parametrize("invalid", [False, 1, None])
def test_new_scope_requires_exact_verified_outcomes(prepared, gate, key, invalid):
    alter_gate(prepared, gate, lambda data: data["measurements"].update({key: invalid}))
    with pytest.raises(ValueError, match=key):
        validate(prepared)


@pytest.mark.parametrize("gate,role", [
    ("sensor_background", "background_lifecycle_observation"),
    ("sensor_background", "background_process_identity"),
    ("sensor_background", "background_user_confirmation"),
    ("sensor_background", "background_late_consent_observation"),
    ("multiwindow_safety", "multiwindow_conflict_observation"),
    ("multiwindow_safety", "multiwindow_independent_comparison"),
    ("multiwindow_safety", "multiwindow_task_logs"),
    ("multiwindow_safety", "multiwindow_resume_observation"),
    ("multiwindow_safety", "multiwindow_user_confirmation"),
])
def test_new_scope_needs_preserved_raw_evidence(prepared, gate, role):
    alter_gate(prepared, gate, lambda data: data.update(
        raw_evidence=[row for row in data["raw_evidence"] if row["role"] != role]))
    with pytest.raises(ValueError, match=role):
        validate(prepared)


@pytest.mark.parametrize("gate,key,value", [
    ("sensor_background", "simultaneous_windows", 1),
    ("sensor_background", "shared_host_count", True),
    ("sensor_background", "shared_host_count", 2),
    ("multiwindow_safety", "simultaneous_tasks", 1),
    ("multiwindow_safety", "simultaneous_tasks", "2"),
])
def test_single_window_or_duplicate_hosts_are_not_multiwindow_acceptance(prepared, gate, key, value):
    alter_gate(prepared, gate, lambda data: data["measurements"].update({key: value}))
    with pytest.raises(ValueError, match="acceptance needs"):
        validate(prepared)


@pytest.mark.parametrize("change", ["bridge", "extra", "other_lock", "old_protocol"])
def test_background_package_must_match_complete_locked_candidate(prepared, change):
    root = prepared.candidate / '_internal/tools/coretemp-background'
    lock = root / 'bundle.lock.json'
    evidence_lock = json_file(prepared.evidence / 'bundle-copy.json', sealing.read_json(lock))
    if change == 'bridge':
        (root / 'Plugins/ImageArchiverBridge/ImageArchiverBridge.dll').write_bytes(b'changed bridge')
    elif change == 'extra':
        (root / 'unapproved.dll').write_bytes(b'extra')
    elif change == 'other_lock':
        json_file(evidence_lock, {'files': {}})
    else:
        data = sealing.read_json(lock)
        data['bridge_session_schema'] = True
        json_file(lock, data)
        json_file(evidence_lock, data)
    with pytest.raises(ValueError, match='Background bundle'):
        sealing.validate_background_bundle(sealing.safe_path(prepared.candidate),
            [(ref(evidence_lock, 'background_bundle_lock'), evidence_lock)])


@pytest.mark.parametrize("administrator", [False, None])
def test_eight_bound_gates_accept_ordinary_gui_and_elevated_sensor(prepared, administrator):
    def change(data):
        data["measurements"].update(gui_elevated=False, sensor_host_elevated=True,
                                    launch_mode="user_click_uac")
        if administrator is None:
            del data["measurements"]["administrator"]
        else:
            data["measurements"]["administrator"] = administrator
    alter_gate(prepared, "native_gui", change)
    approved, _, _, evidence = validate(prepared)
    assert set(approved["gates"]) == set(sealing.GATES)
    assert any(destination == "gates/sensor_uac.json" for _, destination, _ in evidence)


@pytest.mark.parametrize("missing", ["all", "gui_elevated", "sensor_host_elevated", "launch_mode"])
def test_nonadmin_native_gui_needs_complete_split_token_proof(prepared, missing):
    def change(data):
        measurements = data["measurements"]
        measurements.update(administrator=False)
        if missing != "all":
            measurements.update(gui_elevated=False, sensor_host_elevated=True,
                                launch_mode="user_click_uac")
            del measurements[missing]
    alter_gate(prepared, "native_gui", change)
    with pytest.raises(ValueError, match="privilege evidence incomplete"):
        validate(prepared)


@pytest.mark.parametrize("key,value", [("administrator", True), ("administrator", 0),
                                      ("gui_elevated", 0), ("sensor_host_elevated", 1),
                                      ("launch_mode", "automatic")])
def test_native_gui_rejects_ambiguous_split_token_claims(prepared, key, value):
    def change(data):
        data["measurements"].update(administrator=False, gui_elevated=False,
                                    sensor_host_elevated=True, launch_mode="user_click_uac")
        data["measurements"][key] = value
    alter_gate(prepared, "native_gui", change)
    with pytest.raises(ValueError, match="privilege evidence incomplete"):
        validate(prepared)


def test_reject_changed_raw_evidence(prepared):
    (prepared.evidence / "command-001.stdout.log").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="Evidence digest mismatch"):
        validate(prepared)


@pytest.mark.parametrize("mutation", ["extra", "changed", "missing"])
def test_complete_candidate_set_is_bound(prepared, mutation):
    if mutation == "extra":
        (prepared.candidate / "unexpected.txt").write_text("extra", encoding="utf-8")
    elif mutation == "changed":
        (prepared.candidate / "ImageArchiverGUI.exe").write_bytes(b"wrong executable")
    else:
        data = sealing.read_json(prepared.manifest)
        data["files"] = data["files"][:-1]
        json_file(prepared.manifest, data)
        prepared.data["candidate"]["manifest"] = ref(prepared.manifest)
        json_file(prepared.approval, prepared.data)
    with pytest.raises(ValueError, match="Complete candidate"):
        validate(prepared)


def test_reject_source_junit_skip_despite_passed_receipt(prepared):
    junit = prepared.evidence / "junit.xml"
    junit.write_text('<testsuites><testsuite tests="1" skipped="1"><testcase><skipped/>'
                     '</testcase></testsuite></testsuites>', encoding="utf-8")
    alter_gate(prepared, "source_tests", lambda data: data.update(raw_evidence=[ref(junit, "junit")]))
    with pytest.raises(ValueError, match="Source suite did not pass"):
        validate(prepared)


def test_restore_requires_real_five_file_comparison(prepared):
    alter_gate(prepared, "restore_integrity", lambda data: data["measurements"].update(files_checked=0))
    with pytest.raises(ValueError, match="did not check files"):
        validate(prepared)


@pytest.mark.parametrize("which", ["directory", "zip", "checksums", "staging"])
def test_existing_output_is_preserved_and_refused_before_work(prepared, which):
    targets = {"directory": prepared.workspace / "dist" / sealing.NAME,
               "zip": prepared.workspace / "dist" / f"{sealing.NAME}-win-x64.zip",
               "checksums": prepared.workspace / "dist" / f"{sealing.NAME}-SHA256SUMS.txt",
               "staging": prepared.staging}
    target = targets[which]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"keep this evidence")
    with pytest.raises(ValueError, match="Refusing existing output"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert target.read_bytes() == b"keep this evidence"


def test_reparse_ancestor_is_rejected_before_traversal(tmp_path, monkeypatch):
    real_lstat = Path.lstat
    guarded = tmp_path / "junction"
    guarded.mkdir()
    guarded = sealing.safe_path(guarded)
    def lstat(path):
        if path == guarded:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        return real_lstat(path)
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match="Reparse"):
        sealing.safe_path(guarded / "child")


def test_zip_traversal_never_extracts_outside_new_tree(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "x") as zipped:
        zipped.writestr("../outside", b"evil")
    with pytest.raises(ValueError):
        sealing.verify_zip(archive, tmp_path / "extract", [{"path": "expected", "size": 4, "sha256": "A" * 64}])
    assert not (tmp_path / "outside").exists()
    assert archive.exists()


@pytest.mark.skipif(os.name != "nt", reason="Production no-replace publication uses Windows MoveFileW")
def test_native_move_never_replaces_existing_target(tmp_path):
    source, target = tmp_path / "new.txt", tmp_path / "existing.txt"
    source.write_bytes(b"new synthetic data")
    target.write_bytes(b"retained existing evidence")
    with pytest.raises(OSError):
        sealing.move_no_replace(source, target)
    assert source.read_bytes() == b"new synthetic data"
    assert target.read_bytes() == b"retained existing evidence"
    new_target = tmp_path / "never-existed.txt"
    sealing.move_no_replace(source, new_target)
    assert new_target.read_bytes() == b"new synthetic data"
    assert target.read_bytes() == b"retained existing evidence"


def test_synthetic_full_seal_retains_evidence_and_checks_extraction(prepared, monkeypatch):
    def fake_move(source, target):
        assert not target.exists()
        source.rename(target)
    monkeypatch.setattr(sealing, "move_no_replace", fake_move)
    result = sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert result["status"] == "complete"
    final = prepared.workspace / "dist" / sealing.NAME
    assembled = prepared.staging / "assembled" / sealing.NAME
    extracted = prepared.staging / "extracted-verification" / sealing.NAME
    assert sealing.tree_manifest(final) == sealing.tree_manifest(assembled) == sealing.tree_manifest(extracted)
    assert (final / "reports" / "sealing" / "raw" / "frozen_tests" / "001-command-001.stdout.log").exists()
    assert (prepared.staging / "PUBLICATION_COMPLETE.json").exists()
    assert prepared.candidate.exists()
    with pytest.raises(ValueError, match="Refusing existing output"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval,
                     prepared.workspace / "reports" / sealing.VERSION / "another-attempt")


def test_partial_publication_is_retained_and_never_marked_complete(prepared, monkeypatch):
    committed = []
    def interrupt_second_move(source, target):
        if committed:
            raise OSError("synthetic publication interruption")
        source.rename(target)
        committed.append(target)
    monkeypatch.setattr(sealing, "move_no_replace", interrupt_second_move)
    with pytest.raises(OSError, match="interruption"):
        sealing.seal(prepared.workspace, prepared.candidate, prepared.approval, prepared.staging)
    assert committed[0].is_dir()
    assert not (prepared.staging / "PUBLICATION_COMPLETE.json").exists()
    failed = sealing.read_json(prepared.staging / "FAILED.json")
    assert failed["status"] == "incomplete" and not failed["release_allowed"]
    assert failed["published"] == [str(committed[0])]
    assert (prepared.staging / f"{sealing.NAME}-win-x64.zip").is_file()
    assert (prepared.staging / "extracted-verification" / sealing.NAME).is_dir()
