import { useEffect, useState } from 'react'
import { APIError, localSettings, message } from './api'
import { GatewayKey } from './model-controls'
import { Badge, Notice, Sheet } from './ui'

interface GatewayStatus {
  default_model: string
  proxy_key_configured: boolean
  can_clear_proxy_key: boolean
}

const gatewayPath = '/local/gateway-settings'
const channelsPath = '/local/provider-settings/custom'

export function GatewaySettingsForm({ open, gatewayKey, setGatewayKey, models }: {
  open: boolean; gatewayKey: string; setGatewayKey: (key: string) => void; models: string[]
}) {
  const [status, setStatus] = useState<GatewayStatus>()
  const [model, setModel] = useState('')
  const [newKey, setNewKey] = useState('')
  const [feedback, setFeedback] = useState<{ text: string; ok: boolean }>()
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let current = true
    void localSettings<GatewayStatus>(gatewayPath, gatewayKey).then(result => {
      if (current) {
        setStatus(result)
        setModel(result.default_model)
        setFeedback(prev => prev && !prev.ok ? undefined : prev)
      }
    }, error => {
      if (current) {
        setStatus(undefined)
        setFeedback({ text: error instanceof APIError && error.status === 401
          ? '请输入当前标签页的有效网关 Key。' : message(error), ok: false })
      }
    })
    return () => { current = false }
  }, [gatewayKey])

  async function save(target: 'default-model' | 'proxy-key', clear = false) {
    setBusy(true)
    setFeedback(undefined)
    try {
      const value = newKey
      const result = await localSettings<GatewayStatus>(gatewayPath + '/' + target, gatewayKey, clear ? 'DELETE' : 'PUT',
        clear ? undefined : target === 'proxy-key' ? { api_key: value } : { default_model: model })
      if (target === 'proxy-key') {
        setGatewayKey(clear ? '' : value)
        setNewKey('')
      }
      setStatus(result)
      setModel(result.default_model)
      setFeedback({ text: '已保存网关配置', ok: true })
    } catch (error) {
      setFeedback({ text: message(error), ok: false })
    } finally { setBusy(false) }
  }

  return <details className="surface gateway-key-settings" open={open || undefined}>
    <summary>网关鉴权 Key 与默认模型</summary>
    <div className="editor-form">
      <GatewayKey value={gatewayKey} onChange={setGatewayKey} />
      <p className="micro">当前标签页使用此凭据访问网关。服务端配置保存在本机，.env 优先。更换后请更新其他客户端的凭据。</p>
      {status && <>
        <form className="editor-form" onSubmit={event => { event.preventDefault(); void save('proxy-key') }}>
          <label className="field">服务端网关 Key（{status.proxy_key_configured ? '已设置' : '未设置'}）
            <input type="password" autoComplete="new-password" value={newKey} maxLength={4096}
              onChange={event => setNewKey(event.target.value)} disabled={busy} />
          </label>
          <div className="actions">
            <button type="submit" className="btn-liquid-primary btn-sm" disabled={busy || !/^[!-~]+$/.test(newKey)}>保存服务端 Key</button>
            <button type="button" className="btn-soft-glass btn-danger" disabled={busy || !status.proxy_key_configured || !status.can_clear_proxy_key}
              onClick={() => { if (window.confirm('清除后，本机调用将无需网关 Key。继续？')) void save('proxy-key', true) }}>清除服务端 Key</button>
          </div>
          {!status.can_clear_proxy_key && <p className="micro">当前监听方式或跨域设置要求保留网关 Key。</p>}
        </form>
        <form className="editor-form" onSubmit={event => { event.preventDefault(); void save('default-model') }}>
          <label className="field">默认聊天模型
            <select value={model} onChange={event => setModel(event.target.value)} disabled={busy}>
              {!models.includes(model) && <option value={model}>{model || '选择模型'}</option>}
              {models.map(id => <option key={id}>{id}</option>)}
            </select>
          </label>
          <button type="submit" className="btn-soft-glass" disabled={busy || !models.includes(model) || model === status.default_model}>保存默认模型</button>
        </form>
      </>}
      {feedback && <Notice tone={feedback.ok ? 'good' : 'bad'}>{feedback.text}</Notice>}
    </div>
  </details>
}

interface CustomChannel {
  name: string
  display_name?: string
  base_url?: string
  key_configured?: boolean
}

