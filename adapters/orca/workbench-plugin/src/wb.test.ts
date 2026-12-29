import { existsSync } from 'node:fs'
import { readdir, readFile } from 'node:fs/promises'
import http from 'node:http'
import path from 'node:path'
import vm from 'node:vm'
import { assert, test } from 'orca/testing'
import { clearWbFetchChunks, getWbFetchChunk, proxyWbFetch } from './worker'

const WB_FILES = [
  'overview.html',
  'decide.html',
  'work-items.html',
  'swarm.html',
  'graph.html',
  'index.html',
  'linear.css',
  'nav.js',
  'nav.css',
  'actions.js',
  'actions.css',
  'questions.js',
  'questions.css',
  'outline.js',
  'outline.css',
  'needs.css',
  'wb-bridge.js'
]

test('src/wb assets, vendor/cytoscape.min.js, and orca-plugin.json entry points exist', async () => {
  const manifest = JSON.parse(await readFile('orca-plugin.json', 'utf8')) as {
    main?: string
    contributes?: { panels?: Array<{ id?: string; entry?: string }> }
  }
  assert.ok(manifest.main && existsSync(manifest.main), `missing plugin main: ${manifest.main}`)
  const panels = manifest.contributes?.panels || []
  assert.ok(panels.length > 0, 'orca-plugin.json must contribute at least one panel')
  for (const panel of panels) {
    assert.ok(panel.entry && existsSync(panel.entry), `missing panel entry: ${panel.entry}`)
  }

  for (const file of WB_FILES) {
    const content = await readFile(path.join('src', 'wb', file), 'utf8')
    assert.ok(content.trim().length > 0, `src/wb/${file} must be non-empty`)
  }

  const pluginVendor = (await readdir(path.join('src', 'wb', 'vendor')))
    .filter((f) => !f.startsWith('.'))
    .sort()
  assert.ok(pluginVendor.includes('cytoscape.min.js'), 'src/wb/vendor/ missing cytoscape.min.js')
  for (const file of pluginVendor) {
    const pluginBytes = await readFile(path.join('src', 'wb', 'vendor', file))
    assert.ok(pluginBytes.length > 0, `src/wb/vendor/${file} must be non-empty`)
  }

  const siteDir = process.env.LOOME_WB_SITE?.trim()
  if (siteDir) {
    for (const file of WB_FILES) {
      const pluginCopy = await readFile(path.join('src', 'wb', file), 'utf8')
      const canonical = await readFile(path.join(siteDir, file), 'utf8')
      assert.equal(pluginCopy, canonical, `Mismatch in src/wb/${file} vs LOOME_WB_SITE`)
    }
    const siteVendor = (await readdir(path.join(siteDir, 'vendor')))
      .filter((f) => !f.startsWith('.'))
      .sort()
    assert.deepEqual(pluginVendor, siteVendor, 'vendor/ file list mismatch vs LOOME_WB_SITE/vendor')
    for (const file of siteVendor) {
      const pluginBytes = await readFile(path.join('src', 'wb', 'vendor', file))
      const canonicalBytes = await readFile(path.join(siteDir, 'vendor', file))
      assert.equal(Buffer.compare(pluginBytes, canonicalBytes), 0, `Byte mismatch in src/wb/vendor/${file}`)
    }
  }
})

test('zero external CDN script/link URLs exist in any of the 5 synced workbench HTML pages', async () => {
  const externalAssetRe = /<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["']\s*(?:https?:|\/\/)[^"']+["']/gi
  for (const page of ['overview.html', 'decide.html', 'work-items.html', 'swarm.html', 'graph.html']) {
    const html = await readFile(path.join('src', 'wb', page), 'utf8')
    const matches = html.match(externalAssetRe) || []
    assert.deepEqual(matches, [], `${page} contains external CDN asset reference(s): ${matches.join(', ')}`)
  }
  const graphHtml = await readFile(path.join('src', 'wb', 'graph.html'), 'utf8')
  assert.ok(
    graphHtml.includes('<script src="./vendor/cytoscape.min.js"></script>'),
    'graph.html must load Cytoscape from ./vendor/cytoscape.min.js'
  )
})

test('all 5 workbench HTML views load wb-bridge.js, linear.css and support html.dark + narrow breakpoints', async () => {
  for (const page of ['overview.html', 'decide.html', 'work-items.html', 'swarm.html', 'graph.html']) {
    const html = await readFile(path.join('src', 'wb', page), 'utf8')
    assert.ok(html.includes('<script src="wb-bridge.js"></script>'), `${page} missing wb-bridge.js`)
    assert.ok(html.includes('<link rel="stylesheet" href="linear.css">'), `${page} missing linear.css`)
    assert.ok(html.includes('html.dark'), `${page} missing html.dark`)
    assert.ok(html.includes('max-width: 680px') || html.includes('max-width:680px'), `${page} missing 680px breakpoint`)
  }
  const linearCss = await readFile(path.join('src', 'wb', 'linear.css'), 'utf8')
  assert.ok(linearCss.includes('#5e6ad2') && linearCss.includes('#7c86f5'), 'linear.css missing Plan A Linear accents')
  const navCss = await readFile(path.join('src', 'wb', 'nav.css'), 'utf8')
  assert.ok(navCss.includes('@media (max-width: 480px)'))
  const qCss = await readFile(path.join('src', 'wb', 'questions.css'), 'utf8')
  assert.ok(qCss.includes('@media(max-width: 480px)'))
  assert.ok(qCss.includes('html.dark .wbq'))
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  assert.ok(qJs.includes('provider_label') && qJs.includes('Antigravity') && qJs.includes('active_label'), 'questions.js missing dynamic provider labels')
})

function assertStrictJsonValue(val: unknown, where = 'root'): void {
  if (val === null) return
  const t = typeof val
  if (t === 'string' || t === 'boolean') return
  if (t === 'number') {
    assert.ok(Number.isFinite(val), `${where}: non-finite number`)
    return
  }
  if (Array.isArray(val)) {
    for (let i = 0; i < val.length; i++) {
      assertStrictJsonValue(val[i], `${where}[${i}]`)
    }
    return
  }
  if (t === 'object') {
    for (const key of Object.keys(val as Record<string, unknown>)) {
      const prop = (val as Record<string, unknown>)[key]
      assert.notEqual(prop, undefined, `${where}.${key}: undefined violates JsonValue`)
      assertStrictJsonValue(prop, `${where}.${key}`)
    }
    return
  }
  assert.fail(`${where}: invalid JsonValue type ${t}`)
}

test('wb-bridge.js sends strict JsonValue payloads and handles GET data.json + POST + 204', async () => {
  const bridgeSrc = await readFile(path.join('src', 'wb', 'wb-bridge.js'), 'utf8')
  const requests: Array<{ name: string; input: unknown }> = []
  const origCalls: string[] = []

  const mockWindow: Record<string, unknown> = {
    location: { origin: 'null', href: 'about:srcdoc' },
    fetch: async (input: unknown) => {
      origCalls.push(String(input))
      return new Response('external', { status: 200 })
    },
    orca: {
      on: () => ({ dispose() {} }),
      plugin: {
        request: async (name: string, input: unknown) => {
          assertStrictJsonValue(input, 'wb.fetch.input')
          requests.push({ name, input })
          const req = input as { url: string; method: string }
          if (req.url.startsWith('/data.json')) {
            return {
              status: 200,
              headers: {
                'content-type': 'application/json',
                'content-length': '999999',
                'transfer-encoding': 'chunked'
              },
              body: JSON.stringify({ questions: [{ id: 'H-1', status: 'open', choices: ['ok'] }], errors: {} })
            }
          }
          if (req.url === '/api/empty') {
            return { status: 204, headers: { connection: 'close' }, body: '' }
          }
          return {
            status: 200,
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ ok: true })
          }
        }
      }
    }
  }

  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    document: {
      documentElement: { classList: { toggle() {} }, setAttribute() {} },
      addEventListener() {}
    },
    location: mockWindow.location,
    Response,
    Headers,
    Set,
    console: { error: () => {} }
  }
  sandbox.globalThis = sandbox

  vm.runInNewContext(bridgeSrc, sandbox, { filename: 'wb-bridge.js' })
  const bridgedFetch = mockWindow.fetch as (input: unknown, init?: Record<string, unknown>) => Promise<Response>

  // 1. GET data.json with no body (body must NOT be present as undefined)
  const res = await bridgedFetch('data.json?t=123', { cache: 'no-store' })
  assert.equal(res.ok, true)
  assert.equal(res.status, 200)
  const parsed = (await res.json()) as { questions: Array<{ id: string }>; errors: Record<string, unknown> }
  assert.equal(parsed.questions[0].id, 'H-1')
  assert.deepEqual(parsed.errors, {})
  assert.equal(requests.length, 1)
  assert.equal('body' in (requests[0].input as Record<string, unknown>), false)

  // 2. POST /api/answer with string body
  const postRes = await bridgedFetch('/api/answer', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ id: 'H-1', choice: 'ok' })
  })
  assert.equal(postRes.ok, true)
  assert.deepEqual(await postRes.json(), { ok: true })
  assert.equal((requests[1].input as Record<string, unknown>).body, '{"id":"H-1","choice":"ok"}')

  // 3. Null-body status 204 must not throw in new Response()
  const emptyRes = await bridgedFetch('/api/empty')
  assert.equal(emptyRes.status, 204)

  // 4. External URL falls through to original fetch
  const extRes = await bridgedFetch('https://example.com/ping')
  assert.equal(await extRes.text(), 'external')
  assert.deepEqual(origCalls, ['https://example.com/ping'])
})

test('WI-86cbb216: wb-bridge.js + proxyWbFetch + getWbFetchChunk end-to-end >1.3 MiB /data.json under 1 MiB IPC cap', async () => {
  const bridgeSrc = await readFile(path.join('src', 'wb', 'wb-bridge.js'), 'utf8')
  const items = Array.from({ length: 12000 }, (_, i) => ({
    id: `IT-${i}`,
    title: `工作项 "${i}" 😀`,
    summary: '测试超过 1 MiB 的大响应分片传输与无损重组 😀'
  }))
  const expectedObj = { items, errors: {} }
  const expectedJson = JSON.stringify(expectedObj)
  assert.ok(Buffer.byteLength(expectedJson, 'utf8') > 1.3 * 1024 * 1024)

  const server = http.createServer((req, res) => {
    if (req.url === '/api/token') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ token: 'ok' }))
      return
    }
    res.writeHead(200, { 'content-type': 'application/json; charset=utf-8' })
    res.end(expectedJson)
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()))
  const addr = server.address() as { port: number }
  const prevUrl = process.env.LOOME_WB_URL
  process.env.LOOME_WB_URL = `http://127.0.0.1:${addr.port}`

  try {
    const ipcMethods: string[] = []
    const mockWindow: Record<string, unknown> = {
      location: { origin: 'null', href: 'about:srcdoc' },
      fetch: async () => new Response('external', { status: 200 }),
      orca: {
        on: () => ({ dispose() {} }),
        plugin: {
          request: async (name: string, input: unknown) => {
            ipcMethods.push(name)
            let out: unknown
            if (name === 'wb.fetch') {
              out = await proxyWbFetch(input as { url: string; method?: string })
            } else if (name === 'wb.fetch.chunk') {
              out = getWbFetchChunk(input as { chunkId: string; index: number })
            } else {
              throw new Error(`Unexpected IPC method: ${name}`)
            }
            const ipcBytes = Buffer.byteLength(JSON.stringify(out), 'utf8')
            if (ipcBytes >= 1024 * 1024) {
              throw new Error(`${name} answered with more than 1 MiB (${ipcBytes} bytes)`)
            }
            return out
          }
        }
      }
    }
    const sandbox: Record<string, unknown> = {
      window: mockWindow,
      document: {
        documentElement: { classList: { toggle() {} }, setAttribute() {} },
        addEventListener() {}
      },
      location: mockWindow.location,
      Response,
      Headers,
      Set,
      console: { error: () => {} }
    }
    sandbox.globalThis = sandbox

    vm.runInNewContext(bridgeSrc, sandbox, { filename: 'wb-bridge.js' })
    const bridgedFetch = mockWindow.fetch as (input: unknown, init?: Record<string, unknown>) => Promise<Response>

    const res = await bridgedFetch('data.json?t=1')
    assert.equal(res.status, 200)
    assert.equal(res.ok, true)
    const parsed = await res.json()
    assert.deepEqual(parsed, expectedObj)
    assert.equal(ipcMethods[0], 'wb.fetch')
    assert.ok(ipcMethods.filter((m) => m === 'wb.fetch.chunk').length >= 2)
  } finally {
    clearWbFetchChunks()
    if (prevUrl === undefined) delete process.env.LOOME_WB_URL
    else process.env.LOOME_WB_URL = prevUrl
    await new Promise<void>((resolve) => server.close(() => resolve()))
  }
})

test('WI-86cbb216: wb-bridge.js rejects malformed chunk metadata and mid-stream chunk errors', async () => {
  const bridgeSrc = await readFile(path.join('src', 'wb', 'wb-bridge.js'), 'utf8')
  const runWithMock = async (
    handler: (name: string, input: unknown) => Promise<unknown>
  ): Promise<Response> => {
    const mockWindow: Record<string, unknown> = {
      location: { origin: 'null', href: 'about:srcdoc' },
      fetch: async () => new Response('external', { status: 200 }),
      orca: {
        on: () => ({ dispose() {} }),
        plugin: { request: handler }
      }
    }
    const sandbox: Record<string, unknown> = {
      window: mockWindow,
      document: {
        documentElement: { classList: { toggle() {} }, setAttribute() {} },
        addEventListener() {}
      },
      location: mockWindow.location,
      Response,
      Headers,
      Set,
      console: { error: () => {} }
    }
    sandbox.globalThis = sandbox
    vm.runInNewContext(bridgeSrc, sandbox, { filename: 'wb-bridge.js' })
    const bridgedFetch = mockWindow.fetch as (input: unknown) => Promise<Response>
    return bridgedFetch('data.json?t=1')
  }

  // Empty, missing, or non-string chunkId (including chunkCount without chunkId)
  for (const badId of [undefined, '', 123]) {
    await assert.rejects(
      () => runWithMock(async () => ({ status: 200, headers: {}, body: 'a', chunkId: badId, chunkCount: 2 })),
      /invalid chunkId/
    )
  }

  // Invalid chunkCount (1, 1025, 1.5)
  for (const badCount of [1, 1025, 1.5]) {
    await assert.rejects(
      () => runWithMock(async () => ({ status: 200, headers: {}, body: 'a', chunkId: 'cid-1', chunkCount: badCount })),
      /invalid chunkCount/
    )
  }

  // Malformed wb.fetch.chunk response (missing or non-string chunk)
  for (const badPart of [null, {}, { chunk: 42 }]) {
    await assert.rejects(
      () =>
        runWithMock(async (name) => {
          if (name === 'wb.fetch') return { status: 200, headers: {}, body: 'a', chunkId: 'cid-1', chunkCount: 2 }
          return badPart
        }),
      /invalid chunk/
    )
  }

  // Mid-stream wb.fetch.chunk rejection
  await assert.rejects(
    () =>
      runWithMock(async (name, input) => {
        if (name === 'wb.fetch') return { status: 200, headers: {}, body: 'a', chunkId: 'cid-1', chunkCount: 3 }
        const req = input as { index: number }
        if (req.index === 1) return { chunk: 'b' }
        throw new Error('chunk 2 expired')
      }),
    /chunk 2 expired/
  )
})

