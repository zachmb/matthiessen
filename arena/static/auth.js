(function () {
  'use strict';
  var A = window.Arena;
  function val(id) { return A.$(id).value; }
  function wire(formId, path, fields) {
    var form = A.$(formId);
    if (!form) return;
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var body = {}, btn = form.querySelector('button');
      fields.forEach(function (f) { body[f] = val(f); });
      btn.disabled = true;
      A.msg(A.$('msg'), '');
      A.api('POST', path, body).then(function () { window.location.href = '/challenges'; }, function (err) {
        btn.disabled = false;
        A.msg(A.$('msg'), err.message);
        if (err.status === 403) A.init(true);      // stale CSRF token: fetch a new one
      });
    });
  }
  A.init(true).then(function (me) {
    if (me) { window.location.href = '/challenges'; return; }
    wire('login', '/api/login', ['username', 'password']);
    wire('signup', '/api/signup', ['invite', 'username', 'display_name', 'password']);
  });
})();
