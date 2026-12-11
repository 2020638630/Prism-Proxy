import * as AlertDialog from '@radix-ui/react-alert-dialog'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Archive, ArrowUp, Check, ChevronDown, ChevronRight, Code2, Copy, Eye, Download, FileText, FolderOpen, FolderPlus, MessageSquare, Minimize2, Paperclip, Pencil, Pin, Plus, RotateCcw, Search, SlidersHorizontal, Square, Trash2, X } from 'lucide-react'
import { APIError, api, localSettings, mcpRegistryPath, message, modelColor, type McpRegistry } from './api'
import { attachmentAccept, attachmentContent, attachmentLimit, readAttachment, type ChatAttachment } from './chat-attachments'
import { MarkdownMessage, SandboxPreview } from './markdown-view'
import { MermaidDiagram } from './mermaid-view'
import { type Inventory, modelPlatforms } from './model-catalog'
import { chatHeaders, GatewayKeyLink, ModelCombobox, rememberModel, useGatewayKey } from './model-controls'
import {
  AutoEditReview, CheckpointReview, EditReview, TurnChangeSummary, WorkspaceBrowserSheet, WorkspaceControls,
  normalizeWorkspacePath, removeWorkspaceFromStorage, saveWorkspaceToStorage, savedWorkspaces,
  type AutoEdit, type CheckpointChange, type EditProposal, type EditResult, type Workspace, type WorkspacePermission,
} from './pi-workspace-controls'
import { DiffBlock, fileDiff, GlassSelect, hunkHeader, Notice, SegmentedTabs, Sheet, usePopoverDismiss } from './ui'

import { PlanCard, RoleControls, type Plan, type Roles, type Decision } from './orchestrator'

type ToolRun = { name: string; status: string; path?: string; reason?: string; preview?: string; command?: string; call_id?: string; elapsed_ms?: number }
type Turn = { user: string; user_at?: number; turn_id?: string; changes?: CheckpointChange[]; reply: string; reply_at?: number; model: string; tools?: ToolRun[]; attachments?: ChatAttachment[]; edits?: EditProposal[]; edit_results?: EditResult[]; auto_edits?: AutoEdit[]; thinking?: string }
type ChatMode = 'chat' | 'pi' | 'workspace'
type ArchivedSessionSummary = AgentSessionSummary & { archive_version: string }
type ArchivedPurgeTarget = Pick<ArchivedSessionSummary, 'session_id' | 'archive_version'>

type AgentSessionSummary = { session_id: string; title: string; model: string; workspace?: string | null; permission: WorkspacePermission; updated_at?: number; created_at?: number; archived_at?: number; pinned?: boolean }
type SessionMatch = AgentSessionSummary & { match_source: "title" | "workspace" | "message"; snippet: string }
type SessionSearch = { sessions: SessionMatch[]; truncated: boolean }
const mcpSelectionKey = 'prism.mcp-session-selection'

function readMcpSelection(): Record<string, string[]> {
  try {
    const saved: unknown = JSON.parse(sessionStorage.getItem(mcpSelectionKey) || '{}')
    if (saved && typeof saved === 'object') {
      return Object.fromEntries(Object.entries(saved).slice(-50).filter(([id, names]) =>
        /^[a-f0-9-]{36}$/i.test(id) && Array.isArray(names) && names.length <= 4 &&
        names.every(name => typeof name === 'string' && /^[A-Za-z0-9_.-]{1,64}$/.test(name))))
    }
  } catch { /* An unavailable or malformed tab cache leaves MCP at its default. */ }
  return {}
}
type AgentSession = AgentSessionSummary & { plans?: Plan[]; turns: Turn[]; estimated_context_tokens: number; last_prompt_tokens: number }
type AgentUsage = { prompt_tokens?: number; estimated_context_tokens?: number }
type AgentFrame = { stage?: 'plan' | 'execute' | 'review'; model?: string; pi_plan?: Plan; pi_tool?: string; status?: string; path?: string; reason?: string; preview?: string; output?: string; command?: string; call_id?: string; elapsed_ms?: number; pi_edit?: EditProposal; pi_edit_result?: EditResult; pi_auto_edit?: AutoEdit; pi_checkpoint?: CheckpointChange; pi_thinking?: string; pi_usage?: AgentUsage; pi_notice?: string }

const agentSessionKey = 'prism.pi-session'
const effortLabels: Record<string, string> = { low: '低', medium: '中', high: '高', max: '最高' }
const modeLabels: Record<ChatMode, string> = { chat: '临时直连', pi: '持续会话', workspace: '项目工作区' }
const modeOptions = [
  { value: 'chat', label: modeLabels.chat, title: '直连所选模型，当前对话不保存到历史。' },
  { value: 'pi', label: modeLabels.pi, title: '保存对话历史，可从会话栏继续。' },
  { value: 'workspace', label: modeLabels.workspace, title: '在选定的工作区使用文件工具。' },
] as const
const generalSuggestions = ['帮我解释一个概念', '对比两个方案的优缺点', '帮我排查报错']
const workspaceSuggestions = ['总结这个项目的代码架构', '梳理核心模块及其依赖', '定位测试失败的原因']
const permissionLabels: Record<WorkspacePermission, string> = { read_only: '只读', ask: '询问', auto_edit: '自动' }
const editOutcomeLabels: Record<string, string> = { applied: '用户已批准并写入', recycled: '用户已批准移到回收站', rejected: '用户已拒绝' }

function formatRelativeTime(seconds?: number) {
  if (!seconds || !Number.isFinite(seconds)) return ''
  const minutes = Math.floor(Math.max(0, Date.now() / 1000 - seconds) / 60)
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时前`
  return `${Math.floor(minutes / 1440)} 天前`
}

function formatMessageTime(seconds?: number): { short: string; full: string } {
  if (!seconds || !Number.isFinite(seconds)) return { short: '', full: '' }
  const d = new Date(seconds * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
  const now = new Date()
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()
  return {
    short: sameDay ? hhmm : `${md} ${hhmm}`,
    full: `${d.getFullYear()}-${md} ${hhmm}:${pad(d.getSeconds())}`,
  }
}

function ReplyFooter({ content, timestamp, onRegenerate }: {
  content: string; timestamp?: number; onRegenerate?: () => void
}) {
  const [copied, setCopied] = useState(false)
  const time = formatMessageTime(timestamp)
  function copyReply() {
    if (!content) return
    void navigator.clipboard?.writeText(content).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    }, () => undefined)
  }
  return (
    <div className="msg-reply-footer">
      {time.short && <span className="tabular msg-reply-time" title={time.full}>{time.short}</span>}
      <button
        type="button"
        className={'icon-button msg-copy-btn' + (copied ? ' is-copied' : '')}
        aria-label={copied ? '已复制回复' : '复制回复'}
        title={copied ? '已复制' : '复制回复'}
        onClick={copyReply}
      >
        {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
      </button>
      {onRegenerate && <button type="button" className="icon-button msg-copy-btn"
        aria-label="重新生成" title="重新生成" onClick={onRegenerate}>
        <RotateCcw size={14} aria-hidden="true" />
      </button>}
    </div>
  )
}

export function conversationMarkdown(turns: Turn[], includeThinking = false) {
  const timestamp = (seconds?: number) => typeof seconds === 'number' && Number.isFinite(seconds)
    ? formatMessageTime(seconds).full : ''
  const thought = (value: string) => {
    let longest = 2
    for (const match of value.matchAll(/`+/g)) longest = Math.max(longest, match[0].length)
    const fence = '`'.repeat(longest + 1)
    return ['<details>', '<summary>思考过程</summary>', '', fence + 'text', value, fence, '', '</details>'].join('\n')
  }

  const lines = ['# Prism 对话记录']
  for (const turn of turns) {
    lines.push('## 用户', timestamp(turn.user_at), turn.user)
    if (turn.attachments?.length) {
      lines.push('附件：' + turn.attachments.map(file => file.name.replace(/[\r\n]/g, ' ')).join('、'))
    }
    lines.push('## 助手', [turn.model, timestamp(turn.reply_at)].filter(Boolean).join(' · '))
    if (includeThinking && turn.thinking) lines.push(thought(turn.thinking))
    if (turn.reply) lines.push(turn.reply)
  }
  return lines.filter(Boolean).join('\n\n') + '\n'
}

function groupRecent(sessions: AgentSessionSummary[]) {
  const start = new Date()
  start.setHours(0, 0, 0, 0)
  const yesterday = new Date(start)
  yesterday.setDate(start.getDate() - 1)
  const week = new Date(start)
  week.setDate(start.getDate() - 6)
  const grouped = ['今天', '昨天', '7 天内', '更早'].map(label => ({ label, items: [] as AgentSessionSummary[] }))
  for (const item of sessions) {
    const date = (item.updated_at ?? item.created_at ?? 0) * 1000
    grouped[date >= +start ? 0 : date >= +yesterday ? 1 : date >= +week ? 2 : 3].items.push(item)
  }
  return grouped.filter(group => group.items.length)
}

function middleEllipsis(text: string, max: number) {
  const left = Math.floor((max - 1) / 2)
  return text.length <= max ? text : text.slice(0, left) + '…' + text.slice(-(max - 1 - left))
}

type ArchiveTicket = { session: AgentSessionSummary; timer: number; key: string; blankId?: string; restore?: () => void }

function Attachments({ files, remove }: { files?: ChatAttachment[]; remove?: (id: string) => void }) {
  if (!files?.length) return null
  return <ul className="composer-files" aria-label="附件">
    {files.map(file => <li key={file.id} className="composer-file" title={file.name}>
      {file.kind === 'image' ? <img src={file.url} alt={file.name} /> : <FileText size={14} aria-hidden="true" />}
      <span>{file.name}</span>
      {remove && <button type="button" onClick={() => remove(file.id)} aria-label={`移除 ${file.name}`}><X size={13} /></button>}
    </li>)}
  </ul>
}

