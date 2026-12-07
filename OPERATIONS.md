# 运行手册

## 启动与配置

在仓库根目录准备 Python 环境、复制 `.env.example` 到 `.env`，并构建前端。Windows 可运行 `setup.bat` 准备 Python 环境，前端依赖和构建单独执行。默认端口为 4000。

| 配置位置 | 内容及生效方式 |
| --- | --- |
| `.env` | 监听地址、默认模型、网关 Key、上游 Key、Vertex 开关与工作区默认目录。修改启动配置后重启代理。 |
| [providers.json](providers.json) | 上游地址、密钥变量名、模型发现及兼容通道的图像能力。兼容通道配置支持热加载。 |
| [prices.json](prices.json) | 每百万 Token 的输入、输出、缓存读取估价。支持热读取。 |
| `data/provider-switches.json` | 控制台保存的兼容通道开关。 |
| `data/budget-settings.json` | 控制台保存的限额，优先于 `.env` 中对应配置。 |

兼容通道以 `api_key_env` 指向 `.env` 中的密钥变量。自建通道可配置自己的 OpenAI 兼容 `base_url`，例如 `relay`。对于支持图片输入的兼容模型，可在通道的 `image_input_models` 中声明具体上游 ID。`UPSTREAM_PROXY` 配置出站 HTTP 代理，供 AI Studio 和兼容通道使用。

`VERTEX_ENABLED=0` 会屏蔽原生 Vertex、MaaS 和 Claude on Vertex 的推理入口及模型发现。默认停用。如需使用 Google Cloud Vertex 通道，请显式设置 `VERTEX_ENABLED=1` 并配置对应的 Google Cloud 凭据。使用 AI Studio 时填 `GOOGLE_AI_STUDIO_KEY`，并选择 `aistudio/` 前缀的模型。

## 本机访问与权限

- 默认监听 `127.0.0.1`。对外监听须设置独立的 `PROXY_API_KEY`，模型列表和推理都使用该 Key。本机 Agent、会话、审批和管理接口还受本机与同源检查约束。
- 默认关闭跨站访问。需要授权浏览器来源时，使用 `CORS_ORIGINS`，以逗号分隔完整来源。配置 `*` 时必须设置网关 Key。来源拒绝会在日志中限频提示，发生在额度准入前。
- 脱敏层按配置处理常见凭据和隐私字段。会话、工具结果、图片、工作区文件预览和撤销快照属于本机数据。发送给所选模型的工作区内容仍需遵守上游和组织的数据规则。

## 工作区与审批

控制台的「项目工作区」可以浏览本机目录，默认工作区也可用 `PI_WORKSPACE_ROOT` 配置。工作区文件工具接受相对路径并校验最终目标。目录外、受保护的凭据路径和代理会话账本不可通过文件工具访问。文本使用 UTF-8，单文件上限 256 KiB。递归搜索默认跳过构建、依赖和版本控制目录。全文搜索支持有界的简单正则，超出支持范围的表达式按字面量处理。

- **审批**每次等待最多 600 秒，等待期间保持 SSE 连接。关闭页面、停止生成或超时会使待处理的审批失效。已成功执行的操作仍有效。
- **文件操作**在执行前复核目标。新建和覆盖会显示内容差异，修改保持原有换行风格。撤销使用写入前快照，若文件后来已变更，则提示冲突。Windows 上可以审批将文件移到回收站。
- **命令执行**以代理进程的本机权限运行。工作目录只决定启动位置。项目测试、构建和任意命令均须查看完整命令后审批。可复用授权仅覆盖固定版本查询，在当前会话有效。命令有输出和超时上限，取消或超时会尝试结束子进程树。
- **会话**以 JSONL 保存在 `data/agent_sessions/`。始终以服务端保存的历史为续聊依据。换模型时会按目标模型能力投影历史，部分图像或供应商专用字段会降级。压缩由所选模型生成摘要，历史仍可查看。归档位于 `data/agent_sessions/archived/`。从「已归档会话」恢复记录，或永久删除单条记录及本次明确确认的列表。

### 大仓库探索与上下文预算

- 工作区 Agent 在每轮探索开始时生成一次有界的 `workspace_overview`，在该轮中复用。可用 `tree` 浏览模块结构，用 `grep` 的 `files_only` 模式按匹配行数排序，再按需读取具体文件。
- `AGENT_MAX_STEPS` 默认 30，整数取 5–60 的范围内值，未设置或非整数使用默认值。写入 `.env` 后需重启进程。剩 2 步和 1 步时，Agent 在当轮工具结果中收到收敛提示。预算用尽时尝试发起不带 `tools` 的总结请求，仍受上下文与回合的限制。
- 请求超出运行时上下文阈值时，优先折叠早期、较长的工具输出。自动折叠、预算提示和临时总结指令仅用于当次上游请求，不写入 `.jsonl`。工具原始记录仍保留，成功生成的总结作为助手回复保存。这与手动压缩会话是两项操作。

## 生图服务

