# API 参考

默认服务地址为 `http://127.0.0.1:4000`。OpenAI 兼容客户端使用带 `/v1` 的 Base URL。若设置了 `PROXY_API_KEY`，向 `/v1/*` 发送 `Authorization: Bearer <网关 Key>`。下列 PowerShell 示例假定网关仅监听本机。

## 模型发现与推理

| 方法与路径 | 用途 |
| --- | --- |
| `GET /healthz` | 查看进程是否就绪及当前限额模式。 |
| `GET /v1/models` | 列出启用通道的模型和可用元数据。目录出现某个 ID 表示代理可识别该路由，账号权限由上游确认。 |
| `GET /v1/models/{id}` | 查询单模型记录。 |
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
| `GET /local/pi-workspace` | 查询默认工作区。 |
| `POST /v1/agent/workspace` | 验证本机绝对目录，返回目录名、路径和项目规范文件。 |
| `POST /v1/agent/chat` | SSE 启动一轮对话。提交 `model`、UUID `session_id`、`prompt`，可选 `images`、`reasoning_effort`。工作区模式同时提交 `workspace: true`、`workspace_path` 和 `workspace_permission`。 |
| `POST /v1/agent/changes/{id}` | 提交 `session_id`、`approve` 和可选 `allow_prefix`。`/v1/agent/approvals/{id}` 提供同样的功能。 |
| `GET /v1/agent/sessions` | 列出最近会话。 |
| `GET /v1/agent/sessions/{id}` | 恢复对话、工具记录和上下文估计。 |
| `DELETE /v1/agent/sessions/{id}` | 将会话记录归档到本机。 |
| `POST /v1/agent/sessions/{id}/compact` | 使用指定 `model` 生成交接摘要，会调用上游模型。 |
| `POST /v1/agent/undo/{id}` | 提交 `session_id`，撤销对应的自动写入。文件变化时返回冲突。 |

`workspace_permission` 的值为 `read_only`、`ask` 或 `auto_edit`。会话绑定工作区，切换目录时新建会话。`pi_edit` 帧表示等待审批，`pi_edit_result` 是执行结果。其他事件包括 `pi_tool`、`pi_thinking`、`pi_usage` 和 `pi_auto_edit`。普通文本和 `[DONE]` 继续沿用聊天 SSE 结构。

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