export function CustomChannelEditor({ provider, gatewayKey, reload, close }: {
  provider?: CustomChannel; gatewayKey: string; reload: () => Promise<void>; close: () => void
}) {
  const [name, setName] = useState(provider?.name || '')
  const [label, setLabel] = useState(provider?.display_name || '')
  const [base, setBase] = useState(provider?.base_url || '')
  const [key, setKey] = useState('')
  const [keyAction, setKeyAction] = useState('keep')
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [clearKey, setClearKey] = useState(false)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState('')
  const endpoint = provider ? channelsPath + '/' + encodeURIComponent(provider.name) : channelsPath
  const changed = Boolean(provider?.key_configured && base.trim() !== provider?.base_url)

  async function submit(remove = false) {
    setBusy(true)
    setFeedback('')
    try {
      const result = await localSettings<{ key_cleanup_pending?: boolean }>(
        endpoint + (remove && clearKey ? '?clear_key=true' : ''), gatewayKey,
        remove ? 'DELETE' : provider ? 'PUT' : 'POST',
        remove ? undefined : {
          ...(provider ? {} : { name }), display_name: label.trim(), base_url: base.trim(),
          ...(key ? { api_key: key } : { key_action: keyAction }),
        },
      )
      setKey('')
      await reload()
      if (result.key_cleanup_pending) {
        setFeedback('通道配置已保存，旧密钥未能从本机 .env 清理。')
        setConfirmDelete(false)
      } else { close() }
    } catch (error) { setFeedback(message(error)) }
    finally { setBusy(false) }
  }

  return <Sheet title={provider ? '编辑自定义通道' : '添加自定义通道'}
    description="公网地址使用 HTTPS。本机回环服务也可使用 HTTP。" onClose={() => { if (!busy) close() }}>
    <form className="editor-form" onSubmit={event => { event.preventDefault(); void submit() }}>
      <label className="field">通道标识<input required pattern="[a-z0-9][a-z0-9\x2d]*" maxLength={40}
        disabled={busy || Boolean(provider)} value={name} onChange={event => setName(event.target.value)} /></label>
      <label className="field">显示名称<input required maxLength={80} disabled={busy} value={label} onChange={event => setLabel(event.target.value)} /></label>
      <label className="field">上游 Base URL<input required type="url" maxLength={500} placeholder="https://example.com/v1"
        disabled={busy} value={base} onChange={event => { setBase(event.target.value); setKeyAction('keep') }} /></label>
      <label className="field">新上游 API Key（可选）<input type="password" autoComplete="new-password" maxLength={4096}
        value={key} disabled={busy} onChange={event => setKey(event.target.value)} /></label>
      {provider?.key_configured && !key && <label className="field">{changed ? '上游地址已改变，请处理旧 Key' : '当前上游 Key 已设置'}
        <select value={keyAction} onChange={event => setKeyAction(event.target.value)} disabled={busy}>
          <option value="keep">{changed ? '请选择，也可直接录入新 Key' : '保留当前 Key'}</option>
          <option value="clear">清除旧 Key</option>
          {changed && <option value="reuse">我确认将旧 Key 发送到新地址</option>}
        </select>
      </label>}
      {feedback && <Notice>{feedback}</Notice>}
      <div className="actions">
        <button className="btn-liquid-primary btn-sm" disabled={busy || confirmDelete || (changed && !key && keyAction === 'keep')}>保存通道</button>
        {provider && !confirmDelete && <button type="button" className="btn-soft-glass btn-danger" disabled={busy}
          onClick={() => setConfirmDelete(true)}>删除通道…</button>}
      </div>
      {confirmDelete && <fieldset className="m9-discovered"><legend>确认删除此通道及其模型配置</legend>
        {provider?.key_configured && <label><input type="checkbox" checked={clearKey} onChange={event => setClearKey(event.target.checked)}
          disabled={busy} />同时清除上游密钥</label>}
        <div className="actions">
          <button type="button" className="btn-soft-glass btn-danger" disabled={busy} onClick={() => void submit(true)}>确认删除</button>
          <button type="button" className="btn-soft-glass" disabled={busy} onClick={() => setConfirmDelete(false)}>取消删除</button>
        </div>
      </fieldset>}
    </form>
  </Sheet>
}

function shellQuote(value: string) {
  return "'" + value.replaceAll("'", "'\"'\"'") + "'"
}

