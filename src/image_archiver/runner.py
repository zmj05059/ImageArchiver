from __future__ import annotations

import os
import signal
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from .errors import ResourceLimitError, StageError
from .manifest import Manifest
from .operation import OperationCancelled, OperationContext, ensure_context
from .util import sanitize_command, sha256_file, tail_text


@dataclass(frozen=True)
class StageResult:
    name: str
    elapsed_ms: int
    output_size: int | None
    output_sha256: str | None


class ProcessRunner:
    def __init__(
        self,
        manifest: Manifest,
        job_dir: Path,
        *,
        echo: bool = True,
        context: OperationContext | None = None,
    ):
        self.manifest = manifest
        self.job_dir = job_dir
        self.log_dir = job_dir / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.context = ensure_context(context, echo=echo)
        self.echo = self.context.echo

    def run(
        self,
        *,
        name: str,
        ordinal: int,
        executable: Path,
        args: list[str],
        cwd: Path,
        input_path: Path | None = None,
        output_path: Path | None = None,
        display_args: list[str] | None = None,
        space_watch_path: Path | None = None,
        minimum_free_bytes: int = 512 * 1024 * 1024,
        acceptable_exit_codes: Collection[int] = (0,),
        maximum_output_bytes: int | None = None,
    ) -> StageResult:
        input_size = input_path.stat().st_size if input_path and input_path.exists() else None
        self.context.check_cancelled()
        input_sha = sha256_file(input_path, cancel_check=self.context.check_cancelled) if input_path and input_path.exists() else None
        command = [executable.name] + sanitize_command(display_args if display_args is not None else args)
        started = self.manifest.stage_start(
            name=name,
            ordinal=ordinal,
            command=command,
            input_name=input_path.name if input_path else None,
            input_size=input_size,
            input_sha256=input_sha,
            output_name=output_path.name if output_path else None,
        )
        stdout_path = self.log_dir / f"{ordinal:02d}-{name}.stdout.log"
        stderr_path = self.log_dir / f"{ordinal:02d}-{name}.stderr.log"
        if self.echo:
            print(f"[{ordinal:02d}] {name} ...", flush=True)
        self.context.emit("stage_started", f"{name} started", stage=name, ordinal=ordinal, command=command)
        creationflags = _creation_flags(show_console=self.echo, resource_mode=self.context.resource_mode)
        process: subprocess.Popen[bytes] | None = None
        log_offsets = {stdout_path: 0, stderr_path: 0}
        try:
            with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
                process = subprocess.Popen(
                    [str(executable), *args],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    shell=False,
                    creationflags=creationflags,
                )
                while process.poll() is None:
                    self.context.check_cancelled()
                    if maximum_output_bytes is not None and output_path is not None and output_path.exists() and output_path.stat().st_size > maximum_output_bytes:
                        raise ResourceLimitError(f"{name}: output expansion exceeded the block policy ({maximum_output_bytes} bytes)")
                    _emit_log_updates(self.context, log_offsets)
                    if space_watch_path is not None:
                        free = shutil.disk_usage(space_watch_path).free
                        if free < minimum_free_bytes:
                            raise ResourceLimitError(
                                f"{name} stopped before the work volume ran out of space "
                                f"({free} bytes free; reserve is {minimum_free_bytes})"
                            )
                    self.context.emit(
                        "stage_progress",
                        f"{name} running",
                        stage=name,
                        ordinal=ordinal,
                        elapsed_ms=(time.time_ns() - started) // 1_000_000,
                    )
                    time.sleep(0.5)
                _emit_log_updates(self.context, log_offsets)
                exit_code = process.returncode
            if exit_code not in acceptable_exit_codes:
                detail = _failure_detail(stdout_path, stderr_path)
                raise StageError(f"{name} exited with code {exit_code}. {detail}")
            if output_path is not None:
                if not output_path.is_file() or output_path.stat().st_size == 0:
                    raise StageError(f"{name} did not create a non-empty output: {output_path}")
                output_size = output_path.stat().st_size
                if maximum_output_bytes is not None and output_size > maximum_output_bytes:
                    raise ResourceLimitError(f"{name}: output expansion exceeded the block policy ({maximum_output_bytes} bytes)")
                output_sha = sha256_file(output_path, cancel_check=self.context.check_cancelled)
            else:
                output_size = None
                output_sha = None
            self.manifest.stage_finish(
                name,
                started_ns=started,
                status="completed",
                output_size=output_size,
                output_sha256=output_sha,
                exit_code=exit_code,
            )
            result = StageResult(name, (time.time_ns() - started) // 1_000_000, output_size, output_sha)
            if self.echo:
                print(f"[{ordinal:02d}] {name} completed in {result.elapsed_ms / 1000:.2f}s", flush=True)
            self.context.emit(
                "stage_completed",
                f"{name} completed in {result.elapsed_ms / 1000:.2f}s",
                stage=name,
                ordinal=ordinal,
                elapsed_ms=result.elapsed_ms,
                output_size=output_size,
                output_sha256=output_sha,
                exit_code=exit_code,
            )
            return result
        except OperationCancelled as exc:
            if process is not None and process.poll() is None:
                _stop_process(process)
            self.manifest.stage_finish(name, started_ns=started, status="interrupted", error=str(exc))
            self.context.emit("stage_cancelled", str(exc), stage=name, ordinal=ordinal)
            raise
        except KeyboardInterrupt as exc:
            if process is not None and process.poll() is None:
                _stop_process(process)
            self.manifest.stage_finish(name, started_ns=started, status="interrupted", error="Interrupted by user")
            self.context.emit("stage_cancelled", "Interrupted by user", stage=name, ordinal=ordinal)
            raise StageError(f"{name} was interrupted; the job can be resumed") from exc
        except Exception as exc:
            # Any observer/filesystem failure must stop the backend before state is marked failed.
            if process is not None and process.poll() is None:
                _stop_process(process, grace_seconds=0 if isinstance(exc, ResourceLimitError) else 8)
            exit_code = process.returncode if process is not None else None
            self.manifest.stage_finish(
                name,
                started_ns=started,
                status="failed",
                exit_code=exit_code,
                error=str(exc),
            )
            if isinstance(exc, StageError):
                self.context.emit("stage_failed", str(exc), stage=name, ordinal=ordinal)
                raise
            self.context.emit("stage_failed", str(exc), stage=name, ordinal=ordinal)
            raise StageError(f"{name} failed: {exc}") from exc


def _failure_detail(stdout_path: Path, stderr_path: Path) -> str:
    text = (tail_text(stderr_path, 4000) + "\n" + tail_text(stdout_path, 4000)).strip()
    if not text:
        return "See the job logs for details."
    compact = " ".join(text.split())
    return compact[-1500:]


def _emit_log_updates(context: OperationContext, offsets: dict[Path, int]) -> None:
    if context.callback is None:
        return
    for path in offsets:
        try:
            size = path.stat().st_size
            if size <= offsets[path]:
                continue
            with path.open("rb") as handle:
                handle.seek(offsets[path])
                data = handle.read(min(size - offsets[path], 64 * 1024))
            offsets[path] += len(data)
            if data:
                context.emit(
                    "tool_output",
                    data.decode("utf-8", errors="replace"),
                    stream="stderr" if ".stderr." in path.name else "stdout",
                )
        except OSError:
            continue


def _stop_process(process: subprocess.Popen[bytes], *, grace_seconds: float = 8) -> None:
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.terminate()
        process.wait(timeout=grace_seconds)
    except (OSError, subprocess.TimeoutExpired):
        if os.name == "nt":
            try:
                subprocess.run(
                    [str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/taskkill.exe"), "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def _creation_flags(*, show_console: bool, resource_mode: str = "balanced") -> int:
    if os.name != "nt":
        return 0
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    if resource_mode == "extreme":
        # Lower only backend processes, never the GUI or system-wide settings.
        flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    if not show_console:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return flags


def run_capture(
    executable: Path,
    args: list[str],
    *,
    cwd: Path,
    context: OperationContext | None = None,
    timeout: int | None = None,
    space_watch_paths: Collection[Path] = (),
    minimum_free_bytes: int = 512 * 1024 * 1024,
) -> tuple[float, int, bytes, bytes]:
    """Run an unmanaged backend while remaining cancellable and pipe-safe."""
    context = ensure_context(context)
    started = time.perf_counter()
    process = subprocess.Popen(
        [str(executable), *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=_creation_flags(show_console=context.echo, resource_mode=context.resource_mode),
    )
    # Capture is diagnostic, not a data transport. Retain a bounded tail per stream.
    output: deque[bytes] = deque(maxlen=1024)
    errors: deque[bytes] = deque(maxlen=1024)

    def drain(stream, bucket: deque[bytes], stream_name: str) -> None:
        if stream is None:
            return
        while chunk := stream.read(4096):
            bucket.append(chunk)
            context.emit("tool_output", chunk.decode("utf-8", errors="replace"), stream=stream_name)

    threads = [
        threading.Thread(target=drain, args=(process.stdout, output, "stdout"), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, errors, "stderr"), daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        while process.poll() is None:
            context.check_cancelled()
            for watch in space_watch_paths:
                if shutil.disk_usage(watch).free < minimum_free_bytes:
                    raise StageError(f"Insufficient remaining work space on {watch}; backend stopped safely")
            if timeout is not None and time.perf_counter() - started > timeout:
                _stop_process(process)
                raise StageError(f"{executable.name} timed out after {timeout} seconds")
            time.sleep(0.2)
    except BaseException:
        if process.poll() is None:
            _stop_process(process)
        raise
    finally:
        for thread in threads:
            thread.join(timeout=3)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    elapsed = time.perf_counter() - started
    return elapsed, int(process.returncode), b"".join(output), b"".join(errors)