默认的 `colab-image` 通道将请求转给本机 `127.0.0.1:8000` 的 OpenAI 兼容服务。可以接自己的本机服务，也可以用 SSH 转发 Colab 生图服务。若上游启用了鉴权，配置 `COLAB_IMAGE_API_KEY`。

Windows 上默认使用随 Prism 提供的 `colab/qwen_image_cli.py` 与 `colab/share_studio.py`。可用 `COLAB_CLI_PATH` 和 `STUDIO_SHARE_SCRIPT_PATH` 覆盖路径，相对路径以 Prism 项目目录为基准。环境变量显式留空时禁用对应功能，仍可直连本地生图服务。路径配置在重启 Prism 后生效。临时分享由用户手动开启，需自行安装 `cloudflared` 并将它加入 PATH。

Colab 控制需要 WSL2 内通过 pip 或 uv 安装、已授权的官方 `google-colab-cli`。可设 `COLAB_WSL_DISTRO`（默认 `Ubuntu-22.04`）和 `COLAB_BIN`（默认 `/root/.local/bin/colab`）。如需指定 SSH 私钥，可将 `COLAB_SSH_KEY` 设为 WSL 内的路径，留空使用 OpenSSH 的默认密钥查找。只有显式启动会申请新运行时。

Prism 将工作台操作限定为 `qwen-img` 会话。远端看门狗默认在启动 2 小时后释放运行时，提前 5 分钟预警。心跳超出 30 分钟且所有 GPU 的利用率均低于 5% 时也会释放。确认 Colab 成功返回图像后，Prism 才会在后台发送心跳，每个代理进程至少间隔 60 秒。绝对截止、空闲释放和续期后的 6 小时剩余时长上限在远端执行。停机后 Prism 会再次查询原运行时，确认它已释放。

- `GET /local/colab-watchdog` 返回看门狗、GPU 与显存状态。显存预算以总显存的 97% 为上限，由已观测用量计算剩余值。当前生图 CLI 只报告总量和已用量，驱动、权重与 KV 缓存等模型分项为 `null`。
- `POST /local/colab-watchdog/extend` 只接受本机同源请求，`minutes` 默认为 30，允许 1 到 60 的整数。响应不缓存，Prism 没有提供禁用看门狗或解除续期上限的接口。

## 用量与限额

账本位于 `data/usage/`，正常结束、上游失败或断流的已观测请求会留下记录。重启会恢复当天累计用量，并重新建立会话的准入状态。看板按会话筛选汇总，限额始终按全局计算。

| 项目 | 含义 |
| --- | --- |
| `LIMIT_MODE=warn` | 只记录额度告警。 |
| `LIMIT_MODE=block` | 启用拦截。日限额达到后先限制新会话，已准入会话受 RPM 与硬熔断约束。 |
| `RPM_LIMIT` | 最近 60 秒的请求上限。 |
| `DAILY_COST_LIMIT` | 当日美元估算上限，设置为 `0` 可关闭此项。 |
| `DAILY_TOKEN_LIMIT` / `DAILY_UNCACHED_LIMIT` | 当日总 Token 和未命中缓存输入 Token 的水位。 |

费用仅供估算，实际扣费以供应商账单为准。上游明确报告缓存为零与缺少缓存报告有不同含义。缓存命中率以具备完整缓存用量的单次成功请求为样本。桥接调用已报告的消耗按实际模型合计，`proxy_usage` 提供扩展用量，`PROXY_USAGE_ENABLED=0` 可隐藏该字段。搜索附加费用和未报告用量可能造成账单差异。

## 工具恢复

`TOOL_RECOVERY_ENABLED=1` 开启工具恢复建议 API。`TOOL_RECOVERY_AUTO_ENABLED=1` 可针对已配对的明确格式错误追加阅读提示。`TOOL_RECOVERY_SUPPRESS_ENABLED=1` 可在连续两次命中时对下一次上游请求临时隐藏误用工具。三项默认关闭，互相独立。

仓库还附带可选的任务卡体检 MCP 工具 `tools/criteria_mcp.py`。安装开发依赖后可通过 stdio 使用。规则检查在本机完成，模型评审会根据 `PROXY_BASE` 和 `CRITERIA_MODEL` 经代理调用模型。如果网关启用了鉴权，请在 MCP 进程的环境中设置同一个 `PROXY_API_KEY`。

## 排障与日志

| 现象 | 检查方式 |
| --- | --- |
| 连接本机 4000 端口失败 | 先读 `/healthz`，再检查服务进程和端口。Windows 可运行 `.venv\Scripts\python.exe tools\doctor.py`。 |
| 配置通道后模型目录可见但调用失败 | 核对上游凭据、请求 ID、地区和账号权限。目录检查与生成权限分别验证。 |
| 请求返回本地 `429` | 查看用量看板的 RPM、日水位和限额模式。 |
| 响应内包含上游 `429 RESOURCE_EXHAUSTED` | 上游已拒绝调用，结合供应商的配额和状态判断。提高代理本地水位无法解除上游拒绝。 |
| 提示 `provider_disabled` | 查看通道状态或 `VERTEX_ENABLED`。AI Studio 的模型 ID 带 `aistudio/`。 |
| 工作区没有审批卡 | 检查运行模式和工作区权限。文件路径填写相对于所选根目录的路径。 |

