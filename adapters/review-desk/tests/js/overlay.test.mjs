/**
 * Unit tests for overlay/overlay.js: runs the real script in a vm sandbox with a
 * minimal fake DOM, drives it with shell messages and inspects what it posts
 * back and what it draws. No browser and no dependencies.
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
const SOURCE = fs.readFileSync(path.join(ROOT, 'overlay', 'overlay.js'), 'utf8');
const SHELL = 'http://127.0.0.1:4310';

function fakeEl(attrs, rect = { left: 10, top: 20, width: 100, height: 30 }, opts = {}) {
  const el = {
    nodeType: 1,
    parentElement: opts.parent || null,
    id: attrs.id || '',
    clicks: 0,
    scrolled: 0,
    hidden: !!opts.hidden,
    getAttribute: n => (n in attrs ? attrs[n] : null),
    getBoundingClientRect: () => ({
      left: rect.left, top: rect.top, width: rect.width, height: rect.height,
      right: rect.left + rect.width, bottom: rect.top + rect.height,
    }),
    contains: o => o === el,
    click() { el.clicks++; },
    scrollIntoView() { el.scrolled++; },
  };
  return el;
}

/** Boot overlay.js against a fake page; returns handles to drive and inspect it. */
function boot({ els = [], scriptSrc = `${SHELL}/overlay/overlay.js`, dataShellOrigin = null,
  embedded = true, href = 'http://localhost:5174/#/main/overview', hostname = 'localhost' } = {}) {
  const posted = [];
  const listeners = {};
  const docListeners = {};
  const frames = [];
  const fetched = [];
  const assigned = [];
  const layerHandlers = {};
  const styles = [];
  const layer = { innerHTML: '', addEventListener: (t, fn) => { layerHandlers[t] = fn; } };
  const root = { innerHTML: '', querySelector: () => layer };
  const host = { style: {}, isConnected: false, attachShadow: () => root, contains: () => false };
  const parent = { postMessage: (msg, origin) => posted.push({ msg, origin }) };
  const url = new URL(href);
  const loc = {
    href, origin: url.origin, hostname, hash: url.hash,
    assign: h => assigned.push(h),
  };
  const document = {
    currentScript: { getAttribute: n => (n === 'data-shell-origin' ? dataShellOrigin : null), src: scriptSrc },
    documentElement: { appendChild: h => { h.isConnected = true; } },
    head: { appendChild: el => { styles.push(el); el.isConnected = true; } },
    createElement: tag => {
      if (tag !== 'style') return host;
      const el = { tag, id: '', textContent: '', isConnected: false };
      el.remove = () => { const i = styles.indexOf(el); if (i >= 0) styles.splice(i, 1); el.isConnected = false; };
      return el;
    },
    querySelectorAll: sel => {
      if (sel === '[data-pid]') return els.filter(e => e.getAttribute('data-pid'));
      const m = /^\[data-pid="(.*)"\], \[data-pid\^="(.*)\."\]$/.exec(sel);
      if (!m) return [];
      return els.filter(e => {
        const p = e.getAttribute('data-pid');
        return p && (p === m[1] || p.startsWith(m[2] + '.'));
      });
    },
    getElementById: id => els.find(e => e.id === id) || styles.find(e => e.id === id) || null,
    elementFromPoint: () => null,
    addEventListener: (t, fn) => { docListeners[t] = fn; },
  };
  const sandbox = {
    document, location: loc, URL, URLSearchParams, JSON, Object, Array, String, Math, Date,
    CSS: { escape: s => String(s) },
    innerWidth: 1000, innerHeight: 800,
    getComputedStyle: el => ({ visibility: el.hidden ? 'hidden' : 'visible', display: 'block' }),
    requestAnimationFrame: fn => frames.push(fn),
    setInterval: () => 0,
    MutationObserver: class { observe() {} },
    fetch: u => { fetched.push(u); return Promise.resolve({ ok: false }); },
    addEventListener: (t, fn) => { listeners[t] = fn; },
  };
  sandbox.__hash = () => listeners.hashchange();
  sandbox.window = sandbox;
  sandbox.parent = embedded ? parent : sandbox;
  vm.runInNewContext(SOURCE, sandbox);

  const api = {
    posted, assigned, fetched, styles, layer, layerHandlers, docListeners, parent, els, sandbox,
    flush() { while (frames.length) frames.shift()(); },
    send(data, { origin = 'http://localhost:4310', source = parent } = {}) {
      listeners.message({ source, origin, data: { source: 'review-desk-shell', v: 1, ...data } });
      api.flush();
    },
    raw(ev) { listeners.message(ev); api.flush(); },
    of(type) { return posted.filter(p => p.msg.type === type); },
    lastStatus() { const s = api.of('status'); return s[s.length - 1] && s[s.length - 1].msg; },
    pagehide() { listeners.pagehide(); },
  };
  return api;
}

