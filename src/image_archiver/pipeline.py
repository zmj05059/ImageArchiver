from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .constants import (
    MANIFEST_NAME,
    PAYLOAD_PCF,
    PAYLOAD_SREP,
    PAYLOAD_TAR,
    RESTORE_README_NAME,
    WORK_ARCHIVE_NAME,
)
from .errors import ImageArchiverError, IntegrityError, StageError, UnsafePathError
from .manifest import EntryRecord, Manifest, StreamRecord
from .inventory import capture_parent_catalog, write_delivery_report
from .paths import normalize_user_path, resolve_archive_output
from .ntfs import (
    enumerate_named_streams,
    get_dacl_sddl,
    is_reparse_point,
    read_named_stream,
    restore_ntfs_metadata,
    write_named_stream,
    validate_stream_name,
)
from .operation import OperationContext, ensure_context
from .performance import PerformanceOptions
from .runner import ProcessRunner, run_capture, _creation_flags, _stop_process
from .safe_tar import validate_tar_for_restore
from .tools import Toolchain
from .util import (
    atomic_write_json,
    atomic_write_text,
    copy_file_fsynced,
    format_bytes,
    exclusive_operation_path,
    is_ascii_path,
    is_relative_to,
    require_ascii_work_path,
    safe_remove_tree,
    safe_unlink,
    sha256_bytes,
    sha256_file,
    validate_pack_paths,
)
from .volumes import descriptor_path_for, materialized_archive, split_archive


@dataclass
class PackOptions:
    ntfs_metadata: str = "none"
    include_zone_identifier: bool = False
    full_verify: bool = True
    keep_work: bool = False
    overwrite: bool = False
    cpu_threads: int = 0
    memory_budget_mb: int = 0
    dictionary_mb: int = 0
    compression_level: int = 9
    solid: bool = True
    precomp_intense: bool = True
    srep_accelerator: int = 2
    volume_size_bytes: int = 0

    def performance(self) -> PerformanceOptions:
        value = PerformanceOptions(
            cpu_threads=self.cpu_threads,
            memory_budget_mb=self.memory_budget_mb,
            dictionary_mb=self.dictionary_mb,
            compression_level=self.compression_level,
            solid=self.solid,
            precomp_intense=self.precomp_intense,
            srep_accelerator=self.srep_accelerator,
        )
        value.validate()
        return value


@dataclass
class JobConfig:
    archive_id: str
    source: str
    output: str
    work_root: str
    job_dir: str
    options: dict[str, Any]


def default_work_root(output: Path) -> Path:
    candidate = output.resolve().parent / ".ImageArchiverWork"
    if is_ascii_path(candidate):
        return candidate
    public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
    return public / "ImageArchiverWork"


def normalize_output(path: Path) -> Path:
    if path.suffix.lower() != ".7z":
        return Path(str(path) + ".7z")
    return path


def _source_size_quick(source: Path) -> int:
    total = 0
    def walk_error(exc: OSError) -> None:
        raise ImageArchiverError(f"Cannot enumerate source: {exc}") from exc

    for current, dirs, files in os.walk(source, followlinks=False, onerror=walk_error):
        for name in dirs:
            if is_reparse_point((Path(current) / name).stat(follow_symlinks=False)):
                raise UnsafePathError(f"Source reparse points are not supported: {Path(current) / name}")
        for name in files:
            path = Path(current) / name
            try:
                total += path.stat(follow_symlinks=False).st_size
            except OSError as exc:
                raise ImageArchiverError(f"Cannot read source metadata: {path}: {exc}") from exc
    return total


