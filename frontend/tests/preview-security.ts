import { createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { buildPreviewDocument, MarkdownMessage } from '../src/markdown-view'
import { enqueueRender } from '../src/mermaid-sandbox'
import { safeMermaidSvg } from '../src/preview-security'

const resource = location.origin + '/preview-regression-resource'
const summary = document.getElementById('result')!

function check(condition: unknown, label: string) {
  if (!condition) throw new Error(label)
}

async function loadStaticPreview(lang: string, markup: string) {
  const preview = document.createElement('iframe')
  preview.sandbox.add('allow-scripts')
  preview.srcdoc = buildPreviewDocument(lang, markup)
  const height = new Promise<number>(resolve => {
    function receive(event: MessageEvent) {
      if (event.source !== preview.contentWindow || event.origin !== 'null') return
      if (typeof event.data?.__prism_h !== 'number') return
      window.removeEventListener('message', receive)
      resolve(event.data.__prism_h)
    }
    window.addEventListener('message', receive)
  })
  document.body.appendChild(preview)
  check(await height > 0, 'Trusted height reporter did not run')
  return preview
}

async function test() {
  const markdown = document.createElement('div')
  document.body.appendChild(markdown)
  const markdownRoot = createRoot(markdown)
  markdownRoot.render(createElement(MarkdownMessage, { content: '![Open sample illustration](' + resource + ')' }))
  await new Promise<void>(resolve => {
    const wait = new MutationObserver(() => {
      if (!markdown.children.length) return
      wait.disconnect()
      resolve()
    })
    wait.observe(markdown, { childList: true })
  })
  check(markdown.querySelector('a')?.href === resource, 'Markdown image must become an explicit link')
  check(!markdown.querySelector('img'), 'Markdown image is still an automatic fetch')
  markdownRoot.unmount()

  const note = `<!doctype html><html><head><style>.fixture{background-image:url("${resource}")}</style></head><body>
<h1 class="fixture">Static document</h1><a href="${resource}">Example link</a><img src="${resource}" alt="External illustration">
</body></html>`
  const html = await loadStaticPreview('html', note)
  const safeHtml = html.srcdoc
  check(safeHtml.includes('Static document'), 'Document text was lost')
  check(!safeHtml.includes('href=') && !safeHtml.includes('src='), 'Static preview retained an external navigation or resource attribute')
  check(safeHtml.indexOf('Content-Security-Policy') < safeHtml.indexOf('Static document'), 'Policy must precede preview content')
  check(html.contentDocument === null, 'Static preview unexpectedly shares the parent origin')

  const rawSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="200" height="80"><rect width="200" height="80" fill="#abcdef"/><text x="10" y="40">Static image</text><image href="${resource}" /></svg>`
  const svgFrame = await loadStaticPreview('svg', rawSvg)
  check(svgFrame.srcdoc.includes('Static image'), 'SVG geometry or text was lost')
  check(!svgFrame.srcdoc.includes(resource), 'Static SVG retained an external image')
  const exported = safeMermaidSvg(rawSvg)
  check(exported.includes('Static image'), 'SVG export dropped supported text')
  check(!exported.includes(resource), 'SVG export retained an external image')

  const appearance = { theme: 'default' as const, themeVariables: {} }
  const graph = await enqueueRender('flowchart TD\nA["Line one<br/>Line two"] --> B[Done]', 'preview-test-break', appearance)
  const parsed = new DOMParser().parseFromString(graph, 'image/svg+xml')
  check(parsed.documentElement.localName === 'svg', 'Flowchart did not return SVG')
  check(parsed.documentElement.textContent?.includes('Line one') && parsed.documentElement.textContent?.includes('Line two'), 'Flowchart labels were lost')
  check(parsed.getElementsByTagNameNS('http://www.w3.org/1999/xhtml', 'br').length === 1, 'Mermaid line break was lost')

  try {
    await enqueueRender(`flowchart TD\nA@{ img: "${resource}", label: "External illustration" }`, 'preview-test-image', appearance)
  } catch (error) {
    if (error instanceof Error && /超时/.test(error.message)) throw error
    // Engines can either omit unavailable network images or reject the diagram.
  }

  summary.textContent = 'static HTML and SVG, opaque frame, Mermaid line break, external resources'
  document.body.dataset.status = 'passed'
}

void test().catch(error => {
  summary.textContent = String(error)
  document.body.dataset.status = 'failed'
})