const A = (pid, n, spec = 'KC-01') => ({ pid, n, spec, title: pid });

test('announces itself to the declared shell origin and stays silent outside an iframe', () => {
  const o = boot();
  assert.equal(o.posted.length, 1);
  assert.equal(o.posted[0].msg.type, 'ready');
  assert.equal(o.posted[0].origin, SHELL);
  assert.equal(o.posted[0].msg.source, 'review-desk-overlay');
  const top = boot({ embedded: false });
  assert.equal(top.posted.length, 0, 'no parent frame: nothing is posted');
  assert.equal(top.layer.innerHTML, '');
});

test('data-shell-origin overrides the script URL; no origin at all disables the overlay', () => {
  const o = boot({ dataShellOrigin: 'http://localhost:9999', scriptSrc: `${SHELL}/overlay/overlay.js` });
  assert.equal(o.posted[0].origin, 'http://localhost:9999');
  const none = boot({ scriptSrc: '' });
  assert.equal(none.posted.length, 0);
});

test('only the declared shell (or its loopback alias) is believed', () => {
  const o = boot({ els: [fakeEl({ 'data-pid': 'kc01.a.b' })] });
  const cfg = { type: 'config', anchors: [A('kc01.a.b', 1)] };
  o.send(cfg, { origin: 'http://evil.example' });
  assert.equal(o.of('status').length, 0, 'foreign origin ignored');
  o.send(cfg, { source: { postMessage() {} } });
  assert.equal(o.of('status').length, 0, 'message from a non-parent window ignored');
  o.raw({ source: o.parent, origin: 'http://localhost:4310', data: { source: 'other', type: 'config', anchors: [A('kc01.a.b', 1)] } });
  assert.equal(o.of('status').length, 0, 'wrong envelope ignored');
  o.send(cfg, { origin: 'http://localhost:4310' }); // alias of 127.0.0.1
  assert.equal(o.of('status').length, 1);
  assert.equal(o.posted[o.posted.length - 1].origin, 'http://localhost:4310', 'replies to the origin the shell uses');
});

test('status report: found, hidden and missing anchors, row-keyed ids, pid- ids and unknown ids', () => {
  const shown = fakeEl({ 'data-pid': 'kc01.course.new' });
  const hidden = fakeEl({ 'data-pid': 'kc01.course.search' }, { left: 0, top: 0, width: 50, height: 20 }, { hidden: true });
  const rowKeyed = fakeEl({ 'data-pid': 'kc04.course.toggle.999' });
  const taro = fakeEl({ id: 'pid-sc01-shop-buy' });
  const stray = fakeEl({ 'data-pid': 'zz99.not.registered' });
  const o = boot({ els: [shown, hidden, rowKeyed, taro, stray] });
  o.send({
    type: 'config',
    anchors: [A('kc01.course.new', 1), A('kc01.course.search', 2), A('kc04.course.toggle', 3, 'KC-04'),
      A('sc01.shop.buy', 4, 'SC-01'), A('kc01.course.gone', 5)],
  });
  const st = o.lastStatus();
  const by = Object.fromEntries(st.items.map(i => [i.pid, i]));
  assert.deepEqual([by['kc01.course.new'].present, by['kc01.course.new'].visible], [true, true]);
  assert.deepEqual([by['kc01.course.search'].present, by['kc01.course.search'].visible], [true, false], 'hidden is present but not visible');
  assert.deepEqual([by['kc04.course.toggle'].present, by['kc04.course.toggle'].count], [true, 1], 'row-keyed suffix resolves');
  assert.equal(by['sc01.shop.buy'].visible, true, 'id="pid-..." form resolves');
  assert.deepEqual([by['kc01.course.gone'].present, by['kc01.course.gone'].visible], [false, false]);
  assert.deepEqual(Array.from(st.unknown), ['zz99.not.registered']); // from another vm realm
});

