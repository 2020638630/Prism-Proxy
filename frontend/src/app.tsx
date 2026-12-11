import * as Switch from '@radix-ui/react-switch'
import { Minus, PanelLeftClose, PanelLeftOpen, Square, Sun, X } from 'lucide-react'
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { api, desktopRuntime, isWorking, phaseLabel, phaseTone, type Health } from './api'
import { SegmentedTabs } from './ui'

const Dashboard = lazy(() => import('./dashboard').then(module => ({ default: module.Dashboard })))
const Settings = lazy(() => import('./settings').then(module => ({ default: module.Settings })))
const Studio = lazy(() => import('./studio').then(module => ({ default: module.Studio })))
const Chat = lazy(() => import('./chat').then(module => ({ default: module.Chat })))

const chatPath = '/chat'
const darkScheme = '(prefers-color-scheme: dark)'
const forcedColors = '(forced-colors: active)'

type NavPath = '/chat' | '/dashboard' | '/studio' | '/model-settings'
type ThemeMode = 'system' | 'light' | 'dark'
type ContrastMode = 'normal' | 'high'

const navOptions: readonly { value: NavPath; label: string }[] = [
  { value: chatPath, label: 'AI 对话' },
  { value: '/dashboard', label: '用量看板' },
  { value: '/studio', label: 'Colab 算力' },
  { value: '/model-settings', label: '模型与服务' },
]

function resolveRoute(loc: Pick<Location, 'pathname' | 'search'>): NavPath {
  const pathname = loc.pathname === '/settings' ? '/model-settings' : loc.pathname
  const tab = new URLSearchParams(loc.search).get('tab')
  if (pathname === chatPath || (pathname === '/model-settings' && tab === 'chat')) return chatPath
  if (pathname === '/studio') return '/studio'
  if (pathname === '/model-settings') return '/model-settings'
  return '/dashboard'
}

function applyAppearance(update: () => void, animate: boolean) {
  if (!animate || !document.startViewTransition ||
    window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    update()
  } else {
    document.startViewTransition(() => { flushSync(update) })
  }
}

function useColabHealth() {
  const [health, setHealth] = useState<Health>()
  const [error, setError] = useState('')
  const timer = useRef<number | undefined>(undefined)
  const pending = useRef<AbortController | undefined>(undefined)
  const interval = useRef(15000)

  const refresh = useCallback(async () => {
    window.clearTimeout(timer.current)
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    const started = Date.now()
    try {
      const data = await api<Health>('/local/colab-health', {
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]),
      })
      if (controller.signal.aborted) return
      setHealth(data)
      setError('')
      interval.current = isWorking(data.phase) ? 3000 : 15000
    } catch {
      if (!controller.signal.aborted) setError('无法查询 Colab 状态')
    } finally {
      if (!controller.signal.aborted) {
        timer.current = window.setTimeout(refresh, Math.max(0, interval.current - (Date.now() - started)))
      }
    }
  }, [])

  useEffect(() => {
    void refresh()
    return () => {
      pending.current?.abort()
      window.clearTimeout(timer.current)
    }
  }, [refresh])

  function update(next: Health) {
    interval.current = isWorking(next.phase) ? 3000 : 15000
    setHealth(next)
    setError('')
  }

  return { health, error, refresh, update }
}

