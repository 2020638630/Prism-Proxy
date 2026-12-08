import { Activity, AlertTriangle, ArrowDownUp, CalendarDays, CircleDollarSign, Database, RefreshCw, Waypoints } from 'lucide-react'
import { useEffect, useState } from 'react'
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, compact, dollars, message, modelColor, quantity, smartDollars, type ProviderKeyState } from './api'
import { Badge, GlassSelect, Notice, PageHeader, SectionHeader, SegmentedTabs } from './ui'

interface Cache {
  token_hit_ratio: number | null
  sampled_requests: number
  hit: number
  zero: number
  unreported: number
  unknown: number
  invalid: number
  signature_cache: { observed_requests: number; lookups: number; hits: number; misses: number; degraded_calls: number; evictions: number }
}
interface StatsRow {
  date: string; alive: boolean; requests: number; cost: number; tokens?: number; tokens_total?: number;
  tokens_in: number; tokens_out: number; tokens_uncached: number; tokens_cached?: number; cached?: number;
  cache_hit_ratio?: number; fail: number; by_model: Record<string, number>; cache_observation?: Cache
  fallback?: { requests: number; switches: number; failed_requests: number; by_reason: Record<string, number> }
}
interface Snapshot extends StatsRow {
  mode: string
  limits: { rpm: number; hard_multiplier: number; daily_cost: number; daily_uncached: number; daily_tokens: number; daily_requests: number }
}
interface Session { ref: string; source: 'explicit' | 'inferred'; first_seen: string; models: string[] }
interface Stats {
  today: Snapshot; global_today?: Snapshot; total: StatsRow; daily: StatsRow[];
  sessions?: Session[]; scope?: { kind: string; session?: string }; unattributed_requests: number;
  global_missing_prices?: string[]; missing_prices?: string[]; prices_note?: string;
  skipped_records?: number; read_errors?: string[];
  errors: { date: string; ts: string; model: string; err: string; status_code?: number }[]
}

const tokens = (row: StatsRow) => row.tokens_total ?? row.tokens ?? 0
const metricLabels = { tokens: 'Tokens', requests: '请求数', cost: '估算花费' } as const
type Metric = keyof typeof metricLabels

const metricOptions: readonly { value: Metric; label: string }[] = [
  { value: 'tokens', label: 'Tokens' },
  { value: 'requests', label: '请求数' },
  { value: 'cost', label: '估算花费' },
]

function sessionLabel(session: Session) {
  const suffix = session.ref?.trim().slice(-8)
  return [
    session.source === 'explicit' ? '明确 ID' : '推定会话',
    session.first_seen?.trim(),
    ...session.models.map(model => model.trim()),
    suffix && '…' + suffix,
  ].filter(Boolean).join(' · ')
}

