import * as Switch from '@radix-ui/react-switch'
import * as Tabs from '@radix-ui/react-tabs'
import { Activity, Box, Check, ChevronRight, Cloud, Copy, ImageIcon, MessageSquare, Plus, RefreshCw, Search } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { APIError, api, compact, dollars, localSettings, message, number, put, updateProviderKey, type ProviderKeyState } from './api'
import { googleServices, nativeCatalog, providerLabel, type Inventory, type Provider } from './model-catalog'
import { GatewayKeyLink, ModelConnectionTest, useGatewayKey } from './model-controls'
import { Badge, GlassSelect, Notice, PageHeader, SectionHeader, Sheet } from './ui'

import { ClientConnections, CustomChannelEditor, GatewaySettingsForm } from './gateway-settings'
import { McpSettings } from './mcp-settings'

interface FailoverProvider extends Provider, ProviderKeyState {
  custom?: boolean
  display_name?: string
  base_url?: string
  backup_key_count?: number
  fallback_models?: string[]
}

interface Price { currency: string; input: number; output: number; cached_input: number | null }
interface Prices { prices: Record<string, Price>; currencies: string[]; used_models: string[] }
interface Budget { mode: 'warn' | 'block'; rpm: number; daily_req: number; daily_tokens: number; daily_uncached: number; daily_cost: number; hard_mult: number }

const tabs = [
  ['channels', '平台与通道'],
  ['pricing', '模型价格'],
  ['budget', '全局限额'],
  ['mcp', 'MCP 服务'],
  ['native', '原生模型'],
] as const

function activeTab(search: string) {
  const tab = new URLSearchParams(search).get('tab')
  return tabs.find(([id]) => id === tab)?.[0] || 'channels'
}

function SearchInput({ value, onChange, label }: { value: string; onChange: (value: string) => void; label: string }) {
  return <label className="search"><Search size={15} /><input type="search" placeholder={label} aria-label={label}
    value={value} onChange={event => onChange(event.target.value)} /></label>
}

const providerPath = (name: string) => '/local/provider-settings/' + encodeURIComponent(name)
const states = { all: '全部状态', enabled: '已就绪', disabled: '已暂停', unconfigured: '缺少 Key' }
const stateOf = (provider: Provider) => !provider.configured ? 'unconfigured' : provider.enabled ? 'enabled' : 'disabled'
const quantityForCount = (value: number) => value >= 1000 ? number(value) + ' (' + compact(value) + ')' : number(value)

function NativeModelList({ models }: { models: string[] }) {
  return <div className="native-grid">{models.map(name => <div key={name}><Box size={16} /><span>{name}</span></div>)}</div>
}

function ProviderState({ provider }: { provider: Provider }) {
  const state = stateOf(provider)
  return <Badge dot tone={state === 'enabled' ? 'good' : state === 'disabled' ? 'warn' : ''}>{states[state]}</Badge>
}

function EndpointStrip() {
  const [copiedKey, setCopiedKey] = useState('')
  const base = `${location.protocol}//${location.host}`
  const endpoints = [
    { key: 'openai', label: 'OpenAI', url: `${base}/v1` },
  ]

  async function copyUrl(key: string, url: string) {
    try {
      await navigator.clipboard.writeText(url)
      setCopiedKey(key)
      window.setTimeout(() => setCopiedKey(curr => curr === key ? '' : curr), 1800)
    } catch { /* ignore clipboard errors */ }
  }

  return <section className="surface endpoint-strip">
    <span className="endpoint-label">本地统一代理端点（点击原地复制）</span>
    <div className="endpoint-chips">
      {endpoints.map(item => {
        const copied = copiedKey === item.key
        return <button key={item.key} type="button" className={'endpoint-chip mono' + (copied ? ' is-copied' : '')}
          onClick={() => void copyUrl(item.key, item.url)}>
          {copied ? <Check size={14} /> : <Copy size={14} />}
          <span>{copied ? `已复制 · ${item.url}` : `${item.label}: ${item.url}`}</span>
        </button>
      })}
    </div>
  </section>
}

