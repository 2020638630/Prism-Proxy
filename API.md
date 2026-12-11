# API 参考

默认服务地址为 `http://127.0.0.1:4000`。OpenAI 兼容客户端使用带 `/v1` 的 Base URL。若设置了 `PROXY_API_KEY`，向 `/v1/*` 发送 `Authorization: Bearer <网关 Key>`。Anthropic Messages 也接受 `x-api-key`。下列 PowerShell 示例假定网关仅监听本机。

## 模型发现与推理

| 方法与路径 | 用途 |
| --- | --- |
| `GET /healthz` | 查看进程是否就绪及当前限额模式。 |
| `GET /v1/models` | 列出启用通道的模型和可用元数据。目录出现某个 ID 表示代理可识别该路由，账号权限由上游确认。 |
| `GET /v1/models/{model_id}` | 查询单模型记录。 |
| `POST /v1/chat/completions` | 聊天、工具调用与 SSE 流式响应。 |
| `POST /v1/images/generations` | 通过已配置的生图通道生成图片。 |

```powershell
$base = 'http://127.0.0.1:4000'
$headers = @{ 'X-Session-ID' = 'example-session' }
if ($env:PRISM_KEY) { $headers.Authorization = "Bearer $env:PRISM_KEY" }
Invoke-RestMethod "$base/v1/models" -Headers $headers
```

下例会发起一次推理。将 `model` 换成上一步列出的、你有权限使用的模型。`PRISM_KEY` 是示例命令使用的本机环境变量，值为你的代理 Key。