test('status is only re-posted when it changes', () => {
  const el = fakeEl({ 'data-pid': 'kc01.a.b' });
  const o = boot({ els: [el] });
  o.send({ type: 'config', anchors: [A('kc01.a.b', 1)] });
  const n = o.of('status').length;
  o.flush();
  o.sandbox.requestAnimationFrame(() => {});
  assert.equal(o.of('status').length, n);
});

test('badges carry the feature id (as in the demo); show=false clears them; offscreen elements get none', () => {
  const a = fakeEl({ 'data-pid': 'kc01.a.b' }, { left: 30, top: 40, width: 80, height: 20 });
  const b = fakeEl({ 'data-pid': 'kc02.a.b' }, { left: 30, top: 5000, width: 80, height: 20 });
  const o = boot({ els: [a, b] });
  o.send({ type: 'config', anchors: [A('kc01.a.b', 7), A('kc02.a.b', 8, 'KC-02')] });
  assert.match(o.layer.innerHTML, /data-for="kc01.a.b"[^>]*>KC-01</);
  assert.match(o.layer.innerHTML, /style="left:86px;top:32px"/, 'pin on the top-right corner');
  assert.doesNotMatch(o.layer.innerHTML, /kc02.a.b/, 'scrolled out of view: status only, no badge');
  assert.equal(o.lastStatus().items[1].visible, true);
  o.send({ type: 'show', show: false });
  assert.equal(o.layer.innerHTML, '');
  o.send({ type: 'show', show: true });
  assert.match(o.layer.innerHTML, />KC-01</);
});

test('focus: badges of the selected feature are active, key features are red, the frame hugs the element', () => {
  const a = fakeEl({ 'data-pid': 'kc01.a.b' }, { left: 30, top: 40, width: 80, height: 20 });
  const b = fakeEl({ 'data-pid': 'kc02.a.b' }, { left: 30, top: 100, width: 80, height: 20 });
  const o = boot({ els: [a, b] });
  o.send({ type: 'config', anchors: [A('kc01.a.b', 1), { ...A('kc02.a.b', 2, 'KC-02'), key: true }] });
  o.send({ type: 'focus', spec: 'KC-01', pid: 'kc01.a.b' });
  const html = o.layer.innerHTML;
  assert.match(html, /class="b on f" data-for="kc01.a.b"/);
  assert.match(html, /class="b key" data-for="kc02.a.b"/);
  assert.match(html, /class="ring" style="left:26px;top:36px;width:88px;height:28px"/, 'frame hugs the element');
  assert.equal(a.scrolled, 1);
  o.send({ type: 'focus', spec: 'KC-01', pid: 'kc01.a.b', scroll: false });
  assert.equal(a.scrolled, 1, 'scroll:false keeps the page still');
  o.send({ type: 'focus', spec: null, pid: null });
  assert.doesNotMatch(o.layer.innerHTML, /ring| on/);
});

test('frame: without a showing focused anchor it goes to the smallest showing element of the feature', () => {
  const big = fakeEl({ 'data-pid': 'kc01.a.big' }, { left: 10, top: 10, width: 300, height: 200 });
  const small = fakeEl({ 'data-pid': 'kc01.a.small' }, { left: 30, top: 40, width: 50, height: 20 });
  const o = boot({ els: [big, small] });
  o.send({ type: 'config', anchors: [A('kc01.a.big', 1), A('kc01.a.small', 2)] });
  o.send({ type: 'focus', spec: 'KC-01', pid: 'kc01.a.gone', scroll: false });
  assert.match(o.layer.innerHTML, /class="ring" style="left:26px;top:36px;width:58px;height:28px"/);
  o.send({ type: 'focus', spec: 'KC-01', pid: 'kc01.a.big', scroll: false });
  assert.match(o.layer.innerHTML, /class="ring" style="left:6px;top:6px;width:308px;height:208px"/, 'focused anchor wins');
});

