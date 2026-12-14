"""User presets, historical run ledger, and verified preference/history backups.

All persistence stays inside the caller-supplied application data root (normally
``%LOCALAPPDATA%\\ImageArchiver``), uses bounded JSON reads, atomic writes, and
non-destructive path locks. Destructive flags (such as ``overwrite``) are never
persisted or restored.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
from pathlib import PurePosixPath, Path
import time
from typing import Any, Mapping
import uuid
import zipfile

from . import __version__
from .errors import ImageArchiverError
from .gui_session import SHARED_PREFERENCE_KEYS, TASK_SETTING_KEYS
from .util import atomic_write_json, exclusive_operation_path, format_bytes


BACKUP_FORMAT = "image-archiver-userdata-backup"
BACKUP_FORMAT_VERSION = 1
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_BACKUP_MEMBERS = 32
MAX_HISTORY_ITEMS = 40
MAX_USER_PRESETS = 50

REUSABLE_OPTION_KEYS = frozenset(
    (SHARED_PREFERENCE_KEYS - {"theme", "monitor_enabled", "footer_view_mode"})
    | {"fidelity_mode"}
)
REUSABLE_PATH_KEYS = frozenset({
    "source", "output", "work", "cache_extra",
    "archive", "restore_dest", "operation_work",
    "bench_source", "bench_output", "bench_work",
})
ALLOWED_CONFIG_KEYS = REUSABLE_OPTION_KEYS | REUSABLE_PATH_KEYS


def _timestamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _read_bounded_json(path: Path, default: Any) -> Any:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except OSError:
        return copy.deepcopy(default)
    if len(raw) > MAX_JSON_BYTES:
        return copy.deepcopy(default)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return copy.deepcopy(default)
    if not isinstance(parsed, type(default)):
        return copy.deepcopy(default)
    return parsed


def sanitize_reusable_config(values: Mapping[str, Any], *, include_paths: bool = True) -> dict[str, Any]:
    allowed = ALLOWED_CONFIG_KEYS if include_paths else REUSABLE_OPTION_KEYS
    cleaned: dict[str, Any] = {}
    for key, value in values.items():
        if key not in allowed or key == "overwrite":
            continue
        if isinstance(value, (str, int, float, bool)):
            cleaned[key] = value
    return cleaned


def history_file(data_dir: Path) -> Path:
    return Path(data_dir) / "task_history.json"


def presets_file(data_dir: Path) -> Path:
    return Path(data_dir) / "user_presets.json"


def load_task_history(data_dir: Path) -> list[dict[str, Any]]:
    payload = _read_bounded_json(history_file(data_dir), {"items": []})
    items = payload.get("items", [])
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)][:MAX_HISTORY_ITEMS]


def record_task_start(
    data_dir: Path,
    operation: str,
    config: Mapping[str, Any],
) -> str:
    """Persist a new task entry at start so even interrupted sessions can reuse options."""
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = history_file(root)
    run_id = uuid.uuid4().hex[:16]
    source_label = ""
    raw_src = str(config.get("source") or config.get("archive") or config.get("bench_source") or "").strip()
    if raw_src:
        source_label = Path(raw_src).name or raw_src
    entry = {
        "id": run_id,
        "recorded_at": _timestamp(),
        "operation": str(operation)[:64],
        "status": "running",
        "source_label": source_label[:120],
        "preset_label": str(config.get("preset", ""))[:48],
        "resource_mode": str(config.get("resource_mode", ""))[:32],
        "fidelity_mode": str(config.get("fidelity_mode", "lossless"))[:48],
        "config": sanitize_reusable_config(config, include_paths=True),
        "metrics": {},
    }
    try:
        with exclusive_operation_path(target):
            existing = load_task_history(root)
            updated = [entry, *[item for item in existing if item.get("id") != run_id]][:MAX_HISTORY_ITEMS]
            atomic_write_json(target, {"version": 1, "updated_at": _timestamp(), "items": updated})
    except (OSError, ValueError, ImageArchiverError):
        pass
    return run_id


def record_task_finish(
    data_dir: Path,
    run_id: str,
    status: str,
    result: Mapping[str, Any] | None = None,
    *,
    elapsed_seconds: float | None = None,
    error_message: str = "",
) -> None:
    if not run_id:
        return
    root = Path(data_dir)
    target = history_file(root)
    if not target.exists():
        return
    metrics: dict[str, Any] = {}
    if elapsed_seconds is not None and elapsed_seconds >= 0:
        metrics["elapsed_seconds"] = round(float(elapsed_seconds), 2)
    if isinstance(result, Mapping):
        src_summary = result.get("source_summary") or result.get("manifest") or {}
        if isinstance(src_summary, Mapping):
            if isinstance(src_summary.get("files"), int):
                metrics["source_files"] = src_summary["files"]
            if isinstance(src_summary.get("bytes"), int):
                metrics["source_bytes"] = src_summary["bytes"]
        fidelity_summary = result.get("fidelity_summary")
        if isinstance(fidelity_summary, Mapping) and isinstance(fidelity_summary.get("original_bytes"), int):
            metrics["original_bytes"] = fidelity_summary["original_bytes"]
        if isinstance(result.get("bytes"), int):
            metrics["archive_bytes"] = result["bytes"]
            ref_bytes = metrics.get("original_bytes") or metrics.get("source_bytes") or 0
            if isinstance(ref_bytes, int) and ref_bytes > 0:
                saved = max(0, ref_bytes - result["bytes"])
                metrics["space_saved_bytes"] = saved
                metrics["space_saving_pct"] = round(100.0 * (1.0 - result["bytes"] / ref_bytes), 2)
        if isinstance(result.get("blocks"), int):
            metrics["blocks"] = result["blocks"]
        if result.get("sha256"):
            metrics["sha256"] = str(result["sha256"])[:128]
        if result.get("bundle") or result.get("archive") or result.get("restored_root"):
            metrics["target_path"] = str(
                result.get("bundle") or result.get("archive") or result.get("restored_root")
            )[:400]
        if result.get("container_method"):
            metrics["container_method"] = str(result["container_method"])[:120]
        latency = result.get("gui_event_loop_latency")
        if isinstance(latency, Mapping):
            if latency.get("p95_upper_bound_ms") is not None:
                metrics["ui_p95_ms"] = latency["p95_upper_bound_ms"]
            if isinstance(latency.get("maximum_ms"), (int, float)):
                metrics["ui_max_ms"] = round(float(latency["maximum_ms"]), 1)
    if error_message:
        metrics["error"] = str(error_message)[:240]
    try:
        with exclusive_operation_path(target):
            items = load_task_history(root)
            for item in items:
                if item.get("id") == run_id:
                    item["status"] = str(status)[:24]
                    item["finished_at"] = _timestamp()
                    item["metrics"] = metrics
                    break
            atomic_write_json(target, {"version": 1, "updated_at": _timestamp(), "items": items})
    except (OSError, ValueError, ImageArchiverError):
        pass


def load_user_presets(data_dir: Path) -> list[dict[str, Any]]:
    payload = _read_bounded_json(presets_file(data_dir), {"presets": []})
    presets = payload.get("presets", [])
    if not isinstance(presets, list):
        return []
    return [dict(item) for item in presets if isinstance(item, dict) and item.get("name")][:MAX_USER_PRESETS]


def save_user_preset(
    data_dir: Path,
    name: str,
    config: Mapping[str, Any],
    *,
    include_paths: bool = True,
) -> dict[str, Any]:
    clean_name = " ".join(str(name or "").strip().split())[:64]
    if not clean_name:
        raise ImageArchiverError("预设名称不能为空")
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    target = presets_file(root)
    entry = {
        "name": clean_name,
        "updated_at": _timestamp(),
        "include_paths": bool(include_paths),
        "config": sanitize_reusable_config(config, include_paths=include_paths),
    }
    with exclusive_operation_path(target):
        existing = load_user_presets(root)
        filtered = [item for item in existing if str(item.get("name", "")).casefold() != clean_name.casefold()]
        updated = [entry, *filtered][:MAX_USER_PRESETS]
        atomic_write_json(target, {"version": 1, "updated_at": _timestamp(), "presets": updated})
    return entry


def delete_user_preset(data_dir: Path, name: str) -> bool:
    clean_name = " ".join(str(name or "").strip().split()).casefold()
    if not clean_name:
        return False
    root = Path(data_dir)
    target = presets_file(root)
    if not target.exists():
        return False
    with exclusive_operation_path(target):
        existing = load_user_presets(root)
        updated = [item for item in existing if str(item.get("name", "")).casefold() != clean_name]
        if len(updated) == len(existing):
            return False
        atomic_write_json(target, {"version": 1, "updated_at": _timestamp(), "presets": updated})
    return True


def format_history_choice(item: Mapping[str, Any]) -> str:
    when = str(item.get("recorded_at", ""))[5:16]
    op = str(item.get("operation", "任务"))
    src = str(item.get("source_label") or "未指定目录")
    preset = str(item.get("preset_label") or "")
    metrics = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
    badge = ""
    if isinstance(metrics.get("space_saving_pct"), (int, float)):
        badge = f" · 省 {metrics['space_saving_pct']}%"
    elif isinstance(metrics.get("archive_bytes"), int):
        badge = f" · {format_bytes(metrics['archive_bytes'])}"
    status_map = {"completed": "✓", "cancelled": "已取消", "failed": "未完成", "running": "上次启动"}
    st = status_map.get(str(item.get("status", "")), "")
    parts = [p for p in (when, op, src, preset) if p]
    return f"[历史 {st}] " + " · ".join(parts) + badge


def export_user_backup(data_dir: Path, destination_zip: Path) -> dict[str, Any]:
    """Package user preferences, custom presets, and historical run ledger into a verified ZIP."""
    root = Path(data_dir)
    dest = Path(destination_zip).resolve()
    if dest.suffix.lower() != ".zip":
        dest = dest.with_suffix(".zip")
    dest.parent.mkdir(parents=True, exist_ok=True)

    settings_data = _read_bounded_json(root / "settings.json", {})
    shared_prefs = {k: v for k, v in settings_data.items() if k in SHARED_PREFERENCE_KEYS}
    history_items = load_task_history(root)
    preset_items = load_user_presets(root)

    recent_sessions: list[dict[str, Any]] = []
    sessions_dir = root / "GuiSessions"
    if sessions_dir.is_dir():
        candidates = sorted(
            sessions_dir.glob("*/settings.json"),
            key=lambda p: p.stat().st_mtime_ns if p.is_file() else 0,
            reverse=True,
        )[:10]
        for session_file in candidates:
            snap = _read_bounded_json(session_file, {})
            if snap:
                recent_sessions.append({
                    "session_id": session_file.parent.name[:32],
                    "settings": sanitize_reusable_config(snap, include_paths=True),
                })

    payload_files: dict[str, bytes] = {
        "preferences.json": (json.dumps(shared_prefs, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        "task_history.json": (json.dumps({"version": 1, "items": history_items}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "user_presets.json": (json.dumps({"version": 1, "presets": preset_items}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "recent_sessions.json": (json.dumps({"sessions": recent_sessions}, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    }

    manifest = {
        "format": BACKUP_FORMAT,
        "format_version": BACKUP_FORMAT_VERSION,
        "app_version": __version__,
        "created_at": _timestamp(),
        "counts": {
            "preferences": len(shared_prefs),
            "history_runs": len(history_items),
            "user_presets": len(preset_items),
            "recent_sessions": len(recent_sessions),
        },
        "files": [
            {"name": name, "bytes": len(content), "sha256": _sha256_bytes(content)}
            for name, content in sorted(payload_files.items())
        ],
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    partial = dest.with_name(f".{dest.name}.partial-{uuid.uuid4().hex}")
    try:
        with zipfile.ZipFile(partial, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup-manifest.json", manifest_bytes)
            for name, content in sorted(payload_files.items()):
                zf.writestr(name, content)
        verify_user_backup(partial)
        partial.replace(dest)
    finally:
        partial.unlink(missing_ok=True)

    return {
        "backup_path": str(dest),
        "bytes": dest.stat().st_size,
        "sha256": _sha256_bytes(dest.read_bytes()),
        "counts": manifest["counts"],
        "created_at": manifest["created_at"],
    }


def _read_verified_backup_members(backup_zip: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    path = Path(backup_zip).resolve()
    if not path.is_file():
        raise ImageArchiverError(f"备份文件不存在：{path}")
    if path.stat().st_size > MAX_BACKUP_BYTES:
        raise ImageArchiverError("备份文件超出安全体积上限（16 MiB）")
    try:
        with zipfile.ZipFile(path, mode="r") as zf:
            infos = zf.infolist()
            if not infos or len(infos) > MAX_BACKUP_MEMBERS:
                raise ImageArchiverError("备份包成员数量异常")
            total_uncompressed = 0
            members: dict[str, bytes] = {}
            for info in infos:
                pure = PurePosixPath(info.filename)
                if (
                    info.is_dir()
                    or pure.is_absolute()
                    or ".." in pure.parts
                    or "\\" in info.filename
                    or ":" in info.filename
                    or len(pure.parts) != 1
                ):
                    raise ImageArchiverError(f"备份包包含不安全的路径条目：{info.filename}")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_BACKUP_BYTES:
                    raise ImageArchiverError("备份包解压体积超出安全上限")
                data = zf.read(info.filename)
                if len(data) != info.file_size:
                    raise ImageArchiverError(f"备份包条目长度不匹配：{info.filename}")
                members[info.filename] = data
    except zipfile.BadZipFile as exc:
        raise ImageArchiverError(f"备份文件不是有效的 ZIP 归档：{exc}") from exc

    if "backup-manifest.json" not in members:
        raise ImageArchiverError("备份包缺少 backup-manifest.json 校验清单")
    try:
        manifest = json.loads(members["backup-manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ImageArchiverError(f"备份清单无法解析：{exc}") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != BACKUP_FORMAT
        or manifest.get("format_version") != BACKUP_FORMAT_VERSION
    ):
        raise ImageArchiverError("不支持的备份包格式或版本")
    listed = manifest.get("files")
    if not isinstance(listed, list):
        raise ImageArchiverError("备份清单缺少文件校验项")
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise ImageArchiverError("备份清单文件项格式无效")
        name = item["name"]
        if name not in members:
            raise ImageArchiverError(f"备份包缺失清单声明的文件：{name}")
        raw = members[name]
        if len(raw) != item.get("bytes") or _sha256_bytes(raw) != str(item.get("sha256", "")).upper():
            raise ImageArchiverError(f"备份包文件 SHA-256 校验失败：{name}")
    return manifest, members


def verify_user_backup(backup_zip: Path) -> dict[str, Any]:
    manifest, _ = _read_verified_backup_members(backup_zip)
    return {
        "ok": True,
        "backup_path": str(Path(backup_zip).resolve()),
        "app_version": manifest.get("app_version", "unknown"),
        "created_at": manifest.get("created_at", ""),
        "counts": manifest.get("counts", {}),
    }


def import_user_backup(data_dir: Path, backup_zip: Path, *, merge: bool = True) -> dict[str, Any]:
    """Verify every member's SHA-256 and restore preferences, presets, and run history."""
    manifest, members = _read_verified_backup_members(backup_zip)
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)

    prefs_raw = json.loads(members.get("preferences.json", b"{}").decode("utf-8"))
    history_raw = json.loads(members.get("task_history.json", b'{"items":[]}').decode("utf-8"))
    presets_raw = json.loads(members.get("user_presets.json", b'{"presets":[]}').decode("utf-8"))

    restored_prefs = {
        k: v for k, v in (prefs_raw.items() if isinstance(prefs_raw, dict) else ())
        if k in SHARED_PREFERENCE_KEYS and isinstance(v, (str, int, float, bool))
    }
    shared_path = root / "settings.json"
    with exclusive_operation_path(shared_path):
        current_shared = _read_bounded_json(shared_path, {}) if merge else {}
        current_shared.update(restored_prefs)
        atomic_write_json(shared_path, current_shared)

    incoming_presets = [
        p for p in (presets_raw.get("presets", []) if isinstance(presets_raw, dict) else [])
        if isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("config"), dict)
    ]
    sanitized_presets = [
        {
            "name": " ".join(p["name"].strip().split())[:64],
            "updated_at": str(p.get("updated_at") or _timestamp())[:32],
            "include_paths": bool(p.get("include_paths", True)),
            "config": sanitize_reusable_config(p["config"], include_paths=bool(p.get("include_paths", True))),
        }
        for p in incoming_presets
        if p["name"].strip()
    ]
    preset_target = presets_file(root)
    with exclusive_operation_path(preset_target):
        existing_presets = load_user_presets(root) if merge else []
        seen_names = {p["name"].casefold() for p in sanitized_presets}
        merged_presets = [
            *sanitized_presets,
            *[p for p in existing_presets if str(p.get("name", "")).casefold() not in seen_names],
        ][:MAX_USER_PRESETS]
        atomic_write_json(preset_target, {"version": 1, "updated_at": _timestamp(), "presets": merged_presets})

    incoming_history = [
        h for h in (history_raw.get("items", []) if isinstance(history_raw, dict) else [])
        if isinstance(h, dict) and isinstance(h.get("id"), str) and isinstance(h.get("config"), dict)
    ]
    for item in incoming_history:
        item["config"] = sanitize_reusable_config(item["config"], include_paths=True)
    history_target = history_file(root)
    with exclusive_operation_path(history_target):
        existing_history = load_task_history(root) if merge else []
        by_id: dict[str, dict[str, Any]] = {}
        for item in [*existing_history, *incoming_history]:
            rid = str(item.get("id", ""))
            if rid and rid not in by_id:
                by_id[rid] = item
        merged_history = sorted(
            by_id.values(),
            key=lambda x: str(x.get("recorded_at", "")),
            reverse=True,
        )[:MAX_HISTORY_ITEMS]
        atomic_write_json(history_target, {"version": 1, "updated_at": _timestamp(), "items": merged_history})

    return {
        "ok": True,
        "backup_created_at": manifest.get("created_at", ""),
        "restored_preferences": len(restored_prefs),
        "total_presets": len(merged_presets),
        "total_history_runs": len(merged_history),
    }
