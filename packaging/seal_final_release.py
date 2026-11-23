"""Evidence-bound, create-only sealing for the 2.7.2.1 lossless release.

This tool never builds or runs the product, approves a release, removes files,
or repairs an incomplete publication.  Its approval JSON is a separate reviewed
artifact.  All inputs must be preserved copies inside the explicit workspace.
The eight gate receipts must bind the exact complete candidate manifest and both
executables.  Raw evidence is checked and included in the delivery as well.

Production publishing uses Windows MoveFileW (no replacement).  Each of the
three final paths is committed atomically; the three moves are NOT a filesystem
transaction.  A crash can leave an incomplete publication, which is retained
and refused on retry.  The final publication receipt marks successful completion.
"""
from __future__ import annotations

import argparse
from collections import Counter
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import xml.etree.ElementTree as ET
import zipfile


VERSION = "2.7.2.1"
NAME = "ImageArchiver-" + VERSION
EXES = ("ImageArchiver.exe", "ImageArchiverGUI.exe")
GATES = ("source_tests", "frozen_tests", "final_artifacts", "native_gui", "restore_integrity",
         "sensor_uac", "sensor_background", "multiwindow_safety")
DOCUMENT_ROLES = {"development_report", "build_report", "verification_report", "retention_inventory"}
ICON_SHA256 = "D15E1C0AB609CC785815127B098B9DC2CDA663961C3A4987A31C24A70FA385F0"
CORE_TEMP_SHA256 = "9C966941D698825E5E5FFA4109CF6013ADAB8C64A1D15CD2F790A631ECFD6C21"
RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def safe_path(value):
    """Reject traversal/links, and use extended Win32 paths for long-path I/O."""
    require(".." not in Path(value).parts, f"Parent traversal is forbidden: {value}")
    absolute = os.path.abspath(value)
    if os.name == "nt":
        require(not absolute.startswith("\\\\.\\"), "Windows device paths are forbidden")
        if absolute.startswith("\\\\?\\"):
            require(bool(re.match(r"^\\\\\?\\(?:[A-Za-z]:\\|UNC\\[^\\]+\\[^\\]+\\)", absolute)),
                    "Unsupported extended Windows path")
        elif absolute.startswith("\\\\"):
            absolute = "\\\\?\\UNC\\" + absolute[2:]
        else:
            absolute = "\\\\?\\" + absolute
    path = Path(absolute)
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        require(not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400),
                f"Reparse point or symlink is forbidden: {part}")
    return path


def inside(workspace, value):
    workspace = safe_path(workspace)
    path = safe_path(value if Path(value).is_absolute() else workspace / value)
    require(path != workspace and path.is_relative_to(workspace), f"Path outside workspace: {path}")
    return path


def relative_name(value):
    require(isinstance(value, str) and bool(value), "Empty relative path")
    require("\\" not in value and not value.startswith("/"), f"Unsafe relative path: {value}")
    parts = value.split("/")
    for part in parts:
        require(part not in ("", ".", "..") and not part.endswith((".", " ")),
                f"Unsafe path component: {value}")
        require(not RESERVED.match(part), f"Reserved Windows path: {value}")
        require(not any(ord(char) < 32 or char in '<>:"|?*' for char in part), f"Unsafe path: {value}")
    require(str(PurePosixPath(value)) == value, f"Noncanonical path: {value}")
    return value


def sha256(path):
    path = safe_path(path)
    before = path.stat(follow_symlinks=False)
    require(stat.S_ISREG(before.st_mode), f"Not a regular file: {path}")
    with path.open("rb") as handle:
        actual = hashlib.file_digest(handle, "sha256").hexdigest().upper()
    after = path.stat(follow_symlinks=False)
    require((before.st_size, before.st_mtime_ns, before.st_ino) ==
            (after.st_size, after.st_mtime_ns, after.st_ino), f"File changed while hashing: {path}")
    return actual


