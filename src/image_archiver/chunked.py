"""Format 2: immutable, independently verified blocks and a sealed SQLite manifest.

The .iar directory is ONE delivery set. No byte-stream splicing across volumes,
no mutable 7z metadata updates, and no original files are removed.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import time
import uuid
from contextlib import ExitStack, closing
from dataclasses import asdict
from pathlib import Path, PurePosixPath

from .errors import ImageArchiverError, IntegrityError, ResourceLimitError, UnsafePathError
from .block_scheduler import worker_policy, reserve_batch, ordered_batch
from .inventory import capture_parent_catalog
from .manifest import Manifest
from .ntfs import is_reparse_point, set_file_attributes, write_named_stream
from .operation import OperationCancelled, OperationContext, ensure_context
from .paths import normalize_user_path
from .performance import PerformanceOptions, resource_snapshot
from .recognizable import FIDELITY_PROFILES, prepare_recognizable_source, validate_fidelity_mode
from .resource_mode import ResourceModeController, validate_resource_mode
from .pipeline import (scan_source, verify_source_snapshot, _apply_manifest_metadata,
                       _validate_relative_manifest_path, compare_tree, _inject_failure, validate_manifest_streams)
from .runner import ProcessRunner, run_capture
from .storage import MIB, GIB, RESERVE, choose_cache, delivery_budget, space_plan, volume_key, scratch_budget
from .util import (atomic_write_json, atomic_write_text, copy_file_fsynced, exclusive_operation_path,
                   format_bytes, is_relative_to, require_ascii_work_path, safe_remove_tree,
                   sha256_file, validate_pack_paths)

FORMAT = "image-archiver-blocks"
FORMAT_VERSION = 2
INDEX = "archive.json"
BUFFER = MIB
VIDEO_SUFFIXES = frozenset({".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".flv", ".mpeg", ".mpg", ".mts", ".m2ts", ".ts", ".3gp"})
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".jxl", ".raw", ".dng"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks(id INTEGER PRIMARY KEY, raw_bytes INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', record_json TEXT);
CREATE TABLE IF NOT EXISTS segments(id INTEGER PRIMARY KEY, block_id INTEGER NOT NULL,
 path TEXT NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
 FOREIGN KEY(block_id) REFERENCES blocks(id), FOREIGN KEY(path) REFERENCES entries(path));
CREATE INDEX IF NOT EXISTS segments_block ON segments(block_id,id);
"""


def resolve_bundle_output(source: Path, value: Path | str) -> Path:
    raw = str(value).strip().strip("\"'")
    path = normalize_user_path(value).resolve()
    if (path.is_dir() and path.suffix.lower() != ".iar") or not path.suffix or raw.endswith(("/", "\\")):
        path = path / (source.name + ".iar")
    elif path.suffix.lower() != ".iar":
        # GUI/CLI 1.x output helpers may already have supplied .7z.
        path = path.with_suffix(".iar") if path.suffix.lower() == ".7z" else Path(str(path) + ".iar")
    return path


def bundle_root(value: Path) -> Path | None:
    path = normalize_user_path(value).resolve()
    if path.is_dir() and (path / INDEX).is_file():
        return path
    if path.name == INDEX and path.is_file():
        return path.parent
    return None


def _rows(manifest: Manifest, table: str, block: int | None = None) -> list[dict]:
    with manifest.session() as db:
        if table == "blocks":
            return [dict(r) for r in db.execute("SELECT * FROM blocks ORDER BY id")]
        return [dict(r) for r in db.execute("SELECT * FROM segments WHERE block_id=? ORDER BY id", (block,))]


