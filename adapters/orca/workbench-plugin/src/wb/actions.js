/* WBActions + WBMd: the workbench's action buttons (D-f7f3c141: the page never asks the owner to run a command).
 *
 *   WBActions.buttons(target, { run, session, work_item })  // fills `target` (a new <div> when null) and returns it
 *       run:       a loome run  { run_id, status }
 *       session:   a Claude session { sessionId, status }   (status "idle" enables 继续对话)
 *       work_item: a work_item record { alias, number, title, type, priority, status, ... }
 *   WBActions.setRefresh(fn)   // called after a successful action so the page reloads data.json
 *   WBMd.render(text)          // agent text -> DOM (paragraphs, **bold**, `code`, fences, lists); no links/HTML/images
 *
 * Every action is POST /api/action (serve.py resolves and checks all arguments). Strings from data.json and
 * replies are untrusted: DOM is built with textContent only.
 */
(function () {
  'use strict';

  /* ---------------- tiny safe markdown ---------------- */
  function node(tag, text, cls) { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; }
  function inline(into, s) { // **bold** and `code`; everything else is literal text
    const re = /(\*\*([^*\n]+?)\*\*|`([^`\n]+?)`)/g;
    let last = 0, m;
    while ((m = re.exec(s))) {
      if (m.index > last) into.append(document.createTextNode(s.slice(last, m.index)));
      into.append(m[2] != null ? node('strong', m[2]) : node('code', m[3]));
      last = m.index + m[0].length;
    }
    if (last < s.length) into.append(document.createTextNode(s.slice(last)));
  }
  function lines(into, ls) { ls.forEach((l, i) => { if (i) into.append(document.createElement('br')); inline(into, l); }); }
  function renderMd(text) {
    const root = node('div', null, 'wbmd');
    const src = String(text == null ? '' : text).replace(/\r\n?/g, '\n').split('\n');
    let i = 0, para = [], list = null;
    const flushP = () => { if (para.length) { const p = node('p'); lines(p, para); root.append(p); para = []; } };
    const flushL = () => { list = null; };
    while (i < src.length) {
      const line = src[i];
      const fence = line.match(/^\s*(```|~~~)/);
      if (fence) {
        flushP(); flushL();
        const buf = []; i++;
        while (i < src.length && !src[i].trim().startsWith(fence[1])) buf.push(src[i++]);
        i++;
        const pre = node('pre'); pre.append(node('code', buf.join('\n'))); root.append(pre);
        continue;
      }
      const hd = line.match(/^\s*#{1,6}\s+(.*)$/);
      if (hd) { flushP(); flushL(); const p = node('p', null, 'wbmd-h'); p.append(node('strong', hd[1].replace(/\*\*/g, ''))); root.append(p); i++; continue; }
      const li = line.match(/^\s*(?:([-*•])|(\d+)[.)])\s+(.*)$/);
      if (li) {
        flushP();
        const ordered = li[2] != null;
        if (!list || list.ordered !== ordered) { list = { ordered, el: node(ordered ? 'ol' : 'ul') }; root.append(list.el); }
        const item = node('li'); inline(item, li[3]); list.el.append(item);
        i++; continue;
      }
      if (!line.trim()) { flushP(); flushL(); i++; continue; }
      flushL(); para.push(line.trim()); i++;
    }
    flushP();
    return root;
  }
  window.WBMd = { render: renderMd };

  /* ---------------- API ---------------- */
  let tokenP = null;
  function getToken() {
    if (!tokenP) tokenP = fetch('/api/token', { cache: 'no-store', credentials: 'same-origin' })
      .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(j => { if (!j?.token) throw new Error('工作台暂时无法验证请求'); return j.token; });
    tokenP.catch(() => { tokenP = null; });
    return tokenP;
  }
  // The server checks the token before dispatch. Never replay a timeout, action error or other 403.
  async function request(url, options = {}) {
    for (let attempt = 0; ; attempt++) {
      const pending = getToken();
      const token = await pending;
      const res = await fetch(url, { ...options, credentials: 'same-origin',
        headers: { ...options.headers, 'X-WB-Token': token } });
      if (res.status !== 403 || (await res.clone().json().catch(() => null))?.error !== 'bad token') return res;
      if (tokenP === pending) tokenP = null;
      if (attempt) throw new Error('工作台连接已失效，请刷新页面后重试。');
    }
  }
  window.WBRequest = request;
  async function sendAction(action, ref, text) {
    const body = { action, ref }; if (text != null) body.text = text;
    let res;
    try {
      const ctl = new AbortController(); const to = setTimeout(() => ctl.abort(), 640000);
      try {
        res = await request('/api/action', { method: 'POST', signal: ctl.signal,
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      } finally { clearTimeout(to); }
    } catch (e) { return { ok: false, status: 'error', message: e.name === 'AbortError' ? '等待超时' : '请求失败：' + (e.message || e) }; }
    const j = await res.json().catch(() => null);
    if (!j) return { ok: false, status: 'error', message: 'HTTP ' + res.status };
    if (j.error && j.ok == null) return { ok: false, status: 'error', message: String(j.error) };
    return j;
  }
  async function post(action, ref, text) {
    const j = await sendAction(action, ref, text);
    if (j.ok) afterSuccess();
    return j;
  }

  let refreshFn = null;
  function afterSuccess() {
    if (window.WBData) return window.WBData.changed();
    if (typeof refreshFn === 'function') return refreshFn();
  }

  /* ---------------- per-target state (survives the page re-rendering a tile) ---------------- */
  const S = new Map();
  function st(key) { let s = S.get(key); if (!s) S.set(key, s = { open: null, draft: {}, busy: null, chip: null, reply: null, view: false }); return s; }

  const LABEL = {
    run_send: '发消息', run_stop: '停止', run_retry: '重试', work_item_start: '开工', session_open: '在终端打开', session_send: '继续对话',
  };
  const CONFIRM = {
    run_stop: ref => `确定停止 run ${ref}？会标记为 manual`,
    work_item_start: ref => `确定开工 ${ref}？会启动 agent、消耗额度`,
  };
  const SEND_STATUS = ['running', 'waiting', 'manual', 'interrupted', 'ready'];
  const STOP_STATUS = ['running', 'queued', 'waiting', 'interrupted'];
  const RETRY_STATUS = ['failed', 'manual', 'interrupted'];
  const START_STATUS = ['queued', 'waiting', 'interrupted'];

  function workItemRef(wi) { return wi && (wi.alias || wi.number) || null; }

  function workItemView(wi) {
    const box = node('div', null, 'wba-intake');
    const rows = [['编号', wi.number], ['别名', wi.alias], ['类型', wi.type || wi.kind], ['优先级', wi.priority], ['状态', wi.status],
      ['可见性', wi.visibility], ['父项', wi.parent],
      ['延伸自', Array.isArray(wi.derived_from) && wi.derived_from.length ? wi.derived_from.join(', ') : null],
      ['项目', wi.project],
      ['提出人', wi.requester], ['收到', wi.received_at]];
    box.append(node('div', wi.title || '（无标题）', 'wba-it'));
    const dl = node('dl');
    for (const [k, v] of rows) if (v != null && v !== '') { dl.append(node('dt', k), node('dd', String(v))); }
    box.append(dl);
    const notes = wi.notes || wi.summary || (wi.prep && wi.prep.summary) || wi.preprocessing_notes;
    if (notes) box.append(node('div', typeof notes === 'string' ? notes : JSON.stringify(notes), 'wba-notes'));
    return box;
  }

  function buttons(target, opts) {
    opts = opts || {};
    const root = target || node('div');
    root.classList.add('wba');
    const run = opts.run || null, session = opts.session || null, wi = opts.work_item || null;
    const rid = run && run.run_id, sid = session && session.sessionId, wiref = workItemRef(wi);
    const key = [rid, sid, wiref].join('|');
    const s = st(key);

    const acts = []; // {action, ref, confirm?, input?}
    if (rid && SEND_STATUS.includes(run.status)) acts.push({ action: 'run_send', ref: rid, input: '给 run 发一条消息…' });
    if (rid && STOP_STATUS.includes(run.status)) acts.push({ action: 'run_stop', ref: rid, danger: true });
    if (rid && RETRY_STATUS.includes(run.status)) acts.push({ action: 'run_retry', ref: rid });
    if (wiref && (!run || START_STATUS.includes(run.status)) && (run || !/^(done|released|closed|declined|duplicate|cancelled|archived|intake|deferred|needs_info)$/i.test(String(wi.status || ''))))
      acts.push({ action: 'work_item_start', ref: wiref, danger: true });
    if (sid) acts.push({ action: 'session_open', ref: sid });
    if (sid && session.status === 'idle') acts.push({ action: 'session_send', ref: sid, input: '对这个会话说点什么…' });

    const stop = e => e.stopPropagation();
    root.onclick = stop;

    function render() {
      root.replaceChildren();
      const row = node('div', null, 'wba-row');
      for (const a of acts) {
        const b = node('button', LABEL[a.action], 'wba-btn' + (a.danger ? ' danger' : '') + (s.open === a.action ? ' on' : ''));
        b.type = 'button';
        b.disabled = !!s.busy;
        b.addEventListener('click', e => {
          e.stopPropagation();
          s.chip = null;
          s.open = s.open === a.action ? null : a.action;
          if (s.open && !a.input && !CONFIRM[a.action]) { s.open = null; run1(a); return; }
          render();
        });
        row.append(b);
      }
      if (wi) {
        const b = node('button', s.view ? '收起工作项' : '查看工作项', 'wba-btn' + (s.view ? ' on' : ''));
        b.type = 'button';
        b.addEventListener('click', e => { e.stopPropagation(); s.view = !s.view; render(); });
        row.append(b);
      }
      if (s.busy) row.append(node('span', '处理中…', 'wba-busy'));
      root.append(row);

      const open = acts.find(a => a.action === s.open);
      if (open && CONFIRM[open.action]) {
        const pop = node('div', null, 'wba-pop');
        pop.append(node('div', CONFIRM[open.action](open.ref), 'wba-q'));
        const go = node('button', '确定', 'wba-btn danger on'); go.type = 'button'; go.disabled = !!s.busy;
        const no = node('button', '取消', 'wba-btn'); no.type = 'button';
        go.addEventListener('click', e => { e.stopPropagation(); s.open = null; run1(open); });
        no.addEventListener('click', e => { e.stopPropagation(); s.open = null; render(); });
        const br = node('div', null, 'wba-row'); br.append(go, no); pop.append(br);
        root.append(pop);
      } else if (open && open.input) {
        const box = node('div', null, 'wba-compose');
        const ta = node('textarea'); ta.rows = 3; ta.maxLength = 4000; ta.placeholder = open.input;
        ta.value = s.draft[open.action] || '';
        ta.addEventListener('input', () => { s.draft[open.action] = ta.value; send.disabled = !ta.value.trim() || !!s.busy; });
        ta.addEventListener('click', stop);
        ta.addEventListener('keydown', e => {
          e.stopPropagation();
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && ta.value.trim() && !s.busy) { e.preventDefault(); run1(open); }
        });
        const send = node('button', open.action === 'session_send' ? '发送并等待回复' : '发送', 'wba-btn on'); send.type = 'button';
        send.disabled = !ta.value.trim() || !!s.busy;
        send.addEventListener('click', e => { e.stopPropagation(); run1(open); });
        const br = node('div', null, 'wba-row'); br.append(send, node('span', '⌘↵ 发送', 'wba-hint'));
        box.append(ta, br);
        root.append(box);
      }
      if (s.chip) root.append(node('div', s.chip.text, 'wba-chip ' + (s.chip.ok ? 'ok' : 'bad')));
      if (s.reply) {
        const r = node('div', null, 'wba-reply');
        r.append(node('div', '会话回复', 'wba-rl'), renderMd(s.reply));
        root.append(r);
      }
      if (s.view && wi) root.append(workItemView(wi));
    }

    async function run1(a) {
      const text = a.input ? (s.draft[a.action] || '').trim() : null;
      if (a.input && !text) return;
      s.busy = a.action; s.chip = null; render();
      const res = await sendAction(a.action, a.ref, text);
      s.busy = null;
      if (res.ok) {
        if (a.input) { s.draft[a.action] = ''; if (a.action === 'run_send') s.open = null; }
        if (a.action === 'session_send') s.reply = res.result && res.result.reply || '';
        s.chip = { ok: true, text: (res.message || '完成') };
      } else s.chip = { ok: false, text: LABEL[a.action] + '失败：' + (res.message || res.status || '未知错误') };
      render();
      if (res.ok) {
        afterSuccess();
        setTimeout(() => { if (s.chip && s.chip.ok) { s.chip = null; render(); } }, 8000);
      }
    }

    render();
    return root;
  }

  /* ---------------- shared work-item quick triage (overview.html & work-items.html) ---------------- */
  const stop = e => e.stopPropagation();
  const WI_TRIAGE = new Map();
  function wiTriageState(ref) {
    let s = WI_TRIAGE.get(ref);
    if (!s) WI_TRIAGE.set(ref, s = {
      open: null, field: null, placeholder: '', draft: '', busy: false, msg: null,
      priority: null, listeners: new Set(),
    });
    return s;
  }
  function isUnreproducedBug(wi) {
    const kind = String((wi && (wi.type || wi.kind)) || '').toLowerCase();
    return kind === 'bug' && !(wi && wi.repro);
  }
  async function sendWorkItemDecide(wi, decision, extra) {
    const ref = wi && (wi.alias || wi.number || wi.id || wi.ref);
    if (!ref) return { ok: false, status: 'error', message: 'missing work item ref' };
    const payload = Object.assign({ action: 'work_item_decide', work_item: ref, decision }, extra || {});
    if (wi.updated_at) payload.expect_updated_at = wi.updated_at;
    let res;
    try {
      const ctl = new AbortController(); const to = setTimeout(() => ctl.abort(), 640000);
      try {
        res = await request('/api/action', {
          method: 'POST', signal: ctl.signal,
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        });
      } finally { clearTimeout(to); }
    } catch (e) {
      return { ok: false, status: 'error', message: e && e.name === 'AbortError' ? '等待超时' : ((e && e.message) ? e.message : String(e)) };
    }
    const j = await res.json().catch(() => null);
    if (!res.ok || !j || j.ok !== true) {
      return { ok: false, status: 'error', message: (j && (j.error || j.message)) || ('HTTP ' + res.status) };
    }
    return { ok: true, status: 'ok', data: j };
  }
  async function decideWorkItem(wi, decision, extra) {
    const r = await sendWorkItemDecide(wi, decision, extra);
    if (r.ok) afterSuccess();
    return r;
  }
  function workItemQuickActions(wi, opts) {
    opts = opts || {};
    const ref = wi && (wi.alias || wi.number || wi.id || wi.ref);
    if (!ref) return null;
    const pfx = opts.clsPrefix || 'wi-q';
    const okCls = opts.primaryClass || 'primary';
    const badCls = opts.dangerClass || 'danger';
    const compact = !!opts.compact;
    const rawPri = wi.priority || wi.pri;
    const priDefault = (rawPri && /^P[0-3]$/.test(rawPri)) ? rawPri : 'P2';
    const s = wiTriageState(ref);
    const wrap = opts.container || node('div', null, pfx + 'acts' + (compact ? ' compact' : ''));
    const formHost = opts.formHost || node('div');
    if (!opts.formHost) formHost.style.width = '100%';
    wrap.addEventListener('click', stop);

    const DECIDE_LABELS = { accept: '已接受', defer: '已推迟', decline: '已拒绝', needs_info: '已标待补充' };
    const emitInlineClose = () => {
      if (typeof document.dispatchEvent !== 'function') return;
      try {
        const ev = typeof Event === 'function' ? new Event('wb-inline-close') : { type: 'wb-inline-close' };
        document.dispatchEvent(ev);
      } catch (_) { /* minimal DOM harness */ }
    };
    const isInlineInput = el => !!(el && el.classList && (el.classList.contains(pfx + 'input') || el.classList.contains(pfx + 'sel')));
    const notifyAll = () => {
      const prevActive = document.activeElement;
      const wasInlineInput = isInlineInput(prevActive);
      for (const entry of [...s.listeners]) {
        if (entry.wrap !== wrap && entry.wrap.isConnected === false) {
          s.listeners.delete(entry);
          continue;
        }
        entry.render();
      }
      // Removing or replacing a focused inline input does not fire focusout in browsers.
      const curActive = document.activeElement;
      const stillEditing = curActive && curActive.isConnected !== false && isInlineInput(curActive);
      if (wasInlineInput && prevActive.isConnected === false && !stillEditing) {
        emitInlineClose();
      }
    };
    async function submitDecision(decision, extra) {
      if (s.busy) return;
      s.busy = true;
      s.msg = { text: '提交中…', err: false };
      notifyAll();
      const res = await sendWorkItemDecide(wi, decision, extra);
      s.busy = false;
      if (res.ok) {
        s.open = null; s.field = null; s.draft = ''; s.priority = null;
        const lbl = DECIDE_LABELS[decision] || '已处理';
        const msg = { text: lbl, err: false };
        s.msg = msg;
        if (typeof opts.onNotify === 'function') opts.onNotify(ref + ' ' + lbl, false);
        setTimeout(() => { if (s.msg === msg) { s.msg = null; notifyAll(); } }, 8000);
      } else {
        s.msg = { text: '失败：' + res.message, err: true };
        if (typeof opts.onNotify === 'function') opts.onNotify('操作失败：' + res.message, true);
      }
      // Close inline form and sync sibling panes before requesting snapshot refresh.
      notifyAll();
      if (res.ok) afterSuccess();
    }

    function renderQuick() {
      wrap.replaceChildren();
      formHost.replaceChildren();
      let priSel = null;
      if (opts.showPriority) {
        priSel = node('select', null, pfx + 'sel');
        priSel.title = '接受优先级';
        priSel.disabled = s.busy;
        for (const p of ['P0', 'P1', 'P2', 'P3']) {
          const o = node('option', p); o.value = p; priSel.append(o);
        }
        priSel.value = s.priority || priDefault;
        priSel.addEventListener('change', () => { s.priority = priSel.value; });
        wrap.append(priSel);
      }
      const mkBtn = (label, cls, onClick) => {
        const b = node('button', label, pfx + 'btn' + (cls ? ' ' + cls : ''));
        b.type = 'button';
        b.disabled = s.busy;
        b.addEventListener('click', e => { e.stopPropagation(); onClick(); });
        return b;
      };
      const openInline = (openKey, field, placeholder) => {
        if (s.busy) return;
        if (s.open !== openKey) {
          s.draft = '';
          s.msg = null;
        }
        s.open = openKey; s.field = field; s.placeholder = placeholder;
        notifyAll();
        const inp = formHost.querySelector('input');
        if (inp) inp.focus();
      };
      const acceptBtn = mkBtn('接受', okCls, () => {
        if (s.busy) return;
        const pri = priSel ? priSel.value : (s.priority || priDefault);
        if (isUnreproducedBug(wi)) {
          openInline('repro', 'repro', '复现证据（bug 接受必填）…');
          return;
        }
        submitDecision('accept', { priority: pri });
      });
      const deferBtn = mkBtn('推迟', '', () => openInline('defer', 'reason', '推迟原因…'));
      const declineBtn = mkBtn('拒绝', badCls, () => openInline('decline', 'reason', '拒绝原因…'));
      wrap.append(acceptBtn, deferBtn, declineBtn);
      if (opts.showNeedsInfo) {
        wrap.append(mkBtn('待补充', '', () => openInline('needs_info', 'waiting_on', '等待谁回复…')));
      }
      if (opts.decideHref) {
        const a = node('a', opts.decideLabel || '待决策', pfx + 'btn qlink');
        a.href = opts.decideHref;
        wrap.append(a);
      } else if (typeof opts.onNavigateDecide === 'function') {
        wrap.append(mkBtn(opts.decideLabel || '待决策', 'qlink', () => opts.onNavigateDecide()));
      }
      const msgEl = node('span', s.msg ? s.msg.text : '', pfx + 'msg' + (s.msg && s.msg.err ? ' err' : ''));
      wrap.append(msgEl);
      if (!opts.formHost) wrap.append(formHost);

      if (s.open) {
        const activeOpen = s.open;
        const activeField = s.field;
        const f = node('div', null, pfx + 'form');
        const inp = node('input', null, pfx + 'input');
        inp.type = 'text';
        inp.placeholder = s.placeholder || '';
        inp.value = s.draft || '';
        inp.disabled = s.busy;
        inp.addEventListener('click', stop);
        inp.addEventListener('input', () => { s.draft = inp.value; });
        const submit = () => {
          if (s.busy || !activeOpen) return;
          const val = (s.draft || inp.value || '').trim();
          if (!val) {
            const what = activeField === 'waiting_on' ? '等待对象' : (activeField === 'repro' ? '复现证据' : '原因');
            s.msg = { text: '请填写' + what, err: true };
            msgEl.className = pfx + 'msg err';
            msgEl.textContent = s.msg.text;
            inp.focus();
            return;
          }
          const extra = activeOpen === 'repro'
            ? { priority: priSel ? priSel.value : (s.priority || priDefault), repro: val }
            : { [activeField]: val };
          submitDecision(activeOpen === 'repro' ? 'accept' : activeOpen, extra);
        };
        const closeInline = () => {
          s.open = null; s.field = null; s.draft = ''; s.msg = null;
          if (document.activeElement === inp && typeof inp.blur === 'function') inp.blur();
          notifyAll();
          emitInlineClose();
        };
        const okBtn = mkBtn('确认', okCls, submit);
        const cancelBtn = mkBtn('取消', '', closeInline);
        inp.addEventListener('keydown', e => {
          if (e.key === 'Enter') { e.stopPropagation(); submit(); }
          else if (e.key === 'Escape') { e.stopPropagation(); closeInline(); }
        });
        f.append(inp, okBtn, cancelBtn);
        formHost.append(f);
      }
    }
    for (const entry of [...s.listeners]) {
      if (entry.wrap === wrap || entry.wrap.isConnected === false) {
        s.listeners.delete(entry);
      }
    }
    s.listeners.add({ wrap, render: renderQuick });
    renderQuick();
    return { wrap, formHost, state: s, render: renderQuick };
  }

  window.WBActions = {
    buttons,
    post,
    decideWorkItem,
    workItemQuickActions,
    isUnreproducedBug,
    setRefresh(fn) { refreshFn = fn; },
  };
})();
