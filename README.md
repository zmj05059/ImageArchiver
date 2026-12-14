# ImageArchiver

**简体中文** · [English](README.en.md)

ImageArchiver 是一款用于 Windows x64 的无损冷归档工具，适合需要长期保存和定期验证的照片、视频与文件目录。它将输入拆成可独立校验的数据块，记录恢复所需的路径、长度和 SHA-256。归档中断后可以从已提交的块续作；取回时可以逐块解码，再将恢复目录与原件独立比对。

[快速上手](docs/quickstart.md) · [构建说明](docs/build.md) · [生产运维手册](docs/operations/index.md) · [完整文档索引](docs/index.md) · [安全报告](SECURITY.md)

**最新构建 `2.7.2.8-20261214`**　在 `2.7.2.8` 基线上新增「照片高速无损 (`photo_lossless`)」预设、显式可选的三档「高压缩可辨识 (`recognizable_*`)」缩容策略（附带原件/转换件双 SHA-256 审计账本）、历史配置与自定义预设一键复用、可视化 / 详细信息双模运行面板、用户偏好与历史关键数据校验备份包（`.zip`），以及无卡顿防抖排版引擎与带实时波形曲线的**精简悬浮 HUD 性能监视窗**。历史原版 `2.7.2.8` 可见[版本页与源码下载](https://github.com/zmj05059/ImageArchiver/releases/tag/v2.7.2.8)及[原版交付收据](provenance/delivery-2.7.2.8.json)。需要自行编译 EXE 时请从[Windows 构建指南](docs/build.md)开始。项目源码许可与第三方组件分发范围列在[许可说明](LICENSING.md)中。

## 选择入口

| 我想做什么 | 从这里开始 |
| --- | --- |
| 第一次归档，确认能恢复 | [用五个生成文件走完预检、归档、验证、恢复和独立比对](docs/quickstart.md) |
| 用 Windows 界面运行 | 已有原版交付包时完整解压，保留两个 EXE 和同级的 `_internal`，打开 `ImageArchiverGUI.exe`。双击 CPU 参数栏可打开独立监控窗，勾选「始终置顶」即可边工作边观察。 |
| 调整空间、内存和并发 | [部署和容量准备](docs/operations/deployment.md) · [负载与监控](docs/operations/monitoring.md) |
| 接手中断的作业，或演练从副本恢复 | [故障与断点恢复](docs/operations/recovery.md) · [备份、升级与回滚](docs/operations/reliability.md) |
| 阅读或修改实现 | [格式与架构](docs/architecture.md) · [源码导览](docs/source-map.md) · [源码与构建目录树](docs/repository-tree.md) |

## 从源码开始

在 Windows x64 普通 PowerShell 中执行。交付基线使用 Python 3.13.5 和 Tcl/Tk 8.6。

以下命令复现历史依赖。2.7.2.8 锁定的 Pillow 已有严重安全告警。处理来源不明的图片时，保持「视觉相似排序」关闭。准备生产部署前请查看[依赖告警、临时措施和升级验证范围](SECURITY.md)。

```powershell
git clone https://github.com/zmj05059/ImageArchiver.git
Set-Location ImageArchiver
python -m venv .venv
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
& $py -m pip install -e . --no-deps
& $py -m image_archiver --version
```

版本命令应显示 `ImageArchiver 2.7.2.8-20261214`。实际归档还需准备与工具锁匹配的 7-Zip、Precomp 和 SREP。按快速上手设置三个工具路径，再用生成样本进行第一次归档。源码图形入口为 `& $py image_archiver_gui.py`。普通归档和恢复可以在没有可选温度传感器组件的环境运行。[工具布局与哈希校验](docs/build.md) · [完整试跑命令](docs/quickstart.md)

## 版本与交付

2.7.2.8 于 2026-11-22 构建，维护者于 11 月 23 日确认已收到交付，图形界面可正常打开。交付记录包含 CLI、GUI、原 Windows ZIP 的 SHA-256 和解包文件清单。原包的五文件试跑已完成归档、完整验证和恢复。大型图片的实机用时、内存占用及恢复体验等待后续反馈。[交付记录](provenance/delivery-2.7.2.8.json) · [解包清单](provenance/candidate-files.json) · [测试覆盖范围](docs/verification.md)

源码交付基线固定在 `archive-2.7.2.8`。公开版本标签 `v2.7.2.8` 同时包含维护文档和仓库检查。默认源码重建采用通用图标，可选传感器组件需另行取得。[版本日志](CHANGELOG.md) · [第三方组件](THIRD_PARTY_NOTICES.md)

## 参与维护

对大型图片的实机反馈，最有价值的是同一次运行的输入规模、峰值内存、耗时及恢复后的逐文件比对结果。普通问题可提交脱敏记录。可能造成数据泄露、越界恢复或权限异常的问题请走私密渠道。[提交实机反馈](https://github.com/zmj05059/ImageArchiver/issues/new/choose) · [私密安全报告](SECURITY.md) · [维护与贡献](CONTRIBUTING.md) · [项目沿革](docs/history.md)
