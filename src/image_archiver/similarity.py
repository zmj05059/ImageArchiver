"""Optional, advisory image ordering. Source bytes and entry records are untouched.

The isolated decoder reads first-frame thumbnails only. dHash prefix sorting is
a locality heuristic, not nearest-neighbour search or an assertion that images
are duplicates. SHA-256 and the archive manifest remain the integrity authority.
"""
from __future__ import annotations

import json
import os
import queue
import stat
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .operation import OperationContext, ensure_context


ALGORITHM = "thumbnail-dhash64-aspect-v1"
MAX_FILE_BYTES = 64 * 1024**2
MAX_PIXELS = 16_000_000
PER_FILE_TIMEOUT_SECONDS = 15.0
TOTAL_BUDGET_SECONDS = 300.0
MAX_WORKER_FAILURES = 3
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
SUPPORTED_FORMATS = ("JPEG", "PNG", "WEBP", "BMP", "GIF", "TIFF")


def _field(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, dict) or hasattr(entry, "keys"):
        return entry[key] if key in entry.keys() else default
    return getattr(entry, key, default)


def _name_key(entry: Any) -> tuple[str, str]:
    path = str(_field(entry, "path", ""))
    return path.casefold(), path


def _candidate(root: Path, entry: Any) -> Path | None:
    raw = str(_field(entry, "path", ""))
    name = PurePosixPath(raw)
    if not raw or "\\" in raw or ":" in raw or name.is_absolute() or ".." in name.parts:
        return None
    if name.suffix.lower() not in SUPPORTED_SUFFIXES:
        return None
    try:
        path = root.joinpath(*name.parts)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES
                or getattr(info, "st_file_attributes", 0) & 0x400):
            return None
        if not path.resolve(strict=True).is_relative_to(root):
            return None
        if _field(entry, "size", info.st_size) != info.st_size:
            return None
        return path
    except (OSError, ValueError):
        return None


def _thumbnail_key(path: Path) -> tuple[int, int, int] | None:
    """Run in worker only. Limits decoded pixels, not an OS hard memory cap."""
    from PIL import Image, ImageOps

    info = path.stat()
    if info.st_size > MAX_FILE_BYTES or not stat.S_ISREG(info.st_mode):
        return None
    # Pillow's built-in bomb checks remain enabled; stricter application limits
    # are checked before loading pixels. Do not globally relax Pillow safeguards.
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path, formats=SUPPORTED_FORMATS) as opened:
            width, height = opened.size
            if width < 1 or height < 1 or width * height > MAX_PIXELS:
                return None
            opened.seek(0)
            opened.draft("RGB", (64, 64))
            opened.thumbnail((64, 64), Image.Resampling.BILINEAR)
            with ImageOps.exif_transpose(opened) as oriented:
                width, height = oriented.size
                aspect = min(32, max(0, round(width * 8 / max(1, height))))
                with oriented.convert("L") as grey:
                    with grey.resize((9, 8), Image.Resampling.BILINEAR) as tiny:
                        pixels = list(tiny.getdata())
                    value = 0
                    for row in range(8):
                        for column in range(8):
                            value = (value << 1) | int(pixels[row * 9 + column] > pixels[row * 9 + column + 1])
                    mean = sum(pixels) // (len(pixels) * 16)
    after = path.stat()
    if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        return None
    return aspect, value, mean


def _watch_parent() -> None:
    """Ensure a decoder does not outlive a crashed Windows archive process."""
    if os.name != "nt":
        return
    try:
        parent = int(os.environ.get("IMAGE_ARCHIVER_SIMILARITY_PARENT", "0"))
        if parent <= 0:
            return
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, parent)
        if not handle:
            return

        def wait() -> None:
            result = kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
            kernel.CloseHandle(handle)
            if result == 0:
                os._exit(0)

        threading.Thread(target=wait, name="similarity-parent-watch", daemon=True).start()
    except (OSError, ValueError):
        return


def worker_main() -> int:
    """Private bounded line protocol used by the frozen CLI and module entry."""
    _watch_parent()
    if sys.stdin is None or sys.stdout is None:
        return 2
    while True:
        request = sys.stdin.readline(131073)
        if not request:
            return 0
        if len(request) > 131072 or not request.endswith("\n"):
            return 2
        try:
            payload = json.loads(request)
            raw = payload.get("path")
            if not isinstance(raw, str) or not raw or len(raw) > 32767 or "\0" in raw:
                raise ValueError("invalid request")
            result = _thumbnail_key(Path(raw))
            response = {"key": result}
        except Exception:
            # Codec errors are advisory skips, never a dropped source file.
            response = {"key": None}
        sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def _worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        # The GUI has a different entry point; always dispatch through the CLI.
        cli = Path(sys.executable).parent / "ImageArchiver.exe"
        if not cli.is_file():
            raise OSError("Bundled ImageArchiver.exe is unavailable for similarity worker")
        return [str(cli), "--similarity-worker"]
    return [sys.executable, "-m", "image_archiver.similarity"]


