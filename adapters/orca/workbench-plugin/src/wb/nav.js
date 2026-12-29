/* Shared workbench bar (Plan A · Linear 极简高密度): inserted as the first row of every view.
   Reads data.json itself for counts, fleet vitals and fetch errors; text only (textContent), no data in markup. */
(function () {
  'use strict';
  const VIEWS = [
    { file: 'overview.html', ic: '◈', t: '大盘', key: 'o' },
    { file: 'decide.html', ic: '◆', t: '待决策', key: 'd', count: 'questions' },
    { file: 'work-items.html', ic: '▤', t: '工作项', key: 'i', count: 'running' },
  ];
  const isEmbed = (() => {
    if (typeof URLSearchParams !== 'function') return /[?&]embed=1(?:&|$)/.test(location.search);
    return new URLSearchParams(location.search).get('embed') === '1';
  })();
  const here = (location.pathname.split('/').pop() || 'decide.html');
  const qs = (() => {
    if (typeof URLSearchParams !== 'function') return location.search;
    const p = new URLSearchParams(location.search);
    p.delete('mode');
    p.delete('layout');
    p.delete('embed');
    const s = p.toString();
    return s ? '?' + s : '';
  })();
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

  const VALID_ADM_STATES = new Set(['ok', 'busy', 'throttled', 'paused']);
  const ADM_UI = {
    ok: { cls: 'ok', label: '准入 ✓' },
    busy: { cls: 'busy', label: '测试/维护占用' },
    throttled: { cls: 'warn', label: '降档限流' },
    paused: { cls: 'bad', label: '暂停' },
  };
  function formatTopProcs(adm) {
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
        parts.push(name + ' (' + Math.round(p.cpu_pct) + '%)');
      } else {
        parts.push(name);
      }
    }
    return parts.join(', ');
  }
  function coerceReasons(arr) {
    if (!Array.isArray(arr)) return [];
    const out = [];
    for (const x of arr) {
      if (typeof x === 'string') { if (x.trim()) out.push(x.trim()); }
      else if (x != null) out.push(JSON.stringify(x));
    }
    return out;
  }
  function deriveAdmission(loome) {
    const l = loome && typeof loome === 'object' ? loome : {};
    const adm = l.admission && typeof l.admission === 'object' ? l.admission : null;
    let state = (adm && typeof adm.state === 'string' && VALID_ADM_STATES.has(adm.state)) ? adm.state : '';
    if (!state) {
      if (!adm || !adm.admit || adm.level === 'paused') state = 'paused';
      else if (adm.level === 'throttled' || (Array.isArray(adm.throttle_reasons) && adm.throttle_reasons.length > 0)) state = 'throttled';
      else {
        const budget = (adm.budget && typeof adm.budget === 'object') ? adm.budget
          : (l.budget && typeof l.budget === 'object' ? l.budget : null);
        const hasMaint = Boolean(l.active_maintenance)
          || (Array.isArray(l.active_self_applies) && l.active_self_applies.length > 0);
        const bg = l.slots && l.slots.background;
        if ((budget && budget.busy === true) || (hasMaint && bg && typeof bg.used === 'number' && typeof bg.limit === 'number' && bg.used >= bg.limit)) {
          state = 'busy';
        } else {
          state = 'ok';
        }
      }
    }
    const ui = ADM_UI[state] || ADM_UI.ok;
    const reasons = state === 'paused' ? coerceReasons(adm && adm.reasons)
      : (state === 'throttled' ? coerceReasons(adm && adm.throttle_reasons) : []);
    const top = (state === 'paused' || state === 'throttled') ? formatTopProcs(adm) : '';
    const tipParts = [...reasons];
    if (top) tipParts.push('top: ' + top);
    const title = tipParts.length ? tipParts.join(' · ') : (state === 'ok' ? '准入：正常' : ui.label);
    return { state, cls: ui.cls, label: ui.label, reasons, top, title };
  }
  window.WBAdmission = { derive: deriveAdmission, formatTopProcs, UI: ADM_UI };

  const bar = el('nav', 'wbnav'); bar.setAttribute('aria-label', 'loome 工作台视图');
  const brand = el('a', 'wbn-brand'); brand.href = 'decide.html' + qs;
  const brandDot = el('span', 'wbn-bdot');
  brand.append(brandDot, el('span', null, 'loome 工作台'));
  bar.append(brand);

  const tabs = el('div', 'wbn-tabs');
  const nums = {};
  for (const v of VIEWS) {
    const a = el('a', 'wbn-tab' + (v.file === here ? ' on' : '')); a.href = v.file + qs;
    a.title = `${v.t}（g ${v.key}）`;
    if (v.file === here) a.setAttribute('aria-current', 'page');
    a.append(el('span', 'wbn-ic', v.ic), el('span', null, v.t));
    if (v.count) { nums[v.count] = el('span', 'wbn-n'); a.append(nums[v.count]); }
    const k = el('span', 'wbn-key'); k.append(el('kbd', null, 'G'), el('kbd', null, v.key.toUpperCase())); a.append(k);
    tabs.append(a);
  }
  bar.append(tabs, el('span', 'wbn-sp'));

  const meta = el('div', 'wbn-meta');
  const fleet = el('div', 'wbn-fleet');
  const upd = el('span', 'wbn-upd'); const dot = el('span', 'wbn-dot'); const updT = el('span');
  upd.hidden = true;
  upd.append(dot, updT);
  meta.append(fleet, upd);
  bar.append(meta);

  if (!isEmbed) {
    document.documentElement.classList.add('wbnav-on');
    document.body.prepend(bar);
  }

  function syncNavHeight() {
    if (isEmbed) {
      document.documentElement.style.setProperty('--wbnav-h', '0px');
      return;
    }
    const h = Math.round(bar.getBoundingClientRect().height);
    if (h > 0) document.documentElement.style.setProperty('--wbnav-h', h + 'px');
  }
  syncNavHeight();
  let latest, pending, revision = 0;
  let consume;
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('loome-workbench-writes') : null;
  if (isEmbed) {
    const parentOrigin = (typeof location !== 'undefined' && location.origin && location.origin !== 'null') ? location.origin : '*';
    window.WBData = {
      changed(broadcast = true) {
        if (broadcast) {
          let relayed = false;
          try {
            if (window.parent && window.parent !== window && typeof window.parent.postMessage === 'function') {
              window.parent.postMessage({ type: 'wb-graph-changed' }, parentOrigin);
              relayed = true;
            }
          } catch (e) { /* ignore */ }
          if (!relayed) {
            try { channel?.postMessage('changed'); } catch (e) { /* opaque origin */ }
          }
        }
        return Promise.resolve(latest || true);
      },
      poll() { return Promise.resolve(latest); },
      watch(fn) { consume = fn; if (latest) consume(latest); },
    };
    return;
  }
  if (typeof ResizeObserver === 'function') new ResizeObserver(syncNavHeight).observe(bar);
  window.addEventListener('resize', syncNavHeight);

  function renderFleet(d) {
    fleet.replaceChildren();
    const l = d && d.loome;
    if (!l || typeof l !== 'object') { brandDot.classList.remove('off'); return; }
    const adm = l.admission && typeof l.admission === 'object' ? l.admission : null;
    const info = deriveAdmission(l);
    brandDot.classList.toggle('off', info.state === 'paused');
    if (adm || typeof l.enabled === 'boolean') {
      const p = el('span', 'wbn-pill ' + info.cls);
      p.append(el('span', 'wbn-pdot'), el('span', null, info.label));
      if (info.reasons.length || info.top) p.title = info.title;
      fleet.append(p);
    }
    const bg = l.slots && l.slots.background;
    if (bg && typeof bg.used === 'number' && typeof bg.limit === 'number') {
      const p = el('span', 'wbn-pill', 'BG ' + bg.used + '/' + bg.limit);
      if (bg.label) p.title = String(bg.label);
      fleet.append(p);
    }
    const pools = l.quota && l.quota.pools;
    if (pools && typeof pools === 'object') {
      const entries = Object.entries(pools);
      const active = entries.find(([, p]) => p && p.enabled && Array.isArray(p.buckets) && p.buckets.length)
        || entries.find(([, p]) => p && p.enabled);
      if (active) {
        const [name, p] = active;
        const bs = Array.isArray(p.buckets) ? p.buckets : [];
        const wk = bs.find(b => b.window === 'weekly') || bs[0];
        const h5 = bs.find(b => b.window === '5h');
        const shortName = name === 'agy-gemini' ? 'Gemini' : name === 'claude' ? 'Claude' : name === 'codex' ? 'Codex' : name;
        if (wk && typeof wk.remaining_fraction === 'number') {
          const pct = Math.round(wk.remaining_fraction * 100);
          const pEl = el('span', 'wbn-pill', shortName + ' ' + pct + '%');
          const tip = [name];
          if (h5 && typeof h5.remaining_fraction === 'number') tip.push('5h ' + Math.round(h5.remaining_fraction * 100) + '%');
          tip.push('周 ' + pct + '%');
          pEl.title = tip.join(' · ');
          fleet.append(pEl);
        }
      }
    }
    syncNavHeight();
  }

  let err = null, retrying = false;
  const OPS_ERROR_CODES = new Set([
    'ops_error', 'ops_recovery', 'malformed', 'empty', 'quota', 'timeout', 'unavailable',
    'review_malformed', 'review_empty', 'review_quota', 'review_timeout', 'review_unavailable',
    'intake_start_failed', 'clone_failed', 'branch_exists', 'runner',
    'main_not_synced', 'main_moved', 'main_dirty', 'prepare_failed', 'hitl_admission_denied',
    'rebase_conflict', 'check_timeout', 'fetch_failed', 'fetch_retries_exhausted',
    'model_not_found', 'pool_disabled', 'env_unhealthy', 'stranded_recovery_exhausted',
  ]);
  function countQuestions(d) {
    if (window.WBQuestions && WBQuestions.count) { try { return WBQuestions.count(d); } catch (e) { /* fall through */ } }
    return (d.questions || []).filter(q => {
      if (q.status !== 'open' || !(q.choices || []).length) return false;
      if (q.channel === 'ops_recovery' || q.admission_class === 'ops_recovery') return false;
      const ctx = q.context && typeof q.context === 'object' ? q.context : null;
      const triQ = ctx && ctx.triage && ctx.triage.queue;
      if (triQ === 'internal' || triQ === 'restricted') return false;
      if (q.lane === 'owner' || q.lane === 'ops' || q.lane === 'info') return q.lane === 'owner';
      if (triQ === 'ops') return false;
      const run = ctx && ctx.run && typeof ctx.run === 'object' ? ctx.run : null;
      if ((q.review && q.review.status === 'ops_error')
        || (ctx && ctx.review && ctx.review.status === 'ops_error')
        || (run && run.review && run.review.status === 'ops_error')) return false;
      const fc = q.origin && typeof q.origin.failure_code === 'string' ? q.origin.failure_code.trim().toLowerCase() : '';
      if (fc && OPS_ERROR_CODES.has(fc)) return false;
      return true;
    }).length;
  }
  function updateCounts(d) {
    const nq = countQuestions(d);
    if (nums.questions) { nums.questions.textContent = nq ? String(nq) : ''; nums.questions.classList.toggle('hot', nq > 0); }
    const running = (d.sessions || []).filter(s => /busy|running|working/.test(String(s.status || s.state || ''))).length;
    if (nums.running) { nums.running.textContent = running ? String(running) : ''; nums.running.title = '运行中'; }
    renderFleet(d);
  }
  async function fetchSnapshot(version) {
    try {
      const r = await fetch('data.json?t=' + Date.now(), { cache: 'no-store' });
      if (!r.ok) throw new Error('snapshot');
      const d = await r.json();
      if (version !== revision) return;
      if (d.errors?.loome || d.errors?.questions || d.errors?.state_root) throw new Error('incomplete');
      latest = d;
      if (consume) consume(d);
      err = null;
      updateCounts(d);
      return d;
    } catch (e) {
      if (version === revision) err = '状态未更新，保留上次结果。点击重试';
    } finally {
      if (version === revision) { pending = null; retrying = false; updateErrorState(); }
    }
  }
  function poll() {
    if (!pending) pending = fetchSnapshot(++revision);
    return pending;
  }
  function changed(broadcast = true) {
    if (broadcast) channel?.postMessage('changed');
    retrying = Boolean(err || retrying);
    err = null;
    updateErrorState();
    pending = fetchSnapshot(++revision);
    return pending;
  }
  window.WBData = { changed, poll, watch(fn) {
    consume = fn;
    if (latest) {
      consume(latest);
      updateCounts(latest);
    } else poll();
  }};
  if (channel) channel.onmessage = e => { if (e.data === 'changed') changed(false); };
  upd.setAttribute('role', 'button'); upd.tabIndex = 0; upd.style.cursor = 'pointer';
  upd.title = '重新读取状态';
  upd.onclick = () => { if (!retrying) changed(false); };
  upd.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); if (!retrying) changed(false); } };
  function updateErrorState() {
    const msg = err || (retrying ? '正在重试…' : '');
    upd.hidden = !msg;
    upd.setAttribute('aria-disabled', retrying ? 'true' : 'false');
    updT.textContent = msg;
  }
  // g then o / d / i switches view (ignored while typing).
  let gAt = 0;
  document.addEventListener('keydown', e => {
    const a = document.activeElement;
    if (e.metaKey || e.ctrlKey || e.altKey || (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) || (a && a.isContentEditable)) return;
    if (e.key === 'g') { gAt = Date.now(); bar.classList.add('armed'); setTimeout(() => bar.classList.remove('armed'), 1200); return; }
    if (Date.now() - gAt < 1200) {
      const v = VIEWS.find(x => x.key === e.key);
      if (v) { e.preventDefault(); e.stopPropagation(); location.href = v.file + qs; }
      gAt = 0; bar.classList.remove('armed');
    }
  }, true);
  poll(); setInterval(poll, 15000);
})();
