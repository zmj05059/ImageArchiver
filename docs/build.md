# 构建、封装和发布

**简体中文** · [English](build.en.md)

当前源码基线与 2.7.2.8 已交付的应用模块逐项匹配。仓库内新的构建入口用于换目录后重建。原交付使用私有图标、传感器包和当时的完整依赖环境。默认重建使用通用图标与已核对的压缩工具，其 EXE 与 ZIP 摘要独立记录。

## 1. 准备工具与源码基线

在 Windows x64 普通 PowerShell 中运行。使用带 Tcl/Tk 8.6 的 64 位 Python 3.13.5，可用独立虚拟环境。构建配置要求固定 PyInstaller、Pillow、psutil 与 PE 检查库的版本。保存 Python 安装来源、样本验证和 `pip freeze` 输出以备审计。对离线构建准备本机已审核的 wheelhouse，固定其文件哈希，再用 `--no-index --find-links` 安装。

~~~powershell
python -m venv .venv
$py = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败' }
& $py -I -B provenance/verify_source.py
if ($LASTEXITCODE -ne 0) { throw '源码基线核对失败' }
~~~

将合法取得且已经线下验收的压缩程序放到独立工具根。目录和版本见下表，精确 SHA-256 见[工具锁](../tools/tools.lock.json)。

| 工具 | 工具根相对路径 | 版本与平台 |
| --- | --- | --- |
| 7-Zip | `7zip/7z.exe`、`7zip/7z.dll` | 26.02 x64，两件一起核对 |
| Precomp | `precomp/precomp.exe` | 0.4.8 x64 |
| SREP | `srep/srep64.exe` | 3.2 x64 |

`--verify-only` 只读取并校验四件后端文件规格。替换任何后端都应作为新依赖变更重新测试，保留历史工具锁供原版核对。

~~~powershell
$tools = 'D:\IA-Backends'
& $py -I -B packaging/build_windows.py --verify-only --tools-dir $tools
if ($LASTEXITCODE -ne 0) { throw '压缩工具锁不匹配' }
~~~

## 2. 编译并检查出包

指定一个尚未存在的输出根。构建需要 Python、Tcl/Tk DLL 及 Tcl/Tk 数据目录。Anaconda 环境可使用基解释器的 `Library\lib`，常规安装可使用 `tcl`，其他布局以 `--tcl-root` 显式指向含 `tcl8.6/init.tcl` 与 `tk8.6/tk.tcl` 的目录。

~~~powershell
$build = 'E:\IA-Build\2.7.2.8-rebuild-01'
& $py -I -B packaging/build_windows.py --tools-dir $tools --output $build
if ($LASTEXITCODE -ne 0) { throw '构建或静态核验失败，保留完整输出并查看 build.log' }
Get-Content -LiteralPath (Join-Path $build 'static-result.json') -Raw
~~~

`ImageArchiver.spec` 复用一次 PyInstaller 模块分析，为 CLI 和 GUI 分别写入口、子系统、版本资源及 `asInvoker` manifest，再收集共享运行时。静态构建 hook 读取 Tcl/Tk 文件树，子进程守卫拦截构建期间的 Tk/Tcl 初始化。结束后回读构建输入摘要、PE、冻结入口、Python 模块、数据根和后端哈希。实现对应 PyInstaller 的 `Analysis`、`PYZ`、`EXE`、`COLLECT` 模式。 [PyInstaller spec 文档](https://pyinstaller.org/en/stable/spec-files.html)

输出 `dist\ImageArchiver-2.7.2.8` 下有两个 EXE 和 `_internal`。`work` 是构建临时文件与 TOC，`static-result.json` 保存版本、模块、文件摘要和是否包含可选资产。构建日志包含构建机路径，提交公开材料前应脱敏。失败时保留输出，修复原因后使用另一个输出目录。详见[目录树](repository-tree.md)。

### 可选的本地图标及传感器包

`--icon` 指向匹配已复核摘要的 `ImageArchiver.ico`。`--coretemp-dir` 和 `--background-dir` 分别指向已审核的独立组件目录。启用时按[可选资产清单](../provenance/optional-build-assets.json)检查锁文件、全部成员和 SHA-256。默认省略三项。归档与恢复功能独立于可选传感器。第三方权利和分发范围见[许可](../LICENSING.md)。

本仓库保留生成后台桥的两份 C# 生产源及其自检源。在有授权的 Core Temp SDK v1 proxy 和 .NET Framework 4.x 工具链时创建独立编译输出。下面的命令复现原桥的编译形态。

~~~powershell
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$proxy = 'D:\IA-SDK\CoreTempPluginProxy.dll'
$native = 'E:\IA-Build\native-bridge-01'
if (Test-Path -LiteralPath $native) { throw '选一个新的输出目录' }
New-Item -ItemType Directory -Path $native | Out-Null
$dll = Join-Path $native 'ImageArchiverBridge.dll'
& $csc /nologo /target:library /platform:x64 /optimize+ "/out:$dll" "/reference:$proxy" `
    /reference:System.Web.Extensions.dll /reference:System.Windows.Forms.dll `
    'hardware_probe\BackgroundHostLifecycle.cs' 'hardware_probe\CoreTempBackgroundBridge.cs'
if ($LASTEXITCODE -ne 0) { throw '传感器桥编译失败' }
Get-FileHash -LiteralPath $dll -Algorithm SHA256
~~~

DLL 字节可能因构建环境变化，产物与原包的锁匹配后才可复用。新生成版本需要独立组装、审查和测试。原平台与合成桥自检已记录，当前本地源码归档未重建传感器包。日常压缩按普通权限运行。

## 3. 验证和出包

1. 对当前源码提交运行[隔离用例](verification.md)。构建收据、两个 EXE SHA、完整成品目录清单和压缩工具锁归同一个候选标识。
2. 用完整成品目录生成 ZIP，顶层目录保留版本号。将 ZIP 验证并解包至另一个空目录，按相对路径、文件数、长度和 SHA-256 重新核对每个成员。
3. 从解包后的 CLI 运行[生成样本试跑](quickstart.md)。带传感器构建的用户验收用独立记录。旧报告可辅助定位历史风险，实际通过项绑定当前候选。
4. 将版本说明、依赖和许可检查、测试证据与 ZIP 摘要随工件归档。为现场可验证的生产发布对照[验收范围](verification.md)。

下面是本地封装示例。`zipfile -t` 核对容器 CRC，发布前还需独立解包并逐件核对 SHA-256。

~~~powershell
$dist = Join-Path $build 'dist\ImageArchiver-2.7.2.8'
$zip = Join-Path $build 'ImageArchiver-2.7.2.8-local.zip'
if (Test-Path -LiteralPath $zip) { throw '保留已有 ZIP，改用新路径' }
& $py -m zipfile -c $zip $dist
if ($LASTEXITCODE -ne 0) { throw 'ZIP 创建失败' }
& $py -m zipfile -t $zip
if ($LASTEXITCODE -ne 0) { throw 'ZIP 测试失败' }
Get-FileHash -LiteralPath $zip -Algorithm SHA256
~~~

原 2.7.2.8 交付 ZIP 的完整成员清单和摘要已在[交付记录](../provenance/delivery-2.7.2.8.json)登记。本仓库的 Git 标签用于定位源码快照，应用发布件、原构建日志和旧工件仍由独立记录关联。
