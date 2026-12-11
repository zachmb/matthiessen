(function () {
  'use strict';
  var A = window.Arena;
  var cid = parseInt(A.param('c'), 10);
  var bars = {};            // symbol -> array of [open, high, low, close]
  var have = -1;            // newest bar index held locally
  var state = null, skew = 0, selected = null, fetching = false, built = false, pollMs = 1000;

  function closes(sym) { return (bars[sym] || []).map(function (b) { return b[3]; }); }

  function buildCharts(ch) {
    var box = A.clear(A.$('charts')), sel = A.clear(A.$('symbol'));
    ch.symbols.concat([ch.index_symbol]).forEach(function (sym) {
      var isIndex = sym === ch.index_symbol;
      var card = A.el(isIndex ? 'div' : 'button', { 'class': 'chart' + (isIndex ? ' index' : ''), id: 'chart-' + sym, type: isIndex ? null : 'button' },
        [A.el('div', { 'class': 'head' }, [A.el('b', null, A.stock(sym)), A.el('span', { id: 'px-' + sym }, '-')]), A.el('div', { id: 'svg-' + sym })]);
      if (!isIndex) {
        card.addEventListener('click', function () { pick(sym); });
        sel.appendChild(A.el('option', { value: sym }, A.stock(sym)));
      }
      box.appendChild(card);
    });
    sel.addEventListener('change', function () { pick(sel.value); });
    pick(ch.symbols[0]);
    built = true;
  }

  function pick(sym) {
    selected = sym;
    A.$('symbol').value = sym;
    Array.prototype.forEach.call(document.querySelectorAll('.chart'), function (c) { c.classList.toggle('sel', c.id === 'chart-' + sym); });
    estimate();
  }

  function drawCharts(ch) {
    ch.symbols.concat([ch.index_symbol]).forEach(function (sym) {
      var v = closes(sym);
      if (!v.length) return;
      var last = v[v.length - 1], chg = last / v[0] - 1;
      A.set(A.$('px-' + sym), [last.toFixed(2) + ' ', A.el('span', { 'class': A.signClass(chg) }, (chg >= 0 ? '+' : '') + A.pct(chg, 1))]);
      A.set(A.$('svg-' + sym), A.line(v, 300, 96, ch.days));
    });
  }

  function estimate() {
    if (!state || !state.prices || !selected) return;
    var px = state.prices[selected], qty = parseInt(A.$('qty').value, 10) || 0;
    A.$('last').textContent = px ? 'last ' + px.toFixed(2) : '';
    if (A.$('type').value === 'limit' && parseFloat(A.$('limit_price').value) > 0) px = parseFloat(A.$('limit_price').value);
    A.$('estimate').textContent = px && qty ? A.money(px * qty, 0) + ' of stock' : '-';
  }

  function drawClock(ch) {
    var now = Date.now() / 1000 + skew, text;
    if (ch.status === 'upcoming') text = ['Starts in ', A.el('b', null, A.span(ch.start_ts - now)), ' (' + A.when(ch.start_ts) + ').'];
    else if (ch.status === 'ended') text = ['This challenge has ended. See the ', A.el('a', { href: '/leaderboard?c=' + cid }, 'final standings'), '.'];
    else if (ch.index >= ch.days - 1) text = ['Day ' + ch.days + ' of ' + ch.days + '. Final bell in ', A.el('b', null, A.span(ch.next_bar_at - now)), '.'];
    else text = ['Day ' + (ch.index + 1) + ' of ' + ch.days + '. Next day in ', A.el('b', null, A.span(ch.next_bar_at - now)), '.'];
    A.set(A.$('clock'), text);
  }

  function drawAccount(ch, a) {
    A.set(A.$('summary'), [
      A.el('tr', null, ['Equity', 'Cash', 'Profit / loss', 'Return', 'Gross exposure', 'Leverage'].map(function (h) { return A.el('th', { 'class': 'num' }, h); })),
      A.el('tr', null, [
        A.el('td', { 'class': 'num' }, A.money(a.equity)), A.el('td', { 'class': 'num' }, A.money(a.cash)),
        A.el('td', { 'class': 'num ' + A.signClass(a.pnl) }, A.money(a.pnl)), A.el('td', { 'class': 'num ' + A.signClass(a.ret) }, A.pct(a.ret)),
        A.el('td', { 'class': 'num' }, A.money(a.gross, 0)), A.el('td', { 'class': 'num' }, a.leverage.toFixed(2) + 'x of ' + ch.max_leverage + 'x')])
    ]);
    A.set(A.$('positions'), A.table(['Stock', { t: 'Shares', num: true }, { t: 'Avg cost', num: true }, { t: 'Last', num: true }, { t: 'Value', num: true }, { t: 'Unrealized', num: true }],
      a.positions.map(function (p) {
        return [A.stock(p.symbol), p.qty, p.avg_cost.toFixed(2), p.last.toFixed(2), A.money(p.value, 0), { v: A.money(p.unrealized), cls: 'num ' + A.signClass(p.unrealized) }];
      }), 'No positions.' + (a.liquidated ? ' Your account was liquidated by a margin call.' : '')));
    A.set(A.$('orders'), A.table(['#', 'Order', 'Status', ''], a.orders.map(function (o) {
      var what = (o.side === 'buy' ? 'Buy ' : 'Sell ') + o.qty + ' ' + A.stock(o.symbol) + (o.type === 'limit' ? ' at ' + o.limit_price.toFixed(2) + ' limit' : ' at market');
      var status = o.status === 'open' ? 'open since day ' + (o.placed_index + 1) : o.status + (o.done_index !== null ? ' day ' + (o.done_index + 1) : '') + (o.status === 'rejected' && o.reason ? ': ' + o.reason : '');
      var act = null;
      if (o.status === 'open') {
        act = A.el('button', { type: 'button' }, 'Cancel');
        act.addEventListener('click', function () {
          act.disabled = true;
          A.api('POST', '/api/challenges/' + cid + '/orders/' + o.id + '/cancel').then(poll, function (err) { A.msg(A.$('msg'), err.message); });
        });
      }
      return [o.id, what, { v: status, cls: o.status === 'rejected' ? 'wrap down' : '' }, act];
    }), 'No orders yet.'));
    A.set(A.$('fills'), A.table(['Day', 'Trade', { t: 'Price', num: true }, { t: 'Commission', num: true }, ''], a.fills.map(function (f) {
      return [f.idx + 1, (f.side === 'buy' ? 'Bought ' : 'Sold ') + f.qty + ' ' + A.stock(f.symbol), f.price.toFixed(4), A.money(f.commission), f.kind === 'liquidation' ? 'margin call' : ''];
    }), 'No fills yet. A market order fills at the next day\'s open.'));
  }

  function fetchBars(ch) {
    if (fetching || ch.index < 0 || ch.index <= have) return Promise.resolve();
    fetching = true;
    return A.api('GET', '/api/challenges/' + cid + '/bars?from=' + (have + 1)).then(function (d) {
      Object.keys(d.bars).forEach(function (sym) { bars[sym] = (bars[sym] || []).slice(0, d.from).concat(d.bars[sym]); });
      have = d.index;
      fetching = false;
      drawCharts(ch);
    }, function () { fetching = false; });
  }

  function poll() {
    return A.api('GET', '/api/challenges/' + cid + '/state').then(function (d) {
      state = d;
      var ch = d.challenge;
      skew = d.server_now - Date.now() / 1000;
      pollMs = Math.max(500, Math.min(3000, ch.seconds_per_day * 500));
      A.$('title').textContent = ch.name;
      document.title = ch.name + ' - The Arena';
      A.$('lblink').href = '/leaderboard?c=' + cid;
      A.$('terms').textContent = 'Market orders fill at the next day\'s open. Each trade pays ' + ch.half_spread_bps + ' bps of spread and ' +
        ch.commission_bps + ' bps commission. Limits: ' + ch.max_leverage + 'x gross leverage, ' + (ch.max_position * 100) + '% of equity per stock, 100,000 shares per order.';
      drawClock(ch);
      if (!d.account) {
        A.$('desk').classList.add('hidden');
        A.$('joinbox').classList.toggle('hidden', ch.status === 'ended');
        A.$('jointext').textContent = 'You get ' + A.money(ch.starting_cash, 0) + ' of pretend money for this challenge: ' + ch.days +
          ' trading days, one every ' + ch.seconds_per_day + ' seconds.' + (ch.description ? ' ' + ch.description : '');
        return;
      }
      A.$('joinbox').classList.add('hidden');
      A.$('desk').classList.remove('hidden');
      if (!built) buildCharts(ch);
      A.$('send').disabled = ch.status !== 'live' || ch.index >= ch.days - 1;
      drawAccount(ch, d.account);
      estimate();
      return fetchBars(ch);
    }, function (err) {
      if (err.status === 404) { A.$('title').textContent = 'No such challenge'; pollMs = 60000; }
    });
  }

  function loop() { poll().then(function () { setTimeout(loop, pollMs); }, function () { setTimeout(loop, 3000); }); }

  A.init().then(function () {
    if (!cid) { window.location.href = '/challenges'; return; }
    A.$('join').addEventListener('click', function () {
      A.api('POST', '/api/challenges/' + cid + '/join').then(poll, function (err) { A.$('jointext').textContent = err.message; });
    });
    A.$('type').addEventListener('change', function () {
      var limit = A.$('type').value === 'limit';
      A.$('limitrow').classList.toggle('hidden', !limit);
      if (limit && state && state.prices && !A.$('limit_price').value) A.$('limit_price').value = state.prices[selected].toFixed(2);
      estimate();
    });
    A.$('qty').addEventListener('input', estimate);
    A.$('limit_price').addEventListener('input', estimate);
    A.$('ticket').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var type = A.$('type').value;
      var body = { symbol: A.$('symbol').value, side: document.querySelector('input[name=side]:checked').value,
        qty: parseInt(A.$('qty').value, 10), type: type };
      if (type === 'limit') body.limit_price = parseFloat(A.$('limit_price').value);
      A.$('send').disabled = true;
      A.api('POST', '/api/challenges/' + cid + '/orders', body).then(function (d) {
        A.msg(A.$('msg'), 'Order ' + d.order.id + ' accepted. ' + (type === 'market' ? 'It fills at the next day\'s open.' : 'It is working.'), true);
        return poll();
      }, function (err) { A.$('send').disabled = false; A.msg(A.$('msg'), err.message); });
    });
    setInterval(function () { if (state) drawClock(state.challenge); }, 250);
    loop();
  });
})();
