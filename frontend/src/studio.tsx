import * as AlertDialog from '@radix-ui/react-alert-dialog'
import * as Dialog from '@radix-ui/react-dialog'
import { Check, ChevronDown, Clipboard, Clock3, Cpu, Download, Expand, ImageIcon, List, LockKeyhole, Play, Power, RefreshCw, RotateCcw, Share2, Sparkles, Trash2, X } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, APIError, isWorking, message, phaseLabel, phaseTone, type Health, type WatchdogStatus } from './api'
import { deleteImage, readGallery, saveImage, type Parameters, type RecordImage } from './gallery'
import { chatHeaders, GatewayKeyLink, useGatewayKey } from './model-controls'
import { Badge, Notice, PageHeader, SectionHeader } from './ui'

const model = 'qwen-image-2.1'
const styles = ['电影级光影', '中式仙境', '赛博朋克', '二次元立绘']
const presets = [
  { id: 'square', label: '1:1', width: 1024, height: 1024 },
  { id: 'wide', label: '16:9', width: 1280, height: 768 },
  { id: 'portrait', label: '3:4 立绘', width: 896, height: 1152 },
  { id: 'custom', label: '自定义', width: 0, height: 0 },
]

interface Colab {
  health?: Health
  error: string
  refresh: () => Promise<void>
  update: (health: Health) => void
}

function useElapsed(start?: number, frequency = 100) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (start === undefined) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), frequency)
    return () => window.clearInterval(timer)
  }, [start, frequency])
  return start === undefined ? 0 : Math.max(0, (now - start) / 1000)
}

function uptime(seconds: number) {
  const total = Math.max(0, Math.floor(seconds))
  return [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60]
    .map(part => String(part).padStart(2, '0')).join(':')
}