function Trend({ rows, metric, setMetric }: { rows: StatsRow[]; metric: Metric; setMetric: (metric: Metric) => void }) {
  const points = rows.slice().reverse().map(row => ({
    date: row.date,
    value: row.requests > 0 || row.alive ? metric === 'tokens' ? tokens(row) : row[metric] : null,
    state: row.requests > 0 ? '有调用' : row.alive ? '在线 · 零调用' : '无数据',
  }))
  const axis = (value: number) => metric === 'cost' ? dollars(value) : compact(value)
  const activeDays = points.filter(point => point.state === '有调用')
  const mean = activeDays.length
    ? activeDays.reduce((sum, point) => sum + (point.value ?? 0), 0) / activeDays.length
    : 0
  return <section className="surface trend-panel">
    <SectionHeader title="近 7 日趋势" description={
      mean > 0 ? '有调用日均值 ' + (metric === 'cost' ? dollars(mean, 4) : quantity(mean)) + ' · ' + activeDays.length + ' 天' : '在线但未调用的日期记为 0。'}
      actions={<SegmentedTabs compact ariaLabel="趋势指标" options={metricOptions} value={metric} onChange={setMetric} />} />
    <div className="trend-chart">
      <ResponsiveContainer width="100%" height="100%" minWidth={0}>
        <LineChart data={points} margin={{ top: 12, right: 16, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="var(--data-grid)" vertical={false} />
          <XAxis dataKey="date" tickFormatter={value => String(value).slice(5)} tick={{ fill: 'var(--text-muted)', fontSize: 12 }} axisLine={false} tickLine={false} />
          <YAxis tickFormatter={axis} allowDecimals={metric === 'cost'} tick={{ fill: 'var(--text-muted)', fontSize: 12 }} width={58} axisLine={false} tickLine={false} domain={[0, 'auto']} />
          <Tooltip filterNull={false} cursor={{ stroke: 'var(--glass-border-strong)' }} content={({ active, payload }) => {
            const point = payload?.[0]?.payload as typeof points[number] | undefined
            if (!active || !point) return null
            return <div className="chart-tooltip"><strong>{point.date}</strong><span>{point.state}</span>
              {point.value !== null && <span className="tabular">{metricLabels[metric]} · {metric === 'cost' ? dollars(point.value, 4) : quantity(point.value)}</span>}</div>
          }} />
          <Line dataKey="value" type="linear" stroke="var(--model-gemini)" strokeWidth={2.2} dot={{ r: 3.5, fill: 'var(--bg-solid)', stroke: 'var(--model-gemini)', strokeWidth: 2 }}
            activeDot={{ r: 5 }} connectNulls={false} isAnimationActive={false} />
          {mean > 0 && <ReferenceLine y={mean} stroke="var(--text-muted)" strokeDasharray="4 5" />}
        </LineChart>
      </ResponsiveContainer>
      {points.every(point => point.value === null) && <span className="chart-empty">近 7 日暂无趋势数据</span>}
    </div>
    <div className="trend-days" aria-label="每日数据状态">
      {points.map(point => <span key={point.date} title={point.date + ' · ' + point.state} className={point.value === null ? 'no-data' : ''}>
        {point.value === null ? '无数据' : point.state === '有调用' ? '有调用' : '零调用'}
      </span>)}
    </div>
  </section>
}

function Limits({ today, short }: { today: Snapshot; short: boolean }) {
  const limits = today.limits
  const entries = [
    ['估算花费', today.cost, limits.daily_cost, true],
    ['未命中 Token', today.tokens_uncached, limits.daily_uncached],
    ['总 Token', tokens(today), limits.daily_tokens],
    ['请求数', today.requests, limits.daily_requests],
  ] as const
  return <section className="surface limits-panel">
    <SectionHeader title="全局额度水位" description="今日用量 · 所有会话"
      actions={<span className="micro tabular">{limits.rpm ? quantity(limits.rpm, short) + ' RPM' : '未启用限流'} · {limits.hard_multiplier ? '硬限额 ' + limits.hard_multiplier + '×' : '未启用硬限额'}</span>} />
    <div className="limit-grid">{entries.filter(entry => entry[0] !== '估算花费' || entry[2] > 0).map(([label, current, limit, money]) => {
      const format = (n: number) => money ? smartDollars(n) : quantity(n, short)
      const ratio = limit ? current / limit : 0
      return <div className="limit-item" key={label}>
        <div><strong>{label}</strong><span className="tabular">{format(current)} {limit ? '/ ' + (money ? dollars(limit, Number.isInteger(limit) ? 0 : 2) : format(limit)) : '· 无上限'}</span></div>
        <div className="bar" role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(Math.min(100, ratio * 100))}>
          <i className={ratio > .9 ? 'bad' : ratio > .7 ? 'warn' : ''} style={{ width: Math.min(100, ratio * 100) + '%' }} />
        </div>
        {ratio > 1 && <p className="micro bad">超出 {format(current - limit)}</p>}
      </div>
    })}</div>
  </section>
}

const pageSize = 4
function ErrorLog({ rows }: { rows: Stats['errors'] }) {
  const [page, setPage] = useState(0)
  const last = Math.max(0, Math.ceil(rows.length / pageSize) - 1)
  const current = Math.min(last, page)
  return <section className="surface breakdown-panel">
    <SectionHeader title="最近异常与错误日志" actions={<Badge tone={rows.length ? 'bad' : ''}>{rows.length} 条</Badge>} />
    {rows.length ? <>
      <ul className="error-rows">{rows.slice(current * pageSize, (current + 1) * pageSize).map((row, index) =>
        <li key={index}>
          <div>
            <strong className="actions"><span className="model-color-dot" style={{ background: modelColor(row.model || '') }} />{row.model || '网关'}</strong>
            <span className="tabular micro">{row.date} {row.ts}</span>
          </div>
          <p className="tabular">{row.status_code ? 'HTTP ' + row.status_code + ' · ' : ''}{row.err || '未知错误'}</p>
        </li>)}</ul>
      {last > 0 && <div className="pagination">
        <button className="btn-ghost-glass" type="button" disabled={current === 0} onClick={() => setPage(current - 1)}>上一页</button>
        <span className="tabular">{current + 1} / {last + 1}</span>
        <button className="btn-ghost-glass" type="button" disabled={current === last} onClick={() => setPage(current + 1)}>下一页</button>
      </div>}
    </> : <div className="empty">当前筛选范围暂无错误记录</div>}
  </section>
}

export function Dashboard({ onNavigate }: { onNavigate?: (path: string) => void }) {
  const [needsProviders, setNeedsProviders] = useState(false)
  const [session, setSession] = useState('')
  const [sessions, setSessions] = useState<Session[]>()
  const [unattributed, setUnattributed] = useState(0)
  const [snapshot, setSnapshot] = useState<{ session: string; data: Stats; date: Date }>()
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const [remaining, setRemaining] = useState(60)
  const [period, setPeriod] = useState<'today' | 'week'>('today')
  const [metric, setMetric] = useState<Metric>('tokens')
  const [short, setShort] = useState(() => localStorage.getItem('dash.compact') === '1')
  const data = snapshot?.session === session ? snapshot.data : undefined

  useEffect(() => {
    const controller = new AbortController()
    type Channel = ProviderKeyState & { enabled: boolean; configured: boolean; models: string[] }
    void api<{ providers: Channel[]; native_models: string[] }>('/local/provider-settings', {
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
    }).then(inventory => {
      if (controller.signal.aborted) return
      const enabled = inventory.providers.filter(channel => channel.enabled)
      const keyed = enabled.filter(channel => channel.key_required && channel.models.length)
      const noKeyedChannel = keyed.length > 0 && !keyed.some(channel => channel.configured)
      const noModels = !inventory.native_models.length && !enabled.some(channel => channel.configured && channel.models.length)
      setNeedsProviders(noKeyedChannel || noModels)
    }).catch(() => { /* The statistics page is independent of inventory availability. */ })
    return () => controller.abort()
  }, [revision])

  useEffect(() => {
    const controller = new AbortController()
    let timer: number
    let countdown: number
    async function load() {
      setLoading(true)
      window.clearInterval(countdown)
      setRemaining(60)
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      try {
        const result = await api<Stats>('/stats?days=7' + (session ? '&session=' + encodeURIComponent(session) : ''), { signal })
        if (controller.signal.aborted) return
        if (!result.today || !result.total || !Array.isArray(result.daily) || !Array.isArray(result.errors)) throw new Error('监控数据格式无效')
        const scope = result.scope?.kind === 'session' ? result.scope.session : result.scope?.kind === 'unattributed' ? 'unattributed' : ''
        if (scope !== session) throw new Error('服务返回的会话范围与当前筛选不一致')
        setSnapshot({ session, data: result, date: new Date() })
        setSessions(result.sessions)
        setUnattributed(result.unattributed_requests)
        setError('')
      } catch (error) {
        if (!controller.signal.aborted) setError(message(error))
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false)
          const deadline = Date.now() + 60000
          timer = window.setTimeout(load, 60000)
          countdown = window.setInterval(() => setRemaining(Math.max(0, Math.ceil((deadline - Date.now()) / 1000))), 1000)
        }
      }
    }
    setError('')
    void load()
    return () => { controller.abort(); window.clearTimeout(timer); window.clearInterval(countdown) }
  }, [session, revision])

  function toggleNumbers() {
    localStorage.setItem('dash.compact', short ? '0' : '1')
    setShort(!short)
  }

  const refresh = () => setRevision(value => value + 1)
  const today = data?.today
  const globalToday = data?.global_today ?? today
  const missing = data?.global_missing_prices ?? data?.missing_prices ?? []
  const selected = period === 'week' ? data?.total : today
  const periodLabel = period === 'week' ? '近 7 日' : '今日'
  const cache = selected?.cache_observation
  const ratio = cache ? cache.token_hit_ratio : selected?.cache_hit_ratio
  const q = (value: number) => quantity(value, short)
  const kpis = selected && data ? [
    { label: periodLabel + '估算花费', Icon: CircleDollarSign, value: smartDollars(selected.cost), detail: period === 'today' ? '近 7 日累计 ' + smartDollars(data.total.cost) : '今日 ' + smartDollars(data.today.cost), title: data.prices_note },
    { label: periodLabel + ' Token 总量', Icon: Waypoints, value: q(tokens(selected)), detail: '输入 ' + q(selected.tokens_in) + ' · 输出 ' + q(selected.tokens_out) },
    { label: periodLabel + '请求数', Icon: Activity, value: q(selected.requests), detail: '失败 ' + q(selected.fail) + ' · 成功率 ' + (selected.requests ? ((selected.requests - selected.fail) / selected.requests * 100).toFixed(1) + '%' : '—') },
    { label: '缓存命中率', Icon: Database, value: ratio == null || (cache && cache.sampled_requests < 20) ? '—' : (ratio * 100).toFixed(1) + '%',
      detail: cache ? (cache.sampled_requests < 20 ? '样本不足（' + q(cache.sampled_requests) + '）' : '完整样本 ' + q(cache.sampled_requests) + ' · 命中 ' + q(cache.hit) + ' · 零值 ' + q(cache.zero)) : '缓存读取 ' + q(selected.tokens_cached ?? selected.cached ?? 0),
      title: '仅按成功、单次上游且完整报告输入和缓存的样本计算 Token 命中率。' },
  ] : []
  const models = Object.entries(selected?.by_model ?? {}).sort((a, b) => b[1] - a[1])
  const modelTotal = models.reduce((sum, [, count]) => sum + count, 0) || 1
  const block = globalToday?.mode.toLowerCase() === 'block'
  const sessionOptions = [
    { value: '', label: '全部会话' },
    ...(sessions ? [{ value: 'unattributed', label: `无法归属历史（${q(unattributed)} 条）` },
      ...sessions.map(entry => ({ value: entry.ref, label: sessionLabel(entry) }))] : []),
  ]
  if (session && !sessionOptions.some(item => item.value === session)) {
    sessionOptions.push({ value: session, label: `当前引用 …${session.slice(-8)}（暂无记录）` })
  }
  const pricePath = (id: string) => '/model-settings?tab=pricing&model=' + encodeURIComponent(id)
  const openPricing = (event: React.MouseEvent<HTMLAnchorElement>, id: string) => {
    if (!onNavigate || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    onNavigate(pricePath(id))
  }

  return <div className="scroll-module">
    <div className="module-inner">
      <PageHeader title="用量看板" description="查看网关流量、费用、缓存与全局限额。"
        actions={<>
          {globalToday && <button type="button" className={'status-indicator btn-soft-glass' + (block ? '' : ' is-warn')}
            title="前往全局限额" onClick={() => {
              if (onNavigate) onNavigate('/model-settings?tab=budget')
              else location.assign('/model-settings?tab=budget')
            }}>
            <span aria-hidden="true" />{block ? '超限拦截' : '仅预警'}
          </button>}
          <button type="button" className="btn-soft-glass" aria-pressed={short} onClick={toggleNumbers}><ArrowDownUp size={14} />{short ? '数字：简写' : '数字：完整'}</button>
          <button type="button" className="btn-ghost-glass" title="刷新当前统计" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新</button>
          <span className="micro tabular">{loading ? '刷新中…' : remaining + 's 后自动刷新'}</span>
        </>} />

      {needsProviders && <section className="surface provider-onboarding" aria-label="首次配置模型">
        <div><strong>配置模型通道</strong><p className="micro">请在模型与服务中配置上游 API Key，或启用已配置的通道。</p></div>
        <a className="btn-soft-glass" href="/model-settings?tab=channels" onClick={event => {
          if (!onNavigate || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
          event.preventDefault()
          onNavigate('/model-settings?tab=channels')
        }}>前往配置</a>
      </section>}

      <div className="dashboard-filter-inline">
        <span className="actions"><CalendarDays size={16} />会话筛选</span>
        <GlassSelect ariaLabel="会话筛选" value={session} onChange={setSession} disabled={!sessions} options={sessionOptions} compact />
        <span id="scope-hint" className="micro" title="引用按代理进程区分，推定会话按观测记录分组。">
          {sessions ? '近 7 日 · ' + q(sessions.length) + ' 个可归属会话' : '近 7 日统计'}{session ? ' · 全局额度保持所有会话口径' : ''}
        </span>
      </div>

      {error && <Notice>{error}{data && ' · 显示当前筛选上次成功数据'} <button className="btn-ghost-glass" type="button" onClick={refresh}>重试连接</button></Notice>}
      {missing.length > 0 && <div className="notice warn" role="status">
        <a className="missing-price-link" href={pricePath(missing[0])} onClick={event => openPricing(event, missing[0])}>
          <AlertTriangle size={16} /><span>缺价提醒：近 7 日有 {q(missing.length)} 个模型缺价（点击补充）</span>
        </a>
        <div className="actions missing-price-list">{missing.map(id => <a key={id} href={pricePath(id)} onClick={event => openPricing(event, id)}>{id}</a>)}</div>
      </div>}
      {Boolean(data?.skipped_records || data?.read_errors?.length) && <Notice tone="warn">统计覆盖不完整 · 跳过 {q(data?.skipped_records ?? 0)} 条记录 · 读取失败 {q(data?.read_errors?.length ?? 0)} 日</Notice>}

      {!!today?.fallback?.requests && <div className="notice warn fallback-summary" role="status">
        <AlertTriangle size={16} aria-hidden="true" />
        <span>今日自动切换 {q(today.fallback.switches)} 次 · 涉及 {q(today.fallback.requests)} 个请求
          {!!today.fallback.failed_requests && <> · {q(today.fallback.failed_requests)} 个最终失败</>}
        </span>
      </div>}

      {data && today && globalToday ? <>
        <div className="stats-period">
          <SegmentedTabs ariaLabel="统计口径" compact value={period} onChange={setPeriod}
            options={[{ value: 'today', label: '今日' }, { value: 'week', label: '近 7 日' }]} />
          {period === 'today' && today.requests === 0 && <span className="micro" role="status">今天还没有请求</span>}
        </div>
        <div className="kpi-grid">{kpis.map(({ label, Icon, value, detail, title }) =>
          <section className="surface kpi" key={label} title={title}><div className="kpi-label"><h2>{label}</h2><Icon size={16} /></div>
            <div className="kpi-value tabular">{value}</div>
            <span className="tabular">{detail}</span>
            {label === '缓存命中率' && cache && <details className="cache-details">
              <summary>诊断信息</summary><p>未报告 {q(cache.unreported)} · 未知 {q(cache.unknown)} · 无效 {q(cache.invalid)}</p>
              {cache.signature_cache && <p>签名样本 {q(cache.signature_cache.observed_requests)} · 查询 {q(cache.signature_cache.lookups)} · 命中 {q(cache.signature_cache.hits)} · 缺失 {q(cache.signature_cache.misses)} · 历史降级 {q(cache.signature_cache.degraded_calls)} · 逐出 {q(cache.signature_cache.evictions)}</p>}
            </details>}
          </section>)}</div>

        <Trend rows={data.daily} metric={metric} setMetric={setMetric} />
        <Limits today={globalToday} short={short} />

        <div className="breakdown-grid">
          <section className="surface breakdown-panel">
            <SectionHeader title={periodLabel + '模型分布'} actions={<Badge>{q(models.length)} 个活跃模型</Badge>} />
            {models.length ? <ul className="model-rows">{models.map(([name, count]) => {
              const color = modelColor(name)
              return <li key={name}>
                <div>
                  <strong className="actions"><span className="model-color-dot" style={{ background: color }} />{name}</strong>
                  <span className="tabular micro">{q(count)} 次 · {(count / modelTotal * 100).toFixed(1)}%</span>
                </div>
                <div className="bar"><i style={{ width: count / Math.max(1, models[0][1]) * 100 + '%', background: color }} /></div>
              </li>
            })}</ul> : <div className="empty">{periodLabel}暂无模型调用</div>}
          </section>
          <ErrorLog key={session} rows={data.errors} />
        </div>
      </> : !error && <div className="panel empty">正在读取用量数据…</div>}

      <footer className="dashboard-footer">
        <span className="tabular">{data && snapshot ? '上次更新 ' + snapshot.date.toLocaleTimeString('zh-CN', { hour12: false }) : '尚未成功加载'}</span>
        <span className="tabular">{loading ? '正在刷新' : remaining + 's 后自动刷新'}</span>
      </footer>
    </div>
  </div>
}
