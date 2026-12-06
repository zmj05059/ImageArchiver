# 第三方组件记录

**简体中文** · [English](THIRD_PARTY_NOTICES.en.md)

此仓库只交付源码与资料。可选的本地二进制构建会使用操作者显式提供的工具。工具的文件身份以 [tools.lock.json](tools/tools.lock.json) 为准；兼容的新版本在更新锁之前也要独立复核。

| 组件 | 冻结基线中的版本 / 用途 | 记录及上游 |
| --- | --- | --- |
| 7-Zip | 26.02 x64，外层容器，要求同目录匹配的 7z.dll | [7-Zip](https://www.7-zip.org/)；本地版本的 License.txt 随工具留存。 |
| Precomp | 0.4.8 x64 开发构建，受控的可逆预处理 | [precomp-cpp](https://github.com/schnaader/precomp-cpp)；主项目及附带组件分别核对。 |
| SREP | 3.2 x64，重复数据处理 | 原构建保存的取得来源未建立独立公开分发许可，公开包应由权利人另审。 |
| Pillow | 12.3.0，用于隔离的缩略图相似度排序 | [项目与版本许可](https://github.com/python-pillow/Pillow/blob/12.3.0/LICENSE)。 |
| psutil | 7.2.2，用于资源采样与容量计划 | [psutil 项目](https://github.com/giampaolo/psutil)。 |
| Python / PyInstaller / Tk | 3.13.5 / 6.21.0 / Tcl/Tk 8.6，交付运行时及打包 | [Python 许可](https://docs.python.org/3/license.html)、[PyInstaller](https://pyinstaller.org/)。 |
| Core Temp | 历史用户指定 1.20.1.150，SDK v1 CLR4 可选回调 | [Core Temp 开发资料](https://www.alcpu.com/CoreTemp/developers.html)、[商用页面](https://www.alcpu.com/CoreTemp/commercial.html)。本库不附供应商程序、SDK 及插件二进制。 |
| LibreHardwareMonitor | 历史参考，默认关闭且 2.7.2.8 包排除 | [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)。历史探针源码保留在 hardware_probe。 |

工具哈希只绑定该本地核验对象，不代替上游签名或许可。原交付的传感器锁与图标 SHA 见 [optional-build-assets.json](provenance/optional-build-assets.json)。记录的 VID 是请求值。传感器协议和许可互相独立。
