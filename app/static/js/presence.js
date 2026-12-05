// Who else has this page open (knowledge_base/08, Phase B step 4).
//
// A warning, never a block: two people saving the same page can overwrite
// each other's work, so the editor says when the page is open elsewhere and
// when it is assigned to somebody else. The server keeps who-has-what-open
// in memory (GET /api/page/presence, a heartbeat every 25 s; an entry that
// goes quiet for 75 s is dropped). Nothing is written into the page file.
(function () {
  const TAB = Math.random().toString(36).slice(2, 12);       // this window
  const BEAT_MS = 25000;
  let cur = null, timer = null;

  function url(c, leave) {
    return `${API}/api/page/presence?folder=${encodeURIComponent(c.folder)}&stem=${encodeURIComponent(c.stem)}&tab=${TAB}${leave ? '&leave=1' : ''}`;
  }
  function chip(id, order) {
    let el = document.getElementById(id);
    if (!el) {
      el = document.createElement('span');
      el.id = id;
      el.style.cssText = `display:none;order:${order};margin-left:8px;padding:2px 9px;border-radius:10px;font-size:12px;white-space:nowrap;` +
        'background:#3a2f0b;color:#fcd34d;border:1px solid #a16207;';
      (document.getElementById('topbar') || document.body).appendChild(el);
    }
    return el;
  }
  function hhmm(iso) {
    const d = new Date(iso);
    return isNaN(d) ? '' : `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }
  function who(o) {
    if (o.same_person) return o.via === 'access' ? 'you, in another window' : o.via === 'token' ? 'another window with the shared key' : 'another window';
    return o.name || o.id;
  }
  function renderOthers(others) {
    const el = chip('presence-chip', 1);
    if (!others.length) { el.style.display = 'none'; return; }
    el.textContent = '⚠ Also open: ' + others.map(who).join(', ');
    el.title = others.map(o => `${who(o)} — since ${hhmm(o.since)}`).join('\n') +
      '\n\nTwo windows saving the same page can overwrite each other\'s work. Nothing is blocked: agree who works on it.';
    el.style.display = '';
  }
  function renderAssignee() {
    const el = chip('assignee-chip', 2);
    const a = String((typeof pageData !== 'undefined' && pageData && pageData.flags && pageData.flags.assignee) || '').trim();
    const me = (window.DedustRoles && DedustRoles.me) || null;
    const mine = !a || !me || me.via === 'local' || [me.id, me.name].some(x => x && String(x).toLowerCase() === a.toLowerCase());
    if (mine) { el.style.display = 'none'; return; }
    el.textContent = '📌 Assigned to ' + a;
    el.title = 'This page is assigned to somebody else. Nothing is blocked: check with them before you change it.';
    el.style.display = '';
  }
  async function beat() {
    const c = cur;
    if (!c) return;
    try {
      const r = await fetch(url(c));
      if (!r.ok || c !== cur) return;
      renderOthers((await r.json()).others || []);
    } catch (e) { /* the warning is a courtesy: a failed heartbeat is silent */ }
  }

  // called by loadPage (main.js) when a page has been opened
  window._presenceOnPage = function () {
    if (typeof pages === 'undefined' || !pages[pageIdx]) return;
    cur = {folder, stem: pages[pageIdx].stem};
    renderOthers([]);
    renderAssignee();
    beat();
    clearInterval(timer);
    timer = setInterval(() => { if (!document.hidden) beat(); }, BEAT_MS);
  };
  document.addEventListener('visibilitychange', () => { if (!document.hidden) beat(); });
  window.addEventListener('pagehide', () => { if (cur) { try { fetch(url(cur, true), {keepalive: true}); } catch (e) {} } });
})();
