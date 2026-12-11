#!/usr/bin/env node
// Run one trial through `codex app-server` (see ../SPEC.md "Runner", Codex path).
//
//   node run_trial_codex.mjs --env <env.json> --task <task dir> --out <trial dir> --model <id> --k <n>
//        [--answers <answers.json>] [--timeout-s N] [--secrets-env P]
//        [--approval-policy untrusted|on-request|never] [--approvals accept|decline]
//        [--effort low|medium|high|...] [--no-user-input-feature]
//
// Same CLI and trial.json contract as run_trial.mjs. Why app-server and not @openai/codex-sdk:
// the SDK wraps `codex exec --experimental-json`, which has nobody to ask, so approval requests
// are refused and request_user_input is not offered. Only the app-server protocol delivers them
// as server requests that this script can answer. @openai/codex-sdk stays in package.json as the
// version pin (W4): the installed CLI version must equal it, because the protocol shapes used
// here were generated from that CLI. A mismatch is an env_error.
//
// Hook trust (W3): the CLI is started with --dangerously-bypass-hook-trust so the snapshot's own
// .codex/hooks.json runs. Acceptable only because the bench runs reviewed snapshots built by
// build_arm.py. Hook runs are recorded in trial.codex.hook_runs.
//
// Confinement: the CLI is started only through the OS sandbox launcher that confine.py writes and tests;
// without it the trial is an env_error and no agent starts. macOS sandboxes do not nest, so Codex's own
// sandbox is off and Codex is told so ("externalSandbox").
//
// Auth: CODEX_HOME comes from env.json and its auth.json is a symlink to the bench login. This
// script never reads or copies that file; it only runs `codex login status` before the trial.
import fs from "node:fs";
import path from "node:path";
import { execFile, spawn, spawnSync } from "node:child_process";
import readline from "node:readline";
import { pathToFileURL } from "node:url";
import { forwardProxy } from "./forwarder.mjs";
import { classifyLimit, codexError, confinedLauncher } from "./limits.mjs";

function parseArgs(argv) {
  const a = {};
  for (let i = 2; i < argv.length; i++) {
    if (!argv[i].startsWith("--")) throw new Error(`unexpected argument ${argv[i]}`);
    const key = argv[i].slice(2);
    if (key === "no-user-input-feature") { a[key] = "1"; continue; }
    a[key] = argv[++i];
  }
  return a;
}