function ProviderKeyEditor({ provider, reload, close, onNavigate }: {
  provider: FailoverProvider; reload: () => Promise<void>; close: () => void; onNavigate: (path: string) => void
}) {
  const [gatewayKey] = useGatewayKey()
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState<{ text: string; ok?: boolean; unauthorized?: boolean }>()
  async function save(value?: string) {
    setBusy(true)
    setStatus(undefined)
    try {
      await updateProviderKey(provider.name, gatewayKey, value)
      await reload()
      setStatus({ ok: true, text: value === undefined ? '已清除上游密钥' : '已保存上游密钥' })
    } catch (error) {
      const unauthorized = error instanceof APIError && error.status === 401
      setStatus({ text: unauthorized ? '请先设置有效的网关鉴权 Key。' : '无法更新上游密钥，请检查本地配置后重试。', unauthorized })
    } finally {
      setBusy(false)
    }
  }
  return <Sheet title={'上游 API Key · ' + providerLabel(provider.name).title}
    description={provider.key_configured ? '已配置主密钥，可替换或清除。' : '尚未配置主密钥。'} onClose={() => { if (!busy) close() }}>
    <form className="editor-form" onSubmit={event => {
      event.preventDefault()
      const form = event.currentTarget
      const value = String(new FormData(form).get('api_key') ?? '')
      form.reset()
      if (value.trim()) void save(value)
    }}>
      <label className="field">新的上游 API Key
        <input name="api_key" type="password" autoComplete="off" spellCheck={false} maxLength={4096} required disabled={busy} />
      </label>
      <div className="actions">
        <button type="submit" className="btn-liquid-primary btn-sm" disabled={busy}>保存密钥</button>
        <button type="button" className="btn-soft-glass btn-danger" disabled={busy || !provider.key_configured}
          onClick={() => void save()}>清除密钥</button>
      </div>
      {status && <Notice tone={status.ok ? 'good' : 'bad'}>{status.text}
        {status.unauthorized && <> <GatewayKeyLink onNavigate={path => { close(); onNavigate(path) }} /></>}
      </Notice>}
    </form>
  </Sheet>
}

