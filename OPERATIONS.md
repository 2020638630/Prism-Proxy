# 运行手册

## 启动与配置

在仓库根目录准备 Python 环境、复制 `.env.example` 到 `.env`，并构建前端。Windows 可运行 `setup.bat` 准备 Python 环境，前端依赖和构建单独执行。默认端口为 4000。

| 配置位置 | 内容及生效方式 |
| --- | --- |
| `.env` | 监听地址、默认模型、网关 Key、上游 Key、Vertex 开关与工作区默认目录。监听等启动配置修改后重启。网关 Key 与默认聊天模型可从控制台即时更新。 |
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

在「模型与服务 → MCP 服务」可管理本机 stdio 注册表。控制台默认使用数据目录下的 `mcp_servers.json`。显式设置 `MCP_SERVERS_CONFIG` 后使用指定文件，控制台保持只读。新增服务默认停用，启用后仍须在工作区对话的「参数」中为当前会话选择。旧客户端省略 `enabled_mcp_servers` 时，显式文件配置沿用原有自动发现行为。传 `[]` 可明确关闭该轮 MCP。写入或联网工具均需逐次审批。

探测时请先核对实际程序、参数及工作目录。确认后 Prism 只枚举工具，随后关闭进程及其进程树。注册表以本机 JSON 保存启动参数，请勿把密钥放入参数。MCP 程序是以当前用户权限运行的本机程序，应仅注册信任的服务。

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

启动时先检查 `127.0.0.1:4000`。通过身份及监听进程校验的 Prism 会被复用，控制台标记「外部实例」，托盘禁用重启。无法识别的端口占用会显示冲突。

没有外部实例时，桌面壳依次查找 `PRISM_DESKTOP_ROOT`、引导页保存的目录和内置运行时。开发目录须包含 `prism_gateway.py`、`.venv/Scripts/python.exe` 和已构建的 `web/dist/`。源码树中的开发构建也支持从可执行文件的祖先目录发现项目。

独立安装版从安装目录的 `runtime/` 启动 Python，`app/` 提供只读程序和模板。用户状态保存在 Tauri 应用数据目录，默认是 `%APPDATA%\io.prismproxy.desktop`，包括 `.env`、模型配置、会话、账本和 `logs/proxy.log`。引导页的「打开日志目录」使用同一数据目录。桌面托管固定监听 `127.0.0.1:4000`，其他监听配置继续通过 Web 网关直跑使用。

就绪检查会访问 `/healthz`、`/openapi.json`、`/dashboard` 及其同源 JS 和 CSS 入口。缺少 WebView2 时，NSIS 使用在线安装引导。Colab 本地可连接已启动的隧道。使用本机脚本管理 Colab 时，需在用户可写目录单独配置 `COLAB_CLI_PATH` 和 `STUDIO_SHARE_SCRIPT_PATH`。

### 窗口与托盘操作

- 关闭窗口或按 Alt+F4 会收起到托盘，托盘图标可重新打开。窗口尺寸、位置和最大化状态随应用保存。
- 「重启托管网关」和「退出 Prism」只清理本桌面壳创建的进程树。退出先请求 Python 正常收尾，超过 6 秒后清理剩余进程。外部实例继续运行。
- 「Colab 看门狗」点击后读取当前状态，下一次打开托盘菜单可见结果。启动或释放 Colab 算力仍在控制台进行。
- 桌面主窗口只导航到固定的本地控制台页面，窗口能力只授予 `127.0.0.1:4000` 的主 WebView。如需打开外部链接，请复制链接到系统浏览器。

### 从 1.1.0 升级

1. 备份用户数据目录（包含密钥，请妥善保管），从托盘菜单彻底退出 Prism。若另行启动了外部网关，单独管理该实例。
2. 在同一 Release 下载平台安装包与 `SHA256SUMS.txt`，按下文核验文件名与 SHA-256。Windows 在原安装位置运行 `Prism_1.2.0_x64-setup.exe`，macOS 将已核验的 Prism.app 替换到原位置。
3. 沿用原用户账户及数据目录启动。在控制台检查既有模型、预算、用量及历史会话。用户自定义数据目录的安装需保留原 `PRISM_DATA_DIR` 配置。

