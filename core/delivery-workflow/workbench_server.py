"""Localhost HTTP + SSE Workbench Server & Portable Single-Page Web UI.

Serves the unified dashboard view-model (`dashboard.py`) over `ThreadingHTTPServer`, pushes live
updates via Server-Sent Events (`/api/events`), and delegates validated control actions (`/api/actions`)
strictly to `delivery.py` subcommands (CF-1). Python standard library only; no tool names.
"""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import dashboard
import data as data_mod
import telemetry
import work_item_sync

HERE = Path(__file__).resolve().parent
DELIVERY_PY = HERE / "delivery.py"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7742
HEARTBEAT_SEC = 15.0
POLL_SEC = 1.0
METRICS_POLL_SEC = 5.0
METRICS_CACHE_MAX_KEYS = 32
MAX_BODY_BYTES = 65536


class WorkbenchServerError(Exception):
    """Configuration or security guard error for the workbench HTTP server."""


class DeliveryActionError(Exception):
    """Error raised when a delegated `delivery.py` action exits non-zero."""

    def __init__(self, message: str, status_code: int = HTTPStatus.INTERNAL_SERVER_ERROR) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_bind(host: str, allow_non_loopback: bool = False, token: str | None = None) -> None:
    """Refuse non-loopback binds unless `--allow-non-loopback` and a bearer token are both provided."""
    if host in LOOPBACK_HOSTS:
        return
    if not allow_non_loopback:
        raise WorkbenchServerError(
            f"refusing to bind to non-loopback host {host!r} without --allow-non-loopback"
        )
    if not token:
        raise WorkbenchServerError(
            "non-loopback bind requires a bearer token (--token or LOOME_WORKBENCH_TOKEN)"
        )


def _safe_arg(val: Any, name: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"missing or invalid {name!r}")
    s = val.strip()
    if s.startswith("-"):
        raise ValueError(f"invalid {name!r}: must not start with '-'")
    return s


def build_action_command(body: dict[str, Any]) -> list[str]:
    """Validate an `/api/actions` payload and map it to `delivery.py` CLI arguments (CF-1)."""
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    action = body.get("action")
    if action == "hitl_answer":
        item_id = _safe_arg(body.get("item_id"), "item_id")
        choice = _safe_arg(body.get("choice"), "choice")
        by = _safe_arg(body.get("by") if body.get("by") is not None else "workbench-ui", "by")
        cmd = ["hitl", "answer", item_id, choice, f"--by={by}"]
        if body.get("text"):
            cmd.append(f"--text={body['text']}")
        if choice == "answer and continue":
            answers = body.get("answers")
            if isinstance(answers, dict):
                for k, v in answers.items():
                    val = str(v).strip()
                    if val:
                        cmd.append(f"--answer={k}={val}")
            elif isinstance(answers, list):
                for entry in answers:
                    s = str(entry).strip()
                    if s:
                        cmd.append(f"--answer={s}")
        if body.get("confirm"):
            cmd.append("--confirm")
        return cmd
    if action == "hitl_answer_group":
        group_key = _safe_arg(body.get("group_key"), "group_key")
        choice = _safe_arg(body.get("choice"), "choice")
        by = _safe_arg(body.get("by") if body.get("by") is not None else "workbench-ui", "by")
        cmd = ["hitl", "answer", group_key, choice, "--group", f"--by={by}"]
        if body.get("text"):
            cmd.append(f"--text={body['text']}")
        if body.get("confirm"):
            cmd.append("--confirm")
        return cmd
    if action == "run_retry":
        return ["run", "retry", _safe_arg(body.get("run_id"), "run_id")]
    if action == "run_stop":
        return ["run", "stop", _safe_arg(body.get("run_id"), "run_id")]
    if action == "autopilot_tick_work_item":
        return ["autopilot", "tick", f"--work-item={_safe_arg(body.get('work_item_ref'), 'work_item_ref')}"]
    if action == "evolve_approve":
        by = _safe_arg(body.get("by") if body.get("by") is not None else "workbench-ui", "by")
        return ["evolve", "approve", _safe_arg(body.get("proposal_id"), "proposal_id"), f"--by={by}"]
    if action == "evolve_reject":
        by = _safe_arg(body.get("by") if body.get("by") is not None else "workbench-ui", "by")
        cmd = ["evolve", "reject", _safe_arg(body.get("proposal_id"), "proposal_id"), f"--by={by}"]
        if body.get("reason"):
            cmd.append(f"--reason={body['reason']}")
        return cmd
    if action == "evolve_rollback":
        by = _safe_arg(body.get("by") if body.get("by") is not None else "workbench-ui", "by")
        return ["evolve", "rollback", _safe_arg(body.get("proposal_id"), "proposal_id"), f"--by={by}"]
    raise ValueError(f"unknown action: {action!r}")


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>loome Workbench</title>
<style>
:root {
  --bg: #f6f8fa; --surface: #ffffff; --surface-2: #f0f3f6; --border: #d0d7de;
  --text: #1f2328; --muted: #656d76; --accent: #0969da; --accent-fg: #ffffff;
  --ok: #1a7f37; --ok-bg: #dafbe1; --warn: #9a6700; --warn-bg: #fff8c5;
  --info: #0969da; --info-bg: #ddf4ff;
  --bad: #cf222e; --bad-bg: #ffebe9; --radius: 8px;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0d1117; --surface: #161b22; --surface-2: #21262d; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff; --accent-fg: #0d1117;
    --ok: #3fb950; --ok-bg: #12261e; --warn: #d29922; --warn-bg: #272115;
    --info: #58a6ff; --info-bg: #13233a;
    --bad: #f85149; --bad-bg: #2d1619;
  }
}
:root[data-theme="dark"] {
  --bg: #0d1117; --surface: #161b22; --surface-2: #21262d; --border: #30363d;
  --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff; --accent-fg: #0d1117;
  --ok: #3fb950; --ok-bg: #12261e; --warn: #d29922; --warn-bg: #272115;
  --info: #58a6ff; --info-bg: #13233a;
  --bad: #f85149; --bad-bg: #2d1619;
}
* { box-sizing: border-box; }
body {
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.45;
}
header {
  background: var(--surface); border-bottom: 1px solid var(--border);
  padding: 12px 16px; position: sticky; top: 0; z-index: 10;
}
.row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.between { justify-content: space-between; }
.title { font-weight: 600; font-size: 16px; display: flex; align-items: center; gap: 8px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); display: inline-block; }
.dot.live { background: var(--ok); }
.badge {
  display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600;
  background: var(--surface-2); border: 1px solid var(--border);
}
.badge.ok { color: var(--ok); background: var(--ok-bg); border-color: transparent; }
.badge.info { color: var(--info); background: var(--info-bg); border-color: transparent; }
.badge.warn { color: var(--warn); background: var(--warn-bg); border-color: transparent; }
.badge.bad { color: var(--bad); background: var(--bad-bg); border-color: transparent; }
.fleet-strip { margin-top: 8px; font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 12px; }
main { max-width: 1120px; margin: 0 auto; padding: 16px; }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; }
.tab {
  background: var(--surface); border: 1px solid var(--border); color: var(--text);
  padding: 6px 12px; border-radius: var(--radius); cursor: pointer; font-weight: 500;
}
.tab.active { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); }
.card {
  background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  padding: 14px; margin-bottom: 12px;
}
.card-title { font-weight: 600; margin-bottom: 6px; }
.muted { color: var(--muted); font-size: 12px; }
button, .btn {
  background: var(--surface-2); color: var(--text); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; text-decoration: none;
}
button.primary { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); }
button.danger { color: var(--bad); }
button:disabled { opacity: 0.5; cursor: not-allowed; }
input, select {
  background: var(--bg); color: var(--text); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 8px; font-size: 13px; width: 100%; margin-top: 4px;
}
.q-block { margin: 8px 0; padding: 10px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; }
.q-ctx { margin: 8px 0; padding: 8px 10px; background: var(--surface-2); border-left: 3px solid var(--accent); border-radius: 6px; font-size: 13px; }
.q-why { margin: 4px 0 8px; }
.q-opts { display: grid; gap: 6px; margin-top: 6px; }
.q-opt {
  display: flex; align-items: flex-start; gap: 8px; padding: 7px 9px;
  background: var(--surface); border: 1px solid var(--border); border-radius: 6px; cursor: pointer;
}
.q-opt:hover { border-color: var(--accent); }
.q-opt input[type="radio"] { width: auto; margin: 3px 0 0; flex: none; }
.q-opt .badge { margin-left: auto; flex: none; }
.q-custom { margin-top: 6px; }
.run-row {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
  gap: 8px; padding: 8px; margin-top: 6px; background: var(--surface-2); border-radius: 6px;
}
details.notices { margin-top: 18px; }
details.notices summary { cursor: pointer; color: var(--muted); font-weight: 500; padding: 6px 0; }
.toast {
  position: fixed; bottom: 16px; right: 16px; background: var(--surface); border: 1px solid var(--border);
  padding: 10px 14px; border-radius: var(--radius); box-shadow: 0 4px 16px rgba(0,0,0,.2);
  display: none; z-index: 20; max-width: 360px;
}
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.tel-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-bottom: 12px; }
.tel-grid > .card { margin-bottom: 0; }
@media (max-width: 780px) { .tel-grid { grid-template-columns: 1fr; } }
.tel-row { gap: 16px; }
.tel-quota { margin-top: 6px; }
.tel-table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 6px; }
.tel-table th, .tel-table td { padding: 3px 6px; text-align: left; }
.tel-table th.num, .tel-table td.num { text-align: right; font-variant-numeric: tabular-nums; }
.hitl-meta { display: flex; flex-wrap: wrap; gap: 6px 10px; margin-top: 6px; font-size: 12px; color: var(--muted); }
.hitl-box { margin-top: 8px; padding: 8px 10px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; font-size: 12.5px; }
.hitl-kv { display: flex; gap: 8px; margin-top: 3px; }
.hitl-kv:first-child { margin-top: 0; }
.hitl-k { color: var(--muted); min-width: 72px; flex: none; font-size: 12px; }
.hitl-members { margin: 6px 0 0; padding-left: 18px; font-size: 12px; }
.hitl-members li { margin: 2px 0; }
.hitl-body { margin: 6px 0 0; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--muted); max-height: 240px; overflow: auto; }
.hitl-effects { margin-top: 8px; display: grid; gap: 4px; font-size: 12px; }
.hitl-effect-row { padding: 5px 8px; border-radius: 6px; background: var(--surface-2); }
.hitl-effect-row.irrev { border-left: 3px solid var(--bad); }
.hitl-kind { background: var(--surface-2); color: var(--text); }
.hitl-kind.telemetry { background: var(--warn-bg); color: var(--warn); border-color: transparent; }
.hitl-kind.gate { background: var(--bad-bg); color: var(--bad); border-color: transparent; }
.hitl-kind.h4 { background: var(--ok-bg); color: var(--ok); border-color: transparent; }
</style>
</head>
<body>
<header>
  <div class="row between">
    <div class="title"><span id="sse-dot" class="dot" title="SSE status"></span> loome Workbench</div>
    <div class="row">
      <button id="btn-refresh" type="button">Refresh</button>
      <button id="btn-theme" type="button">Theme</button>
    </div>
  </div>
  <div id="fleet-strip" class="fleet-strip">Loading…</div>
