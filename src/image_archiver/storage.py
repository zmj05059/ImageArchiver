"""Conservative, volume-aware budgets. Estimates are not filesystem reservations."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from .errors import ImageArchiverError
from .util import format_bytes

MIB = 1024 ** 2
GIB = 1024 ** 3
RESERVE = GIB


def existing_parent(path: Path) -> Path:
    path = path.resolve()
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def volume_key(path: Path) -> str:
    anchor = existing_parent(path)
    if os.name == "nt":
        import ctypes
        volume = ctypes.create_unicode_buffer(1024)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if kernel.GetVolumePathNameW(str(anchor), volume, len(volume)):
            identity = ctypes.create_unicode_buffer(1024)
            if kernel.GetVolumeNameForVolumeMountPointW(volume.value, identity, len(identity)):
                return identity.value.casefold()
            return volume.value.casefold()
    return str(anchor.stat().st_dev)


def scratch_budget(payload_bytes: int) -> int:
    # TAR padding/header allowance + forward and reverse intermediates, one block only.
    return 8 * (payload_bytes + 32 * MIB) + 2 * GIB


def delivery_budget(source_bytes: int, entry_count: int, chunk_bytes: int, metadata_bytes: int = 0) -> int:
    blocks = max(1, (source_bytes + chunk_bytes - 1) // chunk_bytes) + entry_count // 32768
    tar_bytes = source_bytes + (entry_count + blocks) * 1024 + blocks * 10240
    # Each final part is required to satisfy this raw-TAR ceiling (fallback if necessary).
    return int(tar_bytes * 1.03) + blocks * 32 * MIB + metadata_bytes * 2 + RESERVE


def space_plan(source_bytes: int, entry_count: int, output: Path, roots: list[Path], chunk_bytes: int,
               metadata_bytes: int = 0) -> dict:
    if not roots:
        raise ImageArchiverError("At least one cache directory is required")
    output_key = volume_key(output.parent)
    final = delivery_budget(source_bytes, entry_count, chunk_bytes, metadata_bytes)
    scratch = scratch_budget(min(chunk_bytes, max(source_bytes, MIB)))
    seen = set()
    pools = []
    for root in roots:
        key = volume_key(root)
        free = shutil.disk_usage(existing_parent(root)).free
        shared = key == output_key
        needed = scratch + (final if shared else 0)
        pools.append({"path": str(root), "volume": key, "free_bytes": free,
                      "required_bytes": needed, "usable": free >= needed,
                      "same_as_output": shared, "duplicate_volume": key in seen})
        seen.add(key)
    target_free = shutil.disk_usage(existing_parent(output.parent)).free
    return {"source_bytes": source_bytes, "entry_count": entry_count, "chunk_bytes": chunk_bytes,
            "scratch_peak_policy_bytes": scratch, "delivery_budget_bytes": final,
            "output_free_bytes": target_free, "cache_pools": pools,
            "can_start": target_free >= final and any(p["usable"] for p in pools),
            "note": "Conservative forecast, not reserved capacity. Concurrent disk users, quotas, tool scratch and failures can still cause a safe pause. Expansion is monitored, not a hard filesystem quota."}


def choose_cache(roots: list[Path], payload_bytes: int, output: Path, remaining_delivery: int = 0,
                 excluded: set[str] | None = None) -> Path:
    excluded = excluded or set()
    output_key = volume_key(output.parent)
    for root in roots:
        if str(root) in excluded:
            continue
        try:
            key = volume_key(root)
            needed = scratch_budget(payload_bytes) + (remaining_delivery if key == output_key else 0)
            if shutil.disk_usage(existing_parent(root)).free >= needed:
                root.mkdir(parents=True, exist_ok=True)
                return root
        except OSError:
            continue
    raise ImageArchiverError(f"No cache volume has safe headroom for this block ({format_bytes(scratch_budget(payload_bytes))} scratch policy, plus remaining delivery if shared). Add/free a cache volume and resume; completed blocks are preserved.")
