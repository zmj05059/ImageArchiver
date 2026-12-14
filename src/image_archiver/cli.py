from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .errors import ImageArchiverError
from .operation import OperationContext
from .performance import DICTIONARY_SIZES_MB, PerformanceOptions, SREP_ACCELERATORS, make_preset, parse_size
from .recognizable import FIDELITY_PROFILES
from .paths import normalize_user_path, resolve_archive_output
from .archive_api import (
    PackOptions,
    benchmark_source,
    default_benchmark_work_root,
    default_work_root,
    inspect_archive,
    normalize_output,
    pack_archive,
    restore_archive,
    verify_archive,
)
from .tools import Toolchain, discover_toolchain
from .util import format_bytes


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--work-dir", type=Path, help="ASCII-only high-capacity work directory")
    parser.add_argument("--7z", dest="seven_zip", type=Path, help="Override 7z.exe path")
    parser.add_argument("--precomp", type=Path, help="Override precomp.exe path")
    parser.add_argument("--srep", type=Path, help="Override srep64.exe path")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    return parser


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="ImageArchiver",
        description="Lossless cold archiver: TAR -> Precomp -> SREP -> 7-Zip",
    )
    parser.add_argument("--version", action="version", version=f"ImageArchiver {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("gui", help="Launch the graphical interface")

    hardware = subparsers.add_parser("hardware-status", help="Read hardware JSON; Core Temp callbacks belong to this command only, not another GUI/CLI session")
    hardware.set_defaults(json=True)
    hardware.add_argument("--json", action="store_true", help="JSON is always used for hardware status")
    hardware.add_argument("--start-coretemp", action="store_true", help="Explicitly start bundled Core Temp using current administrator rights; never request elevation")
    hardware.add_argument("--wait-seconds", type=_arg_wait_seconds, default=0.0,
                          help="Wait up to 0..30 seconds for valid Core Temp callback readings (default: one immediate sample)")

    pack = subparsers.add_parser("pack", parents=[common], help="Create and fully verify an archive")
    pack.add_argument("source", type=Path, nargs="?", help="Source directory")
    pack.add_argument("output", type=Path, nargs="?", help="Output directory, or explicit .7z filename; directory mode uses the source name")
    pack.add_argument("--resume-job", type=Path, help="Resume a preserved job directory using its saved compression/resource settings")
    pack.add_argument(
        "--ntfs-metadata",
        choices=["none", "ads", "full"],
        default="none",
        help="none, ADS only, or ADS plus DACL (timestamps/attributes are always preserved)",
    )
    pack.add_argument(
        "--include-zone-identifier",
        action="store_true",
        help="Include Zone.Identifier alternate streams (excluded by default)",
    )
    pack.add_argument("--no-full-verify", action="store_true", help="Skip the full reverse-chain SHA-256 test")
    pack.add_argument("--keep-work", action="store_true", help="Keep the completed job and intermediates")
    pack.add_argument("--overwrite", action="store_true", help="Atomically replace an existing output after verification")
    _add_pack_performance_options(pack)
    pack.add_argument("--legacy-monolithic", action="store_true", help="Write legacy monolithic .7z instead of bounded .iar directory set")
    pack.add_argument("--chunk-size", type=_arg_size, default=512*1024*1024, help="Raw block target, default 512m; may shrink after space preflight")
    pack.add_argument("--cache-dir", type=Path, action="append", default=[], help="Priority-ordered cache directory; repeat for multiple volumes")
    pack.add_argument("--similarity-order", action="store_true", help="Advisory bounded perceptual ordering, never rename or alter originals")
    _add_resource_options(pack)
    pack.add_argument("--metadata-policy", choices=["basic", "minimal"], default="basic", help="Minimal skips auxiliary catalogue and restored filesystem metadata; bytes, filenames and SHA-256 remain mandatory")
    pack.add_argument("--media-policy", choices=["mixed", "separate"], default="mixed", help="Separate routes video bytes to independent TAR/7z blocks; no video transcoding or image re-encoding")
    pack.add_argument("--fidelity-mode", choices=list(FIDELITY_PROFILES), default="lossless",
                      help="Default lossless preserves exact bytes; recognizable_* explicitly transcodes raster images into space-saving WebP/AVIF copies while leaving originals untouched")
    pack.add_argument("--plan", action="store_true", help="Forecast block-mode space without packing")
    pack.add_argument(
        "--volume-size",
        type=_arg_size,
        default=0,
        metavar="SIZE",
        help="Split the verified delivery into volumes, for example 2g or 700m",
    )

    verify = subparsers.add_parser("verify", parents=[common], help="Verify archive/container integrity")
    verify.add_argument("archive", type=Path)
    verify.add_argument("--full", action="store_true", help="Reverse the complete chain and verify every SHA-256")
    verify.add_argument("--memory-budget-mb", type=int, default=0, help="SREP restoration memory policy (0=automatic)")
    _add_resource_options(verify)

    restore = subparsers.add_parser("restore", parents=[common], help="Restore and verify an archive")
    restore.add_argument("archive", type=Path)
    restore.add_argument("destination", type=Path)
    restore.add_argument("--restore-ads", action="store_true", help="Restore archived NTFS alternate data streams")
    restore.add_argument("--restore-acl", action="store_true", help="Restore archived NTFS DACLs")
    restore.add_argument(
        "--full",
        action="store_true",
        help="Accepted for compatibility; restore always performs full SHA-256 verification",
    )
    restore.add_argument("--memory-budget-mb", type=int, default=0, help="SREP restoration memory policy (0=automatic)")
    _add_resource_options(restore)
    restore.add_argument("--metadata-policy", choices=["archive", "basic", "minimal"], default="archive", help="Follow archive policy by default; minimal restores bytes and paths but not filesystem timestamps/attributes/ADS/ACL")

    inspect = subparsers.add_parser("inspect", parents=[common], help="Show manifest contents without restoring payload")
    inspect.add_argument("archive", type=Path)

    benchmark = subparsers.add_parser("benchmark", parents=[common], help="Compare four pipeline variants")
    benchmark.add_argument("source", type=Path)
    benchmark.add_argument("output_dir", type=Path)
    _add_pack_performance_options(benchmark)

    user_backup = subparsers.add_parser("user-backup", help="Export, verify, or import user preferences, presets and run history")
    user_backup.add_argument("backup_action", choices=["export", "verify", "import"])
    user_backup.add_argument("backup_file", type=Path, help="Target or source .zip backup package")
    user_backup.add_argument("--data-dir", type=Path, help="Override user settings directory (defaults to LOCALAPPDATA/ImageArchiver)")
    user_backup.add_argument("--replace", action="store_true", help="Replace existing history/presets instead of merging on import")
    user_backup.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    return parser


def _arg_size(value: str) -> int:
    try:
        return parse_size(value)
    except ImageArchiverError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _arg_wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("wait-seconds must be a finite number from 0 to 30") from exc
    if not math.isfinite(seconds) or not 0 <= seconds <= 30:
        raise argparse.ArgumentTypeError("wait-seconds must be a finite number from 0 to 30")
    return seconds


def _hardware_status(args: argparse.Namespace) -> dict[str, Any]:
    from . import coretemp_plugin
    from .hardware import HardwareSampler

    required = {"coretemp_temperature_c": (-20, 150), "cpu_vid_v": (0.05, 5),
                "cpu_frequency_mhz": (1, 20000)}
    result: dict[str, Any] = {
        "ok": False, "reason": "coretemp_readings_unavailable",
        "is_administrator": coretemp_plugin.is_administrator(),
        "launch": {"status": "not_requested"}, "sample": None,
        "missing_fields": list(required), "wait_seconds": args.wait_seconds,
        "waited_seconds": 0.0,
        "read_scope": "current_process_coretemp_session_only",
        "session_note": "A fresh command cannot attach to another GUI or earlier CLI sensor session. Use --start-coretemp for this command; close its companion normally after inspection.",
    }
    if args.start_coretemp:
        if not result["is_administrator"]:
            result.update(reason="administrator_required",
                          message="Starting bundled Core Temp requires administrator rights; no elevation was requested.",
                          launch={"status": "requires_elevation"})
            return result
        try:
            result["launch"] = coretemp_plugin.start_coretemp()
        except Exception as exc:
            result["launch"] = {"status": "error", "message": str(exc)}
        if result["launch"].get("status") not in ("started", "already_started"):
            result.update(reason="coretemp_launch_failed",
                          message="Bundled Core Temp did not start: " + str(result["launch"].get("message", result["launch"].get("status"))))
            return result

    sampler = None
    started = time.monotonic()
    deadline = started + args.wait_seconds
    try:
        sampler = HardwareSampler(enabled=True, enable_lhm=False)
        first = True
        while first or time.monotonic() < deadline:
            first = False
            sample = sampler.sample()
            if not isinstance(sample, dict):
                raise ValueError("Hardware sampler returned an invalid result")
            result["sample"] = sample
            result["missing_fields"] = [key for key, (low, high) in required.items()
                if (isinstance(sample.get(key), bool) or not isinstance(sample.get(key), (int, float))
                    or not low <= sample[key] <= high or not math.isfinite(sample[key]))]
            if sample.get("coretemp_status") == "available" and not result["missing_fields"]:
                result.update(ok=True, reason="coretemp_readings_available",
                              message="Valid Core Temp temperature, VID and frequency received; VID is requested voltage, not measured Vcore.")
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
        if not result["ok"]:
            result["message"] = ("Valid Core Temp temperature, VID and frequency were not all available; "
                + "status=" + str(result["sample"].get("coretemp_status", "unavailable"))
                + "; missing or invalid: " + (", ".join(result["missing_fields"]) or "none")
                + "; " + str(result["sample"].get("coretemp_message", "No valid plug-in callback")))
    except Exception as exc:
        result.update(reason="sensor_sample_failed", message="Hardware sampling failed: " + str(exc))
    finally:
        result["waited_seconds"] = round(max(0.0, time.monotonic() - started), 3)
        if sampler is not None:
            # Releases this sampler's read-only helpers; Core Temp is not owned by it.
            sampler.close()
    return result


def _add_resource_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--resource-mode", choices=["balanced", "extreme"], default="balanced",
                        help="Independent resource scheduling; does not change compression settings. Extreme is block-format only")
    parser.add_argument("--block-workers", type=int, choices=range(0, 9), default=None,
                        help="0=mode-aware automatic, 1..8=upper bound. Omitted: balanced=1, extreme=automatic; extreme automatic is capped at 6")


