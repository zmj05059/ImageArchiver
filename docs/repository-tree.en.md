# Repository, delivery and build layouts

[简体中文](repository-tree.md) · **English**

## Original 2.7.2.8 source archive

This tree describes the archived source baseline. The current public branch also provides an English sibling (*.en.md) for each Chinese guide. Use `git ls-files` in your checkout for the current complete list.

~~~text
ImageArchiver/
├── docs/
│   ├── operations/
│   │   ├── deployment.md
│   │   ├── index.md
│   │   ├── monitoring.md
│   │   ├── recovery.md
│   │   ├── reliability.md
│   │   └── runbook.md
│   ├── architecture.md
│   ├── build.md
│   ├── history.md
│   ├── index.md
│   ├── quickstart.md
│   ├── repository-tree.md
│   ├── source-map.md
│   └── verification.md
├── hardware_probe/
│   ├── BackgroundHostLifecycle.cs
│   ├── BackgroundHostLifecycleSelfTest.cs
│   ├── CoreTempBackgroundBridge.cs
│   ├── CoreTempBridge.cs
│   ├── CoreTempBridgeSelfTest.cs
│   └── HardwareProbe.cs
├── history/
│   └── tests/
│       ├── test_app_icon_271.py
│       └── test_cpu_monitor.py
├── packaging/
│   ├── guards/
│   │   └── sitecustomize.py
│   ├── hooks/
│   │   ├── pre_find_module_path/
│   │   │   └── hook-tkinter.py
│   │   └── hook-_tkinter.py
│   ├── accept_frozen.py
│   ├── accept_real_dataset.py
│   ├── accept_real_dataset_142.py
│   ├── benchmark_142.py
│   ├── build_windows.py
│   ├── check_dashboard.py
│   ├── freeze_driver.py
│   ├── ImageArchiver.spec
│   ├── inspect_build.py
│   ├── requirements-windows.txt
│   ├── seal_final_release.py
│   ├── version_info.txt
│   └── version_info_gui.txt
├── provenance/
│   ├── candidate-files.json
│   ├── delivery-2.7.2.8.json
│   ├── optional-build-assets.json
│   ├── rebuild-smoke-result.json
│   ├── rebuild-static-result.json
│   ├── rebuild-verification.json
│   ├── source-inventory.json
│   └── verify_source.py
├── src/
│   └── image_archiver/
│       ├── __init__.py
│       ├── __main__.py
│       ├── app_icon.py
│       ├── archive_api.py
│       ├── atomic_json.py
│       ├── background_sensor.py
│       ├── block_scheduler.py
│       ├── cache_dialog.py
│       ├── chunked.py
│       ├── cli.py
│       ├── constants.py
│       ├── coretemp.py
│       ├── coretemp_plugin.py
│       ├── cpu_monitor.py
│       ├── errors.py
│       ├── gui.py
│       ├── gui_session.py
│       ├── hardware.py
│       ├── help_text.py
│       ├── inventory.py
│       ├── manifest.py
│       ├── ntfs.py
│       ├── operation.py
│       ├── operation_leases.py
│       ├── paths.py
│       ├── performance.py
│       ├── pipeline.py
│       ├── resource_mode.py
│       ├── runner.py
│       ├── safe_tar.py
│       ├── sensor_broker.py
│       ├── sensor_elevation.py
│       ├── similarity.py
│       ├── storage.py
│       ├── tools.py
│       ├── util.py
│       └── volumes.py
├── tests/
│   ├── conftest.py
│   ├── test_acceptance_harness_142.py
│   ├── test_atomic_json.py
│   ├── test_background_sensor.py
│   ├── test_benchmark_harness_142.py
│   ├── test_benchmark_harness_27.py
│   ├── test_blocks_141.py
│   ├── test_cache_dialog.py
│   ├── test_cli.py
│   ├── test_coretemp_142.py
│   ├── test_coretemp_plugin_271.py
│   ├── test_coretemp_startup_271.py
│   ├── test_cpu_monitor.py
│   ├── test_final_sealing.py
│   ├── test_frozen_27.py
│   ├── test_gui.py
│   ├── test_gui_reliability.py
│   ├── test_gui_sensor_status.py
│   ├── test_gui_session_isolation.py
│   ├── test_hardware.py
│   ├── test_hardware_cli_271.py
│   ├── test_integration.py
│   ├── test_inventory_paths.py
│   ├── test_legacy_resume_141.py
│   ├── test_manifest.py
│   ├── test_monitor_integration.py
│   ├── test_operation_leases.py
│   ├── test_operation_resource_27.py
│   ├── test_parallel_142.py
│   ├── test_performance.py
│   ├── test_real_acceptance_142.py
│   ├── test_real_acceptance_driver.py
│   ├── test_resource_mode_27.py
│   ├── test_runner_reliability.py
│   ├── test_safe_tar.py
│   ├── test_sensor_elevation.py
│   ├── test_sensor_reader_recovery.py
│   ├── test_sensor_recovery.py
│   ├── test_similarity.py
│   ├── test_tools_reliability.py
│   ├── test_ui_options_142.py
│   ├── test_ui_options_27.py
│   └── test_volumes_safety.py
├── tools/
│   └── tools.lock.json
├── .gitattributes
├── .gitignore
├── CHANGELOG.md
├── CONTRIBUTING.md
├── image_archiver_cli.py
├── image_archiver_gui.py
├── LICENSING.md
├── pyproject.toml
├── README.md
├── requirements-build.txt
└── THIRD_PARTY_NOTICES.md
~~~