test('work-items.html uses flex-column viewport layout so hidden .top header never leaves a blank bottom gap', async () => {
  const html = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const ruleBody = (selectorRe: RegExp): string => {
    const m = html.match(new RegExp(`(?:^|[\\n}])\\s*${selectorRe.source}\\s*\\{([^}]*)\\}`, 'i'))
    assert.ok(m, `work-items.html missing CSS rule matching ${selectorRe}`)
    return m[1]
  }

  assert.ok(
    !/\.app\s*\{[^}]*grid-template-rows:\s*auto\s+auto\s+1fr/i.test(html),
    'work-items.html .app must not use grid-template-rows: auto auto 1fr (breaks when .top.wbn-hide is hidden)'
  )

  const bodyRule = ruleBody(/body/)
  assert.match(bodyRule, /display:\s*flex\b/i)
  assert.match(bodyRule, /flex-direction:\s*column\b/i)
  assert.match(bodyRule, /overflow:\s*hidden\b/i)

  const appRule = ruleBody(/\.app/)
  assert.match(appRule, /flex:\s*1\s+1\s+auto\b/i)
  assert.match(appRule, /min-height:\s*0\b/i)
  assert.match(appRule, /display:\s*flex\b/i)
  assert.match(appRule, /flex-direction:\s*column\b/i)

  const topBarRule = ruleBody(/\.top,\s*\.bar/)
  assert.match(topBarRule, /flex:\s*none\b/i)

  assert.ok(
    !/\.main,\s*(?:\.app\s*>\s*)?\.decide\s*\{/i.test(html),
    'work-items.html must exclude .bar from .decide flex-fill rule (use .app > .decide:not(.bar) or #decide)'
  )
  const fillRule = ruleBody(/\.main/)
  assert.match(fillRule, /flex:\s*1\s+1\s+auto\b/i)
  assert.match(fillRule, /min-height:\s*0\b/i)
})

test('Scheme B unified Work Item UI contracts hold across nav, overview, graph, work-items, questions, actions', async () => {
  const nav = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  assert.ok(nav.includes("file: 'work-items.html'") && nav.includes("t: '工作项'"))
  assert.ok(nav.includes("file: 'overview.html'") && nav.includes("file: 'decide.html'"))
  assert.ok(!nav.includes("file: 'swarm.html'") && !nav.includes("file: 'graph.html'"))
  assert.ok(!nav.includes('inbox.html') && !nav.includes('收件箱'))
  assert.ok(nav.includes('isEmbed') && nav.includes("p.delete('layout')"))

  const navCss = await readFile(path.join('src', 'wb', 'nav.css'), 'utf8')
  assert.ok(navCss.includes('grid-template-columns: repeat(3, minmax(0, 1fr))'))

  const overview = await readFile(path.join('src', 'wb', 'overview.html'), 'utf8')
  assert.ok(overview.includes('工作项生命周期漏斗'))
  assert.ok(overview.includes('全部项目'))
  assert.ok(overview.includes("project: 'all'"))
  assert.ok(overview.includes('item.project'))
  assert.ok(overview.includes('work-items.html'))
  assert.ok(overview.includes("'decide.html'"))

  const graph = await readFile(path.join('src', 'wb', 'graph.html'), 'utf8')
  assert.ok(graph.includes('父工作项') && graph.includes('工作项') && graph.includes('work_items'))
  assert.ok(graph.includes("group: 'parent'"))
  assert.ok(graph.includes('wb-graph-sync') && graph.includes('embedFilter'))

  const wi = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  assert.ok(wi.includes("ui.mode = ['active', 'triage', 'future', 'all'].includes(ui.mode) ? ui.mode : 'active'"))
  assert.ok(wi.includes("ui.layout = ['list', 'card', 'graph'].includes(ui.layout) ? ui.layout : 'list'"))
  assert.ok(wi.includes('执行中') && wi.includes('待分拣') && wi.includes('未来/挂起') && wi.includes('!isWorkItemTriage(wi)'))
  assert.ok(wi.includes('独立会话') && wi.includes('attachAgentsToWorkItems') && wi.includes('renderCards') && wi.includes('wb-graph-sync'))
  assert.ok(!wi.includes("mode-decide"))

  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  assert.ok(qJs.includes("'WORK_ITEM:'") && qJs.includes("'work_item_decide'") && qJs.includes('work_item_triage'))
  assert.ok(qJs.includes("record_kind === 'work_item'") && qJs.includes('WI-20261127-003'))

  const actions = await readFile(path.join('src', 'wb', 'actions.js'), 'utf8')
  assert.ok(actions.includes('work_item_start') && actions.includes('opts.work_item'))
})

test('IT-f975455f: nav.js removes 更新于 freshness display and hides .wbn-upd unless a fetch error occurs', async () => {
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  const navCss = await readFile(path.join('src', 'wb', 'nav.css'), 'utf8')

  assert.equal(navJs.includes('更新于'), false, 'nav.js must not display 更新于 freshness text')
  assert.equal(navJs.includes('加载中…'), false, 'nav.js must not display 加载中…')
  assert.equal(navJs.includes('正在刷新状态…'), false, 'nav.js must not display 正在刷新状态…')
  assert.equal(/setInterval\s*\(\s*tick\s*,\s*1000\s*\)/.test(navJs), false, 'nav.js must not run a 1s tick interval')
  assert.match(navCss, /\.wbnav\s+\.wbn-upd\[hidden\]\s*\{\s*display:\s*none\b/i, 'nav.css must hide .wbn-upd[hidden]')

  type MockEl = {
    tagName: string
    className: string
    hidden: boolean
    style: Record<string, string>
    children: MockEl[]
    _text: string
    textContent: string
    classList: {
      add: (...cls: string[]) => void
      remove: (...cls: string[]) => void
      toggle: (cls: string, force?: boolean) => void
      contains: (cls: string) => boolean
    }
    setAttribute: (k: string, v: string) => void
    append: (...nodes: MockEl[]) => void
    replaceChildren: (...nodes: MockEl[]) => void
    getBoundingClientRect: () => { height: number }
    onclick?: () => unknown
    onkeydown?: (e: { key: string; preventDefault: () => void; stopPropagation: () => void }) => unknown
  }

  const makeEl = (tag: string): MockEl => {
    const el: MockEl = {
      tagName: tag.toUpperCase(),
      className: '',
      hidden: false,
      style: {},
      children: [],
      _text: '',
      get textContent() {
        if (this.children.length) return this.children.map((c) => c.textContent).join('')
        return this._text
      },
      set textContent(v: string) {
        this.children = []
        this._text = v == null ? '' : String(v)
      },
      classList: {
        add(...cls: string[]) {
          const set = new Set(el.className.split(/\s+/).filter(Boolean))
          for (const c of cls) set.add(c)
          el.className = Array.from(set).join(' ')
        },
        remove(...cls: string[]) {
          const removeSet = new Set(cls)
          el.className = el.className.split(/\s+/).filter((c) => c && !removeSet.has(c)).join(' ')
        },
        toggle(cls: string, force?: boolean) {
          const has = el.classList.contains(cls)
          const next = force === undefined ? !has : Boolean(force)
          if (next) el.classList.add(cls)
          else el.classList.remove(cls)
        },
        contains(cls: string) {
          return el.className.split(/\s+/).includes(cls)
        }
      },
      setAttribute() {},
      append(...nodes: MockEl[]) {
        this.children.push(...nodes)
      },
      replaceChildren(...nodes: MockEl[]) {
        this.children = [...nodes]
      },
      getBoundingClientRect() {
        return { height: 40 }
      }
    }
    return el
  }

  const findByClass = (root: MockEl, cls: string): MockEl | null => {
    if (root.classList.contains(cls)) return root
    for (const child of root.children) {
      const hit = findByClass(child, cls)
      if (hit) return hit
    }
    return null
  }

  const okResponse = () => ({
    ok: true,
    json: async () => ({
      generated_at: new Date().toISOString(),
      questions: [],
      sessions: [],
      errors: {},
      loome: { enabled: true, admission: { admit: true } }
    })
  })

  let navBar: MockEl | null = null
  let fetchImpl: () => Promise<unknown> = async () => okResponse()
  let deferredResolve: ((val: unknown) => void) | null = null
  let fetchCalls = 0
  const takeResolve = (): ((val: unknown) => void) => {
    assert.ok(deferredResolve)
    const fn = deferredResolve
    deferredResolve = null
    return fn
  }
  const intervals: Array<number> = []
  const mockWindow: Record<string, unknown> = {
    addEventListener() {}
  }
  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    document: {
      activeElement: null,
      documentElement: {
        classList: { add() {}, toggle() {} },
        style: { setProperty() {} }
      },
      body: {
        prepend(node: MockEl) {
          navBar = node
        }
      },
      createElement: makeEl,
      addEventListener() {}
    },
    location: { pathname: '/decide.html', search: '', href: '' },
    fetch: () => {
      fetchCalls += 1
      return fetchImpl()
    },
    setInterval: (_fn: unknown, ms: number) => {
      intervals.push(ms)
      return intervals.length
    },
    setTimeout,
    Date
  }
  sandbox.globalThis = sandbox

  // Hold initial poll() in flight so we can assert initial hidden/empty state before completion.
  fetchImpl = () =>
    new Promise((resolve) => {
      deferredResolve = resolve
    })

  vm.runInNewContext(navJs, sandbox, { filename: 'nav.js' })
  assert.ok(navBar, 'nav.js must prepend the nav bar')
  const bar = navBar as MockEl
  const upd = findByClass(bar, 'wbn-upd')
  const dot = findByClass(bar, 'wbn-dot')
  assert.ok(upd && dot, 'nav.js must create .wbn-upd and .wbn-dot')
  assert.deepEqual(intervals, [15000], 'nav.js should only schedule the 15s poll interval')

  const wbData = mockWindow.WBData as { poll: () => Promise<unknown>; changed: (broadcast?: boolean) => Promise<unknown> }

  // 0. Initial state before first poll() completes -> hidden and empty
  assert.equal(upd.hidden, true, '.wbn-upd must be hidden before initial poll completes')
  assert.equal(upd.textContent, '')

  // 1. Initial poll succeeds -> .wbn-upd remains hidden and has no freshness text
  takeResolve()(okResponse())
  await wbData.poll()
  assert.equal(upd.hidden, true, '.wbn-upd must be hidden when fetch succeeds')
  assert.equal(upd.textContent, '')
  assert.equal(bar.textContent.includes('更新于'), false)

  // Normal changed() without prior error keeps .wbn-upd hidden
  fetchImpl = () =>
    new Promise((resolve) => {
      deferredResolve = resolve
    })
  const normalChangedP = wbData.changed(false)
  assert.equal(upd.hidden, true, '.wbn-upd must stay hidden during normal changed()')
  assert.equal(upd.textContent, '')
  takeResolve()(okResponse())
  await normalChangedP

  // 2a. Fetch fails with !r.ok -> .wbn-upd becomes visible with retry prompt
  fetchImpl = async () => ({ ok: false, json: async () => ({}) })
  await wbData.poll()
  assert.equal(upd.hidden, false, '.wbn-upd must be visible on !r.ok response')
  assert.match(upd.textContent, /重试/)

  // 2b. Fetch fails with d.errors.loome -> .wbn-upd becomes visible with retry prompt
  fetchImpl = async () => okResponse()
  await wbData.poll()
  assert.equal(upd.hidden, true)
  fetchImpl = async () => ({
    ok: true,
    json: async () => ({ errors: { loome: 'timeout' } })
  })
  await wbData.poll()
  assert.equal(upd.hidden, false, '.wbn-upd must be visible on d.errors.loome')
  assert.match(upd.textContent, /重试/)

  // 3. Clicking .wbn-upd shows '正在重试…' while in flight; second click & changed(false) keep it visible
  fetchImpl = () =>
    new Promise((resolve) => {
      deferredResolve = resolve
    })
  assert.equal(typeof upd.onclick, 'function', '.wbn-upd must remain clickable for retry')
  const callsBeforeRetry = fetchCalls
  const retryP = (upd.onclick as () => Promise<unknown>)()
  assert.equal(fetchCalls, callsBeforeRetry + 1)
  assert.equal(upd.hidden, false, '.wbn-upd must remain visible during retry')
  assert.equal(upd.textContent, '正在重试…')

  // Second click during in-flight retry must be a no-op and keep '正在重试…' visible
  ;(upd.onclick as () => unknown)()
  assert.equal(fetchCalls, callsBeforeRetry + 1, 'second click during retry must not start an overlapping fetch')
  assert.equal(upd.hidden, false)
  assert.equal(upd.textContent, '正在重试…')

  // Incoming changed(false) (e.g. BroadcastChannel) during in-flight retry must also keep '正在重试…' visible
  const concurrentChangedP = wbData.changed(false)
  assert.equal(upd.hidden, false, 'changed(false) during in-flight retry must keep .wbn-upd visible')
  assert.equal(upd.textContent, '正在重试…')

  takeResolve()(okResponse())
  await Promise.all([retryP, concurrentChangedP])
  assert.equal(upd.hidden, true, '.wbn-upd must hide again once retry succeeds')
  assert.equal(upd.textContent, '')

  // 4. Keyboard Enter and Space trigger retry on .wbn-upd after a fetch error
  assert.equal(typeof upd.onkeydown, 'function', '.wbn-upd must support keyboard retry')
  for (const key of ['Enter', ' ']) {
    fetchImpl = async () => {
      throw new Error('network down')
    }
    await wbData.poll()
    assert.equal(upd.hidden, false)

    fetchImpl = async () => okResponse()
    let prevented = false
    let stopped = false
    ;(upd.onkeydown as (e: { key: string; preventDefault: () => void; stopPropagation: () => void }) => unknown)({
      key,
      preventDefault: () => {
        prevented = true
      },
      stopPropagation: () => {
        stopped = true
      }
    })
    await new Promise((resolve) => setTimeout(resolve, 0))
    assert.equal(prevented, true, `${key} retry must call preventDefault()`)
    assert.equal(stopped, true, `${key} retry must call stopPropagation()`)
    assert.equal(upd.hidden, true, `${key} retry must hide .wbn-upd once recovered`)
  }
})

test('work-items.html isolates conditional, deferred, and pure pre_release items out of 待分拣 into 未来/挂起', async () => {
  const html = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const ovHtml = await readFile(path.join('src', 'wb', 'overview.html'), 'utf8')
  assert.ok(html.includes('FUTURE_WHY_ZH') && html.includes('发版前门控'), 'work-items.html must label pre_release future items')
  assert.ok(ovHtml.includes('FUTURE_WHY_TAGS') && ovHtml.includes('发版前门控'), 'overview.html must label pre_release future items')

  const start = html.indexOf('const WI_STATUS_ZH')
  const end = html.lastIndexOf('/* ---------- toolbar ---------- */')
  assert.ok(start > 0 && end > start, 'unable to extract work-items.html classification helpers')
  const helperBlock = html.slice(html.indexOf('const CLOSED_OR_ACTIVE_WI'), html.indexOf('const HITL_RANK'))
    + '\n'
    + html.slice(html.indexOf('function ts(v)'), html.indexOf('function rel(t)'))
    + '\n'
    + html.slice(html.indexOf('function wiGatingReasons(wi)'), end)

  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  const storage = new Map<string, string>()
  const qWin: Record<string, unknown> = {
    location: { search: '' },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, String(v)) },
      removeItem: (k: string) => { storage.delete(k) },
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
    },
    document: {
      createElement: () => ({}),
      createTextNode: () => ({}),
      body: {},
    },
    Node: { [Symbol.hasInstance]: (x: unknown) => Boolean(x && typeof x === 'object' && 'nodeType' in (x as Record<string, unknown>)) },
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp, Error, Promise,
    parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
    setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
    addEventListener: () => {}, removeEventListener: () => {},
  }
  qWin.window = qWin
  qWin.globalThis = qWin
  vm.runInNewContext(qJs, qWin)

  const ctx: Record<string, unknown> = { Date, Set, Array, Object, Boolean, window: { WBQuestions: qWin.WBQuestions } }
  vm.runInNewContext(helperBlock, ctx)
  const isTriage = ctx.isWorkItemTriage as (wi: Record<string, unknown>) => boolean
  const isFuture = ctx.isWorkItemFuture as (wi: Record<string, unknown>) => boolean
  const isAuto = ctx.isWorkItemAutoHandled as (wi: Record<string, unknown>) => boolean
  const reason = ctx.wiFutureReason as (wi: Record<string, unknown>) => string

  // Plain actionable intake -> triage, not future
  const plain = { id: 'wi-1', status: 'intake' }
  assert.equal(isTriage(plain), true)
  assert.equal(isFuture(plain), false)

  // Pure pre_release (blocks_release / warns_release / pre_release_modes) WITHOUT text trigger -> future, NOT triage
  for (const wi of [
    { id: 'wi-p1', status: 'intake', blocks_release: ['wi-rel'] },
    { id: 'wi-p2', status: 'intake', warns_release: ['wi-rel'] },
    { id: 'wi-p3', status: 'intake', pre_release_modes: { 'wi-rel': { source: 'explicit', confirmed: true } } },
    { id: 'wi-p4', status: 'ready', pre_release_mode_source: 'auto' }
  ]) {
    assert.equal(isTriage(wi), false, `pre_release ${wi.id} must not be in triage`)
    assert.equal(isFuture(wi), true, `pre_release ${wi.id} must be in future`)
    assert.equal(reason(wi), 'pre_release')
  }

  // Trigger / triggers / blocked_by / future revisit_at -> future, NOT triage
  for (const [wi, expReason] of [
    [{ id: 'wi-t1', status: 'intake', trigger: 'after release' }, 'trigger'],
    [{ id: 'wi-t2', status: 'intake', triggers: ['after merge'] }, 'trigger'],
    [{ id: 'wi-b1', status: 'intake', blocked_by: [{ id: 'wi-dep' }] }, 'blocked'],
    [{ id: 'wi-r1', status: 'intake', revisit_at: '2099-01-01T10:00:00Z' }, 'revisit'],
    [{ id: 'wi-d1', status: 'deferred' }, 'deferred']
  ] as Array<[Record<string, unknown>, string]>) {
    assert.equal(isTriage(wi), false, `${wi.id} must not be in triage`)
    assert.equal(isFuture(wi), true, `${wi.id} must be in future`)
    assert.equal(reason(wi), expReason)
  }

  // Overdue deferred -> surfaces in triage, NOT future
  const overdue = { id: 'wi-ov', status: 'deferred', revisit_at: '2020-01-01T00:00:00Z', overdue: true }
  assert.equal(isTriage(overdue), true)
  assert.equal(isFuture(overdue), false)

  // Target work item with incoming pre_release summary dict stays in triage if status === 'intake'
  const target = { id: 'wi-tgt', status: 'intake', pre_release: { hard_open: 2, soft_open: 0 } }
  assert.equal(isTriage(target), true)
  assert.equal(isFuture(target), false)

  // Cleared pre-release item (target closed -> backend emits gated: false even if pre_release_mode_source remains) -> triage, NOT future
  const cleared = { id: 'wi-cleared', status: 'intake', gated: false, pre_release_mode_source: 'explicit' }
  assert.equal(isTriage(cleared), true)
  assert.equal(isFuture(cleared), false)

  // Agent auto-handled bugs (WI-4ebe1669 / D-be0a6300) stay out of triage unless blocked/failed/questions/explicit false
  const autoExplicit = {
    id: 'wi-auto-1', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
    agent_auto_handled: true
  }
  assert.equal(isTriage(autoExplicit), false, 'agent_auto_handled=true must not appear in triage')
  assert.equal(isFuture(autoExplicit), false, 'agent_auto_handled=true is not future/snoozed')

  const autoFallback = {
    id: 'wi-auto-2', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true }
  }
  assert.equal(isTriage(autoFallback), false, 'rule_match.auto_start bug awaiting repro must not appear in triage')

  const autoBlocked = {
    id: 'wi-auto-blk', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
    repro_attempt: { outcome: 'blocked', needs: 'credentials' }
  }
  assert.equal(isTriage(autoBlocked), true, 'blocked auto bug must surface in triage')

  const autoQuestions = {
    id: 'wi-auto-q', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
    prep_state: 'fresh', prep: { questions: ['Need owner choice?'] }
  }
  assert.equal(isTriage(autoQuestions), true, 'auto bug with fresh prep.questions must surface in triage')

  const autoBackendFalse = {
    id: 'wi-auto-off', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
    agent_auto_handled: false
  }
  assert.equal(isTriage(autoBackendFalse), true, 'explicit agent_auto_handled=false (e.g. autopilot_off) must surface in triage')

  // Gated auto-start bug must be future, NOT auto-handled
  const autoGated = {
    id: 'wi-auto-gated', status: 'intake', bucket: 'work', type: 'bug',
    rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
    trigger: 'after deploy'
  }
  assert.equal(isFuture(autoGated), true)
  assert.equal(isAuto(autoGated), false)
  assert.equal(isTriage(autoGated), false)

  // WBQuestions.normalize / WBQuestions.count also filter agent_auto_handled items out of 待决策
  const WBQ = qWin.WBQuestions as {
    normalize: (d: unknown) => Array<{ id: string }>
    count: (d: unknown) => number
  }
  const wbData = {
    questions: [],
    work_item_triage: [
      { id: 'wi-plain', alias: 'WI-P', status: 'intake', bucket: 'work', type: 'feature', title: 'Owner triage' },
      autoExplicit,
      autoFallback,
      autoBlocked,
      autoQuestions,
      autoBackendFalse,
    ],
  }
  const normIds = Array.from(WBQ.normalize(wbData).map(x => x.id))
  assert.deepEqual(normIds, [
    'WORK_ITEM:wi-plain',
    'WORK_ITEM:wi-auto-blk',
    'WORK_ITEM:wi-auto-q',
    'WORK_ITEM:wi-auto-off',
  ])
  assert.equal(WBQ.count(wbData), 4)
})

test('WBActions.workItemQuickActions and overview/work-items modeHref behave correctly (WI-1d7e71ca)', async () => {
  const actionsJs = await readFile(path.join('src', 'wb', 'actions.js'), 'utf8')
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const ovHtml = await readFile(path.join('src', 'wb', 'overview.html'), 'utf8')

  // Minimal DOM harness supporting classList, children, event listeners, focus, and fetch
  class El {
    tagName: string
    className = ''
    textContent = ''
    children: El[] = []
    style: Record<string, string> = {}
    dataset: Record<string, string> = {}
    attrs: Record<string, string> = {}
    listeners: Record<string, Array<(e: unknown) => void>> = {}
    isConnected = true
    disabled = false
    value = ''
    type = ''
    href = ''
    title = ''
    placeholder = ''
    rows = 0
    maxLength = 0
    classList = {
      add: (c: string) => { if (!this.className.split(/\s+/).includes(c)) this.className = (this.className + ' ' + c).trim() },
      contains: (c: string) => this.className.split(/\s+/).includes(c),
    }
    constructor(tag: string) { this.tagName = tag.toUpperCase() }
    append(...nodes: Array<El | string>) {
      for (const n of nodes) if (n != null && n !== '') this.children.push(typeof n === 'string' ? new TextEl(n) : n)
    }
    replaceChildren(...nodes: Array<El | string>) { this.children = []; this.append(...nodes) }
    setAttribute(k: string, v: string) { this.attrs[k] = String(v) }
    addEventListener(ev: string, fn: (e: unknown) => void) { (this.listeners[ev] ||= []).push(fn) }
    click() {
      const ev = { stopPropagation() {}, preventDefault() {} }
      for (const fn of this.listeners.click || []) fn(ev)
    }
    focus() { doc.activeElement = this }
    querySelector(sel: string): El | null {
      const tag = sel.toUpperCase()
      return this.all.find(e => e !== this && e.tagName === tag) || null
    }
    get all(): El[] {
      const out: El[] = [this]
      for (const c of this.children) out.push(...c.all)
      return out
    }
  }
  class TextEl extends El {
    constructor(t: string) { super('#text'); this.textContent = t }
  }
  const doc = {
    activeElement: null as El | null,
    createElement: (tag: string) => new El(tag),
    createTextNode: (t: string) => new TextEl(t),
  }
  const calls: Array<{ url: string; body: Record<string, unknown>; headers: Record<string, string> }> = []
  let nextFail: { status: number; body: Record<string, unknown> } | null = null
  let changedCount = 0
  const fetchMock = async (url: string, opts: { body?: string; headers?: Record<string, string> } = {}) => {
    if (url === '/api/token') {
      return { ok: true, status: 200, clone() { return this }, json: async () => ({ token: 'tok-123' }) }
    }
    const body = JSON.parse(opts.body || '{}')
    calls.push({ url, body, headers: opts.headers || {} })
    if (nextFail) {
      const f = nextFail; nextFail = null
      return { ok: f.status < 400, status: f.status, clone() { return this }, json: async () => f.body }
    }
    return { ok: true, status: 200, clone() { return this }, json: async () => ({ ok: true }) }
  }
  const win: Record<string, unknown> = {
    WBData: { changed() { changedCount++ } },
  }
  const vmSetTimeout = (fn: (...a: unknown[]) => void, ms?: number, ...args: unknown[]) => {
    const t = setTimeout(fn, ms, ...args)
    if (typeof (t as { unref?: () => void }).unref === 'function') (t as { unref: () => void }).unref()
    return t
  }
  const ctx: Record<string, unknown> = {
    window: win, document: doc, fetch: fetchMock, AbortController,
    setTimeout: vmSetTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON,
  }
  vm.runInNewContext(actionsJs, ctx)
  const WBActions = win.WBActions as {
    workItemQuickActions: (wi: Record<string, unknown>, opts?: Record<string, unknown>) => { wrap: El; formHost: El; state: Record<string, unknown> }
  }

  // 1. Non-bug item: one-click accept sends work_item_decide with X-WB-Token and triggers WBData.changed()
  const notifies: Array<[string, boolean]> = []
  const feat = { alias: 'IN-10', type: 'feature', priority: 'P1', status: 'intake', updated_at: '2026-12-24T00:00:00Z' }
  const q1 = WBActions.workItemQuickActions(feat, {
    showPriority: true,
    showNeedsInfo: true,
    onNotify: (m: string, err: boolean) => notifies.push([m, err]),
  })
  const acceptBtn = q1.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!
  acceptBtn.click()
  await new Promise(r => setTimeout(r, 20))
  assert.equal(calls.length, 1)
  assert.equal(calls[0].headers['X-WB-Token'], 'tok-123')
  assert.deepEqual(calls[0].body, {
    action: 'work_item_decide', work_item: 'IN-10', decision: 'accept', priority: 'P1', expect_updated_at: '2026-12-24T00:00:00Z',
  })
  assert.equal(changedCount, 1)
  assert.equal(notifies[0][1], false)

  // 2. Unreproduced bug: clicking 接受 opens inline repro form instead of posting immediately; empty rejected; filled posts repro
  const bug = { alias: 'IN-11', type: 'bug', priority: 'P2', status: 'intake' }
  const q2 = WBActions.workItemQuickActions(bug, { onNotify: (m: string, err: boolean) => notifies.push([m, err]) })
  q2.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  assert.equal(calls.length, 1, 'unreproduced bug must not post accept without repro')
  const reproInp = q2.formHost.querySelector('input')!
  assert.ok(reproInp, 'repro input must open for unreproduced bug')
  q2.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!.click()
  assert.equal(calls.length, 1, 'empty repro must be rejected')
  reproInp.value = 'repro step 1'
  for (const fn of reproInp.listeners.input || []) fn({})
  // Simulate 15s poll re-render while inline form is open: draft and open state must survive!
  const q2Re = WBActions.workItemQuickActions(bug, { onNotify: (m: string, err: boolean) => notifies.push([m, err]) })
  assert.equal(q2Re.formHost.querySelector('input')?.value, 'repro step 1')
  q2Re.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.equal(calls.length, 2)
  assert.deepEqual(calls[1].body, { action: 'work_item_decide', work_item: 'IN-11', decision: 'accept', priority: 'P2', repro: 'repro step 1' })

  // 3. Cancel / Escape / action-switching on the SAME formHost (opts.formHost omitted), decline & needs_info payloads
  const qSwitch = WBActions.workItemQuickActions({ alias: 'IN-13', type: 'feature', status: 'intake' }, {
    showNeedsInfo: true,
    onNotify: (m: string, err: boolean) => notifies.push([m, err]),
  })
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  let swInp = qSwitch.formHost.querySelector('input')!
  swInp.value = 'stale draft'
  for (const fn of swInp.listeners.input || []) fn({})
  // Switching to 拒绝 must clear stale draft and replace (not duplicate) inline form
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '拒绝')!.click()
  assert.equal(qSwitch.wrap.all.filter(e => e.tagName === 'INPUT').length, 1, 'must not stack duplicate inline forms')
  swInp = qSwitch.formHost.querySelector('input')!
  assert.equal(swInp.value, '', 'switching inline action must clear previous draft')
  // Cancel closes the inline form on the same formHost
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '取消')!.click()
  assert.equal(qSwitch.formHost.querySelector('input'), null, '取消 must close inline form')
  // Escape closes the inline form too
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '待补充')!.click()
  swInp = qSwitch.formHost.querySelector('input')!
  for (const fn of swInp.listeners.keydown || []) fn({ key: 'Escape', stopPropagation() {} })
  assert.equal(qSwitch.formHost.querySelector('input'), null, 'Escape must close inline form')
  // needs_info submits waiting_on, decline submits reason
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '待补充')!.click()
  swInp = qSwitch.formHost.querySelector('input')!
  swInp.value = 'bob'
  for (const fn of swInp.listeners.input || []) fn({})
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.deepEqual(calls[calls.length - 1].body, { action: 'work_item_decide', work_item: 'IN-13', decision: 'needs_info', waiting_on: 'bob' })
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '拒绝')!.click()
  swInp = qSwitch.formHost.querySelector('input')!
  swInp.value = 'out of scope'
  for (const fn of swInp.listeners.input || []) fn({})
  qSwitch.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.deepEqual(calls[calls.length - 1].body, { action: 'work_item_decide', work_item: 'IN-13', decision: 'decline', reason: 'out of scope' })

  // 4. Busy re-entrancy guard & multi-pane sync (list row + detail pane sharing same ref)
  let resolveSlow: ((v: unknown) => void) | null = null
  const slowCtx: Record<string, unknown> = {
    window: {} as Record<string, unknown>,
    document: doc,
    fetch: async (url: string, opts: { body?: string } = {}) => {
      if (url === '/api/token') return { ok: true, status: 200, clone() { return this }, json: async () => ({ token: 'tok' }) }
      calls.push({ url, body: JSON.parse(opts.body || '{}'), headers: {} })
      return new Promise(r => { resolveSlow = r })
    },
    AbortController, setTimeout: vmSetTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON,
  }
  vm.runInNewContext(actionsJs, slowCtx)
  const SlowWBA = (slowCtx.window as { WBActions: typeof WBActions }).WBActions
  const slowItem = { alias: 'IN-14', type: 'feature', status: 'intake' }
  const paneRow = SlowWBA.workItemQuickActions(slowItem, { compact: true })
  const paneDetail = SlowWBA.workItemQuickActions(slowItem, { compact: false })
  const callsBeforeSlow = calls.length
  paneRow.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(calls.length, callsBeforeSlow + 1)
  assert.equal(paneDetail.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.disabled, true, 'sibling pane must disable while busy')
  paneDetail.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  assert.equal(calls.length, callsBeforeSlow + 1, 'busy guard must block duplicate submit from sibling pane')
  resolveSlow!({ ok: true, status: 200, clone() { return this }, json: async () => ({ ok: true }) })
  await new Promise(r => setTimeout(r, 20))
  assert.equal(paneDetail.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.disabled, false)

  // 4b. Multi-pane inline form sync: switching, cancelling, and Escape propagate to sibling panes
  const mpItem = { alias: 'IN-16', type: 'feature', status: 'intake' }
  const mpRow = WBActions.workItemQuickActions(mpItem, { compact: true })
  const mpDetail = WBActions.workItemQuickActions(mpItem, { compact: false })
  mpRow.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  assert.equal(mpRow.formHost.querySelector('input')?.placeholder, '推迟原因…')
  assert.equal(mpDetail.formHost.querySelector('input')?.placeholder, '推迟原因…', 'sibling pane must open inline form too')
  // Switching to 拒绝 in detail pane must also update row pane before submit
  mpDetail.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '拒绝')!.click()
  assert.equal(mpRow.formHost.querySelector('input')?.placeholder, '拒绝原因…', 'sibling pane must switch inline form')
  const mpRowOk = mpRow.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!
  const mpRowInp = mpRow.formHost.querySelector('input')!
  mpRowInp.value = 'duplicate'
  for (const fn of mpRowInp.listeners.input || []) fn({})
  mpRowOk.click()
  await new Promise(r => setTimeout(r, 20))
  assert.deepEqual(calls[calls.length - 1].body, { action: 'work_item_decide', work_item: 'IN-16', decision: 'decline', reason: 'duplicate' })
  // Cancelling or pressing Escape in one pane must close the sibling pane's form too
  mpRow.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  assert.ok(mpDetail.formHost.querySelector('input'))
  mpDetail.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '取消')!.click()
  assert.equal(mpRow.formHost.querySelector('input'), null, 'cancel in sibling pane must close row pane form')
  assert.equal(mpDetail.formHost.querySelector('input'), null)
  mpRow.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '拒绝')!.click()
  const mpDetInp = mpDetail.formHost.querySelector('input')!
  for (const fn of mpDetInp.listeners.keydown || []) fn({ key: 'Escape', stopPropagation() {} })
  assert.equal(mpRow.formHost.querySelector('input'), null, 'Escape in sibling pane must close row pane form')
  assert.equal(mpDetail.formHost.querySelector('input'), null)

  // 4c. Disconnected wraps in s.listeners are pruned across re-renders without ever submitting
  const leakItem = { alias: 'IN-17', type: 'feature', status: 'intake' }
  let qLeak = WBActions.workItemQuickActions(leakItem)
  for (let i = 0; i < 5; i++) {
    qLeak.wrap.isConnected = false
    qLeak = WBActions.workItemQuickActions(leakItem)
  }
  assert.equal((qLeak.state.listeners as Set<unknown>).size, 1, 'disconnected wraps must be pruned before adding new listener')

  // 5. HTTP 200 { error: '...' } without ok:true must be treated as failure
  nextFail = { status: 200, body: { error: 'bad state' } }
  const qErr200 = WBActions.workItemQuickActions({ alias: 'IN-15', type: 'feature', status: 'intake' }, {
    onNotify: (m: string, err: boolean) => notifies.push([m, err]),
  })
  qErr200.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.equal(notifies[notifies.length - 1][1], true)
  assert.ok(qErr200.wrap.all.some(e => e.className.includes('err') && e.textContent.includes('bad state')))

  // 6. HTTP error restores buttons, keeps error message across re-render, and invokes onNotify(..., true)
  nextFail = { status: 409, body: { ok: false, error: 'conflict' } }
  const q3 = WBActions.workItemQuickActions({ alias: 'IN-12', type: 'feature', status: 'intake' }, {
    onNotify: (m: string, err: boolean) => notifies.push([m, err]),
  })
  q3.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  const deferInp = q3.formHost.querySelector('input')!
  deferInp.value = 'wait for api'
  for (const fn of deferInp.listeners.input || []) fn({})
  q3.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '确认')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.equal(notifies[notifies.length - 1][1], true)
  const q3Re = WBActions.workItemQuickActions({ alias: 'IN-12', type: 'feature', status: 'intake' })
  assert.ok(q3Re.wrap.all.some(e => e.className.includes('err') && e.textContent.includes('conflict')))
  assert.equal(q3Re.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.disabled, false)

  // 6b. Snapshot priority update flows through to priSel and accept payload when not overridden; explicit user selection is preserved until submit
  const priItem = { alias: 'IN-18', type: 'feature', priority: 'P2', status: 'intake' }
  const qPri1 = WBActions.workItemQuickActions(priItem, { showPriority: true })
  assert.equal(qPri1.wrap.querySelector('select')!.value, 'P2')
  // Snapshot updates priority from P2 -> P1 before user touches priSel
  const qPri2 = WBActions.workItemQuickActions({ ...priItem, priority: 'P1' }, { showPriority: true })
  assert.equal(qPri2.wrap.querySelector('select')!.value, 'P1', 'snapshot priority update must flow through when not overridden')
  qPri2.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.deepEqual(calls[calls.length - 1].body, {
    action: 'work_item_decide', work_item: 'IN-18', decision: 'accept', priority: 'P1',
  })
  // Explicit user selection overrides snapshot updates until submit, and resets after submit
  const qPri3 = WBActions.workItemQuickActions({ ...priItem, priority: 'P1' }, { showPriority: true })
  const priSel3 = qPri3.wrap.querySelector('select')!
  priSel3.value = 'P0'
  for (const fn of priSel3.listeners.change || []) fn({})
  const qPri4 = WBActions.workItemQuickActions({ ...priItem, priority: 'P3' }, { showPriority: true })
  assert.equal(qPri4.wrap.querySelector('select')!.value, 'P0', 'explicit user selection must be preserved across snapshot updates')
  qPri4.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '接受')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.deepEqual(calls[calls.length - 1].body, {
    action: 'work_item_decide', work_item: 'IN-18', decision: 'accept', priority: 'P0',
  })
  // After submit, s.priority is reset so subsequent snapshot priority applies
  const qPri5 = WBActions.workItemQuickActions({ ...priItem, priority: 'P3' }, { showPriority: true })
  assert.equal(qPri5.wrap.querySelector('select')!.value, 'P3', 'priority override must reset after successful submit')

  // 7. overview.html modeHref deletes mode when empty; work-items.html calls save() & wraps replaceState; nav.js strips mode
  const modeFnStart = ovHtml.indexOf('const modeHref = (mode) =>')
  const modeFnEnd = ovHtml.indexOf('const qlinks =', modeFnStart)
  const modeCtx: Record<string, unknown> = { qs: '?p=1&mode=decide', URLSearchParams }
  vm.runInNewContext(ovHtml.slice(modeFnStart, modeFnEnd).replace('const modeHref', 'var modeHref'), modeCtx)
  const modeHref = modeCtx.modeHref as (m: string) => string
  assert.equal(modeHref('triage'), 'work-items.html?p=1&mode=triage')
  assert.equal(modeHref(''), 'work-items.html?p=1')

  let replacedUrl = ''
  let redirectedUrl = ''
  let savedCount = 0
  const wiUrlBlock = wiHtml.slice(wiHtml.indexOf('const urlParams ='), wiHtml.indexOf('const QHOST ='))
  const wiRedirectCtx: Record<string, unknown> = {
    location: {
      search: '?p=1&mode=decide',
      pathname: '/work-items.html',
      hash: '',
      replace: (u: string) => { redirectedUrl = u },
    },
    history: { replaceState: (_s: unknown, _t: string, u: string) => { replacedUrl = u } },
    save: () => { savedCount++ },
    ui: { mode: 'active', layout: 'list' },
    URLSearchParams,
  }
  vm.runInNewContext(wiUrlBlock, wiRedirectCtx)
  assert.equal(redirectedUrl, 'decide.html?p=1')

  const wiAgentsCtx: Record<string, unknown> = {
    location: { search: '?p=1&mode=agents&layout=card', pathname: '/work-items.html', hash: '', replace: () => {} },
    history: { replaceState: (_s: unknown, _t: string, u: string) => { replacedUrl = u } },
    save: () => { savedCount++ },
    ui: { mode: 'triage', layout: 'list' },
    URLSearchParams,
  }
  vm.runInNewContext(wiUrlBlock, wiAgentsCtx)
  assert.equal((wiAgentsCtx.ui as { mode: string }).mode, 'active')
  assert.equal((wiAgentsCtx.ui as { layout: string }).layout, 'card')
  assert.equal(savedCount, 2)
  assert.equal(replacedUrl, '/work-items.html?p=1')

  // Opaque-origin replaceState SecurityError must not abort init
  const wiErrCtx: Record<string, unknown> = {
    location: { search: '?mode=future', pathname: 'about:srcdoc', hash: '', replace: () => {} },
    history: { replaceState: () => { throw new Error('SecurityError') } },
    save: () => { savedCount++ },
    ui: { mode: 'active', layout: 'list' },
    URLSearchParams,
  }
  vm.runInNewContext(wiUrlBlock, wiErrCtx)
  assert.equal((wiErrCtx.ui as { mode: string }).mode, 'future')

  // nav.js strips ?mode= from shared qs
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  assert.ok(navJs.includes("p.delete('mode')"), 'nav.js must strip mode from shared qs')

  // Page wiring: overview.html & work-items.html delegate to WBActions.workItemQuickActions and guard active inputs
  assert.ok(ovHtml.includes('WBActions.workItemQuickActions('), 'overview.html must use WBActions.workItemQuickActions')
  assert.ok(ovHtml.includes("classList.contains('ov-qinput')"), 'overview.html must skip poll render while editing ov-qinput')
  assert.ok(wiHtml.includes('WBActions.workItemQuickActions('), 'work-items.html must use WBActions.workItemQuickActions')
  assert.ok(wiHtml.includes("classList.contains('wi-qinput')"), 'work-items.html must skip poll render while editing wi-qinput')

  // Decision link button uses qlink modifier (not bare 'link' which collides with .link grid in work-items.html)
  const qLinkHref = WBActions.workItemQuickActions({ alias: 'IN-19', type: 'feature', status: 'intake' }, {
    classPrefix: 'ov-q',
    decideHref: 'work-items.html?mode=decide',
  })
  const linkAnchor = qLinkHref.wrap.all.find(e => e.tagName === 'A' && e.textContent === '待决策')!
  assert.ok(linkAnchor.classList.contains('qlink'), 'decideHref anchor must have qlink class')
  assert.equal(linkAnchor.classList.contains('link'), false, 'decideHref anchor must not have bare link class')

  const qLinkNav = WBActions.workItemQuickActions({ alias: 'IN-20', type: 'feature', status: 'intake' }, {
    classPrefix: 'wi-q',
    decideLabel: '在待决策中处理 →',
    onNavigateDecide: () => {},
  })
  const linkBtn = qLinkNav.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '在待决策中处理 →')!
  assert.ok(linkBtn.classList.contains('qlink'), 'onNavigateDecide button must have qlink class')
  assert.equal(linkBtn.classList.contains('link'), false, 'onNavigateDecide button must not have bare link class')
})

