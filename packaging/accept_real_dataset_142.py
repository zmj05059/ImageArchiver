"""Non-destructive, resumable external acceptance of an exact frozen 1.4.2 build.

Never runs on import. Source files are read-only; no artifact is automatically
deleted. This driver is test instrumentation, not an application dependency.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
import ctypes
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback


def _helper(name):
    spec = importlib.util.spec_from_file_location("acceptance142_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_old = _helper("accept_real_dataset")  # Pure helpers only: never its Acceptance/run/sample.
_frozen = _helper("accept_frozen")
now, save, digest = _old.now, _old.save, _old.digest
inventory, metadata, live_process_stamp = _old.inventory, _old.metadata, _old.live_process_stamp
MIB, GIB, ATTRIBUTE_MASK = 1024**2, 1024**3, 0x3127
PATH_FIELDS = ("exe", "source", "output", "cache", "restore", "report")


def safe_path(value):
    """Check each lexical ancestor BEFORE resolving so junctions cannot disappear."""
    path = Path(os.path.abspath(value))
    for item in [*reversed(path.parents), path]:
        try:
            stat = item.lstat()
        except FileNotFoundError:
            continue
        if getattr(stat, "st_file_attributes", 0) & 0x400 or item.is_symlink():
            raise RuntimeError(f"Reparse/symlink path is not accepted: {item}")
    return path.resolve()


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def owned_cache_root(value, pool):
    root = safe_path(value)
    return root == pool or (root.parent == pool and re.fullmatch(r"session-[0-9a-f]{32}", root.name) is not None)


def prepare_paths(args):
    for name in PATH_FIELDS:
        setattr(args, name, safe_path(getattr(args, name)))
    if not args.source.is_dir() or not args.exe.is_file():
        raise RuntimeError("Source directory and frozen executable must exist")
    writable = [getattr(args, name) for name in ("output", "cache", "restore", "report")]
    for index, path in enumerate(writable):
        if path == Path(path.anchor) or overlaps(path, args.source) or overlaps(path, args.exe):
            raise RuntimeError(f"Unsafe overlap with source/executable or volume root: {path}")
        if any(overlaps(path, other) for other in writable[index + 1:]):
            raise RuntimeError("Output, cache, restore and report must be separate non-nested paths")
    if args.output.suffix.lower() != ".iar" or not str(args.cache).isascii():
        raise RuntimeError("Use an explicit .iar output and ASCII cache path")
    if args.resume:
        if not safe_path(args.report / "acceptance.json").is_file():
            raise RuntimeError("Resume requires an existing owned acceptance.json")
    else:
        if any(path.exists() for path in writable):
            raise RuntimeError("Every output/cache/restore/report must be new; nothing is overwritten")
        args.report.mkdir(parents=True, exist_ok=False)


def configuration(args):
    return {key: str(value) if isinstance(value, Path) else value
            for key, value in vars(args).items() if key != "resume"}


def configuration_hash(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def existing_parent(path):
    while not path.exists():
        path = path.parent
    return path


def volume_key(path):
    """Use the actual Windows volume, never drive-letter summation."""
    parent = existing_parent(path)
    if os.name != "nt":
        return str(parent.stat().st_dev)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    mount, identity = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(1024)
    if not kernel.GetVolumePathNameW(str(parent), mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.GetVolumeNameForVolumeMountPointW(mount.value, identity, len(identity)):
        raise ctypes.WinError(ctypes.get_last_error())
    return identity.value.casefold()


def lifecycle_budget(plan, source_bytes, args, *, packed=False, restored=False,
                     key_for=volume_key, free_for=None):
    """Per-volume maximum of sequential phases, including same-volume outputs.

    Existing partials are NOT credited as free capacity. This intentionally
    overestimates resumed work; a safe refusal is preferable to an optimistic
    claim. Decoder concurrency can exceed the encoder's reduced worker count.
    """
    free_for = free_for or (lambda path: shutil.disk_usage(existing_parent(path)).free)
    workers = 2 if args.decode_workers == 0 else args.decode_workers
    payload = min(args.chunk_mb * MIB, max(MIB, source_bytes))
    per_decode = 8 * (payload + 32 * MIB) + 2 * GIB
    decode = per_decode * workers
    encode = max(plan["scratch_peak_policy_bytes"], plan.get("aggregate_scratch_policy_bytes", 0))
    delivery = 0 if packed else plan["delivery_budget_bytes"]
    copy_bytes = 0 if restored else source_bytes
    paths = {"cache": args.cache, "output": args.output.parent, "restore": args.restore}
    keys = {name: key_for(path) for name, path in paths.items()}
    stages = {"pack": {"cache": encode if not packed else 0, "output": delivery},
              "verify": {"cache": decode, "output": delivery},
              "restore": {"cache": decode, "output": delivery, "restore": copy_bytes}}
    volumes = {}
    for stage, needs in stages.items():
        summed = {}
        for name, amount in needs.items():
            key = keys[name]
            summed[key] = summed.get(key, 0) + amount
            row = volumes.setdefault(key, {"paths": [], "required_bytes": 0, "stages": {}})
            if str(paths[name]) not in row["paths"]:
                row["paths"].append(str(paths[name]))
        for key, amount in summed.items():
            amount += 2 * GIB
            volumes[key]["stages"][stage] = amount
            volumes[key]["required_bytes"] = max(volumes[key]["required_bytes"], amount)
    for key, row in volumes.items():
        row["free_bytes"] = min(free_for(path) for name, path in paths.items() if keys[name] == key)
        row["passed"] = row["free_bytes"] >= row["required_bytes"]
    return {"passed": all(row["passed"] for row in volumes.values()), "volumes": volumes,
            "encode_scratch_bytes": encode, "decode_scratch_bytes": decode,
            "note": "Conservative snapshot, not reserved capacity; retained failure scratch is not deleted/credited"}


def assert_resume_safe(state, config, stamp=live_process_stamp):
    if state.get("config_hash") != configuration_hash(config) or state.get("config") != config:
        raise RuntimeError("Resume build/configuration differs")
    if state.get("status") == "completed":
        raise RuntimeError("Completed historical evidence is immutable; choose a new run")
    for owner in [state.get("driver", {}), *state.get("steps", {}).values()]:
        if owner.get("pid"):
            live = stamp(owner["pid"])
            if live is not None and (owner.get("process_creation_time") is None or live == owner["process_creation_time"]):
                raise RuntimeError("An owned process is still active; do not start a second driver")


def stable_hash(path, expected):
    before = metadata(path)
    selected = {key: expected[key] for key in before}
    if before != selected:
        raise RuntimeError(f"Metadata changed before read: {path}")
    value = digest(path)
    if metadata(path) != selected:
        raise RuntimeError(f"Metadata changed during read: {path}")
    return value


def compare_closed(source, restored, bundle, baseline, metadata_policy, evidence, progress=lambda count: None,
                   *, expected_descriptor_sha256):
    """Only call after all product processes have exited and delivery is published."""
    source_now, actual = inventory(source), inventory(restored)
    if set(source_now) != set(baseline) or set(actual) != set(baseline):
        raise RuntimeError("Source/restored path set differs from the independent baseline")
    descriptor_path, manifest_path = safe_path(bundle / "archive.json"), safe_path(bundle / "manifest.sqlite")
    descriptor_bytes = descriptor_path.read_bytes()
    if hashlib.sha256(descriptor_bytes).hexdigest().upper() != expected_descriptor_sha256.upper():
        raise RuntimeError("Published descriptor no longer matches the pack identity")
    descriptor = json.loads(descriptor_bytes)
    recorded = descriptor["manifest"]
    manifest_sha = recorded["sha256"].upper()
    def check_seal():
        if (digest(descriptor_path) != expected_descriptor_sha256.upper()
                or manifest_path.stat().st_size != recorded["bytes"] or digest(manifest_path) != manifest_sha):
            raise RuntimeError("Published descriptor/manifest seal changed")
    check_seal()
    with closing(sqlite3.connect(manifest_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        manifest = {row["path"]: dict(row) for row in db.execute("SELECT * FROM entries")}
    check_seal()
    if set(manifest) != set(baseline):
        raise RuntimeError("Published manifest path set differs")
    count, total = 0, 0
    with evidence.open("x", encoding="utf-8") as log:
        for name, before in sorted(baseline.items()):
            for field in ("kind", "size", "creation_ns", "mtime_ns", "attributes"):
                def value(row):
                    return row[field] & ATTRIBUTE_MASK if field == "attributes" else row[field]
                if value(before) != value(source_now[name]):
                    raise RuntimeError(f"Original metadata changed: {name}/{field}")
                if field in ("kind", "size") or metadata_policy == "basic":
                    if value(before) != value(actual[name]) or value(before) != value(manifest[name]):
                        raise RuntimeError(f"Restored/manifest metadata differs: {name}/{field}")
            if before["kind"] == "file":
                original_sha = stable_hash(source / name, before)
                restored_sha = stable_hash(restored / name, actual[name])
                expected = before["sha256"]
                passed = original_sha == restored_sha == manifest[name]["sha256"].upper() == expected
                log.write(json.dumps({"path": name, "bytes": before["size"], "baseline_sha256": expected,
                    "source_sha256": original_sha, "restored_sha256": restored_sha,
                    "manifest_sha256": manifest[name]["sha256"], "passed": passed}, ensure_ascii=True) + "\n")
                if not passed:
                    raise RuntimeError(f"Independent SHA-256 mismatch: {name}")
                count += 1
                total += before["size"]
                progress(count)
        log.flush()
        os.fsync(log.fileno())
    # Catch changes after an individual file was checked, including a newly
    # created last file/empty directory. Access time is deliberately excluded.
    if inventory(source) != source_now or inventory(restored) != actual:
        raise RuntimeError("Source/restored tree changed during independent comparison")
    check_seal()
    return {"status": "passed", "files": count, "bytes": total,
            "directories_including_root": sum(row["kind"] == "dir" for row in baseline.values()),
            "metadata_policy": metadata_policy, "content_errors": [], "metadata_errors": []}


class Acceptance142:
    def __init__(self, args):
        self.args, self.report = args, args.report
        config = configuration(args)
        self.path = self.report / "acceptance.json"
        if args.resume:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
            assert_resume_safe(self.state, config)
        else:
            self.state = {"schema": 1, "started": now(), "config": config,
                "config_hash": configuration_hash(config), "status": "initializing", "steps": {}}
        self.state["driver"] = {"pid": os.getpid(), "process_creation_time": live_process_stamp(os.getpid())}
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("IMAGE_ARCHIVER_")}
        self.env.update(PATH=str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"),
            PYTHONHOME=str(self.report / "absent-python-home"), PYTHONPATH=str(self.report / "absent-python-path"))
        self.flush()

    def flush(self):
        self.state["updated"] = now()
        save(self.path, self.state)

    def sample(self, phase):
        # No live SQLite, and no walking millions of transient files to compute a
        # misleading hard cache peak. These low-cost values include other apps.
        row = {"at": now(), "phase": phase,
            "free_bytes": {str(path): shutil.disk_usage(existing_parent(path)).free
                           for path in (self.args.cache, self.args.output.parent, self.args.restore)}}
        with (self.report / "telemetry.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        self.state["latest_sample"] = row
        self.flush()

    def run(self, name, arguments, *, plain=False):
        for field in PATH_FIELDS:
            if safe_path(getattr(self.args, field)) != getattr(self.args, field):
                raise RuntimeError("An acceptance path changed identity")
        if digest(self.args.exe) != self.args.expected_sha256:
            raise RuntimeError("Frozen executable hash changed")
        old = self.state["steps"].get(name)
        if old:
            self.state.setdefault("previous_attempts", []).append({"step": name, **old})
        index = len(list(self.report.glob(name + "-*.stdout.log"))) + 1
        out, err = self.report / f"{name}-{index}.stdout.log", self.report / f"{name}-{index}.stderr.log"
        command = [str(self.args.exe), *map(str, arguments), *([] if plain else ["--json"])]
        entry = {"command": command, "status": "running", "started": now(), "stdout": str(out), "stderr": str(err)}
        self.state["steps"][name] = entry
        self.state.update(status="running", current_step=name)
        self.flush()
        process, owner, started = None, None, time.monotonic()
        try:
            owner = _frozen._WindowsJob()
            with out.open("xb") as stdout, err.open("xb") as stderr:
                bridge_env = os.environ.copy()
                for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
                    bridge_env.pop(key, None)
                process = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("accept_frozen.py")), "--_spawn-bridge"],
                    cwd=self.report, env=bridge_env, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                    creationflags=subprocess.CREATE_NO_WINDOW, shell=False)
                owner.assign(process)
                entry.update(pid=process.pid, process_creation_time=live_process_stamp(process.pid),
                             ownership="unique Windows kill-on-close Job Object")
                self.flush()  # Durable identity BEFORE the bridge launches anything.
                process.stdin.write((json.dumps({"command": command, "cwd": str(self.report), "env": self.env,
                    "input": base64.b64encode(b"").decode()}, ensure_ascii=True) + "\n").encode())
                process.stdin.close()
                while process.poll() is None:
                    if time.monotonic() - started > self.args.command_timeout:
                        raise TimeoutError(f"{name}: explicit command deadline exceeded")
                    try:
                        self.sample(name)
                    except Exception as exc:
                        entry["telemetry_warning"] = repr(exc)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        pass
                if process.returncode:
                    raise RuntimeError(f"{name} exited {process.returncode}; logs/checkpoints preserved")
            result = out.read_text(encoding="utf-8-sig").strip()
            result = result if plain else json.loads(result)
            entry.update(status="passed", result=result, exit_code=process.returncode)
            return result
        except BaseException as exc:
            entry.update(status="failed", error=repr(exc))
            raise
        finally:
            # Close even after a normally exited bridge, to retire any lingering
            # descendants. Only this command's job is affected.
            try:
                try:
                    if owner:
                        owner.close()
                finally:
                    if process:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=15)
                        if process.stdin:
                            process.stdin.close()
            except BaseException as exc:
                entry.update(status="failed", cleanup_error=repr(exc))
                raise
            finally:
                if process:
                    entry["exit_code"] = process.returncode
                entry.update(finished=now(), elapsed_seconds=round(time.monotonic() - started, 3))
                self.flush()

    def baseline(self):
        path = self.report / "source-before.json"
        if path.exists():
            if digest(path) != self.state.get("baseline_sha256"):
                raise RuntimeError("Independent baseline is missing its identity or has changed")
            return json.loads(path.read_text(encoding="utf-8"))
        if self.state["steps"].get("pack"):
            raise RuntimeError("Cannot invent a new baseline after packing started")
        rows = inventory(self.args.source)
        self.state.update(current_step="source_baseline", status="running")
        last = 0
        for index, (name, row) in enumerate(sorted(rows.items())):
            if row["kind"] == "file":
                row["sha256"] = stable_hash(self.args.source / name, row)
            if time.monotonic() - last > 15:
                self.state["baseline_progress"] = index + 1
                self.flush()
                last = time.monotonic()
        # Catch path additions/removals and metadata changes during the scan.
        if inventory(self.args.source) != {name: {key: value for key, value in row.items() if key != "sha256"} for name, row in rows.items()}:
            raise RuntimeError("Source changed during independent baseline")
        save(path, rows)
        self.state["baseline_sha256"] = digest(path)
        self.flush()
        return rows

    def pack_options(self):
        a = self.args
        result = ["--work-dir", a.cache / "pack-cache", "--preset", "custom", "--cpu-threads", a.cpu_threads,
            "--memory-budget-mb", a.memory_mb, "--dictionary-mb", a.dictionary_mb, "--compression-level", a.compression_level,
            "--precomp-intense" if a.precomp_intense else "--no-precomp-intense", "--srep-accelerator", a.srep_accelerator,
            "--chunk-size", f"{a.chunk_mb}m", "--block-workers", a.pack_workers,
            "--metadata-policy", a.metadata_policy, "--media-policy", a.media_policy,
            "--volume-size", f"{a.volume_mb}m", "--ntfs-metadata", "none"]
        if a.no_solid:
            result.append("--no-solid")
        if a.similarity_order:
            result.append("--similarity-order")
        return result

    def checkpoint(self, marker):
        marker = safe_path(marker)
        config = json.loads(marker.read_text(encoding="utf-8"))
        a = self.args
        if (config.get("format") != "image-archiver-blocks" or safe_path(config["source"]) != a.source
                or safe_path(config["output"]) != a.output or safe_path(config["job_dir"]) != marker.parent
                or not owned_cache_root(marker.parent.parent, a.cache / "pack-cache")):
            raise RuntimeError("Checkpoint source/output/ownership differs; manual review required")
        if any(not owned_cache_root(path, a.cache / "pack-cache") for path in
               [*config.get("cache_roots", []), *config.get("known_cache_roots", [])]):
            raise RuntimeError("Checkpoint cache roots differ")
        expected = {"cpu_threads": a.cpu_threads, "memory_budget_mb": a.memory_mb,
            "dictionary_mb": 0 if a.compression_level == 0 else a.dictionary_mb,
            "compression_level": a.compression_level, "precomp_intense": a.precomp_intense,
            "solid": not a.no_solid, "srep_accelerator": a.srep_accelerator,
            "block_workers": a.pack_workers, "metadata_policy": a.metadata_policy, "media_policy": a.media_policy,
            "similarity_order": a.similarity_order, "full_verify": True, "ntfs_metadata": "none",
            "volume_size_bytes": a.volume_mb * MIB}
        options = config.get("options", {})
        if any(options.get(key) != value for key, value in expected.items()):
            raise RuntimeError("Checkpoint performance/integrity parameters differ")
        chunk = options.get("chunk_size_bytes", 0)
        if type(chunk) is not int or not MIB <= chunk <= a.chunk_mb * MIB:
            raise RuntimeError("Checkpoint block size exceeds the planned bound")
        return marker.parent

    def preflight(self, plan, size, *, packed, restored):
        result = lifecycle_budget(plan, size, self.args, packed=packed, restored=restored)
        self.state.setdefault("lifecycle_preflights", []).append({"at": now(), **result})
        self.state["lifecycle_preflight"] = result
        self.flush()
        if not result["passed"] or (not packed and not plan["can_start"]):
            raise RuntimeError("Fresh full-lifecycle volume budget did not pass")

    def validate_result(self, name, result, *, restored_root=None):
        """An exit code is not acceptance; recheck semantic gates on resume too."""
        try:
            if name == "pack":
                if not result.get("full_verify") or type(result.get("blocks")) is not int or result["blocks"] < 1:
                    raise RuntimeError("Pack did not report fully verified blocks")
                descriptor = safe_path(result["archive"])
                if descriptor != self.args.output / "archive.json" or digest(descriptor) != result["sha256"].upper():
                    raise RuntimeError("Published archive identity differs")
            elif name == "restore":
                if result.get("metadata_warnings"):
                    raise RuntimeError("Restore metadata warning; manual review required")
                recorded = safe_path(result["restored_root"])
                if recorded != restored_root or not recorded.is_dir():
                    raise RuntimeError("Restored root is missing/unsafe; never overwrite")
            else:
                raise ValueError("Unsupported result validator")
        except Exception as exc:
            # Preserve the command result and its logs, but never let a future
            # --resume interpret a semantically rejected command as accepted.
            self.state["steps"][name].update(status="failed", validation_error=repr(exc))
            self.flush()
            raise

    def execute(self):
        a = self.args
        try:
            version = self.run("version", ["--version"], plain=True)
            if version != "ImageArchiver " + a.expected_version:
                raise RuntimeError("Frozen version differs from explicitly expected version")
            rows = self.baseline()
            size = sum(row["size"] for row in rows.values())
            self.state["source_summary"] = {"files": sum(row["kind"] == "file" for row in rows.values()), "bytes": size}
            previous_pack, previous_restore = self.state["steps"].get("pack", {}), self.state["steps"].get("restore", {})
            packed = previous_pack.get("status") == "passed"
            restored = previous_restore.get("status") == "passed"
            # Always launch a fresh read-only plan. Never reuse old can_start.
            plan = self.run("plan", ["pack", a.source, a.output, *self.pack_options(), "--plan"])
            self.preflight(plan, size, packed=packed, restored=restored)
            if packed:
                result = previous_pack["result"]
            else:
                if a.output.exists():
                    raise RuntimeError("Unconfirmed existing delivery; manual review required")
                pool = a.cache / "pack-cache"
                jobs = [*pool.glob("job-*/block-job.json"), *pool.glob("session-*/job-*/block-job.json")]
                if jobs and not a.resume:
                    raise RuntimeError("Unexpected existing checkpoint")
                if len(jobs) > 1:
                    raise RuntimeError("Ambiguous checkpoints; no automatic restart")
                command = ["pack", "--resume-job", self.checkpoint(jobs[0])] if jobs else ["pack", a.source, a.output, *self.pack_options()]
                result = self.run("pack", command)
            self.validate_result("pack", result)
            descriptor_sha = result["sha256"].upper()
            archive = a.output / "archive.json"
            self.run("inspect", ["inspect", archive, "--work-dir", a.cache / "inspect-cache"])
            decode = ["--memory-budget-mb", a.memory_mb, "--block-workers", a.decode_workers]
            self.preflight(plan, size, packed=True, restored=restored)
            checked = self.run("verify_full", ["verify", archive, "--full", *decode, "--work-dir", a.cache / "verify-cache"])
            if checked.get("full_test") != "passed":
                raise RuntimeError("Full verification did not pass")
            restored_root = a.restore / a.source.name
            if restored:
                result = previous_restore["result"]
            else:
                self.preflight(plan, size, packed=True, restored=False)
                result = self.run("restore", ["restore", archive, a.restore, *decode,
                    "--metadata-policy", "archive", "--work-dir", a.cache / "restore-cache"])
            self.validate_result("restore", result, restored_root=restored_root)
            self.state.update(current_step="independent_compare", status="running")
            index = len(list(self.report.glob("independent-checks-*.jsonl"))) + 1
            last = [0.0]
            def progress(count):
                if time.monotonic() - last[0] > 15:
                    self.state["comparison_progress"] = count
                    self.flush()
                    last[0] = time.monotonic()
            self.state["steps"]["independent_compare"] = compare_closed(a.source, restored_root, a.output, rows,
                a.metadata_policy, self.report / f"independent-checks-{index}.jsonl", progress,
                expected_descriptor_sha256=descriptor_sha)
            self.state.update(status="completed", finished=now())
            self.state.pop("error", None)
            self.flush()
        except BaseException:
            self.state.update(status="failed", error=traceback.format_exc())
            self.flush()
            raise


def positive_deadline(value):
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("Deadline must be a finite positive number")
    return result


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    for name in PATH_FIELDS:
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--expected-version", required=True)
    p.add_argument("--expected-sha256", required=True, type=str.upper)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--cpu-threads", type=int, default=7)
    p.add_argument("--memory-mb", type=int, default=8192)
    p.add_argument("--dictionary-mb", type=int, default=128)
    p.add_argument("--compression-level", type=int, choices=range(10), default=7)
    p.add_argument("--precomp-intense", action="store_true")
    p.add_argument("--no-solid", action="store_true")
    p.add_argument("--similarity-order", action="store_true")
    p.add_argument("--srep-accelerator", type=int, choices=[0, 1, 2, 4, 8, 16, 32, 64], default=2)
    p.add_argument("--chunk-mb", type=int, default=512)
    p.add_argument("--volume-mb", type=int, default=4096)
    p.add_argument("--pack-workers", type=int, choices=range(9), default=2)
    p.add_argument("--decode-workers", type=int, choices=range(9), default=2)
    p.add_argument("--metadata-policy", choices=["basic", "minimal"], default="basic")
    p.add_argument("--media-policy", choices=["mixed", "separate"], default="separate")
    p.add_argument("--command-timeout", type=positive_deadline, default=172800, help="Explicit per-step safety deadline, default 48 hours")
    return p


def main():
    p = parser()
    args = p.parse_args()
    if os.name != "nt":
        p.error("This sealed-executable acceptance driver is Windows-only")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.expected_version) or not re.fullmatch(r"[A-F0-9]{64}", args.expected_sha256):
        p.error("An exact version and SHA-256 are required")
    if (not 1 <= args.chunk_mb <= 65536 or args.command_timeout <= 0 or args.volume_mb < 0
            or args.cpu_threads < 1 or args.memory_mb < 256 or args.dictionary_mb < 0
            or (args.compression_level > 0 and args.dictionary_mb == 0)):
        p.error("Use explicit positive CPU/memory/dictionary settings and valid block/volume/deadline settings")
    prepare_paths(args)
    import msvcrt
    # Lock the report before reading/modifying state. A reconnect must not create
    # another driver while the original is healthy.
    with safe_path(args.report / "driver.lock").open("a+b") as lock:
        lock.seek(0)
        if not lock.read(1):
            lock.write(b"1")
            lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            Acceptance142(args).execute()
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


if __name__ == "__main__":
    main()
