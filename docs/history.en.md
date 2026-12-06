# How ImageArchiver evolved

[简体中文](history.md) · **English**

The project began with a practical question: could photo and video collections use less cold storage while still restoring every original byte? The design separated immutable source files, temporary work and deliverables, then tested the entire decode and restore path. The surviving project has no continuous Git release branches for the earliest versions. The archived Git baseline begins with verified 2.7.2.8 sources. Earlier history comes from the surviving reports and artifacts.

| Stage | Design lesson | Historical evidence in the original workspace |
| --- | --- | --- |
| 0.2.0 / 1.4.0 | Opening a container is only the first check. The project added version checks, full decoding and an independent restore. Early reports disagree about the availability of a 0.2.0 artifact. | `PROGRESS-1.4.md`, `PROGRESS-1.4.1.md` |
| 1.4.1 | Disk exhaustion and recompression after interruptions led to bounded blocks, sync-before-commit, sequence ordering and per-volume cache budgets. | `PROGRESS-1.4.1.md` |
| 1.4.2 | Parallelism, minimal external metadata and reversible video routing exposed limits imposed by RAM, cache drives and batch barriers. | `PROGRESS-1.4.2.md` |
| 2.7 | Resource modes were separated from compression recipes. Extreme mode scales up under measured pressure while preserving dictionary compatibility and ordered commits. | `HANDOFF-2.7.md`, September 2026 |
| 2.7.1 / 2.7.2.1 | Managed callbacks, standard-user GUI startup, explicit UAC, a single host and multiwindow isolation were refined across candidates. | `reports/2.7.2.1/BACKGROUND_BUILD_REVIEW_20261027.md` |
| 2.7.2.8 | Added a detachable, pinnable CPU display using the recovered sampling path. The delivered build, extracted file inventory and generated CLI fixtures can be traced individually. | [Delivery receipt](../provenance/delivery-2.7.2.8.json) |

## Measured examples

The 1.4.2 photo/video run covered 9,895 files, from 58,534,959,975 to 45,670,641,967 bytes (about 21.98% saved). A 2.7.1 test on 637 images went from 4,299,414,855 to 3,394,649,790 bytes (about 21.04%). These are measurements for specific datasets, builds and settings. The 2.7.2.8 delivery exercise used five generated text files. Large-photo throughput, temporary space peaks, concurrent load and DPI behavior require field measurements.

## Practices worth keeping

Bind evidence to exact sources and executables. Record free space by volume; preflight measures capacity at a point in time. Verify every committed block and keep recovery single-writer. Observe process identity and let owners exit normally before investigating remnants. Record delivery, field observations and suggestions separately.

## Find older artifacts

| Version | Known historical locations |
| --- | --- |
| 1.4.0 | `dist/ImageArchiver-1.4.0`, `dist/ImageArchiver-1.4.0-win-x64.zip`, SHA-256 `D26B9D9A8AA02EEA7E24C733743B1475F8CCDAEEDC2227F2FAD42AE7B33CA168`. |
| 1.4.1 | `dist/ImageArchiver-1.4.1`, `dist/ImageArchiver-1.4.1-win-x64.zip`, SHA-256 `FCB1AF4679A3F75AA15A99098B43547E61F06588F51941FBABC0866BA7979C0E`. |
| 1.4.2 | `dist/ImageArchiver-1.4.2`, `reports/1.4.2`, `reports/real-1.4.2-20260920`. |
| 2.7 / 2.7.1 | `dist/ImageArchiver-2.7`, `dist/ImageArchiver-2.7.1`; see the original handoff and `reports/2.7.1/DELIVERY_STATUS_20260928.json`. |
| 2.7.2.1 | `dist/candidates/2.7.2.1` and its background build review. Each repair, candidate and field report has its own identity. |
| 2.7.2.8 | `dist/candidates/2.7.2.8/882b648fb405` and `reports/2.7.2.8/cpu-monitor-20261115`. [Source and artifact layouts](repository-tree.en.md) |
