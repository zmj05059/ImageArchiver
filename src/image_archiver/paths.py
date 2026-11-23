"""One interpretation of pasted paths, shared by the CLI and GUI."""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .errors import UnsafePathError


def normalize_user_path(value: str | Path) -> Path:
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text or any(ord(char) < 32 for char in text):
        raise UnsafePathError("A path must be non-empty and contain no control characters")
    if text.lower().startswith("file:"):
        parsed = urlsplit(text)
        if parsed.query or parsed.fragment:
            raise UnsafePathError("Encode # and ? in a file URI, or paste a normal filesystem path")
        text = unquote(parsed.path)
        if parsed.netloc and parsed.netloc.casefold() != "localhost":
            text = "//" + parsed.netloc + text
        elif re.match(r"^/[A-Za-z]:[/\\]", text):
            text = text[1:]
    if re.match(r"^[A-Za-z]:(?![/\\])", text):
        raise UnsafePathError("Drive-relative paths such as D:folder are ambiguous; use D:\\folder")
    if os.name == "nt":
        if text.startswith(("\\\\.\\", "\\\\?\\")):
            raise UnsafePathError("Paste a normal drive or UNC path, not a Windows device path")
        if text.startswith(("/", "\\")) and not text.startswith(("//", "\\\\")):
            raise UnsafePathError("A rooted path must include a drive letter or UNC server/share")
        # Colons outside the drive introduce alternate data streams, not ordinary paths.
        if ":" in text[2:] or any(char in text for char in '<>"|?*'):
            raise UnsafePathError("Path contains a Windows filename wildcard, device, or stream delimiter")
    return Path(text).expanduser()


def resolve_archive_output(source: str | Path, value: str | Path) -> Path:
    source_path = normalize_user_path(source).resolve()
    raw = str(value).strip().strip("\"'")
    output = normalize_user_path(value)
    # A bare or not-yet-created extensionless directory is a destination directory.
    # Users can request a filename explicitly by including .7z.
    is_directory = output.is_dir() or raw.endswith(("/", "\\")) or not output.suffix
    if is_directory:
        if not source_path.name:
            raise UnsafePathError("Choose a named source folder rather than a filesystem root")
        output = output / f"{source_path.name}.7z"
    elif output.suffix.lower() != ".7z":
        output = Path(str(output) + ".7z")
    return output.resolve()
