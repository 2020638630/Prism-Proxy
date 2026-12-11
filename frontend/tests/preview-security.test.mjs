import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import assert from 'node:assert/strict'
import { setTimeout as delay } from 'node:timers/promises'
import { createServer as createVite } from 'vite'

const frontend = fileURLToPath(new URL('../', import.meta.url))
const browser = [
  process.env.PRISM_PREVIEW_BROWSER,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  '/usr/bin/chromium',
  '/usr/bin/google-chrome',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
].find(path => path && existsSync(path))
assert(browser, 'Set PRISM_PREVIEW_BROWSER to a Chromium browser executable.')

const externalHosts = new Set()
let resourceRequests = 0
const scratch = await mkdtemp(join(tmpdir(), 'prism-preview-browser-'))
const profile = join(scratch, 'chromium')
const vite = await createVite({
  root: frontend,
  cacheDir: join(scratch, 'vite-cache'),
  server: { host: '127.0.0.1', port: 0, strictPort: true },
  plugins: [{
    name: 'preview-test-resource',
    configureServer({ middlewares }) {
      middlewares.use('/preview-regression-resource', (_request, response) => {
        resourceRequests++
        response.statusCode = 204
        response.end()
      })
    },
  }],
})
const server = vite.httpServer
let child
let socket
let stderr = ''
const consoleErrors = []
let seq = 0
const pending = new Map()
const deadline = Date.now() + 40_000

async function until(read) {
  let lastError
  while (Date.now() < deadline) {
    try {
      const value = await read()
      if (value) return value
    } catch (error) {
      lastError = error
    }
    await delay(80)
  }
  throw new Error('Preview browser timed out: ' + (lastError || '') + '\n' + consoleErrors.join('\n') + '\n' + stderr.slice(-1500))
}

function cdp(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq
    const timer = setTimeout(() => {
      pending.delete(id)
      reject(new Error(method + ' timed out'))
    }, 5000)
    pending.set(id, response => {
      clearTimeout(timer)
      if (response.error) reject(new Error(response.error.message))
      else resolve(response.result)
    })
    socket.send(JSON.stringify({ id, method, params }))
  })
}

try {
  await vite.listen()
  const childArgs = [
    '--headless', '--disable-background-networking', '--disable-component-update',
    '--disable-gpu', '--no-first-run', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank',
  ]
  child = spawn(browser, childArgs, { windowsHide: true })
  child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk })
  child.on('error', error => { stderr += error.message })
  const port = await until(async () => (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0].trim())
  const target = await until(async () => {
    const response = await fetch('http://127.0.0.1:' + port + '/json/list')
    const pages = await response.json()
    return pages.find(page => page.type === 'page')
  })
  socket = new WebSocket(target.webSocketDebuggerUrl)
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true })
    socket.addEventListener('error', reject, { once: true })
  })
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data)
    if (message.id && pending.has(message.id)) {
      const finish = pending.get(message.id)
      pending.delete(message.id)
      finish(message)
    } else if (['Network.requestWillBeSent', 'Network.webSocketCreated'].includes(message.method)) {
      const url = new URL(message.params.request?.url ?? message.params.url)
      if (['http:', 'https:', 'ws:', 'wss:'].includes(url.protocol) && url.host !== '127.0.0.1:' + server.address().port) externalHosts.add(url.host)
    } else if (message.method === 'Log.entryAdded') {
      consoleErrors.push(message.params.entry.text)
    }
  })
  await cdp('Log.enable')
  await cdp('Network.enable')
  for (const [width, height] of [[1447, 802], [1024, 755]]) {
    await cdp('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false })
    const url = 'http://127.0.0.1:' + server.address().port + '/tests/preview-security.html?viewport=' + width
    await cdp('Page.navigate', { url })
    const result = await until(async () => {
      const response = await cdp('Runtime.evaluate', {
        expression: '({ url: performance.getEntriesByType("navigation")[0]?.name, status: document.body?.dataset.status, text: document.getElementById("result")?.textContent })',
        returnByValue: true,
      })
      const result = response.result.value
      return result?.url === url && result.status && result.status !== 'running' && result
    })
    assert.deepEqual([...externalHosts], [], "Preview attempted an external connection")
    assert.equal(resourceRequests, 0, 'The local probe endpoint received a preview request')
    assert.equal(result.status, 'passed', width + '×' + height + ': ' + result.text + '\\n' + consoleErrors.join('\\n'))
    console.log('Preview regression passed at ' + width + '×' + height + ' with zero external connections and zero requests to the probe endpoint.')
  }
} finally {
  socket?.close()
  if (child && child.exitCode === null) {
    const closed = new Promise(resolve => child.once('close', resolve))
    child.kill()
    await Promise.race([closed, delay(1000)])
  }
  await vite.close()
  await rm(scratch, { recursive: true, force: true, maxRetries: 4 })
}