test('WI-bc9a714d: questions.js supports d.loome.h4_groups, persists details open state, and scopes j/k focus to .wbq-card[data-id]', async () => {
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  interface QEl {
    tagName: string
    className: string
    hidden: boolean
    open?: boolean
    disabled?: boolean
    isConnected: boolean
    dataset: Record<string, string>
    attrs: Record<string, string>
    style: Record<string, string>
    children: QEl[]
    parentNode: QEl | null
    _text: string
    textContent: string
    onclick?: (ev: unknown) => unknown
    ontoggle?: (ev: unknown) => unknown
    classList: {
      add: (...cls: string[]) => void
      remove: (...cls: string[]) => void
      toggle: (cls: string, force?: boolean) => void
      contains: (cls: string) => boolean
    }
    setAttribute: (k: string, v: string) => void
    getAttribute: (k: string) => string | undefined
    append: (...nodes: Array<QEl | string | null>) => void
    prepend: (...nodes: Array<QEl | string | null>) => void
    replaceChildren: (...nodes: Array<QEl | string | null>) => void
    querySelectorAll: (sel: string) => QEl[]
    querySelector: (sel: string) => QEl | null
    closest: (sel: string) => QEl | null
    focus: () => void
    scrollIntoView: () => void
    getClientRects: () => Array<unknown>
    listeners: Record<string, Array<(ev: unknown) => unknown>>
    addEventListener: (ev: string, fn: (ev: unknown) => unknown) => void
    dispatch: (ev: string) => void
    remove: () => void
  }

  const matchesSel = (el: QEl, sel: string): boolean => {
    if (sel === '.wbq-card[data-id]') return el.classList.contains('wbq-card') && Boolean(el.dataset.id)
    if (sel === '.wbq-card') return el.classList.contains('wbq-card')
    if (sel === 'details.wbq-h4-children') return el.tagName === 'DETAILS' && el.classList.contains('wbq-h4-children')
    const m = sel.match(/^\.wbq-card\[data-id="([^"]+)"\]$/)
    if (m) return el.classList.contains('wbq-card') && el.dataset.id === m[1]
    return false
  }
  const collect = (root: QEl, sel: string, out: QEl[] = []): QEl[] => {
    for (const c of root.children) {
      if (matchesSel(c, sel)) out.push(c)
      collect(c, sel, out)
    }
    return out
  }
  class MockNode {}
  const makeEl = (tag: string): QEl => {
    const el: QEl = Object.assign(Object.create(MockNode.prototype), {
      tagName: tag.toUpperCase(),
      className: '',
      hidden: false,
      isConnected: true,
      dataset: {},
      attrs: {},
      style: {},
      children: [],
      parentNode: null,
      parentElement: null,
      _text: '',
      get textContent() {
        return this.children.length ? this.children.map((c) => c.textContent).join('') : this._text
      },
      set textContent(v: string) {
        this.children = []
        this._text = v == null ? '' : String(v)
      },
      classList: {
        add(...cls: string[]) {
          const s = new Set(el.className.split(/\s+/).filter(Boolean))
          for (const c of cls) s.add(c)
          el.className = Array.from(s).join(' ')
        },
        remove(...cls: string[]) {
          const r = new Set(cls)
          el.className = el.className.split(/\s+/).filter((c) => c && !r.has(c)).join(' ')
        },
        toggle(cls: string, force?: boolean) {
          const has = el.classList.contains(cls)
          const next = force === undefined ? !has : Boolean(force)
          if (next) el.classList.add(cls)
          else el.classList.remove(cls)
        },
        contains(cls: string) {
          return el.className.split(/\s+/).includes(cls)
        }
      },
      setAttribute(k: string, v: string) {
        this.attrs[k] = String(v)
        if (k === 'open') this.open = true
        if (k === 'class') this.className = String(v)
        if (k.startsWith('data-')) {
          const dk = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
          this.dataset[dk] = String(v)
        }
      },
      getAttribute(k: string) {
        return this.attrs[k]
      },
      append(...nodes: Array<QEl | string | null>) {
        for (const n of nodes) {
          if (!n) continue
          if (typeof n === 'string') {
            const t = makeEl('#text')
            t.textContent = n
            t.parentNode = this
            this.children.push(t)
          } else {
            n.parentNode = this
            this.children.push(n)
          }
        }
      },
      prepend(...nodes: Array<QEl | string | null>) {
        const added: QEl[] = []
        for (const n of nodes) {
          if (!n) continue
          if (typeof n === 'string') {
            const t = makeEl('#text')
            t.textContent = n
            t.parentNode = this
            added.push(t)
          } else {
            n.parentNode = this
            added.push(n)
          }
        }
        this.children.unshift(...added)
      },
      replaceChildren(...nodes: Array<QEl | string | null>) {
        this.children = []
        this.append(...nodes)
      },
      querySelectorAll(sel: string) {
        return collect(this, sel)
      },
      querySelector(sel: string) {
        return collect(this, sel)[0] || null
      },
      closest(sel: string) {
        let cur: QEl | null = this
        while (cur) {
          if (matchesSel(cur, sel)) return cur
          cur = cur.parentNode
        }
        return null
      },
      focus() {},
      scrollIntoView() {},
      getClientRects() {
        return [{ width: 100, height: 100 }]
      },
      listeners: {},
      addEventListener(ev: string, fn: (ev: unknown) => unknown) {
        if (!this.listeners[ev]) this.listeners[ev] = []
        this.listeners[ev].push(fn)
      },
      dispatch(ev: string) {
        for (const fn of this.listeners[ev] || []) fn({})
      },
      remove() {}
    })
    return el
  }

  let keyHandler: ((e: unknown) => void) | null = null
  const mockWindow: Record<string, unknown> = {
    addEventListener(ev: string, fn: (e: unknown) => void) {
      if (ev === 'keydown' && !keyHandler) keyHandler = fn
    }
  }
  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    document: {
      activeElement: null,
      createElement: makeEl,
      createDocumentFragment: () => makeEl('#fragment'),
      createTextNode: (s: string) => s,
      body: makeEl('body'),
      addEventListener() {}
    },
    Node: MockNode,
    location: { search: '' },
    sessionStorage: { getItem: () => null, setItem() {} },
    localStorage: { getItem: () => null, setItem() {} },
    CSS: { escape: (s: string) => s },
    getComputedStyle: () => ({ overflowY: 'visible', display: 'block' }),
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval() {},
    Date, Math, JSON, Object, Array, Map, Set, String, Number, RegExp, console
  }
  sandbox.globalThis = sandbox
  vm.runInNewContext(qJs, sandbox, { filename: 'questions.js' })
  const WBQ = (sandbox.window as Record<string, unknown>).WBQuestions as {
    mount: (c: QEl, d: unknown, o: unknown) => {
      list: QEl
      focusId: string | null
      h4GroupOpen: Map<string, boolean>
      render: () => void
    }
    groupH4: (d: unknown) => Array<Record<string, unknown>>
  }

  const data = {
    questions: [
      { id: 'H-old', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Old', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r1' }, created_at: '2026-12-24T01:00:00Z' },
      { id: 'H-a', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Child A', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r1' }, created_at: '2026-12-24T02:00:00Z' },
      { id: 'H-b', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Child B', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r2' }, created_at: '2026-12-24T02:10:00Z' },
    ],
    loome: {
      h4_groups: [{
        group_key: 'wi-root',
        root_work_item: { id: 'wi-root', ref: 'WI-ROOT', title: 'Epic Root', repos: ['loome'] },
        superseded_ids: ['H-old'],
        items: [
          { item_id: 'H-a', work_item_ref: 'WI-A', branch: 'feat/a', test_status: 'pass', review_status: 'pass', superseded_ids: ['H-old'] },
          { item_id: 'H-b', work_item_ref: 'WI-B', branch: 'feat/b', test_status: 'pass', review_status: 'unknown', superseded_ids: [] },
        ],
      }],
    },
  }

  const groups = WBQ.groupH4(data)
  assert.equal(groups.length, 1)
  assert.equal(groups[0].group_key, 'wi-root')
  const summary = groups[0].summary as Record<string, unknown>
  assert.equal(summary.tests, 'pass', 'all children pass -> tests=pass')
  assert.equal(summary.review, 'partial', 'mixed pass+unknown -> review=partial (never pass)')

  const container = makeEl('div')
  const inst = WBQ.mount(container, data, { mode: 'inline', outline: false, keyboard: true })
  const findDetails = (root: QEl): QEl | null => {
    if (root.tagName === 'DETAILS' && root.classList.contains('wbq-h4-children')) return root
    for (const c of root.children) {
      const hit = findDetails(c)
      if (hit) return hit
    }
    return null
  }
  const det1 = findDetails(inst.list)
  assert.ok(det1, 'renderH4GroupCard must render .wbq-h4-children details')
  assert.equal(Boolean(det1.open), false, '2+ child group starts collapsed')

  // User expands <details>, triggers toggle, and re-render preserves open state.
  det1.open = true
  det1.dispatch('toggle')
  assert.equal(inst.h4GroupOpen.get('wi-root'), true, 'h4GroupOpen must record expanded group')
  inst.render()
  const det2 = findDetails(inst.list)
  assert.ok(det2 && det2.open === true, 'expanded H4 details must stay open across render()')

  // Collapse again, then press 'j' via keyboard handler -> focuses H-a (not undefined outer card) and opens details.
  det2.open = false
  det2.dispatch('toggle')
  assert.ok(keyHandler)
  keyHandler({ key: 'j', target: container, preventDefault() {}, stopImmediatePropagation() {} })
  assert.equal(inst.focusId, 'H-a')
  assert.equal(det2.open, true, 'focusing a child H4 card must open its enclosing details')

  // Regression: collapsing a 1-child group (defaultOpen=true) persists as closed across render().
  const singleData = {
    questions: [
      { id: 'H-one', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Single', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r-one' }, created_at: '2026-12-24T01:00:00Z' },
    ],
    loome: {
      h4_groups: [{
        group_key: 'wi-one',
        root_work_item: { id: 'wi-one', ref: 'WI-ONE', title: 'Single Root', repos: ['loome'] },
        superseded_ids: [],
        items: [{ item_id: 'H-one', work_item_ref: 'WI-ONE', branch: 'feat/one', test_status: 'pass', review_status: 'pass', superseded_ids: [] }],
      }],
    },
  }
  const singleContainer = makeEl('div')
  const singleInst = WBQ.mount(singleContainer, singleData, { mode: 'inline', outline: false, keyboard: false })
  const sDet1 = findDetails(singleInst.list)
  assert.ok(sDet1 && sDet1.open === true, '1-child group starts open')
  sDet1.open = false
  sDet1.dispatch('toggle')
  assert.equal(singleInst.h4GroupOpen.get('wi-one'), false)
  singleInst.render()
  const sDet2 = findDetails(singleInst.list)
  assert.ok(sDet2 && Boolean(sDet2.open) === false, 'collapsed 1-child group must stay closed across render()')

  // Regression: links.work_item_by_id must not clobber parent/repos from loome.work_items.open.
  const clientFallbackData = {
    questions: [
      { id: 'H-fb1', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'FB 1', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r-fb1' }, created_at: '2026-12-24T01:00:00Z' },
      { id: 'H-fb2', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'FB 2', choices: ['accept', 'rework'], origin: { kind: 'run', mode: 'question', run_id: 'r-fb2' }, created_at: '2026-12-24T02:00:00Z' },
    ],
    loome: {
      runs: {
        ready: [
          { run_id: 'r-fb1', work_item_ref: 'wi-c1', branch: 'feat/fb1' },
          { run_id: 'r-fb2', work_item_ref: 'wi-c2', branch: 'feat/fb2' },
        ],
      },
      work_items: {
        open: [
          { id: 'wi-epic', alias: 'WI-EPIC', title: 'Epic', repos: ['repo-a', 'repo-b'] },
          { id: 'wi-c1', alias: 'WI-C1', parent: 'wi-epic', title: 'C1', repos: ['repo-a'] },
          { id: 'wi-c2', alias: 'WI-C2', parent: 'wi-epic', title: 'C2', repos: ['repo-b'] },
        ],
      },
    },
    links: {
      work_item_by_id: {
        'wi-c1': { title: 'C1', status: 'verifying' },
        'wi-c2': { title: 'C2', status: 'verifying' },
      },
    },
  }
  const fbGroups = WBQ.groupH4(clientFallbackData)
  assert.equal(fbGroups.length, 1, 'client fallback must resolve parent through open work_items even when links.work_item_by_id omits parent')
  assert.equal((fbGroups[0].root_work_item as Record<string, unknown>).id, 'wi-epic')
})

