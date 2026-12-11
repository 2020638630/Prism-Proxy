interface DesktopRuntime {
  core: { invoke<T>(command: 'desktop_status' | 'desktop_contrast' | 'desktop_update_status' | 'desktop_check_update' | 'desktop_set_auto_update' | 'desktop_open_release', args?: { high: boolean } | { enabled: boolean }): Promise<T> }
  window: { getCurrentWindow(): { minimize(): Promise<void>; toggleMaximize(): Promise<void>; hide(): Promise<void> } }
}

export function desktopRuntime() {
  const runtime = window as Window & { __TAURI_INTERNALS__?: unknown; __TAURI__?: DesktopRuntime }
  return runtime.__TAURI_INTERNALS__ ? runtime.__TAURI__ : undefined
}

export type Phase = 'idle' | 'starting' | 'tunneling' | 'loading_model' | 'ready' | 'stopping' | 'error'

export interface Health {
  status?: string
  phase: Phase
  tunnel_running: boolean
  gpu: string | null
  model: string
  started_at: string | null
  last_error: string | null
  colab_control_available: boolean
}

export interface WatchdogVramBudget {
  total_mib: number
  usable_mib: number
  reserved_mib: number
  used_mib: number | null
  headroom_mib: number | null
  fits: boolean | null
  driver_mib: number | null
  fixed_mib: number | null
  weights_mib: number | null
  kv_cache_mib: number | null
  kv_dtype: string | null
}

export interface WatchdogStatus {
  alive: boolean
  pid?: number | null
  deadline_epoch?: number | null
  remaining_s?: number | null
  idle_timeout_s?: number | null
  idle_elapsed_s?: number | null
  idle_remaining_s?: number | null
  grace_s?: number | null
  in_grace?: boolean | null
  gpu_util_pct?: number | null
  gpu_name?: string | null
  vram_total_mib?: number | null
  vram_used_mib?: number | null
  cuda_ok?: boolean | null
  runtime_addr_resolved?: boolean | null
  agent_guardrail_locked?: boolean
  vram_budget?: WatchdogVramBudget
}

export const phaseLabels: Record<Phase, string> = {
  idle: '未启动',
  starting: '正在申请 GPU…',
  tunneling: '建立隧道…',
  loading_model: '模型加载中…',
  ready: 'Colab GPU 就绪',
  stopping: '正在释放 GPU…',
  error: '异常',
}

export const isWorking = (phase?: Phase) =>
  phase === 'starting' || phase === 'tunneling' || phase === 'loading_model' || phase === 'stopping'

export function phaseTone(health?: Health) {
  if (health?.phase === 'ready') return health.status === 'ok' ? 'good' : 'warn'
  if (health?.phase === 'error') return 'bad'
  return isWorking(health?.phase) ? 'warn' : ''
}

export function phaseLabel(health?: Health) {
  if (!health) return '检查中…'
  if (health.phase === 'ready') {
    if (health.status && health.status !== 'ok') return '服务暂不可达'
    return (health.gpu || 'Colab GPU') + ' 就绪'
  }
  return phaseLabels[health.phase]
}

export function modelColor(modelId: string): string {
  const id = modelId.toLowerCase()
  if (id.includes('gemini') || id.includes('vertex') || id.includes('aistudio')) return 'var(--model-gemini)'
  if (id.includes('claude')) return 'var(--model-claude)'
  if (id.includes('gpt') || id.includes('o1') || id.includes('o3') || id.includes('o4') || id.includes('openai')) return 'var(--model-openai)'
  if (id.includes('qwen') || id.includes('colab')) return 'var(--model-colab)'
  return 'var(--model-ollama)'
}

export function localSettings<T>(path: string, gatewayKey: string, method = 'GET', body?: unknown) {
  const token = gatewayKey.trim()
  return api<T>(path, {
    method,
    headers: {
      ...(token ? { Authorization: 'Bearer ' + token } : {}),
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  })
}

export type McpServer = { name: string; enabled: boolean; risk: 'write' | 'network' }
export type McpRegistry = { source: 'data' | 'environment'; read_only: boolean; servers: McpServer[] }
export const mcpRegistryPath = '/local/mcp-servers'

export interface ProviderKeyState {
  api_key_env?: string | null
  key_configured?: boolean
  key_required?: boolean
}

export async function updateProviderKey(name: string, gatewayKey: string, value?: string) {
  const token = gatewayKey.trim()
  return api<{ ok: boolean }>('/local/provider-settings/' + encodeURIComponent(name) + '/key', {
    method: value === undefined ? 'DELETE' : 'PUT',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
    ...(value === undefined ? {} : { body: JSON.stringify({ api_key: value }) }),
  })
}

export class APIError extends Error {
  constructor(message: string, public status: number) {
    super(message)
  }
}

export const gatewayKeyStorage = 'prism.gateway-key'

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  let options = init
  if (path.startsWith('/local/') && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(init.method || '')) {
    const headers = new Headers(init.headers)
    if (!headers.has('Authorization')) {
      const key = sessionStorage.getItem(gatewayKeyStorage)?.trim()
      if (key) headers.set('Authorization', 'Bearer ' + key)
    }
    options = { ...init, headers, redirect: 'error' }
  }
  const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(10000), ...options })
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = Array.isArray(data?.detail) ? data.detail.map((item: { msg: string }) => item.msg).join('；') : data?.detail
    throw new APIError(data?.error?.message || detail || data?.last_error || ('请求失败 · HTTP ' + response.status), response.status)
  }
  if (data === null) throw new Error('服务返回了无效数据')
  return data
}

export const put = <T,>(path: string, data: unknown) => api<T>(path, {
  method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
})

const fullNumber = new Intl.NumberFormat('en-US', { maximumFractionDigits: 20 })
export const number = (value: number) => fullNumber.format(value)
export const compact = (value: number) => new Intl.NumberFormat('en-US', {
  notation: 'compact', maximumFractionDigits: 2,
}).format(value)
export const quantity = (value: number, short = false) =>
  value >= 1000 ? (short ? compact(value) + ' (' + number(value) + ')' : number(value) + ' (' + compact(value) + ')') : number(value)
export const dollars = (value: number, precision = 2) => '$' + value.toFixed(precision)
export const message = (error: unknown) => error instanceof Error ? error.message : '操作失败'

export function smartDollars(value: number): string {
  return dollars(value, value > 0 && value < 1 ? 4 : 2)
}
