# Prism（棱镜）

Prism（棱镜）把多个模型服务汇聚到一个本地网关，并提供工作区 Agent 与极简液态玻璃（Prism Optical）控制台。用统一的 OpenAI / Claude 兼容接口接入 AI Studio、DeepSeek、Ollama 和其他模型服务，在同一个控制台里切换模型、管理配置和限额、查看用量、对话与管理 Colab 生图算力。

## 能做什么

| 入口 | 功能 |
| --- | --- |
| [用量看板](http://127.0.0.1:4000/dashboard) | 查看请求、Token、缓存、估算费用和全局限额，支持按会话筛选。 |
| [模型与服务](http://127.0.0.1:4000/model-settings) | 管理通道、模型列表、价格、限额、连通性测试与本地代理端点。 |
| [AI 对话](http://127.0.0.1:4000/model-settings?tab=chat) | 普通对话、可恢复的 Agent 会话，以及带文件审批的工作区模式。 |
| [Colab 算力](http://127.0.0.1:4000/studio) | 通过本机或 WSL2/Colab 隧道生图，含看门狗到期/空闲释放与 97% 显存动态预算监控。 |

## 快速开始

需要 Python 3.12 或更新版本。构建控制台请使用 Node.js 22.13 或更新的 22.x 版本。Python 代理和内置 Agent 在运行时无需 Node.js。

在 Windows 的仓库根目录执行以下命令。

```powershell
git clone https://github.com/2020638630/Prism-Proxy.git
cd Prism-Proxy
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
npm --prefix frontend ci
npm run build
```

编辑 `.env`，为要使用的通道填入凭据。示例配置默认使用 `aistudio/gemini-3.8-flash`，对应 `GOOGLE_AI_STUDIO_KEY`。使用 DeepSeek 等其他通道时，按 [providers.json](providers.json) 中的 `api_key_env` 填写密钥，并相应调整 `DEFAULT_MODEL`。本机 Ollama 可直接使用已有模型标签。

```powershell
.\start_proxy_daemon.bat
Invoke-RestMethod http://127.0.0.1:4000/healthz
```

在终端查看实时日志时运行 `start_proxy.bat`，停止服务时运行 `stop_proxy.bat`。也可直接运行 `.\.venv\Scripts\python.exe prism_gateway.py`。构建产物在 `web/dist/`，首次构建应在启动代理前完成。

## 接入客户端

- **API Base URL** 使用 `http://127.0.0.1:4000/v1`。
- **模型 ID** 从 `GET /v1/models` 获取，优先填写完整通道名，如 `deepseek/deepseek-flash`、`aistudio/gemini-3.8-flash` 或 `ollama/qwen2.5:7b`。
- **API Key** 使用 `.env` 中的 `PROXY_API_KEY`。上游密钥由代理管理。设置网关 Key 后，模型列表和推理接口同样要求 Bearer 鉴权。
- **会话 ID** 可随请求发送 `X-Session-ID`。同一会话使用同一个值，不同会话使用不同的值。

`test_proxy.bat` 默认只检查 `/healthz` 和 `/v1/models`，并读取本机配置中的网关 Key。显式运行 `test_proxy.bat --live` 会额外测试一次普通推理和一次流式推理。控制台的「连通性测试」也会调用真实模型，可能消耗额度。

默认停用 Vertex 原生模型、Vertex MaaS 和 Claude on Vertex。AI Studio 走独立通道。需要使用这组通道时，显式设置 `VERTEX_ENABLED=1` 并填入对应的 Google Cloud 配置。

## 使用工作区 Agent

在 [AI 对话](http://127.0.0.1:4000/model-settings?tab=chat) 中选择「项目工作区」，在内置目录浏览器中选择或输入本机绝对路径，再按任务选择模型与权限。

| 权限 | 行为 |
| --- | --- |
| 只读 | 浏览目录结构、查找、搜索和读取文件。选择支持图片输入的模型后可读取图片。 |
| 询问 | 预览新建、修改或回收提案。命令显示完整内容和工作目录，批准或拒绝后继续同一轮。 |
| 自动 | 新建和修改可直接应用，保留撤销记录。命令和移到回收站仍有审批。 |

Agent 可加载根目录的 `AGENTS.md` 或 `CLAUDE.md`。项目工作区在每轮探索前通过 `workspace_overview` 生成有界的目录与项目清单概览。Agent 可以先用 `tree` 定位模块，再用 `grep` 的 `files_only` 模式按匹配行数定位文件。接近步数预算时提示 Agent 收敛，达到上限后尝试发起一次不带 `tools` 的阶段性总结。

会话、工具调用和结果存放在本机 JSONL。刷新后可以续聊，也可以换模型、手动压缩上下文或归档会话。「已归档会话」支持恢复、单条永久删除和对确认时列表中的会话批量清理。审批、撤销和上下文预算见 [运行手册](OPERATIONS.md#工作区与审批)。

## 对话预览

HTML 和 SVG 提供隔离的静态预览。Mermaid 使用随控制台构建的本机渲染器，支持在大屏预览中滚轮缩放、按住右键拖动和导出净化后的 SVG。Markdown 外部图片改为点击链接打开。

## 界面截图

待补图。计划展示工作区 Agent 的文件审批、已归档会话面板和 Mermaid 大屏预览。

## 文档

- [API 参考](API.md) · 聊天、生图、会话和工具恢复接口。
- [运行手册](OPERATIONS.md) · 配置、权限、日志、Colab 看门狗与用量。
- [模型与价格维护](MODEL_SOURCES.md) · 官方信息源和复核流程。
- [安全策略](SECURITY.md) · 本机访问边界、凭据隔离与漏洞反馈方式。
- [变更日志](CHANGELOG.md) · 公开发布和功能更新记录。

## 离线测试

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
npm run build
npm --prefix frontend run test:preview
```

回归测试使用模拟上游和临时数据目录。预览安全回归需要 Chromium 系浏览器，可用 `PRISM_PREVIEW_BROWSER` 指定可执行文件。Windows 符号链接用例可能受测试账号权限影响。

本项目采用 [MIT 许可证](LICENSE)。


## Windows 原生桌面端

Prism 桌面壳用系统 WebView2 打开同一个本地控制台。它可以复用已运行的 Prism，也可以从本机 Prism 目录启动网关。托盘提供 AI 对话、用量看板、Colab 算力和托管网关重启入口。

在 Windows 上安装 Rust MSVC 工具链、Visual Studio C++ Build Tools、Windows SDK 和 WebView2 Runtime 后，从仓库根目录执行以下命令。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
npx.cmd --yes --package @tauri-apps/cli@2.13.0 -- tauri build --ci -- --locked
```

Windows 技术用户版 `1.0.1` 的 NSIS 安装包位于 `src-tauri/target/release/bundle/nsis/`。托管网关需要包含 Python 虚拟环境和前端构建产物的本机 Prism 目录。可在引导页选择目录，或用 `PRISM_DESKTOP_ROOT` 显式指定。版本和 Git 短 SHA 可在引导页、托盘及桌面控制台核对。生成与核验 `SHA256SUMS.txt` 的步骤见 [桌面端运行与排查](OPERATIONS.md#windows-桌面端)。
