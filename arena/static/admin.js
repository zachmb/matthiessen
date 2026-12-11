(function () {
  'use strict';
  var A = window.Arena;
  var shown = null;

  function say(text, ok) { A.msg(A.$('msg'), text, ok); }
  function post(path, body) { return A.api('POST', path, body).then(function (d) { load(); return d; }, function (err) { say(err.message); throw err; }); }

  function draw(d) {
    A.set(A.$('challenges'), A.table(['#', 'Name', 'Status', 'Start', 'Length', ''], d.challenges.map(function (c) {
      var view = A.el('button', { type: 'button', 'class': 'link' }, 'standings');
      view.addEventListener('click', function () { shown = c.id; standings(); });
      return [c.id, c.name, c.status === 'live' ? 'live, day ' + (c.index + 1) + '/' + c.days : c.status, A.when(c.start_ts),
        c.days + ' x ' + c.seconds_per_day + 's = ' + A.span(c.days * c.seconds_per_day),
        [view, ' | ', A.el('a', { href: '/api/admin/challenges/' + c.id + '/standings.csv' }, 'CSV'), ' | ', A.el('a', { href: '/leaderboard?c=' + c.id }, 'public board')]];
    }), 'No challenges yet.'));
    A.set(A.$('invites'), A.table(['Code', { t: 'Used', num: true }, 'Note', 'Created', ''], d.invites.map(function (i) {
      var act = null;
      if (i.revoked) act = 'revoked';
      else if (i.used < i.max_uses) {
        act = A.el('button', { type: 'button' }, 'Revoke');
        act.addEventListener('click', function () { post('/api/admin/invites/' + i.id + '/revoke'); });
      }
      return [A.el('tt', null, i.code), i.used + ' / ' + i.max_uses, i.note, A.when(i.created_at), act];
    }), 'No invite codes yet.'));
    A.set(A.$('users'), A.table(['#', 'Username', 'Display name', 'Role', 'Invite', { t: 'Challenges', num: true }, { t: 'Fills', num: true }, 'Joined', ''], d.users.map(function (u) {
      var act = null;
      if (u.role !== 'admin') {
        act = A.el('button', { type: 'button' }, u.disabled ? 'Enable' : 'Disable');
        act.addEventListener('click', function () { post('/api/admin/users/' + u.id + '/disable', { disabled: !u.disabled }); });
      }
      return [u.id, u.username, u.display_name + (u.disabled ? ' [disabled]' : ''), u.role, A.el('tt', null, u.invite), u.challenges, u.fills, A.when(u.created_at), act];
    })));
  }

  function standings() {
    if (!shown) return;
    A.api('GET', '/api/admin/challenges/' + shown + '/standings').then(function (d) {
      A.set(A.$('standings'), [A.el('p', null, [A.el('b', null, d.challenge.name), ' (' + d.challenge.status + ')']),
        A.el('div', { 'class': 'scroll' }, A.table([{ t: 'Rank', num: true }, 'Username', 'Display name', { t: 'Sharpe', num: true }, { t: 'PSR', num: true },
          { t: 'Return', num: true }, { t: 'Max DD', num: true }, { t: 'Trades', num: true }, { t: 'Days in', num: true }, { t: 'Equity', num: true }, 'Positions', 'Note'],
        d.rows.map(function (r) {
          return [r.rank === null ? '-' : r.rank, r.username, r.name, A.num(r.sharpe), r.psr === null ? '-' : A.pct(r.psr, 0), { v: A.pct(r.ret), cls: 'num ' + A.signClass(r.ret) },
            A.pct(r.max_drawdown), r.trades, r.active_days, A.money(r.equity, 0),
            r.positions.map(function (p) { return p.symbol + ' ' + p.qty; }).join(', ') || 'flat', r.note + (r.liquidated ? ' margin call' : '')];
        }), 'Nobody has joined.'))]);
    }, function (err) { say(err.message); });
  }

  function load() { A.api('GET', '/api/admin/overview').then(draw, function (err) { say(err.message); }); standings(); }

  A.init().then(function () {
    var soon = new Date(Date.now() + 10 * 60000);
    soon.setSeconds(0, 0);
    A.$('c_start').value = new Date(soon.getTime() - soon.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    A.$('newchallenge').addEventListener('submit', function (ev) {
      ev.preventDefault();
      var start = new Date(A.$('c_start').value).getTime() / 1000;
      post('/api/admin/challenges', { name: A.$('c_name').value, description: A.$('c_desc').value, days: parseInt(A.$('c_days').value, 10),
        seconds_per_day: parseFloat(A.$('c_spd').value), start_ts: start }).then(function (d) { say('Challenge ' + d.id + ' created.', true); A.$('c_name').value = ''; });
    });
    A.$('newinvite').addEventListener('submit', function (ev) {
      ev.preventDefault();
      post('/api/admin/invites', { uses: parseInt(A.$('i_uses').value, 10), note: A.$('i_note').value }).then(function (d) { say('Invite code ' + d.code + ' created.', true); });
    });
    load();
    setInterval(load, 5000);
  });
})();