test('WI-74b49af0: H6 structured outcome.needs renders accurate title, visible meta, all-expanded Q&A, auto-select CONT, and secondary folder actions', async () => {
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  const needsCss = await readFile(path.join('src', 'wb', 'needs.css'), 'utf8')
  assert.ok(needsCss.includes('.wbq-qa-item') && needsCss.includes('.wbq-sec-btn'), 'needs.css missing H6 Q&A styles')

  interface QEl {
    tagName: string
    className: string
    hidden: boolean
    open?: boolean
    disabled?: boolean
    value: string
    type: string
    isConnected: boolean
    dataset: Record<string, string>
    attrs: Record<string, string>
    style: Record<string, string>
    children: QEl[]
    parentNode: QEl | null
    _text: string
    textContent: string
    classList: {
      add: (...cls: string[]) => void
      remove: (...cls: string[]) => void
      toggle: (cls: string, force?: boolean) => void
      contains: (cls: string) => boolean
    }
    setAttribute: (k: string, v: string) => void
    getAttribute: (k: string) => string | undefined
    append: (...nodes: Array<QEl | string | null>) => void
    prepend: (...nodes: Array<QEl | string | null>) => void
    replaceChildren: (...nodes: Array<QEl | string | null>) => void
    querySelectorAll: (sel: string) => QEl[]
    querySelector: (sel: string) => QEl | null
    closest: (sel: string) => QEl | null
    focus: () => void
    scrollIntoView: () => void
    getClientRects: () => Array<unknown>
    listeners: Record<string, Array<(ev: unknown) => unknown>>
    addEventListener: (ev: string, fn: (ev: unknown) => unknown) => void
    click: () => void
    input: (val: string) => void
    remove: () => void
    all: QEl[]
  }

  const matchesSel = (el: QEl, sel: string): boolean => {
    const parts = sel.split(/(?=[.#\[])/)
    for (const p of parts) {
      if (!p) continue
      if (p.startsWith('.')) {
        if (!el.classList.contains(p.slice(1))) return false
      } else if (p.startsWith('[')) {
        const m = p.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/)
        if (!m) return false
        const [, k, v] = m
        const actual = k.startsWith('data-')
          ? el.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())]
          : el.attrs[k]
        if (v !== undefined ? actual !== v : actual === undefined) return false
      } else {
        if (el.tagName !== p.toUpperCase()) return false
      }
    }
    return true
  }
  const collect = (root: QEl, sel: string, out: QEl[] = []): QEl[] => {
    for (const c of root.children) {
      if (matchesSel(c, sel)) out.push(c)
      collect(c, sel, out)
    }
    return out
  }
  class MockNode {}
  const makeEl = (tag: string): QEl => {
    const el: QEl = Object.assign(Object.create(MockNode.prototype), {
      tagName: tag.toUpperCase(),
      className: '',
      hidden: false,
      disabled: false,
      value: '',
      type: '',
      isConnected: true,
      dataset: {},
      attrs: {},
      style: {},
      children: [],
      parentNode: null,
      parentElement: null,
      _text: '',
      classList: {
        add(...cls: string[]) {
          const s = new Set(el.className.split(/\s+/).filter(Boolean))
          for (const c of cls) s.add(c)
          el.className = Array.from(s).join(' ')
        },
        remove(...cls: string[]) {
          const r = new Set(cls)
          el.className = el.className.split(/\s+/).filter((c) => c && !r.has(c)).join(' ')
        },
        toggle(cls: string, force?: boolean) {
          const has = el.classList.contains(cls)
          const next = force === undefined ? !has : Boolean(force)
          if (next) el.classList.add(cls)
          else el.classList.remove(cls)
        },
        contains(cls: string) {
          return el.className.split(/\s+/).includes(cls)
        }
      },
      setAttribute(k: string, v: string) {
        this.attrs[k] = String(v)
        if (k === 'open') this.open = true
        if (k === 'hidden') this.hidden = true
        if (k === 'class') this.className = String(v)
        if (k.startsWith('data-')) {
          const dk = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
          this.dataset[dk] = String(v)
        }
      },
      getAttribute(k: string) {
        return this.attrs[k]
      },
      append(...nodes: Array<QEl | string | null>) {
        for (const n of nodes) {
          if (!n) continue
          if (typeof n === 'string') {
            const t = makeEl('#text')
            t.textContent = n
            t.parentNode = this
            this.children.push(t)
          } else {
            n.parentNode = this
            this.children.push(n)
          }
        }
      },
      prepend(...nodes: Array<QEl | string | null>) {
        const added: QEl[] = []
        for (const n of nodes) {
          if (!n) continue
          if (typeof n === 'string') {
            const t = makeEl('#text')
            t.textContent = n
            t.parentNode = this
            added.push(t)
          } else {
            n.parentNode = this
            added.push(n)
          }
        }
        this.children.unshift(...added)
      },
      replaceChildren(...nodes: Array<QEl | string | null>) {
        this.children = []
        this.append(...nodes)
      },
      querySelectorAll(sel: string) {
        return collect(this, sel)
      },
      querySelector(sel: string) {
        return collect(this, sel)[0] || null
      },
      closest(sel: string) {
        let cur: QEl | null = this
        while (cur) {
          if (matchesSel(cur, sel)) return cur
          cur = cur.parentNode
        }
        return null
      },
      focus() {},
      scrollIntoView() {},
      getClientRects() {
        return [{ width: 100, height: 100 }]
      },
      listeners: {},
      addEventListener(ev: string, fn: (ev: unknown) => unknown) {
        if (!this.listeners[ev]) this.listeners[ev] = []
        this.listeners[ev].push(fn)
      },
      click() {
        const ev = { stopPropagation() {}, preventDefault() {} }
        for (const fn of this.listeners.click || []) fn(ev)
      },
      input(val: string) {
        this.value = val
        const ev = { target: this, stopPropagation() {} }
        for (const fn of this.listeners.input || []) fn(ev)
      },
      remove() {}
    })
    Object.defineProperties(el, {
      textContent: {
        get() {
          return this.children.length ? this.children.map((c: QEl) => c.textContent).join('') : this._text
        },
        set(v: string) {
          this.children = []
          this._text = v == null ? '' : String(v)
        },
        enumerable: true,
        configurable: true
      },
      all: {
        get() {
          const out: QEl[] = [this]
          for (const c of this.children) out.push(...c.all)
          return out
        },
        enumerable: true,
        configurable: true
      }
    })
    return el
  }

  const storage = new Map<string, string>()
  const posted: Array<{ url: string; body: Record<string, unknown> }> = []
  const mockWindow: Record<string, unknown> = {
    addEventListener() {},
    WBData: { changed: async () => true },
    WBRequest: async (url: string, opts: { body?: string }) => {
      const body = JSON.parse(opts.body || '{}')
      posted.push({ url, body })
      const answers = (body.answers || []) as Array<{ id: string }>
      return {
        ok: true,
        status: 200,
        json: async () => ({
          results: answers.map((a) => ({ id: a.id, ok: true, status: 'answered', message: '', applied: { status: 'closed' } }))
        })
      }
    }
  }
  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    document: {
      activeElement: null,
      createElement: makeEl,
      createDocumentFragment: () => makeEl('#fragment'),
      createTextNode: (s: string) => s,
      body: makeEl('body'),
      addEventListener() {}
    },
    Node: MockNode,
    location: { search: '' },
    sessionStorage: { getItem: () => null, setItem() {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, String(v)) },
      removeItem: (k: string) => { storage.delete(k) }
    },
    CSS: { escape: (s: string) => s },
    getComputedStyle: () => ({ overflowY: 'visible', display: 'block' }),
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval() {},
    Date, Math, JSON, Object, Array, Map, Set, String, Number, RegExp, Promise, console
  }
  sandbox.globalThis = sandbox
  vm.runInNewContext(qJs, sandbox, { filename: 'questions.js' })
  const WBQ = (sandbox.window as Record<string, unknown>).WBQuestions as {
    mount: (c: QEl, d: unknown, o: unknown) => { list: QEl; foot: QEl; render: () => void }
    pending: (d: unknown) => Array<{ id: string; title: string }>
  }

  const longSummary = '已完成接口与数据结构调研，但在落地导出能力前有两个产品与实现分支必须由你确认；其中第二项涉及兼容旧版客户端缓存格式与新增字段默认值，决定后会直接完成剩余实现并补齐单测。' +
    '同时已排查现有定时导出任务、历史归档文件和权限校验路径，确认本次改造不会影响既有导出接口的向后兼容，只需要确认默认文件格式以及是否保留旧缓存迁移脚本即可推进。' +
    '（额外补充细节以验证超过 170 字的完整上下文不会被强行截断，让用户一眼看懂来龙去脉。）'
  assert.ok(longSummary.length > 170, 'longSummary must exceed legacy 170-char clip limit')

  const data = {
    questions: [
      {
        id: 'H-needs-1',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-1 needs a person (needs_decision)',
        body: 'Run r-1 is `manual`: needs_decision. Unsaved work: 2 uncommitted or untracked file(s).',
        choices: ['answer and continue', 'save and remove', 'keep folder'],
        recommended: 'answer and continue',
        created_at: '2026-12-24T01:00:00Z',
        updated_at: '2026-12-24T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'run-needs-1' },
        outcome: {
          structured: true,
          outcome: 'needs_decision',
          summary: longSummary,
          done: ['已核对现有导出服务'],
          left: ['落地选中格式并补充测试'],
          evidence: 'src/export.py:42',
          needs: [
            {
              id: 'q1',
              question: '导出文件采用哪种默认格式？',
              why: '需求文档未明确 CSV 还是 XLSX。',
              options: ['CSV（推荐）', 'XLSX'],
              recommended: 'CSV（推荐）'
            },
            {
              id: 'q2',
              question: '旧版客户端缓存是否需要兼容迁移？',
              why: '不兼容会触发旧客户端重新拉取。',
              options: ['兼容旧缓存', '直接切换新格式']
            }
          ]
        },
        context: {
          triage: {
            sufficient: false,
            task: '后台任务进度核查',
            blocker: 'old triage blocker',
            related: ['D-1234']
          },
          run: {
            run_id: 'run-needs-1',
            status: 'manual',
            host: 'codex',
            branch: 'feat/WI-EXPORT',
            work_item_ref: 'WI-EXPORT',
            work_item_label: 'WI-EXPORT',
            task_title: '优化示例商城导出格式与缓存兼容'
          }
        }
      },
      {
        id: 'H-blocked-2',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-2 needs a person (blocked)',
        body: 'Run r-2 is `manual`: blocked.',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-24T02:00:00Z',
        updated_at: '2026-12-24T02:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'run-blocked-2' },
        outcome: {
          structured: true,
          outcome: 'blocked',
          summary: '缺少测试环境凭证，需要提供临时测试账号。',
          needs: [
            { id: 'cred', question: '请提供测试环境租户 ID', why: '用于执行集成测试' }
          ]
        },
        context: {
          run: {
            run_id: 'run-blocked-2',
            status: 'manual',
            host: 'claude-code',
            branch: 'fix/WI-CRED',
            work_item_label: 'WI-CRED',
            task_title: '补齐集成测试配置'
          }
        }
      }
    ]
  }

  // WBQuestions.pending uses real run title rather than generic triage fallback
  const pend = WBQ.pending(data)
  assert.ok(pend[0].title.includes('优化示例商城导出格式与缓存兼容'), 'pending title should use run.task_title')
  assert.equal(pend[0].title.includes('后台任务进度核查'), false)
  assert.equal(pend[0].title.includes('背景待核实'), false)

  const container = makeEl('div')
  const inst = WBQ.mount(container, data, { mode: 'inline', outline: false, keyboard: false })
  const card1 = inst.list.querySelector('.wbq-card[data-id="H-needs-1"]')!
  assert.ok(card1, 'H-needs-1 card must render')
  assert.ok(card1.classList.contains('wbq-has-needs'), 'card1 must have wbq-has-needs class')

  // 1. Accurate title & badge, zero misleading 资料不足 / 查看任务来源 boilerplate
  assert.equal(card1.querySelector('.wbq-what')!.textContent, '优化示例商城导出格式与缓存兼容')
  assert.equal(card1.querySelector('.wbq-kind')!.textContent, '待回答 · 2 题')
  assert.equal(card1.textContent.includes('资料不足'), false, 'must never show 资料不足 when outcome.needs is present')
  assert.equal(card1.textContent.includes('后台任务进度核查'), false, 'generic triage.task must not override run.task_title')
  assert.equal(card1.textContent.includes('查看任务来源'), false, 'meta must not be hidden inside 查看任务来源')

  // 2. Host visible in meta; raw IDs / branch demoted into collapsed 技术标识与证据 disclosure (D-ad2f1c9b)
  const meta1 = card1.querySelector('.wbq-meta')!
  assert.ok(meta1.textContent.includes('codex'), 'meta must include host')
  assert.equal(meta1.textContent.includes('H-needs-1'), false, 'raw H-id must be demoted out of top meta')
  assert.equal(meta1.textContent.includes('feat/WI-EXPORT'), false, 'raw branch must be demoted out of top meta')

  // 3. Full untruncated context strip + dirty file note + related decisions
  const ctx1 = card1.querySelector('.wbq-ctx')!
  assert.ok(ctx1.textContent.includes(longSummary), 'outcome.summary must not be truncated to 170 chars')
  assert.ok(ctx1.textContent.includes('2 个未提交或未跟踪文件'), 'ctx must include dirty file note')
  assert.ok(ctx1.textContent.includes('D-1234'), 'ctx must include related decision')

  // 4. All questions expanded immediately without clicking 回答并继续 first
  const qaItems = card1.querySelectorAll('.wbq-qa-item')
  assert.equal(qaItems.length, 2, 'all 2 questions must be visible simultaneously')
  assert.equal(card1.querySelectorAll('details.wbq-need').length, 0, 'must not collapse questions into single-open accordion')
  assert.ok(qaItems[0].textContent.includes('导出文件采用哪种默认格式？'), 'Q1 question visible')
  assert.ok(qaItems[0].textContent.includes('需求文档未明确 CSV 还是 XLSX。'), 'Q1 why visible')
  assert.ok(qaItems[1].textContent.includes('旧版客户端缓存是否需要兼容迁移？'), 'Q2 question visible')
  assert.equal(card1.querySelector('.wbq-qa-prog')!.textContent, '已答 0 / 2')
  const primaryGo = card1.querySelector('.wbq-qa-go')!
  assert.equal(primaryGo.disabled, true, 'primary submit button starts disabled until questions are answered')

  // Single collapsible context disclosure
  const ctxDets = card1.querySelectorAll('details.wbq-ctx-det')
  assert.equal(ctxDets.length, 1)
  assert.ok(ctxDets[0].textContent.includes('技术标识与证据'), 'ctx details summary')
  assert.ok(ctxDets[0].textContent.includes('H-needs-1'), 'ctx details keeps raw H-needs-1')
  assert.ok(ctxDets[0].textContent.includes('WI-EXPORT'), 'ctx details keeps raw WI-EXPORT')
  assert.ok(ctxDets[0].textContent.includes('feat/WI-EXPORT'), 'ctx details keeps raw branch')
  assert.ok(ctxDets[0].textContent.includes('已核对现有导出服务'), 'ctx details done')
  assert.ok(ctxDets[0].textContent.includes('src/export.py:42'), 'ctx details evidence')

  // 5. Clicking Q1 option auto-selects CONT and updates progress & status pill
  const q1CsvBtn = card1.querySelector('button.wbq-answer[data-need-id="q1"][data-v="CSV（推荐）"]')!
  assert.ok(q1CsvBtn.textContent.includes('推荐'), 'recommended pill visible')
  q1CsvBtn.click()
  assert.equal(card1.querySelector('.wbq-qa-prog')!.textContent, '已答 1 / 2')
  assert.equal(card1.querySelector('.wbq-st')!.textContent, '已答 1/2 · 未提交')
  assert.equal(q1CsvBtn.getAttribute('aria-pressed'), 'true')
  assert.equal(primaryGo.disabled, true, 'still disabled when 1/2 answered and no note')

  // 6. Switching to secondary action keep folder and back to CONT via clicking Q2 option
  const keepBtn = card1.querySelector('button.wbq-sec-btn[data-choice="keep folder"]')!
  keepBtn.click()
  const card1AfterKeep = inst.list.querySelector('.wbq-card[data-id="H-needs-1"]')!
  assert.equal(card1AfterKeep.querySelector('.wbq-st')!.textContent, '已选「保留目录」· 未提交')
  assert.ok(card1AfterKeep.querySelector('.wbq-qa')!.classList.contains('dim'), 'qa box dims when secondary action chosen')
  assert.equal(card1AfterKeep.querySelector('.wbq-sec-submit')!.hidden, false)

  // Clicking Q2 option switches seamlessly back to CONT while preserving Q1 draft
  const q2OptBtn = card1AfterKeep.querySelector('button.wbq-answer[data-need-id="q2"][data-v="兼容旧缓存"]')!
  q2OptBtn.click()
  assert.equal(card1AfterKeep.querySelector('.wbq-qa-prog')!.textContent, '已答 2 / 2')
  assert.equal(card1AfterKeep.querySelector('.wbq-st')!.textContent, '已答完 · 未提交')
  assert.equal(card1AfterKeep.querySelector('.wbq-qa')!.classList.contains('dim'), false)
  assert.equal(card1AfterKeep.querySelector('.wbq-sec-submit')!.hidden, true)
  const goAfter = card1AfterKeep.querySelector('.wbq-qa-go')!
  assert.equal(goAfter.disabled, false, 'primary submit button enables once all questions are answered')

  // 7. Submit produces exact postAnswers payload
  goAfter.click()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(posted.length, 1)
  assert.equal(posted[0].url, '/api/answer')
  assert.deepEqual(posted[0].body, {
    answers: [{
      id: 'H-needs-1',
      choice: 'answer and continue',
      expect_updated_at: '2026-12-24T01:00:00Z',
      answers: { q1: 'CSV（推荐）', q2: '兼容旧缓存' }
    }]
  })

  // 8. Blocked card shows 受阻 · 1 题 badge and directly visible free-text textarea
  const card2 = inst.list.querySelector('.wbq-card[data-id="H-blocked-2"]')!
  assert.equal(card2.querySelector('.wbq-kind')!.textContent, '受阻 · 1 题')
  const ta2 = card2.querySelector('textarea.wbq-qa-custom-in')!
  assert.equal(ta2.closest('.wbq-qa-custom-wrap')!.hidden, false, 'no-option question shows textarea directly')
  ta2.input('tenant-007')
  assert.equal(card2.querySelector('.wbq-qa-prog')!.textContent, '已答 1 / 1')
  assert.equal(card2.querySelector('.wbq-st')!.textContent, '已答完 · 未提交')
  assert.equal(card2.querySelector('.wbq-qa-go')!.disabled, false)

  // 9. Narrow sidebar CSS hardening assertions in needs.css & questions.css specificity
  for (const sel of ['.wbq-ctx', '.wbq-qa', '.wbq-qa-list', '.wbq-qa-opts', '.wbq-qa-note', '.wbq-sec']) {
    const m = needsCss.match(new RegExp('(?:^|\\n)' + sel.replace('.', '\\.') + '\\s*\\{([^}]*)\\}'))
    assert.ok(m, `needs.css missing rule for ${sel}`)
    assert.match(m[1], /min-width:\s*0\b/, `${sel} must set min-width: 0`)
    assert.match(m[1], /grid-template-columns:\s*minmax\(0,\s*1fr\)/, `${sel} must set grid-template-columns: minmax(0, 1fr)`)
  }
  for (const sel of ['.wbq-qa-item', '.wbq-sec-btn']) {
    const m = needsCss.match(new RegExp('(?:^|\\n)' + sel.replace('.', '\\.') + '\\s*\\{([^}]*)\\}'))
    assert.ok(m, `needs.css missing rule for ${sel}`)
    assert.match(m[1], /min-width:\s*0\b/, `${sel} must set min-width: 0`)
  }
  const qCss = await readFile(path.join('src', 'wb', 'questions.css'), 'utf8')
  const pausedEvIdx = qCss.indexOf('.wbq-paused .wbq-evrow')
  const needsEvIdx = qCss.indexOf('.wbq-paused.wbq-has-needs .wbq-evrow')
  assert.ok(pausedEvIdx >= 0 && needsEvIdx > pausedEvIdx, 'questions.css must declare .wbq-paused.wbq-has-needs .wbq-evrow after .wbq-paused .wbq-evrow')

  // 10. customToggle does not prematurely select CONT before typing; unselecting last option reverts to 待回答; secondary .wbq-sec-go submit; canCont === false fallback
  storage.clear()
  posted.length = 0
  const edgeData = {
    questions: [
      {
        id: 'H-edge-custom',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-edge needs a person (needs_decision)',
        body: 'Run r-edge is `manual`: needs_decision.',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-24T03:00:00Z',
        updated_at: '2026-12-24T03:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-edge' },
        outcome: {
          structured: true,
          summary: '选择方案或输入自定义回复',
          needs: [{ id: 'q1', question: '选择策略？', options: ['方案 A', '方案 B'] }]
        },
        context: { run: { run_id: 'r-edge', status: 'manual', host: 'codex', task_title: '边界行为验证' } }
      },
      {
        id: 'H-edge-nocont',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-nocont needs a person (needs_decision)',
        body: 'Run r-nocont is `manual`: needs_decision.',
        choices: ['keep folder', 'save and remove'],
        created_at: '2026-12-24T04:00:00Z',
        updated_at: '2026-12-24T04:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-nocont' },
        outcome: {
          structured: true,
          summary: '仅目录处理可用',
          needs: [{ id: 'q1', question: '原问题文本' }]
        },
        context: { run: { run_id: 'r-nocont', status: 'manual', host: 'codex', task_title: '无继续选项卡片' } }
      }
    ]
  }
  const edgeContainer = makeEl('div')
  const edgeInst = WBQ.mount(edgeContainer, edgeData, { mode: 'inline', outline: false, keyboard: false })
  const edgeCard = edgeInst.list.querySelector('.wbq-card[data-id="H-edge-custom"]')!

  // Clicking customToggle opens textarea WITHOUT prematurely selecting CONT or marking footer missing
  const customToggleBtn = edgeCard.querySelector('button.wbq-custom')!
  customToggleBtn.click()
  assert.equal(edgeCard.querySelector('.wbq-qa-custom-wrap')!.hidden, false, 'customToggle opens custom textarea')
  assert.equal(edgeCard.querySelector('.wbq-st')!.textContent, '待回答', 'customToggle must not prematurely select CONT before typing')
  assert.equal(edgeCard.classList.contains('picked'), false, 'card must not become picked before user types')

  // Typing in custom textarea selects CONT; clearing reverts to 待回答
  const edgeTa = edgeCard.querySelector('textarea.wbq-qa-custom-in')!
  edgeTa.input('自定义策略 C')
  assert.equal(edgeCard.querySelector('.wbq-st')!.textContent, '已答完 · 未提交')
  assert.equal(edgeCard.classList.contains('picked'), true)
  edgeTa.input('')
  assert.equal(edgeCard.querySelector('.wbq-st')!.textContent, '待回答', 'clearing last custom answer reverts to 待回答')
  assert.equal(edgeCard.classList.contains('picked'), false)

  // Selecting then unselecting the only option reverts choice to null (待回答)
  const optABtn = edgeCard.querySelector('button.wbq-answer[data-need-id="q1"][data-v="方案 A"]')!
  optABtn.click()
  assert.equal(edgeCard.querySelector('.wbq-st')!.textContent, '已答完 · 未提交')
  optABtn.click()
  assert.equal(edgeCard.querySelector('.wbq-st')!.textContent, '待回答', 'unselecting last option reverts to 待回答')
  assert.equal(edgeCard.classList.contains('picked'), false)

  // Selecting secondary action and clicking .wbq-sec-go submits secondary choice
  edgeCard.querySelector('button.wbq-sec-btn[data-choice="keep folder"]')!.click()
  const edgeCardSec = edgeInst.list.querySelector('.wbq-card[data-id="H-edge-custom"]')!
  const secGoBtn = edgeCardSec.querySelector('button.wbq-sec-go')!
  assert.equal(edgeCardSec.querySelector('.wbq-sec-submit')!.hidden, false)
  secGoBtn.click()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(posted.length, 1)
  assert.deepEqual(posted[0].body, {
    answers: [{ id: 'H-edge-custom', choice: 'keep folder', expect_updated_at: '2026-12-24T03:00:00Z' }]
  })
  ;(edgeInst as unknown as { closeSheet: () => void }).closeSheet()

  // canCont === false fallback still renders read-only questions and actionable secondary choices
  const noContCard = edgeInst.list.querySelector('.wbq-card[data-id="H-edge-nocont"]')!
  assert.ok(noContCard.textContent.includes('原问题文本'), 'no-CONT card renders question text')
  assert.equal(noContCard.querySelector('.wbq-qa-go'), null, 'no-CONT card has no 回答并继续 submit button')
  const noContKeep = noContCard.querySelector('button.wbq-sec-btn[data-choice="keep folder"]')!
  noContKeep.click()
  const noContAfter = edgeInst.list.querySelector('.wbq-card[data-id="H-edge-nocont"]')!
  const noContSubmit = noContAfter.querySelector('button.wbq-sec-go')!
  assert.ok(noContSubmit, 'no-CONT card shows secondary submit button once choice is picked')
  noContSubmit.click()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(posted.length, 2)
  assert.deepEqual(posted[1].body, {
    answers: [{ id: 'H-edge-nocont', choice: 'keep folder', expect_updated_at: '2026-12-24T04:00:00Z' }]
  })
})

test('WI-74b49af0: work-items.html agents view keeps real work_item.title and surfaces outcome.summary/needs over 背景资料核查中', async () => {
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')

  const storage = new Map<string, string>()
  const qWin: Record<string, unknown> = {
    location: { search: '' },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, String(v)) },
      removeItem: (k: string) => { storage.delete(k) }
    },
    sessionStorage: { getItem: () => null, setItem() {} },
    document: { createElement: () => ({}), createTextNode: () => ({}), body: {} },
    Node: { [Symbol.hasInstance]: (x: unknown) => Boolean(x && typeof x === 'object' && 'nodeType' in (x as Record<string, unknown>)) },
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp, Error, Promise,
    parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
    setInterval: () => 0, clearInterval() {}, setTimeout: () => 0, clearTimeout() {},
    addEventListener() {}, removeEventListener() {}
  }
  qWin.window = qWin
  qWin.globalThis = qWin
  vm.runInNewContext(qJs, qWin)

  const buildStart = wiHtml.indexOf('function build(d)')
  const buildEnd = wiHtml.indexOf('function qTitle(q, a)', buildStart)
  assert.ok(buildStart > 0 && buildEnd > buildStart, 'unable to extract build(d) from work-items.html')

  const ctx: Record<string, unknown> = {
    WBQuestions: qWin.WBQuestions,
    HITL_RANK: { acceptance_release: 1 },
    ORDER: ['needs', 'running', 'queued', 'ready', 'failed', 'notice', 'done', 'idle'],
    hostCode: (r: { host?: string } | null) => (r && r.host) || 'codex',
    repoOf: () => 'loome',
    ts: (v: string) => (v ? Date.parse(v) : 0),
    clip: (s: string) => s,
    summarize: () => ({ text: 'fallback' }),
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp
  }
  vm.runInNewContext(wiHtml.slice(buildStart, buildEnd), ctx)
  const build = ctx.build as (d: unknown) => Array<{ key: string; name: string; summary: { text: string } }>

  const agents = build({
    questions: [
      {
        id: 'H-wi-1',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-1 needs a person (needs_decision)',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-24T01:00:00Z',
        updated_at: '2026-12-24T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-1' },
        outcome: {
          structured: true,
          summary: '需要确认默认导出格式和缓存迁移策略',
          needs: [{ id: 'q1', question: '导出格式？', options: ['CSV', 'XLSX'] }]
        },
        context: {
          triage: { sufficient: false, task: '后台任务进度核查' }
        }
      },
      {
        id: 'H-wi-2',
        status: 'open',
        hitl_type: 'acceptance_release',
        gate: 'H6',
        title: 'Run r-2 needs a person (needs_decision)',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-24T02:00:00Z',
        updated_at: '2026-12-24T02:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-2' },
        outcome: {
          structured: true,
          summary: '',
          needs: [{ id: 'q1', question: 'Q1?' }, { id: 'q2', question: 'Q2?' }]
        },
        context: {
          triage: { sufficient: false, task: '仅在无工作项标题时兜底' }
        }
      }
    ],
    loome: {
      runs: {
        manual: [
          { run_id: 'r-1', work_item_ref: 'wi-real', host: 'codex', branch: 'feat/export' },
          { run_id: 'r-2', host: 'codex', branch: 'feat/no-wi' }
        ]
      },
      work_items: {
        open: [{ id: 'wi-real', alias: 'WI-REAL', title: '优化导出格式与缓存兼容' }]
      }
    }
  })

  const a1 = agents.find((a) => a.key === 'run:r-1')!
  assert.ok(a1, 'agent row for r-1 must exist')
  assert.equal(a1.name, '优化导出格式与缓存兼容', 'work_item.title must not be overwritten by generic triage.task')
  assert.equal(a1.summary.text, '需要确认默认导出格式和缓存迁移策略', 'must surface outcome.summary instead of 背景资料核查中')

  const a2 = agents.find((a) => a.key === 'run:r-2')!
  assert.ok(a2, 'agent row for r-2 must exist')
  assert.equal(a2.name, '仅在无工作项标题时兜底', 'fallback triage.task still used when work_item.title is absent')
  assert.equal(a2.summary.text, '待回答 2 个问题', 'empty outcome.summary with needs falls back to 待回答 N 个问题 instead of 背景资料核查中')
})