def legacy_space_forecast(source_bytes: int, *, full_verify: bool, split_delivery: bool = False) -> dict[str, Any]:
    """Planning envelope, explicitly not a bound on arbitrary Precomp expansion."""
    tar = source_bytes + max(1024 * 1024, source_bytes // 100)
    pcf = tar * 2
    srep = pcf + max(1024 * 1024, pcf // 100)
    archive = srep + max(16 * 1024 * 1024, srep // 100)
    phases = {"tar_precomp": tar + pcf, "precomp_srep": pcf + srep,
              "srep_7z": srep + archive, "metadata_update": archive * 2}
    if full_verify:
        phases.update({"reverse_srep": archive + srep + pcf, "reverse_precomp": archive + pcf + tar})
    return {"kind": "planning-estimate-not-guarantee", "assumed_precomp_expansion": 2,
            "work_peak_bytes": max(phases.values()) + 512 * 1024 * 1024,
            "output_additional_bytes": archive * (2 if split_delivery else 1) + 512 * 1024 * 1024,
            "phases": phases,
            "warning": "Precomp expansion depends on the data and can exceed this estimate. "
                       "For bounded scratch use the block archive format. Live stage guards still apply."}


def _birth_ns(stat_result: os.stat_result) -> int:
    return int(getattr(stat_result, "st_birthtime_ns", stat_result.st_ctime_ns))


def _relative(source: Path, path: Path) -> str:
    if path == source:
        return "."
    return path.relative_to(source).as_posix()


def scan_source(
    source: Path,
    manifest: Manifest,
    *,
    ntfs_metadata: str,
    include_zone_identifier: bool,
    max_stream_bytes_total: int | None = None,
    echo: bool = True,
    context: OperationContext | None = None,
) -> dict[str, int | str]:
    context = ensure_context(context, echo=echo)
    if max_stream_bytes_total is not None and max_stream_bytes_total < 0:
        raise ValueError("ADS snapshot budget cannot be negative")
    echo = context.echo
    started = manifest.stage_start(name="scan", ordinal=10, command=None, output_name=MANIFEST_NAME)
    entries: list[EntryRecord] = []
    streams: list[StreamRecord] = []
    stream_bytes_total = 0
    try:
        paths: list[tuple[Path, str]] = [(source, "dir")]
        def walk_error(exc: OSError) -> None:
            raise ImageArchiverError(f"Cannot enumerate source: {exc}") from exc

        for current, dir_names, file_names in os.walk(source, topdown=True, followlinks=False, onerror=walk_error):
            dir_names.sort(key=str.casefold)
            file_names.sort(key=str.casefold)
            current_path = Path(current)
            paths.extend((current_path / name, "dir") for name in dir_names)
            paths.extend((current_path / name, "file") for name in file_names)
        if echo:
            print(f"[10] scan and SHA-256: {len(paths)} filesystem entries", flush=True)
        context.emit("stage_started", "Scanning paths and calculating SHA-256", stage="scan", ordinal=10, total=len(paths))
        for index, (path, kind) in enumerate(paths, 1):
            context.check_cancelled()
            before = path.stat(follow_symlinks=False)
            if is_reparse_point(before):
                raise UnsafePathError(f"Reparse points are not supported in archive format v1: {path}")
            digest = None
            size = 0
            if kind == "file":
                size = before.st_size
                digest = sha256_file(path, cancel_check=context.check_cancelled)
                after = path.stat(follow_symlinks=False)
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise IntegrityError(f"Source file changed while being hashed: {path}")
                before = after
            dacl = get_dacl_sddl(path) if ntfs_metadata == "full" else None
            relative = _relative(source, path)
            entries.append(
                EntryRecord(
                    path=relative,
                    kind=kind,
                    size=size,
                    sha256=digest,
                    creation_ns=_birth_ns(before),
                    access_ns=before.st_atime_ns,
                    mtime_ns=before.st_mtime_ns,
                    attributes=int(getattr(before, "st_file_attributes", 0)),
                    dacl_sddl=dacl,
                )
            )
            if kind == "file" and ntfs_metadata in {"ads", "full"}:
                for stream_name, stream_size in enumerate_named_streams(path):
                    if stream_name.casefold() == "zone.identifier" and not include_zone_identifier:
                        continue
                    # Optional ADS are snapshotted into SQLite BLOBs. Bound their
                    # cumulative allocation before reading, not after RAM is consumed.
                    if stream_size < 0 or (max_stream_bytes_total is not None
                            and stream_bytes_total + stream_size > max_stream_bytes_total):
                        raise ImageArchiverError(
                            f"Optional NTFS stream snapshot exceeds the {max_stream_bytes_total}-byte memory budget. "
                            "Archive without optional ADS or use a larger explicitly reviewed budget."
                        )
                    data = read_named_stream(path, stream_name)
                    if len(data) != stream_size:
                        raise IntegrityError(f"NTFS stream changed while being snapshotted: {relative}:{stream_name}")
                    stream_bytes_total += len(data)
                    streams.append(
                        StreamRecord(relative, stream_name, len(data), sha256_bytes(data), data)
                    )
            if echo and index % 250 == 0:
                print(f"     scanned {index}/{len(paths)}", flush=True)
            if index == len(paths) or index % 10 == 0:
                context.emit(
                    "stage_progress",
                    f"Scanned {index}/{len(paths)} filesystem entries",
                    stage="scan",
                    ordinal=10,
                    completed=index,
                    total=len(paths),
                )
        manifest.replace_entries(entries, streams)
        dataset = hashlib.sha256()
        for entry in sorted(entries, key=lambda item: item.path.casefold()):
            dataset.update(entry.path.encode("utf-8"))
            dataset.update(b"\0")
            dataset.update(entry.kind.encode("ascii"))
            dataset.update(b"\0")
            dataset.update(str(entry.size).encode("ascii"))
            dataset.update(b"\0")
            dataset.update((entry.sha256 or "").encode("ascii"))
            dataset.update(b"\n")
        dataset_hash = dataset.hexdigest().upper()
        manifest.set_info("dataset_sha256", dataset_hash)
        summary = manifest.entry_summary()
        manifest.stage_finish(
            "scan",
            started_ns=started,
            status="completed",
            output_size=manifest.path.stat().st_size,
            output_sha256=None,
            exit_code=0,
        )
        if echo:
            print(
                f"[10] scan completed: {summary['files']} files, {summary['directories']} directories, "
                f"{format_bytes(summary['bytes'])}",
                flush=True,
            )
        context.emit(
            "stage_completed",
            f"Scan completed: {summary['files']} files, {summary['directories']} directories",
            stage="scan",
            ordinal=10,
            summary=summary,
        )
        return {**summary, "dataset_sha256": dataset_hash}
    except Exception as exc:
        manifest.stage_finish("scan", started_ns=started, status="failed", error=str(exc))
        context.emit("stage_failed", str(exc), stage="scan", ordinal=10)
        raise


def verify_source_snapshot(source: Path, manifest: Manifest, context: OperationContext | None = None) -> None:
    """Detect added, removed, replaced and modified paths around TAR capture."""
    context = ensure_context(context)
    def walk_error(exc: OSError) -> None:
        raise IntegrityError(f"Source enumeration failed during packing: {exc}") from exc

    actual_count = 0
    with manifest.session() as db:
        expected_count = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        for current, dirs, files in os.walk(source, followlinks=False, onerror=walk_error):
            candidates = [(Path(current), "dir"), *((Path(current) / name, "file") for name in files)]
            for name in dirs:
                if is_reparse_point((Path(current) / name).stat(follow_symlinks=False)):
                    raise IntegrityError(f"Source gained a reparse point: {Path(current) / name}")
            for path, kind in candidates:
                context.check_cancelled()
                relative = _relative(source, path)
                row = db.execute("SELECT * FROM entries WHERE path=?", (relative,)).fetchone()
                if row is None or row["kind"] != kind:
                    raise IntegrityError(f"Source gained or changed a path during packing: {path}")
                stat_result = path.stat(follow_symlinks=False)
                if is_reparse_point(stat_result):
                    raise IntegrityError(f"Source gained a reparse point during packing: {path}")
                if kind == "file" and (stat_result.st_size != row["size"] or stat_result.st_mtime_ns != row["mtime_ns"]):
                    raise IntegrityError(f"Source file changed during packing: {path}")
                actual_count += 1
        if actual_count != expected_count:
            raise IntegrityError("Source paths disappeared during packing; rescan into a new job")


def _stage_output_valid(manifest: Manifest, name: str, path: Path, context: OperationContext | None = None) -> bool:
    row = manifest.stage(name)
    if row is None or row["status"] != "completed" or not path.is_file() or path.stat().st_size == 0:
        return False
    expected = row["output_sha256"]
    return bool(expected and sha256_file(path, cancel_check=context.check_cancelled if context else None) == expected)


def _require_stage_space(path: Path, additional_bytes: int, stage: str, *, reserve: int = 512 * 1024 * 1024) -> None:
    """Budget additional allocation, not already-present input files."""
    free = shutil.disk_usage(path).free
    required = max(0, additional_bytes) + reserve
    if free < required:
        raise StageError(
            f"{stage}: {format_bytes(free)} free on {path}; {format_bytes(required)} additional space required "
            "including the safety reserve. Existing verified work was preserved."
        )


def _archived_payload_sha256(toolchain: Toolchain, archive: Path, context: OperationContext) -> tuple[int, str]:
    """Re-establish a legacy payload checkpoint without materializing another huge SREP file."""
    digest = hashlib.sha256()
    state: dict[str, Any] = {"bytes": 0}
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(
            [str(toolchain.seven_zip.path), "x", "-so", str(archive), PAYLOAD_SREP],
            cwd=archive.parent, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
            shell=False, creationflags=_creation_flags(show_console=context.echo),
        )

        def drain() -> None:
            try:
                assert process.stdout is not None
                while block := process.stdout.read(1024 * 1024):
                    digest.update(block)
                    state["bytes"] += len(block)
            except BaseException as exc:
                state["error"] = exc

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            while process.poll() is None:
                context.check_cancelled()
                context.emit("stage_progress", "Validating existing compressed payload (no scratch copy)",
                             stage="resume_payload", completed=state["bytes"])
                time.sleep(0.2)
            reader.join(timeout=10)
            if reader.is_alive() or "error" in state:
                raise StageError("Cannot finish reading the existing compressed payload")
            if process.returncode:
                raise IntegrityError("Existing archive payload cannot be decoded; it will not be trusted")
            return state["bytes"], digest.hexdigest().upper()
        finally:
            if process.poll() is None:
                _stop_process(process)
            reader.join(timeout=10)
            if process.stdout is not None:
                process.stdout.close()


def _archive_payload_valid(toolchain: Toolchain, manifest: Manifest, archive: Path, context: OperationContext,
                           *, checkpoint_out: dict[str, str] | None = None) -> bool:
    """Container updates must not invalidate the immutable compressed-payload checkpoint."""
    if not archive.is_file() or archive.stat().st_size == 0:
        return False
    outer, srep = manifest.stage("outer_7z"), manifest.stage("srep")
    if (outer is None or outer["status"] != "completed" or srep is None or srep["status"] != "completed"
            or not srep["output_sha256"] or outer["input_sha256"] != srep["output_sha256"]):
        return False
    actual = sha256_file(archive, cancel_check=context.check_cancelled)
    for name in ("final_seal", "seal_manifest", "payload_archive_checkpoint", "outer_7z"):
        row = manifest.stage(name)
        if row is not None and row["status"] == "completed" and row["output_sha256"] == actual:
            if checkpoint_out is not None:
                checkpoint_out["stage"] = name
            return True
    # 1.4 changed the container with 7z u without storing its new hash. A successful
    # CRC test alone cannot associate it with this job, so hash the decoded payload.
    try:
        size, digest = _archived_payload_sha256(toolchain, archive, context)
    except IntegrityError:
        return False
    if size != srep["output_size"] or digest != srep["output_sha256"]:
        return False
    started = manifest.stage_start(name="payload_archive_checkpoint", ordinal=55, command=None,
                                   output_name=archive.name)
    manifest.stage_finish("payload_archive_checkpoint", started_ns=started, status="completed", exit_code=0,
                          output_size=archive.stat().st_size, output_sha256=actual)
    if checkpoint_out is not None:
        checkpoint_out["stage"] = "payload_archive_checkpoint"
    return True


def compare_tar_content(manifest: Manifest, tar_path: Path, context: OperationContext | None = None) -> dict[str, int]:
    """Check every original byte and path directly in TAR; avoid a second extracted tree."""
    context = ensure_context(context)
    validate_tar_for_restore(tar_path, context=context)
    rows = {row["path"]: row for row in manifest.entries()}
    root_name = manifest.info()["root_name"]
    seen: set[str] = set()
    checked = 0
    with tarfile.open(tar_path, mode="r|") as archive:
        for member in archive:
            context.check_cancelled()
            name = member.name.rstrip("/")
            if name == root_name:
                relative = "."
            elif name.startswith(root_name + "/"):
                relative = name[len(root_name) + 1:]
            else:
                raise IntegrityError(f"Unexpected TAR root: {name}")
            row = rows.get(relative)
            kind = "dir" if member.isdir() else "file"
            if row is None or relative in seen or row["kind"] != kind:
                raise IntegrityError(f"Unexpected, repeated or changed TAR path: {relative}")
            seen.add(relative)
            if kind == "file":
                if member.size != row["size"]:
                    raise IntegrityError(f"TAR size mismatch: {relative}")
                digest = hashlib.sha256()
                handle = archive.extractfile(member)
                if handle is None:
                    raise IntegrityError(f"Cannot read TAR member: {relative}")
                with handle:
                    while block := handle.read(1024 * 1024):
                        context.check_cancelled()
                        digest.update(block)
                if digest.hexdigest().upper() != row["sha256"]:
                    raise IntegrityError(f"TAR SHA-256 mismatch: {relative}")
                checked += 1
            archive.members.clear()
            context.emit("stage_progress", f"Verified {len(seen)}/{len(rows)} TAR entries without extraction",
                         stage="roundtrip_compare_sha256", completed=len(seen), total=len(rows))
    if seen != set(rows):
        raise IntegrityError("TAR is missing original files or empty directories")
    return {"files_checked": checked, "directories_checked": len(seen) - checked,
            "missing": 0, "extra": 0, "hash_mismatches": 0}


def _roundtrip_verify_resumable(toolchain: Toolchain, manifest: Manifest, archive: Path, job_dir: Path,
                                performance: PerformanceOptions, runner: ProcessRunner,
                                context: OperationContext) -> None:
    roundtrip = job_dir / "roundtrip"
    roundtrip.mkdir(exist_ok=True)
    srep, pcf, tar = (roundtrip / name for name in (PAYLOAD_SREP, PAYLOAD_PCF, PAYLOAD_TAR))
    expected = {}
    for name in ("srep", "precomp", "tar"):
        row = manifest.stage(name)
        if row is None or row["status"] != "completed" or not row["output_sha256"] or not row["output_size"]:
            raise IntegrityError(f"Missing forward integrity evidence for {name}; cannot safely resume verification")
        expected[name] = row

    def valid(stage: str, path: Path, forward: str) -> bool:
        row = manifest.stage(stage)
        return bool(row is not None and row["output_sha256"] == expected[forward]["output_sha256"]
                    and _stage_output_valid(manifest, stage, path, context))

    def confirm(stage: str, forward: str) -> None:
        row = manifest.stage(stage)
        if (row is None or row["output_size"] != expected[forward]["output_size"]
                or row["output_sha256"] != expected[forward]["output_sha256"]):
            raise IntegrityError(f"Reverse {forward} does not match the original forward-stage SHA-256")
        _inject_failure(stage)

    if not valid("roundtrip_restore_precomp", tar, "tar"):
        if not valid("roundtrip_restore_srep", pcf, "precomp"):
            if not valid("roundtrip_extract_7z", srep, "srep"):
                _remove_intermediate(srep, job_dir)
                _require_stage_space(roundtrip, expected["srep"]["output_size"], "roundtrip_extract_7z")
                runner.run(name="roundtrip_extract_7z", ordinal=70, executable=toolchain.seven_zip.path,
                           args=["x", str(archive), PAYLOAD_SREP, f"-o{roundtrip}", "-y"], cwd=job_dir,
                           output_path=srep, space_watch_path=roundtrip)
                confirm("roundtrip_extract_7z", "srep")
            _remove_intermediate(pcf, job_dir)
            # A verified decoded SREP replaces the redundant forward copy.
            _remove_intermediate(job_dir / PAYLOAD_SREP, job_dir)
            _require_stage_space(roundtrip, expected["precomp"]["output_size"], "roundtrip_restore_srep")
            runner.run(name="roundtrip_restore_srep", ordinal=71, executable=toolchain.srep.path,
                       args=[*performance.srep_restore_args(), PAYLOAD_SREP, PAYLOAD_PCF], cwd=roundtrip,
                       input_path=srep, output_path=pcf, space_watch_path=roundtrip)
            confirm("roundtrip_restore_srep", "precomp")
        # The successor is fully hashed before any predecessor/partial output is removed.
        _remove_intermediate(srep, job_dir)
        _remove_intermediate(job_dir / PAYLOAD_SREP, job_dir)
        _remove_intermediate(tar, job_dir)
        _require_stage_space(roundtrip, expected["tar"]["output_size"], "roundtrip_restore_precomp")
        runner.run(name="roundtrip_restore_precomp", ordinal=72, executable=toolchain.precomp.path,
                   args=["-r", PAYLOAD_PCF], cwd=roundtrip, input_path=pcf, output_path=tar,
                   space_watch_path=roundtrip)
        confirm("roundtrip_restore_precomp", "tar")
    _remove_intermediate(pcf, job_dir)
    _remove_intermediate(srep, job_dir)
    _remove_intermediate(job_dir / PAYLOAD_SREP, job_dir)
    started = manifest.stage_start(name="roundtrip_compare_sha256", ordinal=74, command=None,
                                   input_name=tar.name, input_size=expected["tar"]["output_size"],
                                   input_sha256=expected["tar"]["output_sha256"])
    try:
        report = compare_tar_content(manifest, tar, context)
        manifest.set_info("roundtrip_report_json", report)
        # Associate verification with immutable SREP bytes, not the changing 7z metadata.
        manifest.set_info("roundtrip_verified_payload_sha256", expected["srep"]["output_sha256"])
        manifest.stage_finish("roundtrip_compare_sha256", started_ns=started, status="completed", exit_code=0)
        _inject_failure("roundtrip_compare_sha256")
    except Exception as exc:
        manifest.stage_finish("roundtrip_compare_sha256", started_ns=started, status="failed", error=str(exc))
        raise
    safe_remove_tree(roundtrip, job_dir)


def _inject_failure(stage_name: str) -> None:
    if os.environ.get("IMAGE_ARCHIVER_TEST_FAIL_AFTER") == stage_name:
        raise StageError(f"Injected test failure after stage {stage_name}")


def _write_restore_readme(path: Path, info: dict[str, str]) -> None:
    text = f"""ImageArchiver recovery capsule

Archive ID: {info['archive_id']}
Format: {info['archive_format']} {info['archive_format_version']}
Original root: {info['root_name']}

Recommended recovery command:
  ImageArchiver.exe restore <archive.7z> <destination-directory>

Do not try to open payload.srep as a normal image archive. Recovery order is:
7-Zip -> SREP -d -> Precomp -r -> TAR extraction -> SHA-256 verification.
"""
    atomic_write_text(path, text)


def _run_raw(
    executable: Path,
    args: list[str],
    *,
    cwd: Path,
    timeout: int | None = None,
    context: OperationContext | None = None,
    acceptable_exit_codes: tuple[int, ...] = (0,),
    space_watch_paths: tuple[Path, ...] = (),
    minimum_free_bytes: int = 512 * 1024 * 1024,
) -> float:
    elapsed, exit_code, stdout, stderr = run_capture(
        executable, args, cwd=cwd, context=context, timeout=timeout,
        space_watch_paths=space_watch_paths, minimum_free_bytes=minimum_free_bytes,
    )
    if exit_code not in acceptable_exit_codes:
        combined = (stderr + b"\n" + stdout).decode("utf-8", errors="replace")
        compact = " ".join(combined.split())[-1800:]
        raise StageError(f"{executable.name} exited with code {exit_code}: {compact}")
    return elapsed


def _embed_manifest(
    toolchain: Toolchain,
    archive: Path,
    manifest: Path,
    readme: Path,
    cwd: Path,
    context: OperationContext | None = None,
) -> None:
    # 7z u rewrites the entire archive, even when adding only a tiny SQLite file.
    # Put its temporary copy on the explicitly budgeted work volume.
    additional = archive.stat().st_size + manifest.stat().st_size + readme.stat().st_size + 16 * 1024 * 1024
    _require_stage_space(cwd, additional, "archive metadata update (full-container temporary copy)")
    _run_raw(
        toolchain.seven_zip.path,
        ["u", "-t7z", "-mx=0", f"-w{cwd}", archive.name, manifest.name, readme.name],
        cwd=cwd,
        context=context,
        space_watch_paths=(cwd,),
    )


def _test_7z(toolchain: Toolchain, archive: Path, context: OperationContext | None = None) -> None:
    _run_raw(toolchain.seven_zip.path, ["t", str(archive)], cwd=archive.parent, context=context)


def _remove_intermediate(path: Path, job_dir: Path) -> None:
    if path.exists():
        safe_unlink(path, job_dir)


def create_job(
    source: Path,
    output: Path,
    work_root: Path,
    options: PackOptions,
    toolchain: Toolchain,
) -> JobConfig:
    source = normalize_user_path(source).resolve()
    output = resolve_archive_output(source, output)
    work_root = normalize_user_path(work_root).resolve()
    performance = options.performance()
    if options.volume_size_bytes < 0:
        raise ImageArchiverError("Volume size cannot be negative")
    validate_pack_paths(source, output, work_root)
    if output.exists() and not options.overwrite:
        raise UnsafePathError(f"Output already exists; use --overwrite only after confirming the target: {output}")
    if not options.overwrite and any(Path(str(output) + suffix).exists() for suffix in (".catalog.sqlite", ".report.txt", ".sha256")):
        raise UnsafePathError(f"An existing archive delivery/report uses this output name: {output}")
    if options.volume_size_bytes and not options.overwrite:
        descriptor = descriptor_path_for(output)
        first_volume = Path(f"{output}.001")
        if descriptor.exists() or first_volume.exists():
            raise UnsafePathError(
                f"Output delivery volumes already exist; use another target or --overwrite: {descriptor}"
            )
    output.parent.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    source_size = _source_size_quick(source)
    forecast = legacy_space_forecast(source_size, full_verify=options.full_verify,
                                    split_delivery=bool(options.volume_size_bytes))
    required = max(forecast["work_peak_bytes"], 1024 * 1024 * 1024)
    free = shutil.disk_usage(work_root).free
    if free < required:
        raise ImageArchiverError(
            f"Insufficient work space for the legacy planning envelope: {format_bytes(free)} free, "
            f"{format_bytes(required)} estimated. Use bounded block mode or more scratch capacity. "
            "Precomp expansion is data dependent; this estimate is not a completion guarantee."
        )
    archive_id = str(uuid.uuid4())
    job_dir = work_root / f"job-{archive_id}"
    job_dir.mkdir(parents=False, exist_ok=False)
    config = JobConfig(
        archive_id=archive_id,
        source=str(source),
        output=str(output),
        work_root=str(work_root),
        job_dir=str(job_dir),
        options=asdict(options),
    )
    atomic_write_json(job_dir / "job.json", asdict(config))
    manifest = Manifest(job_dir / MANIFEST_NAME)
    manifest.create(archive_id=archive_id, root_name=source.name, options=asdict(options))
    manifest.set_info("legacy_space_forecast_json", forecast)
    manifest.replace_tools(
        toolchain.manifest_records(
            seven_zip_args=performance.seven_zip_args(),
            precomp_args=performance.precomp_args(),
            srep_args=performance.srep_args(),
        )
    )
    return config


def load_job(job_dir: Path) -> JobConfig:
    job_dir = job_dir.resolve()
    config_path = job_dir / "job.json"
    if not config_path.is_file():
        raise UnsafePathError(f"Not an ImageArchiver job directory: {job_dir}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    config = JobConfig(**data)
    if Path(config.job_dir).resolve() != job_dir:
        raise UnsafePathError("Job configuration path does not match the selected resume directory")
    return config


def pack_archive(
    *,
    toolchain: Toolchain,
    source: Path | None = None,
    output: Path | None = None,
    work_root: Path | None = None,
    options: PackOptions | None = None,
    resume_job: Path | None = None,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    if resume_job:
        resume_job = normalize_user_path(resume_job).resolve()
        config = load_job(resume_job)
        lock_output = Path(config.output)
    else:
        if source is None or output is None:
            raise UnsafePathError("pack requires SOURCE and OUTPUT unless --resume-job is used")
        source = normalize_user_path(source).resolve()
        output = resolve_archive_output(source, output)
        lock_output = output
    with ExitStack() as locks:
        locks.enter_context(exclusive_operation_path(lock_output))
        if resume_job:
            locks.enter_context(exclusive_operation_path(resume_job))
        return _pack_archive_locked(toolchain=toolchain, source=source, output=output, work_root=work_root,
                                    options=options, resume_job=resume_job, context=context)


def _pack_archive_locked(
    *, toolchain: Toolchain, source: Path | None, output: Path | None, work_root: Path | None,
    options: PackOptions | None, resume_job: Path | None, context: OperationContext | None,
) -> dict[str, Any]:
    context = ensure_context(context)
    if resume_job:
        config = load_job(resume_job)
        options = PackOptions(**config.options)
    else:
        if source is None or output is None:
            raise UnsafePathError("pack requires SOURCE and OUTPUT unless --resume-job is used")
        output = resolve_archive_output(source, output)
        options = options or PackOptions()
        work_root = normalize_user_path(work_root or default_work_root(output)).resolve()
        config = create_job(source, output, work_root, options, toolchain)
    source_path = Path(config.source)
    output_path = Path(config.output)
    work_root_path = Path(config.work_root)
    job_dir = Path(config.job_dir)
    require_ascii_work_path(job_dir)
    manifest = Manifest(job_dir / MANIFEST_NAME)
    manifest.validate_schema()
    expected_tools = {row["name"]: row["sha256"] for row in manifest.tools()}
    if any(expected_tools.get(row["name"]) != row["sha256"] for row in toolchain.manifest_records()):
        raise IntegrityError("Resume toolchain differs from the job's recorded executable hashes")
    performance = options.performance()
    runner = ProcessRunner(manifest, job_dir, context=context)
    tar_path = job_dir / PAYLOAD_TAR
    pcf_path = job_dir / PAYLOAD_PCF
    srep_path = job_dir / PAYLOAD_SREP
    archive_path = job_dir / WORK_ARCHIVE_NAME
    readme_path = job_dir / RESTORE_README_NAME
    reserve = 512 * 1024 * 1024
    if context.echo:
        print(f"Job directory: {job_dir}", flush=True)
    context.emit(
        "operation_started",
        "Archive job started",
        operation="pack",
        job_dir=str(job_dir),
        effective_parameters=performance.effective_summary(),
    )
    try:
        if manifest.stage("scan") is None or manifest.stage("scan")["status"] != "completed":
            scan_source(
                source_path,
                manifest,
                ntfs_metadata=options.ntfs_metadata,
                include_zone_identifier=options.include_zone_identifier,
                context=context,
            )
            _inject_failure("scan")
        if "parent_catalog_json" not in manifest.info():
            excluded = [work_root_path]
            if output_path.parent != source_path.parent:
                excluded.append(output_path.parent)
            else:
                excluded.extend([output_path, *source_path.parent.glob(output_path.name + ".*")])
            catalog_started = manifest.stage_start(name="parent_catalog", ordinal=15, command=None)
            try:
                capture_parent_catalog(manifest, source_path, excluded=excluded, context=context)
                manifest.stage_finish("parent_catalog", started_ns=catalog_started, status="completed", exit_code=0)
            except Exception as exc:
                manifest.stage_finish("parent_catalog", started_ns=catalog_started, status="failed", error=str(exc))
                raise
        archive_checkpoint: dict[str, str] = {}
        archive_usable = _archive_payload_valid(toolchain, manifest, archive_path, context,
                                               checkpoint_out=archive_checkpoint)
        if not archive_usable and not _stage_output_valid(manifest, "srep", srep_path, context):
            if not _stage_output_valid(manifest, "precomp", pcf_path, context):
                if not _stage_output_valid(manifest, "tar", tar_path, context):
                    verify_source_snapshot(source_path, manifest, context)
                    _remove_intermediate(tar_path, job_dir)
                    runner.run(
                        name="tar",
                        ordinal=20,
                        executable=toolchain.seven_zip.path,
                        args=["a", "-ttar", str(tar_path), "--", source_path.name],
                        cwd=source_path.parent,
                        output_path=tar_path,
                        display_args=["a", "-ttar", PAYLOAD_TAR, "--", source_path.name],
                        space_watch_path=job_dir,
                        minimum_free_bytes=reserve,
                    )
                    try:
                        verify_source_snapshot(source_path, manifest, context)
                    except Exception as exc:
                        recorded_tar = manifest.stage("tar")
                        if recorded_tar is not None:
                            manifest.stage_finish("tar", started_ns=recorded_tar["started_ns"], status="failed", error=str(exc))
                        raise
                    _inject_failure("tar")
                _remove_intermediate(pcf_path, job_dir)
                runner.run(
                    name="precomp",
                    ordinal=30,
                    executable=toolchain.precomp.path,
                    args=[*performance.precomp_args(), PAYLOAD_TAR],
                    cwd=job_dir,
                    input_path=tar_path,
                    output_path=pcf_path,
                    space_watch_path=job_dir,
                    minimum_free_bytes=reserve,
                    # Precomp documents exit 2 as "no streams could be decompressed".
                    # The emitted PCF is still a valid lossless pass-through container.
                    acceptable_exit_codes=(0, 2),
                )
                _inject_failure("precomp")
            # A hashed PCF is a complete reversible successor; release TAR before SREP allocates.
            _remove_intermediate(tar_path, job_dir)
            _remove_intermediate(srep_path, job_dir)
            runner.run(
                name="srep",
                ordinal=40,
                executable=toolchain.srep.path,
                args=[*performance.srep_args(), PAYLOAD_PCF, PAYLOAD_SREP],
                cwd=job_dir,
                input_path=pcf_path,
                output_path=srep_path,
                space_watch_path=job_dir,
                minimum_free_bytes=reserve,
            )
            _inject_failure("srep")
        _remove_intermediate(tar_path, job_dir)
        _remove_intermediate(pcf_path, job_dir)

        if not archive_usable:
            _remove_intermediate(archive_path, job_dir)
            runner.run(
                name="outer_7z",
                ordinal=50,
                executable=toolchain.seven_zip.path,
                args=["a", *performance.seven_zip_args(), WORK_ARCHIVE_NAME, PAYLOAD_SREP],
                cwd=job_dir,
                input_path=srep_path,
                output_path=archive_path,
                space_watch_path=job_dir,
                minimum_free_bytes=reserve,
            )
            _inject_failure("outer_7z")
            _, method_code, method_out, _ = run_capture(
                toolchain.seven_zip.path, ["l", "-slt", "-ba", str(archive_path)],
                cwd=job_dir, context=context, timeout=30,
            )
            methods = sorted({line.split(" = ", 1)[1].strip() for line in method_out.decode("utf-8", errors="replace").splitlines()
                              if line.startswith("Method = ")}) if method_code == 0 else []
            manifest.set_info("container_method", "; ".join(methods) or "unavailable")
            manifest.set_info("archive_status", "payload-compressed")

        if archive_checkpoint.get("stage") != "final_seal":
            # Verification needs only the immutable payload. Defer metadata updates
            # (which require another full archive allocation) until its cache is gone.
            verified_stage = manifest.stage("roundtrip_compare_sha256")
            srep_record = manifest.stage("srep")
            verified_payload = manifest.info().get("roundtrip_verified_payload_sha256")
            already_verified = bool(verified_stage is not None and verified_stage["status"] == "completed"
                                    and srep_record is not None and verified_payload == srep_record["output_sha256"])
            if options.full_verify and not already_verified:
                _roundtrip_verify_resumable(toolchain, manifest, archive_path, job_dir, performance, runner, context)

            manifest.set_info("archive_status", "verified" if options.full_verify else "container-tested")
            _write_restore_readme(readme_path, manifest.info())
            if archive_checkpoint.get("stage") != "seal_manifest":
                seal_started = manifest.stage_start(name="seal_manifest", ordinal=78,
                                                     command=["7z.exe", "u", MANIFEST_NAME, RESTORE_README_NAME])
                try:
                    manifest.finalize_for_embedding()
                    _embed_manifest(toolchain, archive_path, manifest.path, readme_path, job_dir, context)
                    _test_7z(toolchain, archive_path, context)
                    manifest.stage_finish("seal_manifest", started_ns=seal_started, status="completed", exit_code=0,
                                          output_size=archive_path.stat().st_size,
                                          output_sha256=sha256_file(archive_path, cancel_check=context.check_cancelled))
                except Exception as exc:
                    manifest.stage_finish("seal_manifest", started_ns=seal_started, status="failed", error=str(exc))
                    raise
                _inject_failure("seal_manifest")

            final_started = manifest.stage_start(
                name="final_seal", ordinal=80, command=["7z.exe", "u", MANIFEST_NAME, RESTORE_README_NAME]
            )
            try:
                manifest.set_info("archive_status", "verified" if options.full_verify else "container-tested")
                # The embedded snapshot records the sealing operation; the external
                # working journal receives the final container hash only after success.
                manifest.stage_finish("final_seal", started_ns=final_started, status="completed", exit_code=0)
                manifest.finalize_for_embedding()
                _embed_manifest(toolchain, archive_path, manifest.path, readme_path, job_dir, context)
                _test_7z(toolchain, archive_path, context)
                # The final hash lives only in the working journal, outside its own container.
                manifest.stage_finish("final_seal", started_ns=final_started, status="completed", exit_code=0,
                                      output_size=archive_path.stat().st_size, output_sha256=sha256_file(archive_path, cancel_check=context.check_cancelled))
            except Exception as exc:
                manifest.stage_finish("final_seal", started_ns=final_started, status="failed", error=str(exc))
                raise

        previous_publish = manifest.stage("publish")
        replace_own_delivery = False
        publication_marker = job_dir / "publication.json"
        if output_path.exists() and not options.overwrite:
            previous_hash = previous_publish["output_sha256"] if previous_publish is not None and previous_publish["status"] == "completed" else None
            if publication_marker.is_file():
                prepared = json.loads(publication_marker.read_text(encoding="utf-8"))
                if prepared.get("archive_id") == config.archive_id and prepared.get("output") == str(output_path):
                    previous_hash = prepared.get("sha256")
            if not previous_hash or sha256_file(output_path, cancel_check=context.check_cancelled) != previous_hash:
                raise UnsafePathError(f"Output was created or modified by another process; refusing to overwrite: {output_path}")
            replace_own_delivery = True
        publish_started = manifest.stage_start(
            name="publish", ordinal=90, command=None, input_name=archive_path.name, output_name=output_path.name
        )
        partial = output_path.with_name(f"{output_path.name}.partial-{config.archive_id}")
        try:
            if partial.exists():
                partial.unlink()
            _require_stage_space(output_path.parent, archive_path.stat().st_size, "archive publication")
            copy_file_fsynced(archive_path, partial, cancel_check=context.check_cancelled)
            _test_7z(toolchain, partial, context)
            final_hash = sha256_file(partial, cancel_check=context.check_cancelled)
            final_size = partial.stat().st_size
            # The prepared marker closes the crash gap between the atomic rename
            # and the SQLite/sidecar commits; resume can prove it owns this output.
            atomic_write_json(publication_marker, {"archive_id": config.archive_id, "output": str(output_path),
                                                   "sha256": final_hash, "bytes": final_size, "state": "prepared"})
            if options.overwrite or replace_own_delivery:
                os.replace(partial, output_path)
            elif os.name == "nt":
                os.rename(partial, output_path)  # Windows rename fails atomically if another file appeared.
            else:
                os.link(partial, output_path)
                partial.unlink()
            sidecar = Path(str(output_path) + ".sha256")
            atomic_write_text(sidecar, f"{final_hash}  {output_path.name}\n")
            manifest.stage_finish(
                "publish",
                started_ns=publish_started,
                status="completed",
                output_size=final_size,
                output_sha256=final_hash,
                exit_code=0,
            )
            atomic_write_json(publication_marker, {"archive_id": config.archive_id, "output": str(output_path),
                                                   "sha256": final_hash, "bytes": final_size, "state": "published"})
        except Exception as exc:
            manifest.stage_finish("publish", started_ns=publish_started, status="failed", error=str(exc))
            if partial.exists():
                partial.unlink()
            raise
        result = {
            "archive": str(output_path),
            "sha256": final_hash,
            "bytes": final_size,
            "job_dir": str(job_dir),
            "full_verify": options.full_verify,
            "effective_parameters": performance.effective_summary(),
            "container_method": manifest.info().get("container_method", "unavailable"),
        }
        if options.volume_size_bytes:
            volume_result = split_archive(
                output_path,
                options.volume_size_bytes,
                context=context,
                remove_monolith=True,
                overwrite=options.overwrite,
            )
            result.update(volume_result)
        result.update(write_delivery_report(manifest, output_path, result, context))
        if not options.keep_work:
            safe_remove_tree(job_dir, work_root_path)
            result["job_dir"] = None
        context.emit("operation_completed", "Archive job completed", operation="pack", result=result)
        return result
    except Exception as exc:
        manifest.event("error", "pack failed", {"error": str(exc)})
        raise StageError(f"{exc}\nResume with: pack --resume-job \"{job_dir}\"") from exc


def _validate_relative_manifest_path(value: str) -> Path:
    pure = PurePosixPath(value)
    if (not value or value in (".", "..") or "\\" in value or pure.as_posix() != value or pure.is_absolute()
            or any(part in (".", "..") or part.endswith((".", " "))
                   or any(ord(c) < 32 or c in ':<>"|?*' for c in part)
                   or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part)
                   for part in pure.parts)):
        raise IntegrityError(f"Unsafe path in manifest: {value}")
    return Path(*pure.parts)


def compare_tree(
    manifest: Manifest,
    restored_root: Path,
    context: OperationContext | None = None,
) -> dict[str, int]:
    context = ensure_context(context)
    if not restored_root.is_dir():
        raise IntegrityError(f"Restored root is missing: {restored_root}")
    expected_files: set[str] = set()
    expected_dirs: set[str] = set()
    checked = 0
    rows = manifest.entries()
    context.emit("stage_started", "Comparing restored tree and SHA-256 values", stage="compare", ordinal=74)
    for index, row in enumerate(rows, 1):
        context.check_cancelled()
        relative = row["path"]
        relative_path = Path() if relative == "." else _validate_relative_manifest_path(relative)
        target = restored_root / relative_path
        if row["kind"] == "dir":
            expected_dirs.add(relative)
            if not target.is_dir():
                raise IntegrityError(f"Missing restored directory: {relative}")
            continue
        expected_files.add(relative)
        if not target.is_file():
            raise IntegrityError(f"Missing restored file: {relative}")
        if target.stat().st_size != row["size"]:
            raise IntegrityError(f"Size mismatch: {relative}")
        if sha256_file(target, cancel_check=context.check_cancelled) != row["sha256"]:
            raise IntegrityError(f"SHA-256 mismatch: {relative}")
        checked += 1
        if index == len(rows) or index % 25 == 0:
            context.emit(
                "stage_progress",
                f"Compared {index}/{len(rows)} entries",
                stage="compare",
                ordinal=74,
                completed=index,
                total=len(rows),
            )
    actual_files: set[str] = set()
    actual_dirs: set[str] = {"."}
    for path in restored_root.rglob("*"):
        relative = path.relative_to(restored_root).as_posix()
        if path.is_file():
            actual_files.add(relative)
        elif path.is_dir():
            actual_dirs.add(relative)
    extra_files = actual_files - expected_files
    extra_dirs = actual_dirs - expected_dirs
    if extra_files or extra_dirs:
        raise IntegrityError(
            f"Unexpected restored paths: files={sorted(extra_files)[:5]}, directories={sorted(extra_dirs)[:5]}"
        )
    report = {
        "files_checked": checked,
        "directories_checked": len(expected_dirs),
        "missing": 0,
        "extra": 0,
        "hash_mismatches": 0,
    }
    context.emit("stage_completed", "Restored tree comparison passed", stage="compare", ordinal=74)
    return report


def _extract_manifest(
    toolchain: Toolchain,
    archive: Path,
    destination: Path,
    context: OperationContext | None = None,
) -> Manifest:
    destination.mkdir(parents=True, exist_ok=True)
    _run_raw(
        toolchain.seven_zip.path,
        ["x", str(archive), MANIFEST_NAME, f"-o{destination}", "-y"],
        cwd=archive.parent,
        context=context,
    )
    manifest = Manifest(destination / MANIFEST_NAME)
    if not manifest.path.is_file():
        raise IntegrityError(f"Archive does not contain {MANIFEST_NAME}")
    manifest.validate_schema()
    manifest.finalize_for_embedding()
    return manifest


def _reverse_archive_raw(
    toolchain: Toolchain,
    archive: Path,
    work_dir: Path,
    restore_destination: Path,
    *,
    performance: PerformanceOptions | None = None,
    context: OperationContext | None = None,
) -> None:
    context = ensure_context(context)
    performance = performance or PerformanceOptions()
    work_dir.mkdir(parents=True, exist_ok=True)
    restore_destination.mkdir(parents=True, exist_ok=True)
    space_watch_paths = (work_dir, restore_destination)
    context.emit("stage_started", "Extracting SREP payload", stage="restore_extract_7z", ordinal=70)
    _run_raw(
        toolchain.seven_zip.path,
        ["x", str(archive), PAYLOAD_SREP, f"-o{work_dir}", "-y"],
        cwd=archive.parent,
        context=context,
        space_watch_paths=space_watch_paths,
    )
    context.emit("stage_completed", "SREP payload extracted", stage="restore_extract_7z", ordinal=70)
    context.emit("stage_started", "Restoring SREP stream", stage="restore_srep", ordinal=75)
    _run_raw(
        toolchain.srep.path,
        [*performance.srep_restore_args(), PAYLOAD_SREP, PAYLOAD_PCF],
        cwd=work_dir,
        context=context,
        space_watch_paths=space_watch_paths,
    )
    context.emit("stage_completed", "SREP stream restored", stage="restore_srep", ordinal=75)
    context.emit("stage_started", "Restoring Precomp stream", stage="restore_precomp", ordinal=80)
    _run_raw(toolchain.precomp.path, ["-r", PAYLOAD_PCF], cwd=work_dir, context=context,
             space_watch_paths=space_watch_paths)
    context.emit("stage_completed", "Precomp stream restored", stage="restore_precomp", ordinal=80)
    context.emit("stage_started", "Extracting TAR tree", stage="restore_tar", ordinal=84)
    validate_tar_for_restore(work_dir / PAYLOAD_TAR, context=context)
    _run_raw(
        toolchain.seven_zip.path,
        ["x", PAYLOAD_TAR, f"-o{restore_destination}", "-y"],
        cwd=work_dir,
        context=context,
        space_watch_paths=space_watch_paths,
    )
    context.emit("stage_completed", "TAR tree extracted", stage="restore_tar", ordinal=84)


def _check_sidecar(archive: Path) -> dict[str, Any]:
    sidecar = Path(str(archive) + ".sha256")
    if not sidecar.is_file():
        return {"present": False, "match": None}
    expected = sidecar.read_text(encoding="utf-8").split()[0].upper()
    actual = sha256_file(archive)
    if expected != actual:
        raise IntegrityError(f"Archive SHA-256 sidecar mismatch: expected {expected}, got {actual}")
    return {"present": True, "match": True, "sha256": actual}


def inspect_archive(
    toolchain: Toolchain,
    archive: Path,
    work_root: Path,
    *,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    context = ensure_context(context)
    archive = normalize_user_path(archive).resolve()
    work_root = normalize_user_path(work_root).resolve()
    require_ascii_work_path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    with materialized_archive(archive, work_root, context=context) as concrete:
        temp = work_root / f"inspect-{uuid.uuid4()}"
        temp.mkdir(parents=True, exist_ok=False)
        try:
            manifest = _extract_manifest(toolchain, concrete, temp, context)
            result = manifest.summary()
            result["container"] = {
                "path": str(archive),
                "bytes": concrete.stat().st_size,
                "materialized_bytes": concrete.stat().st_size,
                "is_volume_set": archive != concrete,
            }
            result["sidecar"] = _check_sidecar(concrete)
            return result
        finally:
            safe_remove_tree(temp, work_root)


def verify_archive(
    toolchain: Toolchain,
    archive: Path,
    work_root: Path,
    *,
    full: bool,
    performance: PerformanceOptions | None = None,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    context = ensure_context(context)
    archive = normalize_user_path(archive).resolve()
    work_root = normalize_user_path(work_root).resolve()
    require_ascii_work_path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    with materialized_archive(archive, work_root, context=context) as concrete:
        context.emit("operation_started", "Archive verification started", operation="verify")
        _test_7z(toolchain, concrete, context)
        sidecar = _check_sidecar(concrete)
        temp = work_root / f"verify-{uuid.uuid4()}"
        temp.mkdir(parents=True, exist_ok=False)
        try:
            manifest = _extract_manifest(toolchain, concrete, temp / "manifest", context)
            report: dict[str, Any] = {
                "archive": str(archive),
                "quick_test": "passed",
                "sidecar": sidecar,
                "manifest": manifest.entry_summary(),
                "full_test": "not-requested",
            }
            if full:
                restore = temp / "restored"
                _reverse_archive_raw(
                    toolchain,
                    concrete,
                    temp / "reverse",
                    restore,
                    performance=performance,
                    context=context,
                )
                root_name = manifest.info()["root_name"]
                report["roundtrip"] = compare_tree(manifest, restore / root_name, context)
                report["full_test"] = "passed"
            context.emit("operation_completed", "Archive verification passed", operation="verify", result=report)
            return report
        finally:
            safe_remove_tree(temp, work_root)


def validate_manifest_streams(manifest: Manifest) -> list:
    entries = {row["path"]: row for row in manifest.entries()}
    streams = manifest.streams()
    for row in streams:
        validate_stream_name(row["name"])
        if row["entry_path"] not in entries or entries[row["entry_path"]]["kind"] != "file":
            raise IntegrityError("NTFS stream refers to a missing/non-file manifest entry")
        if len(row["data"]) != row["size"] or sha256_bytes(bytes(row["data"])) != row["sha256"]:
            raise IntegrityError("NTFS stream size/hash mismatch")
    return streams


def _apply_manifest_metadata(
    manifest: Manifest,
    root: Path,
    *,
    restore_ads: bool,
    restore_acl: bool,
    context: OperationContext | None = None,
) -> list[str]:
    context = ensure_context(context)
    warnings: list[str] = []
    stream_rows = validate_manifest_streams(manifest) if restore_ads else []
    for row in stream_rows:
        context.check_cancelled()
        relative = Path() if row["entry_path"] == "." else _validate_relative_manifest_path(row["entry_path"])
        target = root / relative
        data = bytes(row["data"])
        if sha256_bytes(data) != row["sha256"]:
            raise IntegrityError(f"Stored ADS checksum mismatch: {row['entry_path']}:{row['name']}")
        write_named_stream(target, row["name"], data)
    rows = manifest.entries()
    file_rows = [row for row in rows if row["kind"] == "file"]
    dir_rows = sorted(
        [row for row in rows if row["kind"] == "dir"],
        key=lambda row: len(PurePosixPath(row["path"]).parts),
        reverse=True,
    )
    metadata_rows = [*file_rows, *dir_rows]
    context.emit("stage_started", "Restoring NTFS metadata", stage="metadata", ordinal=85)
    for index, row in enumerate(metadata_rows, 1):
        context.check_cancelled()
        relative = Path() if row["path"] == "." else _validate_relative_manifest_path(row["path"])
        warnings.extend(
            restore_ntfs_metadata(
                root / relative,
                kind=row["kind"],
                creation_ns=row["creation_ns"],
                access_ns=row["access_ns"],
                mtime_ns=row["mtime_ns"],
                attributes=row["attributes"],
                dacl_sddl=row["dacl_sddl"],
                restore_acl=restore_acl,
            )
        )
        if index == len(metadata_rows) or index % 25 == 0:
            context.emit(
                "stage_progress",
                f"Restored metadata {index}/{len(metadata_rows)}",
                stage="metadata",
                ordinal=85,
                completed=index,
                total=len(metadata_rows),
            )
    context.emit("stage_completed", "NTFS metadata restoration completed", stage="metadata", ordinal=85)
    return warnings


def restore_archive(
    toolchain: Toolchain,
    archive: Path,
    destination: Path,
    work_root: Path,
    *,
    restore_ads: bool,
    restore_acl: bool,
    performance: PerformanceOptions | None = None,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    destination = normalize_user_path(destination).resolve()
    with exclusive_operation_path(destination):
        return _restore_archive_locked(toolchain, archive, destination, work_root,
                                       restore_ads=restore_ads, restore_acl=restore_acl,
                                       performance=performance, context=context)


def _restore_archive_locked(
    toolchain: Toolchain, archive: Path, destination: Path, work_root: Path, *,
    restore_ads: bool, restore_acl: bool, performance: PerformanceOptions | None = None,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    context = ensure_context(context)
    archive = normalize_user_path(archive).resolve()
    destination = destination.resolve()
    work_root = normalize_user_path(work_root).resolve()
    require_ascii_work_path(work_root)
    if destination == work_root or is_relative_to(destination, work_root) or is_relative_to(work_root, destination):
        raise UnsafePathError("Restore destination and work directory must be separate, non-nested paths")
    destination.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    with materialized_archive(archive, work_root, context=context) as concrete:
        context.emit("operation_started", "Archive restoration started", operation="restore")
        _test_7z(toolchain, concrete, context)
        _check_sidecar(concrete)
        temp = work_root / f"restore-{uuid.uuid4()}"
        staging = destination / f".ImageArchiverRestore-{uuid.uuid4()}"
        temp.mkdir(parents=True, exist_ok=False)
        staging.mkdir(parents=False, exist_ok=False)
        try:
            manifest = _extract_manifest(toolchain, concrete, temp / "manifest", context)
            root_name = manifest.info()["root_name"]
            if Path(root_name).name != root_name or root_name in {".", ".."}:
                raise IntegrityError(f"Unsafe root name in manifest: {root_name}")
            final_root = destination / root_name
            if final_root.exists():
                raise UnsafePathError(f"Restore target already exists: {final_root}")
            _reverse_archive_raw(
                toolchain,
                concrete,
                temp / "reverse",
                staging,
                performance=performance,
                context=context,
            )
            staged_root = staging / root_name
            report = compare_tree(manifest, staged_root, context)
            warnings = _apply_manifest_metadata(
                manifest,
                staged_root,
                restore_ads=restore_ads,
                restore_acl=restore_acl,
                context=context,
            )
            if os.name == "nt":
                os.rename(staged_root, final_root)  # Refuse even a competing empty directory.
            else:
                if final_root.exists():
                    raise UnsafePathError(f"Restore target appeared during restoration: {final_root}")
                os.rename(staged_root, final_root)
            staging.rmdir()
            result = {"restored_root": str(final_root), "integrity": report, "metadata_warnings": warnings}
            context.emit("operation_completed", "Archive restoration passed", operation="restore", result=result)
            return result
        finally:
            if staging.exists():
                safe_remove_tree(staging, destination)
            safe_remove_tree(temp, work_root)


def benchmark_source(
    toolchain: Toolchain,
    source: Path,
    output_dir: Path,
    work_root: Path,
    *,
    performance: PerformanceOptions | None = None,
    context: OperationContext | None = None,
) -> dict[str, Any]:
    context = ensure_context(context)
    performance = performance or PerformanceOptions()
    performance.validate()
    source = normalize_user_path(source).resolve()
    output_dir = normalize_user_path(output_dir).resolve()
    work_root = normalize_user_path(work_root).resolve()
    if not source.is_dir():
        raise UnsafePathError(f"Source directory does not exist: {source}")
    validate_pack_paths(source, output_dir / "benchmark-report.json", work_root)
    require_ascii_work_path(work_root)
    benchmark_names = ("tar-only.7z", "tar-srep.7z", "precomp-only.7z", "full-chain.7z", "benchmark.json")
    if any((output_dir / name).exists() for name in benchmark_names):
        raise UnsafePathError("Benchmark results already exist; choose a new results directory")
    output_dir.mkdir(parents=True, exist_ok=True)
    job = work_root / f"benchmark-{uuid.uuid4()}"
    job.mkdir(parents=True, exist_ok=False)
    original = _source_size_quick(source)
    results: list[dict[str, Any]] = []

    def run(
        name: str,
        executable: Path,
        args: list[str],
        cwd: Path,
        output: Path,
        *,
        acceptable_exit_codes: tuple[int, ...] = (0,),
    ) -> float:
        if context.echo:
            print(f"benchmark: {name} ...", flush=True)
        context.emit("stage_started", f"Benchmark: {name}", stage=name, ordinal=50)
        elapsed = _run_raw(
            executable,
            args,
            cwd=cwd,
            context=context,
            acceptable_exit_codes=acceptable_exit_codes,
        )
        if not output.is_file():
            raise StageError(f"Benchmark stage did not create {output}")
        context.emit("stage_completed", f"Benchmark route completed: {name}", stage=name, ordinal=50)
        return elapsed

    def record(name: str, archive_path: Path, seconds: float) -> None:
        target = output_dir / archive_path.name
        copy_file_fsynced(archive_path, target, exclusive=True)
        _test_7z(toolchain, target, context)
        results.append(
            {
                "name": name,
                "archive": str(target),
                "bytes": target.stat().st_size,
                "ratio_percent": round(target.stat().st_size * 100 / original, 3) if original else 0,
                "seconds": round(seconds, 3),
                "sha256": sha256_file(target),
            }
        )

    try:
        tar = job / PAYLOAD_TAR
        tar_seconds = run(
            "tar",
            toolchain.seven_zip.path,
            ["a", "-ttar", str(tar), "--", source.name],
            source.parent,
            tar,
        )
        tar_7z = job / "tar-only.7z"
        seconds = run(
            "tar -> 7z",
            toolchain.seven_zip.path,
            ["a", *performance.seven_zip_args(), tar_7z.name, tar.name],
            job,
            tar_7z,
        )
        record("tar_7z", tar_7z, tar_seconds + seconds)

        raw_srep = job / "tar.srep"
        srep_seconds = run(
            "tar -> srep",
            toolchain.srep.path,
            [*performance.srep_args(), tar.name, raw_srep.name],
            job,
            raw_srep,
        )
        raw_srep_7z = job / "tar-srep.7z"
        seconds = run(
            "tar -> srep -> 7z",
            toolchain.seven_zip.path,
            ["a", *performance.seven_zip_args(), raw_srep_7z.name, raw_srep.name],
            job,
            raw_srep_7z,
        )
        record("tar_srep_7z", raw_srep_7z, tar_seconds + srep_seconds + seconds)

        pcf = job / PAYLOAD_PCF
        precomp_seconds = run(
            "tar -> precomp",
            toolchain.precomp.path,
            [*performance.precomp_args(), tar.name],
            job,
            pcf,
            acceptable_exit_codes=(0, 2),
        )
        pcf_7z = job / "precomp-only.7z"
        seconds = run(
            "tar -> precomp -> 7z",
            toolchain.seven_zip.path,
            ["a", *performance.seven_zip_args(), pcf_7z.name, pcf.name],
            job,
            pcf_7z,
        )
        record("tar_precomp_7z", pcf_7z, tar_seconds + precomp_seconds + seconds)

        pcf_srep = job / PAYLOAD_SREP
        pcf_srep_seconds = run(
            "tar -> precomp -> srep",
            toolchain.srep.path,
            [*performance.srep_args(), pcf.name, pcf_srep.name],
            job,
            pcf_srep,
        )
        full = job / "full-chain.7z"
        seconds = run(
            "full chain",
            toolchain.seven_zip.path,
            ["a", *performance.seven_zip_args(), full.name, pcf_srep.name],
            job,
            full,
        )
        record("tar_precomp_srep_7z", full, tar_seconds + precomp_seconds + pcf_srep_seconds + seconds)
        report = {
            "source": str(source),
            "source_bytes": original,
            "created_ns": time.time_ns(),
            "results": results,
        }
        atomic_write_json(output_dir / "benchmark.json", report)
        return report
    finally:
        safe_remove_tree(job, work_root)
