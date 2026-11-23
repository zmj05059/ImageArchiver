"""Small, non-destructive 1.4.1/1.4.2 comparison harness (not application code).

Default is a read-only plan. --execute creates a NEW run directory, copies only
the selected bounded sample, then runs explicit CLI scenarios sequentially.
No source writes, active SQLite readers, automatic cleanup, or implicit resume.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from contextlib import closing
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

from accept_frozen import _WindowsJob

MIB = 1024**2
GIB = 1024**3
REPOSITORY = Path(__file__).resolve().parents[1]
ATTR_MASK = 0x3127
ADAPTIVE_CASE = "new-512-store-adaptive-separated"
# Match the separately tested resource controller ceiling, not its initial
# four-worker target. Planning must cover future encoder AND decoder admission.
ADAPTIVE_MAXIMUM_WORKERS = 6
CASES = {
    "old-512-serial": ("old", 512, 1, 7, False),
    "new-512-serial": ("new", 512, 1, 7, False),
    "new-512-parallel2": ("new", 512, 2, 7, False),
    "new-1024-serial": ("new", 1024, 1, 7, False),
    "new-512-store": ("new", 512, 1, 0, False),
    "new-512-store-parallel2-separated": ("new", 512, 2, 0, False),
    "new-512-store-parallel3-separated": ("new", 512, 3, 0, False),
    "new-512-store-parallel4-separated": ("new", 512, 4, 0, False),
    "new-512-store-parallel6-separated": ("new", 512, 6, 0, False),
    ADAPTIVE_CASE: ("new", 512, 0, 0, False),
    "new-512-video-separate": ("new", 512, 1, 7, False),
    "old-legacy": ("old", 512, 1, 7, True),
    "new-legacy": ("new", 512, 1, 7, True),
}
CASE_MEDIA_POLICY = {"new-512-video-separate": "separate",
                     ADAPTIVE_CASE: "separate",
                     **{f"new-512-store-parallel{n}-separated": "separate" for n in (2, 3, 4, 6)}}
LIFECYCLE_CASES = frozenset({ADAPTIVE_CASE,
                           *(f"new-512-store-parallel{n}-separated" for n in (2, 3, 4, 6))})
CACHE_SAMPLE_INTERVAL_SECONDS = 5.0


def case_resource_mode(name):
    return "extreme" if name == ADAPTIVE_CASE else "balanced"


def case_worker_arguments(name, help_text):
    """Use identical resource arguments for pack, full verify and restore.

    Fixed cases retain the older frozen executable's CLI exactly. Adaptive
    acceptance must refuse an older runner rather than silently use balanced.
    """
    flavor, _, workers, _, legacy = CASES[name]
    if name == ADAPTIVE_CASE:
        if "--resource-mode" not in help_text or "--block-workers" not in help_text:
            raise RuntimeError("Adaptive experiment requires --resource-mode and --block-workers support")
        return ["--block-workers", "0", "--resource-mode", "extreme"]
    return ["--block-workers", str(workers)] if flavor == "new" and "--block-workers" in help_text and not legacy else []


def now():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest().upper()


def bounded_digest(path, size):
    before = meta(path)
    if before["bytes"] != size:
        raise RuntimeError(f"File size changed: {path}")
    value = hashlib.sha256()
    with path.open("rb") as handle:
        remaining = size
        while remaining:
            data = handle.read(min(MIB, remaining))
            if not data:
                raise RuntimeError(f"File shrank: {path}")
            value.update(data)
            remaining -= len(data)
        if handle.read(1):
            raise RuntimeError(f"File grew: {path}")
    if meta(path) != before:
        raise RuntimeError(f"File changed while hashing: {path}")
    return value.hexdigest().upper()


def meta(path):
    value = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(value.st_mode) or getattr(value, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Reparse points are not accepted: {path}")
    return {"bytes": value.st_size, "mtime_ns": value.st_mtime_ns,
            "creation_ns": getattr(value, "st_birthtime_ns", None),
            "attributes": getattr(value, "st_file_attributes", 0) & ATTR_MASK,
            "device": value.st_dev, "inode": value.st_ino}


def safe_absolute(value):
    path = Path(value).absolute()
    for ancestor in [*reversed(path.parents), path]:
        if ancestor.exists() or ancestor.is_symlink():
            meta(ancestor)
    return path.resolve()


def overlap(left, right):
    return left == right or left in right.parents or right in left.parents


def validate_new_roots(source, run_root, cache_root=None, binaries=()):
    roots = [run_root] + ([cache_root] if cache_root is not None else [])
    for root in roots:
        safe_absolute(root)  # Reject existing ancestor reparse points before resolving.
        if (root.exists() or root == Path(root.anchor) or not str(root).isascii()
                or overlap(source, root) or any(overlap(root, binary.parent) for binary in binaries)):
            raise ValueError("Test roots must be new, ASCII, non-root, and outside source/executable directories")
    if len(roots) == 2 and overlap(*roots):
        raise ValueError("Independent cache root and run root must not overlap")


def existing_parent(path):
    while not path.exists():
        path = path.parent
    return path


def volume_key(path):
    parent = existing_parent(path)
    if os.name != "nt":
        return str(parent.stat().st_dev)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    mount, identity = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(1024)
    if (not kernel.GetVolumePathNameW(str(parent), mount, len(mount))
            or not kernel.GetVolumeNameForVolumeMountPointW(mount.value, identity, len(identity))):
        raise ctypes.WinError(ctypes.get_last_error())
    return identity.value.casefold()


def case_space_spec(case_id, records, workers, chunk_mib=512, *, maximum_workers=None):
    """Pre-copy policy matching block storage; later frozen --plan may only raise it.

    An extra GiB per case on EACH volume covers control files/logs. This is a
    policy allowance, not a filesystem quota or a promise about backend peaks.
    """
    budget_workers = workers if maximum_workers is None else maximum_workers
    if (type(budget_workers) is not int or budget_workers < 1
            or type(workers) is not int or not 0 <= workers <= budget_workers):
        raise ValueError("Space policy requires an explicit positive maximum worker allowance")
    size = sum(row["bytes"] for row in records)
    directories = {"."}
    for row in records:
        directories.update(p.as_posix() for p in Path(row["relative"]).parents)
    entries = len(records) + len(directories)
    chunk = chunk_mib * MIB
    blocks = max(1, (size + chunk - 1) // chunk) + entries // 32768
    tar = size + (entries + blocks) * 1024 + blocks * 10240
    scratch = 8 * (min(chunk, max(MIB, size)) + 32 * MIB) + 2 * GIB
    return {"case_id": case_id, "source_bytes": size, "source_files": len(records),
            "delivery_bytes": int(tar * 1.03) + blocks * 32 * MIB + GIB,
            "encode_scratch_bytes": scratch * budget_workers,
            "decode_scratch_bytes": scratch * budget_workers,
            "requested_decode_workers": workers, "maximum_decode_workers": budget_workers}


def lifecycle_budget(specs, run_root, cache_root, *, sample_bytes=0, states=None,
                     key_for=volume_key, free_for=None):
    """All FUTURE retained output plus max sequential scratch, summed by actual volume.

    Already-existing successful outputs are reflected in fresh free space and
    are never credited as reclaimable. A failed suite cannot continue/resume.
    Decoder admission has its own worst requested concurrency, independent of
    resource-reduced encoder concurrency. No active SQLite is read here.
    """
    states = states or {}
    free_for = free_for or (lambda path: shutil.disk_usage(existing_parent(path)).free)
    paths = {"run": run_root, "cache": cache_root}
    keys = {name: key_for(path) for name, path in paths.items()}
    rows = {}
    for name, path in paths.items():
        row = rows.setdefault(keys[name], {"paths": [], "future_retained_bytes": 0,
                                          "scratch_bytes": 0, "reserve_bytes": 2 * GIB})
        row["paths"].append(str(path))
    rows[keys["run"]]["future_retained_bytes"] += sample_bytes
    for spec in specs:
        state = states.get(spec["case_id"], {})
        if state.get("status") in {"failed", "unsupported"}:
            raise RuntimeError("Failed/unsupported evidence cannot be credited or resumed")
        if state.get("status") == "passed":
            continue
        packed = state.get("pack_validated", False)
        restored = state.get("restore_validated", False)
        permanent = (0 if packed else spec["delivery_bytes"]) + (0 if restored else spec["source_bytes"])
        rows[keys["run"]]["future_retained_bytes"] += permanent + GIB
        rows[keys["cache"]]["future_retained_bytes"] += GIB
        scratch = max(0 if packed else spec["encode_scratch_bytes"],
                      0 if restored else spec["decode_scratch_bytes"])
        rows[keys["cache"]]["scratch_bytes"] = max(rows[keys["cache"]]["scratch_bytes"], scratch)
    for key, row in rows.items():
        row["required_bytes"] = row["future_retained_bytes"] + row["scratch_bytes"] + row["reserve_bytes"]
        row["free_bytes"] = min(free_for(path) for name, path in paths.items() if keys[name] == key)
        row["passed"] = row["free_bytes"] >= row["required_bytes"]
    return {"passed": all(row["passed"] for row in rows.values()), "volumes": rows,
            "space_is_reserved": False,
            "note": "Sequential cases; all outputs/restores retained; 1 GiB per pending case for run evidence and cache logs, 2 GiB reserve per actual volume. Estimates are not hard peaks/quotas."}


def validate_step_result(name, result, *, archive, restored_root, source_bytes, source_files,
                         minimum_blocks=1):
    if not isinstance(result, dict):
        raise RuntimeError("CLI result must be an object")
    descriptor = archive / "archive.json"
    if name in {"pack", "verify_full"}:
        if safe_absolute(result.get("archive", "")) != descriptor.resolve():
            raise RuntimeError("Archive descriptor path differs from the requested output")
    if name == "pack":
        if (result.get("full_verify") is not True or type(result.get("blocks")) is not int
                or result["blocks"] < minimum_blocks):
            raise RuntimeError("Pack did not report fully verified sufficient blocks")
        if not descriptor.is_file() or digest(descriptor) != str(result.get("sha256", "")).upper():
            raise RuntimeError("Published descriptor identity differs")
        summary = result.get("source_summary", {})
        if summary.get("files") != source_files or summary.get("bytes") != source_bytes:
            raise RuntimeError("Packed source summary differs from the selected sample")
    elif name == "verify_full":
        manifest = result.get("manifest", {})
        if (result.get("quick_test") != "passed" or result.get("full_test") != "passed"
                or manifest.get("files") != source_files or manifest.get("bytes") != source_bytes):
            raise RuntimeError("Full verification result does not establish sample integrity")
    elif name == "restore":
        if result.get("metadata_warnings") != []:
            raise RuntimeError("Restore metadata warnings are missing or nonempty")
        if safe_absolute(result.get("restored_root", "")) != restored_root.resolve() or not restored_root.is_dir():
            raise RuntimeError("Unexpected or absent restored root")
        integrity = result.get("integrity", {})
        if (integrity.get("files_checked") != source_files
                or any(integrity.get(key) != 0 for key in ("extra", "missing", "hash_mismatches"))):
            raise RuntimeError("Restore did not report complete successful file integrity")
    else:
        raise ValueError("Unknown validation stage")


def validate_experiment_evidence(evidence, *, workers, cpu_threads, memory_mib, minimum_blocks,
                                 resource_mode="balanced"):
    if resource_mode not in {"balanced", "extreme"}:
        raise ValueError("Unknown controlled resource mode")
    expected = {"archive_mode": "blocks", "block_workers": workers,
        "chunk_size_bytes": 512*MIB, "compression_level": 0, "dictionary_mb": 0,
        "cpu_threads": cpu_threads, "memory_budget_mb": memory_mib,
        "media_policy": "separate", "metadata_policy": "basic", "ntfs_metadata": "none",
        "full_verify": True, "precomp_intense": False, "similarity_order": False, "srep_accelerator": 2}
    options = evidence.get("recorded_options", {})
    blocks = evidence.get("blocks", [])
    if (evidence.get("status") != "recorded" or len(blocks) < minimum_blocks
            or type(options.get("block_workers")) is not int
            # 1.4.2 b predates this option; absence has the balanced semantics.
            or options.get("resource_mode", "balanced") != resource_mode
            or any(options.get(key) != value for key, value in expected.items())
            or any(row.get("container_method") != "Copy"
                   or row.get("recipe") != "tar-precomp-srep-7z" or row.get("fallback_reason")
                   or (row.get("effective_parameters") or {}).get("dictionary_mb") != 0 for row in blocks)):
        raise RuntimeError("Published evidence differs from the controlled Copy/basic/separate experiment")


def merge_frozen_plan(spec, result):
    """A frozen plan may tighten the initial forecast, never reduce decode allowance."""
    if (result.get("can_start") is not True or result.get("source_bytes") != spec["source_bytes"]
            or result.get("chunk_bytes") != 512*MIB):
        raise RuntimeError("Frozen space plan cannot start or differs from the sample")
    for field in ("delivery_budget_bytes", "scratch_peak_policy_bytes", "aggregate_scratch_policy_bytes"):
        if type(result.get(field)) is not int or result[field] < 0:
            raise RuntimeError("Frozen space plan has invalid byte budgets")
    spec["delivery_bytes"] = max(spec["delivery_bytes"], result["delivery_budget_bytes"])
    spec["encode_scratch_bytes"] = max(spec["encode_scratch_bytes"], result["scratch_peak_policy_bytes"],
                                        result["aggregate_scratch_policy_bytes"])


def select_sample(source, target, video_limit, video_count):
    images, videos, skipped = [], [], []
    for base, dirs, files in os.walk(source, followlinks=False,
                                     onerror=lambda error: (_ for _ in ()).throw(error)):
        for name in dirs:
            meta(Path(base) / name)
        for name in files:
            path = Path(base) / name
            suffix = path.suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".mp4", ".mov", ".mkv"}:
                continue
            record = {"relative": path.relative_to(source).as_posix(), **meta(path)}
            if record["bytes"] <= 0:
                continue
            (videos if suffix in {".mp4", ".mov", ".mkv"} else images).append(record)
    images.sort(key=lambda x: (x["relative"].casefold(), x["relative"]))
    videos.sort(key=lambda x: (x["relative"].casefold(), x["relative"]))
    selected, total = [], 0
    # Preserve whole files, allowing at most 64 MiB overshoot, never arbitrary
    # multi-gigabyte files masquerading as an image through its extension.
    for record in images:
        if record["bytes"] > 64*MIB:
            skipped.append({"path": record["relative"], "reason": "image exceeds 64 MiB selection cap"})
            continue
        selected.append(record)
        total += record["bytes"]
        if total >= target:
            break
    selected_videos, used = [], 0
    for record in videos:
        if len(selected_videos) >= video_count:
            break
        if used + record["bytes"] <= video_limit:
            selected_videos.append(record)
            used += record["bytes"]
    return {"images": selected, "videos": selected_videos}, skipped


def copy_metadata(source, target, before):
    # copy2/copystat alone does not preserve Windows creation time.
    shutil.copystat(source, target, follow_symlinks=False)
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                  ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    handle = kernel.CreateFileW(str(target), 0x100, 7, None, 3, 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    def filetime(ns):
        ticks = ns // 100 + 116444736000000000
        return wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
    creation, write = filetime(before["creation_ns"]), filetime(before["mtime_ns"])
    try:
        if not kernel.SetFileTime(handle, ctypes.byref(creation), None, ctypes.byref(write)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)
    if not kernel.SetFileAttributesW(str(target), before["attributes"] or 0x80):
        raise ctypes.WinError(ctypes.get_last_error())


def prepare_sample(source, root, selection):
    copied = {}
    for group, records in selection.items():
        if not records:
            continue
        destination = root / "samples" / group
        destination.mkdir(parents=True, exist_ok=False)
        copied[group] = []
        for record in records:
            original, target = source / record["relative"], destination / record["relative"]
            before = meta(original)
            if before != {key: record[key] for key in before}:
                raise RuntimeError(f"Source changed after plan: {original}")
            target.parent.mkdir(parents=True, exist_ok=True)
            sha = hashlib.sha256()
            # Exclusive destination open; never use hardlinks or rename sources.
            with original.open("rb") as src, target.open("xb") as dst:
                remaining = before["bytes"]
                while remaining:
                    data = src.read(min(MIB, remaining))
                    if not data:
                        raise RuntimeError(f"Source shrank: {original}")
                    dst.write(data)
                    sha.update(data)
                    remaining -= len(data)
                if src.read(1):
                    raise RuntimeError(f"Source grew: {original}")
                dst.flush()
                os.fsync(dst.fileno())
            if meta(original) != before:
                raise RuntimeError(f"Source changed during copy: {original}")
            if digest(target) != sha.hexdigest().upper():
                raise RuntimeError(f"Sample readback mismatch: {target}")
            copy_metadata(original, target, before)
            snapshot = meta(target)
            if any(snapshot[key] != before[key] for key in ["bytes", "mtime_ns", "creation_ns", "attributes"]):
                raise RuntimeError(f"Sample basic metadata mismatch: {target}")
            copied[group].append({**record, "sha256": sha.hexdigest().upper(), "sample_metadata": snapshot})
    return copied


def runner(args, flavor):
    env = os.environ.copy()
    for name in list(env):
        if name.startswith("IMAGE_ARCHIVER_") or name in {"PYTHONHOME", "PYTHONPATH"}:
            env.pop(name, None)
    if flavor == "new" and args.new_python:
        prefix = [str(args.new_python), str(args.repository / "image_archiver_cli.py")]
        env["PYTHONPATH"] = str(args.repository / "src")
    else:
        prefix = [str(args.old_exe if flavor == "old" else args.new_exe)]
        env["PATH"] = str(Path(env.get("SystemRoot", "C:\\Windows")) / "System32")
        env["PYTHONHOME"] = str(args.run_root / "absent-python-home")
        env["PYTHONPATH"] = str(args.run_root / "absent-python-path")
    return prefix, env


def run_step(prefix, env, argv, directory, name, state, save_state, resources=False,
             timeout_seconds=48*3600):
    if not 0 < timeout_seconds <= 7*24*3600:
        raise ValueError("Step timeout must be positive and at most seven days")
    stdout, stderr = directory / (name + ".stdout.log"), directory / (name + ".stderr.log")
    record = {"command": [*prefix, *argv], "started": now(), "status": "running",
              "stdout": str(stdout), "stderr": str(stderr)}
    state[name] = record
    save_state()
    start = time.perf_counter()
    with stdout.open("xb") as out, stderr.open("xb") as err:
        # The bridge cannot spawn the target until it is assigned to this unique
        # kill-on-close job. A crashed harness therefore cannot leave old encoders
        # running unnoticed while a later test starts a second copy.
        owner = _WindowsJob() if os.name == "nt" else None
        process = None
        try:
            bridge_env = os.environ.copy()
            bridge_env.pop("PYTHONHOME", None)
            bridge_env.pop("PYTHONPATH", None)
            process = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("accept_frozen.py")), "--_spawn-bridge"],
                stdout=out, stderr=err, stdin=subprocess.PIPE, env=bridge_env, cwd=directory,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
            if owner:
                owner.assign(process)
            payload = {"command": record["command"], "cwd": str(directory), "env": env,
                       "input": base64.b64encode(b"").decode("ascii")}
            process.stdin.write((json.dumps(payload, ensure_ascii=True) + "\n").encode())
            process.stdin.close()
            record["pid"] = process.pid
            record["process_tree_owner"] = "unique Windows kill-on-close Job Object" if owner else "isolated process group"
            save_state()
            cache_roots = [Path(argv[argv.index("--work-dir") + 1])] if "--work-dir" in argv else []
            _observe_process(process, record, resources, save_state, start, cache_roots,
                             timeout_seconds=timeout_seconds)
        except BaseException as exc:
            record.update(status="failed", error=repr(exc), finished=now(),
                          elapsed_seconds=time.perf_counter()-start)
            save_state()
            raise
        finally:
            if owner:
                owner.close()
            elif process is not None:
                import signal
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=15)
                record["exit_code"] = process.returncode
                record["owned_process_cleanup_finished"] = now()
                if process.stdin:
                    process.stdin.close()
                save_state()
    record.update(finished=now(), elapsed_seconds=time.perf_counter()-start,
                  exit_code=process.returncode, status="passed" if process.returncode == 0 else "failed")
    save_state()
    if process.returncode:
        raise RuntimeError(f"{name} failed ({process.returncode}); logs/checkpoints preserved in {directory}")
    try:
        record["result"] = json.loads(stdout.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as exc:
        record.update(status="failed", error=repr(exc))
        save_state()
        raise
    save_state()
    return record["result"]


def cache_snapshot(roots, *, max_entries=2048, time_budget_seconds=0.025):
    """Bounded metadata-only scan. No file content, reparse traversal or SQLite reads.

    The time limit is cooperative (a single filesystem call can take longer).
    Incomplete samples never contribute to the complete-sample maximum.
    """
    started = time.perf_counter()
    total, entries, errors, skipped = 0, 0, 0, 0
    pending = list(roots)
    complete = True
    while pending:
        if entries >= max_entries or time.perf_counter() - started >= time_budget_seconds:
            complete = False
            break
        directory = pending.pop()
        try:
            info = directory.stat(follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                skipped += 1
                complete = False
                continue
            with os.scandir(directory) as children:
                for child in children:
                    if entries >= max_entries or time.perf_counter() - started >= time_budget_seconds:
                        complete = False
                        break
                    entries += 1
                    try:
                        value = child.stat(follow_symlinks=False)
                        if stat.S_ISLNK(value.st_mode) or getattr(value, "st_file_attributes", 0) & 0x400:
                            skipped += 1
                            complete = False
                        elif stat.S_ISDIR(value.st_mode):
                            pending.append(Path(child.path))
                        elif stat.S_ISREG(value.st_mode):
                            total += value.st_size
                    except OSError:
                        errors += 1
                        complete = False
        except FileNotFoundError:
            # Work directories can be created/retired during the sample; this is
            # deliberately not represented as a complete zero-byte measurement.
            errors += 1
            complete = False
        except OSError:
            errors += 1
            complete = False
    return {"logical_bytes": total, "entries_examined": entries, "complete": complete,
            "errors": errors, "reparse_points_skipped": skipped,
            "sampling_seconds": time.perf_counter() - started}


def _observe_process(process, record, resources, save_state, start, cache_roots=(),
                     timeout_seconds=48*3600):
    """Only diagnostics; never inspect an active application SQLite database."""
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil:
        try:
            record["process_create_time"] = psutil.Process(process.pid).create_time()
        except psutil.Error:
            record["process_create_time"] = None  # Very short step already exited.
    record["resource_sampling"] = "process-tree RSS snapshots and whole-system CPU interval samples; not hard peaks or application-only CPU" if resources and psutil else "off"
    if resources and psutil:
        psutil.cpu_percent(interval=None)  # Prime: the first value has no interval.
        record["psutil_version"] = psutil.__version__
        record["system_cpu_samples"] = 0
        record["system_cpu_percent_sum"] = 0.0
    previous_cpu_sample = time.perf_counter()
    if resources:
        record["cache_sampling"] = {"roots": [str(path) for path in cache_roots],
            "interval_seconds": CACHE_SAMPLE_INTERVAL_SECONDS, "maximum_entries_per_sample": 2048,
            "cooperative_time_budget_seconds": 0.025,
            "note": "Sampled logical file sizes, not allocated disk space, not an atomic snapshot or hard peak; incomplete scans excluded from complete maximum",
            "samples": 0, "complete_samples": 0, "sampled_complete_bytes_max": None,
            "sampled_partial_bytes_max": None, "sampling_seconds_total": 0.0}
    next_cache_sample = start
    while process.poll() is None:
        if time.perf_counter() - start >= timeout_seconds:
            raise TimeoutError("Benchmark step deadline exceeded; owned processes stopped, evidence retained")
        if resources and psutil:
            try:
                parent = psutil.Process(process.pid)
                tree = [parent, *parent.children(recursive=True)]
                rss = sum(p.memory_info().rss for p in tree if p.is_running())
                record["sampled_process_tree_rss_max"] = max(rss, record.get("sampled_process_tree_rss_max", 0))
                record["system_available_memory_latest"] = psutil.virtual_memory().available
                record["sampled_system_available_memory_min"] = min(
                    record["system_available_memory_latest"],
                    record.get("sampled_system_available_memory_min", record["system_available_memory_latest"]))
                # No blocking sampling delay; all cases retain the same cadence.
                if time.perf_counter() - previous_cpu_sample >= 0.5:
                    cpu = psutil.cpu_percent(interval=None)
                    record["system_cpu_samples"] += 1
                    record["system_cpu_percent_sum"] += cpu
                    record["system_cpu_percent_latest"] = cpu
                    record["system_cpu_percent_sample_mean"] = record["system_cpu_percent_sum"] / record["system_cpu_samples"]
                    previous_cpu_sample = time.perf_counter()
                names = Counter(p.name().lower() for p in tree if p.is_running())
                observed = record.setdefault("sampled_process_name_count_max", {})
                for name, count in names.items():
                    observed[name] = max(count, observed.get(name, 0))
            except (psutil.Error, OSError):
                record["sampling_errors"] = record.get("sampling_errors", 0) + 1
        if resources and time.perf_counter() >= next_cache_sample:
            sample = cache_snapshot(cache_roots)
            cache = record["cache_sampling"]
            cache["latest"] = sample
            cache["samples"] += 1
            cache["complete_samples"] += int(sample["complete"])
            cache["sampling_seconds_total"] += sample["sampling_seconds"]
            field = "sampled_complete_bytes_max" if sample["complete"] else "sampled_partial_bytes_max"
            cache[field] = max(sample["logical_bytes"], cache[field] or 0)
            next_cache_sample = time.perf_counter() + CACHE_SAMPLE_INTERVAL_SECONDS
        record["elapsed_seconds"] = time.perf_counter() - start
        save_state()
        time.sleep(1)


def tree_bytes(root):
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.is_dir() else root.stat().st_size


def stage_concurrency(stages):
    """Completed stage timestamp overlap is evidence, not requested worker count."""
    endpoints = []
    for stage in stages:
        match = re.match(r"block0*([0-9]+)_", stage["name"])
        started, finished = stage["started_ns"], stage["finished_ns"]
        if match and started is not None and finished is not None and finished > started:
            block = int(match.group(1))
            endpoints.extend([(started, 1, block), (finished, -1, block)])
    active = Counter()
    maximum, examples = 0, []
    # End events precede starts at the same timestamp: touching is not overlap.
    for at, change, block in sorted(endpoints):
        active[block] += change
        if active[block] <= 0:
            del active[block]
        maximum = max(maximum, len(active))
        if len(active) > 1 and change > 0 and len(examples) < 8:
            examples.append({"at_ns": at, "block_ids": sorted(active)})
    return {"pack_stage_overlap_observed": maximum > 1,
            "maximum_distinct_blocks_with_overlapping_completed_stages": maximum,
            "overlap_examples": examples,
            "scope": "Pack completed stage intervals, including its reverse verification; not proof of decoder concurrency in later verify/restore or CPU saturation"}


def published_bundle_evidence(archive, pack_step):
    """Read only a completed, published bundle AFTER the pack process has exited."""
    if pack_step.get("status") != "passed" or pack_step.get("exit_code") != 0:
        raise RuntimeError("Refusing to read archive evidence before successful pack process completion")
    root = Path(archive)
    if not root.is_dir():
        return {"status": "not-applicable", "reason": "Monolithic archive has no separately published block manifest; actual commands retained in step logs"}
    if ".partial-" in root.name or not (root / "archive.json").is_file():
        raise RuntimeError("Refusing to inspect an unpublished block staging directory")
    descriptor = json.loads((root / "archive.json").read_text(encoding="utf-8"))
    path = root / "manifest.sqlite"
    expected = descriptor["manifest"]
    before = meta(path)
    manifest_sha = digest(path)
    if before["bytes"] != expected["bytes"] or manifest_sha != expected["sha256"].upper():
        raise RuntimeError("Published manifest hash differs from descriptor")
    # SQLite's connection context manager does not close it; closing is required
    # here so the very next verify/restore never encounters an open reader.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        info = dict(db.execute("SELECT key,value FROM archive_info"))
        if info.get("archive_status") != "verified" or info.get("archive_id") != descriptor["archive_id"]:
            raise RuntimeError("Manifest is not the verified published archive")
        blocks = []
        for row in db.execute("SELECT id,raw_bytes,status,record_json FROM blocks ORDER BY id"):
            record = json.loads(row["record_json"])
            blocks.append({"id": row["id"], "raw_bytes": row["raw_bytes"], "status": row["status"],
                "recipe": record.get("recipe"), "effective_parameters": record.get("effective_parameters"),
                "container_method": record.get("container_method"),
                "media_routing": record.get("media_routing"), "fallback_reason": record.get("fallback_reason"),
                "verified": record.get("verified"),
                "stage_artifact_bytes": {key: record[key]["bytes"] for key in ("tar", "pcf", "srep", "archive") if key in record}})
        stages = [dict(row) for row in db.execute("SELECT name,started_ns,finished_ns,elapsed_ms,command_json FROM stages WHERE status='completed' ORDER BY started_ns,name")]
    if meta(path) != before or digest(path) != manifest_sha:
        raise RuntimeError("Published manifest changed during evidence reading")
    if len(blocks) != descriptor["blocks"] or any(row["status"] != "verified" or not row["verified"] for row in blocks):
        raise RuntimeError("Published block evidence is incomplete")
    options = json.loads(info.get("options_json", "{}"))
    return {"status": "recorded", "manifest_sha256": manifest_sha, "manifest_reader_closed": True,
            "archive_format": descriptor.get("format"), "archive_format_version": descriptor.get("version"),
            "recorded_options": options, "blocks": blocks, "completed_stages": stages,
            "actual_dictionary_mib_values": sorted({row["effective_parameters"]["dictionary_mb"] for row in blocks
                if row["effective_parameters"] is not None and "dictionary_mb" in row["effective_parameters"]}),
            "parameter_caveat": "Requests are not effective values. Compare per-block parameters and actual container method; parallel budgets can reduce the dictionary.",
            "concurrency_evidence": stage_concurrency(stages)}


def compare(source, sample, restored, records):
    expected = {r["relative"]: r for r in records}
    found = {p.relative_to(restored).as_posix() for p in restored.rglob("*") if p.is_file()}
    if found != set(expected):
        raise RuntimeError("Restored paths differ from selected sample")
    checked = []
    for name, record in expected.items():
        paths = [source / name, sample / name, restored / name]
        before = meta(paths[0])
        if any(before[key] != record[key] for key in before):
            raise RuntimeError(f"Original source metadata changed after selection: {paths[0]}")
        values = [bounded_digest(path, record["bytes"]) for path in paths]
        passed = all(value == record["sha256"] for value in values)
        restored_meta = meta(paths[2])
        metadata_match = all(restored_meta[key] == record["sample_metadata"][key]
                             for key in ["bytes", "mtime_ns", "creation_ns", "attributes"])
        checked.append({"path": name, "sha256": values, "passed": passed, "basic_metadata_passed": metadata_match})
        if not passed or not metadata_match:
            raise RuntimeError(f"Independent comparison failed: {name}")
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=safe_absolute, required=True)
    parser.add_argument("--run-root", type=safe_absolute, required=True, help="New ASCII-only test directory; never reused")
    parser.add_argument("--old-exe", type=safe_absolute, help="Required only when an old case is selected")
    new = parser.add_mutually_exclusive_group(required=True)
    new.add_argument("--new-exe", type=safe_absolute)
    new.add_argument("--new-python", type=safe_absolute, help="Developer Python for SOURCE experiment; not a portable release test")
    parser.add_argument("--repository", type=safe_absolute, default=REPOSITORY)
    parser.add_argument("--sample-mb", type=int, default=256,
                        help="Whole-image target MiB: 1..8192; a single pinned frozen adaptive lifecycle case permits 1..16384")
    parser.add_argument("--video-max-mb", type=int, default=128, help="Total whole-video copy cap")
    parser.add_argument("--video-count", type=int, default=2)
    parser.add_argument("--datasets", default="images", help="images,videos; each is tested separately")
    parser.add_argument("--cases", default="old-512-serial,new-512-serial,new-512-parallel2,new-1024-serial,new-512-store,new-legacy")
    parser.add_argument("--cpu-threads", type=int, default=7)
    parser.add_argument("--memory-budget-mb", type=int, default=8192)
    parser.add_argument("--dictionary-mb", type=int, default=128)
    parser.add_argument("--cache-root", type=safe_absolute, help="Unique separate ASCII cache root; requires --lifecycle-budget")
    parser.add_argument("--lifecycle-budget", action="store_true", help="Volume-aware all-retained plan for controlled new Copy/separate image cases only")
    parser.add_argument("--expected-new-sha256", type=str.upper, help="Mandatory pinned frozen EXE hash for lifecycle experiment")
    parser.add_argument("--minimum-blocks", type=int, default=1, help="Lifecycle experiment: reject insufficient sample and published block count")
    parser.add_argument("--step-timeout", type=float, default=48*3600, help="Each child command deadline in seconds, at most seven days")
    parser.add_argument("--resources", action="store_true", help="Optional RSS snapshots and bounded cache-size sampling every 5 seconds; no active SQLite reads")
    parser.add_argument("--execute", action="store_true", help="Explicitly copy bounded sample and run tests; omitted means plan only")
    args = parser.parse_args()
    cases, datasets = args.cases.split(","), args.datasets.split(",")
    if (any(c not in CASES for c in cases) or len(set(cases)) != len(cases)
            or any(d not in {"images", "videos"} for d in datasets) or len(set(datasets)) != len(datasets)):
        parser.error("Unknown or duplicate case/dataset")
    sample_cap_mib = 16384 if (args.new_exe and args.lifecycle_budget and cases == [ADAPTIVE_CASE]) else 8192
    if not 1 <= args.sample_mb <= sample_cap_mib or not 0 <= args.video_max_mb <= 1024 or not 0 <= args.video_count <= 10:
        parser.error(f"Sample caps: images 1..{sample_cap_mib} MiB; videos 0..1024 MiB and 0..10 files")
    if not 1 <= args.minimum_blocks <= 1024 or not 0 < args.step_timeout <= 7*24*3600:
        parser.error("Invalid minimum block count or command deadline")
    if args.expected_new_sha256 and not re.fullmatch(r"[0-9A-F]{64}", args.expected_new_sha256):
        parser.error("Expected EXE SHA-256 must have 64 hexadecimal characters")
    if bool(args.cache_root) != args.lifecycle_budget:
        parser.error("Independent cache root and lifecycle budgeting must be explicitly enabled together")
    if args.lifecycle_budget and (not args.new_exe or not args.expected_new_sha256
            or not set(cases) <= LIFECYCLE_CASES or datasets != ["images"]):
        parser.error("Lifecycle experiment requires pinned frozen EXE, images only, and explicit Copy/separate fixed or adaptive cases")
    if ADAPTIVE_CASE in cases and not args.lifecycle_budget:
        parser.error("Adaptive experiment requires the controlled lifecycle budget with its maximum worker allowance")
    if args.minimum_blocks != 1 and not args.lifecycle_budget:
        parser.error("Minimum published block acceptance requires the controlled lifecycle experiment")
    if args.lifecycle_budget and (args.cpu_threads < 1 or args.memory_budget_mb < 256 or args.dictionary_mb < 1):
        parser.error("Controlled experiment requires explicit positive CPU/dictionary and at least 256 MiB memory")
    if any(CASES[name][0] == "old" for name in cases) and args.old_exe is None:
        parser.error("--old-exe is required for old cases")
    if not args.source.is_dir():
        parser.error("Source directory does not exist")
    binaries = [binary for binary in [args.old_exe, args.new_exe or args.new_python] if binary]
    for binary in binaries:
        if not binary.is_file():
            parser.error(f"Executable does not exist: {binary}")
    try:
        validate_new_roots(args.source, args.run_root, args.cache_root, binaries)
    except ValueError as exc:
        parser.error(str(exc))
    new_sha = digest(args.new_exe or args.new_python)
    if args.expected_new_sha256 and (not args.new_exe or new_sha != args.expected_new_sha256):
        parser.error("Pinned frozen EXE hash differs; no samples copied or products launched")
    selection, skipped = select_sample(args.source, args.sample_mb*MIB, args.video_max_mb*MIB, args.video_count)
    selection = {group: records for group, records in selection.items() if group in datasets}
    sample_bytes = sum(record["bytes"] for records in selection.values() for record in records)
    # Retain every case, its restore and any intermediates. Not a disk reservation.
    required = sample_bytes * (2 + 12*len(cases)) + 2*1024**3
    free = shutil.disk_usage(existing_parent(args.run_root)).free
    specs = [case_space_spec(f"{group}-{name}", records, CASES[name][2],
                            maximum_workers=ADAPTIVE_MAXIMUM_WORKERS if name == ADAPTIVE_CASE else None)
             for group, records in selection.items() for name in cases] if args.lifecycle_budget else []
    if args.minimum_blocks > 1:
        for records in selection.values():
            size = sum(record["bytes"] for record in records)
            if any(CASES[name][4] or size <= (args.minimum_blocks-1)*CASES[name][1]*MIB for name in cases):
                parser.error("Sample is too small for the required block count (or contains a legacy case)")
    budget = lifecycle_budget(specs, args.run_root, args.cache_root, sample_bytes=sample_bytes) if specs else None
    plan = {"created": now(), "source": str(args.source), "run_root": str(args.run_root),
            "mode": "execute" if args.execute else "read-only-plan", "cases": cases,
            "sample_target_mib": args.sample_mb, "sample_target_cap_mib": sample_cap_mib,
            "selected": selection, "selection_skips": skipped, "sample_bytes": sample_bytes,
            "source_content_read_budget_bytes": sample_bytes * (1 + len(cases)),
            "read_budget_note": "One source copy plus one bounded source rehash per executed case; up to one extra byte per file/read to detect growth",
            "estimated_retained_space_bytes": None if budget else required, "free_bytes": free,
            "lifecycle_budget": budget, "case_space_policies": specs, "cache_root": str(args.cache_root) if args.cache_root else None,
            "expected_new_sha256": args.expected_new_sha256, "minimum_blocks": args.minimum_blocks,
            "space_is_reserved": False, "source_access_time_may_change_on_read": True,
            "metadata_contract": "file contents + creation/mtime/supported attributes; no ADS/DACL/empty-directory sample coverage",
            "new_runner_kind": "source" if args.new_python else "frozen",
            "concurrency_caveat": "256 MiB cannot establish multi-block speedup; use --sample-mb 1152 for >=3 blocks if source sufficient"}
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if not args.execute:
        return 0
    if not sample_bytes or (not budget["passed"] if budget else free < required):
        parser.error("Empty selection or insufficient conservative retained-space budget; nothing copied")
    args.run_root.mkdir(parents=True, exist_ok=False)
    state = {"status": "preparing", "plan": plan, "cases": {}, "harness_sha256": digest(Path(__file__)),
             "driver_pid": os.getpid(), "driver_started": now(),
             "expected_runner_hashes": {"old": digest(args.old_exe) if args.old_exe else None, "new": new_sha}}
    try:
        import psutil
        state["driver_process_create_time"] = psutil.Process().create_time()
    except ImportError:
        state["driver_process_create_time"] = None
    state_path = args.run_root / "benchmark.json"
    persist = lambda: save(state_path, state)
    persist()
    try:
        if args.cache_root:
            args.cache_root.mkdir(parents=True, exist_ok=False)
        def preflight(stage, *, sample_pending=False):
            if not specs:
                return
            safe_absolute(args.run_root)
            safe_absolute(args.cache_root)
            result = lifecycle_budget(specs, args.run_root, args.cache_root,
                sample_bytes=sample_bytes if sample_pending else 0, states=state["cases"])
            state.setdefault("lifecycle_preflights", []).append({"at": now(), "stage": stage, **result})
            persist()
            if not result["passed"]:
                raise RuntimeError("Fresh all-retained lifecycle space budget failed; no cleanup or next command")
        preflight("copy", sample_pending=True)
        copied = prepare_sample(args.source, args.run_root, selection)
        save(args.run_root / "sample-manifest.json", copied)
        state["status"] = "running"
        for group, records in copied.items():
            total = sum(record["bytes"] for record in records)
            for name in cases:
                flavor, chunk, workers, level, legacy = CASES[name]
                media_policy = CASE_MEDIA_POLICY.get(name, "mixed")
                resource_mode = case_resource_mode(name)
                case_id = f"{group}-{name}"
                directory = args.run_root / "cases" / case_id
                directory.mkdir(parents=True, exist_ok=False)
                cache_directory = args.cache_root / case_id if args.cache_root else directory
                prefix, env = runner(args, flavor)
                if digest(Path(prefix[0])) != state["expected_runner_hashes"][flavor]:
                    raise RuntimeError("Runner changed during comparison; refusing a mixed-build benchmark")
                help_result = subprocess.run([*prefix, "pack", "--help"], env=env, cwd=directory,
                                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                                             timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                entry = {"status": "running", "runner": prefix, "runner_sha256": digest(Path(prefix[0])),
                         "source_bytes": total, "requested_chunk_mib": None if legacy else chunk,
                         "requested_workers": workers, "requested_level": level, "steps": {},
                         "requested_cpu_threads": args.cpu_threads, "requested_memory_budget_mib": args.memory_budget_mb,
                          "requested_dictionary_mib": args.dictionary_mb, "requested_media_policy": media_policy,
                          "requested_resource_mode": resource_mode,
                          "maximum_budgeted_workers": ADAPTIVE_MAXIMUM_WORKERS if name == ADAPTIVE_CASE else workers,
                         "insufficient_sample_for_multiple_blocks": not legacy and total <= chunk*MIB,
                         "new_source_is_not_frozen_acceptance": flavor == "new" and bool(args.new_python)}
                state["cases"][case_id] = entry
                state["active_case_id"] = case_id
                persist()
                if help_result.returncode:
                    raise RuntimeError(f"Cannot inspect supported arguments: {case_id}")
                levels = re.search(r"--compression-level\s+\{([^}]+)\}", help_result.stdout)
                if ((workers > 1 and "--block-workers" not in help_result.stdout)
                        or (name == ADAPTIVE_CASE and ("--resource-mode" not in help_result.stdout
                                                     or "--block-workers" not in help_result.stdout))
                        or (level == 0 and (not levels or "0" not in levels[1].split(",")))
                        or (media_policy != "mixed" and "--media-policy" not in help_result.stdout)):
                    entry.update(status="unsupported", reason="Required worker/level option not supported; no substitution and no pack run")
                    persist()
                    if args.lifecycle_budget:
                        raise RuntimeError("Controlled experiment has an unsupported case; stopped without substitution")
                    continue
                worker_args = case_worker_arguments(name, help_result.stdout)
                sample = args.run_root / "samples" / group
                archive = directory / ("archive.7z" if legacy else "archive.iar")
                restored_root = directory / "restored" / group
                def checked_step(argv, name):
                    preflight(f"{case_id}:{name}")
                    if digest(Path(prefix[0])) != state["expected_runner_hashes"][flavor]:
                        raise RuntimeError("Frozen runner changed before a command")
                    if args.lifecycle_budget and entry.get("pack_validated"):
                        descriptor = safe_absolute(archive / "archive.json")
                        if digest(descriptor) != entry["steps"]["pack"]["result"]["sha256"].upper():
                            raise RuntimeError("Published descriptor changed between benchmark stages")
                    result = run_step(prefix, env, argv, directory, name, entry["steps"], persist,
                                      args.resources, timeout_seconds=args.step_timeout)
                    if args.lifecycle_budget and name in {"pack", "verify_full", "restore"}:
                        try:
                            validate_step_result(name, result, archive=archive, restored_root=restored_root,
                                source_bytes=total, source_files=len(records), minimum_blocks=args.minimum_blocks)
                        except Exception as exc:
                            entry["steps"][name].update(status="failed", validation_error=repr(exc))
                            persist()
                            raise
                    return result
                pack_args = ["pack", str(sample), str(archive), "--work-dir", str(cache_directory / "pack-cache"),
                             "--preset", "custom", "--cpu-threads", str(args.cpu_threads),
                             "--memory-budget-mb", str(args.memory_budget_mb), "--dictionary-mb", str(args.dictionary_mb),
                             "--compression-level", str(level), "--no-precomp-intense", "--srep-accelerator", "2",
                             "--ntfs-metadata", "none", "--json"]
                pack_args += ["--legacy-monolithic"] if legacy else ["--chunk-size", f"{chunk}m"]
                pack_args += worker_args
                if media_policy != "mixed":
                    pack_args += ["--media-policy", media_policy]
                if args.lifecycle_budget:
                    pack_args += ["--metadata-policy", "basic"]
                    product_plan = checked_step([*pack_args, "--plan"], "space_plan")
                    spec = next(item for item in specs if item["case_id"] == case_id)
                    try:
                        merge_frozen_plan(spec, product_plan)
                    except Exception as exc:
                        entry["steps"]["space_plan"].update(status="failed", validation_error=repr(exc))
                        persist()
                        raise
                    entry["frozen_space_plan"] = product_plan
                    persist()
                packed = checked_step(pack_args, "pack")
                evidence_started = time.perf_counter()
                entry["published_archive_evidence"] = published_bundle_evidence(archive, entry["steps"]["pack"])
                if args.lifecycle_budget:
                    try:
                        validate_experiment_evidence(entry["published_archive_evidence"], workers=workers,
                            cpu_threads=args.cpu_threads, memory_mib=args.memory_budget_mb, minimum_blocks=args.minimum_blocks,
                            resource_mode=resource_mode)
                        if len(entry["published_archive_evidence"]["blocks"]) != packed["blocks"]:
                            raise RuntimeError("Pack result block count differs from published evidence")
                    except Exception as exc:
                        entry["steps"]["pack"].update(status="failed", validation_error=repr(exc))
                        persist()
                        raise
                entry["pack_validated"] = True
                entry["evidence_collection_seconds"] = time.perf_counter() - evidence_started
                entry["actual_blocks"] = packed.get("blocks")
                entry["archive_bytes"] = tree_bytes(archive)
                entry["saved_percent"] = 100 * (1-entry["archive_bytes"]/total)
                archive_input = archive / "archive.json" if archive.is_dir() else archive
                checked_step(["verify", str(archive_input), "--full", "--json", "--work-dir", str(cache_directory / "verify-cache"),
                              "--memory-budget-mb", str(args.memory_budget_mb), *worker_args], "verify_full")
                restored = checked_step(["restore", str(archive_input), str(directory / "restored"), "--json",
                              "--work-dir", str(cache_directory / "restore-cache"), "--memory-budget-mb", str(args.memory_budget_mb), *worker_args], "restore")
                if Path(restored["restored_root"]).resolve() != (directory / "restored" / group).resolve():
                    raise RuntimeError("Unexpected restore result path; refusing to compare arbitrary output")
                entry["restore_validated"] = True
                preflight(f"{case_id}:independent_compare")
                start = time.perf_counter()
                checks = compare(args.source, sample, Path(restored["restored_root"]), records)
                save(directory / "independent-checks.json", checks)
                if args.lifecycle_budget and digest(safe_absolute(archive / "archive.json")) != packed["sha256"].upper():
                    raise RuntimeError("Published descriptor changed during verification/restoration/comparison")
                entry.update(status="passed", independently_checked_files=len(checks),
                             independent_compare_seconds=time.perf_counter()-start)
                persist()
        if args.lifecycle_budget and (len(state["cases"]) != len(specs)
                or any(entry["status"] != "passed" for entry in state["cases"].values())):
            raise RuntimeError("Not every controlled experiment case passed")
        state.update(status="completed", completed=now())
        persist()
        print(f"Completed; all samples, outputs and evidence retained: {state_path}")
        return 0
    except BaseException as exc:
        if state.get("active_case_id") in state["cases"]:
            state["cases"][state["active_case_id"]].update(status="failed", error=repr(exc))
        state.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=str(exc), stopped=now())
        persist()
        print(f"Stopped; no cleanup or automatic restart. Check recorded child PID before continuing: {state_path}", file=sys.stderr)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