## Original Windows delivery

The independent extraction of build `882b648fb405` matched all 1,189 files. The two executables share a single runtime directory. The [per-file inventory](../provenance/candidate-files.json) records relative paths, byte sizes and SHA-256 values.

~~~text
ImageArchiver-2.7.2.8/
├── ImageArchiver.exe
├── ImageArchiverGUI.exe
└── _internal/
    (runtime root files)                        74 files
    PIL                              6 files
    _tcl_data                      830 files
    _tk_data                       174 files
    packaging                        1 files
    pillow-12.3.0.dist-info          9 files
    psutil                           1 files
    tcl8                             5 files
    tools                           87 files

_internal/tools breakdown
        7zip                         3 files
        coretemp                    40 files
        coretemp-background         40 files
        precomp                      2 files
        srep                         1 files
        tools.lock.json              1 files
~~~

The original artifacts have separate records for inputs, CLI and GUI build logs, assembly, static checks, extraction and portable regression. [Delivery and ZIP digests](../provenance/delivery-2.7.2.8.json) · [Earlier artifacts](history.en.md)

## Portable rebuild output

The default rebuild includes the checked 7-Zip, Precomp and SREP backends. It uses a generic icon and omits the optional Core Temp components. Its output sits outside the source directory.

~~~text
<new output root>/
├── build-config.json
├── build.log
├── static-result.json
├── work/
│   └── ImageArchiver/
│       ├── Analysis-00.toc
│       ├── PYZ-00.pyz
│       ├── ImageArchiver.pkg
│       ├── ImageArchiverGUI.pkg
│       ├── EXE-00.toc
│       ├── EXE-01.toc
│       ├── COLLECT-00.toc
│       ├── warn-ImageArchiver.txt
│       └── xref-ImageArchiver.html
└── dist/
    └── ImageArchiver-2.7.2.8/
        ├── ImageArchiver.exe
        ├── ImageArchiverGUI.exe
        └── _internal/
            ├── _tcl_data/
            ├── _tk_data/
            ├── base_library.zip
            └── tools/
                ├── 7zip/
                ├── precomp/
                ├── srep/
                └── tools.lock.json
~~~

[Rebuild static receipt](../provenance/rebuild-static-result.json) · [Build procedure](build.en.md)
