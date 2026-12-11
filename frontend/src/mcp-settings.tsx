import { useEffect, useState, type FormEvent } from 'react'
import { APIError, localSettings, mcpRegistryPath, message, type McpRegistry, type McpServer } from './api'
import { GatewayKeyLink } from './model-controls'
import { Badge, GlassSelect, Notice, SectionHeader, Sheet } from './ui'

type Launch = { command: string; args: string[]; cwd: string | null; risk: McpServer['risk'] }
type Probe = Launch & { revision: string }
type Draft = { name: string; command: string; args: string; cwd: string; risk: McpServer['risk']; enabled: boolean }
const empty: Draft = { name: '', command: '', args: '[]', cwd: '', risk: 'write', enabled: false }
const endpoint = (name: string) => mcpRegistryPath + '/' + encodeURIComponent(name)

export function McpSettings({ gatewayKey, onNavigate }: { gatewayKey: string; onNavigate: (path: string) => void }) {
  const [registry, setRegistry] = useState<McpRegistry>()
  const [editor, setEditor] = useState<{ existing: boolean; draft: Draft }>()
  const [probe, setProbe] = useState<{ name: string; workspace: string; plan?: Probe; tools?: string[] }>()
  const [deleting, setDeleting] = useState<string>()
  const [error, setError] = useState<unknown>()
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let current = true
    void localSettings<McpRegistry>(mcpRegistryPath, gatewayKey).then(
      data => { if (current) { setRegistry(data); setError(undefined) } },
      reason => { if (current) { setRegistry(undefined); setError(reason) } },
    )
    return () => { current = false }
  }, [gatewayKey])

  async function perform(run: () => Promise<void>) {
    if (busy) return
    setBusy(true)
    setError(undefined)
    try { await run() }
    catch (reason) { setError(reason) }
    finally { setBusy(false) }
  }

  function close() {
    if (busy) return
    setEditor(undefined); setProbe(undefined); setDeleting(undefined); setError(undefined)
  }

  function save(event: FormEvent) {
    event.preventDefault()
    if (!editor) return
    const { name, command, args, cwd, risk, enabled } = editor.draft
    void perform(async () => {
      let parsed: unknown
      try { parsed = JSON.parse(args) }
      catch { throw new Error('参数须为 JSON 字符串数组。') }
      if (!Array.isArray(parsed) || !parsed.every(value => typeof value === 'string')) throw new Error('参数须为 JSON 字符串数组。')
      await localSettings(endpoint(name.trim()), gatewayKey, 'PUT', { command: command.trim(), args: parsed, cwd: cwd.trim() || null, risk, enabled })
      setRegistry(await localSettings<McpRegistry>(mcpRegistryPath, gatewayKey))
      setEditor(undefined)
    })
  }

  function updateDraft(fields: Partial<Draft>) {
    setEditor(current => current && { ...current, draft: { ...current.draft, ...fields } })
  }

  function edit(server: McpServer) {
    void perform(async () => {
      const item = await localSettings<Launch & { enabled: boolean }>(endpoint(server.name) + '/details', gatewayKey, 'POST')
      setEditor({ existing: true, draft: { ...item, name: server.name, args: JSON.stringify(item.args), cwd: item.cwd || '' } })
    })
  }

  function runProbe(event: FormEvent) {
    event.preventDefault()
    if (!probe) return
    const { name, workspace, plan } = probe
    void perform(async () => {
      if (plan) {
        const result = await localSettings<{ tools: string[] }>(endpoint(name) + '/probe', gatewayKey, 'POST', { workspace_path: workspace.trim(), revision: plan.revision })
        setProbe({ name, workspace, plan, tools: result.tools })
      } else {
        const next = await localSettings<Probe>(endpoint(name) + '/probe-preview', gatewayKey, 'POST', { workspace_path: workspace.trim() })
        setProbe({ name, workspace, plan: next })
      }
    })
  }

  const modal = editor || deleting || probe
  const notice = error !== undefined && <Notice>{message(error)} {error instanceof APIError && error.status === 401 && <GatewayKeyLink onNavigate={onNavigate} />}</Notice>
  return <section className="surface mcp-settings">
    <SectionHeader title="本机 MCP 服务" description="只运行你信任的本机 stdio 程序。工具调用仍需逐次审批。"
      actions={registry && !registry.read_only && <button className="btn-soft-glass" type="button" disabled={busy || registry.servers.length >= 4}
        onClick={() => { setError(undefined); setEditor({ existing: false, draft: empty }) }}>添加服务</button>} />
    {registry?.read_only && <Notice tone="info">来源为 MCP_SERVERS_CONFIG。可探测，配置由环境变量指定的文件维护。</Notice>}
    {!modal && notice}
    {registry && !registry.read_only && registry.servers.length >= 4 && <p className="micro">已达 4 个服务上限。删除服务后可继续添加。</p>}
    {registry?.servers.length === 0 && <p className="micro">还没有配置 MCP 服务。</p>}
    {registry?.servers.map(server => <div key={server.name} className="mcp-settings-row">
      <strong>{server.name}</strong><Badge dot tone={server.enabled ? 'good' : 'warn'}>{server.enabled ? '已启用' : '已停用'}</Badge><Badge tone={server.risk === 'network' ? 'warn' : ''}>{server.risk === 'network' ? '联网' : '写入'}</Badge>
      <div className="actions">
        <button type="button" className="btn-soft-glass" disabled={busy} onClick={() => { setError(undefined); setProbe({ name: server.name, workspace: '' }) }}>探测工具</button>
        {!registry.read_only && <>
          <button type="button" className="btn-ghost-glass" disabled={busy} onClick={() => edit(server)}>编辑</button>
          <button type="button" className="btn-ghost-glass btn-danger-text" disabled={busy} onClick={() => { setError(undefined); setDeleting(server.name) }}>删除</button>
        </>}
      </div>
    </div>)}
    {editor && <Sheet title={editor.existing ? '编辑 MCP 服务' : '添加 MCP 服务'} description="配置本机 stdio 程序。" onClose={close}>
      <form className="session-dialog-form" onSubmit={save}>
        <label className="field">服务名称<input required maxLength={64} disabled={editor.existing || busy} value={editor.draft.name} onChange={event => updateDraft({ name: event.target.value })} /></label>
        <label className="field">程序绝对路径<input required maxLength={4096} disabled={busy} value={editor.draft.command} onChange={event => updateDraft({ command: event.target.value })} /></label>
        <label className="field">参数（JSON 字符串数组）<textarea rows={3} disabled={busy} value={editor.draft.args} onChange={event => updateDraft({ args: event.target.value })} /></label>
        <label className="field">工作目录（留空沿用当前工作区）<input maxLength={4096} disabled={busy} value={editor.draft.cwd} onChange={event => updateDraft({ cwd: event.target.value })} /></label>
        <div className="field">风险
          <GlassSelect ariaLabel="MCP 风险" value={editor.draft.risk} disabled={busy}
            onChange={value => updateDraft({ risk: value === 'network' ? 'network' : 'write' })}
            options={[{ value: 'write', label: '写入（须审批）' }, { value: 'network', label: '联网（须审批）' }]} />
        </div>
        {editor.existing ? <label><input type="checkbox" disabled={busy} checked={editor.draft.enabled} onChange={event => updateDraft({ enabled: event.target.checked })} /> 在工作区对话中可选</label> : <p className="micro">新服务保存后默认为停用。</p>}
        <p className="micro">配置会写入本机 JSON。请勿在参数中填入密钥。</p>
        {notice}<div className="actions"><button type="submit" className="btn-liquid-primary btn-sm" disabled={busy}>保存</button></div>
      </form>
    </Sheet>}
    {deleting && <Sheet title="删除 MCP 服务" description="此操作会移除注册表条目。" onClose={close}>
      <p>确定从本机注册表删除 {deleting}？</p>
      {notice}<div className="actions"><button type="button" className="btn-soft-glass btn-danger" disabled={busy} onClick={() => void perform(async () => {
        await localSettings(endpoint(deleting), gatewayKey, 'DELETE')
        setRegistry(await localSettings<McpRegistry>(mcpRegistryPath, gatewayKey))
        setDeleting(undefined)
      })}>确认删除</button></div>
    </Sheet>}
    {probe && <Sheet title={'探测工具 · ' + probe.name} description="先检查启动配置，再选择是否执行探测。" onClose={close}>
      <form className="session-dialog-form" onSubmit={runProbe}>
        <label className="field">工作区绝对路径<input required maxLength={4096} disabled={busy} value={probe.workspace}
          onChange={event => { setProbe({ name: probe.name, workspace: event.target.value }); setError(undefined) }} /></label>
        {probe.plan && <div className="mcp-launch">
          <p>确认后将启动本机程序，读取工具清单并关闭进程。</p>
          <dl>
            <dt>命令</dt><dd>{probe.plan.command}</dd>
            <dt>参数</dt><dd><code>{JSON.stringify(probe.plan.args)}</code></dd>
            <dt>工作目录</dt><dd>{probe.plan.cwd}</dd>
          </dl>
        </div>}
        {probe.tools && <Notice tone={probe.tools.length ? 'good' : 'info'}>{probe.tools.length ? probe.tools.join('、') : '未发现可用工具'} · 探测进程已关闭</Notice>}
        {notice}
        <div className="actions mcp-probe-actions">
        {probe.plan && !busy && <button type="button" className="btn-ghost-glass" onClick={() => { setProbe({ name: probe.name, workspace: probe.workspace }); setError(undefined) }}>重新预览命令</button>}
        {!probe.tools && <button type="submit" className="btn-liquid-primary btn-sm" disabled={busy}>
          {busy ? '处理中…' : probe.plan ? '确认启动并探测' : '预览启动命令'}
        </button>}
        </div>
      </form>
    </Sheet>}
  </section>
}
