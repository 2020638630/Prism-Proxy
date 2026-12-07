import { Check, Code2, Copy, Download, Eye, Maximize2 } from 'lucide-react'
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { downloadMermaidSvg, MermaidDiagram } from './mermaid-view'
import { DiffBlock } from './ui'
import { isolatedPreviewPolicy, previewNonce, staticPreviewMarkup } from './preview-security'

const PREVIEW_LANGS = new Set(['html', 'htm', 'svg'])
const MERMAID_LANGS = new Set(['mermaid', 'mmd'])
const RICH_HTML_HINT = /<!doctype\s+html|<html[\s>]|<svg[\s>]|<style[\s>]|<script[\s>]/i

function normalizeBoldLine(line: string): string {
  return line.replace(/(`+[^`]*?`+)|\*\*(?!\*)([^\n]+?)\*\*(?!\*)/gu, (full, inlineCode, inner, offset, str) => {
    if (inlineCode || typeof inner !== 'string') return full
    const trimmed = inner.trim()
    if (!trimmed) return full
    let lead = inner.match(/^\s*/)?.[0] ?? ''
    let trail = inner.match(/\s*$/)?.[0] ?? ''
    const before = offset > 0 ? str[offset - 1] : ''
    const afterIdx = offset + full.length
    const after = afterIdx < str.length ? str[afterIdx] : ''
    const isWord = (ch: string) => Boolean(ch) && !/[\s\p{P}\p{S}]/u.test(ch)
    const isPunct = (ch: string) => Boolean(ch) && /[\p{P}\p{S}]/u.test(ch)
    // CommonMark forbids closing `**` right after punctuation when followed immediately by a word.
    if (!lead && isWord(before) && isPunct(trimmed[0])) lead = ' '
    if (!trail && isPunct(trimmed[trimmed.length - 1]) && isWord(after)) trail = ' '
    if (!lead && !trail) return full
    return `${lead}**${trimmed}**${trail}`
  })
}

function normalizeMarkdown(source: string): string {
  const parts = source.split(/(```[\s\S]*?```|~~~[\s\S]*?~~~)/g)
  return parts
    .map((part, index) => (index % 2 === 1 ? part : part.split('\n').map(normalizeBoldLine).join('\n')))
    .join('')
}

function safeUrl(url: string): string {
  const trimmed = url.trim()
  if (!trimmed) return ''
  if (trimmed.startsWith('#') || trimmed.startsWith('/')) return trimmed
  try {
    const parsed = new URL(trimmed, 'http://localhost')
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:') {
      return url
    }
  } catch {
    return ''
  }
  return ''
}

function shouldAutoPreview(lang: string, code: string): boolean {
  if (lang === 'svg') return true
  return RICH_HTML_HINT.test(code) || code.split('\n').length >= 4
}

const heightReporter = `(function(){
  var frame;
  function measure(){
    cancelAnimationFrame(frame);
    frame=requestAnimationFrame(function(){
      var body=document.body;
      if(!body)return;
      var bounds=body.getBoundingClientRect();
      var height=Math.max(bounds.bottom+window.scrollY,body.scrollHeight);
      parent.postMessage({__prism_h:Math.ceil(height)},'*');
    });
  }
  window.addEventListener('load',measure);
  if(typeof ResizeObserver!=='undefined'&&document.body)new ResizeObserver(measure).observe(document.body);
  measure();
})()`

export function buildPreviewDocument(lang: string, code: string): string {
  const nonce = previewNonce()
  const policy = isolatedPreviewPolicy(nonce)
  const graphicLayout = lang === 'svg' ? 'display: grid; place-items: center;' : ''
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="${policy}" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<style>
  body { margin: 0; padding: 20px; ${graphicLayout} box-sizing: border-box; background: #fff; color: #18181b; font-family: system-ui, sans-serif; line-height: 1.6; }
  img, svg { max-width: 100%; height: auto; }
</style>
</head>
<body>${staticPreviewMarkup(code)}
<script nonce="${nonce}">${heightReporter}</script>
</body>
</html>`
}

export function SandboxPreview({ title, document, drawer = false }: { title: string; document: string; drawer?: boolean }) {
  const container = useRef<HTMLDivElement>(null)
  const iframeRef = useRef<HTMLIFrameElement>(null)
  const [visible, setVisible] = useState(drawer || typeof IntersectionObserver === 'undefined')
  const [height, setHeight] = useState(240)
  useEffect(() => {
    if (visible || !container.current) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setVisible(true); observer.disconnect() }
    }, { rootMargin: '200px' })
    observer.observe(container.current)
    return () => observer.disconnect()
  }, [visible])
  useEffect(() => {
    if (!visible || drawer) return
    function receive(event: MessageEvent) {
      const frame = iframeRef.current?.contentWindow
      if (!frame || event.source !== frame || event.origin !== 'null') return
      const proposed = event.data?.__prism_h
      if (typeof proposed === 'number' && Number.isFinite(proposed)) setHeight(Math.max(160, Math.min(560, Math.round(proposed))))
    }
    window.addEventListener('message', receive)
    return () => window.removeEventListener('message', receive)
  }, [visible, drawer])
  return <div className="md-frame-stage" ref={container}>
    <span className="md-frame-hint">浅色画布</span>
    {visible ? <iframe ref={iframeRef} className={`md-html-frame ${drawer ? 'is-drawer' : ''}`}
      title={title} sandbox="allow-scripts" referrerPolicy="no-referrer" srcDoc={document}
      style={drawer ? undefined : { height }} /> : <div className="md-frame-placeholder" />}
  </div>
}

