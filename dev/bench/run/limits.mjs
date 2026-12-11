// Shared by both runners: API limits and outages are environment problems, not task failures. The trial is
// env_error (excluded, retried on resume) and carries `limit`, on which run_matrix.py stops the batch.
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

// Error codes of Claude Code (an assistant message's or api_retry's `error`) and Codex (codexErrorInfo).
// "connection" is ours: an API error without an HTTP status.
const CODES = {
  billing_error: "usage_limit", usageLimitExceeded: "usage_limit", apiKeySpendLimitExceeded: "usage_limit",
  projectSpendLimitExceeded: "usage_limit", organizationSpendLimitExceeded: "usage_limit",
  rate_limit: "rate_limit", rateLimitExceeded: "rate_limit",
  overloaded: "overloaded", server_error: "overloaded", serverOverloaded: "overloaded", internalServerError: "overloaded",
  flexUnavailable: "overloaded", policyCapacityUnavailable: "overloaded",
  connection: "network",
};
const byStatus = (n) => (n === 402 ? "usage_limit" : n === 429 ? "rate_limit" : n === 408 ? "network" : n >= 500 ? "overloaded" : null);
const USAGE_RE = /(usage|session|weekly|5-hour|hourly|opus|sonnet|haiku|fable|spend(ing)?) limit|hit your limit|extra usage|usage (credits|allocation)|quota (exceeded|exhausted)|credit balance is too low/i;
// Fallback for errors without a code or status. Order matters: the first match names the kind.
const TEXTS = [
  ["rate_limit", /rate[ _-]?limit|too many requests|limiting requests|\b429\b/i],
  ["overloaded", /overloaded|at capacity|(high|heavy) (demand|load)|\b(500|502|503|504|529)\b|internal server error|server_error/i],
  ["network", /unable to connect|connection (was )?(error|refused|reset|closed)|request timed out|idle timeout waiting|ECONN\w+|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|EHOSTUNREACH|fetch failed|socket hang up|stream disconnected|error sending request/i],
];
const RESET_RE = /(?:try again at|resets) ([^.\n]{2,40})/i;

// Each source is the text of an API-level error (an error result, a thrown error), never the agent's own
// prose, or {code, status, text}. Codes and statuses decide before text, except that a usage limit also
// comes as a 429 rate_limit and only its text tells them apart.
export function classifyLimit(...sources) {
  const src = sources.filter(Boolean).map((s) => (typeof s === "string" ? { text: s } : s));
  const text = src.map((s) => s.text).filter(Boolean).join(" ").replace(/not your usage limit/i, "");
  const first = (f) => src.map(f).find(Boolean);
  const kind = USAGE_RE.test(text) ? "usage_limit"
    : first((s) => CODES[s.code]) ?? first((s) => byStatus(s.status)) ?? TEXTS.find(([, re]) => re.test(text))?.[0];
  if (!kind) return null;
  return { kind, usage_limit: kind === "usage_limit", reset_at: RESET_RE.exec(text)?.[1]?.trim() ?? null };
}

// A Codex TurnError as a source. Its codexErrorInfo is a code, or {code: {httpStatusCode}} for a failed
// connection, where a null status means that no HTTP answer came.
export function codexError(e) {
  if (!e) return null;
  const info = e.codexErrorInfo;
  if (!info || typeof info === "string") return { code: info, text: e.message };
  const [detail] = Object.values(info);
  const http = detail && typeof detail === "object" && "httpStatusCode" in detail;
  return { status: detail?.httpStatusCode, code: http && detail.httpStatusCode == null ? "connection" : null, text: e.message };
}

// The launcher that starts `bin` inside the trial's OS sandbox (confine.py), or an error. Callers must
// not start the agent any other way. `proxyPort` is the trial's forwarder (forwarder.mjs), or null.
export function confinedLauncher(envFile, outDir, agent, bin, proxyPort) {
  const script = path.join(path.dirname(fileURLToPath(import.meta.url)), "confine.py");
  const r = spawnSync("python3", ["-B", script, "--env", envFile, "--out", outDir, "--agent", agent, "--bin", bin,
    ...(proxyPort ? ["--proxy-port", String(proxyPort)] : [])],
    { encoding: "utf8", timeout: 60000 });
  let launcher = null;
  if (r.status === 0) { try { launcher = JSON.parse(r.stdout).launcher; } catch { /* reported below */ } }
  return launcher ? { launcher } : { error: `confinement is not active, refusing to start: ${(r.stderr || String(r.error ?? "no launcher")).trim().slice(-400)}` };
}
