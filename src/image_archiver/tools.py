from __future__ import annotations

import ctypes
import json
import os
import re
import string
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import DEFAULT_7Z_ARGS, DEFAULT_PRECOMP_ARGS, DEFAULT_SREP_ARGS
from .errors import ToolchainError
from .util import sha256_file


@dataclass(frozen=True)
class Tool:
    name: str
    path: Path
    version: str
    architecture: str
    sha256: str
    source: str

    def manifest_record(self, parameters: list[str]) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "architecture": self.architecture,
            "executable": self.path.name,
            "sha256": self.sha256,
            "parameters_json": json.dumps(parameters, ensure_ascii=False, separators=(",", ":")),
        }


@dataclass(frozen=True)
class Toolchain:
    seven_zip: Tool
    precomp: Tool
    srep: Tool

    def manifest_records(
        self,
        *,
        seven_zip_args: list[str] | None = None,
        precomp_args: list[str] | None = None,
        srep_args: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return [
            self.seven_zip.manifest_record(seven_zip_args or DEFAULT_7Z_ARGS),
            self.precomp.manifest_record(precomp_args or DEFAULT_PRECOMP_ARGS),
            self.srep.manifest_record(srep_args or DEFAULT_SREP_ARGS),
        ]


def resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parents[2]


def _load_lock() -> dict[str, Any]:
    path = resource_root() / "tools" / "tools.lock.json"
    if not path.exists():
        return {"tools": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("tools"), dict):
            raise ValueError("tools must be an object")
        return data
    except (OSError, ValueError) as exc:
        raise ToolchainError(f"Backend integrity lock is unreadable: {path}: {exc}") from exc


def _pe_architecture(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            if handle.read(2) != b"MZ":
                return "unknown"
            handle.seek(0x3C)
            pe_offset = int.from_bytes(handle.read(4), "little")
            handle.seek(pe_offset)
            if handle.read(4) != b"PE\0\0":
                return "unknown"
            machine = int.from_bytes(handle.read(2), "little")
        return {0x8664: "x64", 0x14C: "x86", 0xAA64: "arm64"}.get(machine, f"machine-0x{machine:04X}")
    except OSError:
        return "unknown"


def _logical_drives() -> list[str]:
    if os.name != "nt":
        return []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [f"{letter}:\\" for index, letter in enumerate(string.ascii_uppercase) if mask & (1 << index)]


def _candidate_paths(tool_key: str, override: Path | None) -> list[tuple[Path, str]]:
    candidates: list[tuple[Path, str]] = []
    if override:
        return [(override, "command-line override")]
    env_name = {
        "seven_zip": "IMAGE_ARCHIVER_7Z",
        "precomp": "IMAGE_ARCHIVER_PRECOMP",
        "srep": "IMAGE_ARCHIVER_SREP",
    }[tool_key]
    if os.environ.get(env_name):
        return [(Path(os.environ[env_name]), f"environment {env_name}")]
    relative = {
        "seven_zip": Path("tools/7zip/7z.exe"),
        "precomp": Path("tools/precomp/precomp.exe"),
        "srep": Path("tools/srep/srep64.exe"),
    }[tool_key]
    candidates.append((resource_root() / relative, "bundled backend"))
    mini_relative = {
        "seven_zip": Path("_MiniCompressor/Releases/Compression/7-Zip/7z.exe"),
        "precomp": Path("_MiniCompressor/Releases/Compression/FreeArc/PreComp/precomp.exe"),
        "srep": Path("_MiniCompressor/Releases/Compression/FreeArc/srep64.exe"),
    }[tool_key]
    for drive in _logical_drives():
        candidates.append((Path(drive) / mini_relative, "Mini Compressor fallback"))
    deduplicated: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for path, source in candidates:
        key = os.path.normcase(str(path.resolve(strict=False)))
        if key not in seen:
            deduplicated.append((path, source))
            seen.add(key)
    return deduplicated


def _probe_version(tool_key: str, path: Path, locked: dict[str, Any] | None) -> tuple[str, str]:
    architecture = _pe_architecture(path)
    if locked:
        return str(locked["version"]), architecture
    try:
        if tool_key == "seven_zip":
            result = subprocess.run([path, "i"], capture_output=True, timeout=15, check=False)
            text = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            match = re.search(r"7-Zip\s+([0-9.]+)\s+\(([^)]+)\)", text)
        elif tool_key == "srep":
            result = subprocess.run([path], capture_output=True, timeout=15, check=False)
            text = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            match = re.search(r"SREP\s+([0-9.]+)", text)
        else:
            result = subprocess.run([path, "-cn", "__image_archiver_probe_missing__"], capture_output=True, timeout=15, check=False)
            text = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            match = re.search(r"Precomp\s+v?([0-9.]+)", text, re.IGNORECASE)
        return (match.group(1) if match else "unknown"), architecture
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolchainError(f"Unable to execute backend probe for {path}: {exc}") from exc


def _resolve_tool(tool_key: str, override: Path | None, lock: dict[str, Any]) -> Tool:
    locked_tools = lock.get("tools", {})
    expected = locked_tools.get(tool_key)
    failures: list[str] = []
    for candidate, source in _candidate_paths(tool_key, override):
        if not candidate.is_file():
            if source == "bundled backend" and getattr(sys, "frozen", False):
                raise ToolchainError(f"Bundled backend is missing: {candidate}. Extract the complete release again.")
            continue
        digest = sha256_file(candidate)
        locked = expected if expected and digest.upper() == str(expected.get("sha256", "")).upper() else None
        if source == "bundled backend" and expected and not locked:
            raise ToolchainError(f"Bundled {candidate.name} hash mismatch; refusing a silent fallback")
        if source == "bundled backend" and not expected:
            raise ToolchainError(f"Bundled {candidate.name} has no integrity lock")
        version, architecture = _probe_version(tool_key, candidate, locked)
        if architecture != "x64":
            failures.append(f"{candidate} is {architecture}; x64 is required")
            continue
        name = {"seven_zip": "7-Zip", "precomp": "Precomp", "srep": "SREP"}[tool_key]
        return Tool(name, candidate.resolve(), version, architecture, digest, source)
    detail = "; ".join(failures) if failures else "no candidate executable found"
    raise ToolchainError(f"Required backend {tool_key} is unavailable: {detail}")


def discover_toolchain(
    *,
    seven_zip: Path | None = None,
    precomp: Path | None = None,
    srep: Path | None = None,
) -> Toolchain:
    lock = _load_lock()
    chain = Toolchain(
        seven_zip=_resolve_tool("seven_zip", seven_zip, lock),
        precomp=_resolve_tool("precomp", precomp, lock),
        srep=_resolve_tool("srep", srep, lock),
    )
    dll = chain.seven_zip.path.with_name("7z.dll")
    if not dll.is_file():
        raise ToolchainError(f"7-Zip backend is missing its required 7z.dll: {dll}")
    if chain.seven_zip.source == "bundled backend":
        expected = lock.get("tools", {}).get("seven_zip", {}).get("dll_sha256")
        if not expected or sha256_file(dll) != str(expected).upper():
            raise ToolchainError("Bundled 7z.dll integrity check failed; extract the complete release again")
    return chain
