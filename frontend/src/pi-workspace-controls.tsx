import { ArrowUp, Check, ChevronRight, FileEdit, FolderOpen, Pencil, Search, ShieldAlert, Terminal } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { api, message } from './api'
import { chatHeaders } from './model-controls'
import { Badge, DiffBlock, diffCounts, fileDiff, GlassSelect, Notice, SegmentedTabs, Sheet } from './ui'

export type Workspace = { name: string; path: string; instructions_file?: string | null }
export type WorkspacePermission = 'read_only' | 'ask' | 'auto_edit'
export type EditProposal = {
  id: string; path?: string; workspace: string; diff?: string
  operation?: 'edit' | 'create' | 'delete' | 'command' | 'mcp'
  risk?: 'write' | 'network'
  size?: number; removed_lines?: number; timeout_seconds?: number; command?: string; suggested_prefix?: string | null
}
export type EditResult = { id: string; status: string; message?: string }
export type AutoEdit = { undo_id: string; path: string; diff?: string; operation?: string; undone?: boolean; status?: string; turn_id?: string }
export type CheckpointChange = AutoEdit & { turn_id?: string }

type BrowseRoot = { name: string; path: string }
type BrowseEntry = { name: string; path: string; is_repo: boolean }
type BrowsePayload = {
  path: string; name: string; parent: string | null; instructions_file?: string | null
  roots: BrowseRoot[]; shortcuts: BrowseRoot[]; entries: BrowseEntry[]
}

const storageKey = 'prism.pi-workspaces'

export function normalizeWorkspacePath(path: string): string {
  let normalized = path.trim().replace(/[\\/]+$/, '')
  if (/^[A-Za-z]:$/.test(normalized)) normalized += '\\'
  if (/^[A-Za-z]:/.test(normalized)) normalized = normalized.toLowerCase()
  return normalized
}

export function savedWorkspaces(): Workspace[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(storageKey) || '[]')
    if (!Array.isArray(value)) return []
    const seen = new Set<string>()
    const items: Workspace[] = []
    for (const item of value) {
      if (typeof item?.name !== 'string' || typeof item?.path !== 'string') continue
      const key = normalizeWorkspacePath(item.path)
      if (!key || seen.has(key)) continue
      seen.add(key)
      items.push(item as Workspace)
    }
    return items
  } catch { return [] }
}

export function saveWorkspaceToStorage(workspace: Workspace): Workspace[] {
  const key = normalizeWorkspacePath(workspace.path)
  const next = [workspace, ...savedWorkspaces().filter(item => normalizeWorkspacePath(item.path) !== key)].slice(0, 15)
  try {
    localStorage.setItem(storageKey, JSON.stringify(next))
  } catch { /* Keep the workspace active in memory for the current session. */ }
  return next
}

export function removeWorkspaceFromStorage(path: string): Workspace[] {
  const key = normalizeWorkspacePath(path)
  const next = savedWorkspaces().filter(item => normalizeWorkspacePath(item.path) !== key)
  try {
    localStorage.setItem(storageKey, JSON.stringify(next))
  } catch { /* Ignore storage quota errors when removing an entry. */ }
  return next
}

