import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'
import {
  clearWbFetchChunks,
  ensureServeRunning,
  formatWbStatusBar,
  getWbFetchChunk,
  isAllowedWbPath,
  proxyWbFetch,
  serveScriptPath,
  serveWorkDir,
  splitStringByJsonBytes
} from './worker'

test('serveScriptPath resolves LOOME_WB_SERVE_PY, LOOME_WORKSPACE, then HOME fallback', () => {
  const prevServe = process.env.LOOME_WB_SERVE_PY
  const prevWs = process.env.LOOME_WORKSPACE
  const prevHome = process.env.HOME
  try {
    process.env.LOOME_WB_SERVE_PY = '/custom/serve.py'
    process.env.LOOME_WORKSPACE = '/ws/root'
    process.env.HOME = '/home/alice'
    assert.equal(serveScriptPath(), '/custom/serve.py')

    delete process.env.LOOME_WB_SERVE_PY
    assert.equal(serveScriptPath(), '/ws/root/local/workbench-proto/serve.py')

    process.env.LOOME_WORKSPACE = '/ws/root/'
    assert.equal(serveScriptPath(), '/ws/root/local/workbench-proto/serve.py')

    delete process.env.LOOME_WORKSPACE
    assert.equal(serveScriptPath(), '/home/alice/code/loome-workspace/local/workbench-proto/serve.py')
  } finally {
    if (prevServe === undefined) delete process.env.LOOME_WB_SERVE_PY
    else process.env.LOOME_WB_SERVE_PY = prevServe
    if (prevWs === undefined) delete process.env.LOOME_WORKSPACE
    else process.env.LOOME_WORKSPACE = prevWs
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
  }
})

test('isAllowedWbPath allows only workbench data and api endpoints', () => {
  assert.equal(isAllowedWbPath('/data.json'), true)
  assert.equal(isAllowedWbPath('/data.json?t=123'), true)
  assert.equal(isAllowedWbPath('/api/token'), true)
  assert.equal(isAllowedWbPath('/api/config'), true)
  assert.equal(isAllowedWbPath('/api/answer'), true)
  assert.equal(isAllowedWbPath('/api/action'), true)
  assert.equal(isAllowedWbPath('/api/ask'), true)
  assert.equal(isAllowedWbPath('/api/chat?id=H-1234'), true)

  assert.equal(isAllowedWbPath('/etc/passwd'), false)
  assert.equal(isAllowedWbPath('http://evil.example/data.json'), false)
  assert.equal(isAllowedWbPath('data.json'), false)
  assert.equal(isAllowedWbPath('/api/unknown'), false)
})

test('proxyWbFetch refuses disallowed workbench paths with 403', async () => {
  const res = await proxyWbFetch({ url: '/api/evil', method: 'GET' })
  assert.equal(res.status, 403)
  assert.ok(res.body.includes('forbidden'))
})

test('formatWbStatusBar summarizes open questions and running sessions', () => {
  const bar = formatWbStatusBar({
    questions: [
      { id: 'H-1', status: 'open', choices: ['accept'] },
      { id: 'H-2', status: 'closed', choices: ['accept'] },
      { id: 'H-3', status: 'open', choices: [] }
    ],
    sessions: [
      { status: 'running' },
      { state: 'working' },
      { status: 'idle' }
    ]
  })
  assert.equal(bar.text, 'loome: 1 待决策 · 2 运行中')
  assert.equal(bar.tone, 'warning')

  const barWithTriage = formatWbStatusBar({
    questions: [
      { id: 'H-1', status: 'open', choices: ['accept'], origin: { record_kind: 'work_item', ref: 'wi-1' } }
    ],
    work_item_triage: [
      { id: 'wi-1', alias: 'WI-dup', status: 'intake' },
      { id: 'wi-2', alias: 'WI-open', status: 'intake' },
      { id: 'wi-auto', alias: 'WI-auto', status: 'intake', type: 'bug', agent_auto_handled: true,
        rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true } },
      { id: 'wi-auto-fallback', alias: 'WI-autofb', status: 'intake', type: 'bug',
        rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true } },
      { id: 'wi-auto-blk', alias: 'WI-autoblk', status: 'intake', type: 'bug',
        rule_match: { rule: 'trusted-requesters-any', priority: 'P2', auto_start: true },
        repro_attempt: { outcome: 'blocked' } }
    ],
    sessions: []
  })
  assert.equal(barWithTriage.text, 'loome: 3 待决策')
  assert.equal(barWithTriage.tone, 'warning')

  const idleBar = formatWbStatusBar({ questions: [], sessions: [] })
  assert.equal(idleBar.text, 'loome: idle')
  assert.equal(idleBar.tone, 'neutral')

  const laneBar = formatWbStatusBar({
    questions: [
      { id: 'H-owner', status: 'open', lane: 'owner', choices: ['accept'] },
      { id: 'H-ops', status: 'open', lane: 'ops', choices: ['accept', 'rework'] },
      { id: 'H-ops-err', status: 'open', choices: ['accept'], review: { status: 'ops_error' } },
      { id: 'H-malformed', status: 'open', choices: ['accept'], origin: { failure_code: 'review_malformed', record_kind: 'work_item', ref: 'wi-covered' } },
      { id: 'H-managed', status: 'open', lane: 'owner', choices: ['accept'], context: { triage: { queue: 'internal' } } },
      { id: 'H-explicit-owner', status: 'open', lane: 'owner', choices: ['accept'], context: { triage: { queue: 'ops' } } },
      { id: 'H-info', status: 'open', lane: 'info', choices: ['noted'] }
    ],
    work_item_triage: [
      { id: 'wi-covered', status: 'intake' },
      { id: 'wi-ops-lane', status: 'intake', lane: 'ops' }
    ],
    sessions: []
  })
  assert.equal(laneBar.text, 'loome: 2 待决策')
  assert.equal(laneBar.tone, 'warning')
})

