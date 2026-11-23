"""PyInstaller entry that fails closed if build-time Tcl or app startup is attempted."""

import importlib.abc
import json
import os
from pathlib import Path
import sys


class BlockBuildStartup(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".", 1)[0] in {"tkinter", "_tkinter", "image_archiver"}:
            raise RuntimeError(f"Application/Tk import denied in the build parent: {fullname}")
        return None


def no_dynamic_tcl(*args, **kwargs):
    raise RuntimeError("Build-time Tcl initialization is disabled")


def child_guard():
    import os
    import sys
    module = sys.modules.get("sitecustomize")
    return (
        getattr(module, "__file__", None),
        os.environ.get("IA2728_COMPILE_TCL_GUARD"),
        any(type(value).__name__ == "GuardFinder" for value in sys.meta_path),
        sys.dont_write_bytecode,
    )


def main():
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        raise RuntimeError("Use python -I -B")
    cfg = json.loads(Path(os.environ["IA_SOURCE_BUILD_CONFIG"]).read_text(encoding="utf-8"))
    packaging = Path(__file__).resolve().parent
    sys.meta_path.insert(0, BlockBuildStartup())
    from PyInstaller import isolated
    from PyInstaller.utils.hooks import tcl_tk
    from PyInstaller.__main__ import run

    tcl_tk._get_tcl_tk_info = no_dynamic_tcl
    tcl_tk.TclTkInfo._load_tcl_tk_info = no_dynamic_tcl
    actual, active, finder, no_pyc = isolated.call(child_guard)
    expected = packaging / "guards" / "sitecustomize.py"
    if not actual or Path(actual).resolve() != expected or (active, finder, no_pyc) != ("active", True, True):
        raise RuntimeError("Isolated compiler cannot verify its Tcl guard")
    print("CHILD_GUARD_RECEIPT", flush=True)
    output = Path(cfg["output"])
    run([str(packaging / "ImageArchiver.spec"), "--workpath", str(output / "work"),
         "--distpath", str(output / "dist")])


if __name__ == "__main__":
    main()