test('WI-5b8b1c2d: attachAgentsToWorkItems excludes synthetic h: triage entries, preserves unmatched agents, and matches id/alias/number', async () => {
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const start = wiHtml.indexOf('function wiGatingReasons(wi)')
  const end = wiHtml.indexOf('/* ---------- toolbar ---------- */', start)
  assert.ok(start > 0 && end > start, 'unable to extract work-items.html model helpers')

  const matchStart = wiHtml.indexOf('function wiMatches(wi)')
  const matchEnd = wiHtml.indexOf('function cleanNavSearch(', matchStart)
  const grpStart = wiHtml.indexOf('function computeGroups()')
  const grpEnd = wiHtml.indexOf('function renderWorkItemList()', grpStart)
  assert.ok(matchStart > 0 && matchEnd > matchStart && grpStart > 0 && grpEnd > grpStart)

  const filterStart = wiHtml.indexOf('function activeN()')
  const filterEnd = wiHtml.indexOf('/* ---------- header strip ---------- */', filterStart)
  assert.ok(filterStart > 0 && filterEnd > filterStart)

  const script =
    wiHtml.slice(wiHtml.indexOf('const ORDER ='), wiHtml.indexOf('const STATE =')) +
    '\n' +
    wiHtml.slice(wiHtml.indexOf('const STATE ='), wiHtml.indexOf('const HOSTS =')) +
    '\n' +
    wiHtml.slice(wiHtml.indexOf('const WI_STATUS_ZH ='), wiHtml.indexOf('const HITL_RANK =')) +
    '\n' +
    wiHtml.slice(wiHtml.indexOf('function ts(v)'), wiHtml.indexOf('function rel(t)')) +
    '\n' +
    wiHtml.slice(start, end) +
    '\n' +
    wiHtml.slice(filterStart, filterEnd) +
    '\n' +
    wiHtml.slice(matchStart, matchEnd) +
    '\n' +
    wiHtml.slice(grpStart, grpEnd)

  const ctx: Record<string, unknown> = {
    ORDER: ['needs', 'notice', 'running', 'ready', 'queued', 'idle', 'failed', 'done'],
    WORK_ITEMS: [],
    STANDALONE: [],
    VISIBLE_WI: [],
    VISIBLE_STANDALONE: [],
    ui: { mode: 'active', f: { hosts: [], repo: 'all', done: false, q: '', project: 'all', types: ['bug'], mine: true } },
    SEARCH: { value: '' },
    save() {},
    renderBar() {},
    renderContent() {},
    window: { WBQuestions: { isAutoHandledWorkItem: () => false } },
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp
  }
  vm.runInNewContext(script, ctx)

  const attach = ctx.attachAgentsToWorkItems as (
    wis: Array<Record<string, unknown>>,
    agents: Array<Record<string, unknown>>
  ) => Array<Record<string, unknown>>
  const isActive = ctx.isWorkItemActive as (wi: Record<string, unknown>) => boolean
  const wiMatches = ctx.wiMatches as (wi: Record<string, unknown>) => boolean
  const standaloneMatches = ctx.standaloneMatches as (a: Record<string, unknown>) => boolean
  const activeN = ctx.activeN as () => number
  const computeGroups = ctx.computeGroups as () => Array<{ key: string; items: Array<{ kind: string; data: Record<string, unknown> }> }>

  const wis: Array<Record<string, unknown>> = [
    { id: 'wi-intake', alias: 'IN-1', number: '1', status: 'intake', title: 'Untriaged item' },
    { id: 'wi-alias', alias: 'WI-ALIAS', number: '2', status: 'ready', title: 'Matched by alias' },
    { id: 'wi-num', alias: 'WI-NUM', number: '300', status: 'ready', title: 'Matched by number' },
    { id: 'wi-done', alias: 'WI-DONE', number: '4', status: 'done', title: 'Completed item' }
  ]
  const agents: Array<Record<string, unknown>> = [
    // Synthetic h: triage question must NOT push into wi.agents or make wi active
    {
      key: 'h:WORK_ITEM:wi-intake',
      state: 'needs',
      host: 'L',
      t: 100,
      work_item: { id: 'wi-intake', alias: 'IN-1' },
      hitl: [{ id: 'WORK_ITEM:wi-intake', title: 'Triage IN-1' }],
      ask: [{ id: 'WORK_ITEM:wi-intake', title: 'Triage IN-1' }]
    },
    // Real run whose work_item.id is missing from wiIdx, but alias matches
    {
      key: 'run:r-alias',
      state: 'running',
      host: 'C',
      t: 200,
      run: { run_id: 'r-alias', status: 'running' },
      work_item: { id: 'stale-id', alias: 'WI-ALIAS', number: null },
      hitl: [],
      ask: []
    },
    // Real run matched only by number
    {
      key: 'run:r-num',
      state: 'ready',
      host: 'X',
      t: 150,
      run: { run_id: 'r-num', status: 'ready' },
      work_item: { id: 'missing-id', alias: 'missing-alias', number: '300' },
      hitl: [],
      ask: []
    },
    // Lingering active run for archived/missing work_item must fall back to standalone (not dropped)
    {
      key: 'run:r-orphan',
      state: 'needs',
      host: 'A',
      t: 300,
      run: { run_id: 'r-orphan', status: 'manual' },
      work_item: { id: 'wi-archived', alias: null, number: null },
      hitl: [{ id: 'H-orphan', title: 'Orphan question' }],
      ask: [{ id: 'H-orphan', title: 'Orphan question' }]
    },
    // Completed standalone session
    { key: 's:done-1', state: 'done', host: 'C', t: 50, hitl: [], ask: [] }
  ]

  const standalone = attach(wis, agents)
  ctx.WORK_ITEMS = wis
  ctx.STANDALONE = standalone

  // 1. Synthetic h: entry attached HITL/ask without leaking into wi.agents / isWorkItemActive
  assert.equal((wis[0].agents as unknown[]).length, 0, 'synthetic h: triage must not be added to wi.agents')
  assert.equal(wis[0].primaryAgent, null, 'synthetic h: triage must not become primaryAgent')
  assert.equal((wis[0].allHitl as unknown[]).length, 1, 'triage HITL still attaches to wi.allHitl')
  assert.equal((wis[0].askHitl as unknown[]).length, 1, 'triage ask still attaches to wi.askHitl')
  assert.equal(isActive(wis[0]), false, 'untriaged intake work item must not appear in active mode')

  // 2. Alias and number fallback lookup worked
  assert.equal((wis[1].agents as Array<{ key: string }>).map((a) => a.key).join(','), 'run:r-alias')
  assert.equal((wis[2].agents as Array<{ key: string }>).map((a) => a.key).join(','), 'run:r-num')

  // 3. Unmatched work_item fell back to standalone instead of being silently dropped
  assert.deepEqual(Array.from(standalone, (a) => a.key), ['run:r-orphan', 's:done-1'])

  // 4. Dead ui.f.types / ui.f.mine do NOT inflate activeN() or silently hide non-needs items
  assert.equal(activeN(), 0, 'legacy persisted ui.f.types and ui.f.mine must not inflate activeN()')
  assert.equal(wiMatches(wis[1]), true, 'legacy ui.f.mine must not hide running work items')
  assert.equal(standaloneMatches(standalone[0]), true, 'orphan needs run must be visible in active mode')
  assert.equal(standaloneMatches(standalone[1]), false, 'done standalone session hidden in active mode')

  // 5. ui.f.done controls completed items in all mode
  ;(ctx.ui as { mode: string; f: { done: boolean } }).mode = 'all'
  ;(ctx.ui as { mode: string; f: { done: boolean } }).f.done = false
  assert.equal(wiMatches(wis[3]), false)
  assert.equal(standaloneMatches(standalone[1]), false)
  ;(ctx.ui as { mode: string; f: { done: boolean } }).f.done = true
  assert.equal(wiMatches(wis[3]), true)
  assert.equal(standaloneMatches(standalone[1]), true)

  // 6. Active mode groups exclude untriaged intake and include orphan standalone run
  ;(ctx.ui as { mode: string; f: { done: boolean } }).mode = 'active'
  const groups = computeGroups()
  const allWiIds = groups.flatMap((g) => g.items.filter((i) => i.kind === 'wi').map((i) => i.data.id))
  const allSoloKeys = groups.flatMap((g) => g.items.filter((i) => i.kind === 'agent').map((i) => i.data.key))
  assert.ok(!allWiIds.includes('wi-intake'))
  assert.ok(allWiIds.includes('wi-alias') && allWiIds.includes('wi-num'))
  assert.deepEqual(Array.from(allSoloKeys), ['run:r-orphan'])

  // 7. Triage and future modes group accurately and exclude standalone sessions
  wis.push({ id: 'wi-future', alias: 'WI-FUT', number: '5', status: 'deferred', project: 'projA', title: 'Future item' })
  wis[0].project = 'projA'
  ;(ctx.ui as { mode: string }).mode = 'triage'
  const triageGroups = computeGroups()
  assert.equal(triageGroups.length, 1)
  assert.equal(triageGroups[0].key, 'wi-g:projA')
  assert.deepEqual(Array.from(triageGroups[0].items, (i) => i.data.id), ['wi-intake'])

  ;(ctx.ui as { mode: string }).mode = 'future'
  const futureGroups = computeGroups()
  assert.equal(futureGroups.length, 1)
  assert.equal(futureGroups[0].key, 'wi-g:deferred')
  assert.deepEqual(Array.from(futureGroups[0].items, (i) => i.data.id), ['wi-future'])

  // 8. wiEffectiveState preserves telemetry -> 'idle' and auto-handled -> 'queued' (never 'needs')
  const effState = ctx.wiEffectiveState as (wi: Record<string, unknown>) => string
  assert.equal(effState({ id: 'wi-tel', status: 'intake', bucket: 'telemetry' }), 'idle')
  ;(ctx.window as { WBQuestions: { isAutoHandledWorkItem: (wi: Record<string, unknown>) => boolean } }).WBQuestions.isAutoHandledWorkItem = (wi) => wi.id === 'wi-auto'
  assert.equal(effState({ id: 'wi-auto', status: 'intake' }), 'queued')

  // 9. primaryAgent prefers active/failed runs over inactive notice/idle runs
  const wiMixed = [{ id: 'wi-mix', alias: 'WI-MIX', number: '9', status: 'done', title: 'Mixed runs' }]
  attach(wiMixed, [
    { key: 'run:r-notice', state: 'notice', host: 'C', t: 500, run: { run_id: 'r-notice' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
    { key: 'run:r-idle', state: 'idle', host: 'C', t: 400, run: { run_id: 'r-idle' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
    { key: 'run:r-failed', state: 'failed', host: 'X', t: 200, run: { run_id: 'r-failed' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] }
  ])
  assert.equal((wiMixed[0] as unknown as { primaryAgent: { key: string } }).primaryAgent.key, 'run:r-failed')
  assert.equal(effState(wiMixed[0]), 'failed')
  attach(wiMixed, [
    { key: 'run:r-notice', state: 'notice', host: 'C', t: 500, run: { run_id: 'r-notice' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
    { key: 'run:r-running', state: 'running', host: 'A', t: 100, run: { run_id: 'r-running' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] }
  ])
  assert.equal((wiMixed[0] as unknown as { primaryAgent: { key: string } }).primaryAgent.key, 'run:r-running')
  assert.equal(effState(wiMixed[0]), 'running')

  // 9b. standaloneMatches respects ui.f.project
  const soloProjA = { key: 'run:r-pa', state: 'needs', host: 'C', work_item: { id: 'wi-pa', project: 'projA' }, search: '' }
  const soloProjB = { key: 'run:r-pb', state: 'needs', host: 'C', work_item: { id: 'wi-pb', project: 'projB' }, search: '' }
  const soloNoProj = { key: 's:np', state: 'running', host: 'C', search: '' }
  ;(ctx.ui as { mode: string; f: { project: string } }).mode = 'active'
  ;(ctx.ui as { mode: string; f: { project: string } }).f.project = 'projA'
  assert.equal(standaloneMatches(soloProjA), true)
  assert.equal(standaloneMatches(soloProjB), false)
  assert.equal(standaloneMatches(soloNoProj), false)
  ;(ctx.ui as { mode: string; f: { project: string } }).f.project = 'all'
  assert.equal(standaloneMatches(soloProjB), true)
  assert.equal(standaloneMatches(soloNoProj), true)
})

test('WI-5b8b1c2d: nav.js ?embed=1 skips BroadcastChannel onmessage, ResizeObserver, polling, and g-key navigation', async () => {
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  let fetchCalls = 0
  let resizeObserved = 0
  let keyListenerCount = 0
  let intervalCount = 0
  const posted: string[] = []
  const parentPosted: Array<{ msg: unknown; origin: string }> = []
  let channelInstance: { onmessage: unknown; postMessage: (msg: string) => void } | null = null

  class FakeBroadcastChannel {
    onmessage: unknown = null
    constructor() {
      channelInstance = this
    }
    postMessage(msg: string) {
      posted.push(msg)
    }
  }
  class FakeResizeObserver {
    observe() {
      resizeObserved += 1
    }
  }
  const makeEl = (tag: string) => ({
    tagName: tag.toUpperCase(),
    className: '',
    hidden: false,
    style: {},
    setAttribute() {},
    append() {},
    getBoundingClientRect() {
      return { height: 40 }
    }
  })
  const parentObj = {
    postMessage(msg: unknown, origin: string) {
      parentPosted.push({ msg, origin })
    }
  }
  const mockWindow: Record<string, unknown> = { addEventListener() {}, parent: parentObj }
  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    BroadcastChannel: FakeBroadcastChannel,
    ResizeObserver: FakeResizeObserver,
    URLSearchParams,
    document: {
      activeElement: null,
      documentElement: { classList: { add() {}, toggle() {} }, style: { setProperty() {} } },
      body: { prepend() { throw new Error('isEmbed must not prepend nav bar') } },
      createElement: makeEl,
      addEventListener() { keyListenerCount += 1 }
    },
    location: { pathname: '/graph.html', search: '?embed=1', href: '', origin: 'http://127.0.0.1:4176' },
    fetch: () => { fetchCalls += 1; throw new Error('isEmbed must not fetch data.json') },
    setInterval: () => { intervalCount += 1; return 1 },
    setTimeout,
    Date
  }
  sandbox.globalThis = sandbox
  vm.runInNewContext(navJs, sandbox, { filename: 'nav.js' })

  assert.equal(fetchCalls, 0)
  assert.equal(intervalCount, 0)
  assert.equal(resizeObserved, 0, 'isEmbed must not attach ResizeObserver to unmounted bar')
  assert.equal(keyListenerCount, 0, 'isEmbed must not register g-key navigation listener')
  assert.ok(channelInstance, 'BroadcastChannel should still be available for outgoing writes')
  assert.equal(channelInstance!.onmessage, null, 'isEmbed must not attach channel.onmessage')

  const wbData = mockWindow.WBData as { changed: (b?: boolean) => Promise<unknown>; poll: () => Promise<unknown> }
  await wbData.poll()
  assert.equal(fetchCalls, 0)
  const changedRes = await wbData.changed(true)
  assert.ok(changedRes, 'isEmbed WBData.changed() must resolve truthy so WBQuestions does not show a false refresh error')
  assert.deepEqual(posted, [], 'must not double-broadcast when parent postMessage relayed wb-graph-changed')
  assert.equal(parentPosted.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(parentPosted[0].msg)), { type: 'wb-graph-changed' })
  assert.equal(parentPosted[0].origin, 'http://127.0.0.1:4176')
  assert.equal(fetchCalls, 0)
})

test('WI-5b8b1c2d: work-items.html card layout CSS, WBOutline #cards wiring, QHOST filter key, and shared agent helpers', async () => {
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const readme = await readFile(path.join('README.md'), 'utf8')

  // Narrow viewport card layout rules + overflow guard + sticky header fix + reduced-motion
  assert.match(wiHtml, /\.cgrid\s*\{[^}]*minmax\(min\(300px,\s*100%\),\s*1fr\)/)
  assert.match(wiHtml, /\.cards\s*\{[^}]*padding:\s*0\s+16px\s+48px/)
  assert.match(wiHtml, /\.card-group\s*>\s*\.ghead\s*\{[^}]*top:\s*0;\s*margin:\s*0\s+-16px\s+10px/)
  assert.match(wiHtml, /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[^}]*\.tile\[data-s=running\]\s+\.tbar::after/)
  assert.match(wiHtml, /@media\s*\(max-width:\s*1100px\)\s*\{[\s\S]*?\.app\.detail-open:not\(\.layout-graph\)\s+\.detail\s*\{\s*display:\s*block/)
  assert.match(wiHtml, /@media\s*\(max-width:\s*680px\)\s*\{[\s\S]*?\.app\.layout-card\s+\.main\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\)/)
  assert.match(wiHtml, /@media\s*\(max-width:\s*680px\)\s*\{[\s\S]*?\.app\.layout-card\s+\.detail\s*\{\s*width:\s*100%/)

  // Dead CSS/JS removed
  assert.equal(wiHtml.includes('.bar.decide .agent-only'), false)
  assert.equal(wiHtml.includes('SUB_ORDER'), false)
  assert.equal(wiHtml.includes('olInit'), false)
  assert.equal(wiHtml.includes('ui.f.mine'), false)
  assert.equal(wiHtml.includes('ui.f.types'), false)
  assert.equal(wiHtml.includes("e.key === 'm'"), false)
  assert.equal(wiHtml.includes('function kindOf('), false)
  assert.equal(wiHtml.includes('const KINDS ='), false)
  assert.equal(wiHtml.includes('const STUCK ='), false)
  assert.equal(wiHtml.includes('.shead'), false)
  assert.equal(wiHtml.includes('.empty-needs'), false)

  // WBOutline targets #cards in card layout and attaches scroll listener + calls spy()
  assert.ok(wiHtml.includes("document.getElementById(ui.layout === 'card' ? 'cards' : 'list')"))
  assert.ok(wiHtml.includes("document.getElementById('cards').addEventListener('scroll', spy"))
  assert.match(wiHtml, /function renderCards\(\)[\s\S]*?OL\.set\(outline\);\s*spy\(\);/)

  // QHOST filter key includes sorted question IDs
  assert.ok(wiHtml.includes("const filterKey = scopeKey + ':' + ids.slice().sort().join(',');"))

  // Shared agent card helpers extracted and reused
  for (const fn of ['buildTodosCard', 'buildActivityCard', 'buildGitCard', 'buildAgentActionsCard', 'mountAskPanel']) {
    assert.ok(wiHtml.includes(`function ${fn}(`), `missing shared helper ${fn}`)
  }

  // README reflects 3-tab navigation
  assert.ok(readme.includes('3-tab navigation'))

  // Sociable test for buildWorkItemActionsOpts + real WBActions.buttons across running/ready/done/failed/queued runs
  const actStart = wiHtml.indexOf('function buildWorkItemActionsOpts(')
  const actEnd = wiHtml.indexOf('function renderWorkItemDetail(', actStart)
  assert.ok(actStart > 0 && actEnd > actStart)
  const actionsJs = await readFile(path.join('src', 'wb', 'actions.js'), 'utf8')
  const makeNode = (tag: string) => {
    const n: Record<string, unknown> = {
      tagName: tag.toUpperCase(),
      className: '',
      textContent: '',
      children: [] as Array<Record<string, unknown>>,
      style: {},
      classList: { add() {}, contains() { return false } },
      append(...kids: Array<Record<string, unknown>>) { (this.children as Array<Record<string, unknown>>).push(...kids) },
      replaceChildren(...kids: Array<Record<string, unknown>>) { this.children = [...kids] },
      setAttribute() {},
      addEventListener() {},
      querySelectorAll(sel: string) {
        const out: Array<Record<string, unknown>> = []
        const walk = (x: Record<string, unknown>) => {
          if (sel === 'button' && x.tagName === 'BUTTON') out.push(x)
          for (const c of (x.children as Array<Record<string, unknown>>) || []) if (c && typeof c === 'object') walk(c)
        }
        walk(n)
        return out
      }
    }
    return n
  }
  const actWin: Record<string, unknown> = {}
  const actCtx: Record<string, unknown> = {
    window: actWin,
    document: { activeElement: null, createElement: makeNode, createTextNode: (t: string) => ({ textContent: t }) },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    AbortController, setTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON
  }
  vm.runInNewContext(actionsJs, actCtx)
  vm.runInNewContext(wiHtml.slice(actStart, actEnd), actCtx)
  const buildOpts = actCtx.buildWorkItemActionsOpts as (wi: Record<string, unknown>) => { run?: { run_id?: string; status: string }; work_item: Record<string, unknown> }
  const wbButtons = (actWin.WBActions as { buttons: (t: null, o: unknown) => { querySelectorAll: (s: string) => Array<{ textContent: string }> } }).buttons
  const btnTexts = (wi: Record<string, unknown>) => wbButtons(null, buildOpts(wi)).querySelectorAll('button').map((b) => b.textContent)

  for (const st of ['running', 'ready']) {
    const wiAct = { id: 'WI-ACT', alias: 'WI-ACT', status: 'in_progress', agents: [{ run: { run_id: 'r-1', status: st } }] }
    const opts = buildOpts(wiAct)
    assert.equal(opts.run?.run_id, undefined, `must omit run_id for ${st} run to avoid duplicate run buttons`)
    assert.equal(opts.run?.status, st)
    assert.deepEqual(btnTexts(wiAct), ['查看工作项'], `must suppress 开工 and duplicate run buttons for ${st} run`)
  }
  for (const st of ['done', 'failed', 'queued']) {
    const wiStartable = { id: 'WI-OK', alias: 'WI-OK', status: 'ready', agents: [{ run: { run_id: 'r-2', status: st } }] }
    assert.equal(buildOpts(wiStartable).run, undefined, `${st} run must not block work_item_start`)
    assert.ok(btnTexts(wiStartable).includes('开工'), `${st} run must keep 开工 available on ready work item`)
  }

  // Behavioral test for mountAskPanel updating filter when a new question ID arrives
  const start = wiHtml.indexOf('function mountAskPanel(')
  const end = wiHtml.indexOf('function renderAgentExecCards(', start)
  assert.ok(start > 0 && end > start)
  const setFilterCalls: Array<{ ids: string[] }> = []
  let mountCalls = 0
  const qHost = { dataset: {} as Record<string, string> }
  const ctx: Record<string, unknown> = {
    QHOST: qHost,
    QINST: null,
    DATA: {},
    WBQuestions: {
      mount(_host: unknown, _data: unknown, opts: { filter: { ids: string[] } }) {
        mountCalls += 1
        setFilterCalls.push(opts.filter)
        return {
          setFilter(f: { ids: string[] }) {
            setFilterCalls.push(f)
          }
        }
      }
    },
    card: (_title: string, right: string, body: unknown) => ({ right, body })
  }
  vm.runInNewContext(wiHtml.slice(start, end), ctx)
  const mountAskPanel = ctx.mountAskPanel as (k: string, ask: Array<{ id: string }>) => unknown

  mountAskPanel('wi:WI-1', [{ id: 'Q-2' }, { id: 'Q-1' }])
  assert.equal(mountCalls, 1)
  assert.equal(qHost.dataset.key, 'wi:WI-1:Q-1,Q-2')
  // Same set in different order -> no redundant setFilter
  mountAskPanel('wi:WI-1', [{ id: 'Q-1' }, { id: 'Q-2' }])
  assert.equal(setFilterCalls.length, 1)
  // New question ID arrives -> MUST call setFilter immediately
  mountAskPanel('wi:WI-1', [{ id: 'Q-1' }, { id: 'Q-2' }, { id: 'Q-3' }])
  assert.equal(setFilterCalls.length, 2)
  assert.deepEqual(Array.from(setFilterCalls[1].ids), ['Q-1', 'Q-2', 'Q-3'])
  assert.equal(qHost.dataset.key, 'wi:WI-1:Q-1,Q-2,Q-3')
})

test('WI-5b8b1c2d: renderCards(), activeScrollEl(), OL.onPick(), and spy() target #cards in card layout', async () => {
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const rcStart = wiHtml.indexOf('function renderCards()')
  const rcEnd = wiHtml.indexOf('function ensureGraphFrame()', rcStart)
  const navStart = wiHtml.indexOf('function activeScrollEl()')
  const navEnd = wiHtml.indexOf('function glyph(', navStart)
  assert.ok(rcStart > 0 && rcEnd > rcStart && navStart > 0 && navEnd > navStart)

  const makeBox = (id: string, top: number) => {
    const scrolled: Array<{ top: number; behavior?: string }> = []
    const listeners: Record<string, Array<() => void>> = {}
    const children: Array<Record<string, unknown>> = []
    const box = {
      id,
      scrollTop: 0,
      children,
      scrolled,
      listeners,
      replaceChildren(...nodes: Array<Record<string, unknown>>) {
        this.children = nodes.flatMap((n) => (n && Array.isArray(n.children) ? (n.children as Array<Record<string, unknown>>) : [n]))
      },
      addEventListener(ev: string, fn: () => void) {
        listeners[ev] = listeners[ev] || []
        listeners[ev].push(fn)
      },
      getBoundingClientRect() {
        return { top }
      },
      scrollTo(opts: { top: number; behavior?: string }) {
        scrolled.push(opts)
      },
      querySelector(sel: string) {
        const m = /data-gk="([^"]+)"/.exec(sel)
        if (!m) return null
        return this.children.find((c) => c.attrs && (c.attrs as Record<string, string>)['data-gk'] === m[1]) || null
      },
      querySelectorAll() {
        return this.children.filter((c) => c.attrs && (c.attrs as Record<string, string>)['data-gk'])
      }
    }
    return box
  }

  const listBox = makeBox('list', 0)
  const cardsBox = makeBox('cards', 10)
  let outlineItems: Array<{ key: string; label: string; count: number }> = []
  let activeOutlineKey: string | null = null
  let onPickFn: ((k: string) => void) | null = null
  let spyCalls = 0
  let sectionIdx = 0

  const ctx: Record<string, unknown> = {
    ui: { layout: 'card', collapsed: {} as Record<string, boolean> },
    spyRaf: 0,
    CSS: { escape: (s: string) => s },
    cancelAnimationFrame() {},
    requestAnimationFrame: (fn: () => void) => { fn(); return 1 },
    save() {},
    renderContent() {},
    computeGroups: () => [
      { key: 'wi-s:needs', label: '等输入的任务', cls: 'g-needs', items: [{ kind: 'wi', data: { id: 'w1' } }] },
      { key: 'wi-s:running', label: '运行中', cls: '', items: [{ kind: 'wi', data: { id: 'w2' } }] }
    ],
    renderCardTile: (it: { data: { id: string } }) => ({ tile: it.data.id }),
    h: (tag: string, props: Record<string, unknown> | null, ...kids: unknown[]) => {
      const idx = tag === 'section' ? sectionIdx++ : 0
      return {
        tag,
        attrs: props || {},
        dataset: { gk: props && props['data-gk'] ? String(props['data-gk']) : '' },
        classList: { contains: () => false },
        children: kids,
        append(...n: unknown[]) { this.children.push(...n) },
        getBoundingClientRect() { return { top: idx === 0 ? 20 : 220 } }
      }
    },
    OL: {
      set(items: Array<{ key: string; label: string; count: number }>) { outlineItems = items },
      onPick(fn: (k: string) => void) { onPickFn = fn },
      current(k: string) { activeOutlineKey = k; spyCalls += 1 }
    },
    document: {
      createDocumentFragment: () => {
        const frag = { children: [] as unknown[], append(...n: unknown[]) { frag.children.push(...n) } }
        return frag
      },
      getElementById: (id: string) => (id === 'cards' ? cardsBox : id === 'list' ? listBox : null)
    }
  }

  vm.runInNewContext(wiHtml.slice(rcStart, rcEnd) + '\n' + wiHtml.slice(navStart, navEnd), ctx)
  ;(ctx.renderCards as () => void)()

  assert.equal(outlineItems.length, 2)
  assert.equal(outlineItems[0].key, 'wi-s:needs')
  assert.equal(activeOutlineKey, 'wi-s:needs', 'renderCards() must run spy() to highlight current group')
  assert.equal(spyCalls, 1)
  assert.equal((cardsBox.listeners.scroll || []).length, 1, '#cards must register passive scroll listener')
  assert.equal((ctx.activeScrollEl as () => { id: string })().id, 'cards')

  assert.ok(onPickFn)
  onPickFn!('wi-s:running')
  assert.equal(cardsBox.scrolled.length, 1, 'OL.onPick() must scroll #cards in card layout')
  assert.equal(listBox.scrolled.length, 0, 'OL.onPick() must not scroll hidden #list in card layout')
  assert.equal(cardsBox.scrolled[0].top, 210)
})

test('WI-5b8b1c2d: graph.html ?embed=1 handles wb-graph-ready handshake, wb-graph-sync, and embedFilter filtering', async () => {
  const graphHtml = await readFile(path.join('src', 'wb', 'graph.html'), 'utf8')
  const viewStart = graphHtml.indexOf('function view()')
  const viewEnd = graphHtml.indexOf('if (!opts.live) {', viewStart)
  const viewClose = graphHtml.indexOf('\n  }', viewEnd) + 4
  assert.ok(viewStart > 0 && viewEnd > viewStart)
  const viewFnBody = graphHtml.slice(viewStart, viewClose) + '\n  return inc;\n}'

  const parentWi = { raw: { id: 'p-1' }, parentNode: null }
  const wiKeep = { type: 'work_item', raw: { id: 'w-keep' }, parentNode: parentWi }
  const wiDrop = { type: 'work_item', raw: { id: 'w-drop' }, parentNode: null }
  const agentKeep = { ent: 'run:r-1', wi: wiKeep, live: true }
  const agentDrop = { ent: 'run:r-2', wi: wiDrop, live: true }
  const hitlKeep = { raw: { id: 'h-keep' }, parent: wiKeep }
  const hitlDrop = { raw: { id: 'h-drop' }, parent: null }

  const vCtx: Record<string, unknown> = {
    M: {
      parents: new Map([['p-1', parentWi]]),
      workItems: new Map([['p-1', parentWi], ['w-keep', wiKeep], ['w-drop', wiDrop]]),
      agents: new Map([['run:r-1', agentKeep], ['run:r-2', agentDrop]]),
      hitls: [hitlKeep, hitlDrop]
    },
    opts: { live: true },
    embedFilter: {
      wiIds: new Set(['w-keep']),
      agentEnts: new Set(['run:r-1']),
      hitlIds: new Set(['h-keep'])
    },
    Set
  }
  vm.runInNewContext(viewFnBody, vCtx)
  const inc = (vCtx.view as () => { agents: Set<{ ent: string }>; wis: Set<{ raw: { id: string } }>; parents: Set<{ raw: { id: string } }>; hitls: Set<{ raw: { id: string } }> })()
  assert.deepEqual(Array.from(inc.wis, (w) => w.raw.id), ['w-keep'])
  assert.deepEqual(Array.from(inc.parents, (p) => p.raw.id), ['p-1'])
  assert.deepEqual(Array.from(inc.agents, (a) => a.ent), ['run:r-1'])
  assert.deepEqual(Array.from(inc.hitls, (h) => h.raw.id), ['h-keep'])

  // Verify embed handshake posts wb-graph-ready and reacts to wb-graph-sync
  const embedStart = graphHtml.indexOf('if (isEmbed) {')
  const embedEnd = graphHtml.indexOf('setInterval(tickUpdated, 1000);', embedStart)
  assert.ok(embedStart > 0 && embedEnd > embedStart)
  const posted: Array<{ msg: unknown; origin: string }> = []
  const msgListeners: Array<(ev: { source: unknown; data: unknown }) => void> = []
  let loadedSnap: unknown = null
  const parentObj = {
    postMessage(msg: unknown, origin: string) { posted.push({ msg, origin }) }
  }
  const hCtx: Record<string, unknown> = {
    isEmbed: true,
    opts: { live: true },
    embedFilter: null as null | { wiIds: Set<string>; agentEnts: Set<string>; hitlIds: Set<string> },
    M: null,
    Set,
    Array,
    location: { origin: 'http://127.0.0.1:4176' },
    window: {
      parent: parentObj,
      addEventListener(ev: string, fn: (e: { source: unknown; data: unknown }) => void) {
        if (ev === 'message') msgListeners.push(fn)
      }
    },
    load(s: unknown) { loadedSnap = s },
    render() {},
    WBData: { watch() { throw new Error('embed must not call WBData.watch') } }
  }
  vm.runInNewContext(graphHtml.slice(embedStart, embedEnd), hCtx)
  assert.equal(posted.length, 1)
  assert.deepEqual(JSON.parse(JSON.stringify(posted[0].msg)), { type: 'wb-graph-ready' })
  assert.equal(posted[0].origin, 'http://127.0.0.1:4176')

  // Ignore messages from wrong source
  msgListeners[0]({ source: {}, data: { type: 'wb-graph-sync', snapshot: { bad: true }, filter: { live: false, wiIds: ['x'] } } })
  assert.equal(loadedSnap, null)
  assert.equal(hCtx.embedFilter, null)

  // Accept wb-graph-sync from window.parent
  msgListeners[0]({
    source: parentObj,
    data: { type: 'wb-graph-sync', snapshot: { ok: true }, filter: { live: false, wiIds: ['w-1'], agentEnts: ['run:r-1'], hitlIds: ['h-1'] } }
  })
  assert.deepEqual(loadedSnap, { ok: true })
  assert.equal((hCtx.opts as { live: boolean }).live, false)
  assert.deepEqual(Array.from((hCtx.embedFilter as { wiIds: Set<string> }).wiIds), ['w-1'])
})

test('submit closes inline form before WBData.changed() and pages flush deferred renders on focusout (WI-032a4910)', async () => {
  const actionsJs = await readFile(path.join('src', 'wb', 'actions.js'), 'utf8')
  const ovHtml = await readFile(path.join('src', 'wb', 'overview.html'), 'utf8')
  const wiHtml = await readFile(path.join('src', 'wb', 'work-items.html'), 'utf8')
  const graphHtml = await readFile(path.join('src', 'wb', 'graph.html'), 'utf8')
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')

  class El {
    tagName: string
    className = ''
    textContent = ''
    children: El[] = []
    style: Record<string, string> = {}
    dataset: Record<string, string> = {}
    listeners: Record<string, Array<(e: unknown) => void>> = {}
    isConnected = true
    disabled = false
    value = ''
    type = ''
    href = ''
    title = ''
    placeholder = ''
    rows = 0
    maxLength = 0
    classList = {
      add: (c: string) => { if (!this.className.split(/\s+/).includes(c)) this.className = (this.className + ' ' + c).trim() },
      contains: (c: string) => this.className.split(/\s+/).includes(c),
    }
    constructor(tag: string) { this.tagName = tag.toUpperCase() }
    append(...nodes: Array<El | string>) {
      for (const n of nodes) if (n != null && n !== '') this.children.push(typeof n === 'string' ? new TextEl(n) : n)
    }
    replaceChildren(...nodes: Array<El | string>) {
      for (const c of this.children) for (const d of c.all) d.isConnected = false
      this.children = []
      this.append(...nodes)
    }
    setAttribute() {}
    addEventListener(ev: string, fn: (e: unknown) => void) { (this.listeners[ev] ||= []).push(fn) }
    click() {
      const ev = { stopPropagation() {}, preventDefault() {} }
      for (const fn of this.listeners.click || []) fn(ev)
    }
    focus() { doc.activeElement = this }
    querySelector(sel: string): El | null {
      const tag = sel.toUpperCase()
      return this.all.find(e => e !== this && e.tagName === tag) || null
    }
    get all(): El[] {
      const out: El[] = [this]
      for (const c of this.children) out.push(...c.all)
      return out
    }
  }
  class TextEl extends El {
    constructor(t: string) { super('#text'); this.textContent = t }
  }
  const docListeners: Record<string, Array<() => void>> = {}
  const doc = {
    activeElement: null as El | null,
    createElement: (tag: string) => new El(tag),
    createTextNode: (t: string) => new TextEl(t),
    addEventListener: (ev: string, fn: () => void) => { (docListeners[ev] ||= []).push(fn) },
    dispatchEvent: (ev: { type: string }) => { for (const fn of docListeners[ev.type] || []) fn() },
  }
  let formOpenAtChanged: boolean | null = null
  let inputConnectedAtChanged: boolean | null = null
  let btnOpenAtChanged: boolean | null = null
  let lastInput: El | null = null
  let lastFormHost: El | null = null
  let lastBtnRoot: El | null = null
  let nextDecideFail = false
  const fetchMock = async (url: string) => {
    if (url === '/api/token') return { ok: true, status: 200, clone() { return this }, json: async () => ({ token: 'tok' }) }
    if (nextDecideFail) return { ok: false, status: 500, clone() { return this }, json: async () => ({ ok: false, error: 'boom' }) }
    return { ok: true, status: 200, clone() { return this }, json: async () => ({ ok: true, message: 'ok' }) }
  }
  const win: Record<string, unknown> = {
    WBData: {
      changed() {
        if (lastFormHost) {
          formOpenAtChanged = lastFormHost.querySelector('input') !== null
          inputConnectedAtChanged = !!(lastInput && lastInput.isConnected)
        }
        if (lastBtnRoot) {
          btnOpenAtChanged = lastBtnRoot.querySelector('textarea') !== null
        }
      },
    },
  }
  const vmSetTimeout = (fn: (...a: unknown[]) => void, ms?: number, ...args: unknown[]) => {
    const t = setTimeout(fn, ms, ...args)
    if (typeof (t as { unref?: () => void }).unref === 'function') (t as { unref: () => void }).unref()
    return t
  }
  const ctx: Record<string, unknown> = {
    window: win, document: doc, fetch: fetchMock, AbortController,
    setTimeout: vmSetTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON,
  }
  vm.runInNewContext(actionsJs, ctx)
  const WBA = win.WBActions as {
    workItemQuickActions: (wi: Record<string, unknown>, opts?: Record<string, unknown>) => { wrap: El; formHost: El }
    buttons: (target: El | null, opts: Record<string, unknown>) => El
  }

  // 1. Quick-triage inline form closes and detaches input BEFORE WBData.changed() fires
  const q = WBA.workItemQuickActions({ alias: 'WI-100', type: 'feature', status: 'intake' })
  lastFormHost = q.formHost
  q.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  const inp = q.formHost.querySelector('input')!
  lastInput = inp
  inp.focus()
  inp.value = 'next sprint'
  for (const fn of inp.listeners.input || []) fn({})
  for (const fn of inp.listeners.keydown || []) fn({ key: 'Enter', stopPropagation() {} })
  await new Promise(r => setTimeout(r, 20))
  assert.equal(formOpenAtChanged, false, 'inline form must be closed before WBData.changed() runs')
  assert.equal(inputConnectedAtChanged, false, 'inline input must be detached before WBData.changed() runs')

  // 1b. Escape closes form and dispatches wb-inline-close; failed submit replacing focused input also dispatches wb-inline-close
  let inlineCloseEvents = 0
  doc.addEventListener('wb-inline-close', () => { inlineCloseEvents++ })
  const qEsc = WBA.workItemQuickActions({ alias: 'WI-101', type: 'feature', status: 'intake' })
  qEsc.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  const inpEsc = qEsc.formHost.querySelector('input')!
  inpEsc.focus()
  for (const fn of inpEsc.listeners.keydown || []) fn({ key: 'Escape', stopPropagation() {} })
  assert.ok(inlineCloseEvents >= 1, 'Escape must emit wb-inline-close')
  assert.equal(qEsc.formHost.querySelector('input'), null, 'Escape must close inline form')

  const beforeFail = inlineCloseEvents
  nextDecideFail = true
  qEsc.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟')!.click()
  const inpFail = qEsc.formHost.querySelector('input')!
  inpFail.focus()
  inpFail.value = 'reason'
  for (const fn of inpFail.listeners.input || []) fn({})
  for (const fn of inpFail.listeners.keydown || []) fn({ key: 'Enter', stopPropagation() {} })
  await new Promise(r => setTimeout(r, 20))
  nextDecideFail = false
  assert.ok(inlineCloseEvents > beforeFail, 'failed submit detaching focused input must emit wb-inline-close')

  // 2. WBActions.buttons run_send closes textarea BEFORE WBData.changed() fires
  lastFormHost = null
  const btnRoot = WBA.buttons(null, { run: { run_id: 'run-1', status: 'running' } })
  lastBtnRoot = btnRoot
  btnRoot.all.find(e => e.tagName === 'BUTTON' && e.textContent === '发消息')!.click()
  const ta = btnRoot.querySelector('textarea')!
  ta.focus()
  ta.value = 'status?'
  for (const fn of ta.listeners.input || []) fn({})
  btnRoot.all.find(e => e.tagName === 'BUTTON' && e.textContent === '发送')!.click()
  await new Promise(r => setTimeout(r, 20))
  assert.equal(btnOpenAtChanged, false, 'run_send compose textarea must close before WBData.changed() runs')

  // 3. overview.html defers render while editing ov-qinput, holds across primary pointerdown->focusout,
  // ignores right-click pointerdown, resets on contextmenu/window blur, and flushes on pointerup and wb-inline-close
  const ovStart = ovHtml.indexOf('function isEditingQuickInput()')
  const ovEnd = ovHtml.indexOf('})();', ovStart)
  assert.ok(ovStart > 0 && ovEnd > ovStart, 'overview.html missing deferred render block')
  let ovRenders = 0
  let ovWatchFn: ((s: unknown) => void) | null = null
  const ovListeners: Record<string, Array<(e?: unknown) => void>> = {}
  const ovWinListeners: Record<string, Array<() => void>> = {}
  const ovDoc = {
    hidden: false,
    activeElement: { isConnected: true, classList: { contains: (c: string) => c === 'ov-qinput' } } as unknown,
    addEventListener: (ev: string, fn: (e?: unknown) => void) => { (ovListeners[ev] ||= []).push(fn) },
  }
  const ovWin = { addEventListener: (ev: string, fn: () => void) => { (ovWinListeners[ev] ||= []).push(fn) } }
  vm.runInNewContext(ovHtml.slice(ovStart, ovEnd), {
    document: ovDoc,
    window: ovWin,
    renderPending: false,
    pointerDown: false,
    flushAfterPointer: false,
    state: { snapshot: null },
    render: () => { ovRenders++ },
    WBData: { watch: (fn: (s: unknown) => void) => { ovWatchFn = fn } },
    setTimeout: vmSetTimeout,
  })
  ovWatchFn!({ ok: 1 })
  assert.equal(ovRenders, 0, 'overview.html must defer render while ov-qinput is focused')
  for (const fn of ovListeners.pointerdown || []) fn({ button: 0 })
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } }
  for (const fn of ovListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(ovRenders, 0, 'overview.html must NOT flush deferred render mid-click while pointer is down')
  for (const fn of ovListeners.pointerup || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(ovRenders, 1, 'overview.html must flush deferred render after pointerup')
  // Right-click (button 2) must NOT hold pointerDown
  ovDoc.activeElement = { isConnected: true, classList: { contains: (c: string) => c === 'ov-qinput' } }
  ovWatchFn!({ ok: 2 })
  for (const fn of ovListeners.pointerdown || []) fn({ button: 2 })
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } }
  for (const fn of ovListeners['wb-inline-close'] || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(ovRenders, 2, 'overview.html must flush immediately on wb-inline-close after non-primary pointerdown')
  // window blur resets stuck pointerDown
  ovDoc.activeElement = { isConnected: true, classList: { contains: (c: string) => c === 'ov-qinput' } }
  ovWatchFn!({ ok: 3 })
  for (const fn of ovListeners.pointerdown || []) fn({ button: 0 })
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } }
  for (const fn of ovListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(ovRenders, 2)
  for (const fn of ovWinListeners.blur || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(ovRenders, 3, 'overview.html must recover stuck pointerDown on window blur')

  // 4. work-items.html defers list/detail renders for wi-qinput, wi-qsel, and QHOST-only focus
  const wiStart = wiHtml.indexOf('function isEditingInline(active)')
  const wiEnd = wiHtml.indexOf('setInterval(tickUpdated', wiStart)
  assert.ok(wiStart > 0 && wiEnd > wiStart, 'work-items.html missing deferred poll block')
  let wiListRenders = 0
  let wiDetailRenders = 0
  const wiListeners: Record<string, Array<(e?: unknown) => void>> = {}
  const qhostChild = { isConnected: true, classList: { contains: () => false } }
  const wiDoc = {
    hidden: false,
    activeElement: { isConnected: true, classList: { contains: (c: string) => c === 'wi-qsel' } } as unknown,
    addEventListener: (ev: string, fn: (e?: unknown) => void) => { (wiListeners[ev] ||= []).push(fn) },
    getElementById: () => ({ textContent: '' }),
  }
  const wiCtx: Record<string, unknown> = {
    document: wiDoc,
    window: { addEventListener() {} },
    listPending: false, detailPending: false, pointerDown: false, flushAfterPointer: false,
    Date,
    DATA: null, WORK_ITEMS: [], AGENTS: [], STANDALONE: [], lastOk: 0, fetchErr: null, DECIDE: null,
    ui: { mode: 'triage' },
    QHOST: { contains: (el: unknown) => el === qhostChild },
    buildWorkItems: () => [], build: () => [], attachAgentsToWorkItems: () => [], WBQuestions: { update() {} }, setMode() {},
    renderTop() {}, renderBar() {},
    renderContent: () => { wiListRenders++ },
    renderDetail: () => { wiDetailRenders++ },
    setTimeout: vmSetTimeout,
  }
  vm.runInNewContext(wiHtml.slice(wiStart, wiEnd), wiCtx)
  ;(wiCtx.poll as (s: unknown) => void)({ ok: 1 })
  assert.equal(wiListRenders, 0, 'work-items.html must defer list render while wi-qsel is focused')
  assert.equal(wiDetailRenders, 0, 'work-items.html must defer detail render while wi-qsel is focused')
  wiDoc.activeElement = { isConnected: true, classList: { contains: () => false } }
  for (const fn of wiListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(wiListRenders, 1, 'work-items.html must flush deferred list render on focusout')
  assert.equal(wiDetailRenders, 1, 'work-items.html must flush deferred detail render on focusout')
  // QHOST-only focus: list renders immediately, detail defers and flushes on focusout / contextmenu reset
  wiDoc.activeElement = qhostChild
  ;(wiCtx.poll as (s: unknown) => void)({ ok: 2 })
  assert.equal(wiListRenders, 2, 'work-items.html must still render list while only QHOST is focused')
  assert.equal(wiDetailRenders, 1, 'work-items.html must defer detail while QHOST is focused')
  for (const fn of wiListeners.pointerdown || []) fn({ button: 0 })
  wiDoc.activeElement = { isConnected: true, classList: { contains: () => false } }
  for (const fn of wiListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(wiDetailRenders, 1, 'work-items.html must NOT flush detail mid-click while pointer is down')
  for (const fn of wiListeners.contextmenu || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(wiDetailRenders, 2, 'work-items.html must flush detail on contextmenu reset')

  // 5. graph.html behavioral test for panelPending deferral, pointer hold, focusout flush, and closePanel() clear
  const gStart = graphHtml.indexOf('let panelPending = false;')
  const gEnd = graphHtml.indexOf('function applyDecorations()', gStart)
  const gCloseStart = graphHtml.indexOf('function closePanel()')
  const gCloseEnd = graphHtml.indexOf('function bandKeyOfEnt(', gCloseStart)
  assert.ok(gStart > 0 && gEnd > gStart && gCloseStart > 0 && gCloseEnd > gCloseStart, 'graph.html missing deferred panel render block')
  let gPanelRenders = 0
  const gListeners: Record<string, Array<(e?: unknown) => void>> = {}
  const gQhostChild = { isConnected: true }
  const gDoc = {
    hidden: false,
    activeElement: gQhostChild as unknown,
    addEventListener: (ev: string, fn: (e?: unknown) => void) => { (gListeners[ev] ||= []).push(fn) },
    querySelector: () => ({ classList: { remove() {} } }),
  }
  const gCtx: Record<string, unknown> = {
    document: gDoc,
    window: { addEventListener() {} },
    QHOST: { contains: (el: unknown) => el === gQhostChild },
    selected: 'wi-1',
    panel: { classList: { remove() {} }, textContent: '' },
    view: () => ({ nodes: [], edges: [], bands: [] }),
    toEls: () => [],
    cy: { elements: () => ({ length: 0, remove() {} }), batch: (fn: () => void) => fn(), add() {}, resize() {} },
    applyDecorations() {}, updateChips() {}, hideTip() {}, runSearch() {}, buildRail() {}, semanticHeaders() {}, buildOutline() {},
    isCollapsed: () => false,
    opts: { group: 'none' },
    searchState: { q: '', pred: null },
    hovered: null, V: null, lastHdrZ: 0,
    $: () => ({ style: {}, textContent: '', disabled: false }),
    renderPanel: () => { gPanelRenders++ },
    setTimeout: vmSetTimeout,
  }
  vm.runInNewContext(graphHtml.slice(gStart, gEnd) + '\n' + graphHtml.slice(gCloseStart, gCloseEnd), gCtx)
  ;(gCtx.render as (f: boolean) => void)(false)
  assert.equal(gPanelRenders, 0, 'graph.html must defer renderPanel while QHOST is focused')
  for (const fn of gListeners.pointerdown || []) fn({ button: 0 })
  gDoc.activeElement = { isConnected: true }
  for (const fn of gListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(gPanelRenders, 0, 'graph.html must NOT flush panel mid-click while pointer is down')
  for (const fn of gListeners.pointerup || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(gPanelRenders, 1, 'graph.html must flush deferred panel render after pointerup')
  // closePanel() must clear stale panelPending so opening a new node and blurring does not tear down the panel
  gDoc.activeElement = gQhostChild
  ;(gCtx.render as (f: boolean) => void)(false)
  ;(gCtx.closePanel as () => void)()
  gCtx.selected = 'wi-2'
  gDoc.activeElement = { isConnected: true }
  for (const fn of gListeners.focusout || []) fn()
  await new Promise(r => setTimeout(r, 10))
  assert.equal(gPanelRenders, 1, 'closePanel() must clear stale panelPending')

  // 6. nav.js behavioral test: WBData.watch(fn) with cached latest updates counts without crashing when nums.questions is absent
  const nStart = navJs.indexOf('function updateCounts(d)')
  const nEnd = navJs.indexOf('if (channel) channel.onmessage', nStart)
  assert.ok(nStart > 0 && nEnd > nStart, 'nav.js missing updateCounts/WBData block')
  const runningEl = { textContent: '', title: '' }
  let fleetSeen: unknown = null
  const navCtx: Record<string, unknown> = {
    window: {},
    countQuestions: () => 3,
    nums: { running: runningEl },
    renderFleet: (d: unknown) => { fleetSeen = d },
    latest: { sessions: [{ status: 'running' }, { status: 'idle' }] },
    pending: null, revision: 0, consume: null, channel: null, err: null, retrying: false,
    updateErrorState() {}, Date, String, Boolean, fetch: async () => ({ ok: false }),
  }
  vm.runInNewContext(navJs.slice(nStart, nEnd), navCtx)
  let watched: unknown = null
  ;(navCtx.window as { WBData: { watch: (fn: (d: unknown) => void) => void } }).WBData.watch((d) => { watched = d })
  assert.equal(watched, navCtx.latest, 'WBData.watch must immediately replay cached latest snapshot')
  assert.equal(fleetSeen, navCtx.latest, 'WBData.watch with cached latest must invoke renderFleet')
  assert.equal(runningEl.textContent, '1', 'WBData.watch with cached latest must update running count')
})

test('D-ad2f1c9b P1 Needs-You redesign: unified filter bar, badge exclusion, ref_map XSS safety, WI-6cd09c65 outcome, batch recommend guardrail, archive lane', async () => {
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  assert.equal(qJs.includes('不自动重跑'), false, 'H4 rework copy must reflect auto-rework (D-953158a0)')
  assert.ok(navJs.includes("q.lane === 'owner'"), 'nav.js fallback badge count must count only owner lane')

  type El = {
    nodeType: number
    tagName: string
    className: string
    textContent: string
    hidden: boolean
    open: boolean
    checked: boolean
    disabled: boolean
    value: string
    dataset: Record<string, string>
    attrs: Record<string, string>
    style: Record<string, string>
    children: El[]
    parentNode: El | null
    listeners: Record<string, Array<(e?: unknown) => unknown>>
    classList: {
      add: (...c: string[]) => void
      remove: (...c: string[]) => void
      toggle: (c: string, f?: boolean) => void
      contains: (c: string) => boolean
    }
    setAttribute: (k: string, v: string) => void
    getAttribute: (k: string) => string | null
    append: (...nodes: unknown[]) => void
    prepend: (...nodes: unknown[]) => void
    replaceChildren: (...nodes: unknown[]) => void
    remove: () => void
    addEventListener: (ev: string, fn: (e?: unknown) => unknown) => void
    click: () => void
    focus: () => void
    scrollIntoView: () => void
    closest: (sel: string) => El | null
    querySelector: (sel: string) => El | null
    querySelectorAll: (sel: string) => El[]
    contains: (n: unknown) => boolean
    getClientRects: () => Array<Record<string, number>>
    get isConnected(): boolean
  }

  const matchesSel = (el: El, sel: string): boolean => {
    if (el.nodeType !== 1) return false
    const tagM = sel.match(/^[a-zA-Z0-9-]+/)
    if (tagM && el.tagName.toLowerCase() !== tagM[0].toLowerCase()) return false
    const clsMatches = sel.match(/\.[a-zA-Z0-9_-]+/g) || []
    for (const c of clsMatches) if (!el.classList.contains(c.slice(1))) return false
    const attrRe = /\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]/g
    let am: RegExpExecArray | null
    while ((am = attrRe.exec(sel)) !== null) {
      const val = am[1].startsWith('data-')
        ? el.dataset[am[1].slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())]
        : el.attrs[am[1]]
      if (am[2] === undefined) {
        if (val === undefined) return false
      } else if (String(val) !== am[2]) return false
    }
    return true
  }

  const makeEl = (tag: string, nodeType = 1): El => {
    const el: El = {
      nodeType,
      tagName: tag.toUpperCase(),
      className: '',
      _text: '',
      hidden: false,
      open: false,
      checked: false,
      disabled: false,
      value: '',
      dataset: {},
      attrs: {},
      style: {},
      children: [],
      parentNode: null,
      listeners: {},
      get isConnected() { return true },
      get textContent(): string {
        if (this.children.length) return this.children.map((c) => c.textContent).join('')
        return (this as unknown as { _text: string })._text || ''
      },
      set textContent(v: string) {
        this.children = []
        ;(this as unknown as { _text: string })._text = v == null ? '' : String(v)
      },
      classList: {
        add(...cs: string[]) {
          const s = new Set(el.className.split(/\s+/).filter(Boolean))
          for (const c of cs) s.add(c)
          el.className = [...s].join(' ')
        },
        remove(...cs: string[]) {
          const rem = new Set(cs)
          el.className = el.className.split(/\s+/).filter((c) => c && !rem.has(c)).join(' ')
        },
        toggle(c: string, force?: boolean) {
          const next = force === undefined ? !el.classList.contains(c) : Boolean(force)
          if (next) el.classList.add(c)
          else el.classList.remove(c)
        },
        contains(c: string) {
          return el.className.split(/\s+/).includes(c)
        }
      },
      setAttribute(k: string, v: string) {
        el.attrs[k] = String(v)
        if (k === 'class') el.className = String(v)
        if (k === 'value') el.value = String(v)
        if (k.startsWith('data-')) el.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = String(v)
      },
      getAttribute(k: string) {
        return Object.prototype.hasOwnProperty.call(el.attrs, k) ? el.attrs[k] : null
      },
      append(...nodes: unknown[]) {
        for (const n of nodes.flat(Infinity)) {
          if (n == null || n === false) continue
          if (typeof n === 'object' && (n as El).tagName === '#FRAGMENT') {
            el.append(...(n as El).children)
          } else if (typeof n === 'object') {
            ;(n as El).parentNode = el
            el.children.push(n as El)
          } else {
            const t = makeEl('#text', 3)
            ;(t as unknown as { _text: string })._text = String(n)
            t.parentNode = el
            el.children.push(t)
          }
        }
      },
      prepend(...nodes: unknown[]) {
        for (const n of [...nodes].reverse()) {
          if (!n || typeof n !== 'object') continue
          ;(n as El).parentNode = el
          el.children.unshift(n as El)
        }
      },
      replaceChildren(...nodes: unknown[]) {
        el.children = []
        ;(el as unknown as { _text: string })._text = ''
        el.append(...nodes)
      },
      replaceWith(next: El) {
        if (!el.parentNode) return
        const idx = el.parentNode.children.indexOf(el)
        if (idx >= 0) {
          next.parentNode = el.parentNode
          el.parentNode.children[idx] = next
        }
        el.parentNode = null
      },
      remove() {
        if (el.parentNode) el.parentNode.children = el.parentNode.children.filter((c) => c !== el)
        el.parentNode = null
      },
      addEventListener(ev: string, fn: (e?: unknown) => unknown) {
        ;(el.listeners[ev] ||= []).push(fn)
      },
      click() {
        const ev = { target: el, preventDefault() {}, stopPropagation() {} }
        if (el.tagName === 'INPUT' && el.attrs.type === 'checkbox') el.checked = !el.checked
        for (const fn of el.listeners.click || []) fn(ev)
        if (el.tagName === 'INPUT' && el.attrs.type === 'checkbox') {
          for (const fn of el.listeners.change || []) fn(ev)
        }
      },
      focus() {},
      scrollIntoView() {},
      closest(sel: string) {
        let cur: El | null = el
        while (cur) {
          if (matchesSel(cur, sel)) return cur
          cur = cur.parentNode
        }
        return null
      },
      querySelector(sel: string) {
        return el.querySelectorAll(sel)[0] || null
      },
      querySelectorAll(sel: string) {
        const parts = sel.trim().split(/\s+/)
        if (parts.length > 1) {
          let pool: El[] = [el]
          for (const p of parts) {
            const next: El[] = []
            for (const node of pool) next.push(...node.querySelectorAll(p))
            pool = [...new Set(next)]
          }
          return pool
        }
        const out: El[] = []
        const walk = (n: El) => {
          for (const c of n.children) {
            if (matchesSel(c, sel)) out.push(c)
            walk(c)
          }
        }
        walk(el)
        return out
      },
      contains(n: unknown) {
        if (n === el) return true
        return el.querySelectorAll('*').includes(n as El)
      },
      getClientRects() { return [{ width: 100, height: 20 }] }
    } as unknown as El
    return el
  }

  const body = makeEl('body')
  const posted: Array<{ url: string; body: unknown }> = []
  const storage = new Map<string, string>()
  const win: Record<string, unknown> = {
    location: { search: '', pathname: '/decide.html', hash: '' },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, String(v)) },
      removeItem: (k: string) => { storage.delete(k) },
    },
    sessionStorage: { getItem: () => null, setItem: () => {} },
    history: { replaceState() {} },
    getComputedStyle: () => ({ overflowY: 'visible' }),
    CSS: { escape: (s: string) => s },
    document: {
      body,
      activeElement: null,
      createElement: (tag: string) => makeEl(tag, 1),
      createTextNode: (t: string) => {
        const n = makeEl('#text', 3)
        ;(n as unknown as { _text: string })._text = String(t)
        return n
      },
      createDocumentFragment: () => makeEl('#fragment', 11),
      addEventListener() {},
      querySelectorAll: (s: string) => body.querySelectorAll(s),
    },
    Node: { [Symbol.hasInstance]: (x: unknown) => Boolean(x && typeof x === 'object' && 'nodeType' in (x as Record<string, unknown>)) },
    WBRequest: async (url: string, opts: { body?: string }) => {
      const parsed = opts?.body ? JSON.parse(opts.body) : null
      posted.push({ url, body: parsed })
      return {
        ok: true,
        status: 200,
        json: async () => ({
          results: ((parsed?.answers || []) as Array<{ id: string }>).map((a) => ({ id: a.id, ok: true, status: 'answered' }))
        })
      }
    },
    WBData: { changed: async () => true },
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp, Error, Promise,
    URLSearchParams, parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
    setInterval: () => 0, clearInterval: () => {}, setTimeout, clearTimeout,
    addEventListener: () => {}, removeEventListener: () => {},
  }
  win.window = win
  win.globalThis = win
  vm.runInNewContext(qJs, win, { filename: 'questions.js' })
  const WBQ = win.WBQuestions as {
    mount: (c: El, d: unknown, o: unknown) => { root: El; list: El; head: El; sheetEl: El | null }
    count: (d: unknown) => number
  }

  const data = {
    generated_at: '2026-12-29T06:00:00Z',
    ref_map: {
      'D-1234abcd': { title: '决策：<script>alert(1)</script>工作台收敛', kind: 'decision', status: 'active', summary: '安全渲染测试' },
      'WI-11112222': { title: '示例商城导出优化', kind: 'feature', status: 'done', summary: '' },
    },
    archive: [
      { id: 'H-old-1', kind: 'hitl', gate: 'H4', title: 'Branch ready for WI-11112222', answer: 'accept', answer_text: '已合入主干', closed_at: '2026-12-28T10:00:00Z' },
      { id: 'WI-old-2', kind: 'improvement', title: '旧归档工作项', status: 'done', updated_at: '2026-12-27T08:00:00Z' },
    ],
    questions: [
      // Safe H6 in loome scope
      {
        id: 'H-safe-1',
        status: 'open',
        gate: 'H6',
        lane: 'owner',
        scope: { id: 'repo:loome', label: 'loome', kind: 'repo' },
        labels: ['loome', '方案决策'],
        batch_eligible: true,
        batch_block_reason: null,
        hard_gate: false,
        recommended: 'answer and continue',
        title: 'WI-11112222 · Run r-1 waits for answer',
        body: 'details',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-28T01:00:00Z',
        updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-1' },
        outcome: {
          structured: true,
          outcome: 'needs_decision',
          summary: '依赖 D-1234abcd 决策确认。',
          needs: [{ id: 'q1', question: '是否采用方案 A？', options: ['方案 A', '方案 B'], recommended: '方案 A' }]
        },
        context: { run: { run_id: 'r-1', status: 'manual', task_title: 'WI-11112222 · 优化导出缓存策略' } }
      },
      // Irreversible H6 (H-c9109479) in loome scope -> MUST be auto-skipped!
      {
        id: 'H-c9109479',
        status: 'open',
        gate: 'H6',
        lane: 'owner',
        scope: { id: 'repo:loome', label: 'loome', kind: 'repo' },
        labels: ['loome', '含高风险/不可逆'],
        batch_eligible: false,
        batch_block_reason: '含不可逆或权限门禁子题，需人工单独确认',
        hard_gate: false,
        recommended: 'answer and continue',
        title: '测试库硬沙箱清理',
        body: 'details',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-28T02:00:00Z',
        updated_at: '2026-12-28T02:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-2' },
        outcome: {
          structured: true,
          summary: '需确认是否删除实库测试残留。',
          needs: [{ id: 'q1', question: '是否清理实库 loome.db？', options: ['批准清理', '暂不清理'], recommended: '批准清理' }]
        },
        context: { run: { run_id: 'r-2', status: 'manual', task_title: 'WI-6b102e63 · 实库清理审批' } }
      },
      // WI-6cd09c65 ops_error H4 card -> excluded from owner badge, shown in ops lane with full outcome & no blanket 资料不足!
      {
        id: 'H-3f67c6ab',
        status: 'open',
        gate: 'H4',
        lane: 'ops',
        scope: { id: 'repo:loome', label: 'loome', kind: 'repo' },
        labels: ['loome', '流程异常'],
        batch_eligible: false,
        batch_block_reason: '流程异常，归入 ops 通道单独处理',
        hard_gate: false,
        recommended: null,
        title: 'Branch ready for WI-6cd09c65',
        body: 'done',
        choices: ['accept', 'rework'],
        created_at: '2026-12-24T13:00:00Z',
        updated_at: '2026-12-24T13:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-3', failure_code: 'review_malformed' },
        review: { status: 'ops_error', code: 'malformed', reason: '评审器输出格式异常（未返回合法 JSON 结论）', must_fix_count: 0, must_fix_summary: [] },
        apply_status: { state: 'warning', code: 'review_malformed', reason: '评审器输出格式异常（未返回合法 JSON 结论）' },
        git_stats: [{ repo: 'loome', commit: '6b24fe41234', files_changed: 3, insertions: 42, deletions: 7, commits_ahead: 2 }],
        outcome: {
          structured: true,
          outcome: 'done',
          summary: '已完成钉钉自动回话白名单扩展。',
          done: ['新增 fail-closed check_auto_reply_allowlist']
        },
        context: {
          triage: { task: 'AI 自动回话白名单', queue: 'ops', sufficient: false, missing_fields: ['git_stats'] },
          run: { run_id: 'r-3', status: 'manual', task_title: 'WI-6cd09c65 · 自动回话白名单' }
        }
      },
      // Separate scope item in demo_service
      {
        id: 'H-cp-1',
        status: 'open',
        gate: 'H6',
        lane: 'owner',
        scope: { id: 'repo:demo_service', label: 'demo_service', kind: 'repo' },
        labels: ['demo_service'],
        batch_eligible: true,
        recommended: 'answer and continue',
        title: '课程计划字段确认',
        body: '',
        choices: ['answer and continue', 'keep folder'],
        created_at: '2026-12-28T03:00:00Z',
        updated_at: '2026-12-28T03:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-4' },
        outcome: {
          structured: true,
          summary: '需确认课程字段默认值',
          needs: [{ id: 'c1', question: '默认值选什么？', options: ['0', '1'], recommended: '0' }]
        },
        context: { run: { run_id: 'r-4', status: 'manual', task_title: '课程字段默认值' } }
      },
      // Info notice -> excluded from owner badge
      {
        id: 'H-notice-1',
        status: 'open',
        lane: 'info',
        title: '通知测试',
        body: '无需操作',
        choices: [],
        created_at: '2026-12-28T04:00:00Z',
        origin: { kind: 'notice' }
      }
    ]
  }

  // 1. Topbar badge counts ONLY true owner items (H-safe-1, H-c9109479, H-cp-1 = 3; excludes ops H-3f67c6ab & info H-notice-1)
  assert.equal(WBQ.count(data), 3, 'red badge must count only owner lane items')

  const container = makeEl('div')
  body.append(container)
  const inst = WBQ.mount(container, data, { mode: 'inline', outline: false, keyboard: false })

  // 2. Unified top filter bar defaults to owner lane with correct counts
  assert.ok(inst.head.querySelector('.wbq-filterbar'), 'must render unified top filterbar')
  assert.equal(inst.head.querySelector('.wbq-lane-btn[data-lane="owner"]')!.getAttribute('aria-pressed'), 'true')
  assert.ok(inst.head.querySelector('.wbq-lane-btn[data-lane="ops"]')!.textContent.includes('1'))
  assert.ok(inst.head.querySelector('.wbq-lane-btn[data-lane="archive"]')!.textContent.includes('2'))

  // 3. Leading raw ID stripped from card title + ref_map rendered safely (no XSS HTML element created)
  const safeCard = inst.list.querySelector('.wbq-card[data-id="H-safe-1"]')!
  assert.equal(safeCard.querySelector('.wbq-what')!.textContent.startsWith('WI-11112222'), false, 'leading raw ID must be stripped from title')
  const refChip = safeCard.querySelector('.wbq-ref[data-ref="D-1234abcd"]')!
  assert.ok(refChip, 'inline ref_map chip must render')
  assert.ok(refChip.textContent.includes('<script>alert(1)</script>'), 'untrusted ref_map text must stay literal textContent')
  assert.equal(refChip.querySelectorAll('script').length, 0, 'ref_map must never create <script> DOM elements')

  // 4. Scope filtering narrows to loome (2 items: 1 eligible + 1 blocked H-c9109479)
  const loomePill = inst.head.querySelector('.wbq-scope-pill[data-scope="repo:loome"]')!
  loomePill.click()
  assert.equal(inst.list.querySelectorAll('.wbq-card').length, 2)
  const bbar = inst.head.querySelector('.wbq-batchbar')!
  assert.ok(bbar.textContent.includes('1 条可安全按推荐处理'))
  assert.ok(bbar.textContent.includes('1 条需人工确认或缺少安全推荐，将自动跳过'))

  // 5. Batch recommend preview sheet: Group A checked, Group B (H-c9109479) NEVER auto-checked!
  bbar.querySelector('.wbq-batchbar-go')!.click()
  const sheet = inst.sheetEl!
  assert.ok(sheet, 'batch preview sheet must open')
  const groupA = sheet.querySelectorAll('.wbq-batch-a')
  const groupB = sheet.querySelector('.wbq-batch-b')!
  assert.equal(groupA.length, 1, 'only safe item in Group A')
  assert.equal(groupA[0].querySelector('input')!.checked, true, 'Group A checked by default')
  assert.ok(groupB.textContent.includes('实库清理审批'), 'H-c9109479 must be in Group B skipped list')
  assert.equal(groupB.querySelectorAll('input').length, 0, 'Group B must never have an auto-checked checkbox')
  assert.ok(groupB.textContent.includes('含不可逆或权限门禁子题'), 'must display batch_block_reason')

  // Confirm submit calls POST /api/answer with structured answers ONLY for safe item
  sheet.querySelector('.wbq-sfoot .wbq-primary')!.click()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(posted.length, 1)
  assert.deepEqual(posted[0].body, {
    answers: [{
      id: 'H-safe-1',
      choice: 'answer and continue',
      expect_updated_at: '2026-12-28T01:00:00Z',
      answers: { q1: '方案 A' }
    }]
  })

  // Close sheet & switch to ops lane -> verify WI-6cd09c65 shows full outcome, ops_error, missing_fields, git_stats, NO 资料不足!
  sheet.querySelector('.wbq-sfoot .wbq-primary')!.click()
  inst.head.querySelector('.wbq-lane-btn[data-lane="ops"]')!.click()
  const opsCard = inst.list.querySelector('.wbq-card[data-id="H-3f67c6ab"]')!
  assert.ok(opsCard, 'H-3f67c6ab must appear in ops lane')
  assert.equal(opsCard.textContent.includes('资料不足'), false, 'must NOT blanket-mask with 资料不足 when outcome exists')
  assert.ok(opsCard.textContent.includes('已完成钉钉自动回话白名单扩展'), 'outcome.summary must be visible')
  assert.ok(opsCard.textContent.includes('新增 fail-closed check_auto_reply_allowlist'), 'outcome.done must be visible')
  assert.ok(opsCard.textContent.includes('评审异常'), 'ops_error review badge must be distinct')
  assert.ok(opsCard.textContent.includes('评审器输出格式异常'), 'ops_error reason must be visible')
  assert.ok(opsCard.textContent.includes('代码变更统计'), 'missing_fields hint must be visible')
  assert.ok(opsCard.textContent.includes('6b24fe4'), 'structured git_stats commit must be visible')
  assert.ok(opsCard.textContent.includes('2 提交'), 'structured git_stats commits_ahead must be visible')

  // 6. Switch to archive lane -> renders real data.archive with inline ref_map chip
  inst.head.querySelector('.wbq-lane-btn[data-lane="archive"]')!.click()
  const archRows = inst.list.querySelectorAll('.wbq-archive-row')
  assert.equal(archRows.length, 2, 'must render data.archive items')
  assert.ok(archRows[0].textContent.includes('示例商城导出优化'), 'archive row resolves WI-11112222 via ref_map')

  // 7. Lane filtering in pending(), archive search without history fallback, hard_gate precedence, panel-mode ops visibility, and safe recommendation guards:
  const pending = (WBQ as unknown as { pending: (d: unknown) => Array<{ id: string }> }).pending(data)
  assert.deepEqual(Array.from(pending.map((p) => p.id)).sort(), ['H-c9109479', 'H-cp-1', 'H-safe-1'])
  // Archive search with no matches does not fall back to history
  const dataWithHist = Object.assign({}, data, { triage: { history: [{ id: 'OLD-1', task: '不应出现的旧记录', note: '' }] } })
  const c2 = makeEl('div')
  body.append(c2)
  const inst2 = WBQ.mount(c2, dataWithHist, { mode: 'inline', outline: false, keyboard: false })
  inst2.head.querySelector('.wbq-lane-btn[data-lane="archive"]')!.click()
  const sIn = inst2.head.querySelector('.wbq-search')!
  sIn.value = 'ZZZZ-NOMATCH'
  for (const fn of sIn.listeners.input || []) fn({ target: sIn })
  assert.equal(inst2.list.querySelectorAll('.wbq-archive-row').length, 0)
  assert.equal(inst2.list.textContent.includes('不应出现的旧记录'), false)
  // Unfiltered info lane badge stays unchanged during search
  assert.ok(inst2.head.querySelector('.wbq-lane-btn[data-lane="info"]')!.textContent.includes('1'))
  // hard_gate: true overrides mistaken batch_eligible: true
  const dataHardGate = Object.assign({}, data, {
    questions: [Object.assign({}, data.questions[0], { id: 'H-hg', hard_gate: true, batch_eligible: true })]
  })
  const c3 = makeEl('div')
  body.append(c3)
  const inst3 = WBQ.mount(c3, dataHardGate, { mode: 'inline', outline: false, keyboard: false })
  assert.ok(inst3.head.querySelector('.wbq-batchbar')!.textContent.includes('0 条可安全按推荐处理'))
  // Panel mode with explicit filter still surfaces ops-lane item for host slide-overs
  const c4 = makeEl('div')
  body.append(c4)
  const inst4 = WBQ.mount(c4, data, { mode: 'panel', filter: { ids: ['H-3f67c6ab'] }, keyboard: false })
  assert.equal(inst4.list.querySelectorAll('.wbq-card[data-id="H-3f67c6ab"]').length, 1)
  // 'save and remove' and triage.sufficient === false (without outcome) are excluded from batch recommend
  const dataUnsafeRec = Object.assign({}, data, {
    questions: [
      {
        id: 'H-rm-1', status: 'open', gate: 'H6', lane: 'owner', choices: ['save and remove', 'keep folder'],
        recommended: 'save and remove', batch_eligible: true, title: 'Delete worktree', body: '',
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-rm' }, context: { run: { run_id: 'r-rm', status: 'manual' } }
      },
      {
        id: 'H-insuff-1', status: 'open', gate: 'H6', lane: 'owner', choices: ['keep folder', 'keep waiting'],
        recommended: 'keep folder', batch_eligible: true, title: 'Insufficient item', body: '',
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-in' },
        context: { triage: { task: 'Insufficient item', queue: 'owner', sufficient: false }, run: { run_id: 'r-in', status: 'manual' } }
      }
    ]
  })
  const c5 = makeEl('div')
  body.append(c5)
  const inst5 = WBQ.mount(c5, dataUnsafeRec, { mode: 'inline', outline: false, keyboard: false })
  assert.ok(inst5.head.querySelector('.wbq-batchbar')!.textContent.includes('0 条可安全按推荐处理'))
  // Unpushed work_item_triage preserves batch_eligible/hard_gate/scope/labels and rejects unanswered prep.questions
  const dataUnpushedGuard = Object.assign({}, data, {
    questions: [
      { id: 'H-m1', status: 'open', lane: 'ops', choices: ['accept'], context: { triage: { queue: 'internal' } } }
    ],
    work_item_triage: [
      {
        id: 'wi-blocked-1', alias: 'WI-BLK', status: 'intake', title: 'Blocked triage',
        scope: { id: 'repo:loome', label: 'loome', kind: 'repo' }, labels: ['loome'],
        batch_eligible: false, batch_block_reason: '需要人工确认优先级',
        prep: { digest: { decision: 'accept' } }
      },
      {
        id: 'wi-asks-1', alias: 'WI-ASK', status: 'intake', title: 'Has open prep questions',
        prep: { digest: { decision: 'accept' }, questions: ['请选择默认策略？'] }
      }
    ]
  })
  assert.equal(WBQ.count(dataUnpushedGuard), 2)
  const c6 = makeEl('div')
  body.append(c6)
  const inst6 = WBQ.mount(c6, dataUnpushedGuard, { mode: 'inline', outline: false, keyboard: false })
  assert.ok(inst6.head.querySelector('.wbq-batchbar')!.textContent.includes('0 条可安全按推荐处理'))
  assert.ok(inst6.head.querySelector('.wbq-lane-btn[data-lane="ops"]')!.textContent.includes('0'))
  assert.ok(inst6.head.querySelector('.wbq-lane-btn[data-lane="info"]')!.textContent.includes('1'))
  // Blocked / ask-bearing unpushed work items are NOT auto-pre-selected into the footer
  assert.ok(inst6.root.querySelector('.wbq-foot')!.textContent.includes('已选 0 项'))

  // 8. Interactive owner-lane flows: .wbq-safe-toggle, live .wbq-search (renderListOnly + replaceWith), and per-card .wbq-fill-rec
  storage.delete('wbq-pref:v1')
  const c7 = makeEl('div')
  body.append(c7)
  const inst7 = WBQ.mount(c7, data, { mode: 'inline', outline: false, keyboard: false })
  // Toggle 仅看可安全按推荐 -> narrows from 3 owner items to 2 eligible items (H-c9109479 hidden)
  assert.equal(inst7.list.querySelectorAll('.wbq-card').length, 3)
  inst7.head.querySelector('.wbq-safe-toggle')!.click()
  assert.equal(inst7.list.querySelectorAll('.wbq-card').length, 2)
  assert.equal(inst7.list.querySelector('.wbq-card[data-id="H-c9109479"]'), null)
  // Toggle off & search owner lane -> updates list and batch bar via replaceWith
  inst7.head.querySelector('.wbq-safe-toggle')!.click()
  const ownerSearch = inst7.head.querySelector('.wbq-search')!
  ownerSearch.value = '课程字段'
  for (const fn of ownerSearch.listeners.input || []) fn({ target: ownerSearch })
  assert.equal(inst7.list.querySelectorAll('.wbq-card').length, 1)
  assert.ok(inst7.head.querySelector('.wbq-batchbar')!.textContent.includes('共 1 条'))
  // Per-card 填入推荐 populates H6 sub-question answer
  const cpCard = inst7.list.querySelector('.wbq-card[data-id="H-cp-1"]')!
  assert.equal(cpCard.querySelector('.wbq-qa-prog')!.textContent, '已答 0 / 1')
  cpCard.querySelector('.wbq-fill-rec')!.click()
  const cpCardAfter = inst7.list.querySelector('.wbq-card[data-id="H-cp-1"]')!
  assert.equal(cpCardAfter.querySelector('.wbq-qa-prog')!.textContent, '已答 1 / 1')

  // 9. reviewOf/applyStatusOf/gitStatsOf fall through legacy/empty objects to run.*
  const dataFallback = Object.assign({}, data, {
    questions: [
      {
        id: 'H-fb-ops', status: 'open', gate: 'H4', choices: ['accept', 'rework'],
        title: 'Fallback ops review', body: '', git_stats: [],
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-fb' },
        context: {
          review: { category: 'review', title: 'legacy note' },
          apply_status: {},
          run: {
            run_id: 'r-fb', status: 'manual',
            review: { status: 'ops_error', code: 'malformed', reason: 'run 评审输出异常' },
            git_stats: [{ repo: 'loome', commit: 'abc1234', commits_ahead: 1 }]
          }
        }
      }
    ]
  })
  assert.equal(WBQ.count(dataFallback), 0, 'legacy context.review must not mask run.review ops_error')
  const c8 = makeEl('div')
  body.append(c8)
  const inst8 = WBQ.mount(c8, dataFallback, { mode: 'inline', outline: false, keyboard: false })
  inst8.head.querySelector('.wbq-lane-btn[data-lane="ops"]')!.click()
  const fbCard = inst8.list.querySelector('.wbq-card[data-id="H-fb-ops"]')!
  assert.ok(fbCard.textContent.includes('run 评审输出异常'))
  assert.ok(fbCard.textContent.includes('abc1234'))
  assert.ok(fbCard.textContent.includes('1 提交'))

  // 10. status='unknown' does not block fallthrough or render a blank banner; non-malformed OPS_ERROR_CODES route to ops; missing batch_eligible fails closed
  const dataRound5 = Object.assign({}, data, {
    questions: [
      {
        id: 'H-unk-rev', status: 'open', gate: 'H4', lane: 'owner', choices: ['accept', 'rework'],
        title: 'Unknown review stub', body: '',
        review: { status: 'unknown', code: null, reason: '', must_fix_count: 0, must_fix_summary: [] },
        apply_status: { state: 'unknown', reason: '' },
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-u1' },
        context: { run: { run_id: 'r-u1', status: 'manual' } }
      },
      {
        id: 'H-ops-timeout', status: 'open', gate: 'H4', choices: ['accept', 'rework'],
        title: 'Timeout ops error', body: '',
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-to', failure_code: 'review_timeout' },
        context: { run: { run_id: 'r-to', status: 'manual' } }
      },
      {
        id: 'H-missing-be', status: 'open', gate: 'H6', lane: 'owner', choices: ['answer and continue', 'keep folder'],
        recommended: 'answer and continue', title: 'Missing batch_eligible', body: '',
        created_at: '2026-12-28T01:00:00Z', updated_at: '2026-12-28T01:00:00Z',
        origin: { kind: 'run', mode: 'question', run_id: 'r-mbe' },
        outcome: { structured: true, summary: 'test', needs: [{ id: 'q1', question: 'ok?', options: ['yes', 'no'], recommended: 'yes' }] },
        context: { run: { run_id: 'r-mbe', status: 'manual' } }
      }
    ]
  })
  assert.equal(WBQ.count(dataRound5), 2, 'review_timeout must be excluded from owner count')
  const c9 = makeEl('div')
  body.append(c9)
  const inst9 = WBQ.mount(c9, dataRound5, { mode: 'inline', outline: false, keyboard: false })
  const unkCard = inst9.list.querySelector('.wbq-card[data-id="H-unk-rev"]')!
  assert.equal(unkCard.querySelector('.wbq-rev-banner'), null, 'unknown review/apply_status must not render blank banner')
  assert.ok(inst9.head.querySelector('.wbq-batchbar')!.textContent.includes('0 条可安全按推荐处理'), 'missing batch_eligible must fail closed')
})

async function loadWBQuestions() {
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  const storage = new Map<string, string>()
  const qWin: Record<string, unknown> = {
    location: { search: '', pathname: '/decide.html', href: 'http://localhost/decide.html' },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, String(v)) },
      removeItem: (k: string) => { storage.delete(k) },
    },
    sessionStorage: { getItem: () => null, setItem: () => {} },
    document: { createElement: () => ({}), createTextNode: () => ({}), body: {} },
    Node: function Node() {},
    Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp, Error, Promise,
    parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
    setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
    addEventListener: () => {}, removeEventListener: () => {},
  }
  qWin.window = qWin
  qWin.globalThis = qWin
  vm.runInNewContext(qJs, qWin)
  return {
    WBQ: qWin.WBQuestions as {
      normalize: (d: unknown) => Array<Record<string, unknown>>
      count: (d: unknown) => number
    },
  }
}

