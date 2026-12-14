from __future__ import annotations

import os
import re
import ctypes
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .errors import ImageArchiverError


SREP_ACCELERATORS = (0, 1, 2, 4, 8, 16, 32, 64)
# Encoder maximum is 3840 MiB, not 4096: upstream 7-Zip 26.02
# DOC/src-history.txt (21.03) and CPP/7zip/UI/GUI/CompressDialog.cpp.
DICTIONARY_SIZES_MB = (4, 8, 16, 32, 64, 128, 256, 512, 1024, 1536, 2048, 3072, 3840)
MAX_VOLUME_SIZE_BYTES = 16 * 1024**4
MAX_MEMORY_BUDGET_MB = 1024 * 1024
MEMORY_CHOICES_MB = (256, 512, 1024, 2048, 4096, 8192, 12288, 16384, 24576, 32768, 49152, 65536, 98304, 131072, 196608, 262144, 524288, 1048576)


def estimate_lzma2_memory_mb(dictionary_mb: int, threads: int, level: int = 9) -> int:
    """Planning estimate for the pinned x64 encoder, never a hard RSS limit.

    Accounts for match-finder tables and parallel input/output chunks using
    the upstream 26.02 GUI memory model as a reference. Includes additional
    10% plus 128 MiB headroom; small inputs can use substantially less.
    """
    if not dictionary_mb or level == 0:
        return 0
    mib = 1024**2
    dictionary = dictionary_mb * mib
    # Hash table uses a rounded power of two, capped relative to large windows.
    hash_slots = (1 << (dictionary - 1).bit_length()) // 2
    if hash_slots >= 16 * mib:
        hash_slots //= 2
    hash_slots = max(hash_slots, 256 * 1024 if level < 5 else 65536)
    encoder = hash_slots * 4 + dictionary * (8 if level >= 5 else 4) + 2 * mib
    per_encoder_threads = 2 if threads > 1 and level >= 5 else 1
    if per_encoder_threads == 2:
        encoder += 6 * mib
    copies = max(1, (threads + per_encoder_threads - 1) // per_encoder_threads)
    if copies == 1:
        buffer = dictionary + 65536 + (mib if per_encoder_threads == 2 else 0)
        buffer += buffer // (2 if buffer < 1024 * mib else 4)
        total = encoder + min(buffer, 2**32 - 65536)
    else:
        chunk = max(dictionary, min(256 * mib, max(mib, dictionary * 4)))
        total = copies * (encoder + chunk) + (copies + copies // 8 + 1) * chunk
    estimate = (total * 11 + 10 * mib - 1) // (10 * mib) + 128
    return max(estimate, dictionary_mb * 12 * copies + 128)


def _checked_resources(resources: ResourceSnapshot) -> ResourceSnapshot:
    if any(type(value) is not int or value <= 0 for value in (
        resources.logical_cores, resources.total_memory_mb, resources.available_memory_mb,
    )):
        raise ImageArchiverError("Invalid hardware resource snapshot")
    return resources


def resource_limits(resources: ResourceSnapshot | None = None) -> dict[str, Any]:
    """Cheap, current UI choices. Available RAM is not reserved by this call."""
    resources = _checked_resources(resources or resource_snapshot())
    available = min(resources.total_memory_mb, resources.available_memory_mb)
    reserve = min(max(128, resources.total_memory_mb // 16), max(128, available // 4))
    maximum = max(0, min(MAX_MEMORY_BUDGET_MB, available - reserve))
    return {
        "logical_cores": resources.logical_cores,
        "available_memory_mb": available,
        "total_memory_mb": resources.total_memory_mb,
        "reserve_memory_mb": reserve,
        "max_memory_budget_mb": maximum,
        "memory_choices_mb": tuple(value for value in MEMORY_CHOICES_MB if value <= maximum),
        "backend_max_dictionary_mb": DICTIONARY_SIZES_MB[-1],
        "policy_is_hard_cap": False,
    }


def available_dictionary_sizes(
    cpu_threads: int = 0, memory_budget_mb: int = 0, compression_level: int = 9,
    resources: ResourceSnapshot | None = None,
) -> tuple[int, ...]:
    resources = _checked_resources(resources or resource_snapshot())
    limit = resource_limits(resources)["max_memory_budget_mb"]
    if memory_budget_mb:
        limit = min(limit, memory_budget_mb)
    threads = cpu_threads or max(1, resources.logical_cores - 1)
    return tuple(value for value in DICTIONARY_SIZES_MB
                 if estimate_lzma2_memory_mb(value, threads, compression_level) <= limit)


@dataclass(frozen=True)
class ResourceSnapshot:
    logical_cores: int
    total_memory_mb: int
    available_memory_mb: int
    memory_source: str = "provided"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def resource_snapshot() -> ResourceSnapshot:
    """Read inexpensive native counters; no sensor probing or elevation."""
    cores = max(1, os.cpu_count() or 1)
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in
                ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "extended")
            ]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return ResourceSnapshot(cores, status.total // 1024**2, status.available // 1024**2, "Windows")
    # Missing counters must never select an aggressive preset.
    return ResourceSnapshot(cores, 2048, 1024, "conservative fallback")


@dataclass(frozen=True)
class PerformanceOptions:
    cpu_threads: int = 0
    memory_budget_mb: int = 0
    dictionary_mb: int = 0
    compression_level: int = 9
    solid: bool = True
    precomp_intense: bool = True
    srep_accelerator: int = 2

    def validate(self) -> None:
        for name in ("cpu_threads", "memory_budget_mb", "dictionary_mb", "compression_level", "srep_accelerator"):
            if type(getattr(self, name)) is not int:
                raise ImageArchiverError(f"{name} must be an integer")
        logical = os.cpu_count() or 1
        if not 0 <= self.cpu_threads <= logical:
            raise ImageArchiverError(f"CPU threads must be 0 (automatic) or 1..{logical}")
        if self.memory_budget_mb != 0 and not 256 <= self.memory_budget_mb <= MAX_MEMORY_BUDGET_MB:
            raise ImageArchiverError("Memory budget must be 0 (automatic) or 256..1048576 MiB")
        if self.dictionary_mb not in {0, *DICTIONARY_SIZES_MB}:
            raise ImageArchiverError("7-Zip dictionary must be automatic or one of " + "/".join(map(str, DICTIONARY_SIZES_MB)) + " MiB")
        if self.memory_budget_mb and self.estimated_seven_zip_memory_mb() > self.memory_budget_mb:
            raise ImageArchiverError(
                "Memory budget is too small for the selected 7-Zip dictionary; "
                f"estimated requirement is {self.estimated_seven_zip_memory_mb()} MiB"
            )
        if not 0 <= self.compression_level <= 9:
            raise ImageArchiverError("7-Zip compression level must be between 0 (store outer payload) and 9")
        if self.srep_accelerator not in SREP_ACCELERATORS:
            raise ImageArchiverError("Unsupported SREP accelerator")
        if type(self.solid) is not bool or type(self.precomp_intense) is not bool:
            raise ImageArchiverError("Solid and Precomp intense settings must be booleans")

    def validate_resources(self, resources: ResourceSnapshot | None = None) -> None:
        """Validate a NEW compression task; not an archive-decoder requirement.

        Repeat immediately before work starts. Other applications can consume
        RAM after this check, so failures still require resumable checkpoints.
        """
        self.validate()
        resources = _checked_resources(resources or resource_snapshot())
        limits = resource_limits(resources)
        if self.cpu_threads > resources.logical_cores:
            raise ImageArchiverError("CPU thread setting exceeds the current host")
        if self.memory_budget_mb > limits["max_memory_budget_mb"]:
            raise ImageArchiverError(
                f"Requested memory policy {self.memory_budget_mb} MiB exceeds current safe planning limit "
                f"{limits['max_memory_budget_mb']} MiB; release RAM or choose a new preset"
            )
        required = self.estimated_seven_zip_memory_mb()
        if required > limits["max_memory_budget_mb"]:
            raise ImageArchiverError(
                f"7-Zip estimated requirement {required} MiB exceeds current available planning limit "
                f"{limits['max_memory_budget_mb']} MiB; reduce dictionary or CPU threads"
            )

    def resolved(self, resources: ResourceSnapshot | None = None) -> PerformanceOptions:
        """Freeze automatic fields for a new job without changing explicit ones."""
        resources = _checked_resources(resources or resource_snapshot())
        preset = make_preset("balanced", resources)
        threads = self.cpu_threads or preset.cpu_threads
        budget = self.memory_budget_mb or preset.memory_budget_mb
        dictionary = self.dictionary_mb
        if self.compression_level == 0:
            dictionary = 0
        elif not dictionary:
            fitting = available_dictionary_sizes(threads, budget, self.compression_level, resources)
            dictionary = max((value for value in fitting if value <= 128), default=0)
            if not dictionary:
                raise ImageArchiverError("No dictionary fits the current RAM/thread settings")
        selected = PerformanceOptions(threads, budget, dictionary, self.compression_level,
                                      self.solid, self.precomp_intense, self.srep_accelerator)
        selected.validate_resources(resources)
        return selected

    def seven_zip_args(self) -> list[str]:
        self.validate()
        if self.compression_level == 0:
            return ["-t7z", "-mx=0", *([f"-mmt={self.cpu_threads}"] if self.cpu_threads else [])]
        args = [
            "-t7z",
            f"-mx={self.compression_level}",
            "-m0=LZMA2",
            f"-ms={'on' if self.solid else 'off'}",
        ]
        if self.cpu_threads:
            args.append(f"-mmt={self.cpu_threads}")
        dictionary = self.effective_dictionary_mb()
        if dictionary:
            args.append(f"-md={dictionary}m")
        return args

    def precomp_args(self) -> list[str]:
        return ["-cn", *( ["-intense"] if self.precomp_intense else [] )]

    def srep_args(self) -> list[str]:
        args = ["-m3f", f"-a{self.srep_accelerator}"]
        if self.memory_budget_mb:
            args.append(f"-mem{self.memory_budget_mb}mb")
        return args

    def srep_restore_args(self) -> list[str]:
        args = ["-d"]
        if self.memory_budget_mb:
            args.append(f"-mem{self.memory_budget_mb}mb")
        return args

    def effective_dictionary_mb(self) -> int:
        if self.compression_level == 0:
            return 0
        if self.dictionary_mb:
            return self.dictionary_mb
        if not self.memory_budget_mb:
            return 0
        threads = self.cpu_threads or os.cpu_count() or 1
        fitting = [value for value in DICTIONARY_SIZES_MB if value <= 256
                   and estimate_lzma2_memory_mb(value, threads, self.compression_level) <= self.memory_budget_mb]
        return max(fitting, default=4)

    def estimated_seven_zip_memory_mb(self) -> int:
        dictionary = self.effective_dictionary_mb()
        return estimate_lzma2_memory_mb(dictionary, self.cpu_threads or os.cpu_count() or 1, self.compression_level)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def effective_summary(self) -> dict[str, str]:
        result = {
            "CPU threads": str(self.cpu_threads or "7-Zip automatic"),
            "Memory policy": f"{self.memory_budget_mb} MiB" if self.memory_budget_mb else "automatic",
            "Memory policy scope": "Planning estimate and SREP option; NOT a whole-process or system hard cap",
            "CPU parameter scope": "Requested 7-Zip threads, not a CPU affinity or all-stage thread limit",
            "7-Zip dictionary": f"{self.effective_dictionary_mb()} MiB" if self.effective_dictionary_mb() else "automatic",
            "7-Zip estimated memory": (
                f"about {self.estimated_seven_zip_memory_mb()} MiB"
                if self.estimated_seven_zip_memory_mb()
                else "tool-managed; no hard cap"
            ),
            "7-Zip parameters": " ".join(self.seven_zip_args()),
            "7-Zip decoder dictionary": f"{self.effective_dictionary_mb()} MiB plus decoder overhead" if self.effective_dictionary_mb() else "tool-managed",
            "Precomp parameters": " ".join(self.precomp_args()),
            "SREP parameters": " ".join(self.srep_args()),
        }
        if self.compression_level == 0:
            result.update({"7-Zip dictionary": "not used (outer Copy)",
                           "7-Zip estimated memory": "no LZMA2 encoder; backend/IO buffers still required",
                           "7-Zip decoder dictionary": "no LZMA2 dictionary; Precomp/SREP still required"})
        return result


def make_preset(name: str, resources: ResourceSnapshot | None = None) -> PerformanceOptions:
    """Choose conservative starting points, not a claim of measured optimality."""
    name = name.strip().lower().replace("-", "_")
    if name in {"custom", "manual"}:
        return PerformanceOptions()
    if name in {"extreme", "maximum", "storage"}:
        name = "extreme_storage"
    if name == "fast_pack":
        name = "fast"
    if name not in {"auto", "balanced", "fast", "fast_restore", "compatible", "extreme_storage", "store_outer", "photo_lossless"}:
        raise ImageArchiverError(f"Unknown performance preset: {name}")
    resources = _checked_resources(resources or resource_snapshot())
    available = min(resources.total_memory_mb, resources.available_memory_mb)
    if available < 384:
        raise ImageArchiverError("Available RAM is below 384 MiB; release memory before choosing a preset")
    limit = resource_limits(resources)["max_memory_budget_mb"]
    budget = min(limit, max(256, available * (3 if name == "extreme_storage" else 2) // 4))
    threads = min(8, max(1, resources.logical_cores - 1))
    if name == "store_outer":
        return PerformanceOptions(threads, budget, 0, 0, True, False, 2)
    if name == "photo_lossless":
        photo_budget = min(budget, 2048)
        photo_threads = min(threads, 4)
        while photo_threads > 1 and estimate_lzma2_memory_mb(4, photo_threads, 1) > photo_budget:
            photo_threads -= 1
        photo_fit = [value for value in DICTIONARY_SIZES_MB
                     if value <= 16 and estimate_lzma2_memory_mb(value, photo_threads, 1) <= photo_budget]
        if not photo_fit:
            raise ImageArchiverError("No safe preset fits available RAM; release memory before retrying")
        return PerformanceOptions(photo_threads, photo_budget, max(photo_fit), 1, True, False, 8)
    if name == "compatible":
        return PerformanceOptions(1, 256, 8, 7, True, False, 2)
    level = 7
    cap = 128
    if name in {"fast", "fast_restore"}:
        budget = min(budget, 2048)
        threads = min(threads, 4)
        cap = 16
        level = 3 if name == "fast" else 5
    if name == "extreme_storage":
        threads = min(2, resources.logical_cores)
        cap = DICTIONARY_SIZES_MB[-1]
        level = 9
    while threads > 1 and estimate_lzma2_memory_mb(4, threads, level) > budget:
        threads -= 1
    fitting = [value for value in DICTIONARY_SIZES_MB
               if value <= cap and estimate_lzma2_memory_mb(value, threads, level) <= budget]
    if not fitting:
        raise ImageArchiverError("No safe preset fits available RAM; release memory before retrying")
    dictionary = max(fitting)
    return PerformanceOptions(threads, budget, dictionary, level, True, name == "extreme_storage", 2)


def preset_summary(name: str, resources: ResourceSnapshot | None = None) -> dict[str, str]:
    resources = resources or resource_snapshot()
    options = make_preset(name, resources)
    return {
        "Preset": name,
        "Resource snapshot": f"{resources.logical_cores} logical CPUs, {resources.available_memory_mb}/{resources.total_memory_mb} MiB available/total",
        "Policy": "Conservative starting point; benchmark representative data. Budget is not an OS memory cap.",
        **options.effective_summary(),
    }


def parse_size(value: str) -> int:
    if not isinstance(value, str) or len(value) > 128:
        raise ImageArchiverError("Invalid or excessively long volume size")
    text = value.strip().lower().replace(" ", "")
    if text in {"", "0", "none", "off", "关闭", "不分卷"}:
        return 0
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([kmgt]?i?b?)?", text)
    if not match:
        raise ImageArchiverError(f"Invalid size: {value}")
    try:
        amount = Decimal(match.group(1))
    except InvalidOperation as exc:
        raise ImageArchiverError(f"Invalid size: {value}") from exc
    suffix = match.group(2) or "b"
    suffix = suffix.removesuffix("b").removesuffix("i")
    powers = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4}
    exact = amount * (1024 ** powers[suffix])
    if not exact.is_finite() or exact > MAX_VOLUME_SIZE_BYTES:
        raise ImageArchiverError("Volume size exceeds the supported 16 TiB limit")
    result = int(exact)
    if amount > 0 and result < 1024 * 1024:
        raise ImageArchiverError("Volume size must be at least 1 MiB")
    return result
