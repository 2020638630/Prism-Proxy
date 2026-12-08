import * as Dialog from '@radix-ui/react-dialog'
import { ChevronDown, X } from 'lucide-react'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'

export function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return <header className="page-header">
    <div><h1>{title}</h1>{description && <p>{description}</p>}</div>
    {actions && <div className="actions">{actions}</div>}
  </header>
}

export function SectionHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return <header className="section-header">
    <div><h2>{title}</h2>{description && <p>{description}</p>}</div>
    {actions && <div className="actions">{actions}</div>}
  </header>
}

export function Badge({ children, tone = '', dot = false }: { children: ReactNode; tone?: string; dot?: boolean }) {
  return <span className={'badge ' + tone}>{dot && <i className="dot" />}{children}</span>
}

export function Notice({ children, tone = 'bad' }: { children: ReactNode; tone?: string }) {
  return <div className={'notice ' + tone} role={tone === 'bad' ? 'alert' : 'status'}>{children}</div>
}

export function Sheet({ title, description, onClose, size = 'sm', className = '', children }: {
  title: string; description: string; onClose: () => void; size?: 'sm' | 'lg'; className?: string; children: ReactNode
}) {
  return <Dialog.Root open onOpenChange={open => { if (!open) onClose() }}>
    <Dialog.Portal>
      <Dialog.Overlay className="overlay" />
      <Dialog.Content className={['sheet', size === 'lg' ? 'is-lg' : '', className].filter(Boolean).join(' ')}
        onEscapeKeyDown={event => {
          if (document.activeElement?.closest('.choice-popup')?.querySelector('[aria-expanded="true"]')) event.preventDefault()
        }}>
        <Dialog.Close className="icon-button dialog-close" aria-label="关闭"><X size={16} /></Dialog.Close>
        <Dialog.Title>{title}</Dialog.Title>
        <Dialog.Description>{description}</Dialog.Description>
        {children}
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>
}

export type Choice = { value: string; label: string; group?: string; disabled?: boolean }

export function usePopoverDismiss(ref: { current: HTMLElement | null }, open: boolean, close: () => void, escape = true) {
  useEffect(() => {
    if (!open) return
    const outside = (event: PointerEvent) => { if (!ref.current?.contains(event.target as Node)) close() }
    const key = (event: globalThis.KeyboardEvent) => {
      if (escape && event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); close() }
    }
    document.addEventListener('pointerdown', outside)
    window.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('pointerdown', outside)
      window.removeEventListener('keydown', key)
    }
  }, [ref, open, close, escape])
}

