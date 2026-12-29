/* WBQuestions: shared "待决策" component for the loome workbench prototypes.
 *
 *   const inst = WBQuestions.mount(container, data, { mode: 'panel' | 'inline', filter, keyboard, onAnswered });
 *   WBQuestions.update(data);          // every mounted instance
 *   inst.update(data); inst.setFilter(f); inst.destroy();
 *   WBQuestions.normalize(data)        // -> open questions with context + opener
 *   WBQuestions.count(data, filter)    // -> number of answerable open questions
 *   WBQuestions.panel(data, opts)      // slide-over side panel hosting an instance
 *
 * filter: a function(q) or { run_id, run_ids, ids, work_item_ref }.
 * Security: every string from data.json is untrusted; DOM is built with textContent only.
 * `?mock=1` in the page URL fakes /api/token and /api/answer client-side (nothing is submitted).
 */
(function () {
  'use strict';

  const MOCK = /[?&]mock=1(?:&|$)/.test(location.search);
  const DRAFT_KEY = 'wbq-draft:v1';
  const MOCK_KEY = 'wbq-mock-closed:v1';
  const ANSWERABLE_ORIGINS = { run: 1, record: 1, chat_thread: 1 };

  /* ---------------- small helpers ---------------- */
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = String(v);
      else if (k === 'style') el.setAttribute('style', v);
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (k === 'checked' || k === 'disabled' || k === 'value' || k === 'open') el[k] = v;
      else el.setAttribute(k, v === true ? '' : String(v));
    }
    add(el, kids);
    return el;
  }
  function add(el, kids) {
    for (const k of kids) {
      if (k == null || k === false) continue;
      if (Array.isArray(k)) add(el, k);
      else el.append(k instanceof Node ? k : document.createTextNode(String(k)));
    }
  }
  const str = v => (v == null ? '' : String(v));
  const one = s => str(s).replace(/\s+/g, ' ').trim();
  const clip = (s, n) => { s = one(s); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
  function ts(v) { if (v == null || v === '') return 0; if (typeof v === 'number') return v; const t = Date.parse(v); return isNaN(t) ? 0 : t; }
  function dur(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) return s + ' 秒'; const m = Math.round(s / 60); if (m < 60) return m + ' 分钟';
    const hh = Math.round(m / 60); if (hh < 48) return hh + ' 小时'; return Math.round(hh / 24) + ' 天';
  }
  const rel = t => (t ? dur(Date.now() - t) + '前' : '');
  function abs(t) { if (!t) return ''; const d = new Date(t); const p = n => String(n).padStart(2, '0'); return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; }
  const tilde = p => str(p).replace(/^\/Users\/[^/]+/, '~');
  const shortRun = id => { const m = str(id).match(/-([0-9a-f]{6})$/); return m ? m[1] : str(id).slice(0, 10); };
  const LEADING_ID_RE = /^(?:WI|IT|IN|H|D|OR)-[0-9A-Za-z-]+(?:\s*[·•—–:-]\s*|\s+)/;
  const REF_ID_RE = /\b((?:WI|IT|IN|D|H|OR)-[0-9A-Za-z-]+)\b/g;
  const PREF_KEY = 'wbq-pref:v1';
  const MISSING_FIELD_ZH = {
    git_stats: '代码变更统计',
    diff: '代码差异',
    review: '评审详情',
    tests: '测试结果',
    worktree: '工作目录',
    branch: '分支信息',
    summary: '任务摘要',
    outcome: '执行结果',
  };
  function stripLeadingId(s) {
    const t = one(s);
    const stripped = t.replace(LEADING_ID_RE, '').trim();
    return stripped ? stripped : t;
  }
  function loadPref() {
    try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') || {}; } catch (e) { return {}; }
  }
  function savePref(p) {
    try { localStorage.setItem(PREF_KEY, JSON.stringify(p)); } catch (e) { /* quota */ }
  }
  function urlParam(k) {
    try {
      if (typeof URLSearchParams === 'function') return new URLSearchParams(location.search).get(k);
    } catch (e) { /* ignore */ }
    return null;
  }
  function setUrlParam(k, v) {
    try {
      if (typeof history === 'undefined' || !history.replaceState || typeof URLSearchParams !== 'function') return;
      const p = new URLSearchParams(location.search);
      if (v == null || v === '') p.delete(k);
      else p.set(k, String(v));
      const s = p.toString();
      const next = (location.pathname || '') + (s ? '?' + s : '') + (location.hash || '');
      history.replaceState(null, '', next);
    } catch (e) { /* ignore */ }
  }
  function refMapOf() {
    return (lastData && lastData.ref_map && typeof lastData.ref_map === 'object') ? lastData.ref_map : {};
  }
  function renderRefText(text, customMap) {
    const s = str(text);
    const map = customMap || refMapOf();
    const frag = document.createDocumentFragment();
    if (!s) return frag;
    if (!map || !Object.keys(map).length) {
      frag.append(document.createTextNode(s));
      return frag;
    }
    let last = 0;
    REF_ID_RE.lastIndex = 0;
    let m;
    while ((m = REF_ID_RE.exec(s)) !== null) {
      const id = m[1];
      if (!Object.hasOwn(map, id)) continue;
      const info = map[id];
      if (!info || !info.title) continue;
      if (m.index > last) frag.append(document.createTextNode(s.slice(last, m.index)));
      const tipParts = [id, info.kind, info.status, info.title, info.summary].filter(Boolean);
      const chip = h('span', { class: 'wbq-ref', title: tipParts.join(' · '), 'data-ref': id },
        h('span', { class: 'wbq-ref-t', text: clip(stripLeadingId(info.title), 36) }),
        h('span', { class: 'wbq-ref-id mono', text: id }));
      frag.append(chip);
      last = m.index + m[0].length;
    }
    if (last < s.length) frag.append(document.createTextNode(s.slice(last)));
    return frag;
  }
  const OPS_ERROR_CODES = new Set([
    'ops_error', 'ops_recovery', 'malformed', 'empty', 'quota', 'timeout', 'unavailable',
    'review_malformed', 'review_empty', 'review_quota', 'review_timeout', 'review_unavailable',
    'intake_start_failed', 'clone_failed', 'branch_exists', 'runner',
    'main_not_synced', 'main_moved', 'main_dirty', 'prepare_failed', 'hitl_admission_denied',
    'rebase_conflict', 'check_timeout', 'fetch_failed', 'fetch_retries_exhausted',
    'model_not_found', 'pool_disabled', 'env_unhealthy', 'stranded_recovery_exhausted',
  ]);
  const FAIL_CODES = new Set([
    'fail', 'failed', 'error', 'blocked', 'changes_requested', 'must_fix', 'mismatch', 'incomplete',
    'review_must_fix', 'review_mismatch', 'review_incomplete', 'review_error', 'review_failed',
  ]);
  function isInformativeReview(r) {
    if (!r || typeof r !== 'object') return false;
    const st = typeof r.status === 'string' ? r.status.trim().toLowerCase() : '';
    const hasStatus = Boolean(st && st !== 'unknown');
    return hasStatus || Boolean(r.reason) || Boolean(r.code) || (Array.isArray(r.must_fix_summary) && r.must_fix_summary.length > 0);
  }
  function isInformativeApplyStatus(a) {
    if (!a || typeof a !== 'object') return false;
    const st = typeof (a.state || a.status) === 'string' ? String(a.state || a.status).trim().toLowerCase() : '';
    const hasState = Boolean(st && st !== 'unknown');
    return hasState || Boolean(a.reason) || Boolean(a.code) || Boolean(a.detail) || (Array.isArray(a.reasons) && a.reasons.length > 0);
  }
  function reviewOf(q) {
    const candidates = [q && q.review, q && q.context && q.context.review, q && q.context && q.context.run && q.context.run.review];
    for (const r of candidates) {
      if (isInformativeReview(r)) return r;
    }
    return null;
  }
  function applyStatusOf(q) {
    const candidates = [q && q.apply_status, q && q.context && q.context.apply_status, q && q.context && q.context.run && q.context.run.apply_status];
    for (const a of candidates) {
      if (isInformativeApplyStatus(a)) return a;
    }
    return null;
  }
  function gitStatsOf(q) {
    const candidates = [q && q.git_stats, q && q.context && q.context.git_stats, q && q.context && q.context.run && q.context.run.git_stats];
    for (const g of candidates) {
      if (Array.isArray(g) && g.length) return g;
      if (g && typeof g === 'object' && !Array.isArray(g) && Object.keys(g).length) return [g];
    }
    return null;
  }
  function laneOf(q) {
    if (!q) return 'owner';
    if (q.channel === 'ops_recovery' || q.admission_class === 'ops_recovery') return 'ops';
    if (q.op && q.op.notice) return 'info';
    if (q.answerable === false) return 'info';
    const triQ = q.triage?.queue || q.context?.triage?.queue;
    if (triQ === 'internal' || triQ === 'restricted') return 'info';
    if (q.lane === 'owner' || q.lane === 'ops' || q.lane === 'info') return q.lane;
    if (triQ === 'ops') return 'ops';
    const rev = reviewOf(q);
    if (rev && rev.status === 'ops_error') return 'ops';
    if (q.origin && typeof q.origin.failure_code === 'string' && OPS_ERROR_CODES.has(q.origin.failure_code.trim().toLowerCase())) return 'ops';
    return 'owner';
  }
  function scopeOf(q) {
    const sc = q && q.scope;
    if (sc && typeof sc === 'object' && sc.id) {
      return { id: String(sc.id), label: String(sc.label || sc.id), kind: String(sc.kind || 'scope') };
    }
    if (typeof sc === 'string' && sc) return { id: sc, label: sc, kind: 'scope' };
    const wi = (q && q.context && (q.context.work_item || (q.context.run && q.context.run.work_item))) || null;
    const repos = (Array.isArray(q?.repos) && q.repos.length ? q.repos : (wi && Array.isArray(wi.repos) ? wi.repos : []));
    if (repos.length) return { id: 'repo:' + repos[0], label: String(repos[0]), kind: 'repo' };
    return { id: 'unclassified', label: '其他', kind: 'fallback' };
  }
  function formatGitStatsLine(gs) {
    if (!Array.isArray(gs) || !gs.length) return [];
    return gs.map(item => {
      if (!item || typeof item !== 'object') return null;
      const ahead = item.commits_ahead ?? item.ahead;
      const hasCounts = item.files_changed != null || item.insertions != null || item.deletions != null;
      const parts = [
        item.repo || item.name || null,
        item.commit ? String(item.commit).slice(0, 7) : null,
        item.files_changed != null ? item.files_changed + ' 个文件' : null,
        item.insertions != null ? '+' + item.insertions : null,
        item.deletions != null ? '-' + item.deletions : null,
        ahead != null ? ahead + ' 提交' : null,
        (!hasCounts && item.shortstat) ? item.shortstat : null,
      ].filter(Boolean);
      return parts.length ? parts.join(' · ') : null;
    }).filter(Boolean);
  }
  function pyObj(v) { // activity.last_tool may arrive as a Python repr string
    if (!v) return null; if (typeof v === 'object') return v;
    const s = String(v); const n = s.match(/'name':\s*'([^']*)'/); const t = s.match(/'target':\s*'((?:[^'\\]|\\.)*)'/);
    return n ? { name: n[1], target: t ? t[1] : '' } : { name: s, target: '' };
  }

  /* ---------------- choices, openers, effects ---------------- */
  const CONT = 'answer and continue'; // a stopped run goes on with the answers to its own questions
  const C_LABEL = { [CONT]: '回答并继续', accept: '接受', rework: '返工', 'keep waiting': '知道了，先留着', 'save and remove': '保存后删除目录', 'keep folder': '保留目录', noted: '知道了', 'do not': '不要绕过',
    decline: '拒绝', defer: '推迟', needs_info: '待补充', duplicate: '重复', approve: '批准', reject: '拒绝' };
  const SUGGEST_ZH = { '接受': 'accept', '拒绝': 'decline', '推迟': 'defer', '待补充': 'needs_info', '重复': 'duplicate' };
  const CODE_ZH = { runner: '运行器异常退出', no_session: '宿主没有建立会话', no_commits: '运行结束但没有提交',
    needs_decision: '等你决定', blocked: '缺东西做不下去', nothing_to_do: '没有要做的了', timeout: '运行超时', model_not_found: '模型不可用',
    resume_attempts: '多次续接仍失败', head_unreadable: '读不到分支 HEAD', fetch_back_failed: '取回分支失败',
    clone_failed: '克隆仓库失败', no_remote_branch: '远端没有该分支', interrupted: '运行被中断', not_adopted: '未被接管',
    prepare_failed: '准备运行目录失败', item_not_ready: '条目未就绪', no_repo: '没有仓库' };
  const KIND_ZH = { epic: '史诗', feature: '功能', bug: 'Bug', improvement: '改进', chore: '杂务', task: '任务', work: '工作', question: '问题', research: '调研' };
  const REV = { safe: { t: '可撤销', c: 'safe', tip: '无副作用：只记录回答' }, rev: { t: '可撤销', c: 'rev', tip: '之后可以再改' },
    irrev: { t: '不可撤销', c: 'irrev', tip: '提交前需要逐项确认' }, unknown: { t: '后果看 agent', c: 'unk', tip: '由 agent 读答案决定' } };
  const FIELD = {
    priority: { label: '优先级', kind: 'select', options: ['P0', 'P1', 'P2', 'P3'] },
    auto_start: { label: '自动开工', kind: 'checkbox', text: '接受后自动排入自动驾驶开工 (auto_start)' },
    repro: { label: '复现证据', kind: 'text', ph: '复现脚本、失败单测或环境步骤（Bug 接受必填）' },
    reason: { label: '原因', kind: 'text', ph: '写给记录和提问人看的理由' },
    waiting_on: { label: '向谁补充信息', kind: 'input', ph: '提出人或负责补充信息的人（如钉钉名）' },
    revisit_at: { label: '再看日期', kind: 'date', ph: 'YYYY-MM-DD' },
    duplicate_of: { label: '重复于', kind: 'input', ph: '保留条目的编号，如 WI-20261127-003' },
    requester: { label: '向谁要信息', kind: 'input', ph: '提问人（如钉钉名）', note: 'loome 暂不支持此参数，只作备注' },
    target: { label: '重复于', kind: 'input', ph: '保留条目的编号，如 WI-20261127-003', note: 'loome 暂不支持此参数，只作备注；默认用预处理的 duplicate_of' },
    text: { label: '说明', kind: 'text', ph: '要返工什么、为什么' },
  };

  // opener × choice -> effect (from local/research/loome-workbench/hitl-audit.md §2)
  const EFFECTS = {
    H4: {
      accept: { effect: '只关闭这个问题并记下「接受」。不会合并、推送或部署分支——合并要你另行操作。', rev: 'safe', next: '无：只写 wake 文件，不恢复也不启动 run',
        pros: ['清掉待验收提醒'], cons: ['分支仍未合并，容易被遗忘'] },
      rework: { effect: '记录「返工」和说明，autopilot 将自动重建工作目录并带着意见与评审必改项继续返工。', rev: 'safe', next: '下一次 tick：自动重建 worktree 并继续返工',
        needs: ['text'], pros: ['意见自动注入并触发返工'] },
    },
    H6: {
      [CONT]: { effect: '把你的回答交给 run，它在原来的目录里接着做。不删除任何东西，也不等于批准合并、推送等操作。', rev: 'rev', next: '下一次 tick：run 带着回答继续', optional: ['text'] },
      'keep waiting': { effect: '只关闭这个问题。run 的目录和里面的改动都保留，run 不会自动恢复。', rev: 'safe', next: '无' },
      'keep folder': { effect: '关闭这个问题，保留 run 的目录和改动。', rev: 'safe', next: '无', cons: ['目录继续占用磁盘'] },
      'save and remove': { effect: '先把改动存到本机仓库的 refs/loome/saved/<run>，核对无误后删除 run 的目录；保存失败就不删。被忽略的文件等不在保存范围内，见原文。', rev: 'rev',
        next: '下一次 tick：保存、核对、删除目录', pros: ['释放磁盘，提交和改动可恢复'] },
    },
    'H6:prepare': {
      'keep waiting': { effect: '关闭后 autopilot 清零失败计数，下一次 tick 重新尝试准备这条工作项。', rev: 'rev', next: '下一次 tick：重新 prepare',
        cons: ['原因没解决的话，再失败 3 次会再问你'] },
    },
    'GATE:notice': { noted: { effect: '仅确认已知晓。不改权限，不改 run。', rev: 'safe', next: '无' } },
    'GATE:hard': { 'do not': { effect: '记录「不要绕过」。不改权限，不改 run。', rev: 'safe', next: '无' } },
    H1: { noted: { effect: '仅确认。真正的分拣决定（needs_info 或自己 work-item repro）要另做。', rev: 'safe', next: '无：需另行 work-item decide' } },
    work_item: {
      accept: { effect: '先校验预处理，再接受：建链接、按优先级入队，触发 work_item.accepted 回调；之后 work-item next/start 才开工。', rev: 'rev',
        next: '回调 + 工作项同步', needs: ['priority'], optional: ['reason'], pros: ['按建议推进'], cons: ['bug 必须已有复现，否则校验失败'] },
      decline: { effect: '拒绝这条工作项。declined 不在可再决定的状态里，之后改回要走其他命令。', rev: 'irrev', next: '回调 work_item.declined', needs: ['reason'] },
      defer: { effect: '推迟，之后可以再决定。', rev: 'rev', next: '回调', needs: ['reason'] },
      needs_info: { effect: '转为等待提问人补充信息。', rev: 'rev', next: '回调；等提问人回复', needs: ['reason'], optional: ['requester'] },
      duplicate: { effect: '标为重复，必要时把报告附到保留的条目。难以撤销。', rev: 'irrev', next: '回调', optional: ['target'] },
    },
    work_item_unpushed: {
      accept: { effect: '接受并入队（状态转为 ready）。可选优先级及是否自动开工；未复现 Bug 需填写复现证据。', rev: 'rev',
        next: '工作项同步；勾选自动开工后由 autopilot 调度', needs: ['priority'], optional: ['auto_start', 'reason'] },
      defer: { effect: '推迟，之后可以再决定，可选填再看日期。', rev: 'rev', next: '工作项同步', needs: ['reason'], optional: ['revisit_at'] },
      decline: { effect: '拒绝这条工作项。declined 不在可再决定的状态里，之后改回要走其他命令。', rev: 'irrev', next: '回调 work_item.declined', needs: ['reason'] },
      needs_info: { effect: '转为等待指定人员补充信息。', rev: 'rev', next: '回调；等回复或到期再分拣', needs: ['waiting_on'], optional: ['reason'] },
      duplicate: { effect: '标为重复，合并报告与链接到保留的条目。难以撤销。', rev: 'irrev', next: '工作项同步', needs: ['duplicate_of', 'reason'] },
    },
    telemetry_proposal: {
      accept: { effect: '将该遥测聚类创建为低优先级改进工作项（auto_start=True）并归档当前成员信号。', rev: 'rev', next: 'autopilot 自动拉起分支修复', optional: ['text'] },
      decline: { effect: '拒绝该遥测提案并归档当前成员信号，后续除非出现更新信号否则不再提醒。', rev: 'irrev', next: '归档成员信号，不创建工作项', optional: ['text'] },
    },
    evolve_proposal: {
      approve: { effect: '记录批准，后续按流程应用该演进提案。', rev: 'rev', next: '进入应用流程' },
      reject: { effect: '拒绝并关闭该演进提案。', rev: 'irrev', next: '不再应用', optional: ['text'] },
      defer: { effect: '暂不处理，保留后续再议。', rev: 'rev', next: '保持挂起', optional: ['text'] },
    },
    failure_escalation: {
      '*': { effect: '记录你的决定并交给失败分拣流程处理。', rev: 'rev', next: '由失败分拣流程继续', optional: ['text'] },
    },
    cleanup_plan: {
      '清理': { effect: '先保存提交引用再清理清单中的分支和工作树。被忽略的文件不保存。', rev: 'irrev', next: '重新执行清理命令时生效' },
      '不清理': { effect: '保留清单中的所有分支和工作树。', rev: 'safe', next: '无' },
      'do not': { effect: '保留限制，不清理分支或工作树。', rev: 'safe', next: '无' },
    },
    chat: { '*': { effect: '答复原样发回聊天线程。已发出的回复无法撤回。', rev: 'irrev', next: 'outlet 回复' } },
    stops: { '*': { effect: '关闭停靠请求并把答案交给 agent，由 agent 读答案决定怎么做。', rev: 'unknown', next: '无自动动作' },
      'do not': { effect: '记录「不要做」，关闭停靠请求。', rev: 'safe', next: '无' } },
    free: { '*': { effect: '把你写的文字作为答案交回。', rev: 'unknown', next: '由来源处理', needs: ['text'] } },
    generic: { '*': { effect: '仅记录你的回答。', rev: 'safe', next: '无' } },
  };
  const GROUP_ORDER = ['work_item', 'telemetry_proposal', 'evolve_proposal', 'H4', 'H6', 'H6:prepare', 'GATE:hard', 'cleanup_plan', 'failure_escalation', 'H1', 'stops', 'chat', 'free', 'GATE:notice', 'generic', 'notice'];

  function inferGate(q) {
    if (q.gate) return q.gate;
    const c = q.choices.join('/');
    if (q.hitl_type === 'acceptance_release' && c === 'accept/rework') return 'H4';
    if (c === 'keep waiting' || c === 'save and remove/keep folder') return 'H6';
    if (q.hitl_type === 'permission_admin' && (c === 'noted' || c === 'do not')) return 'GATE';
    if (q.hitl_type === 'triage_decision' && c === 'noted' && /not reproduced/i.test(q.title)) return 'H1';
    return null;
  }
  function opener(q) {
    const o = q.origin || {}, p = q.payload || null, pk = p && p.kind, g = inferGate(q), t = str(q.title);
    if (o.kind === 'notice' || pk === 'notice') return { key: 'notice', table: null, gate: g, notice: true };
    if (pk === 'telemetry_proposal' || (o.kind === 'record' && o.record_kind === 'telemetry_cluster')) {
      return { key: 'telemetry_proposal', table: 'telemetry_proposal', gate: g };
    }
    if (pk === 'evolve_proposal' || o.kind === 'evolve') {
      return { key: 'evolve_proposal', table: 'evolve_proposal', gate: g, notice: !ANSWERABLE_ORIGINS[o.kind] };
    }
    if (pk === 'failure_escalation' || (o.kind === 'record' && o.record_kind === 'failure_triage')) {
      return { key: 'failure_escalation', table: 'failure_escalation', gate: g };
    }
    if (pk === 'stop_gate') {
      return { key: 'stops:' + (g || p.gate || '?'), table: 'stops', gate: g || p.gate };
    }
    if (!ANSWERABLE_ORIGINS[o.kind]) return { key: 'notice', table: null, gate: g, notice: true };
    if ((p && p.subtype === 'cleanup_plan') || (o.kind === 'record' && o.record_kind === 'branch_cleanup')) {
      return { key: 'cleanup_plan', table: 'cleanup_plan', gate: g || 'delete' };
    }
    if (pk === 'work_item_triage' || (o.kind === 'record' && o.record_kind === 'work_item')) return { key: 'work_item', table: 'work_item', gate: g };
    if (pk === 'h4_branch_ready' || g === 'H4') return { key: 'H4', table: 'H4', gate: g || 'H4' };
    if (pk === 'h6_run_question' || g === 'H6') {
      if (p && p.kind === 'h6_run_question') {
        if (p.subtype === 'prepare_failed') return { key: 'H6:prepare', table: 'H6:prepare', gate: g || 'H6', code: p.code || '?' };
        if (p.subtype === 'environment') return { key: 'H6:environment', table: 'H6', gate: g || 'H6', code: p.cause || 'environment' };
        return { key: 'H6:' + (p.code || '?'), table: 'H6', gate: g || 'H6', code: p.code || '?' };
      }
      const pm = t.match(/cannot be prepared \(([\w-]+)\)/);
      if (pm) return { key: 'H6:prepare', table: 'H6:prepare', gate: g, code: pm[1] };
      const m = t.match(/needs a person \(([\w-]+)\)/) || str(q.body).match(/`manual`:\s*([\w-]+)/);
      const code = (m && m[1]) || (q.context.run && q.context.run.error_code) || '?';
      return { key: 'H6:' + code, table: 'H6', gate: g, code };
    }
    if (pk === 'hard_gate' || g === 'GATE') return (q.hard_gate || q.choices.includes('do not')) ? { key: 'GATE:hard', table: 'GATE:hard', gate: g || 'GATE' } : { key: 'GATE:notice', table: 'GATE:notice', gate: g || 'GATE' };
    if (pk === 'repro_notice' || g === 'H1') return { key: 'H1', table: 'H1', gate: g || 'H1' };
    if (o.kind === 'record' && o.record_kind === 'work_item_stop') return { key: 'stops:' + (g || '?'), table: 'stops', gate: g };
    if (o.kind === 'chat_thread') return { key: 'chat', table: 'chat', gate: g };
    if (!q.choices.length) return { key: 'free', table: 'free', gate: g };
    return { key: 'generic:' + (q.hitl_type || '?'), table: 'generic', gate: g };
  }
  function baseKey(key) { return key.startsWith('H6:') && key !== 'H6:prepare' ? 'H6' : key.split(':')[0] === 'stops' ? 'stops' : key.split(':')[0] === 'generic' ? 'generic' : key; }
  function effectOf(q, choice) {
    const tbl = q.unpushed ? EFFECTS.work_item_unpushed : (EFFECTS[q.op.table] || EFFECTS.generic);
    const base = tbl[choice] || tbl['*'] || (choice === 'do not' ? EFFECTS['GATE:hard']['do not'] : EFFECTS.generic['*']);
    const pe = q.payload && q.payload.choice_effects && q.payload.choice_effects[choice];
    const e = pe && typeof pe === 'object'
      ? Object.assign({}, base, {
          effect: pe.effect || base.effect,
          next: pe.next || base.next,
          rev: pe.reversible === false ? 'irrev' : (pe.reversible === true ? (base.rev === 'safe' ? 'safe' : 'rev') : base.rev),
        })
      : base;
    if (q.unpushed && choice === 'accept' && q.context.work_item) {
      const wi = q.context.work_item;
      const needs = ['priority'];
      const opt = ['auto_start'];
      if ((wi.type || wi.kind) === 'bug' && !wi.repro) needs.push('repro');
      if (wi.status === 'ready' && wi.questions_open) needs.push('reason');
      else opt.push('reason');
      return Object.assign({}, e, { needs, optional: opt });
    }
    return e;
  }
  function choicesOf(q) {
    const cs = q.choices.slice();
    if (q.hard_gate && !cs.includes('do not')) cs.push('do not');
    if (!cs.length && q.op.table === 'free') cs.push('*text');
    const rec = q.rec && cs.includes(q.rec.choice) ? q.rec.choice : null;
    if (rec) { cs.splice(cs.indexOf(rec), 1); cs.unshift(rec); }
    return cs;
  }
  const choiceLabel = c => (c === '*text' ? '写回答' : C_LABEL[c] || c);

  /* ---------------- normalisation ---------------- */
  function parseDenials(body) {
    const out = [];
    for (const line of str(body).split('\n')) {
      const m = line.match(/^- (\S+) \(class (\w+), source ([\w-?]+)\)(?::\s*(.*))?$/);
      if (m) out.push({ tool: m[1], class: m[2], source: m[3], detail: m[4] || '' });
    }
    return out;
  }
  function parseWorkItemBody(body) {
    const r = {}; const lines = str(body).split('\n');
    for (let i = 0; i < lines.length; i++) {
      const l = lines[i].trim();
      let m;
      if ((m = l.match(/^建议\s*(\S+)(?:\s+(P[0-3]))?/))) { r.suggest = m[1]; r.priority = m[2] || null; r.choice = SUGGEST_ZH[m[1]] || null; }
      else if ((m = l.match(/^理由[:：]\s*(.*)$/))) r.reason = m[1];
      else if ((m = l.match(/^摘要[:：]\s*(.*)$/))) r.summary = m[1];
      else if (/^待你回答[:：]?$/.test(l)) { r.asks = []; while (i + 1 < lines.length && /^\s*\d+[.、]/.test(lines[i + 1])) r.asks.push(lines[++i].trim()); }
      else if ((m = l.match(/(?:重复于|duplicate[_ ]of)[:：\s]+(\S+)/i))) r.target = m[1];
    }
    return r;
  }
  function prepOf(wi) { // context.work_item.prep from feed.py: {summary, questions, confidence, path, digest{decision, priority, reason, duplicate_of, attach_to}}
    const p = wi && wi.prep; if (!p) return {};
    const d = p.digest || {}; const r = {};
    const dec = d.decision || d.suggestion; if (dec) { r.choice = String(dec); r.suggest = C_LABEL[dec] || dec; }
    if (d.priority) r.priority = d.priority; if (d.reason) r.reason = d.reason;
    if (p.summary) r.summary = p.summary; if (Array.isArray(p.questions) && p.questions.length) r.asks = p.questions.map(str);
    if (d.duplicate_of || d.attach_to) r.target = d.duplicate_of || d.attach_to;
    if (p.confidence) r.confidence = p.confidence; if (p.path) r.path = p.path;
    return r;
  }
  function pick(o, ...keys) { if (!o) return undefined; for (const k of keys) if (o[k] != null && o[k] !== '') return o[k]; return undefined; }

  function runContext(r, d) {
    const act = (d.activity || {})[r.session_id] || null;
    const links = d.links || {};
    const wid = (links.run_work_item || {})[r.run_id] || r.work_item_ref;
    const wi = wid && (links.work_item_by_id || {})[wid];
    return Object.assign({}, r, {
      work_item_label: wi ? (wi.number || wi.alias) : null, work_item_title: wi ? wi.title : null,
      last_activity: act ? { last_tool: act.last_tool, last_assistant_text: act.last_assistant_text, todos: act.todos, last_event_at: act.last_event_at } : null,
    });
  }
  const BLOCK_ZH = { state: '条目现在的状态不允许。', needs_repro: '这个 bug 还没有复现记录，现在不能接受；要先复现。', no_one_to_ask: '这条没有登记诉求人，没有人可以补充信息。',
    no_duplicate_target: '预处理没有找到重复的条目。', duplicate_target_closed: '重复的那条已经关闭。' };
  function blockedChoices(q) {
    const wi = q.context.work_item; const out = {};
    // Current loome sends only workable choices and the reason for each one left out; older questions fall through to the checks below.
    if (wi && wi.blocked) { for (const [c, code] of Object.entries(wi.blocked)) out[c] = BLOCK_ZH[code] || '原因：' + code; return out; }
    if (q.op.table !== 'work_item' || !wi || wi.has_repro === undefined) return out;
    const has = c => q.choices.includes(c);
    if ((wi.type || wi.kind) === 'bug' && !wi.has_repro && has('accept')) out.accept = '这个 bug 还没有复现记录，现在不能接受；要先复现。';
    if (!wi.requester && has('needs_info')) out.needs_info = '这条没有登记诉求人，没有人可以补充信息。';
    const dg = (wi.prep && wi.prep.digest) || {};
    if (!dg.duplicate_of && !dg.attach_to && has('duplicate')) out.duplicate = '预处理没有找到重复的条目。';
    return out;
  }
  function workItemContext(ref, d) {
    const L = d.loome || {}; const links = d.links || {};
    const wiList = Array.isArray(L.work_items) ? L.work_items : ((L.work_items && L.work_items.open) || []);
    const wi = wiList.find(x => x.id === ref) || (links.work_item_by_id || {})[ref];
    return wi ? Object.assign({ id: ref }, wi) : null;
  }

  /* ---------------- H4 root-work-item aggregation & dedup (D-64f9fa9e) ---------------- */
  function isH4Q(q) {
    return !!(q && !q.hard_gate && q.op && q.op.table === 'H4' &&
      Array.isArray(q.choices) && q.choices.includes('accept') && q.choices.includes('rework'));
  }
  function buildWiIndex(d) {
    const idx = new Map();
    const L = (d && d.loome) || {};
    const links = (d && d.links) || {};
    const linked = Object.entries(links.work_item_by_id || {})
      .filter(([, raw]) => raw && typeof raw === 'object')
      .map(([id, raw]) => Object.assign({ id }, raw));
    const lists = [
      linked,
      (L.work_items && L.work_items.referenced) || [],
      Array.isArray(L.work_items) ? L.work_items : ((L.work_items && L.work_items.open) || []),
    ];
    for (const arr of lists) {
      for (const raw of arr) {
        if (!raw || typeof raw !== 'object') continue;
        let prev = null;
        for (const k of [raw.id, raw.alias, raw.number, raw.full_number]) {
          if (k && idx.has(String(k))) { prev = idx.get(String(k)); break; }
        }
        const merged = prev ? Object.assign({}, prev, raw) : raw;
        for (const k of [merged.id, merged.alias, merged.number, merged.full_number]) {
          if (k) idx.set(String(k), merged);
        }
      }
    }
    return idx;
  }
  function resolveRootWi(ref, wiIdx) {
    if (!ref) return { key: null, wi: null, root: null };
    const start = wiIdx.get(String(ref)) || null;
    if (!start) return { key: String(ref), wi: null, root: null };
    let cur = start;
    const seen = new Set();
    for (let i = 0; i < 20; i++) {
      const cid = String(cur.id || cur.alias || '');
      if (cid && seen.has(cid)) break;
      if (cid) seen.add(cid);
      if (!cur.parent) break;
      const p = wiIdx.get(String(cur.parent));
      if (!p) break;
      cur = p;
    }
    return { key: String(cur.id || cur.alias || cur.number || ref), wi: start, root: cur };
  }
  function aggStatus(values) {
    if (!values || !values.length) return 'unknown';
    const norm = values.map(v => (v ? String(v).trim().toLowerCase() : 'unknown'));
    const pending = new Set(['pending', 'running', 'in_progress', 'queued', 'waiting']);
    const pass = new Set(['pass', 'passed', 'ok', 'clean', 'approved', 'accepted']);
    if (norm.some(v => FAIL_CODES.has(v))) return 'fail';
    if (norm.some(v => OPS_ERROR_CODES.has(v))) return 'ops_error';
    if (norm.some(v => pending.has(v))) return 'pending';
    if (norm.every(v => pass.has(v))) return 'pass';
    if (norm.some(v => pass.has(v))) return 'partial';
    return 'unknown';
  }
  function h4SortKey(q) {
    return [str(q.created_at), str(q.updated_at || q.created_at), str(q.id)];
  }
  function cmpH4Desc(a, b) {
    const ka = h4SortKey(a), kb = h4SortKey(b);
    for (let i = 0; i < 3; i++) {
      if (ka[i] !== kb[i]) return kb[i] > ka[i] ? 1 : -1;
    }
    return 0;
  }
  function annotateAndDedupH4(out, d) {
    const h4s = out.filter(isH4Q);
    if (!h4s.length) return out;
    const serverGroups = Array.isArray(d?.h4_groups)
      ? d.h4_groups
      : (Array.isArray(d?.loome?.h4_groups) ? d.loome.h4_groups : null);
    if (serverGroups && serverGroups.length) {
      const superseded = new Set();
      const childMeta = new Map();
      for (const g of serverGroups) {
        for (const sid of (g.superseded_ids || [])) superseded.add(sid);
        for (const c of (g.items || [])) childMeta.set(c.item_id, { g, c });
      }
      const kept = [];
      for (const q of out) {
        if (isH4Q(q) && superseded.has(q.id)) continue;
        if (isH4Q(q) && childMeta.has(q.id)) {
          const { g, c } = childMeta.get(q.id);
          q.h4_group_key = g.group_key;
          q.root_work_item = g.root_work_item || null;
          q.superseded_ids = Array.isArray(c.superseded_ids) ? c.superseded_ids.slice() : [];
          q.h4_test_status = c.test_status || 'unknown';
          const rev = reviewOf(q);
          q.h4_review_status = (rev && rev.status && rev.status !== 'unknown') ? rev.status : (c.review_status || 'unknown');
          if (c.branch && !(q.context.run && q.context.run.branch)) {
            q.context.run = Object.assign({}, q.context.run || {}, { branch: c.branch, work_item_ref: c.work_item_ref });
          }
        }
        kept.push(q);
      }
      return kept;
    }
    const wiIdx = buildWiIndex(d);
    const byWi = new Map();
    for (const q of h4s) {
      const r = q.context.run || {};
      const wiRef = r.work_item_ref || q.origin.ref || null;
      const resolved = wiRef ? resolveRootWi(wiRef, wiIdx) : { key: q.run_id || q.id, wi: null, root: null };
      const dedupKey = wiRef ? String((resolved.wi && (resolved.wi.id || resolved.wi.alias)) || wiRef) : String(q.run_id || q.id);
      if (!byWi.has(dedupKey)) byWi.set(dedupKey, []);
      byWi.get(dedupKey).push({ q, resolved, wiRef });
    }
    const dropIds = new Set();
    for (const entries of byWi.values()) {
      entries.sort((a, b) => cmpH4Desc(a.q, b.q));
      const { q, resolved, wiRef } = entries[0];
      const sup = entries.slice(1).map(e => e.q.id);
      for (const sid of sup) dropIds.add(sid);
      const root = resolved.root;
      const r = q.context.run || {};
      q.h4_group_key = resolved.key || q.run_id || q.id;
      q.root_work_item = root ? {
        id: root.id || null,
        ref: root.number || root.alias || root.id || q.h4_group_key,
        title: root.title || q.title,
        status: root.status || null,
        repos: Array.isArray(root.repos) ? root.repos.slice() : [],
      } : {
        id: null,
        ref: wiRef || q.h4_group_key,
        title: (resolved.wi && resolved.wi.title) || r.work_item_title || q.title,
        status: null,
        repos: resolved.wi && Array.isArray(resolved.wi.repos) ? resolved.wi.repos.slice() : [],
      };
      q.superseded_ids = sup;
      q.h4_test_status = 'unknown';
      q.h4_review_status = (reviewOf(q) && reviewOf(q).status) || 'unknown';
    }
    return out.filter(q => !(isH4Q(q) && dropIds.has(q.id)));
  }
  function groupH4Questions(qs) {
    const map = new Map();
    for (const q of qs) {
      if (!isH4Q(q)) continue;
      const key = q.h4_group_key || q.run_id || q.id;
      if (!map.has(key)) {
        map.set(key, {
          group_key: key,
          root_work_item: q.root_work_item || { ref: refOf(q) || key, title: whatTitle(q), repos: [] },
          items: [],
          superseded_ids: [],
          branches: [],
        });
      }
      const g = map.get(key);
      g.items.push(q);
      for (const sid of (q.superseded_ids || [])) if (!g.superseded_ids.includes(sid)) g.superseded_ids.push(sid);
      const r = q.context.run || {};
      if (r.branch) g.branches.push(r.branch);
    }
    for (const g of map.values()) {
      g.branches = [...new Set(g.branches)];
      g.summary = {
        total_active: g.items.length,
        total_superseded: g.superseded_ids.length,
        tests: aggStatus(g.items.map(q => q.h4_test_status || 'unknown')),
        review: aggStatus(g.items.map(q => q.h4_review_status || 'unknown')),
      };
    }
    return [...map.values()];
  }

  let mockClosed = {};
  try { mockClosed = MOCK ? JSON.parse(sessionStorage.getItem(MOCK_KEY) || '{}') : {}; } catch (e) { mockClosed = {}; }

  function isAutoHandledWorkItem(item) {
    if (!item || typeof item !== 'object') return false;
    if (item.agent_auto_handled === true) return true;
    if (item.agent_auto_handled === false) return false;
    if (item.gated === true) return false;
    if (item.status !== 'intake' || (item.bucket && item.bucket !== 'work')) return false;
    const rm = item.rule_match;
    if (!rm || typeof rm !== 'object' || !(rm.auto_start === true || Boolean(rm.by))) return false;
    const prep = item.prep && typeof item.prep === 'object' ? item.prep : null;
    const freshDigest = item.prep_state === 'fresh' && prep && prep.digest && typeof prep.digest === 'object' ? prep.digest : null;
    const kind = item.type || item.kind;
    const digKind = freshDigest && (freshDigest.type || freshDigest.kind);
    if ((kind !== 'bug' && digKind !== 'bug') || item.repro || item.repro_attempt) return false;
    if (item.prep_state === 'fresh' && prep && Array.isArray(prep.questions) && prep.questions.length > 0) return false;
    return true;
  }

  function normalize(d) {
    if (!d) return [];
    const L = d.loome || {}; const links = d.links || {};
    const runs = new Map();
    for (const arr of Object.values(L.runs || {})) for (const r of arr || []) runs.set(r.run_id, r);
    const src = Array.isArray(d.questions) ? d.questions : (L.hitl || []);
    const out = [];
    let mockWi = 0;
    for (const raw of src) {
      if (!raw || !raw.id || (raw.status && raw.status !== 'open') || (MOCK && mockClosed[raw.id])) continue;
      const q = Object.assign({}, raw);
      q.origin = Object.assign({}, raw.origin || {}); q.choices = (raw.choices || []).map(str);
      q.title = str(raw.title); q.body = str(raw.body);
      q.updated_at = raw.updated_at || raw.created_at || '';
      q.run_id = q.origin.run_id || (links.hitl_run || {})[q.id] || null;
      const ctx = Object.assign({}, raw.context || {});
      if (!ctx.run && q.run_id && runs.has(q.run_id)) ctx.run = runContext(runs.get(q.run_id), d);
      if (!ctx.work_item && q.origin.record_kind === 'work_item' && q.origin.ref) ctx.work_item = workItemContext(q.origin.ref, d);
      q.context = ctx;
      if (MOCK) mockEnrich(q, () => mockWi++);
      if (!Array.isArray(ctx.denials) || !ctx.denials.length) {
        ctx.denials = (q.payload && q.payload.kind === 'hard_gate' && Array.isArray(q.payload.denials) && q.payload.denials.length)
          ? q.payload.denials
          : parseDenials(q.body);
      }
      q.op = opener(q);
      if (q.op.table === 'work_item') {
        const fromPayload = {};
        if (q.payload && q.payload.kind === 'work_item_triage') {
          const p = q.payload;
          if (p.suggestion) {
            fromPayload.choice = p.suggestion;
            fromPayload.suggest = p.suggestion_label || C_LABEL[p.suggestion] || p.suggestion;
          } else if (p.suggestion_label) {
            fromPayload.suggest = p.suggestion_label;
          }
          if (p.priority) fromPayload.priority = p.priority;
          if (p.reason) fromPayload.reason = p.reason;
          if (p.summary) fromPayload.summary = p.summary;
          if (Array.isArray(p.questions) && p.questions.length) fromPayload.asks = p.questions.map(str);
          if (p.duplicate_of) fromPayload.target = p.duplicate_of;
        }
        q.parsed = Object.assign(parseWorkItemBody(q.body), fromPayload, prepOf(ctx.work_item));
      } else {
        q.parsed = {};
      }
      // Never offer a choice the command is sure to refuse (D-52037868). Stopgap until loome itself only sends workable choices.
      q.blocked = blockedChoices(q);
      q.choices = q.choices.filter(c => !q.blocked[c]);
      // recommendation (+ reason when known)
      let rc = q.recommended && (q.choices.includes(q.recommended) || q.recommended === 'do not') ? q.recommended : null;
      let why = null;
      if (q.op.table === 'work_item') { if (!rc && q.parsed.choice && q.choices.includes(q.parsed.choice)) rc = q.parsed.choice; if (rc) why = q.parsed.reason || (q.parsed.suggest ? '预处理建议「' + q.parsed.suggest + (q.parsed.priority ? ' ' + q.parsed.priority : '') + '」' : null); }
      else if (rc && q.choices.length === 1) why = '唯一选项';
      else if (rc === 'do not') why = '硬门默认';
      if (q.op.table === 'H6' && ctx.review && q.choices.includes('keep folder')) {
        rc = 'keep folder'; why = '保留原有文件，仅关闭旧提醒';
      }
      q.rec = rc ? { choice: rc, why } : null;
      q.answerable = !q.op.notice;
      q.triage = ctx.triage;
      q.lane = laneOf(q);
      q.scope = scopeOf(q);
      q.managed = q.answerable && ['internal', 'restricted'].includes(q.triage?.queue);
      const hasAnyOutcome = !!(q.outcome && q.outcome.structured && (one(q.outcome.summary) || (Array.isArray(q.outcome.done) && q.outcome.done.length) || (Array.isArray(q.outcome.left) && q.outcome.left.length) || needsOf(q).length));
      if (q.hard_gate || q.op.table === 'H4' || (q.triage && !q.triage.sufficient && !hasAnyOutcome)) q.rec = null;
      q.t = ts(q.created_at);
      out.push(q);
    }
    const coveredWorkItem = new Set();
    for (const q of out) {
      if (q.origin && q.origin.record_kind === 'work_item' && q.origin.ref) coveredWorkItem.add(q.origin.ref);
    }
    for (const rawItem of (Array.isArray(d.work_item_triage) ? d.work_item_triage : [])) {
      if (!rawItem || !rawItem.id) continue;
      if (isAutoHandledWorkItem(rawItem)) continue;
      const refs = [rawItem.id, rawItem.alias, rawItem.number, rawItem.full_number].filter(Boolean);
      if (refs.some(r => coveredWorkItem.has(r))) continue;
      const qid = 'WORK_ITEM:' + rawItem.id;
      if (MOCK && mockClosed[qid]) continue;
      const wi = Object.assign({ has_repro: !!rawItem.repro }, rawItem);
      const choices = rawItem.status === 'ready'
        ? ['accept', 'defer']
        : ['accept', 'defer', 'decline', 'needs_info', 'duplicate'];
      const parsed = prepOf(wi);
      const rc = parsed.choice && choices.includes(parsed.choice) ? parsed.choice : null;
      const why = rc ? (parsed.reason || (parsed.suggest ? '预处理建议「' + parsed.suggest + (parsed.priority ? ' ' + parsed.priority : '') + '」' : null)) : null;
      const q = {
        id: qid,
        unpushed: true,
        work_item_ref: rawItem.alias || rawItem.number || rawItem.id,
        table: 'work_item',
        status: 'open',
        hitl_type: 'triage_decision',
        title: str(rawItem.title || rawItem.alias || rawItem.number || rawItem.id),
        body: str(rawItem.summary || ''),
        created_at: rawItem.received_at || rawItem.created_at || rawItem.updated_at || '',
        updated_at: rawItem.updated_at || rawItem.created_at || rawItem.received_at || '',
        origin: { kind: 'record', record_kind: 'work_item', ref: rawItem.id },
        choices,
        recommended: rc,
        run_id: null,
        context: { work_item: wi, denials: [] },
        op: { key: 'work_item', table: 'work_item', gate: null },
        parsed,
        blocked: {},
        rec: (rc && !rawItem.hard_gate) ? { choice: rc, why } : null,
        answerable: true,
        triage: null,
        lane: rawItem.lane || 'owner',
        scope: rawItem.scope,
        labels: Array.isArray(rawItem.labels) ? rawItem.labels.slice() : undefined,
        batch_eligible: rawItem.batch_eligible,
        batch_block_reason: rawItem.batch_block_reason,
        hard_gate: !!rawItem.hard_gate,
        managed: false,
      };
      q.scope = scopeOf(q);
      q.t = ts(q.created_at);
      out.push(q);
    }
    return annotateAndDedupH4(out, d);
  }
  function mockEnrich(q, nextWi) { // only with ?mock=1: give fallback items bodies so evidence renders
    const r = q.context.run || {};
    if (!q.body) {
      if (/needs a person/.test(q.title)) { const m = q.title.match(/\(([\w-]+)\)/); q.body = `Run ${q.run_id} is \`manual\`: ${m ? m[1] : 'runner'}. It will not be resumed automatically. Worktree: ${tilde(r.worktree) || '-'}; branch: ${r.branch || '-'}.`; }
      else if (/denied request/.test(q.title)) q.body = 'The host denied these requests; none could be classified, so the owner is told:\n- Bash (class UNKNOWN, source policy): command prefix python3\n- Write (class UNKNOWN, source policy): path class outside_worktree';
      else if (/^Branch ready/.test(q.title)) q.body = `Run ${q.run_id} finished: branch ${r.branch || '-'} in ~/code/loome, base 2d63cf6. It has commits and nothing was pushed, merged or deployed; the run directory was removed.`;
      else if (q.origin.record_kind === 'work_item') q.body = q.recommended ? `建议 接受 P2\n理由：（mock）影响面小，修法清楚\n摘要：（mock）预处理摘要文本。\n待你回答：\n1. （mock）是否同时修复同类调用方？\n2. （mock）对外错误码保持不变？` : '（mock）没有预处理建议。';
    }
    if (!q.updated_at) q.updated_at = q.created_at;
    if (q.origin.record_kind === 'work_item' && !q.recommended && nextWi() === 0 && !q.choices.includes('duplicate')) { q.choices = q.choices.concat('duplicate'); q.body += '\n重复于 WI-20261127-003'; }
  }

  /* ---------------- drafts (shared by all instances) ---------------- */
  let drafts = {};
  try { drafts = JSON.parse(localStorage.getItem(DRAFT_KEY) || '{}') || {}; } catch (e) { drafts = {}; }
  const results = {}; // id -> {status, message}
  function saveDrafts() { try { localStorage.setItem(DRAFT_KEY, JSON.stringify(drafts)); } catch (e) { /* quota */ } }
  function pruneDrafts(all) {
    const byId = new Map(all.map(q => [q.id, q]));
    let dropped = 0;
    for (const [id, dr] of Object.entries(drafts)) {
      const q = byId.get(id);
      if (!q || q.updated_at !== dr.u) { delete drafts[id]; dropped++; }
    }
    if (dropped) saveDrafts();
    return dropped;
  }
  // What loome reported for an answer, as a short line (the server sends an object; the mock a string).
  function appliedText(a) {
    if (typeof a !== 'object' || a === null) return String(a);
    const st = { closed: '已关闭', open: '仍开着', accepted: '已接受', deferred: '已推迟', declined: '已拒绝', duplicate: '已标重复', needs_info: '待补充' }[a.status] || a.status;
    return [st, a.answer ? '答案「' + a.answer + '」' : null, a.code ? '错误 ' + a.code : null].filter(Boolean).join(' · ');
  }
  // selection: explicit draft, else recommended default
  function sel(q) {
    const dr = drafts[q.id];
    const cs = choicesOf(q);
    if (dr && dr.u === q.updated_at && !(dr.choice && q.blocked && q.blocked[dr.choice])) return dr;
    if (!q.answerable) return null;
    if (q.hard_gate || q.batch_eligible === false || (q.parsed && Array.isArray(q.parsed.asks) && q.parsed.asks.length > 0)) return null;
    const c = q.rec ? q.rec.choice : null;
    if (q.op.table === 'H6' && (c === 'save and remove' || (c === CONT && needsOf(q).length > 0) || (q.context.review && q.choices.length > 1))) return null;
    // Pre-select only reversible recommendations; an irreversible one must be picked by the owner.
    return c && cs.includes(c) && effectOf(q, c).rev !== 'irrev' ? { u: q.updated_at, choice: c, src: 'default', f: {} } : null;
  }
  function setSel(q, choice, src) {
    const prev = drafts[q.id] && drafts[q.id].u === q.updated_at ? drafts[q.id] : null;
    if (choice == null) drafts[q.id] = { u: q.updated_at, choice: null, src: 'own', f: prev ? prev.f : {} };
    else drafts[q.id] = { u: q.updated_at, choice, src, f: prev ? prev.f : {} };
    delete results[q.id];
    saveDrafts();
  }
  // Questions one answer also applies to (D-4c3eba10): same opener and choice set, still open,
  // the choice is offered, and the owner has not picked something else for it. Triage, chat and
  // free-form questions are judged per item, so they are only suggested, never sent automatically.
  const PER_ITEM = new Set(['work_item', 'chat', 'free', 'generic', 'stops', 'H6', 'telemetry_proposal', 'evolve_proposal', 'failure_escalation', 'cleanup_plan']);
  const sameKind = q => q.op.key + '|' + choicesOf(q).slice().sort().join('/');
  function similarTo(q, s) {
    const k = sameKind(q);
    if (q.unpushed || q.triage || q.hard_gate || q.op.table === 'H4' || s.choice === CONT) return []; // the answers belong to this item/run only
    return ALL.filter(x => x.id !== q.id && x.answerable && !x.managed && !x.triage && !x.hard_gate && sameKind(x) === k && choicesOf(x).includes(s.choice)
      && (q.op.table !== 'H6' || (runRoute(x) === runRoute(q) && !Object.values(drafts[x.id]?.f || {}).some(one)))
      && !(results[x.id] && ['answered', 'pending'].includes(results[x.id].status))
      && !(drafts[x.id] && drafts[x.id].u === x.updated_at && drafts[x.id].src === 'own' && drafts[x.id].choice && drafts[x.id].choice !== s.choice))
      .map(x => [x, { u: x.updated_at, choice: s.choice, src: 'same', f: Object.assign({}, s.f || {}) }]);
  }
  function setField(q, name, value) {
    const cur = sel(q) || { u: q.updated_at, choice: null, src: 'own', f: {} };
    const dr = drafts[q.id] && drafts[q.id].u === q.updated_at ? drafts[q.id] : (drafts[q.id] = { u: q.updated_at, choice: cur.choice, src: cur.src === 'default' ? 'default-kept' : cur.src, f: {} });
    if (dr.choice === CONT) dr.src = 'own';
    dr.f = Object.assign({}, dr.f, { [name]: value });
    saveDrafts();
  }
  function fieldDefault(q, name) {
    const wi = q.context.work_item || {}; const p = q.parsed || {};
    if (name === 'priority') return p.priority || wi.priority || (q.unpushed ? 'P2' : '');
    if (name === 'auto_start') return !!wi.auto_start;
    if (name === 'reason') return '';
    if (name === 'waiting_on') return wi.waiting_on || wi.requester || '';
    if (name === 'duplicate_of') return p.target || '';
    if (name === 'revisit_at') return '';
    if (name === 'repro') return '';
    if (name === 'requester') return wi.requester || '';
    if (name === 'target') return p.target || '';
    return '';
  }
  function fieldVal(q, s, name) { return s && s.f && s.f[name] != null ? s.f[name] : fieldDefault(q, name); }
  function recommendedNeedsFor(q) {
    const ns = needsOf(q);
    if (!ns.length) return [];
    const pairs = [];
    ns.forEach((n, i) => {
      const r = n && n.recommended != null ? one(n.recommended) : '';
      if (r) pairs.push([needKey(n, i), str(n.recommended)]);
    });
    return pairs;
  }
  function candidateRecDraft(q) {
    if (!q || !q.answerable) return null;
    if (hasStructuredNeeds(q)) {
      const ns = needsOf(q);
      const recs = recommendedNeedsFor(q);
      if (!ns.length || recs.length !== ns.length || !q.choices.includes(CONT)) return null;
      const f = {};
      for (const [k, v] of recs) f['need:' + k] = v;
      return { u: q.updated_at, choice: CONT, src: 'group', f };
    }
    if (q.rec && q.rec.choice && q.rec.choice !== 'save and remove' && q.choices.includes(q.rec.choice) && ['safe', 'rev'].includes(effectOf(q, q.rec.choice).rev)) {
      return { u: q.updated_at, choice: q.rec.choice, src: 'group', f: {} };
    }
    return null;
  }
  function hasSafeRecommendation(q) {
    const draft = candidateRecDraft(q);
    return !!(draft && missing(q, draft).length === 0);
  }
  function isBatchRecEligible(q) {
    if (!q || !q.answerable || laneOf(q) !== 'owner') return false;
    if (q.hard_gate || q.op.table === 'H4') return false;
    if (q.batch_eligible !== true) return false;
    if (q.parsed && Array.isArray(q.parsed.asks) && q.parsed.asks.length > 0) return false;
    return hasSafeRecommendation(q);
  }
  function batchBlockReason(q) {
    if (!q) return '无法批量处理';
    if (q.batch_block_reason) return str(q.batch_block_reason);
    if (laneOf(q) === 'ops') return '流程异常，归入 ops 通道单独处理';
    if (laneOf(q) !== 'owner') return '非人工待决策通道，无需批量作答';
    if (q.hard_gate) return '含硬门禁/不可逆操作，需人工单独确认';
    if (q.op.table === 'H4') return '交付验收项请逐项核对';
    if (!hasSafeRecommendation(q)) return '缺少安全推荐方案';
    return '需人工单独确认';
  }
  function applyRecommendedDraft(q) {
    if (!q || !q.answerable) return false;
    if (hasStructuredNeeds(q) && q.choices.includes(CONT)) {
      const recs = recommendedNeedsFor(q);
      if (!recs.length) return false;
      const f = Object.assign({}, (drafts[q.id] && drafts[q.id].u === q.updated_at ? drafts[q.id].f : {}) || {});
      for (const [k, v] of recs) f['need:' + k] = v;
      drafts[q.id] = { u: q.updated_at, choice: CONT, src: 'group', f };
      delete results[q.id];
      saveDrafts();
      return true;
    }
    if (q.rec && q.rec.choice && q.rec.choice !== 'save and remove' && choicesOf(q).includes(q.rec.choice) && ['safe', 'rev'].includes(effectOf(q, q.rec.choice).rev)) {
      setSel(q, q.rec.choice, 'group');
      return true;
    }
    return false;
  }
  function needsOf(q) { return (q.outcome && Array.isArray(q.outcome.needs) && q.outcome.needs) || []; }
  const needKey = (n, i) => (n && n.id != null && n.id !== '') ? String(n.id) : 'q' + (i + 1);
  const hasStructuredNeeds = q => !!(q && q.op && q.op.table === 'H6' && needsOf(q).length > 0);
  const cleanNeedOpt = text => str(text).replace(/\s*[（(]推荐[）)]\s*$/, '');
  function missing(q, s) {
    if (!s || !s.choice) return [];
    if (s.choice === CONT) { // loome takes one answer per question, or a note that covers the rest
      if (one(fieldVal(q, s, 'text'))) return [];
      const ns = needsOf(q);
      return ns.length ? ns.map((n, i) => 'need:' + needKey(n, i)).filter(k => !one(fieldVal(q, s, k))) : ['text'];
    }
    const e = effectOf(q, s.choice);
    return (e.needs || []).filter(n => !one(fieldVal(q, s, n)));
  }

  /* ---------------- texts ---------------- */
  function runOf(q) { return q.context.run || null; }
  function runLabel(r) { return r.work_item_label || (r.work_item && (r.work_item.number || r.work_item.alias)) || null; }
  function runTitle(r) { return r.task_title || r.work_item_title || (r.work_item && r.work_item.title) || ''; }
  function refOf(q) {
    const r = runOf(q); const wi = q.context.work_item;
    if (wi) return wi.number || wi.alias || '';
    if (r && runLabel(r)) return runLabel(r);
    const m = q.title.match(/\b((?:WI|IN)-[\w-]+)/); if (m) return m[1];
    return q.run_id ? 'run ' + shortRun(q.run_id) : '';
  }
  function gitOf(r) { return r && (r.git || r.git_summary) || null; }
  function aheadOf(g) { if (!g) return null; const v = pick(g, 'ahead', 'commits_ahead'); return v == null ? null : +v; }
  function runPurpose(q) {
    if (q.choices.includes(CONT)) return needsOf(q).length ? '待回答' : '是否继续';
    return q.choices.includes('save and remove') ? '目录处理' : '确认知晓';
  }
  const routes = {
    decision: '需要回答的问题', retry: '检查后可重试', harness: '修正执行器', review: '保留改动并复核',
    covered: '已有决定或实现', archive: '已有替代结果 · 可归档', blocked: '权限受限 · 保持限制',
  };
  function runRoute(q) {
    if (q.hard_gate || q.op.key === 'GATE:hard') return 'blocked';
    const known = q.context.review?.category;
    if (Object.hasOwn(routes, known)) return known;
    const r = runOf(q) || {};
    const failure = [q.outcome?.error?.message, r.error_detail, r.host_error].join(' ');
    if (q.context.denials?.length || /permission denied|forbidden/i.test(failure)) return 'blocked';
    if (needsOf(q).length) return 'decision';
    if (['model_not_found', 'head_unreadable'].includes(q.op.code) || /not supported|sandbox|index\.lock|exit_0/i.test(failure)) return 'harness';
    if (/quota reached|rate limit|stream disconnected|HTTP 50[23]/i.test(failure)) return 'retry';
    return 'review';
  }
  function gateBrief(q) {
    const den = q.context.denials || [];
    const detail = den.map(d => {
      const desc = d.detail || '';
      const prefix = d.command_prefix || desc.match(/command prefix ([\w.-]+)/)?.[1];
      const path = /outside-path/.test(desc) || d.path_class === 'outside-path';
      return [d.tool || '操作', prefix ? '命令前缀 ' + prefix : '', path ? '涉及允许范围外的路径' : '执行策略拒绝'].filter(Boolean).join(' · ');
    });
    return h('div', { class: 'wbq-brief' },
      h('div', { class: 'wbq-fact' }, h('span', { text: '被拒操作' }), h('div', { text: q.context.review?.note || detail.join('；') || '执行策略拒绝了请求，记录未提供操作详情。' })),
      h('div', { class: 'wbq-fact decide' }, h('span', { text: '需要你决定' }),
        h('div', { text: '只需确认知晓并保留限制。提交不会授权访问、不会重试，也不会改变关联任务的处理方式。' })));
  }
  function stopReasonText(q) {
    const r = runOf(q) || {}, out = q.outcome || {}, code = q.op.code;
    const reported = one(out.error?.message || r.host_error || r.error_detail);
    const why = {
      needs_decision: '执行前还缺少你的选择。', timeout: '任务超过运行时限，执行已停止。',
      model_not_found: '当前账号无法使用指定模型，原配置下重试仍可能失败。',
      head_unreadable: '无法读取工作目录或当前分支，不能确认从哪里继续。',
      runner: '执行程序意外退出，任务没有自动恢复。',
    };
    let reason = why[code] || CODE_ZH[code] || '执行中断，未记录具体原因。';
    if (code === 'runner' && /quota reached|rate.limit/i.test(reported)) reason = '执行工具的额度或请求频率已达上限，任务中断。';
    if (code === 'runner' && /model is not supported/i.test(reported)) reason = why.model_not_found;
    if (code === 'runner' && /stream disconnected/i.test(reported) && !/model is not supported/i.test(reported)) reason = '执行时连接中断，没有收到完整结果。';
    return reason;
  }
  function runBrief(q) {
    const r = runOf(q) || {}, out = q.outcome || {}, count = needsOf(q).length;
    const row = (label, value, kind = '') => h('div', { class: 'wbq-fact ' + kind },
      h('span', { text: label }), h('div', { text: value }));
    let reason = stopReasonText(q);
    if (out.structured && out.summary) reason = clip(out.summary, 170);
    if (r.status && !['manual', 'failed'].includes(r.status)) reason = '这条提醒来自先前的中断，任务状态已变为 ' + r.status + '。请先核对最新进度。';
    const decision = q.choices.includes(CONT)
      ? count ? '回答 ' + count + ' 个问题，让任务按你的选择继续，或停止本次执行并处理工作目录。'
              : '是否补充指示让任务继续？如果不继续，请选择怎样处理工作目录。'
      : q.choices.includes('save and remove') ? '保留工作目录，还是保存改动后移除目录？两种选择都不会重跑任务。'
      : '只需确认已知晓。关闭提醒会保留改动，任务不会自动重试。';
    const dirty = q.body.match(/(\d+) uncommitted or untracked file/);
    const goal = one(r.task_summary).replace(/^用户原话[：:]\s*/, '');
    const review = q.context.review;
    const sandbox = /index\.lock.*(?:not permitted|denied)/i.test(q.outcome?.message || r.report?.text || '');
    return h('div', { class: 'wbq-brief' },
      review ? null : r.task_source === 'worktree' || !runTitle(r) ? row('任务线索', '未关联原始任务，标题仅供定位。可展开证据核对目录和执行记录。')
        : goal && !goal.startsWith(runTitle(r)) && !goal.startsWith('来源：') && !reason.includes(goal) && !out.structured ? row('任务目标', clip(goal, 112)) : null,
      row('停下原因', reason + (sandbox ? ' 报告还提到 Git 锁文件写入受限，请核对沙箱和目录权限。' : '')),
      review?.note ? row('复核结果', review.note) : null,
      dirty && +dirty[1] > 0 ? row('改动提示', '中断时有 ' + dirty[1] + ' 个未提交或未跟踪文件，移除目录前请核对。', 'risk') : null,
      row('需要你决定', review && q.choices.includes('keep folder') ? '建议选「保留目录」关闭旧提醒，保留所有文件，不启动新任务。' : decision, 'decide'));
  }
  function telemetryBrief(q) {
    const p = q.payload && q.payload.kind === 'telemetry_proposal' ? q.payload : {};
    const o = q.origin || {};
    const key = p.cluster_key || o.cluster_key || '';
    const repo = (Array.isArray(p.repos) && p.repos.length ? p.repos.join(', ') : p.target_repo) || o.target_repo || '-';
    const members = Array.isArray(p.members) ? p.members : [];
    const sigCount = p.signal_count != null ? p.signal_count : (members.length || (Array.isArray(o.member_ids) ? o.member_ids.length : 0));
    const events = p.total_events != null ? p.total_events : null;
    const hosts = Array.isArray(p.hosts) ? p.hosts : [];
    const row = (label, value, kind = '') => value ? h('div', { class: 'wbq-fact ' + kind }, h('span', { text: label }), h('div', { text: value })) : null;
    return h('div', { class: 'wbq-brief' },
      row('聚类键', key),
      row('目标仓库', repo),
      row('统计', `${sigCount} 条信号${events != null ? ' · ' + events + ' 次事件' : ''}`),
      hosts.length ? row('来源宿主', hosts.join(', ')) : null,
      members.length ? h('div', { class: 'wbq-fact' }, h('span', { text: '信号成员' }),
        h('ul', { class: 'wbq-members' }, members.slice(0, 15).map(m =>
          h('li', { class: 'wbq-member-row' },
            h('span', { class: 'mono', text: m.label || m.id || m.ref || '' }),
            m.events != null ? h('span', { class: 'wbq-chip', text: m.events + ' 次' }) : null,
            ' ' + (m.title || ''),
            m.ref ? h('span', { class: 'wbq-muted', text: ' (' + m.ref + ')' }) : null)))) : null,
      row('需要你决定', '接受后将创建低优先级改进工作项并自动排期修复；拒绝将归档当前成员信号。', 'decide'));
  }
  function evolveBrief(q) {
    const p = q.payload && q.payload.kind === 'evolve_proposal' ? q.payload : {};
    const row = (label, value, kind = '') => value ? h('div', { class: 'wbq-fact ' + kind }, h('span', { text: label }), h('div', { text: value })) : null;
    const evidence = p.evidence_summary || q.body || '';
    return h('div', { class: 'wbq-brief' },
      row('提案编号', p.proposal_id || q.origin.ref),
      row('风险等级', p.risk_tier || q.origin.tier),
      evidence ? row('依据', clip(evidence, 280)) : null,
      Array.isArray(p.safety_paths) && p.safety_paths.length ? row('安全路径', p.safety_paths.join(', '), 'risk') : null);
  }
  function failureBrief(q) {
    const p = q.payload && q.payload.kind === 'failure_escalation' ? q.payload : {};
    const row = (label, value, kind = '') => value ? h('div', { class: 'wbq-fact ' + kind }, h('span', { text: label }), h('div', { text: value })) : null;
    const hasPayload = !!(p.error_code || p.reason || p.question);
    return h('div', { class: 'wbq-brief' },
      row('错误码', p.error_code),
      row('原因', p.reason),
      p.question ? row('需要你决定', p.question, 'decide') : null,
      !hasPayload ? row('说明', q.body || whyText(q)) : null);
  }
  function cleanupBrief(q) {
    const p = q.payload && q.payload.subtype === 'cleanup_plan' ? q.payload : {};
    const row = (label, value, kind = '') => value ? h('div', { class: 'wbq-fact ' + kind }, h('span', { text: label }), h('div', { text: value })) : null;
    const countParts = [];
    if (p.branch_count != null) countParts.push(`${p.branch_count} 个分支`);
    if (p.worktree_count != null) countParts.push(`${p.worktree_count} 个工作树`);
    return h('div', { class: 'wbq-brief' },
      row('清单编号', p.plan_id),
      countParts.length ? row('待清理', countParts.join(' · ')) : null,
      row('详情', clip(q.body || '', 400)));
  }
  function whatTitle(q) {
    const r = runOf(q), ref = refOf(q), n = (q.context.denials || []).length || (q.title.match(/(\d+) denied/) || [])[1];
    const base = baseKey(q.op.key);
    const suffTask = (q.triage && q.triage.sufficient && q.triage.task) ? q.triage.task : '';
    let raw = '';
    // For H6 runs, prefer review title or actual work item / run title over generic triage fallbacks.
    if (base === 'H6') raw = q.context.review?.title || (r && runTitle(r)) || suffTask || ((r?.host || '后台') + ' 任务 · ' + ref);
    else if (suffTask) raw = suffTask;
    else switch (base) {
      case 'telemetry_proposal': {
        const p = q.payload || {};
        const key = p.cluster_key || q.origin.cluster_key || q.title;
        raw = `遥测提案：${key}`;
        break;
      }
      case 'evolve_proposal': {
        const p = q.payload || {};
        raw = `演进提案：${p.title || q.title}`;
        break;
      }
      case 'failure_escalation': raw = `故障升级：${q.title}`; break;
      case 'H4': raw = (r && runTitle(r)) || `验收分支 ${(r && r.branch) || (q.payload && q.payload.branch) || ref}？`; break;
      case 'H6:prepare': raw = `${ref} 准备失败，是否让 autopilot 重试？`; break;
      case 'GATE:notice': raw = `确认知晓：${ref} 有 ${n || '若干'} 个请求被拒绝`; break;
      case 'GATE:hard': raw = q.context.review?.title || (r && runTitle(r)) || (ref + ' · 操作被拒绝'); break;
      case 'H1': raw = `Bug ${ref} 未能自动复现，确认知晓`; break;
      case 'work_item': { const wi = q.context.work_item; raw = (wi && wi.title) || stripLeadingId(q.title); break; }
      default: raw = q.title || q.id;
    }
    return stripLeadingId(raw);
  }
  function whyText(q) {
    const r = runOf(q), g = gitOf(r), o = q.op;
    switch (baseKey(o.key)) {
      case 'H4': {
        const n = aheadOf(g); const st = g && g.shortstat;
        return `run 已完成：分支 ${(r && r.branch) || '—'}${n != null ? ` 有 ${n} 个提交` : ' 有提交'}${st ? `（${st}）` : ''}，未推送、合并或部署。这是通知性问题，回答不会恢复或启动任何东西。`;
      }
      case 'H6': if (r && r.status && !['manual', 'failed'].includes(r.status)) return `这个问题已过期：run 当时停下（${CODE_ZH[o.code] || o.code}），后来已续上，现在${({ ready: '已完成，分支待验收', running: '正在运行', queued: '排队等待运行', done: '已结束', waiting: '在等待' })[r.status] || '是 ' + r.status}。选「知道了」关掉即可。`;
        return `run 进入 manual：${CODE_ZH[o.code] || '原因 ' + o.code}（${o.code}）${r && r.error_detail && r.error_detail !== o.code ? '，错误 ' + r.error_detail : ''}。它不会自动恢复。${q.outcome && q.outcome.error && q.outcome.error.message ? '宿主报错：' + q.outcome.error.message + (q.outcome.error.configuration ? '。这是配置问题，重试没有用。' : '') : q.outcome && q.outcome.structured ? '它停下的原因见下面。' : r && r.host_error ? '宿主报错：' + r.host_error : r && r.report ? '具体情况见下面 agent 的最后报告。' : '没有找到 agent 的最后报告。'}`;
      case 'H6:prepare': return `为 ${refOf(q)} 准备运行目录连续失败（${CODE_ZH[o.code] || o.code}），autopilot 已停止重试，等你关闭这个问题后再试。`;
      case 'GATE:notice': return `宿主拒绝了 ${q.context.denials.length || '若干'} 个请求，无法自动归类，所以告诉你一声。`;
      case 'GATE:hard': return `宿主拒绝了 ${q.context.denials.length || '若干'} 个请求，run 不得绕过；不回答时默认「不要绕过」。`;
      case 'H1': return '自动复现没有复现这个 Bug，autopilot 不会再试。' + (/NOT RUN/.test(q.body) ? '复现脚本没有运行，这不是阴性结果。' : '') + '真正的分拣决定需要另做。';
      case 'work_item': {
        const wi = q.context.work_item || {}; const p = q.parsed;
        const kind = KIND_ZH[wi.type || wi.kind] || wi.type || wi.kind || '';
        return `新的${kind ? kind + '' : ''}工作项等你分拣。` + (p.suggest ? `预处理建议：${p.suggest}${p.priority ? ' ' + p.priority : ''}${p.reason ? '——' + p.reason : ''}` : '没有预处理建议，需要逐条看。');
      }
      case 'notice': return `通知${q.origin.record_kind ? '（' + q.origin.record_kind + '）' : ''}，没有可选项。` + (q.origin.kind === 'notice' ? '目前无法用 hitl answer 关闭（origin=notice）。' : '');
      case 'stops': return `agent 在停靠点（${o.gate || '?'}）请你决定。` + (q.body ? clip(q.body.split('\n')[0], 160) : '');
      case 'chat': return '聊天线程里的提问，你的回答会原样发回线程。';
      case 'free': return '没有固定选项，请写回答。' + (q.body ? clip(q.body.split('\n')[0], 160) : '');
      default: return q.body ? clip(q.body.split('\n')[0], 200) : '（没有说明）';
    }
  }
  const KIND_BADGE = { telemetry_proposal: '遥测提案', evolve_proposal: '演进提案', failure_escalation: '故障升级', cleanup_plan: '清理确认', H4: '验收', H6: 'run 卡住', 'H6:prepare': '准备失败', 'GATE:notice': '被拒请求', 'GATE:hard': '硬门', H1: '未复现', work_item: '分拣', notice: '仅通知', stops: '停靠', chat: '聊天', free: '自由回答', generic: '问题' };
  function groupInfo(q) {
    const b = baseKey(q.op.key);
    switch (b) {
      case 'telemetry_proposal': return { label: '遥测提案（需人工确认）', expl: '涉及策略/权限边界的遥测聚类，接受后按低优先级立项，拒绝则归档成员信号。' };
      case 'evolve_proposal': return { label: '演进提案', expl: '' };
      case 'failure_escalation': return { label: '故障升级', expl: '' };
      case 'cleanup_plan': return { label: '分支/工作树清理确认', expl: '先保存提交引用再执行清理；被忽略的文件不保存。' };
      case 'H6': return { label: routes[runRoute(q)], expl: '' };
      case 'H4': return { label: '交付验收', expl: '' };
      case 'GATE:notice': return { label: '被拒请求（无法归类）', expl: '「知道了」无副作用，可以整批确认。' };
      case 'GATE:hard': return { label: routes.blocked, expl: '' };
      case 'H1': return { label: 'Bug 未自动复现', expl: '「知道了」只确认；分拣决定要另做。' };
      case 'work_item': return { label: (!q.unpushed && q.choices.includes('duplicate')) || (q.parsed && q.parsed.target) ? '需求分拣（可能重复）' : '需求分拣', expl: '' };
      case 'H6:prepare': return { label: '工作项准备失败', expl: '关闭后 autopilot 重新尝试准备。' };
      case 'notice': return { label: '仅通知', expl: '没有可选项，无需回答。' };
      default: return { label: KIND_BADGE[b] || q.hitl_type || '问题', expl: '' };
    }
  }

  /* ---------------- API ---------------- */
  async function postAnswers(answers) {
    if (MOCK) return mockAnswer(answers);
    const res = await window.WBRequest('/api/answer', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answers }) });
    let j = null; try { j = await res.json(); } catch (e) { /* not json */ }
    if (!res.ok || !j || !Array.isArray(j.results)) throw new Error((j && (j.error || j.message)) || 'HTTP ' + res.status);
    return j.results;
  }
  async function postWorkItemDecide(q, s) {
    const e = effectOf(q, s.choice);
    const payload = {
      action: 'work_item_decide',
      work_item: q.work_item_ref,
      decision: s.choice,
      expect_updated_at: q.updated_at,
    };
    for (const n of (e.needs || []).concat(e.optional || [])) {
      const raw = fieldVal(q, s, n);
      if (n === 'auto_start') {
        if (raw) payload.auto_start = true;
      } else {
        const v = one(raw);
        if (v) payload[n] = v;
      }
    }
    if (MOCK) {
      await new Promise(r => setTimeout(r, 350));
      mockClosed[q.id] = true;
      try { sessionStorage.setItem(MOCK_KEY, JSON.stringify(mockClosed)); } catch (err) { /* ignore */ }
      return { id: q.id, ok: true, status: 'answered', message: '', applied: { status: s.choice } };
    }
    const res = await window.WBRequest('/api/action', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    let j = null; try { j = await res.json(); } catch (err) { /* not json */ }
    if (!j) return { id: q.id, ok: false, status: 'error', message: 'HTTP ' + res.status };
    return {
      id: q.id,
      ok: !!j.ok,
      status: j.ok ? 'answered' : (RES_ZH[j.status] ? j.status : 'error'),
      message: j.message || j.error || '',
      applied: j.result || (j.ok ? j.message : '') || '',
    };
  }
  async function mockAnswer(answers) {
    await new Promise(r => setTimeout(r, 450));
    return answers.map(a => {
      if (/a$/.test(a.id)) return { id: a.id, ok: false, status: 'stale', message: '（mock）条目已更新，updated_at 不一致' };
      if (/d$/.test(a.id)) return { id: a.id, ok: false, status: 'conflict', message: '（mock）already closed with answer "noted"' };
      if (a.choice === 'accept' && /^H-/.test(a.id) && a.priority === undefined && QIDX.get(a.id) && QIDX.get(a.id).op.table === 'work_item') return { id: a.id, ok: false, status: 'invalid', message: '（mock）accept 需要 priority' };
      mockClosed[a.id] = true;
      try { sessionStorage.setItem(MOCK_KEY, JSON.stringify(mockClosed)); } catch (e) { /* ignore */ }
      return { id: a.id, ok: true, status: 'answered', message: '', applied: '（mock）hitl answer ' + a.id + ' ' + a.choice };
    });
  }
  const RES_ZH = { answered: ['已提交', 'ok'], conflict: ['冲突', 'bad'], stale: ['已过期', 'warn'], invalid: ['无效', 'bad'], error: ['失败', 'bad'], pending: ['提交中…', 'pend'] };

  /* ---------------- instances ---------------- */
  const instances = new Set();
  let ALL = [], QIDX = new Map(), lastData = null, droppedNote = 0;

  const DECL = new Map(); // per declined bug: typed note, busy, last message (survives re-rendering)
  const REPRO_RUN = new Map(); // per un-reproduced work_item bug: { busy, ok, msg } (survives re-rendering)
  let staleQuestions = false;
  function ingest(data) {
    staleQuestions = !!(data?.errors?.questions || data?.errors?.loome || data?.errors?.state_root);
    if (staleQuestions) return;
    if (!data) return;
    lastData = data;
    ALL = normalize(data);
    QIDX = new Map(ALL.map(q => [q.id, q]));
    droppedNote += pruneDrafts(ALL);
  }
  function matches(filter, q) {
    if (!filter) return true;
    if (typeof filter === 'function') return !!filter(q);
    if (filter.ids && !filter.ids.includes(q.id)) return false;
    if (filter.run_id && q.run_id !== filter.run_id) return false;
    if (filter.run_ids && !filter.run_ids.includes(q.run_id)) return false;
    if (filter.work_item_ref && q.origin.ref !== filter.work_item_ref && !(runOf(q) && (runOf(q).work_item_ref === filter.work_item_ref))) return false;
    return true;
  }

  /* ---------------- per-question agent chat (read-only; POST /api/ask, GET /api/chat) ---------------- */
  const chats = {};          // id -> { turns, loaded, loading, sending, since, err, draft, activeLabel, activePool }
  const chatOpen = new Set(); // ids whose thread is expanded (survives re-renders and polls)
  const CHAT_CHIPS = ['这几个选项怎么选？', '这个问题的背景是什么？', '选了之后会发生什么？'];
  function chatState(id) { return chats[id] || (chats[id] = { turns: [], loaded: false, loading: false, sending: false, since: 0, err: '', draft: '', activeLabel: '', activePool: '' }); }
  function chatEls(id, sel) { return [...document.querySelectorAll(sel + '[data-id="' + CSS.escape(id) + '"]')]; }
  function providerLabelOf(t) {
    const base = (t && t.provider_label)
      || (t && t.provider === 'antigravity' ? 'Antigravity'
        : t && t.provider === 'codex' ? 'Codex'
        : t && t.provider === 'claude' ? 'Claude'
        : (t && t.provider) || 'agent');
    return t && t.switched ? '已自动切换至 ' + base : base;
  }
  function syncActiveProvider(st, j) {
    if (!j || typeof j !== 'object') return;
    if (typeof j.active_label === 'string' && j.active_label.trim()) st.activeLabel = j.active_label.trim();
    if (typeof j.active_pool === 'string' && j.active_pool.trim()) st.activePool = j.active_pool.trim();
    if (!st.activeLabel && j.turn && typeof j.turn.provider_label === 'string' && j.turn.provider_label.trim()) st.activeLabel = j.turn.provider_label.trim();
  }
  async function chatLoad(id) {
    const st = chatState(id); if (st.loading || st.sending) return;
    st.loading = true; st.err = ''; syncChat(id);
    try {
      if (MOCK) throw new Error('mock 模式下没有 agent');
      const res = await window.WBRequest('/api/chat?id=' + encodeURIComponent(id), { cache: 'no-store', credentials: 'same-origin' });
      const j = await res.json().catch(() => null);
      if (!res.ok || !j) throw new Error((j && j.error) || 'HTTP ' + res.status);
      st.turns = Array.isArray(j.turns) ? j.turns : []; st.loaded = true;
      syncActiveProvider(st, j);
      if (j.busy && !st.sending) { st.sending = true; st.since = st.since || Date.now(); chatWatch(id); } // an ask started before a reload
    } catch (e) { st.err = '读取对话失败：' + (e.message || e); }
    st.loading = false; syncChat(id);
  }
  function chatWatch(id) { // another tab / earlier page load has an ask in flight: poll until it finishes
    const st = chatState(id);
    const t = setInterval(async () => {
      try {
        const res = await window.WBRequest('/api/chat?id=' + encodeURIComponent(id), { cache: 'no-store', credentials: 'same-origin' });
        const j = await res.json();
        syncActiveProvider(st, j);
        if (j && !j.busy) { clearInterval(t); st.turns = j.turns || st.turns; st.sending = false; syncChat(id); }
      } catch (e) { clearInterval(t); st.sending = false; syncChat(id); }
    }, 3000);
  }
  async function chatSend(id, text) {
    text = (text || '').trim(); const st = chatState(id);
    if (!text || st.sending) return;
    if (text.length > 4000) { st.err = '一次最多 4000 字'; syncChat(id); return; }
    st.err = ''; st.draft = ''; st.sending = true; st.since = Date.now();
    st.turns.push({ role: 'owner', text, at: new Date().toISOString() });
    for (const ta of chatEls(id, '.wbq-chat-in')) ta.value = '';
    syncChat(id);
    const ctl = new AbortController(); const to = setTimeout(() => ctl.abort(), 270000);
    try {
      if (MOCK) throw new Error('mock 模式下没有 agent');
      const res = await window.WBRequest('/api/ask', { method: 'POST', credentials: 'same-origin', signal: ctl.signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id, message: text }) });
      const j = await res.json().catch(() => null);
      if (res.status === 409) { st.turns.pop(); st.draft = text; throw new Error('这个问题上一条还在处理，或同时提问的太多，稍后再试'); }
      if (!res.ok || !j) throw new Error((j && (j.error || j.message)) || 'HTTP ' + res.status);
      syncActiveProvider(st, j);
      if (j.turn) st.turns.push(j.turn);
    } catch (e) { st.err = e.name === 'AbortError' ? '等待超时' : '提问失败：' + (e.message || e); }
    clearTimeout(to); st.sending = false; syncChat(id);
  }
  function chatTurn(t) {
    const me = t.role === 'owner';
    const provider = providerLabelOf(t);
    const md = !me && !t.error && t.text && window.WBMd; // agent replies: tiny safe markdown (actions.js), never HTML
    return h('div', { class: 'wbq-turn ' + (me ? 'me' : 'ag') },
      md ? h('div', { class: 'wbq-tb wbq-md' }, window.WBMd.render(t.text))
         : h('div', { class: 'wbq-tb' + (t.error ? ' err' : ''), text: t.error ? (t.text ? t.text + '\n' : '') + '出错：' + t.error : t.text }),
      h('div', { class: 'wbq-tm', text: (me ? '你' : provider) + (t.at ? ' · ' + abs(ts(t.at)) : '') }));
  }
  function chatFill(box) { // refresh log / status / buttons of one thread; the textarea value is never touched
    const id = box.dataset.id; const st = chatState(id);
    const log = box.querySelector('.wbq-chat-log'); const stat = box.querySelector('.wbq-chat-stat');
    const poolBadge = box.querySelector('.wbq-chat-pool');
    const ta = box.querySelector('.wbq-chat-in');
    const badgeText = st.activeLabel || st.activePool || '';
    if (poolBadge) {
      poolBadge.textContent = badgeText;
      poolBadge.title = st.activePool && st.activeLabel && st.activePool !== st.activeLabel ? '当前池：' + st.activePool : badgeText;
    }
    if (ta) ta.placeholder = (badgeText ? '问问 ' + badgeText : '问问这个问题') + '…（Ctrl/⌘+Enter 发送）';
    log.replaceChildren(...(st.turns.length ? st.turns.map(chatTurn) : [h('div', { class: 'wbq-muted', text: st.loading ? '读取对话…' : '还没有对话。' + (badgeText || 'agent') + ' 只读文件和 loome 记录，不会替你作答；答案仍在上面的表单里提交。' })]));
    if (st.sending) stat.textContent = (badgeText || 'agent') + ' 正在看…（' + Math.max(0, Math.round((Date.now() - st.since) / 1000)) + ' 秒）';
    else stat.textContent = st.err;
    stat.className = 'wbq-chat-stat' + (st.err && !st.sending ? ' err' : '');
    for (const b of box.querySelectorAll('.wbq-chat-send, .wbq-chat-chips button')) b.disabled = st.sending;
    log.scrollTop = log.scrollHeight;
  }
  function chatBox(id) {
    const st = chatState(id);
    const ta = h('textarea', { class: 'wbq-chat-in', 'data-id': id, rows: '2', placeholder: '问问这个问题…（Ctrl/⌘+Enter 发送）', maxlength: '4000' });
    ta.value = st.draft;
    ta.addEventListener('input', () => { st.draft = ta.value; });
    ta.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); chatSend(id, ta.value); } e.stopPropagation(); });
    const box = h('div', { class: 'wbq-chat', 'data-id': id, onclick: e => e.stopPropagation() },
      h('div', { class: 'wbq-chat-head' },
        h('span', { text: '只读问答' }),
        h('span', { class: 'wbq-chat-pool' })),
      h('div', { class: 'wbq-chat-body' },
        h('div', { class: 'wbq-chat-log' }),
        h('div', { class: 'wbq-chat-chips' }, CHAT_CHIPS.map(c => h('button', { type: 'button', class: 'wbq-chip ask', text: c, onclick: () => chatSend(id, c) }))),
        h('div', { class: 'wbq-chat-row' }, ta, h('button', { type: 'button', class: 'wbq-chat-send', text: '发送', onclick: () => chatSend(id, ta.value) })),
        h('div', { class: 'wbq-chat-stat', 'aria-live': 'polite' })));
    chatFill(box);
    return box;
  }
  function syncChat(id) { // bring every rendered card for this question in line with chats[id] / chatOpen
    const open = chatOpen.has(id); const st = chatState(id);
    for (const slot of chatEls(id, '.wbq-chatslot')) {
      const box = slot.firstElementChild;
      if (open && !box) slot.append(chatBox(id)); else if (!open && box) box.remove(); else if (box) chatFill(box);
    }
    for (const b of chatEls(id, '.wbq-askbtn')) {
      b.classList.toggle('on', open); b.setAttribute('aria-expanded', open ? 'true' : 'false');
      const who = st.activeLabel || st.activePool;
      b.title = '和只读 ' + (who || 'agent') + ' 聊聊这个问题（它不会替你作答）';
      b.replaceChildren('问 ' + (who || 'agent'), st.turns.length ? h('span', { class: 'wbq-muted', text: ' ' + Math.ceil(st.turns.length / 2) }) : '');
    }
  }
  function toggleChat(id) {
    if (chatOpen.has(id)) chatOpen.delete(id); else chatOpen.add(id);
    syncChat(id);
    if (chatOpen.has(id) && !chatState(id).loaded) chatLoad(id);
    else if (chatOpen.has(id)) { const ta = chatEls(id, '.wbq-chat-in')[0]; if (ta) ta.focus(); }
  }
  setInterval(() => { // tick the "N 秒" counter of in-flight asks
    for (const id of Object.keys(chats)) if (chats[id].sending) for (const box of chatEls(id, '.wbq-chat')) chatFill(box);
  }, 1000);

  class Inst {
    constructor(container, data, opts) {
      this.c = container; this.o = Object.assign({ mode: 'inline', keyboard: true }, opts || {});
      this.filter = this.o.filter || null;
      const pref = loadPref();
      const urlLane = this.o.mode === 'inline' && !this.filter ? urlParam('lane') : null;
      this.lane = (urlLane && ['owner', 'info', 'ops', 'archive'].includes(urlLane)) ? urlLane : 'owner';
      const urlScope = this.o.mode === 'inline' && !this.filter ? urlParam('scope') : null;
      this.scopeFilter = urlScope || pref.scope || 'all';
      this.groupBy = this.o.groupBy || pref.groupBy || 'type';
      this.onlySafeRec = false;
      this.searchText = '';
      this.imeComposing = false;
      this.searchInput = h('input', {
        type: 'search',
        class: 'wbq-search',
        placeholder: '搜索标题、范围、摘要…',
        value: '',
        'aria-label': '搜索',
        oncompositionstart: () => { this.imeComposing = true; },
        oncompositionend: ev => {
          this.imeComposing = false;
          this.searchText = ev.target.value;
          this.renderListOnly();
        },
        oninput: ev => {
          this.searchText = ev.target.value;
          if (this.imeComposing) return;
          this.renderListOnly();
        },
      });
      this.openRecords = new Set();
      this.collapsed = new Set(); this.openEv = new Set(); this.closedRep = new Set(); this.h4GroupOpen = new Map(); this.focusId = null; this.sheet = null; this.pending = false;
      this.root = h('div', { class: 'wbq wbq-' + this.o.mode });
      this.head = h('div', { class: 'wbq-head' });
      this.list = h('div', { class: 'wbq-list' });
      this.foot = h('div', { class: 'wbq-foot' });
      // Inline mode (a full page) gets a left outline of the groups; panels stay one column.
      const wantOl = this.o.mode === 'inline' && this.o.outline !== false;
      this.openOutline = new Set(); this.curGroup = null;
      // Same left nav as the other views (outline.js) when the page loads it; the built-in one is the fallback.
      this.wbol = null;
      if (wantOl && window.WBOutline) {
        this.root.classList.add('has-wbol');
        this.body = h('div', { class: 'wbq-body' }, this.head, this.list, this.foot);
        this.root.append(this.body);
        this.wbol = WBOutline.mount(this.root, { id: 'decide', title: '分组' });
        this.wbol.onPick((key, isChild) => {
          if (!isChild) { this.jumpGroup(key); return; }
          const q = QIDX.get(key); if (!q) return;
          const g = this.groups(this.qs()).find(x => x.items.includes(q));
          if (g && this.collapsed.has(g.key)) { this.collapsed.delete(g.key); this.render(); }
          this.focus(key, true);
        });
      }
      this.outline = wantOl && !this.wbol ? h('aside', { class: 'wbq-outline', 'aria-label': '分组导航' }) : null;
      if (this.wbol) { /* body already placed */ } else if (this.outline) {
        this.root.classList.add('has-outline');
        this.rail = h('button', { class: 'wbq-olrail', title: '展开导航（[）', onclick: () => this.toggleOutline(false) }, '»');
        this.root.append(this.rail, this.outline, h('div', { class: 'wbq-body' }, this.head, this.list, this.foot));
        if (localStorage.getItem('wbol:decide') === '1') this.root.classList.add('ol-collapsed');
        document.addEventListener('keydown', e => { const a = document.activeElement; if (e.key === '[' && !e.metaKey && !e.ctrlKey && !(a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) && this.visible()) this.toggleOutline(); });
        window.addEventListener('scroll', () => this.spy(), { passive: true });
      } else this.root.append(this.head, this.list, this.foot);
      container.replaceChildren(this.root);
      // The page scrolls (待决策) or a panel does (收件箱 decide mode): the nav follows whichever it is.
      this.scroller = null;
      for (let e = container; e && e !== document.body && e !== document.documentElement; e = e.parentElement) {
        const o = getComputedStyle(e).overflowY; if (o === 'auto' || o === 'scroll') { this.scroller = e; break; }
      }
      if (this.wbol) {
        (this.scroller || window).addEventListener('scroll', () => this.spy(), { passive: true });
        if (this.scroller) {
          const fit = () => { const r = this.wbol.root.style; r.top = '0px'; r.height = this.scroller.clientHeight + 'px'; };
          fit(); new ResizeObserver(fit).observe(this.scroller);
        }
      }
      this.root.addEventListener('focusout', () => setTimeout(() => { if (this.pending && !this.typing()) this.render(); }, 0));
      if (data) ingest(data);
      instances.add(this);
      this.render();
    }
    typing() { const a = document.activeElement; return a && this.root.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName); }
    update(data) { if (data) ingest(data); this.render(); }
    setFilter(f) { this.filter = f || null; this.render(true); }
    destroy() {
      instances.delete(this); this.closeSheet(); this.root.remove();
    }
    // Only a deliberately opened, single-record panel can act on a managed item.
    laneBaseQs(lane) {
      if (lane === 'ops') return ALL.filter(q => !q.managed && laneOf(q) === 'ops' && matches(this.filter, q));
      if (lane !== 'owner') return [];
      return ALL.filter(q => q.answerable && matches(this.filter, q) &&
        (this.o.managedId
          ? q.managed && q.id === this.o.managedId
          : (!q.managed && (laneOf(q) === 'owner' || (this.filter && laneOf(q) === 'ops')))));
    }
    matchesSearch(textParts) {
      const needle = one(this.searchText).toLowerCase();
      if (!needle) return true;
      const hay = textParts.filter(Boolean).join(' ').toLowerCase();
      return hay.includes(needle);
    }
    effectiveScope(baseQs) {
      if (!(this.o.mode === 'inline' && !this.filter && this.scopeFilter && this.scopeFilter !== 'all')) return 'all';
      const list = baseQs || this.laneBaseQs(this.lane);
      return list.some(q => scopeOf(q).id === this.scopeFilter) ? this.scopeFilter : 'all';
    }
    matchesUiFilters(q, effScope) {
      const scId = effScope !== undefined ? effScope : this.effectiveScope();
      if (scId && scId !== 'all') {
        if (scopeOf(q).id !== scId) return false;
      }
      if (this.lane === 'owner' && this.onlySafeRec && !isBatchRecEligible(q)) return false;
      if (one(this.searchText)) {
        const sc = scopeOf(q);
        const r = runOf(q) || {};
        const rev = reviewOf(q) || {};
        const app = applyStatusOf(q) || {};
        const labels = Array.isArray(q.labels) ? q.labels : [];
        return this.matchesSearch([
          q.id, q.title, whatTitle(q), sc.label, sc.id, refOf(q),
          r.branch, r.task_title, q.outcome?.summary, q.triage?.task, q.triage?.blocker,
          rev.reason, rev.code, app.reason, app.code, ...labels,
        ]);
      }
      return true;
    }
    qs() {
      if (this.lane !== 'owner' && this.lane !== 'ops') return [];
      const base = this.laneBaseQs(this.lane);
      const eff = this.effectiveScope(base);
      return base.filter(q => this.matchesUiFilters(q, eff));
    }
    archiveRows() {
      const raw = Array.isArray(lastData?.archive) ? lastData.archive : [];
      const rows = raw.map(item => Object.assign({}, item, {
        _at: ts(item.closed_at || item.answered_at || item.updated_at || item.created_at || item.at),
      }));
      rows.sort((a, b) => b._at - a._at);
      if (!one(this.searchText)) return rows;
      return rows.filter(r => this.matchesSearch([
        r.id, r.ref, r.work_item_ref, r.title, r.kind, r.gate, r.answer, r.answer_text, r.status, r.note,
      ]));
    }
    sections(lane) {
      const state = lastData?.triage || {};
      const history = Array.isArray(state.history) ? state.history : [];
      const declined = lastData?.loome?.work_items?.auto_declined;
      const managed = ALL.filter(q => q.managed).sort((a, b) => b.t - a.t);
      const searching = !!one(this.searchText);
      const matchInfo = q => !searching || this.matchesSearch([
        q.id, q.title, q.body, q.triage?.task, q.triage?.note, q.run_id,
      ]);
      if (lane === 'archive') {
        const hasRawArchive = Array.isArray(lastData?.archive) && lastData.archive.length > 0;
        const arch = this.archiveRows();
        const groups = [];
        if (hasRawArchive) {
          if (arch.length) groups.push(['archive', '近期已归档（HITL 与已完成工作项）', arch]);
        } else if (history.length) {
          const histRows = [...history].reverse().filter(r => !searching || this.matchesSearch([r.id, r.task, r.note, r.replacement]));
          if (histRows.length) groups.push(['history', '已关闭的旧提醒', histRows]);
        }
        if (Array.isArray(declined) && declined.length) {
          const declRows = declined.filter(r => !searching || this.matchesSearch([r.id, r.alias, r.number, r.title, r.repro_attempt?.evidence]));
          if (declRows.length) groups.push(['declined', '自动拒绝记录', declRows]);
        }
        return groups.map(([key, label, rows]) => ({ key, label, rows, count: rows.length }));
      }
      const groups = [
        ['internal', '技术核查', managed.filter(q => q.triage.queue === 'internal' && matchInfo(q))],
        ['restricted', '已拦截的操作', managed.filter(q => q.triage.queue === 'restricted' && matchInfo(q))],
        ['notice', '通知', ALL.filter(q => laneOf(q) === 'info' && !q.managed && matchInfo(q)).sort((a, b) => b.t - a.t)],
      ];
      return groups.filter(([, , rows]) => rows.length).map(([key, label, rows]) => ({ key, label, rows, count: rows.length }));
    }
    laneCount(lane) {
      if (lane === 'owner') return ALL.filter(q => q.answerable && !q.managed && laneOf(q) === 'owner').length;
      if (lane === 'ops') return ALL.filter(q => !q.managed && laneOf(q) === 'ops').length;
      if (lane === 'archive') {
        const archLen = Array.isArray(lastData?.archive) ? lastData.archive.length : 0;
        const histLen = Array.isArray(lastData?.triage?.history) ? lastData.triage.history.length : 0;
        const declLen = Array.isArray(lastData?.loome?.work_items?.auto_declined) ? lastData.loome.work_items.auto_declined.length : 0;
        return (archLen || histLen) + declLen;
      }
      if (lane === 'info') {
        return ALL.filter(q => laneOf(q) === 'info').length;
      }
    }
    laneNav() {
      const lanes = [
        ['owner', '需要我处理', this.laneCount('owner')],
        ['info', '只需了解', this.laneCount('info')],
        ['ops', '流程异常', this.laneCount('ops')],
        ['archive', '已归档', this.laneCount('archive')],
      ];
      return h('div', { class: 'wbq-lanes', role: 'group', 'aria-label': '按状态查看' }, lanes.map(([key, label, n]) =>
        h('button', {
          type: 'button',
          class: 'wbq-lane-btn lane-' + key,
          'data-lane': key,
          'aria-pressed': String(this.lane === key),
          onclick: () => {
            if (this.sheet || this.lane === key) return;
            this.lane = key; this.focusId = this.curGroup = null; this.askDiscard = false;
            setUrlParam('lane', key === 'owner' ? null : key);
            this.render(true);
            this.lanes?.querySelector('[data-lane="' + key + '"]')?.focus({ preventScroll: true });
          },
        }, label, h('span', { text: n }))));
    }
    recordGroup(g) {
      const section = h('section', { class: 'wbq-group wbq-records', 'data-g': g.key });
      if (g.key === 'declined') {
        section.append(this.renderDeclined(g.rows));
        return section;
      }
      section.append(h('div', { class: 'wbq-ghead' }, h('b', { text: g.label }), h('span', { class: 'wbq-gn', text: g.count })));
      const body = h('div', { class: 'wbq-record-list' });
      for (const row of g.rows) {
        if (g.key === 'archive') {
          const isHitl = row.kind === 'hitl';
          const kindTxt = isHitl ? ('已关闭 ' + (row.gate || 'HITL')) : (KIND_ZH[row.kind] || row.kind || '已完成');
          const cleanTitle = stripLeadingId(row.title || row.id || '已归档记录');
          const at = row._at || ts(row.closed_at || row.answered_at || row.updated_at || row.created_at || row.at);
          const ansChip = row.answer ? h('span', { class: 'wbq-chip', text: choiceLabel(row.answer) }) : null;
          const entry = h('div', { class: 'wbq-record wbq-archive-row', 'data-id': row.id || '' },
            h('div', { class: 'wbq-record-title' },
              h('span', { class: 'wbq-arch-kind ' + (isHitl ? 'hitl' : 'wi'), text: kindTxt }),
              h('b', { class: 'wbq-arch-title' }, renderRefText(cleanTitle)),
              ansChip,
              at ? h('time', { class: 'wbq-muted', text: abs(at) }) : null),
            row.answer_text ? h('div', { class: 'wbq-record-note' }, renderRefText(clip(row.answer_text, 240))) : null);
          const recKey = row.id || row.ref || row.work_item_ref || cleanTitle;
          const techDet = h('details', {
            open: this.openRecords.has(recKey),
            ontoggle: () => { if (!techDet.isConnected) return; if (techDet.open) this.openRecords.add(recKey); else this.openRecords.delete(recKey); },
          },
            h('summary', { text: '技术标识' }),
            h('small', { class: 'wbq-muted', text: [row.id, row.ref || row.work_item_ref, row.status, row.gate].filter(Boolean).join(' · ') }));
          entry.append(techDet);
          body.append(entry);
          continue;
        }
        const tri = row.triage;
        const notice = g.key === 'notice', archived = g.key === 'history';
        const title = archived ? row.task : notice ? (row.op.key.startsWith('notice') && row.gate === 'GATE' ?
          '未分类的操作已被拦截' : stripLeadingId(row.title || '工作台通知')) : tri.task;
        const at = ts(archived ? row.at : row.created_at);
        const note = archived ? row.note : notice ? null : tri.note;
        const entry = h('div', { class: 'wbq-record' },
          h('div', { class: 'wbq-record-title' }, h('b', null, renderRefText(title)), at ? h('time', { class: 'wbq-muted', text: abs(at) }) : null),
          note ? h('div', { class: 'wbq-record-note' }, renderRefText(note)) : null);
        const detail = h('details', { open: this.openRecords.has(row.id), ontoggle: () => {
          if (!detail.isConnected) return;
          if (detail.open) this.openRecords.add(row.id); else this.openRecords.delete(row.id);
        } }, h('summary', { text: notice ? '查看通知' : '查看依据' }));
        if (notice) detail.append(h('div', { class: 'wbq-record-body' }, renderRefText(row.body || '暂无补充内容')));
        const refs = [row.id, ...(tri?.related || []), archived ? row.replacement : row.run_id].filter(Boolean);
        detail.append(h('small', { class: 'wbq-muted', text: refs.join(' · ') }));
        if (row.managed) detail.append(h('button', { class: 'wbq-link', onclick: () => panel(lastData, {
          managedId: row.id, filter: { ids: [row.id] }, title: '原始待办' }) }, '查看原始待办'));
        entry.append(detail); body.append(entry);
      }
      section.append(body);
      return section;
    }
    renderRecords(frag) {
      const groups = this.sections(this.lane);
      const state = lastData?.triage;
      const archive = this.lane === 'archive';
      const stale = !archive && state && (state.error || !state.checked || Date.now() / 1000 - state.checked > 420);
      const hint = archive
        ? '显示近期已关闭的 HITL 与已完成工作项（按时间倒序）。'
        : '无需提交。技术核查中的任务仍保留进度，受限操作继续拦截。';
      if (groups.length) frag.append(h('p', { class: 'wbq-record-hint' }, hint));
      if (stale) frag.append(h('div', { class: 'wbq-note', text: '后台核查尚未更新，以下是上次记录。' }));
      for (const g of groups) frag.append(this.recordGroup(g));
      if (!groups.length && !staleQuestions) {
        const emptyTxt = one(this.searchText)
          ? (archive ? '没有匹配的归档记录' : '没有匹配的进展或通知')
          : (archive ? '暂无归档记录' : '暂无新进展或通知');
        frag.append(h('div', { class: 'wbq-empty', text: emptyTxt }));
      }
    }
    visible() { return this.root.isConnected && this.root.getClientRects().length > 0; }

    renderListOnly() {
      const qs = this.qs();
      this.renderedVersion = JSON.stringify([this.lane, this.effectiveScope(), this.onlySafeRec, one(this.searchText),
        qs.map(q => [q.id, q.updated_at]),
        this.lane === 'archive' ? this.archiveRows().map(r => r.id || r.alias) : null]);
      const frag = document.createDocumentFragment();
      if (staleQuestions) frag.append(h('div', { class: 'wbq-note', text: '待办未能刷新，已保留上次内容和草稿。请等待下一次核查。' }));
      if (this.lane === 'info' || this.lane === 'archive') this.renderRecords(frag);
      else {
        if (this.lane === 'ops' && qs.length) {
          frag.append(h('p', { class: 'wbq-record-hint', text: '以下为流程异常（如评审器格式异常、同步冲突等），已从顶栏「待决策」红点中剔除，避免干扰业务决策。' }));
        }
        if (!qs.length && !staleQuestions) {
          const emptyMsg = !lastData ? '加载中…'
            : (one(this.searchText) || this.effectiveScope() !== 'all' || this.onlySafeRec)
              ? '当前筛选条件下没有匹配的条目'
              : (this.lane === 'ops' ? '当前没有流程异常' : '没有待决策的问题');
          frag.append(h('div', { class: 'wbq-empty', text: emptyMsg }));
        }
        for (const g of this.groups(qs)) frag.append(this.renderGroup(g));
      }
      this.list.replaceChildren(frag);
      this.renderBatchBar(qs);
      this.renderOutline(qs);
      this.renderFoot();
    }
    renderBatchBar(qs) {
      const old = this.head.querySelector('.wbq-batchbar');
      if (this.lane !== 'owner' || !qs.length) { if (old) old.remove(); return; }
      const baseQs = this.laneBaseQs('owner');
      const effScope = this.effectiveScope(baseQs);
      const eligible = qs.filter(isBatchRecEligible);
      const blocked = qs.filter(q => !isBatchRecEligible(q));
      const matched = effScope === 'all' ? null : baseQs.find(q => scopeOf(q).id === effScope);
      const activeScopeLabel = effScope === 'all' ? '当前视图' : (matched ? scopeOf(matched).label : effScope);
      const msg = `当前筛选「${clip(activeScopeLabel, 18)}」共 ${qs.length} 条：${eligible.length} 条可安全按推荐处理，${blocked.length} 条需人工确认或缺少安全推荐，将自动跳过`;
      const bbar = h('div', { class: 'wbq-batchbar' },
        h('span', { class: 'wbq-batchbar-msg', text: msg }),
        h('span', { class: 'wbq-sp' }),
        h('button', {
          type: 'button',
          class: 'wbq-primary wbq-batchbar-go',
          disabled: !eligible.length,
          onclick: () => this.openBatchRecommendSheet(eligible, blocked),
        }, `一键采纳 ${eligible.length} 条推荐（预览确认）`));
      if (old) old.replaceWith(bbar);
      else this.head.querySelector('.wbq-filterbar')?.append(bbar);
    }
    render(resetScroll) {
      // Keep the active draft stable, but never let a focused field pin a closed card.
      const qs = this.qs();
      const effScope = this.effectiveScope();
      const version = JSON.stringify([this.lane, effScope, this.onlySafeRec, one(this.searchText),
        qs.map(q => [q.id, q.updated_at]),
        this.lane === 'archive' ? this.archiveRows().map(r => r.id || r.alias) : null]);
      const active = this.typing() ? document.activeElement : null;
      const isSearchActive = active === this.searchInput;
      const editing = !isSearchActive ? active?.closest('.wbq-card[data-id]') : null;
      if ((active && !isSearchActive && version === this.renderedVersion) || (this.sheet && this.sheet.phase !== 'done')) {
        this.pending = true;
        if (!this.sheet) { this.renderHead(qs); this.renderFoot(); }
        return;
      }
      if (isSearchActive) { this.pending = true; this.renderListOnly(); return; }
      this.renderedVersion = version;
      this.pending = false;
      const scroller = this.o.mode === 'panel' ? this.list : null;
      const top = scroller ? scroller.scrollTop : 0;
      this.renderHead(qs);
      const frag = document.createDocumentFragment();
      if (staleQuestions) frag.append(h('div', { class: 'wbq-note', text: '待办未能刷新，已保留上次内容和草稿。请等待下一次核查。' }));
      if (this.lane === 'info' || this.lane === 'archive') this.renderRecords(frag);
      else {
        if (this.lane === 'ops' && qs.length) {
          frag.append(h('p', { class: 'wbq-record-hint', text: '以下为流程异常（如评审器格式异常、同步冲突等），已从顶栏「待决策」红点中剔除，避免干扰业务决策。' }));
        }
        if (!qs.length && !staleQuestions) {
          const emptyMsg = !lastData ? '加载中…'
            : (one(this.searchText) || effScope !== 'all' || this.onlySafeRec)
              ? '当前筛选条件下没有匹配的条目'
              : (this.lane === 'ops' ? '当前没有流程异常' : '没有待决策的问题');
          frag.append(h('div', { class: 'wbq-empty', text: emptyMsg }));
        }
        for (const g of this.groups(qs)) frag.append(this.renderGroup(g));
      }
      if (editing && QIDX.get(editing.dataset.id)?.updated_at === editing.dataset.version) {
        const next = frag.querySelector('.wbq-card[data-id="' + CSS.escape(editing.dataset.id) + '"]');
        if (next) next.replaceWith(editing);
      }
      this.list.replaceChildren(frag);
      if (editing && active.isConnected) active.focus({ preventScroll: true });
      if (scroller) scroller.scrollTop = resetScroll ? 0 : top;
      this.renderOutline(qs);
      this.renderFoot();
      if (this.sheet && this.sheet.phase !== 'done') this.renderSheet();
    }
    // Bugs loome declined by itself because a full repro run could not reproduce them: findable here, and reopenable once with new information.
    renderDeclined(rows) {
      const det = h('details', { class: 'wbq-decl', open: this.declOpen, ontoggle: () => { if (det.isConnected) this.declOpen = det.open; } },
        h('summary', null, '无法复现，已自动拒绝', h('span', { class: 'wbq-muted', text: ` ${rows.length} 条` })));
      for (const r of rows) {
        const ref = str(r.alias || r.number || r.id), a = r.repro_attempt || {}, st = DECL.get(ref) || {};
        DECL.set(ref, st);
        const note = h('input', { type: 'text', placeholder: '新的线索，如复现步骤、账号类型、出现时间', value: st.text || '', oninput: () => { st.text = note.value; btn.disabled = !note.value.trim(); } });
        const btn = h('button', { class: 'wbq-btn one', disabled: !(st.text || '').trim() || st.busy, onclick: async () => {
          btn.disabled = true; st.busy = true;
          const res = MOCK ? { ok: true, message: '模拟：已重开' } : await window.WBActions.post('work_item_reopen', ref, note.value.trim());
          st.busy = false; st.msg = res.ok ? res.message : '没有重开：' + (res.message || res.status); if (res.ok) st.text = '';
          this.render();
        } }, '重开并再试一次');
        det.append(h('div', { class: 'wbq-declrow' },
          h('div', null, h('span', { class: 'mono wbq-muted', text: ref + ' ' }), h('b', { text: str(r.title) })),
          a.evidence ? h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '试过什么' }), str(a.evidence)) : null,
          h('div', { class: 'wbq-muted', text: [a.at && '复现于 ' + abs(ts(a.at)), a.environment && '环境 ' + str(a.environment), a.commit && '版本 ' + str(a.commit).slice(0, 9),
            Array.isArray(a.reporters_not_told) && a.reporters_not_told.length && '还没告诉提出人：' + a.reporters_not_told.map(x => typeof x === 'string' ? x : str(x && (x.name || x.reporter || x.requester)) || '未知').join('、')].filter(Boolean).join(' · ') }),
          h('div', { class: 'wbq-declact' }, note, btn), st.msg ? h('div', { class: 'wbq-blocked', text: st.msg }) : null));
      }
      return det;
    }
    renderHead(qs) {
      const full = this.o.mode === 'inline' && !this.filter;
      const seg = h('span', { class: 'wbq-seg' },
        h('button', { type: 'button', class: this.groupBy === 'type' ? 'on' : '', onclick: () => { this.groupBy = 'type'; savePref(Object.assign(loadPref(), { groupBy: 'type' })); this.render(true); } }, '按类型'),
        h('button', { type: 'button', class: this.groupBy === 'run' ? 'on' : '', onclick: () => { this.groupBy = 'run'; savePref(Object.assign(loadPref(), { groupBy: 'run' })); this.render(true); } }, '按任务'));
      const focusedLane = this.lanes?.querySelector(':focus')?.dataset.lane;
      this.lanes = full ? this.laneNav() : null;
      if (!full) {
        const kids = [h('span', { class: 'wbq-count', text: qs.length + (this.o.managedId ? ' 条原始待办' : ' 个待决策') })];
        if (qs.length > 1 && qs.some(q => q.run_id)) kids.push(h('span', { class: 'wbq-sp' }), seg);
        if (MOCK) kids.push(h('span', { class: 'wbq-mock', title: '提交只在页面里模拟，不会真的回答', text: 'MOCK' }));
        this.head.replaceChildren(...kids.filter(Boolean));
        if (droppedNote) {
          this.head.append(h('div', { class: 'wbq-note' }, `${droppedNote} 项草稿已丢弃（问题已变化或已关闭）`, h('button', { class: 'wbq-link', onclick: () => { droppedNote = 0; this.renderHead(this.qs()); } }, '知道了')));
        }
        return;
      }

      const bar = h('div', { class: 'wbq-filterbar' });
      const row1 = h('div', { class: 'wbq-frow wbq-frow-lanes' }, this.lanes);
      if ((this.lane === 'owner' || this.lane === 'ops') && qs.length > 1 && qs.some(q => q.run_id)) {
        row1.append(h('span', { class: 'wbq-sp' }), seg);
      }
      if (MOCK) row1.append(h('span', { class: 'wbq-mock', title: '提交只在页面里模拟，不会真的回答', text: 'MOCK' }));
      bar.append(row1);

      const row2 = h('div', { class: 'wbq-frow wbq-frow-filters' });
      const baseQs = (this.lane === 'owner' || this.lane === 'ops') ? this.laneBaseQs(this.lane) : [];
      const effScope = this.effectiveScope(baseQs);
      if (baseQs.length) {
        const scopeMap = new Map();
        for (const q of baseQs) {
          const sc = scopeOf(q);
          if (!scopeMap.has(sc.id)) scopeMap.set(sc.id, { id: sc.id, label: sc.label, count: 0 });
          scopeMap.get(sc.id).count += 1;
        }
        const scopes = [...scopeMap.values()].sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
        const scopeRow = h('div', { class: 'wbq-scopes', role: 'group', 'aria-label': '按范围筛选' });
        const mkScopeBtn = (id, label, count, fullTitle) => h('button', {
          type: 'button',
          class: 'wbq-scope-pill' + (effScope === id ? ' on' : ''),
          'data-scope': id,
          'aria-pressed': String(effScope === id),
          title: fullTitle || label,
          onclick: () => {
            this.scopeFilter = id;
            setUrlParam('scope', id === 'all' ? null : id);
            savePref(Object.assign(loadPref(), { scope: id }));
            this.render(true);
          },
        }, clip(label, 20), h('span', { class: 'wbq-scope-n', text: String(count) }));
        scopeRow.append(mkScopeBtn('all', '全部', baseQs.length, '全部范围'));
        for (const sc of scopes) scopeRow.append(mkScopeBtn(sc.id, sc.label, sc.count, sc.label));
        row2.append(scopeRow);
      }

      const tools = h('div', { class: 'wbq-ftools' });
      if (this.lane === 'owner') {
        tools.append(h('button', {
          type: 'button',
          class: 'wbq-safe-toggle' + (this.onlySafeRec ? ' on' : ''),
          'aria-pressed': String(this.onlySafeRec),
          onclick: () => { this.onlySafeRec = !this.onlySafeRec; this.render(true); },
        }, this.onlySafeRec ? '✓ 仅看可安全按推荐' : '仅看可安全按推荐'));
      }
      this.searchInput.placeholder = this.lane === 'archive' ? '搜索归档标题、回答、ID…' : '搜索标题、范围、摘要…';
      if (this.searchInput.value !== this.searchText) this.searchInput.value = this.searchText;
      tools.append(this.searchInput);
      row2.append(tools);
      bar.append(row2);

      this.head.replaceChildren(bar);
      this.renderBatchBar(qs);
      if (focusedLane) this.lanes?.querySelector('[data-lane="' + focusedLane + '"]')?.focus({ preventScroll: true });
      if (droppedNote) {
        this.head.append(h('div', { class: 'wbq-note' }, `${droppedNote} 项草稿已丢弃（问题已变化或已关闭）`, h('button', { class: 'wbq-link', onclick: () => { droppedNote = 0; this.renderHead(this.qs()); } }, '知道了')));
      }
    }
    groups(qs) {
      const byKey = new Map();
      const put = (k, mk, q) => { if (!byKey.has(k)) byKey.set(k, Object.assign({ key: k, items: [] }, mk())); byKey.get(k).items.push(q); };
      const runCount = new Map(); for (const q of qs) if (q.run_id) runCount.set(q.run_id, (runCount.get(q.run_id) || 0) + 1);
      for (const q of qs) {
        if (this.groupBy === 'run' && q.run_id && runCount.get(q.run_id) > 1) {
          put('run:' + q.run_id, () => { const r = runOf(q); return { kind: 'run', order: -1, label: `同一 run 的 ${runCount.get(q.run_id)} 个问题`, sub: [r && runLabel(r), r && r.branch, q.run_id].filter(Boolean).join(' · '), expl: '这些问题来自同一个 run，通常是同一故障的几次提醒，可以一起回答。' }; }, q);
        } else {
          const k = q.op.table === 'H6' ? 'task:' + runRoute(q)
            : (q.unpushed && q.op.table === 'work_item') ? 'type:work_item|unpushed'
            : 'type:' + q.op.key + '|' + choicesOf(q).slice().sort().join('/');
          put(k, () => { const gi = groupInfo(q); const b = baseKey(q.op.key); const i = GROUP_ORDER.indexOf(b); return { kind: 'type', order: i < 0 ? 50 : i, label: gi.label, expl: gi.expl, sub: '' }; }, q);
        }
      }
      const gs = [...byKey.values()];
      for (const g of gs) g.items.sort((a, b) => (a.answerable ? 0 : 1) - (b.answerable ? 0 : 1) || a.t - b.t);
      gs.sort((a, b) => a.order - b.order || b.items.length - a.items.length || (a.items[0].t - b.items[0].t));
      return gs;
    }
    renderOutline(qs) {
      const isReading = this.lane === 'info' || this.lane === 'archive';
      this.root.classList.toggle('wbq-reading', isReading);
      if (isReading) {
        const groups = this.sections(this.lane);
        if (this.wbol) {
          this.wbol.meta(groups.length ? groups.length + ' 组' : '暂无分组');
          this.wbol.set(groups.map(({ key, label, count }) => ({ key, label, count })), this.curGroup);
        } else if (this.outline) this.outline.replaceChildren(...groups.map(g =>
          h('button', { class: 'wbq-link', onclick: () => this.jumpGroup(g.key) }, g.label + ' ' + g.count)));
        return;
      }
      if (this.wbol) return this.renderWbol(qs);
      if (!this.outline) return;
      const gs = this.groups(qs);
      const nAns = qs.filter(q => q.answerable).length;
      const nPick = qs.filter(q => q.answerable && sel(q) && sel(q).choice).length;
      const ul = h('ol', { class: 'wbq-ol' });
      for (const g of gs) {
        const ans = g.items.filter(q => q.answerable);
        const picked = ans.filter(q => { const x = sel(q); return x && x.choice; });
        const irr = picked.some(q => effectOf(q, sel(q).choice).rev === 'irrev');
        const open = this.openOutline.has(g.key);
        const row = h('div', { class: 'wbq-olg' + (this.curGroup === g.key ? ' cur' : ''), 'data-g': g.key, title: g.sub || g.label },
          h('button', { class: 'wbq-oltw', title: open ? '收起问题列表' : '展开问题列表', onclick: ev => { ev.stopPropagation(); open ? this.openOutline.delete(g.key) : this.openOutline.add(g.key); this.renderOutline(this.qs()); } }, open ? '▾' : '▸'),
          h('span', { class: 'wbq-oll', text: g.label }),
          irr ? h('span', { class: 'wbq-olirr', title: '已选的答案里有不可撤销的', text: '⚠' }) : null,
          h('span', { class: 'wbq-oln', title: ans.length ? `已选 ${picked.length} / 可答 ${ans.length}` : '仅通知', text: ans.length ? `${picked.length}/${ans.length}` : String(g.items.length) }));
        row.addEventListener('click', () => this.jumpGroup(g.key));
        const li = h('li', null, row);
        if (ans.length) { const bar = h('div', { class: 'wbq-olbar' }, h('i', { style: `width:${Math.round(100 * picked.length / ans.length)}%` })); li.append(bar); }
        if (open) {
          const sub = h('ul', { class: 'wbq-olq' });
          for (const q of g.items) {
            const x = sel(q); const r = results[q.id];
            const st = !q.answerable ? 'notice' : r && r.status && r.status !== 'pending' ? (r.status === 'answered' ? 'done' : 'bad') : x && x.choice ? 'picked' : 'open';
            const it = h('li', { class: 'wbq-olqi ' + st + (this.focusId === q.id ? ' focus' : ''), title: q.title },
              h('span', { class: 'wbq-olst', text: { notice: '·', done: '✓', bad: '✕', picked: '●', open: '○' }[st] }),
              h('span', { class: 'wbq-olqt', text: whatTitle(q) }));
            it.addEventListener('click', ev => { ev.stopPropagation(); if (this.collapsed.has(g.key)) { this.collapsed.delete(g.key); this.render(); } this.focus(q.id, true); });
            sub.append(it);
          }
          li.append(sub);
        }
        ul.append(li);
      }
      const sc = this.outline.scrollTop;
      this.outline.replaceChildren(
        h('div', { class: 'wbq-olhead' }, h('b', { text: '分组' }), h('span', { class: 'wbq-muted', text: ` ${gs.length} 组 · 已选 ${nPick}/${nAns}` }),
          h('button', { class: 'wbq-oltog', title: '收起导航（[）', onclick: () => this.toggleOutline() }, '«')),
        h('div', { class: 'wbq-oltools' },
          h('button', { class: 'wbq-link', onclick: () => { for (const g of gs) this.openOutline.add(g.key); this.renderOutline(this.qs()); } }, '展开全部'),
          h('button', { class: 'wbq-link', onclick: () => { this.openOutline.clear(); this.renderOutline(this.qs()); } }, '收起全部')),
        ul);
      this.outline.scrollTop = sc;
    }
    renderWbol(qs) {
      const gs = this.groups(qs);
      const nAns = qs.filter(q => q.answerable).length;
      const nPick = qs.filter(q => q.answerable && sel(q) && sel(q).choice).length;
      this.wbol.meta(gs.length ? `${gs.length} 组 · 已选 ${nPick}/${nAns}` : '暂无分组');
      this.wbol.set(gs.map(g => {
        const ans = g.items.filter(q => q.answerable);
        const picked = ans.filter(q => { const x = sel(q); return x && x.choice; });
        return {
          key: g.key, label: g.label, sub: g.sub,
          count: ans.length ? `${picked.length}/${ans.length}` : g.items.length,
          countTip: ans.length ? `已选 ${picked.length} / 可答 ${ans.length}` : '仅通知',
          warn: picked.some(q => effectOf(q, sel(q).choice).rev === 'irrev') ? '已选的答案里有不可撤销的' : null,
          progress: ans.length ? picked.length / ans.length : null,
          children: g.items.map(q => {
            const x = sel(q); const r = results[q.id];
            const st = !q.answerable ? 'notice' : r && r.status && r.status !== 'pending' ? (r.status === 'answered' ? 'done' : 'bad') : x && x.choice ? 'picked' : 'open';
            return { key: q.id, label: whatTitle(q), state: st, tip: q.title };
          }),
        };
      }), this.curGroup);
    }
    // Collapse the outline to a thin rail, like the other views (outline.js); remembered per browser.
    toggleOutline(force) {
      const c = force != null ? force : !this.root.classList.contains('ol-collapsed');
      this.root.classList.toggle('ol-collapsed', c);
      localStorage.setItem('wbol:decide', c ? '1' : '0');
    }
    jumpGroup(key) {
      const el = this.list.querySelector(`.wbq-group[data-g="${CSS.escape(key)}"]`);
      if (!el) return;
      const sc = this.scroller;
      if (sc) sc.scrollTo({ top: el.getBoundingClientRect().top - sc.getBoundingClientRect().top + sc.scrollTop - 4, behavior: 'smooth' });
      else {
        const off = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--wbnav-h')) || 0;
        window.scrollTo({ top: el.getBoundingClientRect().top + window.scrollY - off - 4, behavior: 'smooth' });
      }
      this.curGroup = key; this.markCur();
    }
    spy() {
      if (!this.outline && !this.wbol) return;
      const off = (this.scroller ? this.scroller.getBoundingClientRect().top : (parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--wbnav-h')) || 0)) + 40;
      let cur = null;
      for (const el of this.list.querySelectorAll('.wbq-group')) { if (el.getBoundingClientRect().top - off <= 0) cur = el.dataset.g; else break; }
      if (!cur) { const f = this.list.querySelector('.wbq-group'); cur = f && f.dataset.g; }
      if (cur !== this.curGroup) { this.curGroup = cur; this.markCur(); }
    }
    markCur() {
      if (this.wbol) { this.wbol.current(this.curGroup); return; }
      for (const r of this.outline.querySelectorAll('.wbq-olg')) r.classList.toggle('cur', r.dataset.g === this.curGroup);
      const c = this.outline.querySelector('.wbq-olg.cur');
      if (c) { const o = this.outline.getBoundingClientRect(), b = c.getBoundingClientRect(); if (b.top < o.top || b.bottom > o.bottom) c.scrollIntoView({ block: 'nearest' }); }
    }
    renderGroup(g) {
      const open = !this.collapsed.has(g.key);
      const ans = g.items.filter(q => q.answerable);
      const head = h('div', { class: 'wbq-ghead' + (g.kind === 'run' ? ' run' : '') },
        h('button', { class: 'wbq-tw', title: open ? '折叠' : '展开', onclick: () => { open ? this.collapsed.add(g.key) : this.collapsed.delete(g.key); this.render(); } }, open ? '▾' : '▸'),
        h('span', { class: 'wbq-glabel', text: g.label }), h('span', { class: 'wbq-gn', text: g.items.length }),
        g.sub ? h('span', { class: 'wbq-gsub mono', text: g.sub }) : null);
      const box = h('section', { class: 'wbq-group', 'data-g': g.key }, head);
      if (open && g.key === 'task:archive') {
        const eligible = ans.filter(q => q.choices.includes('keep folder') && !drafts[q.id] &&
          q.context.review?.category === 'archive' && runOf(q)?.status === 'manual' && !results[q.id]);
        if (eligible.length) head.append(h('span', { class: 'wbq-sp' }), h('button', {
          class: 'wbq-btn', text: '复查归档 · ' + eligible.length + ' 项',
          title: '仅关闭已核对的旧提醒，保留所有目录，跳过有草稿的卡片',
          onclick: () => {
            if (this.sheet) return;
            this.sheet = { ticks: {}, phase: 'review', ids: null, results: null,
              archive: eligible.map(q => [q, { u: q.updated_at, choice: 'keep folder', src: 'archive', f: {} }]) };
            this.renderSheet();
          }
        }));
      }
      if (open && g.expl) box.append(h('div', { class: 'wbq-gexpl', text: g.expl }));
      if (open && ans.length > 1 && !ans.some(q => q.hard_gate || q.op.table === "H4" || (q.triage && !q.triage.sufficient && !(q.outcome && q.outcome.structured))) && (ans[0].op.table !== 'H6' || ans.every(q => sameKind(q) === sameKind(ans[0])))) {
        const controls = this.groupActions(g, ans);
        box.append(ans[0].op.table === 'H6' ? h('details', { class: 'wbq-batch' },
          h('summary', { text: '批量选择 · ' + ans.length + ' 项' }), controls) : controls);
      }
      if (open && g.items.length && g.items.every(isH4Q)) {
        for (const sg of groupH4Questions(g.items)) {
          box.append(this.renderH4GroupCard(sg, g));
        }
        return box;
      }
      if (open) for (const q of g.items) box.append(this.renderCard(q, g));
      return box;
    }
    renderH4GroupCard(sg, g) {
      const root = sg.root_work_item || {};
      const sum = sg.summary || {};
      const card = h('article', { class: 'wbq-card wbq-h4-card', 'data-h4-group': sg.group_key });
      const badgeCls = st => st === 'pass' ? 'ok' : st === 'fail' ? 'bad' : 'warn';
      const statusZh = st => ({ pass: '通过', fail: '未通过', ops_error: '异常', partial: '部分通过', pending: '进行中', unknown: '未知' }[st] || st);
      const firstRev = sg.items.map(reviewOf).find(Boolean);
      const head = h('div', { class: 'wbq-ctop wbq-h4-head' },
        h('span', { class: 'wbq-kind k-H4', text: '交付验收' }),
        h('span', { class: 'wbq-what' }, renderRefText(stripLeadingId(root.title || sg.group_key))),
        h('span', { class: 'wbq-chip', text: `${sum.total_active || sg.items.length} 个子交付` }),
        sum.total_superseded > 0 ? h('span', { class: 'wbq-chip', title: '已自动收拢同一工作项的过期重复 H4', text: `已收拢 ${sum.total_superseded} 条过期` }) : null,
        sum.tests && sum.tests !== 'unknown' ? h('span', { class: 'wbq-chip wbq-h4-' + badgeCls(sum.tests), text: '测试 ' + statusZh(sum.tests) }) : null,
        sum.review && sum.review !== 'unknown' ? h('span', { class: 'wbq-chip wbq-h4-' + badgeCls(sum.review), title: (firstRev && firstRev.reason) || '', text: '评审 ' + statusZh(sum.review) }) : null);
      const meta = h('div', { class: 'wbq-meta' },
        root.repos && root.repos.length ? h('span', { class: 'mono', text: root.repos.join(', ') }) : null);
      const acceptable = sg.items.filter(q => choicesOf(q).includes('accept'));
      const actions = h('div', { class: 'wbq-h4-actions' },
        h('button', {
          type: 'button',
          class: 'wbq-primary',
          text: `批量验收 (${acceptable.length})`,
          disabled: !acceptable.length,
          onclick: ev => {
            ev.stopPropagation();
            const ids = [];
            for (const q of acceptable) {
              setSel(q, 'accept', 'group');
              ids.push(q.id);
            }
            this.render();
            if (ids.length) this.openSheet(ids);
          },
        }),
        h('button', {
          type: 'button',
          class: 'wbq-link',
          text: '清空选择',
          onclick: ev => {
            ev.stopPropagation();
            for (const q of sg.items) setSel(q, null, 'own');
            this.render();
          },
        }));
      const defaultOpen = sg.items.length === 1 || sg.items.some(q => sel(q) && sel(q).choice === 'rework');
      const isOpen = this.h4GroupOpen.has(sg.group_key) ? this.h4GroupOpen.get(sg.group_key) : defaultOpen;
      const children = h('details', {
        class: 'wbq-h4-children',
        'data-h4-group': sg.group_key,
        open: isOpen,
        ontoggle: () => {
          if (!children.isConnected) return;
          this.h4GroupOpen.set(sg.group_key, Boolean(children.open));
        },
      },
        h('summary', { text: `展开子工作项与分支 (${sg.items.length}) · 可单项返工` }),
        ...sg.items.map(q => this.renderCard(q, g)));
      card.append(head, meta, actions, children);
      return card;
    }
    groupActions(g, ans) {
      const union = []; for (const q of ans) for (const c of choicesOf(q)) if (c !== '*text' && c !== CONT && !union.includes(c)) union.push(c);
      const bar = h('div', { class: 'wbq-gact' }, h('span', { class: 'wbq-muted', text: '全部：' }));
      const hasRec = ans.some(q => isBatchRecEligible(q) && q.rec && q.rec.choice !== CONT);
      const applyAll = choice => { for (const q of ans) { const s = sel(q); if (s && s.src === 'own') continue; if (choice === '*rec' && !isBatchRecEligible(q)) continue; const c = choice === '*rec' ? (q.rec && q.rec.choice) : choice; if (c && c !== CONT && choicesOf(q).includes(c)) setSel(q, c, 'group'); } this.render(); };
      if (hasRec && union.length > 1) bar.append(h('button', { class: 'wbq-btn', onclick: () => applyAll('*rec') }, '全部按推荐'));
      for (const c of union) {
        const n = ans.filter(q => choicesOf(q).includes(c)).length;
        const irr = ans.some(q => choicesOf(q).includes(c) && effectOf(q, c).rev === 'irrev');
        bar.append(h('button', { class: 'wbq-btn' + (irr ? ' irrev' : ''), title: irr ? '不可撤销：提交前仍需逐项勾选确认' : '', onclick: () => applyAll(c) },
          `全部选「${choiceLabel(c)}」`, n < ans.length ? h('span', { class: 'wbq-muted', text: ` ${n} 项` }) : null, irr ? h('span', { class: 'wbq-irr-dot', text: ' ⚠' }) : null));
      }
      const nOwn = ans.filter(q => { const s = sel(q); return s && s.src === 'own'; }).length;
      bar.append(h('button', { class: 'wbq-link', onclick: () => { for (const q of ans) setSel(q, null, 'own'); this.render(); } }, '全部清空'));
      if (nOwn) bar.append(h('button', { class: 'wbq-link', title: '把单独修改过的项也交回组选择', onclick: () => { for (const q of ans) { const s = drafts[q.id]; if (s && s.src === 'own') delete drafts[q.id]; } saveDrafts(); this.render(); } }, `撤销 ${nOwn} 项单独修改`));
      return bar;
    }
    renderCard(q, g) {
      const stopped = q.op.table === 'H6', gate = q.op.key === 'GATE:hard';
      const hasNeeds = hasStructuredNeeds(q);
      const needs = hasNeeds ? needsOf(q) : [];
      const s = sel(q); const res = results[q.id];
      const r = runOf(q);
      const card = h('article', { class: 'wbq-card' + (q.answerable ? '' : ' notice') + (this.focusId === q.id ? ' focus' : '') + (s && s.choice ? ' picked' : '') + (hasNeeds ? ' wbq-has-needs' : ''), 'data-id': q.id, tabindex: '-1',
        onclick: () => this.focus(q.id, false) });
      card.dataset.version = q.updated_at;
      const sameRun = q.run_id ? ALL.filter(x => x.run_id === q.run_id && matches(this.filter, x)).length : 0;
      const isBlockedNeeds = hasNeeds && q.outcome && q.outcome.outcome === 'blocked';
      const kindCls = 'wbq-kind k-' + baseKey(q.op.key).replace(/[^\w]/g, '_') + (isBlockedNeeds ? ' k-H6-blocked' : '');
      const kindText = hasNeeds
        ? (isBlockedNeeds ? '受阻' : '待回答') + ' · ' + needs.length + ' 题'
        : (gate ? '受限操作' : stopped ? runPurpose(q) : KIND_BADGE[baseKey(q.op.key)] || '问题');
      const statusEl = h('span', { class: 'wbq-st ' + (!q.answerable ? 'notice' : s && s.choice ? 'picked' : 'open'),
        title: !q.answerable ? '只是通知，没有要选的' : s && s.choice ? '已选好，还没提交；在底部「提交」后才生效' : '还没选',
        text: !q.answerable ? '仅通知' : s && s.choice ? '已选「' + choiceLabel(s.choice) + '」· 未提交' : (hasNeeds ? '待回答' : '待选择') });
      const top = h('div', { class: 'wbq-ctop' },
        h('span', { class: kindCls, text: kindText }),
        h('span', { class: 'wbq-what', title: q.title }, renderRefText(whatTitle(q))),
        // The left stripe's meaning, in words: amber = not chosen yet, blue = chosen (draft), grey = notice.
        statusEl,
        h('span', { class: 'wbq-wait', title: '提出于 ' + abs(q.t), text: q.answerable ? '等了 ' + dur(Date.now() - q.t) : rel(q.t) }));
      const wiMeta = q.context.work_item || (r && r.work_item) || null;
      const sc = scopeOf(q);
      const parentTitle = (q.root_work_item && q.root_work_item.title && q.root_work_item.title !== whatTitle(q) && q.root_work_item.title !== sc.label)
        ? stripLeadingId(q.root_work_item.title) : null;
      const extraLabels = (Array.isArray(q.labels) ? q.labels : []).filter(l => l && l !== sc.label && l !== '流程异常');
      const crumb = h('div', { class: 'wbq-crumb' },
        h('span', { class: 'wbq-scope-badge', text: sc.label }),
        parentTitle ? h('span', { class: 'wbq-crumb-sep', text: '›' }) : null,
        parentTitle ? h('span', { class: 'wbq-crumb-parent', text: clip(parentTitle, 28), title: parentTitle }) : null,
        h('span', { class: 'wbq-crumb-sep', text: '›' }),
        h('span', { class: 'wbq-crumb-kind', text: kindText }),
        extraLabels.slice(0, 3).map(l => h('span', { class: 'wbq-chip wbq-lbl-chip', text: l })));
      const meta = h('div', { class: 'wbq-meta' },
        wiMeta && wiMeta.source ? h('span', { class: 'wbq-chip', text: wiMeta.source }) : null,
        wiMeta && (wiMeta.type || wiMeta.kind) ? h('span', { class: 'wbq-chip', text: KIND_ZH[wiMeta.type || wiMeta.kind] || wiMeta.type || wiMeta.kind }) : null,
        wiMeta && wiMeta.priority ? h('span', { class: 'wbq-chip', text: wiMeta.priority }) : null,
        wiMeta && wiMeta.requester ? h('span', { text: '提出人 ' + wiMeta.requester }) : null,
        wiMeta && wiMeta.due ? h('span', { text: '截止 ' + abs(ts(wiMeta.due)) }) : null,
        wiMeta && wiMeta.overdue ? h('span', { class: 'wbq-chip own', text: wiMeta.status === 'needs_info' ? '待补充已超时' : '推迟已到期' }) : null,
        wiMeta && wiMeta.status === 'ready' && wiMeta.questions_open ? h('span', { class: 'wbq-chip own', text: '待回答开工问题' }) : null,
        stopped && r?.host ? h('span', { text: [r.host, CODE_ZH[q.op.code]].filter(Boolean).join(' · ') }) : null,
        sameRun > 1 && !(g && g.kind === 'run') ? h('button', { class: 'wbq-chip run', title: '切换到按 run 分组', onclick: e => { e.stopPropagation(); this.groupBy = 'run'; this.render(); const el = this.list.querySelector(`[data-g="run:${CSS.escape(q.run_id)}"]`); if (el) el.scrollIntoView({ block: 'start' }); } }, `同一 run 的 ${sameRun} 个问题`) : null,
        s && s.src === 'own' && g && this.groupHasSel(g, q) ? h('span', { class: 'wbq-chip own', text: '已单独修改' }) : null,
        s && s.src === 'group' ? h('span', { class: 'wbq-chip grp', text: '组选择' }) : null,
        res ? h('span', { class: 'wbq-res ' + (RES_ZH[res.status] || RES_ZH.error)[1], title: res.message || '', text: (RES_ZH[res.status] || RES_ZH.error)[0] + (res.message ? '：' + clip(res.message, 60) : '') }) : null);
      if (stopped || gate) card.classList.add('wbq-paused');
      if (hasNeeds) {
        return this.renderNeedsCard(q, g, card, top, statusEl, meta, crumb);
      }
      const tri = q.triage;
      const out = q.outcome || {};
      const hasRichOutcome = !!(out.structured && (one(out.summary) || (Array.isArray(out.done) && out.done.length) || (Array.isArray(out.left) && out.left.length)));
      const rev = reviewOf(q);
      const appSt = applyStatusOf(q);
      const gsLines = formatGitStatsLine(gitStatsOf(q));
      const missingFields = (tri && Array.isArray(tri.missing_fields)) ? tri.missing_fields.filter(Boolean) : [];
      const missingBanner = missingFields.length
        ? h('div', { class: 'wbq-miss-hints' },
            h('span', { class: 'wbq-k', text: '待补字段' }),
            missingFields.map(f => h('span', { class: 'wbq-chip wbq-h4-warn', text: MISSING_FIELD_ZH[f] || f })))
        : null;
      let statusBanner = null;
      if (rev || (appSt && (appSt.reason || appSt.code))) {
        const isOpsErr = rev && rev.status === 'ops_error';
        const isFail = rev && (rev.status === 'fail' || rev.status === 'must_fix');
        const isPass = rev && rev.status === 'pass';
        const cls = isOpsErr ? 'ops' : isFail ? 'bad' : isPass ? 'ok' : 'warn';
        const badgeText = isOpsErr ? '评审异常' : isFail ? '评审未通过' : isPass ? '评审通过' : (appSt?.state === 'warning' ? '应用告警' : '状态提示');
        const mustFixes = (rev && Array.isArray(rev.must_fix_summary)) ? rev.must_fix_summary.slice(0, 3) : [];
        const primaryReason = (rev && rev.reason) || (appSt && appSt.reason) || '';
        const secondaryReason = (rev && rev.reason && appSt && appSt.reason && appSt.reason !== rev.reason) ? appSt.reason : '';
        statusBanner = h('div', { class: 'wbq-rev-banner ' + cls },
          h('div', { class: 'wbq-rev-head' },
            h('span', { class: 'wbq-chip wbq-h4-' + (isPass ? 'ok' : isFail ? 'bad' : 'warn'), text: badgeText }),
            rev && rev.code ? h('span', { class: 'mono wbq-muted', text: rev.code }) : null,
            primaryReason ? h('span', { class: 'wbq-rev-reason' }, renderRefText(primaryReason)) : null),
          secondaryReason ? h('div', { class: 'wbq-muted wbq-rev-sub' }, renderRefText('应用状态：' + secondaryReason)) : null,
          mustFixes.length ? h('ul', { class: 'wbq-mustfix' }, mustFixes.map(m => h('li', null, renderRefText(m)))) : null,
          (q.origin && q.origin.failure_code && (!rev || rev.code !== q.origin.failure_code))
            ? h('div', { class: 'wbq-muted wbq-failcode mono', text: 'failure_code: ' + q.origin.failure_code }) : null);
      }
      const gitStatsEl = gsLines.length
        ? h('div', { class: 'wbq-gitstats' },
            h('span', { class: 'wbq-k', text: '变更统计' }),
            h('ul', { class: 'wbq-gitstats-list mono' }, gsLines.map(line => h('li', { text: line }))))
        : null;
      if (tri && (!q.managed || tri.sufficient)) {
        const fact = (k, v, c = '') => h('div', { class: 'wbq-fact ' + c }, h('span', { text: k }), h('div', null, renderRefText(v)));
        const b = h('div', { class: 'wbq-brief' });
        if (tri.sufficient) {
          if (tri.blocker) b.append(fact('当前进展', tri.blocker));
          if (tri.impact) b.append(fact('影响', tri.impact));
          if (tri.decision) b.append(fact('需要你决定', tri.decision, 'decide'));
          if (tri.advice) b.append(fact('建议', tri.advice));
        } else if (hasRichOutcome) {
          const decision = q.op.table === 'H4' ? '验收或退回这次交付' : q.op.table === 'work_item' ? '确定是否立项' :
            q.hard_gate ? '核实受限操作的必要性' : '核对原始问题';
          b.append(fact('需要你决定', decision, 'decide'));
        } else {
          const decision = q.op.table === 'H4' ? '验收或退回这次交付' : q.op.table === 'work_item' ? '确定是否立项' :
            q.hard_gate ? '核实受限操作的必要性' : '核对原始问题';
          b.append(fact('资料不足', '尚未核实任务背景或实际影响。已保留原问题，请先查看依据，暂不建议提交。', 'risk'),
            fact('待核实', decision));
        }
        if (tri.related?.length) b.append(fact('相关决定', tri.related.join(' · ')));
        card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, b);
      } else if (q.unpushed) {
        const wi = q.context.work_item || {};
        const p = q.parsed || {};
        const detail = h('div', { class: 'wbq-intake-detail' });
        if (wi.summary) detail.append(h('div', { class: 'wbq-intake-summary' }, renderRefText(wi.summary)));
        else detail.append(h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '待分拣' }), renderRefText(whyText(q))));
        if (p.summary || p.suggest) {
          detail.append(h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '预处理' }),
            renderRefText([p.suggest ? `建议「${p.suggest}${p.priority ? ' ' + p.priority : ''}」` : null, p.reason, p.summary].filter(Boolean).join(' · '))));
        }
        if (Array.isArray(p.asks) && p.asks.length) {
          detail.append(h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '待你回答' }), renderRefText(p.asks.join('；'))));
        }
        if ((wi.type || wi.kind) === 'bug') {
          if (wi.repro) {
            const evText = typeof wi.repro === 'string' ? wi.repro : (wi.repro.evidence || JSON.stringify(wi.repro));
            detail.append(h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '复现记录' }), clip(evText, 240)));
          } else {
            const rst = REPRO_RUN.get(q.id) || {};
            const activeRepro = ['running', 'queued', 'waiting'].flatMap(st => ((lastData?.loome?.runs || {})[st] || []))
              .find(r => r.work_item_ref === wi.id && r.task_type === 'repro');
            const rbar = h('div', { class: 'wbq-repro-bar' });
            if (wi.repro_attempt) {
              const ra = wi.repro_attempt;
              rbar.append(h('span', { class: 'wbq-muted', text: `自动复现结果：${ra.outcome || '未复现'}${ra.code ? ' (' + ra.code + ')' : ''}${ra.evidence ? ' · ' + clip(ra.evidence, 160) : ''}；可在下方「接受」里填写复现证据` }));
            } else if (activeRepro) {
              rbar.append(h('span', { class: 'wbq-chip run', text: `自动复现运行中 (${activeRepro.run_id})` }));
            } else {
              rbar.append(
                h('span', { class: 'wbq-muted', text: '尚未复现：可在下方「接受」里填写复现证据，或' }),
                h('button', {
                  type: 'button',
                  class: 'wbq-btn wbq-repro-btn',
                  disabled: !!rst.busy,
                  onclick: async ev => {
                    ev.stopPropagation();
                    REPRO_RUN.set(q.id, { busy: true, ok: null, msg: '' });
                    this.render();
                    const r = MOCK
                      ? { ok: true, message: '模拟：已触发自动复现' }
                      : await window.WBActions.post('work_item_repro_run', q.work_item_ref);
                    REPRO_RUN.set(q.id, { busy: false, ok: !!r.ok, msg: r.ok ? (r.message || '已触发自动复现') : ('触发失败：' + (r.message || r.status || '未知错误')) });
                    this.render();
                  },
                }, rst.busy ? '触发中…' : '触发自动复现')
              );
            }
            if (rst.msg) rbar.append(h('span', { class: 'wbq-res ' + (rst.ok ? 'ok' : 'bad'), text: rst.msg }));
            detail.append(rbar);
          }
        }
        card.append(crumb, top, meta, detail);
      } else if (baseKey(q.op.key) === 'telemetry_proposal') {
        card.classList.add('wbq-paused');
        card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, telemetryBrief(q));
      } else if (baseKey(q.op.key) === 'evolve_proposal') {
        card.classList.add('wbq-paused');
        card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, evolveBrief(q));
      } else if (baseKey(q.op.key) === 'failure_escalation') {
        card.classList.add('wbq-paused');
        card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, failureBrief(q));
      } else if (baseKey(q.op.key) === 'cleanup_plan') {
        card.classList.add('wbq-paused');
        card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, cleanupBrief(q));
      } else card.append(crumb, top, meta, statusBanner, missingBanner, gitStatsEl, gate ? gateBrief(q) : stopped ? runBrief(q) : h('div', { class: 'wbq-why' }, h('span', { class: 'wbq-k', text: '为什么问' }), renderRefText(whyText(q))));
      const report = this.report(q); if (report) card.append(report);
      if (q.answerable) {
        const st = chatState(q.id);
        const who = st.activeLabel || st.activePool;
        const btn = h('button', { type: 'button', class: 'wbq-askbtn' + (chatOpen.has(q.id) ? ' on' : ''), 'data-id': q.id, 'aria-expanded': chatOpen.has(q.id) ? 'true' : 'false',
          title: '和只读 ' + (who || 'agent') + ' 聊聊这个问题（它不会替你作答）', onclick: e => { e.stopPropagation(); toggleChat(q.id); } },
          '问 ' + (who || 'agent'), st.turns.length ? h('span', { class: 'wbq-muted', text: ' ' + Math.ceil(st.turns.length / 2) }) : null);
        card.append(h('div', { class: 'wbq-evrow' }, this.evidence(q), btn), h('div', { class: 'wbq-chatslot', 'data-id': q.id }, chatOpen.has(q.id) ? chatBox(q.id) : null));
        if (chatOpen.has(q.id) && !st.loaded && !st.loading) setTimeout(() => chatLoad(q.id), 0);
      } else card.append(this.evidence(q));
      if (!q.answerable) {
        card.append(h('div', { class: 'wbq-onlynote', text: '仅通知：没有表单。' + (q.origin.kind === 'notice' ? '这类条目目前不能用 hitl answer 关闭，需等新一期取代或 loome 增加关闭动作。' : '') }));
        return card;
      }
      const cs = choicesOf(q);
      const opts = h('div', { class: 'wbq-opts', role: 'radiogroup' });
      cs.forEach((c, i) => {
        const e = effectOf(q, c); const rv = REV[e.rev] || REV.safe; const on = !!(s && s.choice === c);
        const isRec = q.rec && q.rec.choice === c && c !== 'save and remove';
        const radio = h('input', { type: 'radio', name: 'wbq-' + q.id + '-' + this.o.mode, checked: on, tabindex: '-1' });
        const o = h('label', { class: 'wbq-opt' + (on ? ' on' : '') + (e.rev === 'irrev' ? ' irrev' : ''), onclick: ev => { ev.preventDefault(); ev.stopPropagation(); this.pickOpt(q, c, g); } },
          h('div', { class: 'wbq-oh' }, radio, h('span', { class: 'wbq-key', text: i < 4 ? String(i + 1) : '' }), h('b', { text: choiceLabel(c) }), c !== '*text' && C_LABEL[c] ? h('span', { class: 'mono wbq-raw', text: c }) : null,
            isRec ? h('span', { class: 'wbq-rec', title: q.rec.why || '', text: '推荐' }) : null, h('span', { class: 'wbq-sp' }), h('span', { class: 'wbq-rev ' + rv.c, title: rv.tip, text: rv.t })),
          isRec && q.rec.why ? h('div', { class: 'wbq-recwhy', text: '推荐理由：' + q.rec.why }) : null,
          h('div', { class: 'wbq-eff' }, h('span', { class: 'wbq-k', text: '选了会怎样' }), e.effect),
          h('div', { class: 'wbq-next' }, h('span', { class: 'wbq-k', text: '之后运行' }), e.next || '无'),
          (e.pros || e.cons) && this.o.mode !== 'panel-compact' ? h('div', { class: 'wbq-pc' }, (e.pros || []).map(p => h('span', { class: 'pro', text: '+ ' + p })), (e.cons || []).map(p => h('span', { class: 'con', text: '− ' + p }))) : null);
        const shortEffect = {H4: {accept:'记录认可，关闭提醒。不会合并或发布。',rework:'说明需要修改的内容，autopilot 将自动重建工作目录并继续返工。'},
          work_item:{accept:'选择优先级后排队，触发接受回调。',defer:'填写原因，保留以后再决定的机会。',decline:'填写原因后关闭，不能直接撤销。'}}[q.op.table]?.[c];
        if (tri && shortEffect) {
          o.querySelector('.wbq-raw')?.remove();
          o.replaceChildren(o.firstElementChild,h('div',{class:'wbq-eff',text:shortEffect}));
        } else if (gate && c === 'do not') {
          o.replaceChildren(h('div', { class: 'wbq-oh' }, radio, h('b', { text: '已知晓，保留现有限制' })));
        } else if (stopped) {
          const effects = { [CONT]: '下次调度在原目录继续，不授权合并或推送。', 'keep folder': '保留全部文件，关闭这条提醒。', 'keep waiting': '关闭提醒，保留文件，不自动重试。',
            'save and remove': '下次调度先在本机保存并核验，成功后删除目录。忽略文件不保存，详见证据。' };
          if (effects[c]) o.replaceChildren(o.firstElementChild, h('div', { class: 'wbq-eff', text: effects[c] }));
        }
        opts.append(o);
      });
      card.append(h('div', { class: 'wbq-k wbq-optk', text: stopped ? '处理方式' : '选项' }), opts);
      for (const [c, why] of Object.entries(q.blocked || {})) (tri ? card.querySelector('.wbq-ev') || card : card).append(h('div', { class: 'wbq-blocked', text: '「' + choiceLabel(c) + '」暂不可选：' + why }));
      if (s && s.choice) {
        const e = effectOf(q, s.choice);
        const names = (e.needs || []).concat(e.optional || []);
        if (names.length) card.append(this.fields(q, s, names, e.needs || []));
        if (e.rev === 'irrev') card.append(h('div', { class: 'wbq-irrnote', text: '⚠ 不可撤销：提交前会在复查里要求逐项勾选确认' + (s.src === 'group' ? '（批量选择不包含确认）' : '') }));
        // Submit just this card. A reversible, complete answer goes straight out; anything else opens the review for this one item.
        const direct = e.rev !== 'irrev';
        const miss = missing(q, s);
        const oneDisabled = (res && res.status === 'pending') || (q.unpushed && miss.length > 0);
        card.append(h('div', { class: 'wbq-one' }, h('span', { class: 'wbq-sp' }),
          h('button', { class: 'wbq-btn' + (direct ? ' one' : ' irrev'), disabled: oneDisabled,
            title: (q.unpushed && miss.length ? '请先填写：' + miss.map(n => FIELD[n]?.label || n).join('、') : (direct ? '提交这一项' : '复查并提交这一项（不可撤销，需要勾选确认）') + (q.unpushed ? '' : '；同类问题适用同样选择的，可撤销的会自动一起提交，其余列出来请你确认')),
            onclick: ev => { ev.stopPropagation(); this.openSheet([q.id]); } }, direct ? '提交' : '提交…')));
      }
      return card;
    }
    // Dedicated layout for H6 cards carrying structured outcome.needs: breadcrumb + context strip + always-expanded interactive Q&A + quick fill-rec + subordinate folder actions + single tech disclosure.
    renderNeedsCard(q, g, card, top, statusEl, meta, crumb) {
      const r = runOf(q) || {}, out = q.outcome || {}, needs = needsOf(q), res = results[q.id];
      const allChoices = choicesOf(q);
      const canCont = q.answerable && allChoices.includes(CONT);
      const recPairs = recommendedNeedsFor(q);
      const secondaryChoices = q.answerable ? allChoices.filter(c => c !== CONT) : [];
      const secEffects = {
        'save and remove': '先在本机保存并核验，成功后删除目录',
        'keep folder': '保留全部文件，关闭这条提醒',
        'keep waiting': '关闭提醒，保留文件，不自动重试',
      };
      const buildSecBtn = (c, on) => {
        const e = effectOf(q, c);
        const keyIdx = allChoices.indexOf(c);
        return h('button', {
          type: 'button',
          class: 'wbq-sec-btn' + (on ? ' on' : '') + (e.rev === 'irrev' ? ' irrev' : ''),
          'data-choice': c,
          'aria-pressed': String(!!on),
          onclick: ev => { ev.stopPropagation(); this.pickOpt(q, c, g); },
        },
        h('div', { class: 'wbq-sec-head' },
          keyIdx >= 0 && keyIdx < 4 ? h('span', { class: 'wbq-key', text: String(keyIdx + 1) }) : null,
          h('b', { text: choiceLabel(c) }),
          e.rev === 'irrev' ? h('span', { class: 'wbq-rev irrev', text: '不可撤销' }) : null),
        h('span', { class: 'wbq-sec-eff', text: secEffects[c] || e.effect }));
      };

      // 1. Concise context strip (never shows misleading triage "资料不足" boilerplate).
      const ctxStrip = h('div', { class: 'wbq-ctx' });
      if (r.status && !['manual', 'failed'].includes(r.status)) {
        ctxStrip.append(h('div', { class: 'wbq-ctx-warn', text: '任务状态已变为 ' + r.status + '，这条提醒可能来自先前中断，请先核对最新进度' }));
      }
      const summaryText = one(out.summary) || one(q.triage && q.triage.blocker) || stopReasonText(q);
      ctxStrip.append(h('div', { class: 'wbq-ctx-summary' },
        h('span', { class: 'wbq-ctx-label', text: '卡点背景' }),
        h('div', { class: 'wbq-ctx-text' }, renderRefText(summaryText))));
      const dirty = q.body.match(/(\d+) uncommitted or untracked file/);
      if (dirty && +dirty[1] > 0) {
        ctxStrip.append(h('div', { class: 'wbq-ctx-warn', text: '中断时有 ' + dirty[1] + ' 个未提交或未跟踪文件，移除目录前请核对。' }));
      }
      if (q.triage && Array.isArray(q.triage.related) && q.triage.related.length) {
        ctxStrip.append(h('div', { class: 'wbq-ctx-rel' },
          h('span', { class: 'wbq-ctx-label', text: '相关决定' }),
          h('div', { class: 'wbq-ctx-text' }, renderRefText(q.triage.related.join(' · ')))));
      }
      if (q.batch_eligible === false && q.batch_block_reason) {
        ctxStrip.append(h('div', { class: 'wbq-ctx-warn', text: '人工单审：' + q.batch_block_reason }));
      }
      card.append(crumb, top, meta, ctxStrip);

      // 2. Immediately visible, all-expanded interactive Q&A panel (the primary surface of the card).
      if (canCont) {
        const qaBox = h('div', { class: 'wbq-qa', onclick: e => e.stopPropagation() });
        const progressEl = h('span', { class: 'wbq-qa-prog', 'aria-live': 'polite' });
        const switchBanner = h('div', { class: 'wbq-qa-switch', hidden: true });
        const fillRecBtn = recPairs.length ? h('button', {
          type: 'button',
          class: 'wbq-btn wbq-fill-rec',
          title: q.batch_eligible === false ? '填入推荐值（含高风险/门禁项，提交前请逐项确认）' : '填入本卡片全部推荐选项',
          text: `填入推荐 (${recPairs.length})`,
          onclick: ev => {
            ev.stopPropagation();
            if (applyRecommendedDraft(q)) {
              this.render();
              for (const inst of instances) if (inst !== this) inst.render();
            }
          },
        }) : null;
        qaBox.append(
          h('div', { class: 'wbq-qa-head' }, h('b', { text: '需要回答的问题' }), h('span', { class: 'wbq-sp' }), fillRecBtn, progressEl),
          switchBanner);

        const curDraft = sel(q);
        const values = needs.map((n, i) => fieldVal(q, curDraft, 'need:' + needKey(n, i)));
        let noteVal = fieldVal(q, curDraft, 'text');
        const qaList = h('div', { class: 'wbq-qa-list' });
        const secBtns = [];
        let secSubmitWrap = null;

        const hintEl = h('span', { class: 'wbq-qa-hint' });
        const primaryBtn = h('button', {
          type: 'button',
          class: 'wbq-primary wbq-qa-go',
          text: '回答并继续',
          onclick: ev => {
            ev.stopPropagation();
            ensureCont();
            syncQaUi();
            this.openSheet([q.id]);
          },
        });

        const notifyPeers = () => { for (const inst of instances) if (inst !== this) inst.render(); };
        const ensureCont = () => {
          const cur = sel(q);
          if (!(cur && cur.choice === CONT)) {
            setSel(q, CONT, 'own');
            return true;
          }
          return false;
        };

        const syncQaUi = () => {
          const cur = sel(q);
          const answered = values.filter(one).length;
          const allAnswered = answered === needs.length;
          const hasNote = !!one(noteVal);
          const ready = allAnswered || hasNote;
          const isSec = !!(cur && cur.choice && cur.choice !== CONT);

          progressEl.textContent = '已答 ' + answered + ' / ' + needs.length;
          progressEl.classList.toggle('done', allAnswered);
          qaBox.classList.toggle('dim', isSec);
          switchBanner.hidden = !isSec;
          if (isSec) {
            switchBanner.textContent = '当前已选「' + choiceLabel(cur.choice) + '」，点击任意选项可切回「回答并继续」';
          }

          card.classList.toggle('picked', !!(cur && cur.choice));
          if (cur && cur.choice === CONT) {
            statusEl.className = 'wbq-st picked';
            statusEl.textContent = ready ? '已答完 · 未提交' : '已答 ' + answered + '/' + needs.length + ' · 未提交';
            statusEl.title = '已选好，还没提交；点击「回答并继续」或底部「提交」后才生效';
          } else if (cur && cur.choice) {
            statusEl.className = 'wbq-st picked';
            statusEl.textContent = '已选「' + choiceLabel(cur.choice) + '」· 未提交';
            statusEl.title = '已选好，还没提交';
          } else {
            statusEl.className = 'wbq-st open';
            statusEl.textContent = '待回答';
            statusEl.title = '还没选';
          }

          const pendingNow = !!(results[q.id] && results[q.id].status === 'pending');
          primaryBtn.disabled = pendingNow || !ready;
          if (isSec && ready) {
            hintEl.className = 'wbq-qa-hint';
            hintEl.textContent = '当前已选「' + choiceLabel(cur.choice) + '」，点此可改用「回答并继续」提交';
          } else if (ready) {
            hintEl.className = 'wbq-qa-hint ready';
            hintEl.textContent = allAnswered
              ? '已答完 ' + answered + '/' + needs.length + ' 题，提交后将在原目录继续执行'
              : '已填写补充说明，可直接继续执行';
          } else {
            hintEl.className = 'wbq-qa-hint';
            hintEl.textContent = '请先完成全部 ' + needs.length + ' 题（或填写补充说明）';
          }

          for (const { choice, btn } of secBtns) {
            const on = !!(cur && cur.choice === choice);
            btn.classList.toggle('on', on);
            btn.setAttribute('aria-pressed', String(on));
          }
          if (secSubmitWrap) {
            secSubmitWrap.hidden = !isSec;
            const sbtn = secSubmitWrap.querySelector('button.wbq-sec-go');
            if (sbtn && isSec) {
              const se = effectOf(q, cur.choice);
              sbtn.textContent = '提交「' + choiceLabel(cur.choice) + '」';
              sbtn.className = 'wbq-btn wbq-sec-go ' + (se.rev === 'irrev' ? 'irrev' : 'one');
              sbtn.disabled = pendingNow;
            }
          }
        };

        needs.forEach((n, i) => {
          const qk = needKey(n, i);
          const qText = n.question || n.prompt || '';
          const choices = Array.isArray(n.options) ? n.options : (Array.isArray(n.choices) ? n.choices : []);
          const stepEl = h('span', { class: 'wbq-step' });
          const itemEl = h('div', { class: 'wbq-qa-item', 'data-need-id': qk },
            h('div', { class: 'wbq-qa-q' }, stepEl, h('div', { class: 'wbq-prompt' }, renderRefText(qText))));
          const bodyEl = h('div', { class: 'wbq-qa-body' },
            n.why ? h('div', { class: 'wbq-rationale' }, renderRefText(n.why)) : null);

          const customInput = h('textarea', {
            class: 'wbq-qa-custom-in',
            rows: '2',
            'aria-label': qText || ('第 ' + (i + 1) + ' 题'),
            placeholder: '写下你的回答',
            oninput: () => {
              const v = customInput.value;
              const prevChoice = sel(q)?.choice || null;
              if (one(v)) ensureCont();
              values[i] = v;
              setField(q, 'need:' + qk, v);
              if (!one(v) && !values.some(one) && !one(noteVal) && sel(q)?.choice === CONT) setSel(q, null, 'own');
              const nextChoice = sel(q)?.choice || null;
              markItem();
              syncQaUi();
              this.renderFoot();
              this.renderOutline(this.qs());
              if (prevChoice !== nextChoice) notifyPeers();
            },
          });
          const customWrap = h('div', { class: 'wbq-qa-custom-wrap' }, customInput);
          const optBtns = choices.map(o => {
            const cleaned = cleanNeedOpt(o);
            const isRec = n.recommended === o || cleaned !== o;
            return h('button', {
              type: 'button',
              class: 'wbq-answer',
              'data-need-id': qk,
              'data-v': o,
              onclick: ev => {
                ev.stopPropagation();
                const cur = sel(q);
                if (values[i] === o && cur && cur.choice === CONT) {
                  // Clicking the active option again unselects it.
                  values[i] = '';
                  setField(q, 'need:' + qk, '');
                  if (!values.some(one) && !one(noteVal)) setSel(q, null, 'own');
                } else {
                  customWrap.hidden = true;
                  customInput.value = '';
                  ensureCont();
                  values[i] = o;
                  setField(q, 'need:' + qk, o);
                }
                markItem();
                syncQaUi();
                this.renderFoot();
                this.renderOutline(this.qs());
                notifyPeers();
              },
            }, h('span', { text: cleaned }), isRec ? h('span', { class: 'wbq-rec', text: '推荐' }) : null);
          });
          const customToggle = h('button', {
            type: 'button',
            class: 'wbq-custom',
            text: '自定义回答',
            onclick: ev => {
              ev.stopPropagation();
              customWrap.hidden = false;
              const prevChoice = sel(q)?.choice || null;
              if (one(customInput.value)) {
                ensureCont();
                values[i] = customInput.value;
                setField(q, 'need:' + qk, customInput.value);
              } else if (values[i] !== '') {
                values[i] = '';
                setField(q, 'need:' + qk, '');
                if (!values.some(one) && !one(noteVal) && sel(q)?.choice === CONT) setSel(q, null, 'own');
              }
              const nextChoice = sel(q)?.choice || null;
              markItem();
              syncQaUi();
              this.renderFoot();
              this.renderOutline(this.qs());
              if (prevChoice !== nextChoice) notifyPeers();
              customInput.focus();
            },
          });

          const markItem = () => {
            const v = values[i], filled = !!one(v);
            stepEl.textContent = filled ? '✓' : String(i + 1);
            stepEl.classList.toggle('answered', filled);
            stepEl.setAttribute('aria-label', '第 ' + (i + 1) + ' 题' + (filled ? '已答' : '未答'));
            optBtns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === v)));
            if (choices.length) customToggle.hidden = !customWrap.hidden;
          };

          customInput.value = choices.includes(values[i]) ? '' : values[i];
          customWrap.hidden = !!choices.length && !customInput.value;
          markItem();

          if (optBtns.length) bodyEl.append(h('div', { class: 'wbq-qa-opts' }, ...optBtns));
          bodyEl.append(customWrap);
          if (choices.length) bodyEl.append(h('div', { class: 'wbq-qa-custom-row' }, customToggle));
          itemEl.append(bodyEl);
          qaList.append(itemEl);
        });
        qaBox.append(qaList);

        // Optional note (--text)
        const noteInput = h('textarea', {
          class: 'wbq-qa-note-in',
          rows: '2',
          placeholder: '补充说明（可选，只填这里也可以直接继续）',
          oninput: () => {
            noteVal = noteInput.value;
            const prevChoice = sel(q)?.choice || null;
            if (one(noteVal)) ensureCont();
            setField(q, 'text', noteVal);
            if (!one(noteVal) && !values.some(one) && sel(q)?.choice === CONT) setSel(q, null, 'own');
            const nextChoice = sel(q)?.choice || null;
            syncQaUi();
            this.renderFoot();
            this.renderOutline(this.qs());
            if (prevChoice !== nextChoice) notifyPeers();
          },
        });
        noteInput.value = noteVal;
        qaBox.append(
          h('label', { class: 'wbq-qa-note' },
            h('span', { class: 'wbq-k', text: '补充说明（可选）' }),
            noteInput),
          h('div', { class: 'wbq-qa-submit' }, hintEl, primaryBtn));
        card.append(qaBox);

        // 3. Subordinate secondary folder actions (do not continue run).
        if (secondaryChoices.length) {
          const secList = h('div', { class: 'wbq-sec-list' });
          for (const c of secondaryChoices) {
            const btn = buildSecBtn(c, false);
            secBtns.push({ choice: c, btn });
            secList.append(btn);
          }
          secSubmitWrap = h('div', { class: 'wbq-sec-submit', hidden: true },
            h('button', {
              type: 'button',
              class: 'wbq-btn wbq-sec-go one',
              onclick: ev => { ev.stopPropagation(); this.openSheet([q.id]); },
            }, '提交'));
          card.append(h('div', { class: 'wbq-sec', onclick: e => e.stopPropagation() },
            h('div', { class: 'wbq-sec-label', text: '其他处理方式（不继续运行）' }),
            secList,
            secSubmitWrap));
        }

        syncQaUi();
      } else {
        // Rare edge case: structured needs exist, but CONT is not among available choices.
        card.append(h('div', { class: 'wbq-qa' },
          h('div', { class: 'wbq-qa-head' }, h('b', { text: '需要回答的问题' }), h('span', { class: 'wbq-qa-prog', text: needs.length + ' 题' })),
          h('div', { class: 'wbq-qa-list' }, needs.map((n, i) =>
            h('div', { class: 'wbq-qa-item' },
              h('div', { class: 'wbq-qa-q' }, h('span', { class: 'wbq-step', text: String(i + 1) }), h('div', { class: 'wbq-prompt', text: n.question || n.prompt || '' })),
              n.why ? h('div', { class: 'wbq-qa-body' }, h('div', { class: 'wbq-rationale', text: n.why })) : null)))));
        if (secondaryChoices.length) {
          const cur = sel(q);
          const secList = h('div', { class: 'wbq-sec-list' }, secondaryChoices.map(c => buildSecBtn(c, !!(cur && cur.choice === c))));
          const secWrap = h('div', { class: 'wbq-sec', onclick: e => e.stopPropagation() },
            h('div', { class: 'wbq-sec-label', text: '处理方式' }),
            secList);
          if (cur && cur.choice) {
            const se = effectOf(q, cur.choice);
            secWrap.append(h('div', { class: 'wbq-sec-submit' },
              h('button', {
                type: 'button',
                class: 'wbq-btn wbq-sec-go ' + (se.rev === 'irrev' ? 'irrev' : 'one'),
                disabled: !!(res && res.status === 'pending'),
                onclick: ev => { ev.stopPropagation(); this.openSheet([q.id]); },
              }, '提交「' + choiceLabel(cur.choice) + '」')));
          }
          card.append(secWrap);
        }
      }

      // 4. Single clean collapsible execution context + ask-agent button.
      const ctxDet = this.needsContextDetails(q);
      if (q.answerable) {
        const st = chatState(q.id);
        const who = st.activeLabel || st.activePool;
        const askBtn = h('button', { type: 'button', class: 'wbq-askbtn' + (chatOpen.has(q.id) ? ' on' : ''), 'data-id': q.id, 'aria-expanded': chatOpen.has(q.id) ? 'true' : 'false',
          title: '和只读 ' + (who || 'agent') + ' 聊聊这个问题（它不会替你作答）', onclick: e => { e.stopPropagation(); toggleChat(q.id); } },
          '问 ' + (who || 'agent'), st.turns.length ? h('span', { class: 'wbq-muted', text: ' ' + Math.ceil(st.turns.length / 2) }) : null);
        card.append(h('div', { class: 'wbq-evrow' }, ctxDet, askBtn), h('div', { class: 'wbq-chatslot', 'data-id': q.id }, chatOpen.has(q.id) ? chatBox(q.id) : null));
        if (chatOpen.has(q.id) && !st.loaded && !st.loading) setTimeout(() => chatLoad(q.id), 0);
      } else {
        card.append(ctxDet);
      }

      for (const [c, why] of Object.entries(q.blocked || {})) {
        card.append(h('div', { class: 'wbq-blocked', text: '「' + choiceLabel(c) + '」暂不可选：' + why }));
      }
      return card;
    }
    needsContextDetails(q) {
      const out = q.outcome || {};
      const rows = [];
      const addList = (label, xs) => {
        if (!Array.isArray(xs) || !xs.length) return;
        rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: label }), h('ul', { class: 'wbq-asks' }, xs.map(x => h('li', { text: str(x) })))));
      };
      addList('已做', out.done);
      addList('还没做', out.left);
      if (out.evidence) rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: '依据' }), h('span', { text: str(out.evidence) })));
      rows.push(...this.evidenceRows(q));
      const n = rows.length;
      const det = h('details', { class: 'wbq-ev wbq-ctx-det wbq-tech', open: this.openEv.has(q.id), ontoggle: () => { det.open ? this.openEv.add(q.id) : this.openEv.delete(q.id); } },
        h('summary', { onclick: e => e.stopPropagation() }, '技术标识与证据', h('span', { class: 'wbq-muted', text: n ? ` ${n} 项` : ' 无' })));
      if (n) det.append(h('div', { class: 'wbq-evb' }, rows));
      else det.append(h('div', { class: 'wbq-muted', text: '没有可显示的上下文。' }));
      return det;
    }
    groupHasSel(g, q) { return g.kind === 'type'; }
    fields(q, s, names, req) {
      const box = h('div', { class: 'wbq-fields', onclick: e => e.stopPropagation() });
      const needs = s.choice === CONT ? needsOf(q) : [];
      if (needs.length) {
        box.classList.add('wbq-guided');
        const progress = h('span', { 'aria-live': 'polite' });
        box.append(h('div', { class: 'wbq-progress' }, h('b', { text: '逐项回答' }), progress));
        const values = needs.map(n => fieldVal(q, s, 'need:' + n.id));
        const update = () => { progress.textContent = '已答 ' + values.filter(one).length + ' / ' + needs.length; };
        update();
        // Keep the current question across periodic view refreshes, independently per card.
        this.needSteps ||= new Map();
        const id = q.id + ':' + q.updated_at;
        const active = this.needSteps.get(id) ?? Math.max(0, values.findIndex(v => !one(v)));
        const sections = [];
        const show = index => {
          this.needSteps.set(id, index);
          sections.forEach((section, i) => { section.open = index === i; });
          if (index >= 0) sections[index].querySelector('summary').focus();
        };
        const clean = text => text.replace(/\s*[（(]推荐[）)]\s*$/, '');
        needs.forEach((n, i) => {
          const choices = n.options || [];
          const summary = h('span', { class: 'wbq-answer-summary' });
          const status = h('span', { class: 'wbq-step' });
          const section = h('details', { class: 'wbq-need', open: i === active },
            h('summary', { onclick: e => { e.preventDefault(); show(section.open ? -1 : i); } }, status,
              h('span', { class: 'wbq-prompt' }, n.question, summary)));
          sections.push(section);
          const body = h('div', { class: 'wbq-need-body' }, n.why ? h('div', { class: 'wbq-rationale', text: n.why }) : null);
          const input = h('textarea', { rows: '2', 'aria-label': n.question, placeholder: '写下你的回答',
            oninput: () => save(input.value) });
          const field = h('div', { class: 'wbq-field' }, input);
          const opts = choices.map(o => h('button', { type: 'button', class: 'wbq-answer', 'data-v': o,
            onclick: () => { field.hidden = true; save(o); } }, h('span', { text: clean(o) }),
            n.recommended === o || clean(o) !== o ? h('span', { class: 'wbq-rec', text: '推荐' }) : null));
          const custom = h('button', { type: 'button', class: 'wbq-custom', text: '自定义回答',
            onclick: () => { field.hidden = false; save(input.value); input.focus(); } });
          const mark = () => {
            const value = values[i], filled = !!one(value);
            status.textContent = filled ? '✓' : String(i + 1);
            status.setAttribute('aria-label', '第 ' + (i + 1) + ' 题' + (filled ? '已答' : '未答'));
            summary.textContent = filled ? clean(one(value)) : '';
            opts.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === value)));
            custom.hidden = !field.hidden;
            update();
          };
          const save = value => {
            values[i] = value;
            setField(q, 'need:' + n.id, value);
            mark(); this.renderFoot();
          };
          input.value = choices.includes(values[i]) ? '' : values[i];
          field.hidden = !!choices.length && !input.value;
          mark();
          body.append(...opts, field, h('div', { class: 'wbq-nav' },
            choices.length ? custom : null, h('span', { class: 'wbq-sp' }),
            i ? h('button', { type: 'button', onclick: () => show(i - 1), text: '上一题' }) : null,
            i + 1 < needs.length ? h('button', { type: 'button', class: 'wbq-next-need', onclick: () => show(i + 1), text: '下一题' }) : null));
          section.append(body);
          box.append(section);
        });
      }
      for (const n of names) {
        const F = FIELD[n]; const v = fieldVal(q, s, n); const need = req.includes(n);
        let input;
        const syncCardBtn = () => {
          if (!q.unpushed) return;
          const btn = box.closest('.wbq-card')?.querySelector('.wbq-one .wbq-btn');
          if (!btn) return;
          const miss = missing(q, sel(q));
          btn.disabled = (results[q.id]?.status === 'pending') || miss.length > 0;
        };
        const onv = e => {
          const val = F.kind === 'checkbox' ? !!e.target.checked : e.target.value;
          setField(q, n, val); this.renderFoot(); syncCardBtn();
          if (F.kind !== 'checkbox') input.classList.toggle('bad', need && !one(val));
        };
        if (F.kind === 'checkbox') {
          input = h('input', { type: 'checkbox', checked: !!v, onchange: onv });
          box.append(h('label', { class: 'wbq-field wbq-field-chk' },
            h('span', { class: 'wbq-k', text: F.label }),
            h('span', { class: 'wbq-chkwrap' }, input, h('span', { text: F.text || '' }))));
          continue;
        }
        if (F.kind === 'select') input = h('select', { onchange: onv }, h('option', { value: '', text: '选择…' }), F.options.map(o => h('option', { value: o, text: o })));
        else if (F.kind === 'text') input = h('textarea', { rows: '2', placeholder: s.choice === CONT ? '其他要告诉它的；只写这里也可以' : F.ph, oninput: onv });
        else if (F.kind === 'date') input = h('input', { type: 'date', placeholder: F.ph, oninput: onv, onchange: onv });
        else input = h('input', { type: 'text', placeholder: F.ph, oninput: onv });
        input.value = v; if (need && !one(v)) input.classList.add('bad');
        box.append(h('label', { class: 'wbq-field' }, h('span', { class: 'wbq-k', text: F.label + (need ? ' *' : '（可选）') }), input, F.note ? h('span', { class: 'wbq-muted wbq-fnote', text: F.note }) : null));
      }
      return box;
    }
    pickOpt(q, c, g) {
      const s = sel(q);
      if (s && s.choice === c && s.src !== 'default') setSel(q, null, 'own'); // click again to unselect
      else setSel(q, c, 'own');
      this.focusId = q.id; this.render();
      for (const i of instances) if (i !== this) i.render();
    }
    focus(id, scroll) {
      if (!id) return;
      this.focusId = id;
      for (const el of this.list.querySelectorAll('.wbq-card[data-id]')) el.classList.toggle('focus', el.dataset.id === id);
      const el = this.list.querySelector(`.wbq-card[data-id="${CSS.escape(id)}"]`);
      if (el) {
        const det = el.closest('details.wbq-h4-children');
        if (det && !det.open) {
          det.open = true;
          if (det.dataset.h4Group) this.h4GroupOpen.set(det.dataset.h4Group, true);
        }
        if (scroll) el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
    }
    report(q) { // what the stopped agent itself said: conclusion, gaps, questions (agent text: WBMd only, never HTML)
      const out = q.outcome;
      const hasContent = !!(out && out.structured && (one(out.summary) || (Array.isArray(out.done) && out.done.length) || (Array.isArray(out.left) && out.left.length)));
      if (hasContent && q.op.table !== 'H6') return this.outcomePanel(q, out);
      const rep = out && out.message ? { text: out.message } : baseKey(q.op.key) === 'H6' && q.context.run && q.context.run.report;
      if (!out?.structured && !rep?.text) return null;
      const body = out?.structured ? this.outcomePanel(q, out) : h('div', { class: 'wbq-tb wbq-md wbq-repb' }, window.WBMd ? window.WBMd.render(rep.text) : rep.text,
        rep.truncated ? h('p', { class: 'wbq-muted', text: '（报告过长，只显示前面部分）' }) : null);
      const defaultOpen = hasContent || q.op.table !== 'H6';
      const det = h('details', { class: 'wbq-rep', open: defaultOpen !== this.closedRep.has(q.id),
        ontoggle: () => { if (det.open === defaultOpen) this.closedRep.delete(q.id); else this.closedRep.add(q.id); } },
        h('summary', { onclick: e => e.stopPropagation() }, out?.structured ? '查看进度与依据' : '查看执行报告（原文）'), body);
      return det;
    }
    outcomePanel(q, out) { // loome's own record of what the run concluded (run text: shown as text only)
      const list = (t, xs) => xs && xs.length ? h('div', null, h('span', { class: 'wbq-k', text: t }), h('ul', null, xs.map(x => h('li', null, renderRefText(x))))) : null;
      const ns = needsOf(q);
      return h('div', { class: 'wbq-rep wbq-out' }, h('b', null, renderRefText(out.summary)),
        ns.length && !((sel(q) || {}).choice === CONT) ? h('div', null, h('span', { class: 'wbq-k', text: '要你回答' }), h('ol', null, ns.map(n => h('li', null, renderRefText(n.question))))) : null,
        list('还没做', out.left), list('已做', out.done),
        out.evidence ? h('div', null, h('span', { class: 'wbq-k', text: '依据' }), renderRefText(out.evidence)) : null);
    }
    evidenceRows(q) {
      const r = runOf(q), it = q.context.work_item, den = q.context.denials || [];
      const rows = [];
      const kv = (k, v, mono) => { if (v == null || v === '') return; rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: k }), h('span', { class: mono ? 'mono' : '', text: v }))); };
      kv('HITL ID', q.unpushed ? q.work_item_ref : q.id, true);
      if (q.origin && q.origin.failure_code) kv('failure_code', q.origin.failure_code, true);
      if (r) {
        kv('run', [r.run_id, r.status, r.host, r.pool].filter(Boolean).join(' · '), true);
        if (runLabel(r)) kv('需求', runLabel(r) + (runTitle(r) ? ' ' + runTitle(r) : ''));
        kv('分支', r.branch, true); kv('worktree', tilde(r.worktree), true);
        if (r.error_code) kv('错误', r.error_code + (r.error_detail && r.error_detail !== r.error_code ? ' · ' + r.error_detail : ''), true);
        const g = gitOf(r);
        if (g) {
          const n = aheadOf(g);
          kv('提交', [n != null ? n + ' 个领先 ' + (g.base_ref || '') : null, g.shortstat, g.last_commit_at ? '最近 ' + rel(ts(g.last_commit_at)) : null].filter(Boolean).join(' · '));
          if (Array.isArray(g.log) && g.log.length) rows.push(h('ul', { class: 'wbq-log mono' }, g.log.slice(0, 6).map(l => h('li', { text: clip(l, 140) }))));
        }
        const la = r.last_activity || r.activity || null;
        if (la) {
          const lt = pyObj(la.last_tool);
          if (lt) kv('最后工具', lt.name + (lt.target ? ' ' + clip(lt.target, 120) : ''), true);
          if (la.last_assistant_text) kv('最后说', clip(la.last_assistant_text, 280));
          if (la.last_event_at) kv('最后活动', rel(ts(la.last_event_at)));
          const todos = Array.isArray(la.todos) ? la.todos : [];
          if (todos.length) {
            const done = todos.filter(t => t.status === 'completed').length;
            rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: `计划 ${done}/${todos.length}` }),
              h('ul', { class: 'wbq-todos' }, todos.slice(0, 10).map(t => h('li', { class: t.status, text: (t.status === 'completed' ? '✓ ' : t.status === 'in_progress' ? '● ' : '○ ') + clip(t.content, 100) })))));
          }
        }
      } else if (q.run_id) kv('run', q.run_id + '（已不在 loome 状态里）', true);
      if (den.length) rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: `被拒 ${den.length}` }),
        h('ul', { class: 'wbq-den' }, den.map(d => h('li', null, h('b', { class: 'mono', text: d.tool }), ` ${d.class || ''} · 来源 ${d.source || '?'}`, d.detail || d.command_prefix || d.path_class || d.path ? h('span', { class: 'mono', text: ' · ' + (d.detail || [d.command_prefix && '命令前缀 ' + d.command_prefix, (d.path_class || d.path) && '路径 ' + (d.path_class || d.path)].filter(Boolean).join(' · ')) }) : null)))));
      if (it) {
        kv('条目', [it.number || it.alias, it.title].filter(Boolean).join(' '));
        kv('类型 / 优先级', [KIND_ZH[it.type || it.kind] || it.type || it.kind, it.priority, it.status].filter(Boolean).join(' · '));
        kv('提出人', it.requester); if (it.received_at) kv('收到', rel(ts(it.received_at)) + '（' + abs(ts(it.received_at)) + '）');
        kv('备注', clip(pick(it, 'notes', 'summary', 'source_summary'), 400));
        if (it.repos && it.repos.length) kv('仓库', it.repos.join(', '), true);
      }
      const p = q.parsed || {};
      if (p.summary) kv('预处理摘要', p.summary + (p.confidence ? '（置信度 ' + p.confidence + '）' : ''));
      if (p.path) kv('调研笔记', p.path, true);
      if (p.asks && p.asks.length) rows.push(h('div', { class: 'wbq-kv' }, h('span', { class: 'wbq-k', text: '待你回答' }), h('ol', { class: 'wbq-asks' }, p.asks.map(a => h('li', { text: a.replace(/^\d+[.、]\s*/, '') })))));
      if (q.body) rows.push(h('details', { class: 'wbq-raw-body' }, h('summary', { text: '原文' }), h('pre', { text: q.body })));
      return rows;
    }
    evidence(q) {
      const rows = this.evidenceRows(q);
      const n = rows.length;
      const det = h('details', { class: 'wbq-ev wbq-tech', open: this.openEv.has(q.id), ontoggle: () => { det.open ? this.openEv.add(q.id) : this.openEv.delete(q.id); } },
        h('summary', { onclick: e => e.stopPropagation() }, '技术标识与证据', h('span', { class: 'wbq-muted', text: n ? ` ${n} 项` : ' 无' })));
      if (n) det.append(h('div', { class: 'wbq-evb' }, rows)); else det.append(h('div', { class: 'wbq-muted', text: '没有可显示的上下文（feed 尚未提供 body/context）。' }));
      return det;
    }
    picked() { return this.qs().filter(q => q.answerable).map(q => [q, sel(q)]).filter(([, s]) => s && s.choice); }
    renderFoot() {
      const visible = this.qs();
      this.foot.hidden = !visible.length;
      if (this.foot.hidden) { this.foot.replaceChildren(); return; }
      const draftIds = visible.map(q=>q.id).filter(id=>drafts[id]);
      const pk = this.picked(); const n = pk.length;
      const nDef = pk.filter(([, s]) => s.src === 'default').length;
      const nIrr = pk.filter(([q, s]) => effectOf(q, s.choice).rev === 'irrev').length;
      const nMiss = pk.filter(([q, s]) => missing(q, s).length).length;
      this.foot.replaceChildren(...[
        h('span', { class: 'wbq-fsum' }, h('b', { text: '已选 ' + n + ' 项' }),
          nDef ? h('span', { class: 'wbq-muted', text: ` · ${nDef} 项为推荐预选` }) : null,
          nIrr ? h('span', { class: 'wbq-irrtxt', text: ` · ${nIrr} 项不可撤销` }) : null,
          nMiss ? h('span', { class: 'wbq-bad', text: ` · ${nMiss} 项缺字段` }) : null),
        h('span', { class: 'wbq-sp' }),
        this.o.keyboard ? h('span', { class: 'wbq-keys' }, h('kbd', { text: 'j' }), h('kbd', { text: 'k' }), ' 移动 ', h('kbd', { text: '1-4' }), ' 选 ', h('kbd', { text: 'Enter' }), ' 复查') : null,
        // In-page confirm: native confirm() is auto-cancelled by embedded browsers.
        ...(this.askDiscard ? [
          h('span', { class: 'wbq-dconfirm', text: `确定丢弃 ${draftIds.length} 条草稿？推荐预选会保留` }),
          h('button', { class: 'wbq-btn irrev', onclick: () => { this.askDiscard = false; clearTimeout(this.discardT); for (const id of draftIds) delete drafts[id]; saveDrafts(); for (const i of instances) i.render(); } }, '丢弃'),
          h('button', { class: 'wbq-link', onclick: () => { this.askDiscard = false; clearTimeout(this.discardT); this.renderFoot(); } }, '取消'),
        ] : [h('button', { class: 'wbq-link', disabled: !draftIds.length, onclick: () => {
          this.askDiscard = true; this.renderFoot();
          clearTimeout(this.discardT); this.discardT = setTimeout(() => { this.askDiscard = false; this.renderFoot(); }, 5000);
        } }, '丢弃草稿')]),
        h('button', { class: 'wbq-primary', disabled: !n, onclick: () => this.openSheet() }, `已选 ${n} 项 · 提交`)].filter(Boolean));
    }

    openBatchRecommendSheet(eligible, blocked) {
      if (this.sheet || !eligible.length) return;
      const pairs = [];
      const ticks = {};
      for (const q of eligible) {
        const draft = candidateRecDraft(q);
        if (!draft) continue;
        pairs.push([q, draft]);
        ticks[q.id] = true;
      }
      if (!pairs.length) return;
      this.sheet = {
        ticks,
        phase: 'review',
        ids: null,
        results: null,
        batchRec: { eligible: pairs, blocked: blocked || [] },
      };
      this.renderSheet();
    }
    /* ---- review sheet ---- */
    // `only`: limit the review to these question ids (single-card submit).
    openSheet(only) {
      if (this.sheet) return;
      const pk = this.picked().filter(([q]) => !only || only.includes(q.id));
      if (!pk.length) return;
      this.sheet = { ticks: {}, phase: 'review', ids: null, results: null, only: only || null };
      if (only && pk.length === 1 && !missing(...pk[0]).length && effectOf(pk[0][0], pk[0][1].choice).rev !== 'irrev') { this.submit(pk); return; }
      this.renderSheet();
    }
    closeSheet() { if (this.sheetEl) this.sheetEl.remove(); this.sheetEl = null; this.sheet = null; if (this.pending) this.render(); }
    renderSheet() {
      const S = this.sheet; if (!S) return;
      if (!this.sheetEl) { this.sheetEl = h('div', { class: 'wbq-back', onclick: e => { if (e.target === this.sheetEl && S.phase !== 'sending') this.closeSheet(); } }); document.body.append(this.sheetEl); }
      if (S.batchRec && S.phase === 'review') {
        const { eligible, blocked } = S.batchRec;
        const checkedPairs = eligible.filter(([q]) => S.ticks[q.id]);
        const body = h('div', { class: 'wbq-sheet wbq-batch-sheet', role: 'dialog', 'aria-label': '批量采纳推荐预览' },
          h('div', { class: 'wbq-shead' },
            h('b', { text: `批量采纳推荐预览（${checkedPairs.length} / ${eligible.length} 项）` }),
            MOCK ? h('span', { class: 'wbq-mock', text: 'MOCK：不会真的提交' }) : null,
            h('span', { class: 'wbq-sp' }),
            h('button', { class: 'wbq-link', onclick: () => this.closeSheet() }, '关闭')));
        const lists = h('div', { class: 'wbq-sbodywrap' });
        lists.append(h('div', { class: 'wbq-ssec' },
          h('div', { class: 'wbq-sst' },
            `分组 A：将按推荐提交（${eligible.length} 项，默认勾选可逐项取消）`,
            eligible.length > 1 ? h('button', { class: 'wbq-link', onclick: () => {
              const all = checkedPairs.length < eligible.length;
              for (const [q] of eligible) S.ticks[q.id] = all;
              this.renderSheet();
            } }, checkedPairs.length < eligible.length ? '全部勾选' : '全部取消') : null),
          h('ul', null, eligible.map(([q, s]) => {
            const e = effectOf(q, s.choice);
            const replies = s.choice === CONT ? needsOf(q).map((n, i) => [n, needKey(n, i)]).filter(([, k]) => one(fieldVal(q, s, 'need:' + k))) : [];
            return h('li', { class: 'wbq-srow ok wbq-batch-a' },
              h('input', { type: 'checkbox', checked: !!S.ticks[q.id], title: '取消勾选则本次不提交此项', onchange: ev => { S.ticks[q.id] = ev.target.checked; this.renderSheet(); } }),
              h('div', { class: 'wbq-sbody' },
                h('div', null, h('b', null, renderRefText(clip(whatTitle(q), 80)))),
                h('div', null, '→ ', h('b', { text: choiceLabel(s.choice) }), h('span', { class: 'wbq-chip', text: '推荐' })),
                replies.length ? h('details', null,
                  h('summary', { text: '查看 ' + replies.length + ' 项推荐回答' }),
                  h('ol', { class: 'wbq-brief-answers' }, replies.map(([n, k]) => h('li', null,
                    h('b', null, renderRefText(clip(n.question || n.prompt || k, 70))),
                    h('div', null, renderRefText(fieldVal(q, s, 'need:' + k))))))) : null,
                h('div', { class: 'wbq-muted', text: e.effect })));
          }))));
        if (blocked.length) {
          lists.append(h('div', { class: 'wbq-ssec irrev wbq-batch-b' },
            h('div', { class: 'wbq-sst', text: `分组 B：已自动跳过（${blocked.length} 项，绝不自动勾选）` }),
            h('ul', null, blocked.map(q => h('li', { class: 'wbq-srow irrev' },
              h('div', { class: 'wbq-sbody' },
                h('div', { class: 'wbq-srow-top' },
                  h('b', null, renderRefText(clip(whatTitle(q), 80))),
                  h('span', { class: 'wbq-sp' }),
                  h('button', { type: 'button', class: 'wbq-link', onclick: () => {
                    this.closeSheet();
                    this.focus(q.id, true);
                  } }, '去查看')),
                h('div', { class: 'wbq-bad', text: '跳过原因：' + batchBlockReason(q) })))))));
        }
        body.append(lists);
        body.append(h('div', { class: 'wbq-sfoot' },
          h('span', { class: 'wbq-muted', text: '逐项带 expect_updated_at 提交；一项失败不影响其他' }),
          h('span', { class: 'wbq-sp' }),
          h('button', { class: 'wbq-link', onclick: () => this.closeSheet() }, '取消'),
          h('button', { class: 'wbq-primary', disabled: !checkedPairs.length, onclick: () => {
            this.submit(checkedPairs);
          } }, `确认提交 ${checkedPairs.length} 项`)));
        this.sheetEl.replaceChildren(body);
        return;
      }
      const items = S.phase === 'review' ? S.archive || this.picked().filter(([q]) => !S.only || S.only.includes(q.id)) : S.ids.map(id => [QIDX.get(id) || S.snap[id].q, S.snap[id].s]);
      const irr = [], ok = [], bad = [];
      for (const [q, s] of items) { if (S.phase === 'review' && missing(q, s).length) bad.push([q, s]); else if (effectOf(q, s.choice).rev === 'irrev') irr.push([q, s]); else ok.push([q, s]); }
      const row = ([q, s], kind) => {
        const e = effectOf(q, s.choice); const res = S.results && S.results[q.id];
        const flds = Object.entries(Object.assign({}, ...(e.needs || []).concat(e.optional || []).map(n => ({ [n]: fieldVal(q, s, n) })))).filter(([, v]) => typeof v === 'boolean' ? v : one(v));
        const replies = s.choice === CONT ? needsOf(q).map((n, i) => [n, needKey(n, i)]).filter(([, k]) => one(fieldVal(q, s, 'need:' + k))) : [];
        return h('li', { class: 'wbq-srow ' + kind },
          kind === 'irrev' && S.phase === 'review' ? h('input', { type: 'checkbox', checked: !!S.ticks[q.id], title: '确认这一项不可撤销', onchange: ev => { S.ticks[q.id] = ev.target.checked; this.renderSheet(); } }) : null,
          h('div', { class: 'wbq-sbody' },
            h('div', null, h('span', { class: 'mono wbq-muted', text: (q.unpushed ? q.work_item_ref : q.id) + ' ' }), h('b', { text: clip(whatTitle(q), 80) })),
            h('div', null, '→ ', h('b', { text: choiceLabel(s.choice) }), C_LABEL[s.choice] ? h('span', { class: 'mono wbq-muted', text: ' ' + s.choice }) : null, s.src === 'default' ? h('span', { class: 'wbq-chip', text: '推荐预选' }) : s.src === 'group' ? h('span', { class: 'wbq-chip grp', text: '组选择' }) : null,
              flds.length ? h('span', { class: 'wbq-muted', text: ' · ' + flds.map(([k, v]) => FIELD[k].label + '：' + (typeof v === 'boolean' ? '是' : clip(v, 40))).join(' · ') }) : null),
            replies.length ? h('details', { open: items.length === 1 },
              h('summary', { text: '查看 ' + replies.length + ' 项回答' }),
              h('ol', { class: 'wbq-brief-answers' }, replies.map(([n, k]) => h('li', null,
                h('b', { text: clip(n.question || n.prompt || k, 70) }), h('div', { text: fieldVal(q, s, 'need:' + k) }))))) : null,
            h('div', { class: 'wbq-muted', text: e.effect }),
            kind === 'missing' ? h('div', { class: 'wbq-bad', text: '缺少：' + missing(q, s).map(n => n.startsWith('need:') ? '问题 ' + n.slice(5) + ' 的回答' : FIELD[n].label).join('、') + '，将跳过' }) : null,
            res ? h('div', { class: 'wbq-res ' + (RES_ZH[res.status] || RES_ZH.error)[1], text: (RES_ZH[res.status] || RES_ZH.error)[0] + (res.message ? '：' + res.message : '') + (res.applied ? ' · ' + clip(appliedText(res.applied), 120) : '') }) : null));
      };
      const ticked = irr.filter(([q]) => S.ticks[q.id]).length;
      const send = ok.length + ticked;
      const skip = bad.length + irr.length - ticked;
      const body = h('div', { class: 'wbq-sheet', role: 'dialog', 'aria-label': '复查提交' },
        h('div', { class: 'wbq-shead' }, h('b', { text: S.phase === 'review' ? `将对 ${items.length} 项做什么` : S.phase === 'sending' ? '提交中…' : '提交结果' }), MOCK ? h('span', { class: 'wbq-mock', text: 'MOCK：不会真的提交' }) : null, h('span', { class: 'wbq-sp' }),
          h('button', { class: 'wbq-link', disabled: S.phase === 'sending', onclick: () => this.closeSheet() }, '关闭')));
      const lists = h('div', { class: 'wbq-sbodywrap' });
      if (S.archive && S.phase === 'review') lists.append(h('p', { text: '仅关闭以下旧提醒，保留全部目录和文件。不重试任务，不提交其他卡片。' }));
      if (irr.length) lists.append(h('div', { class: 'wbq-ssec irrev' }, h('div', { class: 'wbq-sst' }, `不可撤销 ${irr.length} 项`, S.phase === 'review' ? h('span', { class: 'wbq-muted', text: ' —— 逐项勾选才会提交' }) : null,
        S.phase === 'review' && irr.length > 1 ? h('button', { class: 'wbq-link', onclick: () => { const all = ticked < irr.length; for (const [q] of irr) S.ticks[q.id] = all; this.renderSheet(); } }, ticked < irr.length ? '逐项看过了，全部勾选' : '全部取消') : null),
        h('ul', null, irr.map(x => row(x, 'irrev')))));
      if (ok.length) lists.append(h('div', { class: 'wbq-ssec' }, h('div', { class: 'wbq-sst', text: `处理方式与影响 · ${ok.length} 项` }), h('ul', null, ok.map(x => row(x, 'ok')))));
      if (bad.length) lists.append(h('div', { class: 'wbq-ssec missing' }, h('div', { class: 'wbq-sst', text: `缺字段 ${bad.length} 项` }), h('ul', null, bad.map(x => row(x, 'missing')))));
      body.append(lists);
      if (S.same && S.phase !== 'review') body.append(this.sameBox(S));
      const foot = h('div', { class: 'wbq-sfoot' });
      if (S.phase === 'review') {
        foot.append(h('span', { class: 'wbq-muted', text: skip ? `跳过 ${skip} 项（未勾选或缺字段）` : '每项单独提交，带 expect_updated_at；一项失败不影响其他' }), h('span', { class: 'wbq-sp' }),
          h('button', { class: 'wbq-link', onclick: () => this.closeSheet() }, '返回修改'),
          h('button', { class: 'wbq-primary', disabled: !send, onclick: () => this.submit(ok.concat(irr.filter(([q]) => S.ticks[q.id]))) }, `提交 ${send} 项`));
      } else if (S.phase === 'done') {
        const c = {}; for (const r of Object.values(S.results || {})) c[r.status] = (c[r.status] || 0) + 1;
        foot.append(h('span', null, Object.entries(c).map(([k, v]) => h('span', { class: 'wbq-res ' + (RES_ZH[k] || RES_ZH.error)[1], text: `${(RES_ZH[k] || RES_ZH.error)[0]} ${v}` }))), h('span', { class: 'wbq-sp' }),
          Object.keys(c).some(k => k !== 'answered') ? h('span', { class: 'wbq-muted', text: '失败的项保留选择，可修改后重试' }) : null, h('button', { class: 'wbq-primary', onclick: () => this.closeSheet() }, '完成'));
      }
      body.append(foot);
      this.sheetEl.replaceChildren(body);
    }
    sameBox(S) {
      const M = S.same; const n = M.auto.length;
      const box = h('div', { class: 'wbq-same' });
      box.append(h('div', { class: 'wbq-sst', text: n ? `同样适用，已一起提交 ${n} 项（结果见上）` : '没有可以自动一起提交的同类问题' }));
      if (!M.ask.length) return box;
      const tk = M.ask.filter(([x]) => M.ticks[x.id]);
      box.append(h('div', { class: 'wbq-sst', text: `同样的选择也适用于 ${M.ask.length} 项，但需要你确认` },
        h('span', { class: 'wbq-muted', text: ' —— 不可撤销的、或分拣这类要逐条判断的，不会自动提交' })),
        h('ul', null, M.ask.map(([x, s]) => h('li', { class: 'wbq-srow ' + (effectOf(x, s.choice).rev === 'irrev' ? 'irrev' : 'ok') },
          h('input', { type: 'checkbox', checked: !!M.ticks[x.id], onchange: ev => { M.ticks[x.id] = ev.target.checked; this.renderSheet(); } }),
          h('div', { class: 'wbq-sbody' }, h('div', null, h('span', { class: 'mono wbq-muted', text: x.id + ' ' }), h('b', { text: clip(whatTitle(x), 80) })),
            h('div', null, '→ ', h('b', { text: choiceLabel(s.choice) }), h('span', { class: 'wbq-muted', text: ' · ' + effectOf(x, s.choice).effect })))))),
        h('div', { class: 'wbq-sameact' },
          M.ask.length > 1 ? h('button', { class: 'wbq-link', onclick: () => { const all = tk.length < M.ask.length; for (const [x] of M.ask) M.ticks[x.id] = all; this.renderSheet(); } }, tk.length < M.ask.length ? '全部勾选' : '全部取消') : null,
          h('span', { class: 'wbq-sp' }),
          h('button', { class: 'wbq-primary', disabled: !tk.length || S.phase === 'sending', onclick: () => this.sendMore(tk) }, `一起提交 ${tk.length} 项`)));
      return box;
    }
    async submit(list) {
      if (staleQuestions) { this.closeSheet(); this.render(); return; }
      const S = this.sheet; if (!S || !list.length) return;
      const active = new Map(this.qs().map(q=>[q.id,q.updated_at]));
      if (list.some(([q])=>!active.has(q.id) || active.get(q.id)!==q.updated_at)) {
        this.closeSheet(); this.render(); return;
      }
      S.phase = 'sending'; S.ids = []; S.snap = {}; S.results = {};
      await this.send(list);
      // Single-card submit: carry the same answer to the questions it also applies to.
      if (S.only && list.length === 1 && S.results[list[0][0].id].status === 'answered') {
        const sims = similarTo(list[0][0], list[0][1]).filter(([x, s]) => !missing(x, s).length);
        const auto = sims.filter(([x, s]) => !PER_ITEM.has(baseKey(x.op.key)) && effectOf(x, s.choice).rev !== 'irrev');
        S.same = { from: list[0][0].id, auto: auto.map(([x]) => x.id), ask: sims.filter(p => !auto.includes(p)), ticks: {} };
        if (auto.length) { S.phase = 'sending'; await this.send(auto); }
      }
      S.phase = 'done';
      this.renderSheet();
      await this.refreshResult(S);
    }
    async refreshResult(S) {
      const fresh = await window.WBData.changed();
      if (this.sheet === S && !fresh) {
        this.sheetEl?.querySelector('.wbq-sfoot')?.prepend(h('span',{class:'wbq-muted',text:'状态未刷新，请点击顶部重试，无需重复提交。'}));
      }
      if (this.o.onAnswered) this.o.onAnswered(fresh, S.results);
    }
    async sendMore(list) {
      const S = this.sheet; if (!S || !list.length) return;
      S.same.ask = S.same.ask.filter(p => !list.includes(p)); S.same.auto = S.same.auto.concat(list.map(([x]) => x.id));
      S.phase = 'sending'; await this.send(list); S.phase = 'done'; this.renderSheet();
      await this.refreshResult(S);
    }
    // Post one batch; results go into the open sheet and the shared result map.
    async send(list) {
      const S = this.sheet;
      for (const [q, s] of list) { S.ids.push(q.id); S.snap[q.id] = { q, s }; S.results[q.id] = { status: 'pending' }; results[q.id] = { status: 'pending' }; }
      this.renderSheet();
      const hitlList = list.filter(([q]) => !q.unpushed);
      const workItemList = list.filter(([q]) => q.unpushed);
      const byId = new Map();
      if (hitlList.length) {
        const answers = hitlList.map(([q, s]) => {
          const e = effectOf(q, s.choice);
          const a = { id: q.id, choice: s.choice === '*text' ? one(fieldVal(q, s, 'text')) : s.choice, expect_updated_at: q.updated_at };
          for (const n of (e.needs || []).concat(e.optional || [])) { const v = one(fieldVal(q, s, n)); if (v && !(n === 'text' && s.choice === '*text')) a[n] = v; }
          if (s.choice === CONT) needsOf(q).forEach((n, i) => { const k = needKey(n, i); const v = one(fieldVal(q, s, 'need:' + k)); if (v) (a.answers = a.answers || {})[k] = v; });
          if (e.rev === 'irrev') a.confirm = true;
          return a;
        });
        let res;
        try { res = await postAnswers(answers); } catch (err) { res = answers.map(a => ({ id: a.id, ok: false, status: 'error', message: String(err.message || err) })); }
        res.forEach((r, i) => {
          const id = (r && r.id) || (answers[i] && answers[i].id);
          if (id) byId.set(id, r);
        });
      }
      for (const [q, s] of workItemList) {
        try {
          byId.set(q.id, await postWorkItemDecide(q, s));
        } catch (err) {
          byId.set(q.id, { id: q.id, ok: false, status: 'error', message: String(err.message || err) });
        }
      }
      for (const [q] of list) {
        const r = byId.get(q.id) || { id: q.id, ok: false, status: 'error', message: '服务器没有返回这一项' };
        const st = r.ok ? 'answered' : (RES_ZH[r.status] ? r.status : 'error');
        S.results[q.id] = { status: st, message: r.message || '', applied: r.applied || '' };
        results[q.id] = S.results[q.id];
        if (r.ok) delete drafts[q.id];
        else { const s = S.snap[q.id].s; if (s.src !== 'own') drafts[q.id] = { u: s.u, choice: s.choice, src: 'own', f: s.f || {} }; } // failed: keep selected for retry
      }
      saveDrafts();
    }

    /* ---- keyboard ---- */
    key(e) {
      if (this.sheet) { if (e.key === 'Escape' && this.sheet.phase !== 'sending') { this.closeSheet(); return true; } return false; }
      const cards = [...this.list.querySelectorAll('.wbq-card[data-id]')];
      if (!cards.length) return false;
      const idx = cards.findIndex(c => c.dataset.id === this.focusId);
      if (e.key === 'j' || e.key === 'k') {
        const n = e.key === 'j' ? Math.min(cards.length - 1, idx + 1) : Math.max(0, idx < 0 ? 0 : idx - 1);
        this.focus(cards[n].dataset.id, true); return true;
      }
      if (/^[1-4]$/.test(e.key) && idx >= 0) {
        const q = QIDX.get(this.focusId); if (!q || !q.answerable) return true;
        const c = choicesOf(q)[+e.key - 1]; if (c) { setSel(q, c, 'own'); this.render(); this.focus(q.id, false); }
        return true;
      }
      if (e.key === 'Enter') { this.openSheet(); return true; }
      return false;
    }
  }

  window.addEventListener('keydown', e => {
    if (e.metaKey || e.ctrlKey || e.altKey || (e.key === 'Enter' && e.target.closest?.('button, summary'))) return;
    const t = e.target; const tag = (t && t.tagName) || '';
    const editing = /^(INPUT|TEXTAREA|SELECT)$/.test(tag) || (t && t.isContentEditable);
    const list = [...instances].filter(i => i.o.keyboard && (i.sheet || i.visible()));
    const inst = list.find(i => i.sheet) || list[list.length - 1];
    if (!inst) return;
    if (editing && !(inst.sheet && e.key === 'Escape')) return;
    if (inst.key(e)) { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);

  /* ---------------- slide-over panel (for hosts without their own) ---------------- */
  let panelInst = null, panelEl = null;
  function panel(data, opts) {
    opts = opts || {};
    if (!panelEl) {
      panelEl = h('aside', { class: 'wbq-slide' });
      document.body.append(panelEl);
    }
    const title = h('b', { text: opts.title || '待决策' });
    const body = h('div', { class: 'wbq-slide-b' });
    panelEl.replaceChildren(h('div', { class: 'wbq-slide-h' }, title, h('span', { class: 'wbq-sp' }),
      opts.allLabel ? h('button', { class: 'wbq-link', onclick: () => panel(lastData, Object.assign({}, opts, { filter: null, title: '待决策 · 全部', allLabel: null })) }, opts.allLabel) : null,
      h('button', { class: 'wbq-link', title: 'Esc', onclick: closePanel }, '关闭')), body);
    if (panelInst) panelInst.destroy();
    panelInst = new Inst(body, data || lastData, { mode: 'panel', managedId: opts.managedId, filter: opts.filter || null, keyboard: opts.keyboard !== false, onAnswered: opts.onAnswered, groupBy: opts.groupBy });
    panelEl.classList.add('open');
    return panelInst;
  }
  function closePanel() { if (panelInst) panelInst.destroy(); panelInst = null; if (panelEl) panelEl.classList.remove('open'); }
  window.addEventListener('keydown', e => {
    if (e.key === 'Escape' && panelEl && panelEl.classList.contains('open') && !(panelInst && panelInst.sheet)) {
      const tag = (e.target && e.target.tagName) || ''; if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag)) return;
      closePanel(); e.preventDefault(); e.stopImmediatePropagation();
    }
  }, true);

  window.WBQuestions = {
    mount(container, data, opts) { return new Inst(container, data, opts); },
    update(data) { ingest(data); for (const i of instances) i.render(); },
    normalize, isAutoHandledWorkItem, panel, closePanel,
    groupH4(data) { return groupH4Questions(normalize(data)); },
    pending(data) {
      return normalize(data).filter(q => q.answerable && !q.managed && laneOf(q) === 'owner').map(q => ({
        ...q,
        title: hasStructuredNeeds(q)
          ? whatTitle(q) + ' · 待回答 ' + needsOf(q).length + ' 题'
          : (q.triage ? [q.triage.task, q.triage.decision || '背景待核实'].join(' · ') : q.title),
      }));
    },
    panelOpen() { return !!(panelEl && panelEl.classList.contains('open')); },
    count(data, filter) { if (data && data !== lastData) ingest(data); return ALL.filter(q => q.answerable && !q.managed && laneOf(q) === 'owner' && matches(filter, q)).length; },
    countAll(data, filter) { if (data && data !== lastData) ingest(data); return ALL.filter(q => matches(filter, q)).length; },
    mock: MOCK,
  };
})();
