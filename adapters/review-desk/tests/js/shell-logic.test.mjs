/**
 * Unit tests for the pure route/status logic in shell/shell.js (currentPage,
 * anchorStatus, esc). The shell is one IIFE bound to the DOM, so the helper
 * functions are sliced out of the source by marker and run in a vm sandbox with
 * a hand-made `state`. If the markers move, the tests fail loudly.
 *
 * Run: node --test tests/js/
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'shell', 'shell.js'), 'utf8');

function slice(from, to) {
  const a = SRC.indexOf(from);
  const b = SRC.indexOf(to, a);
  assert.ok(a >= 0 && b > a, `markers "${from}" .. "${to}" not found in shell.js; update tests/js/shell-logic.test.mjs`);
  return SRC.slice(a, b);
}

const CODE = slice('function esc(s)', 'function getJSON') + slice('function anchorList(sid)', 'function showNavHint');

function load(state) {
  const sandbox = { state };
  vm.runInNewContext(`${CODE}\nthis.api = { esc, currentPage, anchorStatus, isGlobalPid, specInvolves, specOnCurrentPage };`, sandbox);
  return sandbox.api;
}

const ROUTES = {
  'app-home': { match: '/rn/home_page', activePids: 'sz06.root,sz06.wb' },
  'app-classes': { match: '/rn/home_page', activePids: 'bj02.list' },
  'app-courses': { match: '/rn/course_courseplan' },
  'app-course-x': { match: '/rn/course_courseplan_management/extra' },
};

function mk({ url = '', status = null, ready = true, anchors = [], routes = ROUTES, globalPids = ['sz07.nav'] } = {}) {
  return load({
    anchors: { app: { routes, globalPids, pages: { 'app-home': 'H', 'app-classes': 'C', 'app-courses': 'K' }, anchors } },
    frames: { app: { ready, status, url } },
    surface: 'app',
  });
}

test('esc escapes HTML metacharacters and tolerates null', () => {
  const { esc } = mk();
  assert.equal(esc('<a href="x" title=\'y\'>&</a>'), '&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;');
  assert.equal(esc(null), '');
  assert.equal(esc(undefined), '');
  assert.equal(esc(0), '0');
});

test('currentPage: none without routes, frame or url; longest URL match wins', () => {
  assert.equal(mk({ url: '' }).currentPage('app'), null);
  assert.equal(mk({ url: 'http://x/rn/other' }).currentPage('app'), null);
  assert.equal(mk({ url: 'http://x/rn/course_courseplan_management/extra' }).currentPage('app'), 'app-course-x');
  assert.equal(mk({ url: 'http://x/rn/course_courseplan_management' }).currentPage('app'), 'app-courses');
  assert.equal(mk({ routes: null, url: 'http://x/rn/course_courseplan' }).currentPage('app'), null);
});

test('currentPage: tabs sharing one URL are told apart by visible activePids', () => {
  const url = 'http://x/rn/home_page';
  assert.equal(mk({ url, status: { 'bj02.list': { visible: true } } }).currentPage('app'), 'app-classes');
  assert.equal(mk({ url, status: { 'sz06.wb': { visible: true }, 'bj02.list': { visible: false } } }).currentPage('app'), 'app-home');
  assert.equal(mk({ url, status: {} }).currentPage('app'), 'app-home', 'no evidence: first candidate');
});

function status(anchors, shown, opts = {}) {
  const st = {};
  for (const [pid, v] of Object.entries(shown)) st[pid] = v;
  const api = mk({ anchors, status: st, url: 'http://x/rn/home_page', ...opts });
  return a => api.anchorStatus('app', a);
}

test('anchorStatus: waiting until the app handshake and first status', () => {
  const a = { id: 'x.a.b', page: 'app-home' };
  assert.equal(mk({ anchors: [a], ready: false }).anchorStatus('app', a), 'wait');
  assert.equal(mk({ anchors: [a], status: null }).anchorStatus('app', a), 'wait');
});

test('anchorStatus: shown, hidden, needs, cond, missing on the current page', () => {
  const on = { id: 'sz06.root', page: 'app-home' };
  const hidden = { id: 'x.hidden.btn', page: 'app-home' };
  const needs = { id: 'x.drawer.name', page: 'app-home', needs: 'open it' };
  const cond = { id: 'x.role.only', page: 'app-home', note: 'role' };
  const gone = { id: 'x.gone.btn', page: 'app-home' };
  const st = status([on, hidden, needs, cond, gone], {
    'sz06.root': { visible: true, present: true },
    'x.hidden.btn': { visible: false, present: true },
  });
  assert.equal(st(on), 'shown');
  assert.equal(st(hidden), 'hidden');
  assert.equal(st(needs), 'needs');
  assert.equal(st(cond), 'cond');
  assert.equal(st(gone), 'missing');
});

test('anchorStatus: needs beats hidden; other pages say so, except global pids', () => {
  const needsPresent = { id: 'x.a.b', page: 'app-home', needs: 'n' };
  const elsewhere = { id: 'x.c.d', page: 'app-courses' };
  const elsewhereNeeds = { id: 'x.e.f', page: 'app-courses', needs: 'n' };
  const global = { id: 'sz07.nav', page: 'app-courses' };
  const st = status([needsPresent, elsewhere, elsewhereNeeds, global], {
    'x.a.b': { visible: false, present: true },
    'sz07.nav': { visible: true, present: true },
  });
  assert.equal(st(needsPresent), 'needs');
  assert.equal(st(elsewhere), 'other');
  assert.equal(st(elsewhereNeeds), 'other', 'off-page wins over needs');
  assert.equal(st(global), 'shown');
});

test('anchorStatus without a known current page never says "other" and never says "cond"', () => {
  const a = { id: 'x.a.b', page: 'app-courses', note: 'role' };
  const api = mk({ anchors: [a], status: {}, url: 'http://x/unknown' });
  assert.equal(api.anchorStatus('app', a), 'missing');
});

test('specInvolves and specOnCurrentPage follow sections, anchors, pages and global pids', () => {
  const anchors = [
    { id: 'a.a.a', page: 'app-home', spec: 'KC-01' },
    { id: 'b.b.b', page: 'app-courses', spec: 'KC-02' },
    { id: 'sz07.nav', page: 'app-courses', spec: 'KC-03' },
  ];
  const api = mk({ anchors, status: {}, url: 'http://x/rn/home_page' });
  const spec = (id, keys = []) => ({ id, sections: keys.map(key => ({ key })) });
  assert.equal(api.specInvolves(spec('KC-01'), 'app'), true);
  assert.equal(api.specInvolves(spec('KC-09', ['app']), 'app'), true, 'a section for the surface counts');
  assert.equal(api.specInvolves(spec('KC-09', ['admin']), 'app'), false);
  assert.equal(api.specOnCurrentPage(spec('KC-01'), 'app'), true);
  assert.equal(api.specOnCurrentPage(spec('KC-02'), 'app'), false);
  assert.equal(api.specOnCurrentPage(spec('KC-03'), 'app'), true, 'global pid is on every page');
});

// ---------- auto-navigation focus (B1) and navigation queued during boot (B3) ----------

const NAV_CODE = slice('function firstVisible', 'function selectSpec') + slice('function send(sid', 'function renderHealth');
// tryPendingFocus sits between send() and onMessage(), inside the second slice.

function loadNav({ anchors, status = null, ready = true }) {
  const sent = [];
  const frame = { ready, status, url: 'http://x/rn/home_page', origin: 'http://x',
    iframe: { contentWindow: { postMessage: m => sent.push(JSON.parse(JSON.stringify(m))) } } };
  const state = {
    anchors: { app: { routes: ROUTES, globalPids: [], pages: {}, anchors } },
    frames: { app: frame }, surface: 'app', spec: null, pid: null, pendingFocus: null, badges: true,
  };
  const sandbox = { state, OUT: 'review-desk-shell', IN: 'review-desk-overlay', Date, setTimeout, clearTimeout,
    renderNote() {}, renderHealth() {}, renderRail() {}, renderAnchorStatus() {}, startWait() {}, selectSpec() {} };
  vm.runInNewContext(`${CODE}\n${NAV_CODE}\nthis.api = { firstVisible, preferredSpecAnchor, send, onMessage };`, sandbox);
  const msg = d => sandbox.api.onMessage({ source: frame.iframe.contentWindow, origin: 'http://x',
    data: { source: 'review-desk-overlay', ...d } });
  return { ...sandbox.api, state, frame, sent, msg };
}

const KC = [
  { id: 'kc01.list.role-only', spec: 'KC-01', page: 'app-courses', note: '教务角色可见' },
  { id: 'kc01.list.drawer', spec: 'KC-01', page: 'app-courses', state: 'drawer' },
  { id: 'kc01.list.table', spec: 'KC-01', page: 'app-courses' },
  { id: 'kc01.list.search', spec: 'KC-01', page: 'app-courses' },
];

test('preferredSpecAnchor: plain anchors before conditional ones, then drawers', () => {
  const nav = loadNav({ anchors: KC });
  assert.equal(nav.preferredSpecAnchor('app', 'KC-01').id, 'kc01.list.table');
  const condOnly = loadNav({ anchors: [KC[1], KC[0]] });
  assert.equal(condOnly.preferredSpecAnchor('app', 'KC-01').id, 'kc01.list.role-only');
  assert.equal(nav.preferredSpecAnchor('app', 'XX-01'), null);
});

test('B1: a loose pending focus frames the first visible anchor of the feature; a strict one waits for its anchor', async () => {
  const nav = loadNav({ anchors: KC });
  nav.state.spec = 'KC-01';
  nav.state.pendingFocus = { sid: 'app', pid: 'kc01.list.role-only', spec: 'KC-01', loose: true, until: Date.now() + 5000, navAt: Date.now() };
  nav.msg({ type: 'status', items: [{ pid: 'kc01.list.search', present: true, visible: true }] });
  assert.ok(nav.state.pendingFocus, 'a report right after the navigation may still be the old page');
  await new Promise(r => setTimeout(r, 1600));
  assert.equal(nav.state.pid, 'kc01.list.search', 'settled by the timer, without a new report');
  assert.equal(nav.state.pendingFocus, null);
  assert.deepEqual(nav.sent.at(-1), { type: 'focus', spec: 'KC-01', pid: 'kc01.list.search', scroll: true,
    source: 'review-desk-shell', v: 1 });

  const strict = loadNav({ anchors: KC });
  strict.state.spec = 'KC-01';
  strict.state.pendingFocus = { sid: 'app', pid: 'kc01.list.role-only', spec: 'KC-01', loose: false, until: Date.now() + 5000 };
  strict.msg({ type: 'status', items: [{ pid: 'kc01.list.search', present: true, visible: true }] });
  assert.ok(strict.state.pendingFocus, 'an anchor the reviewer picked is not swapped for another');
  strict.msg({ type: 'status', items: [{ pid: 'kc01.list.role-only', present: true, visible: true }] });
  assert.equal(strict.state.pid, 'kc01.list.role-only');
});

test('B3: a navigation asked for while the app loads is sent once its overlay is ready, and only the last one', () => {
  const nav = loadNav({ anchors: KC, ready: false });
  nav.state.pendingFocus = { sid: 'app', pid: 'kc01.list.table', spec: 'KC-01', loose: true, until: Date.now() - 1 };
  nav.send('app', { type: 'navigate', route: '#/a' });
  nav.send('app', { type: 'focus', pid: null });
  nav.send('app', { type: 'navigate', route: '#/b' });
  assert.equal(nav.sent.length, 0, 'nothing reaches a page that is not ready');
  nav.msg({ type: 'ready', url: 'http://x/rn/home_page' });
  assert.deepEqual(nav.sent.map(m => m.type), ['config', 'navigate']);
  assert.equal(nav.sent[1].route, '#/b');
  assert.ok(nav.state.pendingFocus.until > Date.now(), 'the wait for the target restarts at the real navigation');
  nav.msg({ type: 'ready', url: 'http://x/rn/home_page' });
  assert.deepEqual(nav.sent.map(m => m.type), ['config', 'navigate', 'config'], 'sent once');
});

test('B3: the queued navigation also goes out when the first sign of life is a status, and never for a feature left since', () => {
  const nav = loadNav({ anchors: KC, ready: false });
  nav.state.spec = 'KC-01';
  nav.send('app', { type: 'navigate', route: '#/a' });
  nav.msg({ type: 'status', items: [] });
  assert.deepEqual(nav.sent.map(m => m.type), ['navigate'], 'status-only handshake flushes the queue');
  nav.msg({ type: 'status', items: [] });
  assert.equal(nav.sent.length, 1, 'once');

  const stale = loadNav({ anchors: KC, ready: false });
  stale.state.spec = 'KC-01';
  stale.send('app', { type: 'navigate', route: '#/a' });
  stale.state.spec = 'BJ-01';
  stale.msg({ type: 'ready', url: 'http://x/rn/home_page' });
  assert.deepEqual(stale.sent.map(m => m.type), ['config'], 'navigation for a feature no longer selected is dropped');

  const away = loadNav({ anchors: KC, ready: false });
  away.state.spec = 'KC-01';
  away.send('app', { type: 'navigate', route: '#/a' });
  away.state.surface = 'admin';
  away.msg({ type: 'ready', url: 'http://x/rn/home_page' });
  assert.deepEqual(away.sent.map(m => m.type), ['config'], 'navigation for a surface no longer shown is dropped');
});

test('a pending focus of a hidden surface does not move the selection', () => {
  const nav = loadNav({ anchors: KC });
  nav.state.spec = 'KC-01';
  nav.state.pendingFocus = { sid: 'app', pid: null, spec: 'KC-01', loose: true, until: Date.now() + 5000 };
  nav.state.surface = 'admin';
  nav.msg({ type: 'status', items: [{ pid: 'kc01.list.search', present: true, visible: true }] });
  assert.equal(nav.state.pid, null);
});

// ---------- role presets from surfaces.json ----------

const PRESET_CODE = slice('function surfaceById(id)', '// ---------- anchors & route helpers ----------')
  + slice('function rolePresetsFor(sid)', '// ---------- top bar ----------');

function loadPresets({ surfaces, useStub = false }) {
  const sel = { hidden: false, innerHTML: '<option>stale</option>', value: 'old' };
  const state = { surfaces };
  const sandbox = {
    state,
    useStub,
    $: id => (id === 'role-preset' ? sel : null),
  };
  vm.runInNewContext(
    `${CODE}\n${PRESET_CODE}\nthis.api = { rolePresetsFor, renderRolePresets };`,
    sandbox,
  );
  return {
    rolePresetsFor: sid => JSON.parse(JSON.stringify(sandbox.api.rolePresetsFor(sid))),
    renderRolePresets: sid => sandbox.api.renderRolePresets(sid),
    sel,
  };
}

test('rolePresetsFor reads presets from surfaces.json and shell.js has no hardcoded presets', () => {
  assert.ok(!SRC.includes('ROLE_PRESETS'), 'ROLE_PRESETS should not be hardcoded in shell.js');
  assert.ok(!SRC.includes('company:1001') && !SRC.includes('company:1002'), 'company presets belong in surfaces.json');
  const surfaces = JSON.parse(fs.readFileSync(path.join(ROOT, 'data', 'surfaces.json'), 'utf8')).surfaces;
  const api = loadPresets({ surfaces });
  const admin = api.rolePresetsFor('admin');
  assert.equal(admin[0].value, '');
  assert.ok(admin.some(it => it.value === 'company:1001'));
  assert.ok(admin.some(it => it.value === 'company:1002'));
  assert.ok(api.rolePresetsFor('app').some(it => it.value === 'page:app-courses'));
  assert.ok(api.rolePresetsFor('mini').some(it => it.value === 'page:mini-shop'));
  assert.deepEqual(api.rolePresetsFor('unknown'), []);
});

test('rolePresetsFor handles missing, empty, malformed, and placeholder-less configs', () => {
  const api = loadPresets({
    surfaces: [
      { id: 'empty', rolePresets: [] },
      { id: 'missing' },
      { id: 'placeholder-only', rolePresets: [{ value: '', label: 'only' }] },
      {
        id: 'no-placeholder',
        rolePresets: [
          { value: '', label: '   ' },
          { value: 'company:999', label: 'School 999' },
          { value: 'company:888', label: '' },
          null,
          { value: 1, label: 'x' },
        ],
      },
    ],
  });
  assert.deepEqual(api.rolePresetsFor('empty'), []);
  assert.deepEqual(api.rolePresetsFor('missing'), []);
  assert.deepEqual(api.rolePresetsFor('placeholder-only'), []);
  const items = api.rolePresetsFor('no-placeholder');
  assert.equal(items.length, 2);
  assert.equal(items[0].value, '');
  assert.deepEqual(items[1], { value: 'company:999', label: 'School 999' });
});

test('renderRolePresets escapes options, resets value, and hides/clears on stub or empty', () => {
  const surfaces = [
    { id: 'admin', rolePresets: [{ value: '', label: 'Pick…' }, { value: 'company:1001', label: 'School <1001> & Co' }] },
    { id: 'empty' },
  ];
  const live = loadPresets({ surfaces, useStub: false });
  live.renderRolePresets('admin');
  assert.equal(live.sel.hidden, false);
  assert.equal(live.sel.value, '');
  assert.ok(live.sel.innerHTML.includes('<option value="company:1001">School &lt;1001&gt; &amp; Co</option>'));

  live.renderRolePresets('empty');
  assert.equal(live.sel.hidden, true);
  assert.equal(live.sel.innerHTML, '');

  const stub = loadPresets({ surfaces, useStub: true });
  stub.renderRolePresets('admin');
  assert.equal(stub.sel.hidden, true);
  assert.equal(stub.sel.innerHTML, '');
});
