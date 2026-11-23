from __future__ import annotations

from image_archiver.manifest import EntryRecord, Manifest, StreamRecord
from image_archiver.util import sha256_bytes


def test_manifest_round_trip(tmp_path):
    path = tmp_path / "manifest.sqlite"
    manifest = Manifest(path)
    manifest.create(archive_id="test-id", root_name="相册", options={"mode": "test"})
    manifest.replace_entries(
        [
            EntryRecord(".", "dir", 0, None, 1, 2, 3, 16),
            EntryRecord("子目录/图片.png", "file", 3, sha256_bytes(b"abc"), 4, 5, 6, 32),
        ],
        [StreamRecord("子目录/图片.png", "custom.meta", 4, sha256_bytes(b"meta"), b"meta")],
    )
    started = manifest.stage_start(name="test", ordinal=1, command=["tool", "arg"])
    manifest.stage_finish("test", started_ns=started, status="completed", output_size=3, output_sha256="ABC", exit_code=0)
    manifest.finalize_for_embedding()

    manifest.validate_schema()
    assert manifest.info()["root_name"] == "相册"
    assert manifest.entry_summary() == {
        "files": 1,
        "directories": 1,
        "bytes": 3,
        "streams": 1,
        "stream_bytes": 4,
    }
    assert manifest.stages()[0]["status"] == "completed"