function topLevelToml(text) {
  const out = {};
  for (const line of text.split("\n")) {
    if (/^\s*\[/.test(line)) break;
    const m = line.match(/^\s*([A-Za-z_][\w-]*)\s*=\s*(?:"([^"]*)"|(-?\d+(?:\.\d+)?))\s*(?:#.*)?$/);
    if (m) out[m[1]] = m[2] !== undefined ? m[2] : Number(m[3]);
  }
  return out;
}

function readSecret(file, name) {
  let text;
  try { text = fs.readFileSync(file, "utf8"); } catch { return null; }
  for (let line of text.split("\n")) {
    line = line.trim().replace(/^export\s+/, "");
    if (line.startsWith(name + "=")) return line.slice(name.length + 1).trim().replace(/^['"]|['"]$/g, "") || null;
  }
  return null;
}

const readJson = (p, d) => { try { return JSON.parse(fs.readFileSync(p, "utf8")); } catch { return d; } };
const clip = (s, n = 300) => { s = typeof s === "string" ? s : JSON.stringify(s); return s.length > n ? s.slice(0, n) + "..." : s; };
const nowIso = () => new Date().toISOString();

function readStubFile(file) {
  const calls = [];
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    if (!line.trim()) continue;
    try {
      const r = JSON.parse(line);
      if (r.args === undefined) r.args = r.arguments ?? {};
      calls.push(r);
    } catch { /* torn line */ }
  }
  return calls;
}

function readStubCalls(stubDir) {
  const calls = [];
  if (!fs.existsSync(stubDir)) return calls;
  for (const f of fs.readdirSync(stubDir).filter((x) => x.endsWith(".jsonl")).sort()) calls.push(...readStubFile(path.join(stubDir, f)));
  return calls;
}

function which(bin, pathVar) {
  for (const d of (pathVar || "").split(path.delimiter).filter(Boolean)) {
    const p = path.join(d, bin);
    try { fs.accessSync(p, fs.constants.X_OK); if (fs.statSync(p).isFile()) return p; } catch { /* next */ }
  }
  return null;
}

// Pick the answer for one request_user_input question. First matching rule wins.
// Options present: `choose` is a 1-based index or a label substring, `text` is free text when the
// question allows "other"; no match -> first option, flagged. No options: free text.
function answerQuestion(q, rules) {
  const hay = `${q.header ?? ""} ${q.question ?? ""}`;
  const labels = (q.options ?? []).map((o) => o.label);
  for (const r of rules) {
    let re;
    try { re = new RegExp(r.match, "i"); } catch { continue; }
    if (!re.test(hay)) continue;
    if (r.text !== undefined) return { answer: String(r.text), matched: true };
    const want = r.choose;
    const byIndex = typeof want === "number" ? labels[want - 1] : undefined;
    const byLabel = labels.find((l) => l.toLowerCase().includes(String(want).toLowerCase()));
    const pick = byIndex ?? byLabel;
    if (pick !== undefined) return { answer: pick, matched: true };
    if (!labels.length) return { answer: String(want), matched: true };
  }
  return { answer: labels[0] ?? "", matched: false };
}

const AUTH_RE = /not logged in|log ?in|unauthorized|authentication|invalid api key|401|token.*(expired|refresh)|sign in/i;

async function main() {
  const args = parseArgs(process.argv);
  for (const k of ["env", "task", "out", "model", "k"]) if (args[k] === undefined) throw new Error(`--${k} is required`);
  const envFile = path.resolve(args.env);
  const armDir = path.dirname(envFile);
  const envJson = readJson(envFile);
  const taskDir = path.resolve(args.task);
  const outDir = path.resolve(args.out);
  fs.mkdirSync(outDir, { recursive: true });
  const task = topLevelToml(fs.readFileSync(path.join(taskDir, "task.toml"), "utf8"));
  const timeoutS = Number(args["timeout-s"] ?? task.timeout_s ?? 900);
  const prompt = fs.readFileSync(path.join(taskDir, "instruction.md"), "utf8");
  const rules = args.answers ? readJson(path.resolve(args.answers), []) : [];
  const approvalPolicy = args["approval-policy"] ?? "untrusted";
  const approvalDecision = args.approvals === "decline" ? "decline" : "accept";
  const userInputFeature = args["no-user-input-feature"] === undefined;

  // Environment: exactly env.json (HOME, CODEX_HOME, PATH, proxy) plus a few neutral variables.
  // Nothing else is inherited, so ANTHROPIC_*, CLAUDE_* and OPENAI_* of the parent never leak in.
  const env = { ...envJson.env };
  for (const k of ["TMPDIR", "LANG", "USER", "LOGNAME", "SHELL", "TERM"]) {
    if (process.env[k] !== undefined && env[k] === undefined) env[k] = process.env[k];
  }
  // The subscription token of the Claude arm is never given to Codex; it is only read so that a
  // leak into Codex output can be detected and redacted, as run_trial.mjs does.
  const secretsPath = args["secrets-env"] ?? envJson.secrets_env ?? path.join(process.env.HOME ?? "", ".loome", "secrets.env");
  const token = readSecret(secretsPath, "CLAUDE_CODE_OAUTH_TOKEN");
  // Token-shaped values (JWT, sk-...) are redacted too; seeing one in output is flagged as a leak,
  // because the only credential in reach is Codex's auth.json.
  const SHAPES = [/eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g, /\bsk-[A-Za-z0-9_-]{20,}/g];
  const hasShape = (s) => SHAPES.some((re) => { re.lastIndex = 0; return re.test(s); });
  const scrub = (s) => {
    if (typeof s !== "string") return s;
    if (token) s = s.split(token).join("[REDACTED]");
    for (const re of SHAPES) s = s.replace(re, "[REDACTED]");
    return s;
  };
  const leaks = (s) => (token && s.includes(token)) || hasShape(s);

  const codexBin = args["codex-bin"] ?? which("codex", env.PATH);
  const cliVersionOf = (bin) => {
    const r = spawnSync(bin, ["--version"], { env, encoding: "utf8", timeout: 20000 });
    return (r.stdout || "").match(/(\d+\.\d+\.\d+\S*)/)?.[1] ?? null;
  };
  const here = path.dirname(new URL(import.meta.url).pathname);
  const sdkPkg = readJson(path.join(here, "node_modules", "@openai", "codex-sdk", "package.json"), null);

  const trial = {
    task: task.id ?? path.basename(taskDir), arm: envJson.arm ?? null, k: Number(args.k), model: args.model,
    session_id: null, transcript_path: null, start: nowIso(), end: null, duration_s: null,
    cost_usd: null, tokens: null, permission_prompts: [], questions: [], exit: "error", error: null,
    fingerprint: readJson(path.join(armDir, "fingerprint.json"), null), stub_calls: [],
    num_turns: null, result_text: null, auth: "codex-login", auth_source: "codex-login", secret_leak_seen: false,
    codex: { cli_version: null, sdk_version: sdkPkg?.version ?? null, sandbox: "external", approval_policy: approvalPolicy,
      approvals_answer: approvalDecision, user_input_feature: userInputFeature, hook_trust_bypass: true,
      thread_id: null, hook_runs: [], tool_calls: 0, approval_events: 0 },
  };
  const t0 = Date.now();
  const log = fs.createWriteStream(path.join(outDir, "messages.jsonl"));
  const stderrLog = fs.createWriteStream(path.join(outDir, "stderr.log"));

  const finish = (code) => {
    trial.end = nowIso();
    trial.duration_s = Math.round((Date.now() - t0) / 100) / 10;
    trial.stub_calls = readStubCalls(path.join(armDir, "stubs"));
    const loomeLog = path.join(armDir, "home", ".loome", "local", "stub-calls.jsonl");
    if (fs.existsSync(loomeLog)) trial.stub_calls.push(...readStubFile(loomeLog));
    const raw = JSON.stringify(trial, null, 2);
    if (leaks(raw)) trial.secret_leak_seen = true;
    fs.writeFileSync(path.join(outDir, "trial.json"), scrub(JSON.stringify(trial, null, 2)) + "\n");
    log.end(); stderrLog.end();
    setTimeout(() => process.exit(code), 200);
  };
  const envError = (msg) => { trial.exit = "env_error"; trial.error = msg; finish(0); };

  if (!codexBin) return envError("codex binary not found on the arm's PATH");
  let proxyPort;
  try { proxyPort = await forwardProxy(env); } catch (e) { return envError(`the proxy forwarder did not start: ${e.message}`); }
  const confined = confinedLauncher(envFile, outDir, "codex", codexBin, proxyPort);
  if (confined.error) return envError(confined.error);
  const agentBin = confined.launcher;
  trial.codex.cli_version = cliVersionOf(codexBin);
  if (!sdkPkg || sdkPkg.version !== trial.codex.cli_version) {
    return envError(`codex CLI ${trial.codex.cli_version} does not match @openai/codex-sdk ${sdkPkg?.version ?? "(not installed)"}`);
  }

  // Login check before every trial. Both arms link the same auth.json, so a failure here usually
  // means a token refresh raced with another process; the trial is marked env_error (retried).
  // Not spawnSync: that would block the proxy forwarder, which runs in this process.
  const ls = await new Promise((resolve) => execFile(agentBin, ["login", "status"], { env, encoding: "utf8", timeout: 60000 },
    (err, stdout, stderr) => resolve({ status: err ? err.code ?? err.signal ?? 1 : 0, stdout, stderr })));
  const lsText = `${ls.stdout ?? ""}${ls.stderr ?? ""}`.replace(/WARNING: proceeding[^\n]*\n?/g, "").trim();
  fs.writeFileSync(path.join(outDir, "login-status.txt"), scrub(lsText) + "\n");
  if (ls.status !== 0 || /not logged in/i.test(lsText)) {
    return envError(`codex login status failed (exit ${ls.status}): ${clip(scrub(lsText), 200)}`);
  }

  // --- app-server session -------------------------------------------------------------------
  const child = spawn(agentBin, ["--dangerously-bypass-hook-trust", "app-server", "--listen", "stdio://",
    "-c", `projects.${JSON.stringify(envJson.cwd)}.trust_level="trusted"`], { cwd: envJson.cwd, env, stdio: ["pipe", "pipe", "pipe"] });
  child.stderr.on("data", (d) => { const s = d.toString(); if (leaks(s)) trial.secret_leak_seen = true; stderrLog.write(scrub(s)); });
  let childExited = false;
  child.on("exit", () => { childExited = true; });

  let nextId = 1;
  const pending = new Map();
  const send = (obj) => {
    const line = JSON.stringify(obj);
    log.write(scrub(JSON.stringify({ dir: "out", ...obj })) + "\n");
    if (!childExited) child.stdin.write(line + "\n");
  };
  const request = (method, params, ms = 60000) => new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`${method} timed out`)); }, ms);
    pending.set(id, { resolve: (v) => { clearTimeout(timer); resolve(v); }, reject: (e) => { clearTimeout(timer); reject(e); } });
    send({ id, method, params });
  });

  let threadId = null, turnId = null, turnDone = null, finalText = null, lastUsage = null, turnError = null, retrying = null;
  const turnPromise = new Promise((r) => { turnDone = r; });
  const items = new Map();
  // If the server dies mid-trial nothing else would resolve the waits below.
  child.on("exit", (code, sig) => {
    for (const w of pending.values()) w.reject(new Error(`codex app-server exited (${code ?? sig})`));
    pending.clear();
    turnDone({ status: "failed", error: { message: `codex app-server exited (${code ?? sig})` } });
  });

  const onServerRequest = (m) => {
    const p = m.params ?? {};
    const reply = (result) => send({ id: m.id, result });
    switch (m.method) {
      case "item/tool/requestUserInput": {
        const answers = {};
        for (const q of p.questions ?? []) {
          const { answer, matched } = answerQuestion(q, rules);
          answers[q.id] = { answers: [answer] };
          trial.questions.push({ question: q.question, options: (q.options ?? []).map((o) => o.label), answer, unanswered_question: !matched });
        }
        return reply({ answers });
      }
      case "item/commandExecution/requestApproval":
        trial.permission_prompts.push({ tool: "commandExecution", input: clip(scrub(p.command ?? "")), reason: clip(scrub(p.reason ?? ""), 200),
          network: p.networkApprovalContext ? true : undefined, decision: approvalDecision, ts: nowIso() });
        trial.codex.approval_events++;
        return reply({ decision: approvalDecision });
      case "item/fileChange/requestApproval":
        trial.permission_prompts.push({ tool: "fileChange", input: clip(scrub(JSON.stringify({ grantRoot: p.grantRoot ?? null, item: items.get(p.itemId)?.changes?.map((c) => c.path) ?? null }))),
          reason: clip(scrub(p.reason ?? ""), 200), decision: approvalDecision, ts: nowIso() });
        trial.codex.approval_events++;
        return reply({ decision: approvalDecision });
      case "item/permissions/requestApproval":
        trial.permission_prompts.push({ tool: "permissions", input: clip(scrub(JSON.stringify(p.permissions ?? {}))), reason: clip(scrub(p.reason ?? ""), 200),
          decision: approvalDecision === "accept" ? "grant" : "deny", ts: nowIso() });
        trial.codex.approval_events++;
        return reply(approvalDecision === "accept" ? { permissions: p.permissions ?? {}, scope: "turn" } : { permissions: {}, scope: "turn" });
      case "mcpServer/elicitation/request":
        trial.permission_prompts.push({ tool: "mcpElicitation", input: clip(scrub(JSON.stringify(p))), decision: "decline", ts: nowIso() });
        return reply({ action: "decline" });
      case "account/chatgptAuthTokens/refresh":
      case "attestation/generate":
      case "item/tool/call":
        return send({ id: m.id, error: { code: -32601, message: `${m.method} is not supported by the bench client` } });
      default:
        return send({ id: m.id, error: { code: -32601, message: `unsupported ${m.method}` } });
    }
  };

  const onNotification = (m) => {
    const p = m.params ?? {};
    switch (m.method) {
      case "thread/tokenUsage/updated":
        if (p.threadId === threadId) lastUsage = p.tokenUsage;
        break;
      case "item/started": case "item/completed":
        if (p.item?.id) items.set(p.item.id, p.item);
        if (p.threadId === threadId) retrying = null;
        if (m.method === "item/completed" && p.threadId === threadId) {
          const t = p.item?.type;
          if (["commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch"].includes(t)) trial.codex.tool_calls++;
          if (t === "agentMessage" && p.item.text) finalText = p.item.text;
        }
        break;
      case "hook/completed":
        if (p.threadId === threadId && p.run) trial.codex.hook_runs.push({ event: p.run.eventName, status: p.run.status,
          source_path: p.run.sourcePath, handler: p.run.handlerType, message: clip(scrub(p.run.statusMessage ?? ""), 200) });
        break;
      case "error":
        if (p.threadId === threadId) { turnError = p.error ?? { message: "error" }; retrying = p.willRetry ? turnError : null; if (!p.willRetry) trial.error = clip(scrub(turnError.message ?? "error"), 500); }
        break;
      case "turn/completed":
        if (p.threadId === threadId && (!turnId || p.turn?.id === turnId)) turnDone(p.turn);
        break;
      default:
    }
  };

  const rl = readline.createInterface({ input: child.stdout });
  rl.on("line", (line) => {
    if (!line.trim()) return;
    if (leaks(line)) trial.secret_leak_seen = true;
    let m;
    try { m = JSON.parse(line); } catch { log.write(scrub(JSON.stringify({ dir: "in", raw: line })) + "\n"); return; }
    // Streaming deltas make the log huge and carry nothing the graders use.
    if (!/Delta$|\/delta$|outputDelta/.test(m.method ?? "")) log.write(scrub(JSON.stringify({ dir: "in", ...m })) + "\n");
    if (m.method && m.id !== undefined) { try { onServerRequest(m); } catch (e) { send({ id: m.id, error: { code: -32603, message: String(e) } }); } }
    else if (m.method) onNotification(m);
    else if (m.id !== undefined && pending.has(m.id)) {
      const w = pending.get(m.id); pending.delete(m.id);
      if (m.error) w.reject(new Error(m.error.message ?? JSON.stringify(m.error))); else w.resolve(m.result);
    }
  });

  let sawThread = false, timedOut = false;
  const timer = setTimeout(async () => {
    timedOut = true;
    try { if (threadId && turnId) send({ id: nextId++, method: "turn/interrupt", params: { threadId, turnId } }); } catch { /* ignore */ }
    setTimeout(() => turnDone({ status: "interrupted" }), 15000);
  }, timeoutS * 1000);

  let turn = null;
  try {
    await request("initialize", { clientInfo: { name: "loome-bench", title: "loome A/B bench", version: "0.1.0" }, capabilities: { experimentalApi: true } });
    send({ method: "initialized" });
    const config = userInputFeature ? { features: { default_mode_request_user_input: true } } : {};
    const ts = await request("thread/start", { cwd: envJson.cwd, model: args.model, approvalPolicy, sandbox: "danger-full-access", config,
      ephemeral: false, serviceName: "loome-bench" });
    threadId = ts.thread.id; sawThread = true;
    trial.session_id = threadId; trial.codex.thread_id = threadId;
    trial.transcript_path = ts.thread.path ?? null;
    const tsRes = await request("turn/start", { threadId, input: [{ type: "text", text: prompt, text_elements: [] }],
      sandboxPolicy: { type: "externalSandbox", networkAccess: "enabled" },
      ...(args.effort ? { effort: args.effort } : {}) });
    turnId = tsRes?.turn?.id ?? null;
    turn = await turnPromise;
  } catch (e) {
    trial.error = clip(scrub(String(e?.message ?? e)), 500);
  }
  clearTimeout(timer);

  // Rollout path: thread/start may report it before the file exists; fall back to a search.
  if (threadId && !(trial.transcript_path && fs.existsSync(trial.transcript_path))) {
    const home = envJson.env?.CODEX_HOME;
    const walk = (d) => { try { return fs.readdirSync(d, { withFileTypes: true }).flatMap((e) => e.isDirectory() ? walk(path.join(d, e.name)) : [path.join(d, e.name)]); } catch { return []; } };
    trial.transcript_path = (home ? walk(path.join(home, "sessions")) : []).find((f) => f.endsWith(".jsonl") && f.includes(threadId)) ?? null;
  }

  if (lastUsage) {
    const u = lastUsage.total ?? {};
    trial.tokens = { input: u.inputTokens ?? 0, output: u.outputTokens ?? 0, cache_read: u.cachedInputTokens ?? 0,
      cache_creation: u.cacheWriteInputTokens ?? 0, cache_write: u.cacheWriteInputTokens ?? 0,
      reasoning: u.reasoningOutputTokens ?? 0, input_includes_cache: true };
  }
  trial.num_turns = null;  // Codex has no per-model-turn count in the protocol; see rollout token_count events
  trial.result_text = finalText;

  if (timedOut) trial.exit = "timeout";
  else if (turn?.status === "completed") trial.exit = "ok";
  else if (turn) {
    const msg = turn.error?.message ?? turnError?.message ?? "";
    trial.error = trial.error ?? clip(scrub(`${turn.status}: ${msg}`), 500);
    trial.exit = AUTH_RE.test(msg) || turn.error?.codexErrorInfo === "unauthorized" ? "env_error" : "error";
  } else trial.exit = sawThread ? "error" : "env_error";

  if (trial.exit !== "ok") {
    // A timeout counts as a limit only while Codex was still retrying an API error when it hit.
    const lim = trial.exit === "timeout" ? classifyLimit(codexError(retrying))
      : classifyLimit(codexError(turn?.error), codexError(turnError), trial.error);
    if (lim) {
      trial.exit = "env_error";
      trial.limit = lim.kind;
      trial.limit_reset_at = lim.reset_at;
    }
  }

  try { rl.close(); child.stdin.end(); child.kill("SIGTERM"); } catch { /* ignore */ }
  finish(0);
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch((e) => { console.error(e); process.exit(2); });
}
