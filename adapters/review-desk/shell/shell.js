/*
 * Review shell: catalogue (left), one iframe per product surface (centre),
 * spec panel (right). Talks to overlay/overlay.js inside each app through
 * postMessage; the shell never reads app DOM directly.
 *
 * Data:
 *   /data/surfaces.json        surfaces, app URLs, viewport presets, role presets
 *   /data/specs.json           built by tools/build_specs.py from PRD source
 *   /data/anchors/<id>.json    anchor table keyed by data-pid
 *   /api/decisions?spec=<id>   loome decisions (read-only, via tools/serve.py)
 */
(function () {
  'use strict';

  var IN = 'review-desk-overlay';
  var OUT = 'review-desk-shell';
  var $ = function (id) { return document.getElementById(id); };

  var state = {
    surfaces: [], specs: null, anchors: {}, // anchors[surfaceId] = {pages, routes?, globalPids?, anchors: [...]}
    surface: null, vp: {}, chrome: true, zoomFit: true, badges: true, autoNav: true,
    spec: null, pid: null, tab: 'spec', filter: 'all', query: '',
    frames: {},   // surfaceId -> {iframe, origin, ready, status: {pid: item}, unknown: [], url}
    decisions: {}, // specId -> response
    attribution: null, // {ok, requirement, assumption, items}
    pendingFocus: null, // {sid, pid, spec, until}
    navHint: '', navHintTimer: null
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function getJSON(url) {
    return fetch(url, { cache: 'no-store' }).then(function (r) {
      if (!r.ok) throw new Error(url + ': ' + r.status);
      return r.json();
    });
  }

  // ---------- URL state ----------
  var params = new URLSearchParams(location.search);
  var useStub = params.get('surfaces') === 'stub';

  function readHash() {
    var h = new URLSearchParams(location.hash.slice(1));
    return { s: h.get('s'), spec: h.get('spec'), vp: h.get('vp'), fr: h.get('fr') };
  }
  function writeHash() {
    var h = new URLSearchParams();
    if (state.surface) h.set('s', state.surface);
    if (state.spec) h.set('spec', state.spec);
    if (state.surface && state.vp[state.surface] != null) h.set('vp', state.vp[state.surface]);
    if (!state.chrome) h.set('fr', '0');
    history.replaceState(null, '', '#' + h.toString());
  }

  // ---------- boot ----------
  Promise.all([
    getJSON('/data/surfaces.json'),
    getJSON('/data/specs.json' + (useStub ? '?stub=1' : '')),
    useStub ? getJSON('/api/info') : Promise.resolve(null),
    getJSON('/api/attribution').catch(function () { return { ok: true, requirement: '', items: [] }; })
  ]).then(function (res) {
    var info = res[2];
    state.attribution = res[3];
    state.surfaces = res[0].surfaces.map(function (s) {
      var url = s.url;
      if (useStub) url = (info && info.stub_origin ? info.stub_origin : '') + s.stub;
      return Object.assign({}, s, { liveUrl: url });
    });
    state.specs = res[1];
    return Promise.all(state.surfaces.map(function (s) {
      return getJSON('/data/anchors/' + encodeURIComponent(s.id) + '.json' + (useStub ? '?stub=1' : ''))
        .catch(function () { return { pages: {}, anchors: [] }; })
        .then(function (a) { state.anchors[s.id] = a; });
    }));
  }).then(function () {
    var h = readHash();
    state.surface = (h.s && surfaceById(h.s)) ? h.s : state.surfaces[0].id;
    if (h.fr === '0') state.chrome = false;
    if (h.vp != null) state.vp[state.surface] = Math.max(0, Number(h.vp) || 0);
    if (h.spec && state.specs.specs[h.spec]) state.spec = h.spec;
    var reqLabel = (state.attribution && state.attribution.requirement) ? ' · ' + state.attribution.requirement : '';
    $('generated').textContent = '规格生成于 ' + (state.specs.generated || '—') + reqLabel + (useStub ? ' · 自测页' : '');
    bindChrome();
    renderSurfaces();
    showSurface(state.surface);
    renderRail();
    renderPanel();
    if (state.spec) loadDecisions(state.spec);
  }).catch(function (e) {
    document.body.innerHTML = '<p style="padding:24px">评审台数据加载失败：' + esc(e.message) +
      '。先运行 <code>python3 tools/build_specs.py</code>，再按 README「Run」经 loome <code>ports run review-desk</code> 启动后打开。</p>';
  });

  function surfaceById(id) {
    for (var i = 0; i < state.surfaces.length; i++) if (state.surfaces[i].id === id) return state.surfaces[i];
    return null;
  }

  // ---------- anchors & route helpers ----------
  function anchorList(sid) { return (state.anchors[sid] && state.anchors[sid].anchors) || []; }
  function pageMap(sid) { return (state.anchors[sid] && state.anchors[sid].pages) || {}; }
  function pageRoutes(sid) { return (state.anchors[sid] && state.anchors[sid].routes) || null; }
  function isGlobalPid(sid, pid) {
    var list = (state.anchors[sid] && state.anchors[sid].globalPids) || [];
    return list.indexOf(pid) >= 0;
  }
  function currentPage(sid) {
    var routes = pageRoutes(sid);
    var f = state.frames[sid];
    if (!routes || !f || !f.url) return null;
    var url = f.url;
    var candidates = [];
    var bestLen = 0;
    Object.keys(routes).forEach(function (pid) {
      var r = routes[pid];
      if (r && r.match && url.indexOf(r.match) >= 0) {
        var len = r.match.length;
        if (len > bestLen) {
          bestLen = len;
          candidates = [pid];
        } else if (len === bestLen) {
          candidates.push(pid);
        }
      }
    });
    if (!candidates.length) return null;
    if (candidates.length === 1) return candidates[0];
    // Disambiguate multi-tab screens sharing one URL (e.g. App home shell) via visible activePids.
    if (f.status) {
      for (var i = 0; i < candidates.length; i++) {
        var ap = (routes[candidates[i]].activePids || '').split(',').filter(Boolean);
        for (var j = 0; j < ap.length; j++) {
          if (f.status[ap[j]] && f.status[ap[j]].visible) return candidates[i];
        }
      }
    }
    return candidates[0];
  }
  function anchorStatus(sid, a) {
    var f = state.frames[sid];
    if (!f || !f.ready || !f.status) return 'wait';
    var it = f.status[a.id];
    if (it && it.visible) return 'shown';
    var cur = currentPage(sid);
    if (cur && a.page && a.page !== cur && !isGlobalPid(sid, a.id)) return 'other';
    if (a.needs) return 'needs';                 // expected to appear after an action
    if (it && it.present) return 'hidden';
    if (cur && a.note) return 'cond';            // role / tab / scope / non-empty list precondition on registered route
    return 'missing';
  }
  var STATUS_LABEL = {
    shown: '已显示',
    needs: '需操作后出现',
    cond: '条件显示',
    other: '在其他页面',
    hidden: '在页面但未显示',
    missing: '未找到',
    wait: '等待页面'
  };

  function specInvolves(spec, sid) {
    if (spec.sections.some(function (x) { return x.key === sid; })) return true;
    return anchorList(sid).some(function (a) { return a.spec === spec.id; });
  }
  function specOnCurrentPage(spec, sid) {
    var cur = currentPage(sid);
    if (!cur) return false;
    return anchorList(sid).some(function (a) {
      return a.spec === spec.id && (a.page === cur || isGlobalPid(sid, a.id));
    });
  }
  function showNavHint(msg) {
    state.navHint = msg || '';
    clearTimeout(state.navHintTimer);
    renderNote();
    if (msg) {
      state.navHintTimer = setTimeout(function () { state.navHint = ''; renderNote(); }, 4500);
    }
  }
  // loose: the feature, not this anchor, was asked for; any of its anchors that shows up will do.
  function navigateToPage(sid, pageId, focusPidAfter, loose) {
    var routes = pageRoutes(sid);
    var r = routes && routes[pageId];
    if (!r) return false;
    var route = r.route || r.parentRoute || '';
    var clickPid = r.clickPid || '';
    if (!route && !clickPid) {
      if (r.hint) showNavHint(r.hint);
      return false;
    }
    if (r.parentRoute && !r.route && r.hint) showNavHint(r.hint);
    state.pendingFocus = focusPidAfter
      ? { sid: sid, pid: focusPidAfter, spec: state.spec, loose: !!loose, until: Date.now() + 7000, navAt: Date.now() }
      : null;
    send(sid, { type: 'navigate', route: route, clickPid: clickPid });
    return true;
  }

  // Role/scene presets come from surfaces.json (overridable via git-ignored local/surfaces.json).
  function rolePresetsFor(sid) {
    var s = surfaceById(sid);
    if (!s || !Array.isArray(s.rolePresets)) return [];
    var items = s.rolePresets.filter(function (it) {
      return it && typeof it.value === 'string' && typeof it.label === 'string' && it.label.trim() !== '';
    });
    // The change handler resets sel.value to '' after each pick so any preset remains
    // re-selectable; hide the control without actionable items and ensure a leading '' option.
    if (!items.some(function (it) { return it.value !== ''; })) return [];
    if (items[0].value !== '') {
      items = [{ value: '', label: '快捷角色 / 场景…' }].concat(items);
    }
    return items;
  }
  function renderRolePresets(sid) {
    var sel = $('role-preset');
    if (!sel) return;
    var items = !useStub ? rolePresetsFor(sid) : [];
    if (!items.length) { sel.hidden = true; sel.innerHTML = ''; return; }
    sel.hidden = false;
    sel.innerHTML = items.map(function (it) {
      return '<option value="' + esc(it.value) + '">' + esc(it.label) + '</option>';
    }).join('');
    sel.value = '';
  }

  // ---------- top bar ----------
  function bindChrome() {
    $('viewport').addEventListener('change', function () {
      state.vp[state.surface] = Number(this.value);
      layout(); writeHash();
    });
    $('chrome').addEventListener('click', function () {
      state.chrome = !state.chrome;
      layout(); writeHash();
    });
    $('zoom-fit').addEventListener('click', function () { state.zoomFit = true; layout(); });
    $('zoom-100').addEventListener('click', function () { state.zoomFit = false; layout(); });
    $('badges').addEventListener('click', function () {
      state.badges = !state.badges;
      this.setAttribute('aria-pressed', state.badges);
      Object.keys(state.frames).forEach(function (sid) { send(sid, { type: 'show', show: state.badges }); });
    });
    if ($('auto-nav')) {
      $('auto-nav').addEventListener('click', function () {
        state.autoNav = !state.autoNav;
        this.setAttribute('aria-pressed', state.autoNav);
      });
    }
    if ($('role-preset')) {
      $('role-preset').addEventListener('change', function () {
        var v = this.value;
        this.value = '';
        if (!v) return;
        var parts = v.split(':');
        var kind = parts[0], arg = parts.slice(1).join(':');
        if (kind === 'company') {
          showNavHint('正在切换本机测试总校 ' + arg + '…');
          send(state.surface, { type: 'switch_company', companyId: arg });
        } else if (kind === 'click') {
          send(state.surface, { type: 'click_pid', pid: arg });
        } else if (kind === 'page') {
          navigateToPage(state.surface, arg, null);
        }
      });
    }
    $('toggle-rail').addEventListener('click', function () {
      var closed = document.body.classList.toggle('rail-closed');
      this.setAttribute('aria-expanded', !closed); layout();
    });
    $('toggle-panel').addEventListener('click', function () {
      var closed = document.body.classList.toggle('panel-closed');
      this.setAttribute('aria-expanded', !closed); layout();
    });
    $('search').addEventListener('input', function () { state.query = this.value.trim().toLowerCase(); renderRail(); });
    document.querySelectorAll('.rail-tabs button').forEach(function (b) {
      b.addEventListener('click', function () {
        state.filter = b.getAttribute('data-filter');
        document.querySelectorAll('.rail-tabs button').forEach(function (x) { x.setAttribute('aria-pressed', x === b); });
        renderRail();
      });
    });
    document.querySelectorAll('.tabs button').forEach(function (b) {
      b.addEventListener('click', function () { state.tab = b.getAttribute('data-tab'); renderPanel(); });
    });
    $('rail-list').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-spec]');
      if (btn) selectSpec(btn.getAttribute('data-spec'), null);
    });
    $('panel-body').addEventListener('click', function (e) {
      var jump = e.target.closest('[data-jump-page]');
      if (jump) {
        e.stopPropagation();
        navigateToPage(state.surface, jump.getAttribute('data-jump-page'), null);
        return;
      }
      var li = e.target.closest('[data-pid]');
      if (li) focusPid(li.getAttribute('data-pid'));
    });
    new ResizeObserver(layout).observe($('canvas'));
    window.addEventListener('message', onMessage);
    // Links shared as #s=<surface>&spec=<id> also work on an open shell.
    window.addEventListener('hashchange', function () {
      var h = readHash();
      var chrome = h.fr !== '0';
      if (chrome !== state.chrome) { state.chrome = chrome; layout(); }
      if (h.s && surfaceById(h.s)) {
        var vp = h.vp != null ? Math.max(0, Number(h.vp) || 0) : state.vp[h.s];
        if (h.s !== state.surface || vp !== state.vp[h.s]) { state.vp[h.s] = vp; showSurface(h.s); }
      }
      if (h.spec && h.spec !== state.spec && state.specs.specs[h.spec]) selectSpec(h.spec, null);
      else if (!h.spec && state.spec) clearSpec();
    });
  }

  function renderSurfaces() {
    $('surfaces').innerHTML = state.surfaces.map(function (s) {
      return '<button data-sid="' + esc(s.id) + '" aria-pressed="' + (s.id === state.surface) + '">' +
        esc(s.title) + '<em>' + anchorList(s.id).length + '</em></button>';
    }).join('');
    $('surfaces').querySelectorAll('button').forEach(function (b) {
      b.addEventListener('click', function () { showSurface(b.getAttribute('data-sid')); });
    });
  }

  // ---------- centre: iframes ----------
  function showSurface(sid) {
    if (state.surface !== sid) { state.pendingFocus = null; dropQueuedNav(); }
    state.surface = sid;
    var s = surfaceById(sid);
    $('surfaces').querySelectorAll('button').forEach(function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-sid') === sid);
    });
    if (!state.frames[sid]) {
      var origin = '';
      try { origin = new URL(s.liveUrl, location.href).origin; } catch (e) { /* bad URL */ }
      if (!origin || origin === 'null') {
        // Never fall back to '*' for messages; show the problem instead.
        state.frames[sid] = { iframe: document.createElement('iframe'), origin: '', ready: false, bad: true };
      } else {
        var iframe = document.createElement('iframe');
        iframe.name = sid;
        iframe.title = s.title;
        var f = { iframe: iframe, origin: origin, ready: false, status: null, unknown: [], url: '' };
        state.frames[sid] = f;
        // The overlay may have announced itself to the other loopback name;
        // sending config on load reaches it either way.
        iframe.addEventListener('load', function () { sendConfig(sid, true); });
        iframe.src = s.liveUrl;
        $('device').appendChild(iframe);
        startWait(sid);
      }
    }
    Object.keys(state.frames).forEach(function (k) { state.frames[k].iframe.hidden = k !== sid; });
    $('canvas').scrollTo(0, 0);
    var vps = s.viewports || [];
    if (state.vp[sid] == null || state.vp[sid] >= vps.length) state.vp[sid] = 0;
    $('viewport').innerHTML = vps.map(function (v, i) {
      return '<option value="' + i + '"' + (i === state.vp[sid] ? ' selected' : '') + '>' + esc(v.label) + '</option>';
    }).join('');
    layout();
    renderRolePresets(sid);
    renderNote();
    renderHealth();
    renderRail();
    renderPanel();
    writeHash();
  }

  var WX_STATUS_H = 44;

  function layout() {
    var s = surfaceById(state.surface);
    if (!s) return;
    var v = (s.viewports || [])[state.vp[state.surface]] || { w: 1280, h: 800, label: '' };
    var c = $('canvas');
    var availW = c.clientWidth - 60, availH = c.clientHeight - 80;
    var scale = state.zoomFit ? Math.min(1, availW / v.w, availH / v.h) : 1;
    scale = Math.max(0.2, scale);
    // WeChat frame: mini surface on phone-sized presets only. The preset is the
    // whole screen; the iframe gets the area below the 44px status bar, and the
    // H5 draws its own title row (custom navigation) there.
    var wx = state.surface === 'mini' && v.w <= 480;
    var framed = wx && state.chrome;
    var sb = framed ? WX_STATUS_H : 0;
    // A phone shows no scrollbars; ask the framed page's overlay to hide its own.
    if (state.frames.mini && state.frames.mini.framed !== framed) {
      state.frames.mini.framed = framed;
      send('mini', { type: 'device', hideScrollbars: framed });
    }
    $('chrome').hidden = !wx;
    $('chrome').setAttribute('aria-pressed', state.chrome);
    $('device').classList.toggle('wx', framed);
    $('frame').classList.toggle('wx', framed);
    var f = state.frames[state.surface];
    if (f) { f.iframe.style.width = v.w + 'px'; f.iframe.style.height = (v.h - sb) + 'px'; f.iframe.style.marginTop = sb + 'px'; }
    $('device').style.width = v.w + 'px';
    $('device').style.height = v.h + 'px';
    $('device').style.transform = scale === 1 ? 'none' : 'scale(' + scale + ')';
    $('frame').style.width = Math.round(v.w * scale) + 'px';
    $('frame').style.height = Math.round(v.h * scale) + 'px';
    $('size-tag').innerHTML = esc(v.w + ' × ' + v.h) + ' <em>' + Math.round(scale * 100) + '%</em>';
    $('zoom-fit').setAttribute('aria-pressed', state.zoomFit);
    $('zoom-100').setAttribute('aria-pressed', !state.zoomFit);
  }

  // No overlay handshake after a while: app not running or overlay not loaded.
  function startWait(sid) {
    var f = state.frames[sid];
    f.waited = false;
    clearTimeout(f.timer);
    f.timer = setTimeout(function () { f.waited = true; if (sid === state.surface) renderNote(); }, 6000);
  }

  function renderNote() {
    var f = state.frames[state.surface];
    var s = surfaceById(state.surface);
    var note = $('canvas-note');
    if (f && f.bad) {
      note.hidden = false;
      note.textContent = s.title + ' 的地址无效：' + s.liveUrl + '（见 data/surfaces.json）';
    } else if (f && !f.ready && f.waited) {
      note.hidden = false;
      note.textContent = '没有收到 ' + s.title + ' 的角标脚本：确认应用已在 ' + s.liveUrl +
        ' 启动，并在本地开发时加载了 overlay/overlay.js。';
    } else if (state.navHint) {
      note.hidden = false;
      note.textContent = state.navHint;
    } else {
      note.hidden = true;
    }
  }

  function send(sid, msg, evenIfNotReady) {
    var f = state.frames[sid];
    if (!f || f.bad || !f.iframe.contentWindow) return;
    if (!f.ready && !evenIfNotReady) {
      // A navigation asked for while the app is still loading runs once its overlay says ready.
      // It belongs to the feature selected now; see flushNav.
      if (msg.type === 'navigate') f.queuedNav = { msg: msg, spec: state.spec };
      return;
    }
    msg.source = OUT; msg.v = 1;
    f.iframe.contentWindow.postMessage(msg, f.origin || '*');
  }

  // Send the navigation queued while the app was loading, unless the reviewer has moved on since.
  function flushNav(sid) {
    var f = state.frames[sid];
    var q = f && f.queuedNav;
    if (!q) return;
    f.queuedNav = null;
    if (sid !== state.surface || q.spec !== state.spec) return;
    // The wait for the target anchor starts now, not when the navigation was asked for.
    if (state.pendingFocus && state.pendingFocus.sid === sid) {
      state.pendingFocus.until = Date.now() + 7000;
      state.pendingFocus.navAt = Date.now();
    }
    send(sid, q.msg);
  }
  // The reviewer picked something else: forget navigations queued here or still waiting in an overlay.
  function dropQueuedNav() {
    Object.keys(state.frames).forEach(function (k) {
      state.frames[k].queuedNav = null;
      send(k, { type: 'cancel_nav' });
    });
  }

  function isKeySpec(id) {
    var sp = state.specs && state.specs.specs[id];
    return !!(sp && sp.key);
  }

  function sendConfig(sid, evenIfNotReady) {
    send(sid, {
      type: 'config', show: state.badges, focusSpec: state.spec,
      hideScrollbars: !!(state.frames[sid] && state.frames[sid].framed),
      focusPid: sid === state.surface ? state.pid : null,
      anchors: anchorList(sid).map(function (a) { return { pid: a.id, spec: a.spec, key: isKeySpec(a.spec), title: a.title }; })
    }, evenIfNotReady);
  }

  // If an auto-navigation was waiting for a target anchor on the new page, focus it once visible.
  function tryPendingFocus(sid) {
    var pf = state.pendingFocus;
    var f = state.frames[sid];
    if (!pf || pf.sid !== sid || sid !== state.surface || !f || !f.status) return;
    if (Date.now() > pf.until || (pf.spec && pf.spec !== state.spec)) { state.pendingFocus = null; return; }
    var hit = f.status[pf.pid];
    // Right after a navigation the first reports can still come from the old page: only settle for
    // another anchor of the feature once the page has had a moment to change. The overlay reports only
    // on change, so a timer looks again when that moment is over.
    var wait = pf.navAt ? pf.navAt + 1500 - Date.now() : 0;
    var want = hit && hit.visible ? pf.pid : (pf.loose && wait <= 0 ? firstVisible(sid, pf.spec) : null);
    if (!want) {
      if (pf.loose && wait > 0 && !pf.timer) {
        pf.timer = setTimeout(function () { pf.timer = null; if (state.pendingFocus === pf) tryPendingFocus(sid); }, wait + 50);
      }
      return;
    }
    state.pid = want;
    state.pendingFocus = null;
    send(sid, { type: 'focus', spec: state.spec, pid: state.pid, scroll: true });
    if (sid === state.surface) renderAnchorStatus();
  }

  function onMessage(e) {
    var d = e.data;
    if (!d || d.source !== IN) return;
    var sid = null;
    Object.keys(state.frames).forEach(function (k) {
      if (state.frames[k].iframe.contentWindow === e.source) sid = k;
    });
    if (!sid) return;
    var f = state.frames[sid];
    if (f.origin && e.origin !== f.origin) return;
    if (d.type === 'ready') {
      var readyPrevPage = currentPage(sid);
      f.ready = true; f.status = null; f.url = d.url || '';
      sendConfig(sid);
      flushNav(sid);
      if (sid === state.surface) {
        renderNote();
        renderHealth();
        if (currentPage(sid) !== readyPrevPage) renderRail();
        renderAnchorStatus();
      }
    } else if (d.type === 'bye') {
      // The page is going away; wait for the next one to announce itself.
      f.ready = false; f.status = null; f.unknown = [];
      startWait(sid);
      if (sid === state.surface) { renderNote(); renderHealth(); renderAnchorStatus(); }
    } else if (d.type === 'status') {
      var prevPage = currentPage(sid);
      var wasReady = f.ready;
      f.ready = true;
      // The shell may never see `ready` (e.g. the overlay posts it to the other loopback name first).
      if (!wasReady) flushNav(sid);
      f.status = {};
      (d.items || []).forEach(function (it) { f.status[it.pid] = it; });
      f.unknown = d.unknown || [];
      f.url = d.url || f.url;
      tryPendingFocus(sid);
      if (sid === state.surface) {
        renderNote();
        renderHealth();
        if (currentPage(sid) !== prevPage) renderRail();
        renderAnchorStatus();
      }
    } else if (d.type === 'select') {
      var a = anchorList(sid).filter(function (x) { return x.id === d.pid; })[0];
      if (a) selectSpec(a.spec, a.id, { scroll: !d.passive, fromPassive: true });
    }
  }

  function renderHealth() {
    var list = anchorList(state.surface);
    var f = state.frames[state.surface];
    if (!f || !f.ready || !f.status) {
      $('health-n').textContent = '等待页面';
      $('health').setAttribute('data-ok', 'wait');
      return;
    }
    var cur = currentPage(state.surface);
    if (cur) {
      var pages = pageMap(state.surface);
      var pageShown = 0, pageTotal = 0, pageMissing = 0;
      list.forEach(function (a) {
        var onPage = a.page === cur || isGlobalPid(state.surface, a.id);
        if (!onPage) return;
        pageTotal++;
        var st = anchorStatus(state.surface, a);
        if (st === 'shown') pageShown++;
        if (st === 'missing') pageMissing++;
      });
      var label = '当前页·' + (pages[cur] || cur) + ' ' + pageShown + ' / ' + pageTotal;
      if (pageMissing) label += ' · 缺失 ' + pageMissing;
      label += ' · 全端 ' + list.length;
      $('health-n').textContent = label;
      $('health').setAttribute('data-ok', pageMissing === 0);
      return;
    }
    var shown = 0, missing = 0;
    list.forEach(function (a) {
      var st = anchorStatus(state.surface, a);
      if (st === 'shown') shown++;
      if (st === 'missing') missing++;
    });
    $('health-n').textContent = shown + ' / ' + list.length + (missing ? ' · 未找到 ' + missing : '');
    $('health').setAttribute('data-ok', missing === 0);
  }

  // ---------- left: catalogue ----------
  function renderRail() {
    if (!state.specs) return;
    var q = state.query, sid = state.surface, cur = currentPage(sid), html = '';
    state.specs.books.forEach(function (b) {
      var items = b.specs.map(function (id) { return state.specs.specs[id]; }).filter(function (s) {
        if (!s) return false;
        if (state.filter === 'here' && !specInvolves(s, sid)) return false;
        if (state.filter === 'page' && !(cur ? specOnCurrentPage(s, sid) : specInvolves(s, sid))) return false;
        if (q && (s.id + ' ' + s.name).toLowerCase().indexOf(q) < 0) return false;
        return true;
      });
      if (!items.length) return;
      var on = state.spec && state.specs.specs[state.spec] && state.specs.specs[state.spec].book === b.id;
      html += '<div class="book' + (on ? ' on' : '') + '"><b>' + esc(b.id) + '</b><span>' + esc(b.title) +
        '</span><em>' + items.length + '</em></div>';
      items.forEach(function (s) {
        var onPage = cur && specOnCurrentPage(s, sid);
        var here = specInvolves(s, sid);
        var badgeCls = onPage ? 'page' : (here ? 'here' : 'none');
        var badgeTxt = onPage ? '当前页' : (here ? '本端' : '—');
        html += '<button class="spec-item' + (s.id === state.spec ? ' on' : '') + '" data-spec="' + esc(s.id) + '">' +
          '<code>' + esc(s.id) + '</code><span>' + esc(s.name) + '</span>' +
          '<u class="' + badgeCls + '">' + badgeTxt + '</u></button>';
      });
    });
    $('rail-list').innerHTML = html || '<div class="empty">没有匹配的功能点</div>';
  }

  function clearSpec() {
    state.spec = null; state.pid = null; state.pendingFocus = null;
    dropQueuedNav();
    renderRail(); renderPanel(); writeHash();
    Object.keys(state.frames).forEach(function (sid) { send(sid, { type: 'focus', spec: null, pid: null }); });
  }

  // First anchor of a feature that is on screen in the current surface, if any.
  function firstShown(specId) {
    var list = anchorList(state.surface);
    for (var i = 0; i < list.length; i++) {
      if (list[i].spec === specId && anchorStatus(state.surface, list[i]) === 'shown') return list[i].id;
    }
    return null;
  }

  // First anchor of a feature the overlay reports visible in a surface, by its status alone.
  function firstVisible(sid, specId) {
    var f = state.frames[sid];
    if (!f || !f.status) return null;
    var list = anchorList(sid);
    for (var i = 0; i < list.length; i++) {
      var it = f.status[list[i].id];
      if (list[i].spec === specId && it && it.visible) return list[i].id;
    }
    return null;
  }

  // Anchor to aim at for a feature: plain ones first, then conditional ones (role, tab, data), then
  // ones that need an action first.
  function preferredSpecAnchor(sid, specId) {
    var list = anchorList(sid).filter(function (a) { return a.spec === specId; });
    if (!list.length) return null;
    var plain = function (a) { return !a.needs && a.state !== 'drawer'; };
    return list.filter(function (a) { return plain(a) && !a.note; })[0] ||
      list.filter(plain)[0] || list[0];
  }

  function selectSpec(id, pid, opts) {
    if (!state.specs.specs[id]) return;
    var scroll = !opts || opts.scroll !== false;
    var fromPassive = !!(opts && opts.fromPassive);
    state.pendingFocus = null;
    dropQueuedNav();
    state.spec = id;
    var visiblePid = firstShown(id);
    state.pid = pid || visiblePid;
    // Auto-navigate to the registered route when selecting a feature whose anchors live on another page.
    if (!fromPassive && state.autoNav && !visiblePid && pageRoutes(state.surface)) {
      var target = pid
        ? anchorList(state.surface).filter(function (a) { return a.id === pid; })[0]
        : preferredSpecAnchor(state.surface, id);
      var cur = currentPage(state.surface);
      if (target && target.page && target.page !== cur && !isGlobalPid(state.surface, target.id)) {
        state.pid = target.id;
        navigateToPage(state.surface, target.page, target.id, !pid);
      }
    }
    // Nothing of the feature on screen yet (still loading, or its first anchor is conditional): frame
    // whichever of its anchors shows up first.
    if (!fromPassive && !pid && !visiblePid && !state.pendingFocus) {
      state.pendingFocus = { sid: state.surface, pid: null, spec: id, loose: true, until: Date.now() + 7000 };
    }
    renderRail(); renderPanel(); writeHash();
    Object.keys(state.frames).forEach(function (sid) {
      send(sid, { type: 'focus', spec: id, pid: sid === state.surface ? state.pid : null, scroll: scroll });
    });
    loadDecisions(id);
  }

  function focusPid(pid) {
    state.pendingFocus = null;
    dropQueuedNav();
    state.pid = pid;
    var sid = state.surface;
    var a = anchorList(sid).filter(function (x) { return x.id === pid; })[0];
    var cur = currentPage(sid);
    if (a && cur && a.page && a.page !== cur && !isGlobalPid(sid, a.id) && pageRoutes(sid)) {
      navigateToPage(sid, a.page, pid);
    } else if (a && a.needs && anchorStatus(sid, a) === 'needs') {
      showNavHint(a.needs);
    } else if (a && a.note && anchorStatus(sid, a) === 'cond') {
      showNavHint(a.note);
    }
    send(sid, { type: 'focus', spec: state.spec, pid: pid });
    renderAnchorStatus();
  }

  // ---------- right: panel ----------
  function renderPanel() {
    var spec = state.spec && state.specs.specs[state.spec];
    document.querySelectorAll('.tabs button').forEach(function (b) {
      b.setAttribute('aria-selected', b.getAttribute('data-tab') === state.tab);
    });
    if (!spec) {
      $('spec-meta').innerHTML = '';
      $('spec-title').textContent = state.tab === 'attribution' ? '改动归属清单' : '选择左侧功能点';
      $('tests-n').textContent = '';
      $('panel-body').innerHTML = state.tab === 'attribution' ? attributionTab(null) : anchorsSection(null);
      return;
    }
    var book = bookById(spec.book);
    $('spec-meta').innerHTML = '<span class="tag">' + esc(spec.id) + '</span>' +
      '<span class="tag mid">' + esc(spec.type) + '</span>' +
      (book ? '<span class="tag mid">' + esc(book.title) + '</span>' : '') +
      (spec.key ? '<span class="tag key">关键</span>' : '');
    $('spec-title').textContent = spec.name;
    $('tests-n').textContent = spec.tests.length;
    var body = '';
    if (state.tab === 'spec') body = specTab(spec);
    else if (state.tab === 'tests') body = testsTab(spec);
    else if (state.tab === 'book') body = bookTab(book);
    else body = attributionTab(spec.id);
    $('panel-body').innerHTML = body;
  }

  function bookById(id) {
    return state.specs.books.filter(function (b) { return b.id === id; })[0] || null;
  }

  function specTab(spec) {
    var sid = state.surface;
    var html = '<section><dl class="ba"><dt>原来</dt><dd>' + esc(spec.before) + '</dd><dt>本次</dt><dd>' +
      esc(spec.after) + '</dd></dl></section>';
    html += '<section id="decisions">' + decisionsBox(spec.id) + '</section>';
    // Generated HTML from tools/build_specs.py (escaped at build time).
    var rules = spec.sections.filter(function (x) { return x.key === 'rules'; })[0];
    if (rules) html += '<section><h3>' + esc(rules.title) + '</h3>' + rules.html + '</section>';
    var mine = spec.sections.filter(function (x) { return x.key === sid; })[0];
    if (mine) html += '<section><h3>' + esc(mine.title) + '</h3>' + mine.html + '</section>';
    var others = spec.sections.filter(function (x) { return x.key !== 'rules' && x.key !== sid; });
    if (others.length) {
      html += '<section>' + others.map(function (x) {
        return '<details><summary>其他端 · ' + esc(x.title) + '</summary>' + x.html + '</details>';
      }).join('') + '</section>';
    }
    html += anchorsSection(spec.id);
    return html;
  }

  function anchorsSection(specId) {
    var sid = state.surface, s = surfaceById(sid);
    var pages = pageMap(sid), routes = pageRoutes(sid), cur = currentPage(sid);
    var list = anchorList(sid).map(function (a) { return { a: a }; })
      .filter(function (x) { return !specId || x.a.spec === specId; });
    var title = '页面锚点（' + esc(s ? s.title : sid) + '）';
    var html = '<section id="anchors"><h3>' + title + '</h3>';
    if (!list.length) {
      html += '<div class="box grey">本端没有登记这一功能点的锚点。</div>';
    } else if (cur && routes) {
      var curItems = [], otherByPage = {}, otherOrder = [];
      list.forEach(function (x) {
        var onPage = x.a.page === cur || isGlobalPid(sid, x.a.id);
        if (onPage) {
          curItems.push(x);
        } else {
          var p = x.a.page || '_other';
          if (!otherByPage[p]) { otherByPage[p] = []; otherOrder.push(p); }
          otherByPage[p].push(x);
        }
      });
      if (curItems.length) {
        html += '<div class="page-group"><div class="page-group-head"><b>当前页面：' +
          esc(pages[cur] || cur) + '</b><em>' + curItems.length + ' 项</em></div>' +
          '<ul class="anchors">' + curItems.map(function (x) { return anchorItem(x.a, sid); }).join('') +
          '</ul></div>';
      } else if (specId) {
        html += '<div class="role-tip">当前位于「' + esc(pages[cur] || cur) +
          '」，本功能点的组件注册在下方其他页面，点击任意项或「跳转此页」即可直达。</div>';
      }
      if (otherOrder.length) {
        var otherHtml = otherOrder.map(function (pid) {
          var r = routes[pid];
          var canJump = r && (r.route || r.parentRoute || r.clickPid);
          var jumpBtn = canJump
            ? '<button type="button" class="jump-btn" data-jump-page="' + esc(pid) + '">跳转此页 ↗</button>'
            : '';
          return '<div class="page-group"><div class="page-group-head"><b>' +
            esc(pages[pid] || pid) + '</b><em>' + otherByPage[pid].length + ' 项</em>' + jumpBtn + '</div>' +
            '<ul class="anchors">' + otherByPage[pid].map(function (x) { return anchorItem(x.a, sid); }).join('') +
            '</ul></div>';
        }).join('');
        var otherCount = list.length - curItems.length;
        html += specId
          ? otherHtml
          : '<details><summary>其他页面已注册锚点（' + otherOrder.length + ' 个页面 · ' + otherCount + ' 项）</summary>' + otherHtml + '</details>';
      }
    } else {
      html += '<ul class="anchors">' + list.map(function (x) { return anchorItem(x.a, sid); }).join('') + '</ul>';
    }
    var f = state.frames[sid];
    if (!specId && f && f.unknown && f.unknown.length) {
      html += '<div class="box grey">页面上有未登记的 data-pid：<span class="unknown">' +
        f.unknown.map(esc).join('，') + '</span></div>';
    }
    return html + '</section>';
  }

  function anchorItem(a, sid) {
    var st = anchorStatus(sid, a);
    var pages = pageMap(sid);
    var label = st === 'other' ? ('在「' + (pages[a.page] || a.page) + '」页') : STATUS_LABEL[st];
    var tip = st === 'needs' && typeof a.needs === 'string'
      ? a.needs
      : (st === 'cond' && a.note ? a.note : '');
    return '<li data-pid="' + esc(a.id) + '"' + (a.id === state.pid ? ' class="on"' : '') + '>' +
      '<span class="n' + (isKeySpec(a.spec) ? ' key' : '') + '">' + esc(a.spec) + '</span><span>' + esc(a.title) + '</span>' +
      '<span class="st ' + st + '" title="' + esc(tip) + '">' + esc(label) + '</span>' +
      '<code>' + esc(a.id) + (tip ? ' · ' + esc(tip) : '') + '</code>' +
      (a.note && st !== 'cond' ? '<span class="note">' + esc(a.note) + '</span>' : '') + '</li>';
  }

  function renderAnchorStatus() {
    var sec = $('anchors');
    if (!sec) return;
    var tmp = document.createElement('div');
    tmp.innerHTML = anchorsSection(state.tab === 'spec' ? state.spec : null);
    sec.replaceWith(tmp.firstChild);
  }

  function testsTab(spec) {
    if (!spec.tests.length) return '<div class="box grey">没有验收用例。</div>';
    return spec.tests.map(function (t) {
      return '<div class="test"><header><code>' + esc(t.id) + '</code><span class="st wait">' + esc(t.status) +
        '</span></header><dl><dt>数据</dt><dd>' + esc(t.data) + '</dd><dt>操作</dt><dd>' + esc(t.op) +
        '</dd><dt>预期</dt><dd>' + esc(t.expect) + '</dd></dl></div>';
    }).join('');
  }

  function bookTab(book) {
    if (!book) return '';
    var prd = state.specs.prds[book.prd] || {};
    var html = '<section><h3>' + esc(book.id + ' · ' + book.title) + '</h3><div class="box grey">来源：' +
      esc(book.source || prd.source || '—') + '</div>' + (book.shared || '') + '</section>';
    var flows = Object.keys(book.flow || {});
    if (flows.length) {
      html += '<section><h3>操作流程</h3>' + flows.map(function (k) {
        var s = surfaceById(k);
        return '<details' + (k === state.surface ? ' open' : '') + '><summary>' + esc(s ? s.title : k) +
          '</summary>' + book.flow[k] + '</details>';
      }).join('') + '</section>';
    }
    return html;
  }

  function attributionTab(specId) {
    var attr = state.attribution;
    if (!attr || !attr.ok) {
      return '<div class="box grey">改动归属清单不可用。</div>';
    }
    var all = attr.items || [];
    var items = specId ? all.filter(function (it) { return it.spec === specId; }) : all;
    var html = '';
    if (attr.assumption) {
      html += '<div class="box blue"><b>需求名假设</b><span>' + esc(attr.assumption) + '</span></div>';
    }
    if (!items.length) {
      html += '<div class="box grey">' + (specId ? '本功能点暂无单独改动归属条目（清空功能点选择可看全量）。' : '暂无改动归属条目。') + '</div>';
      if (specId && all.length) items = all;
      else return html;
    }
    html += items.map(function (it) {
      var req = it.requested && it.requested.length
        ? '<ul>' + it.requested.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul>'
        : '<p class="muted">无</p>';
      var selfAdded = it.self_added && it.self_added.length
        ? '<ul>' + it.self_added.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul>'
        : '<p class="muted">无</p>';
      var reasons = it.reasons && it.reasons.length
        ? '<div class="attr-reasons"><b>理由一行</b><ul>' +
          it.reasons.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul></div>'
        : '';
      return '<div class="attr-card"><header><code>' + esc(it.spec || '全局') + '</code>' +
        '<span class="tag mid">' + esc(it.surface || '多端') + '</span>' +
        '<span>' + esc(it.area || '') + '</span></header>' +
        '<div class="attr-cols"><div><b>本次要求</b>' + req + '</div>' +
        '<div><b>我自行补充</b>' + selfAdded + '</div></div>' + reasons + '</div>';
    }).join('');
    return html;
  }

  // ---------- loome decisions ----------
  function loadDecisions(specId) {
    // Always refetch (the server caches briefly), so decisions made in loome
    // show up without reloading the shell; keep the old result meanwhile.
    refreshDecisions(specId);
    getJSON('/api/decisions?spec=' + encodeURIComponent(specId))
      .catch(function (e) { return { ok: false, error: e.message }; })
      .then(function (r) { state.decisions[specId] = r; refreshDecisions(specId); });
  }
  function refreshDecisions(specId) {
    var sec = $('decisions');
    if (sec && state.spec === specId) sec.innerHTML = decisionsBox(specId);
  }

  function decisionsBox(specId) {
    var r = state.decisions[specId];
    if (!r) return '<div class="box grey">正在读取 loome 决策…</div>';
    if (!r.ok) return '<div class="box grey">loome 决策不可用：' + esc(r.error) + '</div>';
    var open = r.items.filter(function (d) { return d.type === 'product' && d.status === 'proposed'; });
    var tech = r.items.filter(function (d) { return d.type === 'technical' && d.status !== 'rejected'; });
    var decided = r.items.filter(function (d) { return d.type === 'product' && d.status === 'decided'; });
    var html = '';
    if (open.length) {
      html += '<div class="box amber"><b>产品未决 ' + open.length + '（交付前须清零）</b><ol>' +
        open.map(decisionLine).join('') + '</ol></div>';
    }
    if (tech.length) {
      html += '<div class="box blue"><b>研发核验 ' + tech.length + '</b><ol>' + tech.map(decisionLine).join('') + '</ol></div>';
    }
    if (decided.length) {
      html += '<details><summary>已定产品决策 ' + decided.length + '</summary><ol>' +
        decided.map(decisionLine).join('') + '</ol></details>';
    }
    if (!html) html = '<div class="box grey">loome 中没有这一功能点的产品未决或研发核验（项目 ' + esc(r.project) + '）。</div>';
    return html;
  }

  function decisionLine(d) {
    var ref = d.number || d.alias || '';
    var title = String(d.title || '').replace(/^\[[^\]]+\]\s*/, '');
    var extra = d.status === 'decided' ? d.decision : (d.question || d.recommendation);
    var stageTag = d.stage ? ' <span class="tag mid">' + esc(d.stage) + '</span>' : '';
    return '<li>' + esc(title) + (extra && extra !== d.title ? '<br><span>' + esc(extra) + '</span>' : '') +
      stageTag + ' <code>' + esc(ref) + '</code></li>';
  }
})();
