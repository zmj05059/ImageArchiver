"""Resolve Tkinter from the selected Python installation without probing Tcl."""

import json
import os
from pathlib import Path

from PyInstaller.log import getLogger


def pre_find_module_path(hook_api):
    cfg = json.loads(Path(os.environ["IA_SOURCE_BUILD_CONFIG"]).read_text(encoding="utf-8"))
    library = Path(cfg["python_base"]) / "Lib"
    if not (library / "tkinter/__init__.py").is_file():
        raise RuntimeError("Selected Python installation is missing tkinter source files")
    hook_api.search_dirs = [str(library)]
    getLogger(__name__).info("IA_STATIC_TK_PREFIND")
