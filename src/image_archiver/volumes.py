from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .constants import VOLUME_FORMAT, VOLUME_FORMAT_VERSION
from .errors import IntegrityError, UnsafePathError
from .operation import OperationContext, ensure_context
from .performance import MAX_VOLUME_SIZE_BYTES
from .util import atomic_write_text, format_bytes, safe_remove_tree


CHUNK_SIZE = 8 * 1024 * 1024
MAX_DESCRIPTOR_BYTES = 16 * 1024 * 1024
MAX_PARTS = 100_000
MAX_ARCHIVE_BYTES = 2**63 - 1
_HASH = re.compile(r"[0-9a-fA-F]{64}\Z")


@dataclass(frozen=True)
class VolumePart:
    name: str
    size: int
    sha256: str


def descriptor_path_for(archive: Path) -> Path:
    return Path(str(archive) + ".volumes.json")


def _safe_part_name(value: Any) -> str:
    if (
        not isinstance(value, str) or not value or len(value.encode("utf-16-le", errors="surrogatepass")) > 510
        or value in {".", ".."} or value[-1] in " ."
        or any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF or ch in '/\\:<>"|?*' for ch in value)
        or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])", value.split(".")[0].rstrip(" ."))
    ):
        raise IntegrityError(f"Unsafe volume name: {value!r}")
    return value


def _regular_file(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise IntegrityError(f"Missing or unreadable volume file: {path}") from exc
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise UnsafePathError(f"Volume inputs must be regular files, not links or reparse points: {path}")
    return info


@contextmanager
def _open_regular(path: Path) -> Iterator[Any]:
    before = _regular_file(path)
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        after = _regular_file(path)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino) or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino):
            raise UnsafePathError(f"Volume file changed while opening: {path}")
        yield handle


def _write_new(path: Path, data: bytes, created: list[Path]) -> None:
    with path.open("xb") as handle:
        created.append(path)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _hash_file(path: Path, context: OperationContext) -> str:
    digest = hashlib.sha256()
    with _open_regular(path) as handle:
        while block := handle.read(CHUNK_SIZE):
            context.check_cancelled()
            digest.update(block)
    return digest.hexdigest().upper()


