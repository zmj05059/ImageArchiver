# Daily archive and restore runbook

[简体中文](runbook.md) · **English**

Use an ordinary PowerShell session. Replace the paths below with separate source, work, archive and restore areas. Check every exit code. [Recovery playbook](recovery.en.md)

~~~powershell
$cli = 'D:\Apps\ImageArchiver-2.7.2.8\ImageArchiver.exe'
$source = 'X:\Sources\2026-11'
$bundle = 'F:\Archive\2026-11.iar'
$work = 'E:\IA-Work\JOB001'
$restore = 'G:\IA-Restore\JOB001'
& $cli --version
~~~

## 1. Plan and pack

Record the source snapshot identity and time. Keep sync, editing and import tools from changing it. Choose an unused output path. Use representative input to estimate storage.

~~~powershell
& $cli pack $source $bundle --plan --preset compatible --chunk-size 512m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed' }
~~~

Check `can_start`, remaining output capacity and whether caches share a volume. Select a separate cache or a smaller block size and repeat preflight if capacity is inadequate.

~~~powershell
& $cli pack $source $bundle --preset compatible --resource-mode balanced --block-workers 1 --chunk-size 512m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Packing incomplete; retain the job path and log' }
~~~

Repeat `--cache-dir PATH` to specify additional ordered pools. For reversible video routing use `--media-policy separate` and record the chosen block methods. Save `bundle`, `archive`, `blocks`, `sha256`, `source_summary` and `full_verify` from the result.

## 2. Verify and copy

~~~powershell
& $cli inspect $bundle --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Structure or manifest inspection failed' }
& $cli verify $bundle --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Full reverse verification failed' }
~~~

Require `full_test: passed`. Copy the entire directory and manifest to independent storage, compare the inventory and fully verify the copy. Retain the original comparison source under the applicable retention policy.

## 3. Restore and hand off

~~~powershell
& $cli restore $bundle $restore --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Restore incomplete; retain the checkpoint and target' }
~~~

Wait for success. Inspect `restored_root` and handle `metadata_warnings`. Perform the [independent file comparison](../quickstart.en.md). For production, check directory and file counts, empty folders, large files and required metadata. [ADS and DACL options](deployment.en.md)

## 4. Legacy monolithic and multi-volume archives

Use the older output format when interoperability requires it. Choose fresh paths, run preflight and use the actual returned descriptor path.

~~~powershell
$legacy = 'F:\Archive\2026-11-legacy.7z'
& $cli pack $source $legacy --legacy-monolithic --volume-size 700m --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Legacy volume packing failed' }
& $cli verify "$legacy.volumes.json" --full --work-dir $work --json
if ($LASTEXITCODE -ne 0) { throw 'Full volume verification failed' }
~~~

Keep the descriptor and every numbered volume together. Use the program's restore command on the descriptor to recover originals. Record the version and dataset when reporting older results.
