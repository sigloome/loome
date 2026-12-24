/* Orca host bridge for loome Workbench pages.
   Outside Orca (!window.orca?.plugin): 100% no-op.
   Inside Orca: syncs theme class (html.dark / html.light), proxies workbench fetch() calls
   through orca.plugin.request('wb.fetch', ...), and opens external http(s) links via orca.shell. */
(function () {
  'use strict';
  const orca = window.orca;
  if (!orca || !orca.plugin) return;

  function applyTheme(scheme) {
    if (scheme !== 'dark' && scheme !== 'light') return;
    const root = document.documentElement;
    root.classList.toggle('dark', scheme === 'dark');
    root.classList.toggle('light', scheme === 'light');
    root.setAttribute('data-theme', scheme);
  }

  if (typeof orca.on === 'function') {
    orca.on('theme', function (t) {
      if (t && t.colorScheme) applyTheme(t.colorScheme);
    });
  }

  function toWorkbenchPath(raw) {
    if (typeof raw !== 'string') return null;
    if (/^(?:https?:)?\/\//i.test(raw) && !raw.startsWith(location.origin)) return null;
    const clean = raw.split('#')[0];
    const qIdx = clean.indexOf('?');
    const pathPart = qIdx >= 0 ? clean.slice(0, qIdx) : clean;
    const search = qIdx >= 0 ? clean.slice(qIdx) : '';
    if (pathPart === 'data.json' || pathPart.endsWith('/data.json')) return '/data.json' + search;
    const apiIdx = pathPart.indexOf('/api/');
    if (apiIdx >= 0) return pathPart.slice(apiIdx) + search;
    if (pathPart.startsWith('api/')) return '/' + pathPart + search;
    return null;
  }

  const origFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const rawUrl = typeof input === 'string' ? input : (input && input.url) || '';
    const wbPath = toWorkbenchPath(rawUrl);
    if (!wbPath) return origFetch(input, init);

    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    const hdrObj = {};
    const srcHeaders = (init && init.headers) || (input && input.headers);
    if (srcHeaders) {
      const putHdr = function (v, k) {
        if (k != null && v != null) hdrObj[String(k)] = String(v);
      };
      if (typeof srcHeaders.forEach === 'function') {
        srcHeaders.forEach(putHdr);
      } else if (Array.isArray(srcHeaders)) {
        for (const pair of srcHeaders) {
          if (Array.isArray(pair) && pair.length >= 2) putHdr(pair[1], pair[0]);
        }
      } else if (typeof srcHeaders === 'object') {
        for (const k of Object.keys(srcHeaders)) putHdr(srcHeaders[k], k);
      }
    }
    let body = init && init.body;
    if (body != null && typeof body !== 'string') {
      body = String(body);
    }

    const reqPayload = {
      url: wbPath,
      method: method,
      headers: hdrObj
    };
    if (body != null) {
      reqPayload.body = body;
    }

    try {
      const res = await orca.plugin.request('wb.fetch', reqPayload);
      if (!res || typeof res !== 'object') {
        throw new Error('wb.fetch returned invalid response');
      }
      const status = Number(res.status) || 200;
      const cleanHeaders = {};
      if (res.headers && typeof res.headers === 'object') {
        const skip = new Set([
          'connection',
          'keep-alive',
          'proxy-authenticate',
          'proxy-authorization',
          'te',
          'trailer',
          'transfer-encoding',
          'upgrade',
          'content-length',
          'content-encoding'
        ]);
        for (const k of Object.keys(res.headers)) {
          const v = res.headers[k];
          if (v != null && !skip.has(k.toLowerCase())) {
            cleanHeaders[k] = String(v);
          }
        }
      }
      const isNullBody = status === 204 || status === 205 || status === 304;
      let resBody = isNullBody ? null : (res.body != null ? String(res.body) : '');
      if (!isNullBody && (res.chunkId != null || res.chunkCount != null)) {
        if (typeof res.chunkId !== 'string' || !res.chunkId) {
          throw new Error('wb.fetch returned invalid chunkId');
        }
        if (!Number.isInteger(res.chunkCount) || res.chunkCount <= 1 || res.chunkCount > 1024) {
          throw new Error('wb.fetch returned invalid chunkCount: ' + String(res.chunkCount));
        }
        const parts = [resBody];
        for (let idx = 1; idx < res.chunkCount; idx++) {
          const part = await orca.plugin.request('wb.fetch.chunk', {
            chunkId: res.chunkId,
            index: idx
          });
          if (!part || typeof part.chunk !== 'string') {
            throw new Error('wb.fetch.chunk returned invalid chunk');
          }
          parts.push(part.chunk);
        }
        resBody = parts.join('');
      }
      return new Response(resBody, {
        status: status,
        headers: cleanHeaders
      });
    } catch (err) {
      console.error('[wb-bridge]', method, wbPath, err);
      throw err;
    }
  };

  if (orca.shell && typeof orca.shell.openExternal === 'function') {
    document.addEventListener('click', function (ev) {
      const a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
      if (!a) return;
      const href = a.getAttribute('href') || '';
      if (/^https?:\/\//i.test(href)) {
        ev.preventDefault();
        orca.shell.openExternal(href);
      }
    });
  }
})();
