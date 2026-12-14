"""Explicit opt-in recognizable lossy image preparation for space-first cold archives.

Original source files are strictly read-only. This module is never invoked in the
default ``lossless`` mode. Non-image files, videos, and images that do not shrink
after transcoding are copied verbatim so every entry remains usable and auditable.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import io
import os
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError, features

from .errors import ImageArchiverError, UnsafePathError
from .ntfs import is_reparse_point
from .operation import OperationContext, ensure_context
from .util import copy_file_fsynced, sha256_file


MAX_RECOGNIZABLE_PIXELS = 180_000_000

RECOGNIZABLE_IMAGE_SUFFIXES = frozenset({
    ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp",
})

# Core EXIF tags worth keeping (Make, Model, DateTime, DateTimeOriginal, DateTimeDigitized)
_KEEP_EXIF_TAGS = (271, 272, 306, 36867, 36868)


@dataclass(frozen=True)
class FidelityProfile:
    key: str
    label: str
    lossless: bool
    codec: str
    extension: str
    max_side: int
    quality: int
    description: str


FIDELITY_PROFILES: dict[str, FidelityProfile] = {
    "lossless": FidelityProfile(
        key="lossless",
        label="严格无损原件（默认 · 逐字节 SHA-256 一致）",
        lossless=True,
        codec="original",
        extension="",
        max_side=0,
        quality=100,
        description="100% 保留原始文件字节、画质细节与内部全部轨道/元数据",
    ),
    "recognizable_hd": FidelityProfile(
        key="recognizable_hd",
        label="高压缩可辨识 · 清晰图文 (WebP 1920px)",
        lossless=False,
        codec="WEBP",
        extension=".webp",
        max_side=1920,
        quality=65,
        description="显式有损：长边限 1920px，剥离多图冗余流，清晰保留界面/路牌文字，约省 95%~97% 空间",
    ),
    "recognizable_standard": FidelityProfile(
        key="recognizable_standard",
        label="高压缩可辨识 · 均衡省空间 (WebP 1600px)",
        lossless=False,
        codec="WEBP",
        extension=".webp",
        max_side=1600,
        quality=55,
        description="显式有损：长边限 1600px，兼顾文字可辨识度与磁盘占用，约省 97%~98.5% 空间",
    ),
    "recognizable_extreme": FidelityProfile(
        key="recognizable_extreme",
        label="高压缩可辨识 · 极限缩容 (AVIF 1280px)",
        lossless=False,
        codec="AVIF",
        extension=".avif",
        max_side=1280,
        quality=38,
        description="显式有损：长边限 1280px 采用 AVIF 高效帧内编码，仅保留可辨识特征与主体文字，约省 98.5%~99.4% 空间",
    ),
}


def validate_fidelity_mode(value: str) -> str:
    if not isinstance(value, str) or value not in FIDELITY_PROFILES:
        allowed = ", ".join(FIDELITY_PROFILES)
        raise ImageArchiverError(f"Fidelity mode must be one of: {allowed}")
    return value


def _effective_codec(profile: FidelityProfile) -> tuple[str, str, dict[str, Any]]:
    if profile.codec == "AVIF":
        if features.check("avif"):
            return "AVIF", ".avif", {"quality": profile.quality, "speed": 6}
        return "WEBP", ".webp", {"quality": max(42, profile.quality + 4), "method": 4}
    return "WEBP", ".webp", {"quality": profile.quality, "method": 4}


def _encode_recognizable_bytes(src: Path, max_side: int, codec: str, save_kwargs: dict[str, Any]) -> bytes | None:
    try:
        with Image.open(src) as img:
            width, height = img.size
            if width <= 0 or height <= 0 or width * height > MAX_RECOGNIZABLE_PIXELS:
                return None
            if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                return None
            raw_exif = img.getexif()
            transposed = ImageOps.exif_transpose(img)
            has_alpha = "A" in transposed.getbands()
            if has_alpha:
                work = transposed.convert("RGBA")
            elif transposed.mode not in ("RGB", "L"):
                work = transposed.convert("RGB")
            else:
                work = transposed
            w, h = work.size
            if max_side > 0 and max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
                work = work.resize(new_size, Image.Resampling.LANCZOS)
            clean_exif = Image.Exif()
            for tag in _KEEP_EXIF_TAGS:
                if tag in raw_exif:
                    clean_exif[tag] = raw_exif[tag]
            exif_bytes = clean_exif.tobytes() if len(clean_exif) else b""
            buf = io.BytesIO()
            params = dict(save_kwargs)
            if exif_bytes:
                params["exif"] = exif_bytes
            work.save(buf, format=codec, **params)
            return buf.getvalue()
    except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def _preserve_timestamps(src_stat: os.stat_result, dst: Path) -> None:
    try:
        os.utime(dst, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    except OSError:
        pass


def prepare_recognizable_source(
    source: Path,
    staged_root: Path,
    fidelity_mode: str,
    context: OperationContext | None = None,
    *,
    max_workers: int = 4,
) -> dict[str, Any]:
    """Build a read-only transcoded staging mirror of ``source`` for block packing."""
    validate_fidelity_mode(fidelity_mode)
    profile = FIDELITY_PROFILES[fidelity_mode]
    if profile.lossless:
        raise ImageArchiverError("Lossless fidelity mode does not use recognizable transcoding")
    ctx = ensure_context(context)
    codec, target_ext, save_kwargs = _effective_codec(profile)
    staged_root.mkdir(parents=True, exist_ok=True)

    def walk_error(exc: OSError) -> None:
        raise ImageArchiverError(f"Cannot scan source for recognizable staging: {exc}") from exc

    directories: list[Path] = []
    files: list[tuple[Path, Path, os.stat_result]] = []
    for current, dirnames, filenames in os.walk(source, followlinks=False, onerror=walk_error):
        cur_path = Path(current)
        dirnames.sort()
        filenames.sort()
        for d in dirnames:
            ctx.check_cancelled()
            dp = cur_path / d
            st = dp.stat(follow_symlinks=False)
            if is_reparse_point(st):
                raise UnsafePathError(f"Source contains a reparse point: {dp}")
            directories.append(dp.relative_to(source))
        for f in filenames:
            ctx.check_cancelled()
            fp = cur_path / f
            st = fp.stat(follow_symlinks=False)
            if is_reparse_point(st):
                raise UnsafePathError(f"Source contains a reparse point: {fp}")
            files.append((fp, fp.relative_to(source), st))

    for rel_dir in directories:
        target_dir = staged_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)

    # Pre-calculate collision-free target relative paths per directory
    existing_folded = {rel.as_posix().casefold() for _, rel, _ in files}
    allocated_folded: set[str] = set()
    plan_items: list[tuple[Path, Path, os.stat_result, Path, bool]] = []
    for src_file, rel_path, st in files:
        eligible = rel_path.suffix.lower() in RECOGNIZABLE_IMAGE_SUFFIXES and st.st_size > 4096
        if eligible:
            candidate = rel_path.with_suffix(target_ext)
            key = candidate.as_posix().casefold()
            if (key in existing_folded and candidate.as_posix().casefold() != rel_path.as_posix().casefold()) or key in allocated_folded:
                candidate = rel_path.with_name(rel_path.name + target_ext)
                key = candidate.as_posix().casefold()
            allocated_folded.add(key)
            plan_items.append((src_file, rel_path, st, candidate, True))
        else:
            allocated_folded.add(rel_path.as_posix().casefold())
            plan_items.append((src_file, rel_path, st, rel_path, False))

    ctx.emit("stage_started", f"正在生成高压缩可辨识副本（{profile.label}，原件只读不修改）", stage="recognizable_transcode")

    def process_item(item: tuple[Path, Path, os.stat_result, Path, bool]) -> dict[str, Any]:
        src_file, rel_path, st, candidate_rel, eligible = item
        ctx.check_cancelled()
        orig_sha = sha256_file(src_file, cancel_check=ctx.check_cancelled)
        orig_bytes = st.st_size
        if eligible:
            encoded = _encode_recognizable_bytes(src_file, profile.max_side, codec, save_kwargs)
            if encoded is not None and 0 < len(encoded) < orig_bytes:
                dst = staged_root / candidate_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                with dst.open("xb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                _preserve_timestamps(st, dst)
                arch_sha = sha256_file(dst, cancel_check=ctx.check_cancelled)
                return {
                    "original_path": rel_path.as_posix(),
                    "archived_path": candidate_rel.as_posix(),
                    "original_bytes": orig_bytes,
                    "archived_bytes": len(encoded),
                    "original_sha256": orig_sha,
                    "archived_sha256": arch_sha,
                    "action": f"transcoded_{codec.lower()}",
                }
        # Fallback or non-image: preserve exact original bytes & filename
        dst = staged_root / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        copy_file_fsynced(src_file, dst, cancel_check=ctx.check_cancelled, exclusive=True)
        _preserve_timestamps(st, dst)
        return {
            "original_path": rel_path.as_posix(),
            "archived_path": rel_path.as_posix(),
            "original_bytes": orig_bytes,
            "archived_bytes": orig_bytes,
            "original_sha256": orig_sha,
            "archived_sha256": orig_sha,
            "action": "kept_original",
        }

    workers = max(1, min(8, int(max_workers or 4)))
    ledger_entries: list[dict[str, Any]] = []
    total = len(plan_items)
    if total:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ia-recog") as pool:
            for idx, record in enumerate(pool.map(process_item, plan_items), 1):
                ledger_entries.append(record)
                if idx == total or idx % max(1, min(25, total // 10 or 1)) == 0:
                    ctx.emit(
                        "stage_progress",
                        f"可辨识图像转换 {idx}/{total}",
                        stage="recognizable_transcode",
                        completed=idx,
                        total=total,
                    )

    for rel_dir in reversed(directories):
        src_dir = source / rel_dir
        dst_dir = staged_root / rel_dir
        try:
            _preserve_timestamps(src_dir.stat(follow_symlinks=False), dst_dir)
        except OSError:
            pass

    orig_total = sum(item["original_bytes"] for item in ledger_entries)
    arch_total = sum(item["archived_bytes"] for item in ledger_entries)
    transcoded_count = sum(1 for item in ledger_entries if item["action"].startswith("transcoded_"))
    kept_count = len(ledger_entries) - transcoded_count
    saving_ratio = round(1.0 - (arch_total / orig_total), 6) if orig_total > 0 else 0.0
    summary = {
        "fidelity_mode": fidelity_mode,
        "lossless": False,
        "codec": codec,
        "max_side": profile.max_side,
        "quality": profile.quality,
        "files_total": len(ledger_entries),
        "directories_total": len(directories) + 1,
        "transcoded_files": transcoded_count,
        "kept_original_files": kept_count,
        "original_bytes": orig_total,
        "staged_bytes": arch_total,
        "space_saving_ratio": saving_ratio,
    }
    ctx.emit(
        "stage_completed",
        f"可辨识副本准备完成：转换 {transcoded_count} 项，原样保留 {kept_count} 项，体积缩减 {saving_ratio * 100:.1f}%",
        stage="recognizable_transcode",
    )
    return {"summary": summary, "entries": ledger_entries}