export function ClientConnections({ models, gatewayKey }: { models: string[]; gatewayKey: string }) {
  const [selected, setSelected] = useState('')
  const [feedback, setFeedback] = useState<{ text: string; ok: boolean }>()
  const [probing, setProbing] = useState(false)
  const hasModel = models.includes(selected) || Boolean(models[0])
  const model = models.includes(selected) ? selected : models[0] || ''
  const origin = location.origin
  const base = origin + '/v1'
  const key = '<YOUR_PROXY_API_KEY>'
  const standard = JSON.stringify({ base_url: base, api_key: key, model }, null, 2)
  const workBuddy = JSON.stringify({ url: base + '/chat/completions', api_key: key, model }, null, 2)
  const claude = JSON.stringify({ env: {
    ANTHROPIC_BASE_URL: origin, ANTHROPIC_AUTH_TOKEN: key, ANTHROPIC_MODEL: model,
  } }, null, 2)
  const sdk = 'from openai import OpenAI\n\nclient = OpenAI(base_url=' + JSON.stringify(base) +
    ', api_key=' + JSON.stringify(key) + ')\nprint(client.models.list())\n# 调用对话时使用 model=' + JSON.stringify(model)
  const curl = 'curl -fsS ' + shellQuote(base + '/models') + ' -H ' + shellQuote('Authorization: Bearer ' + key)
  const cards = [
    { title: 'CodeBuddy / WorkBuddy', hint: '若字段要求 Base URL，填到 /v1。WorkBuddy 要求完整 API 地址时使用 url 字段。', code: workBuddy },
    { title: 'Trae', hint: '在自定义模型中选 OpenAI 兼容协议，再填写地址、凭据和模型 ID。', code: standard },
    { title: 'Qoder', hint: '选择 OpenAI Compatible 的 Chat Completions API，再填写以下字段。', code: standard },
    { title: 'Cursor', hint: '使用自定义 OpenAI Base URL；回环可用性取决于客户端的请求位置。', code: standard },
    { title: 'Claude Code', hint: 'Anthropic Messages 协议。此片段供支持自定义网关的客户端配置参考。', code: claude, status: '协议已测 · 配置参考' },
    { title: '通用 OpenAI SDK / CLI Harness', hint: '以下 Python 与 curl 示例仅读取模型列表。Harness 可复制配置字段。', code: sdk + '\n\n' + curl },
  ]

  async function copy(code: string, title: string) {
    try {
      await navigator.clipboard.writeText(code)
      setFeedback({ text: '已复制 ' + title, ok: true })
    } catch { setFeedback({ text: '无法访问剪贴板，可手动选择并复制。', ok: false }) }
  }

  async function probe() {
    setProbing(true)
    try {
      const health = await localSettings<{ ok?: boolean }>('/healthz', '')
      const catalog = await localSettings<{ data?: unknown[] }>('/v1/models', gatewayKey)
      if (!health.ok || !Array.isArray(catalog.data)) throw new Error('本机端点响应格式异常。')
      setFeedback({ text: '本机网关可访问，鉴权与模型列表读取通过。', ok: true })
    } catch (error) { setFeedback({ text: message(error), ok: false }) }
    finally { setProbing(false) }
  }

  return <details className="surface gateway-key-settings">
    <summary>客户端接入</summary>
    <div className="editor-form">
      <label className="field">目标聊天模型
        <select value={model} disabled={!hasModel} onChange={event => setSelected(event.target.value)}>
          {!hasModel && <option value="">请先配置聊天模型</option>}
          {models.map(id => <option key={id}>{id}</option>)}
        </select>
      </label>
      <div className="actions"><button type="button" className="btn-soft-glass" disabled={probing} onClick={() => void probe()}>
        {probing ? '检查中…' : '本机端点自检'}</button></div>
      {feedback && <Notice tone={feedback.ok ? 'good' : 'bad'}>{feedback.text}</Notice>}
      {cards.map(card => <details className="data-panel m9-client" key={card.title}>
        <summary>{card.title} <Badge>{card.status || '配置参考'}</Badge></summary>
        <p className="micro">{card.hint} 将占位符替换为网关 Key。若未启用鉴权，可使用客户端要求的任意占位值。</p>
        <pre>{card.code}</pre>
        <div className="actions">
          {card.title === 'CodeBuddy / WorkBuddy' ? <>
            <button type="button" className="btn-soft-glass" disabled={!hasModel} onClick={() => void copy(standard, 'OpenAI Base URL 字段')}>复制 Base URL 字段</button>
            <button type="button" className="btn-soft-glass" disabled={!hasModel} onClick={() => void copy(workBuddy, '完整 API 地址字段')}>复制完整 API 地址字段</button>
          </> : card.title === '通用 OpenAI SDK / CLI Harness' ? <>
            <button type="button" className="btn-soft-glass" disabled={!hasModel} onClick={() => void copy(sdk, 'Python SDK')}>复制 Python SDK</button>
            <button type="button" className="btn-soft-glass" onClick={() => void copy(curl, 'curl')}>复制 curl</button>
            <button type="button" className="btn-soft-glass" disabled={!hasModel} onClick={() => void copy(standard, 'Harness 字段')}>复制 Harness 字段</button>
          </> : <button type="button" className="btn-soft-glass" disabled={!hasModel} onClick={() => void copy(card.code, card.title)}>复制配置</button>}
        </div>
      </details>)}
    </div>
  </details>
}