test('worker mounts cleanly and handles wb.fetch forbidden path via host', async () => {
  const host = mockHost()
  const worker = await mountWorker(main, { host })
  const res = await worker.request('wb.fetch', { url: '/not-allowed', method: 'GET' })
  assert.equal(res.status, 403)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

async function withMockWbServer(
  handler: (req: http.IncomingMessage, res: http.ServerResponse) => void,
  fn: () => Promise<void>
): Promise<void> {
  const server = http.createServer((req, res) => {
    if (req.url === '/api/token') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ token: 'test-token' }))
      return
    }
    handler(req, res)
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()))
  const addr = server.address() as { port: number }
  const prevUrl = process.env.LOOME_WB_URL
  process.env.LOOME_WB_URL = `http://127.0.0.1:${addr.port}`
  try {
    await fn()
  } finally {
    clearWbFetchChunks()
    if (prevUrl === undefined) delete process.env.LOOME_WB_URL
    else process.env.LOOME_WB_URL = prevUrl
    await new Promise<void>((resolve) => server.close(() => resolve()))
  }
}

test('WI-86cbb216: small wb.fetch response stays single-chunk without chunkId', async () => {
  const payload = JSON.stringify({ ok: true, items: ['alpha', 'beta'] })
  await withMockWbServer(
    (_req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(payload)
    },
    async () => {
      const res = await proxyWbFetch({ url: '/data.json', method: 'GET' })
      assert.equal(res.status, 200)
      assert.equal(res.body, payload)
      assert.equal(res.chunkId, undefined)
      assert.equal(res.chunkCount, undefined)
    }
  )
})

