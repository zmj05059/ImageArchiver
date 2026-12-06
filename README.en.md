# ImageArchiver

[简体中文](README.md) · **English**

ImageArchiver is a lossless cold-archive tool for Windows x64. It records relative paths, byte lengths and SHA-256 hashes so you can restore a directory of photos, videos or other files and compare the result with the originals. Large jobs are divided into independently verified blocks. After an interruption, packing can resume from blocks already committed to disk.

[Quick start](docs/quickstart.en.md) · [Build from source](docs/build.en.md) · [Operations handbook](docs/operations/index.en.md) · [Maintainer guide](CONTRIBUTING.en.md) · [Changelog](CHANGELOG.en.md)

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

```powershell
git clone https://github.com/zmj05059/ImageArchiver.git
Set-Location ImageArchiver
python -m venv .venv
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
& $py -m pip install -r packaging/requirements-windows.txt
& $py -m pip install -e . --no-deps
& $py -m image_archiver --version
```

The expected response is `ImageArchiver 2.7.2.8`. Before your first archive, supply the matching 7-Zip, Precomp and SREP tools, verify their hashes and configure their locations. Launch the source GUI with `& $py image_archiver_gui.py`. Archiving and restoring work independently of the optional temperature sensor. [Backend setup and first archive](docs/quickstart.en.md)

## What ships in 2.7.2.8

Build `882b648fb405` was produced on November 22, 2026. On November 23 the maintainer confirmed delivery and reported that the GUI opened as expected. The delivered CLI passed a full archive/verify/restore exercise with five generated files. A larger real-photo workload is pending. The delivery record identifies the CLI, GUI and original Windows ZIP by SHA-256 and links the result to its inventory. [Delivery record](provenance/delivery-2.7.2.8.json) · [File inventory](provenance/candidate-files.json) · [Verification coverage](docs/verification.en.md)

The repository contains application and bridge sources, tests, build tools and operations documentation. The archived source baseline is tagged `archive-2.7.2.8`. The original Windows ZIP includes separately distributed components. Its inventory and hashes are provided here; the default source rebuild uses a generic icon, with the sensor components supplied separately. [Licensing](LICENSING.en.md) · [Third-party notices](THIRD_PARTY_NOTICES.en.md)

To report an issue, include the version, steps, expected result and a redacted error message. For a change to the format or restore path, include an older archive readback, per-file comparison and rollback procedure. [Contributing](CONTRIBUTING.en.md) · [Project history](docs/history.en.md)