桌面壳默认至多每 24 小时查询一次 GitHub 最新正式版。桌面「外观与对比度设置」提供「自动检查更新」开关和「检查更新」按钮，关闭自动检查后仍可手动检查。开关、最近尝试时间与缓存版本保存在 Tauri 应用配置目录的 `update-settings.json`。离线或请求受限时沿用缓存。有更新时可手动打开固定发布页，校验和安装均由用户执行。纯 Web 控制台不执行版本查询。

### 构建 1.2.0 独立安装包

在 Windows x64 构建机安装 Python 3.12+、Node 22、Rust MSVC 工具链、Visual Studio C++ Build Tools 和 Windows SDK。然后在仓库根目录执行。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
python -I -B tools/bundle_runtime.py
npx.cmd --yes --package @tauri-apps/cli@2.13.0 -- tauri build --ci -- --locked
```

如果本机正在运行网关，可用 `npm.cmd --prefix frontend run build -- --outDir "$env:TEMP/prism-m7-web" --emptyOutDir` 构建到临时目录，再用 `python -I -B tools/bundle_runtime.py --web-dist "$env:TEMP/prism-m7-web"` 组装。打包脚本验证锁定的 CPython 归档和依赖轮子的 SHA-256，并用独立解释器执行导入和随机回环端口启动探测。组装结果和清单位于被 Git 忽略的 `src-tauri/runtime-bundle/`。

发布流水线仅在 `v*` 标签推送或手动触发时构建。手动触发同样执行双平台清单校验与合并（统一 LF 换行）并上传 Actions 工件；版本匹配的标签构建与清单校验全部通过后发布安装程序、桌面 EXE、macOS 产物和合并后的 `SHA256SUMS.txt`。普通 `cargo check --locked` 与 `cargo test --locked` 可在尚未组装资源的开发目录执行。

验证 Windows Job 的优雅退出和子进程回收，可从项目虚拟环境运行合成网关用例。该用例不占用服务端口。

```powershell
$env:PRISM_DESKTOP_TEST_PYTHON = Join-Path $PWD '.venv\Scripts\python.exe'
cargo test --locked --manifest-path src-tauri/Cargo.toml -- --ignored managed_python_exits_gracefully_and_reaps_its_child
```

### 发行包溯源与校验

在仓库根目录运行以下命令，在 Release 目录生成 `SHA256SUMS.txt`。

```powershell
$release = Resolve-Path 'src-tauri/target/release'
$entries = 'bundle/nsis/Prism_1.2.0_x64-setup.exe', 'prism-desktop.exe'
$sums = $entries | ForEach-Object {
  $item = Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $release $_)
  '{0}  {1}' -f $item.Hash.ToLowerInvariant(), $_
}
[System.IO.File]::WriteAllText((Join-Path $release 'SHA256SUMS.txt'), ((@($sums) -join "`n") + "`n"), [System.Text.Encoding]::ASCII)
```

下载后用 `Get-FileHash -Algorithm SHA256 -LiteralPath <文件>` 核对对应行。安装后对安装目录中的 `prism-desktop.exe` 校验哈希，再核对引导页、托盘或控制台显示的 Git 短 SHA。本地工作区有变更时，构建短 SHA 带 `-dirty` 后缀。正式分发时，使用干净提交重新构建并随包保存校验文件。

### Windows Sandbox 验收

1. 在启用了 Windows Sandbox 的 Windows 10/11 x64 上打开干净会话。把安装包和校验清单复制到沙盒并核对 SHA-256。用 `where.exe python`、`where.exe node`、`where.exe cargo` 检查路径。系统自带的 Python 商店别名不代表安装了 Python。
2. 双击安装包并从开始菜单打开 Prism。检查首次配置引导、控制台资源和 Tauri 应用数据目录中的日志。若需下载 WebView2，沙盒应有网络。
3. 用隔离测试配置检查托盘重启和退出后端口是否释放。覆盖安装后检查模型配置和会话仍在。最后卸载，确认桌面和托管进程均已退出。

### 签名与 ARM64

可在公开发布页、许可证和构建流程准备好后，向 SignPath Foundation 申请免费 OSS 签名，提交项目地址、发行下载地址及构建与签名说明。获批后，将签名纳入发布流程并对签名后的文件重新计算 SHA-256。可信签名能显示发布者并积累信誉，SmartScreen 对新二进制仍可能提示。见 [SignPath OSS 条件](https://signpath.org/terms) 和 [Microsoft SmartScreen 信誉说明](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)。

Windows 发布目标为 x64。后续 Windows ARM64 需要独立锁定原生 CPython 与依赖轮子，使用 ARM64 MSVC 目标构建，并在 ARM64 Windows 上验收安装、启动、退出和升级。

## macOS 桌面端

Apple Silicon 发布使用原生 arm64 的独立运行时。应用先识别 4000 端口上已运行的外部 Prism，随后查找 `PRISM_DESKTOP_ROOT`、引导页存储的开发目录和内置资源。开发目录需包含真实文件 `.venv/bin/python3` 或 `.venv/bin/python3.12`，不接受符号链接，可用 `python3.12 -m venv --copies .venv` 创建。安装版程序位于应用资源目录，用户配置、账本和日志位于 `~/Library/Application Support/io.prismproxy.desktop/`。关闭窗口或按 ⌘W 收起主窗，点击 Dock 恢复，⌘Q 退出并清理托管的网关进程组。已有外部网关会保留。

### 原生构建与发布

构建机需要 Xcode Command Line Tools、原生 Rust、Python 3.12 和 Node 22。Apple Silicon 可在仓库根目录执行以下命令。预览已有服务时，前端输出到临时目录。

```bash
dist=$(mktemp -d)
npm --prefix frontend ci
npm --prefix frontend run build -- --outDir "$dist" --emptyOutDir
python3.12 -I -B tools/bundle_runtime.py --target aarch64-apple-darwin --web-dist "$dist"
cargo check --locked --manifest-path src-tauri/Cargo.toml
cargo test --locked --manifest-path src-tauri/Cargo.toml
```

在 Intel Mac 上可将打包目标替换为 `x86_64-apple-darwin`，仍需使用该架构的原生开发环境。两种 CPython 归档和轮子均锁定 SHA-256。Intel 使用 PyPI 提供的 `cryptography 48.0.1` 通用轮子。当前 CI 发布 Apple Silicon 产物，Intel 原生启动需独立复验。 [CPython 发布页](https://github.com/astral-sh/python-build-standalone/releases/tag/20261026) [Intel 使用的 PyPI 轮子](https://pypi.org/project/cryptography/48.0.1/#files)

生成可分发包以 `.github/workflows/release.yml` 的 macOS 步骤为准。它构建 Tauri `.app`，复制保留相对软链的内置运行时，复验应用资源，再签名并生成 DMG 与应用 ZIP。手动触发也会校验并合并双平台 `SHA256SUMS.txt`（LF 换行）且只上传 Actions 工件；版本匹配的标签需两个平台与清单校验均通过才发布到同一个 Release。

若需要公证，在仓库 Actions Secrets 配置 `APPLE_CERTIFICATE`（Base64 编码的 Developer ID Application P12）、`APPLE_CERTIFICATE_PASSWORD`、`APPLE_SIGNING_IDENTITY`（证书标识）、`APPLE_ID`、`APPLE_PASSWORD`（App 专用密码）和 `APPLE_TEAM_ID`。公证模式为运行时 Mach-O 文件和外层应用重新签名，再公证并验证应用与 DMG 的装订票据。凭据不全时，流水线生成带 `_unnotarized` 后缀的 ad-hoc 签名社区构建。 [Apple 公证文档](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution)

### 下载校验与首次打开

```bash
shasum -a 256 Prism_1.2.0_arm64*.dmg
```

将输出与同一发布的 `SHA256SUMS.txt` 对应行比较。打开 DMG 并将 Prism 拖入「应用程序」。确认签名状态和来源后，社区包可以在「系统设置 → 隐私与安全性」选择「仍要打开」。也可对已核验且信任的这一个安装副本运行以下命令，再重新打开应用。

```bash
xattr -dr com.apple.quarantine /Applications/Prism.app
```

### Mac 真机验收

1. 在干净 Apple Silicon Mac 上安装，验证内置 Python 启动、`/healthz`、看板和静态资源，以及数据与日志写入用户目录。
2. 启动前占用 4000 端口，分别验证外部 Prism 复用和非 Prism 进程的错误提示。退出应用后核对外部进程仍在。
3. 验证引导页重试、目录选择和 Finder 打开日志，并从控制台复验这些引导命令不可调用。
4. 验证窗口交通灯、浅色、深色、强对比度、⌘C/V/X/A/Z、⌘W、⌘Q、Dock 恢复和模板托盘。确认退出后托管网关及同组子进程均结束。
5. 对公证包分别核验应用和 DMG 的 `xcrun stapler validate`，并检查安装后的 Gatekeeper 首次打开行为。

## 配置自定义通道和客户端

在「模型与服务 → 平台与通道」添加自定义通道。通道标识用作模型 ID 前缀，填入上游 API 根地址，例如 `https://example.com/v1`。公网用 HTTPS，本机回环可用 HTTP。模型发现与自定义通道转发会校验连接地址，直接连接且禁止跟随重定向。「拉取上游模型」仅执行上游模型列表读取，选中的模型保存后才进入 Prism 模型目录。

