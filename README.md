# ImageArchiver

**Windows x64 无损冷归档工具 · 2.7.2.8 · 本地源码档案**

把照片、视频和普通文件归档到可检查、可继续、可恢复的交付集合。源文件按原字节归档，恢复依靠路径、长度与 SHA-256 校验。可选元数据策略决定外部文件属性的保留范围。

[开始使用](docs/quickstart.md) · [运维知识库](docs/operations/index.md) · [构建与发布](docs/build.md) · [源码导览](docs/source-map.md) · [版本日志](CHANGELOG.md) · [目录树](docs/repository-tree.md)

| 能力 | 交付方式 |
| --- | --- |
| 分块归档 | 默认写入目录式 .iar，优先按 TAR → Precomp → SREP → 7-Zip 执行。每块独立逆向验证。 |
| 可信恢复 | 完整验证会逐块解码并比对 SHA-256。恢复后可独立比对源目录。保留旧单体及分卷的兼容路径。 |
| 资源控制 | 默认平衡模式。实际内存、空间压力和 I/O 竞争应通过样本试跑判断。 |
| Windows 界面 | 普通权限运行。双击 CPU 参数栏进入精简监控窗口，支持勾选或取消「始终置顶」。 |
| 可审计源码 | 交付使用的 Python 文件和已复核的 C# 桥接源码保留原字节，另有可迁移的构建入口和源文件清单。 |

## 本次归档

2.7.2.8 于 2026-11-22 构建并完成本地交付包核验。2026-11-23，维护者确认交付完成，报告图形界面打开后看起来完整合理。大型图片归档、负载与恢复的实机反馈计划在后续补充。详细证据和验收范围见[交付记录](provenance/delivery-2.7.2.8.json)与[版本沿革](docs/history.md)。

## 从源码开始

需要 Windows x64、带 Tcl/Tk 8.6 的 Python，以及单独获取并校验的 7-Zip、Precomp、SREP 后端。基线构建环境为 Python 3.13.5。

~~~powershell
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements-build.txt
& $py -m pip install -e . --no-deps
& $py -m image_archiver --version
~~~

版本命令应显示 **ImageArchiver 2.7.2.8**。继续按[快速上手](docs/quickstart.md)绑定工具、预检空间并执行五文件试跑。日常使用冻结包时，完整解压并保留两个 EXE 与同级的 _internal。

## 维护

- [架构和格式](docs/architecture.md)解释校验、批次提交、续作、兼容与传感器隔离。
- [测试与验收](docs/verification.md)区分合成测试、冻结测试、实机和数据规模。
- [故障与恢复](docs/operations/recovery.md)给出操作顺序、停止条件和证据保全。
- [贡献指南](CONTRIBUTING.md)说明本仓库如何保持可追溯。

## 许可与资料边界

本地 Git 库按开源项目常见结构整理，主项目公开许可尚待权利人选定。第三方程序、SDK、个人图标和旧发行包通过清单外置。公开发布前按[许可与分发范围](LICENSING.md)逐项核对。