def _block_workers_from_args(args: argparse.Namespace) -> int:
    if args.block_workers is not None:
        return args.block_workers
    return 0 if args.resource_mode == "extreme" else 1


def _add_pack_performance_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preset", choices=["auto", "photo_lossless", "extreme_storage", "fast", "fast_restore", "compatible", "store_outer", "custom"], default="auto", help="Hardware-aware starting point; photo_lossless accelerates bit-exact JPEG archiving; store_outer retains preprocessing but stores the outer payload")
    parser.add_argument("--cpu-threads", type=int, default=None, help="7-Zip CPU threads (0=automatic)")
    parser.add_argument("--memory-budget-mb", type=int, default=None, help="Memory policy in MiB, not a hard cap (0=automatic)")
    parser.add_argument(
        "--dictionary-mb",
        type=int,
        choices=[0, *DICTIONARY_SIZES_MB],
        default=None,
        help="7-Zip LZMA2 dictionary in MiB (0=automatic)",
    )
    parser.add_argument("--compression-level", type=int, choices=range(0, 10), default=None, help="0=store outer payload without LZMA2; 1..9=compress")
    parser.add_argument("--no-solid", action="store_true", default=None, help="Disable 7-Zip solid mode")
    intense = parser.add_mutually_exclusive_group()
    intense.add_argument("--no-precomp-intense", dest="precomp_intense", action="store_false", default=None, help="Disable Precomp intense scan")
    intense.add_argument("--precomp-intense", dest="precomp_intense", action="store_true", help="Enable the slower Precomp intense scan")
    parser.add_argument("--srep-accelerator", type=int, choices=SREP_ACCELERATORS, default=None)