def valid_hash(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{64}", value), "Invalid SHA256")
    return value.upper()


def read_json(path):
    def no_duplicates(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(safe_path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=no_duplicates)


def write_new_json(path, value):
    with safe_path(path).open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def referenced_file(workspace, ref):
    require(isinstance(ref, dict), "Evidence reference must be an object")
    path = inside(workspace, ref["path"])
    expected = valid_hash(ref["sha256"])
    require(sha256(path) == expected, f"Evidence digest mismatch: {path}")
    return path


def tree_manifest(root):
    root = safe_path(root)
    require(root.is_dir(), f"Missing directory: {root}")
    files, seen = [], set()
    for current, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            path = safe_path(Path(current) / name)
            rel = relative_name(path.relative_to(root).as_posix())
            require(rel.casefold() not in seen, f"Case-colliding path: {rel}")
            seen.add(rel.casefold())
        for name in names:
            path = Path(current) / name
            files.append({"path": path.relative_to(root).as_posix(), "size": path.stat().st_size,
                          "sha256": sha256(path)})
    return sorted(files, key=lambda row: row["path"])


def manifest_rows(rows):
    require(isinstance(rows, list) and rows, "Candidate manifest is empty")
    out, seen = [], set()
    for row in rows:
        name = relative_name(row["path"])
        require(name.casefold() not in seen, f"Duplicate candidate path: {name}")
        seen.add(name.casefold())
        require(type(row["size"]) is int and row["size"] >= 0, "Invalid file size")
        out.append({"path": name, "size": row["size"], "sha256": valid_hash(row["sha256"])})
    return sorted(out, key=lambda row: row["path"])


def one_role(raw, role):
    found = [path for ref, path in raw if ref.get("role") == role]
    require(len(found) == 1, f"Exactly one raw evidence item is required for role {role}")
    return found[0]


def validate_junit(path, measurements):
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    # Pytest emits leaf suites; reject nested wrappers to prevent double counts.
    require(suites and all(not list(suite.iter("testsuite"))[1:] for suite in suites), "Nested JUnit suites")
    totals = {key: sum(int(suite.attrib.get(key, "0")) for suite in suites)
              for key in ("tests", "failures", "errors", "skipped")}
    require(totals["tests"] > 0 and all(totals[key] == 0 for key in ("failures", "errors", "skipped")),
            "Source suite did not pass without skips")
    require(all(measurements.get(key) == count for key, count in totals.items()), "JUnit count mismatch")
    require(len(list(root.iter("testcase"))) == totals["tests"], "JUnit testcase count mismatch")
    require(not any(list(root.iter(tag)) for tag in ("failure", "error", "skipped")), "JUnit has failure elements")


def validate_frozen(path, measurements, raw, executables):
    report = read_json(path)
    require(report.get("ok") is True and report.get("expected_version") == VERSION, "Frozen report not passed/current")
    require(valid_hash(report.get("exe_sha256")) == executables[EXES[0]], "Frozen executable mismatch")
    records = report.get("records", [])
    counts = Counter(row.get("exit_code") for row in records)
    require(len(records) == 31 and counts == {0: 27, 2: 4} and
            all(row.get("status") == "completed" for row in records), "Frozen command outcomes mismatch")
    require(measurements == {"total": 31, "normal": 27, "expected_fault_resume": 4, "failures": 0},
            "Frozen gate measurements mismatch")
    for index, row in enumerate(records, 1):
        for stream in ("stdout", "stderr"):
            log = one_role(raw, f"command_{index:03d}_{stream}")
            require(log.name == Path(row[stream + "_log"]).name, "Frozen raw log name mismatch")
    require(report.get("frozen_resume", {}).get("restore_sha256_matched") is True and
            report.get("features_27", {}).get("extreme_restore_fault_resume") == "passed",
            "Frozen resume evidence missing")


def validate_gate(workspace, gate, receipt, manifest_sha, executables):
    require(gate in GATES, f"Unknown release gate: {gate}")
    require(receipt.get("schema") == "imagearchiver.release-gate.v1" and receipt.get("gate") == gate,
            f"Wrong gate receipt schema: {gate}")
    require(receipt.get("version") == VERSION and receipt.get("result") == "passed", f"Gate not passed: {gate}")
    require(valid_hash(receipt.get("candidate_manifest_sha256")) == manifest_sha, f"Gate candidate mismatch: {gate}")
    require(receipt.get("executables") == executables, f"Gate executable binding mismatch: {gate}")
    refs = receipt.get("raw_evidence")
    require(isinstance(refs, list) and refs, f"Gate lacks raw evidence: {gate}")
    raw = [(ref, referenced_file(workspace, ref)) for ref in refs]
    measurements = receipt.get("measurements", {})
    if gate == "source_tests":
        validate_junit(one_role(raw, "junit"), measurements)
    elif gate == "frozen_tests":
        validate_frozen(one_role(raw, "frozen_report"), measurements, raw, executables)
    elif gate == "final_artifacts":
        required = {"file_version": VERSION, "product_version": VERSION, "executables_checked": 2,
                    "icon_sha256": ICON_SHA256, "coretemp_exe_sha256": CORE_TEMP_SHA256,
                    "coretemp_files_checked": 39, "coretemp_mismatches": 0,
                    "pe_resource_mismatches": 0, "lhm_files": 0}
        require(all(measurements.get(key) == value for key, value in required.items()), "Final artifact gate mismatch")
        one_role(raw, "artifact_inspection")
        one_role(raw, "background_bundle_lock")
        require(measurements.get("background_files_checked") == 39 and
                measurements.get("background_mismatches") == 0, "Background artifact gate mismatch")
    elif gate == "native_gui":
        # Preserve historical administrator-GUI receipts, while keeping a new
        # ordinary GUI's privilege separate from its user-authorized host.
        administrator_gui = (measurements.get("administrator") is True and
                             measurements.get("gui_elevated", True) is True and
                             measurements.get("sensor_host_elevated", True) is True and
                             measurements.get("launch_mode", "administrator") == "administrator")
        user_click_uac = (("administrator" not in measurements or measurements["administrator"] is False) and
                          measurements.get("gui_elevated") is False and
                          measurements.get("sensor_host_elevated") is True and
                          measurements.get("launch_mode") == "user_click_uac")
        require(administrator_gui or user_click_uac, "Final native GUI privilege evidence incomplete or contradictory")
        require(measurements.get("external_host_prestarted") is False and
                measurements.get("automatic_sensor_display") is True and
                measurements.get("readings_changed") is True, "Final native GUI acceptance incomplete")
        for key, lower, upper in (("temperature_c", -100, 150), ("vid_request_v", 0, 3), ("frequency_mhz", 0, 20000)):
            value = measurements.get(key)
            require(type(value) in (int, float) and math.isfinite(value) and lower < value < upper,
                    f"Missing real sensor reading: {key}")
        one_role(raw, "user_confirmation")
        one_role(raw, "native_session")
    elif gate == "sensor_uac":
        required = {"explicit_user_click": True, "automatic_uac_requested": False,
                    "gui_elevated_before": False, "gui_elevated_after": False,
                    "sensor_host_elevated": True, "cancellation_test_passed": True,
                    "cancelled_host_started": False, "accepted_readings_changed": True}
        for key, expected in required.items():
            require(measurements.get(key) is expected, f"Final sensor UAC acceptance incomplete: {key}")
        for role in ("uac_user_confirmation", "uac_cancel_observation",
                     "uac_accept_observation", "uac_process_identity"):
            one_role(raw, role)
    elif gate == "restore_integrity":
        require(type(measurements.get("files_checked")) is int and measurements["files_checked"] >= 5,
                "Final restore did not check files")
        require(all(measurements.get(key) == 0 for key in
                    ("missing", "extra", "hash_mismatches", "basic_metadata_mismatches")), "Final restore mismatches")
        require(measurements.get("metadata_warnings") == [], "Final restore metadata warnings")
        one_role(raw, "independent_comparison")
        one_role(raw, "gui_restore_log")
    elif gate == "sensor_background":
        for key in ("explicit_click_only", "host_window_hidden_for_session", "unexpected_tray_ui_absent",
                    "first_client_exit_keeps_host", "last_client_exit_requests_normal_close",
                    "host_exit_confirmed", "no_forced_termination", "no_external_host_control",
                    "late_consent_after_last_exit_handled", "stale_readings_cleared"):
            require(measurements.get(key) is True, f"Final background acceptance incomplete: {key}")
        require(type(measurements.get("simultaneous_windows")) is int and
                measurements["simultaneous_windows"] >= 2 and
                type(measurements.get("shared_host_count")) is int and measurements["shared_host_count"] == 1,
                "Background acceptance needs multiple windows and one shared host")
        for role in ("background_user_confirmation", "background_lifecycle_observation",
                     "background_process_identity", "background_late_consent_observation"):
            one_role(raw, role)
    elif gate == "multiwindow_safety":
        for key in ("settings_isolated", "task_logs_isolated", "cancellation_isolated",
                    "same_source_read_concurrency", "conflicting_writes_rejected", "overlap_rejected",
                    "resume_single_writer", "abnormal_exit_releases_lease",
                    "independent_restore_sha256_passed", "independent_basic_metadata_passed"):
            require(measurements.get(key) is True, f"Final multiwindow acceptance incomplete: {key}")
        require(type(measurements.get("simultaneous_tasks")) is int and measurements["simultaneous_tasks"] >= 2,
                "Multiwindow acceptance needs simultaneous tasks")
        for role in ("multiwindow_user_confirmation", "multiwindow_task_logs", "multiwindow_conflict_observation",
                     "multiwindow_resume_observation", "multiwindow_independent_comparison"):
            one_role(raw, role)
    return raw


def validate_background_bundle(candidate, raw):
    """Bind the separately built bridge package to the actual final file tree."""
    root = safe_path(candidate / "_internal" / "tools" / "coretemp-background")
    lock = root / "bundle.lock.json"
    require(sha256(lock) == sha256(one_role(raw, "background_bundle_lock")), "Background bundle identity mismatch")
    data = read_json(lock)
    require(data.get("purpose") == "background_sensor_v2" and
            type(data.get("bridge_session_schema")) is int and data["bridge_session_schema"] == 2 and
            type(data.get("broker_protocol")) is int and data["broker_protocol"] == 1,
            "Background bundle protocol mismatch")
    files = data.get("files")
    require(isinstance(files, dict) and len(files) == 39, "Background bundle file count mismatch")
    require(files.get("Core Temp64.exe") == CORE_TEMP_SHA256 and
            "Plugins/ImageArchiverBridge/ImageArchiverBridge.dll" in files, "Background bundle host/bridge missing")
    expected = {"bundle.lock.json"}
    for name, digest in files.items():
        relative_name(name)
        require(name.casefold() not in {item.casefold() for item in expected}, "Background bundle duplicate path")
        expected.add(name)
        require(sha256(root / name) == valid_hash(digest), f"Background bundle file mismatch: {name}")
    require({row["path"] for row in tree_manifest(root)} == expected, "Background bundle complete file set mismatch")


def validate_approval(workspace, candidate, approval_path):
    workspace, candidate, approval_path = (safe_path(path) for path in (workspace, candidate, approval_path))
    approval = read_json(approval_path)
    require(approval.get("schema") == "imagearchiver.release-approval.v1" and approval.get("version") == VERSION,
            "Wrong approval schema/version")
    require(approval.get("release_allowed") is True, "Release is not approved")
    require(bool(approval.get("approved_by")) and bool(approval.get("approved_at")), "Missing approval provenance")
    datetime.fromisoformat(approval["approved_at"])
    binding = approval["candidate"]
    require(inside(workspace, binding["path"]) == candidate, "Approval targets another candidate")
    manifest_path = referenced_file(workspace, binding["manifest"])
    manifest_sha = sha256(manifest_path)
    manifest = read_json(manifest_path)
    require(manifest.get("schema") == "imagearchiver.candidate-manifest.v1" and manifest.get("version") == VERSION,
            "Wrong candidate manifest schema/version")
    rows = manifest_rows(manifest["files"])
    require(rows == tree_manifest(candidate), "Complete candidate file set/size/digest mismatch")
    executables = {name: valid_hash(binding["executables"][name]) for name in EXES}
    for name in EXES:
        require(sha256(candidate / name) == executables[name], f"Candidate EXE mismatch: {name}")
    inputs = [(approval_path, "approval.json", sha256(approval_path)),
              (manifest_path, "candidate-manifest.json", manifest_sha)]
    require(set(approval.get("gates", {})) == set(GATES), "Required release gates missing or unexpected")
    for gate in GATES:
        receipt_path = referenced_file(workspace, approval["gates"][gate])
        raw = validate_gate(workspace, gate, read_json(receipt_path), manifest_sha, executables)
        if gate == "final_artifacts":
            validate_background_bundle(candidate, raw)
        inputs.append((receipt_path, f"gates/{gate}.json", valid_hash(approval["gates"][gate]["sha256"])))
        for index, (ref, path) in enumerate(raw, 1):
            inputs.append((path, f"raw/{gate}/{index:03d}-{relative_name(path.name)}", valid_hash(ref["sha256"])))
    docs = approval.get("documents", [])
    require(DOCUMENT_ROLES <= {row.get("role") for row in docs}, "Required development/build/verification/retention reports missing")
    destinations = {row["path"].casefold() for row in rows}
    for doc in docs:
        destination = relative_name(doc["destination"])
        require(destination.startswith(("docs/", "reports/")) and not destination.startswith("reports/sealing/"),
                "Documents must use docs/ or reports/, outside reserved reports/sealing/")
        require(destination.casefold() not in destinations, f"Document collides with another file: {destination}")
        destinations.add(destination.casefold())
        inputs.append((referenced_file(workspace, doc), "../" + destination, valid_hash(doc["sha256"])))
    for row in rows:
        require(row["path"] not in ("RELEASE_FILES.sha256", "RELEASE_FILES.json") and
                not row["path"].casefold().startswith("reports/sealing/"), "Candidate uses reserved sealing output path")
    return approval, rows, executables, inputs


def copy_checked(source, destination, expected_sha):
    source = safe_path(source)
    destination = safe_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())
    require(sha256(destination) == expected_sha, f"Copied file digest mismatch: {source}")


def make_zip(tree, archive):
    tree, archive = safe_path(tree), safe_path(archive)
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as zipout:
        for row in tree_manifest(tree):
            zipout.write(tree / row["path"], f"{NAME}/{row['path']}")


def verify_zip(archive, extraction, expected):
    """Bounded manual extraction; never ZipFile.extractall()."""
    archive, extraction = safe_path(archive), safe_path(extraction)
    extraction.mkdir(exist_ok=False)
    expected_map = {f"{NAME}/{row['path']}": row for row in expected}
    seen = set()
    with zipfile.ZipFile(archive) as zipin:
        infos = zipin.infolist()
        require(len(infos) == len(expected_map), "ZIP entry count mismatch")
        for item in infos:
            name = relative_name(item.filename)
            require(name.casefold() not in seen and name in expected_map, f"Unexpected/duplicate ZIP path: {name}")
            seen.add(name.casefold())
            mode = item.external_attr >> 16
            require((stat.S_IFMT(mode) == 0 or stat.S_ISREG(mode)) and
                    not item.is_dir() and not (item.flag_bits & 1), "Unsupported ZIP entry")
            row = expected_map[name]
            require(item.file_size == row["size"], "ZIP uncompressed size mismatch")
            target = extraction / name
            safe_path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            remaining = row["size"]
            with zipin.open(item) as src, target.open("xb") as dst:
                while remaining:
                    block = src.read(min(1024 * 1024, remaining))
                    require(bool(block), "ZIP entry truncated")
                    dst.write(block)
                    remaining -= len(block)
                require(not src.read(1), "ZIP entry longer than declared")
                dst.flush()
                os.fsync(dst.fileno())
            require(sha256(target) == row["sha256"], f"Extracted digest mismatch: {name}")
        require(zipin.testzip() is None, "ZIP CRC failure")
    require(tree_manifest(extraction / NAME) == expected, "Extracted complete manifest mismatch")


def move_no_replace(source, target):
    require(sys.platform == "win32", "Final publication is only supported on Windows")
    source = safe_path(source)
    target = safe_path(target)
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileW
    move.argtypes, move.restype = [ctypes.c_wchar_p, ctypes.c_wchar_p], ctypes.c_int
    if not move(str(source), str(target)):
        raise ctypes.WinError(ctypes.get_last_error())


def seal(workspace, candidate, approval_path, staging):
    workspace = safe_path(workspace)
    candidate, approval_path, staging = (inside(workspace, path) for path in (candidate, approval_path, staging))
    require(candidate.name == NAME and candidate.parent.parent == workspace / "dist" / "candidates" / VERSION and
            re.fullmatch(r"[0-9a-f]{8}", candidate.parent.name), "Candidate is outside final-version candidate namespace")
    require(staging.is_relative_to(workspace / "reports" / VERSION), "Staging must be a new final-version report directory")
    targets = [workspace / "dist" / NAME, workspace / "dist" / f"{NAME}-win-x64.zip",
               workspace / "dist" / f"{NAME}-SHA256SUMS.txt"]
    for path in [staging, *targets]:
        safe_path(path)
        require(not path.exists(), f"Refusing existing output; preserve and review: {path}")
    approval, candidate_rows, executables, evidence = validate_approval(workspace, candidate, approval_path)
    # Reserve a fresh staging root only after all evidence validation has passed.
    staging.mkdir(parents=True, exist_ok=False)
    published = []
    try:
        write_new_json(staging / "STARTED.json", {"version": VERSION, "started_at": utc_now(),
                       "approval_sha256": sha256(approval_path), "targets": list(map(str, targets))})
        payload = staging / "assembled" / NAME
        payload.mkdir(parents=True)
        for row in candidate_rows:
            copy_checked(candidate / row["path"], payload / row["path"], row["sha256"])
        evidence_index = []
        for source, relative, digest in evidence:
            # ../ is an internal marker, never accepted from an input path.
            destination = relative[3:] if relative.startswith("../") else "reports/sealing/" + relative
            destination = relative_name(destination)
            copy_checked(source, payload / destination, digest)
            evidence_index.append({"source": str(source), "packaged_path": destination, "sha256": digest})
        write_new_json(payload / "reports" / "sealing" / "evidence-index.json", evidence_index)
        files = tree_manifest(payload)
        write_new_json(payload / "RELEASE_FILES.json", {"schema": "imagearchiver.release-files.v1", "version": VERSION,
                       "scope": "All payload files except RELEASE_FILES.json and RELEASE_FILES.sha256", "files": files})
        checksum_rows = tree_manifest(payload)
        with (payload / "RELEASE_FILES.sha256").open("x", encoding="utf-8", newline="\n") as handle:
            for row in checksum_rows:
                handle.write(f"{row['sha256']} *{row['path']}\n")
            handle.flush()
            os.fsync(handle.fileno())
        final_rows = tree_manifest(payload)
        archive = staging / targets[1].name
        make_zip(payload, archive)
        verify_zip(archive, staging / "extracted-verification", final_rows)
        checksums = staging / targets[2].name
        with checksums.open("x", encoding="utf-8", newline="\n") as handle:
            for name in EXES:
                handle.write(f"{executables[name]} *{NAME}/{name}\n")
            handle.write(f"{sha256(archive)} *{archive.name}\n")
            handle.write(f"{sha256(payload / 'RELEASE_FILES.sha256')} *{NAME}/RELEASE_FILES.sha256\n")
            handle.flush()
            os.fsync(handle.fileno())
        write_new_json(staging / "VERIFIED.json", {"version": VERSION, "zip_sha256": sha256(archive),
                       "payload_files": final_rows, "zip_crc_and_extraction_verified": True})
        # Preserve assembled and extracted evidence, publishing an additional checked copy.
        publish_tree = staging / "publish" / NAME
        publish_tree.mkdir(parents=True)
        for row in final_rows:
            copy_checked(payload / row["path"], publish_tree / row["path"], row["sha256"])
        publish_zip, publish_sums = staging / "publish" / archive.name, staging / "publish" / checksums.name
        copy_checked(archive, publish_zip, sha256(archive))
        copy_checked(checksums, publish_sums, sha256(checksums))
        require(tree_manifest(candidate) == candidate_rows, "Candidate changed during sealing")
        require(all(sha256(source) == digest for source, _, digest in evidence), "Sealing input changed")
        # Revalidate evidence before the first public mutation, including every raw digest.
        validate_approval(workspace, candidate, approval_path)
        for target in targets:
            safe_path(target)
            require(not target.exists(), f"Final output appeared before publication: {target}")
        for source, target in zip((publish_tree, publish_zip, publish_sums), targets):
            move_no_replace(source, target)
            published.append(str(target))
        require(tree_manifest(targets[0]) == final_rows and sha256(targets[1]) == sha256(archive) and
                sha256(targets[2]) == sha256(checksums), "Published file verification failed")
        result = {"version": VERSION, "status": "complete", "finished_at": utc_now(), "published": published,
                  "zip_sha256": sha256(archive), "files": len(final_rows), "release_allowed": True,
                  "staging_retained": str(staging)}
        write_new_json(staging / "PUBLICATION_COMPLETE.json", result)
        return result
    except BaseException as exc:
        # Never roll back, delete, overwrite, or reinterpret a partial publication as complete.
        write_new_json(staging / "FAILED.json", {"status": "incomplete", "time": utc_now(),
                       "published": published, "error": f"{type(exc).__name__}: {exc}", "release_allowed": False})
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--approval", required=True, type=Path)
    parser.add_argument("--staging", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(seal(args.workspace, args.candidate, args.approval, args.staging), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