class _Worker:
    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.reader: threading.Thread | None = None
        self.responses: queue.Queue[str | None] = queue.Queue(maxsize=1)

    def _start(self) -> None:
        environment = os.environ.copy()
        environment["IMAGE_ARCHIVER_SIMILARITY_PARENT"] = str(os.getpid())
        environment["PYTHONUTF8"] = "1"
        if not getattr(sys, "frozen", False):
            environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        self.responses = queue.Queue(maxsize=1)
        self.process = subprocess.Popen(
            _worker_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="strict",
            bufsize=1, env=environment,
            creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if os.name == "nt" else 0,
        )
        output = self.process.stdout
        responses = self.responses

        def read() -> None:
            try:
                while output is not None:
                    line = output.readline(4097)
                    if not line or len(line) > 4096 or not line.endswith("\n"):
                        responses.put_nowait(None)
                        return
                    responses.put_nowait(line)
            except (OSError, ValueError, queue.Full):
                try:
                    responses.put_nowait(None)
                except queue.Full:
                    pass

        self.reader = threading.Thread(target=read, name="similarity-reader", daemon=True)
        self.reader.start()

    def hash(self, path: Path, context: OperationContext, timeout: float) -> tuple[int, int, int] | None:
        if self.process is None:
            self._start()
        assert self.process is not None and self.process.stdin is not None
        deadline = time.monotonic() + timeout
        request = json.dumps({"path": str(path)}, ensure_ascii=True) + "\n"
        if len(request) > 131072:
            return None
        # A stalled child must not block the caller inside a full stdin pipe.
        stream = self.process.stdin
        write_error = []
        def write_request():
            try:
                stream.write(request)
                stream.flush()
            except (OSError, ValueError) as exc:
                write_error.append(exc)
        threading.Thread(target=write_request, name="similarity-request", daemon=True).start()
        while True:
            context.check_cancelled()
            if write_error:
                raise OSError("Similarity worker request failed") from write_error[0]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Similarity thumbnail time budget exceeded")
            try:
                line = self.responses.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                raise OSError("Similarity worker stopped unexpectedly")
            result = json.loads(line).get("key")
            if result is None:
                return None
            if (not isinstance(result, list) or len(result) != 3
                    or any(type(value) is not int for value in result)
                    or not (0 <= result[0] <= 32 and 0 <= result[1] < 2**64 and 0 <= result[2] <= 15)):
                raise ValueError("Invalid similarity response")
            return tuple(result)

    def close(self) -> None:
        process, self.process = self.process, None
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            if self.reader is not None:
                self.reader.join(timeout=1)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self.reader = None


def order_entries(root: Path, entries: Iterable[Any], *, context: OperationContext | None = None) -> list[Any]:
    """Return all original row objects in advisory order, with stable fallback.

    The caller enables this explicitly and persists the resulting order before
    making chunks. Resume must reuse that persisted order, not decode again.
    """
    context = ensure_context(context, echo=False)
    context.check_cancelled()
    root = Path(root).resolve(strict=True)
    original = list(entries)
    ordered = sorted(original, key=_name_key)
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    worker = _Worker()
    keys: dict[int, tuple[int, int, int]] = {}
    failures = 0
    timed_out = 0
    files = 0
    context.emit("stage", "Similarity ordering started (advisory, source files unchanged)", stage="similarity")
    try:
        for index, entry in enumerate(ordered):
            context.check_cancelled()
            if _field(entry, "kind") != "file":
                continue
            files += 1
            remaining = deadline - time.monotonic()
            if failures >= MAX_WORKER_FAILURES or remaining <= 0:
                continue
            candidate = _candidate(root, entry)
            if candidate is None:
                continue
            try:
                key = worker.hash(candidate, context, min(PER_FILE_TIMEOUT_SECONDS, remaining))
                if key is not None:
                    keys[id(entry)] = key
            except (OSError, ValueError, TimeoutError):
                failures += 1
                if time.monotonic() >= deadline or isinstance(sys.exception(), TimeoutError):
                    timed_out += 1
                worker.close()
            if index % 100 == 0:
                context.emit("progress", "Reading optional similarity thumbnails", stage="similarity",
                             completed=index + 1, total=len(ordered), hashed=len(keys))
    finally:
        worker.close()

    def sort_key(entry: Any) -> tuple[Any, ...]:
        if _field(entry, "kind") != "file":
            return (0, *_name_key(entry))
        key = keys.get(id(entry))
        if key is not None:
            return (1, *key, *_name_key(entry))
        return (2, *_name_key(entry))

    context.check_cancelled()
    result = sorted(ordered, key=sort_key)
    context.emit("log", "Similarity ordering completed; unsupported/large/slow images retained with name ordering",
                 stage="similarity", algorithm=ALGORITHM, hashed=len(keys), skipped=files - len(keys),
                 worker_failures=failures, timed_out=timed_out, total_budget_seconds=TOTAL_BUDGET_SECONDS)
    return result


if __name__ == "__main__":
    raise SystemExit(worker_main())
