# 源码注解与维护入口

**简体中文** · [English](source-map.en.md)

应用源码按已交付构建的字节保留。下面的索引记录阅读顺序、职责与维护接口。每个模块可点击进入实现，源文件身份可用[完整清单](../provenance/source-inventory.json)核对。

## 命令、窗口和操作边界

| 文件 | 代码注解 |
| --- | --- |
| [image_archiver_cli.py](../image_archiver_cli.py)、[image_archiver_gui.py](../image_archiver_gui.py) | 两个 Windows 冻结入口。分别进入 CLI 与 GUI，CLI 入口兼容冻结时相似排序子进程。 |
| [__init__.py](../src/image_archiver/__init__.py)、[__main__.py](../src/image_archiver/__main__.py) | 模块版本与 `python -m image_archiver` 的转接。改版本需同时校对 `pyproject.toml` 和两份 PE 资源。 |
| [cli.py](../src/image_archiver/cli.py) | `build_parser`、`main`。负责 CLI 参数、常用选项、结构化 JSON 与错误退出。 |
| [gui.py](../src/image_archiver/gui.py) | `ImageArchiverApp` 绑定图形输入、作业线程、事件和仪表窗。定位脱离与合并时查 `_detach_monitor`、`_merge_monitor` 和 `_update_cpu_monitor`。 |
| [gui_session.py](../src/image_archiver/gui_session.py) | `GuiSession` 处理窗口设置和按窗口的会话数据，保存结果可提供冲突与错误信息。 |
| [user_data.py](../src/image_archiver/user_data.py) | 自定义一键预设、历史运行关键数据账本，以及带 `backup-manifest.json` 逐文件 SHA-256 校验的 `.zip` 备份导出与合并导入。 |
| [cache_dialog.py](../src/image_archiver/cache_dialog.py) | `CacheDirectoryDialog` 提供缓存池次序编辑、路径归一化和卷提示。 |
| [help_text.py](../src/image_archiver/help_text.py) | GUI 参数解释。涉及格式或恢复语义的改动同时核对命令行帮助。 |
| [archive_api.py](../src/image_archiver/archive_api.py) | `pack_archive`、`verify_archive`、`restore_archive` 是共用入口，声明读写范围，选择分块或兼容引擎。 |
| [operation.py](../src/image_archiver/operation.py) | `OperationContext` 管取消、日志、阶段事件与运行反馈。写入步骤需响应取消并维护断点。 |
| [operation_leases.py](../src/image_archiver/operation_leases.py) | `PathClaim`、`OperationLease` 协调 GUI 和 CLI 对归档、恢复及工作路径的重叠访问。 |
| [errors.py](../src/image_archiver/errors.py) | 层内异常类别。把路径拒绝、完整性失败和工具阶段错误保留给调用端。 |
| [paths.py](../src/image_archiver/paths.py) | `normalize_user_path` 与 `resolve_archive_output` 统一终端和界面对粘贴路径的解释。 |

## 分块、兼容模式和恢复完整性

| 文件 | 代码注解 |
| --- | --- |
| [chunked.py](../src/image_archiver/chunked.py) | `pack_blocks`、`restore_blocks` 负责 .iar 分块、逆向验证、落盘和发布。恢复段只有回读 SHA 通过才复用。 |
| [recognizable.py](../src/image_archiver/recognizable.py) | 显式可选的 `recognizable_*` 高压缩可辨识图像暂存转换（WebP / AVIF），保证原件 100% 只读并生成双 SHA-256 审计账本。 |
| [pipeline.py](../src/image_archiver/pipeline.py) | 原单体兼容链，含 `scan_source`、`verify_source_snapshot`、`compare_tree` 等复用环节。 |
| [manifest.py](../src/image_archiver/manifest.py) | `Manifest` 与条目、流记录管理 SQLite schema。兼容修改优先考虑旧包可读和可校验。 |
| [volumes.py](../src/image_archiver/volumes.py) | 旧单体分卷构建、完整成员与编号检查、重组。描述符绑定每卷内容。 |
| [inventory.py](../src/image_archiver/inventory.py) | `allocation_bytes` 区分文件逻辑与分配量。`write_delivery_report` 生成可读交付目录。 |
| [safe_tar.py](../src/image_archiver/safe_tar.py) | `validate_tar_for_restore` 在解包前限制 TAR 路径和受支持成员。 |
| [ntfs.py](../src/image_archiver/ntfs.py) | ADS、DACL、文件时间和属性的 Windows API 封装。命名流和重解析点要按边界检查，恢复权限失败要留警告。 |
| [similarity.py](../src/image_archiver/similarity.py) | 有界缩略图和排序 worker。排序只作为压缩建议，文件字节及名称由清单保真。 |
| [util.py](../src/image_archiver/util.py) | SHA、原子持久化、路径、输出同步等复用基础能力。 |
| [constants.py](../src/image_archiver/constants.py) | 工具、格式和模式常量。改变格式值需有读写两端兼容用例。 |