test('questions.js classifies telemetry_proposal and structured payloads with legacy fallback [WI-70ad9db8]', async () => {
  const { WBQ } = await loadWBQuestions()
  const data = {
    questions: [
      {
        id: 'H-tel1',
        status: 'open',
        hitl_type: 'triage_decision',
        title: 'Telemetry proposal: permission:bash:loome (2 signal(s))',
        body: 'Fallback body text',
        choices: ['accept', 'decline'],
        origin: {
          kind: 'record',
          record_kind: 'telemetry_cluster',
          ref: 'telemetry-cluster:abc123',
          cluster_key: 'permission:bash:loome',
          target_repo: 'loome',
        },
        payload: {
          kind: 'telemetry_proposal',
          cluster_key: 'permission:bash:loome',
          target_repo: 'loome',
          signal_count: 2,
          total_events: 9,
          hosts: ['codex'],
          members: [{ id: 'wi-1', label: 'WI-1', ref: 'fp:1', title: 'perm deny', events: 5 }],
          choice_effects: {
            accept: { label: '接受并立项', effect: '创建 P3 修复项', reversible: true },
            decline: { label: '拒绝并归档', effect: '归档 2 条信号', reversible: false },
          },
        },
        created_at: '2026-12-25T01:00:00Z',
      },
      {
        id: 'H-tel-legacy',
        status: 'open',
        hitl_type: 'triage_decision',
        title: 'Telemetry proposal: nudge:edit:loome (1 signal(s))',
        body: 'Legacy plain text body',
        choices: ['accept', 'decline'],
        origin: {
          kind: 'record',
          record_kind: 'telemetry_cluster',
          ref: 'telemetry-cluster:def456',
          cluster_key: 'nudge:edit:loome',
          target_repo: 'loome',
        },
        created_at: '2026-12-25T02:00:00Z',
      },
      {
        id: 'H-h6-struct',
        status: 'open',
        hitl_type: 'permission_admin',
        gate: 'H6',
        title: 'Run WI-1 needs a person',
        body: '',
        choices: ['keep waiting'],
        origin: { kind: 'run', mode: 'question', run_id: 'run-struct' },
        payload: { kind: 'h6_run_question', subtype: 'prepare_failed', code: 'clone_failed', failure_count: 3 },
        created_at: '2026-12-25T03:00:00Z',
      },
      {
        id: 'H-unknown',
        status: 'open',
        hitl_type: 'triage_decision',
        title: 'Unknown custom question',
        body: 'Important fallback body',
        choices: ['ok'],
        origin: { kind: 'record', record_kind: 'custom_kind', ref: 'c-1' },
        created_at: '2026-12-25T04:00:00Z',
      },
    ],
  }
  const norm = WBQ.normalize(data) as Array<Record<string, unknown>>
  const byId = new Map(norm.map((q) => [String(q.id), q]))
  const tel = byId.get('H-tel1')!
  assert.equal((tel.op as Record<string, unknown>).table, 'telemetry_proposal')
  assert.equal((tel.op as Record<string, unknown>).key, 'telemetry_proposal')
  const telLegacy = byId.get('H-tel-legacy')!
  assert.equal((telLegacy.op as Record<string, unknown>).table, 'telemetry_proposal')
  const h6 = byId.get('H-h6-struct')!
  assert.equal((h6.op as Record<string, unknown>).key, 'H6:prepare')
  assert.equal((h6.op as Record<string, unknown>).code, 'clone_failed')
  const unk = byId.get('H-unknown')!
  assert.equal(unk.body, 'Important fallback body')
})

