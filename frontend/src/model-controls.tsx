import { useEffect, useRef, useState } from 'react'
import { Activity } from 'lucide-react'
import { APIError, api, message, phaseLabel, type Health } from './api'
import { modelPlatforms, type Inventory } from './model-catalog'
import { Notice, Sheet } from './ui'

export function ModelSelect({ inventory, model, setModel, disabled, includeImages = false }: {
  inventory: Inventory; model: string; setModel: (model: string) => void; disabled: boolean; includeImages?: boolean
}) {
  const [platformId, setPlatformId] = useState('')
  const platforms = modelPlatforms(inventory, includeImages)
  const platform = platforms.find(item => item.id === platformId)
  const selected = platform?.models.some(item => item.id === model) ? model : ''
  return <div className="model-selectors">
    <label className="field">平台
      <select className="appearance-none" value={platform?.id ?? ''} disabled={disabled || !platforms.length} onChange={event => {
        setPlatformId(event.target.value)
        setModel('')
      }}>
        <option value="" disabled>{platforms.length ? '选择平台' : '没有已启用的平台'}</option>
        {platforms.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select>
    </label>
    <label className="field">模型
      <select className="appearance-none" value={selected} disabled={disabled || !platform} onChange={event => setModel(event.target.value)}>
        <option value="" disabled>{platform ? '选择模型' : '请先选择平台'}</option>
        {platform?.models.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
    </label>
  </div>
}

export function GatewayKey({ value, onChange }: { value: string; onChange: (key: string) => void }) {
  return <label className="field">网关 API Key（如已设置）
    <input type="password" autoComplete="off" value={value} onChange={event => onChange(event.target.value)} placeholder="未设置则留空" />
  </label>
}

export function chatHeaders(key: string): Record<string, string> {
  const token = key.trim()
  return { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) }
}

export function ModelConnectionTest({ inventory, onClose }: { inventory: Inventory; onClose: () => void }) {
  const [model, setModel] = useState('')
  const [key, setKey] = useState('')
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<{ ok: boolean; text: string }>()
  const pending = useRef<AbortController | null>(null)
  useEffect(() => () => pending.current?.abort(), [])
  const selected = modelPlatforms(inventory, true).flatMap(platform => platform.models).find(option => option.id === model)
  const image = selected?.kind === 'image'

  async function test() {
    if (!selected || pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setRunning(true)
    setResult(undefined)
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(image ? 8000 : 180000)])
    const start = performance.now()
    try {
      if (image) {
        const health = await api<Health>('/local/colab-health', { signal })
        setResult({ ok: health.status === 'ok', text: model + ' · Colab 隧道探测 · ' + phaseLabel(health) })
      } else {
        const response = await api<{ choices?: unknown[] }>('/v1/chat/completions', {
          method: 'POST', headers: chatHeaders(key), signal,
          body: JSON.stringify({ model, messages: [{ role: 'user', content: 'Reply with OK.' }], stream: false, max_tokens: 64 }),
        })
        if (!response.choices?.length) throw new Error('网关没有返回有效的模型回复。')
        setResult({ ok: true, text: model + ' · 收到模型响应 · ' + ((performance.now() - start) / 1000).toFixed(2) + ' 秒' })
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const status = error instanceof APIError ? 'HTTP ' + error.status + ' · ' : ''
        setResult({ ok: false, text: model + ' · ' + status + message(error) })
      }
    } finally {
      pending.current = null
      if (!controller.signal.aborted) setRunning(false)
    }
  }

  return <Sheet title="模型连通性测试" description={image ? '读取 Colab 隧道健康状态，无需生成图片。' : '向所选模型发送一次短请求，计入正常用量。'} onClose={onClose}>
    <form className="editor-form" onSubmit={event => { event.preventDefault(); void test() }}>
      <ModelSelect inventory={inventory} model={model} setModel={id => { setModel(id); setResult(undefined) }} disabled={running} includeImages />
      {!image && <GatewayKey value={key} onChange={setKey} />}
      <button className="button primary" type="submit" disabled={running || !selected}><Activity size={16} />{running ? '测试中…' : image ? '检查隧道' : '发送测试'}</button>
      {result && <Notice tone={result.ok ? 'good' : 'bad'}>{result.text}</Notice>}
    </form>
  </Sheet>
}