type PreviewContext = {
  streaming: boolean
  isLatestTurn: boolean
  onPreviewDrawer?: (title: string, html: string, source: string, kind?: 'html' | 'mermaid') => void
}
const PreviewOptions = createContext<PreviewContext>({ streaming: false, isLatestTurn: true })

const grammarLoaders = {
  typescript: () => import('highlight.js/lib/languages/typescript'),
  javascript: () => import('highlight.js/lib/languages/javascript'),
  python: () => import('highlight.js/lib/languages/python'),
  java: () => import('highlight.js/lib/languages/java'),
  json: () => import('highlight.js/lib/languages/json'),
  yaml: () => import('highlight.js/lib/languages/yaml'),
  bash: () => import('highlight.js/lib/languages/bash'),
  sql: () => import('highlight.js/lib/languages/sql'),
  xml: () => import('highlight.js/lib/languages/xml'),
  css: () => import('highlight.js/lib/languages/css'),
  rust: () => import('highlight.js/lib/languages/rust'),
}

const languageNames = new Map([
  ['ts', 'typescript'], ['tsx', 'typescript'], ['js', 'javascript'],
  ['jsx', 'javascript'], ['py', 'python'], ['yml', 'yaml'], ['sh', 'bash'],
  ['shell', 'bash'], ['html', 'xml'], ['htm', 'xml'], ['svg', 'xml'], ['rs', 'rust'],
])

function highlightedNodes(parent: ParentNode): ReactNode[] {
  return Array.from(parent.childNodes, (node, index) => {
    if (node instanceof HTMLSpanElement) {
      const classes = Array.from(node.classList).filter(name => /^[a-z][\w-]*$/i.test(name))
      return <span key={index} className={classes.join(' ')}>{highlightedNodes(node)}</span>
    }
    return node.textContent
  })
}

function HighlightedCode({ code, lang, streaming, wrap }: {
  code: string; lang: string; streaming: boolean; wrap: boolean
}) {
  const [tokens, setTokens] = useState<{ code: string; lang: string; nodes: ReactNode[] }>()
  useEffect(() => {
    const grammar = languageNames.get(lang) ?? lang
    if (streaming || code.length > 60_000 || !Object.hasOwn(grammarLoaders, grammar)) return
    let stale = false
    const load = grammarLoaders[grammar as keyof typeof grammarLoaders]
    void Promise.all([import('highlight.js/lib/core'), load()]).then(([core, definition]) => {
      if (stale) return
      const hljs = core.default
      if (!hljs.getLanguage(grammar)) hljs.registerLanguage(grammar, definition.default)
      const template = document.createElement('template')
      template.innerHTML = hljs.highlight(code, { language: grammar, ignoreIllegals: true }).value
      setTokens({ code, lang, nodes: highlightedNodes(template.content) })
    }, () => undefined).catch(() => undefined)
    return () => { stale = true }
  }, [code, lang, streaming])

  return <pre className={'md-pre' + (wrap ? ' is-wrapped' : '')} tabIndex={wrap ? undefined : 0}>
    <code>{!streaming && tokens?.code === code && tokens.lang === lang ? tokens.nodes : code}</code>
  </pre>
}

