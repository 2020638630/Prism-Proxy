import { useState } from 'react'
import { Badge, GlassSelect, SegmentedTabs, Sheet } from './ui'

export type Roles = { planner_model: string; executor_model: string; reviewer_model: string }
export type Decision = 'execute' | 'revise' | 'cancel'

export interface Plan {
  plan_id: string
  revision: number
  session_id: string
  workspace_path: string
  workspace_permission: string
  enabled_mcp_servers: string[]
  prompt: string
  state: string
  steps: string[]
  require_plan_approval: boolean
  planner_model: string
  executor_model: string
  reviewer_model: string | null
  turn_id?: string
  review?: { verdict: 'pass' | 'warn' | 'issue'; suggestions: string[] }
  error?: string
}

const presetKey = 'prism.orchestrator.roles.v1'
type Preset = { name: string; roles: Roles }
const roleFields = [
  ['planner_model','规划模型'], ['executor_model','执行模型'], ['reviewer_model','复核模型'],
] as const
const permissionLabels: Record<string, string> = { read_only: '只读', ask: '修改需批准', auto_edit: '自动修改' }

function readPresets(): Preset[] {
  try {
    const value = JSON.parse(localStorage.getItem(presetKey) || '[]')
    return Array.isArray(value) ? value.filter(p => p && typeof p.name === 'string' &&
      roleFields.every(([key]) => typeof p.roles?.[key] === 'string')).slice(0,20) : []
  } catch { return [] }
}

export function RoleControls({ multi, setMulti, roles, update, approval, setApproval, options, disabled }: {
  multi: boolean
  setMulti: (value: boolean) => void
  roles: Roles
  update: (value: Roles) => void
  approval: boolean
  setApproval: (value: boolean) => void
  options: {value: string; label: string}[]
  disabled: boolean
}) {
  const [open,setOpen] = useState(false)
  const [presets,setPresets] = useState(readPresets)
  const [name,setName] = useState('')
  const [error,setError] = useState('')
  function persist(next:Preset[]) {
    try { localStorage.setItem(presetKey,JSON.stringify(next)); setPresets(next); setError('') }
    catch { setError('浏览器未能保存角色预设。') }
  }
  const presetName = name.trim()
  const canSave = presetName && (presets.length < 20 || presets.some(p => p.name === presetName))
  function savePreset() {
    persist([...presets.filter(p => p.name !== presetName), {name: presetName, roles}])
  }

  return <div className="orchestration-controls">
    <SegmentedTabs compact ariaLabel="工作区编排模式" value={multi?'multi':'single'} disabled={disabled}
      options={[{value:'single',label:'单模型'},{value:'multi',label:'多模型编排'}]} onChange={v=>setMulti(v==='multi')} />
    {multi && <><button className="btn-soft-glass btn-sm" type="button" disabled={disabled} onClick={()=>setOpen(true)}>角色配置</button>
      <label><input type="checkbox" checked={approval} disabled={disabled} onChange={e=>setApproval(e.target.checked)} />先确认计划</label></>}
    {open && <Sheet title="角色模型与预设" description="为当前工作区任务选择角色模型，或保存常用组合。" onClose={()=>setOpen(false)}><div className="editor-form">
      {roleFields.map(([field,label])=>
        <div className="field" key={field}>{label}<GlassSelect ariaLabel={label} value={roles[field]} options={field==='reviewer_model'?[{value:'',label:'跳过复核'},...options]:options} onChange={v=>update({...roles,[field]:v})}/></div>)}
      <label className="field">预设名称<input value={name} maxLength={48} onChange={e=>setName(e.target.value)} /></label>
      <div className="actions"><button type="button" className="btn-soft-glass" disabled={!canSave} onClick={savePreset}>保存角色组合</button></div>
      {presets.map(p=><div className="actions" key={p.name}><button type="button" className="btn-soft-glass" onClick={()=>{update(p.roles);setName(p.name)}}>{p.name}</button>
        <button type="button" className="btn-ghost-glass btn-danger-text" aria-label={'删除预设 '+p.name} onClick={()=>persist(presets.filter(x=>x.name!==p.name))}>删除</button></div>)}
      {error && <p role="alert">{error}</p>}
    </div></Sheet>}
  </div>
}

const states:Record<string,string> = {drafting:'规划中',awaiting_approval:'待批准',executing:'执行中',reviewing:'复核中',completed:'已完成',cancelled:'已取消',failed:'失败'}
export function PlanCard({ plan, disabled, act, inspect }: {plan:Plan;disabled:boolean;act:(action:Decision,feedback?:string)=>void;inspect?:()=>void}) {
  const [feedback,setFeedback]=useState('')
  return <section className="surface orchestration-card" aria-label="计划卡">
    <header><strong>执行计划 · 修订 {plan.revision}</strong><Badge>{states[plan.state] || plan.state}</Badge></header>
    <p>{plan.prompt}</p><div className="micro">规划 · {plan.planner_model}　执行 · {plan.executor_model}</div>
    <div className="micro">{plan.workspace_path} · {permissionLabels[plan.workspace_permission]}
      {Boolean(plan.enabled_mcp_servers?.length) && ' · MCP '+plan.enabled_mcp_servers.join('、')}</div>
    {plan.steps.length>0 && <ol>{plan.steps.map((s,i)=><li key={i}>{s}</li>)}</ol>}
    {plan.state==='awaiting_approval' && <><label className="field">补充意见<input maxLength={8192} value={feedback} disabled={disabled} onChange={e=>setFeedback(e.target.value)}/></label><div className="actions">
      <button type="button" className="btn-liquid-primary btn-sm" disabled={disabled} onClick={()=>act('execute')}>批准执行</button>
      <button type="button" className="btn-soft-glass btn-sm" disabled={disabled||!feedback.trim()} onClick={()=>act('revise',feedback.trim())}>重规划</button>
      <button type="button" className="btn-ghost-glass" disabled={disabled} onClick={()=>act('cancel')}>取消计划</button></div></>}
    {plan.error && <p role="alert">{plan.error}</p>}
    {plan.review && <section aria-label="复核卡"><header><strong>独立复核 · {plan.reviewer_model}</strong><Badge tone={{pass:'good',warn:'warn',issue:'bad'}[plan.review.verdict]}>{plan.review.verdict}</Badge></header>
      <ul>{plan.review.suggestions.map((s,i)=><li key={i}>{s}</li>)}</ul>
      <p className="micro">复核基于受控文件工具记录的净 Diff；终端命令或 MCP 工具产生的外部文件副作用可能未纳入。</p>
      {inspect && <button type="button" className="btn-soft-glass btn-sm" onClick={inspect}>查看本轮改动</button>}</section>}
  </section>
}
