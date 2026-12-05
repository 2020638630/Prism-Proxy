import { Download, RotateCcw, ZoomIn, ZoomOut } from 'lucide-react'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Notice } from './ui'
import { enqueueRender } from './mermaid-sandbox'
import { safeMermaidSvg } from './preview-security'

const MIN_ZOOM = 0.4
const MAX_ZOOM = 4

type ThemeAppearance = {
  key: string
  theme: 'base' | 'dark' | 'default'
  themeVariables: Record<string, string>
}

let renderSeq = 0

function readAppearance(): ThemeAppearance {
  const root = document.documentElement
  const isDark = root.getAttribute('data-theme') === 'dark'
  const isHigh = root.getAttribute('data-contrast') === 'high'
  const key = `${isDark ? 'dark' : 'light'}-${isHigh ? 'high' : 'normal'}`
  if (isHigh && isDark) {
    return {
      key,
      theme: 'base',
      themeVariables: {
        darkMode: 'true',
        background: '#05070A',
        primaryColor: '#0F293A',
        primaryTextColor: '#FFFFFF',
        primaryBorderColor: '#7DD3FC',
        secondaryColor: '#0E141D',
        secondaryTextColor: '#FFFFFF',
        secondaryBorderColor: '#94A3B8',
        tertiaryColor: '#1B2330',
        tertiaryTextColor: '#FFFFFF',
        tertiaryBorderColor: '#FFFFFF',
        lineColor: '#E2E8F0',
        textColor: '#FFFFFF',
        clusterBkg: '#0A0E14',
        clusterBorder: '#94A3B8',
        edgeLabelBackground: '#0E141D',
        fontFamily: '"Inter Variable", "Inter", "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif',
      },
    }
  }
  if (isHigh) {
    return {
      key,
      theme: 'base',
      themeVariables: {
        darkMode: 'false',
        background: '#FFFFFF',
        primaryColor: '#FFF0DB',
        primaryTextColor: '#000000',
        primaryBorderColor: '#111111',
        secondaryColor: '#F3F3F3',
        secondaryTextColor: '#000000',
        secondaryBorderColor: '#262626',
        tertiaryColor: '#FFFFFF',
        tertiaryTextColor: '#000000',
        tertiaryBorderColor: '#111111',
        lineColor: '#111111',
        textColor: '#000000',
        clusterBkg: '#F4F4F4',
        clusterBorder: '#262626',
        edgeLabelBackground: '#FFFFFF',
        fontFamily: '"Inter Variable", "Inter", "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif',
      },
    }
  }
  if (isDark) {
    return {
      key,
      theme: 'base',
      themeVariables: {
        darkMode: 'true',
        background: '#0C1018',
        primaryColor: '#172336',
        primaryTextColor: '#F1F5F9',
        primaryBorderColor: '#38BDF8',
        secondaryColor: '#19212F',
        secondaryTextColor: '#E2E8F0',
        secondaryBorderColor: '#60A5FA',
        tertiaryColor: '#121822',
        tertiaryTextColor: '#E2E8F0',
        tertiaryBorderColor: '#8492A6',
        lineColor: '#94A3B8',
        textColor: '#F1F5F9',
        clusterBkg: 'rgba(20, 26, 37, 0.72)',
        clusterBorder: 'rgba(186, 218, 255, 0.28)',
        edgeLabelBackground: '#141A25',
        fontFamily: '"Inter Variable", "Inter", "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif',
      },
    }
  }
  return {
    key,
    theme: 'base',
    themeVariables: {
      darkMode: 'false',
      background: '#F5F4F1',
      primaryColor: '#FFF6E8',
      primaryTextColor: '#181715',
      primaryBorderColor: '#C77416',
      secondaryColor: '#EFF5FF',
      secondaryTextColor: '#181715',
      secondaryBorderColor: '#4B7BEC',
      tertiaryColor: '#F2F1ED',
      tertiaryTextColor: '#181715',
      tertiaryBorderColor: 'rgba(28, 25, 21, 0.22)',
      lineColor: '#48433D',
      textColor: '#181715',
      clusterBkg: 'rgba(255, 255, 255, 0.72)',
      clusterBorder: 'rgba(28, 25, 21, 0.18)',
      edgeLabelBackground: '#F7F6F2',
      fontFamily: '"Inter Variable", "Inter", "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif',
    },
  }
}