def _small_json(path: Path) -> dict:
    if path.stat().st_size > 4 * MIB:
        raise IntegrityError(f"Oversized control file: {path.name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise IntegrityError(f"Invalid control file: {path.name}")
    return data


def _entry_path(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value or any(ord(c) < 32 for c in value):
        raise IntegrityError("Unsafe manifest path")
    pure = PurePosixPath(value)
    if pure.as_posix() != value or value in (".", "..") or pure.is_absolute():
        raise IntegrityError("Noncanonical manifest path")
    for component in pure.parts:
        base = component.split(".")[0].upper()
        if (component in (".", "..") or component.endswith((" ", ".")) or any(c in component for c in ':<>"|?*')
            or base in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}):
            raise IntegrityError("Unsupported/unsafe Windows filename in manifest")
    return Path(*pure.parts)


def _staged_path(root: Path, name: str) -> Path:
    path = root / _entry_path(name)
    for candidate in [root.parent, root, *list(path.parents)[:len(path.relative_to(root).parts)-1], path]:
        if candidate.exists() and is_reparse_point(candidate.stat(follow_symlinks=False)):
            raise UnsafePathError("Restore staging contains a reparse point; no files were followed")
    return path


def _validate_path_index(manifest: Manifest) -> None:
    rows = {row["path"]: dict(row) for row in manifest.entries()}
    folded = set()
    if rows.get(".", {}).get("kind") != "dir":
        raise IntegrityError("Missing root directory in manifest")
    for name, row in rows.items():
        if name != ".":
            _entry_path(name)
            parent = str(PurePosixPath(name).parent)
            if parent not in rows or rows[parent]["kind"] != "dir":
                raise IntegrityError("Manifest path has no directory parent")
        if name.casefold() in folded:
            raise IntegrityError("Case-colliding paths cannot be restored reliably on Windows")
        folded.add(name.casefold())
    validate_manifest_streams(manifest)


def _make_segments(source: Path, manifest: Manifest, chunk_bytes: int, similarity: bool,
                   context: OperationContext, media_policy: str = "mixed") -> None:
    """One bounded read fixes both whole-file and per-segment hashes before capture."""
    files = [dict(row) for row in manifest.entries() if row["kind"] == "file"]
    if similarity:
        from .similarity import order_entries
        files = order_entries(source, files, context=context)
    if media_policy == "separate":
        # Stable grouping retains similarity order WITHIN each group. This is
        # extension-based routing, not media decoding or content identification.
        files.sort(key=lambda row: _media_group(row["path"]))
    block_id, segment_id, used, segment_count = 1, 1, 0, 0
    context.emit("stage_started", "建立分块及文件片段校验索引", stage="block_index")
    with manifest.session() as db:
        db.executescript(SCHEMA)
        db.execute("DELETE FROM segments")
        db.execute("DELETE FROM blocks")
        db.execute("INSERT INTO blocks(id,raw_bytes) VALUES(1,0)")
        last_group = None
        for index, entry in enumerate(files, 1):
            context.check_cancelled()
            whole = hashlib.sha256()
            offset = 0
            group = _media_group(entry["path"])
            if media_policy == "separate" and entry["size"] and used and last_group is not None and group != last_group:
                db.execute("UPDATE blocks SET raw_bytes=? WHERE id=?", (used, block_id))
                block_id += 1
                used, segment_count = 0, 0
                db.execute("INSERT INTO blocks(id,raw_bytes) VALUES(?,0)", (block_id,))
            if entry["size"]:
                last_group = group
            path = source / _validate_relative_manifest_path(entry["path"])
            before = path.stat(follow_symlinks=False)
            if is_reparse_point(before) or before.st_size != entry["size"]:
                raise IntegrityError(f"Source changed: {path}")
            with path.open("rb") as handle:
                while offset < entry["size"]:
                    if used == chunk_bytes or segment_count >= 32768:
                        db.execute("UPDATE blocks SET raw_bytes=? WHERE id=?", (used, block_id))
                        block_id += 1
                        used = 0
                        segment_count = 0
                        db.execute("INSERT INTO blocks(id,raw_bytes) VALUES(?,0)", (block_id,))
                    length = min(entry["size"] - offset, chunk_bytes - used)
                    digest = hashlib.sha256()
                    remaining = length
                    while remaining:
                        context.check_cancelled()
                        data = handle.read(min(BUFFER, remaining))
                        if not data:
                            raise IntegrityError(f"Source truncated: {path}")
                        digest.update(data)
                        whole.update(data)
                        remaining -= len(data)
                    db.execute("INSERT INTO segments VALUES(?,?,?,?,?,?)",
                               (segment_id, block_id, entry["path"], offset, length, digest.hexdigest().upper()))
                    segment_id += 1
                    segment_count += 1
                    offset += length
                    used += length
                if handle.read(1):
                    raise IntegrityError(f"Source grew: {path}")
            if whole.hexdigest().upper() != entry["sha256"] or path.stat().st_mtime_ns != entry["mtime_ns"]:
                raise IntegrityError(f"Source changed after scan: {path}")
            context.emit("stage_progress", f"片段索引 {index}/{len(files)}", stage="block_index", completed=index, total=len(files))
        db.execute("UPDATE blocks SET raw_bytes=? WHERE id=?", (used, block_id))
        db.execute("INSERT OR REPLACE INTO archive_info VALUES('block_index_complete','true')")
    context.emit("stage_completed", f"分块索引完成：{block_id} 块", stage="block_index")


def _media_group(path: str) -> int:
    suffix = Path(path).suffix.lower()
    return 0 if suffix in IMAGE_SUFFIXES else 1 if suffix in VIDEO_SUFFIXES else 2


def _cleanup_tree(path: Path, parent: Path, context: OperationContext) -> None:
    """Bounded sharing-violation retry, never an unbounded UI/cleanup hang."""
    for attempt in range(4):
        try:
            safe_remove_tree(path, parent)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 3:
                raise ImageArchiverError(f"Temporary cleanup could not finish; files retained at {path}: {exc}") from exc
            context.emit("warning", "暂存目录仍被占用，正在有限重试清理", path=str(path), retry=attempt + 1)
            time.sleep(0.15 * (attempt + 1))


def _merge_journal(source: Manifest, target: Manifest) -> None:
    """Called only after the owning worker exited, from the coordinator thread."""
    with source.session() as src, target.session() as dst:
        for table in ("stages", "events"):
            columns = [row[1] for row in src.execute(f"PRAGMA table_info({table})") if not (table == "events" and row[1] == "id")]
            values = list(src.execute(f"SELECT {','.join(columns)} FROM {table}"))
            dst.executemany(f"INSERT OR REPLACE INTO {table}({','.join(columns)}) VALUES({','.join('?' for _ in columns)})", values)


class _SegmentReader:
    def __init__(self, handle, length, context):
        self.handle, self.remaining, self.context = handle, length, context
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        self.context.check_cancelled()
        size = self.remaining if size < 0 else min(size, self.remaining)
        data = self.handle.read(size)
        self.remaining -= len(data)
        self.digest.update(data)
        return data


def _capture_tar(source: Path, rows: list[dict], target: Path, context: OperationContext) -> dict:
    with target.open("xb") as output:
        with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for row in rows:
                path = source / _validate_relative_manifest_path(row["path"])
                if is_reparse_point(path.stat(follow_symlinks=False)):
                    raise IntegrityError(f"Source became a reparse point: {path}")
                with path.open("rb") as handle:
                    handle.seek(row["offset"])
                    reader = _SegmentReader(handle, row["size"], context)
                    member = tarfile.TarInfo(f"objects/{row['id']:012d}")
                    member.size = row["size"]
                    member.mode = 0o600
                    archive.addfile(member, reader)
                    if reader.remaining or reader.digest.hexdigest().upper() != row["sha256"]:
                        raise IntegrityError(f"Source bytes changed during capture: {row['path']}")
        output.flush()
        os.fsync(output.fileno())
    return {"bytes": target.stat().st_size, "sha256": sha256_file(target, cancel_check=context.check_cancelled)}


def _part_name(block_id: int) -> str:
    return f"{block_id:08d}.7z"


def _run(runner: ProcessRunner, name: str, exe: Path, args: list[str], cwd: Path,
         source: Path | None, output: Path | None, cap: int | None = None,
         codes=(0,)):
    return runner.run(name=name, ordinal=30, executable=exe, args=args, cwd=cwd,
                      input_path=source, output_path=output, space_watch_path=cwd,
                      minimum_free_bytes=RESERVE, maximum_output_bytes=cap,
                      acceptable_exit_codes=codes)


def _hash_record(path: Path, context: OperationContext) -> dict:
    return {"bytes": path.stat().st_size, "sha256": sha256_file(path, cancel_check=context.check_cancelled)}


def _stage_record(stage) -> dict:
    return {"bytes": stage.output_size, "sha256": stage.output_sha256}


def _decoder_dictionary(method: str) -> int:
    result = 0
    for digits, suffix in re.findall(r"LZMA2:(\d+)([kmg]?)", method, re.I):
        number = int(digits)
        if suffix:
            size = number * 1024 ** {"k": 1, "m": 2, "g": 3}[suffix.lower()]
        else:
            if number > 32:
                raise IntegrityError("Invalid decoder dictionary descriptor")
            size = 1 << number
        result = max(result, size)
    return result


def _check_file(path: Path, record: dict, context: OperationContext) -> None:
    if not path.is_file() or is_reparse_point(path.stat(follow_symlinks=False)):
        raise IntegrityError(f"Missing or unsafe file: {path}")
    if path.stat().st_size != record["bytes"] or sha256_file(path, cancel_check=context.check_cancelled) != record["sha256"]:
        raise IntegrityError(f"SHA-256 mismatch: {path}")


def _decode_part(chain, part: Path, record: dict, work: Path, journal: Manifest,
                 performance: PerformanceOptions, context: OperationContext, prefix: str) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    local = work / "block.7z"
    copy_file_fsynced(part, local, cancel_check=context.check_cancelled, exclusive=True)
    _check_file(local, record["archive"], context)
    decoder = _decoder_dictionary(record.get("container_method", ""))
    if decoder and resource_snapshot().available_memory_mb * MIB < decoder + 256 * MIB:
        raise ImageArchiverError("Available RAM is below the recorded decoder dictionary plus safety allowance; release memory or restore on a larger-memory host")
    runner = ProcessRunner(journal, work, context=context)
    recipe = record["recipe"]
    payload_name = "payload.srep" if recipe == "tar-precomp-srep-7z" else "payload.tar"
    payload = work / payload_name
    # Extract exactly one fixed member. Never trust archive-supplied paths.
    payload_record = record["srep"] if recipe == "tar-precomp-srep-7z" else record["tar"]
    _run(runner, prefix + "extract_7z", chain.seven_zip.path,
         ["e", local.name, payload_name, "-y", "-o.", *([f"-mmt={performance.cpu_threads}"] if performance.cpu_threads else [])], work, local, payload, payload_record["bytes"])
    _check_file(payload, payload_record, context)
    local.unlink()
    if recipe == "tar-precomp-srep-7z":
        pcf = work / "payload.pcf"
        _run(runner, prefix + "restore_srep", chain.srep.path,
             [*performance.srep_restore_args(), payload.name, pcf.name], work, payload, pcf, record["pcf"]["bytes"])
        _check_file(pcf, record["pcf"], context)
        payload.unlink()
        tar = work / "payload.tar"
        _run(runner, prefix + "restore_precomp", chain.precomp.path, ["-r", pcf.name],
             work, pcf, tar, record["tar"]["bytes"])
        _check_file(tar, record["tar"], context)
        pcf.unlink()
    else:
        tar = payload
    return tar


def _encode_block(chain, source: Path, rows: list[dict], work: Path, manifest: Manifest,
                  performance: PerformanceOptions, context: OperationContext, block_id: int,
                  part_limit: int = 0, media_policy: str = "mixed",
                  fidelity_mode: str = "lossless") -> tuple[Path, dict]:
    runner = ProcessRunner(manifest, work, context=context)
    prefix = f"block{block_id:08d}_"
    tar, pcf, srep, archive = (work / name for name in ("payload.tar", "payload.pcf", "payload.srep", "block.7z"))
    started = manifest.stage_start(name=prefix + "tar", ordinal=20, command=["internal-tar-segments"], output_name=tar.name)
    tar_record = _capture_tar(source, rows, tar, context)
    manifest.stage_finish(prefix + "tar", started_ns=started, status="completed", output_size=tar_record["bytes"], output_sha256=tar_record["sha256"], exit_code=0)
    record = {"recipe": "tar-precomp-srep-7z", "tar": tar_record}
    ceiling = int(tar_record["bytes"] * 1.03) + 16 * MIB
    if part_limit:
        ceiling = min(ceiling, part_limit)
    video_only = media_policy == "separate" and bool(rows) and all(_media_group(row["path"]) == 1 for row in rows)
    try:
        if fidelity_mode != "lossless":
            fast_args = ["-t7z", "-mx=0"] if performance.compression_level == 0 else [
                "-t7z", "-mx=1", "-m0=LZMA2", "-md=16m", "-ms=on",
                *([f"-mmt={performance.cpu_threads}"] if performance.cpu_threads else []),
            ]
            record = {"recipe": "tar-7z", "tar": tar_record, "fidelity_mode": fidelity_mode}
            archive_stage = _run(runner, prefix + "recognizable_7z", chain.seven_zip.path,
                 ["a", *fast_args, archive.name, tar.name], work, tar, archive, ceiling)
        elif video_only:
            # Existing format-2 recipe: preserve original container, bitstream,
            # metadata and all bytes; never equate visually lossless with lossless.
            record = {"recipe": "tar-7z", "tar": tar_record, "media_routing": "video-extension-lossless"}
            archive_stage = _run(runner, prefix + "video_7z", chain.seven_zip.path,
                 ["a", *performance.seven_zip_args(), archive.name, tar.name], work, tar, archive, ceiling)
        else:
            archive_stage = _encode_precomp_srep(runner, prefix, chain, performance, work, tar, pcf, srep, archive, tar_record, record, ceiling)
    except ResourceLimitError as exc:
        context.check_cancelled()
        # Only a resource-policy breach permits a codec fallback. Integrity/backend errors do not.
        manifest.event("warning", "Block uses reversible raw-TAR fallback", {"block": block_id, "reason": str(exc)})
        context.emit("warning", f"第 {block_id} 块超出膨胀预算，改用 TAR → 7-Zip；仍按原字节还原")
        for path in (pcf, srep, archive):
            path.unlink(missing_ok=True)
        record = {"recipe": "tar-7z", "tar": tar_record, "fallback_reason": str(exc)}
        archive_stage = _run(runner, prefix + "raw_7z", chain.seven_zip.path,
             ["a", *performance.seven_zip_args(), archive.name, tar.name], work, tar, archive, ceiling)
    record["archive"] = _stage_record(archive_stage)
    record["effective_parameters"] = performance.as_dict()
    _, code, stdout, _ = run_capture(chain.seven_zip.path, ["l", "-slt", archive.name], cwd=work, context=context, timeout=30)
    if code:
        raise IntegrityError("Cannot read the completed block's actual compression method")
    record["container_method"] = "; ".join(sorted({line[9:].strip() for line in stdout.decode("utf-8", "replace").splitlines() if line.startswith("Method = ")}))
    # Reversible verification needs only the TAR hash, not a second whole extracted image tree.
    for path in (tar, pcf, srep):
        path.unlink(missing_ok=True)
    reverse = work / "reverse"
    restored_tar = _decode_part(chain, archive, record, reverse, manifest, performance, context, prefix + "verify_")
    _check_file(restored_tar, record["tar"], context)
    record["verified"] = True
    _cleanup_tree(reverse, work, context)
    return archive, record


def _encode_precomp_srep(runner, prefix, chain, performance, work, tar, pcf, srep, archive, tar_record, record, ceiling):
    precomp_stage = _run(runner, prefix + "precomp", chain.precomp.path, [*performance.precomp_args(), tar.name], work, tar, pcf,
         tar_record["bytes"] * 2 + 16 * MIB, codes=(0, 2))
    record["pcf"] = _stage_record(precomp_stage)
    srep_stage = _run(runner, prefix + "srep", chain.srep.path, [*performance.srep_args(), pcf.name, srep.name], work, pcf, srep,
         record["pcf"]["bytes"] + 16 * MIB)
    record["srep"] = _stage_record(srep_stage)
    pcf.unlink()
    return _run(runner, prefix + "outer_7z", chain.seven_zip.path,
         ["a", *performance.seven_zip_args(), archive.name, srep.name], work, srep, archive, ceiling)


def _validated_paths(source, output, roots):
    for root in roots:
        validate_pack_paths(source, output, root)
        if is_relative_to(root, output) or is_relative_to(output.parent / ("." + output.name + ".building"), root):
            raise UnsafePathError("Cache and delivery must not be nested")


def _retire_attempt(work: Path, job: Path, identity: str, context: OperationContext, allowed_roots: list[Path]) -> None:
    if (work.parent.resolve() not in [p.resolve() for p in allowed_roots]
            or is_reparse_point(work.stat(follow_symlinks=False))):
        raise UnsafePathError(f"Block scratch is outside its recorded cache roots: {work}")
    owner = work / "attempt.json"
    if not owner.is_file() or _small_json(owner).get("archive_id") != identity:
        raise UnsafePathError(f"Unrecognized block scratch, not removed: {work}")
    if work.name.startswith(f"ia-block-{identity}-") and work.resolve() != work.parent.resolve():
        if (work / "logs").is_dir():
            shutil.copytree(work / "logs", job / "logs" / work.name, dirs_exist_ok=True)
        _cleanup_tree(work, work.parent, context)
        context.emit("cache_cleanup", "已清理可重建的单块暂存；阶段日志保留在作业目录", path=str(work))
    else:
        raise UnsafePathError("Invalid block scratch identity")


def _write_bundle_report(staging: Path, manifest: Manifest, context: OperationContext) -> None:
    summary = manifest.entry_summary()
    catalog = json.loads(manifest.info().get("parent_catalog_json", "{}"))
    part_bytes = sum(p.stat().st_size for p in (staging / "parts").glob("*.7z"))
    path = staging / ("catalog-report.partial-" + uuid.uuid4().hex)
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write("ImageArchiver 分块归档交付记录\n")
        handle.write(f"原始文件 {summary['files']}；目录（含根）{summary['directories']}；逻辑字节 {summary['bytes']}；附加数据流 {summary['stream_bytes']} 字节\n")
        handle.write(f"已知按路径分配空间 {catalog.get('selected_allocated_bytes_known', 'unknown')} 字节（不等于删除后必定释放空间）\n")
        handle.write(f"全部压缩块 {part_bytes} 字节；清单/索引/说明另计。所有块经过完整逆链 SHA-256 校验。\n")
        handle.write(f"父目录索引：{catalog.get('parent_path', '')}；同级目录仅记录结构，不归档内容；完整性 {catalog.get('sibling_catalog_complete', False)}\n")
        handle.write("保留整个 .iar 目录，包括 archive.json、manifest.sqlite、parts 全部块；无纠错冗余。\n\n归档状态 | 类型 | 逻辑字节 | 分配字节 | 相对路径 | 说明\n")
        with manifest.session() as db:
            has_catalog = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parent_catalog'").fetchone()
            if not has_catalog:
                handle.write("本作业采用精简元数据策略：未采集父目录辅助索引，原始路径与 SHA-256 在 manifest.sqlite 中完整保存。\n")
            for row in db.execute("SELECT archived,kind,logical_bytes,allocated_bytes,path,note FROM parent_catalog ORDER BY path") if has_catalog else []:
                context.check_cancelled()
                handle.write(f"{'已归档' if row[0] else '仅索引'} | {row[1]} | {row[2]} | {row[3]} | {json.dumps(row[4], ensure_ascii=False)} | {row[5] or ''}\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(path, staging / "catalog-report.txt")


def _clean_delivery_partials(staging: Path, context: OperationContext) -> None:
    for directory in (staging, staging / "parts"):
        for path in directory.iterdir():
            if re.fullmatch(r"(?:\d{8}\.7z|manifest|catalog-report|fidelity-ledger)\.partial-[0-9a-f]{32}", path.name):
                if path.is_dir() or is_reparse_point(path.stat(follow_symlinks=False)):
                    raise UnsafePathError("Unexpected directory/reparse point in temporary delivery")
                context.check_cancelled()
                path.unlink()


def preview_plan(source: Path, output: Path, roots: list[Path], chunk_bytes: int, context=None,
                 *, block_workers: int = 1, performance=None, resource_mode="balanced") -> dict:
    source = normalize_user_path(source).resolve()
    output = resolve_bundle_output(source, output)
    _validated_paths(source, output, roots)
    if not MIB <= chunk_bytes <= 64 * GIB:
        raise ImageArchiverError("Block size must be between 1 MiB and 64 GiB")
    context = ensure_context(context)
    size, count = 0, 0
    def fail(exc):
        raise ImageArchiverError(f"Cannot scan source: {exc}")
    for current, dirs, files in os.walk(source, followlinks=False, onerror=fail):
        for name in [*dirs, *files]:
            context.check_cancelled()
            stat = (Path(current) / name).stat(follow_symlinks=False)
            if is_reparse_point(stat):
                raise UnsafePathError("Source contains a reparse point")
        for name in files:
            size += (Path(current) / name).stat().st_size
        count += len(files) + len(dirs)
    plan = space_plan(size, count + 1, output, roots, chunk_bytes)
    plan["output"] = str(output)
    selected = performance or PerformanceOptions().resolved()
    workers, _, policy = worker_policy(block_workers, selected, resource_mode=resource_mode)
    if plan["can_start"]:
        sample = {"raw_bytes": min(chunk_bytes, max(size, MIB))}
        try:
            slots = reserve_batch([sample] * workers, roots, output, plan["delivery_budget_bytes"], limit=workers)
            workers = len(slots)
        except ImageArchiverError:
            workers = 0
            plan["can_start"] = False
    else:
        workers = 0
    plan.update(policy)
    plan["effective_block_workers"] = workers
    plan["aggregate_scratch_policy_bytes"] = plan["scratch_peak_policy_bytes"] * workers
    if resource_mode == "extreme":
        plan["maximum_aggregate_scratch_policy_bytes"] = (plan["scratch_peak_policy_bytes"]
                                                        * policy["resource_worker_ceiling"])
        plan["resource_admission_note"] = ("Initial batch forecast only; future probes may admit more blocks up to the "
                                           "reported ceiling. Every batch repeats live per-volume capacity checks.")
    return plan


def _pack_parallel(*, blocks, roots, output, staging, job, config, manifest, options,
                    performance, workers, toolchain, source, summary, attempts_file,
                    allowed_roots, context, controller=None):
    """Independent encoders, bounded batch lifetime and strictly ordered publish."""
    pending, completed_bytes = [], 0
    for block in blocks:
        if block["status"] == "verified":
            _check_file(staging / "parts" / _part_name(block["id"]), json.loads(block["record_json"])["archive"], context)
            completed_bytes += block["raw_bytes"]
        else:
            pending.append(block)
    started, fresh_bytes = time.monotonic(), 0
    nominal_block_bytes = max((block["raw_bytes"] for block in blocks), default=0)
    while pending:
        context.check_cancelled()
        # Refresh available RAM between batches; do not multiply an old policy
        # after another application has consumed memory during a long job.
        mode = getattr(options, "resource_mode", "balanced")
        requested = getattr(options, "block_workers", workers) if mode == "extreme" else workers
        active_workers, performance, policy = worker_policy(requested, options.performance(),
                                                           resource_mode=mode, controller=controller)
        context.emit("effective_parameters", "并行批次资源复核", **policy)
        remaining = delivery_budget(max(0, summary["bytes"] - completed_bytes), summary["files"],
                                    options.chunk_size_bytes, manifest.path.stat().st_size)
        slots = reserve_batch(pending, roots, output, remaining, limit=active_workers)
        full_batch = len(slots) == active_workers and len(pending) >= active_workers
        batch_started = time.monotonic()
        items = []
        attempt_paths = []
        for block, cache in slots:
            cache.mkdir(parents=True, exist_ok=True)
            work = cache / f"ia-block-{config['id']}-{block['id']:08d}-{uuid.uuid4().hex[:8]}"
            work.mkdir()
            atomic_write_json(work / "attempt.json", {"archive_id": config["id"], "block": block["id"]})
            attempt_paths.append(str(work))
            atomic_write_json(attempts_file, {"paths": attempt_paths})
            private = Manifest(work / "worker.sqlite")
            private.create(archive_id=config["id"], root_name="block-worker", options={})
            items.append((block, work, private, _rows(manifest, "segments", block["id"])))
        # All attributable paths are durable BEFORE any process can write them.
        atomic_write_json(attempts_file, {"paths": attempt_paths})
        context.emit("parallel_batch", "分块并行批次开始；按块号顺序提交", active_block_workers=len(items),
                     aggregate_scratch_policy_bytes=sum(scratch_budget(max(MIB, item[0]["raw_bytes"])) for item in items))

        def encode(item, child):
            block, work, private, rows = item
            return _encode_block(toolchain, source, rows, work, private, performance, child,
                                 block["id"], options.volume_size_bytes, getattr(options, "media_policy", "mixed"),
                                 getattr(options, "fidelity_mode", "lossless"))

        with ordered_batch(items, encode, context) as results:
            for (block, work, private, rows), (encoded, record) in results:
                part = staging / "parts" / _part_name(block["id"])
                if shutil.disk_usage(staging).free < encoded.stat().st_size + RESERVE:
                    raise ImageArchiverError("Delivery volume has insufficient headroom; completed blocks are preserved")
                if any(is_reparse_point(p.stat(follow_symlinks=False)) for p in (staging, staging / "parts")):
                    raise UnsafePathError("Archive staging changed into a reparse point")
                partial = part.with_name(part.name + ".partial-" + uuid.uuid4().hex)
                copy_file_fsynced(encoded, partial, cancel_check=context.check_cancelled, exclusive=True)
                _check_file(partial, record["archive"], context)
                os.replace(partial, part)
                _inject_failure("block_published")
                _merge_journal(private, manifest)
                with manifest.session() as db:
                    db.execute("UPDATE blocks SET status='verified',record_json=? WHERE id=?",
                               (json.dumps(record, sort_keys=True), block["id"]))
                completed_bytes += block["raw_bytes"]
                fresh_bytes += block["raw_bytes"]
                _retire_attempt(work, job, config["id"], context, allowed_roots)
                eta = (time.monotonic() - started) * max(0, summary["bytes"] - completed_bytes) / fresh_bytes if fresh_bytes else None
                context.emit("block_progress", f"已验证并保存 {block['id']}/{len(blocks)} 块", completed=block["id"], total=len(blocks),
                             completed_bytes=completed_bytes, total_bytes=summary["bytes"], eta_seconds=eta,
                             eta_note="按本次已提交并行批次吞吐估算；不同内容差异可能很大")
                _inject_failure("block_committed")
        del pending[:len(items)]
        atomic_write_json(attempts_file, {"paths": []})
        if controller is not None:
            feedback = controller.finish_batch(sum(item[0]["raw_bytes"] for item in items),
                time.monotonic() - batch_started, len(items), full_batch=full_batch,
                block_sizes=[item[0]["raw_bytes"] for item in items], nominal_block_bytes=nominal_block_bytes)
            context.emit("resource_batch_completed", "批次全部提交后的资源反馈", **feedback)


def pack_blocks(*, toolchain, source=None, output=None, work_root=None, options=None,
                resume_job=None, context=None, cache_roots=None) -> dict:
    context = ensure_context(context)
    if resume_job:
        job = normalize_user_path(resume_job).resolve()
        config = _small_json(job / "block-job.json")
        if str(job) != config["job_dir"] or config["format"] != FORMAT:
            raise UnsafePathError("Resume job path/format mismatch")
        source, output = Path(config["source"]), Path(config["output"])
        from .archive_api import ArchiveOptions
        options = ArchiveOptions(**config["options"])
        roots = [normalize_user_path(p).resolve() for p in (cache_roots or config["cache_roots"])]
    else:
        source = normalize_user_path(source).resolve()
        output = resolve_bundle_output(source, output)
        roots = [normalize_user_path(p).resolve() for p in (cache_roots or options.cache_roots or [work_root])]
        _validated_paths(source, output, roots)
        if output.exists():
            raise UnsafePathError("A block delivery already exists; choose a new name. In-place replacement is deliberately disabled.")
        chunk_bytes = options.chunk_size_bytes
        plan = preview_plan(source, output, roots, chunk_bytes, context,
                            block_workers=getattr(options, "block_workers", 1), performance=options.performance(),
                            resource_mode=getattr(options, "resource_mode", "balanced"))
        # Shrink BEFORE making the stable block index, not halfway through a block stream.
        while not plan["can_start"] and chunk_bytes > 16 * MIB:
            chunk_bytes = max(16 * MIB, chunk_bytes // 2)
            plan = preview_plan(source, output, roots, chunk_bytes, context,
                                block_workers=getattr(options, "block_workers", 1), performance=options.performance(),
                                resource_mode=getattr(options, "resource_mode", "balanced"))
        if not plan["can_start"]:
            raise ImageArchiverError("Space forecast cannot pass safely. " + json.dumps(plan, ensure_ascii=False))
        options.chunk_size_bytes = chunk_bytes
        first = choose_cache(roots, min(chunk_bytes, max(plan["source_bytes"], MIB)), output, plan["delivery_budget_bytes"])
        job_id = str(uuid.uuid4())
        job = first / f"job-{job_id}"
        job.mkdir()
        config = {"format": FORMAT, "id": job_id, "source": str(source), "output": str(output),
                  "job_dir": str(job), "cache_roots": [str(p) for p in roots], "options": asdict(options), "forecast": plan}
        atomic_write_json(job / "block-job.json", config)
    _validated_paths(source, output, roots)
    known_roots = list(dict.fromkeys([*config.get("known_cache_roots", config["cache_roots"]), *[str(p) for p in roots]]))
    config["known_cache_roots"] = known_roots
    allowed_roots = [Path(p) for p in known_roots]
    performance = options.performance()
    fidelity_mode = validate_fidelity_mode(getattr(options, "fidelity_mode", "lossless"))
    mode = validate_resource_mode(getattr(options, "resource_mode", "balanced"))
    context.resource_mode = mode
    requested = getattr(options, "block_workers", 1)
    controller = ResourceModeController(mode, requested, context=context) if mode == "extreme" else None
    workers, worker_performance, concurrency = worker_policy(requested, performance,
                                                            resource_mode=mode, controller=controller)
    performance = worker_performance
    staging = output.parent / f".{output.name}.partial-{config['id']}"
    with ExitStack() as locks:
        locks.enter_context(exclusive_operation_path(output))
        locks.enter_context(exclusive_operation_path(job))
        config["cache_roots"] = [str(p) for p in roots]
        atomic_write_json(job / "block-job.json", config)
        manifest = Manifest(job / "manifest.sqlite")
        try:
            context.emit("operation_started", "分块归档开始；完成块会独立保存", operation="pack", job_dir=str(job), effective_parameters=performance.effective_summary())
            context.emit("effective_parameters", "并行资源预算；内存与线程按在途块拆分", **concurrency)
            context.emit("space_forecast", "全生命周期空间预算（估算，不是空间预留）", plan=config.get("forecast"))
            if output.exists():
                root, sealed, descriptor = _open_bundle(output, context)
                if descriptor["archive_id"] != config["id"]:
                    raise IntegrityError("Destination belongs to another archive")
                for block in _rows(sealed, "blocks"):
                    record = json.loads(block["record_json"])
                    _check_file(root / "parts" / _part_name(block["id"]), record["archive"], context)
                return _result(root, sealed, descriptor)
            content_source = source
            fidelity_summary = None
            recog_root = job / "recognizable-source"
            recog_summary_file = job / "recognizable-summary.json"
            recog_ledger_file = job / "recognizable-ledger.json"
            if fidelity_mode != "lossless":
                if recog_summary_file.is_file() and recog_root.is_dir():
                    fidelity_summary = _small_json(recog_summary_file)
                else:
                    if recog_root.exists():
                        _cleanup_tree(recog_root, job, context)
                    recog_workers = max(2, min(8, (os.cpu_count() or 4)))
                    recog_data = prepare_recognizable_source(
                        source, recog_root, fidelity_mode, context, max_workers=recog_workers
                    )
                    fidelity_summary = recog_data["summary"]
                    atomic_write_json(recog_ledger_file, recog_data)
                    atomic_write_json(recog_summary_file, fidelity_summary)
                content_source = recog_root
            if not manifest.path.exists():
                manifest.create(archive_id=config["id"], root_name=source.name, options=asdict(options))
                manifest.set_info("archive_format", FORMAT)
                manifest.set_info("archive_format_version", str(FORMAT_VERSION))
                manifest.set_info("fidelity_mode", fidelity_mode)
                if fidelity_summary is not None:
                    manifest.set_info("fidelity_summary_json", json.dumps(fidelity_summary, ensure_ascii=False))
                manifest.replace_tools(toolchain.manifest_records(seven_zip_args=performance.seven_zip_args(),
                    precomp_args=performance.precomp_args(), srep_args=performance.srep_args()))
            expected = {r["name"]: r["sha256"] for r in manifest.tools()}
            if any(expected.get(r["name"]) != r["sha256"] for r in toolchain.manifest_records()):
                raise IntegrityError("Resume backend hashes differ from the recorded toolchain")
            if manifest.stage("scan") is None or manifest.stage("scan")["status"] != "completed":
                scan_source(content_source, manifest, ntfs_metadata="none" if fidelity_mode != "lossless" else options.ntfs_metadata,
                            include_zone_identifier=False if fidelity_mode != "lossless" else options.include_zone_identifier,
                            context=context, max_stream_bytes_total=128*MIB)
            if "parent_catalog_json" not in manifest.info() and getattr(options, "metadata_policy", "basic") != "minimal":
                capture_parent_catalog(manifest, source, excluded=[*roots, output, staging], context=context)
            _validate_path_index(manifest)
            if manifest.info().get("block_index_complete") != "true":
                _make_segments(content_source, manifest, options.chunk_size_bytes, options.similarity_order, context,
                               getattr(options, "media_policy", "mixed"))
            verify_source_snapshot(content_source, manifest, context)
            attempts_file = job / "attempts.json"
            attempts = _small_json(attempts_file).get("paths", []) if attempts_file.exists() else []
            for value in attempts:
                path = Path(value)
                # Only explicitly journalled, UUID-owned temporary attempts can be retired.
                if path.exists():
                    _retire_attempt(path, job, config["id"], context, allowed_roots)
            attempts = []
            atomic_write_json(attempts_file, {"paths": attempts})
            summary = manifest.entry_summary()
            if manifest.path.stat().st_size > 256*MIB:
                raise ImageArchiverError("Manifest exceeds the supported 256 MiB envelope; no delivery was published")
            plan = space_plan(summary["bytes"], summary["files"] + summary["directories"], output, roots,
                              options.chunk_size_bytes, manifest.path.stat().st_size)
            context.emit("space_forecast", "已扫描文件与元数据后的空间预算", plan=plan)
            owner = staging / "BUILDING.json"
            if staging.exists():
                if is_reparse_point(staging.stat(follow_symlinks=False)):
                    raise UnsafePathError("Archive staging must not be a reparse point")
                if any(staging.iterdir()) and (not owner.is_file() or _small_json(owner).get("archive_id") != config["id"]):
                    # A sealed but not yet renamed set is also an attributable checkpoint.
                    if not (staging / INDEX).is_file() or _small_json(staging / INDEX).get("archive_id") != config["id"]:
                        raise IntegrityError("Staging directory is nonempty without a matching owner")
            staging.mkdir(parents=True, exist_ok=True)
            if (staging / "parts").exists() and is_reparse_point((staging / "parts").stat(follow_symlinks=False)):
                raise UnsafePathError("Archive parts directory must not be a reparse point")
            (staging / "parts").mkdir(exist_ok=True)
            atomic_write_json(owner, {"archive_id": config["id"], "resume_job": str(job)})
            _clean_delivery_partials(staging, context)
            blocks = _rows(manifest, "blocks")
            completed_bytes, fresh_bytes = 0, 0
            measured_seconds = 0.0
            if workers > 1 or controller is not None:
                _pack_parallel(blocks=blocks, roots=roots, output=output, staging=staging, job=job, config=config,
                               manifest=manifest, options=options, performance=performance, workers=workers,
                               toolchain=toolchain, source=content_source, summary=summary, attempts_file=attempts_file,
                               allowed_roots=allowed_roots, context=context, controller=controller)
            for block in blocks if workers == 1 and controller is None else []:
                context.check_cancelled()
                part = staging / "parts" / _part_name(block["id"])
                if block["status"] == "verified":
                    record = json.loads(block["record_json"])
                    _check_file(part, record["archive"], context)
                    completed_bytes += block["raw_bytes"]
                    context.emit("stage_completed", f"第 {block['id']} 块校验通过，跳过压缩", stage="reuse_block")
                    continue
                remaining = delivery_budget(max(0, summary["bytes"] - completed_bytes), summary["files"], options.chunk_size_bytes,
                                            manifest.path.stat().st_size)
                excluded = set()
                while True:
                    root = choose_cache(roots, max(MIB, block["raw_bytes"]), output, remaining, excluded)
                    work = root / f"ia-block-{config['id']}-{block['id']:08d}-{uuid.uuid4().hex[:8]}"
                    work.mkdir()
                    atomic_write_json(work / "attempt.json", {"archive_id": config["id"], "block": block["id"]})
                    attempts.append(str(work))
                    atomic_write_json(attempts_file, {"paths": attempts})
                    started = time.monotonic()
                    context.emit("stage_started", f"处理第 {block['id']}/{len(blocks)} 块 · 缓存 {root}", stage="block")
                    try:
                        encoded, record = _encode_block(toolchain, content_source, _rows(manifest, "segments", block["id"]),
                                                         work, manifest, performance, context, block["id"], options.volume_size_bytes,
                                                         getattr(options, "media_policy", "mixed"), fidelity_mode)
                        if shutil.disk_usage(staging).free < encoded.stat().st_size + RESERVE:
                            raise ImageArchiverError("Delivery volume has insufficient headroom; completed blocks are preserved")
                        if any(is_reparse_point(p.stat(follow_symlinks=False)) for p in (staging, staging / "parts")):
                            raise UnsafePathError("Archive staging changed into a reparse point")
                        partial = part.with_name(part.name + ".partial-" + uuid.uuid4().hex)
                        copy_file_fsynced(encoded, partial, cancel_check=context.check_cancelled, exclusive=True)
                        _check_file(partial, record["archive"], context)
                        os.replace(partial, part)
                        _inject_failure("block_published")
                        # Data is durable BEFORE its commit record. A crash before this update only retries this block.
                        with manifest.session() as db:
                            db.execute("UPDATE blocks SET status='verified',record_json=? WHERE id=?",
                                       (json.dumps(record, sort_keys=True), block["id"]))
                        fresh_bytes += block["raw_bytes"]
                        measured_seconds += time.monotonic() - started
                        completed_bytes += block["raw_bytes"]
                        _retire_attempt(work, job, config["id"], context, allowed_roots)
                        break
                    except OperationCancelled:
                        raise
                    except ResourceLimitError:
                        # Only the current uncommitted block retries; previous parts are immutable.
                        excluded.add(str(root))
                        context.emit("warning", f"当前块空间保护触发，尝试下一缓存目录；已完成块不受影响：{work}")
                        _retire_attempt(work, job, config["id"], context, allowed_roots)
                        if len(excluded) >= len(roots):
                            raise
                    except OSError as exc:
                        if getattr(exc, "winerror", None) in (39, 112) or getattr(exc, "errno", None) == 28:
                            excluded.add(str(root))
                            _retire_attempt(work, job, config["id"], context, allowed_roots)
                            if len(excluded) < len(roots):
                                continue
                        raise
                eta = measured_seconds * max(0, summary["bytes"] - completed_bytes) / fresh_bytes if fresh_bytes else None
                context.emit("block_progress", f"已验证并保存 {block['id']}/{len(blocks)} 块", completed=block['id'], total=len(blocks),
                             completed_bytes=completed_bytes, total_bytes=summary["bytes"], eta_seconds=eta,
                             eta_note="按本次已完成块吞吐估算；不同格式/内容差异可能很大")
                _inject_failure("block_committed")
            verify_source_snapshot(content_source, manifest, context)
            manifest.set_info("archive_status", "verified")
            manifest.set_info("full_verify", True)
            manifest.finalize_for_embedding()
            if manifest.path.stat().st_size > 256*MIB:
                raise ImageArchiverError("Final manifest exceeds the supported 256 MiB envelope; blocks/checkpoint preserved")
            new_manifest = staging / ("manifest.partial-" + uuid.uuid4().hex)
            copy_file_fsynced(manifest.path, new_manifest, cancel_check=context.check_cancelled, exclusive=True)
            os.replace(new_manifest, staging / "manifest.sqlite")
            if fidelity_mode != "lossless" and recog_ledger_file.is_file():
                ledger_partial = staging / ("fidelity-ledger.partial-" + uuid.uuid4().hex)
                copy_file_fsynced(recog_ledger_file, ledger_partial, cancel_check=context.check_cancelled, exclusive=True)
                os.replace(ledger_partial, staging / "FIDELITY_LEDGER.json")
            _write_bundle_report(staging, manifest, context)
            descriptor = {"format": FORMAT, "version": FORMAT_VERSION, "archive_id": config["id"],
                          "manifest": _hash_record(staging / "manifest.sqlite", context), "blocks": len(blocks),
                          "full_verify": True, "source_bytes": summary["bytes"]}
            if fidelity_mode != "lossless":
                descriptor["fidelity_mode"] = fidelity_mode
                descriptor["lossless"] = False
                if fidelity_summary is not None:
                    descriptor["original_source_bytes"] = fidelity_summary.get("original_bytes", summary["bytes"])
            recovery_note = (
                f"NOTE: Explicit lossy recognizable mode ({fidelity_mode}). Restored images preserve recognizable "
                "visual details and readable text at reduced size; original files were left untouched on source media. "
                "See FIDELITY_LEDGER.json for original-to-archived SHA-256 audit records.\n"
                if fidelity_mode != "lossless" else ""
            )
            atomic_write_text(staging / "RECOVERY.txt", "ImageArchiver format 2 recovery set\nKeep this entire directory together.\n"
                              + recovery_note +
                              "Open archive.json with ImageArchiver 1.4.1 or later to verify/restore.\n"
                              "manifest.sqlite maps immutable parts to original filenames, SHA-256, metadata and empty directories.\n"
                              "Each part: 7-Zip -> SREP -d -> Precomp -r -> internal segment TAR (or recorded raw TAR fallback).\n"
                              "Do not rename/delete individual parts. No parity repair is included; keep an independent backup.\n")
            atomic_write_json(staging / INDEX, descriptor)
            atomic_write_text(staging / "archive.json.sha256", sha256_file(staging / INDEX) + "  archive.json\n")
            owner.unlink(missing_ok=True)
            context.check_cancelled()
            os.rename(staging, output)  # Same-volume atomic publication, never replace an existing delivery.
            _inject_failure("bundle_published")
            if fidelity_mode != "lossless" and recog_root.exists():
                _cleanup_tree(recog_root, job, context)
            result = _result(output, Manifest(output / "manifest.sqlite"), descriptor)
            atomic_write_json(job / "completed.json", result)
            context.emit("operation_completed", "全部块已还原校验并完成交付；源文件未删除", result=result)
            return result
        except Exception as exc:
            context.emit("operation_failed", str(exc), resume_job=str(job))
            if isinstance(exc, OperationCancelled):
                raise OperationCancelled(f"{exc}\nResume with: pack --resume-job \"{job}\"") from exc
            raise ImageArchiverError(f"{exc}\nResume with: pack --resume-job \"{job}\"") from exc


def _result(root: Path, manifest: Manifest, descriptor: dict) -> dict:
    info = manifest.info()
    res = {"archive": str(root / INDEX), "bundle": str(root), "sha256": sha256_file(root / INDEX),
           "bytes": sum(p.stat().st_size for p in root.rglob("*") if p.is_file()),
           "full_verify": True, "blocks": descriptor["blocks"], "source_summary": manifest.entry_summary(),
           "container_method": "; ".join(sorted({json.loads(b["record_json"]).get("container_method", "unavailable") for b in _rows(manifest, "blocks")}))}
    fidelity = info.get("fidelity_mode", "lossless")
    if fidelity != "lossless":
        res["fidelity_mode"] = fidelity
        if "fidelity_summary_json" in info:
            res["fidelity_summary"] = json.loads(info["fidelity_summary_json"])
    return res


def _open_bundle(value: Path, context: OperationContext) -> tuple[Path, Manifest, dict]:
    root = bundle_root(value)
    if root is None or is_reparse_point(root.stat(follow_symlinks=False)):
        raise IntegrityError("Not a completed block archive")
    descriptor = _small_json(root / INDEX)
    sidecar = root / "archive.json.sha256"
    if sidecar.exists():
        if sidecar.stat().st_size > 1024 or sidecar.read_text(encoding="utf-8").split()[0] != sha256_file(root / INDEX):
            raise IntegrityError("Archive descriptor checksum mismatch")
    if descriptor.get("format") != FORMAT or descriptor.get("version") != FORMAT_VERSION:
        raise IntegrityError("Unsupported block archive version")
    if str(uuid.UUID(descriptor.get("archive_id", ""))) != descriptor.get("archive_id"):
        raise IntegrityError("Invalid archive identifier")
    _check_file(root / "manifest.sqlite", descriptor["manifest"], context)
    if descriptor["manifest"]["bytes"] > 256 * MIB:
        raise IntegrityError("Manifest exceeds the supported 256 MiB metadata envelope")
    manifest = Manifest(root / "manifest.sqlite")
    manifest.validate_schema()
    info = manifest.info()
    if info.get("archive_format") != FORMAT or info.get("archive_id") != descriptor["archive_id"] or info.get("archive_status") != "verified":
        raise IntegrityError("Block archive identity/status mismatch")
    root_name = info.get("root_name", "")
    if not root_name or _entry_path(root_name).name != root_name:
        raise IntegrityError("Unsafe original root name")
    entries = {r["path"]: dict(r) for r in manifest.entries()}
    seen = set()
    for name, row in entries.items():
        if name != ".":
            _entry_path(name)
        if name.casefold() in seen or row["size"] < 0:
            raise IntegrityError("Duplicate case-folded path or invalid size")
        seen.add(name.casefold())
        if name != ".":
            parent = str(PurePosixPath(name).parent)
            if parent not in entries or entries[parent]["kind"] != "dir":
                raise IntegrityError("Missing directory parent in manifest")
    if entries.get(".", {}).get("kind") != "dir":
        raise IntegrityError("Missing original root directory")
    validate_manifest_streams(manifest)
    blocks = _rows(manifest, "blocks")
    if len(blocks) != descriptor["blocks"] or not blocks:
        raise IntegrityError("Missing block records")
    offsets = {name: 0 for name, row in entries.items() if row["kind"] == "file"}
    for expected_id, block in enumerate(blocks, 1):
        if block["id"] != expected_id or block["status"] != "verified":
            raise IntegrityError("Invalid block sequence/status")
        record = json.loads(block["record_json"])
        if record.get("recipe") not in ("tar-precomp-srep-7z", "tar-7z") or not record.get("verified"):
            raise IntegrityError("Unsupported or unverified block recipe")
        for item in ("tar", "archive", *(["pcf", "srep"] if record["recipe"] == "tar-precomp-srep-7z" else [])):
            if not isinstance(record[item]["bytes"], int) or not 0 < record[item]["bytes"] <= 256 * GIB:
                raise IntegrityError("Invalid block expansion size")
        for seg in _rows(manifest, "segments", block["id"]):
            name = seg["path"]
            if name not in offsets or seg["offset"] != offsets[name] or seg["size"] <= 0:
                raise IntegrityError("Invalid segment offset/coverage")
            offsets[name] += seg["size"]
    if any(offsets[name] != entries[name]["size"] for name in offsets):
        raise IntegrityError("Incomplete file segment coverage")
    return root, manifest, descriptor


def inspect_blocks(archive: Path, context=None) -> dict:
    context = ensure_context(context)
    root, manifest, descriptor = _open_bundle(archive, context)
    result = manifest.summary()
    result["container"] = {"path": str(root), "format": FORMAT, "blocks": descriptor["blocks"],
                           "independently_recoverable_blocks": True, "requires_complete_set_for_full_restore": True}
    result["blocks"] = _rows(manifest, "blocks")
    return result


def _consume_tar(tar: Path, rows: list[dict], staged: Path | None, context: OperationContext,
                 whole_digests: dict | None = None) -> None:
    with tarfile.open(tar, mode="r|") as archive:
        iterator = iter(archive)
        for row in rows:
            context.check_cancelled()
            member = next(iterator, None)
            if member is None or not member.isfile() or member.name != f"objects/{row['id']:012d}" or member.size != row["size"]:
                raise IntegrityError("Internal segment TAR does not match the manifest")
            reader = archive.extractfile(member)
            digest = hashlib.sha256()
            output = None
            try:
                if staged is not None:
                    path = _staged_path(staged, row["path"])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    output = path.open("r+b" if path.exists() else "xb")
                    output.seek(row["offset"])
                remaining = row["size"]
                while remaining:
                    context.check_cancelled()
                    data = reader.read(min(BUFFER, remaining))
                    if not data:
                        raise IntegrityError("Truncated internal segment")
                    digest.update(data)
                    if whole_digests is not None:
                        whole_digests[row["path"]].update(data)
                    if output:
                        output.write(data)
                    remaining -= len(data)
                if digest.hexdigest().upper() != row["sha256"]:
                    raise IntegrityError(f"Segment checksum mismatch: {row['path']}")
                if output:
                    output.flush()
                    os.fsync(output.fileno())
            finally:
                if output:
                    output.close()
                reader.close()
        if next(iterator, None) is not None:
            raise IntegrityError("Unexpected members in internal TAR")


def _decoded_blocks(chain, root, blocks, work, work_root, journal, performance, context,
                    workers, *, destination=None, resource_mode="balanced"):
    """Decode ahead, but yield TARs only in manifest order for single-writer assembly."""
    pending = list(blocks)
    nominal_block_bytes = max((block["raw_bytes"] for block in pending), default=0)
    controller = ResourceModeController(resource_mode, workers, context=context) if resource_mode == "extreme" else None
    while pending:
        # The incoming policy is the user's GLOBAL upper bound, not the previous
        # batch's per-worker allocation. Recompute it with exactly the same OS
        # reserve algorithm each time. A drop in free RAM can reduce a worker's
        # SREP allowance or worker count, but never the archive dictionary need.
        active_workers, selected = _decode_policy(pending, performance, workers, context,
                                                  resource_mode=resource_mode, controller=controller)
        remaining_output = sum(block["raw_bytes"] for block in pending) if destination else 0
        # Verify writes nothing to the archive volume; its space budget belongs
        # solely to the cache. Restore additionally budgets unassembled bytes.
        output = (destination / "restored-content") if destination else (work_root / "verification")
        slots = reserve_batch(pending, [work_root], output, remaining_output, limit=active_workers)
        full_batch = len(slots) == active_workers and len(pending) >= active_workers
        batch_started = time.monotonic()
        items = []
        for block, _ in slots:
            scratch = work / str(block["id"])
            scratch.mkdir()
            private = Manifest(scratch / "worker.sqlite")
            private.create(archive_id="decode-worker", root_name="decoding", options={})
            items.append((block, scratch, private))
        context.emit("parallel_batch", "独立分块解码；主线程按序校验并组装", active_block_workers=len(items),
                     aggregate_scratch_policy_bytes=sum(scratch_budget(max(MIB, item[0]["raw_bytes"])) for item in items))

        def decode(item, child):
            block, scratch, private = item
            record = json.loads(block["record_json"])
            return _decode_part(chain, root / "parts" / _part_name(block["id"]), record,
                                scratch, private, selected, child, f"block{block['id']}_")

        with ordered_batch(items, decode, context) as results:
            for (block, scratch, private), tar in results:
                _merge_journal(private, journal)
                yield block, tar
                _cleanup_tree(scratch, work, context)
        del pending[:len(items)]
        if controller is not None:
            feedback = controller.finish_batch(sum(item[0]["raw_bytes"] for item in items),
                time.monotonic() - batch_started, len(items), full_batch=full_batch,
                block_sizes=[item[0]["raw_bytes"] for item in items], nominal_block_bytes=nominal_block_bytes)
            context.emit("resource_batch_completed", "解码批次全部按序消费后的资源反馈", **feedback)


def _decode_policy(blocks, performance, block_workers, context, *, resource_mode="balanced", controller=None):
    largest = max((_decoder_dictionary(json.loads(block["record_json"]).get("container_method", ""))
                   for block in blocks), default=0)
    workers, selected, policy = worker_policy(block_workers, performance or PerformanceOptions(),
                                             decoding=True, decoder_mb=(largest + MIB - 1) // MIB,
                                             resource_mode=resource_mode, controller=controller)
    context.emit("effective_parameters", "解码并行资源预算；字典由已有归档决定", **policy)
    return workers, selected


def verify_blocks(chain, archive: Path, work_root: Path, *, full: bool, performance=None, context=None,
                  block_workers: int = 1, resource_mode="balanced") -> dict:
    context = ensure_context(context)
    context.resource_mode = validate_resource_mode(resource_mode)
    root, manifest, descriptor = _open_bundle(archive, context)
    work_root = normalize_user_path(work_root).resolve()
    require_ascii_work_path(work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    work = work_root / ("verify-blocks-" + uuid.uuid4().hex)
    work.mkdir()
    journal = Manifest(work / "manifest.sqlite")
    journal.create(archive_id=descriptor["archive_id"], root_name="verification", options={})
    whole_digests = {row["path"]: hashlib.sha256() for row in manifest.entries() if row["kind"] == "file"} if full else None
    completed = False
    try:
        blocks = _rows(manifest, "blocks")
        if full:
            with closing(_decoded_blocks(chain, root, blocks, work, work_root, journal,
                                         performance or PerformanceOptions(), context, block_workers,
                                         resource_mode=resource_mode)) as decoded:
                for block, tar in decoded:
                    _consume_tar(tar, _rows(manifest, "segments", block["id"]), None, context, whole_digests)
                    context.emit("block_progress", f"已检查 {block['id']}/{descriptor['blocks']} 块", completed=block['id'], total=descriptor['blocks'])
        else:
            for block in blocks:
                record = json.loads(block["record_json"])
                _check_file(root / "parts" / _part_name(block["id"]), record["archive"], context)
                context.emit("block_progress", f"已检查 {block['id']}/{descriptor['blocks']} 块", completed=block['id'], total=descriptor['blocks'])
        if full:
            for row in manifest.entries():
                if row["kind"] == "file" and whole_digests[row["path"]].hexdigest().upper() != row["sha256"]:
                    raise IntegrityError(f"Full-file checksum mismatch: {row['path']}")
        completed = True
        return {"archive": str(root / INDEX), "quick_test": "passed", "full_test": "passed" if full else "not-requested",
                "manifest": manifest.entry_summary()}
    except ImageArchiverError as exc:
        # Keep the exception category (notably IntegrityError/cancellation) and
        # expose the retained evidence location to both CLI and GUI clients.
        raise type(exc)(f"{exc}\nDecode diagnostics and scratch retained at {work}") from exc
    finally:
        if completed:
            _cleanup_tree(work, work_root, context)
        else:
            context.emit("diagnostics_preserved", "校验未完成，解码日志与暂存保留供诊断", diagnostics_path=str(work))


def _finish_published_restore(manifest: Manifest, final: Path, state: Path, saved: dict,
                              restore_ads: bool, restore_acl: bool, context: OperationContext,
                              *, metadata_policy="basic", verified_report=None) -> dict:
    """Restrictive attributes/ACL are applied only after verified content is published.

    A retry never rewrites file content just to resume metadata. An inaccessible
    ACL is reported, not bypassed or silently treated as a fresh verification.
    """
    info = final.stat(follow_symlinks=False)
    if is_reparse_point(info) or saved.get("root_file_id") != [info.st_dev, info.st_ino]:
        raise UnsafePathError("Published restore identity differs from the checkpoint; refusing to modify it")
    marker = state / "restore.json"
    if saved.get("phase") == "metadata_completed":
        report = compare_tree(manifest, final, context)
        result = {"restored_root": str(final), "integrity": report, "metadata_warnings": saved.get("metadata_warnings", [])}
        _cleanup_tree(state, state.parent, context)
        return result
    # Only clear READONLY on paths owned by this still-pending restore operation.
    # Do not replace restrictive user ACLs to gain access.
    for row in manifest.entries() if metadata_policy != "minimal" else []:
        context.check_cancelled()
        path = final if row["path"] == "." else _staged_path(final, row["path"])
        attributes = int(getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0))
        if attributes & 1:
            set_file_attributes(path, attributes & ~1)
    if restore_ads and metadata_policy != "minimal":
        for row in validate_manifest_streams(manifest):
            context.check_cancelled()
            write_named_stream(_staged_path(final, row["entry_path"]), row["name"], bytes(row["data"]))
    # The first run has just hashed the same staged files, fsynced them and
    # atomically renamed the directory. Never persist/reuse this optimization:
    # a later resume MUST freshly rehash the published tree before metadata.
    report = verified_report if verified_report is not None else compare_tree(manifest, final, context)
    saved["phase"] = "metadata_pending"
    atomic_write_json(marker, saved)
    _inject_failure("restore_before_metadata")
    warnings = ([] if metadata_policy == "minimal" else
                _apply_manifest_metadata(manifest, final, restore_ads=False, restore_acl=restore_acl, context=context))
    saved.update(phase="metadata_completed", metadata_warnings=warnings)
    atomic_write_json(marker, saved)
    _inject_failure("restore_after_metadata")
    _cleanup_tree(state, state.parent, context)
    return {"restored_root": str(final), "integrity": report, "metadata_warnings": warnings}


def restore_blocks(chain, archive: Path, destination: Path, work_root: Path, *, restore_ads=False,
                   restore_acl=False, performance=None, context=None, block_workers: int = 1,
                   metadata_policy: str = "archive", resource_mode="balanced") -> dict:
    context = ensure_context(context)
    context.resource_mode = validate_resource_mode(resource_mode)
    root, manifest, descriptor = _open_bundle(archive, context)
    if metadata_policy not in ("archive", "basic", "minimal"):
        raise ImageArchiverError("Restore metadata policy must be archive, basic or minimal")
    if metadata_policy == "archive":
        metadata_policy = json.loads(manifest.info().get("options_json", "{}")).get("metadata_policy", "basic")
    if metadata_policy not in ("basic", "minimal"):
        raise IntegrityError("Unsupported recorded metadata policy")
    if metadata_policy == "minimal":
        restore_ads = restore_acl = False
    destination = normalize_user_path(destination).resolve()
    work_root = normalize_user_path(work_root).resolve()
    require_ascii_work_path(work_root)
    if destination == work_root or is_relative_to(destination, work_root) or is_relative_to(work_root, destination):
        raise UnsafePathError("Restore destination and cache must be separate, non-nested directories")
    if destination == root or is_relative_to(destination, root) or is_relative_to(work_root, root):
        raise UnsafePathError("Restore/cache must not be inside the archive delivery")
    destination.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    final = destination / manifest.info()["root_name"]
    state = destination / (".ImageArchiverRestore-" + descriptor["archive_id"])
    with exclusive_operation_path(destination):
        if final.exists():
            marker = state / "restore.json"
            if (not marker.is_file() or is_reparse_point(state.stat(follow_symlinks=False))):
                raise UnsafePathError(f"Restore target exists; never overwritten: {final}")
            saved = _small_json(marker)
            if (saved.get("manifest_sha256") != descriptor["manifest"]["sha256"] or
                    saved.get("phase") not in ("ready_to_publish", "metadata_pending", "metadata_completed") or (state / "files").exists()):
                raise UnsafePathError("Existing restore target is not this operation's published checkpoint")
            return _finish_published_restore(manifest, final, state, saved, restore_ads, restore_acl, context,
                                             metadata_policy=metadata_policy)
        state.mkdir(exist_ok=True)
        if is_reparse_point(state.stat(follow_symlinks=False)):
            raise UnsafePathError("Unsafe restore checkpoint directory")
        marker = state / "restore.json"
        identity = descriptor["manifest"]["sha256"]
        if marker.exists():
            saved = _small_json(marker)
            if saved.get("manifest_sha256") != identity:
                raise IntegrityError("Restore checkpoint belongs to another archive")
        else:
            if any(state.iterdir()):
                raise UnsafePathError("Unrecognized restoration staging directory")
            saved = {"manifest_sha256": identity, "completed_blocks": []}
            atomic_write_json(marker, saved)
        staged = state / "files"
        staged.mkdir(exist_ok=True)
        if is_reparse_point(staged.stat(follow_symlinks=False)):
            raise UnsafePathError("Unsafe restore staging directory")
        for row in manifest.entries():
            if row["kind"] == "dir":
                (staged if row["path"] == "." else _staged_path(staged, row["path"])).mkdir(parents=True, exist_ok=True)
            elif row["size"] == 0:
                path = _staged_path(staged, row["path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch(exist_ok=True)
        job = work_root / ("restore-blocks-" + uuid.uuid4().hex)
        job.mkdir()
        journal = Manifest(job / "manifest.sqlite")
        journal.create(archive_id=descriptor["archive_id"], root_name="restoration", options={})
        completed = False
        try:
            blocks = _rows(manifest, "blocks")
            pending = []
            for block in blocks:
                rows = _rows(manifest, "segments", block["id"])
                reused = block["id"] in saved["completed_blocks"]
                if reused:
                    # A checkpoint is not proof: hash each previously restored segment before skipping.
                    for seg in rows:
                        path = _staged_path(staged, seg["path"])
                        try:
                            with path.open("rb") as handle:
                                handle.seek(seg["offset"])
                                digest = hashlib.sha256()
                                remaining = seg["size"]
                                while remaining:
                                    context.check_cancelled()
                                    data = handle.read(min(BUFFER, remaining))
                                    if not data:
                                        break
                                    digest.update(data)
                                    remaining -= len(data)
                                if remaining or digest.hexdigest().upper() != seg["sha256"]:
                                    reused = False
                        except OSError:
                            reused = False
                        if not reused:
                            break
                if not reused:
                    pending.append(block)
                else:
                    context.emit("block_progress", f"已重新验证恢复检查点第 {block['id']}/{descriptor['blocks']} 块", completed=block['id'], total=descriptor['blocks'])
            with closing(_decoded_blocks(chain, root, pending, job, work_root, journal,
                                         performance or PerformanceOptions(), context, block_workers,
                                         destination=destination, resource_mode=resource_mode)) as decoded:
                for block, tar in decoded:
                    if shutil.disk_usage(destination).free < block["raw_bytes"] + RESERVE:
                        raise ImageArchiverError("Restore destination has insufficient space; checkpoint preserved")
                    _consume_tar(tar, _rows(manifest, "segments", block["id"]), staged, context)
                    saved["completed_blocks"] = sorted(set([*saved["completed_blocks"], block["id"]]))
                    atomic_write_json(marker, saved)
                    context.emit("block_progress", f"已恢复并验证 {block['id']}/{descriptor['blocks']} 块", completed=block['id'], total=descriptor['blocks'])
                    _inject_failure("restore_block_committed")
            for row in manifest.entries():
                if row["kind"] == "file":
                    path = _staged_path(staged, row["path"])
                    if path.stat().st_size != row["size"]:
                        with path.open("r+b") as handle:
                            handle.truncate(row["size"])
                            handle.flush()
                            os.fsync(handle.fileno())
            report = compare_tree(manifest, staged, context)
            file_id = staged.stat(follow_symlinks=False)
            saved.update(phase="ready_to_publish", root_file_id=[file_id.st_dev, file_id.st_ino])
            atomic_write_json(marker, saved)
            os.rename(staged, final)
            _inject_failure("restore_content_published")
            result = _finish_published_restore(manifest, final, state, saved, restore_ads, restore_acl, context,
                                               metadata_policy=metadata_policy, verified_report=report)
            completed = True
            return result
        except Exception as exc:
            raise ImageArchiverError(f"{exc}\nRestore checkpoint preserved at {state}. Run restore again with the same archive and destination.\nDecode diagnostics and scratch retained at {job}") from exc
        finally:
            if completed:
                _cleanup_tree(job, work_root, context)
            else:
                context.emit("diagnostics_preserved", "恢复未完成，解码日志与暂存保留供诊断", diagnostics_path=str(job))
