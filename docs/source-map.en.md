# Annotated source map

[简体中文](source-map.md) · **English**

The delivered application files retain their original bytes. Use this map to trace an operation from the UI to durable storage; the [source inventory](../provenance/source-inventory.json) binds the archived code to its hashes.

## Commands, windows and operation boundaries

| File | Role and maintenance notes |
| --- | --- |
| [image_archiver_cli.py](../image_archiver_cli.py), [image_archiver_gui.py](../image_archiver_gui.py) | Frozen Windows entry points for CLI and GUI. The CLI also supports the frozen similarity-sort child process. |
| [__init__.py](../src/image_archiver/__init__.py), [__main__.py](../src/image_archiver/__main__.py) | Module version and python -m entry point. Keep pyproject.toml and both PE resources consistent when updating the version. |
| [cli.py](../src/image_archiver/cli.py) | build_parser and main define arguments, JSON output and exit behavior. |
| [gui.py](../src/image_archiver/gui.py) | ImageArchiverApp connects input, worker threads, events and monitoring. Follow _detach_monitor, _merge_monitor and _update_cpu_monitor. |
| [gui_session.py](../src/image_archiver/gui_session.py) | GuiSession manages per-window settings, session data and save conflicts. |
| [user_data.py](../src/image_archiver/user_data.py) | Named one-click presets, historical run ledger, and SHA-256-verified `.zip` export/import backups (`backup-manifest.json`). |
| [cache_dialog.py](../src/image_archiver/cache_dialog.py) | CacheDirectoryDialog orders cache roots, normalizes paths and shows volume hints. |
| [help_text.py](../src/image_archiver/help_text.py) | Explanations of GUI settings. Cross-check CLI help when format or restore semantics change. |
| [archive_api.py](../src/image_archiver/archive_api.py) | Shared pack_archive, verify_archive and restore_archive entry points declare access and select the engine. |
| [operation.py](../src/image_archiver/operation.py) | OperationContext carries cancellation, logs, phase events and progress. Writes must preserve checkpoints. |
| [operation_leases.py](../src/image_archiver/operation_leases.py) | PathClaim and OperationLease coordinate overlapping archive, work and restore paths across front ends. |
| [errors.py](../src/image_archiver/errors.py) | Exceptions retain path denial, integrity failure and tool-stage detail for callers. |
| [paths.py](../src/image_archiver/paths.py) | normalize_user_path and resolve_archive_output give pasted paths consistent CLI/GUI semantics. |

## Blocks, compatibility and restore integrity

| File | Role and maintenance notes |
| --- | --- |
| [chunked.py](../src/image_archiver/chunked.py) | pack_blocks and restore_blocks encode, reverse-verify, sync and publish .iar blocks. Restore reuses a segment after rechecking its SHA. |
| [recognizable.py](../src/image_archiver/recognizable.py) | Explicit opt-in `recognizable_*` space-first WebP/AVIF staging while keeping original source media read-only and recording dual SHA-256 ledgers. |
| [pipeline.py](../src/image_archiver/pipeline.py) | Monolithic compatibility pipeline and shared scan_source, verify_source_snapshot and compare_tree helpers. |
| [manifest.py](../src/image_archiver/manifest.py) | Manifest, entry and stream records define the SQLite schema. Preserve old archive readability on changes. |
| [volumes.py](../src/image_archiver/volumes.py) | Build, validate, number and reassemble legacy volumes using the descriptor to bind each part. |
| [inventory.py](../src/image_archiver/inventory.py) | allocation_bytes distinguishes logical and allocated space; write_delivery_report makes the delivery inventory readable. |
| [safe_tar.py](../src/image_archiver/safe_tar.py) | validate_tar_for_restore checks member paths and allowed member types before extraction. |
| [ntfs.py](../src/image_archiver/ntfs.py) | Windows access to ADS, DACLs, times and attributes. Validate named streams/reparse boundaries and record permission warnings. |
| [similarity.py](../src/image_archiver/similarity.py) | Bounded thumbnail and sorting worker. Sorting affects compression order; the manifest preserves names and original bytes. |
| [util.py](../src/image_archiver/util.py) | Shared hashing, atomic persistence, path handling and output synchronization. |
| [constants.py](../src/image_archiver/constants.py) | Tool, format and mode constants. Changes require read and write compatibility coverage. |

## Storage budgets and execution cost