export function ChoicePopup({
  options, value, onChange, ariaLabel, placeholder, disabled, compact, direction = 'down', className = '',
  searchable = false, showId = false, color, open: controlledOpen, onOpenChange, emptyText, footerAction,
}: {
  options: Choice[]; value: string; onChange: (value: string) => void; ariaLabel: string
  placeholder?: string; disabled?: boolean; compact?: boolean; direction?: 'up' | 'down'; className?: string
  searchable?: boolean; showId?: boolean; color?: (value: string) => string
  open?: boolean; onOpenChange?: (open: boolean) => void
  emptyText?: string; footerAction?: { label: string; onClick: () => void }
}) {
  const id = useId()
  const root = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const footerButton = useRef<HTMLButtonElement>(null)
  const search = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const [localOpen, setLocalOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(0)
  const [placement, setPlacement] = useState({ up: direction === 'up', space: 280 })
  const open = (controlledOpen ?? localOpen) && !disabled
  const setOpen = (next: boolean) => {
    if (next !== open) { setQuery(''); setActive(0) }
    setLocalOpen(next)
    onOpenChange?.(next)
  }
  const visible = options.filter(item => !searchable || `${item.group ?? ''} ${item.label} ${item.value}`.toLowerCase().includes(query.trim().toLowerCase()))
  const enabled = visible.filter(item => !item.disabled)
  const selected = options.find(item => item.value === value)
  const activeValue = enabled[active]?.value
  usePopoverDismiss(root, open, () => setOpen(false), false)
  useLayoutEffect(() => {
    if (!open) return
    setQuery('')
    setActive(0)
    const measure = () => {
      const rect = button.current?.getBoundingClientRect()
      if (!rect) return
      const above = rect.top - 14
      const below = window.innerHeight - rect.bottom - 14
      const up = direction === 'up' ? above >= 180 || above > below : below < 240 && above > below
      setPlacement({ up, space: Math.max(80, Math.min(340, up ? above : below)) })
    }
    measure()
    if (searchable) search.current?.focus()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [open, direction, searchable])
  useEffect(() => {
    const box = list.current
    const option = box?.querySelector<HTMLElement>('[data-highlighted="true"]')
    if (!box || !option) return
    const row = option.getBoundingClientRect()
    const view = box.getBoundingClientRect()
    if (row.top < view.top) box.scrollTop += row.top - view.top
    else if (row.bottom > view.bottom) box.scrollTop += row.bottom - view.bottom
  }, [active, open])

  const closeWithFocus = () => { setOpen(false); button.current?.focus() }
  const pick = (item: Choice) => { onChange(item.value); closeWithFocus() }
  function handleKey(event: KeyboardEvent) {
    if (event.nativeEvent.isComposing || event.keyCode === 229 ||
      (event.target === footerButton.current && event.key !== 'Escape')) return
    if (event.key === 'Tab' && open && !footerAction) { setOpen(false); return }
    if (event.key === 'Escape' && open) {
      event.preventDefault()
      event.stopPropagation()
      closeWithFocus()
    } else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      event.preventDefault()
      if (!open) setOpen(true)
      else if (enabled.length) setActive(i => (i + (event.key === 'ArrowUp' ? -1 : 1) + enabled.length) % enabled.length)
    } else if (event.key === 'Enter' && open && enabled[active]) {
      event.preventDefault()
      pick(enabled[active])
    }
  }

  const groups = new Map<string, Choice[]>()
  for (const option of visible) {
    const group = option.group ?? ''
    groups.set(group, [...(groups.get(group) ?? []), option])
  }
  const optionId = (item: Choice) => `${id}-${options.indexOf(item)}`
  return <div ref={root} className={`choice-popup ${searchable ? 'model-select-wrap' : ''} ${className}`} onKeyDown={handleKey}
    onBlur={event => { if (open && footerAction && !event.currentTarget.contains(event.relatedTarget)) setOpen(false) }}>
    <button ref={button} type="button" className={`choice-trigger ${compact ? 'is-compact' : ''}`}
      aria-label={ariaLabel} aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? id : undefined}
      aria-activedescendant={open && !searchable && enabled[active] ? optionId(enabled[active]) : undefined}
      role={searchable ? undefined : 'combobox'} disabled={disabled} title={selected?.value}
      onClick={() => setOpen(!open)}>
      {color && <span className="model-color-dot" style={{ background: color(value) }} />}
      <span>{selected?.label || placeholder || '请选择'}</span><ChevronDown size={14} aria-hidden="true" />
    </button>
    {open && <div className={`glass-popover choice-menu ${placement.up ? 'is-up' : ''}`} style={{ maxHeight: placement.space }}>
      {searchable && <input ref={search} type="search" placeholder="搜索模型或平台…" aria-label="搜索模型或平台"
        role="combobox" aria-expanded={true} aria-controls={id} aria-autocomplete="list"
        aria-activedescendant={enabled[active] ? optionId(enabled[active]) : undefined}
        value={query} onChange={event => { setQuery(event.target.value); setActive(0) }} />}
      <div className="choice-list" ref={list} id={id} role="listbox" aria-label={ariaLabel}>
        {Array.from(groups, ([group, items]) => <div key={group} role={group ? 'group' : 'presentation'} aria-label={group || undefined}>
          {group && <div className="choice-group">{group}</div>}
          {items.map(item => <button type="button" role="option" id={optionId(item)} key={item.value}
            tabIndex={-1} className="choice-option" data-highlighted={item.value === activeValue}
            disabled={item.disabled} aria-selected={item.value === value} onMouseDown={event => event.preventDefault()}
            onClick={() => pick(item)}>
            {color && <span className="model-color-dot" style={{ background: color(item.value) }} />}
            <span>{item.label}{showId && item.label !== item.value && <small>{item.value}</small>}</span>
          </button>)}
        </div>)}
      </div>
      {visible.length === 0 && <div className="choice-empty">
        <span role="status">{options.length === 0 ? emptyText || '没有匹配项' : '没有匹配项'}</span>
      </div>}
      {footerAction && <div className="choice-footer"><button ref={footerButton} type="button" className="btn-soft-glass"
        onClick={() => { closeWithFocus(); footerAction.onClick() }}>{footerAction.label}</button></div>}
    </div>}
  </div>
}

