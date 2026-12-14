# ImageArchiver

[简体中文](README.md) · **English**

ImageArchiver is a lossless cold-archive tool for Windows x64. It records relative paths, byte lengths and SHA-256 hashes so you can restore a directory of photos, videos or other files and compare the result with the originals. Large jobs are divided into independently verified blocks. After an interruption, packing can resume from blocks already committed to disk.

[Quick start](docs/quickstart.en.md) · [Build from source](docs/build.en.md) · [Operations handbook](docs/operations/index.en.md) · [Documentation index](docs/index.en.md) · [Security reports](SECURITY.en.md)

**Latest build `2.7.2.8-20261214`** extends the `2.7.2.8` baseline with the fast bit-exact `photo_lossless` JPEG preset, three explicit opt-in `recognizable_*` space-first lossy image tiers (with dual original/archived SHA-256 `FIDELITY_LEDGER.json` audit trails while keeping originals strictly read-only), one-click reuse of last-run settings and named presets, dual Visual / Detailed bottom execution views, SHA-256-verified `.zip` backups for user preferences and historical run ledgers, debounced zero-lag window resizing, and a borderless translucent **floating Performance HUD overlay** with live CPU load/temperature sparklines. The historical [2.7.2.8 release](https://github.com/zmj05059/ImageArchiver/releases/tag/v2.7.2.8) and [delivery receipt](provenance/delivery-2.7.2.8.json) remain preserved. To produce your own executables, follow the [Windows build guide](docs/build.en.md). See [licensing and distribution](LICENSING.en.md) for terms covering third-party components.

## Choose a starting point

| Goal | Where to start |
| --- | --- |
| Try an archive and prove it restores | [Five generated files, from preflight to a byte-for-byte comparison](docs/quickstart.en.md) |
| Use the desktop app | Extract the complete Windows delivery. Keep both executables with `_internal` and launch `ImageArchiverGUI.exe`. Double-click the CPU readout to detach its monitor. Select **始终置顶 (Always on top)** to keep it visible while you work. |
| Run a larger job | [Plan disk and memory](docs/operations/deployment.en.md), then [monitor progress](docs/operations/monitoring.en.md). |
| Resume a job or test a backup | [Troubleshooting and recovery](docs/operations/recovery.en.md) · [Backup, upgrades and rollback](docs/operations/reliability.en.md) |
| Change the software | [Architecture and format](docs/architecture.en.md) · [Source map](docs/source-map.en.md) · [Build layout](docs/repository-tree.en.md) |

## Run from source

Use an ordinary PowerShell session on Windows x64. The reference environment used Python 3.13.5 with Tcl/Tk 8.6.

These commands reproduce the historical dependency set. The Pillow version locked in 2.7.2.8 has critical security advisories. Keep visual similarity ordering off for images of unknown origin. Before production deployment, check the [dependency advisories, mitigation and upgrade evidence](SECURITY.en.md).

```powershell
git clone https://github.com/zmj05059/ImageArchiver.git
Set-Location ImageArchiver
python -m venv .venv
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
& $py -m pip install -e . --no-deps
& $py -m image_archiver --version
```

The expected response is `ImageArchiver 2.7.2.8-20261214`. Before your first archive, supply the matching 7-Zip, Precomp and SREP tools, verify their hashes and configure their locations. Launch the source GUI with `& $py image_archiver_gui.py`. Archiving and restoring work independently of the optional temperature sensor. [Backend setup and first archive](docs/quickstart.en.md)

## What ships in 2.7.2.8

Build `882b648fb405` was produced on November 22, 2026. On November 23 the maintainer confirmed delivery and reported that the GUI opened as expected. The delivered CLI passed a full archive/verify/restore exercise with five generated files. A larger real-photo workload is pending. The delivery record identifies the CLI, GUI and original Windows ZIP by SHA-256 and links the result to its inventory. [Delivery record](provenance/delivery-2.7.2.8.json) · [File inventory](provenance/candidate-files.json) · [Verification coverage](docs/verification.en.md)

The source delivery baseline is tagged `archive-2.7.2.8`. The public `v2.7.2.8` tag also includes maintenance documentation and repository checks. The default source rebuild uses a generic icon. Optional sensor components are supplied separately. [Changelog](CHANGELOG.en.md) · [Third-party notices](THIRD_PARTY_NOTICES.en.md)

## Participate

For a large-image field report, record the input size, peak memory, elapsed time and per-file restore comparison from the same run. File routine issues with a redacted excerpt. Use the private channel for potential data disclosure, writes outside the restore directory or unexpected elevation. [File a field report](https://github.com/zmj05059/ImageArchiver/issues/new/choose) · [Security policy](SECURITY.en.md) · [Contributing](CONTRIBUTING.en.md) · [Project history](docs/history.en.md)
