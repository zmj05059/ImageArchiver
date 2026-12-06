# Test evidence and field acceptance

[简体中文](verification.md) · **English**

Tie every result to the exact sources or executables, dataset and scenario tested. The [source inventory](../provenance/source-inventory.json), [delivery record](../provenance/delivery-2.7.2.8.json) and [rebuild receipt](../provenance/rebuild-verification.json) describe distinct checks.

## Repeat the isolated checks

Prepare the [build environment](build.en.md) and a separate evidence directory. The source verifier checks 99 original files, including 37 application modules, plus a relocated test. The dashboard runner selects three modules and intercepts Tk/Tcl initialization. The [historical test](../history/tests/test_cpu_monitor.py) retains its earlier import path; the runnable copy uses the repository layout.

~~~powershell
$py = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $py -I -B provenance/verify_source.py
if ($LASTEXITCODE -ne 0) { throw 'Baseline hash mismatch' }
$evidence = 'E:\IA-Checks'
New-Item -ItemType Directory -Path $evidence -Force | Out-Null
$run = [guid]::NewGuid().ToString('N')
& $py -I -B packaging/check_dashboard.py --temp (Join-Path $evidence "$run-temp") --report (Join-Path $evidence "$run.xml")
if ($LASTEXITCODE -ne 0) { throw 'Isolated tests failed; keep the JUnit report and work directory' }
~~~

Expect 59 passing tests for this baseline. Other suites can require Windows objects, a real GUI, historical fixtures or private assets. Check their prerequisites first. Exercise the unpacked CLI with the [five-file round trip](quickstart.en.md).

## Evidence available for this version

| Object | Scope |
| --- | --- |
| Original dashboard regressions | 59 isolated cases for field formatting, unavailable/stale values, detach/merge and topmost controls. |
| Original build and extraction | Candidate `882b648fb405`, two executable identities and checks on all 1,189 unpacked files. |
| Original portable CLI | Four commands using five generated text files; relative paths, hashes and basic attributes matched. |
| Portable source rebuild | Static checks on two executables, with a generic icon and no optional sensor package; separate five-file CLI exercise. |
| Direct user observation | Delivery and GUI startup confirmed November 23. Large images, sustained load, the packaged monitor's interactive controls and the full sensor lifecycle require field evidence. |

## Candidate qualification matrix

| Area | Evidence to collect |
| --- | --- |
| Source | Exact commit, applicable unit/integration results, failures, skips and limits. |
| Frozen executable | Test the extracted candidate, including controlled failure cases. Record commands, exit codes and output. |
| Final artifacts | Bind both PE files and manifests, dependencies, inventory and ZIP digest. Extract elsewhere and recheck every member. |
| Native GUI | At ordinary privilege test forms, progress, cancel, restore and logging. Exercise detach/merge, topmost, DPI and multiple monitors as applicable. |
| Restore integrity | Pack, fully decode, restore and independently compare on representative data. Include basic attributes and required ADS/DACLs. |
| UAC | Observe startup and the user's explicit sensor action. Record actual cancellation and consent paths independently. |
| Background sampling | Verify fresh callbacks, first visible frame/tray, expiry, explicit recovery, reattachment and normal last-client exit. Capture late consent and unexpected exit only when actually observed. |
| Multiple windows | Run separate and conflicting data jobs with generated fixtures. Test resume after cancellation, independent restore and path ownership. |

For multiblock testing at the GUI minimum of 64 MiB, prepare more than 128 MiB of controlled input, confirm at least three blocks in the report, and cancel after the first actual commit. Resume normally, verify block reuse and compare restored files. For large images, use a read-only source or snapshot and record bytes, disk budget, peak RAM, pack/restore times and responsiveness.

## Evidence record

Record candidate and commit, system and dependency-lock hashes, CLI/GUI/ZIP hashes, data and expected/actual results, commands and exit codes, private log location, source stability, input/output path roles, file counts, logical bytes and block counts. Include metadata comparison, elapsed time, peaks, operator observations, exceptions, remaining coverage and signoff date.
