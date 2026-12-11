(function () {
  'use strict';
  var A = window.Arena;
  var cid = parseInt(A.param('c'), 10) || null, skew = 0, last = null;

  function draw(d) {
    last = d;
    var ch = d.challenge, heads = [{ t: 'Rank', num: true }, 'Player', { t: 'Sharpe', num: true }, { t: 'PSR', num: true }, { t: 'Return', num: true },
      { t: 'Max drawdown', num: true }, { t: 'Trades', num: true }, { t: 'Days in market', num: true }];
    if (d.ended) heads.push({ t: 'Final equity', num: true }, 'Equity curve', 'Final positions');
    var rows = d.rows.map(function (r) {
      var row = [r.rank === null ? '-' : r.rank, r.name + (r.you ? ' (you)' : '') + (r.note ? ' [' + r.note + ']' : '') + (r.liquidated ? ' [margin call]' : ''),
        A.num(r.sharpe), r.psr === null ? '-' : A.pct(r.psr, 0), { v: A.pct(r.ret), cls: 'num ' + A.signClass(r.ret) }, A.pct(r.max_drawdown), r.trades, r.active_days];
      if (d.ended) {
        row.push(A.money(r.equity, 0), A.line(r.curve, 120, 24, r.curve.length, 'spark'),
          r.positions.length ? r.positions.map(function (p) { return p.symbol + ' ' + p.qty; }).join(', ') : 'flat');
      }
      if (r.you) row.rowClass = 'you';
      return row;
    });
    A.set(A.$('board'), A.table(heads, rows, 'Nobody has joined this challenge yet.'));
    A.$('legend').textContent = 'Ranked by Sharpe ratio among players with at least ' + ch.min_trades + ' trades and ' + ch.min_active_days +
      ' days holding a position. Everyone else is listed below, unranked.' + (d.ended ? '' : ' Positions stay hidden until the challenge ends.');
    clock();
    A.$('reveal').classList.toggle('hidden', !d.reveal);
    if (d.reveal) {
      A.$('revealintro').textContent = d.reveal.market.text + ' ' + d.reveal.index + ' Stock ' + d.reveal.pair.follow + ' and Stock ' + d.reveal.pair.lead +
        ' were a cointegrated pair with hedge ratio ' + d.reveal.pair.hedge_ratio + '. (Seed ' + d.reveal.seed + '.)';
      A.set(A.$('revealtable'), A.table(['Stock', 'Process', { t: 'Market beta', num: true }, 'What it was', 'Parameters'], d.reveal.stocks.map(function (s) {
        var params = Object.keys(s.params).filter(function (k) { return typeof s.params[k] !== 'object'; }).map(function (k) { return k.replace(/_/g, ' ') + ' ' + s.params[k]; }).join('; ');
        return [A.stock(s.symbol), s.process.replace(/_/g, ' '), s.market_beta, { v: s.text, cls: 'wrap' }, { v: params, cls: 'wrap' }];
      })));
    }
  }

  function clock() {
    if (!last) return;
    var ch = last.challenge, now = Date.now() / 1000 + skew;
    var text = ch.status === 'upcoming' ? 'Starts in ' + A.span(ch.start_ts - now) + '.'
      : ch.status === 'live' ? 'Live: day ' + (ch.index + 1) + ' of ' + ch.days + ', ' + A.span(ch.end_ts - now) + ' left.'
      : 'Final standings.';
    A.set(A.$('clock'), [text + ' ', A.el('a', { href: '/trade?c=' + ch.id }, ch.status === 'ended' ? 'Review your account' : 'Go to the trading screen')]);
  }

  function load() {
    if (!cid) return;
    A.api('GET', '/api/challenges/' + cid + '/leaderboard').then(draw, function (err) { A.set(A.$('board'), A.el('p', null, err.message)); });
  }

  A.init().then(function () {
    return A.api('GET', '/api/challenges');
  }).then(function (d) {
    skew = d.server_now - Date.now() / 1000;
    var pick = A.$('pick');
    if (!d.challenges.length) { A.set(A.$('board'), A.el('p', null, 'No challenges yet.')); return; }
    if (!cid) cid = (d.challenges.filter(function (c) { return c.status === 'live'; })[0] || d.challenges[0]).id;
    d.challenges.forEach(function (c) { pick.appendChild(A.el('option', { value: c.id }, c.name + ' (' + c.status + ')')); });
    pick.value = cid;
    pick.addEventListener('change', function () { window.location.href = '/leaderboard?c=' + pick.value; });
    load();
    setInterval(function () { if (last && !last.ended) load(); }, 4000);
    setInterval(clock, 1000);
  });
})();
