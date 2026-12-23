/* Shared left navigation for views longer than one screen.
   WBOutline.mount(host, { id, title }) -> api
     api.set(items, currentKey)   items: [{ key, label, count?, countTip?, hot?, warn?, progress? (0..1), sub?, children?: [{ key, label, state?, tip? }] }]
     api.meta(text)               replace the "N 组" text next to the title
     api.current(key)             highlight the item in view
     api.onPick(fn)               fn(key, isChild) when an item is clicked
   The sidebar collapses to a thin rail (toggle button or "[" key); the state is kept per view in localStorage.
   Text only (textContent); page data never goes into markup. */
(function () {
  'use strict';
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  function mount(host, opts) {
    const o = Object.assign({ id: 'view', title: '导航' }, opts || {});
    const KEY = 'wbol:' + o.id;
    let collapsed = localStorage.getItem(KEY) === '1';
    const openKids = new Set();
    let items = [], cur = null, pick = () => {}, metaText = null;
    const KDOT = { needs: '◆', running: '●', open: '○', picked: '●', done: '✓', bad: '✕' };
    const root = el('aside', 'wbol'); root.setAttribute('aria-label', o.title);
    const head = el('div', 'wbol-head');
    const ttl = el('b', 'wbol-title', o.title); const meta = el('span', 'wbol-meta');
    const tog = el('button', 'wbol-tog'); tog.type = 'button';
    head.append(ttl, meta, tog);
    const tools = el('div', 'wbol-tools');
    const exp = el('button', 'wbol-link', '展开全部'); const col = el('button', 'wbol-link', '收起全部');
    tools.append(exp, col);
    const list = el('ol', 'wbol-list');
    root.append(head, tools, list);
    host.prepend(root);
    function applyCollapsed() {
      root.classList.toggle('collapsed', collapsed);
      document.documentElement.classList.toggle('wbol-collapsed-' + o.id, collapsed);
      tog.textContent = collapsed ? '»' : '«';
      tog.title = collapsed ? '展开导航（[）' : '收起导航（[）';
      localStorage.setItem(KEY, collapsed ? '1' : '0');
      window.dispatchEvent(new Event('resize'));
    }
    tog.addEventListener('click', () => { collapsed = !collapsed; applyCollapsed(); });
    exp.addEventListener('click', () => { for (const it of items) if (it.children && it.children.length) openKids.add(it.key); render(); });
    col.addEventListener('click', () => { openKids.clear(); render(); });
    document.addEventListener('keydown', e => {
      const a = document.activeElement;
      if (e.key !== '[' || e.metaKey || e.ctrlKey || e.altKey || (a && (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) || a.isContentEditable))) return;
      if (!root.getClientRects().length) return; // a hidden nav (e.g. the inbox's own while its decide mode shows) stays as it is
      collapsed = !collapsed; applyCollapsed();
    });
    function render() {
      const sc = list.scrollTop;
      list.replaceChildren();
      let total = 0;
      for (const it of items) {
        total += it.count || 0;
        const li = el('li');
        const row = el('div', 'wbol-row' + (it.key === cur ? ' cur' : '') + (it.hot ? ' hot' : ''));
        row.dataset.k = it.key; row.title = it.sub ? it.label + ' · ' + it.sub : it.label;
        const kids = it.children || [];
        const tw = el('button', 'wbol-tw', kids.length ? (openKids.has(it.key) ? '▾' : '▸') : ''); tw.type = 'button';
        if (kids.length) tw.addEventListener('click', ev => { ev.stopPropagation(); openKids.has(it.key) ? openKids.delete(it.key) : openKids.add(it.key); render(); });
        const lab = el('span', 'wbol-lab', it.label);
        row.append(tw, lab);
        if (it.hot) row.append(el('span', 'wbol-hot', '◆ ' + it.hot));
        if (it.warn) { const w = el('span', 'wbol-warn', '⚠'); w.title = it.warn; row.append(w); }
        if (it.count != null) { const n = el('span', 'wbol-n', String(it.count)); if (it.countTip) n.title = it.countTip; row.append(n); }
        row.addEventListener('click', () => pick(it.key, false));
        li.append(row);
        if (it.progress != null) { const bar = el('div', 'wbol-bar'); const i = el('i'); i.style.width = Math.round(100 * it.progress) + '%'; bar.append(i); li.append(bar); }
        if (kids.length && openKids.has(it.key)) {
          const ul = el('ul', 'wbol-kids');
          for (const c of kids) {
            const ci = el('li', 'wbol-kid' + (c.state ? ' ' + c.state : '') + (c.key === cur ? ' cur' : '')); ci.title = c.tip || c.label;
            ci.append(el('span', 'wbol-kdot', KDOT[c.state] || '·'), el('span', 'wbol-klab', c.label));
            ci.addEventListener('click', ev => { ev.stopPropagation(); pick(c.key, true); });
            ul.append(ci);
          }
          li.append(ul);
        }
        list.append(li);
      }
      meta.textContent = metaText != null ? ' ' + metaText : items.length ? ` ${items.length} 组` : '';
      list.scrollTop = sc;
    }
    applyCollapsed();
    return {
      root,
      set(next, current) { items = next || []; if (current !== undefined) cur = current; render(); },
      current(key) {
        if (key === cur) return; cur = key;
        for (const r of list.querySelectorAll('.wbol-row')) r.classList.toggle('cur', r.dataset.k === key);
        const c = list.querySelector('.wbol-row.cur');
        if (c) { const a = list.getBoundingClientRect(), b = c.getBoundingClientRect(); if (b.top < a.top || b.bottom > a.bottom) c.scrollIntoView({ block: 'nearest' }); }
      },
      onPick(fn) { pick = fn; },
      meta(text) { metaText = text; meta.textContent = text != null ? ' ' + text : items.length ? ` ${items.length} 组` : ''; },
      isCollapsed() { return collapsed; },
    };
  }
  window.WBOutline = { mount };
})();
