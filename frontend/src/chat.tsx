import { useEffect, useRef, useState } from 'react'
import { Archive, ArrowUp, FileText, KeyRound, Layers, MessageSquare, Minimize2, Paperclip, Plus, SlidersHorizontal, Square, X } from 'lucide-react'
import { APIError, api, message, modelColor } from './api'
import { attachmentAccept, attachmentContent, attachmentLimit, readAttachment, type ChatAttachment } from './chat-attachments'
import { type Inventory, modelPlatforms } from './model-catalog'
import { chatHeaders, GatewayKey } from './model-controls'
import { AutoEditReview, EditReview, savedWorkspaces, WorkspaceControls, type AutoEdit, type EditProposal, type EditResult, type Workspace, type WorkspacePermission } from './pi-workspace-controls'
import { DiffBlock, Notice, Sheet } from './ui'

type ToolRun = { name: string; status: string; path?: string; reason?: string; preview?: string; command?: string; call_id?: string }
type Turn = { user: string; reply: string; model: string; tools?: ToolRun[]; attachments?: ChatAttachment[]; edits?: EditProposal[]; edit_results?: EditResult[]; auto_edits?: AutoEdit[]; thinking?: string }
type ChatMode = 'chat' | 'pi' | 'workspace'
type AgentSessionSummary = { session_id: string; title: string; model: string; workspace?: string | null; permission: WorkspacePermission }
type AgentSession = AgentSessionSummary & { turns: Turn[]; estimated_context_tokens: number; last_prompt_tokens: number }
type AgentUsage = { prompt_tokens?: number; estimated_context_tokens?: number }
type AgentFrame = { pi_tool?: string; status?: string; path?: string; reason?: string; preview?: string; output?: string; command?: string; call_id?: string; pi_edit?: EditProposal; pi_edit_result?: EditResult; pi_auto_edit?: AutoEdit; pi_thinking?: string; pi_usage?: AgentUsage }

const agentSessionKey = 'prism.pi-session'
const effortLabels: Record<string, string> = { low: '低', medium: '中', high: '高', max: '最高' }
const editOutcomeLabels: Record<string, string> = { applied: '用户已批准并写入', recycled: '用户已批准移到回收站', rejected: '用户已拒绝' }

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
  if (!tools?.length) return null
  const labels: Record<string, string> = { running: '执行中', ok: '完成', rejected: '已拒绝', error: '失败' }
  return <div className="tool-stack">
    {tools.map((tool, index) => {
      const id = tool.call_id ?? String(index)
      const target = tool.path || tool.command || ''
      const summary = `${tool.name}${target ? ` · ${target}` : ''} · ${labels[tool.status] ?? tool.status}${tool.reason ? ` · ${tool.reason}` : ''}`
      const open = Boolean(expanded[id])
      return <div className="micro-pill-wrap" key={id}>
        <div className={'tool-pill' + (tool.status === 'running' ? ' is-flowing' : '')}>
          <button type="button" className="tool-pill-trigger"
            onClick={() => { if (tool.preview) setExpanded(prev => ({ ...prev, [id]: !open })) }}>
            <span className={'tool-state-dot ' + (tool.status === 'running' ? 'running' : tool.status === 'error' ? 'error' : tool.status === 'rejected' ? 'rejected' : '')} />
            <span>{summary}</span>
          </button>
          {tool.preview && (
            <div className="tool-pill-actions">
              <button type="button" className="btn-ghost-glass" onClick={() => onInspect(`工具输出 · ${tool.name}`, tool.preview || '')}>
                查看输出
              </button>
            </div>
          )}
        </div>
        {tool.preview && open && <div className="micro-pill-body">{tool.preview}</div>}
      </div>
    })}
  </div>
}

function ThinkingPill({ thinking }: { thinking?: string }) {
  const [open, setOpen] = useState(false)
  if (!thinking) return null
  return <div className="micro-pill-wrap">
    <div className="tool-pill">
      <button type="button" className="tool-pill-trigger" onClick={() => setOpen(v => !v)}>
        <span className="tool-state-dot is-thinking" />
        <span>思考过程 · {open ? '点击收起' : '点击展开推演'}</span>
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
          if (!fullText && resolvedEdit) return '文件操作已处理。'
          if (!fullText) throw new Error('模型没有返回文本。')
          return fullText
        }
        const frame = JSON.parse(data)
        if (frame.error) throw new Error(frame.error.message || '模型生成失败。')
        if (frame.pi_edit_result || frame.pi_auto_edit) resolvedEdit = true
        if (frame.pi_tool || frame.pi_edit || frame.pi_edit_result || frame.pi_auto_edit || frame.pi_thinking || frame.pi_usage) onAgentFrame(frame)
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