test('a badge covered by another element is not drawn', () => {
  const a = fakeEl({ 'data-pid': 'kc01.a.b' });
  const cover = fakeEl({});
  const o = boot({ els: [a] });
  o.sandbox.document.elementFromPoint = () => cover;
  o.send({ type: 'config', anchors: [A('kc01.a.b', 1)] });
  assert.equal(o.layer.innerHTML, '');
  assert.equal(o.lastStatus().items[0].visible, true, 'still reported as shown');
});

test('badge click posts select; interacting with the page posts a passive select once per feature', () => {
  const parentEl = fakeEl({ 'data-pid': 'kc01.card.root' });
  const child = fakeEl({}, undefined, { parent: parentEl });
  const o = boot({ els: [parentEl, child] });
  o.send({ type: 'config', anchors: [A('kc01.card.root', 1)] });
  let prevented = 0;
  o.layerHandlers.click({ target: { getAttribute: () => 'kc01.card.root' }, preventDefault() { prevented++; }, stopPropagation() {} });
  assert.equal(prevented, 1);
  const sel = o.of('select');
  assert.equal(sel[0].msg.pid, 'kc01.card.root');
  assert.ok(!sel[0].msg.passive);
  o.docListeners.click({ target: child });
  o.docListeners.click({ target: child });
  const passive = o.of('select').filter(s => s.msg.passive);
  assert.equal(passive.length, 1, 'same element twice: one message');
  assert.equal(passive[0].msg.pid, 'kc01.card.root', 'closest registered ancestor');
  const noAnchors = boot({ els: [parentEl] });
  noAnchors.docListeners.click({ target: parentEl });
  assert.equal(noAnchors.of('select').length, 0, 'nothing selectable before config');
});

test('navigate: hash and same-origin path routes work, everything else is refused', () => {
  const o = boot();
  o.send({ type: 'config', anchors: [] });
  o.send({ type: 'navigate', route: '#/main/education/class' });
  assert.equal(o.sandbox.location.hash, '#/main/education/class');
  o.send({ type: 'navigate', route: '/web/app/rn/student_management' });
  assert.deepEqual(Array.from(o.assigned), ['http://localhost:5174/web/app/rn/student_management']);
  for (const bad of ['//evil.example/x', '/\\evil.example', 'http://evil.example/', 'javascript:alert(1)', '', 5, null]) {
    o.send({ type: 'navigate', route: bad });
  }
  assert.equal(o.assigned.length, 1, 'unsafe routes never navigate');
});

test('navigate clickPid and click_pid only click registered, visible elements', () => {
  const tab = fakeEl({ 'data-pid': 'sz07.nav.classes' });
  const hiddenBtn = fakeEl({ 'data-pid': 'sz07.nav.hidden' }, undefined, { hidden: true });
  const unregistered = fakeEl({ 'data-pid': 'zz99.some.thing' });
  const o = boot({ els: [tab, hiddenBtn, unregistered] });
  o.send({ type: 'config', anchors: [A('sz07.nav.classes', 1), A('sz07.nav.hidden', 2)] });
  o.send({ type: 'navigate', clickPid: 'sz07.nav.classes', route: '/web/other' });
  assert.equal(tab.clicks, 1);
  assert.deepEqual(Array.from(o.assigned), [], 'a successful click replaces the route jump');
  o.send({ type: 'click_pid', pid: 'sz07.nav.classes' });
  assert.equal(tab.clicks, 2);
  o.send({ type: 'click_pid', pid: 'zz99.some.thing' });
  assert.equal(unregistered.clicks, 0, 'unregistered pid');
  o.send({ type: 'click_pid', pid: 'sz07.nav.hidden' });
  assert.equal(hiddenBtn.clicks, 0, 'invisible element');
});

test('switch_company only fires on a local host and a numeric company id', () => {
  const local = boot();
  local.send({ type: 'switch_company', companyId: '1001' });
  assert.deepEqual(local.fetched, ['/ajax/local-dev/company-login?companyId=1001']);
  for (const bad of ['12a', '', '1 2', '../1', undefined]) local.send({ type: 'switch_company', companyId: bad });
  assert.equal(local.fetched.length, 1);
  const remote = boot({ hostname: 'app.example.com', href: 'https://app.example.com/' , scriptSrc: `${SHELL}/overlay/overlay.js`});
  remote.send({ type: 'switch_company', companyId: '1001' });
  assert.equal(remote.fetched.length, 0, 'never on a non-local host');
});

