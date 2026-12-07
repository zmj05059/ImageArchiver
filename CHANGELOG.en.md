# Changelog

[简体中文](CHANGELOG.md) · **English**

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
