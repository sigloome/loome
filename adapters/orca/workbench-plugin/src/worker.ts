import { execFile, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { statSync } from 'node:fs'
import { dirname, isAbsolute, resolve } from 'node:path'
import { promisify } from 'node:util'
import type { OrcaWorkerApi } from 'orca/worker'
import type {
  WbFetchChunkRequest,
  WbFetchChunkResponse,
  WbFetchRequest,
  WbFetchResponse
} from './protocol'

const execFileAsync = promisify(execFile)
const POLL_INTERVAL_MS = 15_000
// Keep each IPC payload safely under Orca's 1 MiB per-response limit.
const IPC_SAFE_LIMIT = 512 * 1024
const MAX_CHUNK_COUNT = 1024
const CHUNK_TTL_MS = 60_000
const MAX_PENDING_CHUNKS = 32

interface PendingChunkEntry {
  expiresAt: number
  total: number
  chunks: Map<number, string>
}

const pendingChunks = new Map<string, PendingChunkEntry>()

function pruneExpiredChunks(now: number): void {
  for (const [id, entry] of pendingChunks) {
    if (entry.expiresAt <= now) {
      pendingChunks.delete(id)
    }
  }
}

function isHighSurrogate(code: number): boolean {
  return code >= 0xd800 && code <= 0xdbff
}

function isLowSurrogate(code: number): boolean {
  return code >= 0xdc00 && code <= 0xdfff
}

function jsonCharBytes(code: number, next: number): { bytes: number; units: number } {
  if (
    code === 0x22 ||
    code === 0x5c ||
    code === 0x08 ||
    code === 0x09 ||
    code === 0x0a ||
    code === 0x0c ||
    code === 0x0d
  ) {
    return { bytes: 2, units: 1 }
  }
  if (code < 0x20) return { bytes: 6, units: 1 }
  // Keep valid UTF-16 surrogate pairs together so a chunk boundary never splits them.
  if (isHighSurrogate(code) && isLowSurrogate(next)) {
    return { bytes: 4, units: 2 }
  }
  if (code >= 0xd800 && code <= 0xdfff) return { bytes: 6, units: 1 }
  if (code < 0x80) return { bytes: 1, units: 1 }
  if (code < 0x800) return { bytes: 2, units: 1 }
  return { bytes: 3, units: 1 }
}

export function splitStringByJsonBytes(
  text: string,
  maxJsonBytes: number = IPC_SAFE_LIMIT
): string[] {
  if (!Number.isFinite(maxJsonBytes) || maxJsonBytes < 16) {
    throw new RangeError(`maxJsonBytes must be a finite number >= 16, got ${maxJsonBytes}`)
  }
  if (text.length === 0) return ['']

  const chunks: string[] = []
  let start = 0
  let bytes = 2 // Surrounding JSON quotes.
  let i = 0
  while (i < text.length) {
    const next = i + 1 < text.length ? text.charCodeAt(i + 1) : -1
    const { bytes: charBytes, units } = jsonCharBytes(text.charCodeAt(i), next)
    if (bytes + charBytes > maxJsonBytes) {
      chunks.push(text.slice(start, i))
      start = i
      bytes = 2
    }
    bytes += charBytes
    i += units
  }
  chunks.push(text.slice(start))
  return chunks
}

export function getWbFetchChunk(
  req: WbFetchChunkRequest,
  now: number = Date.now()
): WbFetchChunkResponse {
  pruneExpiredChunks(now)
  if (!req || typeof req.chunkId !== 'string' || !req.chunkId) {
    throw new Error('wb.fetch.chunk requires a non-empty chunkId')
  }
  if (!Number.isInteger(req.index)) {
    throw new Error('wb.fetch.chunk requires an integer index')
  }
  const entry = pendingChunks.get(req.chunkId)
  if (!entry) {
    throw new Error(`wb.fetch chunk not found or expired: ${req.chunkId}`)
  }
  if (req.index < 1 || req.index >= entry.total) {
    throw new Error(`wb.fetch chunk index out of range: ${req.index} (total=${entry.total})`)
  }
  const chunk = entry.chunks.get(req.index)
  if (chunk === undefined) {
    throw new Error(`wb.fetch chunk already consumed or missing: ${req.chunkId}[${req.index}]`)
  }
  entry.chunks.delete(req.index)
  if (entry.chunks.size === 0) {
    pendingChunks.delete(req.chunkId)
  }
  return { chunk }
}

export function clearWbFetchChunks(): void {
  pendingChunks.clear()
}

let pollTimer: ReturnType<typeof setInterval> | undefined
let pollingInFlight = false
let ensureServeInFlight: Promise<boolean> | null = null

export function wbBaseUrl(): string {
  return process.env.LOOME_WB_URL || 'http://127.0.0.1:4176'
}

export function serveScriptPath(): string {
  const explicit = process.env.LOOME_WB_SERVE_PY?.trim()
  if (explicit) return explicit
  const workspace = process.env.LOOME_WORKSPACE?.trim()
  if (workspace) {
    return `${workspace.replace(/\/+$/, '')}/local/workbench-proto/serve.py`
  }
  const home = (process.env.HOME || process.env.USERPROFILE || '').replace(/\/+$/, '')
  return home
    ? `${home}/code/loome-workspace/local/workbench-proto/serve.py`
    : 'code/loome-workspace/local/workbench-proto/serve.py'
}

export function isAllowedWbPath(url: string): boolean {
  if (typeof url !== 'string' || !url.startsWith('/')) return false
  const clean = url.split('?')[0]
  return (
    clean === '/data.json' ||
    clean === '/api/token' ||
    clean === '/api/config' ||
    clean === '/api/answer' ||
    clean === '/api/action' ||
    clean === '/api/ask' ||
    clean === '/api/chat'
  )
}

async function probeServe(baseUrl: string): Promise<boolean> {
  try {
    const res = await fetch(`${baseUrl}/api/token`, { method: 'GET' })
    return res.ok
  } catch {
    return false
  }
}

function isExistingDir(dir: string | undefined): dir is string {
  if (!dir || !isAbsolute(dir)) return false
  try {
    return statSync(dir).isDirectory()
  } catch {
    return false
  }
}

export function serveWorkDir(scriptPath?: string): string | undefined {
  const trimmedScript = scriptPath?.trim()
  const candidates = [
    process.env.LOOME_WORKSPACE?.trim(),
    trimmedScript && isAbsolute(trimmedScript) ? dirname(trimmedScript) : undefined,
    process.env.HOME?.trim(),
    process.env.USERPROFILE?.trim()
  ]
  for (const dir of candidates) {
    if (isExistingDir(dir)) return dir
  }
  return undefined
}

export async function ensureServeRunning(): Promise<boolean> {
  const baseUrl = wbBaseUrl()
  if (await probeServe(baseUrl)) return true
  if (ensureServeInFlight) return ensureServeInFlight

  ensureServeInFlight = (async () => {
    try {
      let script = serveScriptPath()
      if (!isAbsolute(script)) {
        try {
          script = resolve(script)
        } catch {
          // Keep script as-is if the parent cwd is already unavailable.
        }
      }
      const cwd = serveWorkDir(script)
      const child = spawn('python3', ['-B', script], {
        ...(cwd ? { cwd } : {}),
        detached: true,
        stdio: 'ignore'
      })
      child.unref()
      const deadline = Date.now() + 5_000
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 200))
        if (await probeServe(baseUrl)) return true
      }
      return false
    } catch {
      return false
    } finally {
      ensureServeInFlight = null
    }
  })()

  return ensureServeInFlight
}

