# Windows 快速上手

**简体中文** · [English](quickstart.en.md)

先用可丢弃的生成样本验证安装、归档和恢复。照片、视频等真实原件所在的目录只作读取。出包、工作目录和恢复目标分别放在不同路径。

## 1. 选用交付包或源码

**已有交付包。** 按交付清单校验 ZIP 的 SHA-256，完整解包到一个新目录。切到该目录，用普通 PowerShell 检查版本。两个 EXE 和 `_internal` 始终一起搬移。2.7.2.8 的原交付参数和哈希见[交付记录](../provenance/delivery-2.7.2.8.json)。

~~~powershell
$cli = (Resolve-Path -LiteralPath '.\ImageArchiver.exe').Path
& $cli --version
& $cli pack --help
~~~

**从源码运行。** 在仓库根目录完成下面的安装。当前构建已用 Windows x64 Python 3.13.5 和 Tcl/Tk 8.6 验证。普通命令行压缩需要三个已取得、与锁匹配的外部工具。将示例工具根换成本机实际目录。

~~~powershell
python -m venv .venv
$py = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
& $py -m pip install -e . --no-deps
$tools = 'D:\IA-Backends'
& $py -I -B packaging/build_windows.py --verify-only --tools-dir $tools
if ($LASTEXITCODE -ne 0) { throw '后端校验失败' }
$env:IMAGE_ARCHIVER_7Z = Join-Path $tools '7zip\7z.exe'
$env:IMAGE_ARCHIVER_PRECOMP = Join-Path $tools 'precomp\precomp.exe'
$env:IMAGE_ARCHIVER_SREP = Join-Path $tools 'srep\srep64.exe'
$cli = (Resolve-Path -LiteralPath '.\.venv\Scripts\image-archiver.exe').Path
& $cli --version
~~~

应显示 `ImageArchiver 2.7.2.8`。源码界面入口是 `& $py image_archiver_gui.py`。冻结包界面入口为同目录的 `ImageArchiverGUI.exe`。默认源码构建支持压缩、恢复、CPU 和内存基础显示。温度、VID 等额外读数取决于本地可用的可选传感器组件，配置见[构建文档](build.md)。

## 2. 用五个生成文件确认读写链路

将 `E:\IA-Smoke` 换成有空余空间、可写且较短的 ASCII 路径。工作目录内还会创建多层临时路径。如果归档在逆向校验阶段报告无法创建 `reverse\logs` 下的日志，请保留失败作业，改用更短的工作目录和新归档路径，用同一生成样本重试。示例为每次试跑生成独立子目录。每步检查退出码。异常时保留试跑的目录与日志。

~~~powershell
$root = Join-Path 'E:\IA-Smoke' ([guid]::NewGuid().ToString('N'))
$source = Join-Path $root 'sample'
$work = Join-Path $root 'work'
$archive = Join-Path $root 'sample.iar'
$restore = Join-Path $root 'restored'
New-Item -ItemType Directory -Path $source | Out-Null
1..5 | ForEach-Object {
    Set-Content -LiteralPath (Join-Path $source "file-$_.txt") -Value ("ImageArchiver 样本 $_ " * 24) -Encoding utf8
}
& $cli pack $source $archive --plan --preset compatible --chunk-size 64m --work-dir $work
if ($LASTEXITCODE -ne 0) { throw '预检执行失败' }
~~~

确认预检报告可以开始，输出卷和工作卷都满足预算。然后运行归档、结构检查、完整逆向验证和恢复。

~~~powershell
& $cli pack $source $archive --preset compatible --resource-mode balanced --block-workers 1 --chunk-size 64m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '归档失败' }
& $cli inspect $archive --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '检查失败' }
& $cli verify $archive --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '完整验证失败' }
& $cli restore $archive $restore --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw '恢复失败' }
~~~

在归档结果中检查 `full_verify: true`，在验证结果中检查 `full_test: passed`。恢复结果给出 `restored_root` 和 `metadata_warnings`。这个样本的恢复根应为 `$restore\sample`。用相对路径、长度与哈希再次比对，要求源与恢复树的文件集合相同。

~~~powershell
function Get-ContentInventory([string]$Directory) {
    $base = (Resolve-Path -LiteralPath $Directory).Path.TrimEnd('\')
    Get-ChildItem -LiteralPath $base -Recurse -File -Force | ForEach-Object {
        $name = $_.FullName.Substring($base.Length + 1)
        $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash
        '{0}|{1}|{2}' -f $name, $_.Length, $hash
    } | Sort-Object
}
$expected = @(Get-ContentInventory $source)
$actual = @(Get-ContentInventory (Join-Path $restore 'sample'))
if ($expected.Count -ne 5 -or $actual.Count -ne 5 -or (Compare-Object $expected $actual -CaseSensitive)) {
    throw '恢复文件集合或 SHA-256 不一致'
}
'验证通过。五个文件的相对路径、长度和 SHA-256 一致。'
~~~

这一步验证基本用法。生产上的备份和保留策略、元数据、长时间运行、断点续作见[运维知识库](operations/index.md)。