export function App() {
  const [locationKey, setLocationKey] = useState(() => window.location.pathname + window.location.search)
  const currentUrl = new URL(locationKey, window.location.origin)
  const route = resolveRoute(currentUrl)
  const [railOpen, setRailOpen] = useState(() => {
    if (typeof window !== 'undefined' && window.innerWidth <= 1080) return false
    return localStorage.getItem('prism-console.collapsed') !== 'true'
  })
  const [manualRailOpen, setManualRailOpen] = useState(() => localStorage.getItem('prism-console.collapsed') !== 'true')
  const [gateway, setGateway] = useState<boolean>()
  const desktop = desktopRuntime()
  const [desktopStatus, setDesktopStatus] = useState('')
  const [systemContrast, setSystemContrast] = useState(false)
  const [captionError, setCaptionError] = useState(false)
  const [theme, setTheme] = useState<ThemeMode>(() => {
    const saved = localStorage.getItem('prism.theme')
    return saved === 'dark' || saved === 'system' ? saved : 'light'
  })
  const [systemDark, setSystemDark] = useState(() => window.matchMedia(darkScheme).matches)
  const effectiveTheme = theme === 'system' ? (systemDark ? 'dark' : 'light') : theme
  const [contrast, setContrast] = useState<ContrastMode>(() =>
    (desktop ? localStorage.getItem('prism.contrast') : document.documentElement.getAttribute('data-contrast')) === 'high' ||
      (desktop && !localStorage.getItem('prism.contrast') && window.matchMedia('(prefers-contrast: more)').matches)
      ? 'high' : 'normal',
  )
  const [appearanceOpen, setAppearanceOpen] = useState(false)
  type UpdateStatus = { automatic: boolean; last_attempt: number | null; available: string | null }
  const [update, setUpdate] = useState<UpdateStatus>()
  const [checking, setChecking] = useState(false)
  const [updateError, setUpdateError] = useState('')
  useEffect(() => {
    if (!desktop || !appearanceOpen) return
    let active = true
    void desktop.core.invoke<UpdateStatus>('desktop_update_status').then(
      value => { if (active) setUpdate(value) },
      () => { if (active) setUpdateError('无法读取更新设置') },
    )
    return () => { active = false }
  }, [desktop, appearanceOpen])

  async function changeUpdate(action: 'desktop_set_auto_update' | 'desktop_check_update', enabled?: boolean) {
    if (!desktop || checking) return
    setChecking(true)
    setUpdateError('')
    try {
      setUpdate(await desktop.core.invoke<UpdateStatus>(action, enabled === undefined ? undefined : { enabled }))
    } catch {
      setUpdateError('无法访问更新设置，请稍后再试')
    } finally {
      setChecking(false)
    }
  }

  const appearanceRef = useRef<HTMLDivElement>(null)
  const colab = useColabHealth()

  const navigate = useCallback((nextPath: string) => {
    if (window.location.pathname + window.location.search !== nextPath) {
      window.history.pushState(null, '', nextPath)
    }
    setLocationKey(nextPath)
  }, [])

  useEffect(() => {
    const onPopState = () => setLocationKey(window.location.pathname + window.location.search)
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  useEffect(() => {
    if (route === chatPath && currentUrl.pathname !== chatPath) {
      window.history.replaceState(window.history.state, '', chatPath)
      setLocationKey(chatPath)
    }
  }, [route, currentUrl.pathname])

  /* Auto-collapse session rail cleanly when window narrows to <= 1080px */
  useEffect(() => {
    const media = window.matchMedia('(max-width: 1080px)')
    const onResize = () => setRailOpen(media.matches ? false : manualRailOpen)
    media.addEventListener('change', onResize)
    return () => media.removeEventListener('change', onResize)
  }, [manualRailOpen])

  function changeTheme(next: ThemeMode) {
    if (next === theme) return
    const dark = window.matchMedia(darkScheme).matches
    const apply = () => { setSystemDark(dark); setTheme(next) }
    const nextColor = next === 'system' ? (dark ? 'dark' : 'light') : next
    applyAppearance(apply, nextColor !== effectiveTheme)
  }

  useEffect(() => {
    const media = window.matchMedia(darkScheme)
    const update = (event: MediaQueryListEvent) => {
      applyAppearance(() => setSystemDark(event.matches), theme === 'system')
    }
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [theme])

  useLayoutEffect(() => {
    document.documentElement.setAttribute('data-theme', effectiveTheme)
    localStorage.setItem('prism.theme', theme)
    const meta = document.querySelector('meta[name="theme-color"]')
    if (meta) meta.setAttribute('content', effectiveTheme === 'dark' ? '#0B0F16' : '#F2F1ED')
  }, [effectiveTheme, theme])

  useLayoutEffect(() => {
    if (!desktop) return
    const media = window.matchMedia(forcedColors)
    const update = () => setSystemContrast(media.matches)
    update()
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [desktop])

  useEffect(() => {
    if (!desktop) return
    document.documentElement.dataset.tauri = 'true'
    if (navigator.platform.startsWith('Mac')) document.documentElement.dataset.platform = 'macos'
    void desktop.core.invoke<string>('desktop_status').then(setDesktopStatus, () => setCaptionError(true))
  }, [desktop])

  useEffect(() => {
    const high = contrast === 'high' || systemContrast
    document.documentElement.setAttribute('data-contrast', high ? 'high' : 'normal')
    localStorage.setItem('prism.contrast', contrast)
    if (desktop) void desktop.core.invoke('desktop_contrast', { high }).catch(() => {})
  }, [contrast, desktop, systemContrast])

  async function runCaption(action: 'minimize' | 'toggleMaximize' | 'hide') {
    if (!desktop) return
    try {
      await desktop.window.getCurrentWindow()[action]()
      setCaptionError(false)
    } catch {
      setCaptionError(true)
    }
  }

  /* Pointer radial specular highlight across glass surfaces */
  useEffect(() => {
    let raf = 0
    const onPointerMove = (event: PointerEvent) => {
      cancelAnimationFrame(raf)
      const target = event.target instanceof Element ? event.target.closest<HTMLElement>('.glass-specular') : null
      if (!target) return
      raf = requestAnimationFrame(() => {
        const rect = target.getBoundingClientRect()
        target.style.setProperty('--mx', `${event.clientX - rect.left}px`)
        target.style.setProperty('--my', `${event.clientY - rect.top}px`)
      })
    }
    document.addEventListener('pointermove', onPointerMove)
    return () => { cancelAnimationFrame(raf); document.removeEventListener('pointermove', onPointerMove) }
  }, [])

  /* Dismiss Appearance popover on outside click / Esc */
  useEffect(() => {
    if (!appearanceOpen) return
    const onDown = (event: MouseEvent) => {
      if (appearanceRef.current && !appearanceRef.current.contains(event.target as Node)) {
        setAppearanceOpen(false)
      }
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setAppearanceOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [appearanceOpen])

  useEffect(() => {
    const controller = new AbortController()
    let timer: number
    async function poll() {
      try {
        const result = await api<{ ok: boolean }>('/healthz', {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]),
        })
        if (!controller.signal.aborted) setGateway(result.ok)
      } catch {
        if (!controller.signal.aborted) setGateway(false)
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(poll, 15000)
      }
    }
    void poll()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [])

  function toggleRail() {
    const next = !railOpen
    setRailOpen(next)
    if (window.innerWidth > 1080) {
      setManualRailOpen(next)
      localStorage.setItem('prism-console.collapsed', String(!next))
    }
  }

  useEffect(() => {
    const keydown = (event: KeyboardEvent) => {
      if (!event.ctrlKey || event.altKey || event.metaKey || event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.repeat) return
      const key = event.key.toLowerCase()
      const dialog = document.querySelector('[data-state="open"][role="dialog"], [data-state="open"][role="alertdialog"]')
      if (!event.shiftKey && /^[1-4]$/.test(key) && !dialog) {
        event.preventDefault()
        navigate(navOptions[Number(key) - 1].value)
        return
      }
      if (route !== chatPath) return
      if (!event.shiftKey && key === 'b' && !dialog) {
        event.preventDefault()
        toggleRail()
        return
      }
      const action = event.shiftKey ? key === 'o' ? 'workspace' : undefined : { n: 'new', k: 'models', '.': 'stop' }[key]
      if (action && (!dialog || action === 'stop')) {
        event.preventDefault()
        window.dispatchEvent(new CustomEvent('prism:shortcut', { detail: action }))
      }
    }
    window.addEventListener('keydown', keydown)
    return () => window.removeEventListener('keydown', keydown)
  }, [navigate, route, railOpen])

  const port = location.port || (location.protocol === 'https:' ? '443' : '80')
  const gpuTone = colab.error ? 'bad' : phaseTone(colab.health)
  const gpuLabel = colab.error || phaseLabel(colab.health)

  return <>
    <div className="prism-backdrop" aria-hidden="true">
      <div className="prism-beam" />
      <div className="prism-glow" />
    </div>

    <div className="app-shell">
      <header className="top-bar" data-tauri-drag-region>
        <div className="top-bar-left" data-tauri-drag-region>
          <a
            href="/dashboard"
            className="brand-mark"
            onClick={e => { e.preventDefault(); navigate('/dashboard') }}
            title={'网关端口 ' + port + (gateway === true ? '（在线）' : gateway === false ? '（离线）' : '')}
          >
            <span className="prism-mark" aria-hidden="true" />
            <span>Prism</span>
            <span className={'live-dot ' + (gateway === true ? 'good' : gateway === false ? 'bad' : '')} />
          </a>
          <button type="button" className={'icon-button rail-toggle' + (route === chatPath ? '' : ' is-spacer')}
            onClick={toggleRail} title="切换会话栏 (Ctrl+B)" tabIndex={route === chatPath ? 0 : -1}
            aria-hidden={route !== chatPath} aria-label={railOpen ? '折叠会话侧栏' : '展开会话侧栏'} aria-expanded={railOpen}>
            {railOpen ? <PanelLeftClose size={16} /> : <PanelLeftOpen size={16} />}
          </button>
        </div>

        <div className="top-bar-center" data-tauri-drag-region>
          <nav className="glass-island glass-specular top-nav-capsule" aria-label="主导航">
            <SegmentedTabs
              ariaLabel="控制台模块"
              options={navOptions}
              value={route}
              onChange={navigate}
            />
          </nav>
        </div>

        <div className="top-bar-right" ref={appearanceRef} data-tauri-drag-region>
          <button
            type="button"
            className="gpu-quick-pill"
            onClick={() => navigate('/studio')}
            title={gpuLabel}
          >
            <span className={'live-dot ' + gpuTone} />
            <span>{colab.health?.phase === 'ready' && !colab.error && colab.health.status === 'ok' ? gpuLabel : (colab.health?.gpu || 'Colab') + ' · ' + gpuLabel}</span>
          </button>

          <button
            type="button"
            className={'btn-ghost-glass' + (appearanceOpen ? ' is-active' : '')}
            aria-expanded={appearanceOpen}
            aria-label="外观与对比度设置"
            onClick={() => setAppearanceOpen(open => !open)}
          >
            <Sun size={15} />
            <span>外观</span>
          </button>

          {appearanceOpen && (
            <div className="appearance-popover" role="dialog" aria-label="外观设置">
              <div className="popover-row">
                <span>光线主题</span>
                <SegmentedTabs
                  compact
                  ariaLabel="光线主题"
                  options={[{ value: 'system', label: '跟随系统' }, { value: 'light', label: '雾白' }, { value: 'dark', label: '黑曜' }]}
                  value={theme}
                  onChange={changeTheme}
                />
              </div>
              <div className="popover-row">
                <span>强对比度（AAA 锐利）</span>
                <Switch.Root
                  type="button"
                  className="switch"
                  checked={contrast === 'high' || systemContrast}
                  disabled={systemContrast}
                  aria-label="切换强对比度模式"
                  onCheckedChange={checked => setContrast(checked ? 'high' : 'normal')}
                >
                  <Switch.Thumb />
                </Switch.Root>
              </div>
              {desktop && desktopStatus && <div className="popover-row desktop-about">
                <span>关于 / 桌面实例</span>
                <span className="desktop-about-value tabular" title={desktopStatus}>{desktopStatus}</span>
              </div>}
              {desktop && <section className="desktop-updates" aria-label="桌面更新">
                <div className="popover-row">
                  <span>自动检查更新</span>
                  <Switch.Root className="switch" aria-label="自动检查更新" checked={update?.automatic ?? false}
                    disabled={!update || checking} onCheckedChange={enabled => void changeUpdate('desktop_set_auto_update', enabled)}>
                    <Switch.Thumb />
                  </Switch.Root>
                </div>
                <button type="button" className="btn-soft-glass btn-sm" disabled={checking}
                  onClick={() => void changeUpdate('desktop_check_update')}>{checking ? '处理中…' : '检查更新'}</button>
                {update?.last_attempt && <small>上次尝试 · {new Date(update.last_attempt * 1000).toLocaleString()}</small>}
                {update?.available && <div role="status">
                  <strong>可更新至 v{update.available}</strong>
                  <p>安装前请核对 SHA256SUMS.txt。</p>
                  <button type="button" className="btn-soft-glass btn-sm" onClick={() => {
                    void desktop.core.invoke('desktop_open_release').catch(() => setUpdateError('无法打开下载页'))
                  }}>打开下载页</button>
                </div>}
                {updateError && <small role="status">{updateError}</small>}
              </section>}

            </div>
          )}
        </div>
        {desktop && <div className="desktop-caption" aria-label="窗口控制">
          {captionError && <span className="desktop-caption-error" role="status">窗口操作失败</span>}
          <button type="button" aria-label="最小化" title="最小化" onClick={() => void runCaption('minimize')}><Minus size={15} /></button>
          <button type="button" aria-label="最大化或还原" title="最大化或还原" onClick={() => void runCaption('toggleMaximize')}><Square size={13} /></button>
          <button type="button" className="desktop-caption-close" aria-label="收起到托盘" title="收起到托盘" onClick={() => void runCaption('hide')}><X size={16} /></button>
        </div>}
      </header>

      <main className="page-viewport">
        <Suspense fallback={<div className="scroll-module"><div className="panel empty">正在加载控制台…</div></div>}>
          {route === '/studio' ? <Studio colab={colab} onNavigate={navigate} /> :
            route === chatPath ? <Chat railOpen={railOpen} onToggleRail={toggleRail} onNavigate={navigate} /> :
              route === '/model-settings' ? <Settings search={currentUrl.search} onNavigate={navigate} /> : <Dashboard onNavigate={navigate} />}
        </Suspense>
      </main>
    </div>
  </>
}
