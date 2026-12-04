import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'

export function PageHeader({ title, description, actions }: { title: string; description: string; actions?: ReactNode }) {
  return <header className="page-header">
    <div><h1>{title}</h1><p>{description}</p></div>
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

export function Sheet({ title, description, onClose, children }: {
  title: string; description: string; onClose: () => void; children: ReactNode
}) {
  return <Dialog.Root open onOpenChange={open => { if (!open) onClose() }}>
    <Dialog.Portal>
      <Dialog.Overlay className="overlay" />
      <Dialog.Content className="sheet">
        <Dialog.Close className="icon-button dialog-close" aria-label="关闭"><X size={16} /></Dialog.Close>
        <Dialog.Title>{title}</Dialog.Title>
        <Dialog.Description>{description}</Dialog.Description>
        {children}
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>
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
