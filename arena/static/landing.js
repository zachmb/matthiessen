(function () {
  'use strict';
  var A = window.Arena;
  A.init(true).then(function (me) {
    if (me) A.set(A.$('cta'), ['You are logged in. Go to the ', A.el('a', { href: '/challenges' }, 'challenges'), '.']);
  });
})();
