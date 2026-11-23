from __future__ import annotations

import threading
import time
import math
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import StageError


EventCallback = Callable[[dict[str, Any]], None]


class OperationCancelled(StageError):
    """Raised when a foreground or GUI operation is cancelled safely."""


@dataclass
class OperationContext:
    callback: EventCallback | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    echo: bool = True
    resource_mode: str = "balanced"
    _ui_guard: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _ui_last_at: float | None = field(default=None, init=False, repr=False)
    _ui_pending_max: float = field(default=0.0, init=False, repr=False)
    _ui_max: float = field(default=0.0, init=False, repr=False)
    _ui_count: int = field(default=0, init=False, repr=False)
    _ui_histogram: dict[int, int] = field(default_factory=dict, init=False, repr=False)

    def record_ui_latency(self, delay_seconds: float) -> None:
        """GUI-thread heartbeat; the worker never calls Tk from another thread.

        Delay is excess over the scheduled 100 ms tick. A bounded 5 ms histogram
        supports a conservative P95 estimate without retaining an unbounded log.
        """
        if not isinstance(delay_seconds, (int, float)) or not math.isfinite(delay_seconds):
            return
        delay_ms = max(0.0, float(delay_seconds) * 1000)
        bucket = min(1001, math.ceil(delay_ms / 5))
        with self._ui_guard:
            self._ui_last_at = time.monotonic()
            self._ui_pending_max = max(self._ui_pending_max, delay_ms)
            self._ui_max = max(self._ui_max, delay_ms)
            self._ui_count += 1
            self._ui_histogram[bucket] = self._ui_histogram.get(bucket, 0) + 1

    def resource_feedback_snapshot(self) -> dict[str, Any]:
        """Consume worst lag since the last batch; missing heartbeats count too."""
        with self._ui_guard:
            if self._ui_last_at is None:
                return {"gui_feedback_available": False, "gui_lag_ms": None,
                        "gui_feedback_age_seconds": None}
            age = max(0.0, time.monotonic() - self._ui_last_at)
            lag = max(self._ui_pending_max, max(0.0, age - 0.1) * 1000)
            self._ui_pending_max = 0.0
            return {"gui_feedback_available": True, "gui_lag_ms": lag,
                    "gui_feedback_age_seconds": age}

    def ui_latency_summary(self) -> dict[str, Any]:
        with self._ui_guard:
            rank = math.ceil(self._ui_count * 0.95)
            cumulative, p95 = 0, None
            for bucket, count in sorted(self._ui_histogram.items()):
                cumulative += count
                if cumulative >= rank:
                    p95 = bucket * 5 if bucket <= 1000 else None
                    break
            return {"samples": self._ui_count, "p95_upper_bound_ms": p95,
                    "maximum_ms": self._ui_max if self._ui_count else None,
                    "histogram_resolution_ms": 5, "histogram_overflow_above_ms": 5000,
                    "scope": "GUI 100 ms event-loop scheduling excess; not physical mouse or browser latency"}

    def emit(self, event: str, message: str = "", **details: Any) -> None:
        payload = {
            "event": event,
            "message": message,
            "at_ns": time.time_ns(),
            **details,
        }
        if self.callback is not None:
            try:
                self.callback(payload)
            except Exception:
                # UI/reporting callbacks must never make the archive operation fail.
                pass

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise OperationCancelled("Operation cancelled by user; resumable work was preserved")

    def cancel(self) -> None:
        self.cancel_event.set()


def ensure_context(context: OperationContext | None, *, echo: bool = True) -> OperationContext:
    return context if context is not None else OperationContext(echo=echo)