</header>
<main>
  <div class="tabs">
    <button class="tab active" data-tab="needs">Needs Me (<span id="cnt-needs">0</span>)</button>
    <button class="tab" data-tab="issues">Work Items &amp; Agents (<span id="cnt-issues">0</span>)</button>
    <button class="tab" data-tab="ready">Ready &amp; Upgrades (<span id="cnt-ready">0</span>)</button>
    <button class="tab" data-tab="external">等待外部 (<span id="cnt-external">0</span>)</button>
    <button class="tab" data-tab="archive">交付归档 (<span id="cnt-archive">0</span>)</button>
    <button class="tab" data-tab="telemetry">Telemetry (<span id="cnt-alerts">0</span>)</button>
  </div>
  <section id="view-needs"></section>
  <section id="view-issues" hidden></section>
  <section id="view-ready" hidden></section>
  <section id="view-external" hidden></section>
  <section id="view-archive" hidden></section>
  <section id="view-telemetry" hidden></section>
  <details class="notices">
    <summary>Activity &amp; Notices (<span id="cnt-notices">0</span>)</summary>
    <div id="view-notices"></div>
  </details>
  <details class="notices">
    <summary>Ops Recovery (<span id="cnt-ops-recovery">0</span>)</summary>
    <div id="view-ops-recovery"></div>
  </details>
