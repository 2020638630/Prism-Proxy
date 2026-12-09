# 变更日志

本文件记录 Prism 已发布的主要变更，采用 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 的分组。发布记录以提交标识。

## [1.1.0] - Windows x64 与 macOS Apple Silicon 独立安装包

- NSIS 安装包内置锁定版本的 CPython 3.12、网关和控制台，安装端无需准备 Python、Node 或 Rust。
- 桌面端按外部实例、开发者指定目录、内置运行时的顺序启动。内置程序资源与 Tauri 用户数据目录分离。
- 发布流水线验证独立运行时启动并生成安装包、桌面 EXE 和 SHA-256 清单。参见 [构建与干净机验收](OPERATIONS.md#windows-桌面端)。

- 新增 macOS 原生交通灯、菜单、Dock 恢复、模板托盘图标与托管网关进程组清理。
- 新增 Apple Silicon `.dmg` 与 `.app.zip` 发布流程、可选 Apple 签名与公证，并将两平台产物合并到同一份 `SHA256SUMS.txt`。参见 [macOS 构建与真机验收](OPERATIONS.md#macos-桌面端)。

## [1.0.1] - Windows 技术用户版

- 就绪检查验证控制台引用的同源 JS 和 CSS 入口实际可读。缺少入口文件时显示引导页。
- 本地引导页支持选择并保存 Prism 目录、重新检测、打开项目日志、最小化和收起到托盘。
- 桌面托管以 Python 隔离模式启动。引导页、托盘和桌面控制台显示版本及 Git 短 SHA，NSIS 显式启用 WebView2 下载引导。
- 发布文件的 `SHA256SUMS.txt` 生成及核验步骤见 [运行手册](OPERATIONS.md#发行包溯源与校验)。

## [e8b4f15] - 2026-12-06

### 新增

- 项目工作区提供本机目录浏览。Agent 增加 `tree`、`grep` 的 `files_only` 模式及每轮的工作区概览。
- 本机归档支持列表、恢复、单条永久删除和按确认范围批量清理。会话详情提供消息时间戳。
- 对话支持 Markdown、静态 HTML/SVG 预览及离线 Mermaid。图表支持大屏缩放、拖动和 SVG 导出，并加入浏览器预览安全回归。

### 变更

- 控制台升级至 UI v2.2，更新导航、会话侧栏、对话输入区、审批卡和回复底栏。
- Agent 接近步数上限时提示收敛。超出上下文阈值时可折叠早期工具输出，达到预算时可尝试不带工具的总结。

### 安全

- 本机目录浏览、Agent 扫描和归档操作使用固定目录句柄，拒绝符号链接和 Windows Junction。归档恢复及清理核对操作目标，批量清理额外校验确认列表中的文件版本。
- HTML/SVG 采用静态净化预览。Mermaid 在带 CSP 的隔离 iframe 中渲染并净化 SVG。Markdown 外部图片需要点击打开。

## [fb3bf0a] - 2026-12-04

### 新增

- 首次开源发布。提供本地 OpenAI 兼容聊天与生图网关、模型和价格配置、用量账本、限额及会话统计。
- 提供用量看板、模型与服务、AI 对话和 Colab 算力控制台。
- 内置工作区 Agent 支持本机会话持久化、文件与命令审批和文件撤销。Colab 生图支持显存预算与到期、空闲释放看门狗。
- 提供网关鉴权、浏览器来源限制、出站脱敏及可配置工具恢复建议。

[e8b4f15]: https://github.com/2020638630/Prism-Proxy/commit/e8b4f15
[fb3bf0a]: https://github.com/2020638630/Prism-Proxy/commit/fb3bf0a
