# 源码与构建目录树

**简体中文** · [English](repository-tree.en.md)

## 本地源码仓库

下面列出归档时实际保存的文件。当前维护分支还为每页文档提供对应的 .en.md 英文版。可用 git ls-files 查看当前完整列表。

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

## 2.7.2.8 原交付

构建 882b648fb405 的 ZIP 校验对应 1,189 个文件。这里按运行时直接子树归纳，文件级相对路径、长度与 SHA-256 见[完整成员清单](../provenance/candidate-files.json)。程序及第三方二进制由原交付记录保管。

~~~text
ImageArchiver-2.7.2.8/
├── ImageArchiver.exe
├── ImageArchiverGUI.exe
└── _internal/
    (运行时根文件)                        74 文件
    PIL                              6 文件
    _tcl_data                      830 文件
    _tk_data                       174 文件
    packaging                        1 文件
    pillow-12.3.0.dist-info          9 文件
    psutil                           1 文件
    tcl8                             5 文件
    tools                           87 文件

_internal/tools 细分
        7zip                         3 文件
        coretemp                    40 文件
        coretemp-background         40 文件
        precomp                      2 文件
        srep                         1 文件
        tools.lock.json              1 文件
~~~

跨版本保管路径见[版本沿革](history.md)，原 ZIP 摘要和原构建输入摘要见[交付记录](../provenance/delivery-2.7.2.8.json)。原构建记录将 inputs、CLI/GUI 日志、assembly、candidate-static、解包和便携回归分别保存。

## 本库新增构建入口的实际输出

下面是通过静态审查的本地重建结构。默认配置携带已核对的 7-Zip、Precomp、SREP，无原专用图标或可选 Core Temp 组件。生成目录位于源码树之外。

~~~text
<新输出根>/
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

完整重建成员及 PE、模块记录见[静态收据](../provenance/rebuild-static-result.json)。[构建过程](build.md)解释两种出包的依据与依赖。