function CodeBlock({
  lang, code,
}: {
  lang: string; code: string
}) {
  const { streaming, isLatestTurn, onPreviewDrawer } = useContext(PreviewOptions)
  const normalizedLang = lang.toLowerCase()
  const isHtmlPreview = PREVIEW_LANGS.has(normalizedLang)
  const isMermaid = MERMAID_LANGS.has(normalizedLang)
  const previewable = isHtmlPreview || isMermaid
  const [userView, setUserView] = useState<'preview' | 'code'>()
  const [mermaidSvg, setMermaidSvg] = useState('')
  const [copied, setCopied] = useState(false)
  const [wrap, setWrap] = useState(false)

  const autoView: 'preview' | 'code' = isMermaid
    ? (!streaming ? 'preview' : 'code')
    : (isHtmlPreview && isLatestTurn && !streaming && shouldAutoPreview(normalizedLang, code) ? 'preview' : 'code')
  const activeView = previewable ? (userView ?? autoView) : 'code'
  const previewDoc = useMemo(() =>
    isHtmlPreview && activeView === 'preview' ? buildPreviewDocument(normalizedLang, code) : '',
  [isHtmlPreview, activeView, normalizedLang, code])

  function copyCode() {
    void navigator.clipboard?.writeText(code).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    }, () => undefined)
  }

  return (
    <div className="md-code-block">
      <div className="md-code-head">
        <span className="md-code-lang">{normalizedLang ? normalizedLang.toUpperCase() : 'TEXT'}</span>
        <div className="md-code-actions">
          {previewable && (
            <>
              <button
                type="button"
                className={'md-code-tab' + (activeView === 'preview' ? ' is-active' : '')}
                onClick={() => setUserView('preview')}
              >
                <Eye size={13} aria-hidden="true" />
                <span>{isMermaid ? '图表' : (!isLatestTurn && activeView !== 'preview' ? '打开静态预览' : '预览')}</span>
              </button>
              <button
                type="button"
                className={'md-code-tab' + (activeView === 'code' ? ' is-active' : '')}
                onClick={() => setUserView('code')}
              >
                <Code2 size={13} aria-hidden="true" />
                <span>{isMermaid ? '源码' : '代码'}</span>
              </button>
              {onPreviewDrawer && (
                <button
                  type="button"
                  className="md-code-tab"
                  title="在右侧抽屉大屏预览"
                  onClick={() =>
                    isMermaid
                      ? onPreviewDrawer('Mermaid 流程图预览', code, code, 'mermaid')
                      : onPreviewDrawer(`${normalizedLang.toUpperCase()} 静态预览`, previewDoc || buildPreviewDocument(normalizedLang, code), code, 'html')
                  }
                >
                  <Maximize2 size={13} aria-hidden="true" />
                  <span>大屏预览</span>
                </button>
              )}
              {isMermaid && activeView === 'preview' && mermaidSvg && (
                <button
                  type="button"
                  className="md-code-tab"
                  title="导出 SVG 矢量图"
                  onClick={() => downloadMermaidSvg(mermaidSvg)}
                >
                  <Download size={13} aria-hidden="true" />
                  <span>下载 SVG</span>
                </button>
              )}
            </>
          )}
          {activeView === 'code' && <button type="button" className="md-code-tab"
            aria-label="代码自动换行" aria-pressed={wrap} onClick={() => setWrap(value => !value)}>
            {wrap ? '横向滚动' : '自动换行'}
          </button>}
          <button type="button" className="md-code-tab" onClick={copyCode}>
            {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
            <span>{copied ? '已复制' : '复制'}</span>
          </button>
        </div>
      </div>

      {activeView === 'preview' ? (
        isMermaid ? (
          <MermaidDiagram code={code} onSvgChange={setMermaidSvg} />
        ) : (
          <SandboxPreview title={`${normalizedLang.toUpperCase()} 沙箱预览`} document={previewDoc} />
        )
      ) : normalizedLang === 'diff' ? (
        <div className={wrap ? 'md-diff-wrapped' : undefined}><DiffBlock content={code} /></div>
      ) : (
        <HighlightedCode lang={normalizedLang} code={code} wrap={wrap} streaming={streaming} />
      )}
    </div>
  )
}

export function MarkdownMessage({
  content, streaming = false, isLatestTurn = true, onPreviewDrawer,
}: {
  content: string; streaming?: boolean; isLatestTurn?: boolean
  onPreviewDrawer?: PreviewContext['onPreviewDrawer']
}) {
  const normalized = useMemo(() => normalizeMarkdown(content), [content])

  const components = useMemo<Components>(() => ({
    a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer" />,
    img: ({ src, alt, title }) =>
      typeof src === 'string' && src && !/^mailto:/i.test(src)
        ? <a href={src} title={title} target="_blank" rel="noopener noreferrer">{alt || '打开图片'}</a>
        : <span>{alt}</span>,
    table: ({ node: _node, children, ...props }) => (
      <div className="md-table-wrap">
        <table {...props}>{children}</table>
      </div>
    ),
    pre: ({ node: _node, children }) => <>{children}</>,
    code: ({ node: _node, className, children, ...props }) => {
      const raw = String(children ?? '').replace(/\n$/, '')
      const match = /language-([\w+-]+)/.exec(className || '')
      const isBlock = Boolean(match) || raw.includes('\n')
      if (!isBlock) {
        return <code className="md-inline-code" {...props}>{children}</code>
      }
      return (
        <CodeBlock
          lang={match?.[1] ?? ''}
          code={raw}
        />
      )
    },
  }), [])

  return (
    <div className="md-body">
      <PreviewOptions.Provider value={{ streaming, isLatestTurn, onPreviewDrawer }}>
        <ReactMarkdown remarkPlugins={[remarkGfm]} urlTransform={safeUrl} components={components}>
          {normalized}
        </ReactMarkdown>
      </PreviewOptions.Provider>
    </div>
  )
}
