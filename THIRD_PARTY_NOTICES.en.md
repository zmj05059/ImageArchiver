# Third-party components

[简体中文](THIRD_PARTY_NOTICES.md) · **English**

The source repository contains project code and documentation. Supply the required binary tools separately for local builds. Before upgrading a dependency, verify its origin, licensing, file identity and the resulting archive/restore behavior. [Locked backend files](tools/tools.lock.json)

| Component | Reference version and role | Source or handling |
| --- | --- | --- |
| 7-Zip | 26.02 x64, outer container | Keep the matching `7z.exe`, `7z.dll` and upstream license together. [7-Zip](https://www.7-zip.org/) |
| Precomp | 0.4.8 x64 development build, reversible preprocessing | Review the main project and embedded components. [precomp-cpp](https://github.com/schnaader/precomp-cpp) |
| SREP | 3.2 x64, reducing duplicate streams | The recorded local build has no independently established permission to redistribute this binary. |
| Pillow | 12.3.0, bounded thumbnail similarity sorting | [Pillow license](https://github.com/python-pillow/Pillow/blob/12.3.0/LICENSE) |
| psutil | 7.2.2, resource sampling and planning | [psutil](https://github.com/giampaolo/psutil) |
| Python, PyInstaller and Tcl/Tk | 3.13.5, 6.21.0 and 8.6, runtime and packaging | [Python license](https://docs.python.org/3/license.html) · [PyInstaller](https://pyinstaller.org/) |
| Core Temp | Reference component 1.20.1.150, SDK v1 CLR4 callbacks | Vendor binaries, SDK and compiled plugins are supplied separately. [Developer information](https://www.alcpu.com/CoreTemp/developers.html) · [Commercial use](https://www.alcpu.com/CoreTemp/commercial.html) |
| LibreHardwareMonitor | Historical probe; disabled and excluded from the 2.7.2.8 package | Historical probe code is in `hardware_probe`. [Upstream](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) |

The sensor lock and original icon hash are listed in the [optional asset manifest](provenance/optional-build-assets.json). These hashes identify specific files. Check upstream signatures and permissions independently.
