"""Offline smoke acceptance of an already-built release, including foreign PATH."""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
import zlib


class _WindowsJob:
    """An unnamed kill-on-close job containing only this harness's processes."""

    def __init__(self):
        from ctypes import wintypes

        size_t = ctypes.c_size_t

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("minimum_working_set", size_t),
                        ("maximum_working_set", size_t), ("active_processes", wintypes.DWORD),
                        ("affinity", size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", IoCounters),
                        ("process_memory", size_t), ("job_memory", size_t),
                        ("peak_process_memory", size_t), ("peak_job_memory", size_t)]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.api.SetInformationJobObject.restype = wintypes.BOOL
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway.
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            if not self.api.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())


def _spawn_bridge() -> int:
    """Wait for the owner to assign the job BEFORE any target can be spawned."""
    line = sys.stdin.buffer.readline()
    if not line:
        return 125
    payload = json.loads(line)
    try:
        result = subprocess.run(payload["command"], cwd=payload["cwd"], env=payload["env"],
                                input=base64.b64decode(payload["input"]),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.returncode
    except OSError as exc:
        print(f"Acceptance target could not start: {exc}", file=sys.stderr)
        return 127


def execute_owned(command, *, cwd, env, timeout, input_bytes=b""):
    """Run without a shell and terminate only this command's tree on all exits.

    The bridge uses the already-running harness Python, not the release runtime.
    Only the target EXE receives the deliberately hostile Python environment.
    Job assignment failure is fatal; never silently fall back to parent-only kill.
    """
    command = list(map(str, command))
    bridge_env = os.environ.copy()
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
        bridge_env.pop(name, None)
    process = None
    job = _WindowsJob() if os.name == "nt" else None

    def stop_owned_tree():
        if job:
            job.close()
        elif process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    try:
        process = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--_spawn-bridge"],
                                   cwd=cwd, env=bridge_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=os.name != "nt",
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if job:
            job.assign(process)
        payload = {"command": command, "cwd": str(cwd), "env": env,
                   "input": base64.b64encode(input_bytes).decode("ascii")}
        try:
            stdout, stderr = process.communicate((json.dumps(payload, ensure_ascii=True) + "\n").encode(), timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            stop_owned_tree()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired as cleanup_exc:
                raise RuntimeError("Owned command tree did not exit within the cleanup deadline") from cleanup_exc
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from exc
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        stop_owned_tree()
        if process is not None:
            # Before handshake, assignment can fail; the bridge then has no children.
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream:
                    stream.close()


def version_tuple(value):
    if value != "2.7" and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?", value):
        raise argparse.ArgumentTypeError("Expected an exact release version, for example 1.4.2")
    return tuple(map(int, value.split(".")))


def file_hashes(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


BASIC_ATTRIBUTE_MASK = 0x3127  # READONLY/HIDDEN/SYSTEM/ARCHIVE/TEMPORARY/OFFLINE/NOT_CONTENT_INDEXED.


def set_generated_fixture_attributes(path, attributes):
    """Set a nondefault test condition on a newly generated fixture, never user data."""
    if os.name != "nt":
        return
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    api.SetFileAttributesW.restype = wintypes.BOOL
    if not api.SetFileAttributesW(str(Path(path).resolve()), attributes):
        raise ctypes.WinError(ctypes.get_last_error())
    assert path.stat().st_file_attributes & BASIC_ATTRIBUTE_MASK == attributes, "Fixture attribute setup failed"


def basic_metadata(root):
    """Independent filesystem snapshot, including directories and the root itself.

    Access time is excluded because independent hashing can update it. Windows
    birth time and settable attributes are compared; this is not ACL/ADS evidence.
    """
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.stat()
        result[path.relative_to(root).as_posix()] = {
            "kind": "directory" if path.is_dir() else "file",
            "mtime_ns": info.st_mtime_ns,
            "creation_ns": getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else None,
            "attributes": getattr(info, "st_file_attributes", 0) & BASIC_ATTRIBUTE_MASK if os.name == "nt" else None,
        }
    return result


def assert_basic_metadata(root, expected):
    actual = basic_metadata(root)
    assert actual.keys() == expected.keys(), "Basic metadata path set differs"
    mismatches = {name: {"expected": expected[name], "actual": actual[name]}
                  for name in expected if actual[name] != expected[name]}
    assert not mismatches, "Basic metadata mismatch: " + json.dumps(mismatches, ensure_ascii=True)
    return {"entries_checked": len(expected), "mismatches": 0,
            "windows_creation_and_attributes": os.name == "nt", "attribute_mask": BASIC_ATTRIBUTE_MASK,
            "access_time_checked": False}


def restore_extreme_with_resume(run, archive, destination, evidence_root):
    command = ["restore", archive, destination, "--resource-mode", "extreme", "--memory-budget-mb", "2048"]
    run(command, expected_failure="restore_block_committed")
    checkpoints = list(destination.glob(".ImageArchiverRestore-*/restore.json"))
    assert len(checkpoints) == 1, "Expected one preserved extreme restore checkpoint"
    saved = json.loads(checkpoints[0].read_text(encoding="utf-8"))
    completed = saved.get("completed_blocks")
    assert isinstance(completed, list) and completed, "Restore fault occurred before a durable block commit"
    assert all(type(value) is int and value > 0 for value in completed), "Invalid completed block checkpoint"
    # Resume retires its own checkpoint after success. Retain its failure-time
    # contents separately, alongside the command logs and failed decode scratch.
    snapshot = evidence_root / "27-extreme-restore-interrupted-checkpoint.json"
    with snapshot.open("x", encoding="utf-8") as output:
        json.dump({"checkpoint_path": str(checkpoints[0]), "checkpoint": saved}, output,
                  ensure_ascii=False, indent=2)
    result = run(command)
    return result, {"checkpoint_snapshot": str(snapshot), "completed_blocks_before_resume": completed,
                    "fault_hook": "restore_block_committed", "resume_resource_mode": "extreme"}


def read_bundle_evidence(archive):
    root = Path(archive)
    if root.is_file():
        root = root.parent
    # Only inspect a closed, fully published fixture archive, with an explicitly
    # closed read-only connection (SQLite context managers alone do not close).
    uri = (root / "manifest.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        info = dict(db.execute("SELECT key,value FROM archive_info"))
        blocks = [json.loads(row[0]) for row in db.execute("SELECT record_json FROM blocks ORDER BY id")]
        stages = list(db.execute("SELECT name,started_ns,finished_ns FROM stages WHERE status='completed'"))
        stream_count = db.execute("SELECT COUNT(*) FROM streams").fetchone()[0]
    return info, blocks, stages, stream_count


def has_overlapping_block_stages(stages):
    intervals = []
    for name, started, finished in stages:
        match = re.match(r"block0*([0-9]+)_", name)
        if match and started and finished and finished > started:
            intervals.append((int(match.group(1)), started, finished))
    return any(a[0] != b[0] and max(a[1], b[1]) < min(a[2], b[2])
               for index, a in enumerate(intervals) for b in intervals[index + 1:])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--legacy-exe", type=Path)
    parser.add_argument("--expected-version", default="1.4.2", type=version_tuple,
                        help="Exact candidate version; 1.4.1 keeps the pre-1.4.2 acceptance matrix")
    parser.add_argument("--command-timeout", type=float, default=180,
                        help="Per-command seconds before this command's entire owned process tree is stopped")
    args = parser.parse_args()
    if args.command_timeout <= 0:
        parser.error("--command-timeout must be positive")
    if not args.exe.is_file() or (args.legacy_exe and not args.legacy_exe.is_file()):
        parser.error("Every requested release EXE must exist")
    expected_version = ".".join(map(str, args.expected_version))
    root = args.root.resolve() / ("run-" + uuid.uuid4().hex[:12])
    root.mkdir(parents=True, exist_ok=False)
    fixture = root / "父目录" / "相册样本"
    (fixture / "空目录" / "第二层").mkdir(parents=True)
    (fixture / "图片").mkdir()
    (fixture.parent / "未归档目录").mkdir()
    (fixture.parent / "未归档目录" / "索引说明.txt").write_text("仅目录索引，不归档内容", encoding="utf-8")
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress((b"\x00" + b"\x18\x80\xf0"*64)*64)) + chunk(b"IEND", b"")
    for index in range(6):
        (fixture / "图片" / f"图片 空格-{index}.png").write_bytes(png)
    note = fixture / "说明.txt"
    note.write_text("精确还原\n" * 800, encoding="utf-8")
    (fixture / "原始随机数据.bin").write_bytes(os.urandom(2300000))
    stamp = 1700000000123456700
    if os.name == "nt":
        Path(str(note) + ":custom.meta").write_bytes(b"alternate-stream")
    # NTFS ADS writes also update the owning file's modification time. Set
    # the fixture timestamp only after every stream has been written.
    os.utime(note, ns=(stamp, stamp))
    assert note.stat().st_mtime_ns == stamp, "Fixture timestamp setup failed"
    expected = file_hashes(fixture)
    env = os.environ.copy()
    env["PATH"] = str(Path(env.get("SystemRoot", "C:/Windows")) / "System32")
    env["PYTHONHOME"] = str(root / "nonexistent-python-home")
    env["PYTHONPATH"] = str(root / "nonexistent-python-path")
    work = root / "work"
    records = []
    def run(command, *, exe=None, machine=True, expected_failure=None, input_bytes=b"", timeout=None):
        started = time.monotonic()
        cmd = [str(Path(exe or args.exe).resolve()), *map(str, command)]
        if machine:
            cmd += ["--json", "--work-dir", str(work)]
        entry = {"command": cmd, "status": "started"}
        records.append(entry)
        log_prefix = root / f"command-{len(records):03d}"
        target_env = {**env, "IMAGE_ARCHIVER_TEST_FAIL_AFTER": expected_failure} if expected_failure else env
        try:
            result = execute_owned(cmd, cwd=root, env=target_env, timeout=timeout or args.command_timeout,
                                   input_bytes=input_bytes)
        except subprocess.TimeoutExpired as exc:
            entry.update(status="timed_out", timeout_seconds=exc.timeout, owned_process_tree_stopped=True)
            log_prefix.with_suffix(".stdout.log").write_bytes(exc.stdout or b"")
            log_prefix.with_suffix(".stderr.log").write_bytes(exc.stderr or b"")
            raise
        except Exception as exc:
            entry.update(status="execution_failed", error=str(exc))
            raise
        finally:
            entry["elapsed_seconds"] = round(time.monotonic() - started, 3)
        entry.update(exit_code=result.returncode, status="completed")
        log_prefix.with_suffix(".stdout.log").write_bytes(result.stdout)
        log_prefix.with_suffix(".stderr.log").write_bytes(result.stderr)
        entry.update(stdout_log=str(log_prefix.with_suffix(".stdout.log")),
                     stderr_log=str(log_prefix.with_suffix(".stderr.log")))
        output = result.stderr.decode("utf-8", "replace") + result.stdout.decode("utf-8", "replace")
        if expected_failure:
            entry["expected_failure"] = expected_failure
            assert result.returncode != 0 and expected_failure in output, output
            return None
        assert result.returncode == 0, output
        data = json.loads(result.stdout) if machine else result.stdout.decode("utf-8", "replace").strip()
        entry["result"] = data
        return data
    evidence = {"root": str(root), "exe": str(args.exe.resolve()),
                "exe_sha256": hashlib.sha256(args.exe.read_bytes()).hexdigest().upper(),
                "expected_version": expected_version, "system_python_disabled": True,
                "fixture_is_generated_not_user_data": True, "automatic_cleanup": False,
                "process_tree_owner": "Windows Job Object" if os.name == "nt" else "isolated process group",
                "records": records}
    try:
        assert run(["--version"], machine=False) == "ImageArchiver " + expected_version
        worker = run(["--similarity-worker"], machine=False, timeout=min(30, args.command_timeout),
                     input_bytes=(json.dumps({"path": str(fixture / "图片" / "图片 空格-0.png")}) + "\n").encode())
        key = json.loads(worker)["key"]
        assert isinstance(key, list) and len(key) == 3
        evidence["frozen_thumbnail_worker"] = {"passed": True, "key": key}
        blocks = run(["pack", f'"{fixture}"', root / "分块交付", "--preset", "compatible", "--chunk-size", "1m", "--similarity-order", "--ntfs-metadata", "full"])
        assert blocks["blocks"] >= 3 and blocks["full_verify"]
        run(["inspect", blocks["archive"]])
        run(["verify", blocks["archive"], "--full", "--memory-budget-mb", "256"])
        block_restore = run(["restore", blocks["archive"], root / "分块恢复", "--restore-ads", "--restore-acl", "--memory-budget-mb", "256"])
        block_root = Path(block_restore["restored_root"])
        assert {p.relative_to(block_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in block_root.rglob("*") if p.is_file()} == expected
        assert (block_root / "说明.txt").stat().st_mtime_ns == note.stat().st_mtime_ns
        if os.name == "nt":
            assert Path(str(block_root / "说明.txt") + ":custom.meta").read_bytes() == b"alternate-stream"

        def interrupt(command, hook):
            run(command, expected_failure=hook)

        fault_output = root / "可续作.iar"
        interrupt(["pack", fixture, fault_output, "--preset", "compatible", "--chunk-size", "1m"], "block_committed")
        part = next(root.glob(".可续作.iar.partial-*/parts/00000001.7z"))
        saved_part = (hashlib.sha256(part.read_bytes()).hexdigest(), part.stat().st_mtime_ns)
        jobs = [p.parent for p in [*work.glob("job-*/block-job.json"), *work.glob("session-*/job-*/block-job.json")]
                if json.loads(p.read_text(encoding="utf-8"))["output"] == str(fault_output)]
        assert len(jobs) == 1
        resumed = run(["pack", "--resume-job", jobs[0]])
        part = Path(resumed["archive"]).parent / "parts" / "00000001.7z"
        assert (hashlib.sha256(part.read_bytes()).hexdigest(), part.stat().st_mtime_ns) == saved_part
        interrupted_destination = root / "中断恢复"
        interrupt(["restore", resumed["archive"], interrupted_destination], "restore_block_committed")
        recovered = run(["restore", resumed["archive"], interrupted_destination])
        recovered_root = Path(recovered["restored_root"])
        assert {p.relative_to(recovered_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in recovered_root.rglob("*") if p.is_file()} == expected
        evidence["frozen_resume"] = {"committed_part_not_recompressed": True, "restore_sha256_matched": True}
        packed = run(["pack", f'"{fixture}"', root / "单体交付", "--legacy-monolithic", "--preset", "compatible", "--ntfs-metadata", "full"])
        archive = Path(packed["archive"])
        assert archive == root / "单体交付" / "相册样本.7z"
        assert packed["full_verify"] is True and packed["container_method"] != "unavailable"
        run(["inspect", archive])
        run(["verify", archive, "--full", "--memory-budget-mb", "256"])
        restored = run(["restore", archive, root / "恢复", "--restore-ads", "--restore-acl", "--memory-budget-mb", "256"])
        actual_root = Path(restored["restored_root"])
        actual = {p.relative_to(actual_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in actual_root.rglob("*") if p.is_file()}
        assert actual == expected
        assert (actual_root / "空目录" / "第二层").is_dir()
        assert (actual_root / "说明.txt").stat().st_mtime_ns == note.stat().st_mtime_ns
        if os.name == "nt":
            assert Path(str(actual_root / "说明.txt") + ":custom.meta").read_bytes() == b"alternate-stream"
        volume = run(["pack", fixture, root / "分卷交付", "--legacy-monolithic", "--preset", "compatible", "--volume-size", "1m"])
        assert len(volume["volumes"]) >= 2
        run(["verify", volume["volume_descriptor"], "--full", "--memory-budget-mb", "256"])
        run(["restore", volume["volumes"][0], root / "分卷恢复", "--memory-budget-mb", "256"])
        small = root / "benchmark-sample"
        small.mkdir()
        (small / "image.png").write_bytes(png)
        run(["benchmark", small, root / "benchmark-output", "--preset", "compatible"])
        if args.legacy_exe:
            evidence["legacy_exe_version"] = run(["--version"], exe=args.legacy_exe, machine=False)
            legacy = run(["pack", small, root / "legacy.7z", "--cpu-threads", "1", "--memory-budget-mb", "512", "--dictionary-mb", "16"], exe=args.legacy_exe)
            run(["restore", legacy["archive"], root / "旧版恢复", "--memory-budget-mb", "256"])
        if args.expected_version >= (1, 4, 2):
            # This is extension routing / byte recovery, not a video codec test.
            media_fixture = root / "142-media-fixture"
            (media_fixture / "empty-directory").mkdir(parents=True)
            (media_fixture / "image.png").write_bytes(png)
            media_video = media_fixture / "video-routing-fixture.mp4"
            media_video.write_bytes(os.urandom(1_100_000))
            (media_fixture / "zero-byte.dat").touch()
            if os.name == "nt":
                Path(str(media_video) + ":custom.meta").write_bytes(b"not-restored-in-minimal-mode")
            os.utime(media_video, ns=(stamp, stamp))
            assert media_video.stat().st_mtime_ns == stamp, "Media fixture timestamp setup failed"
            media_hashes = file_hashes(media_fixture)
            new_pack = run(["pack", media_fixture, root / "142-features.iar", "--preset", "store_outer",
                            "--cpu-threads", "2", "--memory-budget-mb", "1024", "--block-workers", "2",
                            "--chunk-size", "1m", "--metadata-policy", "minimal", "--media-policy", "separate"])
            assert new_pack["blocks"] >= 3 and new_pack["full_verify"]
            info, new_blocks, stages, stream_count = read_bundle_evidence(new_pack["archive"])
            options = json.loads(info["options_json"])
            assert options["metadata_policy"] == "minimal" and options["media_policy"] == "separate"
            assert options["block_workers"] == 2
            assert "parent_catalog_json" not in info and stream_count == 0
            assert any(block["recipe"] == "tar-precomp-srep-7z" for block in new_blocks)
            assert sum(block.get("media_routing") == "video-extension-lossless" for block in new_blocks) >= 2
            assert all(block["effective_parameters"]["compression_level"] == 0 for block in new_blocks)
            assert all(block["effective_parameters"]["dictionary_mb"] == 0 for block in new_blocks)
            assert all(block["effective_parameters"]["memory_budget_mb"] == 512 for block in new_blocks), (
                "The 2-worker acceptance requires sufficient resources for the requested 1024 MiB policy")
            assert all("Copy" in block["container_method"] and "LZMA" not in block["container_method"]
                       for block in new_blocks)
            overlap = has_overlapping_block_stages(stages)
            assert overlap, "No overlapping block stages observed; parallel execution is not established"
            checked = run(["verify", new_pack["archive"], "--full", "--memory-budget-mb", "1024", "--block-workers", "2"])
            assert checked["full_test"] == "passed"
            decoded = run(["restore", new_pack["archive"], root / "142-restored", "--memory-budget-mb", "1024",
                           "--block-workers", "2", "--metadata-policy", "minimal"])
            decoded_root = Path(decoded["restored_root"])
            assert file_hashes(decoded_root) == media_hashes
            assert (decoded_root / "empty-directory").is_dir()
            if os.name == "nt":
                assert not Path(str(decoded_root / media_video.name) + ":custom.meta").exists()
            assert (decoded_root / media_video.name).stat().st_mtime_ns != stamp
            assert file_hashes(media_fixture) == media_hashes
            assert media_video.stat().st_mtime_ns == stamp
            evidence["features_142"] = {"block_workers_requested": 2, "pack_stage_overlap_observed": overlap,
                "verify_full": "passed", "restore_sha256": "passed", "minimal_metadata": "passed",
                "media_routing": "extension-only synthetic video; not codec compression evidence",
                "store_outer_actual_method": "Copy", "blocks": new_pack["blocks"]}
        else:
            evidence["features_142"] = {"status": "not-applicable", "reason": "explicit older expected version"}
        if args.expected_version >= (2, 7):
            extreme_source = root / "27-Unicode-跨块样本"
            (extreme_source / "空目录").mkdir(parents=True)
            (extreme_source / "空文件.txt").touch()
            (extreme_source / "图片.png").write_bytes(png)
            large_video = extreme_source / "跨七块视频.mp4"
            large_video.write_bytes(os.urandom(6 * 1024**2 + 317))
            os.utime(large_video, ns=(stamp, stamp))
            set_generated_fixture_attributes(large_video, 0x23)  # READONLY | HIDDEN | ARCHIVE.
            extreme_hashes = file_hashes(extreme_source)
            extreme_metadata = basic_metadata(extreme_source)
            evidence["features_27_source_basic_metadata"] = extreme_metadata
            extreme_output = root / "27-extreme.iar"
            extreme_pack_args = ["pack", extreme_source, extreme_output, "--preset", "store_outer",
                "--resource-mode", "extreme", "--cpu-threads", "4", "--memory-budget-mb", "2048",
                "--chunk-size", "1m", "--media-policy", "separate", "--metadata-policy", "basic"]
            # Fault after an ordered durable commit, then resume using saved
            # resource options. Existing verified parts must not be recompressed.
            run(extreme_pack_args, expected_failure="block_committed")
            saved_jobs = [p for p in [*work.glob("job-*"), *work.glob("session-*/job-*")] if (p / "block-job.json").exists()
                          and json.loads((p / "block-job.json").read_text(encoding="utf-8"))["output"] == str(extreme_output)]
            assert len(saved_jobs) == 1
            saved_config = json.loads((saved_jobs[0] / "block-job.json").read_text(encoding="utf-8"))
            assert saved_config["options"]["resource_mode"] == "extreme"
            first_part = next(root.glob(".27-extreme.iar.partial-*/parts/00000001.7z"))
            first_identity = hashlib.sha256(first_part.read_bytes()).hexdigest(), first_part.stat().st_mtime_ns
            extreme_pack = run(["pack", "--resume-job", saved_jobs[0]])
            assert extreme_pack["blocks"] >= 8 and extreme_pack["full_verify"] is True
            published_first = extreme_output / "parts" / "00000001.7z"
            assert (hashlib.sha256(published_first.read_bytes()).hexdigest(), published_first.stat().st_mtime_ns) == first_identity
            info, extreme_blocks, stages, _ = read_bundle_evidence(extreme_output)
            archived_options = json.loads(info["options_json"])
            assert archived_options["resource_mode"] == "extreme" and archived_options["block_workers"] == 0
            assert all(b["effective_parameters"]["dictionary_mb"] == 0 for b in extreme_blocks)
            assert all(b["effective_parameters"]["compression_level"] == 0 for b in extreme_blocks)
            assert has_overlapping_block_stages(stages), "Extreme fixture did not execute overlapping blocks"
            assert run(["verify", extreme_output, "--full", "--resource-mode", "extreme",
                        "--memory-budget-mb", "2048"])["full_test"] == "passed"
            metadata_checks = {}
            for mode in ("extreme", "balanced"):
                restore_destination = root / ("27-restored-" + mode)
                if mode == "extreme":
                    restored, restore_resume = restore_extreme_with_resume(
                        run, extreme_output, restore_destination, root)
                    evidence["features_27_restore_resume"] = restore_resume
                else:
                    restored = run(["restore", extreme_output, restore_destination,
                        "--resource-mode", mode, "--memory-budget-mb", "2048"])
                restored_path = Path(restored["restored_root"])
                assert file_hashes(restored_path) == extreme_hashes
                assert (restored_path / "空目录").is_dir()
                assert (restored_path / large_video.name).stat().st_mtime_ns == stamp
                assert restored["metadata_warnings"] == []
                metadata_checks[mode] = assert_basic_metadata(restored_path, extreme_metadata)
            # Decode an existing LZMA2 archive with its recorded dictionary and
            # the legacy low SREP request; changing mode must not alter contents.
            assert run(["verify", blocks["archive"], "--full", "--resource-mode", "extreme",
                        "--memory-budget-mb", "256"])["full_test"] == "passed"
            assert file_hashes(extreme_source) == extreme_hashes
            assert large_video.stat().st_mtime_ns == stamp
            assert_basic_metadata(extreme_source, extreme_metadata)
            evidence["features_27"] = {"resource_mode": "extreme", "automatic_workers": True,
                "blocks": extreme_pack["blocks"], "pack_stage_overlap_observed": True,
                "fault_and_saved_mode_resume": "passed", "committed_part_identity": "unchanged",
                "large_file_crosses_at_least_six_blocks": True, "unicode_empty_paths": "passed",
                "extreme_and_balanced_restore_sha256": "passed", "basic_mtime": "passed",
                "extreme_restore_fault_resume": "passed", "basic_metadata_checks": metadata_checks,
                "nondefault_windows_attributes": "READONLY|HIDDEN|ARCHIVE" if os.name == "nt" else "not-tested",
                "existing_lzma2_low_budget_full_verify": "passed", "gui_load_acceptance": "separate-required"}
        assert file_hashes(fixture) == expected
        assert note.stat().st_mtime_ns == stamp
        evidence["ok"] = True
    except Exception as exc:
        evidence.update(ok=False, error=str(exc))
        raise
    finally:
        (root / "frozen-acceptance.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": evidence.get("ok"), "report": str(root / "frozen-acceptance.json")}, ensure_ascii=True))


if __name__ == "__main__":
    if sys.argv[1:] == ["--_spawn-bridge"]:
        raise SystemExit(_spawn_bridge())
    main()
