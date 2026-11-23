"""Run the dashboard regression scope without creating a Tk/Tcl interpreter."""

import argparse
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
SCOPE = ("test_cpu_monitor.py", "test_monitor_integration.py", "test_gui_sensor_status.py")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--temp", type=Path, required=True, help="New nonexisting pytest work directory")
    parser.add_argument("--report", type=Path, required=True, help="New JUnit XML file")
    args = parser.parse_args()
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        parser.error("Use python -I -B")
    if args.temp.exists() or args.report.exists():
        parser.error("Choose fresh paths so earlier evidence is preserved")
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    sys.path.insert(0, str(ROOT / "src"))
    import _tkinter
    import pytest
    import tkinter

    def blocked(*args, **kwargs):
        raise AssertionError("The dashboard test suite must not initialize Tcl or Tk")

    _tkinter.create = blocked
    tkinter.Tcl = blocked
    tkinter.Tk.__init__ = blocked
    return pytest.main(["-q", "-p", "no:cacheprovider", "--noconftest",
                        "--basetemp", str(args.temp.resolve()), "--junitxml", str(args.report.resolve()),
                        *[str(ROOT / "tests" / name) for name in SCOPE]])


if __name__ == "__main__":
    raise SystemExit(main())
