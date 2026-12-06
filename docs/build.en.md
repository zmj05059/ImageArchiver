# Build, package and verify on Windows

[简体中文](build.md) · **English**

The application modules match the 2.7.2.8 delivery. The portable build entry point supports a new checkout location. The original delivery used a private icon and separately supplied sensor package. Record the hashes of a generic rebuild separately from the original release.

## 1. Prepare the reference environment and backends

Use a standard Windows x64 PowerShell session, 64-bit Python 3.13.5 and Tcl/Tk 8.6. Install the pinned build tools into a virtual environment. Record the interpreter source and `pip freeze`. For offline builds, hash the reviewed wheels and install with `--no-index --find-links`.

~~~powershell
python -m venv .venv
$py = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
& $py -I -B provenance/verify_source.py
if ($LASTEXITCODE -ne 0) { throw 'Source baseline mismatch' }
~~~

| Relative to the tools root | Locked backend |
| --- | --- |
| `7zip/7z.exe`, `7zip/7z.dll` | 7-Zip 26.02 x64; verify both files together. |
| `precomp/precomp.exe` | Precomp 0.4.8 x64 |
| `srep/srep64.exe` | SREP 3.2 x64 |

~~~powershell
$tools = 'D:\IA-Backends'
& $py -I -B packaging/build_windows.py --verify-only --tools-dir $tools
if ($LASTEXITCODE -ne 0) { throw 'Backend lock mismatch' }
~~~

`--verify-only` reads the four backend files. Compare against the [tool lock](../tools/tools.lock.json). Preserve the old lock and test compatibility before accepting a replacement.

## 2. Build in a new output directory

The builder needs Python and Tcl/Tk DLLs plus the Tcl/Tk data directories. A standard Python installation commonly stores these under `tcl`; Anaconda may use the base interpreter's `Library\lib`. If necessary pass `--tcl-root` pointing to the parent of `tcl8.6/init.tcl` and `tk8.6/tk.tcl`.

~~~powershell
$build = 'E:\IA-Build\2.7.2.8-rebuild-01'
& $py -I -B packaging/build_windows.py --tools-dir $tools --output $build
if ($LASTEXITCODE -ne 0) { throw 'Build or static check failed; retain output and inspect build.log' }
Get-Content -LiteralPath (Join-Path $build 'static-result.json') -Raw
~~~

The PyInstaller spec shares module analysis between the CLI and GUI, creates separate entry points, subsystems, version resources and asInvoker manifests, then collects the shared runtime. Static hooks discover Tcl/Tk data and a build guard blocks Tcl/Tk initialization by subprocesses. Review PE metadata, frozen entry points, Python modules, data roots and backend hashes in `static-result.json`. The two executables and `_internal` appear under `dist\ImageArchiver-2.7.2.8`. Preserve failed output and use a new directory after correcting the cause. Redact machine paths from logs before sharing. [Build layout](repository-tree.en.md) · [PyInstaller spec reference](https://pyinstaller.org/en/stable/spec-files.html)

### Optional local icon and sensor bridge

Supply a verified `ImageArchiver.ico` using `--icon`. The independent `--coretemp-dir` and `--background-dir` switches accept reviewed component directories. Check each member, the lock and SHA-256 against the [optional asset inventory](../provenance/optional-build-assets.json). All three options can be omitted for ordinary archive and restore use. [Distribution terms](../LICENSING.en.md)

With an authorized Core Temp SDK v1 proxy and .NET Framework 4.x toolchain, compile the two production C# sources in a fresh directory. The example reproduces the historical compilation settings.

~~~powershell
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$proxy = 'D:\IA-SDK\CoreTempPluginProxy.dll'
$native = 'E:\IA-Build\native-bridge-01'
if (Test-Path -LiteralPath $native) { throw 'Choose a new output directory' }
New-Item -ItemType Directory -Path $native | Out-Null
$dll = Join-Path $native 'ImageArchiverBridge.dll'
& $csc /nologo /target:library /platform:x64 /optimize+ "/out:$dll" "/reference:$proxy" `
    /reference:System.Web.Extensions.dll /reference:System.Windows.Forms.dll `
    'hardware_probe\BackgroundHostLifecycle.cs' 'hardware_probe\CoreTempBackgroundBridge.cs'
if ($LASTEXITCODE -ne 0) { throw 'Sensor bridge compilation failed' }
Get-FileHash -LiteralPath $dll -Algorithm SHA256
~~~

Compiler and environment changes can alter the DLL bytes. Use an original package lock only for an exact match. Review and validate a newly assembled component set separately. The public-source default rebuild did not regenerate the sensor package.

## 3. Package and qualify

1. Run the [isolated tests](verification.en.md). Record the exact source commit, tool lock, both executable digests and a complete candidate inventory under one build identifier.
2. Package the whole distribution directory, retaining the versioned root. Test the ZIP, extract into a new location and compare every relative path, file count, byte length and SHA-256.
3. Run the [generated-data round trip](quickstart.en.md) using the unpacked CLI. Record live GUI and sensor acceptance separately for the candidate tested.
4. Archive the release notes, dependency and licensing review, test outputs and ZIP digest. Use the [field matrix](verification.en.md) for production claims.

~~~powershell
$dist = Join-Path $build 'dist\ImageArchiver-2.7.2.8'
$zip = Join-Path $build 'ImageArchiver-2.7.2.8-local.zip'
if (Test-Path -LiteralPath $zip) { throw 'Choose a new ZIP path; retain the existing file' }
& $py -m zipfile -c $zip $dist
if ($LASTEXITCODE -ne 0) { throw 'ZIP creation failed' }
& $py -m zipfile -t $zip
if ($LASTEXITCODE -ne 0) { throw 'ZIP test failed' }
Get-FileHash -LiteralPath $zip -Algorithm SHA256
~~~

The ZIP test checks container CRCs. Independently compare member hashes after extraction. The [original delivery record](../provenance/delivery-2.7.2.8.json) identifies the original ZIP and exact inventory.