test('WI-86cbb216: splitStringByJsonBytes handles edge cases, escapes, and surrogate boundaries', () => {
  for (const bad of [0, 15, -1, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.throws(() => splitStringByJsonBytes('abc', bad), RangeError)
  }
  assert.deepEqual(splitStringByJsonBytes('', 16), [''])

  const cases: Array<[string, number, boolean]> = [
    ['a"中文😀'.repeat(100), 64, true],
    ['\x00\x01\n\t"\\abc', 16, true],
    ['aaaaaaaaaaaa😀bbbb', 16, true], // 2 + 12 = 14; adding 4-byte 😀 (18 > 16) must push 😀 to next chunk
    ['\uD800\uDC00\uD800x\uDC00y', 16, false] // valid pair + intentionally unpaired surrogates
  ]
  for (const [input, maxBytes, checkSurrogatePairs] of cases) {
    const chunks = splitStringByJsonBytes(input, maxBytes)
    assert.ok(chunks.length >= 1)
    for (const chunk of chunks) {
      assert.ok(
        Buffer.byteLength(JSON.stringify(chunk), 'utf8') <= maxBytes,
        `chunk exceeds maxJsonBytes=${maxBytes}`
      )
      if (checkSurrogatePairs) {
        const first = chunk.charCodeAt(0)
        const last = chunk.charCodeAt(chunk.length - 1)
        assert.ok(!(first >= 0xdc00 && first <= 0xdfff), 'chunk starts with orphan low surrogate')
        assert.ok(!(last >= 0xd800 && last <= 0xdbff), 'chunk ends with orphan high surrogate')
      }
    }
    assert.equal(chunks.join(''), input)
  }
})

test('WI-86cbb216: large >1.3 MiB wb.fetch response chunks under 1 MiB IPC cap, reassembles identically, and cleans up', async () => {
  const rows = Array.from({ length: 12000 }, (_, i) => ({
    id: `WI-${i}`,
    title: `中文标题 "${i}" 😀`,
    notes: '测试长文本内容与转义引号 "quote" 和表情 😀🎉'
  }))
  const largePayload = JSON.stringify({ rows })
  assert.ok(Buffer.byteLength(largePayload, 'utf8') > 1.3 * 1024 * 1024, 'fixture must exceed 1.3 MiB')

  await withMockWbServer(
    (_req, res) => {
      res.writeHead(200, { 'content-type': 'application/json; charset=utf-8' })
      res.end(largePayload)
    },
    async () => {
      const host = mockHost()
      const worker = await mountWorker(main, { host })
      try {
        const res = await worker.request('wb.fetch', { url: '/data.json?t=1', method: 'GET' })
        assert.equal(res.status, 200)
        assert.ok(typeof res.chunkId === 'string' && res.chunkId.length > 0, 'expected chunkId')
        assert.ok(typeof res.chunkCount === 'number' && res.chunkCount >= 3, 'expected >= 3 chunks')
        assert.ok(
          Buffer.byteLength(JSON.stringify(res), 'utf8') < 1024 * 1024,
          'initial wb.fetch response must be strictly < 1 MiB'
        )

        const parts = [res.body]
        for (let idx = 1; idx < res.chunkCount!; idx++) {
          const part = await worker.request('wb.fetch.chunk', { chunkId: res.chunkId!, index: idx })
          assert.ok(
            Buffer.byteLength(JSON.stringify(part), 'utf8') < 1024 * 1024,
            `chunk ${idx} must be strictly < 1 MiB`
          )
          parts.push(part.chunk)
        }
        assert.equal(parts.join(''), largePayload)

        // Store must clean up after final chunk is consumed
        assert.throws(() => getWbFetchChunk({ chunkId: res.chunkId!, index: 1 }), /not found|expired/)
        // Invalid chunkId and invalid index fail cleanly
        assert.throws(() => getWbFetchChunk({ chunkId: 'nonexistent', index: 1 }), /not found|expired/)
        assert.throws(() => getWbFetchChunk({ chunkId: '', index: 1 }), /non-empty chunkId/)
        assert.throws(() => getWbFetchChunk({ chunkId: 'abc', index: 1.5 }), /integer index/)
      } finally {
        await worker.deactivate()
      }
    }
  )
})

test('WI-86cbb216: duplicate chunk request, TTL expiry, FIFO eviction, MAX_CHUNK_COUNT, and deactivate cleanup', async () => {
  const largePayload = JSON.stringify({ data: '中文😀"x"'.repeat(100_000) })
  let currentPayload = largePayload
  let delayMs = 0
  await withMockWbServer(
    (_req, res) => {
      const send = () => {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(currentPayload)
      }
      if (delayMs > 0) setTimeout(send, delayMs)
      else send()
    },
    async () => {
      // 1. Out-of-range and duplicate chunk errors
      const res = await proxyWbFetch({ url: '/data.json', method: 'GET' }, { now: 1_000 })
      assert.ok(res.chunkId && res.chunkCount && res.chunkCount >= 2)
      assert.throws(() => getWbFetchChunk({ chunkId: res.chunkId!, index: 0 }, 1_000), /out of range/)
      assert.throws(() => getWbFetchChunk({ chunkId: res.chunkId!, index: res.chunkCount! }, 1_000), /out of range/)
      const first = getWbFetchChunk({ chunkId: res.chunkId!, index: 1 }, 1_000)
      assert.ok(typeof first.chunk === 'string')
      if (res.chunkCount! > 2) {
        assert.throws(() => getWbFetchChunk({ chunkId: res.chunkId!, index: 1 }, 1_000), /already consumed/)
      } else {
        assert.throws(() => getWbFetchChunk({ chunkId: res.chunkId!, index: 1 }, 1_000), /not found|expired/)
      }

      // 2. TTL exact boundary: succeeds at expiresAt - 1 ms, fails at expiresAt ms
      const ttlRes = await proxyWbFetch({ url: '/data.json', method: 'GET' }, { now: 10_000 })
      assert.ok(ttlRes.chunkId)
      const okBeforeExpiry = getWbFetchChunk({ chunkId: ttlRes.chunkId!, index: 1 }, 10_000 + 59_999)
      assert.ok(typeof okBeforeExpiry.chunk === 'string')
      const ttlRes2 = await proxyWbFetch({ url: '/data.json', method: 'GET' }, { now: 10_000 })
      assert.ok(ttlRes2.chunkId)
      assert.throws(() => getWbFetchChunk({ chunkId: ttlRes2.chunkId!, index: 1 }, 10_000 + 60_000), /not found|expired/)

      // 3. Delayed upstream response anchors TTL to completion time (storedAt), not entry time
      const origNow = Date.now
      let fakeNow = 200_000
      Date.now = () => fakeNow
      delayMs = 25
      try {
        const fetchP = proxyWbFetch({ url: '/data.json', method: 'GET' })
        // Advance clock while upstream response is in flight
        fakeNow = 250_000
        const delayedRes = await fetchP
        assert.ok(delayedRes.chunkId)
        // At 200_000 + 70_000 = 270_000 (70s after entry, 20s after completion), chunk must still be alive
        const delayedChunk = getWbFetchChunk({ chunkId: delayedRes.chunkId!, index: 1 }, 270_000)
        assert.ok(typeof delayedChunk.chunk === 'string')
      } finally {
        Date.now = origNow
        delayMs = 0
      }

      // 4. Body with raw UTF-8 <= 512 KiB whose JSON-escaped payload > 512 KiB still triggers chunking
      currentPayload = '"'.repeat(300 * 1024) // 300 KiB raw, 600 KiB JSON-escaped
      const escapedRes = await proxyWbFetch({ url: '/data.json', method: 'GET' }, { now: 300_000 })
      assert.ok(escapedRes.chunkId && escapedRes.chunkCount && escapedRes.chunkCount >= 2)
      currentPayload = largePayload

      // 5. MAX_PENDING_CHUNKS = 32 FIFO eviction (33rd large response evicts 1st)
      clearWbFetchChunks()
      const ids: string[] = []
      for (let i = 0; i < 33; i++) {
        const r = await proxyWbFetch({ url: '/data.json', method: 'GET' }, { now: 400_000 + i })
        assert.ok(r.chunkId)
        ids.push(r.chunkId!)
      }
      assert.throws(() => getWbFetchChunk({ chunkId: ids[0], index: 1 }, 400_100), /not found|expired/)
      assert.ok(typeof getWbFetchChunk({ chunkId: ids[32], index: 1 }, 400_100).chunk === 'string')

      // 6. deactivate() clears stored chunks (always cleaned up via try/finally)
      const host = mockHost()
      const worker = await mountWorker(main, { host })
      let wResId = ''
      try {
        const wRes = await worker.request('wb.fetch', { url: '/data.json', method: 'GET' })
        assert.ok(wRes.chunkId)
        wResId = wRes.chunkId!
      } finally {
        await worker.deactivate()
      }
      assert.throws(() => getWbFetchChunk({ chunkId: wResId, index: 1 }), /not found|expired/)

      // 7. maxChunkCount cap returns 502 quickly with a tiny payload
      currentPayload = 'x'.repeat(20 * 1024)
      const capRes = await proxyWbFetch(
        { url: '/data.json', method: 'GET' },
        { maxJsonBytes: 1024, maxChunkCount: 3 }
      )
      assert.equal(capRes.status, 502)
      assert.ok(capRes.body.includes('maximum chunk count'))
    }
  )
})

test('WI-b0b0798b: serveWorkDir prefers existing LOOME_WORKSPACE, then script dir, then HOME', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'loome-wb-workdir-'))
  const wsDir = path.join(tmp, 'ws')
  const scriptDir = path.join(tmp, 'scripts')
  const homeDir = path.join(tmp, 'home')
  fs.mkdirSync(wsDir)
  fs.mkdirSync(scriptDir)
  fs.mkdirSync(homeDir)
  const scriptPath = path.join(scriptDir, 'serve.py')
  fs.writeFileSync(scriptPath, '')

  const prevWs = process.env.LOOME_WORKSPACE
  const prevHome = process.env.HOME
  const prevUserProfile = process.env.USERPROFILE
  try {
    process.env.LOOME_WORKSPACE = wsDir
    process.env.HOME = homeDir
    assert.equal(serveWorkDir(scriptPath), wsDir)

    process.env.LOOME_WORKSPACE = path.join(tmp, 'missing-ws')
    assert.equal(serveWorkDir(scriptPath), scriptDir)

    delete process.env.LOOME_WORKSPACE
    assert.equal(serveWorkDir(path.join(tmp, 'missing-dir', 'serve.py')), homeDir)

    // Relative and bare script paths must not resolve to '.' or a relative dir.
    assert.equal(serveWorkDir('serve.py'), homeDir)
    assert.equal(serveWorkDir('scripts/serve.py'), homeDir)
    assert.equal(serveWorkDir('   '), homeDir)

    // Regular file candidate is skipped; whitespace-only HOME falls through to USERPROFILE.
    process.env.LOOME_WORKSPACE = scriptPath
    process.env.HOME = '   '
    process.env.USERPROFILE = homeDir
    assert.equal(serveWorkDir('serve.py'), homeDir)

    delete process.env.LOOME_WORKSPACE
    delete process.env.HOME
    delete process.env.USERPROFILE
    assert.equal(serveWorkDir(path.join(tmp, 'missing-dir', 'serve.py')), undefined)
  } finally {
    if (prevWs === undefined) delete process.env.LOOME_WORKSPACE
    else process.env.LOOME_WORKSPACE = prevWs
    if (prevHome === undefined) delete process.env.HOME
    else process.env.HOME = prevHome
    if (prevUserProfile === undefined) delete process.env.USERPROFILE
    else process.env.USERPROFILE = prevUserProfile
    fs.rmSync(tmp, { recursive: true, force: true })
  }
})

