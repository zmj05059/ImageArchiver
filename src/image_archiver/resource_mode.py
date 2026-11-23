"""Resource-only, batch-boundary adaptation; never change archive parameters.

The limits here are planning allowances, not OS reservations or RSS caps. No
running block is interrupted to reduce load. Throughput comparisons are cautious
online heuristics over different blocks, not controlled benchmark evidence.
"""
from __future__ import annotations

import math

from .errors import ImageArchiverError


def validate_resource_mode(value: str) -> str:
    if value not in ("balanced", "extreme"):
        raise ImageArchiverError("Resource mode must be balanced or extreme")
    return value


def extreme_memory_reserve_mb(resources) -> int:
    """Retain interactive headroom without making small hosts use a 4 GiB floor."""
    total = resources.total_memory_mb
    return max(4096, math.ceil(total * 0.15)) if total >= 8192 else max(256, total // 4)


class ResourceModeController:
    """One coordinator owns this state and updates it only between whole batches."""

    def __init__(self, mode: str, requested_workers: int, *, context=None):
        self.mode = validate_resource_mode(mode)
        self.requested_workers = requested_workers
        self.context = context
        self.target = None
        self.ceiling = 1
        self.reason = "initial resource admission"
        self.probe_enabled = self.mode == "extreme"
        self._samples = []
        self._baseline = None
        self._last_admitted = None
        self._gui_available = False
        self._reference_block_bytes = None

    def worker_limit(self, resources) -> int:
        self.ceiling = min(6, max(1, resources.logical_cores - 1), self.requested_workers or 6)
        if self.target is None:
            self.target = min(4, self.ceiling)
        self.target = min(self.target, self.ceiling)
        if resources.memory_source == "conservative fallback":
            self.target = 1
            self.probe_enabled = False
            self.reason = "native resource counters unavailable; conservative single block"
        feedback = {}
        reader = getattr(self.context, "resource_feedback_snapshot", None)
        if reader is not None:
            try:
                feedback = reader() or {}
            except Exception:
                # Optional UI telemetry must not compromise data operations.
                feedback = {}
        self._gui_available = bool(feedback.get("gui_feedback_available", False))
        lag = feedback.get("gui_lag_ms", 0)
        pressure = None
        if self._gui_available and isinstance(lag, (int, float)) and lag > 250:
            pressure = "recent GUI delay exceeded 250 ms; reduce next batch"
        reserve = extreme_memory_reserve_mb(resources)
        if resources.available_memory_mb < reserve + 1024:
            pressure = "available RAM is close to system reserve; reduce next batch"
        if pressure:
            self.target = max(1, self.target - 1)
            self.probe_enabled = False
            self._samples.clear()
            self._baseline = None
            self.reason = pressure
        return self.target

    def admitted(self, workers: int) -> None:
        self._last_admitted = workers
        if workers < self.target:
            self.target = workers
            self.probe_enabled = False
            self._samples.clear()
            self._baseline = None
            self.reason = "CPU, RAM or encoder/decoder admission reduced the next batch"

    def finish_batch(self, raw_bytes: int, elapsed_seconds: float, actual_workers: int,
                     *, full_batch: bool, block_sizes=(), nominal_block_bytes: int = 0) -> dict:
        """Probe one step after two substantial full batches; stop on no benefit.

        Publication/assembly and cleanup belong in elapsed_seconds. Small or tail
        batches, disk-reduced batches, and subsecond simulations cannot justify a
        higher admission limit. Every block must be at least 95% of the job's
        largest block, and mean block size must stay within 10% of the baseline.
        This excludes a short final block even when it fills a worker slot.
        Different content still makes this a heuristic, not proof of optimality.
        The next batch repeats current RAM checks.
        """
        throughput = raw_bytes / elapsed_seconds if elapsed_seconds > 0 else 0.0
        sizes = tuple(block_sizes)
        mean_bytes = raw_bytes / actual_workers if actual_workers > 0 else 0.0
        comparable = (actual_workers > 0 and len(sizes) == actual_workers
                      and sum(sizes) == raw_bytes and nominal_block_bytes > 0
                      and min(sizes, default=0) >= nominal_block_bytes * 0.95
                      and max(sizes, default=0) <= nominal_block_bytes
                      and (self._reference_block_bytes is None
                           or 0.9 * self._reference_block_bytes <= mean_bytes <= 1.1 * self._reference_block_bytes))
        eligible = (self.probe_enabled and full_batch and actual_workers == self.target
                    and actual_workers == self._last_admitted and elapsed_seconds >= 1.0
                    and raw_bytes >= actual_workers * 16 * 1024**2 and comparable)
        if eligible:
            if self._reference_block_bytes is None:
                self._reference_block_bytes = mean_bytes
            self._samples.append((raw_bytes, elapsed_seconds))
            if len(self._samples) >= 2:
                rate = sum(item[0] for item in self._samples) / sum(item[1] for item in self._samples)
                self._samples.clear()
                if self._baseline is not None and rate <= self._baseline[1] * 1.03:
                    self.target = self._baseline[0]
                    self.probe_enabled = False
                    self.reason = "probe did not improve measured batch throughput by 3%; stop increasing"
                elif self.target < self.ceiling:
                    self._baseline = (self.target, rate)
                    self.target += 1
                    self.reason = "two full batches completed; probe one additional block next batch"
                else:
                    self.probe_enabled = False
                    self.reason = "resource worker ceiling reached"
        else:
            self._samples.clear()  # Do not join measurements across a noncomparable batch.
        return {"batch_bytes_per_second": throughput, "batch_probe_sample_eligible": eligible,
                "batch_block_sizes_comparable": comparable, "batch_mean_block_bytes": mean_bytes,
                "resource_target_workers": self.target, "resource_probe_enabled": self.probe_enabled,
                "resource_adjustment_reason": self.reason,
                "gui_feedback_available": self._gui_available}

    def policy(self, resources) -> dict:
        return {"resource_mode": self.mode, "resource_worker_ceiling": self.ceiling,
                "resource_target_workers": self.target,
                "resource_adjustment_reason": self.reason,
                "resource_probe_enabled": self.probe_enabled,
                "reserve_memory_mb": extreme_memory_reserve_mb(resources),
                "available_memory_mb": resources.available_memory_mb,
                "gui_feedback_available": self._gui_available}