function ToolRuns({ tools, onInspect }: { tools?: ToolRun[]; onInspect: (title: string, content: string) => void }) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [showAll, setShowAll] = useState(false)
  if (!tools?.length) return null
  const labels: Record<string, string> = { running: '执行中', ok: '完成', rejected: '已拒绝', error: '失败' }
  const summarize = tools.length > 3 && tools.every(tool => tool.status !== 'running')
  const ok = tools.filter(tool => tool.status === 'ok').length
  const failed = tools.filter(tool => tool.status === 'error' || tool.status === 'rejected').length
  return <div className={"tool-stack" + (summarize && showAll ? " is-timeline" : "")}>
    {summarize && <button type="button" className="tool-pill tool-summary" aria-expanded={showAll} onClick={() => setShowAll(value => !value)}>
      <ChevronRight size={13} className={showAll ? 'is-turned' : ''} />
      执行了 {tools.length} 个步骤 · {ok} 完成{failed > 0 && ` · ${failed} 失败`}
    </button>}
    {(!summarize || showAll) && tools.map((tool, index) => {
      const id = tool.call_id ?? String(index)
      const target = tool.path || tool.command || ''
      const summary = [tool.name, middleEllipsis(target, 42), tool.reason].filter(Boolean).join(' · ')
      const open = Boolean(expanded[id])
      return <div className="micro-pill-wrap" key={id}>
        <div className={'tool-pill' + (tool.status === 'running' ? ' is-working' : '')}>
          <button type="button" className="tool-pill-trigger"
            aria-expanded={tool.preview ? open : undefined} title={[tool.name, target, tool.reason].filter(Boolean).join(' · ')}
            onClick={() => { if (tool.preview) setExpanded(prev => ({ ...prev, [id]: !open })) }}>
            <span className={'tool-state-dot ' + (tool.status === 'running' ? 'running' : tool.status === 'error' ? 'error' : tool.status === 'rejected' ? 'rejected' : '')} />
            <span className="tool-summary-text">{summary}</span>
          </button>
          {tool.preview && (
            <div className="tool-pill-actions">
              <button type="button" className="btn-ghost-glass" onClick={() => onInspect(`工具输出 · ${tool.name}`, tool.preview || '')}>
                查看输出
              </button>
            </div>
          )}
          {tool.elapsed_ms !== undefined && <span className="micro tabular tool-elapsed">{tool.elapsed_ms < 1000 ? tool.elapsed_ms + " ms" : (tool.elapsed_ms / 1000).toFixed(1) + " s"}</span>}
          <span className="tool-state-badge" data-status={tool.status}>{labels[tool.status] ?? tool.status}</span>
        </div>
        {tool.preview && open && <div className="micro-pill-body">{tool.preview}</div>}
      </div>
    })}
  </div>
}

function ThinkingPill({ thinking, streaming }: { thinking?: string; streaming: boolean }) {
  const [open, setOpen] = useState(false)
  const [seconds, setSeconds] = useState<number>()
  useEffect(() => {
    if (!streaming) return
    const started = Date.now()
    setSeconds(0)
    const tick = window.setInterval(() => setSeconds(Math.floor((Date.now() - started) / 1000)), 1000)
    return () => window.clearInterval(tick)
  }, [streaming])
  if (!thinking && !streaming) return null
  const label = streaming ? `思考中 · ${seconds ?? 0}s` :
    `${seconds === undefined ? '思考过程' : `已思考 ${seconds}s`} · 约 ${Array.from(thinking || '').length} 字`
  return <div className="micro-pill-wrap">
    <div className="tool-pill">
      <button type="button" className="tool-pill-trigger" aria-expanded={open} disabled={!thinking} onClick={() => setOpen(v => !v)}>
        <span className="tool-state-dot is-thinking" />
        <span className="tabular">{label}</span>
      </button>
    </div>
    {open && <div className="micro-pill-body">{thinking}</div>}
  </div>
}

async function streamReply(path: string, input: unknown, key: string, signal: AbortSignal, onText: (text: string) => void,
  onAgentFrame: (frame: AgentFrame) => void) {
  const response = await fetch(path, {
    method: 'POST', headers: chatHeaders(key), cache: 'no-store', signal, body: JSON.stringify(input),
  })
  if (!response.ok) {
    const payload = await response.json().catch(() => null)
    throw new APIError(payload?.error?.message || '请求失败 · HTTP ' + response.status, response.status)
  }
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('网关未返回流式对话响应。')
  }

  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ''
  let fullText = ''
  let finished = false
  let resolvedEdit = false
  let hasPlan = false
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += value
      const events = buffer.split(/\r?\n\r?\n/)
      buffer = events.pop() ?? ''
      for (const event of events) {
        const data = event.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (!data) continue
        if (data === '[DONE]') {
          if (hasPlan && !fullText) return ''
          if (!fullText && resolvedEdit) return '文件操作已处理。'
          if (!fullText) throw new Error('模型没有返回文本。')
          return fullText
        }
        const frame = JSON.parse(data)
        if (frame.pi_plan) { hasPlan = true; onAgentFrame(frame) }
        if (frame.error) throw new Error(frame.error.message || '模型生成失败。')
        if (frame.pi_edit_result || frame.pi_auto_edit) resolvedEdit = true
        if (frame.pi_tool || frame.pi_edit || frame.pi_edit_result || frame.pi_auto_edit || frame.pi_checkpoint || frame.pi_thinking || frame.pi_usage || frame.pi_notice) onAgentFrame(frame)
        const choice = frame.choices?.[0]
        const text = choice?.delta?.content
        if (typeof text === 'string' && text) {
          fullText += text
          onText(fullText)
        }
        if (choice?.finish_reason) finished = true
      }
    }
    if (finished && fullText) return fullText
    throw new Error('回复流提前结束。')
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}