test('WI-b0b0798b: ensureServeRunning spawns serve.py with an existing directory as cwd', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'loome-wb-spawn-'))
  const scriptDir = path.join(tmp, 'script-dir')
  const parentCwd = path.join(tmp, 'parent-cwd')
  fs.mkdirSync(scriptDir)
  fs.mkdirSync(parentCwd)
  const scriptPath = path.join(scriptDir, 'serve.py')
  const infoPath = path.join(tmp, 'info.json')

  // Pick a free ephemeral port first.
  const probe = http.createServer()
  await new Promise<void>((resolve) => probe.listen(0, '127.0.0.1', () => resolve()))
  const port = (probe.address() as { port: number }).port
  await new Promise<void>((resolve) => probe.close(() => resolve()))

  fs.writeFileSync(
    scriptPath,
    [
      'import json, os, threading',
      'from http.server import BaseHTTPRequestHandler, HTTPServer',
      'threading.Timer(15.0, lambda: os._exit(0)).start()',
      `with open(${JSON.stringify(infoPath)}, 'w') as f:`,
      '    json.dump({"cwd": os.getcwd(), "pid": os.getpid()}, f)',
      'class H(BaseHTTPRequestHandler):',
      '    def do_GET(self):',
      '        self.send_response(200)',
      '        self.send_header("content-type", "application/json")',
      '        self.end_headers()',
      '        self.wfile.write(b\'{"token":"ok"}\')',
      '    def log_message(self, *args): pass',
      `HTTPServer(("127.0.0.1", ${port}), H).serve_forever()`
    ].join('\n')
  )

  const prevCwd = process.cwd()
  const prevUrl = process.env.LOOME_WB_URL
  const prevServe = process.env.LOOME_WB_SERVE_PY
  const prevWs = process.env.LOOME_WORKSPACE
  let childPid: number | undefined
  try {
    process.chdir(parentCwd)
    process.env.LOOME_WB_URL = `http://127.0.0.1:${port}`
    process.env.LOOME_WB_SERVE_PY = scriptPath
    delete process.env.LOOME_WORKSPACE

    const ok = await ensureServeRunning()
    assert.equal(ok, true)
    const info = JSON.parse(fs.readFileSync(infoPath, 'utf8')) as { cwd: string; pid: number }
    childPid = info.pid
    assert.equal(fs.realpathSync(info.cwd), fs.realpathSync(scriptDir))
    assert.notEqual(fs.realpathSync(info.cwd), fs.realpathSync(parentCwd))
  } finally {
    if (!childPid && fs.existsSync(infoPath)) {
      try {
        const info = JSON.parse(fs.readFileSync(infoPath, 'utf8')) as { pid?: number }
        if (typeof info.pid === 'number') childPid = info.pid
      } catch {
        // Ignore malformed info file.
      }
    }
    if (childPid) {
      try {
        process.kill(childPid, 'SIGTERM')
      } catch {
        // Ignore if already exited.
      }
    }
    process.chdir(prevCwd)
    if (prevUrl === undefined) delete process.env.LOOME_WB_URL
    else process.env.LOOME_WB_URL = prevUrl
    if (prevServe === undefined) delete process.env.LOOME_WB_SERVE_PY
    else process.env.LOOME_WB_SERVE_PY = prevServe
    if (prevWs === undefined) delete process.env.LOOME_WORKSPACE
    else process.env.LOOME_WORKSPACE = prevWs
    fs.rmSync(tmp, { recursive: true, force: true })
  }
})
