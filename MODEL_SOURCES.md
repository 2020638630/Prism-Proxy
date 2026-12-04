# 模型与价格维护

[providers.json](providers.json) 是代理的模型发现配置，[prices.json](prices.json) 是可编辑的估算价格快照。目录可见性、账号生成权限、免费额度和实际扣费分别核对。

## 更新流程

1. 在仓库根目录运行下列命令检查指定平台的模型目录。脚本向内置的官方地址发送目录 GET，请求可能使用本机配置的服务凭据。它不调用模型生成，也不修改配置。

   ```powershell
   .\.venv\Scripts\python.exe tools\audit_model_catalog.py aistudio deepseek ollama
   ```

2. 在目录和模型卡中核对模型 ID、输入类型、聊天端点、地区和退役日期。一次 `401` 或目录缺项只能说明该次检查的结果。账号生成权限可通过控制台连通性测试单独验证。
3. 使用对应平台、区域和档位的官方价目表。`in`、`out`、`cached_in` 分别表示每百万 Token 的输入、输出和缓存读取费用。使用原币种，折算规则由价格文件维护。点数、赠金和按次加收费用应与 Token 单价分开看。
4. 更新模型发现配置后，用本机 `/v1/models` 核对展示。已停用通道的历史价格可以保留，方便对账。修改单价会影响历史汇总的估算。

## 官方入口

| 平台 | 目录与价格参考 |
| --- | --- |
| Google AI Studio | [Gemini API 模型目录](https://aistudio.google.com/api-reference/models) · [Gemini API 定价](https://aistudio.google.com/docs/pricing) · [退役与迁移](https://aistudio.google.com/docs/deprecations) |
| DeepSeek | [账号模型列表](https://api-docs.deepseek.com/api/list-models/) · [模型与定价](https://api-docs.deepseek.com/quick_start/pricing/) |
| 智谱开放平台 | [模型概览](https://docs.bigmodel.cn/cn/guide/start/model-overview) · [中国区 API 定价](https://docs.bigmodel.cn/cn/guide/start/pricing) |
| 硅基流动 | [模型查询接口](https://docs.siliconflow.cn/docs/api/models-get) · [中国区价目表](https://www.siliconflow.cn/pricing) |
| Groq | [模型目录和生产价格](https://console.groq.com/docs/models) · [账号限额](https://console.groq.com/docs/rate-limits) |
| NVIDIA NIM | [托管模型目录](https://integrate.api.nvidia.com/v1/models) · [托管服务说明](https://docs.api.nvidia.com/nim/docs/product) |
| AMD Radeon Cloud | [中国区模型查询](https://amd-aim.github.io/radeon-cloud-docs/zh-cn/api/models/) · [Token Factory 点数](https://amd-aim.github.io/radeon-cloud-docs/guides/token-factory/) |
| OpenAI | [账号模型列表](https://developers.openai.com/api/reference/resources/models/methods/list) · [API 定价](https://openai.com/api/pricing/) |
| OpenRouter | [Models API](https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties) · [免费模型目录](https://openrouter.ai/collections/free-models) |
| Ollama | [本机模型标签接口](https://docs.ollama.com/api/tags) |
| Vertex AI 与 MaaS | [原生模型价格](https://cloud.google.com/model-garden/pricing) · [伙伴模型价格](https://cloud.google.com/model-garden/partner-models/pricing)。该通道默认停用。 |

## 估价注意事项

`missing_prices` 表示有已观察用量的模型缺少价格，通常无法用这些请求准确判断消费限额。OpenRouter 的 `:free` 模型按零价估算，其它平台的免费档或赠金余额以账号实际账单为准。搜索附加费、上下文分档、缓存写入或存储费可能不在当前估算中。
