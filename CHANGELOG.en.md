# Changelog

[简体中文](CHANGELOG.md) · **English**

## December 14, 2026 · Build 2.7.2.8-20261214 — Field-verified compression & modern UI/HUD upgrade

- **32.6 GB real-photo verification & `photo_lossless` preset**: Evaluated a 6,453-file 12MP multi-stream JPEG run (35,069,473,197 B → 26,877,822,599 B, 23.36% bit-exact lossless saving); added `photo_lossless` to retain ~22.8%+ byte-exact JPEG savings while lowering per-worker memory below 256 MiB to unlock full multi-block parallelism.
- **Explicit opt-in recognizable lossy archiving (`recognizable_*`)**: Added three space-first tiers (`WebP 1920px`, `WebP 1600px`, `AVIF 1280px`, ~97.5%–99.4% size reduction with legible UI/map text) for block archives; originals remain strictly read-only and `.iar` bundles record an auditable dual-SHA-256 `FIDELITY_LEDGER.json`.
- **One-click preset/history reuse, dual Visual/Detailed execution views & verified user-data backups**: Added one-click reuse of previous task configs and named presets, a 5-stage visual pipeline dashboard paired with a detailed command/stdout console, and SHA-256-verified `.zip` export/import for preferences, presets and run history (`user-backup`).
- **Zero-lag debounced layout & floating Performance HUD monitor**: Eliminated window-drag/resize reflow lag via size-delta guards, 40 ms debounced relayout and batched log writes; upgraded CPU telemetry with inline graphical meters, dual load/temperature sparklines and a draggable translucent borderless **PERF HUD** overlay mode.

## December 7, 2026 · Public source archive for 2.7.2.8

The public repository provides versioned source, build tools, bilingual operations manuals and delivery receipts. Repository updates add private vulnerability reporting, dependency update review, branch and release-tag protection, documentation checks and Windows headless regressions. Application sources match the November delivery. [Security policy](SECURITY.en.md) · [Maintainer guide](CONTRIBUTING.en.md)

Dates use Beijing time. Application and archive-format versions are tracked separately. Historical test results belong to their identified build and dataset.

| Version | Changes and evidence |
| --- | --- |
| **2.7.2.8** · November 22–23, 2026 | Double-click the CPU readout to open a compact, detachable monitor with optional always-on-top. It shares the main sampler and clears stale values. Temperature, reported frequency, utilization, requested VID and memory are displayed separately. Both Windows x64 executables run at ordinary privilege. Build `882b648fb405` passed 59 headless tests and 35 preparation checks. Twelve preparation files were independently reviewed. All 1,189 extracted files matched. The packaged CLI passed version, pack, full verification and restore checks; five generated files matched in bytes and basic attributes. The maintainer confirmed delivery and GUI startup. Large-image performance and specific live window interactions await field feedback. |
| **2.7.2.1** · October–November 2026 | Explicit sensor authorization, one background host, per-window leases. Tightened atomic status publication, sample expiry, explicit recovery and reconnection to a fresh generation. Isolated window settings and work paths, rejected overlapping writes and concurrent restore writers. Recovery candidate `ee934b07` recorded 1,049 source tests and 31 frozen commands. UAC cancellation and host lifecycle evidence are tracked per candidate. |
| **2.7.2** · September 2026 | Historical target for an administrator-build stage. Later candidate specifications used 2.7.2.1, followed by the 2.7.2.8 delivery. |
| **2.7.1** · September–October 2026 | Added Core Temp SDK v1 managed callbacks, runtime fingerprints and a shared icon. The older LibreHardwareMonitor configuration remains a historical reference. A historical candidate packed, fully verified and restored a 637-image dataset. The five-image GUI comparison has separate evidence. |
| **2.7** · September 2026 | Separated balanced and extreme resource modes; retained batch barriers, stable dictionary requirements, ordered commits and a single restore writer. Added concurrency, recovery, real-sample comparison and budget reporting. |
| **1.4.2** · September 2026 | Bounded parallel work, minimal filesystem metadata, reversible video routing and a Copy outer container with Precomp/SREP. An older 9,895-file, approximately 54.5 GiB run has its own hash and attribute checks. |
| **1.4.1** | Resumable directory-style `.iar` became the default. Added cache pools, volume-aware preflight, blocks, Unicode paths, restoration and similarity sorting. Improved ADS, ACLs, read-only files, interruption handling and small-window controls. Recorded 177 final source tests and 17 layout rechecks, with separate packaged and extraction evidence. |
| **1.4.0** | Reversible TAR/Precomp/SREP/7-Zip pipeline, monolithic and multi-volume restores, GUI and small-window fixes. Recorded 104 source regressions and an extracted-package compatibility restore. |
| **0.2.0** | Early design for safe per-file recovery with originals retained. An artifact mentioned in early notes could not subsequently be located; a complete authenticated source snapshot for this version is unavailable. |

[Historical measurements](docs/history.en.md) · [2.7.2.8 verification matrix](docs/verification.en.md)
