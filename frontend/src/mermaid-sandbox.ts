/// <reference types="vite/client" />
import { inertMermaidSource, isolatedPreviewPolicy, previewNonce, safeMermaidSvg } from './preview-security'

type Appearance = {
  theme: 'base' | 'dark' | 'default'
  themeVariables: Record<string, string>
}

let libraryPromise: Promise<string> | null = null
let renderQueue: Promise<void> = Promise.resolve()
const renderTimeout = 20_000

function loadLibrary() {
  if (!libraryPromise) {
    libraryPromise = import('mermaid/dist/mermaid.min.js?url').then(async ({ default: path }) => {
      const url = new URL(path, window.location.href)
      if (url.origin !== window.location.origin) throw new Error('Mermaid 构建资源必须来自本机控制台')
      const response = await fetch(url, { mode: 'same-origin', redirect: 'error' })
      if (!response.ok) throw new Error('无法加载 Mermaid 构建资源')
      return response.text()
    }).catch(error => {
      libraryPromise = null
      throw error
    })
  }
  return libraryPromise
}

// Both scripts run in a document with an opaque origin and a closed resource policy.
const bootstrap = `(function(){
  var nonce = document.currentScript.nonce;
  async function render(event){
    if (event.source !== parent || !event.data || event.data.type !== 'prism:mermaid-render') return;
    removeEventListener('message', render);
    try {
      var script = document.createElement('script');
      script.nonce = nonce;
      script.textContent = event.data.library;
      document.head.appendChild(script);
      if (!globalThis.mermaid) throw new Error('无法加载 Mermaid 渲染器');
      mermaid.initialize(event.data.config);
      var result = await mermaid.render(event.data.id, event.data.source);
      parent.postMessage({ type: 'prism:mermaid-result', svg: result.svg }, '*');
    } catch (error) {
      parent.postMessage({ type: 'prism:mermaid-result', error: String(error.message || error) }, '*');
    }
  }
  addEventListener('message', render);
  parent.postMessage({ type: 'prism:mermaid-ready' }, '*');
})()`

function renderInFrame(library: string, source: string, id: string, appearance: Appearance) {
  return new Promise<string>((resolve, reject) => {
    const iframe = document.createElement('iframe')
    iframe.title = 'Mermaid 隔离渲染'
    iframe.setAttribute('sandbox', 'allow-scripts')
    iframe.referrerPolicy = 'no-referrer'
    iframe.setAttribute('aria-hidden', 'true')
    iframe.tabIndex = -1
    iframe.style.cssText = 'position:fixed;top:0;left:-2000px;width:1200px;height:800px;visibility:hidden;border:0;pointer-events:none'
    const nonce = previewNonce()
    const policy = isolatedPreviewPolicy(nonce)
    iframe.srcdoc = `<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${policy}"></head><body><script nonce="${nonce}">${bootstrap}</script></body></html>`
    let sent = false

    function finish() {
      window.clearTimeout(timer)
      window.removeEventListener('message', receive)
      iframe.remove()
    }

    function receive(event: MessageEvent) {
      const frame = iframe.contentWindow
      if (!frame || event.source !== frame || event.origin !== 'null') return
      if (event.data?.type === 'prism:mermaid-ready' && !sent) {
        sent = true
        frame.postMessage({
          type: 'prism:mermaid-render',
          id, source, library,
          config: {
            startOnLoad: false,
            securityLevel: 'strict',
            suppressErrorRendering: true,
            maxTextSize: 50_000,
            maxEdges: 1000,
            theme: appearance.theme,
            themeVariables: appearance.themeVariables,
            htmlLabels: true,
            flowchart: { useMaxWidth: true, curve: 'basis' },
          },
        }, '*')
      } else if (sent && event.data?.type === 'prism:mermaid-result') {
        finish()
        try {
          if (typeof event.data.svg !== 'string') throw new Error(String(event.data.error || '图表渲染失败').slice(0, 500))
          const svg = safeMermaidSvg(event.data.svg)
          if (!svg) throw new Error('渲染器没有生成可安全显示的 SVG')
          resolve(svg)
        } catch (error) {
          reject(error)
        }
      }
    }

    const timer = window.setTimeout(() => {
      finish()
      reject(new Error('Mermaid 隔离渲染超时'))
    }, renderTimeout)
    window.addEventListener('message', receive)
    document.body.appendChild(iframe)
  })
}

export function enqueueRender(source: string, id: string, appearance: Appearance): Promise<string> {
  const job = renderQueue.then(async () => {
    const inert = inertMermaidSource(source)
    const library = await loadLibrary()
    return renderInFrame(library, inert, id, appearance)
  })
  renderQueue = job.then(() => undefined, () => undefined)
  return job
}
