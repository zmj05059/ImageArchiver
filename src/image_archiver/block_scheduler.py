"""Bounded block concurrency; capacity estimates are never OS reservations.

Workers own backend processes and private journals. Publication and file assembly
remain in the caller's thread. A failing worker cancels all siblings before the
pool exits, even when an earlier, slower block is being awaited.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import shutil

from .errors import ImageArchiverError
from .operation import OperationContext, OperationCancelled
from .performance import PerformanceOptions, resource_snapshot, resource_limits
from .resource_mode import ResourceModeController, extreme_memory_reserve_mb, validate_resource_mode
from .storage import MIB, RESERVE, existing_parent, scratch_budget, volume_key


def worker_policy(requested: int, performance: PerformanceOptions, *, decoder_mb=0,
                  decoding=False, resources=None, resource_mode="balanced", controller=None):
    """Divide CPU/SREP allowances while retaining the archive's decoder needs.

    The legacy decode memory option governs SREP, not the 7-Zip dictionary.
    Decoder/SREP stages within one worker do not run simultaneously: admission
    uses their maximum, summed across all workers, against safe HOST resources.
    Encoding retains its stricter selected encoder/global policy validation.
    """
    if type(requested) is not int or not 0 <= requested <= 8:
        raise ImageArchiverError("Block workers must be 0 (conservative automatic) or 1..8")
    validate_resource_mode(resource_mode)
    resources = resources or resource_snapshot()
    safe = resource_limits(resources)["max_memory_budget_mb"]
    if resource_mode == "extreme":
        safe = min(safe, max(0, min(resources.total_memory_mb, resources.available_memory_mb)
                             - extreme_memory_reserve_mb(resources)))
        controller = controller or ResourceModeController(resource_mode, requested)
    budget = min(performance.memory_budget_mb or safe, safe)
    # Decode APIs carry a one-thread ENCODER validation sentinel. The recorded
    # archive controls decoding; this sentinel must not disable block parallelism.
    threads = (max(1, resources.logical_cores - 1) if decoding else
               min(performance.cpu_threads or max(1, resources.logical_cores - 1), resources.logical_cores))
    maximum = min(2 if requested == 0 else requested, threads, 8)
    if resource_mode == "extreme":
        threads = min(threads, max(1, resources.logical_cores - 1))
        maximum = min(controller.worker_limit(resources), threads)
    for workers in range(maximum, 0, -1):
        per_memory = budget // workers
        # Keeping each extreme worker at one 7-Zip thread makes lowering worker
        # admission an actual CPU reduction instead of reallocating more threads.
        candidate = replace(performance, cpu_threads=(1 if resource_mode == "extreme" else max(1, threads // workers)),
                            memory_budget_mb=per_memory)
        needed = max(256, decoder_mb + 256) if decoding else max(256, candidate.estimated_seven_zip_memory_mb())
        host_peak = max(per_memory, needed)
        fits = per_memory >= 256 and host_peak * workers <= safe
        if fits and (decoding or per_memory >= needed):
            policy = {"requested_block_workers": requested, "effective_block_workers": workers,
                "global_memory_budget_mb": budget, "per_worker_memory_mb": per_memory,
                "global_cpu_threads": threads, "per_worker_cpu_threads": candidate.cpu_threads,
                "resource_policy_is_hard_limit": False,
                "requested_memory_budget_mb": performance.memory_budget_mb,
                "aggregate_srep_budget_mb": per_memory * workers,
                "per_worker_srep_budget_mb": per_memory,
                "per_worker_host_admission_mb": host_peak,
                "aggregate_host_admission_mb": host_peak * workers,
                "safe_host_memory_mb": safe,
                "memory_policy_scope": ("Aggregate SREP allowance; the recorded decoder dictionary is separately admitted against safe host RAM, not limited by this option"
                                        if decoding else "Encoding planning budget and aggregate SREP allowance; not an OS-enforced RAM limit")}
            if decoding:
                policy.update(decoder_dictionary_mb=decoder_mb,
                              decoder_safety_allowance_mb=256,
                               per_worker_decoder_requirement_mb=needed)
            if resource_mode == "extreme":
                controller.admitted(workers)
                policy.update(controller.policy(resources))
                policy["cpu_policy_scope"] = "One requested 7-Zip thread per block; block admission is not an OS CPU cap and does not change compression preset or dictionary"
            return workers, candidate, policy
    raise ImageArchiverError("No block worker fits the available global memory policy and decoder/encoder requirement")


def reserve_batch(items, roots: list[Path], output: Path, remaining_output: int, *, limit: int):
    """Choose up to limit items, counting aliases on one volume only once.

    Budget remains held for the whole batch, including completed but unconsumed
    TARs. Other applications can still consume space; backends retain their live
    free-space protection. No combined-space claim permits splitting one file.
    """
    reserved = {}
    selected = []
    output_key = volume_key(output.parent)
    if shutil.disk_usage(existing_parent(output.parent)).free < remaining_output + RESERVE:
        raise ImageArchiverError("Destination no longer has safe headroom; completed blocks/checkpoint preserved")
    for item in items[:limit]:
        needed = scratch_budget(max(MIB, item["raw_bytes"]))
        chosen = None
        for root in roots:
            try:
                key = volume_key(root)
                available = shutil.disk_usage(existing_parent(root)).free
                total = needed + reserved.get(key, 0) + (remaining_output if key == output_key else 0)
                if available >= total:
                    chosen = root
                    reserved[key] = reserved.get(key, 0) + needed
                    break
            except OSError:
                continue
        if chosen is None:
            if selected:
                break  # Run the smaller safe batch rather than oversubscribing.
            raise ImageArchiverError("No cache volume has safe aggregate headroom; add/free cache capacity and resume")
        selected.append((item, chosen))
    return selected


class _WorkerContext(OperationContext):
    def __init__(self, parent, stopped):
        super().__init__(callback=parent.callback, echo=parent.echo,
                         resource_mode=getattr(parent, "resource_mode", "balanced"))
        self.parent, self.stopped = parent, stopped

    def check_cancelled(self):
        self.parent.check_cancelled()
        if self.stopped.is_set():
            raise OperationCancelled("Another block failed; sibling backend stopped and committed blocks preserved")


@contextmanager
def ordered_batch(items, execute, context):
    """Yield an ordered iterator; consumer errors also stop/join all workers."""
    stopped = threading.Event()
    child = _WorkerContext(context, stopped)
    first_error = []
    guard = threading.Lock()

    def invoke(item):
        try:
            child.check_cancelled()
            return execute(item, child)
        except BaseException as exc:
            with guard:
                if not first_error:
                    first_error.append(exc)
            stopped.set()
            raise

    pool = ThreadPoolExecutor(max_workers=max(1, len(items)), thread_name_prefix="iar-block")
    futures = []

    def results():
        for item, future in zip(items, futures):
            try:
                value = future.result()
            except BaseException:
                if first_error:
                    raise first_error[0]
                raise
            context.check_cancelled()
            if first_error:
                raise first_error[0]
            yield item, value

    try:
        # A later submit can fail after an earlier backend has already started
        # (for example, failure to create another OS thread). It must take the
        # same stop-and-join path as worker failures, even before the first yield.
        for item in items:
            futures.append(pool.submit(invoke, item))
        yield results()
    finally:
        stopped.set()
        for future in futures:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