主日志为 `logs/proxy.log`。后台启动输出保存在 `logs/console.out.log` 和 `logs/console.err.log`。可用请求 ID 关联 `request_shape` 与 `request_usage`。常规用量诊断以计数、摘要和匿名引用为主。分享日志前，请检查内容是否含本机路径、请求片段或上游错误细节。

## 回归验证

```powershell
.\.venv\Scripts\python.exe -m black --check .
.\.venv\Scripts\python.exe -m pytest -q
npm --prefix frontend run build
npm --prefix frontend run test:preview
```

预览回归使用 Chromium 系浏览器与临时回环端口。可用 `PRISM_PREVIEW_BROWSER` 指定浏览器可执行文件。通过时输出 `Preview regression passed with zero requests to the probe endpoint.`。CI 在 Ubuntu 上运行全量 Python 与浏览器检查，在推送 `main` 或手动运行时补测 Windows 目录浏览、Junction、固定句柄和归档边界。

## 源码与本机数据

源码按 [MIT 许可证](LICENSE) 提供。提交源码、模板配置、依赖锁文件、测试和公开文档。密钥、虚拟环境、用量账本、会话数据和未公开的样本应保存在本机。提交前可用以下命令检查暂存文件和忽略规则。

```powershell
git status --short
git diff --cached --name-only
git check-ignore .env data/ logs/ Temp/ docs/ .venv/ web/dist/
```


## Windows 桌面端

### 托管目录与端口

`1.0.1` 的托管目录需要包含 `prism_gateway.py`、已安装项目依赖的 `.venv/Scripts/python.exe` 和 `npm --prefix frontend run build` 生成的 `web/dist/`。查找顺序为显式设置的 `PRISM_DESKTOP_ROOT`、引导页保存的目录、可执行文件的父目录。引导页会显示生效目录及来源。选中有效目录后点「重新检测」。配置保存在 Tauri 应用数据目录下的 `desktop-config.json`。

就绪检查确认网关身份后，从 `/dashboard` 获取入口 HTML，并验证同源 JS 和 CSS 入口存在。引导页的「打开日志目录」只打开生效项目的 `logs/`。缺少 WebView2 时，NSIS 使用在线安装引导。

启动时会检查 `127.0.0.1:4000`。如果找到外部 Prism，控制台标注「外部实例」，托盘禁用重启按钮。发现无法识别的端口占用者时，状态页提示冲突。托管网关固定监听 `127.0.0.1:4000`，并读取仓库的 `.env` 用于模型、Key 等原有配置。需要其他监听地址或端口时，继续使用 Web 网关的启动方式。

### 窗口与托盘操作

- 关闭窗口或按 Alt+F4 会收起到托盘，托盘图标可重新打开。窗口尺寸、位置和最大化状态随应用保存。
- 「重启托管网关」和「退出 Prism」只清理本桌面壳创建的进程树。退出先请求 Python 正常收尾，超过 6 秒后清理剩余进程。外部实例继续运行。
- 「Colab 看门狗」点击后读取当前状态，下一次打开托盘菜单可见结果。启动或释放 Colab 算力仍在控制台进行。
- 桌面主窗口只导航到固定的本地控制台页面，窗口能力只授予 `127.0.0.1:4000` 的主 WebView。如需打开外部链接，请复制链接到系统浏览器。

### 独立验证

在仓库根目录执行以下命令。

```powershell
cargo check --locked --manifest-path src-tauri/Cargo.toml
cargo test --locked --manifest-path src-tauri/Cargo.toml
npx.cmd --yes --package @tauri-apps/cli@2.13.0 -- tauri build --ci -- --locked
```

如需实测 Windows Job 的优雅退出与子进程回收，可用项目虚拟环境运行合成网关用例。该用例不会占用服务端口。

```powershell
$env:PRISM_DESKTOP_TEST_PYTHON = Join-Path $PWD '.venv\Scripts\python.exe'
cargo test --locked --manifest-path src-tauri/Cargo.toml managed_python_exits_gracefully_and_reaps_its_child -- --ignored
```


### 发行包溯源与校验

从仓库根目录构建完成后，运行以下 PowerShell 命令，在 Release 目录生成 `SHA256SUMS.txt`。

```powershell
$release = Resolve-Path 'src-tauri/target/release'
$entries = 'bundle/nsis/Prism_1.0.1_x64-setup.exe', 'prism-desktop.exe'
$entries | ForEach-Object {
  $item = Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $release $_)
  '{0}  {1}' -f $item.Hash.ToLowerInvariant(), $_
} | Set-Content -Encoding ascii (Join-Path $release 'SHA256SUMS.txt')
```

下载后用 `Get-FileHash -Algorithm SHA256 -LiteralPath <文件>` 核对对应行。安装后对安装目录中的 `prism-desktop.exe` 计算 SHA-256，再核对引导页、托盘或控制台显示的 Git 短 SHA。工作区有改动的本地构建带 `-dirty` 后缀。正式分发时，使用干净提交重新构建并随包保存校验文件。