export function WorkspaceBrowserSheet({
  gatewayKey, initialDir, onSelect, onClose,
}: {
  gatewayKey: string; initialDir?: string
  onSelect: (workspace: Workspace) => void; onClose: () => void
}) {
  const [data, setData] = useState<BrowsePayload>()
  const [pathInput, setPathInput] = useState(initialDir || '')
  const [filter, setFilter] = useState('')
  const [loading, setLoading] = useState(true)
  const [selecting, setSelecting] = useState(false)
  const [error, setError] = useState('')
  const [editingPath, setEditingPath] = useState(false)
  const [activePath, setActivePath] = useState('')
  const rows = useRef<HTMLDivElement>(null)
  const [recent] = useState(() => savedWorkspaces().slice(0, 3))
  const loadGen = useRef(0)
  const picking = useRef(false)

  async function browse(targetPath: string, allowDefaultFallback = false) {
    const gen = ++loadGen.current
    setLoading(true)
    setError('')
    try {
      const query = targetPath ? `?path=${encodeURIComponent(targetPath)}` : ''
      const payload = await api<BrowsePayload>(`/local/pi-workspace/browse${query}`, { headers: chatHeaders(gatewayKey) })
      if (loadGen.current !== gen) return
      setData(payload)
      setPathInput(payload.path)
      setFilter('')
      setActivePath('')
      setEditingPath(false)
    } catch (reason) {
      if (loadGen.current !== gen) return
      if (allowDefaultFallback && targetPath) {
        void browse('', false)
        return
      }
      setError(message(reason))
    } finally {
      if (loadGen.current === gen) setLoading(false)
    }
  }

  useEffect(() => {
    void browse(initialDir?.trim() || '', true)
  }, [initialDir, gatewayKey])

  async function choose(targetPath: string) {
    const clean = targetPath.trim()
    if (!clean || picking.current) return
    picking.current = true
    setSelecting(true)
    setError('')
    try {
      const workspace = await api<Workspace>('/v1/agent/workspace', {
        method: 'POST', headers: chatHeaders(gatewayKey), body: JSON.stringify({ path: clean }),
      })
      saveWorkspaceToStorage(workspace)
      onSelect(workspace)
      onClose()
    } catch (reason) {
      setError(message(reason))
    } finally {
      picking.current = false
      setSelecting(false)
    }
  }

  const filteredEntries = useMemo(() => {
    if (!data) return []
    const needle = filter.trim().toLowerCase()
    if (!needle) return data.entries
    return data.entries.filter(item => item.name.toLowerCase().includes(needle))
  }, [data, filter])

  const path = data?.path || pathInput
  const separator = path.includes('\\') ? '\\' : '/'
  const prefix = path.startsWith('\\\\') ? '\\\\' : path.startsWith('/') ? '/' : ''
  const segments = path.slice(prefix.length).split(/[\\/]+/).filter(Boolean)
  const targets = [...(data?.parent ? [data.parent] : []), ...filteredEntries.map(item => item.path)]
  const controlsDisabled = loading || selecting

  return (
    <Sheet
      className="is-browser"
      title="选择本地工作区目录"
      description="点击文件夹进入下一级，或直接选定任意本地项目目录。"
      onClose={() => { if (!selecting) onClose() }}
    >
      <div className="folder-browser" onKeyDown={event => {
        if (controlsDisabled || event.nativeEvent.isComposing || event.keyCode === 229) return
        if (event.ctrlKey && event.key === 'Enter' && path) {
          event.preventDefault()
          void choose(path)
          return
        }
        if ((event.target as Element).closest('input,textarea,[contenteditable="true"]')) return
        if (event.key === 'Backspace' && data?.parent) {
          event.preventDefault()
          void browse(data.parent)
        } else if ((event.key === 'ArrowUp' || event.key === 'ArrowDown') && targets.length) {
          event.preventDefault()
          const current = targets.indexOf(activePath)
          const index = current < 0 ? (event.key === 'ArrowDown' ? 0 : targets.length - 1) :
            Math.max(0, Math.min(targets.length - 1, current + (event.key === 'ArrowDown' ? 1 : -1)))
          setActivePath(targets[index])
          rows.current?.querySelectorAll<HTMLButtonElement>('.folder-browser-enter')[index]?.focus()
        } else if ((event.key === 'ArrowRight' || event.key === 'Enter' && event.target === rows.current) && activePath) {
          event.preventDefault()
          void browse(activePath)
        }
      }}>
        {recent.length > 0 && <div className="folder-chips folder-recent"><span className="micro">最近使用</span>
          {recent.map(item => <button key={item.path} type="button" className="chip" title={`直接选择 ${item.path}`}
            disabled={controlsDisabled} onClick={() => void choose(item.path)}>{item.name}</button>)}
        </div>}
        {data && (
          <div className="folder-quick-paths"><div className="folder-chips" aria-label="盘符">
            {data.roots.map(root => (
              <button key={root.path} type="button" className="chip" disabled={loading || selecting}
                onClick={() => void browse(root.path)}>
                {root.name}
              </button>
            ))}
            </div><div className="folder-chips" aria-label="常用位置">{data.shortcuts.map(item => (
              <button key={item.path} type="button" className="chip" disabled={loading || selecting} title={item.path}
                onClick={() => void browse(item.path)}>
                {item.name}
              </button>
            ))}</div>
          </div>
        )}

        {editingPath ? <form className="folder-path-bar" onSubmit={event => { event.preventDefault(); void browse(pathInput.trim()) }}>
          <input
            aria-label="当前路径"
            autoFocus
            value={pathInput}
            disabled={loading || selecting}
            placeholder="输入本机绝对路径，如 D:\Project"
            onChange={event => setPathInput(event.target.value)}
          />
          <button type="submit" className="btn-soft-glass" disabled={loading || selecting || !pathInput.trim()}>
            跳转
          </button>
        </form> : <div className="folder-path-bar">
          <nav className="folder-breadcrumbs mono" aria-label="当前目录">
            {prefix === '/' && <button type="button" disabled={controlsDisabled} onClick={() => void browse('/')}>/</button>}
            {segments.map((segment, index) => {
              const part = prefix + segments.slice(0, index + 1).join(separator)
              const targetPath = /^[A-Za-z]:$/.test(part) ? part + separator : part
              return <span key={targetPath}><button type="button" title={targetPath} disabled={controlsDisabled}
                aria-current={index === segments.length - 1 ? 'location' : undefined}
                onClick={() => void browse(targetPath)}>{segment}</button>{index < segments.length - 1 && <ChevronRight size={12} />}</span>
            })}
          </nav>
          <button type="button" className="icon-button" aria-label="编辑路径" title="编辑路径" disabled={controlsDisabled}
            onClick={() => setEditingPath(true)}><Pencil size={14} /></button>
        </div>}

        <label className="search">
          <Search size={14} aria-hidden="true" />
          <input
            type="search"
            aria-label="筛选子文件夹"
            placeholder="筛选当前目录下的子文件夹…"
            value={filter}
            disabled={loading || selecting}
            onChange={event => { setFilter(event.target.value); setActivePath('') }}
          />
        </label>

        {error && <Notice>{error}</Notice>}

        <div ref={rows} className="folder-browser-list" role="region" aria-label="目录列表" tabIndex={0}>
          {loading && !data ? (
            <div className="empty">正在读取本地目录…</div>
          ) : (
            <>
              {data?.parent && (
                <div className={'folder-browser-row' + (activePath === data.parent ? ' is-highlighted' : '')}>
                  <button type="button" className="folder-browser-enter" disabled={loading || selecting}
                    onFocus={() => setActivePath(data.parent || '')}
                    onClick={() => void browse(data.parent || '')}>
                    <ArrowUp size={14} aria-hidden="true" />
                    <span>.. 返回上级</span>
                  </button>
                </div>
              )}
              {filteredEntries.length === 0 ? (
                <div className="empty">{filter ? '没有匹配的子文件夹' : '当前目录下没有子文件夹'}</div>
              ) : (
                filteredEntries.map(entry => (
                  <div className={'folder-browser-row' + (activePath === entry.path ? ' is-highlighted' : '')} key={entry.path} title={entry.path}>
                    <button type="button" className="folder-browser-enter" disabled={loading || selecting}
                      onFocus={() => setActivePath(entry.path)}
                      onClick={() => void browse(entry.path)}>
                      <FolderOpen size={14} aria-hidden="true" />
                      <span className="folder-entry-name">{entry.name}</span>
                      {entry.is_repo && <span className="folder-repo-tag">Git</span>}
                      <ChevronRight size={13} className="folder-entry-chevron" aria-hidden="true" />
                    </button>
                    <button type="button" className="btn-ghost-glass folder-select" disabled={loading || selecting}
                      onClick={() => void choose(entry.path)}>
                      选择
                    </button>
                  </div>
                ))
              )}
            </>
          )}
        </div>

        <div className="folder-browser-footer">
          <div className="folder-current-path" title={data?.path || pathInput}>
            <span className="micro">当前目录：</span>
            <code>{data?.path || pathInput || '—'}</code>
          </div>
          <button
            type="button"
            className="btn-liquid-primary btn-sm"
            disabled={controlsDisabled || !path}
            onClick={() => void choose(data?.path || pathInput.trim())}
          >
            <Check size={14} aria-hidden="true" />
            <span>{selecting ? '正在添加…' : '选择当前目录'}</span>
          </button>
        </div>
      </div>
    </Sheet>
  )
}

