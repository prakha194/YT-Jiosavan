'use strict';

// The bridge in MainActivity.kt: native.fetch(url, method, headersJson, body)
//   -> {"status":200,"body":"..."} or {"error":"..."}
// Requests leave from the phone, so YouTube answers the way it does for the Melzo
// extension, without a server in between.

function nativeFetch(url, method, headers, body) {
  var raw = native.fetch(url, method || 'GET', JSON.stringify(headers || {}), body || '');
  var res;
  try { res = JSON.parse(raw); } catch (e) { return { error: 'bad bridge answer' }; }
  if (res.error) return { error: res.error };
  var parsed = null;
  try { parsed = JSON.parse(res.body); } catch (e) {}
  return { status: res.status, body: res.body, json: parsed };
}

var el = function (id) { return document.getElementById(id); };

function showError(message) {
  var box = el('err');
  box.textContent = message;
  box.classList.add('show');
}

function clearError() {
  el('err').classList.remove('show');
}

function render(payload) {
  var out = el('out');
  out.innerHTML = '';
  var rows = [];
  (payload.video || []).forEach(function (v) { rows.push(v.label + ' · ' + v.mode); });
  (payload.audio || []).forEach(function (a) { rows.push(a.label + ' · audio'); });
  (payload.qualities || []).forEach(function (q) { rows.push(q.label + ' · audio'); });
  if (!rows.length) { out.innerHTML = '<div class="row muted">Nothing to show</div>'; return; }
  rows.forEach(function (text) {
    var div = document.createElement('div');
    div.className = 'row';
    div.textContent = text;
    out.appendChild(div);
  });
}

// ---------------------------------------------------------------------------
// resolve(link) is the part to fill in: the extension's logic, running on the
// phone. It should call nativeFetch(...) and return the same shape the web app
// used (source, title, video[], audio[] / qualities[]).
// ---------------------------------------------------------------------------
function resolve(link) {
  throw new Error('resolver not wired yet: put the extension logic in resolve()');
}

el('go').addEventListener('click', function () {
  var link = (el('url').value || '').trim();
  clearError();
  el('out').innerHTML = '';
  if (!link) { showError('Paste a link first.'); return; }

  el('go').disabled = true;
  setTimeout(function () {
    try {
      render(resolve(link));
    } catch (e) {
      showError(String(e && e.message || e));
    } finally {
      el('go').disabled = false;
    }
  }, 0);
});