export function downloadMermaidSvg(svg: string, filename = 'prism-diagram.svg') {
  const safe = safeMermaidSvg(svg)
  if (!safe) return
  const blob = new Blob([safe], { type: 'image/svg+xml;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function MermaidDiagram({
  code,
  drawer = false,
  onSvgChange,
}: {
  code: string
  drawer?: boolean
  onSvgChange?: (svg: string) => void
}) {
  const containerRef = useRef<HTMLDivElement>(null)
  const stageRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<{
    pointerId: number
    startX: number
    startY: number
    scrollLeft: number
    scrollTop: number
  } | null>(null)
  const anchorRef = useRef<{
    relX: number
    relY: number
    cursorX: number
    cursorY: number
  } | null>(null)
  const rawUid = useId()
  const safeUid = rawUid.replace(/[^a-zA-Z0-9_-]/g, '')
  const [visible, setVisible] = useState(() => drawer || typeof IntersectionObserver === 'undefined')
  const [themeKey, setThemeKey] = useState(() => readAppearance().key)
  const [svg, setSvg] = useState('')
  const [error, setError] = useState('')
  const [zoom, setZoom] = useState(1)
  const [dragging, setDragging] = useState(false)

  useEffect(() => {
    setZoom(1)
  }, [code, drawer])

  useEffect(() => {
    if (!drawer || !svg) return
    const stage = stageRef.current
    if (!stage) return
    const onWheel = (event: WheelEvent) => {
      event.preventDefault()
      if (!event.deltaY) return
      const rect = stage.getBoundingClientRect()
      const cursorX = event.clientX - rect.left
      const cursorY = event.clientY - rect.top
      anchorRef.current = {
        relX: (stage.scrollLeft + cursorX) / Math.max(1, stage.scrollWidth),
        relY: (stage.scrollTop + cursorY) / Math.max(1, stage.scrollHeight),
        cursorX,
        cursorY,
      }
      const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12
      setZoom(prev => Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Number((prev * factor).toFixed(2)))))
    }
    stage.addEventListener('wheel', onWheel, { passive: false })
    return () => stage.removeEventListener('wheel', onWheel)
  }, [drawer, svg])

  useLayoutEffect(() => {
    const anchor = anchorRef.current
    const stage = stageRef.current
    if (!anchor || !stage) return
    anchorRef.current = null
    stage.scrollLeft = anchor.relX * stage.scrollWidth - anchor.cursorX
    stage.scrollTop = anchor.relY * stage.scrollHeight - anchor.cursorY
  }, [zoom])

  useEffect(() => {
    const observer = new MutationObserver(() => {
      const next = readAppearance().key
      setThemeKey(prev => (prev === next ? prev : next))
    })
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme', 'data-contrast'],
    })
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    if (visible || !containerRef.current) return
    const observer = new IntersectionObserver(
      entries => {
        if (entries.some(entry => entry.isIntersecting)) {
          setVisible(true)
          observer.disconnect()
        }
      },
      { rootMargin: '200px' },
    )
    observer.observe(containerRef.current)
    return () => observer.disconnect()
  }, [visible])

  useEffect(() => {
    if (!visible) return
    const trimmed = code.trim()
    if (!trimmed) {
      setSvg('')
      setError('图表内容为空')
      onSvgChange?.('')
      return
    }
    let cancelled = false
    const domId = `prism-mmd-${safeUid}-${++renderSeq}`
    const appearance = readAppearance()
    setError('')
    void enqueueRender(trimmed, domId, appearance).then(
      rendered => {
        if (cancelled) return
        setSvg(rendered)
        setError('')
        onSvgChange?.(rendered)
      },
      reason => {
        if (cancelled) return
        setSvg('')
        onSvgChange?.('')
        setError(reason instanceof Error ? reason.message : '语法解析失败')
      },
    )
    return () => {
      cancelled = true
    }
  }, [visible, code, themeKey, safeUid, onSvgChange])

  if (error) {
    return (
      <div className="md-mermaid-fallback" ref={containerRef}>
        <Notice tone="warn">Mermaid 预览不可用，已显示源码：{error}</Notice>
        <pre className="md-pre"><code>{code}</code></pre>
      </div>
    )
  }

  if (!visible || !svg) {
    return (
      <div className="md-mermaid-stage" ref={containerRef}>
        <div className="md-mermaid-loading">正在渲染 Mermaid 图表…</div>
      </div>
    )
  }

  const svgUrl = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg)

  function endDrag(pointerId?: number) {
    const active = dragRef.current
    if (!active) return
    if (pointerId !== undefined && active.pointerId !== pointerId) return
    const stage = stageRef.current
    if (stage?.hasPointerCapture?.(active.pointerId)) {
      stage.releasePointerCapture(active.pointerId)
    }
    dragRef.current = null
    setDragging(false)
  }

  if (drawer) {
    return (
      <div className="md-mermaid-drawer-wrap" ref={containerRef}>
        <div className="md-mermaid-zoom-bar">
          <div className="actions">
            <button
              type="button"
              className="md-code-tab"
              aria-label="缩小图表"
              disabled={zoom <= MIN_ZOOM}
              onClick={() => setZoom(z => Math.max(MIN_ZOOM, Number((z - 0.25).toFixed(2))))}
            >
              <ZoomOut size={13} aria-hidden="true" />
              <span>缩小</span>
            </button>
            <span className="tabular md-mermaid-zoom-val">{Math.round(zoom * 100)}%</span>
            <button
              type="button"
              className="md-code-tab"
              aria-label="放大图表"
              disabled={zoom >= MAX_ZOOM}
              onClick={() => setZoom(z => Math.min(MAX_ZOOM, Number((z + 0.25).toFixed(2))))}
            >
              <ZoomIn size={13} aria-hidden="true" />
              <span>放大</span>
            </button>
            <button
              type="button"
              className="md-code-tab"
              onClick={() => setZoom(1)}
            >
              <RotateCcw size={13} aria-hidden="true" />
              <span>适应</span>
            </button>
          </div>
          <div className="actions">
            <span className="micro md-mermaid-gesture-hint">滚轮缩放 · 右键拖动</span>
            <button
              type="button"
              className="md-code-tab"
              onClick={() => downloadMermaidSvg(svg)}
            >
              <Download size={13} aria-hidden="true" />
              <span>下载 SVG</span>
            </button>
          </div>
        </div>
        <div
          ref={stageRef}
          className={'md-mermaid-drawer-stage' + (dragging ? ' is-dragging' : '')}
          onContextMenu={event => event.preventDefault()}
          onPointerDown={event => {
            if (event.button !== 2 && event.button !== 1) return
            const stage = stageRef.current
            if (!stage) return
            event.preventDefault()
            dragRef.current = {
              pointerId: event.pointerId,
              startX: event.clientX,
              startY: event.clientY,
              scrollLeft: stage.scrollLeft,
              scrollTop: stage.scrollTop,
            }
            stage.setPointerCapture?.(event.pointerId)
            setDragging(true)
          }}
          onPointerMove={event => {
            const drag = dragRef.current
            const stage = stageRef.current
            if (!drag || !stage || drag.pointerId !== event.pointerId) return
            stage.scrollLeft = drag.scrollLeft - (event.clientX - drag.startX)
            stage.scrollTop = drag.scrollTop - (event.clientY - drag.startY)
          }}
          onPointerUp={event => endDrag(event.pointerId)}
          onPointerCancel={event => endDrag(event.pointerId)}
          onLostPointerCapture={event => endDrag(event.pointerId)}
        >
          <div
            className="md-mermaid-canvas is-zoomable"
            style={{ width: `${Math.round(zoom * 100)}%` }}
          >
            <img src={svgUrl} alt="Mermaid 图表" draggable={false} />
          </div>
        </div>
      </div>
    )
  }

  return (
    <div className="md-mermaid-stage" ref={containerRef}>
      <div className="md-mermaid-canvas"><img src={svgUrl} alt="Mermaid 图表" draggable={false} /></div>
    </div>
  )
}
