from __future__ import annotations


def test_preset_explicit_overrides():
    from image_archiver.cli import build_parser, _performance_from_args
    parser = build_parser()
    args = parser.parse_args(["pack", "source", "output", "--preset", "compatible", "--cpu-threads", "1", "--precomp-intense"])
    options = _performance_from_args(args)
    assert options.dictionary_mb == 8 and options.precomp_intense
    args = parser.parse_args(["pack", "source", "output", "--preset", "custom"])
    assert _performance_from_args(args).precomp_intense is True

import json

from image_archiver import cli
from image_archiver.errors import ImageArchiverError


def test_json_mode_is_silent_and_codepage_safe(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "_toolchain", lambda args: object())

    def inspect(_chain, archive, work, *, context):
        assert context.echo is False
        return {"archive": str(archive), "work": str(work), "root_name": "中文 空格"}

    monkeypatch.setattr(cli, "inspect_archive", inspect)
    code = cli.main(["inspect", str(tmp_path / "归档.7z"), "--work-dir", str(tmp_path), "--json"])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert json.loads(captured.out)["root_name"] == "中文 空格"
    assert "\\u4e2d\\u6587" in captured.out


def test_json_mode_reports_structured_errors(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "_toolchain", lambda args: object())

    def inspect(_chain, _archive, _work, *, context):
        raise ImageArchiverError("中文错误")

    monkeypatch.setattr(cli, "inspect_archive", inspect)
    code = cli.main(["inspect", str(tmp_path / "missing.7z"), "--work-dir", str(tmp_path), "--json"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert json.loads(captured.err)["error"] == "中文错误"
