// Shared by both runners: API limits and outages are environment problems, not task failures. The trial is
// env_error (excluded, retried on resume) and carries `limit`, on which run_matrix.py stops the batch.
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

// Order matters: the first match names the kind.
const KINDS = [
  ["usage_limit", /(usage|session|weekly|5-hour|hourly|opus|sonnet) limit|hit your limit|quota (exceeded|exhausted)|credit balance is too low/i],
  ["rate_limit", /rate[ _-]?limit|too many requests|\b429\b/i],
  ["overloaded", /overloaded|\b(500|502|503|504|529)\b|internal server error|server_error/i],
  ["network", /unable to connect|connection (error|refused|reset|closed)|ECONN\w+|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|EHOSTUNREACH|fetch failed|socket hang up|stream disconnected|error sending request/i],
];
const RESET_RE = /(?:try again at|resets) ([^.\n]{2,40})/i;

// Only pass text of API-level errors (an error result, a thrown error), never the agent's own prose.
export function classifyLimit(...texts) {
  const text = texts.filter(Boolean).join(" ");
  const kind = KINDS.find(([, re]) => re.test(text))?.[0];
  if (!kind) return null;
  return { kind, usage_limit: kind === "usage_limit", reset_at: RESET_RE.exec(text)?.[1]?.trim() ?? null };
}

// The launcher that starts `bin` inside the trial's OS sandbox (confine.py), or an error. Callers must
// not start the agent any other way.
export function confinedLauncher(envFile, outDir, agent, bin) {
  const script = path.join(path.dirname(fileURLToPath(import.meta.url)), "confine.py");
  const r = spawnSync("python3", ["-B", script, "--env", envFile, "--out", outDir, "--agent", agent, "--bin", bin],
    { encoding: "utf8", timeout: 60000 });
  let launcher = null;
  if (r.status === 0) { try { launcher = JSON.parse(r.stdout).launcher; } catch { /* reported below */ } }
  return launcher ? { launcher } : { error: `confinement is not active, refusing to start: ${(r.stderr || String(r.error ?? "no launcher")).trim().slice(-400)}` };
}
