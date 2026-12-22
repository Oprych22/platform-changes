/* Copy button + live list. No dependencies. Everything degrades: without JS the static HTML is already complete. */
(function () {
  'use strict';

  // 1. Copy the connect command
  var btn = document.getElementById('copy'), cmd = document.getElementById('cmd');
  if (btn && cmd) {
    var text = cmd.textContent.replace(/^\$\s*/, '').trim();
    btn.addEventListener('click', function () {
      function done() {
        btn.dataset.done = 'true'; btn.textContent = 'Copied';
        setTimeout(function () { btn.dataset.done = 'false'; btn.textContent = 'Copy'; }, 1800);
      }
      function select() { window.getSelection().selectAllChildren(cmd); }
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, select);
      else select();
    });
  }

  // 2. Replace the build-time snapshot with digest.json, which the hourly poller rewrites.
  //    This is a static file: it never calls the MCP server.
  var list = document.querySelector('.index'), label = document.getElementById('snaplabel');
  if (!list || !window.fetch) return;
  fetch('digest.json', { cache: 'no-cache' })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (d) {
      if (!d || !Array.isArray(d.items) || !d.items.length) return;
      var frag = document.createDocumentFragment();
      d.items.forEach(function (it) {
        if (typeof it.url !== 'string' || it.url.indexOf('https://') !== 0) return; // only render safe links
        var li = document.createElement('li'), meta = document.createElement('span'),
            t = document.createElement('span'), a = document.createElement('a'), chip = document.createElement('span');
        var when = new Date(it.published);
        meta.className = 'meta';
        meta.textContent = it.platform + ' · ' + when.toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric', timeZone: 'UTC' });
        t.className = 't'; a.href = it.url; a.rel = 'noopener'; a.textContent = it.title; t.appendChild(a);
        chip.className = 'chip'; chip.dataset.i = ['high', 'medium'].indexOf(it.importance) > -1 ? it.importance : 'low';
        chip.textContent = chip.dataset.i;
        li.appendChild(meta); li.appendChild(t); li.appendChild(chip); frag.appendChild(li);
      });
      if (!frag.childNodes.length) return;
      list.textContent = ''; list.appendChild(frag);
      if (label) label.textContent = 'Real data, updated ' + new Date(d.generated).toUTCString().replace(' GMT', ' UTC');
    })
    .catch(function () { /* keep the static snapshot */ });
}());
