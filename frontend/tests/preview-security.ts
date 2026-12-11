import { createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from '../src/app'
import { conversationMarkdown } from '../src/chat'
import { buildPreviewDocument, MarkdownMessage } from '../src/markdown-view'
import { enqueueRender } from '../src/mermaid-sandbox'
import { safeMermaidSvg } from '../src/preview-security'
import '../src/styles.css'

const resource = location.origin + '/preview-regression-resource'
const summary = document.getElementById('result')!

function check(condition: unknown, label: string) {
  if (!condition) throw new Error(label)
}

async function loadStaticPreview(lang: string, markup: string) {
  const preview = document.createElement('iframe')
  preview.sandbox.add('allow-scripts')
  preview.srcdoc = buildPreviewDocument(lang, markup)
  const height = new Promise<number>(resolve => {
    function receive(event: MessageEvent) {
      if (event.source !== preview.contentWindow || event.origin !== 'null') return
      const pixels = event.data?.__prism_h
      if (typeof pixels !== 'number' || !Number.isFinite(pixels) || pixels <= 0) return
      window.removeEventListener('message', receive)
      resolve(pixels)
    }
    window.addEventListener('message', receive)
  })
  document.body.appendChild(preview)
  check(await height > 0, 'Trusted height reporter did not run')
  return preview
}

async function waitFor<T>(read: () => T | null | undefined | false, label: string): Promise<T> {
  for (let attempt = 0; attempt < 200; attempt++) {
    const value = read()
    if (value) return value
    await new Promise(resolve => setTimeout(resolve, 25))
  }
  throw new Error(label)
}

function checkSessionRail(rail: HTMLElement, rows: HTMLElement[]) {
  const list = rail.querySelector<HTMLElement>('.session-list')!
  check(list.scrollWidth <= list.clientWidth,
    'Session list overflowed: ' + list.scrollWidth + ' > ' + list.clientWidth)
  for (const row of rows) {
    row.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    const context = row.closest('.rail-project-sessions') ? 'workspace' : 'regular'
    for (const selector of ['.session-item-title', '.session-item-meta']) {
      const label = row.querySelector<HTMLElement>(selector)!
      check(label.scrollWidth > label.clientWidth && getComputedStyle(label).textOverflow === 'ellipsis',
        context + ' long session label did not truncate: ' + selector)
    }
    const railBounds = rail.getBoundingClientRect()
    const listBounds = list.getBoundingClientRect()
    const left = Math.max(0, railBounds.left, listBounds.left + list.clientLeft)
    const right = Math.min(innerWidth, railBounds.right, listBounds.left + list.clientLeft + list.clientWidth)
    const top = Math.max(0, railBounds.top, listBounds.top + list.clientTop)
    const bottom = Math.min(innerHeight, railBounds.bottom, listBounds.top + list.clientTop + list.clientHeight)
    const actions = row.querySelectorAll<HTMLButtonElement>('.session-row-actions button')
    check(actions.length === 3, context + ' session row lost an action')
    for (const action of actions) {
      const box = action.getBoundingClientRect()
      check(box.width > 0 && box.height > 0 && box.left >= left && box.right <= right + 0.5 &&
        box.top >= top && box.bottom <= bottom + 0.5, context + ' action was clipped: ' + action.title)
      const hit = document.elementFromPoint((box.left + box.right) / 2, (box.top + box.bottom) / 2)
      check(hit && action.contains(hit) && !action.disabled && Number(getComputedStyle(action).opacity) > 0,
        context + ' action was not visible and clickable: ' + action.title)
    }
  }
}

async function inThreeThemes(assertLayout: (theme: string) => void) {
  const root = document.documentElement
  const previous = [root.dataset.theme, root.dataset.contrast]
  try {
    for (const [theme, contrast] of [['light', 'normal'], ['dark', 'normal'], ['dark', 'high']]) {
      root.dataset.theme = theme
      root.dataset.contrast = contrast
      await new Promise(resolve => requestAnimationFrame(resolve))
      assertLayout(contrast === 'high' ? 'high' : theme)
    }
  } finally {
    for (const [i, name] of ['theme', 'contrast'].entries()) {
      if (previous[i] === undefined) delete root.dataset[name]
      else root.dataset[name] = previous[i]
    }
  }
}

async function testConsole() {
  const rootNode = document.createElement('div')
  document.body.append(rootNode)
  const root = createRoot(rootNode)
  const commands: string[] = []
  let autoUpdates = true
  const bridge = { core: { invoke: async (command: string, args?: { enabled: boolean }) => {
    commands.push(command)
    if (command === 'desktop_status') return 'Prism 1.2.0'
    if (command === 'desktop_set_auto_update') autoUpdates = !!args?.enabled
    return { automatic: autoUpdates, available: '1.3.0', last_attempt: 100000 }
  } } }
  Object.defineProperty(window, '__TAURI__', { configurable: true, value: bridge })
  const originalFetch = window.fetch
  const originalMatch = window.matchMedia
  const media = new EventTarget() as MediaQueryList
  let dark = true
  Object.defineProperty(media, 'matches', { get: () => dark })
  window.matchMedia = query => query === '(prefers-color-scheme: dark)' ? media : originalMatch.call(window, query)
  const sourceId = '00000000-0000-4000-8000-000000000001'
  const branchId = '00000000-0000-4000-8000-000000000002'
  const originalTurn = { user: 'Fixture prompt', user_at: 50, reply: 'Original response', reply_at: 60, model: 'mock', thinking: 'Original thought' }
  const turnId = '00000000-0000-4000-8000-000000000005'
  const change = { undo_id: 'checkpoint-fixture', path: 'fixture.txt', operation: 'edit', diff: '--- before\n+++ after\n@@ -6 +6 @@\n-const original = 1\n+const changed = "<img src=' + resource + '>"', undone: false }
  const created = { undo_id: 'create-fixture', path: 'fixture-new.ts', operation: 'create', diff: 'const number = 10\nexport { number }\n', undone: false }
  const tools = Array.from({ length: 4 }, (_, index) => ({
    call_id: 'step-' + index, name: 'read', path: 'file-' + index, status: 'ok', elapsed_ms: 50, preview: 'Step output ' + index,
  }))
  const source = { session_id: sourceId, title: 'Sample session', permission: 'read_only', model: 'mock', updated_at: 100, turns: [{ ...originalTurn, turn_id: turnId, changes: [change, created], tools }], estimated_context_tokens: 7 }
  const branch = { ...source, session_id: branchId, title: 'Branch session', turns: [] as (typeof originalTurn)[] }
  let rollbackCalls = 0
  let fallbackRequests = 0
  let statsReads = 0
  let activeGatewayKey = "browser-old-fixture"
  let modelProbe = 0
  let mcpPreviews = 0
  let mcpRuns = 0
  const providerFixture = {
    name: 'fixture', models: ['fixture/text'], upstream_models: ['text'], configured: true, enabled: true, kind: 'chat',
    backup_key_count: 2, fallback_models: ['fixture/backup-first', 'fixture/backup-second'],
  }
  const statsFixture = () => {
    const today = {
      date: '2026-01-01', alive: true, requests: 5, cost: 0, tokens_in: 0, tokens_out: 0, tokens_uncached: 0,
      fail: 0, by_model: {}, mode: 'warn',
      limits: { rpm: 30, hard_multiplier: 3, daily_cost: 0, daily_uncached: 0, daily_tokens: 0, daily_requests: 0 },
      fallback: { requests: fallbackRequests, switches: fallbackRequests + Number(fallbackRequests > 0), failed_requests: 0, by_reason: {} },
    }
    return { today, total: today, daily: [today], errors: [], sessions: [], unattributed_requests: 0 }
  }
  const longSessions = [
    { ...source, session_id: '00000000-0000-4000-8000-000000000003', title: 'Regular ' + '超长标题'.repeat(22) },
    { ...source, session_id: '00000000-0000-4000-8000-000000000004', title: 'Project ' + 'LongTitle'.repeat(10), workspace: 'fixture-project' },
  ].map(item => ({ ...item, model: 'offline/' + 'LongModelName'.repeat(30) }))
  const planSession = longSessions[1].session_id
  const planFixture = {plan_id:'00000000-0000-4000-8000-000000000008',session_id:planSession,revision:2,
    state:'awaiting_approval',steps:['Inspect the fixture'],prompt:'Inspect workspace',require_plan_approval:true,
    planner_model:'fixture/plan',executor_model:'fixture/execute',reviewer_model:'fixture/review'}
  let planRuns = 0
  const automaticId = '00000000-0000-4000-8000-000000000009'
  const automatic = {...planFixture,plan_id:automaticId,revision:1,require_plan_approval:false}
  let autoPlanned = false, autoExecuted = false
  function streamPlan(plan:typeof planFixture) {
    return new Response('data: '+JSON.stringify({pi_plan:plan})+'\n\ndata: [DONE]\n\n',{headers:{'Content-Type':'text/event-stream'}})
  }
  const reviewed = {...planFixture,state:'completed',turn_id:turnId,review:{verdict:'warn',suggestions:['Check the boundary']}}
  let branchCount = 0
  let generated: { session_id?: string; prompt?: string } = {}
  const fixtureResponse = (value: unknown) => Response.json(value)
  window.fetch = async (input, init) => {
    const path = typeof input === 'string' ? input : input instanceof URL ? input.pathname : new URL(input.url).pathname
    if (path === '/healthz') return fixtureResponse({ ok: true })
    if (path === '/local/colab-health') return fixtureResponse({ status: 'ok', phase: 'ready', colab_control_available: true })
    if (path === '/local/colab-usage') return fixtureResponse({ active_assignments: 1, balance: 20 })
    if (path === '/local/colab-watchdog') return fixtureResponse({ alive: true, gpu_name: 'Fixture GPU', vram_budget: { total_mib: 16000, usable_mib: 15520, reserved_mib: 480, used_mib: 8000, headroom_mib: 7520 } })
    if (path === '/local/colab-logs') return fixtureResponse({ logs: Array.from({ length: 30 }, (_, i) => 'Fixture log ' + (i + 1)).join('\n') })
    if (path === '/local/studio-share') return fixtureResponse({ active: false })
    const gatewayFixture = () => ({ default_model: 'fixture/text', proxy_key_configured: true, can_clear_proxy_key: true })
    if (path === '/local/gateway-settings') return fixtureResponse(gatewayFixture())
    if (path === '/local/gateway-settings/proxy-key') {
      check(new Headers(init?.headers).get('Authorization') === 'Bearer browser-old-fixture', 'Key rotation must use the current credential')
      check(init?.method === 'PUT', 'Key rotation uses the wrong method')
      activeGatewayKey = JSON.parse(String(init?.body)).api_key
      return fixtureResponse(gatewayFixture())
    }
    if (path === '/v1/models') {
      check(new Headers(init?.headers).get('Authorization') === 'Bearer ' + activeGatewayKey, 'Probe did not use the rotated credential')
      modelProbe++
      return fixtureResponse({ data: [{ id: 'fixture/text' }] })
    }
    if (path === '/local/provider-settings/fixture/fetch-models') {
      check(init?.method === 'POST' && new Headers(init?.headers).get('Authorization') === 'Bearer ' + activeGatewayKey, 'Model discovery is not authenticated')
      return fixtureResponse({ models: ['text', 'from-discovery'] })
    }
    if (path === '/local/provider-settings') return fixtureResponse({ providers: [providerFixture], native_models: ['mock'] })
    if (path.startsWith('/stats?')) {
      statsReads++
      return fixtureResponse(statsFixture())
    }
    if (path === '/local/mcp-servers') return fixtureResponse({ source: 'data', read_only: false, servers: [{ name: 'fixture', risk: 'write', enabled: false }] })
    if (path === '/local/mcp-servers/fixture/probe-preview') {
      mcpPreviews++
      return fixtureResponse({ command: 'C:/fixture/tool.exe', args: ['--list'], cwd: 'C:/fixture/workspace', risk: 'write', revision: 'fixture-revision' })
    }
    if (path === '/local/mcp-servers/fixture/probe') {
      const payload = JSON.parse(String(init?.body))
      check(payload.revision === 'fixture-revision', 'Probe failed to use the preview revision')
      mcpRuns++
      return fixtureResponse({ tools: ['sample_tool'] })
    }
    if (path.startsWith('/v1/agent/sessions/search?q=')) {
      const query = new URL(path, location.origin).searchParams.get('q')
      if (query === 'sample') return fixtureResponse({ sessions: [{ ...source, snippet: 'Sample session', match_source: 'title' }], truncated: false })
      if (query === 'unique-body') return fixtureResponse({ sessions: [{ ...longSessions[1], snippet: 'unique-body-' + 'long'.repeat(44), match_source: 'message' }], truncated: true })
      return fixtureResponse({ sessions: [], truncated: false })
    }
    if (path === '/local/pi-workspace') return fixtureResponse({ name: null, path: null })
    if (path === '/v1/agent/sessions/'+planSession) return fixtureResponse({...longSessions[1],model:'fixture/text',plans:[planRuns?reviewed:planFixture,...(autoExecuted?[{...automatic,state:'completed'}]:[])]})
    if (path === '/v1/agent/plans') {
      const body = JSON.parse(String(init?.body))
      check(!autoPlanned && body.session_id===planSession && body.require_plan_approval===false && body.planner_model==='fixture/text','Auto creation lost the chosen session or roles')
      autoPlanned = true
      return streamPlan(automatic)
    }
    if (path === '/v1/agent/plans/'+automaticId+'/execute') {
      const body = JSON.parse(String(init?.body))
      check(autoPlanned && !autoExecuted && body.revision===1,'Auto execution did not use the ready revision')
      autoExecuted=true
      return streamPlan({...automatic,state:'completed'})
    }
    if (path === '/v1/agent/plans/'+planFixture.plan_id+'/execute') {
      const body = JSON.parse(String(init?.body))
      check(body.session_id===planSession && body.revision===2 && ++planRuns===1,'Approved an incorrect or repeated plan revision')
      return new Response('data: '+JSON.stringify({pi_plan:reviewed})+'\n\ndata: [DONE]\n\n',{headers:{'content-type':'text/event-stream'}})
    }
    if (path === '/v1/agent/sessions/archived') return fixtureResponse({ sessions: [] })
    if (path === '/v1/agent/sessions') return fixtureResponse({ sessions: [...(branchCount ? [branch, source] : [source]), ...longSessions] })
    if (path === '/v1/agent/sessions/' + sourceId + '/turns/' + turnId + '/rollback') {
      const body = JSON.parse(String(init?.body))
      check(init?.method === 'POST' && body.path === change.path, 'Checkpoint is not bound to the selected file and turn')
      if (++rollbackCalls === 1) return Response.json({
        error: { code: 409, type: 'rollback_conflict', message: '检测到冲突：fixture.txt', conflicts: [change.path] },
      }, { status: 409 })
      change.undone = true
      return fixtureResponse({ status: 'rolled_back', paths: [change.path], undo_ids: [change.undo_id] })
    }
    if (path.endsWith('/' + sourceId + '/fork')) {
      const body = JSON.parse(String(init?.body))
      check(init?.method === 'POST' && body.turn_index === 0 && body.user_at === 50, 'Fork is not bound to the selected source turn')
      branchCount++
      branch.turns = []
      return fixtureResponse(branch)
    }
    if (path === '/v1/agent/sessions/' + sourceId) {
      if (init?.method === 'PATCH') Object.assign(source, JSON.parse(String(init.body)))
      return fixtureResponse(source)
    }
    if (path === '/v1/agent/sessions/' + branchId) return fixtureResponse(branch)
    if (path === '/v1/agent/chat') {
      generated = JSON.parse(String(init?.body))
      check(generated.session_id === branchId, 'Replay reached the original session')
      branch.turns = [{ ...originalTurn, user: generated.prompt ?? '', reply: 'Branch response' }]
      const delta = { choices: [{ delta: { content: 'Branch response' } }] }
      return new Response('data: ' + JSON.stringify(delta) + '\n\ndata: [DONE]\n\n', {
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }
    return originalFetch(input, init)
  }
  history.replaceState(null, '', '/model-settings?tab=chat')
  sessionStorage.setItem('prism.pi-session', sourceId)
  sessionStorage.setItem('prism.gateway-key', activeGatewayKey)
  const click = async (read: () => HTMLElement | null | undefined, label: string) =>
    (await waitFor(read, label)).click()
  const button = (text: string) => Array.from(document.querySelectorAll('button'))
    .find(item => item.textContent?.trim() === text && !item.disabled)
  const fill = (field: HTMLInputElement | HTMLTextAreaElement, text: string) => {
    const prototype = field instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype
    Object.getOwnPropertyDescriptor(prototype, 'value')?.set?.call(field, text)
    field.dispatchEvent(new Event('input', { bubbles: true }))
  }
  try {
    root.render(createElement(App))
    await waitFor(() => location.pathname === '/chat', 'Legacy chat URL did not canonicalize')
    await waitFor(() => rootNode.textContent?.includes('Original response'), 'Stored session did not load')
    await click(() => button('参数'), 'Parameter trigger missing')
    const panel = await waitFor(() => rootNode.querySelector<HTMLElement>('.composer-param-panel'), 'Parameter panel missing')
    await inThreeThemes(() => {
      const box = panel.getBoundingClientRect()
      const modes = rootNode.querySelector('.composer-modes')!.getBoundingClientRect()
      const top = Math.max(box.top, modes.top), bottom = Math.min(box.bottom, modes.bottom)
      check(bottom > top, 'Expected parameter panel to overlap mode selector')
      const x = box.left + box.width / 2
      check(panel.contains(document.elementFromPoint(x, (top + bottom) / 2)), 'Composer modes obscured the parameter panel')
    })
    await click(() => button('参数'), 'Parameter trigger missing')
    const timeline = await waitFor(() => rootNode.querySelector<HTMLButtonElement>('.tool-summary'), 'Tool chain summary missing')
    check(timeline.getAttribute('aria-expanded') === 'false' && !rootNode.textContent?.includes('Step output 0'), 'Long tool chain did not start collapsed')
    timeline.click()
    await waitFor(() => rootNode.querySelector('.tool-elapsed')?.textContent === '50 ms', 'Step duration did not render')
    check(!rootNode.textContent?.includes('Step output 0'), 'Opening the timeline exposed verbose output')
    await click(() => button('查看输出'), 'Tool output drawer trigger missing')
    const output = await waitFor(() => document.querySelector<HTMLElement>('[role=dialog].is-diff'), 'Tool output drawer missing')
    check(output.textContent?.includes('Step output 0') && output.getBoundingClientRect().width <= 520, 'Short tool output did not use a compact drawer')
    await click(() => output.querySelector('[aria-label="关闭"]'), 'Tool output close missing')
    timeline.click()
    const changeOverview = await waitFor(() => rootNode.querySelector('.turn-changes'), 'Turn change overview missing')
    check(changeOverview.querySelectorAll('li').length === 2, 'Turn overview did not group both changed files')
    const createdRow = Array.from(changeOverview.querySelectorAll('li')).find(row => row.textContent?.includes(created.path))
    check(createdRow?.querySelector('[aria-label="新增 2 行"]'), 'New file line count is incorrect')
    await click(() => button('本轮改动（2 个文件）'), 'Checkpoint entry missing')
    await click(() => document.querySelector('.checkpoint-file summary'), 'Checkpoint file not expandable')
    await waitFor(() => document.querySelector('.checkpoint-file .diff-token')?.textContent === 'const', 'Per-file diff syntax highlighting missing')
    check(document.querySelector('.checkpoint-file [aria-label="原行 6"]'), 'Old line number missing')
    check(document.querySelector('.checkpoint-file [aria-label="新行 6"]'), 'New line number missing')
    check(!document.querySelector('.checkpoint-file img'), 'Diff text became a live HTML element')
    const split = button('分栏')
    if (split && split.getBoundingClientRect().width > 0) {
      split.click()
      await waitFor(() => document.querySelector('.checkpoint-file .diff-split .diff-pair'), 'Split view did not open')
      check(getComputedStyle(document.querySelector('.diff-split')!).display !== 'none', 'Split view hidden on a wide drawer')
    } else {
      check(document.querySelector('.checkpoint-file .diff-unified'), 'Narrow drawer lost the unified diff')
    }
    await click(() => button('撤销此文件'), 'Single-file rollback action missing')
    const confirm = await waitFor(() => button('确认回滚'), 'Rollback confirmation missing')
    await waitFor(() => {
      const sheet = document.querySelector<HTMLElement>('[role="dialog"].is-checkpoint')
      return sheet && Math.abs(sheet.getBoundingClientRect().right - (innerWidth - 14)) < 1 && getComputedStyle(sheet).transform === 'none'
    }, 'Checkpoint drawer slide-in did not finish')
    await inThreeThemes(() => {
      const box = confirm.getBoundingClientRect()
      check(confirm.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)), 'Rollback confirmation unreachable')
      const token = document.querySelector('.checkpoint-file .diff-token[data-tok=kw]')!
      check(!getComputedStyle(token).textDecorationLine.includes('underline'), 'Diff keyword looks like a link')
      const hunk = document.querySelector('.checkpoint-file .diff-split > .diff-hunk')
      if (hunk?.getBoundingClientRect().width) check(hunk.getBoundingClientRect().width >= hunk.parentElement!.clientWidth - 1, 'Hunk heading confined to one column')
    })
    confirm.click()
    await waitFor(() => document.querySelector('[role="dialog"]')?.textContent?.includes('检测到冲突：fixture.txt'), 'Rollback conflict did not retain the file name')
    await click(() => button('确认回滚'), 'Rollback could not be retried')
    await waitFor(() => document.querySelector('.checkpoint-file summary')?.textContent?.includes('已回滚'), 'Rollback did not update the file state')
    check(rollbackCalls === 2, 'Unexpected rollback submission count')
    await click(() => document.querySelector('[role="dialog"] [aria-label="关闭"]'), 'Checkpoint drawer close missing')
    await click(() => rootNode.querySelector('[aria-label="外观与对比度设置"]'), 'Appearance menu missing')
    await click(() => button('跟随系统'), 'System option missing')
    await waitFor(() => document.documentElement.dataset.theme === 'dark', 'System dark did not apply')
    check(localStorage.getItem('prism.theme') === 'system', 'System choice was not persisted')
    dark = false
    media.dispatchEvent(Object.assign(new Event('change'), { matches: false }))
    await waitFor(() => document.documentElement.dataset.theme === 'light', 'System scheme changes were not followed')
    await click(() => rootNode.querySelector('[aria-label="外观与对比度设置"]'), 'Appearance menu missing')
    if (!rootNode.querySelector('.session-rail:not(.is-collapsed)')) {
      await click(() => rootNode.querySelector('[aria-label="展开会话侧栏"]'), 'Session rail trigger missing')
    }
    const rail = await waitFor(() => {
      const candidate = rootNode.querySelector<HTMLElement>('.session-rail:not(.is-collapsed)')
      return candidate && Math.abs(candidate.getBoundingClientRect().width - 256) < 0.25 ? candidate : null
    }, 'Session rail did not open to 256px')
    await waitFor(() => !document.documentElement.matches(':active-view-transition'), 'Theme transition did not finish')
    const regular = await waitFor(() => rail.querySelector<HTMLElement>('.session-date-group .session-row:has([aria-label^="重命名 Regular "])'), 'Long regular session missing')
    const workspace = await waitFor(() => rail.querySelector<HTMLElement>('.rail-project-sessions .session-row:has([aria-label^="重命名 Project "])'), 'Long workspace session missing')
    checkSessionRail(rail, [regular, workspace])
    await click(() => rootNode.querySelector('[aria-label="置顶"]'), 'Pin action missing')
    await waitFor(() => rootNode.querySelector('[aria-label="置顶会话"]'), 'Pinned session did not move to the pinned section')
    const search = rootNode.querySelector<HTMLInputElement>('input[aria-label="搜索会话"]')!
    fill(search, 'missing search fixture')
    await waitFor(() => rootNode.textContent?.includes('没有匹配的会话'), 'Session search did not filter')
    fill(search, 'unique-body')
    await waitFor(() => rail.querySelector('.session-snippet')?.textContent?.startsWith('unique-body'), 'Body match did not appear in the rail')
    for (const [theme, contrast] of [['light', 'normal'], ['dark', 'normal'], ['dark', 'high']]) {
      document.documentElement.dataset.theme = theme
      document.documentElement.dataset.contrast = contrast
      const result = rail.querySelector<HTMLElement>('.rail-project-sessions .session-row')!
      checkSessionRail(rail, [result])
      const snippet = result.querySelector<HTMLElement>('.session-snippet')!
      check(snippet.clientWidth >= result.clientWidth - 25, 'Search snippet lost space to actions')
      check(result.querySelector<HTMLElement>('.session-item-title')!.clientWidth >= result.clientWidth - 25, 'Title lost space to actions')
      check(snippet.scrollWidth > snippet.clientWidth && getComputedStyle(snippet).textOverflow === 'ellipsis', 'Long search snippet did not truncate')
    }
    document.documentElement.dataset.theme = 'light'
    document.documentElement.dataset.contrast = 'normal'
    fill(search, 'sample')
    await click(() => rootNode.querySelector('[aria-label="重命名 Sample session"]'), 'Rename action missing')
    const title = await waitFor(() => document.querySelector<HTMLInputElement>('input[aria-label="会话标题"]'), 'Rename dialog missing')
    fill(title, 'Renamed fixture')
    await click(() => button('保存'), 'Rename save missing')
    await waitFor(() => source.title === 'Renamed fixture', 'Rename did not send the patch')
    fill(search, '')
    await click(() => rootNode.querySelector('[aria-label="重新生成"]'), 'Regenerate action missing')
    await click(() => button('创建分支并发送'), 'Branch confirmation missing')
    await waitFor(() => rootNode.textContent?.includes('Branch response'), 'Regenerated answer did not appear')
    check(branchCount === 1 && generated.prompt === originalTurn.user, 'Regenerate failed to replay the original prompt')
    check(source.turns[0].reply === 'Original response', 'Original session was mutated')
    if (!rootNode.querySelector('.session-rail:not(.is-collapsed)')) {
      await click(() => rootNode.querySelector('[aria-label="展开会话侧栏"]'), 'Session rail trigger missing after branching')
    }
    await click(() => Array.from(rootNode.querySelectorAll<HTMLButtonElement>('.session-item'))
      .find(item => !item.disabled && item.textContent?.includes('Renamed fixture')), 'Original session cannot be reopened')
    await waitFor(() => rootNode.textContent?.includes('Original response'), 'Original answer was not still available')
    await click(() => rootNode.querySelector('[aria-label="编辑重发"]'), 'Edit and resend action missing')
    const draft = await waitFor(() => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="编辑后的消息"]'), 'Edit and resend dialog missing')
    fill(draft, 'Edited fixture prompt')
    await click(() => button('创建分支并发送'), 'Edited branch confirmation missing')
    await waitFor(() => generated.prompt === 'Edited fixture prompt', 'Edited prompt did not reach the new branch')
    check(branchCount === 2 && source.turns[0].user === 'Fixture prompt', 'Edit and resend modified the source')
    await click(() => button('导出 Markdown'), 'Markdown export action missing')
    await waitFor(() => document.querySelector('[role="dialog"] input[type="checkbox"]'), 'Export options missing')
    await click(() => document.querySelector('[role="dialog"] [aria-label="关闭"]'), 'Export dialog close missing')
    await click(() => rootNode.querySelector('a[href="/dashboard"]'), 'Dashboard navigation missing')
    await waitFor(() => statsReads && rootNode.querySelector('.kpi-grid'), 'Dashboard data did not load')
    check(!rootNode.querySelector('.fallback-summary'), 'Zero fallbacks created a dashboard notice')
    fallbackRequests = 1
    await click(() => rootNode.querySelector('button[title="刷新当前统计"]'), 'Statistics refresh missing')
    await waitFor(() => rootNode.querySelector('.fallback-summary')?.textContent?.includes('今日自动切换 2 次'), 'Fallback notice missing')
    await click(() => button('模型与服务'), 'Settings navigation missing')
    await click(() => button('管理模型'), 'Provider model management missing')
    const config = await waitFor(() => document.querySelector('.fallback-config'), 'Read-only fallback settings missing')
    check(config.textContent?.includes('已配置备用 Key · 2 个'), 'Backup key count missing')
    check(Array.from(config.querySelectorAll('li'), item => item.textContent).join(',') ===
      'fixture/backup-first,fixture/backup-second', 'Fallback model order changed')
    check(!config.querySelector('input,textarea'), 'Fallback settings must be read only')
    await click(() => button('取消'), 'Model sheet did not offer a close action')
    await click(() => rootNode.querySelector('.gateway-key-settings summary'), 'Gateway settings panel missing')
    const secret = await waitFor(() => rootNode.querySelector<HTMLInputElement>('.gateway-key-settings input[autocomplete="new-password"]'), 'Server key form missing')
    fill(secret, 'browser-new-fixture')
    await click(() => button('保存服务端 Key'), 'Server key could not be rotated')
    await waitFor(() => sessionStorage.getItem('prism.gateway-key') === 'browser-new-fixture', 'Tab did not switch credentials after successful rotation')
    await click(() => Array.from(rootNode.querySelectorAll<HTMLElement>('summary')).find(node => node.textContent?.startsWith('客户端接入')), 'Client connection panel missing')
    const cards = Array.from(rootNode.querySelectorAll('.m9-client'))
    check(cards.length === 6 && cards.some(card => card.textContent?.includes('CodeBuddy / WorkBuddy')), 'Client templates are incomplete')
    await inThreeThemes(() => {
      const grid = rootNode.querySelector('.m9-client-grid')!
      check(getComputedStyle(grid).gridTemplateColumns.split(' ').length >= 2, 'Client grid did not use two columns')
      check(rootNode.querySelector('[aria-label="默认聊天模型"][aria-haspopup=listbox]'), 'Missing default model picker')
    })
    check(cards.every(card => !card.textContent?.includes(activeGatewayKey)), 'A client template exposed the gateway key')
    await click(() => button('本机端点自检'), 'Local probe missing')
    await waitFor(() => modelProbe === 1 && rootNode.textContent?.includes('鉴权与模型列表读取通过'), 'Local endpoint probe did not complete')
    await click(() => button('管理模型'), 'Provider model editor did not reopen')
    await click(() => button('拉取上游模型'), 'Model discovery action missing')
    const model = await waitFor(() => Array.from(document.querySelectorAll('fieldset label'))
      .find(label => label.textContent?.includes('from-discovery'))?.querySelector('input'), 'Discovered model missing')
    model.click()
    await click(() => button('合并所选'), 'Model selection could not be merged')
    const list = document.querySelector<HTMLTextAreaElement>('[role="dialog"] textarea')
    check(list?.value === 'text\nfrom-discovery', 'Discovery did not merge without duplicates')
    await click(() => document.querySelector('[role="dialog"] [aria-label="关闭"]'), 'Model editor close missing')
    const mcpTab = await waitFor(() => button('MCP 服务'), 'MCP settings tab missing')
    mcpTab.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, button: 0 }))
    await click(() => button('探测工具'), 'MCP probe button missing')
    const probePath = await waitFor(() => document.querySelector<HTMLInputElement>('[role="dialog"] input'), 'Probe workspace field missing')
    fill(probePath, 'C:/fixture/workspace')
    await click(() => button('预览启动命令'), 'MCP launch preview action missing')
    await waitFor(() => document.querySelector('.mcp-launch')?.textContent?.includes('C:/fixture/tool.exe'), 'MCP launch preview did not show the executable')
    const launch = document.querySelector('.mcp-launch')!
    check(launch.textContent?.includes('--list') && launch.textContent?.includes('C:/fixture/workspace'), 'MCP args or working directory missing')
    check(mcpPreviews === 1 && mcpRuns === 0, 'MCP probe started before confirmation')
    await click(() => button('确认启动并探测'), 'MCP confirmation button missing')
    await waitFor(() => document.querySelector('[role="dialog"]')?.textContent?.includes('sample_tool'), 'MCP result missing')
    check(mcpRuns === 1, 'MCP probe did not run exactly once')
    await inThreeThemes(() => {
      check(document.querySelector('[role="dialog"] .notice.good'), 'Successful MCP probe lacks success state')
      check(getComputedStyle(launch).backgroundColor !== 'rgba(0, 0, 0, 0)', 'Launch preview has no surface')
    })
    await click(() => document.querySelector('[role="dialog"] [aria-label="关闭"]'), 'Probe close missing')
    localStorage.removeItem('prism.colab-tray')
    await click(() => button('Colab 算力'), 'Studio navigation missing')
    await click(() => button('展开细节'), 'Studio detail toggle missing')
    await waitFor(() => rootNode.querySelector('.log-view pre')?.textContent?.endsWith('Fixture log 30'), 'Studio fixture logs missing')
    const measurements: Record<string, number[]> = {}
    await inThreeThemes(theme => {
      const module = rootNode.querySelector('.studio-module')!
      const nodes = ['h1', '.parameter-card textarea', '.parameter-card button[type=submit]'].map(selector => module.querySelector(selector)!)
      const bounds = nodes.map(node => node.getBoundingClientRect())
      measurements[theme] = bounds.map(box => Number(box.bottom.toFixed(2)))
      if (innerWidth === 1447) check(bounds.every(box => box.height > 0 && box.top >= 0 && box.bottom <= 802), 'Studio controls below first fold ' + JSON.stringify(measurements))
    })
    document.body.dataset.studioBounds = JSON.stringify(measurements)
    sessionStorage.setItem('prism.pi-session',planSession)
    await click(()=>button('AI 对话'),'Chat navigation missing')
    const card = await waitFor(()=>rootNode.querySelector<HTMLElement>('[aria-label="计划卡"]'),'Pending plan was not restored')
    await click(()=>button('多模型编排'),'Workspace orchestration mode missing')
    await click(()=>button('角色配置'),'Role settings missing')
    check(document.querySelector('[role=dialog] [aria-label="执行模型"]'),'Executor selector missing')
    await click(()=>document.querySelector('[role=dialog] [aria-label="关闭"]'),'Role settings close missing')
    await inThreeThemes(()=>{
      check(card.textContent?.includes('修订 2') && card.textContent.includes('Inspect the fixture'),'Plan content missing')
      check(card.scrollWidth<=card.clientWidth,'Plan card overflowed')
    })
    await click(()=>button('批准执行'),'Plan approval missing')
    const review = await waitFor(()=>card.querySelector<HTMLElement>('[aria-label="复核卡"]'),'Review card missing')
    await inThreeThemes(()=>{
      check(review.textContent?.includes('warn') && review.textContent.includes('Check the boundary') && review.textContent.includes('外部文件副作用可能未纳入'),'Review scope or verdict missing')
      check(review.scrollWidth<=review.clientWidth && planRuns===1,'Review overflow or duplicated execution')
    })
    await click(()=>rootNode.querySelector<HTMLInputElement>('.orchestration-controls input:not(:disabled)'),'Auto-plan toggle unavailable')
    const composer = rootNode.querySelector<HTMLTextAreaElement>('.composer-input')!
    fill(composer,'Plan an offline task')
    await click(()=>rootNode.querySelector('button[aria-label="发送"]:not(:disabled)'),'Automatic task send unavailable')
    await waitFor(()=>autoExecuted && rootNode.querySelectorAll('[aria-label="计划卡"]').length===2,'Automatic approval did not open its second request')
    check(commands.length === 0, 'Web console invoked a native command')
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: {} })
    await click(() => rootNode.querySelector('[aria-label="外观与对比度设置"]'), 'Appearance missing')
    const toggle = await waitFor(() => rootNode.querySelector<HTMLButtonElement>('[aria-label="自动检查更新"]:not(:disabled)'), 'Native update settings unavailable')
    check(rootNode.querySelector('.desktop-updates')?.textContent?.includes('SHA256SUMS.txt'), 'Missing verification reminder')
    check(rootNode.querySelector('.desktop-updates')?.textContent?.includes('1.3.0'), 'Missing update version')
    toggle.click()
    await waitFor(() => toggle.getAttribute('aria-checked') === 'false', 'Automatic check was not disabled')
    await click(() => button('检查更新'), 'Manual check missing')
    await waitFor(() => commands.includes('desktop_check_update'), 'Manual check did not reach native bridge')
    await click(() => button('打开下载页'), 'Release page missing')
    check(!autoUpdates && commands.includes('desktop_open_release'), 'Native release action missing')
  } finally {
    Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
    Reflect.deleteProperty(window, '__TAURI__')
    root.unmount()
    rootNode.remove()
    window.fetch = originalFetch
    window.matchMedia = originalMatch
    sessionStorage.removeItem('prism.pi-session')
    sessionStorage.removeItem('prism.gateway-key')
  }
}