## 可用空间与运行成本

| 文件 | 代码注解 |
| --- | --- |
| [block_scheduler.py](../src/image_archiver/block_scheduler.py) | `worker_policy`、`reserve_batch`、`ordered_batch`。分配阶段之前约束资源和待提交空间，主线程按序处理结果。 |
| [storage.py](../src/image_archiver/storage.py) | `volume_key`、`scratch_budget`、`space_plan`。预算按实际卷，设计算上回读和待提交占用。 |
| [performance.py](../src/image_archiver/performance.py) | `PerformanceOptions`、`make_preset` 及 LZMA2 存储和恢复估算。 |
| [resource_mode.py](../src/image_archiver/resource_mode.py) | `ResourceModeController` 在批次间依据压力调整极致模式并发，默认平衡留交互余量。 |
| [runner.py](../src/image_archiver/runner.py) | `ProcessRunner` 运行压缩后端、收集原始日志、检查取消和资源。 |
| [tools.py](../src/image_archiver/tools.py) | `Toolchain` 和工具发现、锁与版本验证。源码与冻结资源根不同，调用方可用受信路径显式绑定。 |

## 传感器、仪表窗和原生桥

| 文件 | 代码注解 |
| --- | --- |
| [cpu_monitor.py](../src/image_archiver/cpu_monitor.py) | `present_reading` 把采样规范化，过期/无效字段显示破折号。`CpuMonitorWindow` 管窗口布局、状态、前置和置顶。 |
| [hardware.py](../src/image_archiver/hardware.py) | `HardwareSampler` 组合普通 CPU、内存信息及可选采样。原生探针默认不作为生产包强依赖。 |
| [coretemp_plugin.py](../src/image_archiver/coretemp_plugin.py) | `parse_callback`、`CoreTempReader` 夯实样本身份、代次与时效。启动只沿明确的入口，必要时读取已验证的新代次。 |
| [background_sensor.py](../src/image_archiver/background_sensor.py) | `start_background_sensor`、`refresh_background_attachment`、`release_background_sensor` 管用户授权回调及附着状态。 |
| [sensor_broker.py](../src/image_archiver/sensor_broker.py) | `SensorClient` 与 `active_record` 管当前用户/会话的代次和租约。`request_recovery` 明确旧代可退出条件。 |
| [atomic_json.py](../src/image_archiver/atomic_json.py) | 对传感器原子快照做有界、共享删除读取和 Windows 替换写入。 |
| [sensor_elevation.py](../src/image_archiver/sensor_elevation.py) | `launch_elevated_sensor` 封装产品明确请求的 Windows 授权及取消结果。 |
| [coretemp.py](../src/image_archiver/coretemp.py) | 归档中保留的传统读取适配。当前 GUI 后台以托管回调链路为主。 |
| [app_icon.py](../src/image_archiver/app_icon.py) | 图标位置及回退。默认本地源码构建不带原专用 ICO。 |
| [BackgroundHostLifecycle.cs](../hardware_probe/BackgroundHostLifecycle.cs)、[CoreTempBackgroundBridge.cs](../hardware_probe/CoreTempBackgroundBridge.cs) | 后台生命周期及 SDK 回调桥。处理 Start 代次、状态发布、客户租约及自有窗口关闭。 |
| [BackgroundHostLifecycleSelfTest.cs](../hardware_probe/BackgroundHostLifecycleSelfTest.cs) | 受控生命周期自检，历史平台证据与实机观察分别存档。 |
| [CoreTempBridge.cs](../hardware_probe/CoreTempBridge.cs)、[CoreTempBridgeSelfTest.cs](../hardware_probe/CoreTempBridgeSelfTest.cs) | 前台兼容桥与自检。 |
| [HardwareProbe.cs](../hardware_probe/HardwareProbe.cs) | 历史探针源码。默认配置保持 LibreHardwareMonitor 关闭。 |

## 从测试和构建找入口

- [tests](../tests/) 保留原测试，新增仓库相对路径的可执行仪表窗用例。隔离入口选 3 个模块，原始仪表窗用例在[历史测试](../history/tests/)保真归档。
- [packaging/build_windows.py](../packaging/build_windows.py) 读入精确后端、创建独立输出并在事后核对。配套 [spec](../packaging/ImageArchiver.spec) 管冻结、[inspect_build.py](../packaging/inspect_build.py) 管静态证据。
- [packaging/accept_frozen.py](../packaging/accept_frozen.py)、[packaging/seal_final_release.py](../packaging/seal_final_release.py) 是既有 QA 参考实现，保留其原版本契约和行为。2.7.2.8 源码构建与发布使用[当前步骤](build.md)。
- [provenance/verify_source.py](../provenance/verify_source.py) 查原始归档文件和迁移用例的 SHA。它用于基线审计，维护变更需建立独立基线。
