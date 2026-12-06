# Your first verified archive on Windows

[简体中文](quickstart.md) · **English**

Start with generated files. Keep the source, work directory, archive and restore target in separate locations. Use your own writable drive in the examples.

## 1. Prepare the CLI

**Existing Windows delivery.** Check the original ZIP SHA-256 against the [delivery record](../provenance/delivery-2.7.2.8.json), extract the entire ZIP into a new folder and open ordinary PowerShell there. Keep the two executables and the adjacent `_internal` directory together.

~~~powershell
$cli = (Resolve-Path -LiteralPath '.\ImageArchiver.exe').Path
& $cli --version
& $cli pack --help
~~~

**From a source checkout.** Run the following in the repository root. The reference build used Windows x64, Python 3.13.5 and Tcl/Tk 8.6. Place the three backends under a separate tools root according to the [build guide](build.en.md). Replace the example path, check the lock and set the executable paths in this shell.

~~~powershell
python -m venv .venv
$py = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
& $py -m pip install -e . --no-deps
$tools = 'D:\IA-Backends'
& $py -I -B packaging/build_windows.py --verify-only --tools-dir $tools
if ($LASTEXITCODE -ne 0) { throw 'Backend verification failed' }
$env:IMAGE_ARCHIVER_7Z = Join-Path $tools '7zip\7z.exe'
$env:IMAGE_ARCHIVER_PRECOMP = Join-Path $tools 'precomp\precomp.exe'
$env:IMAGE_ARCHIVER_SREP = Join-Path $tools 'srep\srep64.exe'
$cli = (Resolve-Path -LiteralPath '.\.venv\Scripts\image-archiver.exe').Path
& $cli --version
~~~

Expect `ImageArchiver 2.7.2.8`. For the GUI use `& $py image_archiver_gui.py` from the checkout or `ImageArchiverGUI.exe` from the full Windows delivery. The default source build includes basic CPU and memory readings. Extra readings such as temperature and VID require the optional local sensor components.

## 2. Create a five-file sample and run preflight

Choose a short, writable ASCII work path on a drive with adequate free space. The archiver adds several levels of temporary directories. If packing reports a missing log under `reverse\logs` during reverse verification, retain the failed job and retry the same generated sample with a shorter work path and a fresh archive target. Each run creates a unique directory. Keep its output and logs if a command fails.

~~~powershell
$root = Join-Path 'E:\IA-Smoke' ([guid]::NewGuid().ToString('N'))
$source = Join-Path $root 'sample'
$work = Join-Path $root 'work'
$archive = Join-Path $root 'sample.iar'
$restore = Join-Path $root 'restored'
New-Item -ItemType Directory -Path $source | Out-Null
1..5 | ForEach-Object {
    Set-Content -LiteralPath (Join-Path $source "file-$_.txt") -Value ("ImageArchiver sample $_ " * 24) -Encoding utf8
}
& $cli pack $source $archive --plan --preset compatible --chunk-size 64m --work-dir $work
if ($LASTEXITCODE -ne 0) { throw 'Preflight command failed' }
~~~

Read the plan. Check `can_start` and the free-space budget for both the output and cache volumes. Once both are sufficient, pack, inspect, fully decode and restore the sample.

~~~powershell
& $cli pack $source $archive --preset compatible --resource-mode balanced --block-workers 1 --chunk-size 64m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Packing failed' }
& $cli inspect $archive --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Inspection failed' }
& $cli verify $archive --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Full verification failed' }
& $cli restore $archive $restore --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Restore failed' }
~~~

Look for `full_verify: true` in pack output and `full_test: passed` in verification. Read `restored_root` and `metadata_warnings` from restore output. For this example the restored files should be under `$restore\sample`.

## 3. Compare the restored tree independently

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
    throw 'Restored file set or SHA-256 differs'
}
'Verified five matching paths, byte lengths and SHA-256 hashes.'
~~~

The check requires exactly five files on each side with matching relative paths, lengths and SHA-256 values. For production, add the metadata checks your retention policy requires and rehearse restoration from a separate copy. [Operations handbook](operations/index.en.md)