export interface ProxyWbFetchOptions {
  now?: number
  maxChunkCount?: number
  maxJsonBytes?: number
}

export async function proxyWbFetch(
  req: WbFetchRequest,
  opts?: ProxyWbFetchOptions
): Promise<WbFetchResponse> {
  if (!isAllowedWbPath(req.url)) {
    return {
      status: 403,
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ error: 'forbidden workbench path' })
    }
  }

  const ready = await ensureServeRunning()
  if (!ready) {
    return {
      status: 503,
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ error: 'workbench server unavailable' })
    }
  }

  const baseUrl = wbBaseUrl()
  const host = baseUrl.replace(/^https?:\/\//, '')
  const method = (req.method || 'GET').toUpperCase()
  const headers: Record<string, string> = {}
  for (const [k, v] of Object.entries(req.headers || {})) {
    if (typeof v === 'string') headers[k] = v
  }
  headers['Host'] = host
  headers['Origin'] = baseUrl
  headers['Sec-Fetch-Site'] = 'same-origin'

  const init: {
    method: string
    headers: Record<string, string>
    body?: string
  } = { method, headers }
  if (method !== 'GET' && method !== 'HEAD' && typeof req.body === 'string') {
    init.body = req.body
  }

  const res = await fetch(`${baseUrl}${req.url}`, init)
  const outHeaders: Record<string, string> = {}
  res.headers.forEach((v, k) => {
    outHeaders[k] = v
  })
  const body = await res.text()
  const safeLimit = opts?.maxJsonBytes ?? IPC_SAFE_LIMIT
  const directResponse: WbFetchResponse = { status: res.status, headers: outHeaders, body }
  if (
    Buffer.byteLength(body, 'utf8') <= safeLimit &&
    Buffer.byteLength(JSON.stringify(directResponse), 'utf8') <= safeLimit
  ) {
    return directResponse
  }

  const envelopeOverhead = Buffer.byteLength(
    JSON.stringify({
      status: res.status,
      headers: outHeaders,
      body: '',
      chunkId: 'x'.repeat(36),
      chunkCount: 9999
    }),
    'utf8'
  )
  const chunkBudget = opts?.maxJsonBytes ?? Math.max(64 * 1024, IPC_SAFE_LIMIT - envelopeOverhead)
  const chunks = splitStringByJsonBytes(body, chunkBudget)
  if (chunks.length <= 1) {
    return directResponse
  }
  const maxChunks = opts?.maxChunkCount ?? MAX_CHUNK_COUNT
  if (chunks.length > maxChunks) {
    return {
      status: 502,
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ error: 'workbench response exceeds maximum chunk count' })
    }
  }

  const storedAt = opts?.now ?? Date.now()
  pruneExpiredChunks(storedAt)
  while (pendingChunks.size >= MAX_PENDING_CHUNKS) {
    const oldestKey = pendingChunks.keys().next().value
    if (oldestKey === undefined) break
    pendingChunks.delete(oldestKey)
  }

  const chunkId = randomUUID()
  const tailChunks = new Map<number, string>()
  for (let i = 1; i < chunks.length; i++) {
    tailChunks.set(i, chunks[i])
  }
  pendingChunks.set(chunkId, {
    expiresAt: storedAt + CHUNK_TTL_MS,
    total: chunks.length,
    chunks: tailChunks
  })

  return {
    status: res.status,
    headers: outHeaders,
    body: chunks[0],
    chunkId,
    chunkCount: chunks.length
  }
}

