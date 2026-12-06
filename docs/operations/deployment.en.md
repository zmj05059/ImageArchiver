# Deployment, dependencies and storage planning

[简体中文](deployment.md) · **English**

Use a Windows x64 ordinary-user session. For production data choose a filesystem that supports your required metadata; NTFS is the baseline. Place work on a stable SSD with sufficient free space. Protect the source by permissions or a read-only snapshot.

| Example | Purpose and constraints |
| --- | --- |
| `D:\Apps\ImageArchiver-2.7.2.8` | Extract the verified delivery in full. Keep both executables and their runtime together. |
| `X:\Sources\2026-11` | Stable read-only source with an identifiable root name. Pause external changes or use a snapshot. |
| `E:\IA-Work\JOB001` | Writable ASCII work path. Preserve it throughout a job. Directories on one volume share its free space. |
| `F:\Archive\2026-11.iar` | Transfer and back up the whole published directory and all blocks. |
| `G:\IA-Restore\JOB001` | Independent restore destination outside the source and work directories. Recovered files sit under the source root name. |
| `D:\IA-Backends` and restricted QA storage | Store verified dependencies separately from logs and production artifacts. |

Verify the ZIP digest and extracted file inventory, check the CLI version, then do the [five-file restore](../quickstart.en.md). For source deployments, verify the 7-Zip executable/DLL pair, PE architecture, paths and all locked tool hashes before binding environment variables. [Build guide](../build.en.md)

## Budget disk and RAM

Run `pack --plan` for logical bytes, item count, block size, output and cache estimates. Scratch includes TAR, forward/reverse intermediates and readback. The current per-block suggestion is `8 × (payload + 32 MiB) + 2 GiB`, plus publication and pending output on shared volumes. [Budget implementation](../../src/image_archiver/storage.py)

Measure physical volumes, previous peaks, quota, snapshots and competing writers. Start with balanced mode, one worker and a dictionary the restore host can decode. Reserve full restore capacity plus decoding scratch. Test UNC, mapped or long paths and unfamiliar filesystems with representative samples. Capacity readings can change after preflight.

## Select metadata

| Requirement | Capture | Restore and compare |
| --- | --- | --- |
| Ordinary photos, video and files | Default `--metadata-policy basic` and `--ntfs-metadata none` | Use the archive policy; compare bytes, creation and modification times and required basic attributes. |
| Named streams | `--ntfs-metadata ads`; decide whether to include Zone.Identifier | Restore to NTFS with `--restore-ads`; compare stream names, sizes and bytes. |
| NTFS DACLs | `--ntfs-metadata full` | Use `--restore-acl`, plus `--restore-ads` if required. Check SIDs, inheritance and access. |
| Content and paths only | `--metadata-policy minimal` | Verify relative paths and hashes; confirm which external attributes may be omitted. |

EXIF and file headers travel within the file bytes. Full NTFS capture covers streams and DACLs; account separately for ownership, SACLs, cross-domain identity mapping and disk images. Ensure that operators retain access after DACL restoration.

## Sensors

Archiving runs independently of optional sensors. Standard CPU and memory readings are available first. The user chooses optional temperature measurement in a reviewed sensor-enabled build. Keep different versions and their SDK components in separate installation directories and let an earlier instance exit normally.
