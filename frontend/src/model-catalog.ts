export interface Provider { name: string; models: string[]; upstream_models: string[]; configured: boolean; enabled: boolean; kind: 'image' | 'chat' }
export interface Inventory { providers: Provider[]; native_models: string[]; reasoning_efforts?: Record<string, string[]>; vertex_enabled?: boolean }

export const googleServices = ['aistudio', 'vertex-maas', 'colab-image']
const providerLabels: Record<string, { title: string; source: string }> = {
  ollama: { title: 'Ollama', source: '本机运行的 Ollama 模型服务' },
  'colab-image': { title: 'Colab 生图', source: 'Google Colab GPU，通过本地隧道连接 Qwen-Image 服务' },
  'vertex-maas': { title: 'Vertex AI MaaS', source: 'Google Cloud 托管的合作伙伴模型' },
  deepseek: { title: 'DeepSeek', source: '深度求索官方 API' },
  glm: { title: '智谱开放平台', source: '智谱 AI 官方 API，提供 GLM 系列模型' },
  aistudio: { title: 'Google AI Studio', source: 'Google Gemini Developer API' },
  siliconflow: { title: '硅基流动', source: 'SiliconFlow 托管推理平台' },
  groq: { title: 'GroqCloud', source: 'Groq 托管推理平台' },
  nvidia: { title: 'NVIDIA NIM', source: 'NVIDIA 托管推理平台' },
  amd: { title: 'AMD Radeon Cloud', source: 'AMD 中国区托管推理平台' },
  openai: { title: 'OpenAI', source: 'OpenAI 官方 API' },
  openrouter: { title: 'OpenRouter', source: '第三方模型聚合与路由平台' },
  relay: { title: '自定义', source: '自建或第三方 OpenAI 兼容服务，由你填写上游地址' },
}

export const providerLabel = (name: string) => Object.hasOwn(providerLabels, name)
  ? providerLabels[name] : { title: name, source: 'OpenAI 兼容服务，来源由通道配置决定' }

export function nativeCatalog(models: string[]) {
  const gemini = models.filter(name => !name.startsWith('claude-') && !name.includes('-maas'))
  const maas = models.filter(name => name.includes('-maas'))
  return [
    { title: 'Vertex AI 原生模型', source: 'Google Cloud Vertex AI 提供的模型', models: gemini },
    { title: 'Vertex AI MaaS 快捷 ID', source: 'Google Cloud MaaS 模型及路由别名', models: maas },
  ].filter(group => group.models.length)
}

interface ModelOption { id: string; label: string; kind: Provider['kind'] }
interface ModelPlatform { id: string; title: string; models: ModelOption[] }

const googleRouteLabels: Record<string, string> = {
  aistudio: 'AI Studio', 'vertex-maas': 'MaaS', 'colab-image': 'Colab',
}

function option(id: string, label: string, kind: Provider['kind'] = 'chat'): ModelOption {
  return { id, label, kind }
}

export function modelPlatforms(inventory: Inventory, includeImages = false): ModelPlatform[] {
  const platforms: ModelPlatform[] = []
  const google: ModelPlatform = { id: 'google', title: 'Google', models: [] }
  const standardMaaS = 'vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas'
  const filteredMaaS = 'deepseek-v4.1-flash-maas-no-read-image'
  for (const id of inventory.native_models) {
    if (id.startsWith('claude-') || id.includes('-maas')) continue
    google.models.push(option(id, 'Vertex · ' + id))
  }

  for (const provider of inventory.providers) {
    if (!provider.enabled || !provider.configured || (!includeImages && provider.kind === 'image')) continue
    const prefix = Object.hasOwn(googleRouteLabels, provider.name) ? googleRouteLabels[provider.name] : undefined
    const models = [...new Set(provider.models)].map(id => {
      const name = id.slice(provider.name.length + 1)
      const label = id === standardMaaS ? 'MaaS · DeepSeek V4.1 Flash' : prefix ? `${prefix} · ${name}` : name
      return option(id, label, provider.kind)
    })
    if (!models.length) continue
    if (prefix) {
      google.models.push(...models)
      if (models.some(model => model.id === standardMaaS) && inventory.native_models.includes(filteredMaaS)) {
        google.models.push(option(filteredMaaS, 'MaaS · DeepSeek V4.1 Flash（过滤读图）'))
      }
    } else {
      platforms.push({ id: provider.name, title: providerLabel(provider.name).title, models })
    }
  }
  return google.models.length ? [google, ...platforms] : platforms
}