test('pagehide tells the shell the page is gone', () => {
  const o = boot();
  o.pagehide();
  assert.equal(o.of('bye').length, 1);
});

test('device hideScrollbars adds one scrollbar style, no duplicate, and false removes it', () => {
  const o = boot();
  o.send({ type: 'device', hideScrollbars: true });
  assert.equal(o.styles.length, 1);
  assert.equal(o.styles[0].id, 'review-desk-no-scrollbars');
  o.send({ type: 'device', hideScrollbars: true });
  assert.equal(o.styles.length, 1, 'repeat does not duplicate');
  o.send({ type: 'device', hideScrollbars: false });
  assert.equal(o.styles.length, 0);
});

test('config with hideScrollbars adds the scrollbar style', () => {
  const o = boot();
  o.send({ type: 'config', anchors: [], hideScrollbars: true });
  assert.equal(o.styles.length, 1);
  o.send({ type: 'config', anchors: [] });
  assert.equal(o.styles.length, 0, 'config without the flag removes it');
});

test('B4: a click performed for the shell, and focus right after it, is not reported as a user selection', () => {
  const tab = fakeEl({ 'data-pid': 'sc07.tab.profile' });
  const o = boot({ els: [tab] });
  // A real element click dispatches the page's capture listeners synchronously.
  tab.click = () => { tab.clicks++; o.docListeners.click({ target: tab }); };
  let now = 1000;
  o.sandbox.Date = { now: () => now };
  o.send({ type: 'config', anchors: [A('sc07.tab.profile', 1, 'SC-07')] });
  o.send({ type: 'navigate', clickPid: 'sc07.tab.profile' });
  assert.equal(tab.clicks, 1);
  now += 300;
  o.docListeners.focusin({ target: tab });
  assert.equal(o.of('select').length, 0, 'navigation click and the focus it moves stay quiet');
  now += 1000;
  o.docListeners.click({ target: tab });
  assert.equal(o.of('select').length, 1, 'a later click by the reviewer still selects');
  assert.ok(o.of('select')[0].msg.passive);
});

test('B3: a tab click asked for before the tab is drawn is retried until it is, then stops', () => {
  const tab = fakeEl({ 'data-pid': 'sz07.nav.classes' }, { left: 0, top: 0, width: 0, height: 0 });
  const o = boot({ els: [tab], href: 'http://localhost:8082/web/app/rn/home_page' });
  o.send({ type: 'config', anchors: [A('sz07.nav.classes', 1, 'SZ-07')] });
  o.send({ type: 'navigate', clickPid: 'sz07.nav.classes', route: '/web/app/rn/home_page' });
  assert.equal(tab.clicks, 0, 'not drawn yet');
  assert.equal(o.assigned.length, 0, 'same URL: no reload');
  tab.getBoundingClientRect = () => ({ left: 0, top: 0, width: 50, height: 40, right: 50, bottom: 40 });
  o.send({ type: 'show', show: true }); // any later render
  assert.equal(tab.clicks, 1, 'clicked once drawn');
  o.send({ type: 'show', show: true });
  assert.equal(tab.clicks, 1, 'and only once');
});

test('a waiting navigation click is dropped when the shell cancels it or the reviewer acts', () => {
  for (const cancel of ['shell', 'click', 'hash']) {
    const tab = fakeEl({ 'data-pid': 'sz07.nav.classes' }, { left: 0, top: 0, width: 0, height: 0 });
    const o = boot({ els: [tab], href: 'http://localhost:8082/web/app/rn/home_page' });
    o.send({ type: 'config', anchors: [A('sz07.nav.classes', 1, 'SZ-07')] });
    o.send({ type: 'navigate', clickPid: 'sz07.nav.classes', route: '/web/app/rn/home_page' });
    o.sandbox.Date = { now: () => Date.now() + 5000 }; // past the quiet window
    if (cancel === 'shell') o.send({ type: 'cancel_nav' });
    if (cancel === 'click') o.docListeners.click({ target: fakeEl({}) });
    if (cancel === 'hash') o.sandbox.__hash();
    tab.getBoundingClientRect = () => ({ left: 0, top: 0, width: 50, height: 40, right: 50, bottom: 40 });
    o.send({ type: 'show', show: true });
    assert.equal(tab.clicks, 0, `cancelled by ${cancel}`);
  }
});