function fmtMS(seconds: number) {
  const total = Math.max(0, Math.floor(seconds))
  return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`
}

function fmtGiB(mib: number | null | undefined) {
  if (mib == null || !Number.isFinite(mib)) return '—'
  return mib >= 1024 ? `${(mib / 1024).toFixed(1)} GiB` : `${mib} MiB`
}

interface ColabUsage {
  balance: number | null
  rate_per_hour: number | null
  active_assignments: number
  estimated_hours_left: number | null
}

function formatHours(hours: number | null) {
  if (hours === null || !Number.isFinite(hours)) return '未计费'
  if (hours < 1) return `约 ${Math.max(1, Math.round(hours * 60))} 分钟`
  return `约 ${hours.toFixed(1)} 小时`
}

function VramBudgetBar({ watchdog }: { watchdog?: WatchdogStatus }) {
  const b = watchdog?.vram_budget
  if (!b || !b.total_mib) {
    return <div className="guardrail-strip data-panel">
      <span>GGUF / 生图显存 97% 动态预算将在连接带 CUDA 观测的实例后自动呈现。</span>
      <span className="tabular">{watchdog?.cuda_ok === false ? 'CUDA 未就绪' : '待采集'}</span>
    </div>
  }

  const total = b.total_mib
  const pct = (val: number | null | undefined) => val && total > 0 ? Math.max(0, Math.min(100, (val / total) * 100)) : 0
  const hasBreakdown = b.weights_mib != null

  return <div>
    <div className="metric-pair vram-heading">
      <strong>
        97% 显存上限观测（{watchdog?.gpu_name || 'Colab GPU'} · 总计 {fmtGiB(total)}）
      </strong>
      <span className="tabular vram-caption">
        可用上限 {fmtGiB(b.usable_mib)} · 保留 {fmtGiB(b.reserved_mib)} (3%)
      </span>
    </div>

    <div className="vram-bar" role="meter" aria-label="97% 显存动态预算" aria-valuemin={0} aria-valuemax={total} aria-valuenow={b.used_mib ?? 0}>
      {hasBreakdown ? <>
        <div className="vram-seg vram-driver" style={{ width: `${pct(b.driver_mib)}%` }} title={`Driver ${fmtGiB(b.driver_mib)}`} />
        <div className="vram-seg vram-fixed" style={{ width: `${pct(b.fixed_mib)}%` }} title={`Fixed ${fmtGiB(b.fixed_mib)}`} />
        <div className="vram-seg vram-used" style={{ width: `${pct(b.weights_mib)}%` }} title={`模型权重 ${fmtGiB(b.weights_mib)}`} />
        <div className="vram-seg vram-kv" style={{ width: `${pct(b.kv_cache_mib)}%` }} title={`KV Cache ${fmtGiB(b.kv_cache_mib)}`} />
      </> : <>
        <div className="vram-seg vram-used" style={{ width: `${pct(b.used_mib)}%` }} title={`已用显存 ${fmtGiB(b.used_mib)}`} />
        <div className="vram-seg vram-remaining" style={{ width: `${pct(b.headroom_mib)}%` }} title={`97% 内可用余量 ${fmtGiB(b.headroom_mib)}`} />
      </>}
    </div>

    <div className="vram-legend">
      {hasBreakdown ? <>
        <span className="legend-item"><span className="legend-swatch vram-driver" />Driver {fmtGiB(b.driver_mib)}</span>
        <span className="legend-item"><span className="legend-swatch vram-fixed" />Fixed {fmtGiB(b.fixed_mib)}</span>
        <span className="legend-item"><span className="legend-swatch vram-used" />权重 {fmtGiB(b.weights_mib)}</span>
        <span className="legend-item"><span className="legend-swatch vram-kv" />KV ({b.kv_dtype || 'auto'}) {fmtGiB(b.kv_cache_mib)}</span>
      </> : <>
        <span className="legend-item"><span className="legend-swatch vram-used" />已观测占用 {fmtGiB(b.used_mib)}</span>
        <span className="legend-item"><span className="legend-swatch vram-remaining" />97% 可用余量 {fmtGiB(b.headroom_mib)}</span>
        <span className="legend-item"><span className="legend-swatch vram-reserved" />3% 系统保留 {fmtGiB(b.reserved_mib)}</span>
      </>}
    </div>
  </div>
}

function ColabComputeBar({ colab, generating, onGraceChange }: { colab: Colab; generating: boolean; onGraceChange: (active: boolean) => void }) {
  const { health } = colab
  const [action, setAction] = useState<'start' | 'stop'>()
  const [actionError, setActionError] = useState('')
  const [trayOpen, setTrayOpen] = useState(() => localStorage.getItem('prism.colab-tray') === '1')
  const [logs, setLogs] = useState('')
  const [logError, setLogError] = useState('')
  const [logLoading, setLogLoading] = useState(false)
  const [usage, setUsage] = useState<ColabUsage>()
  const [usageLoading, setUsageLoading] = useState(false)
  const [usageError, setUsageError] = useState('')
  const [watchdog, setWatchdog] = useState<WatchdogStatus>()
  const [watchdogNote, setWatchdogNote] = useState('')
  const [extending, setExtending] = useState(false)
  const [extendMsg, setExtendMsg] = useState('')
  const [tickDelta, setTickDelta] = useState(0)

  const phase = health?.phase
  const idleDetails = (!phase || phase === 'idle') && !watchdog?.alive && !usage
  const inGrace = Boolean(watchdog?.alive && watchdog.in_grace)
  useEffect(() => onGraceChange(inGrace), [inGrace, onGraceChange])
  const working = isWorking(phase)
  const elapsed = useElapsed(health?.started_at && phase !== 'error' ? Date.parse(health.started_at) : undefined, 1000)
  const controls = health?.colab_control_available && !colab.error && !action && !working

  const loadUsage = useCallback(async () => {
    setUsageLoading(true)
    setUsageError('')
    try {
      setUsage(await api<ColabUsage>('/local/colab-usage', { signal: AbortSignal.timeout(16000) }))
    } catch (error) {
      setUsageError(message(error))
    } finally {
      setUsageLoading(false)
    }
  }, [])

  const loadWatchdog = useCallback(async () => {
    try {
      const data = await api<WatchdogStatus>('/local/colab-watchdog', { signal: AbortSignal.timeout(16000) })
      setWatchdog(data)
      setTickDelta(0)
      setWatchdogNote('')
    } catch (error) {
      if (error instanceof APIError && (error.status === 502 || error.status === 503)) {
        setWatchdogNote('外部 Colab CLI 暂未返回看门狗状态（等待 Stage A CLI 部署）。')
      } else {
        setWatchdogNote(message(error))
      }
    }
  }, [])

  useEffect(() => {
    if (health?.colab_control_available && phase === 'ready') {
      void loadUsage()
      void loadWatchdog()
      const poll = window.setInterval(() => { void loadWatchdog() }, 15000)
      return () => window.clearInterval(poll)
    }
  }, [health?.colab_control_available, phase, loadUsage, loadWatchdog])

  useEffect(() => {
    if (!watchdog?.alive) return
    const timer = window.setInterval(() => setTickDelta(d => d + 1), 1000)
    return () => window.clearInterval(timer)
  }, [watchdog?.alive])

  async function extendWatchdog() {
    if (extending) return
    setExtending(true)
    setExtendMsg('')
    try {
      const next = await api<WatchdogStatus>('/local/colab-watchdog/extend', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: AbortSignal.timeout(16000),
        body: JSON.stringify({ minutes: 30 }),
      })
      setWatchdog(next)
      setTickDelta(0)
      setWatchdogNote('')
      setExtendMsg('已成功续期 +30 分钟')
      window.setTimeout(() => setExtendMsg(''), 2500)
    } catch (error) {
      setWatchdogNote(message(error))
    } finally {
      setExtending(false)
    }
  }

  async function run(command: 'start' | 'stop') {
    setAction(command)
    setActionError('')
    try {
      if (command === 'start') {
        colab.update(await api<Health>('/local/colab-start', { method: 'POST' }))
      } else {
        await api('/local/colab-stop', { method: 'POST', signal: AbortSignal.timeout(80000) })
      }
    } catch (error) {
      setActionError(error instanceof APIError && error.status === 409 ? 'Colab 操作正在进行，请稍候。' : message(error))
    } finally {
      await colab.refresh()
      setAction(undefined)
    }
  }

  async function loadLogs() {
    setLogLoading(true)
    setLogError('')
    try {
      setLogs((await api<{ logs: string }>('/local/colab-logs', { signal: AbortSignal.timeout(12000) })).logs)
    } catch (error) {
      setLogError(message(error))
    } finally {
      setLogLoading(false)
    }
  }

  const remainingS = watchdog?.remaining_s != null ? Math.max(0, watchdog.remaining_s - tickDelta) : null
  const idleRemainingS = watchdog?.idle_remaining_s != null ? Math.max(0, watchdog.idle_remaining_s - tickDelta) : null
  const tone = action ? 'warn' : colab.error ? 'bad' : phaseTone(health)

  return <section className={'glass-island glass-specular compute-bar-shell' + (inGrace ? ' is-warning' : '')}>
    <div className="compute-bar-main">
      <div className="compute-metrics">
        <div className="metric-pair">
          <span className={'live-dot ' + tone} />
          <span className="metric-val tabular">
            {action === 'stop' ? '正在释放 GPU…' : action === 'start' ? '正在申请 GPU…' : colab.error || phaseLabel(health)}
          </span>
        </div>

        {remainingS !== null ? (
          <div className="metric-pair">
            <span className="metric-label">总限额</span>
            <span className="metric-val tabular">{uptime(remainingS)}</span>
          </div>
        ) : (
          health?.started_at && phase !== 'error' && (
            <div className="metric-pair">
              <span className="metric-label">已运行</span>
              <span className="metric-val tabular">{uptime(elapsed)}</span>
            </div>
          )
        )}

        {idleRemainingS !== null && watchdog?.idle_timeout_s != null && (
          <div className="metric-pair">
            <span className="metric-label">空闲检测</span>
            <span className="metric-val tabular">{fmtMS(idleRemainingS)} / {fmtMS(watchdog.idle_timeout_s)}</span>
          </div>
        )}

        {usage && (
          <div className="metric-pair">
            <span className="metric-label">CCU</span>
            <span className="metric-val tabular">
              {usage.balance != null ? usage.balance.toFixed(1) : '—'}
              {usage.rate_per_hour != null ? ` · ${usage.rate_per_hour.toFixed(2)}/h` : ''}
              {usage.estimated_hours_left != null ? ` (${formatHours(usage.estimated_hours_left)})` : ''}
            </span>
          </div>
        )}
      </div>

      <div className="compute-actions">
        {watchdog?.alive && (
          <button type="button" className={inGrace ? 'btn-liquid-primary btn-sm' : 'btn-soft-glass btn-sm'} disabled={extending} onClick={() => void extendWatchdog()}>
            <Clock3 size={14} />{extending ? '续期中…' : '+30m 续期'}
          </button>
        )}

        {(!watchdog?.alive && (phase === 'idle' || phase === 'error' || !phase)) && (
          <button type="button" className="btn-liquid-primary btn-sm" disabled={!controls || (phase !== 'idle' && phase !== 'error')}
            onClick={() => void run('start')}>
            <Play size={14} />一键启动 Colab
          </button>
        )}

        {phase && phase !== 'idle' && (
          <AlertDialog.Root>
            <AlertDialog.Trigger asChild>
              <button type="button" className="btn-soft-glass btn-danger" disabled={!controls || generating}>
                <Power size={14} />释放 GPU
              </button>
            </AlertDialog.Trigger>
            <AlertDialog.Portal>
              <AlertDialog.Overlay className="overlay" />
              <AlertDialog.Content className="modal">
                <AlertDialog.Title>释放 Colab GPU？</AlertDialog.Title>
                <AlertDialog.Description>此操作会断开本机隧道并销毁远端运行时。再次生成前需要重新启动并加载模型。</AlertDialog.Description>
                <div className="actions dialog-actions">
                  <AlertDialog.Cancel className="button">取消</AlertDialog.Cancel>
                  <AlertDialog.Action className="button danger-filled" onClick={() => void run('stop')}>确认释放 GPU</AlertDialog.Action>
                </div>
              </AlertDialog.Content>
            </AlertDialog.Portal>
          </AlertDialog.Root>
        )}

        <button type="button" className="btn-ghost-glass" aria-expanded={trayOpen}
          onClick={() => {
            const next = !trayOpen
            setTrayOpen(next)
            localStorage.setItem('prism.colab-tray', next ? '1' : '0')
            if (next && !idleDetails && health?.colab_control_available && !logs && !logLoading) void loadLogs()
          }}>
          <span>{trayOpen ? '收起细节' : '展开细节'}</span>
          <ChevronDown size={14} className={'tray-chevron' + (trayOpen ? ' is-turned' : '')} />
        </button>
      </div>
    </div>

    {(actionError || health?.last_error || extendMsg) && (
      <div className="compute-feedback">
        {extendMsg && <Notice tone="good">{extendMsg}</Notice>}
        {(actionError || health?.last_error) && <Notice>{actionError || health?.last_error}</Notice>}
      </div>
    )}

    <div className="guardrail-strip data-panel is-locked" title="锁定 97% 显存上限与空闲自动释放，防止 Agent 耗尽算力。仅可通过环境变量调整。">
      <span className="actions"><LockKeyhole size={14} aria-hidden="true" />Agent 成本护栏</span>
      <Badge>已锁定</Badge>
    </div>
    {trayOpen && (
      <div className="compute-tray">
        {watchdog?.in_grace && (
          <Notice tone="warn">
            Watchdog 即将到期预警（grace_s）：请点击「+30m 续期」或确认远端文件已保存，否则将自动释放。
          </Notice>
        )}

        {!health?.colab_control_available && (
          <p className="micro">Colab 一键启停与 Watchdog 需要在 Windows 上配置 <code>COLAB_CLI_PATH</code>（若仅使用本地 8000 端口服务，仍可直接生图）。</p>
        )}

        {idleDetails ? <p className="micro">启动 Colab GPU 后将实时显示 97% 显存预算、CCU 余额与远端日志。</p> : <>
        <VramBudgetBar watchdog={watchdog} />

        <div className="tray-grid">
          <div className="guardrail-strip data-panel">
            <span>
              {usageError
                ? `点数查询：${usageError}`
                : usage
                  ? `活跃实例 ${usage.active_assignments} · 点数余额 ${usage.balance?.toFixed(1) ?? '—'}`
                  : '等待加载 CCU 点数余额'}
            </span>
            {health?.colab_control_available && (
              <button type="button" className="btn-ghost-glass" disabled={usageLoading} onClick={() => { void loadUsage(); void loadWatchdog() }}>
                <RefreshCw size={13} />刷新算力状态
              </button>
            )}
          </div>

        </div>

        {watchdogNote && <span className="micro">{watchdogNote}</span>}

        {health?.colab_control_available && (
          <div className="log-view">
            <div className="actions studio-split">
              <span className="micro"><List size={13} className="log-heading-icon" />Colab 最近 30 行日志</span>
              <button type="button" className="btn-ghost-glass" disabled={logLoading} onClick={() => void loadLogs()}>
                <RefreshCw size={13} />{logLoading ? '读取中…' : '刷新日志'}
              </button>
            </div>
            <pre>{logLoading ? '正在读取…' : logError || logs || '暂无日志'}</pre>
          </div>
        )}
        </>}
      </div>
    )}
  </section>
}

interface ShareState {
  available: boolean
  running: boolean
  url: string
  username: string
  password: string
  max_images: number
  error: string | null
}

function ShareCard({ visible }: { visible: boolean }) {
  const [state, setState] = useState<ShareState>()
  const [maxImages, setMaxImages] = useState(20)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    if (!visible) return
    let active = true
    api<ShareState>('/local/studio-share').then(data => {
      if (active) setState(data)
    }).catch(() => {})
    return () => { active = false }
  }, [visible])

  if (!visible || (state && !state.available)) return null

  async function toggle(start: boolean) {
    setBusy(true)
    setErr('')
    setCopied(false)
    try {
      const next = start
        ? await api<ShareState>('/local/studio-share/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: AbortSignal.timeout(35000),
            body: JSON.stringify({ max_images: maxImages }),
          })
        : await api<ShareState>('/local/studio-share/stop', { method: 'POST', signal: AbortSignal.timeout(15000) })
      setState(next)
    } catch (error) {
      setErr(message(error))
    } finally {
      setBusy(false)
    }
  }

  async function copyInvite() {
    if (!state?.url) return
    const text = `生图工作台临时链接：${state.url}\n账号：${state.username}\n密码：${state.password}\n（本次限额 ${state.max_images} 张，用完即失效）`
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch {
      setErr('无法写入剪贴板，请手动复制。')
    }
  }

  return <details className="surface colab-card share-card">
    <summary><span>临时外网分享</span>
      <Badge tone={busy ? 'warn' : state?.running ? 'good' : ''} dot>{busy ? '处理中…' : state?.running ? '进行中' : '未开启'}</Badge>
    </summary>
    <div className="share-card-body">
    <p className="micro">仅开放生图 · 随机密码保护</p>
    {!state?.running ? <>
      <label className="field">本次分享最多生图张数
        <input type="number" min={1} max={200} value={maxImages} disabled={busy}
          onChange={e => setMaxImages(Math.max(1, Math.min(200, Number(e.target.value) || 20)))} />
      </label>
      <button type="button" className="btn-soft-glass" disabled={busy} onClick={() => void toggle(true)}>
        <Share2 size={14} />生成临时分享链接
      </button>
    </> : <>
      <div className="log-view share-log">
        <div className="share-url"><strong>链接：</strong>{state.url}</div>
        <div><strong>账号：</strong><code>{state.username}</code> &nbsp; <strong>密码：</strong><code>{state.password}</code></div>
      </div>
      <div className="actions">
        <button type="button" className="btn-liquid-primary btn-sm" onClick={() => void copyInvite()}>
          {copied ? <Check size={14} /> : <Clipboard size={14} />}{copied ? '已复制分享信息' : '复制链接与密码'}
        </button>
        <button type="button" className="btn-soft-glass btn-danger" disabled={busy} onClick={() => void toggle(false)}>
          <Power size={14} />撤销分享
        </button>
      </div>
    </>}
    {(err || state?.error) && <Notice>{err || state?.error}</Notice>}
    </div>
  </details>
}

function useImageUrl(image?: Blob) {
  const [entry, setEntry] = useState<{ blob: Blob; url: string }>()
  useEffect(() => {
    if (!image) { setEntry(undefined); return }
    const url = URL.createObjectURL(image)
    setEntry({ blob: image, url })
    return () => URL.revokeObjectURL(url)
  }, [image])
  return entry?.blob === image ? entry?.url : undefined
}

function Thumbnail({ record, disabled, select }: { record: RecordImage; disabled: boolean; select: () => void }) {
  const url = useImageUrl(record.image)
  return <button className="thumbnail" type="button" disabled={disabled} onClick={select}
    title={record.prompt} aria-label={'查看历史图片 · ' + record.prompt}>
    <img src={url} alt="" loading="lazy" />
    <span className="tabular">{record.width} × {record.height}</span>
  </button>
}

export function Studio({ colab, onNavigate }: { colab: Colab; onNavigate?: (path: string) => void }) {
  const [prompt, setPrompt] = useState('')
  const [preset, setPreset] = useState('square')
  const [width, setWidth] = useState('1024')
  const [height, setHeight] = useState('1024')
  const [steps, setSteps] = useState(30)
  const [seed, setSeed] = useState('-1')
  const [key] = useGatewayKey()
  const [needsKey, setNeedsKey] = useState(false)
  const [history, setHistory] = useState<RecordImage[]>([])
  const [selected, setSelected] = useState<RecordImage>()
  const [lightbox, setLightbox] = useState(false)
  const [busySince, setBusySince] = useState<number>()
  const [formError, setFormError] = useState('')
  const [galleryError, setGalleryError] = useState('')
  const [feedback, setFeedback] = useState('')
  const [removing, setRemoving] = useState(false)
  const [lastSeed, setLastSeed] = useState<number>()
  const inFlight = useRef(false)
  const busy = busySince !== undefined
  const elapsed = useElapsed(busySince)
  const url = useImageUrl(selected?.image)
  const [watchdogInGrace, setWatchdogInGrace] = useState(false)
  const ready = !colab.error && colab.health?.phase === 'ready' && colab.health.status === 'ok'

  useEffect(() => {
    let active = true
    readGallery().then(rows => {
      if (!active) return
      setHistory(rows)
      setSelected(rows[0])
      setLastSeed(rows[0]?.seed)
    }).catch(() => { if (active) setGalleryError('无法读取浏览器本地画廊。') })
    return () => { active = false }
  }, [])

  function choosePreset(id: string) {
    setPreset(id)
    const entry = presets.find(item => item.id === id)
    if (entry?.width) {
      setWidth(String(entry.width))
      setHeight(String(entry.height))
    }
  }

  function reuse(record: Parameters) {
    setPrompt(record.prompt)
    setWidth(String(record.width))
    setHeight(String(record.height))
    setSteps(record.steps)
    setSeed(String(record.seed))
    setPreset(presets.find(item => item.width === record.width && item.height === record.height)?.id || 'custom')
    setFormError('')
    setLightbox(false)
    setFeedback('已回填生图参数')
  }

  async function generate() {
    if (!ready || inFlight.current) return
    setFormError('')
    setFeedback('')
    const dimensions = [Number(width), Number(height)]
    const requestedSeed = Number(seed)
    if (!prompt.trim()) { setFormError('请输入提示词。'); return }
    if (dimensions.some(n => !Number.isInteger(n) || n < 256 || n > 2048 || n % 8 !== 0)) {
      setFormError('宽和高须在 256–2048 之间，且为 8 的倍数。'); return
    }
    if (!seed.trim() || !Number.isSafeInteger(requestedSeed) || requestedSeed < -1) {
      setFormError('Seed 必须为 -1 或非负安全整数。'); return
    }
    setNeedsKey(false)
    const [w, h] = dimensions
    const actualSeed = requestedSeed === -1 ? crypto.getRandomValues(new Uint32Array(1))[0] : requestedSeed
    const started = Date.now()
    inFlight.current = true
    setBusySince(started)
    try {
      const result = await api<{ data: { b64_json?: string }[] }>('/v1/images/generations', {
        method: 'POST',
        headers: chatHeaders(key),
        signal: AbortSignal.timeout(900000),
        body: JSON.stringify({ model, prompt: prompt.trim(), size: w + 'x' + h, n: 1, steps, seed: actualSeed, response_format: 'b64_json' }),
      })
      const encoded = result.data?.[0]?.b64_json
      if (!encoded) throw new Error('生图服务未返回 PNG 图片。')
      const image = new Blob([Uint8Array.from(atob(encoded), char => char.charCodeAt(0))], { type: 'image/png' })
      const created = Date.now()
      const record = {
        id: new Date(created).toISOString() + '-' + crypto.randomUUID(),
        created, elapsed: (created - started) / 1000, image, prompt: prompt.trim(),
        width: w, height: h, steps, seed: actualSeed,
      }
      setSelected(record)
      setLastSeed(actualSeed)
      try {
        await saveImage(record)
        setHistory(await readGallery())
        setGalleryError('')
      } catch {
        setGalleryError('图片已生成，本地画廊保存失败。可从预览下载。')
      }
    } catch (error) {
      if (error instanceof APIError && error.status === 401) setNeedsKey(true)
      setFormError(message(error))
    } finally {
      inFlight.current = false
      setBusySince(undefined)
    }
  }

  async function remove(record: RecordImage) {
    setRemoving(true)
    try {
      await deleteImage(record.id)
      const rows = await readGallery()
      setHistory(rows)
      setSelected(current => current?.id === record.id ? rows[0] : current)
      setLightbox(false)
      setGalleryError('')
    } catch {
      setGalleryError('无法删除本地图片，请重试。')
    } finally {
      setRemoving(false)
    }
  }

  async function copy(record: RecordImage) {
    try {
      await navigator.clipboard.writeText(JSON.stringify({
        model, prompt: record.prompt, size: record.width + 'x' + record.height, steps: record.steps, seed: record.seed,
      }, null, 2))
      setFeedback('已复制提示词与参数')
    } catch {
      setFeedback('浏览器无法写入剪贴板')
    }
  }

  return <div className="scroll-module">
    <div className="module-inner studio-module">
      <PageHeader title="Colab 算力" />
      <ColabComputeBar colab={colab} generating={busy} onGraceChange={setWatchdogInGrace} />

      <div className="studio-grid">
        <div className="studio-preview">
          <form className="glass-island glass-specular parameter-card"
            onSubmit={event => { event.preventDefault(); void generate() }}>
            <label className="field">提示词
              <textarea placeholder="描述场景、主体、光线与构图…" title="Enter 生成单行提示词，Ctrl+Enter 生成多行提示词" rows={3} value={prompt} onChange={event => setPrompt(event.target.value)}
                onKeyDown={event => {
                  if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229 && (event.ctrlKey || !prompt.includes('\n'))) {
                    event.preventDefault()
                    event.currentTarget.form?.requestSubmit()
                  }
                }} />
            </label>
            <div className="actions studio-split">
              <span className="micro">{!ready ? '请先在顶部算力条启动或连接 Colab GPU' : 'Enter / Ctrl+Enter 生成'}</span>
              <button type="submit" className={ready && !watchdogInGrace && !lightbox ? 'btn-liquid-primary' : 'btn-soft-glass'} disabled={!ready || busy}>
                <Sparkles size={15} />{busy ? '正在生成…' : '生成图片'}
              </button>
            </div>
            <div className="style-tags">
              {styles.map(style => (
                <button type="button" className="chip" key={style}
                  onClick={() => setPrompt(value => value.includes(style) ? value : [value.trim(), style].filter(Boolean).join('，'))}>
                  {style}
                </button>
              ))}
            </div>

            <fieldset>
              <legend>画幅与采样</legend>
              <div className="presets">
                {presets.map(item => (
                  <button key={item.id} type="button" aria-pressed={preset === item.id}
                    className="preset" onClick={() => choosePreset(item.id)}>
                    <strong>{item.label}</strong>
                    {item.width > 0 && <span className="tabular preset-dimensions">{item.width}×{item.height}</span>}
                  </button>
                ))}
              </div>
              {preset === 'custom' && (
                <div className="dimensions">
                  <label className="field">宽度<input type="number" min="256" max="2048" step="8" required value={width} onChange={event => setWidth(event.target.value)} /></label>
                  <label className="field">高度<input type="number" min="256" max="2048" step="8" required value={height} onChange={event => setHeight(event.target.value)} /></label>
                </div>
              )}
            </fieldset>

            <details>
              <summary className="micro advanced-summary">高级参数（步数 {steps} / Seed {seed}）</summary>
              <div className="advanced-fields">
                <label className="field">采样步数 ({steps})
                  <input type="range" min="10" max="50" value={steps} onChange={event => setSteps(Number(event.target.value))} />
                </label>
                <label className="field">Seed（-1 随机）
                  <input type="number" min="-1" step="1" value={seed} onChange={event => setSeed(event.target.value)} />
                </label>
                <button type="button" className="btn-ghost-glass" disabled={lastSeed === undefined} onClick={() => setSeed(String(lastSeed))}>
                  <LockKeyhole size={14} />锁定上次种子
                </button>
              </div>
            </details>

            {formError && <Notice>{formError}{needsKey && <> · <GatewayKeyLink onNavigate={onNavigate} /></>}</Notice>}
          </form>

          <section className="surface canvas-panel">
            <SectionHeader title="生图画布 · Qwen-Image-2.1"
              actions={selected && !busy && (
                <button className="icon-button" type="button" aria-label="全屏预览" onClick={() => setLightbox(true)}>
                  <Expand size={16} />
                </button>
              )} />
            <div className={'canvas data-panel' + (busy ? ' is-working' : selected ? '' : ' is-idle-empty')} aria-busy={busy}>
              {busy ? (
                <div className="canvas-placeholder">
                  <span className="canvas-skeleton" aria-hidden="true" />
                  <strong className="tabular"><span role="status">正在推理 ({steps} 步)</span> · {elapsed.toFixed(1)}s</strong>
                  <span>图像生成完成后将自动保活 GPU 心跳</span>
                </div>
              ) : selected ? (
                <button type="button" className="canvas-image" aria-label="打开图片灯箱" onClick={() => setLightbox(true)}>
                  <img src={url} alt={selected.prompt} />
                </button>
              ) : (
                <div className="canvas-placeholder">
                  <Cpu size={28} />
                  <strong>等待生成图像</strong>
                  <span>输入提示词并点击生成，或从右侧历史画廊选择。</span>
                </div>
              )}
            </div>

            {selected && !busy && (
              <div className="preview-footer">
                <div className="tabular preview-meta">
                  <strong>{selected.width} × {selected.height}</strong> · {selected.steps} 步 · Seed {selected.seed} · {selected.elapsed.toFixed(1)}s
                </div>
                <div className="actions">
                  {url && <a className="btn-soft-glass" href={url} download={'qwen-' + selected.seed + '.png'}><Download size={14} />下载 PNG</a>}
                  <button className="btn-soft-glass" type="button" onClick={() => void copy(selected)}><Clipboard size={14} />复制参数</button>
                </div>
              </div>
            )}
            {feedback && <Notice tone="good">{feedback}</Notice>}
          </section>
        </div>

        <div className="studio-controls">
          <section className="surface history-panel">
            <SectionHeader title="作品画廊" actions={<Badge>{history.length} / 50</Badge>} />
            {galleryError && <Notice>{galleryError}</Notice>}
            {history.length > 0 ? (
              <div className="gallery-grid">
                {history.map(record => (
                  <Thumbnail key={record.id} record={record} disabled={busy} select={() => { setSelected(record); setLightbox(true) }} />
                ))}
              </div>
            ) : (
              <div className="empty"><ImageIcon size={20} className="empty-gallery-icon" />暂无历史图片</div>
            )}
          </section>

          <ShareCard visible={Boolean(colab.health?.colab_control_available)} />
        </div>
      </div>

      {selected && <Dialog.Root open={lightbox} onOpenChange={setLightbox}>
        <Dialog.Portal>
          <Dialog.Overlay className="overlay" />
          <Dialog.Content className="lightbox">
            <Dialog.Title>图片预览</Dialog.Title>
            <Dialog.Description>{selected.prompt}</Dialog.Description>
            <Dialog.Close className="icon-button dialog-close" aria-label="关闭预览"><X size={16} /></Dialog.Close>
            <img src={url} alt={selected.prompt} />
            <div className="actions">
              <button className="btn-liquid-primary btn-sm" type="button" onClick={() => reuse(selected)}><RotateCcw size={14} />复用参数</button>
              {url && <a className="btn-soft-glass" href={url} download={'qwen-' + selected.seed + '.png'}><Download size={14} />下载 PNG</a>}
              {history.some(item => item.id === selected.id) && (
                <AlertDialog.Root>
                  <AlertDialog.Trigger asChild>
                    <button className="btn-soft-glass btn-danger" type="button" disabled={removing}>
                      <Trash2 size={14} />删除
                    </button>
                  </AlertDialog.Trigger>
                  <AlertDialog.Portal>
                    <AlertDialog.Overlay className="overlay gallery-delete-overlay" />
                    <AlertDialog.Content className="modal gallery-delete-modal">
                      <AlertDialog.Title>删除这张图片？</AlertDialog.Title>
                      <AlertDialog.Description>确认后将从本地作品画廊移除这张图片。</AlertDialog.Description>
                      <div className="actions dialog-actions">
                        <AlertDialog.Cancel className="button">取消</AlertDialog.Cancel>
                        <AlertDialog.Action className="button danger-filled" onClick={() => void remove(selected)}>确认删除</AlertDialog.Action>
                      </div>
                    </AlertDialog.Content>
                  </AlertDialog.Portal>
                </AlertDialog.Root>
              )}
            </div>
            {galleryError && <Notice>{galleryError}</Notice>}
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>}
    </div>
  </div>
}
