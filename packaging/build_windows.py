"""Validate dependencies and produce a new Windows x64 build without starting the app."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import platform
import struct
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
EXTERNAL_TOOLS = {
    "7zip/7z.exe": ("seven_zip", "sha256"),
    "7zip/7z.dll": ("seven_zip", "dll_sha256"),
    "precomp/precomp.exe": ("precomp", "sha256"),
    "srep/srep64.exe": ("srep", "sha256"),
}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest().upper()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checked_file(path: Path, expected: str | None = None) -> str:
    require(path.is_file() and not path.is_symlink(), f"Missing or linked file: {path}")
    actual = sha256(path)
    require(expected is None or actual == expected.upper(), f"SHA256 mismatch: {path}")
    return actual


def require_x64(path: Path):
    with path.open("rb") as pe:
        require(pe.read(2) == b"MZ", f"Invalid Windows binary: {path}")
        pe.seek(0x3C)
        pe.seek(struct.unpack("<I", pe.read(4))[0])
        require(pe.read(6) == b"PE\0\0\x64\x86", f"x64 Windows binary required: {path}")


def safe_files(root: Path):
    require(root.is_dir(), f"Missing folder: {root}")
    for path in sorted(root.rglob("*")):
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        require(not path.is_symlink() and not attrs & 0x400, f"Reparse point denied: {path}")
        if path.is_file():
            yield path


def register_bundle(path: Path, name: str, expected: str, data: list, inputs: dict):
    lock_file = path / "bundle.lock.json"
    inputs[str(lock_file)] = checked_file(lock_file, expected)
    members = json.loads(lock_file.read_text(encoding="utf-8-sig"))["files"]
    actual = {file.relative_to(path).as_posix() for file in safe_files(path)}
    require(actual == set(members).union({"bundle.lock.json"}), f"Unexpected bundle members: {name}")
    for relative, digest in sorted(members.items()):
        parsed = PurePosixPath(relative)
        require(not parsed.is_absolute() and ".." not in parsed.parts and ":" not in relative
                and "\\" not in relative and str(parsed) == relative, f"Unsafe bundle member: {relative}")
        file = path / relative
        inputs[str(file)] = checked_file(file, digest)
        data.append([str(file), (PurePosixPath("tools", name, relative)).parent.as_posix()])
    data.append([str(lock_file), f"tools/{name}"])


def version():
    raw = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    return raw.replace("+", "-")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools-dir", type=Path, required=True, help="Trusted local backend directory")
    parser.add_argument("--output", type=Path, help="New build receipt directory, must not already exist")
    parser.add_argument("--verify-only", action="store_true", help="Hash and inspect the four compression inputs only")
    parser.add_argument("--tcl-root", type=Path, help="Directory containing tcl8.6 and tk8.6")
    parser.add_argument("--icon", type=Path, help="Optional locally licensed original ICO")
    parser.add_argument("--coretemp-dir", type=Path, help="Optional already reviewed local foreground bundle")
    parser.add_argument("--background-dir", type=Path, help="Optional already reviewed local background bundle")
    args = parser.parse_args(argv)
    require(sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"},
            "Build on Windows x64")
    require(not ctypes.windll.shell32.IsUserAnAdmin(), "Use an ordinary, non-administrator PowerShell")
    require(sys.flags.isolated and sys.dont_write_bytecode, "Use python -I -B")
    lock_path = ROOT / "tools" / "tools.lock.json"
    tool_lock = json.loads(lock_path.read_text(encoding="utf-8"))["tools"]
    inputs = {str(lock_path): sha256(lock_path)}
    binaries = []
    data = [[str(lock_path), "tools"]]
    tool_root = args.tools_dir.resolve(strict=True)
    for relative, (key, field) in EXTERNAL_TOOLS.items():
        file = tool_root / relative
        digest = checked_file(file, tool_lock[key][field])
        require_x64(file)
        inputs[str(file)] = digest
        binaries.append([str(file), "tools/" + PurePosixPath(relative).parent.as_posix()])
    if args.verify_only:
        print(json.dumps({"result": "verified", "tools": sorted(EXTERNAL_TOOLS), "version": version()}, indent=2))
        return 0

    require(args.output is not None, "--output is required for a build")
    output = args.output.resolve()
    require(not output.exists() and output != ROOT, f"Use a new output directory: {output}")
    for package, expected in {"pyinstaller": "6.21.0", "Pillow": "12.3.0",
                              "psutil": "7.2.2", "pefile": "2024.8.26"}.items():
        require(importlib.metadata.version(package) == expected, f"Use pinned {package}=={expected}")
    sys.path.insert(0, str(PACKAGING))
    from inspect_build import inspect_distribution

    base = Path(sys.base_prefix).resolve()
    tcl_candidates = [args.tcl_root] if args.tcl_root else [base / "Library/lib", base / "tcl"]
    tcl_root = next((path.resolve() for path in tcl_candidates
                     if (path / "tcl8.6/init.tcl").is_file() and (path / "tk8.6/tk.tcl").is_file()), None)
    require(tcl_root is not None, "Supply a Tcl/Tk 8.6 data root via --tcl-root")
    for name in ("tcl8.6", "tk8.6", "tcl8"):
        directory = tcl_root / name
        if directory.is_dir():
            for file in safe_files(directory):
                inputs[str(file)] = sha256(file)
    for name in ("ffi.dll", "sqlite3.dll", "tcl86t.dll", "tk86t.dll", "libmpdec-4.dll"):
        file = base / "Library/bin" / name
        if file.is_file():
            inputs[str(file)] = sha256(file)
            binaries.append([str(file), "."])
    for relative, destination in (("7zip/License.txt", "tools/7zip"), ("precomp/LICENSE", "tools/precomp")):
        file = tool_root / relative
        if file.is_file():
            inputs[str(file)] = checked_file(file)
            data.append([str(file), destination])

    binding_path = ROOT / "provenance" / "optional-build-assets.json"
    known = json.loads(binding_path.read_text(encoding="utf-8"))
    inputs[str(binding_path)] = sha256(binding_path)
    icon = None
    if args.icon:
        icon = args.icon.resolve(strict=True)
        require(icon.name == known["icon"]["name"], "Use the reviewed ImageArchiver.ico file name")
        inputs[str(icon)] = checked_file(icon, known["icon"]["sha256"])
        data.append([str(icon), "packaging/assets"])
    bundle_names = []
    for name, argument in (("coretemp", args.coretemp_dir), ("coretemp-background", args.background_dir)):
        if argument is not None:
            register_bundle(argument.resolve(strict=True), name, known[name]["lock_sha256"], data, inputs)
            bundle_names.append(name)

    for file in [*ROOT.glob("*.py"), ROOT / "pyproject.toml", ROOT / "requirements-build.txt",
                 *ROOT.glob("src/**/*.py"), *PACKAGING.glob("*.py"), *PACKAGING.glob("*.spec"),
                 *PACKAGING.glob("version_info*.txt"), *PACKAGING.glob("hooks/**/*.py"),
                 *PACKAGING.glob("guards/*.py")]:
        inputs[str(file)] = sha256(file)
    output.mkdir(parents=True, exist_ok=False)
    settings = {
        "root": str(ROOT), "output": str(output), "version": version(),
        "python_base": str(base), "tcl_root": str(tcl_root), "icon": str(icon) if icon else None,
        "binaries": binaries, "data": data, "optional_bundles": bundle_names,
    }
    config = output / "build-config.json"
    config.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PYTHON", "IMAGE_ARCHIVER_", "IA2728_", "PYINSTALLER_", "TCL_", "TK_"))}
    env.update({
        "PATH": os.pathsep.join(map(str, (
            Path(sys.executable).parent, base / "Library/bin", base,
            Path(os.environ["SystemRoot"]) / "System32", Path(os.environ["SystemRoot"]),
        ))),
        "IA_SOURCE_BUILD_CONFIG": str(config),
        "PYTHONPATH": str(PACKAGING / "guards"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYINSTALLER_CONFIG_DIR": str(output / "pyinstaller-cache"),
    })
    log = output / "build.log"
    with log.open("xb") as stream:
        result = subprocess.run([sys.executable, "-I", "-B", str(PACKAGING / "freeze_driver.py")],
                                env=env, cwd=ROOT, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT,
                                creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS, check=False)
    require(result.returncode == 0, f"Packaging ended with code {result.returncode}. Read {log}")
    messages = log.read_text(encoding="utf-8", errors="replace")
    for marker in ("CHILD_GUARD_RECEIPT", "IA_STATIC_TK_PREFIND", "IA_STATIC_TK_DATA"):
        require(marker in messages, f"Missing build guard evidence: {marker}")
    for raw_path, expected in inputs.items():
        require(sha256(Path(raw_path)) == expected, f"Build input changed: {raw_path}")
    destination = output / "dist" / f"ImageArchiver-{settings['version']}"
    verified = inspect_distribution(destination, ROOT, settings["version"])
    for relative, (key, field) in EXTERNAL_TOOLS.items():
        checked_file(destination / "_internal" / "tools" / relative, tool_lock[key][field])
    for name in bundle_names:
        checked_file(destination / "_internal" / "tools" / name / "bundle.lock.json", known[name]["lock_sha256"])
    result_path = output / "static-result.json"
    with result_path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump({"scope": "local source rebuild, compile and static inspection", "all_listed_inputs_unchanged": True,
                   "python": platform.python_version(), "pyinstaller": importlib.metadata.version("pyinstaller"),
                   "profile": {"private_icon": bool(icon), "optional_sensor_bundles": bundle_names},
                   "input_count": len(inputs), "result": verified}, stream, indent=2)
        stream.write("\n")
    print(f"Static build verified: {destination}\nReceipt: {result_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, ImportError) as error:
        print(f"Build preflight or verification failed: {error}", file=sys.stderr)
        raise SystemExit(2)