test('questions.js isolates PER_ITEM proposals, cleanup_plan, evolve_proposal notice, and brief fallbacks [WI-70ad9db8]', async () => {
  const { WBQ } = await loadWBQuestions()
  const qJs = await readFile(path.join('src', 'wb', 'questions.js'), 'utf8')
  const items = WBQ.normalize({
    questions: [
      {
        id: 'H-clean',
        status: 'open',
        hitl_type: 'permission_admin',
        gate: 'delete',
        hard_gate: true,
        title: '清理 2 个分支和 1 个工作树？清单编号 P-1',
        body: 'loome 3 项',
        choices: ['清理', '不清理'],
        origin: { kind: 'record', record_kind: 'branch_cleanup', ref: 'P-1' },
        payload: { kind: 'hard_gate', subtype: 'cleanup_plan', plan_id: 'P-1', branch_count: 2, worktree_count: 1 },
      },
      {
        id: 'H-evo',
        status: 'open',
        hitl_type: 'triage_decision',
        title: 'Evolve proposal EV-1',
        body: 'Evidence body fallback',
        choices: ['approve', 'reject'],
        origin: { kind: 'evolve', ref: 'EV-1', tier: 'tier2' },
        payload: { kind: 'evolve_proposal', proposal_id: 'EV-1', risk_tier: 'tier2' },
      },
      {
        id: 'H-fail-legacy',
        status: 'open',
        hitl_type: 'permission_admin',
        title: 'Legacy failure',
        body: 'Legacy failure detail body',
        choices: ['retry', 'abort'],
        origin: { kind: 'record', record_kind: 'failure_triage', ref: 'WI-9' },
      },
      {
        id: 'H-wi-merge',
        status: 'open',
        hitl_type: 'triage_decision',
        title: 'WI-55 test',
        body: '建议：接受 P1\n理由：来自正文的理由',
        choices: ['accept', 'defer'],
        origin: { kind: 'record', record_kind: 'work_item', ref: 'WI-55' },
        payload: { kind: 'work_item_triage', work_item_ref: 'WI-55', suggestion: '', priority: '', reason: '' },
      },
    ],
  })
  const byId = new Map(items.map(q => [q.id, q]))
  const clean = byId.get('H-clean')!
  assert.equal((clean.op as Record<string, unknown>).key, 'cleanup_plan', 'cleanup_plan must NOT route into GATE:hard')
  const evo = byId.get('H-evo')!
  assert.equal(evo.answerable, false, 'origin.kind=evolve must stay non-answerable through hitl answer')
  const failLegacy = byId.get('H-fail-legacy')!
  assert.equal((failLegacy.op as Record<string, unknown>).key, 'failure_escalation')
  const wiMerge = byId.get('H-wi-merge')!
  assert.equal((wiMerge.parsed as Record<string, unknown>).reason, '来自正文的理由', 'empty payload fields must not overwrite parsed body with null')
  for (const kind of ['telemetry_proposal', 'evolve_proposal', 'failure_escalation', 'cleanup_plan']) {
    assert.ok(qJs.includes(`'${kind}'`) && qJs.slice(qJs.indexOf('const PER_ITEM ='), qJs.indexOf(';', qJs.indexOf('const PER_ITEM ='))).includes(kind), `${kind} must be in PER_ITEM`)
  }
  const qCss = await readFile(path.join('src', 'wb', 'questions.css'), 'utf8')
  assert.ok(qCss.includes('.wbq-kind.k-cleanup_plan'), 'questions.css must style k-cleanup_plan')
  assert.ok(qJs.includes("cleanup_plan: {") && qJs.includes("'清理': { effect:") && qJs.includes("rev: 'irrev'"), 'cleanup_plan must mark 清理 as irreversible in EFFECTS')
  assert.ok(qJs.includes("cleanup_plan: '清理确认'"), 'cleanup_plan must have a KIND_BADGE label')
  assert.ok(qJs.slice(qJs.indexOf('const GROUP_ORDER ='), qJs.indexOf(';', qJs.indexOf('const GROUP_ORDER ='))).includes('cleanup_plan'), 'cleanup_plan must be in GROUP_ORDER')
})