const permOptions = [
  { value: 'read_only', label: '只读', title: '允许查看工作区文件，禁止修改。' },
  { value: 'ask', label: '询问', title: '修改工作区文件前请求批准。' },
  { value: 'auto_edit', label: '自动', title: '允许自动新建和修改工作区文件。移到回收站等高风险操作仍需批准。' },
] as const

export function WorkspaceControls({ workspaces, selected, onSelect, onAdd, permission, setPermission, gatewayKey, disabled }: {
  workspaces: Workspace[]; selected: string; onSelect: (path: string) => void; onAdd: (workspace: Workspace) => void
  permission: WorkspacePermission; setPermission: (permission: WorkspacePermission) => void
  gatewayKey: string; disabled: boolean
}) {
  const [showBrowser, setShowBrowser] = useState(false)
  const instructions = workspaces.find(workspace => normalizeWorkspacePath(workspace.path) === normalizeWorkspacePath(selected))?.instructions_file

  return <div className="composer-toolbar workspace-toolbar">
    <div className="composer-tools">
      <div className="model-select-wrap">
        <FolderOpen size={14} aria-hidden="true" />
        <GlassSelect ariaLabel="工作区" disabled={disabled} value={selected} placeholder="选择工作区"
          emptyText="还没有工作区" footerAction={{ label: '添加目录…', onClick: () => setShowBrowser(true) }}
          direction="up" compact onChange={onSelect} options={workspaces.map(item => ({ value: item.path, label: item.name }))} />
      </div>
      {!selected && <span className="micro workspace-selection-hint">请选择工作区后再发送</span>}
      {instructions && <span className="micro" title={`已加载项目规范：${instructions}`}>{instructions}</span>}
    </div>

    <div className="workspace-permissions" data-permission={permission}>
      <SegmentedTabs
        compact
        ariaLabel="工作区权限"
        options={permOptions}
        value={permission}
        onChange={setPermission}
        disabled={disabled || !selected}
      />
    </div>

    {showBrowser && (
      <WorkspaceBrowserSheet
        gatewayKey={gatewayKey}
        initialDir={selected}
        onSelect={onAdd}
        onClose={() => setShowBrowser(false)}
      />
    )}
  </div>
}

