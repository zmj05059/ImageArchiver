"""Inspect PE resources and fully compiled application bytecode from a trusted local build."""

import hashlib
import json
from pathlib import Path
import types
import xml.etree.ElementTree as ET

import pefile
from PyInstaller.archive.readers import CArchiveReader


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest().upper()


def check(condition, detail):
    if not condition:
        raise ValueError(detail)


def inspect_pe(path, version, subsystem):
    pe = pefile.PE(str(path))
    try:
        check(pe.FILE_HEADER.Machine == 0x8664 and pe.OPTIONAL_HEADER.Subsystem == subsystem,
              f"Wrong executable machine or subsystem: {path.name}")
        manifests = []
        for entry in pe.DIRECTORY_ENTRY_RESOURCE.entries:
            if entry.id == pefile.RESOURCE_TYPE["RT_MANIFEST"]:
                for child in entry.directory.entries:
                    for language in child.directory.entries:
                        item = language.data.struct
                        manifests.append(ET.fromstring(pe.get_data(item.OffsetToData, item.Size)))
        levels = [item.attrib.get("level") for xml in manifests for item in xml.iter()
                  if item.tag.split("}")[-1] == "requestedExecutionLevel"]
        check(levels == ["asInvoker"], f"Wrong execution privilege: {path.name}")
        base_version = version.split("+")[0].split("-")[0]
        info = pe.VS_FIXEDFILEINFO[0]
        for ms, ls in ((info.FileVersionMS, info.FileVersionLS), (info.ProductVersionMS, info.ProductVersionLS)):
            actual = ".".join(map(str, (ms >> 16, ms & 65535, ls >> 16, ls & 65535)))
            check(actual == base_version, f"Executable version differs: {path.name}")
    finally:
        pe.close()


def code_shape(value):
    if isinstance(value, types.CodeType):
        fields = (
            "co_argcount", "co_posonlyargcount", "co_kwonlyargcount", "co_nlocals", "co_stacksize",
            "co_flags", "co_code", "co_consts", "co_names", "co_varnames", "co_name", "co_qualname",
            "co_firstlineno", "co_linetable", "co_exceptiontable", "co_cellvars", "co_freevars",
        )
        return tuple(code_shape(getattr(value, name)) for name in fields)
    if isinstance(value, tuple):
        return tuple(code_shape(item) for item in value)
    if isinstance(value, frozenset):
        return tuple(sorted((code_shape(item) for item in value), key=repr))
    return type(value).__name__, repr(value)


def inspect_program(path, repo, entry, other):
    binary = CArchiveReader(str(path))
    scripts = {name for name, row in binary.toc.items() if row[-1] == "s"}
    check(entry in scripts and other not in scripts, f"Unexpected program entry list: {path.name}")
    pyz = [name for name, row in binary.toc.items() if row[-1] == "z"]
    check(len(pyz) == 1, f"Missing embedded module archive: {path.name}")
    frozen = binary.open_embedded_archive(pyz[0])
    names = sorted(name for name in frozen.toc if name == "image_archiver" or name.startswith("image_archiver."))
    check({"image_archiver.cpu_monitor", "image_archiver.gui", "image_archiver.cli",
           "image_archiver.recognizable", "image_archiver.user_data"} <= set(names),
          f"Application module missing: {path.name}")
    for name in names:
        file = repo / "src" / Path(*name.split("."))
        file = file.with_suffix(".py") if file.with_suffix(".py").is_file() else file / "__init__.py"
        expected = compile(file.read_bytes(), str(file), "exec", dont_inherit=True, optimize=0)
        check(code_shape(frozen.extract(name)) == code_shape(expected), f"Frozen source differs: {name}")
    return names


def inspect_distribution(directory, repo, version):
    executables = {}
    for name, subsystem, entry, other in (
        ("ImageArchiver.exe", 3, "image_archiver_cli", "image_archiver_gui"),
        ("ImageArchiverGUI.exe", 2, "image_archiver_gui", "image_archiver_cli"),
    ):
        path = directory / name
        inspect_pe(path, version, subsystem)
        modules = inspect_program(path, repo, entry, other)
        executables[name] = {"sha256": sha(path), "modules": modules, "privilege": "asInvoker"}
    for expected in ("_internal/_tcl_data/init.tcl", "_internal/_tk_data/tk.tcl"):
        check((directory / expected).is_file(), f"Tcl/Tk data missing: {expected}")
    files = [{"path": p.relative_to(directory).as_posix(), "bytes": p.stat().st_size, "sha256": sha(p)}
             for p in sorted(directory.rglob("*")) if p.is_file()]
    return {"version": version, "file_count": len(files), "executables": executables, "files": files}
