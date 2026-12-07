# 安全策略（Security Policy）

## 设计与运行边界

- **默认仅本机监听**：`PROXY_HOST` 默认绑定 `127.0.0.1`。网关管理、Agent 会话、工作区文件工具、命令审批与 Colab 看门狗接口均校验本机访问与同源策略。如需对外监听或开启跨域（`CORS_ORIGINS`），请务必配置强随机 `PROXY_API_KEY`。
- **凭据与运行数据不入库**：`.env`、SSH 私钥、上游 API Key、用量账本（`data/`）、会话历史与日志文件（`logs/`）均留在本地并通过 `.gitignore` 隔离，切勿提交到公开仓库。
- **可控的外部能力**：Colab 算力调度不会通过隧道或常规请求隐式分配新 GPU，仅在显式启动时按命名会话分配并自动挂载到期与空闲释放看门狗；工作区修改与命令执行遵循三档权限与逐次审批约束。

## 工作区与归档

- 目录浏览、目录扫描、清单读取及归档操作使用 [local_paths.py](local_paths.py) 固定目录身份。POSIX 使用目录描述符与禁止跟随链接的操作。Windows 逐段通过父目录句柄访问并拒绝重解析点，包括符号链接和 Junction。工作区工具同时校验相对路径，过滤受保护的凭据路径和会话账本。
- 批量永久删除以确认时的 `session_id` 和 `archive_version` 为范围。服务端在锁内先核对全部条目，再删除确认的记录。单条恢复和清理按 ID 定位，在执行操作时核对文件身份。Windows 对持有的文件句柄执行操作，POSIX 先把候选条目移到同一目录下的私有暂存目录再校验，身份不符时不会销毁该条目。
- 文件审批与命令审批是操作授权。已批准的命令以网关进程的本机权限运行，所选工作区只决定命令的启动目录。

## 对话预览

- 静态 HTML/SVG 通过允许列表重建。预览 iframe 使用 `sandbox="allow-scripts"` 和 `referrerPolicy="no-referrer"`，保持不透明来源。CSP 阻断网络资源，仅信任带 nonce 的高度上报脚本。父页面核验消息的 `event.source` 和不透明来源，并将高度限制在 160–560 px。
- Mermaid 从本机加载随应用打包的渲染器，在独立的 CSP iframe 中以 `securityLevel: "strict"` 渲染，再净化 SVG 后显示或导出。普通 Markdown 中的外部图片显示为需要点击打开的链接。
- `npm --prefix frontend run test:preview` 使用本机探针验证上述预览入口不会自动请求样例资源。回归也检查正常图表与标签换行。

## 报告安全问题

如果你发现了安全漏洞、越权风险或凭据暴露问题，请勿直接提交公开 Issue，可通过 GitHub 仓库的 **Security Advisories（Private vulnerability reporting）** 私密提交，或在仓库主页联系维护者。

请尽量附上：

- 复现步骤或最小触发请求；
- 涉及的端点、模块或配置条件；
- 预期行为与实际影响说明。