function Channels({ providers, nativeModels, setProviders, reload, onNavigate }: {
  providers: FailoverProvider[]; nativeModels: string[];
  setProviders: (update: (current: Provider[]) => Provider[]) => void; reload: () => Promise<void>;
  onNavigate: (path: string) => void
}) {
  const [gatewayKey] = useGatewayKey()
  const [customEditor, setCustomEditor] = useState<FailoverProvider | 'new'>()
  const [discovering, setDiscovering] = useState(false)
  const [discovered, setDiscovered] = useState<string[]>()
  const [selectedModels, setSelectedModels] = useState<string[]>([])
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('all')
  const [editor, setEditor] = useState<FailoverProvider>()
  const [keyProvider, setKeyProvider] = useState<string>()
  const editingKey = providers.find(provider => provider.name === keyProvider)
  const [googleOpen, setGoogleOpen] = useState(false)
  const [saving, setSaving] = useState('')
  const [list, setList] = useState('')
  const [error, setError] = useState('')
  const [editError, setEditError] = useState('')
  const query = search.trim().toLowerCase()
  const matches = (...values: string[]) => values.some(value => value.toLowerCase().includes(query))
  const visible = providers.filter(provider => {
    const label = providerLabel(provider.name)
    const values = [provider.name, provider.display_name || '', label.title, label.source, ...provider.models]
    if (googleServices.includes(provider.name)) values.push('Google 谷歌')
    return (filter === 'all' || filter === stateOf(provider)) && matches(...values)
  })
  const googleProviders = googleServices.flatMap(name => providers.filter(provider => provider.name === name))
  const nativeGroups = nativeCatalog(nativeModels)
  const enabledGoogle = googleProviders.filter(provider => stateOf(provider) === 'enabled').length + Number(nativeGroups.length > 0)
  const totalGoogleServices = googleProviders.length + Number(nativeGroups.length > 0)
  const totalGoogleModels = googleProviders.reduce((count, provider) => count + provider.models.length, nativeModels.length)
  const showGoogle = visible.some(provider => googleServices.includes(provider.name)) ||
    (filter === 'all' && nativeGroups.some(group => matches('Google 谷歌', group.title, group.source, ...group.models)))
  const otherProviders = visible.filter(provider => !googleServices.includes(provider.name))

  function startEditing(provider: FailoverProvider) {
    setEditor(provider)
    setList(provider.upstream_models.join('\n'))
    setDiscovered(undefined)
    setEditError('')
  }

  function keyButton(provider: FailoverProvider) {
    return !provider.custom && provider.api_key_env && <button type="button" className="btn-ghost-glass"
      onClick={() => setKeyProvider(provider.name)}>{provider.key_configured ? '管理密钥' : '配置密钥'}</button>
  }

  function providerSwitch(provider: Provider) {
    return <Switch.Root type="button" className="switch" checked={provider.configured && provider.enabled}
      disabled={!provider.configured || Boolean(saving)} aria-label={providerLabel(provider.name).title + ' 接单开关'}
      onCheckedChange={enabled => void toggle(provider, enabled)}><Switch.Thumb /></Switch.Root>
  }

  async function toggle(provider: Provider, enabled: boolean) {
    setSaving(provider.name)
    setError('')
    try {
      await localSettings(providerPath(provider.name), gatewayKey, 'PUT', { enabled })
      setProviders(current => current.map(item => item.name === provider.name ? { ...item, enabled } : item))
    } catch (error) {
      setError(message(error))
    } finally {
      setSaving('')
    }
  }

  async function saveModels(provider: Provider) {
    setEditError('')
    const models = list.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    const seen = new Set<string>()
    const duplicates = new Set<string>()
    for (const model of models) {
      if (seen.has(model)) duplicates.add(model)
      seen.add(model)
    }
    if (duplicates.size) {
      setEditError('模型 ID 重复：' + [...duplicates].join('、'))
      return
    }
    setSaving(provider.name)
    try {
      await localSettings(providerPath(provider.name) + '/models', gatewayKey, 'PUT', { models })
      setProviders(current => current.map(item => item.name === provider.name
        ? { ...item, models: models.map(name => provider.name + '/' + name), upstream_models: models } : item))
      setEditor(undefined)
      await reload()
    } catch (error) {
      setEditError(message(error))
    } finally {
      setSaving('')
    }
  }

  async function discover(provider: Provider) {
    setDiscovering(true)
    setEditError('')
    setDiscovered(undefined)
    try {
      const result = await localSettings<{ models: string[] }>(providerPath(provider.name) + '/fetch-models', gatewayKey, 'POST')
      setDiscovered(result.models)
      setSelectedModels([])
    } catch (error) { setEditError(message(error)) }
    finally { setDiscovering(false) }
  }

  return <>
    <div className="toolbar">
      <SearchInput value={search} onChange={setSearch} label="搜索通道或模型" />
      <button type="button" className="btn-soft-glass" onClick={() => setCustomEditor('new')}><Plus size={14} />添加自定义通道</button>
      <GlassSelect ariaLabel="通道状态" value={filter} onChange={setFilter}
        options={Object.entries(states).map(([value, label]) => ({ value, label }))} compact />
    </div>
    {error && <Notice>{error}</Notice>}
    {showGoogle || otherProviders.length > 0 ? <div className="channel-grid">
      {showGoogle && <article className="surface channel-card">
        <div className="channel-head"><span className="tile-icon"><Cloud size={17} /></span>
          <Badge>{totalGoogleServices} 项服务 · {enabledGoogle} 已启用</Badge>
        </div>
        <h3 className="channel-title">Google</h3>
        <p className="micro">{nativeGroups.length || providers.some(provider => provider.name === 'vertex-maas') ? 'Google Cloud Vertex AI、Google AI Studio 和 Colab' : 'Google AI Studio 和 Colab'}</p>
        <div className="channel-foot">
          <span className="tabular">{quantityForCount(totalGoogleModels)} 个模型</span>
          <button type="button" className="btn-ghost-glass" onClick={() => setGoogleOpen(true)}>查看配置<ChevronRight size={15} /></button>
        </div>
      </article>}
      {otherProviders.map(provider => {
        const label = providerLabel(provider.name)
        const Icon = provider.kind === 'image' ? ImageIcon : MessageSquare
        return <article className="surface channel-card" key={provider.name}>
          <div className="channel-head">
            <span className="tile-icon"><Icon size={17} /></span>{providerSwitch(provider)}
          </div>
          <h3 className="channel-title">{provider.display_name || label.title}</h3>
          <p className="micro">{provider.custom ? provider.base_url || '上游地址无效' : label.source}</p>
          <div className="actions"><Badge>{provider.kind === 'image' ? '生图' : '聊天'}</Badge><ProviderState provider={provider} /></div>
          <div className="channel-foot">
            <span className="tabular">{quantityForCount(provider.models.length)} 个模型</span>
            <div className="actions">{keyButton(provider)}
              {provider.custom && <button className="btn-ghost-glass" type="button" onClick={() => setCustomEditor(provider)}>编辑通道</button>}
              <button className="btn-ghost-glass" type="button" onClick={() => startEditing(provider)}>管理模型<ChevronRight size={15} /></button>
            </div>
          </div>
        </article>
      })}
    </div> : <div className="panel empty">没有匹配的平台或通道</div>}

    {customEditor && <CustomChannelEditor provider={customEditor === 'new' ? undefined : customEditor}
      gatewayKey={gatewayKey} reload={reload} close={() => setCustomEditor(undefined)} />}
    {editingKey?.api_key_env ? <ProviderKeyEditor key={editingKey.name} provider={editingKey} reload={reload}
      close={() => setKeyProvider(undefined)} onNavigate={onNavigate} /> :
    (editor || googleOpen) && <Sheet size={editor && discovered ? 'lg' : 'sm'} title={editor ? '管理模型 · ' + providerLabel(editor.name).title : 'Google 平台配置'}
      description={editor ? '填写上游模型 ID，每行一个。保存后更新模型发现和路由。' : '各服务单独管理。'}
      onClose={() => { if (!saving && !discovering) { setEditor(undefined); setGoogleOpen(false) } }}>
      {editor ? <form className="editor-form" onSubmit={event => { event.preventDefault(); void saveModels(editor) }}>
        {editor.name === 'relay' && <p className="micro">通道路由前缀为 <code>relay/</code>。请在代理配置中填写上游地址。</p>}
        {typeof editor.backup_key_count === 'number' && <section className="fallback-config" aria-label="自动切换配置">
          <p className="micro">已配置备用 Key · {number(editor.backup_key_count)} 个</p>
          <p className="micro">备用模型顺序</p>
          {editor.fallback_models?.length ? <ol>
            {editor.fallback_models.map(model => <li key={model}><code>{model}</code></li>)}
          </ol> : <p className="micro">未配置备用模型</p>}
        </section>}
        <label className="field">上游模型列表<textarea rows={10} value={list} onChange={event => setList(event.target.value)} /></label>
        {editor.kind === 'chat' && <button type="button" className="btn-soft-glass" disabled={discovering || Boolean(saving)}
          onClick={() => void discover(editor)}>{discovering ? '拉取中…' : '拉取上游模型'}</button>}
        {discovered && <fieldset className="m9-discovered"><legend>选择要合并的模型</legend>
          {discovered.length ? <>
            <div className="actions m9-discovered-toolbar">
              <span className="micro" role="status">已选 {selectedModels.length} / {discovered.length} 项</span>
              <button type="button" className="btn-ghost-glass btn-sm" disabled={selectedModels.length === discovered.length}
                onClick={() => setSelectedModels(discovered)}>全选</button>
              <button type="button" className="btn-ghost-glass btn-sm" disabled={!selectedModels.length}
                onClick={() => setSelectedModels([])}>清空</button>
            </div>
            <div className="m9-discovered-models">{discovered.map(model => <label key={model} title={model}>
              <input type="checkbox" checked={selectedModels.includes(model)}
                onChange={event => setSelectedModels(event.target.checked ? [...selectedModels, model] : selectedModels.filter(value => value !== model))} />
              <span>{model}</span>
            </label>)}</div>
            <div className="actions"><button type="button" className="btn-soft-glass" disabled={!selectedModels.length} onClick={() => {
              setList([...new Set([...list.split(/\r?\n/).map(value => value.trim()).filter(Boolean), ...selectedModels])].join('\n'))
              setDiscovered(undefined)
            }}>合并所选</button></div>
          </> : <p>上游未返回可用的模型 ID。</p>}
        </fieldset>}
        {editError && <Notice>{editError}</Notice>}
        <div className="actions"><button className="btn-liquid-primary btn-sm" disabled={Boolean(saving) || discovering}>{saving ? '保存中…' : '保存模型列表'}</button>
          <button type="button" className="btn-soft-glass" disabled={Boolean(saving)} onClick={() => setEditor(undefined)}>{googleOpen ? '返回 Google 配置' : '取消'}</button></div>
      </form> : <div className="google-settings-stack">
        {error && <Notice>{error}</Notice>}
        {googleProviders.map(provider => <section className="data-panel google-service" key={provider.name}>
          <div className="channel-head">
            <div><h3 className="settings-group-title">{providerLabel(provider.name).title}</h3><p className="micro">{providerLabel(provider.name).source}</p></div>
            <div className="actions"><ProviderState provider={provider} />{providerSwitch(provider)}</div>
          </div>
          <div className="channel-foot">
            <span className="tabular">{provider.models.length} 个模型</span>
            <div className="actions">{keyButton(provider)}
              <button type="button" className="btn-ghost-glass" onClick={() => startEditing(provider)}>管理模型<ChevronRight size={15} /></button>
            </div>
          </div>
        </section>)}
        {nativeGroups.map(group => <details key={group.title} className="data-panel google-native">
          <summary className="native-summary">{group.title} <span className="micro">({group.models.length} 个模型)</span></summary>
          <p className="micro native-description">{group.source}</p>
          <NativeModelList models={group.models} />
        </details>)}
      </div>}
    </Sheet>}
  </>
}

