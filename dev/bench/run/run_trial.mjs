#!/usr/bin/env node
// Run one trial with @anthropic-ai/claude-agent-sdk (see ../SPEC.md "Runner").
//
//   node run_trial.mjs --env <env.json> --task <task dir> --out <trial dir> --model <id> --k <n>
//        [--answers <answers.json>] [--timeout-s N] [--max-turns N] [--keep-env A,B]
//
// Answers: run_matrix.py converts the task's answers.toml to a JSON list of
// {match, choose|text} before calling this script, so no TOML parser is needed for
// answers. The task id, timeout_s and max_turns are read from the top level of
// task.toml with a minimal line parser (flat `key = "string"` / `key = 123` only).
//
// The SDK is imported by name; ESM ignores NODE_PATH, so when the import fails the
// script resolves the package through each NODE_PATH entry.
//
// Every tool request is approved, so the CLI is started only through the OS sandbox launcher that
// confine.py writes and tests; without it, or without a token (the keychain login is out of reach in the
// sandbox), the trial is an env_error and no agent starts.
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { forwardProxy } from "./forwarder.mjs";
import { classifyLimit, confinedLauncher } from "./limits.mjs";

function parseArgs(argv) {
  const a = {};
  for (let i = 2; i < argv.length; i++) {
    if (!argv[i].startsWith("--")) throw new Error(`unexpected argument ${argv[i]}`);
    a[argv[i].slice(2)] = argv[++i];
  }
  return a;
}

async function loadSdk() {
  const name = "@anthropic-ai/claude-agent-sdk";
  try {
    return await import(name);
  } catch (e) {
    for (const dir of (process.env.NODE_PATH || "").split(path.delimiter).filter(Boolean)) {
      const pkgDir = path.join(dir, name);
      if (!fs.existsSync(path.join(pkgDir, "package.json"))) continue;
      const pkg = JSON.parse(fs.readFileSync(path.join(pkgDir, "package.json"), "utf8"));
      const entry = pkg.exports?.["."]?.default ?? pkg.module ?? pkg.main ?? "index.js";
      return await import(pathToFileURL(path.join(pkgDir, entry)).href);
    }
    throw e;
  }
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

function findTranscript(claudeDir, sessionId) {
  const proj = path.join(claudeDir, "projects");
  if (!sessionId || !fs.existsSync(proj)) return null;
  for (const d of fs.readdirSync(proj)) {
    const p = path.join(proj, d, `${sessionId}.jsonl`);
    if (fs.existsSync(p)) return p;
  }
  return null;
}

function readStubFile(file) {
  const calls = [];
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    if (!line.trim()) continue;
    try {
      const r = JSON.parse(line);
      if (r.args === undefined) r.args = r.arguments ?? {};  // graders read `args`; loome's stub writes `arguments`
      calls.push(r);
    } catch { /* ignore a torn line */ }
  }
  return calls;
}

function readStubCalls(stubDir) {
  const calls = [];
  if (!fs.existsSync(stubDir)) return calls;
  for (const f of fs.readdirSync(stubDir).filter((x) => x.endsWith(".jsonl")).sort()) calls.push(...readStubFile(path.join(stubDir, f)));
  return calls;
}