def _performance_from_args(args: argparse.Namespace) -> PerformanceOptions:
    values = make_preset(getattr(args, "preset", "auto")).as_dict()
    for key in ("cpu_threads", "memory_budget_mb", "dictionary_mb", "compression_level", "precomp_intense", "srep_accelerator"):
        value = getattr(args, key, None)
        if value is not None:
            values[key] = value
    if getattr(args, "no_solid", None):
        values["solid"] = False
    return PerformanceOptions(**values)


def _toolchain(args: argparse.Namespace) -> Toolchain:
    chain = discover_toolchain(
        seven_zip=args.seven_zip,
        precomp=args.precomp,
        srep=args.srep,
    )
    if not args.json:
        print(
            f"Backends: 7-Zip {chain.seven_zip.version} {chain.seven_zip.architecture}; "
            f"Precomp {chain.precomp.version} {chain.precomp.architecture}; "
            f"SREP {chain.srep.version} {chain.srep.architecture}",
            flush=True,
        )
    return chain


def _print_result(value: dict[str, Any], as_json: bool) -> None:
    if as_json:
        # ASCII escapes keep machine-readable output intact in Windows PowerShell
        # regardless of the active OEM/console code page.
        print(json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True))
        return
    if "archive" in value and "sha256" in value:
        if value.get("archive"):
            print(f"Archive: {value['archive']}")
        if value.get("volume_descriptor"):
            print(f"Volume descriptor: {value['volume_descriptor']}")
            print(f"Volumes: {len(value.get('volumes', []))}")
        print(f"Size: {format_bytes(value['bytes'])}")
        print(f"SHA-256: {value['sha256']}")
        print(f"Full round-trip verification: {'yes' if value['full_verify'] else 'no'}")
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _work_for(args: argparse.Namespace, anchor: Path, *, benchmark: bool = False) -> Path:
    default = default_benchmark_work_root if benchmark else default_work_root
    root = normalize_user_path(args.work_dir) if args.work_dir else default(anchor)
    # Admission owns creation; keep lexical aliases visible to its reparse check.
    return root


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "hardware-status":
        return _hardware_status(args)
    if args.command == "user-backup":
        import os
        from .user_data import export_user_backup, import_user_backup, verify_user_backup
        data_dir = (
            normalize_user_path(args.data_dir)
            if args.data_dir
            else Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ImageArchiver"
        )
        if args.backup_action == "export":
            return export_user_backup(data_dir, normalize_user_path(args.backup_file))
        if args.backup_action == "verify":
            return verify_user_backup(normalize_user_path(args.backup_file))
        return import_user_backup(data_dir, normalize_user_path(args.backup_file), merge=not args.replace)
    chain = _toolchain(args)
    context = OperationContext(echo=not args.json)
    if args.command == "pack":
        if args.resume_job is None and (args.source is None or args.output is None):
            raise ImageArchiverError("pack requires SOURCE and OUTPUT, or --resume-job JOB_DIRECTORY")
        output_anchor = resolve_archive_output(args.source, args.output) if args.output and args.source else args.resume_job
        if args.plan:
            if args.resume_job or args.legacy_monolithic:
                raise ImageArchiverError("--plan requires source/output in block mode")
            from .chunked import preview_plan
            work = normalize_user_path(args.work_dir) if args.work_dir else default_work_root(output_anchor)
            return preview_plan(args.source, args.output, [work, *args.cache_dir], args.chunk_size, context,
                                block_workers=_block_workers_from_args(args), performance=_performance_from_args(args),
                                resource_mode=args.resource_mode)
        if args.resume_job:
            roots = [normalize_user_path(args.work_dir), *args.cache_dir] if args.work_dir else (args.cache_dir or None)
            return pack_archive(toolchain=chain, resume_job=args.resume_job, context=context, cache_roots=roots)
        work = _work_for(args, output_anchor)
        performance = _performance_from_args(args)
        performance.validate()
        return pack_archive(
            toolchain=chain,
            source=args.source,
            output=args.output,
            work_root=work,
            options=PackOptions(
                ntfs_metadata=args.ntfs_metadata,
                include_zone_identifier=args.include_zone_identifier,
                full_verify=not args.no_full_verify,
                keep_work=args.keep_work,
                overwrite=args.overwrite,
                **performance.as_dict(),
                volume_size_bytes=args.volume_size,
                archive_mode="legacy" if args.legacy_monolithic else "blocks",
                chunk_size_bytes=args.chunk_size,
                cache_roots=tuple(str(p) for p in [work, *args.cache_dir]) if args.cache_dir else (),
                similarity_order=args.similarity_order,
                block_workers=_block_workers_from_args(args),
                resource_mode=args.resource_mode,
                metadata_policy=args.metadata_policy,
                media_policy=args.media_policy,
                fidelity_mode=getattr(args, "fidelity_mode", "lossless"),
            ),
            resume_job=args.resume_job,
            context=context,
            cache_roots=[work, *args.cache_dir] if args.resume_job and args.cache_dir else None,
        )
    if args.command == "verify":
        performance = PerformanceOptions(cpu_threads=1, dictionary_mb=8, memory_budget_mb=args.memory_budget_mb)
        performance.validate()
        return verify_archive(
            chain,
            args.archive,
            _work_for(args, args.archive),
            full=args.full,
            performance=performance,
            context=context,
            block_workers=_block_workers_from_args(args),
            resource_mode=args.resource_mode,
        )
    if args.command == "restore":
        performance = PerformanceOptions(cpu_threads=1, dictionary_mb=8, memory_budget_mb=args.memory_budget_mb)
        performance.validate()
        return restore_archive(
            chain,
            args.archive,
            args.destination,
            _work_for(args, args.archive),
            restore_ads=args.restore_ads,
            restore_acl=args.restore_acl,
            performance=performance,
            context=context,
            block_workers=_block_workers_from_args(args),
            resource_mode=args.resource_mode,
            metadata_policy=args.metadata_policy,
        )
    if args.command == "inspect":
        return inspect_archive(chain, args.archive, _work_for(args, args.archive), context=context)
    if args.command == "benchmark":
        performance = _performance_from_args(args)
        performance.validate()
        return benchmark_source(
            chain,
            args.source,
            args.output_dir,
            _work_for(args, args.output_dir, benchmark=True),
            performance=performance,
            context=context,
        )
    raise AssertionError(args.command)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--similarity-worker"]:
        from .similarity import worker_main
        return worker_main()
    commands = {"pack", "verify", "restore", "inspect", "benchmark", "gui", "hardware-status", "user-backup"}
    if len(argv) >= 2 and not argv[0].startswith("-") and argv[0] not in commands:
        argv.insert(0, "pack")
    if argv and argv[0] == "gui":
        from .gui import main as gui_main

        return gui_main()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = _run(args)
        _print_result(result, args.json)
        if args.command == "hardware-status" and not result["ok"]:
            return 2
        return 0
    except ImageArchiverError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True), file=sys.stderr)
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ERROR: interrupted by user", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
