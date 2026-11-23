"""Validate TAR headers before handing extraction to a native backend."""
from __future__ import annotations

import re
import tarfile
from pathlib import Path, PurePosixPath

from .errors import IntegrityError
from .operation import OperationContext


def validate_tar_for_restore(path: Path, context: OperationContext) -> None:
    seen: dict[str, bool] = {}
    roots: set[str] = set()
    try:
        with tarfile.open(path, mode="r|") as archive:
            for member in archive:
                context.check_cancelled()
                name = member.name.rstrip("/")
                parts = PurePosixPath(name).parts
                if not name or name.startswith("/") or "\\" in name or not parts:
                    raise IntegrityError(f"Unsafe TAR path: {member.name!r}")
                for part in parts:
                    if (part in {".", ".."} or part.endswith((".", " ")) or
                        any(ord(c) < 32 or c in ':<>"|?*' for c in part) or
                        re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part)):
                        raise IntegrityError(f"Unsafe Windows TAR path: {name!r}")
                # POSIX normalization may hide ./ or repeated slashes; reject aliases.
                if "/".join(parts) != name:
                    raise IntegrityError(f"Non-canonical TAR path: {name!r}")
                if not (member.isfile() or member.isdir()) or member.issparse():
                    raise IntegrityError(f"TAR links, special and sparse entries are not supported: {name!r}")
                folded = name.casefold()
                if folded in seen:
                    raise IntegrityError(f"Duplicate or case-colliding TAR path: {name!r}")
                if any(seen.get("/".join(parts[:i]).casefold()) is False for i in range(1, len(parts))):
                    raise IntegrityError(f"TAR file used as directory: {name!r}")
                seen[folded] = member.isdir()
                roots.add(parts[0].casefold())
                if len(roots) > 1:
                    raise IntegrityError("TAR must contain exactly one source root")
                # Sequential header validation does not need cached TarInfo objects.
                archive.members.clear()
        if not roots:
            raise IntegrityError("TAR contains no source root")
    except (tarfile.TarError, OSError, ValueError) as exc:
        raise IntegrityError(f"Cannot safely read TAR headers: {exc}") from exc