async function test() {
  const markdown = document.createElement('div')
  document.body.appendChild(markdown)
  const markdownRoot = createRoot(markdown)
  markdownRoot.render(createElement(MarkdownMessage, { content: '![Open sample illustration](' + resource + ')' }))
  await new Promise<void>(resolve => {
    const wait = new MutationObserver(() => {
      if (!markdown.children.length) return
      wait.disconnect()
      resolve()
    })
    wait.observe(markdown, { childList: true })
  })
  check(markdown.querySelector('a')?.href === resource, 'Markdown image must become an explicit link')
  check(!markdown.querySelector('img'), 'Markdown image is still an automatic fetch')
  const fence = String.fromCharCode(96).repeat(3)
  const literal = 'const illustrativeMarkup = "<img src=' + resource + '>";'
  markdownRoot.render(createElement(MarkdownMessage, { content: [fence + 'typescript', literal, fence].join('\n') }))
  await waitFor(() => markdown.querySelector('.hljs-keyword'), 'Offline syntax tokens did not load')
  check(markdown.querySelector('pre code')?.textContent === literal, 'Highlighted code changed the source')
  check(!markdown.querySelector('img'), 'Highlighted source became a live element')
  const wrap = markdown.querySelector<HTMLButtonElement>('[aria-label="代码自动换行"]')!
  wrap.click()
  const wrapped = await waitFor(() => markdown.querySelector('.md-pre.is-wrapped code'), 'Code wrap did not turn on')
  check(getComputedStyle(wrapped).whiteSpace === 'pre-wrap', 'Code wrap styling did not apply')
  wrap.click()
  await waitFor(() => !markdown.querySelector('.md-pre.is-wrapped'), 'Horizontal scroll did not return')
  markdownRoot.unmount()

  const note = `<!doctype html><html><head><style>.fixture{background-image:url("${resource}")}</style></head><body>
<h1 class="fixture">Static document</h1><a href="${resource}">Example link</a><img src="${resource}" alt="External illustration">
</body></html>`
  const html = await loadStaticPreview('html', note)
  const safeHtml = html.srcdoc
  check(safeHtml.includes('Static document'), 'Document text was lost')
  check(!safeHtml.includes('href=') && !safeHtml.includes('src='), 'Static preview retained an external navigation or resource attribute')
  check(safeHtml.indexOf('Content-Security-Policy') < safeHtml.indexOf('Static document'), 'Policy must precede preview content')
  check(html.contentDocument === null, 'Static preview unexpectedly shares the parent origin')

  const rawSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="200" height="80"><rect width="200" height="80" fill="#abcdef"/><text x="10" y="40">Static image</text><image href="${resource}" /></svg>`
  const svgFrame = await loadStaticPreview('svg', rawSvg)
  check(svgFrame.srcdoc.includes('Static image'), 'SVG geometry or text was lost')
  check(!svgFrame.srcdoc.includes(resource), 'Static SVG retained an external image')
  const exported = safeMermaidSvg(rawSvg)
  check(exported.includes('Static image'), 'SVG export dropped supported text')
  check(!exported.includes(resource), 'SVG export retained an external image')

  const appearance = { theme: 'default' as const, themeVariables: {} }
  const graph = await enqueueRender('flowchart TD\nA["Line one<br/>Line two"] --> B[Done]', 'preview-test-break', appearance)
  const parsed = new DOMParser().parseFromString(graph, 'image/svg+xml')
  check(parsed.documentElement.localName === 'svg', 'Flowchart did not return SVG')
  check(parsed.documentElement.textContent?.includes('Line one') && parsed.documentElement.textContent?.includes('Line two'), 'Flowchart labels were lost')
  check(parsed.getElementsByTagNameNS('http://www.w3.org/1999/xhtml', 'br').length === 1, 'Mermaid line break was lost')

  try {
    await enqueueRender(`flowchart TD\nA@{ img: "${resource}", label: "External illustration" }`, 'preview-test-image', appearance)
  } catch (error) {
    if (error instanceof Error && /超时/.test(error.message)) throw error
    // Engines can either omit unavailable network images or reject the diagram.
  }

  const diagram = [fence + 'mermaid', 'flowchart TD', 'A --> B', fence].join('\n')
  const turn = { user: 'Sample prompt', user_at: 1000, reply: diagram, reply_at: 1010, model: 'local/model', thinking: 'Optional rationale' }
  const plainExport = conversationMarkdown([turn])
  check(plainExport.includes(diagram) && plainExport.includes('local/model'), 'Export lost Mermaid source or model')
  check(plainExport.includes('1970') && !plainExport.includes('Optional rationale'), 'Export lost timestamps or included thought by default')
  check(conversationMarkdown([turn], true).includes('<details>'), 'Optional thought is not folded')
  html.remove()
  svgFrame.remove()
  await testConsole()
  summary.textContent = 'static previews, Mermaid, offline highlights, wrap, system theme, session rail, branch and export'
  document.body.dataset.status = 'passed'
}

void test().catch(error => {
  summary.textContent = String(error)
  document.body.dataset.status = 'failed'
})