export function formatWbStatusBar(data: unknown): {
  text: string
  tone: 'neutral' | 'accent' | 'warning'
  tooltip: string
} {
  const rec = data && typeof data === 'object' ? (data as Record<string, unknown>) : {}
  const questions = Array.isArray(rec.questions) ? rec.questions : []
  const sessions = Array.isArray(rec.sessions) ? rec.sessions : []
  const coveredWorkItemRefs = new Set<string>()
  const openQuestions = questions.filter((q) => {
    const qr = q && typeof q === 'object' ? (q as Record<string, unknown>) : null
    if (!qr || qr.status !== 'open' || !Array.isArray(qr.choices) || qr.choices.length === 0) {
      return false
    }
    const origin = qr.origin && typeof qr.origin === 'object' ? (qr.origin as Record<string, unknown>) : null
    if (origin && origin.record_kind === 'work_item' && typeof origin.ref === 'string' && origin.ref) {
      coveredWorkItemRefs.add(origin.ref)
    }
    const ctx = qr.context && typeof qr.context === 'object' ? (qr.context as Record<string, unknown>) : null
    const tri = ctx && ctx.triage && typeof ctx.triage === 'object' ? (ctx.triage as Record<string, unknown>) : null
    const triQ = typeof tri?.queue === 'string' ? tri.queue : ''
    if (triQ === 'internal' || triQ === 'restricted') {
      return false
    }
    if (qr.lane === 'owner' || qr.lane === 'ops' || qr.lane === 'info') {
      return qr.lane === 'owner'
    }
    if (triQ === 'ops') {
      return false
    }
    const rev = qr.review && typeof qr.review === 'object' ? (qr.review as Record<string, unknown>) : null
    const ctxRev = ctx && ctx.review && typeof ctx.review === 'object' ? (ctx.review as Record<string, unknown>) : null
    const run = ctx && ctx.run && typeof ctx.run === 'object' ? (ctx.run as Record<string, unknown>) : null
    const runRev = run && run.review && typeof run.review === 'object' ? (run.review as Record<string, unknown>) : null
    if (rev?.status === 'ops_error' || ctxRev?.status === 'ops_error' || runRev?.status === 'ops_error') {
      return false
    }
    const fc = typeof origin?.failure_code === 'string' ? origin.failure_code.trim().toLowerCase() : ''
    if (
      fc === 'malformed' || fc === 'empty' || fc === 'quota' || fc === 'timeout' || fc === 'unavailable' ||
      fc === 'review_malformed' || fc === 'review_empty' || fc === 'review_quota' || fc === 'review_timeout' || fc === 'review_unavailable'
    ) {
      return false
    }
    return true
  }).length
  const isAutoHandledWorkItem = (ir: Record<string, unknown>): boolean => {
    if (ir.agent_auto_handled === true) return true
    if (ir.agent_auto_handled === false) return false
    if (ir.gated === true) return false
    if (ir.status !== 'intake' || (ir.bucket && ir.bucket !== 'work')) return false
    const rm = ir.rule_match && typeof ir.rule_match === 'object' ? (ir.rule_match as Record<string, unknown>) : null
    if (!rm || !(rm.auto_start === true || Boolean(rm.by))) return false
    const prep = ir.prep && typeof ir.prep === 'object' ? (ir.prep as Record<string, unknown>) : null
    const freshDigest = ir.prep_state === 'fresh' && prep && prep.digest && typeof prep.digest === 'object'
      ? (prep.digest as Record<string, unknown>) : null
    const kind = ir.type || ir.kind
    const digKind = freshDigest && (freshDigest.type || freshDigest.kind)
    if ((kind !== 'bug' && digKind !== 'bug') || ir.repro || ir.repro_attempt) return false
    if (ir.prep_state === 'fresh' && prep && Array.isArray(prep.questions) && prep.questions.length > 0) return false
    return true
  }
  const workItemTriage = Array.isArray(rec.work_item_triage) ? rec.work_item_triage : []
  const openWorkItemTriage = workItemTriage.filter((item) => {
    const ir = item && typeof item === 'object' ? (item as Record<string, unknown>) : null
    if (!ir) return false
    if (typeof ir.lane === 'string' && ir.lane && ir.lane !== 'owner') return false
    if (isAutoHandledWorkItem(ir)) return false
    const id = typeof ir.id === 'string' ? ir.id : ''
    const alias = typeof ir.alias === 'string' ? ir.alias : ''
    const num = typeof ir.number === 'string' ? ir.number : ''
    const fullNum = typeof ir.full_number === 'string' ? ir.full_number : ''
    if (
      (id && coveredWorkItemRefs.has(id)) ||
      (alias && coveredWorkItemRefs.has(alias)) ||
      (num && coveredWorkItemRefs.has(num)) ||
      (fullNum && coveredWorkItemRefs.has(fullNum))
    ) {
      return false
    }
    return true
  }).length
  const pendingCount = openQuestions + openWorkItemTriage
  const running = sessions.filter((s) => {
    const sr = s && typeof s === 'object' ? (s as Record<string, unknown>) : null
    const st = String(sr?.status || sr?.state || '')
    return /busy|running|working/.test(st)
  }).length

  const parts: string[] = []
  if (pendingCount > 0) parts.push(`${pendingCount} 待决策`)
  if (running > 0) parts.push(`${running} 运行中`)
  const text = parts.length > 0 ? `loome: ${parts.join(' · ')}` : 'loome: idle'
  const tone = pendingCount > 0 ? 'warning' : running > 0 ? 'accent' : 'neutral'
  const tooltip = `loome Workbench — ${pendingCount} 待决策, ${running} 运行中`
  return { text, tone, tooltip }
}

