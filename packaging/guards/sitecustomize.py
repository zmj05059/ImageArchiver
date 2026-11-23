"""Build-child-only guard, loaded from this private PYTHONPATH; no interpreter creation."""
import importlib.abc
import importlib.machinery
import os
import sys

def forbidden_create(*args, **kwargs):
    raise RuntimeError("Tcl/Tk interpreter creation is forbidden during candidate compilation")

class GuardLoader(importlib.abc.Loader):
    def __init__(self, original):
        self.original = original
    def create_module(self, spec):
        return self.original.create_module(spec)
    def exec_module(self, module):
        self.original.exec_module(module)
        module.create = forbidden_create

class GuardFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "image_archiver" or fullname.startswith("image_archiver."):
            raise RuntimeError("Application import forbidden in build children: " + fullname)
        if fullname != "_tkinter":
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is not None:
            spec.loader = GuardLoader(spec.loader)
        return spec

if "_tkinter" in sys.modules:
    sys.modules["_tkinter"].create = forbidden_create
sys.meta_path.insert(0, GuardFinder())
sys.dont_write_bytecode = True
os.environ["IA2728_COMPILE_TCL_GUARD"] = "active"
