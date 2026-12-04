import * as Switch from '@radix-ui/react-switch'
import { PanelLeftClose, PanelLeftOpen, Sun } from 'lucide-react'
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { api, isWorking, phaseLabel, phaseTone, type Health } from './api'
import { SegmentedTabs } from './ui'

const Dashboard = lazy(() => import('./dashboard').then(module => ({ default: module.Dashboard })))
const Settings = lazy(() => import('./settings').then(module => ({ default: module.Settings })))
const Studio = lazy(() => import('./studio').then(module => ({ default: module.Studio })))
const Chat = lazy(() => import('./chat').then(module => ({ default: module.Chat })))

const chatPath = '/model-settings?tab=chat'

type NavPath = '/model-settings?tab=chat' | '/dashboard' | '/studio' | '/model-settings'
type ThemeMode = 'light' | 'dark'
type ContrastMode = 'normal' | 'high'

const navOptions: readonly { value: NavPath; label: string }[] = [
  { value: chatPath, label: 'AI 对话' },
  { value: '/dashboard', label: '用量看板' },
  { value: '/studio', label: 'Colab 算力' },
  { value: '/model-settings', label: '模型与服务' },
]

function resolveRoute(loc: Location): NavPath {
  const pathname = loc.pathname === '/settings' ? '/model-settings' : loc.pathname
  const tab = new URLSearchParams(loc.search).get('tab')
  if (pathname === '/model-settings' && tab === 'chat') return chatPath
  if (pathname === '/studio') return '/studio'
  if (pathname === '/model-settings') return '/model-settings'
  return '/dashboard'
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
  const [route, setRoute] = useState<NavPath>(() => resolveRoute(window.location))
  const [railOpen, setRailOpen] = useState(() => {
    if (typeof window !== 'undefined' && window.innerWidth <= 1080) return false
    return localStorage.getItem('prism-console.collapsed') !== 'true'
  })
  const [manualRailOpen, setManualRailOpen] = useState(() => localStorage.getItem('prism-console.collapsed') !== 'true')
  const [gateway, setGateway] = useState<boolean>()
  const [theme, setTheme] = useState<ThemeMode>(() =>
    document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
  )
  const [contrast, setContrast] = useState<ContrastMode>(() =>
    document.documentElement.getAttribute('data-contrast') === 'high' ? 'high' : 'normal',
  )
  const [appearanceOpen, setAppearanceOpen] = useState(false)
  const appearanceRef = useRef<HTMLDivElement>(null)
  const colab = useColabHealth()

  const navigate = useCallback((nextPath: NavPath) => {
    if (window.location.pathname + window.location.search !== nextPath) {
      window.history.pushState(null, '', nextPath)
    }
    setRoute(nextPath)
  }, [])

  useEffect(() => {
    const onPopState = () => setRoute(resolveRoute(window.location))
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  /* Auto-collapse session rail cleanly when window narrows to <= 1080px */
  useEffect(() => {
    const onResize = () => {
      if (window.innerWidth <= 1080) setRailOpen(false)
      else setRailOpen(manualRailOpen)
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [manualRailOpen])

  /* Apply theme & high-contrast to <html> cleanly */
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme)
    localStorage.setItem('prism.theme', theme)
    const meta = document.querySelector('meta[name="theme-color"]')
    if (meta) meta.setAttribute('content', theme === 'dark' ? '#0B0F16' : '#F2F1ED')
  }, [theme])

  useEffect(() => {
    document.documentElement.setAttribute('data-contrast', contrast)
    localStorage.setItem('prism.contrast', contrast)
  }, [contrast])

  /* Pointer radial specular highlight across glass surfaces */
  useEffect(() => {
    const onPointerMove = (event: PointerEvent) => {
      const elements = document.elementsFromPoint(event.clientX, event.clientY)
      for (const el of elements) {
        if (el instanceof HTMLElement && el.classList.contains('glass-specular')) {
          const rect = el.getBoundingClientRect()
          el.style.setProperty('--mx', `${event.clientX - rect.left}px`)
          el.style.setProperty('--my', `${event.clientY - rect.top}px`)
          break
        }
      }
    }
    document.addEventListener('pointermove', onPointerMove)
    return () => document.removeEventListener('pointermove', onPointerMove)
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
        <div className="top-bar-left">
          {route === chatPath && (
            <button
              type="button"
              className="btn-ghost-glass"
              onClick={toggleRail}
              aria-label={railOpen ? '折叠会话侧栏' : '展开会话侧栏'}
              aria-expanded={railOpen}
            >
              {railOpen ? <PanelLeftClose size={16} /> : <PanelLeftOpen size={16} />}
              <span>会话栏</span>
            </button>
          )}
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
        </div>

        <div className="top-bar-center">
          <nav className="glass-island glass-specular top-nav-capsule" aria-label="主导航">
            <SegmentedTabs
              ariaLabel="控制台模块"
              options={navOptions}
              value={route}
              onChange={navigate}
            />
          </nav>
        </div>

        <div className="top-bar-right" ref={appearanceRef}>
          <button
            type="button"
            className="gpu-quick-pill"
            onClick={() => navigate('/studio')}
            title={gpuLabel}
          >
            <span className={'live-dot ' + gpuTone} />
            <span className="tabular">{colab.health?.gpu || 'Colab'} · {colab.health?.phase === 'ready' ? '在线' : gpuLabel}</span>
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
                  options={[{ value: 'light', label: '雾白' }, { value: 'dark', label: '黑曜' }]}
                  value={theme}
                  onChange={setTheme}
                />
              </div>
              <div className="popover-row">
                <span>强对比度（AAA 锐利）</span>
                <Switch.Root
                  type="button"
                  className="switch"
                  checked={contrast === 'high'}
                  aria-label="切换强对比度模式"
                  onCheckedChange={checked => setContrast(checked ? 'high' : 'normal')}
                >
                  <Switch.Thumb />
                </Switch.Root>
              </div>
            </div>
          )}
        </div>
      </header>

      <main className="page-viewport">
        <Suspense fallback={<div className="scroll-module"><div className="panel empty">正在加载控制台…</div></div>}>
          {route === '/studio' ? <Studio colab={colab} /> :
            route === chatPath ? <Chat railOpen={railOpen} onToggleRail={toggleRail} /> :
              route === '/model-settings' ? <Settings /> : <Dashboard />}
        </Suspense>
      </main>
    </div>
  </>
}
