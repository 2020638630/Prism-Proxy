import { FileEdit, FolderOpen, Plus, ShieldAlert, Terminal } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, message } from './api'
import { chatHeaders } from './model-controls'
import { Notice, SegmentedTabs, Sheet } from './ui'

export type Workspace = { name: string; path: string; instructions_file?: string | null }
export type WorkspacePermission = 'read_only' | 'ask' | 'auto_edit'
export type EditProposal = {
  id: string; path?: string; workspace: string; diff?: string
  operation?: 'edit' | 'create' | 'delete' | 'command'
  size?: number; timeout_seconds?: number; command?: string; suggested_prefix?: string | null
}
export type EditResult = { id: string; status: string; message?: string }
export type AutoEdit = { undo_id: string; path: string; diff?: string; operation?: string; undone?: boolean; status?: string }

const storageKey = 'prism.pi-workspaces'

export function savedWorkspaces(): Workspace[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(storageKey) || '[]')
    return Array.isArray(value) ? value.filter((item): item is Workspace =>
      typeof item?.name === 'string' && typeof item?.path === 'string') : []
  } catch { return [] }
}

const permOptions: readonly { value: WorkspacePermission; label: string }[] = [
  { value: 'read_only', label: '只读' },
  { value: 'ask', label: '询问' },
  { value: 'auto_edit', label: '自动' },
]

export function WorkspaceControls({ workspaces, selected, onSelect, onAdd, permission, setPermission, gatewayKey, disabled }: {
  workspaces: Workspace[]; selected: string; onSelect: (path: string) => void; onAdd: (workspace: Workspace) => void
  permission: WorkspacePermission; setPermission: (permission: WorkspacePermission) => void
  gatewayKey: string; disabled: boolean
}) {
  const [showAdd, setShowAdd] = useState(false)
  const [path, setPath] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const adding = useRef(false)
  const instructions = workspaces.find(workspace => workspace.path === selected)?.instructions_file

  async function add() {
    if (adding.current || disabled || !path.trim()) return
    adding.current = true
    setBusy(true)
    setError('')
    try {
      const workspace = await api<Workspace>('/v1/agent/workspace', {
        method: 'POST', headers: chatHeaders(gatewayKey), body: JSON.stringify({ path: path.trim() }),
      })
      try {
        const recent = savedWorkspaces().filter(item => item.path !== workspace.path)
        localStorage.setItem(storageKey, JSON.stringify([workspace, ...recent].slice(0, 15)))
      } catch { /* The directory remains selected for the current page. */ }
      onAdd(workspace)
      setShowAdd(false)
      setPath('')
    } catch (reason) {
      setError(message(reason))
    } finally {
      adding.current = false
      setBusy(false)
    }
  }

  return <div className="composer-toolbar" style={{ paddingTop: 0, borderTop: 'none', paddingBottom: 4 }}>
    <div className="composer-tools">
      <div className="model-select-wrap">
        <FolderOpen size={14} aria-hidden="true" />
        <select className="select-glass" aria-label="工作区" disabled={disabled} value={selected} title={selected}
          onChange={event => onSelect(event.target.value)}>
          <option value="" disabled>选择工作区</option>
          {workspaces.map(item => <option key={item.path} value={item.path} title={item.path}>{item.name}</option>)}
        </select>
      </div>
      <button type="button" className="btn-ghost-glass" aria-label="添加工作区" title="添加工作区"
        disabled={disabled} onClick={() => { setError(''); setShowAdd(true) }}><Plus size={15} /></button>
      {instructions && <span className="micro" title={`已加载项目规范：${instructions}`}>{instructions}</span>}
    </div>

    <SegmentedTabs
      compact
      ariaLabel="工作区权限"
      options={permOptions}
      value={permission}
      onChange={setPermission}
      disabled={disabled}
    />

    {showAdd && <Sheet title="添加工作区" description="输入本机目录的绝对路径。目录会记在当前浏览器。" onClose={() => { if (!busy) setShowAdd(false) }}>
      <label className="field">目录路径
        <input value={path} disabled={busy} onChange={event => setPath(event.target.value)}
          onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); void add() } }} />
      </label>
      {error && <Notice>{error}</Notice>}
      <div className="actions" style={{ marginTop: 12 }}>
        <button type="button" className="button primary" disabled={busy || !path.trim()} onClick={() => void add()}>添加并选择</button>
      </div>
    </Sheet>}
  </div>
}

function classifyRisk(proposal: EditProposal): 'read' | 'write' | 'network' | 'destructive' {
  if (proposal.operation === 'delete') return 'destructive'
  if (proposal.operation === 'command') {
    const cmd = (proposal.command || '').toLowerCase()
    if (/\b(rm|del|rmdir|remove-item|format)\b|git\s+(clean|reset\s+--hard)/.test(cmd)) return 'destructive'
    if (/\b(curl|wget|invoke-webrequest|ssh|scp)\b/.test(cmd)) return 'network'
    return 'write'
  }
  return 'write'
}