async function pollStatusBar(orca: OrcaWorkerApi): Promise<void> {
  if (!orca.host.has('statusBar.update')) return
  const ready = await ensureServeRunning()
  if (!ready) return
  try {
    const res = await fetch(`${wbBaseUrl()}/data.json`, { method: 'GET' })
    if (!res.ok) return
    const data = await res.json()
    const bar = formatWbStatusBar(data)
    await orca.host.call('statusBar.update', {
      id: 'loome-status',
      text: bar.text,
      icon: 'layers',
      tone: bar.tone,
      tooltip: bar.tooltip
    })
  } catch (err) {
    orca.log(`statusBar.update failed: ${err instanceof Error ? err.message : String(err)}`)
  }
}

export default function activate(orca: OrcaWorkerApi): void {
  orca.panels.handle('wb.fetch', async (req) => {
    return proxyWbFetch(req)
  })
  orca.panels.handle('wb.fetch.chunk', async (req) => {
    return getWbFetchChunk(req)
  })

  orca.commands.register('open-workbench', async () => {
    try {
      await execFileAsync(
        'orca',
        ['plugin', 'open', 'local.orca-loome-workbench', '--panel', 'orca-loome-workbench'],
        { timeout: 5_000 }
      )
      return 'Opened loome Workbench'
    } catch {
      if (orca.host.has('commands.run')) {
        await orca.host.call('commands.run', { action: 'sidebar.right.toggle' })
      }
      return 'Toggled right sidebar'
    }
  })

  void pollStatusBar(orca).catch((err) => {
    orca.log(`initial statusBar poll failed: ${err instanceof Error ? err.message : String(err)}`)
  })
  pollTimer = setInterval(() => {
    if (pollingInFlight) return
    pollingInFlight = true
    void pollStatusBar(orca)
      .catch((err) => {
        orca.log(`pollStatusBar failed: ${err instanceof Error ? err.message : String(err)}`)
      })
      .finally(() => {
        pollingInFlight = false
      })
  }, POLL_INTERVAL_MS)
  ;(pollTimer as unknown as { unref?: () => void }).unref?.()
}

export function deactivate(): void {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = undefined
  }
  clearWbFetchChunks()
}