function classifyRisk(proposal: EditProposal): 'read' | 'write' | 'network' | 'destructive' {
  if (proposal.operation === 'delete') return 'destructive'
  if (proposal.operation === 'mcp') return proposal.risk === 'network' ? 'network' : 'write'
  if (proposal.operation === 'command') {
    const cmd = (proposal.command || '').toLowerCase()
    if (/\b(rm|del|erase|rmdir|rd|remove-item|format|format-volume|diskpart|shred|wipefs|unlink|truncate|drop|sudo|taskkill|stop-process)\b|git\s+(clean|reset\s+--hard|push\b[^\r\n]*--force)|\b(reg\s+delete|kill\s+-9|dd\s+.*\bof=)/.test(cmd)) return 'destructive'
    if (/\b(curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|ssh|scp)\b/.test(cmd)) return 'network'
    if (!/[;&|><`$\r\n]/.test(cmd) && /^(?:pwd|ls|dir|cat|type|get-content|get-childitem|git\s+(?:status|log|diff|show))\b/.test(cmd.trim())) return 'read'
    return 'write'
  }
  return 'write'
}

function formatCountdown(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

export function EditReview({ proposal, result, active, sessionId, gatewayKey, onDecision, onInspect, actionTarget }: {
  proposal: EditProposal; result?: EditResult; active: boolean; sessionId: string
  gatewayKey: string; onDecision: (result: EditResult) => void
  onInspect?: (title: string, content: string, description?: string, proposalId?: string) => void
  actionTarget?: HTMLElement | null
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirmStep, setConfirmStep] = useState(false)
  const [remaining, setRemaining] = useState<number>(() => proposal.timeout_seconds ?? 600)
  const deadline = useRef(proposal.timeout_seconds ? Date.now() + proposal.timeout_seconds * 1000 : null)
  const deciding = useRef(false)
  const risk = classifyRisk(proposal)

  useEffect(() => {
    deadline.current = proposal.timeout_seconds ? Date.now() + proposal.timeout_seconds * 1000 : null
    setRemaining(proposal.timeout_seconds ?? 600)
  }, [proposal.id, proposal.timeout_seconds])

  useEffect(() => {
    if (!active || result || !proposal.timeout_seconds) return
    const update = () => setRemaining(Math.max(0, Math.ceil(((deadline.current ?? Date.now()) - Date.now()) / 1000)))
    update()
    const timer = window.setInterval(update, 250)
    return () => window.clearInterval(timer)
  }, [active, result, proposal.timeout_seconds])

  async function decide(approve: boolean, allowPrefix = false) {
    if (deciding.current || !active || result || (approve && deadline.current !== null && Date.now() >= deadline.current)) return
    if (approve && risk === 'destructive' && !confirmStep) {
      setConfirmStep(true)
      return
    }
    deciding.current = true
    setBusy(true)
    setError('')
    try {
      const outcome = await api<{ status: string }>(`/v1/agent/changes/${proposal.id}`, {
        method: 'POST', headers: chatHeaders(gatewayKey), signal: AbortSignal.timeout(195000),
        body: JSON.stringify({ session_id: sessionId, approve, allow_prefix: allowPrefix }),
      })
      onDecision({ id: proposal.id, status: outcome.status })
    } catch (reason) {
      setError(message(reason))
    } finally {
      deciding.current = false
      setBusy(false)
    }
  }

  const deleting = proposal.operation === 'delete'
  const mcp = proposal.operation === 'mcp'
  const command = proposal.operation === 'command' || mcp
  const inspection = fileDiff(proposal.diff, proposal.operation) || proposal.command || (deleting ? proposal.path : '')
  const inspectTitle = proposal.diff ? 'Diff 审阅' : mcp ? 'MCP 工具审阅' : command ? '命令审阅' : '删除审阅'
  const pendingTitle = mcp ? '等待 MCP 工具审批' : command ? '等待命令执行审批' : deleting ? '等待删除文件审批' : proposal.operation === 'create' ? '等待新建文件审批' : '等待修改文件审批'
  const labels: Record<string, string> = {
    applied: '已写入', recycled: '已移到回收站', rejected: '已拒绝', expired: '审批已过期',
    failed: '操作失败', conflict: '文件已变化', cancelled: '审批已取消', executed: '命令已执行', approved: '已批准',
  }

  if (result || !active) {
    const label = result ? labels[result.status] ?? '审批已结束' : '回合已结束，未收到审批结果'
    const okStatus = result?.status === 'applied' || result?.status === 'executed' || result?.status === 'approved' || result?.status === 'recycled'
    const badStatus = result?.status === 'rejected' || result?.status === 'failed' || result?.status === 'conflict'
    return <div className="micro-pill-wrap">
      <div className="tool-pill">
        <span className="tool-pill-trigger is-static">
          <span className={'tool-state-dot' + (badStatus ? ' is-danger' : okStatus ? '' : ' is-warn')} />
          <span>{label} · {proposal.path || proposal.command}</span>
        </span>
        {inspection && onInspect && (
          <div className="tool-pill-actions">
            <button type="button" className="btn-ghost-glass"
              onClick={() => onInspect(`${inspectTitle} · ${proposal.path || '操作'}`, inspection, proposal.workspace, proposal.id)}>
              查看详情
            </button>
          </div>
        )}
      </div>
      {result?.message && <Notice>{result.message}</Notice>}
    </div>
  }

  const expired = Boolean(proposal.timeout_seconds) && remaining === 0
  const urgent = Boolean(proposal.timeout_seconds) && !expired && remaining <= 30
  const dotCls = risk === 'destructive' ? 'bad' : 'warn'
  const countdown = proposal.timeout_seconds ? <span className={'tabular approval-timer' + (urgent ? ' is-countdown-urgent' : '')}>{formatCountdown(remaining)}</span> : null
  const title = expired ? '审批已超时' : busy ? '正在处理审批…' : pendingTitle
  const openDiff = () => onInspect?.(`${inspectTitle} · ${proposal.path || '操作'}`, inspection || '', proposal.workspace, proposal.id)
  const diff = proposal.diff ? fileDiff(proposal.diff, proposal.operation).split('\n') : []
  const actions = <>
    {error && <Notice>{error}</Notice>}
    <div className="approval-actions">
      <button type="button" disabled={busy || expired}
        className={confirmStep ? 'button danger-filled' : 'btn-soft-glass'}
        onClick={() => void decide(true)}>
        {confirmStep ? '确认执行高危操作' : command ? '仅本次允许' : deleting ? '允许移到回收站' : '批准写入'}
      </button>
      {confirmStep && <button type="button" className="btn-ghost-glass" disabled={busy} onClick={() => setConfirmStep(false)}>取消确认</button>}
      {command && !mcp && proposal.suggested_prefix && risk !== 'destructive' && (
        <button type="button" className="btn-soft-glass" disabled={busy || expired} onClick={() => void decide(true, true)}>
          本会话允许 {proposal.suggested_prefix}
        </button>
      )}
      <button type="button" className="btn-soft-glass btn-danger" disabled={busy} onClick={() => void decide(false)}>拒绝</button>
    </div>
  </>
  const stateClass = 'approval-card' + (urgent ? ' is-urgent' : '')
  const riskLabel = { read: '只读', write: '写入', network: '网络访问', destructive: '破坏性操作' }[risk]
  return <div className={'glass-island glass-specular ' + stateClass} data-risk={risk}>
    <div className="approval-head">
      <div className="approval-title">
        {risk === 'destructive' ? <ShieldAlert size={15} className="bad" /> : command ? <Terminal size={15} /> : <FileEdit size={15} />}
        <span className={'live-dot ' + dotCls} />
        <span>{title}</span>
      </div>
      <div className="approval-meta">
        <span>{proposal.workspace}</span>
        {inspection && onInspect && (
          <button type="button" className="btn-ghost-glass"
            onClick={openDiff}>
            抽屉查看
          </button>
        )}
        {countdown}
      </div>
    </div>

    {deleting
      ? <div className="approval-cmd">{proposal.path} · {proposal.size ?? 0} 字节（批准后移到系统回收站）</div>
      : command ? <div className="approval-cmd">{proposal.command}</div> : diff.length > 0 && <>
        <DiffBlock content={diff.slice(0, 12).join('\n')} interactive />
        {diff.length > 12 && onInspect && <button type="button" className="btn-ghost-glass" onClick={openDiff}>
          展开抽屉查看全部（共 {diff.length} 行）
        </button>}
      </>}

    {mcp
      ? <div className="micro">本机 MCP 服务会接收上方参数。本次审批仅批准这一次调用。</div>
      : command && <div className="micro">命令在本机以代理进程的权限运行。{risk === 'destructive' ? '检测到破坏性命令，已降级允许按钮并需二次确认。' : ''}</div>}
    {actionTarget ? createPortal(<div className={stateClass} data-risk={risk}>
      <div className="approval-head"><strong>{title} · {riskLabel}</strong>{countdown}</div>{actions}
    </div>, actionTarget) : actions}
  </div>
}

export function AutoEditReview({ edit, sessionId, gatewayKey, active, onUndo, onInspect }: {
  edit: AutoEdit; sessionId: string; gatewayKey: string; active: boolean; onUndo: () => void
  onInspect?: (title: string, content: string) => void
}) {
  const [undone, setUndone] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const isUndone = Boolean(edit.undone || undone)

  async function undo() {
    if (busy || active || isUndone) return
    setBusy(true)
    setError('')
    try {
      await api(`/v1/agent/undo/${edit.undo_id}`, {
        method: 'POST', headers: chatHeaders(gatewayKey), body: JSON.stringify({ session_id: sessionId }),
      })
      setUndone(true)
      onUndo()
    } catch (reason) { setError(message(reason)) }
    finally { setBusy(false) }
  }

  return <div className="micro-pill-wrap">
    <div className="tool-pill">
      <span className="tool-pill-trigger is-static">
        <span className={'tool-state-dot' + (isUndone ? ' is-warn' : '')} />
        <span>{isUndone ? '已撤销' : 'edit'} {edit.path}（{isUndone ? '快照已还原' : '已自动写入'}）</span>
      </span>
      <div className="tool-pill-actions">
        {edit.diff && onInspect && (
          <button type="button" className="btn-ghost-glass" onClick={() => onInspect(`Diff 审阅 · ${edit.path}`, edit.diff || '')}>
            查看 Diff
          </button>
        )}
        {!isUndone && !active && edit.undo_id && (
          <button type="button" className="btn-ghost-glass" disabled={busy} onClick={() => void undo()}>
            {busy ? '撤销中…' : '一键撤销'}
          </button>
        )}
      </div>
    </div>
    {error && <Notice>{error}</Notice>}
  </div>
}


function DiffTotals({ diff, diffs, deleted = 0 }: { diff?: string; diffs?: string[]; deleted?: number }) {
  let added = 0
  let removed = deleted
  for (const item of diffs ?? [diff ?? '']) {
    const counts = diffCounts(item)
    added += counts.added
    removed += counts.removed
  }
  return <span className="diff-totals tabular"><span aria-label={'新增 ' + added + ' 行'}>+{added}</span><span aria-label={'删除 ' + removed + ' 行'}>−{removed}</span></span>
}

export function TurnChangeSummary({ changes = [], proposals = [], outcomes, active, onFile, onReview }: {
  changes?: CheckpointChange[]; proposals?: EditProposal[]; outcomes: Record<string, EditResult>; active: boolean
  onFile: (path: string, checkpoint: boolean, proposal?: EditProposal) => void
  onReview?: () => void
}) {
  const files = new Map<string, { changes: CheckpointChange[]; proposals: EditProposal[] }>()
  for (const change of changes) {
    const file = files.get(change.path) ?? { changes: [], proposals: [] }
    file.changes.push(change)
    files.set(change.path, file)
  }
  for (const proposal of proposals) {
    if (!proposal.path || !['create', 'edit', 'delete'].includes(proposal.operation ?? '')) continue
    const file = files.get(proposal.path) ?? { changes: [], proposals: [] }
    file.proposals.push(proposal)
    files.set(proposal.path, file)
  }
  if (!files.size) return null
  const labels: Record<string, string> = {
    applied: '已应用', recycled: '已移至回收站', rejected: '已拒绝', expired: '审批超时', failed: '失败',
  }
  return <section className="turn-changes" aria-label="本轮文件改动">
    {onReview
      ? <button type="button" className="btn-soft-glass checkpoint-entry" onClick={onReview}>本轮改动（{files.size} 个文件）</button>
      : <strong>本轮改动（{files.size} 个文件）</strong>}
    <ul>{Array.from(files, ([path, file]) => {
      const statuses = new Set<string>(file.changes.map(change => change.undone ? '已撤销' : '已应用'))
      const proposal = file.proposals.at(-1)
      for (const item of file.proposals) {
        const status = outcomes[item.id]?.status
        if (status === 'applied' && file.changes.length) continue
        statuses.add(status ? (labels[status] ?? status) : (active ? '待审批' : '未应用'))
      }
      // A checkpoint already records a successfully applied proposal's diff.
      const diffs = [...file.changes.map(change => fileDiff(change.diff, change.operation)), ...file.proposals
        .filter(item => outcomes[item.id]?.status !== 'applied' || !file.changes.length)
        .map(item => fileDiff(item.diff, item.operation))]
      return <li key={path}>
        <button type="button" className="btn-ghost-glass turn-change-path" title={path}
          onClick={() => onFile(path, file.changes.length > 0, proposal)}>{path}</button>
        <div className="turn-change-counts">
          <DiffTotals diffs={diffs} deleted={file.proposals.reduce((lines, item) => lines + (item.removed_lines ?? 0), 0)} />
          {file.proposals.some(item => item.operation === 'delete' && item.removed_lines === undefined) && <span className="micro">删除行数不可用</span>}
        </div>
        <div className="turn-change-status">{Array.from(statuses, status => <Badge key={status}
          tone={status === '待审批' ? 'warn' : status === '已应用' || status === '已移至回收站' ? 'good' : ''}>{status}</Badge>)}</div>
      </li>
    })}</ul>
  </section>
}

export function CheckpointReview({ changes, turnId, sessionId, gatewayKey, active, focusPath, onRollback, onClose }: {
  focusPath?: string
  changes: CheckpointChange[]; turnId: string; sessionId: string; gatewayKey: string; active: boolean
  onRollback: (identifiers: string[]) => void; onClose: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirm, setConfirm] = useState<{ path?: string }>()
  const focusRef = useRef<HTMLElement | null>(null)
  useEffect(() => {
    if (focusPath) focusRef.current?.scrollIntoView({ block: 'nearest' })
  }, [focusPath])
  const files = new Map<string, CheckpointChange[]>()
  for (const change of changes) {
    const list = files.get(change.path) ?? []
    list.push(change)
    files.set(change.path, list)
  }
  const available = changes.some(change => !change.undone)

  async function rollback() {
    if (!confirm || busy || active || !available) return
    setError('')
    setBusy(true)
    try {
      const result = await api<{ undo_ids: string[] }>(
        `/v1/agent/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/rollback`,
        {
          method: 'POST', headers: chatHeaders(gatewayKey),
          body: JSON.stringify(confirm.path ? { path: confirm.path } : {}),
        },
      )
      setConfirm(undefined)
      onRollback(result.undo_ids)
    } catch (reason) {
      setError(message(reason))
    } finally {
      setBusy(false)
    }
  }

  return <Sheet size="lg" className="is-diff is-checkpoint" title={`本轮改动（${files.size} 个文件）`}
    description="查看各次文件改动。发现文件在回合后被修改时，回滚会列出冲突。"
    onClose={() => { if (!busy) onClose() }}>
    <div className="checkpoint-files">
      {Array.from(files, ([path, items]) => (
        <details key={path} className="checkpoint-file" open={path === focusPath || undefined}
          ref={node => { if (path === focusPath) focusRef.current = node }}>
          <summary>{path}{items.every(item => item.undone) ? ' · 已回滚' : ''}</summary>
          {items.map(item => <div key={item.undo_id} className="checkpoint-diff">
            <p className="micro"><DiffTotals diff={fileDiff(item.diff, item.operation)} /> · {item.undone ? '已回滚' : item.operation === 'create' ? '新建文件' : '修改文件'}</p>
            <DiffBlock content={fileDiff(item.diff, item.operation) || '无逐行差异'} interactive />
          </div>)}
          <button type="button" className="btn-soft-glass"
            disabled={active || busy || items.every(item => item.undone)}
            onClick={() => { setError(''); setConfirm({ path }) }}>撤销此文件</button>
        </details>
      ))}
    </div>
    <div className="checkpoint-footer">
      {error && <Notice>{error}</Notice>}
      <div className="checkpoint-actions">
      {confirm ? <>
        <span role="status">{confirm.path ? `确认恢复 ${confirm.path}？` : '确认回滚本轮剩余改动？'}</span>
        <button type="button" className="button danger-filled" disabled={active || busy}
          onClick={() => void rollback()}>{busy ? '正在回滚…' : '确认回滚'}</button>
        <button type="button" className="btn-ghost-glass" disabled={busy}
          onClick={() => setConfirm(undefined)}>取消</button>
      </> : <button type="button" className="btn-soft-glass" disabled={active || busy || !available}
        onClick={() => { setError(''); setConfirm({}) }}>一键回滚</button>}
      </div>
    </div>
  </Sheet>
}
