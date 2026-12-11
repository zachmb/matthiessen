/* Shared helpers. Everything that comes from the server is put on the page with textContent
   (via el() and text nodes). Nothing here or in the page scripts uses innerHTML. */
(function () {
  'use strict';
  var SVG = 'http://www.w3.org/2000/svg';
  var A = { me: null, csrf: null };

  // el('td', {class: 'num'}, 'text' | node | [nodes...])
  A.el = function (tag, attrs, kids) {
    var node = document.createElement(tag), k;
    for (k in (attrs || {})) { if (attrs[k] !== null && attrs[k] !== undefined && attrs[k] !== false) node.setAttribute(k, attrs[k]); }
    A.add(node, kids);
    return node;
  };
  A.add = function (node, kids) {
    if (kids === null || kids === undefined) return node;
    if (!Array.isArray(kids)) kids = [kids];
    kids.forEach(function (kid) {
      if (kid === null || kid === undefined) return;
      node.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    });
    return node;
  };
  A.clear = function (node) { while (node.firstChild) node.removeChild(node.firstChild); return node; };
  A.set = function (node, kids) { return A.add(A.clear(node), kids); };
  A.$ = function (id) { return document.getElementById(id); };

  A.api = function (method, path, body) {
    var opts = { method: method, credentials: 'same-origin', headers: { 'Accept': 'application/json' } };
    if (method === 'POST') {
      opts.headers['Content-Type'] = 'application/json';
      opts.headers['X-CSRF-Token'] = A.csrf || '';
      opts.body = JSON.stringify(body || {});
    }
    return fetch(path, opts).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (res.ok) return data;
        if (res.status === 401 && !A.publicPage) { window.location.href = '/login'; }
        var err = new Error(data.error || ('request failed (' + res.status + ')'));
        err.status = res.status;
        throw err;
      });
    });
  };

  // Load who is logged in and the CSRF token, then draw the nav bar.
  A.init = function (publicPage) {
    A.publicPage = !!publicPage;
    return A.api('GET', '/api/me').then(function (d) {
      A.me = d.user; A.csrf = d.csrf;
      nav();
      return d.user;
    });
  };

  function nav() {
    var items = [A.el('a', { href: '/' }, 'The Arena')];
    if (A.me) {
      items.push(A.el('a', { href: '/challenges' }, 'Challenges'), A.el('a', { href: '/leaderboard' }, 'Leaderboard'),
        A.el('a', { href: '/results' }, 'My Results'));
      if (A.me.admin) items.push(A.el('a', { href: '/admin' }, 'Admin'));
      var out = A.el('button', { type: 'button', 'class': 'link' }, 'Log out');
      out.addEventListener('click', function () {
        A.api('POST', '/api/logout').then(function () { window.location.href = '/'; }, function () { window.location.href = '/'; });
      });
      items.push(out);
    } else {
      items.push(A.el('a', { href: '/signup' }, 'Sign Up'), A.el('a', { href: '/login' }, 'Log In'));
    }
    var bar = A.clear(A.$('nav'));
    bar.appendChild(document.createTextNode('[ '));
    items.forEach(function (item, i) { if (i) bar.appendChild(document.createTextNode(' | ')); bar.appendChild(item); });
    bar.appendChild(document.createTextNode(' ]'));
    if (A.me) A.add(bar, [A.el('br'), A.el('span', { 'class': 'small' }, 'Logged in as ' + A.me.display_name)]);
  }

  // ---- formatting ----
  A.money = function (x, dp) {
    if (x === null || x === undefined) return '-';
    var s = Math.abs(x).toLocaleString('en-US', { minimumFractionDigits: dp === undefined ? 2 : dp, maximumFractionDigits: dp === undefined ? 2 : dp });
    return (x < 0 ? '-$' : '$') + s;
  };
  A.pct = function (x, dp) { return (x === null || x === undefined) ? '-' : (x * 100).toFixed(dp === undefined ? 2 : dp) + '%'; };
  A.num = function (x, dp) { return (x === null || x === undefined) ? '-' : Number(x).toFixed(dp === undefined ? 2 : dp); };
  A.signClass = function (x) { return x > 0 ? 'up' : (x < 0 ? 'down' : ''); };
  A.when = function (ts) {
    return new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  };
  A.span = function (secs) {
    secs = Math.max(0, Math.round(secs));
    var h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60), s = secs % 60;
    if (secs >= 86400) return Math.floor(secs / 86400) + 'd ' + (h % 24) + 'h';
    if (h) return h + 'h ' + m + 'm';
    return m ? m + 'm ' + (s < 10 ? '0' : '') + s + 's' : s + 's';
  };
  A.stock = function (sym) { return sym === 'INDEX' ? 'Index' : 'Stock ' + sym; };

  // table(['Name', {t: 'Return', num: true}], rows) where each row is an array of cells:
  // a string/number, a Node, or {v: ..., cls: 'num up'}. A row array may carry .rowClass.
  A.table = function (heads, rows, empty) {
    var t = A.el('table', { 'class': 'data' });
    var hr = A.el('tr');
    heads.forEach(function (h) { hr.appendChild(A.el('th', { 'class': h && h.num ? 'num' : null }, h && h.t !== undefined ? h.t : h)); });
    t.appendChild(hr);
    rows.forEach(function (row) {
      var tr = A.el('tr', { 'class': row.rowClass || null });
      row.forEach(function (cell, i) {
        var isObj = cell && typeof cell === 'object' && !(cell instanceof Node) && !Array.isArray(cell);
        var cls = isObj ? cell.cls : (heads[i] && heads[i].num ? 'num' : null);
        tr.appendChild(A.el('td', { 'class': cls || null }, isObj ? cell.v : cell));
      });
      t.appendChild(tr);
    });
    if (!rows.length) t.appendChild(A.el('tr', null, A.el('td', { colspan: heads.length }, empty || 'Nothing yet.')));
    return t;
  };

  // ---- charts (SVG built with DOM calls; no markup strings) ----
  A.svg = function (tag, attrs) {
    var node = document.createElementNS(SVG, tag), k;
    for (k in (attrs || {})) node.setAttribute(k, attrs[k]);
    return node;
  };
  // Line chart of `values` in a w x h box. `span` is how many points the full x axis holds,
  // so a chart fills from the left as the days arrive.
  A.line = function (values, w, h, span, cls) {
    var svg = A.svg('svg', { viewBox: '0 0 ' + w + ' ' + h, preserveAspectRatio: 'none', 'class': cls || '', role: 'img' });
    if (!values.length) return svg;
    var lo = Math.min.apply(null, values), hi = Math.max.apply(null, values), pad = 3;
    if (hi === lo) { hi += 1; lo -= 1; }
    var n = Math.max(span || values.length, 2), pts = [];
    values.forEach(function (v, i) {
      pts.push((pad + (w - 2 * pad) * i / (n - 1)).toFixed(1) + ',' + (pad + (h - 2 * pad) * (1 - (v - lo) / (hi - lo))).toFixed(1));
    });
    var base = pad + (h - 2 * pad) * (1 - (values[0] - lo) / (hi - lo));
    svg.appendChild(A.svg('line', { x1: 0, x2: w, y1: base.toFixed(1), y2: base.toFixed(1), stroke: '#999', 'stroke-width': 1,
      'stroke-dasharray': '3,3', 'vector-effect': 'non-scaling-stroke' }));
    svg.appendChild(A.svg('polyline', { points: pts.join(' '), fill: 'none',
      stroke: values[values.length - 1] >= values[0] ? '#006400' : '#b00000', 'stroke-width': 1.5, 'vector-effect': 'non-scaling-stroke' }));
    return svg;
  };

  A.param = function (name) { return new URLSearchParams(window.location.search).get(name); };
  A.msg = function (node, text, ok) { node.className = 'msg ' + (ok ? 'ok' : 'err'); node.textContent = text || ''; };

  window.Arena = A;
})();