function formatCountdown(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

export function EditReview({ proposal, result, active, sessionId, gatewayKey, onDecision, onInspect }: {
  proposal: EditProposal; result?: EditResult; active: boolean; sessionId: string
  gatewayKey: string; onDecision: (result: EditResult) => void
  onInspect?: (title: string, content: string, description?: string) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [confirmStep, setConfirmStep] = useState(false)
  const [remaining, setRemaining] = useState<number>(() => proposal.timeout_seconds ?? 600)
  const deciding = useRef(false)
  const risk = classifyRisk(proposal)

  useEffect(() => {
    setRemaining(proposal.timeout_seconds ?? 600)
  }, [proposal.id, proposal.timeout_seconds])

  useEffect(() => {
    if (!active || result || !proposal.timeout_seconds) return
    const timer = window.setInterval(() => {
      setRemaining(prev => (prev > 0 ? prev - 1 : 0))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [active, result, proposal.timeout_seconds])

  async function decide(approve: boolean, allowPrefix = false) {
    if (deciding.current || !active || result) return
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
  const command = proposal.operation === 'command'
  const pendingTitle = command ? '等待命令执行审批' : deleting ? '等待删除文件审批' : proposal.operation === 'create' ? '等待新建文件审批' : '等待修改文件审批'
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
        <span className="tool-pill-trigger" style={{ cursor: 'default' }}>
          <span className={'tool-state-dot' + (badStatus ? ' is-danger' : okStatus ? '' : ' is-warn')} />
          <span>{label} · {proposal.path || proposal.command}</span>
        </span>
        {proposal.diff && onInspect && (
          <div className="tool-pill-actions">
            <button type="button" className="btn-ghost-glass"
              onClick={() => onInspect(`Diff 审阅 · ${proposal.path || '修改'}`, proposal.diff || '', proposal.workspace)}>
              查看 Diff
            </button>
          </div>
        )}
      </div>
      {result?.message && <Notice>{result.message}</Notice>}
    </div>
  }

  const urgent = remaining <= 30
  const dotCls = risk === 'destructive' ? 'bad' : 'warn'

  return <div className={'glass-island glass-specular approval-card' + (urgent ? ' is-flowing' : '')} data-risk={risk}>
    <div className="approval-head">
      <div className="approval-title">
        {risk === 'destructive' ? <ShieldAlert size={15} className="bad" /> : command ? <Terminal size={15} /> : <FileEdit size={15} />}
        <span className={'live-dot ' + dotCls} />
        <span>{busy ? '正在处理审批…' : pendingTitle}</span>
      </div>
      <div className="approval-meta">
        <span>{proposal.workspace}</span>
        {proposal.diff && onInspect && (
          <button type="button" className="btn-ghost-glass"
            onClick={() => onInspect(`Diff 审阅 · ${proposal.path || '变更'}`, proposal.diff || '', proposal.workspace)}>
            抽屉查看
          </button>
        )}
        {proposal.timeout_seconds && (
          <span className={'tabular approval-timer' + (urgent ? ' is-urgent' : '')}>{formatCountdown(remaining)}</span>
        )}
      </div>
    </div>

    {deleting
      ? <div className="approval-cmd">{proposal.path} · {proposal.size ?? 0} 字节（批准后移到系统回收站）</div>
      : <div className="approval-cmd">{command ? proposal.command : proposal.diff}</div>}

    {command && <div className="micro">命令在本机以代理进程的权限运行。{risk === 'destructive' ? '检测到破坏性命令，已降级允许按钮并需二次确认。' : ''}</div>}
    {error && <Notice>{error}</Notice>}

    <div className="approval-actions">
      <button
        type="button"
        disabled={busy}
        className={risk === 'destructive' ? 'btn-soft-glass' : 'btn-liquid-primary btn-sm'}
        style={confirmStep ? { borderColor: 'var(--status-danger)', color: 'var(--status-danger)' } : undefined}
        onClick={() => void decide(true)}
      >
        {confirmStep ? '确认执行高危操作' : command ? '仅本次允许' : deleting ? '允许移到回收站' : '批准写入'}
      </button>
      {command && proposal.suggested_prefix && risk !== 'destructive' && (
        <button type="button" className="btn-soft-glass" disabled={busy} onClick={() => void decide(true, true)}>
          本会话允许 {proposal.suggested_prefix}
        </button>
      )}
      <button type="button" className="btn-soft-glass btn-danger" disabled={busy} onClick={() => void decide(false)}>拒绝</button>
    </div>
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
      <span className="tool-pill-trigger" style={{ cursor: 'default' }}>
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
