import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'
import { formatWbStatusBar, isAllowedWbPath, proxyWbFetch, serveScriptPath } from './worker'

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
