/*
 * review-desk overlay: draws numbered badges on elements that carry a
 * component id (`data-pid`, or `id="pid-…"` in mini program H5 builds) and
 * talks to the review shell through postMessage.
 *
 * Loaded by each app in local dev only, e.g.
 *   <script src="http://127.0.0.1:4310/overlay/overlay.js" defer></script>
 * The shell origin is taken from this script's own URL (localhost and
 * 127.0.0.1 count as the same host), so the overlay only accepts messages
 * from, and posts to, the shell that served it. A `data-shell-origin`
 * attribute on the script tag overrides that.
 *
 * Everything the overlay draws lives in a closed shadow root that is not part
 * of the app's layout. The one exception is device emulation: when the shell
 * draws a phone frame it asks the overlay to add a <style
 * id="review-desk-no-scrollbars"> to the app document to hide scrollbars.
 * Outside the shell (no parent frame) the overlay does nothing.
 */
(function () {
  'use strict';
  if (window.__reviewDeskOverlay) return;
  window.__reviewDeskOverlay = true;
  if (window.parent === window) return; // not embedded in the shell

  var script = document.currentScript;
  var declared = (script && script.getAttribute('data-shell-origin')) ||
    (script && script.src ? new URL(script.src, location.href).origin : '');
  if (!declared) return;
  // localhost and 127.0.0.1 name the same loopback shell; accept either, then
  // lock onto the one the shell actually uses (learned from its first message).
  var accepted = [declared];
  var u = new URL(declared);
  if (u.hostname === 'localhost' || u.hostname === '127.0.0.1') {
    var alt = new URL(declared);
    alt.hostname = u.hostname === 'localhost' ? '127.0.0.1' : 'localhost';
    accepted.push(alt.origin);
  }
  var shellOrigin = null;
  var OUT = 'review-desk-overlay';
  var IN = 'review-desk-shell';

  var anchors = [];      // [{pid, n, spec, title}] from the shell
  var knownPids = Object.create(null);    // pid -> true
  var knownById = Object.create(null);    // "pid-..." -> pid (mini program H5 builds)
  var show = true;
  var focusSpec = null;
  var focusPid = null;
  var host = null, root = null, layer = null;
  var lastReport = '';
  var lastHtml = '';
  var scheduled = false;
  // Clicks the overlay performs for the shell (navigation) are not user selections; neither is
  // the focus they move right after (e.g. an input autofocused in a drawer the click opened).
  var quietUntil = 0;
  // A navigation click whose target is not drawn yet (app still rendering): retried on each render.
  var pendingClick = null;   // {pid, until}

  function rebuildIndex() {
    knownPids = Object.create(null);
    knownById = Object.create(null);
    anchors.forEach(function (a) {
      knownPids[a.pid] = true;
      knownById[idForm(a.pid)] = a.pid;
    });
  }

  function resolveKnownPid(dp) {
    if (!dp) return null;
    if (knownPids[dp]) return dp;
    // Match row-keyed ids emitted by pid('feature.area.elem', rowKey) -> 'feature.area.elem.<key>'.
    var cut = dp.lastIndexOf('.');
    while (cut > 0) {
      var prefix = dp.slice(0, cut);
      if (knownPids[prefix]) return prefix;
      cut = prefix.lastIndexOf('.');
    }
    return null;
  }

  function pidFromTarget(node) {
    var el = node && node.nodeType === 1 ? node : (node && node.parentElement);
    while (el && el !== document.documentElement) {
      if (el === host) return null;
      var dp = el.getAttribute && el.getAttribute('data-pid');
      var matched = resolveKnownPid(dp);
      if (matched) return matched;
      if (el.id && knownById[el.id]) return knownById[el.id];
      el = el.parentElement;
    }
    return null;
  }

  // Passive capture-phase sync: normal page interactions locate the matching
  // PRD item without blocking input, clicks, form submit, or scrolling.
  function onInteract(e) {
    if (Date.now() < quietUntil) return;
    pendingClick = null; // the reviewer acted; a waiting navigation click is stale
    if (!anchors.length) return;
    var pid = pidFromTarget(e.target);
    if (!pid || pid === focusPid) return;
    focusPid = pid;
    post('select', { pid: pid, passive: true });
    schedule();
  }

  function post(type, payload) {
    var msg = { source: OUT, v: 1, type: type, url: location.href };
    for (var k in payload) msg[k] = payload[k];
    // Before the shell's first message, only the declared origin is known; the
    // shell also sends `config` on iframe load, which covers the other name.
    window.parent.postMessage(msg, shellOrigin || declared);
  }

  // Mini program H5 builds expose the id as `id="pid-<pid with dots as dashes>"`.
  function idForm(pid) { return 'pid-' + pid.replace(/\./g, '-'); }

  function find(pid) {
    var list = [];
    try {
      var esc = CSS.escape(pid);
      var raw = document.querySelectorAll('[data-pid="' + esc + '"], [data-pid^="' + esc + '."]');
      for (var i = 0; i < raw.length; i++) {
        if (resolveKnownPid(raw[i].getAttribute('data-pid')) === pid) list.push(raw[i]);
      }
      var byId = document.getElementById(idForm(pid));
      if (byId && list.indexOf(byId) < 0) list.push(byId);
    } catch (e) { /* invalid pid; report as not found */ }
    return list;
  }

  function visible(el) {
    var r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return false;
    var cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  }

  function ensureLayer() {
    if (host && host.isConnected) return;
    host = document.createElement('review-desk-overlay');
    host.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;display:block';
    root = host.attachShadow({ mode: 'closed' });
    root.innerHTML =
      '<style>' +
      // Same look as the demo's pins: feature id in a pill; key features red, the selected feature amber.
      '.b{position:fixed;min-width:22px;height:17px;padding:0 5px;box-sizing:border-box;border-radius:9px;' +
      'display:flex;align-items:center;justify-content:center;white-space:nowrap;' +
      'font:700 9.5px/1 ui-monospace,Menlo,monospace;color:#fff;background:#2f6fb5;' +
      'box-shadow:0 0 0 2px #fff,0 2px 5px #18202e40;transition:transform .12s;' +
      'pointer-events:auto;cursor:pointer;user-select:none}' +
      '.b:hover{transform:scale(1.16)}' +
      '.b.key{background:#b3382c}' +
      '.b.on{background:#9a6a14;box-shadow:0 0 0 2px #fff,0 0 0 4px #d9a53f66}' +
      '.ring{position:fixed;border:2px solid #9a6a14;border-radius:7px;background:#d9a53f14;pointer-events:none}' +
      '</style><div class="layer"></div>';
    layer = root.querySelector('.layer');
    layer.addEventListener('click', function (e) {
      var pid = e.target && e.target.getAttribute && e.target.getAttribute('data-for');
      if (!pid) return;
      e.preventDefault();
      e.stopPropagation();
      post('select', { pid: pid });
    });
    document.documentElement.appendChild(host);
  }

  function render() {
    scheduled = false;
    if (pendingClick) {
      var pc = pendingClick;
      if (Date.now() > pc.until) pendingClick = null;
      else if (clickFor(pc.pid)) { pendingClick = null; return; }
    }
    ensureLayer();
    var vw = window.innerWidth, vh = window.innerHeight;
    var html = '';
    var items = [];
    // Selection frame: the focused anchor when it shows, else the smallest showing element of the selected feature.
    var box = null, boxFocused = false;
    // Single DOM scan: group known data-pid elements (including row-keyed "<pid>.<rowKey>") and collect unknown ids.
    var byPid = Object.create(null);
    var unknown = [];
    document.querySelectorAll('[data-pid]').forEach(function (el) {
      var p = el.getAttribute('data-pid');
      if (!p) return;
      var matched = resolveKnownPid(p);
      if (matched) {
        (byPid[matched] || (byPid[matched] = [])).push(el);
      } else if (unknown.indexOf(p) < 0) {
        unknown.push(p);
      }
    });
    anchors.forEach(function (a) {
      var els = byPid[a.pid] ? byPid[a.pid].slice() : [];
      var byId = document.getElementById(idForm(a.pid));
      if (byId && els.indexOf(byId) < 0) els.push(byId);
      var el = null;
      for (var i = 0; i < els.length; i++) { if (visible(els[i])) { el = els[i]; break; } }
      items.push({ pid: a.pid, present: els.length > 0, visible: !!el, count: els.length });
      if (!show || !el) return;
      var r = el.getBoundingClientRect();
      // Present but scrolled out of view: no badge (status still says present).
      if (r.bottom < 0 || r.right < 0 || r.top > vh || r.left > vw) return;
      // Covered by something else (a drawer or dialog on top): no badge either.
      var cx = Math.min(Math.max(r.left + r.width / 2, 0), vw - 1);
      var cy = Math.min(Math.max(r.top + r.height / 2, 0), vh - 1);
      var hit = document.elementFromPoint(cx, cy);
      if (hit && hit !== el && !el.contains(hit) && !hit.contains(el) && hit !== host) return;
      var cls = 'b';
      if (a.key) cls += ' key';
      if (focusSpec && a.spec === focusSpec) cls += ' on';
      // Unstyled marker of the focused anchor (the one the frame goes to when it shows), for tests and tools.
      if (focusPid === a.pid) cls += ' f';
      // No title tooltip: all text stays in the shell, outside the app page. Pin sits on the top-right corner.
      html += '<span class="' + cls + '" data-for="' + escapeAttr(a.pid) + '" style="left:' +
        Math.round(Math.min(Math.max(r.right - 24, 2), vw - 60)) + 'px;top:' + Math.round(Math.max(2, r.top - 8)) + 'px">' +
        escapeAttr(a.spec || '') + '</span>';
      if (focusPid === a.pid) { box = r; boxFocused = true; }
      else if (!boxFocused && focusSpec && a.spec === focusSpec &&
               (!box || r.width * r.height < box.width * box.height)) box = r;
    });
    if (box) {
      html = '<div class="ring" style="left:' + Math.round(box.left - 4) + 'px;top:' + Math.round(box.top - 4) +
        'px;width:' + Math.round(box.width + 8) + 'px;height:' + Math.round(box.height + 8) + 'px"></div>' + html;
    }
    // Rewrite only on change, so a click is not lost between mousedown and mouseup.
    if (html !== lastHtml) { layer.innerHTML = html; lastHtml = html; }

    var report = JSON.stringify([items, unknown, location.href]);
    if (report !== lastReport) {
      lastReport = report;
      post('status', { items: items, unknown: unknown });
    }
  }

  function escapeAttr(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // Device emulation only (no content): the shell hides page scrollbars when it draws a phone frame.
  function setScrollbars(visible) {
    var el = document.getElementById('review-desk-no-scrollbars');
    if (visible) { if (el) el.remove(); return; }
    if (el) return;
    el = document.createElement('style');
    el.id = 'review-desk-no-scrollbars';
    el.textContent = '*{scrollbar-width:none!important}*::-webkit-scrollbar{display:none!important}';
    (document.head || document.documentElement).appendChild(el);
  }

  function clickFor(pid) {
    var els = find(pid).filter(visible);
    if (!els.length || !els[0].click) return false;
    quietUntil = Date.now() + 800;
    els[0].click();
    schedule();
    return true;
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(render);
  }

  window.addEventListener('message', function (e) {
    if (e.source !== window.parent) return;
    if (accepted.indexOf(e.origin) < 0) return;
    var d = e.data;
    if (!d || d.source !== IN) return;
    shellOrigin = e.origin;
    if (d.type === 'config' || d.type === 'device') setScrollbars(!d.hideScrollbars);
    if (d.type === 'config') {
      anchors = Array.isArray(d.anchors) ? d.anchors : [];
      rebuildIndex();
      show = d.show !== false;
      focusSpec = d.focusSpec || null;
      focusPid = d.focusPid || null;
      lastReport = '';
      lastHtml = '';
      schedule();
    } else if (d.type === 'cancel_nav') {
      pendingClick = null;
    } else if (d.type === 'focus') {
      focusSpec = d.spec || null;
      focusPid = d.pid || null;
      if (focusPid && d.scroll !== false) {
        var els = find(focusPid);
        var el = els.filter(visible)[0];
        if (el && el.scrollIntoView) el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'smooth' });
      }
      schedule();
    } else if (d.type === 'show') {
      show = !!d.show;
      schedule();
    } else if (d.type === 'navigate') {
      pendingClick = null;
      if (d.clickPid && knownPids[String(d.clickPid)] && clickFor(String(d.clickPid))) return;
      var before = location.href;
      var targetRoute = typeof d.route === 'string' ? d.route.trim() : '';
      if (targetRoute.charAt(0) === '#') {
        if (location.hash !== targetRoute) location.hash = targetRoute;
        schedule();
      } else if (targetRoute.charAt(0) === '/' && targetRoute.charAt(1) !== '/' && targetRoute.charAt(1) !== '\\') {
        try {
          var resolved = new URL(targetRoute, location.origin);
          if (resolved.origin === location.origin && resolved.href !== location.href) {
            location.assign(resolved.href);
          }
        } catch (err) { /* ignore malformed route */ }
      }
      // The route left us where we were (tabs of one screen share its URL): click the tab once it is drawn.
      if (d.clickPid && knownPids[String(d.clickPid)] && location.href === before) {
        pendingClick = { pid: String(d.clickPid), until: Date.now() + 10000 };
        schedule();
      }
    } else if (d.type === 'click_pid' && d.pid && knownPids[String(d.pid)]) {
      clickFor(String(d.pid));
    } else if (d.type === 'switch_company') {
      var cid = String(d.companyId || '');
      if ((location.hostname === 'localhost' || location.hostname === '127.0.0.1') && /^\d+$/.test(cid)) {
        fetch('/ajax/local-dev/company-login?companyId=' + encodeURIComponent(cid), { credentials: 'include' })
          .then(function (r) { if (r.ok) location.reload(); })
          .catch(function () { /* ignore when local-dev login is unavailable */ });
      }
    }
  });

  document.addEventListener('click', onInteract, true);
  document.addEventListener('focusin', onInteract, true);

  window.addEventListener('scroll', schedule, true);
  window.addEventListener('resize', schedule);
  new MutationObserver(function (records) {
    // Ignore changes the overlay makes to its own layer.
    for (var i = 0; i < records.length; i++) {
      if (records[i].target !== host && !(host && host.contains(records[i].target))) { schedule(); return; }
    }
  }).observe(document.documentElement, { subtree: true, childList: true, attributes: true, characterData: true });
  // Transitions and animations do not always mutate the DOM.
  setInterval(schedule, 800);
  // SPA route changes.
  // The page moved on its own: a waiting navigation click no longer applies.
  window.addEventListener('hashchange', function () { pendingClick = null; schedule(); });
  window.addEventListener('popstate', function () { pendingClick = null; schedule(); });

  // Tell the shell when this page goes away (navigation, reload), so it does not
  // keep showing this page's anchor states.
  window.addEventListener('pagehide', function () { post('bye', {}); });

  post('ready', {});
})();