function Pricing({ data, inventory, reload, model }: { data: Prices; inventory?: Inventory; reload: () => Promise<void>; model: string | null }) {
  const [search, setSearch] = useState('')
  const [missingOnly, setMissingOnly] = useState(false)
  const [editor, setEditor] = useState<string | null>(model)
  const [feedback, setFeedback] = useState('')
  const allIds = [...new Set([
    ...Object.keys(data.prices), ...data.used_models, ...(inventory?.native_models || []),
    ...(inventory?.providers || []).flatMap(provider => provider.models), ...(model ? [model] : []),
  ])].sort((a, b) => a.localeCompare(b))
  const priceOf = (id: string) => id.endsWith(':free') ?
    { currency: 'USD', input: 0, output: 0, cached_input: 0 } : Object.hasOwn(data.prices, id) ? data.prices[id] : undefined
  const models = allIds.filter(id => id.toLowerCase().includes(search.trim().toLowerCase()) && (!missingOnly || !priceOf(id)))

  async function savePrice(next: Price & { model: string }) {
    await put('/local/model-prices', next)
    setEditor(null)
    const url = new URL(location.href)
    if (url.searchParams.has('model')) {
      url.searchParams.delete('model')
      history.replaceState(null, '', url)
    }
    setFeedback('已保存 ' + next.model + ' 的价格')
    await reload()
  }

  return <>
    <div className="toolbar">
      <SearchInput value={search} onChange={setSearch} label="搜索模型 ID" />
      <label className="actions micro price-checkbox"><input type="checkbox" checked={missingOnly} onChange={event => setMissingOnly(event.target.checked)} />仅缺价</label>
      <button type="button" className="btn-liquid-primary btn-sm price-add" onClick={() => setEditor('')}><Plus size={15} />新增价格</button>
    </div>
    {feedback && <Notice tone="good">{feedback}</Notice>}
    <div className="surface price-panel">
      <SectionHeader title="模型价格表" description="每百万 Token 的价格，按配置币种显示。" actions={<Badge>{models.length} 个模型</Badge>} />
      {models.length ? <div className="price-table-scroll" role="region" aria-label="模型价格明细" tabIndex={0}>
      <table className="price-table">
        <thead><tr><th scope="col">模型 ID</th><th scope="col">币种</th><th scope="col">未缓存输入</th><th scope="col">输出</th><th scope="col">缓存命中</th><th scope="col">操作</th></tr></thead>
        <tbody>{models.map(id => {
          const price = priceOf(id)
          return <tr key={id}>
            <th scope="row"><span className="price-model-id mono" title={id}>{id}</span>
              {!price && <span className="price-missing"><Badge tone="warn">缺价</Badge></span>}</th>
            <td>{price?.currency ?? '—'}</td><td className="tabular">{price ? number(price.input) : '—'}</td>
            <td className="tabular">{price ? number(price.output) : '—'}</td><td className="tabular">{price?.cached_input != null ? number(price.cached_input) : '—'}</td>
            <td><button className="btn-ghost-glass" type="button" aria-label={'编辑 ' + id + ' 的价格'}
              onClick={() => setEditor(id)}>编辑</button></td>
          </tr>
        })}</tbody>
      </table></div> : <div className="empty">没有匹配的模型</div>}
    </div>
    {editor !== null && <PriceEditor key={editor} id={editor} price={priceOf(editor)} currencies={data.currencies}
      close={() => setEditor(null)} save={savePrice} />}
  </>
}