| File | Role and maintenance notes |
| --- | --- |
| [block_scheduler.py](../src/image_archiver/block_scheduler.py) | worker_policy, reserve_batch and ordered_batch bound work and pending output before dispatch. The main writer consumes results in order. |
| [storage.py](../src/image_archiver/storage.py) | volume_key, scratch_budget and space_plan budget actual volumes, including readback and pending commits. |
| [performance.py](../src/image_archiver/performance.py) | PerformanceOptions, make_preset and LZMA2 storage/decoder estimates. |
| [resource_mode.py](../src/image_archiver/resource_mode.py) | ResourceModeController adjusts extreme-mode workers between batches. Balanced mode leaves interactive headroom. |
| [runner.py](../src/image_archiver/runner.py) | ProcessRunner executes tools, captures raw logs and checks cancellation and resources. |
| [tools.py](../src/image_archiver/tools.py) | Toolchain discovers, locks and validates backends. Source and frozen resource roots differ; callers can bind trusted paths explicitly. |

## Sensor sampling, the dashboard and native bridges

| File | Role and maintenance notes |
| --- | --- |
| [cpu_monitor.py](../src/image_archiver/cpu_monitor.py) | present_reading normalizes samples and renders unavailable fields as dashes. CpuMonitorWindow manages layout, focus and topmost state. |
| [hardware.py](../src/image_archiver/hardware.py) | HardwareSampler combines ordinary CPU/memory readings and optional sampling. The native probe is optional. |
| [coretemp_plugin.py](../src/image_archiver/coretemp_plugin.py) | parse_callback and CoreTempReader validate sample identity, generation and freshness. Startup is explicit. |
| [background_sensor.py](../src/image_archiver/background_sensor.py) | start_background_sensor, refresh_background_attachment and release_background_sensor implement authorization and attachment lifecycle. |
| [sensor_broker.py](../src/image_archiver/sensor_broker.py) | SensorClient and active_record manage generations and leases for a user/session. request_recovery verifies shutdown conditions. |
| [atomic_json.py](../src/image_archiver/atomic_json.py) | Bounded reads with delete-sharing and replacement writes for atomic Windows sensor snapshots. |
| [sensor_elevation.py](../src/image_archiver/sensor_elevation.py) | launch_elevated_sensor wraps explicit product requests for Windows consent and cancellation. |
| [coretemp.py](../src/image_archiver/coretemp.py) | Legacy reader adapter. The GUI primarily uses the managed callback chain. |
| [app_icon.py](../src/image_archiver/app_icon.py) | Icon discovery and fallback. The generic build omits the original custom ICO. |
| [BackgroundHostLifecycle.cs](../hardware_probe/BackgroundHostLifecycle.cs), [CoreTempBackgroundBridge.cs](../hardware_probe/CoreTempBackgroundBridge.cs) | Lifecycle and SDK callback bridge for Start generations, state publication, leases and normal closure of owned windows. |
| [BackgroundHostLifecycleSelfTest.cs](../hardware_probe/BackgroundHostLifecycleSelfTest.cs) | Controlled lifecycle self-tests. Keep simulated findings separate from live observations. |
| [CoreTempBridge.cs](../hardware_probe/CoreTempBridge.cs), [CoreTempBridgeSelfTest.cs](../hardware_probe/CoreTempBridgeSelfTest.cs) | Foreground compatibility bridge and its self-test. |
| [HardwareProbe.cs](../hardware_probe/HardwareProbe.cs) | Historical probe. LibreHardwareMonitor stays disabled in the default configuration. |

## Build and test entry points

[Tests](../tests/) contains the project suites and a runnable dashboard test with repository-relative imports. The isolated runner selects three modules. [Historical tests](../history/tests/) preserve the original copies.

[build_windows.py](../packaging/build_windows.py) accepts the exact backend set, creates a fresh output and verifies it. The [PyInstaller spec](../packaging/ImageArchiver.spec) freezes the two entry points; [inspect_build.py](../packaging/inspect_build.py) records static evidence. [accept_frozen.py](../packaging/accept_frozen.py) and [seal_final_release.py](../packaging/seal_final_release.py) preserve historical QA contracts. Follow the [current build procedure](build.en.md) for this release. [verify_source.py](../provenance/verify_source.py) authenticates the original inventory and relocated test. Track later maintenance against a new baseline.