test('D-e9f65958 WI-e7412f3f: nav.js renders 4 admission states with attribution tooltips and brandDot only off on paused', async () => {
  const navJs = await readFile(path.join('src', 'wb', 'nav.js'), 'utf8')
  const navCss = await readFile(path.join('src', 'wb', 'nav.css'), 'utf8')
  assert.match(navCss, /\.wbnav\s+\.wbn-pill\.busy\b/)
  assert.match(navCss, /\.wbnav\s+\.wbn-pill\.warn\b/)
  assert.match(navCss, /\.wbnav\s+\.wbn-pill\.ok\b/)
  assert.match(navCss, /\.wbnav\s+\.wbn-pill\.bad\b/)
  assert.equal(navJs.includes('innerHTML'), false, 'nav.js must stay XSS-safe without innerHTML')

  type MockEl = {
    tagName: string
    className: string
    title: string
    hidden: boolean
    style: Record<string, string>
    children: MockEl[]
    _text: string
    textContent: string
    classList: {
      add: (...cls: string[]) => void
      remove: (...cls: string[]) => void
      toggle: (cls: string, force?: boolean) => void
      contains: (cls: string) => boolean
    }
    setAttribute: (k: string, v: string) => void
    append: (...nodes: MockEl[]) => void
    replaceChildren: (...nodes: MockEl[]) => void
    getBoundingClientRect: () => { height: number }
  }

  const makeEl = (tag: string): MockEl => {
    const el: MockEl = {
      tagName: tag.toUpperCase(),
      className: '',
      title: '',
      hidden: false,
      style: {},
      children: [],
      _text: '',
      get textContent() {
        if (this.children.length) return this.children.map((c) => c.textContent).join('')
        return this._text
      },
      set textContent(v: string) {
        this.children = []
        this._text = v == null ? '' : String(v)
      },
      classList: {
        add(...cls: string[]) {
          const set = new Set(el.className.split(/\s+/).filter(Boolean))
          for (const c of cls) set.add(c)
          el.className = Array.from(set).join(' ')
        },
        remove(...cls: string[]) {
          const removeSet = new Set(cls)
          el.className = el.className.split(/\s+/).filter((c) => c && !removeSet.has(c)).join(' ')
        },
        toggle(cls: string, force?: boolean) {
          const has = el.classList.contains(cls)
          const next = force === undefined ? !has : Boolean(force)
          if (next) el.classList.add(cls)
          else el.classList.remove(cls)
        },
        contains(cls: string) {
          return el.className.split(/\s+/).includes(cls)
        }
      },
      setAttribute() {},
      append(...nodes: MockEl[]) {
        this.children.push(...nodes)
      },
      replaceChildren(...nodes: MockEl[]) {
        this.children = [...nodes]
      },
      getBoundingClientRect() {
        return { height: 40 }
      }
    }
    return el
  }

  const findByClass = (root: MockEl, cls: string): MockEl | null => {
    if (root.classList.contains(cls)) return root
    for (const child of root.children) {
      const hit = findByClass(child, cls)
      if (hit) return hit
    }
    return null
  }

  let navBar: MockEl | null = null
  let currentPayload: Record<string, unknown> = {}
  const mockWindow: Record<string, unknown> = { addEventListener() {} }
  const sandbox: Record<string, unknown> = {
    window: mockWindow,
    document: {
      activeElement: null,
      documentElement: { classList: { add() {}, toggle() {} }, style: { setProperty() {} } },
      body: { prepend(node: MockEl) { navBar = node } },
      createElement: makeEl,
      addEventListener() {}
    },
    location: { pathname: '/decide.html', search: '', href: '' },
    fetch: async () => ({ ok: true, json: async () => currentPayload }),
    setInterval: () => 1,
    setTimeout,
    Date,
    Set,
    Array,
    Object,
    Number,
    Boolean,
    String
  }
  sandbox.globalThis = sandbox

  vm.runInNewContext(navJs, sandbox, { filename: 'nav.js' })
  const bar = navBar as unknown as MockEl
  const wbData = mockWindow.WBData as { poll: () => Promise<unknown>; changed: (b?: boolean) => Promise<unknown> }
  const bdot = findByClass(bar, 'wbn-bdot')!
  const fleet = findByClass(bar, 'wbn-fleet')!

  // 1. ok
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: { enabled: true, admission: { admit: true, level: 'ok', reasons: [] } }
  }
  await wbData.changed(false)
  let pill = fleet.children[0]
  assert.equal(pill.classList.contains('ok'), true)
  assert.equal(pill.textContent, '准入 ✓')
  assert.equal(bdot.classList.contains('off'), false)

  // 2. busy via budget.busy=true
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: { enabled: true, admission: { admit: true, level: 'ok' }, budget: { busy: true } }
  }
  await wbData.changed(false)
  pill = fleet.children[0]
  assert.equal(pill.classList.contains('busy'), true)
  assert.equal(pill.textContent, '测试/维护占用')
  assert.equal(bdot.classList.contains('off'), false, 'brandDot must not turn off on busy')

  // 3. busy via active_maintenance + full background slots (backcompat before Phase 2B)
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: {
      enabled: true,
      admission: { admit: true, level: 'ok' },
      active_maintenance: { kind: 'self-apply' },
      slots: { background: { used: 2, limit: 2 } }
    }
  }
  await wbData.changed(false)
  pill = fleet.children[0]
  assert.equal(pill.classList.contains('busy'), true)
  assert.equal(pill.textContent, '测试/维护占用')
  assert.equal(bdot.classList.contains('off'), false)

  // 4. throttled with throttle_reasons + top_processes tooltip
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: {
      enabled: true,
      admission: {
        admit: true,
        level: 'throttled',
        throttle_reasons: ['热压力 Heavy'],
        readings: { top_processes: [{ name: 'run_tests.py', cpu_pct: 91.4 }, { name: 'git', cpu_pct: 12.1 }] }
      }
    }
  }
  await wbData.changed(false)
  pill = fleet.children[0]
  assert.equal(pill.classList.contains('warn'), true)
  assert.equal(pill.textContent, '降档限流')
  assert.equal(pill.title, '热压力 Heavy · top: run_tests.py (91%), git (12%)')
  assert.equal(bdot.classList.contains('off'), false, 'brandDot must not turn off on throttled')

  // 5. paused with safety reasons + top_processes tooltip + brandDot.off
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: {
      enabled: true,
      admission: {
        admit: false,
        level: 'paused',
        reasons: ['swap high'],
        top_processes: [{ name: 'java', cpu_pct: 120.0 }]
      }
    }
  }
  await wbData.changed(false)
  pill = fleet.children[0]
  assert.equal(pill.classList.contains('bad'), true)
  assert.equal(pill.textContent, '暂停')
  assert.equal(pill.title, 'swap high · top: java (120%)')
  assert.equal(bdot.classList.contains('off'), true, 'brandDot must turn off on paused')

  // 6. explicit state='busy' overrides derived state
  currentPayload = {
    questions: [], sessions: [], errors: {},
    loome: { enabled: true, admission: { admit: true, state: 'busy', level: 'ok' } }
  }
  await wbData.changed(false)
  pill = fleet.children[0]
  assert.equal(pill.classList.contains('busy'), true)
  assert.equal(pill.textContent, '测试/维护占用')
})
