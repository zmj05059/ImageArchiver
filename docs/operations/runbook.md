# 日常操作手册

**简体中文** · [English](runbook.en.md)

以下命令在普通 PowerShell 执行。示例路径换成现场的独立源、缓存、交付和恢复目录。执行每一步后检查退出码，异常时转[故障恢复](recovery.md)。

~~~powershell
$cli = 'D:\Apps\ImageArchiver-2.7.2.8\ImageArchiver.exe'
$source = 'X:\Sources\2026-11'
$bundle = 'F:\Archive\2026-11.iar'
$work = 'E:\IA-Work\JOB001'
$restore = 'G:\IA-Restore\JOB001'
& $cli --version
~~~

## 1. 预检与开跑

开跑前记录源目录身份和快照时间，避免云同步、编辑器或导入软件同时写入。已有同名交付时选择新的目标位置，保留上一版可用包。用足以代表实际大小和格式的试验集合判断缓存池容量。

~~~powershell
& $cli pack $source $bundle --plan --preset compatible --chunk-size 512m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '预检失败' }
~~~

核对 `can_start`、输出余额、缓存池和是否同卷。容量不足可选独立缓存卷或用较小块重新预检。主题 UI 中用缓存设置指定顺序，查看和保存运行记录。CLI 新作业示例如下。

~~~powershell
& $cli pack $source $bundle --preset compatible --resource-mode balanced --block-workers 1 --chunk-size 512m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '归档未完成，保留显示的作业路径和日志' }
~~~

需要另一池时可重复 `--cache-dir PATH`，应用按顺序择池。平台和样本已有压测记录后，再改用其他预设。若启用独立可逆视频分块，用 `--media-policy separate` 并记录实际块的编码路径。记录完成 JSON 的 `bundle`、`archive`、`blocks`、`sha256`、`source_summary` 与 `full_verify`。

## 2. 验证并作副本

~~~powershell
& $cli inspect $bundle --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '结构或清单检查失败' }
& $cli verify $bundle --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '完整逆向验证失败' }
~~~

检查 `full_test` 为 `passed`。复制 .iar 整个目录与清单到另一介质，核对成员哈希，再对副本运行完整验证。源与归档保留策略由现场管理。第二份副本需要单独读回测试，归档成功后立即清除原件会失去独立校验来源。

## 3. 恢复与交付

~~~powershell
& $cli restore $bundle $restore --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '恢复未完成，保留断点及目标' }
~~~

恢复会完整比对 SHA，等待命令或界面成功提示再移交。读取 `restored_root`，与预期的独立根核对。记录 `metadata_warnings` 和相应处置。独立比对步骤见[快速上手](../quickstart.md)，生产另核对文件和目录计数、空目录、超大文件及元数据要求。需要恢复数据流与 ACL 时复用[部署决策表](deployment.md)的配置。

## 4. 旧单体、分卷与基线样本

仅在兼容要求明确时创建旧格式。示例使用新路径和预先核过空间的缓存。

~~~powershell
$legacy = 'F:\Archive\2026-11-legacy.7z'
& $cli pack $source $legacy --legacy-monolithic --volume-size 700m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '旧格式分卷作业失败' }
& $cli verify "$legacy.volumes.json" --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '分卷完整验证失败' }
~~~

以实际返回的产物路径为准。分卷把描述符和所有分卷当成集合，读取入口优先用 `.volumes.json`。恢复同样用程序的 `restore` 而非直接将中间 TAR 或 SREP 负载当原文件。复用旧任务结果时记录其版本与数据集，避免把不同世代的数字合并为当前性能指标。