function PriceEditor({ id, price, currencies, close, save }: {
  id: string; price?: Price; currencies: string[]; close: () => void; save: (value: Price & { model: string }) => Promise<void>
}) {
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [currency, setCurrency] = useState(price?.currency || 'USD')
  return <Sheet title={id ? '编辑模型价格' : '新增模型价格'} description={id || '按所选币种填写每百万 Token 的价格。'}
    onClose={() => { if (!saving) close() }}>
    {id.endsWith(':free') ? <Notice tone="good">免费模型固定按零费用记账。</Notice> :
      <form className="editor-form" onSubmit={async event => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        const cached = form.get('cached_input')
        setError(''); setSaving(true)
        try {
          await save({
            model: String(form.get('model')).trim(), currency,
            input: Number(form.get('input')), output: Number(form.get('output')),
            cached_input: cached === '' ? null : Number(cached),
          })
        } catch (error) { setError(message(error)) } finally { setSaving(false) }
      }}>
        <label className="field">模型 ID<input name="model" defaultValue={id} readOnly={Boolean(id)} required maxLength={200} /></label>
        <div className="field">币种
          <GlassSelect ariaLabel="币种" value={currency} onChange={setCurrency} disabled={saving}
            options={[...new Set([currency, ...currencies])].map(value => ({ value, label: value }))} />
        </div>
        {([['input', '未缓存输入'], ['output', '输出'], ['cached_input', '缓存命中（可留空）']] as const).map(([key, label]) =>
          <label className="field" key={key}>{label}<input name={key} type="number" min="0" max="1000000000" step="any" required={key !== 'cached_input'} defaultValue={price?.[key] ?? ''} /></label>)}
        {error && <Notice>{error}</Notice>}
        <div className="actions"><button className="btn-liquid-primary btn-sm" disabled={saving}>{saving ? '保存中…' : '保存价格'}</button>
          <button className="btn-soft-glass" type="button" disabled={saving} onClick={close}>取消</button></div>
      </form>}
  </Sheet>
}

