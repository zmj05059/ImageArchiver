"""The acceptance driver must not leave owned backend processes on timeout."""
import argparse
import ctypes
from ctypes import wintypes
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SPEC = importlib.util.spec_from_file_location("frozen_acceptance_driver", Path(__file__).parents[1] / "packaging" / "accept_frozen.py")
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


def test_acceptance_version_is_explicit():
    assert driver.version_tuple("1.4.1") == (1, 4, 1)
    assert driver.version_tuple("1.4.2") == (1, 4, 2)
    assert driver.version_tuple("2.7") == (2, 7)
    with pytest.raises(argparse.ArgumentTypeError):
        driver.version_tuple("1.4")


def test_acceptance_owned_command_roundtrip(tmp_path):
    result = driver.execute_owned([sys.executable, "-I", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        cwd=tmp_path, env=os.environ.copy(), timeout=20, input_bytes="含中文 and spaces\n".encode())
    assert result.returncode == 0
    assert result.stdout == "含中文 and spaces\n".encode()


@pytest.mark.skipif(os.name != "nt", reason="Windows process containment")
def test_acceptance_timeout_stops_grandchildren(tmp_path):
    marker = tmp_path / "owned-pids.json"
    code = ("import subprocess,sys,time,os,json,pathlib; "
            "child=subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(60)']); "
            "pathlib.Path(sys.argv[1]).write_text(json.dumps([os.getpid(),child.pid])); time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired):
        driver.execute_owned([sys.executable, "-I", "-c", code, str(marker)],
                             cwd=tmp_path, env=os.environ.copy(), timeout=4)
    assert marker.exists(), "Owned child fixture never started; timeout cleanup not tested"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    for pid in json.loads(marker.read_text()):
        handle = kernel.OpenProcess(0x100000, False, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(handle, 5000) == 0
            finally:
                kernel.CloseHandle(handle)
        else:
            assert ctypes.get_last_error() == 87  # PID no longer exists.
