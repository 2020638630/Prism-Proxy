const HTML_NS = 'http://www.w3.org/1999/xhtml'
const SVG_NS = 'http://www.w3.org/2000/svg'
const XLINK_NS = 'http://www.w3.org/1999/xlink'
const MAX_NODES = 20_000
const MAX_DEPTH = 100
const MAX_PREVIEW_LENGTH = 2_000_000

function names(items: string) {
  return new Set(items.split(' '))
}

const htmlTags = names('a abbr address article aside b bdi bdo blockquote br caption cite code col colgroup dd del details dfn div dl dt em figcaption figure footer h1 h2 h3 h4 h5 h6 header hr i img kbd li main mark menu nav ol p pre q rp rt ruby s samp section small span strong sub summary sup table tbody td th thead tfoot tr u ul var wbr')
const svgTags = names('svg g defs symbol use path rect circle ellipse line polyline polygon text tspan textPath marker linearGradient radialGradient stop clipPath mask pattern title desc image foreignObject')
const discardTags = names('script noscript iframe frame frameset object embed template title textarea audio video canvas')
const commonAttributes = names('id class title role dir lang aria-label aria-hidden aria-labelledby aria-describedby')
const htmlAttributes = names('width height colspan rowspan scope start reversed value open alt')
const svgAttributes = names('viewBox preserveAspectRatio width height x y x1 y1 x2 y2 cx cy rx ry r dx dy d points transform textLength lengthAdjust markerUnits markerWidth markerHeight refX refY orient gradientUnits gradientTransform spreadMethod fx fy fr offset clipPathUnits maskUnits maskContentUnits patternUnits patternContentUnits patternTransform')
const presentationAttributes = names('fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin stroke-miterlimit stroke-dasharray stroke-dashoffset opacity color stop-color stop-opacity vector-effect clip-path clip-rule mask marker-start marker-mid marker-end font-family font-size font-style font-weight text-anchor dominant-baseline alignment-baseline letter-spacing paint-order shape-rendering display visibility')
const cssProperties = names('background background-color border border-color border-radius border-style border-width color display dominant-baseline fill fill-opacity fill-rule font font-family font-size font-style font-weight height letter-spacing line-height margin margin-bottom margin-left margin-right margin-top marker-end marker-mid marker-start max-height max-width min-height min-width opacity overflow overflow-wrap padding padding-bottom padding-left padding-right padding-top paint-order shape-rendering stop-color stop-opacity stroke stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin stroke-miterlimit stroke-opacity stroke-width text-align text-anchor text-decoration text-overflow text-transform transform transform-origin vertical-align visibility white-space width word-break')
const cssFunctions = names('rgb rgba hsl hsla calc min max clamp scale scaleX scaleY translate translateX translateY rotate matrix skewX skewY')
const fragment = /^#[a-z\d_.:-]+$/i
const reference = /^url\(\s*#[a-z\d_.:-]+\s*\)$/i
const rasterImage = /^data:image\/(?:png|jpeg|gif|webp);base64,[a-z\d+/]+={0,2}$/i

function safeCssValue(value: string) {
  if (reference.test(value)) return true
  if (!/^[\p{L}\p{N}\s#%.,()'"/+_-]+$/u.test(value) || value.includes('/*')) return false
  return Array.from(value.matchAll(/([\p{L}][\p{L}\p{N}-]*)\s*\(/gu))
    .every(match => cssFunctions.has(match[1]))
}

function svgCssDeclarations(rule: CSSStyleDeclaration) {
  return Array.from(rule).flatMap(property => {
    const value = rule.getPropertyValue(property)
    if (!cssProperties.has(property) || !safeCssValue(value.trim())) return []
    return [property + ':' + value + (rule.getPropertyPriority(property) ? '!important' : '')]
  }).join(';')
}

function svgInlineStyle(value: string) {
  const holder = document.createElement('span')
  holder.style.cssText = value
  return svgCssDeclarations(holder.style)
}

function svgStylesheet(value: string) {
  if (typeof CSSStyleSheet === 'undefined' || !CSSStyleSheet.prototype.replaceSync) return ''
  // This sheet is never connected to a document. Imported rules are discarded.
  const sheet = new CSSStyleSheet()
  sheet.replaceSync(value)
  return Array.from(sheet.cssRules).flatMap(rule => {
    if (!(rule instanceof CSSStyleRule) || /[<>{}\\@]/.test(rule.selectorText)) return []
    const declarations = svgCssDeclarations(rule.style)
    return declarations ? [rule.selectorText + '{' + declarations + '}'] : []
  }).join('\n')
}

type CopyOptions = {
  target: Document
  exportSvg: boolean
  count: number
}

function copyStaticNode(source: Node, parent: Node, options: CopyOptions, depth = 0) {
  if (++options.count > MAX_NODES || depth > MAX_DEPTH) return
  if (source.nodeType === Node.TEXT_NODE) {
    parent.appendChild(options.target.createTextNode(source.textContent ?? ''))
    return
  }
  if (source.nodeType !== Node.ELEMENT_NODE) return
  const element = source as Element
  const { localName: name, namespaceURI: ns } = element
  if ((ns !== HTML_NS && ns !== SVG_NS) || (discardTags.has(name) && (ns !== SVG_NS || name !== 'title'))) return
  if (name === 'style') {
    if (options.exportSvg && ns !== SVG_NS) return
    const style = options.target.createElementNS(ns, 'style')
    const css = element.textContent ?? ''
    style.textContent = options.exportSvg ? svgStylesheet(css) : css.replace(/</g, '\\3c ')
    parent.appendChild(style)
    return
  }
  if (!(ns === SVG_NS ? svgTags.has(name) : htmlTags.has(name))) return

  const safe = options.target.createElementNS(ns, name)
  for (const attr of Array.from(element.attributes)) {
    const { localName: key, value, namespaceURI } = attr
    if (namespaceURI !== null && !(namespaceURI === XLINK_NS && key === 'href')) continue
    if (commonAttributes.has(key) || (ns === HTML_NS && htmlAttributes.has(key)) || (ns === SVG_NS && svgAttributes.has(key))) {
      safe.setAttribute(key, value)
    } else if (key === 'style') {
      const style = options.exportSvg ? svgInlineStyle(value) : value
      if (style) safe.setAttribute('style', style)
    } else if (ns === SVG_NS && presentationAttributes.has(key)) {
      if (safeCssValue(value)) safe.setAttribute(key, value)
    } else if (ns === SVG_NS && key === 'href' && (name === 'use' || name === 'textPath' || name === 'linearGradient' || name === 'radialGradient' || name === 'pattern') && fragment.test(value)) {
      safe.setAttribute('href', value)
    } else if (!options.exportSvg && rasterImage.test(value) && ((ns === HTML_NS && name === 'img' && key === 'src') || (ns === SVG_NS && name === 'image' && key === 'href'))) {
      safe.setAttribute(ns === SVG_NS ? 'href' : 'src', value)
    }
  }
  parent.appendChild(safe)
  for (const child of Array.from(element.childNodes)) {
    copyStaticNode(child, safe, options, depth + 1)
  }
}

export function previewNonce() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}

export function isolatedPreviewPolicy(nonce: string) {
  return [
    "default-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "connect-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "img-src data:",
    "style-src 'unsafe-inline'",
    "script-src 'nonce-" + nonce + "'",
  ].join('; ')
}

export function staticPreviewMarkup(code: string) {
  if (code.length > MAX_PREVIEW_LENGTH) return '<p>内容超过静态预览上限，请查看源码。</p>'
  const input = document.createElement('template')
  input.innerHTML = code

  // Template contents are inert. Populate a separate tree with fresh, allowlisted nodes.
  const output = document.createElement('template')
  const options = { target: output.content.ownerDocument, exportSvg: false, count: 0 }
  for (const child of Array.from(input.content.childNodes)) {
    copyStaticNode(child, output.content, options)
  }
  return output.innerHTML
}

export function inertMermaidSource(source: string) {
  if (source.length > 50_000) throw new Error('内容超过 Mermaid 预览上限')
  if (/^\s*---\s*(?:\r?\n|$)|%%\{/.test(source)) {
    throw new Error('离线预览仅使用控制台配置，请移除 Mermaid 配置指令或 frontmatter')
  }
  return source
    .replace(/<br\s*\/?\s*>/gi, '<br/>')
    // Keep line breaks and diagram arrows, but keep all other HTML out of rendering.
    .replace(/<(?!br\/>)(?=[a-z!?/:])/gi, '‹')
}

export function safeMermaidSvg(markup: string) {
  if (!markup || markup.length > MAX_PREVIEW_LENGTH || /<!\s*(?:DOCTYPE|ENTITY)/i.test(markup)) return ''
  // Mermaid serializes XHTML labels as HTML, including unclosed br tags.
  // Parse in a non-rendering fragment before reconstructing a valid SVG document.
  const parsed = document.createElement('template')
  parsed.innerHTML = markup
  const svg = parsed.content.firstElementChild
  if (svg?.namespaceURI !== SVG_NS || svg.localName !== 'svg') return ''
  const output = document.implementation.createDocument(null, null)
  copyStaticNode(svg, output, { target: output, exportSvg: true, count: 0 })
  return output.documentElement ? new XMLSerializer().serializeToString(output.documentElement) : ''
}