服务端网关 Key 与默认模型写入数据目录的 `.env`，并即时生效。对于这两项，`.env` 覆盖同名宿主环境变量。通过控制台清除 Key 需要确认由 Prism 直接启动并仅监听回环，且 CORS 未配置通配符。轮换后其他标签页和客户端需更新凭据。

接入中心只生成带占位符的配置。OpenAI Chat Completions 客户端填带 `/v1` 的 Base URL，要求完整 URL 的 WorkBuddy 配置填 `/v1/chat/completions`，Anthropic SDK 与 Claude Code 网关配置填网关根地址。端点自检仅访问本机 `/healthz` 与 `/v1/models`。 [腾讯云 WorkBuddy 配置](https://cloud.tencent.cn/document/product/1831/137451) [Claude Code 网关文档](https://code.claude.com/docs/en/llm-gateway-protocol)

## 工作区多模型编排

在「AI 对话 → 项目工作区」选择「多模型编排」，从「角色配置」选择规划、执行和可选的复核模型。可以在当前浏览器保存、使用或删除命名角色预设；预设保存模型 ID。编排任务支持文本和文本附件。图片任务可使用单模型工作区。

「先确认计划」默认开启。完成只读调研后可离开页面，重新进入同一会话即可继续批准、补充意见重规划或取消。关闭开关时，当前页面收到完整计划后自动发起第二次请求；页面在这之前关闭，计划仍可手动批准。执行期间使用计划卡记录的权限和 MCP 选择，审批入口与单模型工作区一致。

执行结束前可从本轮改动入口撤销已提交的文件改动。复核封存时按文件比较受控操作前后的字节，已撤销的 checkpoint 排除在外。无净变化或未选择复核模型时跳过 Reviewer。之后进行的回滚会保留此前的复核结论作为历史记录。终端和 MCP 的外部文件副作用可能未纳入复核。

计划快照随会话保存在原有 JSONL 日志中，每次状态记录刷盘完成后才发布对应事件。归档、恢复与会话一起进行。待批准状态可跨网关重启恢复，运行中异常退出的修订显示失败，避免重跑已产生副作用的执行任务。部署沿用现有单进程会话存储。同一修订的重复批准返回冲突，可刷新查看最新状态。

三个阶段各自经本机网关鉴权、脱敏和限额准入，真实用量按实际模型调用入账。已有会话的软限额延续规则、RPM 和硬熔断继续生效。编排用量日志的 observation 包含阶段、角色及计划标识，可据此关联同一次修订。
