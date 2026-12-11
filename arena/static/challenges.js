(function () {
  'use strict';
  var A = window.Arena;
  function draw(d) {
    var skew = d.server_now - Date.now() / 1000;
    var rows = d.challenges.map(function (c) {
      var now = Date.now() / 1000 + skew, when;
      if (c.status === 'upcoming') when = 'Starts in ' + A.span(c.start_ts - now);
      else if (c.status === 'live') when = 'Live: day ' + (c.index + 1) + ' of ' + c.days + ', ' + A.span(c.end_ts - now) + ' left';
      else when = 'Ended';
      var links = [A.el('a', { href: '/trade?c=' + c.id }, c.status === 'ended' ? 'review' : (c.joined ? 'trade' : 'join')), ' | ',
        A.el('a', { href: '/leaderboard?c=' + c.id }, c.status === 'ended' ? 'final standings' : 'leaderboard')];
      return [A.el('b', null, c.name), when, A.when(c.start_ts), c.days + ' days in ' + A.span(c.days * c.seconds_per_day),
        { v: c.players, cls: 'num' }, { v: c.description || '-', cls: 'wrap' }, links];
    });
    A.set(A.$('list'), A.el('div', { 'class': 'scroll' },
      A.table(['Challenge', 'Status', 'Start', 'Length', { t: 'Players', num: true }, 'Notes', ''], rows, 'No challenges have been scheduled yet. Check back soon.')));
  }
  function load() { A.api('GET', '/api/challenges').then(draw, function () {}); }
  A.init().then(function () { load(); setInterval(load, 5000); });
})();
