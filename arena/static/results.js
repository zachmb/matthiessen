(function () {
  'use strict';
  var A = window.Arena;
  function draw(d) {
    var rows = d.results.map(function (r) {
      var ch = r.challenge;
      return [A.el('a', { href: '/leaderboard?c=' + ch.id }, ch.name), ch.status,
        r.rank === null ? (r.note || '-') : r.rank + ' of ' + r.players, A.num(r.sharpe), r.psr === null ? '-' : A.pct(r.psr, 0),
        { v: A.pct(r.ret), cls: 'num ' + A.signClass(r.ret) }, A.pct(r.max_drawdown), r.trades, A.money(r.equity, 0),
        A.line(r.curve, 120, 24, r.curve.length, 'spark')];
    });
    A.set(A.$('results'), A.el('div', { 'class': 'scroll' }, A.table(['Challenge', 'Status', 'Skill rank', { t: 'Sharpe', num: true }, { t: 'PSR', num: true },
      { t: 'Return', num: true }, { t: 'Max drawdown', num: true }, { t: 'Trades', num: true }, { t: 'Equity', num: true }, 'Equity curve'], rows,
      'You have not joined a challenge yet.')));
  }
  function load() { A.api('GET', '/api/results').then(draw, function () {}); }
  A.init().then(function () { load(); setInterval(load, 5000); });
})();
