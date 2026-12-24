import http from 'node:http'
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'
import {
  clearWbFetchChunks,
  formatWbStatusBar,
  getWbFetchChunk,
  isAllowedWbPath,
  proxyWbFetch,
  serveScriptPath,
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
      { id: 'wi-2', alias: 'WI-open', status: 'intake' }
    ],
    sessions: []
  })
  assert.equal(barWithTriage.text, 'loome: 2 待决策')
  assert.equal(barWithTriage.tone, 'warning')

  const idleBar = formatWbStatusBar({ questions: [], sessions: [] })
  assert.equal(idleBar.text, 'loome: idle')
  assert.equal(idleBar.tone, 'neutral')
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
  await withMockWbServer(
    (_req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(currentPayload)
    },
    async () => {
      // 1. Out-of-range and duplicate chunk errors
      const res = await proxyWbFetch({ url: '/data.json', method: 'GET' }, 1_000)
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

      // 2. TTL expiration (CHUNK_TTL_MS = 60_000)
      const ttlRes = await proxyWbFetch({ url: '/data.json', method: 'GET' }, 10_000)
      assert.ok(ttlRes.chunkId)
      assert.throws(() => getWbFetchChunk({ chunkId: ttlRes.chunkId!, index: 1 }, 70_000), /not found|expired/)

      // 3. MAX_PENDING_CHUNKS = 32 FIFO eviction (33rd large response evicts 1st)
      clearWbFetchChunks()
      const ids: string[] = []
      for (let i = 0; i < 33; i++) {
        const r = await proxyWbFetch({ url: '/data.json', method: 'GET' }, 100_000 + i)
        assert.ok(r.chunkId)
        ids.push(r.chunkId!)
      }
      assert.throws(() => getWbFetchChunk({ chunkId: ids[0], index: 1 }, 100_100), /not found|expired/)
      assert.ok(typeof getWbFetchChunk({ chunkId: ids[32], index: 1 }, 100_100).chunk === 'string')

      // 4. deactivate() clears stored chunks
      const host = mockHost()
      const worker = await mountWorker(main, { host })
      const wRes = await worker.request('wb.fetch', { url: '/data.json', method: 'GET' })
      assert.ok(wRes.chunkId)
      await worker.deactivate()
      assert.throws(() => getWbFetchChunk({ chunkId: wRes.chunkId!, index: 1 }), /not found|expired/)

      // 5. MAX_CHUNK_COUNT = 1024 cap returns 502 (90M * \x00 => 540 MB JSON-escaped => >1024 chunks)
      currentPayload = '\x00'.repeat(90_000_000)
      const capRes = await proxyWbFetch({ url: '/data.json', method: 'GET' })
      assert.equal(capRes.status, 502)
      assert.ok(capRes.body.includes('maximum chunk count'))
    }
  )
})
