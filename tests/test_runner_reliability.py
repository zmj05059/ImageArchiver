import sys
from pathlib import Path

import pytest

from image_archiver.errors import StageError
from image_archiver.manifest import Manifest
from image_archiver.operation import OperationContext
from image_archiver.runner import ProcessRunner, run_capture


def test_monitor_failure_terminates_backend(tmp_path, monkeypatch):
    import image_archiver.runner as runner
    manifest = Manifest(tmp_path / "manifest.sqlite")
    manifest.create(archive_id="runner-test", root_name="sample", options={})
    processes = []
    original = runner.subprocess.Popen
    def launch(*args, **kw):
        process = original(*args, **kw)
        processes.append(process)
        return process
    monkeypatch.setattr(runner.subprocess, "Popen", launch)
    def fail(_):
        raise OSError("injected disk observer failure")
    monkeypatch.setattr(runner.shutil, "disk_usage", fail)
    with pytest.raises(StageError, match="observer failure"):
        ProcessRunner(manifest, tmp_path, context=OperationContext(echo=False)).run(
            name="observer", ordinal=1, executable=Path(sys.executable),
            args=["-c", "import time; time.sleep(30)"], cwd=tmp_path, space_watch_path=tmp_path)
    assert processes and all(process.poll() is not None for process in processes)
    assert manifest.stage("observer")["status"] == "failed"


def test_capture_retains_only_bounded_tail(tmp_path):
    _, code, stdout, stderr = run_capture(Path(sys.executable),
        ["-c", "import sys; sys.stdout.buffer.write(b'x'*6000000+b'END')"],
        cwd=tmp_path, context=OperationContext(echo=False), timeout=10)
    assert code == 0 and stdout.endswith(b"END") and not stderr
    assert len(stdout) <= 4 * 1024 * 1024
