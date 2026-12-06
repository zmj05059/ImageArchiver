# 许可与分发范围

**简体中文** · [English](LICENSING.en.md)

本仓库用于公开查阅与维护 ImageArchiver 源码。项目目前尚未指定开源许可证。复制、修改或再分发项目代码前，请向权利人确认适用授权。历史交付收据记录的是当时本地归档的范围。GitHub 对存储库许可文件有单独说明。 [GitHub Docs](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)

| 内容 | 本目录保存 | 分发说明 |
| --- | --- | --- |
| 项目 Python、项目自写 C#、文档与测试 | 源码和来源清单 | 确认作者及贡献者权利，选择并添加明确许可。 |
| 压缩后端 | 版本与 SHA-256 清单 | 从权利人或可信本地来源获得；独立审查 SREP 和 Precomp 及其附带组件的再分发条件。 |
| Core Temp 程序与 SDK | 本地可选构建的包锁指纹；自写桥接源码 | 原包内的 SDK-License.txt 要求分发前联系作者。仓库提供项目自写桥接源码；原 Windows ZIP、供应商程序和接口 DLL 留在本地。 |
| 交付使用的自定义 ICO | 文件名与 SHA-256 | 确认资产权利。没有该资源时构建使用默认图标。 |
| 原有 ZIP、安装包、原始数据、日志 | 只保留必要的版本摘要和校验值 | 审查脱敏。不要把私人文件、日志中的路径、现场配置或原件一并上传。 |

详见[第三方组件记录](THIRD_PARTY_NOTICES.md)。为保留本地交付范围，新的构建入口要求使用本地锁定依赖，不自动下载或替换文件。
