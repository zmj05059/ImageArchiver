from __future__ import annotations

import hashlib
import io
import json
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from image_archiver import similarity
from image_archiver.operation import OperationCancelled, OperationContext


def _row(root, name, kind="file"):
    path = root / name
    return {"path": name, "kind": kind, "size": path.stat().st_size if kind == "file" else 0,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if kind == "file" else None,
            "creation_ns": 1, "mtime_ns": 2, "attributes": 32}


def _image(path: Path, reverse=False):
    with Image.new("RGB", (32, 32)) as image:
        image.putdata([(255 - x * 8 if reverse else x * 8,) * 3 for y in range(32) for x in range(32)])
        image.save(path)


def test_isolated_order_preserves_all_rows_and_source_bytes(tmp_path):
    _image(tmp_path / "a.png")
    _image(tmp_path / "b.png", reverse=True)
    _image(tmp_path / "相似 c.png")
    (tmp_path / "bad.png").write_bytes(b"not an image")
    (tmp_path / "note.txt").write_bytes(b"unchanged")
    (tmp_path / "空目录").mkdir()
    entries = [_row(tmp_path, name) for name in ["b.png", "note.txt", "相似 c.png", "bad.png", "a.png"]]
    entries.append(_row(tmp_path, "空目录", "dir"))
    before = {entry["path"]: (tmp_path / entry["path"]).read_bytes() for entry in entries if entry["kind"] == "file"}
    events = []
    result = similarity.order_entries(tmp_path, entries, context=OperationContext(callback=events.append))
    assert {id(row) for row in result} == {id(row) for row in entries}
    assert len(result) == len(entries)
    assert result[0]["kind"] == "dir"
    names = [row["path"] for row in result]
    assert abs(names.index("a.png") - names.index("相似 c.png")) == 1
    assert all((tmp_path / name).read_bytes() == data for name, data in before.items())
    assert events[-1]["hashed"] == 3
    assert events[-1]["skipped"] == 2


def test_thumbnail_limits_skip_before_decode(tmp_path, monkeypatch):
    path = tmp_path / "large.png"
    _image(path)
    monkeypatch.setattr(similarity, "MAX_PIXELS", 100)
    assert similarity._thumbnail_key(path) is None
    monkeypatch.setattr(similarity, "MAX_PIXELS", 16000000)
    monkeypatch.setattr(similarity, "MAX_FILE_BYTES", 1)
    assert similarity._thumbnail_key(path) is None


def test_timeout_circuit_breaker_retains_every_file(tmp_path, monkeypatch):
    entries = []
    for index in range(8):
        name = f"{index}.png"
        (tmp_path / name).write_bytes(b"x")
        entries.append(_row(tmp_path, name))
    calls = []
    closed = []

    class TimeoutWorker:
        def hash(self, *args):
            calls.append(args)
            raise TimeoutError()

        def close(self):
            closed.append(True)

    monkeypatch.setattr(similarity, "_Worker", TimeoutWorker)
    events = []
    result = similarity.order_entries(tmp_path, entries, context=OperationContext(callback=events.append))
    assert result == entries
    assert len(calls) == similarity.MAX_WORKER_FAILURES
    assert closed
    assert events[-1]["timed_out"] == similarity.MAX_WORKER_FAILURES


def test_cancellation_is_not_advisory_failure(tmp_path, monkeypatch):
    path = tmp_path / "image.png"
    _image(path)
    closed = []

    class CancelWorker:
        def hash(self, path, context, timeout):
            context.cancel()
            context.check_cancelled()

        def close(self):
            closed.append(True)

    monkeypatch.setattr(similarity, "_Worker", CancelWorker)
    with pytest.raises(OperationCancelled):
        similarity.order_entries(tmp_path, [_row(tmp_path, "image.png")])
    assert closed


def test_candidate_rejects_paths_outside_source(tmp_path):
    assert similarity._candidate(tmp_path, {"path": "../outside.png"}) is None
    assert similarity._candidate(tmp_path, {"path": "C:/outside.png"}) is None
    assert similarity._candidate(tmp_path, {"path": "/outside.png"}) is None
    assert similarity._candidate(tmp_path, {"path": "sub\\outside.png"}) is None


def test_worker_protocol_is_bounded_and_bad_image_is_skip(monkeypatch, tmp_path):
    path = tmp_path / "bad.png"
    path.write_bytes(b"bad")
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"path": str(path)}) + "\n"))
    monkeypatch.setattr(sys, "stdout", output)
    assert similarity.worker_main() == 0
    assert json.loads(output.getvalue()) == {"key": None}
    monkeypatch.setattr(sys, "stdin", io.StringIO("x" * 131073 + "\n"))
    assert similarity.worker_main() == 2


def test_worker_closes_actual_child(tmp_path):
    path = tmp_path / "image.png"
    _image(path)
    worker = similarity._Worker()
    try:
        assert worker.hash(path, OperationContext(), 15) is not None
        process = worker.process
        assert process is not None and process.poll() is None
    finally:
        worker.close()
    assert process.poll() is not None
    assert worker.reader is None


def test_frozen_gui_dispatches_cli_sibling(tmp_path, monkeypatch):
    cli = tmp_path / "ImageArchiver.exe"
    cli.write_bytes(b"stub")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ImageArchiverGUI.exe"))
    assert similarity._worker_command() == [str(cli), "--similarity-worker"]


def test_global_time_budget_skips_without_losing_rows(tmp_path, monkeypatch):
    _image(tmp_path / "a.png")
    monkeypatch.setattr(similarity, "TOTAL_BUDGET_SECONDS", 0)
    entries = [_row(tmp_path, "a.png")]
    assert similarity.order_entries(tmp_path, entries) == entries

