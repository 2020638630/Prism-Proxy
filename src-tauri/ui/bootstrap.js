const runtime = window.__TAURI__
const statusText = document.getElementById('status')
const notice = document.getElementById('notice')
const source = document.getElementById('source')
const root = document.getElementById('root')
const retry = document.getElementById('retry')
const pick = document.getElementById('pick')
const logs = document.getElementById('logs')

if (runtime) {
  if (navigator.platform.startsWith('Mac')) document.documentElement.dataset.platform = 'macos'
  const { invoke } = runtime.core
  const nativeWindow = runtime.window.getCurrentWindow()
  let current
  let pending = false
  let timer

  function report(error) {
    notice.textContent = error || ''
    notice.hidden = !error
  }

  function updateButtons() {
    retry.disabled = pending || !current?.can_retry
    pick.disabled = pending || !current || current.busy
    logs.disabled = pending || !current?.root
  }

  async function refresh() {
    clearTimeout(timer)
    try {
      current = await invoke('bootstrap_status')
      statusText.textContent = current.status
      source.textContent = current.source
      root.textContent = current.root || '—'
      document.getElementById('build').textContent = current.build
      document.getElementById('target').textContent = current.target
    } catch {
      current = undefined
      report('无法读取桌面引导状态。')
    }
    updateButtons()
    if (current?.busy) timer = setTimeout(refresh, 500)
  }

  async function operate(run) {
    if (pending) return
    pending = true
    report('')
    updateButtons()
    try {
      await run()
    } catch (error) {
      report(String(error))
    } finally {
      pending = false
      await refresh()
    }
  }

  document.getElementById('drag-region').addEventListener('mousedown', event => {
    if (event.button === 0) void nativeWindow.startDragging().catch(() => report('无法拖动窗口。'))
  })
  document.getElementById('minimize').addEventListener('click', () => {
    void nativeWindow.minimize().catch(() => report('无法最小化窗口。'))
  })
  document.getElementById('hide').addEventListener('click', () => {
    void nativeWindow.hide().catch(() => report('无法收起窗口。'))
  })
  retry.addEventListener('click', () => void operate(() => invoke('retry_gateway')))
  pick.addEventListener('click', () => void operate(async () => {
    if (await invoke('pick_prism_root')) {
      const result = await invoke('bootstrap_status')
      report(result.source.startsWith('环境变量')
        ? '目录已保存，当前仍以 PRISM_DESKTOP_ROOT 为准。'
        : '目录已保存，可以重新检测。')
    }
  }))
  logs.addEventListener('click', () => void operate(() => invoke('open_logs_dir')))
  window.addEventListener('pagehide', () => clearTimeout(timer), { once: true })
  void refresh()
}
