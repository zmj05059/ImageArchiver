"""Check the exact files and portable test captured for the 2.7.2.8 source archive."""

import hashlib
import json
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[1]


def source_file(name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or "\\" in name or ":" in name:
        raise ValueError(f"Invalid ledger entry: {name}")
    path = ROOT / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"Expected a local repository file: {name}")
    return path


def verify(row):
    path = source_file(row["path"])
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest().upper()
    if digest != row["sha256"] or ("bytes" in row and row["bytes"] != path.stat().st_size):
        raise ValueError(f"SHA-256 or size differs: {row['path']}")


def main():
    manifest = json.loads((ROOT / "provenance/source-inventory.json").read_text(encoding="utf-8"))
    paths = set()
    for row in manifest["files"]:
        key = row["path"].casefold()
        if key in paths:
            raise ValueError(f"Duplicate ledger entry: {row['path']}")
        paths.add(key)
        verify(row)
    source_paths = {path.relative_to(ROOT).as_posix().casefold()
                    for path in (ROOT / "src/image_archiver").rglob("*.py")}
    if source_paths != {path for path in paths if path.startswith("src/image_archiver/")}:
        raise ValueError("Application module inventory differs")
    verify(manifest["portable_test"])
    print(f"ImageArchiver {manifest['version']}: verified {len(paths)} original files "
          f"({len(source_paths)} application modules) and the relocated test")


if __name__ == "__main__":
    main()