const limits = [
  ['rpm', '每分钟请求数'], ['daily_req', '每日请求数'], ['daily_tokens', '每日总 Token'],
  ['daily_uncached', '每日未命中 Token'], ['daily_cost', '每日估算费用（USD）'], ['hard_mult', '硬限额倍数'],
] as const

type Limit = typeof limits[number][0]
type LimitDraft = Record<Limit, { enabled: boolean; value: string; lastValue: string }>
const rememberedLimitsKey = 'prism.budget-last-values'

function makeLimitDraft(budget: Budget, previous: Partial<Record<Limit, string>> = {}): LimitDraft {
  return Object.fromEntries(limits.map(([key]) => {
    const enabled = budget[key] > 0
    const candidate = enabled ? String(budget[key]) : previous[key]
    const value = typeof candidate === 'string' && Number.isFinite(Number(candidate)) && Number(candidate) > 0 ? candidate : ''
    return [key, { enabled, value, lastValue: value }]
  })) as LimitDraft
}

function readRememberedLimits(): Partial<Record<Limit, string>> {
  try { return JSON.parse(localStorage.getItem(rememberedLimitsKey) || '{}') || {} }
  catch { return {} }
}

function BudgetForm({ initial }: { initial: Budget }) {
  const [saved, setSaved] = useState(() => ({ mode: initial.mode, draft: makeLimitDraft(initial, readRememberedLimits()) }))
  const [draft, setDraft] = useState(saved.draft)
  const [mode, setMode] = useState(initial.mode)
  const [saving, setSaving] = useState(false)
  const [feedback, setFeedback] = useState({ text: '', error: false })

  function reset() {
    setMode(saved.mode)
    setDraft(saved.draft)
    setFeedback({ text: '', error: false })
  }

  const dailyCost = draft.daily_cost.enabled ? Number(draft.daily_cost.value) : 0
  const multiplier = draft.hard_mult.enabled ? Number(draft.hard_mult.value) : 0
  const validExample = dailyCost > 0 && multiplier > 0 && Number.isFinite(dailyCost * multiplier)

  return <form className="surface budget-panel" onSubmit={async event => {
    event.preventDefault()
    const invalid = limits.find(([key]) => draft[key].enabled && !(Number(draft[key].value) > 0))
    if (invalid) { setFeedback({ text: invalid[1] + '启用后必须大于 0。', error: true }); return }
    setSaving(true)
    setFeedback({ text: '', error: false })
    try {
      const result = await put<Budget>('/local/budget-settings', {
        mode, ...Object.fromEntries(limits.map(([key]) => [key, draft[key].enabled ? Number(draft[key].value) : 0])),
      })
      const remembered = Object.fromEntries(limits.map(([key]) => [key, draft[key].lastValue]))
      try { localStorage.setItem(rememberedLimitsKey, JSON.stringify(remembered)) }
      catch { /* Restoring values in the current view remains available. */ }
      const next = makeLimitDraft(result, remembered)
      setSaved({ mode: result.mode, draft: next })
      setMode(result.mode)
      setDraft(next)
      setFeedback({ text: '限额已保存并生效', error: false })
    } catch (error) {
      setFeedback({ text: message(error), error: true })
    } finally {
      setSaving(false)
    }
  }}>
    <SectionHeader title="全局限额" description="适用于所有会话，关闭开关即可停用对应限制。" />
    <div className="field budget-mode">限额策略
      <GlassSelect ariaLabel="限额策略" value={mode} onChange={value => setMode(value as Budget['mode'])}
        options={[{ value: 'warn', label: '仅预警' }, { value: 'block', label: '超限拦截' }]} />
    </div>
    <div className="budget-grid">
      {limits.map(([key, label]) => {
        const decimal = key === 'daily_cost' || key === 'hard_mult'
        const { enabled, value } = draft[key]
        const amount = Number(value)
        return <div className="field budget-limit" key={key}>
          <div className="budget-limit-heading">
            <label htmlFor={'budget-' + key}>{label}</label>
            <Switch.Root type="button" className="switch" aria-label={'启用' + label} checked={enabled} disabled={saving}
              onCheckedChange={checked => setDraft(previous => ({
                ...previous, [key]: { ...previous[key], enabled: checked, value: previous[key].lastValue },
              }))}><Switch.Thumb /></Switch.Root>
          </div>
          <div className="number-field">
            <input id={'budget-' + key} type="number" min={decimal ? 0 : 1} max={decimal ? 1000000000 : Number.MAX_SAFE_INTEGER}
              step={decimal ? 'any' : '1'} required={enabled} disabled={!enabled || saving} value={value}
              onChange={event => {
                const { value: nextValue, validity } = event.currentTarget
                const remember = validity.valid && Number(nextValue) > 0
                setDraft(previous => ({
                  ...previous, [key]: { enabled, value: nextValue, lastValue: remember ? nextValue : previous[key].lastValue },
                }))
              }} />
            <output className="tabular micro">{enabled && value && Number.isFinite(amount)
              ? key === 'daily_cost' ? dollars(amount) : key === 'hard_mult' ? number(amount) + '×' : compact(amount)
              : enabled ? '—' : '已关闭'}</output>
          </div>
          {key === 'hard_mult' && <p className="micro">{validExample
            ? '费用硬上限示例：' + dollars(dailyCost) + ' × ' + number(multiplier) + ' = ' + dollars(dailyCost * multiplier)
            : '同时启用每日估算费用和硬限额倍数后，显示费用硬上限。'}</p>}
        </div>
      })}
    </div>
    {feedback.text && <Notice tone={feedback.error ? 'bad' : 'good'}>{feedback.text}</Notice>}
    <div className="actions"><button className="btn-liquid-primary btn-sm" disabled={saving}>{saving ? '保存中…' : '保存限额'}</button>
      <button className="btn-soft-glass" type="button" disabled={saving} onClick={reset}>恢复上次保存值</button></div>
  </form>
}

