# Troubleshooting and resumable recovery

[简体中文](recovery.md) · **English**

Record the job ID, paths, versions, ordered caches, raw error and last confirmed stage. Establish whether the owner is still running by creation time, executable path and user. A PID alone can be reused. Watch healthy jobs. To pause, use the owning GUI's cancel action or CLI interruption and wait for shutdown. Preserve the job, checkpoint, output and logs.

| Symptom | Investigate and recover |
| --- | --- |
| Low space | Check each physical volume, quotas and current stage. After the job pauses or exits, supply sufficient cache capacity and resume the same job. Retain old pools and committed blocks. |
| Source changed | Check snapshot identity, sync applications, volume mapping and timestamps. Restore the original stable snapshot. If unavailable, retain the original job and start a separate one for the changed input. |
| Path conflict | Check nested/aliased archive, work and restore paths. Wait for the current owner or select disjoint targets. |
| 7-Zip, Precomp or SREP error | Record stdout/stderr, stage, tool hashes, permissions and free space. Correct the cause and resume from the original work area. Qualify changed backends separately. |
| Descriptor, part, block or file hash mismatch | Identify the member and both hashes. Stop handoff, compare the whole set with a trusted copy and verify in a new directory. |
| Restore destination exists | Use built-in resume only if its checkpoint belongs to the same archive. Otherwise choose a fresh destination. |
| Metadata warnings only | After verifying bytes, check target filesystem, SIDs, access, streams and business requirements. Repeat the affected checks on suitable NTFS storage. |
| Apparent hang | Observe logs, CPU, disk progress and free space. Prefer normal cancellation when responsive; retain evidence and escalate according to the actual impact. |

## Resume packing

Use the job path reported by the program, the original stable source and the same tools. Confirm the previous owner has exited and the intended target is writable.

~~~powershell
$cli = 'D:\Apps\ImageArchiver-2.7.2.8\ImageArchiver.exe'
$job = 'E:\IA-Work\JOB001\replace-with-job-path-from-log'
& $cli pack --resume-job $job --json
if ($LASTEXITCODE -ne 0) { throw 'Resume failed; preserve job state' }
~~~

The saved job defines output and format-affecting settings. To add capacity specify the original `--work-dir` and additional `--cache-dir` paths. In the GUI select the same job. Resume rechecks the source and committed containers before using them. For an already published archive, use `inspect` and `verify --full` first.

## Resume restoration and roll back

Repeat `restore` with the same archive, destination and metadata policy. Restored segments qualify for reuse only after matching the manifest identity and rechecking. A later pass may finish attributes after publishing all content. If ownership conflicts or another program changed the target, retain it and restore to a new location.

Leave live manifests, checkpoint JSON, locks and `.ImageArchiverRestore-*` under application control. For a regression isolate the candidate and new jobs. Restore service with a complete previously verified version that can read the format. Keep a reader for any newer format. Rehearse any repair on a copy and record input/output hashes. [Retention and rollback](reliability.en.md)