export function GlassSelect(props: Omit<Parameters<typeof ChoicePopup>[0], 'searchable' | 'showId' | 'color' | 'open' | 'onOpenChange'>) {
  return <ChoicePopup {...props} />
}

export function DiffBlock({ content }: { content: string }) {
  const lines = content.split(/\r?\n/)
  return <div className="diff-viewer" role="region" aria-label="代码差异或输出">
    {lines.map((line, index) => {
      const cls = line.startsWith('@@') || line.startsWith('+++') || line.startsWith('---')
        ? 'is-meta'
        : line.startsWith('+')
          ? 'is-add'
          : line.startsWith('-')
            ? 'is-del'
            : ''
      return <div key={index} className={'diff-line ' + cls}>{line || ' '}</div>
    })}
  </div>
}

export interface SegOption<T extends string> {
  value: T
  label: string
  title?: string
}

export function SegmentedTabs<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  compact = false,
  disabled = false,
}: {
  options: readonly SegOption<T>[]
  value: T
  onChange: (value: T) => void
  ariaLabel: string
  compact?: boolean
  disabled?: boolean
}) {
  const trackRef = useRef<HTMLDivElement>(null)
  const btnRefs = useRef<(HTMLButtonElement | null)[]>([])
  const [thumb, setThumb] = useState<{ left: number; width: number }>({ left: 0, width: 0 })

  const measure = useCallback(() => {
    const idx = options.findIndex(item => item.value === value)
    const btn = idx >= 0 ? btnRefs.current[idx] : null
    if (!btn || btn.offsetWidth === 0) return
    setThumb({ left: btn.offsetLeft, width: btn.offsetWidth })
  }, [options, value])

  useLayoutEffect(() => {
    measure()
  }, [measure])

  useEffect(() => {
    const raf = requestAnimationFrame(measure)
    window.addEventListener('resize', measure)
    const ro = typeof ResizeObserver !== 'undefined' && trackRef.current ? new ResizeObserver(measure) : null
    if (ro && trackRef.current) ro.observe(trackRef.current)
    return () => {
      cancelAnimationFrame(raf)
      window.removeEventListener('resize', measure)
      ro?.disconnect()
    }
  }, [measure])

  return <div ref={trackRef} className={'seg-control' + (compact ? ' seg-compact' : '')} role="tablist" aria-label={ariaLabel}>
    {thumb.width > 0 && (
      <div className="seg-thumb" style={{ width: `${thumb.width}px`, transform: `translateX(${thumb.left}px)` }} />
    )}
    {options.map((item, idx) => {
      const active = item.value === value
      return <button
        key={item.value}
        ref={el => { btnRefs.current[idx] = el }}
        type="button"
        role="tab"
        aria-selected={active}
        title={item.title}
        disabled={disabled}
        className={'seg-btn' + (active ? ' is-active' : '')}
        onClick={() => { if (!disabled) onChange(item.value) }}
        onKeyDown={event => {
          if (disabled) return
          let next = -1
          if (event.key === 'ArrowRight') next = (idx + 1) % options.length
          else if (event.key === 'ArrowLeft') next = (idx - 1 + options.length) % options.length
          else if (event.key === 'Home') next = 0
          else if (event.key === 'End') next = options.length - 1
          if (next >= 0) {
            event.preventDefault()
            btnRefs.current[next]?.focus()
            onChange(options[next].value)
          }
        }}
      >
        {item.label}
      </button>
    })}
  </div>
}