export function Chat({ railOpen = true }: { railOpen?: boolean; onToggleRail?: () => void }) {
  const [inventory, setInventory] = useState<Inventory>()
  const [model, setModel] = useState('')
  const [mode, setMode] = useState<ChatMode>(() => sessionStorage.getItem(agentSessionKey) ? 'pi' : 'chat')
  const [effort, setEffort] = useState('')
  const [workspaces, setWorkspaces] = useState(savedWorkspaces)
  const [workspace, setWorkspace] = useState(() => savedWorkspaces()[0]?.path ?? '')
  const [workspacePermission, setWorkspacePermission] = useState<WorkspacePermission>('read_only')
  const [editOutcomes, setEditOutcomes] = useState<Record<string, EditResult>>({})
  const [attachments, setAttachments] = useState<ChatAttachment[]>([])
  const [loadingAttachments, setLoadingAttachments] = useState(false)
  const [sessionId, setSessionId] = useState<string>(() => crypto.randomUUID())
  const [key, setKey] = useState('')
  const [draft, setDraft] = useState('')
  const [turns, setTurns] = useState<Turn[]>([])
  const [pendingTurn, setPendingTurn] = useState<Turn>()
  const [error, setError] = useState('')
  const [failedTools, setFailedTools] = useState<ToolRun[]>([])
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([])
  const [sessionBusy, setSessionBusy] = useState(false)
  const [contextTokens, setContextTokens] = useState(0)
  const [sessionNotice, setSessionNotice] = useState('')
  const [savedSessionId, setSavedSessionId] = useState('')
  const [drawer, setDrawer] = useState<{ title: string; content: string; description?: string }>()
  const restoreSessionId = useRef(sessionStorage.getItem(agentSessionKey))
  const controller = useRef<AbortController | null>(null)
  const attachmentInput = useRef<HTMLInputElement>(null)
  const readingAttachments = useRef(false)
  const scroll = useRef<HTMLDivElement>(null)
  const pinned = useRef(true)
  const platforms = inventory ? modelPlatforms(inventory) : []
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
      setWorkspaces(previous => previous.some(item => item.path === path) ? previous :
        [...previous, { name: path.split(/[\\/]/).filter(Boolean).at(-1) || path, path }])
    }
    setTurns(session.turns)
    setEditOutcomes(Object.fromEntries(session.turns.flatMap(turn => (turn.edit_results ?? []).map(result => [result.id, result]))))
    setContextTokens(session.estimated_context_tokens)
    setDraft('')
    setAttachments([])
    setFailedTools([])
  }

  function resetConversation() {
    restoreSessionId.current = null
    setTurns([]); setDraft(''); setAttachments([]); setError(''); setFailedTools([]); setEditOutcomes({})
    setWorkspacePermission('read_only'); setSessionId(crypto.randomUUID()); setSavedSessionId(''); setContextTokens(0); setSessionNotice('')
    sessionStorage.removeItem(agentSessionKey)
  }

  async function sessionAction(action: () => Promise<void>) {
    if (sessionBusy || controller.current) return
    setSessionBusy(true)
    setError('')
    setSessionNotice('')
    try { await action() }
    catch (reason) { setError(message(reason)) }
    finally { setSessionBusy(false) }
  }

  async function selectSession(id: string) {
    if (!id || id === savedSessionId) return
    await sessionAction(async () => applySession(await api<AgentSession>(`/v1/agent/sessions/${id}`, { headers: chatHeaders(key) })))
  }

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
    return () => load.abort()
  }, [key])

  useEffect(() => {
    const load = new AbortController()
    void api<Inventory>('/local/provider-settings', { signal: AbortSignal.any([load.signal, AbortSignal.timeout(7000)]) })
      .then(inv => {
        setInventory(inv)
        const firstModel = modelPlatforms(inv)[0]?.models[0]?.id
        if (firstModel) setModel(prev => prev || firstModel)
      }, error => { if (!load.signal.aborted) setError(message(error)) })
    void api<{ name: string | null; path: string | null; instructions_file?: string | null }>('/local/pi-workspace', { signal: load.signal })
      .then(({ name, path, instructions_file }) => {
        if (!name || !path) return
        setWorkspaces(previous => [...previous.filter(item => item.path !== path), { name, path, instructions_file }])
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
    if (!canSend || controller.current || readingAttachments.current) return
    const active = new AbortController()
    controller.current = active
    const originalDraft = draft.trim()
    const user = originalDraft || '请查看附件。'
    setDraft('')
    setError('')
    setFailedTools([])
    setSessionNotice('')
    pinned.current = true
    setPendingTurn({ user, reply: '', model, attachments })

    function userMessage(prompt: string, files?: ChatAttachment[]) {
      const { text, images } = attachmentContent(prompt, files)
      return { role: 'user', content: images.length ? [
        { type: 'text', text },
        ...images.map(image => ({ type: 'image_url', image_url: { url: image.url } })),
      ] : text }
    }

    const messages = mode === 'chat' ? turns.flatMap(turn => {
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
    let thinking = ''
    let partial = ''

    function snapshot(reply: string): Turn {
      return { user, reply, model, attachments, tools: [...tools], edits: [...edits], auto_edits: [...autoEdits], thinking }
    }
    function update() {
      if (controller.current === active) setPendingTurn(snapshot(partial))
    }

    try {
      const path = mode !== 'chat' ? '/v1/agent/chat' : '/v1/chat/completions'
      const current = attachmentContent(user, attachments)
      const input = mode !== 'chat' ? {
        model, prompt: current.text, images: current.images.map(image => ({ mimeType: image.mimeType, data: image.url.slice(image.url.indexOf(',') + 1) })),
        reasoning_effort, session_id: sessionId, workspace: mode === 'workspace',
        workspace_path: mode === 'workspace' ? workspace : undefined,
        workspace_permission: mode === 'workspace' ? workspacePermission : undefined,
      } : { model, messages: [...messages, userMessage(user, attachments)], reasoning_effort, stream: true }
      if (mode !== 'chat') sessionStorage.setItem(agentSessionKey, sessionId)
      const signal = mode !== 'chat' ? active.signal : AbortSignal.any([active.signal, AbortSignal.timeout(360000)])
      const reply = await streamReply(path, input, key, signal,
        reply => { partial = reply; update() },
        frame => {
          if (controller.current !== active) return
          if (frame.pi_tool) {
            const tool = { name: frame.pi_tool, status: frame.status ?? 'running', path: frame.path, reason: frame.reason, preview: frame.preview ?? frame.output, command: frame.command, call_id: frame.call_id }
            const previous = tool.call_id ? tools.findIndex(item => item.call_id === tool.call_id) : -1
            if (previous >= 0) tools[previous] = { ...tools[previous], ...tool }
            else tools.push(tool)
          }
          if (frame.pi_edit) edits.push(frame.pi_edit)
          if (frame.pi_edit_result) recordEditResult(frame.pi_edit_result)
          if (frame.pi_auto_edit) autoEdits.push(frame.pi_auto_edit)
          if (frame.pi_thinking) thinking += frame.pi_thinking
          if (frame.pi_usage) setContextTokens(frame.pi_usage.estimated_context_tokens ?? frame.pi_usage.prompt_tokens ?? 0)
          update()
        },
      )
      if (controller.current === active) {
        setTurns(previous => [...previous, snapshot(reply)])
        setAttachments([])
        if (mode !== 'chat') {
          setSavedSessionId(sessionId)
          void refreshSessions()
        }
      }
    } catch (reason) {
      if (controller.current === active) {
        setDraft(originalDraft)
        setFailedTools(tools)
        setError(active.signal.aborted ? '已停止生成，原消息已放回输入框。' : message(reason))
        if (edits.length || autoEdits.length || partial) setTurns(previous => [...previous, snapshot(partial || '回合已中断。')])
        if (mode !== 'chat') void refreshSessions()
      }
    } finally {
      if (controller.current === active) {
        controller.current = null
        setPendingTurn(undefined)
      }
    }
  }

  function inspect(title: string, content: string, description = '按需代码与终端输出审阅') {
    setDrawer({ title, content, description })
  }

  return <div className="chat-layout">
    <aside className={'glass-island session-rail' + (railOpen ? '' : ' is-collapsed')} aria-label="历史会话">
      <div className="rail-header">
        <span className="rail-title">历史会话</span>
        <button type="button" className="btn-liquid-primary btn-sm"
          disabled={Boolean(pendingTurn) || sessionBusy || loadingAttachments || (!turns.length && !draft && !attachments.length && !savedSessionId)}
          onClick={resetConversation}>
          <Plus size={14} />新对话
        </button>
      </div>
      <div className="session-list">
        {sessions.length === 0
          ? <div className="empty">暂无已保存的 Agent 会话</div>
          : sessions.map(item => (
            <button
              key={item.session_id}
              type="button"
              className={'session-item' + (item.session_id === savedSessionId ? ' is-active' : '')}
              disabled={Boolean(pendingTurn) || sessionBusy}
              onClick={() => void selectSession(item.session_id)}
            >
              <span className="session-item-title">{item.title || item.model}</span>
              <span className="session-item-meta">
                <span>{item.model}</span>
                <span>{item.workspace ? '工作区' : 'Pi'}</span>
              </span>
            </button>
          ))}
      </div>
      {savedSessionId && (
        <button type="button" className="btn-ghost-glass" disabled={Boolean(pendingTurn) || sessionBusy}
          onClick={() => void sessionAction(async () => {
            await api(`/v1/agent/sessions/${savedSessionId}`, { method: 'DELETE', headers: chatHeaders(key) })
            resetConversation()
            await refreshSessions()
          })}>
          <Archive size={14} />归档当前会话
        </button>
      )}
    </aside>

    <div className="chat-stage">
      <div className="chat-stream-scroll" ref={scroll} aria-label="对话记录" onScroll={event => {
        const { scrollHeight, scrollTop, clientHeight } = event.currentTarget
        pinned.current = scrollHeight - scrollTop - clientHeight < 65
      }}>
        <div className="chat-column">
          {!turns.length && !pendingTurn && (
            <div className="chat-empty">
              <MessageSquare size={26} />
              <strong>{mode === 'chat' ? '普通对话模式' : mode === 'pi' ? 'Pi Agent 对话' : 'Pi 工作区 Agent'}</strong>
              <span>选择模型后输入指令；所有工具调用、Diff 与审批将在本流内简洁呈现。</span>
            </div>
          )}

          {[...turns, ...(pendingTurn ? [pendingTurn] : [])].map((turn, index) => (
            <div className="msg-assistant" key={index} style={{ gap: 14 }}>
              <div className="msg-user">
                <p>{turn.user}</p>
                <Attachments files={turn.attachments} />
              </div>

              <div className="msg-assistant">
                <div className="actions" style={{ fontSize: 13, color: 'var(--text-muted)' }}>
                  <span className="model-color-dot" style={{ background: modelColor(turn.model) }} />
                  <span className="tabular">{turn.model}</span>
                </div>

                <ThinkingPill thinking={turn.thinking} />
                <ToolRuns tools={turn.tools} onInspect={inspect} />

                <div className="msg-prose">
                  {turn.reply || (turn.edits?.some(edit => !editOutcomes[edit.id]) ? '等待审批操作…' : '正在推演与生成…')}
                </div>

                {turn.edits?.map(proposal => (
                  <EditReview key={proposal.id} proposal={proposal} sessionId={sessionId} gatewayKey={key}
                    result={editOutcomes[proposal.id]} active={turn === pendingTurn} onDecision={recordEditResult} onInspect={inspect} />
                ))}

                {turn.auto_edits?.map(edit => (
                  <AutoEditReview key={edit.undo_id} edit={edit} sessionId={sessionId} gatewayKey={key}
                    active={Boolean(pendingTurn)} onUndo={() => setSessionNotice(`已撤销 ${edit.path} 的修改。`)} onInspect={inspect} />
                ))}
              </div>
            </div>
          ))}

          {sessionNotice && <Notice tone="good">{sessionNotice}</Notice>}
          {error && <Notice>{error}<ToolRuns tools={failedTools} onInspect={inspect} /></Notice>}
        </div>
      </div>

      {/* Floating Bottom Glass Composer with Top Fade Mask */}
      <form className="composer-dock" onSubmit={event => { event.preventDefault(); void send() }}>
        <div className={'glass-island glass-specular composer-shell' + (pendingTurn ? ' is-flowing' : '')}>
          {mode === 'workspace' && (
            <WorkspaceControls
              workspaces={workspaces}
              selected={workspace}
              onSelect={path => { if (path !== workspace) { resetConversation(); setWorkspace(path) } }}
              onAdd={item => {
                setWorkspaces(previous => [...previous.filter(old => old.path !== item.path), item])
                if (item.path !== workspace) resetConversation()
                setWorkspace(item.path)
                setWorkspacePermission('read_only')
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
            aria-label="消息"
            rows={2}
            placeholder="输入开发指令或消息，Enter 发送，Shift+Enter 换行，或粘贴截图..."
            value={draft}
            disabled={Boolean(pendingTurn)}
            onChange={event => setDraft(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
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
              <div className="model-select-wrap">
                <span className="model-color-dot" style={{ background: modelColor(model) }} />
                <select className="select-glass" aria-label="模型" value={model} disabled={Boolean(pendingTurn) || sessionBusy || !platforms.length}
                  onChange={event => { setModel(event.target.value); setEffort('') }}>
                  <option value="" disabled>{inventory ? '选择模型' : '加载模型…'}</option>
                  {platforms.map(platform => <optgroup key={platform.id} label={platform.title}>
                    {platform.models.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
                  </optgroup>)}
                </select>
              </div>

              <div className="model-select-wrap">
                <Layers size={14} aria-hidden="true" />
                <select className="select-glass" aria-label="运行模式" value={mode} disabled={Boolean(pendingTurn) || sessionBusy}
                  onChange={event => { resetConversation(); setMode(event.target.value as ChatMode) }}>
                  <option value="chat">普通对话</option>
                  <option value="pi">Pi Agent</option>
                  <option value="workspace">Pi 工作区</option>
                </select>
              </div>

              <div className="model-select-wrap" title={efforts.length ? '推理强度' : '当前模型使用默认推理设置'}>
                <SlidersHorizontal size={14} aria-hidden="true" />
                <select className="select-glass" aria-label="推理强度" value={reasoning_effort ?? ''} disabled={Boolean(pendingTurn) || !efforts.length}
                  onChange={event => setEffort(event.target.value)}>
                  <option value="">默认</option>
                  {efforts.map(level => <option key={level} value={level}>{effortLabels[level] ?? level}</option>)}
                </select>
              </div>

              <details className="chat-gateway">
                <summary className="btn-ghost-glass" title="配置网关 Key"><KeyRound size={14} /><span>Key</span></summary>
                <div className="panel"><GatewayKey value={key} onChange={setKey} /></div>
              </details>
            </div>

            <div className="composer-model">
              {Boolean(contextTokens) && (
                <span className="micro tabular" title="当前上下文估算 Token">{contextTokens.toLocaleString()} tok</span>
              )}
              {mode !== 'chat' && savedSessionId && (
                <button type="button" className="btn-ghost-glass" disabled={!model || Boolean(pendingTurn) || sessionBusy}
                  onClick={() => void sessionAction(async () => {
                    await api(`/v1/agent/sessions/${savedSessionId}/compact`, { method: 'POST', headers: chatHeaders(key), body: JSON.stringify({ model }), signal: AbortSignal.timeout(125000) })
                    const session = await api<AgentSession>(`/v1/agent/sessions/${savedSessionId}`, { headers: chatHeaders(key) })
                    setContextTokens(session.estimated_context_tokens)
                    setSessionNotice('上下文已手动压缩，历史记录保留在会话文件中。')
                  })}>
                  <Minimize2 size={14} /><span>压缩</span>
                </button>
              )}
              <button type="button" className="btn-ghost-glass" aria-label="添加文件或图片" title="添加文件或图片"
                disabled={Boolean(pendingTurn) || loadingAttachments || attachments.length >= attachmentLimit}
                onClick={() => attachmentInput.current?.click()}><Paperclip size={16} /></button>

              {pendingTurn
                ? <button type="button" className="btn-liquid-primary btn-sm" aria-label="停止生成" onClick={() => controller.current?.abort()}>
                    <Square size={13} fill="currentColor" /><span>停止</span>
                  </button>
                : <button type="submit" className="btn-liquid-primary btn-sm" disabled={!canSend} aria-label="发送">
                    <span>发送</span><ArrowUp size={15} />
                  </button>}
            </div>
          </div>
        </div>
      </form>
    </div>

    {drawer && (
      <Sheet title={drawer.title} description={drawer.description || '按需审阅抽屉'} onClose={() => setDrawer(undefined)}>
        <DiffBlock content={drawer.content} />
      </Sheet>
    )}
  </div>
}
