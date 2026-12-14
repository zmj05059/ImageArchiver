"""Regression tests for 2.7.2.8-20261214 enhancements."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

from PIL import Image, ImageDraw
import pytest

from image_archiver import archive_api, cli, cpu_monitor, gui
from image_archiver.errors import ImageArchiverError
from image_archiver.performance import ResourceSnapshot, make_preset
from image_archiver.recognizable import FIDELITY_PROFILES, prepare_recognizable_source, validate_fidelity_mode
from image_archiver.tools import discover_toolchain
from image_archiver.user_data import (
    delete_user_preset,
    export_user_backup,
    import_user_backup,
    load_task_history,
    load_user_presets,
    record_task_finish,
    record_task_start,
    save_user_preset,
    verify_user_backup,
)
from image_archiver.util import sha256_file


def _make_sample_photo(path: Path, size: tuple[int, int] = (2400, 1800)) -> None:
    img = Image.new("RGB", size, (24, 52, 88))
    draw = ImageDraw.Draw(img)
    for y in range(0, size[1], 40):
        draw.line([(0, y), (size[0], y)], fill=(45, 110, 165), width=3)
    draw.rectangle((120, 140, 1100, 420), fill=(18, 28, 45), outline=(90, 210, 230), width=4)
    draw.text((160, 200), "NAV ROUTE TEST 2026-12-14 12:00", fill=(255, 255, 255))
    img.save(path, format="JPEG", quality=96)


@pytest.mark.parametrize(
    "cores,total_mb,avail_mb",
    [(2, 2048, 512), (4, 8192, 4096), (8, 32768, 18000)],
)
def test_photo_lossless_preset_is_fast_low_memory_and_valid(cores: int, total_mb: int, avail_mb: int):
    snap = ResourceSnapshot(cores, total_mb, avail_mb)
    opts = make_preset("photo_lossless", snap)
    opts.validate_resources(snap)
    assert opts.compression_level == 1
    assert opts.precomp_intense is False
    assert opts.dictionary_mb <= 16
    assert opts.srep_accelerator == 8
    parsed = cli.build_parser().parse_args(["pack", "src", "out", "--preset", "photo_lossless"])
    assert parsed.preset == "photo_lossless"


def test_recognizable_staging_keeps_originals_untouched_and_shrinks_images(tmp_path: Path):
    src = tmp_path / "photos"
    src.mkdir()
    photo = src / "DASH_001.jpg"
    _make_sample_photo(photo)
    video = src / "clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"video-stream-bytes" * 400)
    tiny = src / "note.txt"
    tiny.write_text("keep exact text", encoding="utf-8")

    orig_photo_sha = sha256_file(photo)
    orig_photo_bytes = photo.stat().st_size

    staged = tmp_path / "staged"
    report = prepare_recognizable_source(src, staged, "recognizable_standard", max_workers=2)
    summary = report["summary"]

    # Originals are untouched
    assert sha256_file(photo) == orig_photo_sha
    assert photo.stat().st_size == orig_photo_bytes

    assert summary["fidelity_mode"] == "recognizable_standard"
    assert summary["lossless"] is False
    assert summary["transcoded_files"] == 1
    assert summary["kept_original_files"] == 2
    assert summary["staged_bytes"] < summary["original_bytes"]
    assert (staged / "DASH_001.webp").is_file()
    assert (staged / "clip.mp4").read_bytes() == video.read_bytes()
    assert (staged / "note.txt").read_text(encoding="utf-8") == "keep exact text"


def test_legacy_mode_rejects_non_lossless_fidelity(tmp_path: Path):
    with pytest.raises(ImageArchiverError, match="Recognizable lossy mode requires block format"):
        validate_fidelity_mode("recognizable_hd")
        src = tmp_path / "src"
        src.mkdir()
        archive_api._pack_archive_impl(
            toolchain=None,
            source=src,
            output=tmp_path / "out.7z",
            work_root=tmp_path / "work",
            options=archive_api.ArchiveOptions(archive_mode="legacy", fidelity_mode="recognizable_hd"),
        )


def test_recognizable_end_to_end_pack_verify_and_restore_with_real_backends(tmp_path: Path):
    tools_root = Path(r"C:\Users\xcourtniee\Desktop\ImageArchiver-2.7.2.8\_internal\tools")
    if not (tools_root / "7zip/7z.exe").is_file():
        pytest.skip("Local backend tools not present on runner")
    chain = discover_toolchain(
        seven_zip=tools_root / "7zip/7z.exe",
        precomp=tools_root / "precomp/precomp.exe",
        srep=tools_root / "srep/srep64.exe",
    )
    src = tmp_path / "trip_cam"
    (src / "sub").mkdir(parents=True)
    _make_sample_photo(src / "IMG_01.jpg")
    _make_sample_photo(src / "sub" / "IMG_02.jpg", size=(2000, 1500))
    (src / "readme.txt").write_text("trip log", encoding="utf-8")
    before_hashes = {p.relative_to(src).as_posix(): sha256_file(p) for p in src.rglob("*") if p.is_file()}

    out_bundle = tmp_path / "deliver" / "trip_cam.iar"
    work = tmp_path / "work"
    opts = archive_api.ArchiveOptions(
        fidelity_mode="recognizable_extreme",
        resource_mode="extreme",
        block_workers=2,
        compression_level=1,
        dictionary_mb=16,
    )
    packed = archive_api.pack_archive(toolchain=chain, source=src, output=out_bundle, work_root=work, options=opts)
    assert packed["fidelity_mode"] == "recognizable_extreme"
    assert packed["fidelity_summary"]["transcoded_files"] == 2
    assert (out_bundle / "FIDELITY_LEDGER.json").is_file()
    assert "Explicit lossy recognizable mode" in (out_bundle / "RECOVERY.txt").read_text(encoding="utf-8")

    # Originals never altered
    after_hashes = {p.relative_to(src).as_posix(): sha256_file(p) for p in src.rglob("*") if p.is_file()}
    assert after_hashes == before_hashes

    verified = archive_api.verify_archive(chain, out_bundle, tmp_path / "vwork", full=True, resource_mode="extreme", block_workers=2)
    assert verified["full_test"] == "passed"

    restored_dir = tmp_path / "restored"
    restored = archive_api.restore_archive(
        chain, out_bundle, restored_dir, tmp_path / "rwork", restore_ads=False, restore_acl=False
    )
    root = Path(restored["restored_root"])
    assert (root / "readme.txt").read_text(encoding="utf-8") == "trip log"
    imgs = list(root.rglob("IMG_01.*"))
    assert len(imgs) == 1 and imgs[0].suffix in {".avif", ".webp"}


def test_user_presets_history_and_verified_backup_roundtrip(tmp_path: Path):
    data_dir = tmp_path / "appdata"
    data_dir.mkdir()
    (data_dir / "settings.json").write_text(json.dumps({"theme": "电玩", "preset": "照片高速无损"}), encoding="utf-8")

    save_user_preset(
        data_dir,
        "月度手机备份",
        {"source": "E:/Photos", "output": "Z:/Archive", "preset": "照片高速无损", "fidelity_mode": "lossless", "overwrite": True},
        include_paths=True,
    )
    presets = load_user_presets(data_dir)
    assert len(presets) == 1
    assert "overwrite" not in presets[0]["config"]
    assert presets[0]["config"]["preset"] == "照片高速无损"

    run_id = record_task_start(
        data_dir,
        "归档压缩",
        {"source": "E:/1/20261026", "output": "Z:/归档", "preset": "照片高速无损", "resource_mode": "extreme", "fidelity_mode": "recognizable_standard"},
    )
    record_task_finish(
        data_dir,
        run_id,
        "completed",
        {
            "bytes": 540_000_000,
            "blocks": 4,
            "sha256": "ABC123",
            "bundle": "Z:/归档/20261026.iar",
            "source_summary": {"files": 6453, "bytes": 550_000_000},
            "fidelity_summary": {"original_bytes": 35_069_473_197},
        },
        elapsed_seconds=128.4,
    )
    hist = load_task_history(data_dir)
    assert len(hist) == 1 and hist[0]["status"] == "completed"
    assert hist[0]["metrics"]["space_saving_pct"] > 98.0

    backup_zip = tmp_path / "backups" / "my_backup.zip"
    receipt = export_user_backup(data_dir, backup_zip)
    assert backup_zip.is_file()
    assert receipt["counts"]["user_presets"] == 1
    assert receipt["counts"]["history_runs"] == 1
    assert verify_user_backup(backup_zip)["ok"] is True

    # Tampered backup must fail verification and leave target directory clean
    tampered = tmp_path / "backups" / "tampered.zip"
    with zipfile.ZipFile(backup_zip, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for item in zin.infolist():
            raw = zin.read(item.filename)
            if item.filename == "user_presets.json":
                raw = raw + b" "
            zout.writestr(item.filename, raw)
    fresh_dir = tmp_path / "fresh_restore"
    with pytest.raises(ImageArchiverError, match="SHA-256"):
        import_user_backup(fresh_dir, tampered)

    restored = import_user_backup(fresh_dir, backup_zip)
    assert restored["ok"] is True
    assert restored["total_presets"] == 1
    assert restored["total_history_runs"] == 1
    assert json.loads((fresh_dir / "settings.json").read_text(encoding="utf-8"))["theme"] == "电玩"
    assert delete_user_preset(fresh_dir, "月度手机备份") is True
    assert load_user_presets(fresh_dir) == []


def test_gui_one_click_reuse_and_dual_footer_modes(gui_app):
    app = gui_app
    app.withdraw()
    data_dir = app._data_dir()
    try:
        save_user_preset(
            data_dir,
            "高压缩留证方案",
            {
                "source": "E:/CamSrc",
                "output": "Z:/CamOut",
                "preset": "照片高速无损",
                "resource_mode": "极致性能",
                "fidelity_mode": "recognizable_standard",
            },
            include_paths=True,
        )
        app._refresh_reuse_catalog()
        # Apply without paths first
        app.source_var.set("D:/KeepCurrentPath")
        app.reuse_paths_var.set(False)
        app._apply_last_history()
        assert app.source_var.get() == "D:/KeepCurrentPath"
        assert app.preset_var.get() == "照片高速无损"
        assert app.resource_mode_var.get() == "极致性能"
        assert app._fidelity_mode() == "recognizable_standard"
        assert "显式有损缩容" in app.fidelity_notice_var.get()

        # Apply with paths
        app.reuse_paths_var.set(True)
        app._apply_last_history()
        assert app.source_var.get() == "E:/CamSrc"
        assert app.output_var.get() == "Z:/CamOut"

        # Switch footer modes between Visual and Detailed
        app._switch_footer_view("detail")
        assert app.footer_view_var.get() == "detail"
        assert app.detail_output.is_set()
        app._switch_footer_view("visual")
        assert app.footer_view_var.get() == "visual"
    finally:
        # Restore session-scoped gui_app defaults cleanly for sibling tests
        delete_user_preset(data_dir, "高压缩留证方案")
        app.fidelity_var.set(gui.FIDELITY_LABELS_BY_KEY["lossless"])
        app.resource_mode_var.set("平衡资源")
        app.preset_var.set("均衡推荐")
        app._preset_selected()
        app.source_var.set("")
        app.output_var.set("")
        app._refresh_reuse_catalog()


def test_cpu_monitor_hud_mode_and_sparkline_history_lifecycle(gui_app):
    app = gui_app
    merged = []
    win = cpu_monitor.CpuMonitorWindow(app, on_merge=lambda: merged.append(True), theme_name="电玩")
    try:
        win.withdraw()
        win.update_readings({
            "cpu_percent": 36.5,
            "cpu_temperature_c": 63.0,
            "cpu_frequency_mhz": 3700,
            "cpu_vid_v": 1.115,
            "coretemp_status": "available",
            "memory_used": 10 * 1024**3,
            "memory_total": 32 * 1024**3,
            "memory_available": 22 * 1024**3,
        })
        assert len(win._history_load) == 1
        assert "36.5%" in win.hud_primary_var.get()
        assert "63.0°C" in win.hud_primary_var.get()

        # Enter floating HUD mode, cycle opacity, then exit back to standard window
        win._enter_hud()
        assert win._hud_mode is True
        assert win.topmost_var.get() is True
        win._cycle_hud_alpha()
        assert win.hud_alpha_btn["text"] == "78%"
        win._exit_hud()
        assert win._hud_mode is False
        assert win.topmost_var.get() is False

        # Empty/invalid reading clears waveform history immediately
        win.update_readings({}, "传感器断开")
        assert win._history_load == []
        assert "CPU —%" in win.hud_primary_var.get()
    finally:
        win.destroy()