function BudgetTab() {
  const [budget, setBudget] = useState<Budget>()
  const [error, setError] = useState('')
  async function load() {
    setError('')
    try { setBudget(await api<Budget>('/local/budget-settings')) }
    catch (error) { setError(message(error)) }
  }
  useEffect(() => { void load() }, [])
  if (error) return <Notice>{error} <button className="btn-ghost-glass" onClick={() => void load()}>重试</button></Notice>
  return budget ? <BudgetForm initial={budget} /> : <div className="panel empty">正在读取限额…</div>
}

function inventoryChatModels(inventory?: Inventory) {
  return [...new Set([
    ...(inventory?.providers.filter(provider => provider.enabled && provider.configured && provider.kind === 'chat').flatMap(provider => provider.models) || []),
    ...(inventory?.native_models || []),
  ])]
}

export function Settings({ search, onNavigate }: { search: string; onNavigate: (path: string) => void }) {
  const tab = activeTab(search)
  const [inventory, setInventory] = useState<Inventory>()
  const [prices, setPrices] = useState<Prices>()
  const [inventoryError, setInventoryError] = useState('')
  const [priceError, setPriceError] = useState('')
  const [revision, setRevision] = useState(0)
  const [testingModel, setTestingModel] = useState(false)
  const [gatewayKey, setGatewayKey] = useGatewayKey()
  const params = new URLSearchParams(search)
  const openGatewayKey = params.get('gateway') === 'key'
  const model = params.get('model')

  const loadInventory = useCallback(async () => {
    setInventoryError('')
    try {
      const data = await api<Inventory>('/local/provider-settings')
      setInventory({ ...data, native_models: data.native_models.filter(name => !name.startsWith('claude-')) })
    }
    catch (error) { setInventoryError(message(error)) }
  }, [])
  const loadPrices = useCallback(async () => {
    setPriceError('')
    try { setPrices(await api<Prices>('/local/model-prices')) }
    catch (error) { setPriceError(message(error)) }
  }, [])
  useEffect(() => { void loadInventory() }, [loadInventory])
  useEffect(() => { if (tab === 'pricing') void loadPrices() }, [tab, loadPrices])
  function changeTab(next: string) {
    onNavigate('/model-settings?tab=' + encodeURIComponent(next))
  }

  function refresh() {
    void loadInventory()
    if (tab === 'pricing') void loadPrices()
    if (tab === 'budget' || tab === 'mcp') setRevision(value => value + 1)
  }

  return <div className="scroll-module">
    <div className="module-inner">
      <PageHeader title="模型与服务" description="管理平台通道、模型价格和网关限额。"
        actions={<>
          <button className="btn-soft-glass" type="button" onClick={() => setTestingModel(true)} disabled={!inventory}><Activity size={14} />连通性测试</button>
          <button className="btn-ghost-glass" type="button" onClick={refresh}><RefreshCw size={14} />刷新</button>
        </>} />

      {testingModel && inventory && <ModelConnectionTest inventory={inventory} onClose={() => setTestingModel(false)} onNavigate={onNavigate} />}

      <Tabs.Root value={tab === 'native' && inventory?.vertex_enabled === false ? 'channels' : tab} onValueChange={changeTab}>
        <Tabs.List className="settings-tabs" aria-label="模型与服务">
          {tabs.filter(([id]) => id !== 'native' || inventory?.vertex_enabled !== false).map(([id, label]) => (
            <Tabs.Trigger key={id} value={id}>{label}</Tabs.Trigger>
          ))}
        </Tabs.List>
        <Tabs.Content value="channels" className="tab-pane-body">
          <EndpointStrip />
          <GatewaySettingsForm key={String(openGatewayKey)} open={openGatewayKey} gatewayKey={gatewayKey}
            setGatewayKey={setGatewayKey} models={inventoryChatModels(inventory)} />
          <ClientConnections models={inventoryChatModels(inventory)} gatewayKey={gatewayKey} />
          {inventoryError && <Notice>{inventoryError}</Notice>}
          {inventory ? <Channels providers={inventory.providers} nativeModels={inventory.native_models} reload={loadInventory} onNavigate={onNavigate}
            setProviders={update => setInventory(current => current && { ...current, providers: update(current.providers) })} /> :
            !inventoryError && <div className="panel empty">正在读取通道…</div>}
        </Tabs.Content>
        <Tabs.Content value="pricing" className="tab-pane-body">
          {(priceError || inventoryError) && <Notice>{priceError || inventoryError}</Notice>}
          {prices ? <Pricing key={model || ''} data={prices} inventory={inventory} reload={loadPrices} model={model} /> :
            !priceError && <div className="panel empty">正在读取价格…</div>}
        </Tabs.Content>
        <Tabs.Content value="mcp" className="tab-pane-body"><McpSettings key={revision} gatewayKey={gatewayKey} onNavigate={onNavigate} /></Tabs.Content>
        <Tabs.Content value="budget" className="tab-pane-body"><BudgetTab key={revision} /></Tabs.Content>
        <Tabs.Content value="native" className="tab-pane-body">
          {inventoryError && <Notice>{inventoryError}</Notice>}
          {inventory ? <section className="surface native-panel">
            <SectionHeader title="Vertex 模型目录" actions={<Badge>{inventory.native_models.length} 个模型</Badge>} />
            {inventory.native_models.length ? nativeCatalog(inventory.native_models).map(group => <section key={group.title} className="native-group">
              <h3 className="settings-group-title">{group.title}</h3><p className="micro">{group.source}</p><NativeModelList models={group.models} />
            </section>) :
              <div className="empty">暂无原生模型</div>}
          </section> : !inventoryError && <div className="panel empty">正在读取原生模型…</div>}
        </Tabs.Content>
      </Tabs.Root>
    </div>
  </div>
}