@contextmanager
def _delivery_lock(archive: Path) -> Iterator[None]:
    # An OS lock is released after process death; its harmless lock file can remain.
    path = Path(str(archive) + ".volumes.lock")
    if path.exists() or path.is_symlink():
        _regular_file(path)
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UnsafePathError("Another operation is publishing this volume set") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def split_archive(
    archive: Path,
    volume_size: int,
    *,
    context: OperationContext | None = None,
    remove_monolith: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    context = ensure_context(context)
    if type(volume_size) is not int or not 0 <= volume_size <= MAX_VOLUME_SIZE_BYTES:
        raise UnsafePathError("Invalid volume size; supported range is 1 MiB to 16 TiB, or 0")
    if not volume_size:
        return {"archive": str(archive.resolve()), "volume_descriptor": None, "volumes": []}
    _regular_file(archive)
    archive = archive.resolve()
    if volume_size < 1024 * 1024:
        raise UnsafePathError("Volume size must be at least 1 MiB")
    with _delivery_lock(archive):
        return _split_locked(archive, volume_size, context, remove_monolith, overwrite)


def _split_locked(archive: Path, volume_size: int, context: OperationContext, remove_monolith: bool, overwrite: bool) -> dict[str, Any]:
    original_info = _regular_file(archive)
    total_size = original_info.st_size
    if not 0 < total_size <= MAX_ARCHIVE_BYTES or (total_size + volume_size - 1) // volume_size > MAX_PARTS:
        raise UnsafePathError("Archive is empty or exceeds volume delivery limits")
    descriptor = descriptor_path_for(archive)
    sidecar = Path(str(descriptor) + ".sha256")
    legacy_pattern = re.compile(re.escape(archive.name) + r"\.[0-9]{3,}$")
    existing_parts = any(legacy_pattern.fullmatch(path.name) for path in archive.parent.iterdir())
    if descriptor.is_file():
        reused = _reuse_matching_delivery(archive, descriptor, volume_size, context, remove_monolith)
        if reused is not None:
            return reused
    if (descriptor.exists() or existing_parts) and not overwrite:
        raise UnsafePathError("A delivery volume set already exists; choose another output or enable overwrite")
    if descriptor.exists() or descriptor.is_symlink():
        _regular_file(descriptor)
    if sidecar.exists() or sidecar.is_symlink():
        _regular_file(sidecar)

    identifier = uuid.uuid4().hex[:16]
    generation = archive.with_name(f"{archive.name}.g{identifier}")
    generation_descriptor = descriptor_path_for(generation)
    generation_sidecar = Path(str(generation_descriptor) + ".sha256")
    staged_descriptor = descriptor.with_name(f"{descriptor.name}.partial-{identifier}")
    staged_sidecar = sidecar.with_name(f"{sidecar.name}.partial-{identifier}")
    retired_sidecar = sidecar.with_name(f"{sidecar.name}.previous-{identifier}")
    backup = descriptor.with_name(f"{archive.name}.previous-{identifier}.volumes.json")
    for target in (generation_descriptor, generation_sidecar, staged_descriptor, staged_sidecar, retired_sidecar, backup, Path(str(backup) + ".sha256")):
        _safe_part_name(target.name)
    created: list[Path] = []
    parts: list[VolumePart] = []
    committed = False
    retired = False
    backup_created = False
    context.emit("stage_started", "Creating verified delivery volumes", stage="volume_split", ordinal=95)
    try:
        overall = hashlib.sha256()
        copied = 0
        with _open_regular(archive) as source:
            while copied < total_size:
                context.check_cancelled()
                index = len(parts) + 1
                final = generation.with_name(f"{generation.name}.{index:03d}")
                _safe_part_name(final.name)
                # Register immediately so cancellation during the first part is cleaned.
                digest = hashlib.sha256()
                written = 0
                part_limit = min(volume_size, total_size - copied)
                with final.open("xb") as target:
                    created.append(final)
                    while written < part_limit:
                        context.check_cancelled()
                        chunk = source.read(min(CHUNK_SIZE, part_limit - written))
                        if not chunk:
                            raise IntegrityError("Archive became shorter during splitting")
                        target.write(chunk)
                        digest.update(chunk)
                        overall.update(chunk)
                        written += len(chunk)
                        copied += len(chunk)
                        context.emit("stage_progress", f"Volume {index}: {format_bytes(written)}", stage="volume_split", ordinal=95, completed_bytes=copied, total_bytes=total_size)
                    target.flush()
                    os.fsync(target.fileno())
                parts.append(VolumePart(final.name, written, digest.hexdigest().upper()))
            if source.read(1):
                raise IntegrityError("Archive grew during splitting")
        after = _regular_file(archive)
        if (after.st_size, after.st_mtime_ns, after.st_ino) != (original_info.st_size, original_info.st_mtime_ns, original_info.st_ino):
            raise IntegrityError("Archive changed during splitting")
        total_hash = overall.hexdigest().upper()
        # Re-read both sides before retiring the original. This also catches disk errors.
        for part in parts:
            final = archive.parent / part.name
            if _regular_file(final).st_size != part.size or _hash_file(final, context) != part.sha256:
                raise IntegrityError(f"Published volume failed verification: {final}")
        if _hash_file(archive, context) != total_hash:
            raise IntegrityError("Volumes do not reconstruct the current archive")
        payload = {"format": VOLUME_FORMAT, "format_version": VOLUME_FORMAT_VERSION, "archive_name": archive.name, "archive_size": total_size, "archive_sha256": total_hash, "volume_size": volume_size, "parts": [part.__dict__ for part in parts]}
        data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        if len(data) > MAX_DESCRIPTOR_BYTES:
            raise UnsafePathError("Volume descriptor exceeds the supported size")
        digest = hashlib.sha256(data).hexdigest().upper()
        for path, content in (
            (generation_descriptor, data),
            (generation_sidecar, f"{digest}  {generation_descriptor.name}\n".encode("utf-8")),
            (staged_descriptor, data),
            (staged_sidecar, f"{digest}  {descriptor.name}\n".encode("utf-8")),
        ):
            _write_new(path, content, created)
        if descriptor.exists():
            with _open_regular(descriptor) as previous:
                previous_data = previous.read(MAX_DESCRIPTOR_BYTES + 1)
            if len(previous_data) > MAX_DESCRIPTOR_BYTES:
                raise IntegrityError("Previous descriptor exceeds the supported size")
            _write_new(backup, previous_data, created)
            _write_new(Path(str(backup) + ".sha256"), f"{hashlib.sha256(previous_data).hexdigest().upper()}  {backup.name}\n".encode("utf-8"), created)
            backup_created = True
        context.check_cancelled()
        # Removing the stale sidecar first makes every interruption readable. Per-part
        # and whole-archive hashes are always mandatory even without this optional seal.
        if sidecar.exists():
            os.replace(sidecar, retired_sidecar)
            retired = True
        os.replace(staged_descriptor, descriptor)
        committed = True
        warnings: list[str] = []
        try:
            os.replace(staged_sidecar, sidecar)
        except OSError as exc:
            warnings.append(f"Descriptor committed, optional SHA sidecar could not be published: {exc}")
        # Cancellation after the commit must not roll back a valid delivery.
        if remove_monolith:
            try:
                archive.unlink()
            except OSError as exc:
                warnings.append(f"Verified delivery ready; monolithic archive was retained: {exc}")
        context.emit("stage_completed", f"Created {len(parts)} verified volumes", stage="volume_split", ordinal=95, volumes=len(parts), warnings=warnings)
        return {"archive": str(archive) if archive.exists() else None, "volume_descriptor": str(descriptor), "generation_descriptor": str(generation_descriptor), "volumes": [str(archive.parent / part.name) for part in parts], "sha256": total_hash, "bytes": total_size, "retained_previous_descriptor": str(backup) if backup_created else None, "warnings": warnings}
    except BaseException:
        if not committed:
            if retired and not sidecar.exists():
                os.replace(retired_sidecar, sidecar)
            for path in reversed(created):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass  # Only this generation is orphaned; old delivery stays intact.
        context.emit("stage_failed", "Volume creation stopped; previous delivery and monolithic archive retained", stage="volume_split", ordinal=95)
        raise


def _reuse_matching_delivery(archive: Path, descriptor: Path, volume_size: int, context: OperationContext, remove_monolith: bool) -> dict[str, Any] | None:
    """Resume a fully published generation after a later reporting step failed."""
    try:
        _, data = load_descriptor(descriptor)
    except (IntegrityError, UnsafePathError):
        return None
    before = _regular_file(archive)
    if data["archive_size"] != before.st_size or data["volume_size"] != volume_size or _hash_file(archive, context) != data["archive_sha256"].upper():
        return None
    combined = hashlib.sha256()
    paths = [descriptor.parent / part["name"] for part in data["parts"]]
    try:
        for path, part in zip(paths, data["parts"]):
            context.check_cancelled()
            if _regular_file(path).st_size != part["size"]:
                return None
            digest = hashlib.sha256()
            with _open_regular(path) as handle:
                while chunk := handle.read(CHUNK_SIZE):
                    context.check_cancelled()
                    digest.update(chunk)
                    combined.update(chunk)
            if digest.hexdigest().upper() != part["sha256"].upper():
                return None
    except (IntegrityError, UnsafePathError):
        return None
    after = _regular_file(archive)
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino) or combined.hexdigest().upper() != data["archive_sha256"].upper():
        return None
    context.check_cancelled()
    warnings: list[str] = []
    if remove_monolith:
        try:
            archive.unlink()
        except OSError as exc:
            warnings.append(f"Verified delivery ready; monolithic archive was retained: {exc}")
    context.emit("stage_completed", "Reused existing fully verified delivery volumes", stage="volume_split", ordinal=95, volumes=len(paths), reused=True)
    return {"archive": str(archive) if archive.exists() else None, "volume_descriptor": str(descriptor), "generation_descriptor": str(_descriptor_for_input(paths[0]) or descriptor), "volumes": [str(path) for path in paths], "sha256": data["archive_sha256"].upper(), "bytes": data["archive_size"], "retained_previous_descriptor": None, "warnings": warnings, "reused": True}