```powershell
$body = @{
    model = 'aistudio/gemini-3.8-flash'
    messages = @(@{role = 'user'; content = 'Reply with OK.'})
    stream = $false
} | ConvertTo-Json -Depth 5
Invoke-RestMethod "$base/v1/chat/completions" -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

- 优先使用 `provider/model`。未填写 `model` 时使用 `DEFAULT_MODEL`。拼错或停用的模型会在代理侧返回错误。启用 Vertex 的情况下，可用 `UNKNOWN_MODEL_FALLBACK=1` 允许未登记的原生模型名转发。
- `aistudio/*` 通过 Gemini 原生接口转发工具调用。Vertex 已停用时，Vertex Gemini 短名及 Vertex MaaS 别名返回 `provider_disabled`。
- 设置 `stream: true` 可接收 SSE，兼容 SDK 可使用 `stream_options.include_usage` 请求用量。支持的推理强度与输入类型取决于所选模型。
- `X-Session-ID` 接受 1 至 256 个无空格的可见 ASCII 字符。这个 ID 用于本地准入和统计关联，与鉴权独立。
- 对话中的工具由客户端执行。内置 Agent 的文件和命令工具使用下文的本机审批接口。可选的 Gemini 服务端桥接会发起额外上游调用。

以下是生图接口的示例请求体。

```json
{
  "model": "colab-image/qwen-image-2.1",
  "prompt": "雨后的街道",
  "size": "1024x1024",
  "n": 1,
  "steps": 30,
  "seed": -1,
  "response_format": "b64_json"
}
```

返回的图片由上游服务生成。Colab 通道需要先启动服务和端口转发，见 [运行手册](OPERATIONS.md#生图服务)。

## 本机 Agent 和管理接口

这些接口供本机控制台使用。会话、文件操作和管理写接口会校验本机来源与同源 Origin。网关 Key 规则同样适用于 `/v1/agent/*`。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /local/pi-workspace` | 查询默认工作区的 `name`、`path` 和 `instructions_file`。未配置有效目录时均为 `null`。 |
| `GET /local/pi-workspace/browse` | 浏览本机目录。可用 `path` 查询参数指定本机绝对路径。 |
| `POST /v1/agent/workspace` | 验证本机绝对目录，返回目录名、路径和项目规范文件。 |
| `POST /v1/agent/chat` | SSE 启动一轮对话。提交 `model`、UUID `session_id`，并提供 `prompt` 或以非空用户消息结尾的 `messages`。可选 `images`（顶层附件须与 `prompt` 同传）和 `reasoning_effort`。工作区模式设置 `workspace: true`，可用 `workspace_path` 指定绝对目录，省略时尝试 `PI_WORKSPACE_ROOT`。可用 `workspace_permission` 选择权限，默认为 `read_only`。 |
| `POST /v1/agent/changes/{identifier}` | 提交 `session_id`、`approve` 和可选 `allow_prefix`。`/v1/agent/approvals/{identifier}` 提供同样的功能。 |
| `GET /v1/agent/sessions` | 列出最近会话。 |
| `GET /v1/agent/sessions/{session_id}` | 恢复对话、工具记录和上下文估计。 |
| `DELETE /v1/agent/sessions/{session_id}` | 将活跃会话移入本机归档，返回 `{"status":"archived"}`。 |
| `GET /v1/agent/sessions/archived` | 返回 `{"sessions":[...]}`，最多 100 条可读取的归档摘要。 |
| `DELETE /v1/agent/sessions/archived` | 永久删除请求体中明确确认的归档条目。 |
| `POST /v1/agent/sessions/archived/{session_id}/restore` | 恢复一条归档，返回 `status: "restored"` 和 `session_id`。 |
| `DELETE /v1/agent/sessions/archived/{session_id}` | 永久删除一条归档，返回 `status: "purged"` 和 `session_id`。 |
| `POST /v1/agent/sessions/{session_id}/compact` | 使用指定 `model` 生成交接摘要，会调用上游模型。 |
| `POST /v1/agent/undo/{undo_id}` | 提交 `session_id`，撤销对应的自动写入。文件变化时返回冲突。 |

### 本机目录浏览

省略或传入空的 `path` 时，从网关项目目录的上一级开始。响应包括 `path`、`name`、`parent`（根目录为 `null`）、`instructions_file`（未找到为 `null`）、`roots`、`shortcuts` 和 `entries`。根目录和快捷入口包含 `name`、`path`；子目录还包含 `is_repo`，最多返回 300 项。路径无效或包含符号链接、Junction 时返回 `400`。访问边界或目录权限不符时返回 `403`。

本机接口检查回环对端与 Host。GET 可省略 `Origin`，写操作须提供与控制台匹配的同源 `Origin`。配置了网关 Key 时，`/v1/agent/*` 还须带 Bearer。

### 归档确认

摘要中的 `archive_version` 是由文件元数据生成的版本值，`archived_at` 取文件最后修改时间。批量删除请求的 `targets` 必须包含 1–100 项，每项提供 UUID `session_id` 和列表返回的 `archive_version`（64 个小写十六进制字符）。

```json
{
  "targets": [
    {
      "session_id": "00000000-0000-4000-8000-000000000001",
      "archive_version": "0000000000000000000000000000000000000000000000000000000000000000"
    }
  ]
}
```

示例值仅用于展示格式。客户端应在确认时固定列表中的 ID 和版本。重复 ID、条目已不存在或版本冲突会在删除前返回 `409`，客户端应刷新列表后重新确认。缺少请求体或字段格式无效返回 `422`。成功时返回 `status: "purged"` 和实际删除数 `purged`。执行阶段若部分失败，返回 `status: "partial"`、`purged` 和失败 ID 列表 `failed`。单条恢复和删除仅使用路径中的 UUID，找不到对应归档时返回 `404`，文件状态冲突时返回 `409`。

### Agent 流式事件

`workspace_permission` 的值为 `read_only`、`ask` 或 `auto_edit`。会话绑定工作区，切换目录时新建会话。会话详情的 `turns` 包含 `user_at` 和可空的 `reply_at`，使用 Unix 时间戳（秒）。

`pi_edit` 帧表示等待审批，`pi_edit_result` 是执行结果。其他事件包括 `pi_tool`、`pi_thinking`、`pi_usage` 和 `pi_auto_edit`。折叠早期工具输出或开始生成阶段性总结时，服务端可发送独立的 `data: {"pi_notice":"…"}` 帧，值为状态提示字符串。普通文本和 `[DONE]` 沿用聊天 SSE 结构。

`AGENT_MAX_STEPS` 在启动时读取，默认 30，整数钳制在 5–60，留空或非整数时使用默认值。它控制一轮 Agent 的探索步数，每步可以包含多个工具调用。预算耗尽后，若上下文仍可容纳请求，Agent 会尝试发送一次不带 `tools` 的总结请求。

## 用量和工具恢复

- `GET /stats` 返回用量账本的汇总，可通过 `session` 查询参数使用匿名会话引用筛选。`session=unattributed` 查询没有会话归属的旧记录。
- `GET /local/provider-settings`、`GET /local/model-prices` 和 `GET /local/budget-settings` 供控制台读取本机设置。
- `POST /v1/tool-recovery/advice` 是可选的无状态工具恢复建议接口。设 `TOOL_RECOVERY_ENABLED=1` 后可用，请求上限 8 KiB。以临时短 ID 描述失败工具和已授权候选项，正文及本机文件内容无需提交。

```json
{
  "version": 1,
  "failed_tool_id": "f1",
  "error_kind": "capability_mismatch",
  "expected_capability": "read_text",
  "same_failure_count": 1,
  "candidates": [{"id": "c1", "capability": "read_text"}]
}
```

建议可能是改用工具、重试、暂停或不给出明确建议，执行权限仍由调用方判断。聊天中的自动建议与单轮工具过滤使用独立配置，见 [运行手册](OPERATIONS.md#工具恢复)。

## Anthropic Messages 入站

`POST /v1/messages` 支持文本、系统提示、流式及非流式、自定义客户端工具与工具结果。Anthropic SDK 的 Base URL 为 `http://127.0.0.1:4000`。请求带 `model` 与正整数 `max_tokens`，使用模型目录中的 ID 或已配置的别名。`model: "default"` 使用当前默认模型，未知模型返回 404。如果同时发送 Bearer 与 `x-api-key`，两者必须一致。

转译路径暂不支持 Anthropic 签名 thinking、服务端工具或非文本消息。缓存控制提示由网关忽略，响应只返回上游可核实的缓存用量。`/v1/messages/count_tokens` 暂未提供。Claude Code 的配置可在控制台复制，客户端直连情况以实测记录为准。

## 网关设置与自定义通道

配置写入要求本机同源，启用网关 Key 后须携带当前 Bearer 凭据。

| 接口 | 参数或用途 |
|---|---|
| `GET /local/gateway-settings` | 默认模型、鉴权启用状态、清除资格和配置优先级 |
| `PUT /local/gateway-settings/default-model` | `{"default_model":"通道/模型"}` |
| `PUT /local/gateway-settings/proxy-key` | `{"api_key":"<新网关 Key>"}` |
| `DELETE /local/gateway-settings/proxy-key` | 符合监听与 CORS 条件时清除网关 Key |
| `POST /local/provider-settings/custom` | `name`、`display_name`、`base_url`，可选 `models` 和 `api_key` |
| `PUT /local/provider-settings/custom/{name}` | 编辑显示名和地址。换址时可设置新 Key、`key_action: "clear"` 或明确传 `confirm_reuse_key_for_new_url: true` |
| `DELETE /local/provider-settings/custom/{name}` | 删除自定义通道，可用 `?clear_key=true` 同时清除密钥 |
| `POST /local/provider-settings/{name}/fetch-models` | 只读拉取兼容通道的上游模型候选，由用户选择保存 |

密钥修改响应仅包含状态。控制台保存新网关 Key 后会更新当前标签页的凭据。


### 本机 MCP 注册表与会话搜索

- `GET /local/mcp-servers` 返回配置来源、只读标记及服务名称、风险和启用状态。
- `PUT /local/mcp-servers/{name}` 以 `command`、`args`、`cwd`、`risk` 与 `enabled` 保存服务；新服务始终停用。使用 `DELETE /local/mcp-servers/{name}` 删除。显式 `MCP_SERVERS_CONFIG` 禁止通过控制台改写。
- `POST /local/mcp-servers/{name}/details` 读取启动设置用于编辑。向 `.../{name}/probe-preview` POST `workspace_path` 取得启动参数及 `revision`，在确认后向 `.../{name}/probe` POST 相同工作区及 `revision`，成功返回工具名 `tools`。这三个接口均位于 `/local/mcp-servers` 下。
- `POST /v1/agent/chat` 可选 `enabled_mcp_servers`，至多 4 个已启用的服务名，仅用于工作区回合。空数组明确关闭，省略字段继续兼容显式 MCP 文件的历史行为。
- `GET /v1/agent/sessions/search?q=...` 搜索活跃会话的标题、工作区路径和用户/助手消息。关键词长度为 1–120 字符。每次至多枚举 1,024 个目录项，按文件更新时间优先读取其中至多 80 份日志，每份最多读取前 512 KiB 加 1 字节用于判断截断。返回最多 20 条 `sessions`（含 `match_source` 与 `snippet`）和 `truncated`。归档与工具输出不参与搜索。

上述接口仅供本机同源控制台使用。配置了网关 Key 时需要当前 Bearer 凭据。

## 工作区多模型编排

计划接口使用本机同源管理鉴权。写请求需携带同源 Origin，设置了网关 Key 时需当前 Bearer 凭据。

| 接口 | 输入与结果 |
| --- | --- |
| POST /v1/agent/plans | 提交 session_id、workspace_path、prompt、planner_model、executor_model。可选 reviewer_model、workspace_permission（默认 read_only）、enabled_mcp_servers（默认空）、reasoning_effort、require_plan_approval（默认 true）。返回规划 SSE。 |
| GET /v1/agent/plans/{plan_id}?session_id={session_id} | 读取指定会话内的计划。会话详情的可选 plans 数组按计划返回最新快照。 |
| POST /v1/agent/plans/{plan_id}/execute | 提交 session_id 和 revision，批准并开启新的执行 SSE。执行沿用持久化的模型、工作区、权限和 MCP 选择。 |
| POST /v1/agent/plans/{plan_id}/revise | 提交 session_id、revision 和 feedback。修订号加一，重新进行只读规划并返回 SSE。 |
| POST /v1/agent/plans/{plan_id}/cancel | 提交 session_id 和 revision，取消待批准计划并返回 JSON 快照。 |

成功规划产生含 `event: plan_ready` 与 `pi_plan` 的数据帧，然后以 `[DONE]` 结束连接。自动模式的客户端等该请求结束后再提交 execute。审批、修订和取消仅接受相符的待批修订，冲突返回 HTTP 409，计划状态冲突的 error 包含 code（plan_conflict）、state、revision。归档或错误会话中的计划无法执行。

编排数据帧和会话计划日志包含 stage、role、model、task_id、plan_id、revision，创建计划时可传 UUID 格式的 parent_task_id 作为关联标识。task_id 在一次修订内关联三个角色。steps 为有序字符串数组。执行阶段继续使用已有工具审批和 checkpoint 事件，执行结束时的计划快照含 turn_id。触发复核时 review 包含 verdict（pass、warn 或 issue）与 suggestions 字符串数组。模型响应格式错误或网关拒单后，已开始的流返回 error 帧，计划标记 failed。