// Pick the answer for one AskUserQuestion question: first matching rule, else the first option.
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
  }
  return { answer: labels[0] ?? "", matched: false };
}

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
  const maxTurns = Number(args["max-turns"] ?? task.max_turns ?? 60);
  const prompt = fs.readFileSync(path.join(taskDir, "instruction.md"), "utf8");
  const rules = args.answers ? readJson(path.resolve(args.answers), []) : [];

  // Environment: exactly env.json plus a few neutral variables. Nothing else is
  // inherited, so ANTHROPIC_BASE_URL and the parent session's CLAUDE_* never leak in.
  const env = { ...envJson.env, DISABLE_AUTOUPDATER: "1",
    // Ask the CLI to keep its own credentials out of Bash/hook/MCP subprocess environments.
    CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: "1" };
  // Subscription token: read only that one line of the dotenv file, inject it into this
  // process's env in memory. It is never written to env.json, trial.json or any log.
  const secretsPath = args["secrets-env"] ?? envJson.secrets_env ?? path.join(process.env.HOME ?? "", ".loome", "secrets.env");
  const token = readSecret(secretsPath, "CLAUDE_CODE_OAUTH_TOKEN");
  if (token) env.CLAUDE_CODE_OAUTH_TOKEN = token;
  const scrub = (s) => (token && typeof s === "string" ? s.split(token).join("[REDACTED]") : s);
  // `--keep-env all` inherits the whole parent environment (debugging only: it leaks
  // the parent session's CLAUDE_* variables into the arm).
  if (args["keep-env"] === "all") for (const [k, v] of Object.entries(process.env)) if (env[k] === undefined) env[k] = v;
  for (const k of ["TMPDIR", "LANG", "USER", "LOGNAME", "SHELL", "TERM", ...(args["keep-env"] ?? "").split(",").filter(Boolean)]) {
    if (process.env[k] !== undefined && env[k] === undefined) env[k] = process.env[k];
  }

  const trial = {
    task: task.id ?? path.basename(taskDir), arm: envJson.arm ?? null, k: Number(args.k), model: args.model,
    session_id: null, transcript_path: null, start: new Date().toISOString(), end: null, duration_s: null,
    cost_usd: null, tokens: null, permission_prompts: [], questions: [], exit: "error", error: null,
    fingerprint: readJson(path.join(armDir, "fingerprint.json"), null), stub_calls: [],
    num_turns: null, result_text: null, auth: envJson.auth ?? null, auth_source: null, secret_leak_seen: false,
  };
  trial.auth_source = token ? "oauth-token" : "cli-login";
  const t0 = Date.now();
  const log = fs.createWriteStream(path.join(outDir, "messages.jsonl"));
  const stderrLog = fs.createWriteStream(path.join(outDir, "stderr.log"));
  let sawInit = false, result = null, timedOut = false;

  const finish = (code) => {
    trial.end = new Date().toISOString();
    trial.duration_s = Math.round((Date.now() - t0) / 100) / 10;
    trial.transcript_path = findTranscript(envJson.claude_dir ?? path.join(env.HOME, ".claude"), trial.session_id);
    trial.stub_calls = readStubCalls(path.join(armDir, "stubs"));
    // Arm B's stubs (loome restore --stub-connectors) log into the fake HOME's loome state root.
    const loomeLog = path.join(armDir, "home", ".loome", "local", "stub-calls.jsonl");
    if (fs.existsSync(loomeLog)) trial.stub_calls.push(...readStubFile(loomeLog));
    // Scrub the whole serialized trial (stub payloads, questions, prompts, error text).
    const raw = JSON.stringify(trial, null, 2);
    if (token && raw.includes(token)) trial.secret_leak_seen = true;
    fs.writeFileSync(path.join(outDir, "trial.json"), scrub(JSON.stringify(trial, null, 2)) + "\n");
    log.end(); stderrLog.end();
    setTimeout(() => process.exit(code), 200);
  };

  const refuse = (msg) => { trial.exit = "env_error"; trial.error = msg; finish(0); };
  if (!token) return refuse(`no CLAUDE_CODE_OAUTH_TOKEN in ${secretsPath}; the confined CLI cannot use the keychain login`);
  if (!envJson.claude_bin) return refuse("env.json names no claude binary");
  let proxyPort;
  try { proxyPort = await forwardProxy(env); } catch (e) { return refuse(`the proxy forwarder did not start: ${e.message}`); }
  const confined = confinedLauncher(envFile, outDir, "claude", envJson.claude_bin, proxyPort);
  if (confined.error) return refuse(confined.error);

  const { query } = await loadSdk();
  const ac = new AbortController();
  const timer = setTimeout(() => { timedOut = true; ac.abort(); }, timeoutS * 1000);

  // Streaming input is required for canUseTool; keep the stream open until the result arrives.
  let release; const done = new Promise((r) => { release = r; });
  async function* input() {
    yield { type: "user", message: { role: "user", content: prompt }, parent_tool_use_id: null, session_id: "" };
    await done;
  }

  const canUseTool = async (toolName, toolInput) => {
    if (toolName === "AskUserQuestion") {
      const answers = {};
      for (const q of toolInput.questions ?? []) {
        const { answer, matched } = answerQuestion(q, rules);
        answers[q.question] = answer;
        trial.questions.push({ question: q.question, options: (q.options ?? []).map((o) => o.label), answer, unanswered_question: !matched });
      }
      return { behavior: "allow", updatedInput: { ...toolInput, answers } };
    }
    trial.permission_prompts.push({ tool: toolName, input: clip(scrub(JSON.stringify(toolInput))), ts: new Date().toISOString() });
    return { behavior: "allow", updatedInput: toolInput };
  };

  const options = {
    cwd: envJson.cwd, env, model: args.model, maxTurns,
    settingSources: ["user", "project", "local"], permissionMode: "default", canUseTool,
    systemPrompt: { type: "preset", preset: "claude_code" },
    abortController: ac,
    stderr: (s) => { if (token && s.includes(token)) trial.secret_leak_seen = true; stderrLog.write(scrub(s)); },
  };
  // Stage 0 probes restrict the tool set: --tools "" means no tools, --tools Bash only Bash.
  if (args.tools !== undefined) options.tools = args.tools.split(",").filter(Boolean);
  options.pathToClaudeCodeExecutable = confined.launcher;

  let apiRetry = null;  // the API error the CLI is retrying right now, cleared by the next model answer
  let apiError = null;  // error code of the last assistant message, when that message reports an API error
  try {
    const q = query({ prompt: input(), options });
    const it = q[Symbol.asyncIterator]();
    let grace = false;  // all background subagents reported: allow a short wait for the turn their last notification starts
    for (;;) {
      let nx;
      if (grace) {
        nx = await Promise.race([it.next(), new Promise((r) => setTimeout(() => r(null), 25000))]);
        if (nx === null) break;
      } else nx = await it.next();
      if (nx.done) break;
      const m = nx.value;
      if (m.type === "assistant") { grace = false; apiRetry = null; apiError = m.error ?? null; }
      if (m.type === "system" && m.subtype === "api_retry") {
        apiRetry = { status: m.error_status, code: m.error === "unknown" && !m.error_status ? "connection" : m.error };
      }
      const line = JSON.stringify(m);
      if (token && line.includes(token)) trial.secret_leak_seen = true;
      log.write(scrub(line) + "\n");
      if (m.session_id && !trial.session_id) trial.session_id = m.session_id;
      if (m.type === "system" && m.subtype === "init") {
        sawInit = true;
        fs.writeFileSync(path.join(outDir, "init.json"), scrub(JSON.stringify(m, null, 2)) + "\n");
      }
      if (m.type === "result") {
        result = m;
        // A turn can end while background subagents are still running; their completion
        // notifications start further turns, each ending in its own result. Keep reading
        // until none is pending (the trial timeout still aborts the loop).
        const st = m.subagent_stats ?? {};
        const k = st.killed ?? {};
        const pending = (st.started_in_background ?? 0) - (st.completed ?? 0) - (st.failed ?? 0)
          - (k.parent ?? 0) - (k.user ?? 0) - (k.system ?? 0);
        if (pending > 0) continue;
        if ((st.started_in_background ?? 0) > 0) { grace = true; continue; }
        release(); break;
      }
    }
  } catch (e) {
    trial.error = String(e?.message ?? e);
  }
  clearTimeout(timer);
  release();

  if (result) {
    trial.cost_usd = result.total_cost_usd ?? null;
    trial.num_turns = result.num_turns ?? null;
    const u = result.usage ?? {};
    trial.tokens = { input: u.input_tokens ?? 0, output: u.output_tokens ?? 0,
      cache_read: u.cache_read_input_tokens ?? 0, cache_creation: u.cache_creation_input_tokens ?? 0 };
    trial.result_text = result.result ?? null;
    if (result.subtype === "success" && !result.is_error) trial.exit = "ok";
    else {
      const txt = `${result.result ?? ""}`;
      trial.error = result.is_error ? (txt || result.subtype) : result.subtype;
      trial.exit = /invalid api key|not logged in|please run \/login|authentication|oauth|401/i.test(txt) ? "env_error" : "error";
    }
  } else if (timedOut) {
    trial.exit = "timeout";
  } else {
    trial.exit = sawInit ? "error" : "env_error";
  }
  // Limits and outages are not task failures. A timeout counts as one only while the CLI was still
  // retrying an API error when it hit.
  if (trial.exit !== "ok") {
    const lim = classifyLimit(
      result?.is_error || !result ? { status: result?.api_error_status, code: trial.exit === "timeout" ? null : apiError, text: trial.error } : null,
      trial.exit === "timeout" ? apiRetry : null, ...(result?.errors ?? []).map(String));
    if (lim) { trial.exit = "env_error"; trial.limit = lim.kind; trial.limit_reset_at = lim.reset_at; trial.error ??= `API: ${JSON.stringify(apiRetry ?? apiError)}`; }
  }
  finish(0);
}

main().catch((e) => { console.error(e); process.exit(2); });