def _descriptor_for_input(path: Path) -> Path | None:
    if path.name.lower().endswith(".volumes.json"):
        return path
    if path.suffix == ".001":
        candidate = Path(str(path)[:-4] + ".volumes.json")
        return candidate if candidate.is_file() else None
    return None


def _valid_int(value: Any, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def load_descriptor(path: Path) -> tuple[Path, dict[str, Any]]:
    descriptor = _descriptor_for_input(path.absolute())
    if descriptor is None:
        raise UnsafePathError(f"Volume descriptor was not found for: {path}")
    with _open_regular(descriptor) as handle:
        raw = handle.read(MAX_DESCRIPTOR_BYTES + 1)
    if len(raw) > MAX_DESCRIPTOR_BYTES:
        raise IntegrityError("Volume descriptor exceeds the supported size")
    descriptor_sidecar = Path(str(descriptor) + ".sha256")
    if descriptor_sidecar.exists() or descriptor_sidecar.is_symlink():
        with _open_regular(descriptor_sidecar) as handle:
            sidecar = handle.read(4097)
        try:
            expected = sidecar.decode("utf-8").split()[0]
        except (UnicodeError, IndexError) as exc:
            raise IntegrityError("Invalid volume descriptor SHA-256 sidecar") from exc
        if len(sidecar) > 4096 or not _HASH.fullmatch(expected) or hashlib.sha256(raw).hexdigest().upper() != expected.upper():
            raise IntegrityError("Volume descriptor SHA-256 sidecar mismatch")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise IntegrityError(f"Invalid volume descriptor: {descriptor}") from exc
    if not isinstance(data, dict) or data.get("format") != VOLUME_FORMAT or type(data.get("format_version")) is not int or data["format_version"] != VOLUME_FORMAT_VERSION:
        raise IntegrityError("Unsupported volume descriptor format")
    _safe_part_name(data.get("archive_name"))
    if not _valid_int(data.get("archive_size"), 1, MAX_ARCHIVE_BYTES) or not _valid_int(data.get("volume_size"), 1024 * 1024, MAX_VOLUME_SIZE_BYTES):
        raise IntegrityError("Invalid archive or volume size in descriptor")
    if not isinstance(data.get("archive_sha256"), str) or not _HASH.fullmatch(data["archive_sha256"]):
        raise IntegrityError("Invalid archive SHA-256 in descriptor")
    parts = data.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
        raise IntegrityError("Volume descriptor contains an invalid number of parts")
    names: set[str] = set()
    total = 0
    for part in parts:
        if not isinstance(part, dict):
            raise IntegrityError("Invalid volume part record")
        name = _safe_part_name(part.get("name"))
        if name.casefold() in names or name.casefold() in {descriptor.name.casefold(), data["archive_name"].casefold()}:
            raise IntegrityError("Duplicate or conflicting volume part name")
        names.add(name.casefold())
        if not _valid_int(part.get("size"), 1, data["volume_size"]) or not isinstance(part.get("sha256"), str) or not _HASH.fullmatch(part["sha256"]):
            raise IntegrityError("Volume descriptor has an invalid part record")
        total += part["size"]
    if total != data["archive_size"]:
        raise IntegrityError("Volume sizes do not equal the recorded archive size")
    if path.suffix == ".001" and path.name != parts[0]["name"]:
        # A retained v0.2 first part shares the stable descriptor basename with a
        # later generation. Resolve the immutable backup created at replacement.
        prefix = path.name[:-4] + ".previous-"
        for candidate in descriptor.parent.iterdir():
            if candidate.name.startswith(prefix) and candidate.name.endswith(".volumes.json"):
                try:
                    previous_descriptor, previous_data = load_descriptor(candidate)
                except (IntegrityError, UnsafePathError):
                    continue
                if previous_data["parts"][0]["name"] == path.name:
                    return previous_descriptor, previous_data
        raise IntegrityError("Selected first volume does not belong to this descriptor")
    return descriptor, data


def is_volume_input(path: Path) -> bool:
    return path.name.lower().endswith(".volumes.json") or path.suffix == ".001"


@contextmanager
def materialized_archive(path: Path, work_root: Path, *, context: OperationContext | None = None) -> Iterator[Path]:
    context = ensure_context(context)
    path = path.absolute()
    if not is_volume_input(path):
        _regular_file(path)
        yield path
        return
    descriptor, data = load_descriptor(path)
    required = data["archive_size"] + 512 * 1024 * 1024
    free = shutil.disk_usage(work_root).free
    if free < required:
        raise UnsafePathError(f"Insufficient space to reconstruct volumes: {format_bytes(free)} free, {format_bytes(required)} required")
    # Validate existence and sizes before allocating potentially huge output files.
    for record in data["parts"]:
        if _regular_file(descriptor.parent / record["name"]).st_size != record["size"]:
            raise IntegrityError(f"Wrong-sized volume: {record['name']}")
    temp = work_root / f"reassemble-{uuid.uuid4()}"
    temp.mkdir(parents=True, exist_ok=False)
    output = temp / data["archive_name"]
    context.emit("stage_started", "Reassembling and validating volumes", stage="volume_reassemble", ordinal=5)
    try:
        overall = hashlib.sha256()
        total = 0
        with output.open("xb") as target:
            for index, record in enumerate(data["parts"], 1):
                context.check_cancelled()
                part_hash = hashlib.sha256()
                part_size = 0
                with _open_regular(descriptor.parent / record["name"]) as source:
                    while chunk := source.read(min(CHUNK_SIZE, record["size"] - part_size + 1)):
                        context.check_cancelled()
                        part_size += len(chunk)
                        if part_size > record["size"]:
                            raise IntegrityError(f"Volume grew during reconstruction: {record['name']}")
                        target.write(chunk)
                        part_hash.update(chunk)
                        overall.update(chunk)
                        total += len(chunk)
                        context.emit("stage_progress", f"Reassembling volume {index}/{len(data['parts'])}", stage="volume_reassemble", ordinal=5, completed_bytes=total, total_bytes=data["archive_size"])
                if part_size != record["size"] or part_hash.hexdigest().upper() != record["sha256"].upper():
                    raise IntegrityError(f"Volume SHA-256 or size mismatch: {record['name']}")
            target.flush()
            os.fsync(target.fileno())
        if total != data["archive_size"] or overall.hexdigest().upper() != data["archive_sha256"].upper():
            raise IntegrityError("Reassembled archive SHA-256 mismatch")
        context.check_cancelled()
        atomic_write_text(Path(str(output) + ".sha256"), f"{data['archive_sha256'].upper()}  {output.name}\n")
        context.emit("stage_completed", "Volume reconstruction passed", stage="volume_reassemble", ordinal=5)
        yield output
    finally:
        safe_remove_tree(temp, work_root)
