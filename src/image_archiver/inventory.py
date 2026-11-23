"""Bounded parent-folder catalogue and independently useful delivery records.

The catalogue describes siblings but never claims that siblings were archived.
Selected entries come from the hashed manifest, rather than a second guess at
which files the TAR contains. Extra SQLite tables preserve format-v1 readers.
"""
from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Any

from .manifest import Manifest
from .ntfs import is_reparse_point
from .operation import OperationContext
from .util import atomic_write_text, is_relative_to, sha256_file


CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS parent_catalog (
 path TEXT PRIMARY KEY, kind TEXT NOT NULL, logical_bytes INTEGER,
 allocated_bytes INTEGER, creation_ns INTEGER, mtime_ns INTEGER,
 attributes INTEGER, archived INTEGER NOT NULL, sha256 TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS catalog_info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def allocation_bytes(path: Path, stat: os.stat_result | None = None) -> int | None:
    """Per-file allocated data bytes; hard links are counted per pathname."""
    if os.name != "nt":
        value = stat if stat is not None else path.stat(follow_symlinks=False)
        blocks = getattr(value, "st_blocks", None)
        return int(blocks * 512) if blocks is not None else None
    kernel, info_type = _windows_allocation_api()
    handle = kernel.CreateFileW(str(path), 0, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        return None
    try:
        value = info_type()
        if not kernel.GetFileInformationByHandleEx(handle, 1, ctypes.byref(value), ctypes.sizeof(value)):
            return None
        return int(value.AllocationSize)
    finally:
        kernel.CloseHandle(handle)


@lru_cache(maxsize=1)
def _windows_allocation_api():
    from ctypes import wintypes

    class FileStandardInfo(ctypes.Structure):
        _fields_ = [("AllocationSize", ctypes.c_longlong), ("EndOfFile", ctypes.c_longlong),
                    ("NumberOfLinks", wintypes.DWORD), ("DeletePending", wintypes.BOOLEAN),
                    ("Directory", wintypes.BOOLEAN)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = (wintypes.HANDLE, ctypes.c_int,
                                                  ctypes.c_void_p, wintypes.DWORD)
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    return kernel, FileStandardInfo


def capture_parent_catalog(
    manifest: Manifest, source: Path, *, excluded: list[Path], context: OperationContext,
    max_sibling_entries: int = 250_000, max_seconds: float = 30.0,
) -> dict[str, Any]:
    parent = source.parent
    excluded = [path.resolve() for path in excluded]
    started = time.monotonic()
    counts = {"selected_files": 0, "selected_directories": 0, "selected_logical_bytes": 0,
              "selected_allocated_bytes_known": 0, "selected_allocation_unknown": 0,
              "sibling_entries": 0, "errors": 0, "reparse_skipped": 0, "excluded": 0}
    truncated = False
    context.emit("stage_started", "Recording parent folder catalogue (siblings are not archived)",
                 stage="parent_catalog", ordinal=15)
    with manifest.session() as db:
        db.executescript(CATALOG_SCHEMA)
        db.execute("DELETE FROM parent_catalog")
        db.execute("DELETE FROM catalog_info")
        insert = "INSERT OR REPLACE INTO parent_catalog VALUES(?,?,?,?,?,?,?,?,?,?)"
        # Read rows incrementally. The selected subtree is complete even if sibling enumeration is bounded.
        for row in db.execute("SELECT * FROM entries ORDER BY path"):
            context.check_cancelled()
            rel = source.name if row["path"] == "." else source.name + "/" + row["path"]
            path = parent / Path(rel)
            allocated = allocation_bytes(path) if row["kind"] == "file" else 0
            note = None if allocated is not None else "allocation unavailable"
            db.execute(insert, (rel, row["kind"], row["size"], allocated, row["creation_ns"],
                                row["mtime_ns"], row["attributes"], 1, row["sha256"], note))
            if row["kind"] == "file":
                counts["selected_files"] += 1
                counts["selected_logical_bytes"] += row["size"]
                counts["selected_allocated_bytes_known"] += allocated or 0
                counts["selected_allocation_unknown"] += allocated is None
            else:
                counts["selected_directories"] += 1

        # scandir iterators form a depth-first stack, bounded by depth rather than tree size.
        iterators: list[Any] = []
        deadline = time.monotonic() + max_seconds
        try:
            iterators.append(os.scandir(parent))
            while iterators:
                context.check_cancelled()
                if counts["sibling_entries"] >= max_sibling_entries or time.monotonic() > deadline:
                    truncated = True
                    break
                try:
                    item = next(iterators[-1])
                except StopIteration:
                    iterators.pop().close()
                    continue
                path = Path(item.path)
                if path == source:
                    continue
                relative = path.relative_to(parent).as_posix()
                counts["sibling_entries"] += 1
                if any(path == value or is_relative_to(path, value) for value in excluded):
                    counts["excluded"] += 1
                    db.execute(insert, (relative, "excluded", None, None, None, None, None, 0, None,
                                        "work/output delivery excluded"))
                    continue
                try:
                    before = item.stat(follow_symlinks=False)
                    reparse = is_reparse_point(before) or item.is_symlink()
                    is_dir = item.is_dir(follow_symlinks=False)
                    kind = "reparse" if reparse else "dir" if is_dir else "file"
                    allocated = allocation_bytes(path, before) if kind == "file" else None
                    db.execute(insert, (relative, kind, before.st_size if kind == "file" else 0,
                                        allocated, int(getattr(before, "st_birthtime_ns", before.st_ctime_ns)),
                                        before.st_mtime_ns, int(getattr(before, "st_file_attributes", 0)),
                                        0, None, "not followed" if reparse else None))
                    if reparse:
                        counts["reparse_skipped"] += 1
                    elif is_dir:
                        try:
                            iterators.append(os.scandir(path))
                        except OSError as exc:
                            counts["errors"] += 1
                            db.execute("UPDATE parent_catalog SET note=? WHERE path=?", (str(exc), relative))
                except OSError as exc:
                    counts["errors"] += 1
                    db.execute(insert, (relative, "unreadable", None, None, None, None, None, 0, None, str(exc)))
                if counts["sibling_entries"] % 1000 == 0:
                    context.emit("stage_progress", f"Catalogued {counts['sibling_entries']} sibling entries",
                                 stage="parent_catalog", ordinal=15)
        except OSError as exc:
            counts["errors"] += 1
            db.execute(insert, (".", "unreadable", None, None, None, None, None, 0, None, str(exc)))
        finally:
            for iterator in iterators:
                iterator.close()
        info = {**counts, "format_version": 1, "parent_path": str(parent), "source_name": source.name,
                "snapshot_ns": time.time_ns(), "elapsed_seconds": round(time.monotonic() - started, 3),
                "sibling_catalog_complete": not truncated and not counts["errors"],
                "sibling_limit_reached": truncated, "max_sibling_entries": max_sibling_entries,
                "max_sibling_seconds": max_seconds,
                "allocation_semantics": "Per pathname allocated data bytes; hard links may double count; excludes ADS and filesystem metadata",
                "snapshot_semantics": "Selected paths and hashes are from the archive manifest; sibling metadata is a non-atomic observation; reparse and output/work trees excluded"}
        db.executemany("INSERT INTO catalog_info VALUES(?,?)",
                       [(key, json.dumps(value, ensure_ascii=False)) for key, value in info.items()])
    manifest.set_info("parent_catalog_json", info)
    context.emit("stage_completed", "Parent folder catalogue recorded" + (" (partial sibling scan)" if truncated else ""),
                 stage="parent_catalog", ordinal=15, summary=info)
    return info


def write_delivery_report(manifest: Manifest, output: Path, result: dict[str, Any],
                          context: OperationContext) -> dict[str, Any]:
    """Publish an SQLite catalogue and a streaming text report beside the delivery.

    The archive itself embeds the pre-publication catalogue. This post-publication
    copy adds the final delivery sizes without a self-hash cycle in the archive.
    """
    catalog = Path(str(output) + ".catalog.sqlite")
    report = Path(str(output) + ".report.txt")
    token = uuid.uuid4().hex
    temporary = catalog.with_name(catalog.name + ".partial-" + token)
    text_temporary = report.with_name(report.name + ".partial-" + token)
    try:
        with manifest.session() as db, closing(sqlite3.connect(temporary)) as destination:
            db.backup(destination)
        payload_paths = [Path(path) for path in result.get("volumes", [])]
        if result.get("archive"):
            payload_paths.append(Path(result["archive"]))
        if result.get("volume_descriptor"):
            descriptor = Path(result["volume_descriptor"])
            payload_paths.extend([descriptor, Path(str(descriptor) + ".sha256")])
        payload_paths.append(Path(str(output) + ".sha256"))
        # Paths are explicit and belong to this job; unrelated destination files are never counted.
        delivery = [{"name": path.name, "bytes": path.stat().st_size} for path in payload_paths if path.is_file()]
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS delivery_info(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.executemany("INSERT OR REPLACE INTO delivery_info VALUES(?,?)", [
                ("archive_sha256", result["sha256"]), ("archive_bytes", str(result["bytes"])),
                ("delivery_files_json", json.dumps(delivery, ensure_ascii=False)),
                ("full_verify", json.dumps(result["full_verify"])),
                ("container_method", str(result.get("container_method", "unavailable"))),
                ("delivered_bytes_including_reports", "0" * 20),
            ])
        source_summary = manifest.entry_summary()
        catalog_info = json.loads(manifest.info().get("parent_catalog_json", "{}"))
        with text_temporary.open("w", encoding="utf-8", newline="\n") as handle, closing(sqlite3.connect(temporary)) as db:
            handle.write("ImageArchiver 归档交付记录 / Archive delivery report\n")
            handle.write(f"归档 ID: {manifest.info()['archive_id']}\n")
            handle.write(f"源目录: {catalog_info.get('parent_path', '')} / {manifest.info()['root_name']}\n")
            handle.write(f"原始文件: {source_summary['files']}；目录（含根目录）: {source_summary['directories']}\n")
            handle.write(f"原始逻辑大小: {source_summary['bytes']} bytes；命名数据流: {source_summary['stream_bytes']} bytes\n")
            handle.write(f"已知文件分配空间: {catalog_info.get('selected_allocated_bytes_known', 'unknown')} bytes；无法读取分配空间的文件: {catalog_info.get('selected_allocation_unknown', 'unknown')}\n")
            handle.write("分配空间按路径汇总，硬链接可能重复计数，不包括命名数据流和文件系统元数据；并非删除后必定释放的容量。\n")
            handle.write(f"归档大小（全部分卷之和）: {result['bytes']} bytes\n")
            handle.write(f"归档 SHA-256: {result['sha256']}\n")
            handle.write(f"完整逆链验证: {result['full_verify']}；容器实际方法: {result.get('container_method', 'unavailable')}\n")
            handle.write(f"上一级目录清单完整: {catalog_info.get('sibling_catalog_complete', False)}；跳过重解析点: {catalog_info.get('reparse_skipped', 0)}；读取错误: {catalog_info.get('errors', 0)}\n")
            handle.write("同级目录仅记录信息，不包含于归档。清单为扫描时观察结果，不是整个父目录的事务快照。\n")
            handle.write("交付总大小（含清单/报告及校验文件）: ")
            counter_offset = handle.tell()
            handle.write("0" * 20 + " bytes\n\n交付文件:\n")
            for item in delivery:
                handle.write(f"{item['bytes']:>16}  {item['name']}\n")
            handle.write(f"清单: {catalog.name}\n报告: {report.name}\n\n上一级目录结构（JSON 引号保护特殊字符）:\n")
            handle.write("归档状态 | 类型 | 逻辑 bytes | 分配 bytes | 相对路径 | 说明\n")
            for row in db.execute("SELECT archived,kind,logical_bytes,allocated_bytes,path,note FROM parent_catalog ORDER BY path"):
                context.check_cancelled()
                handle.write(f"{'已归档' if row[0] else '未归档'} | {row[1]} | {row[2]} | {row[3]} | {json.dumps(row[4], ensure_ascii=False)} | {row[5] or ''}\n")
            handle.flush()
            os.fsync(handle.fileno())
        # Fixed-width counters make the reported byte total exact without self-reference growth.
        sidecar_bytes = sum(len(f"{'0' * 64}  {path.name}\n".encode("utf-8")) for path in (catalog, report))
        total = sum(item["bytes"] for item in delivery) + temporary.stat().st_size + text_temporary.stat().st_size + sidecar_bytes
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("UPDATE delivery_info SET value=? WHERE key='delivered_bytes_including_reports'", (f"{total:020d}",))
        with text_temporary.open("r+", encoding="utf-8", newline="\n") as handle:
            handle.seek(counter_offset)
            handle.write(f"{total:020d}")
            handle.flush()
            os.fsync(handle.fileno())
        context.check_cancelled()
        os.replace(temporary, catalog)
        os.replace(text_temporary, report)
        for path in (catalog, report):
            atomic_write_text(Path(str(path) + ".sha256"), f"{sha256_file(path)}  {path.name}\n")
        return {"catalog": str(catalog), "report": str(report), "delivered_bytes": total,
                "source_summary": source_summary, "parent_catalog": catalog_info}
    finally:
        for path in (temporary, text_temporary):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # Antivirus/another reader may briefly hold a partial file. Do not
                # replace the original diagnostic with a best-effort cleanup error.
                pass
