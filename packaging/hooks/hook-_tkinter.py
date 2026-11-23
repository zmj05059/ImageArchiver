"""Collect Tcl/Tk files without creating a Tcl interpreter."""

import json
import os
from pathlib import Path

from PyInstaller.log import getLogger


def hook(hook_api):
    cfg = json.loads(Path(os.environ["IA_SOURCE_BUILD_CONFIG"]).read_text(encoding="utf-8"))
    root = Path(cfg["tcl_root"])
    rows = []
    for source, destination in (("tcl8.6", "_tcl_data"), ("tk8.6", "_tk_data"), ("tcl8", "tcl8")):
        tree = root / source
        if source == "tcl8" and not tree.is_dir():
            continue
        if not tree.is_dir():
            raise RuntimeError(f"Missing Tcl/Tk data: {tree}")
        for path in sorted(tree.rglob("*")):
            if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                raise RuntimeError(f"Tcl/Tk data cannot contain reparse points: {path}")
            if path.is_file():
                rows.append((destination + "/" + path.relative_to(tree).as_posix(), str(path), "DATA"))
    hook_api.add_datas(rows)
    getLogger(__name__).info("IA_STATIC_TK_DATA: %d files", len(rows))