</main>
<div id="toast" class="toast"></div>
<script>
const state = { data: null, metrics: null, tab: 'needs' };
const tokenParam = new URLSearchParams(location.search).get('token');
if (tokenParam && history.replaceState) {
  const cleanUrl = new URL(location.href);
  cleanUrl.searchParams.delete('token');
  history.replaceState(null, '', cleanUrl.toString());
}
function withToken(url) {
  if (!tokenParam) return url;
  return url + (url.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(tokenParam);
}
function esc(v) {
  return v == null ? '' : String(v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
function toast(msg, isErr) {
  const el = document.getElementById('toast');
  el.textContent = msg; el.style.display = 'block';
  el.style.borderColor = isErr ? 'var(--bad)' : 'var(--ok)';
  clearTimeout(el._t); el._t = setTimeout(() => { el.style.display = 'none'; }, 3500);
}
async function postAction(payload) {
  const headers = { 'Content-Type': 'application/json' };
  if (tokenParam) headers['Authorization'] = 'Bearer ' + tokenParam;
  const res = await fetch('/api/actions', { method: 'POST', headers, body: JSON.stringify(payload) });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || 'action failed');
  toast('Action succeeded');
  await refresh();
}
function renderTelemetryError(msg) {
  if (state.metrics) return;
  const el = document.getElementById('view-telemetry');
  if (el) {
    el.innerHTML = `<div class="card"><div class="card-title">Telemetry Unavailable</div><div class="muted">${esc(msg)}</div></div>`;
  }
}
function refresh() {
  const headers = tokenParam ? { 'Authorization': 'Bearer ' + tokenParam } : {};
  const dPromise = fetch('/api/dashboard', { headers })
    .then(async res => { if (res.ok) { state.data = await res.json(); render(); } })
    .catch(() => {});
  fetch('/api/metrics', { headers })
    .then(async res => {
      if (res.ok) { state.metrics = await res.json(); renderTelemetry(state.metrics); }
      else { renderTelemetryError(`Failed to load telemetry (HTTP ${res.status}).`); }
    })
    .catch(() => renderTelemetryError('Failed to load telemetry.'));
  return dPromise;
}
function ungroupedNeeds(d) {
  const h4Groups = d.h4_groups || [];
  const groupedH4Ids = new Set();
  for (const g of h4Groups) for (const id of (g.all_item_ids || g.item_ids || [])) groupedH4Ids.add(id);
  const items = (d.needs_me || []).filter(item => !(item.kind === 'hitl' && groupedH4Ids.has(item.id)));
  return { h4Groups, items };
}
function fmtTopProcs(adm) {
  const raw = (adm && Array.isArray(adm.top_processes) && adm.top_processes)
    || (adm && adm.readings && Array.isArray(adm.readings.top_processes) && adm.readings.top_processes)
    || [];
  const parts = [];
  for (const p of raw) {
    if (parts.length >= 3) break;
    if (!p || typeof p !== 'object' || typeof p.name !== 'string') continue;
    const name = p.name.trim();
    if (!name) continue;
    if (typeof p.cpu_pct === 'number' && Number.isFinite(p.cpu_pct)) {
      parts.push(`${name} (${Math.round(p.cpu_pct)}%)`);
    } else {
      parts.push(name);
    }
  }
  return parts.join(', ');
}
function renderFleet(d) {
  const f = d.fleet || {}, adm = f.admission || {}, c = f.counts || {};
  const slots = Object.entries(f.slots || {}).map(([k, v]) => `${k} ${v.used}/${v.limit}`).join(' · ');
  const pools = Object.entries(f.pools || {}).map(([k, p]) => `${k}:${p.health}`).join(' · ');
  const validStates = new Set(['ok', 'busy', 'throttled', 'paused']);
  let admState = (typeof adm.state === 'string' && validStates.has(adm.state)) ? adm.state : '';
  if (!admState) {
    if (!adm.admit || adm.level === 'paused') admState = 'paused';
    else if (adm.level === 'throttled' || (Array.isArray(adm.throttle_reasons) && adm.throttle_reasons.length)) admState = 'throttled';
    else if (adm.budget && adm.budget.busy === true) admState = 'busy';
    else admState = 'ok';
  }
  const topStr = (admState === 'paused' || admState === 'throttled') ? fmtTopProcs(adm) : '';
  let admBadge;
  if (admState === 'paused') {
    const why = [...(adm.reasons || [])];
    if (topStr) why.push(`top: ${topStr}`);
    admBadge = `<span class="badge bad">PAUSED${why.length ? ': ' + esc(why.join(' · ')) : ''}</span>`;
  } else if (admState === 'throttled') {
    const why = [...(adm.throttle_reasons || [])];
    if (topStr) why.push(`top: ${topStr}`);
    admBadge = `<span class="badge warn">THROTTLED${why.length ? ': ' + esc(why.join(' · ')) : ''}</span>`;
  } else if (admState === 'busy') {
    admBadge = '<span class="badge info">BUSY</span>';
  } else {
    admBadge = '<span class="badge ok">ADMIT</span>';
  }
  document.getElementById('fleet-strip').innerHTML =
    `${admBadge} <span>Slots: ${esc(slots || 'none')}</span>` +
    (pools ? ` <span>Pools: ${esc(pools)}</span>` : '') +
    ` <span>Running: ${c.running_agents || 0}</span>` +
    ` <span>Updated: ${esc(d.generated_at || '')}</span>`;
  const { h4Groups, items: ungroupedItems } = ungroupedNeeds(d);
  document.getElementById('cnt-needs').textContent = h4Groups.length + ungroupedItems.length;
  document.getElementById('cnt-issues').textContent = (d.issues || []).length;
  document.getElementById('cnt-ready').textContent = (d.ready_branches || []).length + (d.upgrades || []).length;
  document.getElementById('cnt-external').textContent = (d.waiting_external || []).length;
  const pendingArch = ((d.callbacks_pending || {}).drafts || []).length + ((d.callbacks_pending || {}).relay || []).length;
  document.getElementById('cnt-archive').textContent = (d.archive || []).length + pendingArch;
  document.getElementById('cnt-notices').textContent = (d.notices || []).length;
  document.getElementById('cnt-ops-recovery').textContent = (d.ops_recovery || []).length;
}
function hitlKindMeta(item) {
  const p = item.payload || {};
  const o = item.origin || {};
  const pk = p.kind || '';
  if (pk === 'telemetry_proposal' || (o.kind === 'record' && o.record_kind === 'telemetry_cluster')) return { key: 'telemetry_proposal', label: '遥测提案', cls: 'telemetry' };
  if (pk === 'stop_gate') return { key: 'stop_gate', label: '停靠决策', cls: 'gate' };
  if (pk === 'evolve_proposal' || o.kind === 'evolve') return { key: 'evolve_proposal', label: '演进提案', cls: 'h4' };
  if (pk === 'failure_escalation' || o.record_kind === 'failure_triage') return { key: 'failure_escalation', label: '故障升级', cls: 'gate' };
  if (p.subtype === 'cleanup_plan' || o.record_kind === 'branch_cleanup') return { key: 'cleanup_plan', label: '清理确认', cls: 'gate' };
  if (p.subtype === 'denial_summary' || (pk === 'hard_gate' && !item.hard_gate)) return { key: 'denial_summary', label: '拒绝汇总', cls: '' };
  if (pk === 'work_item_triage' || (o.kind === 'record' && o.record_kind === 'work_item' && !item.hard_gate)) return { key: 'work_item_triage', label: '需求分拣', cls: '' };
  if (pk === 'h4_branch_ready' || item.gate === 'H4') return { key: 'h4_branch_ready', label: '交付验收', cls: 'h4' };
  if (pk === 'h6_run_question' || item.gate === 'H6') return { key: 'h6_run_question', label: '运行中断', cls: '' };
  if (pk === 'repro_notice' || item.gate === 'H1') return { key: 'repro_notice', label: '未复现', cls: '' };
  if (pk === 'hard_gate' || item.hard_gate || item.gate === 'GATE' || item.gate === 'delete') return { key: 'hard_gate', label: '受限硬门', cls: 'gate' };
  return { key: pk || 'generic', label: item.hitl_type || '待决策', cls: '' };
}
function hitlChoiceLabel(ch, p) {
  const ce = p && p.choice_effects && p.choice_effects[ch];
  if (ce && ce.label) return ce.label;
  return ({
    accept: '接受', decline: '拒绝', defer: '推迟', needs_info: '待补充', duplicate: '重复',
    rework: '返工', 'do not': '不要绕过', noted: '知道了', 'keep waiting': '知道了，先留着',
    'continue anyway': '忽略等待，直接继续', cancel: '取消等待',
    'keep folder': '保留目录', 'save and remove': '保存后删除目录', 'answer and continue': '回答并继续',
    approve: '批准', reject: '拒绝',
  })[ch] || ch;
}
function renderHitlPayload(item) {
  const p = item.payload || null;
  const o = item.origin || {};
  const rows = [];
  const kv = (k, v, mono) => {
    if (v == null || v === '') return;
    rows.push(`<div class="hitl-kv"><span class="hitl-k">${esc(k)}</span><span${mono ? ' class="mono"' : ''}>${esc(v)}</span></div>`);
  };
  if (p && p.kind === 'telemetry_proposal') {
    kv('聚类键', p.cluster_key, true);
    kv('信号类型', [p.signal_kind, p.component].filter(Boolean).join(' / '), true);
    kv('目标仓库', (p.repos && p.repos.length ? p.repos.join(', ') : p.target_repo) || '-', true);
    kv('统计', `${p.signal_count ?? (p.members || []).length} 条信号 · ${p.total_events ?? '-'} 次事件`);
    if (Array.isArray(p.hosts) && p.hosts.length) kv('来源宿主', p.hosts.join(', '));
    const mems = Array.isArray(p.members) ? p.members : [];
    const memHtml = mems.length
      ? `<ul class="hitl-members">${mems.map(m => `<li><code>${esc(m.label || m.id || m.ref || '')}</code>${m.events != null ? ` <span class="badge">${esc(m.events)} 次</span>` : ''} ${esc(m.title || '')}${m.ref ? ` <span class="muted">(${esc(m.ref)})</span>` : ''}</li>`).join('')}</ul>`
      : '';
    return `<div class="hitl-box">${rows.join('')}${memHtml}</div>`;
  }
  if (p && p.kind === 'work_item_triage') {
    kv('工作项', p.work_item_ref, true);
    if (p.suggestion_label || p.suggestion) kv('预处理建议', [p.suggestion_label || p.suggestion, p.priority].filter(Boolean).join(' '));
    if (p.reason) kv('理由', p.reason);
    if (p.summary) kv('摘要', p.summary);
    if (p.duplicate_of) kv('重复于', p.duplicate_of, true);
    if (Array.isArray(p.questions) && p.questions.length) {
      rows.push(`<div class="hitl-kv"><span class="hitl-k">待你回答</span><ol class="hitl-members" style="margin-top:0">${p.questions.map(q => `<li>${esc(q)}</li>`).join('')}</ol></div>`);
    }
    return `<div class="hitl-box">${rows.join('')}</div>`;
  }
  if (p && p.kind === 'h4_branch_ready') {
    kv('分支', [p.repo, p.branch].filter(Boolean).join(' · ') + (p.base ? ` → ${p.base}` : ''), true);
    if (p.failure_code) kv('异常', p.failure_code + (p.failure_detail ? ` · ${p.failure_detail}` : ''));
    if (p.folder_state) kv('目录状态', p.folder_state);
    if (p.post_merge_sha) kv('已合入提交', p.post_merge_sha, true);
    if (Array.isArray(p.safety_paths) && p.safety_paths.length) kv('安全路径', p.safety_paths.join(', '), true);
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  if (p && p.kind === 'h6_run_question') {
    if (p.subtype === 'environment') {
      kv('环境目标', p.target_label || p.scope, true);
      kv('原因', p.cause);
      kv('起始时间', p.since);
      kv('连续失败', p.failure_count != null ? `${p.failure_count} 次` : '');
    } else {
      kv('运行编号', p.run_id, true);
      kv('错误码', p.code, true);
      if (p.failure_count) kv('连续失败', `${p.failure_count} 次`);
      if (p.branch) kv('分支', p.branch, true);
      if (p.worktree) kv('目录', p.worktree, true);
    }
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  if (p && p.kind === 'hard_gate') {
    if (p.subtype === 'cleanup_plan') {
      kv('清单编号', p.plan_id, true);
      kv('范围', `${p.branch_count || 0} 个分支 · ${p.worktree_count || 0} 个工作树（保留最近 ${p.idle_days ?? '-'} 天）`);
      const items = Array.isArray(p.items) ? p.items : [];
      const listHtml = items.length ? `<ul class="hitl-members">${items.map(it => `<li><code>${esc(it.repo)}</code> · ${esc(it.branch || it.worktree)}</li>`).join('')}</ul>` : '';
      return `<div class="hitl-box">${rows.join('')}${listHtml}</div>`;
    }
    const dens = Array.isArray(p.denials) ? p.denials : [];
    kv('被拒次数', p.denial_count != null ? `${p.denial_count}` : `${dens.length}`);
    if (Array.isArray(p.days) && p.days.length) kv('日期', p.days.join(', '));
    const listHtml = dens.length ? `<ul class="hitl-members">${dens.map(d => `<li><code>${esc(d.tool || '?')}</code> ${esc([d.class, d.source, d.command_prefix && '命令前缀 ' + d.command_prefix, d.path_class && '路径 ' + d.path_class, d.kind].filter(Boolean).join(' · '))}</li>`).join('')}</ul>` : '';
    return `<div class="hitl-box">${rows.join('')}${listHtml}</div>`;
  }
  if (p && p.kind === 'stop_gate') {
    kv('停靠门', p.gate, true);
    kv('工作项', p.work_item_ref, true);
    if (p.summary) kv('说明', p.summary);
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  if (p && p.kind === 'evolve_proposal') {
    kv('提案编号', p.proposal_id, true);
    kv('风险等级', p.risk_tier, true);
    if (p.evidence_summary) kv('依据', p.evidence_summary);
    if (Array.isArray(p.safety_paths) && p.safety_paths.length) kv('安全路径', p.safety_paths.join(', '), true);
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  if (p && p.kind === 'failure_escalation') {
    kv('工作项', p.work_item_ref, true);
    kv('错误码', p.error_code, true);
    if (p.reason) kv('原因', p.reason);
    if (p.question) kv('待你决定', p.question);
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  if (p && p.kind === 'repro_notice') {
    kv('工作项', p.work_item_ref, true);
    kv('运行编号', p.run_id, true);
    if (p.reason) kv('未复现原因', p.reason);
    return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
  }
  // Legacy / unknown type fallback: show origin metadata + body text so nothing is lost.
  if (o.record_kind === 'telemetry_cluster') {
    kv('聚类键', o.cluster_key, true);
    kv('目标仓库', o.target_repo, true);
    if (Array.isArray(o.member_ids) && o.member_ids.length) kv('成员数', `${o.member_ids.length} 条信号`);
  }
  if (item.body) {
    return `<div class="hitl-box">${rows.join('')}<pre class="hitl-body">${esc(item.body)}</pre></div>`;
  }
  return rows.length ? `<div class="hitl-box">${rows.join('')}</div>` : '';
}
function renderNeeds(d) {
  const el = document.getElementById('view-needs');
  const { h4Groups, items } = ungroupedNeeds(d);
  if (!h4Groups.length && !items.length) { el.innerHTML = '<div class="card muted">Nothing is waiting on you.</div>'; return; }
  const h4Html = h4Groups.map(g => {
    const root = g.root_work_item || {};
    const sum = g.summary || {};
    const title = root.title || g.group_key;
    const ref = root.ref || g.group_key;
    const testsBadge = sum.tests && sum.tests !== 'unknown'
      ? `<span class="badge ${sum.tests === 'pass' ? 'ok' : sum.tests === 'fail' ? 'bad' : 'warn'}">测试: ${esc(sum.tests)}</span>` : '';
    const revBadge = sum.review && sum.review !== 'unknown'
      ? `<span class="badge ${sum.review === 'pass' ? 'ok' : sum.review === 'fail' ? 'bad' : 'warn'}">评审: ${esc(sum.review)}</span>` : '';
    const dupBadge = sum.total_superseded > 0
      ? `<span class="badge">收拢 ${esc(sum.total_superseded)} 条旧卡</span>` : '';
    const acceptableCount = (g.items || []).filter(c => (c.choices || []).includes('accept')).length;
    const childrenHtml = (g.items || []).map(c => {
      const repoBranch = [((c.repos || []).join(', ')), c.branch].filter(Boolean).join(' · ') || '-';
      const choices = c.choices || [];
      const btns = choices.map(ch => {
        const cls = ch === 'rework' ? 'danger' : (ch === 'accept' ? 'primary' : '');
        const label = ch === 'accept' ? '接受' : (ch === 'rework' ? '返工' : ch);
        return `<button class="${cls}" data-hitl-id="${esc(c.item_id)}" data-choice="${esc(ch)}">${esc(label)}</button>`;
      }).join('');
      const noteInput = choices.includes('rework')
        ? `<input data-note placeholder="返工说明..." style="width:180px;margin-top:0">` : '';
      return `<div class="run-row" data-card-id="${esc(c.item_id)}">` +
        `<div><strong>${esc(c.work_item_ref || c.item_id)}</strong> · ${esc(c.work_item_title || c.title)} ` +
        `<span class="muted">${esc(repoBranch)}</span> ` +
        `<span class="badge">${esc(c.item_id)}</span></div>` +
        `<div class="row">${noteInput}${btns}</div></div>`;
    }).join('');
    const acceptAllBtn = acceptableCount > 0
      ? `<button class="primary" data-h4-group="${esc(g.group_key)}" data-choice="accept">全部接受 (${esc(acceptableCount)})</button>`
      : '';
    return `<div class="card" data-group-key="${esc(g.group_key)}">` +
      `<div class="row between"><div class="card-title">${esc(ref)} · ${esc(title)}</div>` +
      `<div class="row"><span class="badge ok">交付验收 · ${esc(sum.total_active || (g.items || []).length)} 项</span>${testsBadge}${revBadge}${dupBadge}</div></div>` +
      (acceptAllBtn ? `<div class="row" style="margin-top:8px">${acceptAllBtn}</div>` : '') +
      `<details style="margin-top:8px"><summary class="muted">子交付明细 (${esc((g.items || []).length)})</summary>${childrenHtml}</details></div>`;
  }).join('');
  const restHtml = items.map(item => {
    if (item.kind === 'issue_gate') {
      return `<div class="card"><div class="row between"><div class="card-title">${esc(item.ref)} · ${esc(item.title)}</div>` +
        `<span class="badge warn">${esc(item.gate)}</span></div>` +
        `<div class="muted">Stage: ${esc(item.stage)} · Remaining AC: ${esc((item.remaining_ac || []).join(', ') || 'none')}</div></div>`;
    }
    const km = hitlKindMeta(item);
    const p = item.payload || null;
    const detailHtml = renderHitlPayload(item);
    const hasStructured = detailHtml.includes('class="hitl-box"') && !detailHtml.includes('class="hitl-body"');
    const rawBodyHtml = p && hasStructured && item.body
      ? `<details style="margin-top:6px"><summary class="muted">查看原文</summary><pre class="hitl-body">${esc(item.body)}</pre></details>`
      : '';
    const isEvolveOrigin = km.key === 'evolve_proposal' && (item.origin || {}).kind === 'evolve';
    const visibleChoices = isEvolveOrigin
      ? (item.choices || []).filter(ch => ch === 'approve' || ch === 'reject')
      : (item.choices || []);
    const effects = (p && p.choice_effects) || null;
    const effectsHtml = effects && visibleChoices.length
      ? `<div class="hitl-effects">${visibleChoices.filter(ch => effects[ch]).map(ch => {
          const ef = effects[ch];
          return `<div class="hitl-effect-row${ef.reversible === false ? ' irrev' : ''}"><strong>${esc(ef.label || hitlChoiceLabel(ch, p))}</strong>：${esc(ef.effect || '')}${ef.reversible === false ? ' <span class="badge bad">不可撤销</span>' : ''}</div>`;
        }).join('')}</div>`
      : '';
    const qs = (item.outcome && item.outcome.needs) || [];
    const choiceLabel = {
      'answer and continue': '回答并继续',
      'save and remove': '保存后删除目录',
      'keep folder': '保留目录',
      'keep waiting': '知道了，先留着',
    };
    const cleanOpt = o => String(o || '').replace(/\s*[（(]推荐[）)]\s*$/, '');
    if (qs.length > 0) {
      const displayTitle = [item.work_item_ref, item.work_item_title].filter(Boolean).join(' · ') || item.title;
      const summaryHtml = item.outcome && item.outcome.summary
        ? `<div class="q-ctx"><strong>背景：</strong>${esc(item.outcome.summary)}</div>` : '';
      const qHtml = qs.map((q, idx) => {
        const qid = q.id || ('q' + (idx + 1));
        const opts = q.options || q.choices || [];
        const whyHtml = q.why ? `<div class="q-why muted">${esc(q.why)}</div>` : '';
        let ctrl = '';
        if (opts.length) {
          const radios = opts.map(o => {
            const cleaned = cleanOpt(o);
            const isRec = o === q.recommended || cleaned !== String(o || '');
            return `<label class="q-opt"><input type="radio" name="q-${esc(item.id)}-${esc(qid)}" data-qid="${esc(qid)}" value="${esc(o)}"${o === q.recommended ? ' checked' : ''}><span>${esc(cleaned)}</span>${isRec ? '<span class="badge ok">推荐</span>' : ''}</label>`;
          }).join('');
          ctrl = `<div class="q-opts">${radios}</div>` +
            `<input class="q-custom" data-qid-custom="${esc(qid)}" placeholder="自定义回答（填写此项将覆盖上面选项）...">`;
        } else {
          ctrl = `<input data-qid="${esc(qid)}" placeholder="写下你的回答...">`;
        }
        return `<div class="q-block"><div><strong>${idx + 1}. ${esc(q.question || q.prompt || '')}</strong></div>${whyHtml}${ctrl}</div>`;
      }).join('');
      const ordered = (item.choices || []).slice().sort((a, b) => (a === 'answer and continue' ? -1 : b === 'answer and continue' ? 1 : 0));
      const choices = ordered.map(ch => {
        const cls = ch === 'answer and continue' ? 'primary' : '';
        return `<button class="${cls}" data-hitl-id="${esc(item.id)}" data-choice="${esc(ch)}">${esc(choiceLabel[ch] || hitlChoiceLabel(ch, p))}</button>`;
      }).join(' ');
      const metaBadges = [
        `<span class="badge hitl-kind ${km.cls}">${esc(km.label)}</span>`,
        `<span class="badge">${esc(item.id)}</span>`,
        item.branch ? `<span class="badge"><code>${esc(item.branch)}</code></span>` : '',
        `<span class="badge warn">待回答 · ${qs.length} 题</span>`,
      ].filter(Boolean).join('');
      return `<div class="card" data-card-id="${esc(item.id)}" data-hitl-kind="${esc(km.key)}">` +
        `<div class="row between"><div class="card-title">${esc(displayTitle)}</div>` +
        `<div class="row">${metaBadges}</div></div>` +
        `${summaryHtml}${qHtml}${effectsHtml}<input data-note placeholder="补充说明（可选）..." style="margin-top:8px"><div class="row" style="margin-top:8px">${choices}</div></div>`;
    }
    const propId = isEvolveOrigin ? ((p && p.proposal_id) || (item.origin || {}).ref || '') : '';
    const choices = isEvolveOrigin
      ? visibleChoices.map(ch => {
          const ef = effects && effects[ch];
          const cls = ch === 'approve' ? 'primary' : 'danger';
          const act = ch === 'approve' ? 'evolve_approve' : 'evolve_reject';
          const lbl = hitlChoiceLabel(ch, p);
          const titleAttr = ef && ef.effect ? ` title="${esc(ef.effect)}"` : '';
          return `<button class="${cls}" data-evolve="${act}" data-id="${esc(propId)}"${titleAttr}>${esc(lbl)}</button>`;
        }).join(' ')
      : visibleChoices.map(ch => {
          const ef = effects && effects[ch];
          const cls = ch === item.recommended ? 'primary' : (ef && ef.reversible === false ? 'danger' : '');
          const lbl = hitlChoiceLabel(ch, p);
          const titleAttr = ef && ef.effect ? ` title="${esc(ef.effect)}"` : '';
          return `<button class="${cls}" data-hitl-id="${esc(item.id)}" data-choice="${esc(ch)}"${titleAttr}>${esc(lbl)}</button>`;
        }).join(' ');
    return `<div class="card" data-card-id="${esc(item.id)}" data-hitl-kind="${esc(km.key)}">` +
      `<div class="row between"><div class="card-title"><span class="badge hitl-kind ${km.cls}">${esc(km.label)}</span> ${esc(item.id)} · ${esc(item.title)}</div>` +
      `<span class="badge ${item.urgency === 'blocking' ? 'bad' : 'warn'}">${esc(item.urgency)}</span></div>` +
      `<div class="hitl-meta"><span>${esc(item.hitl_type)}</span>${item.gate ? `<span>门控 ${esc(item.gate)}</span>` : ''}${item.recommended ? `<span>推荐: ${esc(hitlChoiceLabel(item.recommended, p))}</span>` : ''}</div>` +
      `${detailHtml}${rawBodyHtml}${effectsHtml}` +
      `<input data-note placeholder="可选备注 (--text)..." style="margin-top:8px"><div class="row" style="margin-top:8px">${choices}</div></div>`;
  }).join('');
  el.innerHTML = h4Html + restHtml;
}
function renderOpenLinks(links) {
  return (links || []).map(l => {
    if (l.url && /^https?:\/\//i.test(String(l.url))) {
      return `<a class="btn" href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.label || 'Open')}</a>`;
    }
    if (l.command) return `<button type="button" data-copy="${esc(l.command)}">${esc(l.label || 'Copy cmd')}</button>`;
    return '';
  }).join(' ');
}
function renderIssues(d) {
  const el = document.getElementById('view-issues');
  const items = d.issues || [];
  if (!items.length) { el.innerHTML = '<div class="card muted">No active work items or runs.</div>'; return; }
  el.innerHTML = items.map(it => {
    const runsHtml = (it.runs || []).map(r =>
      `<div class="run-row"><div><code>${esc(r.run_id)}</code> <span class="badge">${esc(r.status)}</span> ` +
      `<span class="muted">${esc(r.host || '-')} · ${esc(r.branch || '-')}</span></div>` +
      `<div class="row">${renderOpenLinks(r.open)}` +
      (r.status === 'running' ? `<button class="danger" data-run-stop="${esc(r.run_id)}">Stop</button>` : '') +
      (['manual', 'failed'].includes(r.status) ? `<button data-run-retry="${esc(r.run_id)}">Retry</button>` : '') +
      `</div></div>`
    ).join('');
    return `<div class="card"><div class="row between"><div class="card-title">${esc(it.ref)} · ${esc(it.title)}</div>` +
      `<span class="badge">${esc(it.stage)}</span></div>` +
      `<div class="muted">Remaining AC: ${esc((it.remaining_ac || []).join(', ') || 'none')}</div>${runsHtml}</div>`;
  }).join('');
}
function renderReady(d) {
  const el = document.getElementById('view-ready');
  const ready = (d.ready_branches || []).map(r =>
    `<div class="card"><div class="row between"><div class="card-title">Branch ready: ${esc(r.branch || r.run_id)}</div>` +
    `<span class="badge ok">${esc(r.host || '-')}</span></div>` +
    `<div class="row" style="margin-top:6px">${renderOpenLinks(r.open)}</div></div>`
  ).join('');
  const ups = (d.upgrades || []).map(u => {
    const btns = u.status === 'pending'
      ? `<button class="primary" data-evolve="evolve_approve" data-id="${esc(u.id)}">Approve</button>` +
        `<button class="danger" data-evolve="evolve_reject" data-id="${esc(u.id)}">Reject</button>`
      : (['applied', 'auto_applied'].includes(u.status) ? `<button data-evolve="evolve_rollback" data-id="${esc(u.id)}">Rollback</button>` : '');
    return `<div class="card"><div class="row between"><div class="card-title">${esc(u.title)}</div>` +
      `<span class="badge">${esc(u.status)}</span></div>` +
      `<div class="row" style="margin-top:6px">${btns}</div></div>`;
  }).join('');
  el.innerHTML = (ready || '') + (ups || '') || '<div class="card muted">No ready branches or upgrades.</div>';
}
function renderExternal(d) {
  const el = document.getElementById('view-external');
  if (!el) return;
  const items = d.waiting_external || [];
  if (!items.length) { el.innerHTML = '<div class="card muted">No items waiting on external replies.</div>'; return; }
  el.innerHTML = items.map(w => {
    const owner = `${w.owner_kind || '-'}:${w.owner_id || '-'}`;
    const group = w.group_id ? ` · group ${esc(w.group_id)} (${esc(w.fan_in_mode || 'all')})` : '';
    const deadline = w.deadline_at ? ` · deadline: ${esc(w.deadline_at)} (${esc(w.deadline_action || 'hitl')})` : '';
    const nudge = w.nudge_at ? ` · nudge: ${esc(w.nudge_at)}${w.nudge_sent_at ? ' (sent)' : ''}` : '';
    return `<div class="card"><div class="row between"><div class="card-title">${esc(w.wait_id)} · ${esc(w.channel)}:${esc(w.target_ref || '-')}</div>` +
      `<span class="badge warn">${esc(w.status || 'pending')}</span></div>` +
      `<div class="muted">Owner: ${esc(owner)}${group} · token: <code>${esc(w.correlation_token || '-')}</code>${nudge}${deadline}</div></div>`;
  }).join('');
}
function renderArchive(d) {
  const el = document.getElementById('view-archive');
  const pending = d.callbacks_pending || {};
  const drafts = pending.drafts || [];
  const relays = pending.relay || [];
  const items = d.archive || [];
  const pendingHtml = [...drafts.map(dr =>
    `<div class="card"><div class="row between"><div class="card-title">Pending Draft · ${esc(dr.adapter)}:${esc(dr.target)}</div>` +
    `<span class="badge warn">${esc(dr.status || 'pending')}</span></div>` +
    `<div class="muted">${esc(dr.title || dr.id)} · G1:${dr.g1_clean ? 'ok' : 'blocked'} · G2:${dr.g2_allowed ? 'ok' : 'blocked'}</div>` +
    `<div class="muted"><code>delivery.py handoff send ${esc(dr.id)} --confirm --sha256 ${esc(dr.payload_sha256 || '')}</code></div></div>`
  ), ...relays.map(r =>
    `<div class="card"><div class="row between"><div class="card-title">Relay · ${esc(r.adapter)}:${esc(r.target)}</div>` +
    `<span class="badge ${r.status === 'failed' ? 'bad' : 'warn'}">${esc(r.status || 'pending')}</span></div>` +
    `<div class="muted">${esc(r.title || r.relay_id)} · mode: ${esc(r.mode || 'auto')}${r.error ? ' · ' + esc(r.error) : ''}</div></div>`
  )].join('');
  const archHtml = items.map(a => {
    const label = a.work_item_label || a.work_item_number || a.work_item_alias || a.work_item_id || a.archive_id;
    const cbs = (a.callbacks || []).map(c =>
      `<span class="badge ${c.status === 'sent' || c.status === 'executed' ? 'ok' : (c.status === 'failed' || c.status === 'blocked' ? 'bad' : 'warn')}">${esc(c.adapter || c.kind)}:${esc(c.status)}</span>`
    ).join(' ');
    const links = a.links || {};
    const linkHtml = (links.mr_urls || []).filter(u => /^https?:\/\//i.test(String(u))).map(u =>
      `<a class="btn" href="${esc(u)}" target="_blank" rel="noopener">MR</a>`
    ).join(' ');
    return `<div class="card"><div class="row between"><div class="card-title">${esc(label)}${a.title ? ' · ' + esc(a.title) : ''}</div>` +
      `<span class="badge ok">${esc(a.event)}</span></div>` +
      `<div class="muted">Source: ${esc(a.source || '-')} · Requester: ${esc(a.requester || '-')} · At: ${esc(a.at || '')}</div>` +
      `<div>${esc(a.summary || '')}</div>` +
      (cbs || linkHtml ? `<div class="row" style="margin-top:6px">${cbs} ${linkHtml}</div>` : '') +
      `</div>`;
  }).join('');
  el.innerHTML = (pendingHtml + archHtml) || '<div class="card muted">No completed deliveries archived yet.</div>';
}
function renderNotices(d) {
  const el = document.getElementById('view-notices');
  const items = d.notices || [];
  el.innerHTML = items.length ? items.map(n =>
    `<div class="card muted"><strong>${esc(n.title)}</strong> · ${esc(n.hitl_type)} · ${esc(n.created_at || '')}</div>`
  ).join('') : '<div class="muted">No notices.</div>';
  const opsEl = document.getElementById('view-ops-recovery');
  if (opsEl) {
    const ops = d.ops_recovery || [];
    opsEl.innerHTML = ops.length ? ops.map(o => {
      const cnt = Number(o.count || 1);
      const parts = [];
      if (o.code) parts.push(`<strong>${esc(o.code)}</strong>`);
      if (o.title) parts.push(esc(o.title));
      if (cnt > 1) parts.push(`count=${esc(String(cnt))}`);
      if (o.action) parts.push(esc(o.action));
      return `<div class="card muted">${parts.join(' · ')}</div>`;
    }).join('') : '<div class="muted">No ops recovery items.</div>';
  }
}
function fmtMs(ms) {
  const v = Number(ms || 0);
  if (v >= 60000) return (v / 60000).toFixed(1) + 'm';
  if (v >= 1000) return (v / 1000).toFixed(1) + 's';
  return Math.round(v) + 'ms';
}
function fmtNum(n) {
  const v = Number(n || 0);
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return String(Math.round(v));
}
function fmtBytes(n) {
  if (n == null || isNaN(Number(n))) return '—';
  const v = Number(n);
  if (v >= 1024 ** 3) return (v / 1024 ** 3).toFixed(1) + ' GiB';
  if (v >= 1024 ** 2) return (v / 1024 ** 2).toFixed(1) + ' MiB';
  if (v >= 1024) return (v / 1024).toFixed(1) + ' KiB';
  return Math.round(v) + ' B';
}
function fmtRate(n) {
  if (n == null || isNaN(Number(n))) return '—';
  return fmtBytes(n) + '/s';
}
function renderSysmonCard(sm) {
  if (!sm) return `<div class="card"><div class="card-title">System Resources</div><div class="muted">System monitor plugin not installed or disabled.</div></div>`;
  if (sm.enabled === false) return `<div class="card"><div class="card-title">System Resources</div><div class="muted">System monitoring disabled.</div></div>`;
  const h = sm.host || {};
  const adm = sm.admission || {};
  const attr = sm.attribution || {};
  const salerts = sm.anomalies || [];
  const admBadge = adm.admit === false
    ? `<span class="badge bad">admission PAUSE</span>`
    : (adm.admit === true ? `<span class="badge ok">admission admit</span>` : `<span class="badge">admission —</span>`);
  const pressureCls = h.pressure === 'critical' ? 'bad' : (h.pressure === 'warning' ? 'warn' : 'ok');
  const pressureBadge = h.pressure ? `<span class="badge ${pressureCls}">${esc(h.pressure)}</span>` : '<span class="muted">—</span>';
  const rows = [];
  const lr = attr.loome_runs || {};
  const ah = attr.agent_hosts || {};
  const ex = attr.external_interferers || {};
  const orp = attr.orphans || [];
  rows.push(`<tr><td>loome runs</td><td class="num">${esc(lr.process_count || 0)}</td><td class="num">${fmtBytes(lr.total_rss_bytes || 0)}</td><td class="num">${esc(lr.total_cpu_pct || 0)}%</td></tr>`);
  rows.push(`<tr><td>agent hosts</td><td class="num">${esc(ah.process_count || 0)}</td><td class="num">${fmtBytes(ah.total_rss_bytes || 0)}</td><td class="num">${esc(ah.total_cpu_pct || 0)}%</td></tr>`);
  (ex.items || []).slice(0, 4).forEach(it => {
    rows.push(`<tr><td><code>${esc(it.name)}</code></td><td class="num">${esc(it.process_count || 0)}</td><td class="num">${fmtBytes(it.rss_bytes || 0)}</td><td class="num">${esc(it.cpu_pct || 0)}%</td></tr>`);
  });
  const orphanLine = orp.length
    ? `<div class="muted tel-quota"><span class="badge warn">${orp.length} orphan(s)</span> ${orp.slice(0, 3).map(o => esc(o.name)).join(', ')}</div>`
    : '';
  const alertLine = salerts.length
    ? `<div class="row tel-quota">${salerts.map(a => `<span class="badge ${a.severity === 'critical' ? 'bad' : 'warn'}" title="${esc(a.summary || '')}">${esc(a.code)}</span>`).join('')}</div>`
    : '';
  const loadStr = [h.load_1m, h.load_5m, h.load_15m].filter(v => v != null).map(v => Number(v).toFixed(2)).join(' / ') || '—';
  return `<div class="card"><div class="card-title">System Resources ${admBadge} <span class="muted">· ${esc(sm.active_run_count || 0)} active run(s)</span></div>` +
    `<div class="row tel-row">` +
    `<span>Load: <strong>${esc(loadStr)}</strong></span>` +
    `<span>CPU: <strong>${h.cpu_user_pct != null ? esc(h.cpu_user_pct) + '%u/' + esc(h.cpu_sys_pct) + '%s' : '—'}</strong></span>` +
    `<span>RAM: <strong>${h.ram_used_pct != null ? esc(h.ram_used_pct) + '%' : '—'}</strong> ${pressureBadge}</span>` +
    `<span>Comp/Swap: <strong>${fmtBytes(h.compressed_bytes)}</strong> / <strong>${fmtBytes(h.swap_used_bytes)}</strong></span>` +
    `</div>` +
    `<div class="row tel-row tel-quota">` +
    `<span>Disk free: <strong>${fmtBytes(h.disk_free_bytes)}</strong></span>` +
    `<span>R/W: <strong>${fmtRate(h.disk_read_bps)}</strong> / <strong>${fmtRate(h.disk_write_bps)}</strong></span>` +
    `</div>` +
    `<table class="tel-table"><thead><tr><th>Owner</th><th class="num">Procs</th><th class="num">RSS</th><th class="num">CPU</th></tr></thead><tbody>${rows.join('')}</tbody></table>` +
    orphanLine + alertLine +
    `</div>`;
}
function renderTelemetry(m) {
  const el = document.getElementById('view-telemetry');
  const alerts = (m && m.anomalies) || [];
  const sysAlerts = (m && m.sysmon && m.sysmon.anomalies) || [];
  document.getElementById('cnt-alerts').textContent = alerts.length + sysAlerts.length;
  if (!m) { el.innerHTML = '<div class="card muted">Telemetry loading…</div>'; return; }
  const sysmonHtml = renderSysmonCard(m.sysmon);
  if (m.consent_disabled) {
    const reason = m.disabled_reason || 'Transcript telemetry is disabled by privacy settings.';
    const disabledCard = `<div class="card"><div class="card-title">Token Rate &amp; Cache</div><div class="muted">${esc(reason)}</div></div>`;
    el.innerHTML = `<div class="tel-grid">${disabledCard}${sysmonHtml}</div>`;
    return;
  }
  const dur = m.durations_ms || {}, sh = dur.shares || {};
  const tok = m.tokens || {}, tpm = m.tpm || {};
  const quotaPools = ((m.quota || {}).pools) || {};
  const durHtml = `<div class="card"><div class="card-title">Duration Breakdown (${esc(m.window_minutes)}m window)</div>` +
    `<div class="row tel-row">` +
    `<span>API: <strong>${fmtMs(dur.api_ms)}</strong> (${Math.round((sh.api || 0) * 100)}%)</span>` +
    `<span>Tool: <strong>${fmtMs(dur.tool_ms)}</strong> (${Math.round((sh.tool || 0) * 100)}%)</span>` +
    `<span>Hook: <strong>${fmtMs(dur.hook_ms)}</strong> (${Math.round((sh.hook || 0) * 100)}%)</span>` +
    `<span>Human wait: <strong>${fmtMs(dur.human_wait_ms)}</strong> (${Math.round((sh.human_wait || 0) * 100)}%)</span>` +
    `</div></div>`;
  const tpmHtml = `<div class="card"><div class="card-title">Token Rate &amp; Cache</div>` +
    `<div class="row tel-row">` +
    `<span>1m TPM: <strong>${fmtNum(tpm.window_1m)}</strong></span>` +
    `<span>5m avg TPM: <strong>${fmtNum(tpm.window_5m)}</strong></span>` +
    `<span>Cache hit: <strong>${Math.round((tok.cache_hit_rate || 0) * 1000) / 10}%</strong></span>` +
    `<span>Total tokens: <strong>${fmtNum(tok.total)}</strong></span>` +
    `</div>` +
    (Object.keys(quotaPools).length
      ? `<div class="muted tel-quota">Quota: ` + Object.entries(quotaPools).map(([pid, wins]) =>
          `${esc(pid)} [` + Object.entries(wins).map(([w, info]) =>
            `${esc(w)} ${(info && info.remaining_fraction != null) ? Math.round(info.remaining_fraction * 100) + '%' : '—'}`
          ).join(', ') + `]`).join(' · ') + `</div>`
      : '') +
    `</div>`;
  const alertHtml = alerts.length
    ? alerts.map(a => `<div class="run-row"><div><strong>${esc(a.host)}</strong> <code>${esc(a.session_id)}</code>` +
        ` <span class="muted">${esc(a.model || '-')} · ctx ${fmtNum(a.max_context_tokens)} · max API ${fmtMs(a.max_api_ms)} · serial ${esc(a.serial_single_tool_streak)}</span></div>` +
        `<div class="row">${(a.flags || []).map(f => `<span class="badge bad">${esc(f)}</span>`).join('')}</div></div>`).join('')
    : '<div class="muted">No active session anomalies.</div>';
  const anomaliesCard = `<div class="card"><div class="card-title">Active Session Alerts (${alerts.length})</div>${alertHtml}</div>`;
  const models = m.models || [];
  const modelsHtml = models.length
    ? `<table class="tel-table"><thead><tr>` +
      `<th>Host</th><th>Model</th><th class="num">Calls</th>` +
      `<th class="num">tok/s</th><th class="num">p50</th><th class="num">p95</th>` +
      `<th class="num">Cache %</th><th class="num">Output</th></tr></thead><tbody>` +
      models.map(r => `<tr><td>${esc(r.host)}</td><td><code>${esc(r.model)}</code></td>` +
        `<td class="num">${esc(r.calls)}</td><td class="num">${esc(r.tok_s)}</td>` +
        `<td class="num">${fmtMs(r.p50_latency_ms)}</td><td class="num">${fmtMs(r.p95_latency_ms)}</td>` +
        `<td class="num">${Math.round((r.cache_hit_rate || 0) * 1000) / 10}%</td>` +
        `<td class="num">${fmtNum(r.output_tokens)}</td></tr>`).join('') +
      `</tbody></table>`
    : '<div class="muted">No model calls in window.</div>';
  const modelsCard = `<div class="card"><div class="card-title">Models</div>${modelsHtml}</div>`;
  el.innerHTML = anomaliesCard + durHtml + `<div class="tel-grid">${tpmHtml}${sysmonHtml}</div>` + modelsCard;
}
function render() {
  if (!state.data) return;
  renderFleet(state.data); renderNeeds(state.data); renderIssues(state.data);
  renderReady(state.data); renderExternal(state.data); renderArchive(state.data); renderNotices(state.data);
}
document.querySelectorAll('.tab').forEach(btn => btn.addEventListener('click', () => {
  state.tab = btn.dataset.tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b === btn));
  document.getElementById('view-needs').hidden = state.tab !== 'needs';
  document.getElementById('view-issues').hidden = state.tab !== 'issues';
  document.getElementById('view-ready').hidden = state.tab !== 'ready';
  document.getElementById('view-external').hidden = state.tab !== 'external';
  document.getElementById('view-archive').hidden = state.tab !== 'archive';
  document.getElementById('view-telemetry').hidden = state.tab !== 'telemetry';
}));
document.getElementById('btn-refresh').addEventListener('click', refresh);
document.getElementById('btn-theme').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme');
  const next = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  localStorage.setItem('loome_theme', next);
});
const savedTheme = localStorage.getItem('loome_theme');
if (savedTheme) document.documentElement.setAttribute('data-theme', savedTheme);
document.addEventListener('change', ev => {
  const t = ev.target;
  if (t && t.matches && t.matches('input[type="radio"][data-qid]')) {
    const card = t.closest('[data-card-id]');
    if (!card) return;
    card.querySelectorAll('[data-qid-custom]').forEach(inp => {
      if (inp.dataset.qidCustom === t.dataset.qid) inp.value = '';
    });
  }
});
document.addEventListener('input', ev => {
  const t = ev.target;
  if (t && t.dataset && t.dataset.qidCustom && t.value.trim()) {
    const card = t.closest('[data-card-id]');
    if (!card) return;
    card.querySelectorAll('input[type="radio"][data-qid]').forEach(r => {
      if (r.dataset.qid === t.dataset.qidCustom) r.checked = false;
    });
  }
});
document.addEventListener('click', async ev => {
  const t = ev.target;
  try {
    if (t.dataset.copy) {
      await navigator.clipboard.writeText(t.dataset.copy); toast('Copied: ' + t.dataset.copy);
    } else if (t.dataset.h4Group) {
      t.disabled = true;
      try {
        await postAction({ action: 'hitl_answer_group', group_key: t.dataset.h4Group, choice: t.dataset.choice });
      } finally {
        t.disabled = false;
      }
    } else if (t.dataset.hitlId) {
      const card = t.closest('[data-card-id]');
      const choice = t.dataset.choice;
      const answers = {};
      if (choice === 'answer and continue') {
        card.querySelectorAll('[data-qid]').forEach(inp => {
          if (inp.type === 'radio') {
            if (inp.checked && (inp.value || '').trim()) answers[inp.dataset.qid] = inp.value.trim();
            return;
          }
          const val = (inp.value || '').trim();
          if (val) answers[inp.dataset.qid] = val;
        });
        card.querySelectorAll('[data-qid-custom]').forEach(inp => {
          const val = (inp.value || '').trim();
          if (val) answers[inp.dataset.qidCustom] = val;
        });
      }
      const noteEl = card.querySelector('[data-note]');
      const note = noteEl ? noteEl.value.trim() : '';
      const payload = { action: 'hitl_answer', item_id: t.dataset.hitlId, choice };
      if (Object.keys(answers).length) payload.answers = answers;
      if (note) payload.text = note;
      await postAction(payload);
    } else if (t.dataset.runStop) {
      await postAction({ action: 'run_stop', run_id: t.dataset.runStop });
    } else if (t.dataset.runRetry) {
      await postAction({ action: 'run_retry', run_id: t.dataset.runRetry });
    } else if (t.dataset.evolve) {
      const payload = { action: t.dataset.evolve, proposal_id: t.dataset.id };
      if (t.dataset.evolve === 'evolve_reject') {
        const card = t.closest('[data-card-id]');
        const noteEl = card && card.querySelector('[data-note]');
        const reason = noteEl ? noteEl.value.trim() : '';
        if (reason) payload.reason = reason;
      }
      await postAction(payload);
    }
  } catch (err) { toast(err.message, true); }
});
const es = new EventSource(withToken('/api/events'));
es.onopen = () => document.getElementById('sse-dot').classList.add('live');
es.onerror = () => document.getElementById('sse-dot').classList.remove('live');
es.addEventListener('dashboard', ev => {
  try { state.data = JSON.parse(ev.data); render(); } catch (_) {}
});
es.addEventListener('metrics', ev => {
  try { state.metrics = JSON.parse(ev.data); renderTelemetry(state.metrics); } catch (_) {}
});
renderTelemetry(state.metrics);
refresh();
</script>
</body>
</html>
"""


class WorkbenchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        state_root: Path,
        db: Any = None,
        project: str | None = None,
        lease_dir: Path | None = None,
        reader: Any = None,
        adapters_root: Path | None = None,
        config_path: str | None = None,
        db_path: str | None = None,
        token: str | None = None,
    ) -> None:
        self.bind_host = server_address[0]
        self.state_root = Path(state_root)
        if isinstance(db, data_mod.Data) and not db.no_sync:
            wrapped = data_mod.Data(db.db, no_sync=True)
            wrapped.cli = db.cli
            wrapped.where = db.where
            db = wrapped
        self.db = db
        self.project = project
        self.lease_dir = lease_dir
        self.reader = reader
        self.adapters_root = adapters_root
        self.config_path = config_path
        self.db_path = db_path
        self.token = token
        self.stop_event = threading.Event()
        self._metrics_lock = threading.Lock()
        self._metrics_sync_lock = threading.Lock()
        self._metrics_cache: dict[tuple[int, int, str | None], tuple[float, int, dict[str, Any]]] = {}
        self._metrics_snap: dict[str, Any] | None = None
        self._metrics_snap_gen = -1
        self._metrics_gen = 0
        self._metrics_error: telemetry.TelemetryError | None = None
        self._metrics_last_allowed: bool | None = None
        self._metrics_synced_window = 0
        self._metrics_thread: threading.Thread | None = None
        super().__init__(server_address, WorkbenchHandler)

    def _clear_metrics_for_disabled(self) -> None:
        with self._metrics_sync_lock:
            with self._metrics_lock:
                self._metrics_snap = None
                self._metrics_snap_gen = 0
                self._metrics_error = None
                self._metrics_cache.clear()
                self._metrics_synced_window = 0
                self._metrics_gen += 1
                self._metrics_last_allowed = False

    def _store_metrics_cache(
        self,
        key: tuple[int, int, str | None],
        snap: dict[str, Any],
        *,
        gen: int,
        authoritative_default: bool = False,
    ) -> None:
        now = time.monotonic()
        with self._metrics_lock:
            if key == (60, 15, None) and authoritative_default:
                if gen < self._metrics_snap_gen:
                    return
                self._metrics_snap = snap
                self._metrics_snap_gen = gen
                self._metrics_error = None
            elif key == (60, 15, None) and self._metrics_snap is not None and gen <= self._metrics_snap_gen:
                return
            self._metrics_cache[key] = (now, gen, snap)
            if len(self._metrics_cache) > METRICS_CACHE_MAX_KEYS:
                expired = [k for k, (ts, _g, _s) in self._metrics_cache.items() if k != (60, 15, None) and now - ts >= METRICS_POLL_SEC]
                for k in expired:
                    self._metrics_cache.pop(k, None)
            if len(self._metrics_cache) > METRICS_CACHE_MAX_KEYS:
                oldest = sorted(
                    ((ts, k) for k, (ts, _g, _s) in self._metrics_cache.items() if k != (60, 15, None)),
                    key=lambda item: item[0],
                )
                for _ts, k in oldest[: len(self._metrics_cache) - METRICS_CACHE_MAX_KEYS]:
                    self._metrics_cache.pop(k, None)

    def _ensure_metrics_thread(self) -> None:
        with self._metrics_lock:
            if self._metrics_thread is not None or self.stop_event.is_set():
                return
            t = threading.Thread(target=self._metrics_loop, name="loome-metrics-refresh", daemon=True)
            self._metrics_thread = t
            t.start()

    def _refresh_default_metrics(self) -> None:
        allowed, _reason = telemetry.consent_status()
        if not allowed:
            self._clear_metrics_for_disabled()
            return
        with self._metrics_sync_lock:
            target_win = max(60, self._metrics_synced_window)
            try:
                sync_res = telemetry.sync(
                    self.state_root,
                    adapters_root=self.adapters_root,
                    window_min=target_win,
                )
                if sync_res.get("consent_disabled"):
                    with self._metrics_lock:
                        self._metrics_snap = None
                        self._metrics_snap_gen = 0
                        self._metrics_error = None
                        self._metrics_cache.clear()
                        self._metrics_synced_window = 0
                        self._metrics_gen += 1
                        self._metrics_last_allowed = False
                    return
                default_snap = telemetry.snapshot(
                    self.state_root,
                    window_min=60,
                    active_min=15,
                    host=None,
                    refresh=False,
                    adapters_root=self.adapters_root,
                )
                if default_snap.get("consent_disabled"):
                    with self._metrics_lock:
                        self._metrics_snap = None
                        self._metrics_snap_gen = 0
                        self._metrics_error = None
                        self._metrics_cache.clear()
                        self._metrics_synced_window = 0
                        self._metrics_gen += 1
                        self._metrics_last_allowed = False
                    return
            except Exception as exc:  # noqa: BLE001 - surface error on /api/metrics instead of freezing stale snapshot
                err = exc if isinstance(exc, telemetry.TelemetryError) else telemetry.TelemetryError(str(exc), code="invalid")
                with self._metrics_lock:
                    self._metrics_gen += 1
                    self._metrics_snap = None
                    self._metrics_snap_gen = -1
                    self._metrics_cache.pop((60, 15, None), None)
                    self._metrics_error = err
                    self._metrics_last_allowed = True
                return
            with self._metrics_lock:
                self._metrics_synced_window = max(self._metrics_synced_window, target_win)
                self._metrics_error = None
                self._metrics_last_allowed = True
                self._metrics_gen += 1
                gen = self._metrics_gen
        self._store_metrics_cache((60, 15, None), default_snap, gen=gen, authoritative_default=True)

    def _metrics_loop(self) -> None:
        while not self.stop_event.is_set():
            self._refresh_default_metrics()
            self.stop_event.wait(METRICS_POLL_SEC)

    def server_close(self) -> None:
        self.stop_event.set()
        thread = self._metrics_thread
        if thread is not None and threading.current_thread() is not thread:
            thread.join(timeout=1.0)
        super().server_close()

    def build_dashboard(self) -> dict:
        if self.db_path is not None or isinstance(self.db, data_mod.Data):
            target_db = self.db_path or (self.db.db if isinstance(self.db, data_mod.Data) else None)
            try:
                records_pull = work_item_sync.load_records_pull()
                if records_pull is not None:
                    records_pull.pull_if_stale_async(target_db)
            except Exception:  # noqa: BLE001 - background refresh must never block or fail dashboard reads
                pass
        return dashboard.build(
            self.state_root,
            db=self.db,
            project=self.project,
            lease_dir=self.lease_dir,
            reader=self.reader,
            adapters_root=self.adapters_root,
        )

    def build_metrics(self, window_min: int = 60, active_min: int = 15, host: str | None = None) -> dict:
        telemetry.validate_windows(window_min, active_min)
        self._ensure_metrics_thread()
        key = (window_min, active_min, host)
        allowed, _reason = telemetry.consent_status()
        if not allowed:
            self._clear_metrics_for_disabled()
            return telemetry.snapshot(
                self.state_root,
                window_min=window_min,
                active_min=active_min,
                host=host,
                refresh=False,
                adapters_root=self.adapters_root,
            )
        needed = max(window_min, active_min)
        with self._metrics_lock:
            needs_sync = (self._metrics_last_allowed is False) or (needed > self._metrics_synced_window)
        if needs_sync:
            with self._metrics_sync_lock:
                with self._metrics_lock:
                    consent_enabled_now = (
                        self._metrics_last_allowed is False
                        or (self._metrics_snap is not None and bool(self._metrics_snap.get("consent_disabled")))
                    )
                    sync_needed = consent_enabled_now or (needed > self._metrics_synced_window)
                    sync_win = max(60, needed, self._metrics_synced_window)
                if sync_needed:
                    sync_res = telemetry.sync(
                        self.state_root,
                        adapters_root=self.adapters_root,
                        window_min=sync_win,
                    )
                    if sync_res.get("consent_disabled"):
                        with self._metrics_lock:
                            self._metrics_snap = None
                            self._metrics_snap_gen = 0
                            self._metrics_error = None
                            self._metrics_cache.clear()
                            self._metrics_synced_window = 0
                            self._metrics_gen += 1
                            self._metrics_last_allowed = False
                        return telemetry.snapshot(
                            self.state_root,
                            window_min=window_min,
                            active_min=active_min,
                            host=host,
                            refresh=False,
                            adapters_root=self.adapters_root,
                        )
                    default_snap = (
                        telemetry.snapshot(
                            self.state_root,
                            window_min=60,
                            active_min=15,
                            host=None,
                            refresh=False,
                            adapters_root=self.adapters_root,
                        )
                        if key == (60, 15, None)
                        else None
                    )
                    if default_snap is not None and default_snap.get("consent_disabled"):
                        with self._metrics_lock:
                            self._metrics_snap = None
                            self._metrics_snap_gen = 0
                            self._metrics_error = None
                            self._metrics_cache.clear()
                            self._metrics_synced_window = 0
                            self._metrics_gen += 1
                            self._metrics_last_allowed = False
                        return default_snap
                    with self._metrics_lock:
                        if consent_enabled_now:
                            self._metrics_cache.clear()
                        if consent_enabled_now or (self._metrics_snap is not None and bool(self._metrics_snap.get("consent_disabled"))):
                            self._metrics_snap = None
                            self._metrics_snap_gen = 0
                        self._metrics_last_allowed = True
                        self._metrics_error = None
                        self._metrics_synced_window = max(self._metrics_synced_window, sync_win)
                        self._metrics_gen += 1
                        gen = self._metrics_gen
                    if default_snap is not None:
                        self._store_metrics_cache((60, 15, None), default_snap, gen=gen, authoritative_default=True)
                        return default_snap
        else:
            with self._metrics_lock:
                if self._metrics_last_allowed is None:
                    self._metrics_last_allowed = True
        now = time.monotonic()
        with self._metrics_lock:
            cur_gen = self._metrics_gen
            if key == (60, 15, None):
                if self._metrics_error is not None:
                    raise self._metrics_error
                if self._metrics_snap is not None and self._metrics_snap_gen >= cur_gen:
                    return self._metrics_snap
            cached = self._metrics_cache.get(key)
            if cached is not None and now - cached[0] < METRICS_POLL_SEC and cached[1] >= cur_gen:
                return cached[2]
        # Serve cached SQLite read-only; horizon expansion above runs once per wider window.
        snap = telemetry.snapshot(
            self.state_root,
            window_min=window_min,
            active_min=active_min,
            host=host,
            refresh=False,
            adapters_root=self.adapters_root,
        )
        if snap.get("consent_disabled"):
            self._clear_metrics_for_disabled()
            return snap
        self._store_metrics_cache(key, snap, gen=cur_gen, authoritative_default=False)
        return snap

    def run_delivery_action(self, body: dict[str, Any]) -> dict:
        args = build_action_command(body)
        base = [sys.executable, "-B", str(DELIVERY_PY)]
        if self.config_path:
            base.extend(["--config", self.config_path])
        if self.db_path:
            base.extend(["--db", self.db_path])
        env = dict(os.environ)
        env["LOOME_STATE_ROOT"] = str(self.state_root)
        proc = subprocess.run(base + args, capture_output=True, text=True, env=env, timeout=60)
        if proc.returncode != 0:
            err_msg = ""
            for stream in (proc.stdout, proc.stderr):
                text = (stream or "").strip()
                if not text:
                    continue
                try:
                    err_json = json.loads(text)
                    err_msg = (err_json.get("error") or {}).get("message") or text
                    break
                except json.JSONDecodeError:
                    if not err_msg:
                        err_msg = text
            err_msg = err_msg or f"exit {proc.returncode}"
            status = (
                HTTPStatus.BAD_REQUEST if proc.returncode == 2
                else HTTPStatus.CONFLICT if proc.returncode == 3
                else HTTPStatus.INTERNAL_SERVER_ERROR
            )
            raise DeliveryActionError(err_msg, status)
        out = (proc.stdout or "").strip()
        try:
            return json.loads(out) if out else {"ok": True}
        except json.JSONDecodeError:
            return {"ok": True, "output": out}


class WorkbenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self, parsed_url) -> bool:
        token = self.server.token
        if not token:
            return True
        auth = self.headers.get("Authorization") or ""
        provided = ""
        if auth.startswith("Bearer "):
            provided = auth[7:].strip()
        else:
            qs = parse_qs(parsed_url.query)
            provided = (qs.get("token") or [""])[0]
        if provided and hmac.compare_digest(provided, token):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        return False

    def _check_origin(self) -> bool:
        allowed = set(LOOPBACK_HOSTS)
        if self.server.bind_host not in ("0.0.0.0", "::", ""):
            allowed.add(self.server.bind_host)
        else:
            host_hdr = (self.headers.get("Host") or "").strip()
            if host_hdr:
                req_host = urlparse(f"http://{host_hdr}").hostname
                if req_host:
                    allowed.add(req_host)
        origin = self.headers.get("Origin")
        if origin:
            host = urlparse(origin).hostname
            if host not in allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"forbidden origin: {origin}"})
                return False
            return True
        referer = self.headers.get("Referer")
        if referer:
            host = urlparse(referer).hostname
            if host not in allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": f"forbidden referer: {referer}"})
                return False
        return True

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler convention
        parsed = urlparse(self.path)
        if not self._check_auth(parsed):
            return
        if parsed.path == "/":
            raw = INDEX_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/dashboard":
            self._send_json(HTTPStatus.OK, self.server.build_dashboard())
            return
        if parsed.path == "/api/external-waits":
            try:
                from core.workflow.run_store import RunStore, default_db_path
                db_path = default_db_path(self.server.state_root)
                if not db_path.is_file():
                    self._send_json(HTTPStatus.OK, {"waits": [], "count": 0})
                    return
                qs = parse_qs(parsed.query)
                status = (qs.get("status") or [None])[0]
                channel = (qs.get("channel") or [None])[0]
                store = RunStore(db_path, read_only=True)
                waits = store.list_external_waits(status=status, channel=channel, limit=200)
                self._send_json(HTTPStatus.OK, {"waits": waits, "count": len(waits)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return
        if parsed.path == "/api/metrics":
            qs = parse_qs(parsed.query)
            try:
                win_min = int((qs.get("window_min") or ["60"])[0])
                act_min = int((qs.get("active_min") or ["15"])[0])
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid numeric query parameter"})
                return
            host_filter = (qs.get("host") or [None])[0]
            try:
                payload = self.server.build_metrics(window_min=win_min, active_min=act_min, host=host_filter)
            except telemetry.TelemetryError as exc:
                status = HTTPStatus.BAD_REQUEST if exc.code == "usage" else HTTPStatus.INTERNAL_SERVER_ERROR
                self._send_json(status, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, payload)
            return
        if parsed.path == "/api/events":
            self._serve_sse()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler convention
        parsed = urlparse(self.path)
        if not self._check_auth(parsed):
            return
        if parsed.path == "/api/callbacks/external":
            self._handle_external_callback()
            return
        if parsed.path != "/api/actions":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._check_origin():
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid request body size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"invalid JSON: {exc}"})
            return
        try:
            result = self.server.run_delivery_action(body)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        except DeliveryActionError as exc:
            self._send_json(exc.status_code, {"ok": False, "error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "result": result})

    def _handle_external_callback(self) -> None:
        """Loopback/authenticated Push endpoint for ExternalWait inbound events (`trust=external`)."""
        if not self._check_origin():
            return
        client_ip = (self.client_address[0] if self.client_address else "")
        is_loopback = client_ip in LOOPBACK_HOSTS or client_ip == "::ffff:127.0.0.1"
        if not self.server.token and not is_loopback:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "loopback only without bearer token"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid request body size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"invalid JSON: {exc}"})
            return
        if not isinstance(body, dict) or not isinstance(body.get("channel"), str) or not body["channel"].strip():
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing or invalid required field: channel"})
            return
        for str_field in ("source_ref", "actor", "event_type", "correlation_token", "idempotency_key", "wait_id", "received_at"):
            val = body.get(str_field)
            if val is not None and not isinstance(val, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"field {str_field!r} must be a string"})
                return
        try:
            from core.workflow import external_wait as external_wait_mod
            from core.workflow.run_store import RunStore, default_db_path
            store = RunStore(default_db_path(self.server.state_root))
            res = external_wait_mod.ingest_event(
                store,
                channel=body["channel"],
                source_ref=body.get("source_ref") or "",
                actor=body.get("actor"),
                event_type=body.get("event_type") or "webhook",
                payload=body.get("payload") if "payload" in body else "",
                correlation_token=body.get("correlation_token") or None,
                idempotency_key=body.get("idempotency_key") or None,
                wait_id=body.get("wait_id") or None,
                received_at=body.get("received_at") or None,
                state_root=self.server.state_root,
                llm_judge=external_wait_mod.default_llm_judge(self.server.state_root),
            )
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, **res})

    def _serve_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_payload = None
        last_metrics = None
        last_metrics_check = float("-inf")
        last_sent = 0.0
        try:
            while not self.server.stop_event.is_set():
                snap = self.server.build_dashboard()
                # Compare without volatile `generated_at` so idle polls only send heartbeats.
                comparable = {k: v for k, v in snap.items() if k != "generated_at"}
                key = json.dumps(comparable, sort_keys=True, ensure_ascii=False)
                now = time.monotonic()
                sent_any = False
                if key != last_payload:
                    payload = json.dumps(snap, ensure_ascii=False)
                    self.wfile.write(f"event: dashboard\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_payload = key
                    last_sent = now
                    sent_any = True
                if now - last_metrics_check >= METRICS_POLL_SEC:
                    last_metrics_check = now
                    metrics_blob = None
                    mkey = None
                    try:
                        msnap = self.server.build_metrics()
                        mcomp = {k: v for k, v in msnap.items() if k not in ("generated_at", "sync")}
                        mkey = json.dumps(mcomp, sort_keys=True, ensure_ascii=False)
                        if mkey != last_metrics:
                            mpayload = json.dumps(msnap, ensure_ascii=False)
                            metrics_blob = f"event: metrics\ndata: {mpayload}\n\n".encode("utf-8")
                    except Exception:  # noqa: BLE001 - keep dashboard SSE healthy even if telemetry fails
                        metrics_blob = None
                    if metrics_blob is not None:
                        self.wfile.write(metrics_blob)
                        self.wfile.flush()
                        last_metrics = mkey
                        last_sent = now
                        sent_any = True
                if not sent_any and now - last_sent >= HEARTBEAT_SEC:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_sent = now
                self.server.stop_event.wait(POLL_SEC)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def create_server(
    *,
    state_root: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    allow_non_loopback: bool = False,
    token: str | None = None,
    db: Any = None,
    project: str | None = None,
    lease_dir: Path | None = None,
    reader: Any = None,
    adapters_root: Path | None = None,
    config_path: str | None = None,
    db_path: str | None = None,
) -> WorkbenchHTTPServer:
    resolved_token = token or os.environ.get("LOOME_WORKBENCH_TOKEN") or None
    validate_bind(host, allow_non_loopback=allow_non_loopback, token=resolved_token)
    return WorkbenchHTTPServer(
        (host, port),
        state_root=state_root,
        db=db,
        project=project,
        lease_dir=lease_dir,
        reader=reader,
        adapters_root=adapters_root,
        config_path=config_path,
        db_path=db_path,
        token=resolved_token,
    )