export function Chat({ railOpen = true, onToggleRail, onNavigate }: {
  railOpen?: boolean; onToggleRail?: () => void; onNavigate?: (path: string) => void
}) {
  const [inventory, setInventory] = useState<Inventory>()
  const [model, setModel] = useState('')
  const [multi,setMulti] = useState(false)
  const [approval,setApproval] = useState(true)
  const [roles,setRoles] = useState<Roles>({planner_model:'',executor_model:'',reviewer_model:''})
  const [plans,setPlans] = useState<Plan[]>([])
  const liveUndone = useRef(new Set<string>())
  const [mode, setMode] = useState<ChatMode>('pi')
  const [effort, setEffort] = useState('')
  const [workspaces, setWorkspaces] = useState(savedWorkspaces)
  const [workspace, setWorkspace] = useState(() => savedWorkspaces()[0]?.path ?? '')
  const [workspacePermission, setWorkspacePermission] = useState<WorkspacePermission>('read_only')
  const [collapsedProjects, setCollapsedProjects] = useState<Record<string, boolean>>({})
  const [showProjectBrowser, setShowProjectBrowser] = useState(false)
  const [editOutcomes, setEditOutcomes] = useState<Record<string, EditResult>>({})
  const [attachments, setAttachments] = useState<ChatAttachment[]>([])
  const [loadingAttachments, setLoadingAttachments] = useState(false)
  const [sessionId, setSessionId] = useState<string>(() => crypto.randomUUID())
  const [key] = useGatewayKey()
  const [draft, setDraft] = useState('')
  const [turns, setTurns] = useState<Turn[]>([])
  const [pendingTurn, setPendingTurn] = useState<Turn>()
  const [error, setError] = useState<string | APIError>('')
  const [failedTools, setFailedTools] = useState<ToolRun[]>([])
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([])
  const [sessionBusy, setSessionBusy] = useState(false)
  const [sessionQuery, setSessionQuery] = useState('')
  const [search, setSearch] = useState<{ query: string; result?: SessionSearch; error?: string }>()
  const [mcp, setMcp] = useState<McpRegistry>()
  const [mcpError, setMcpError] = useState('')
  const [mcpSelection, setMcpSelection] = useState(readMcpSelection)
  const [renaming, setRenaming] = useState<{ id: string; title: string }>()
  const [replay, setReplay] = useState<{ index: number; editing: boolean; prompt: string }>()
  const [showExport, setShowExport] = useState(false)
  const [exportThinking, setExportThinking] = useState(false)
  const [actionError, setActionError] = useState('')
  const [contextTokens, setContextTokens] = useState(0)
  const [sessionNotice, setSessionNotice] = useState('')
  const [savedSessionId, setSavedSessionId] = useState('')
  const [drawer, setDrawer] = useState<{ title: string; content: string; source?: string; description?: string; kind?: 'diff' | 'output' | 'html' | 'mermaid'; proposalId?: string }>()
  const [drawerShowSource, setDrawerShowSource] = useState(false)
  const [checkpointId, setCheckpointId] = useState<string>()
  const [checkpointPath, setCheckpointPath] = useState<string>()
  const [approvalTarget, setApprovalTarget] = useState<HTMLDivElement | null>(null)
  const [isNarrow, setIsNarrow] = useState(() => window.matchMedia('(max-width: 1080px)').matches)
  const [paramsOpen, setParamsOpen] = useState(false)
  const [modelOpen, setModelOpen] = useState(false)
  const [confirmReset, setConfirmReset] = useState<{ label: string; run: () => void }>()
  const [pendingArchive, setPendingArchive] = useState<ArchiveTicket>()
  const [archiveDismissed, setArchiveDismissed] = useState(false)
  const [archiving, setArchiving] = useState<string[]>([])
  const [archivedSessions, setArchivedSessions] = useState<ArchivedSessionSummary[]>([])
  const [showArchived, setShowArchived] = useState(false)
  const [archivedBusy, setArchivedBusy] = useState(false)
  const [archivedError, setArchivedError] = useState('')
  const [confirmPurge, setConfirmPurge] = useState<{ kind: 'one'; session: AgentSessionSummary } | { kind: 'visible'; targets: ArchivedPurgeTarget[] }>()
  const archiveRef = useRef<ArchiveTicket | null>(null)
  const parameterRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const restoreSessionId = useRef(sessionStorage.getItem(agentSessionKey))
  const controller = useRef<AbortController | null>(null)
  const attachmentInput = useRef<HTMLInputElement>(null)
  const readingAttachments = useRef(false)
  const scroll = useRef<HTMLDivElement>(null)
  const stage = useRef<HTMLDivElement>(null)
  const dock = useRef<HTMLFormElement>(null)
  const pinned = useRef(true)
  const platforms = inventory ? modelPlatforms(inventory) : []
  const roleOptions = platforms.flatMap(group => group.models.map(item=>({value:item.id,label:item.label})))
  const selectedRoles = {...roles, planner_model:roles.planner_model || model, executor_model:roles.executor_model || model}
  const efforts = inventory?.reasoning_efforts?.[model] ?? []
  const reasoning_effort = efforts.includes(effort) ? effort : undefined
  const canSend = platforms.some(platform => platform.models.some(item => item.id === model)) &&
    (draft.trim() || attachments.length) && !pendingTurn && !sessionBusy && !loadingAttachments && (mode !== 'workspace' || workspace)

  function recordEditResult(result: EditResult) {
    setEditOutcomes(previous => ({ ...previous, [result.id]: { ...previous[result.id], ...result } }))
  }

  function refreshSessions() {
    return api<{ sessions: AgentSessionSummary[] }>('/v1/agent/sessions', { headers: chatHeaders(key) })
      .then(result => setSessions(result.sessions), () => undefined)
  }

  function refreshArchived() {
    return api<{ sessions: ArchivedSessionSummary[] }>('/v1/agent/sessions/archived', { headers: chatHeaders(key) })
      .then(result => { setArchivedSessions(result.sessions); setArchivedError('') }, reason => setArchivedError(message(reason)))
  }

  const query = sessionQuery.trim()
  const result = search?.query === query ? search.result : undefined
  const searchError = search?.query === query ? search.error : undefined
  useEffect(() => {
    if (!query) return
    const abort = new AbortController()
    const timer = window.setTimeout(() => {
      const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(8000)])
      void api<SessionSearch>('/v1/agent/sessions/search?q=' + encodeURIComponent(query), { headers: chatHeaders(key), signal })
        .then(data => { if (!abort.signal.aborted) setSearch({ query, result: data }) },
          error => { if (!abort.signal.aborted) setSearch({ query, error: message(error) }) })
    }, 250)
    return () => { window.clearTimeout(timer); abort.abort() }
  }, [query, key, sessions])

  useEffect(() => {
    try { sessionStorage.setItem(mcpSelectionKey, JSON.stringify(mcpSelection)) }
    catch { /* Per-session selection still works until this page is closed. */ }
  }, [mcpSelection])

  useEffect(() => {
    if (!paramsOpen || mode !== 'workspace') return
    let current = true
    setMcp(undefined); setMcpError('')
    void localSettings<McpRegistry>(mcpRegistryPath, key).then(
      data => {
        if (!current) return
        setMcp(data)
        setMcpSelection(previous => {
          const selected = previous[sessionId]
          if (!selected) return previous
          const valid = selected.filter(name => data.servers.some(server => server.name === name && server.enabled))
          return valid.length === selected.length ? previous : { ...previous, [sessionId]: valid }
        })
      },
      error => { if (current) setMcpError(message(error)) },
    )
    return () => { current = false }
  }, [paramsOpen, mode, key, sessionId])

  const visibleSessions = useMemo(() => (query ? result?.sessions ?? [] : sessions).filter(item =>
    item.session_id !== pendingArchive?.session.session_id && !archiving.includes(item.session_id)),
  [sessions, result, pendingArchive, archiving, query])
  const pinnedSessions = visibleSessions.filter(item => item.pinned)
  const generalSessions = visibleSessions.filter(item => !item.workspace && !item.pinned)

  const projectGroups = useMemo(() => {
    const groups = new Map<string, { key: string; name: string; path: string; pinned: boolean; sessions: AgentSessionSummary[] }>()
    for (const ws of query ? [] : workspaces) {
      const key = normalizeWorkspacePath(ws.path)
      if (!key || groups.has(key)) continue
      groups.set(key, { key, name: ws.name, path: ws.path, pinned: true, sessions: [] })
    }
    for (const item of visibleSessions) {
      if (!item.workspace || item.pinned) continue
      const key = normalizeWorkspacePath(item.workspace)
      const existing = groups.get(key)
      if (existing) {
        existing.sessions.push(item)
      } else {
        groups.set(key, {
          key,
          name: item.workspace.split(/[\\/]/).filter(Boolean).at(-1) || item.workspace,
          path: item.workspace,
          pinned: false,
          sessions: [item],
        })
      }
    }
    return Array.from(groups.values())
  }, [visibleSessions, workspaces, query])

  function mergeWorkspace(item: Workspace) {
    const next = saveWorkspaceToStorage(item)
    setWorkspaces(next)
    return item
  }

  function applySession(session: AgentSession) {
    setSessionId(session.session_id)
    setSavedSessionId(session.session_id)
    sessionStorage.setItem(agentSessionKey, session.session_id)
    setMode(session.workspace ? 'workspace' : 'pi')
    setModel(session.model)
    setEffort('')
    setWorkspacePermission(session.permission)
    if (session.workspace) {
      const path = session.workspace
      setWorkspace(path)
      const keyNorm = normalizeWorkspacePath(path)
      setWorkspaces(previous => previous.some(item => normalizeWorkspacePath(item.path) === keyNorm) ? previous :
        [...previous, { name: path.split(/[\\/]/).filter(Boolean).at(-1) || path, path }])
    }
    setPlans(session.plans ?? [])
    setTurns(session.turns)
    setEditOutcomes(Object.fromEntries(session.turns.flatMap(turn => (turn.edit_results ?? []).map(result => [result.id, result]))))
    setContextTokens(session.estimated_context_tokens)
    setDraft('')
    setAttachments([])
    setFailedTools([])
  }

  function resetConversation(nextMode?: ChatMode) {
    setPlans([])
    restoreSessionId.current = null
    const id = crypto.randomUUID()
    setTurns([]); setDraft(''); setAttachments([]); setError(''); setFailedTools([]); setEditOutcomes({})
    setWorkspacePermission('read_only'); setSessionId(id); setSavedSessionId(''); setContextTokens(0); setSessionNotice('')
    sessionStorage.removeItem(agentSessionKey)
    if (nextMode) setMode(nextMode)
    return id
  }

  function closeNarrowRail() {
    if (isNarrow && railOpen) onToggleRail?.()
  }

  function protectDirect(label: string, run: () => void) {
    if (pendingTurn || sessionBusy || loadingAttachments) return
    setParamsOpen(false)
    if (mode === 'chat' && (turns.length > 0 || draft.trim() || attachments.length)) setConfirmReset({ label, run })
    else run()
  }

  function requestConversation(nextMode: ChatMode, nextWorkspace?: string, reset = false) {
    const changedPath = nextWorkspace !== undefined && normalizeWorkspacePath(workspace) !== normalizeWorkspacePath(nextWorkspace)
    if (!reset && mode === nextMode && !changedPath) return
    protectDirect(reset ? '新建对话' : '切换对话设置', () => {
      resetConversation(nextMode)
      if (nextWorkspace !== undefined) setWorkspace(nextWorkspace)
      if (turns.length && mode !== 'chat' && savedSessionId && mode !== nextMode) {
        setSessionNotice(`已将原会话保存至历史，已切换到「${modeLabels[nextMode]}」`)
      }
      closeNarrowRail()
    })
  }

  function commitArchive(ticket: ArchiveTicket, updateUI = true) {
    window.clearTimeout(ticket.timer)
    if (archiveRef.current === ticket) archiveRef.current = null
    const id = ticket.session.session_id
    if (updateUI) {
      setPendingArchive(current => current === ticket ? undefined : current)
      setArchiving(current => [...current, id])
    }
    void api(`/v1/agent/sessions/${encodeURIComponent(id)}`, {
      method: 'DELETE', headers: chatHeaders(ticket.key), keepalive: true,
    }).then(async () => {
      if (!updateUI) return
      setSessions(current => current.filter(item => item.session_id !== id))
      await Promise.all([refreshSessions(), refreshArchived()])
    }, reason => { if (updateUI) setError(reason instanceof APIError ? reason : message(reason)) }).finally(() => {
      if (updateUI) setArchiving(current => current.filter(item => item !== id))
    })
  }

  async function restoreArchived(id: string) {
    if (archivedBusy || pendingTurn || sessionBusy) return
    setArchivedBusy(true)
    setArchivedError('')
    try {
      await api(`/v1/agent/sessions/archived/${encodeURIComponent(id)}/restore`, {
        method: 'POST', headers: chatHeaders(key),
      })
      await Promise.all([refreshSessions(), refreshArchived()])
      setSessionNotice('已从归档恢复会话。')
    } catch (reason) {
      setArchivedError(message(reason))
    } finally {
      setArchivedBusy(false)
    }
  }

  async function purgeArchived(id: string) {
    if (archivedBusy) return
    setArchivedBusy(true)
    setArchivedError('')
    try {
      await api(`/v1/agent/sessions/archived/${encodeURIComponent(id)}`, {
        method: 'DELETE', headers: chatHeaders(key),
      })
      await refreshArchived()
    } catch (reason) {
      setArchivedError(message(reason))
    } finally {
      setArchivedBusy(false)
      setConfirmPurge(undefined)
    }
  }

  async function purgeVisibleArchived(targets: ArchivedPurgeTarget[]) {
    if (archivedBusy) return
    setArchivedBusy(true)
    setArchivedError('')
    try {
      const outcome = await api<{ purged: number; failed?: string[] }>('/v1/agent/sessions/archived', {
        method: 'DELETE',
        headers: chatHeaders(key),
        body: JSON.stringify({ targets }),
      })
      await refreshArchived()
      if (outcome.failed?.length) {
        setArchivedError('已彻底删除 ' + outcome.purged + ' 条归档会话，' + outcome.failed.length + ' 条删除失败。请重新确认后再试。')
      } else {
        setSessionNotice('已彻底删除 ' + outcome.purged + ' 条归档会话。')
      }
    } catch (reason) {
      await refreshArchived()
      setArchivedError(message(reason))
    } finally {
      setArchivedBusy(false)
      setConfirmPurge(undefined)
    }
  }

  function archiveSession(session: AgentSessionSummary) {
    if (pendingTurn || sessionBusy || loadingAttachments || archiving.includes(session.session_id)) return
    const previous = archiveRef.current
    if (previous) commitArchive(previous)
    const ticket: ArchiveTicket = { session, key, timer: 0 }
    if (session.session_id === savedSessionId) {
      ticket.restore = () => {
        setTurns(turns); setDraft(draft); setAttachments(attachments); setEditOutcomes(editOutcomes)
        setSessionId(sessionId); setSavedSessionId(savedSessionId); setContextTokens(contextTokens)
        setMode(mode); setWorkspace(workspace); setWorkspacePermission(workspacePermission)
        setModel(model); setEffort(effort); setFailedTools(failedTools); setError(error); setSessionNotice(sessionNotice)
        sessionStorage.setItem(agentSessionKey, savedSessionId)
      }
      ticket.blankId = resetConversation()
    }
    ticket.timer = window.setTimeout(() => commitArchive(ticket), 5000)
    archiveRef.current = ticket
    setPendingArchive(ticket)
    setArchiveDismissed(false)
  }

  function undoArchive() {
    const ticket = archiveRef.current
    if (!ticket) return
    window.clearTimeout(ticket.timer)
    archiveRef.current = null
    setPendingArchive(undefined)
    if (ticket.blankId === sessionId && !turns.length && !pendingTurn && !draft && !attachments.length) ticket.restore?.()
  }

  async function sessionAction(action: () => Promise<void>) {
    if (sessionBusy || controller.current) return
    setSessionBusy(true)
    setError('')
    setSessionNotice('')
    try { await action() }
    catch (reason) { setError(reason instanceof APIError ? reason : message(reason)) }
    finally { setSessionBusy(false) }
  }

  async function selectSession(id: string) {
    if (!id) return
    if (id === savedSessionId) { closeNarrowRail(); return }
    protectDirect('打开历史会话', () => {
      void sessionAction(async () => {
        applySession(await api<AgentSession>(`/v1/agent/sessions/${encodeURIComponent(id)}`, { headers: chatHeaders(key) }))
        closeNarrowRail()
      })
    })
  }

  useEffect(() => () => { if (archiveRef.current) commitArchive(archiveRef.current, false) }, [])

  useEffect(() => {
    const media = window.matchMedia('(max-width: 1080px)')
    const update = () => setIsNarrow(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])

  useEffect(() => {
    if (!isNarrow || !railOpen) return
    const close = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && !paramsOpen && !modelOpen &&
        !showProjectBrowser && !drawer && !confirmReset &&
        !document.querySelector('[data-state="open"][role="dialog"], [data-state="open"][role="alertdialog"]')) onToggleRail?.()
    }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [isNarrow, railOpen, paramsOpen, modelOpen, drawer, confirmReset, showProjectBrowser, onToggleRail])

  usePopoverDismiss(parameterRef, paramsOpen, () => setParamsOpen(false))

  useEffect(() => {
    const shortcut = (event: Event) => {
      const action = (event as CustomEvent<string>).detail
      if (action === 'stop') { controller.current?.abort(); return }
      if (pendingTurn || sessionBusy || loadingAttachments ||
        document.querySelector('[data-state="open"][role="dialog"], [data-state="open"][role="alertdialog"]')) return
      if (action === 'new') requestConversation('pi', undefined, true)
      if (action === 'models') { setParamsOpen(false); setModelOpen(true) }
      if (action === 'workspace') { setParamsOpen(false); setModelOpen(false); setShowProjectBrowser(true) }
    }
    window.addEventListener('prism:shortcut', shortcut)
    return () => window.removeEventListener('prism:shortcut', shortcut)
  })

  useLayoutEffect(() => {
    const field = inputRef.current
    if (!field) return
    const resize = () => {
      field.style.height = 'auto'
      field.style.height = `${Math.min(200, Math.max(24, field.scrollHeight))}px`
    }
    resize()
    window.addEventListener('resize', resize)
    return () => window.removeEventListener('resize', resize)
  }, [draft])

  useEffect(() => {
    const load = new AbortController()
    const id = restoreSessionId.current
    if (id) void api<AgentSession>(`/v1/agent/sessions/${id}`, {
      headers: chatHeaders(key), signal: AbortSignal.any([load.signal, AbortSignal.timeout(10000)]),
    }).then(session => {
      if (!load.signal.aborted && restoreSessionId.current === id && !controller.current) {
        restoreSessionId.current = null
        applySession(session)
      }
    }, reason => {
      if (reason instanceof APIError && reason.status === 404 && restoreSessionId.current === id) {
        restoreSessionId.current = null
        sessionStorage.removeItem(agentSessionKey)
      }
    })
    void refreshSessions()
    void refreshArchived()
    return () => load.abort()
  }, [key])

  useEffect(() => {
    const load = new AbortController()
    void api<Inventory>('/local/provider-settings', { signal: AbortSignal.any([load.signal, AbortSignal.timeout(7000)]) })
      .then(inv => {
        setInventory(inv)
        const firstModel = modelPlatforms(inv)[0]?.models[0]?.id
        if (firstModel) setModel(prev => prev || firstModel)
      }, error => { if (!load.signal.aborted) setError(error instanceof APIError ? error : message(error)) })
    void api<{ name: string | null; path: string | null; instructions_file?: string | null }>('/local/pi-workspace', { signal: load.signal })
      .then(({ name, path, instructions_file }) => {
        if (!name || !path) return
        const norm = normalizeWorkspacePath(path)
        setWorkspaces(previous => [...previous.filter(item => normalizeWorkspacePath(item.path) !== norm), { name, path, instructions_file }])
        setWorkspace(previous => previous || path)
      }, () => undefined)
    return () => {
      load.abort()
      const active = controller.current
      controller.current = null
      active?.abort()
    }
  }, [])

  useEffect(() => {
    if (pinned.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [pendingTurn, turns])

  useEffect(() => {
    const stageEl = stage.current
    const dockEl = dock.current
    if (!stageEl || !dockEl) return
    const syncHeight = () => {
      stageEl.style.setProperty('--composer-h', `${Math.ceil(dockEl.offsetHeight) + 4}px`)
    }
    syncHeight()
    const observer = new ResizeObserver(syncHeight)
    observer.observe(dockEl)
    return () => observer.disconnect()
  }, [])

  async function addAttachments(files: File[]) {
    if (readingAttachments.current || controller.current || !files.length) return
    const available = attachmentLimit - attachments.length
    if (available <= 0) { setError(`每条消息最多添加 ${attachmentLimit} 个附件。`); return }
    readingAttachments.current = true
    setLoadingAttachments(true)
    setError('')
    setFailedTools([])
    try {
      const results = await Promise.allSettled(files.slice(0, available).map(readAttachment))
      const added = results.flatMap(result => result.status === 'fulfilled' ? [result.value] : [])
      const problems = results.flatMap(result => result.status === 'rejected' ? [message(result.reason)] : [])
      if (files.length > available) problems.push(`每条消息最多添加 ${attachmentLimit} 个附件。`)
      setAttachments(previous => [...previous, ...added])
      setError(problems.join(' '))
    } finally {
      readingAttachments.current = false
      setLoadingAttachments(false)
    }
  }

  async function send() {
    if (canSend) await sendTurn(draft.trim(), attachments)
  }

  async function sendTurn(originalDraft: string, outgoingAttachments: ChatAttachment[],
    target = { id: sessionId, previous: turns }, decision?: {plan:Plan; action:Decision; feedback?:string}) {
    if (controller.current || readingAttachments.current) return
    const orchestrated = mode === 'workspace' && (multi || Boolean(decision))
    if (orchestrated && outgoingAttachments.some(f=>f.kind==='image')) { setError('编排任务支持文本附件。图片可在单模型模式中使用。'); return }
    if (orchestrated && !decision && Object.values(selectedRoles).some(id=>id && !roleOptions.some(o=>o.value===id))) { setError('角色预设包含当前不可用的模型，请重新选择。'); return }
    const active = new AbortController()
    controller.current = active
    const user = originalDraft || '请查看附件。'
    if (!decision) setDraft('')
    setError('')
    setFailedTools([])
    setSessionNotice('')
    pinned.current = true
    setPendingTurn({ user, reply: '', model, attachments: outgoingAttachments })

    function userMessage(prompt: string, files?: ChatAttachment[]) {
      const { text, images } = attachmentContent(prompt, files)
      return { role: 'user', content: images.length ? [
        { type: 'text', text },
        ...images.map(image => ({ type: 'image_url', image_url: { url: image.url } })),
      ] : text }
    }

    const messages = mode === 'chat' ? target.previous.flatMap(turn => {
      const outcomes = (turn.edits ?? []).flatMap(edit => {
        const label = editOutcomeLabels[editOutcomes[edit.id]?.status]
        return label ? [`${label} ${edit.path}`] : []
      })
      return [
        userMessage(turn.user, turn.attachments),
        { role: 'assistant', content: [turn.reply, ...outcomes].join('\n') },
      ]
    }) : []

    const tools: ToolRun[] = []
    const edits: EditProposal[] = []
    const autoEdits: AutoEdit[] = []
    liveUndone.current.clear()
    const checkpoints: CheckpointChange[] = []
    const startedAt = Date.now() / 1000
    let thinking = ''
    let partial = ''

    let activeModel = model
    function snapshot(reply: string, replyAt?: number): Turn {
      return { user, user_at: startedAt, reply, reply_at: replyAt, model: activeModel, attachments: outgoingAttachments, tools: [...tools], edits: [...edits], auto_edits: [...autoEdits], turn_id: checkpoints[0]?.turn_id, changes: checkpoints.map(c=>liveUndone.current.has(c.undo_id)?{...c,undone:true}:c), thinking }
    }
    function update() {
      if (controller.current === active) setPendingTurn(snapshot(partial))
    }

    try {
      const path = mode !== 'chat' ? '/v1/agent/chat' : '/v1/chat/completions'
      const current = attachmentContent(user, outgoingAttachments)
      const input = mode !== 'chat' ? {
        model, prompt: current.text, images: current.images.map(image => ({ mimeType: image.mimeType, data: image.url.slice(image.url.indexOf(',') + 1) })),
        reasoning_effort, session_id: target.id, workspace: mode === 'workspace',
        workspace_path: mode === 'workspace' ? workspace : undefined,
        workspace_permission: mode === 'workspace' ? workspacePermission : undefined,
        enabled_mcp_servers: mode === 'workspace' ? mcpSelection[sessionId] : undefined,
      } : { model, messages: [...messages, userMessage(user, outgoingAttachments)], reasoning_effort, stream: true }
      if (mode !== 'chat') sessionStorage.setItem(agentSessionKey, target.id)
      const signal = mode !== 'chat' ? active.signal : AbortSignal.any([active.signal, AbortSignal.timeout(360000)])
      const acceptPlan = (plan:Plan) => setPlans(items=>[...items.filter(p=>p.plan_id!==plan.plan_id),plan])
      const actionPath = (p:Plan,a:Decision) => '/v1/agent/plans/'+encodeURIComponent(p.plan_id)+'/'+a
      const actionBody = (p:Plan) => ({session_id:target.id, revision:p.revision})
      let latestPlan:Plan | undefined
      if (decision?.action==='cancel') {
        const cancelled = await api<Plan>(actionPath(decision.plan,'cancel'),{method:'POST',headers:chatHeaders(key),body:JSON.stringify(actionBody(decision.plan)),signal})
        if (controller.current===active) acceptPlan(cancelled)
        return
      }
      const run = (endpoint:string,body:unknown) => streamReply(endpoint, body, key, signal,
        reply => { partial = reply; update() },
        frame => {
          if (controller.current !== active) return
          if (frame.stage && frame.model) activeModel = frame.model
          if (frame.pi_plan) { latestPlan=frame.pi_plan; acceptPlan(frame.pi_plan) }
          if (frame.pi_tool) {
            const tool = { name: frame.pi_tool, status: frame.status ?? 'running', path: frame.path, reason: frame.reason, preview: frame.preview ?? frame.output, command: frame.command, call_id: frame.call_id, elapsed_ms: frame.elapsed_ms }
            const previous = tool.call_id ? tools.findIndex(item => item.call_id === tool.call_id) : -1
            if (previous >= 0) tools[previous] = { ...tools[previous], ...tool }
            else tools.push(tool)
          }
          if (frame.pi_edit) edits.push(frame.pi_edit)
          if (frame.pi_edit_result) recordEditResult(frame.pi_edit_result)
          if (frame.pi_auto_edit) autoEdits.push(frame.pi_auto_edit)
          if (frame.pi_checkpoint) checkpoints.push(frame.pi_checkpoint)
          if (frame.pi_thinking) thinking += frame.pi_thinking
          if (frame.pi_notice) setSessionNotice(frame.pi_notice)
          if (frame.pi_usage) setContextTokens(frame.pi_usage.estimated_context_tokens ?? frame.pi_usage.prompt_tokens ?? 0)
          update()
        },
      )
      let reply:string
      if (decision) {
        reply = await run(actionPath(decision.plan,decision.action),{...actionBody(decision.plan),...(decision.feedback?{feedback:decision.feedback}:{})})
      } else if (orchestrated) {
        reply = await run('/v1/agent/plans',{...selectedRoles,reviewer_model:selectedRoles.reviewer_model||null,session_id:target.id,
          prompt:current.text,workspace_path:workspace,workspace_permission:workspacePermission,enabled_mcp_servers:mcpSelection[target.id]??[],
          require_plan_approval:approval,reasoning_effort})
      } else reply = await run(path,input)
      if (latestPlan?.state==='awaiting_approval' && !latestPlan.require_plan_approval && !active.signal.aborted)
        reply = await run(actionPath(latestPlan,'execute'),actionBody(latestPlan))
      if (controller.current === active) {
        rememberModel(model)
        setTurns(previous => [...previous, snapshot(reply, Date.now() / 1000)])
        if (!decision) setAttachments([])
        if (mode !== 'chat') {
          setSavedSessionId(target.id)
          const saved = await api<AgentSession>(`/v1/agent/sessions/${target.id}`, {
            headers: chatHeaders(key),
          }).catch(() => undefined)
          if (saved && controller.current === active) { setTurns(saved.turns); setPlans(saved.plans ?? []) }
          void refreshSessions()
        }
      }
    } catch (reason) {
      if (controller.current === active) {
        if (!decision) {
          setDraft(originalDraft)
          setAttachments(outgoingAttachments)
        }
        if (orchestrated && !active.signal.aborted) {
          const saved = await api<AgentSession>('/v1/agent/sessions/'+target.id,{headers:chatHeaders(key)}).catch(()=>undefined)
          if (saved && controller.current===active) {
            setPlans(saved.plans??[]); setTurns(saved.turns); setSavedSessionId(target.id)
          }
        }
        setFailedTools(tools)
        setError(active.signal.aborted ? '已停止生成，原消息已放回输入框。' : reason instanceof APIError ? reason : message(reason))
        if (!orchestrated && (edits.length || autoEdits.length || partial)) setTurns(previous => [...previous, snapshot(partial || '回合已中断。')])
        if (mode !== 'chat') void refreshSessions()
      }
    } finally {
      if (controller.current === active) {
        controller.current = null
        setPendingTurn(undefined)
      }
    }
  }

  async function changeSessionMetadata(id: string, fields: { title?: string; pinned?: boolean }) {
    if (sessionBusy || controller.current) return
    setActionError('')
    setSessionBusy(true)
    try {
      const updated = await api<AgentSessionSummary>(`/v1/agent/sessions/${encodeURIComponent(id)}`, {
        method: 'PATCH', headers: chatHeaders(key), body: JSON.stringify(fields),
      })
      setSessions(previous => previous.map(item => item.session_id === id ? updated : item)
        .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)) ||
          (b.updated_at ?? 0) - (a.updated_at ?? 0) || b.session_id.localeCompare(a.session_id)))
      setRenaming(undefined)
      await refreshSessions()
    } catch (reason) {
      if (renaming) setActionError(message(reason))
      else setError(message(reason))
    } finally {
      setSessionBusy(false)
    }
  }

  function openReplay(index: number, editing: boolean) {
    setActionError('')
    setReplay({ index, editing, prompt: turns[index].user })
  }

  async function replayTurn() {
    if (!replay || !replay.prompt.trim() || sessionBusy || controller.current || readingAttachments.current) return
    const selection = replay
    const files = turns[selection.index].attachments ?? []
    setSessionBusy(true)
    setActionError('')
    try {
      if (mode === 'chat') {
        const id = crypto.randomUUID()
        const previous = turns.slice(0, selection.index)
        setSessionId(id)
        setTurns(previous)
        setReplay(undefined)
        await sendTurn(selection.prompt.trim(), files, { id, previous })
      } else {
        const branch = await api<AgentSession>(`/v1/agent/sessions/${encodeURIComponent(savedSessionId)}/fork`, {
          method: 'POST', headers: chatHeaders(key),
          body: JSON.stringify({ turn_index: selection.index, user_at: turns[selection.index].user_at }),
        })
        applySession(branch)
        // Keep the model and permission selected for this new execution.
        setModel(model)
        setEffort(effort)
        setWorkspacePermission(workspacePermission)
        setReplay(undefined)
        void refreshSessions()
        await sendTurn(selection.prompt.trim(), files, { id: branch.session_id, previous: branch.turns })
      }
    } catch (reason) {
      setActionError(message(reason))
    } finally {
      setSessionBusy(false)
    }
  }

  function downloadConversation() {
    const blob = new Blob([conversationMarkdown(turns, exportThinking)], { type: 'text/markdown;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = 'prism-conversation.md'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    setShowExport(false)
  }

  function inspect(title: string, content: string, description = '按需代码与终端输出审阅', proposalId?: string) {
    setDrawerShowSource(false)
    setDrawer({ title, content, description, proposalId, kind: 'diff' })
  }

  function inspectToolOutput(title: string, content: string) {
    setDrawerShowSource(false)
    setDrawer({ title, content, kind: hunkHeader.test(content) ? 'diff' : 'output' })
  }

  const disabled = Boolean(pendingTurn) || sessionBusy || loadingAttachments
  const emptyConversation = turns.length === 0 && !pendingTurn && !plans.length
  const liveCheckpoint = pendingTurn?.turn_id && plans.some(p=>p.turn_id===pendingTurn.turn_id && p.state==='executing') ? pendingTurn.turn_id : undefined
  const selectedCheckpoint = checkpointId && checkpointId===liveCheckpoint ? pendingTurn : turns.find(turn => turn.turn_id && turn.turn_id === checkpointId)
  const drawerProposalId = drawer?.proposalId
  const drawerResult = drawerProposalId ? editOutcomes[drawerProposalId] : undefined
  const drawerPending = Boolean(drawerProposalId && !drawerResult && pendingTurn?.edits?.some(edit => edit.id === drawerProposalId))

  function sessionRow(item: AgentSessionSummary) {
    const snippet = result?.sessions.find(hit => hit.session_id === item.session_id)?.snippet
    return <div className="session-row" key={item.session_id}>
      <button type="button" className={'session-item' + (item.session_id === savedSessionId ? ' is-active' : '')}
        disabled={disabled} onClick={() => void selectSession(item.session_id)}>
        <span className="session-item-title">{item.pinned && <Pin size={12} aria-hidden="true" />}{item.title || item.model}</span>
        {snippet && <span className="session-snippet" title={snippet}>{snippet}</span>}
        <span className="session-item-meta" title={item.model}>
          {[formatRelativeTime(item.updated_at ?? item.created_at), item.model.split('/').at(-1)].filter(Boolean).join(' · ')}
        </span>
      </button>
      <div className="session-row-actions">
        <button type="button" className="rail-icon-btn" title="重命名" aria-label={`重命名 ${item.title || item.model}`}
          disabled={disabled} onClick={() => { setActionError(''); setRenaming({ id: item.session_id, title: item.title }) }}><Pencil size={12} /></button>
        <button type="button" className="rail-icon-btn" aria-pressed={Boolean(item.pinned)}
          title={item.pinned ? '取消置顶' : '置顶'} aria-label={item.pinned ? '取消置顶' : '置顶'}
          disabled={disabled} onClick={() => void changeSessionMetadata(item.session_id, { pinned: !item.pinned })}><Pin size={12} /></button>
        <button type="button" className="rail-icon-btn session-archive-btn" title="归档会话" aria-label={`归档 ${item.title || item.model}`}
          disabled={disabled} onClick={() => archiveSession(item)}><Archive size={12} /></button>
      </div>
    </div>
  }

  return <div className="chat-layout">
    {isNarrow && railOpen && <div className="rail-scrim" aria-hidden="true" onClick={closeNarrowRail} />}
    <aside className={'glass-island session-rail' + (railOpen ? '' : ' is-collapsed')} inert={!railOpen} aria-label="历史会话">
      <div className="rail-header">
        <span className="rail-title">历史会话</span>
        <button type="button" className="btn-soft-glass btn-sm"
          title="新对话 (Ctrl+N)" disabled={disabled} onClick={() => requestConversation('pi', undefined, true)}>
          <Plus size={14} />新对话
        </button>
      </div>
      <label className="session-search">
        <Search size={14} aria-hidden="true" />
        <input type="search" placeholder="搜索会话" aria-label="搜索会话"
          maxLength={120} value={sessionQuery} onChange={event => { if (event.target.value.trim() !== query) setSearch(undefined); setSessionQuery(event.target.value) }} />
      </label>
      <div className="session-list">
        {query && <div className="rail-search-status" role="status">
          {searchError || (!result ? '正在搜索…' : !visibleSessions.length ? '没有匹配的会话' : '')}
          {result?.truncated && <span>仅显示搜索范围内的结果</span>}
        </div>}
        {pinnedSessions.length > 0 && <section className="rail-section" aria-label="置顶会话">
          <div className="rail-section-head"><span className="rail-section-title"><Pin size={12} />置顶</span></div>
          {pinnedSessions.map(sessionRow)}
        </section>}
        <div className="rail-section">
          <div className="rail-section-head">
            <span className="rail-section-title">
              <MessageSquare size={12} aria-hidden="true" />
              <span>普通对话</span>
              <span className="rail-count tabular">{generalSessions.length}</span>
            </span>
          </div>
          {generalSessions.length === 0 ? (!query && (
            <div className="rail-subempty">
              {mode === 'chat' ? '临时直连不保存历史，切回普通对话可留档' : '暂无已保存的普通对话'}
            </div>
          )) : groupRecent(generalSessions).map(group => <div className="session-date-group" key={group.label}>
            <h3>{group.label}</h3>
            {group.items.map(sessionRow)}
          </div>)}
        </div>

        <div className="rail-section">
          <div className="rail-section-head">
            <span className="rail-section-title">
              <FolderOpen size={12} aria-hidden="true" />
              <span>项目工作区</span>
              <span className="rail-count tabular">{projectGroups.length}</span>
            </span>
            {projectGroups.length > 0 && <button type="button" className="rail-icon-btn" title="选择本地项目目录" aria-label="选择本地项目目录"
              disabled={Boolean(pendingTurn) || sessionBusy} onClick={() => setShowProjectBrowser(true)}>
              <FolderPlus size={13} />
            </button>}
          </div>
          {projectGroups.length === 0 ? (
            <button type="button" className="rail-empty-btn" disabled={Boolean(pendingTurn) || sessionBusy}
              onClick={() => setShowProjectBrowser(true)}>
              <FolderPlus size={14} />
              <span>选择本地项目目录</span>
            </button>
          ) : (
            projectGroups.map(group => {
              const collapsed = !query && Boolean(collapsedProjects[group.key])
              const selectedHere = mode === 'workspace' && normalizeWorkspacePath(workspace) === group.key
              return (
                <div className="rail-project" key={group.key}>
                  <div className={'rail-project-row' + (selectedHere ? ' is-active' : '')} title={group.path}>
                    <button type="button" className="rail-project-toggle"
                      aria-expanded={!collapsed}
                      onClick={() => setCollapsedProjects(prev => ({ ...prev, [group.key]: !collapsed }))}>
                      {collapsed ? <ChevronRight size={13} aria-hidden="true" /> : <ChevronDown size={13} aria-hidden="true" />}
                      <FolderOpen size={13} aria-hidden="true" />
                      <span>{group.name}</span>
                    </button>
                    <div className="rail-project-actions">
                      <button type="button" className="rail-icon-btn" title={`在 ${group.name} 新建工作区对话`} aria-label={`在 ${group.name} 新建工作区对话`}
                        disabled={Boolean(pendingTurn) || sessionBusy}
                        onClick={() => requestConversation('workspace', group.path, true)}>
                        <Plus size={13} />
                      </button>
                      {group.pinned && group.sessions.length === 0 && (
                        <button type="button" className="rail-icon-btn" title="从列表移除项目" aria-label={`移除 ${group.name}`}
                          disabled={Boolean(pendingTurn) || sessionBusy}
                          onClick={() => {
                            const remaining = removeWorkspaceFromStorage(group.path)
                            setWorkspaces(remaining)
                            if (normalizeWorkspacePath(workspace) === group.key) {
                              const next = remaining[0]?.path ?? ''
                              if (mode === 'workspace') requestConversation('workspace', next)
                              else setWorkspace(next)
                            }
                          }}>
                          <X size={12} />
                        </button>
                      )}
                    </div>
                  </div>
                  {!collapsed && (
                    <div className="rail-project-sessions">
                      {group.sessions.length === 0 ? (
                        <div className="rail-subempty">点击右侧 + 开始项目会话</div>
                      ) : (
                        group.sessions.map(sessionRow)
                      )}
                    </div>
                  )}
                </div>
              )
            })
          )}
        </div>
      </div>
      <div className="rail-footer">
        <button
          type="button"
          className="btn-ghost-glass rail-archive-entry"
          disabled={Boolean(pendingTurn)}
          onClick={() => { setShowArchived(true); void refreshArchived() }}
        >
          <Archive size={14} aria-hidden="true" />
          <span>已归档会话</span>
          {archivedSessions.length > 0 && <span className="rail-count tabular">{archivedSessions.length}</span>}
        </button>
      </div>
    </aside>

    {renaming && <Sheet title="重命名会话" description="输入新标题。" onClose={() => { if (!sessionBusy) setRenaming(undefined) }}>
      <form className="session-dialog-form" onSubmit={event => {
        event.preventDefault()
        void changeSessionMetadata(renaming.id, { title: renaming.title })
      }}>
        <input aria-label="会话标题" maxLength={100} value={renaming.title}
          onChange={event => setRenaming({ ...renaming, title: event.target.value })} />
        {actionError && <Notice>{actionError}</Notice>}
        <button className="button primary" disabled={sessionBusy || !renaming.title.trim()}>保存</button>
      </form>
    </Sheet>}
    {replay && <Sheet title={replay.editing ? '编辑重发' : '重新生成'} description={mode === 'chat'
      ? '从所选消息继续，当前临时视图会替换后续回复。'
      : '从所选消息之前建立新会话。原会话仍可打开。工作区文件操作沿用当前权限。'}
      onClose={() => { if (!sessionBusy) setReplay(undefined) }}>
      <form className="session-dialog-form" onSubmit={event => { event.preventDefault(); void replayTurn() }}>
        {replay.editing && <textarea aria-label="编辑后的消息" rows={5} maxLength={500_000}
          value={replay.prompt} onChange={event => setReplay({ ...replay, prompt: event.target.value })} />}
        {actionError && <Notice>{actionError}</Notice>}
        <button className="button primary" disabled={sessionBusy || !replay.prompt.trim()}>
          {mode === 'chat' ? '继续' : '创建分支并发送'}
        </button>
      </form>
    </Sheet>}
    {showExport && <Sheet title="导出 Markdown" description="下载当前对话的 Markdown 文件。" onClose={() => setShowExport(false)}>
      <div className="session-dialog-form">
        <label className="export-thinking"><input type="checkbox" checked={exportThinking}
          onChange={event => setExportThinking(event.target.checked)} />包含思考过程</label>
        <button className="button primary" type="button" onClick={downloadConversation}>下载 Markdown</button>
      </div>
    </Sheet>}
    <div className={emptyConversation ? "chat-stage is-empty" : "chat-stage"} ref={stage}>
      <div className="chat-stream-scroll" ref={scroll} aria-label="对话记录" onScroll={event => {
        const { scrollHeight, scrollTop, clientHeight } = event.currentTarget
        pinned.current = scrollHeight - scrollTop - clientHeight < 65
      }}>
        <div className="chat-column">
          {emptyConversation && (
            <div className="chat-empty">
              <MessageSquare size={26} />
              <strong>{mode === 'workspace' ? '从工作区开始' : '今天想聊点什么？'}</strong>
              {mode !== 'workspace' && <span>{mode === 'pi' ? '对话会自动保存到会话历史' : '临时对话不保存历史'}</span>}
              {mode === 'workspace' && <span className="empty-workspace">
                <span className="mono" title={workspace}>{workspace || '尚未选择工作区'}</span> · {permissionLabels[workspacePermission]}
              </span>}
              <div className="chat-suggestions">{(mode === 'workspace' ? workspaceSuggestions : generalSuggestions).map(text => <button key={text} className="btn-soft-glass"
                type="button" onClick={() => { setDraft(text); inputRef.current?.focus() }}>{text}</button>)}</div>
            </div>
          )}

          {[...turns, ...(pendingTurn ? [pendingTurn] : [])].map((turn, index) => (
            <div className="msg-assistant turn-stack" key={`${sessionId}-${index}`}>
              <div className="msg-user">
                <p>{turn.user}</p>
                <Attachments files={turn.attachments} />
                {turn !== pendingTurn && (mode === 'chat' || savedSessionId) && <button
                  type="button" className="icon-button message-edit-btn" aria-label="编辑重发" title="编辑重发"
                  disabled={disabled} onClick={() => openReplay(index, true)}><Pencil size={13} /></button>}
              </div>

              <div className="msg-assistant">
                <div className="actions msg-model-meta">
                  <span className="model-color-dot" style={{ background: modelColor(turn.model) }} />
                  <span className="tabular">{turn.model}</span>
                </div>

                <ThinkingPill thinking={turn.thinking} streaming={turn === pendingTurn && !turn.reply} />
                <ToolRuns tools={turn.tools} onInspect={inspectToolOutput} />

                {turn.reply
                  ? <>
                      <MarkdownMessage
                        content={turn.reply}
                        streaming={turn === pendingTurn}
                        isLatestTurn={pendingTurn ? turn === pendingTurn : index === turns.length - 1}
                        onPreviewDrawer={(title, html, source, kind = 'html') => {
                          setDrawerShowSource(false)
                          setDrawer({
                            title,
                            content: html,
                            source,
                            kind,
                            description: kind === 'mermaid' ? 'Mermaid 矢量图表预览（支持缩放与导出 SVG）' : 'HTML / SVG 沙箱预览',
                          })
                        }}
                      />
                      {turn !== pendingTurn && <ReplyFooter content={turn.reply} timestamp={turn.reply_at}
                        onRegenerate={!disabled && (mode === 'chat' || savedSessionId) ? () => openReplay(index, false) : undefined} />}
                    </>
                  : <div className="msg-prose">{turn.edits?.some(edit => !editOutcomes[edit.id]) ? '等待审批操作…' : '正在推演与生成…'}</div>}

                {turn.edits?.map(proposal => (
                  <EditReview key={proposal.id} proposal={proposal} sessionId={sessionId} gatewayKey={key}
                    result={editOutcomes[proposal.id]} active={turn === pendingTurn} onDecision={recordEditResult} onInspect={inspect}
                    actionTarget={proposal.id === drawerProposalId ? approvalTarget : null} />
                ))}

                <TurnChangeSummary changes={turn.changes} proposals={turn.edits} outcomes={editOutcomes}
                  active={turn === pendingTurn}
                  onReview={turn.turn_id && turn.changes?.length && (!pendingTurn || turn.turn_id===liveCheckpoint) ? () => {
                    setDrawer(undefined); setCheckpointPath(undefined); setCheckpointId(turn.turn_id)
                  } : undefined}
                  onFile={(path, checkpoint, proposal) => {
                    if (checkpoint && turn.turn_id && (turn !== pendingTurn || turn.turn_id===liveCheckpoint)) {
                      setDrawer(undefined); setCheckpointPath(path); setCheckpointId(turn.turn_id)
                    } else {
                      const content = checkpoint ? turn.changes?.filter(change => change.path === path).map(change => change.diff).join('\\n') : proposal?.diff
                      inspect('Diff 审阅 · ' + path, content || '无逐行差异', proposal?.workspace, checkpoint ? undefined : proposal?.id)
                    }
                  }} />
                {turn.auto_edits?.filter(edit => !edit.turn_id).map(edit => (
                  <AutoEditReview key={edit.undo_id} edit={edit} sessionId={sessionId} gatewayKey={key}
                    active={Boolean(pendingTurn)} onUndo={() => setSessionNotice(`已撤销 ${edit.path} 的修改。`)} onInspect={inspect} />
                ))}
              </div>
            </div>
          ))}

          {turns.length > 0 && <div className="conversation-actions">
            <button type="button" className="btn-ghost-glass" disabled={disabled}
              onClick={() => { setExportThinking(false); setShowExport(true) }}>
              <Download size={14} aria-hidden="true" />导出 Markdown
            </button>
          </div>}
          {mode === 'workspace' && plans.filter(p=>p.session_id===sessionId).map(plan=><PlanCard key={plan.plan_id+'-'+plan.revision} plan={plan} disabled={disabled}
            act={(action,feedback)=>void sendTurn(plan.prompt,[],{id:plan.session_id,previous:turns},{plan,action,feedback})}
            inspect={turns.some(t=>t.turn_id===plan.turn_id && t.changes?.length)?()=>{setCheckpointPath(undefined);setCheckpointId(plan.turn_id)}:undefined}/>)}
          {sessionNotice && <Notice tone="good">{sessionNotice}</Notice>}
          {error && <Notice>{typeof error === 'string' ? error : error.message}
            {error instanceof APIError && error.status === 401 && <> · <GatewayKeyLink onNavigate={onNavigate} /></>}
            <ToolRuns tools={failedTools} onInspect={inspectToolOutput} /></Notice>}
        </div>
      </div>

      <form className={'composer-dock' + (paramsOpen || modelOpen ? ' has-popup' : '')} ref={dock} onSubmit={event => { event.preventDefault(); void send() }}>
        {mode==='workspace' && <RoleControls multi={multi} setMulti={setMulti} approval={approval} setApproval={setApproval} roles={selectedRoles} update={setRoles} options={roleOptions} disabled={disabled}/>}
        <div className="composer-modes">
          <SegmentedTabs ariaLabel="运行模式" options={modeOptions} value={mode}
            onChange={next => requestConversation(next)} disabled={disabled} compact />
        </div>
        <div className={'glass-island glass-specular composer-shell' + (pendingTurn ? ' is-working' : '')}>
          {mode === 'workspace' && (
            <WorkspaceControls
              workspaces={workspaces}
              selected={workspace}
              onSelect={path => requestConversation('workspace', path)}
              onAdd={item => {
                mergeWorkspace(item)
                requestConversation('workspace', item.path)
              }}
              permission={workspacePermission}
              setPermission={setWorkspacePermission}
              gatewayKey={key}
              disabled={Boolean(pendingTurn) || sessionBusy}
            />
          )}

          {!pendingTurn && <Attachments files={attachments} remove={id => setAttachments(previous => previous.filter(file => file.id !== id))} />}

          <textarea
            className="composer-input"
            ref={inputRef}
            aria-label="消息"
            rows={1}
            placeholder="输入开发指令或消息，Enter 发送，Shift+Enter 换行，或粘贴截图..."
            value={draft}
            disabled={Boolean(pendingTurn)}
            onChange={event => setDraft(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                event.preventDefault()
                void send()
              }
            }}
            onPaste={event => {
              const files = Array.from(event.clipboardData.files)
              if (!files.length) return
              if (!event.clipboardData.getData('text/plain')) event.preventDefault()
              void addAttachments(files)
            }}
          />

          <input ref={attachmentInput} type="file" accept={attachmentAccept} multiple hidden onChange={event => {
            const files = Array.from(event.currentTarget.files ?? [])
            event.currentTarget.value = ''
            void addAttachments(files)
          }} />

          <div className="composer-toolbar">
            <div className="composer-tools">
              <ModelCombobox inventory={inventory} model={model} setModel={value => { setModel(value); setEffort('') }}
                disabled={disabled} open={modelOpen} onOpenChange={open => { setModelOpen(open); if (open) setParamsOpen(false) }} />
              <div className="composer-params" ref={parameterRef}>
                <button type="button" className="btn-ghost-glass" disabled={disabled} aria-expanded={paramsOpen} aria-haspopup="dialog"
                  onClick={() => { setParamsOpen(open => !open); setModelOpen(false) }}>
                  <SlidersHorizontal size={14} /><span>参数</span>
                </button>
                {paramsOpen && <div className="glass-popover composer-param-panel" role="dialog" aria-label="对话参数">
                  <div className="field">推理强度
                    <GlassSelect ariaLabel="推理强度" value={reasoning_effort ?? ''} disabled={!efforts.length}
                      options={[{ value: '', label: '默认' }, ...efforts.map(value => ({ value, label: effortLabels[value] ?? value }))]}
                      onChange={setEffort} />
                    {!efforts.length && <span className="micro">当前模型仅支持默认设置</span>}
                  </div>
                  {mode === 'workspace' && <div className="mcp-choices">
                    <strong>本会话 MCP 服务</strong>
                    {mcpError && <span className="micro">{mcpError}</span>}
                    {!mcp && !mcpError && <span className="micro">正在读取…</span>}
                    {mcp && !mcp.servers.some(server => server.enabled) && <span className="micro">暂无已启用服务。<button type="button" className="btn-ghost-glass"
                      onClick={() => onNavigate?.('/model-settings?tab=mcp')}>管理 MCP</button></span>}
                    {mcp?.servers.filter(server => server.enabled).map(server => {
                      const selected = mcpSelection[sessionId] ?? (mcp.read_only ? mcp.servers.filter(item => item.enabled).map(item => item.name) : [])
                      return <label key={server.name} title="启用后，调用仍需逐次审批">
                        <input type="checkbox" checked={selected.includes(server.name)} onChange={event => {
                          const next = event.target.checked ? [...selected, server.name] : selected.filter(name => name !== server.name)
                          setMcpSelection(current => {
                            const entries = Object.entries(current).filter(([id]) => id !== sessionId)
                            return Object.fromEntries([...entries, [sessionId, next] as const].slice(-50))
                          })
                        }} />
                        <span>{server.name}</span>
                      </label>
                    })}
                  </div>}
                </div>}
              </div>
            </div>

            <div className="composer-model">
              {Boolean(contextTokens) && (
                <span className="micro tabular" title="当前上下文估算 Token">{contextTokens.toLocaleString()} tok</span>
              )}
              {mode !== 'chat' && savedSessionId && contextTokens >= 4000 && (
                <button type="button" className="icon-button" aria-label="手动压缩上下文" title="手动压缩上下文" disabled={!model || Boolean(pendingTurn) || sessionBusy}
                  onClick={() => void sessionAction(async () => {
                    await api(`/v1/agent/sessions/${savedSessionId}/compact`, { method: 'POST', headers: chatHeaders(key), body: JSON.stringify({ model }), signal: AbortSignal.timeout(125000) })
                    const session = await api<AgentSession>(`/v1/agent/sessions/${savedSessionId}`, { headers: chatHeaders(key) })
                    setContextTokens(session.estimated_context_tokens)
                    setSessionNotice('上下文已手动压缩，历史记录保留在会话文件中。')
                  })}>
                  <Minimize2 size={15} />
                </button>
              )}
              <button type="button" className="icon-button" aria-label="添加文件或图片" title="添加文件或图片"
                disabled={Boolean(pendingTurn) || loadingAttachments || attachments.length >= attachmentLimit}
                onClick={() => attachmentInput.current?.click()}><Paperclip size={16} /></button>

              {pendingTurn
                ? <button type="button" className="btn-liquid-primary composer-send-btn" aria-label="停止生成" title="停止生成 (Ctrl+.)" onClick={() => controller.current?.abort()}>
                    <Square size={13} fill="currentColor" />
                  </button>
                : <button type="submit" className="btn-liquid-primary composer-send-btn" disabled={!canSend} aria-label="发送" title="发送">
                    <ArrowUp size={16} />
                  </button>}
            </div>
          </div>
        </div>
      </form>
      {pendingArchive && !archiveDismissed && <div className="undo-toast glass-island" role="status">
        <span>已归档「{pendingArchive.session.title || pendingArchive.session.model}」</span>
        <button type="button" className="btn-soft-glass" onClick={undoArchive}>撤销</button>
        <button type="button" className="icon-button" aria-label="关闭归档提示" onClick={() => setArchiveDismissed(true)}><X size={14} /></button>
      </div>}
    </div>

    <AlertDialog.Root open={Boolean(confirmReset)} onOpenChange={open => { if (!open) setConfirmReset(undefined) }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="overlay" />
        <AlertDialog.Content className="modal">
          <AlertDialog.Title>{confirmReset?.label}？</AlertDialog.Title>
          <AlertDialog.Description>当前临时直连有 {turns.length} 轮对话及可能的草稿或附件。继续会清空未保存的内容。</AlertDialog.Description>
          <div className="modal-actions">
            <AlertDialog.Cancel className="button">取消</AlertDialog.Cancel>
            <AlertDialog.Action className="button danger-filled" onClick={() => confirmReset?.run()}>确认继续</AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>

    {showProjectBrowser && (
      <WorkspaceBrowserSheet
        gatewayKey={key}
        initialDir={workspace}
        onSelect={picked => {
          mergeWorkspace(picked)
          requestConversation('workspace', picked.path)
        }}
        onClose={() => setShowProjectBrowser(false)}
      />
    )}

    {showArchived && (
      <Sheet
        className="is-archived"
        title="已归档会话"
        description="归档记录保存在本机 data/agent_sessions/archived/，可恢复到活跃列表或彻底清理。"
        onClose={() => { if (!archivedBusy) setShowArchived(false) }}
      >
        <div className="archived-toolbar">
          <span className="micro tabular">当前显示 {archivedSessions.length} 条已归档会话</span>
          {archivedSessions.length > 0 && (
            <button
              type="button"
              className="btn-soft-glass btn-danger"
              disabled={archivedBusy}
              onClick={() => setConfirmPurge({
                kind: 'visible',
                targets: archivedSessions.map(({ session_id, archive_version }) => ({ session_id, archive_version })),
              })}
            >
              <Trash2 size={14} aria-hidden="true" />
              <span>删除当前列表</span>
            </button>
          )}
        </div>
        {archivedError && <Notice>{archivedError}</Notice>}
        <div className="archived-list" role="region" aria-label="已归档会话列表">
          {archivedSessions.length === 0 ? (
            <div className="empty">暂无已归档会话</div>
          ) : (
            archivedSessions.map(item => (
              <div className="archived-row" key={item.session_id}>
                <div className="archived-info">
                  <div className="archived-title">{item.title || item.model}</div>
                  <div className="archived-meta">
                    {item.workspace && (
                      <span className="archived-ws-tag" title={item.workspace}>
                        {item.workspace.split(/[\\/]/).filter(Boolean).at(-1) || item.workspace}
                      </span>
                    )}
                    <span title={item.model}>
                      {[formatRelativeTime(item.archived_at ?? item.updated_at), item.model.split('/').at(-1)].filter(Boolean).join(' · ')}
                    </span>
                  </div>
                </div>
                <div className="archived-actions">
                  <button
                    type="button"
                    className="btn-soft-glass"
                    disabled={archivedBusy || Boolean(pendingTurn) || sessionBusy}
                    onClick={() => void restoreArchived(item.session_id)}
                  >
                    <RotateCcw size={13} aria-hidden="true" />
                    <span>恢复</span>
                  </button>
                  <button
                    type="button"
                    className="btn-ghost-glass btn-danger-text"
                    disabled={archivedBusy}
                    aria-label={`彻底删除 ${item.title || item.model}`}
                    onClick={() => setConfirmPurge({ kind: 'one', session: item })}
                  >
                    <Trash2 size={13} aria-hidden="true" />
                    <span>删除</span>
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </Sheet>
    )}

    <AlertDialog.Root open={Boolean(confirmPurge)} onOpenChange={open => { if (!open && !archivedBusy) setConfirmPurge(undefined) }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="overlay confirm-top-overlay" />
        <AlertDialog.Content className="modal confirm-top-modal">
          <AlertDialog.Title>
            {confirmPurge?.kind === 'visible' ? '彻底删除当前列表中的归档会话？' : '彻底删除这条归档会话？'}
          </AlertDialog.Title>
          <AlertDialog.Description>
            {confirmPurge?.kind === 'visible'
              ? `将永久删除打开确认框时列表中的 ${confirmPurge.targets.length} 条归档会话。删除后不可恢复。`
              : `将永久删除「${confirmPurge?.session.title || confirmPurge?.session.model || ''}」的本地 .jsonl 记录，删除后不可恢复。`}
          </AlertDialog.Description>
          <div className="modal-actions">
            <AlertDialog.Cancel className="button" disabled={archivedBusy}>取消</AlertDialog.Cancel>
            <AlertDialog.Action
              className="button danger-filled"
              disabled={archivedBusy}
              onClick={event => {
                event.preventDefault()
                if (confirmPurge?.kind === 'visible') void purgeVisibleArchived(confirmPurge.targets)
                else if (confirmPurge?.kind === 'one') void purgeArchived(confirmPurge.session.session_id)
              }}
            >
              {archivedBusy ? '处理中…' : '确认彻底删除'}
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>

    {selectedCheckpoint?.turn_id && selectedCheckpoint.changes && (
      <CheckpointReview changes={selectedCheckpoint.changes} turnId={selectedCheckpoint.turn_id} focusPath={checkpointPath}
        sessionId={sessionId} gatewayKey={key} active={Boolean(pendingTurn && selectedCheckpoint.turn_id!==liveCheckpoint) || sessionBusy}
        onClose={() => setCheckpointId(undefined)} onRollback={ids => {
          const applied = new Set(ids)
          if (checkpointId===liveCheckpoint) {
            ids.forEach(id=>liveUndone.current.add(id))
            setPendingTurn(previous=>previous && {...previous, changes:previous.changes?.map(c=>applied.has(c.undo_id)?{...c,undone:true}:c)})
          }
          setTurns(previous => previous.map(turn => turn.turn_id === selectedCheckpoint.turn_id
            ? { ...turn, changes: turn.changes?.map(change => applied.has(change.undo_id) ? { ...change, undone: true } : change) }
            : turn))
          setSessionNotice('已回滚所选改动。')
        }} />
    )}
    {drawer && (
      <Sheet size={drawer.kind === 'output' && drawer.content.length < 1200 && drawer.content.split('\n').length < 20 ? 'sm' : 'lg'}
        className={drawer.kind === 'diff' || drawer.kind === 'output' ? 'is-diff' : 'is-preview'} title={drawer.title} description={drawer.description || '按需审阅抽屉'} onClose={() => setDrawer(undefined)}>
        {drawer.kind === 'html' || drawer.kind === 'mermaid' ? (
          <div className={drawer.kind === 'mermaid' ? 'drawer-mermaid-body' : undefined}>
            <div className="md-code-actions drawer-code-actions">
              <button
                type="button"
                className={'md-code-tab' + (!drawerShowSource ? ' is-active' : '')}
                onClick={() => setDrawerShowSource(false)}
              >
                <Eye size={13} aria-hidden="true" />
                <span>{drawer.kind === 'mermaid' ? '图表' : '实时渲染'}</span>
              </button>
              <button
                type="button"
                className={'md-code-tab' + (drawerShowSource ? ' is-active' : '')}
                onClick={() => setDrawerShowSource(true)}
              >
                <Code2 size={13} aria-hidden="true" />
                <span>源码</span>
              </button>
            </div>
            {drawerShowSource ? (
              <div className="md-code-block drawer-code-source">
                <pre className="md-pre"><code>{drawer.source ?? drawer.content}</code></pre>
              </div>
            ) : drawer.kind === 'mermaid' ? (
              <MermaidDiagram code={drawer.source ?? drawer.content} drawer />
            ) : (
              <SandboxPreview title={drawer.title} document={drawer.content} drawer />
            )}
          </div>
        ) : (
          <>
            <div className="drawer-diff-content"><DiffBlock content={drawer.content} interactive={drawer.kind === 'diff'} /></div>
            {drawerPending && <div className="drawer-approval" ref={setApprovalTarget} />}
            {drawerResult && <div className="drawer-approval"><Notice tone="good">
              {editOutcomeLabels[drawerResult.status] || drawerResult.message || '审批已处理'}
            </Notice></div>}
          </>
        )}
      </Sheet>
    )}
  </div>
}
