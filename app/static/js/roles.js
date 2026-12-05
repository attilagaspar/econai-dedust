// Roles on screen (knowledge_base/08, Phase B step 3).
//
// The SERVER decides what a caller may do (app/access_policy.py, checked on
// every request). This file only makes the screen agree with it:
//
//   * a refused request (HTTP 403) shows the server's reason in a small bar,
//     whatever button caused it;
//   * <body data-role="none|view|edit|manage" data-admin="0|1"> says what the
//     caller is in the project the page shows, and controls tagged
//     data-needs="edit" / "manage" / "admin" are hidden from those below it;
//   * on a page about one project, a person who may only view it is told so
//     by a label that stays ("View only: you cannot change this project");
//   * a page that edits things may switch on the LOCK (DedustRoles.lock):
//     while the caller may only view, typing and switches inside the named
//     zones do nothing, keys outside the allowed list do not reach the page,
//     and a change the server refused calls DedustRoles.onRefused, so the
//     page can show the stored state again.
//
// Loaded in <head> of every page, before the page's own script.
(function () {
  const realFetch = window.fetch.bind(window);

  // ── the bar that carries a refusal ──
  let bar = null, hideTimer = null, lastText = '', lastAt = 0;
  function say(text) {
    const now = Date.now();
    if (text === lastText && now - lastAt < 20000) return;      // not the same line again and again
    lastText = text; lastAt = now;
    if (!document.body) return;
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'roles-bar';
      bar.onclick = () => { bar.style.display = 'none'; };
      bar.title = 'click to close';
      document.body.appendChild(bar);
    }
    bar.textContent = '🔒 ' + text;
    bar.style.display = 'block';
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => { bar.style.display = 'none'; }, 9000);
  }

  window.fetch = async function (...args) {
    const r = await realFetch(...args);
    if (r.status === 403) {
      r.clone().json().then(d => { if (d && d.detail) say(String(d.detail)); }).catch(() => {});
      const a0 = args[0], a1 = args[1];
      const method = String((a1 && a1.method) || (a0 && a0.method) || 'GET').toUpperCase();
      if (method !== 'GET' && Roles.viewOnly() && typeof Roles.onRefused === 'function') {
        clearTimeout(refusedTimer);                    // one call for a burst of refusals
        refusedTimer = setTimeout(() => { try { Roles.onRefused(); } catch (e) {} }, 250);
      }
    }
    return r;
  };
  let refusedTimer = null;

  const ORDER = ['none', 'view', 'edit', 'manage'];
  const Roles = window.DedustRoles = {
    me: null,
    project: null,
    say,
    // the caller's role in a project (before /api/me has answered: nothing is hidden)
    roleIn(project) {
      const me = Roles.me;
      if (!me || me.admin) return 'manage';
      return (me.roles || {})[project] || me.default_role || 'view';
    },
    may(need, project) { return ORDER.indexOf(Roles.roleIn(project || Roles.project)) >= ORDER.indexOf(need); },
    // this page is about one project and the caller may look at it but not change it
    viewOnly() { return !!(Roles.pageProject && Roles.me && !Roles.may('edit')); },
    // called by the page after a change was refused (see the top of this file)
    onRefused: null,
    // draw the eye to the "View only" label: something the person tried did nothing
    nudge() {
      const pill = document.getElementById('roles-pill');
      if (!pill) return;
      pill.classList.remove('nudge'); void pill.offsetWidth; pill.classList.add('nudge');
    },
    // Switch the lock on (once per page). opts:
    //   zones  selectors: inside them a view-only person cannot type, switch or press;
    //   allow  selectors inside the zones that stay usable (also: any [data-view-ok]);
    //   keys   the keys that still reach the page ('n', 'ArrowLeft', 'Ctrl+k', ...).
    lock(opts) {
      const first = !lockOpts;
      lockOpts = { zones: (opts && opts.zones) || [], allow: (opts && opts.allow) || [],
                   keys: new Set(((opts && opts.keys) || []).map(k => k.toLowerCase())) };
      if (first) installLock();
    },
    setProject(name) { Roles.project = name || null; Roles.apply(); },
    apply() {
      if (!document.body) return;
      const me = Roles.me;
      const role = Roles.project ? Roles.roleIn(Roles.project)
        : (!me || me.admin || me.any_manage) ? 'manage' : me.any_edit ? 'edit' : 'view';
      document.body.dataset.role = role;
      document.body.dataset.admin = (!me || me.admin) ? '1' : '0';
      let pill = document.getElementById('roles-pill');
      const viewOnly = Roles.viewOnly();
      if (viewOnly && !pill) {
        pill = document.createElement('div');
        pill.id = 'roles-pill';
        pill.textContent = '👁 View only: you cannot change this project';
        pill.title = `You may look at project “${Roles.project}” but not change it. Ask an admin of this Dedust instance if you need to edit.`;
        // a page may offer a place for the label (<span data-view-banner>); else it floats bottom left
        const slot = document.querySelector('[data-view-banner]');
        if (slot) { pill.classList.add('in-slot'); slot.appendChild(pill); }
        else document.body.appendChild(pill);
      }
      if (pill) pill.style.display = viewOnly ? 'block' : 'none';
    },
  };

  // ── the lock (see the top of this file) ──
  let lockOpts = null;
  const PASS_KEYS = new Set(['tab', 'escape', 'shift', 'control', 'alt', 'meta', 'capslock', 'contextmenu']);
  function isField(el) {
    return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName || ''));
  }
  function isTextField(el) {
    return !!el && (el.isContentEditable || el.tagName === 'TEXTAREA'
      || (el.tagName === 'INPUT' && !/^(checkbox|radio|range|button|submit|reset|file|color|image)$/i.test(el.type)));
  }
  // inside a zone and not let through: the lock applies to this element
  function locked(el) {
    if (!lockOpts || !el || !el.closest || !Roles.viewOnly()) return false;
    if (!lockOpts.zones.some(z => el.closest(z))) return false;
    if (el.closest('[data-view-ok]')) return false;
    return !lockOpts.allow.some(a => el.closest(a));
  }
  function installLock() {
    const stop = e => { e.preventDefault(); e.stopImmediatePropagation(); Roles.nudge(); };
    // typing, pasting, cutting, dropping text
    window.addEventListener('beforeinput', e => { if (locked(e.target)) stop(e); }, true);
    // switches (lists, tick boxes, sliders, number arrows) and buttons
    const press = e => {
      const el = e.target && e.target.closest ? e.target.closest('button, select, input, [contenteditable]') : null;
      if (!el || !locked(el)) return;
      if (isTextField(el) && el.type !== 'number') return;      // a text field may be clicked into and copied from
      stop(e);
    };
    window.addEventListener('mousedown', press, true);
    window.addEventListener('click', press, true);
    // keys
    window.addEventListener('keydown', e => {
      if (!lockOpts || !Roles.viewOnly()) return;
      const t = e.target, field = isField(t);
      const key = (e.key || '').toLowerCase();
      if (PASS_KEYS.has(key)) return;
      const combo = ((e.ctrlKey || e.metaKey) ? 'ctrl+' : '') + key;
      if (field && !locked(t) && !(e.ctrlKey || e.metaKey)) return;   // a usable field keeps its keys
      if (field && locked(t) && !isTextField(t)) { stop(e); return; } // a locked list or slider: no keys at all
      if (lockOpts.keys.has(combo)) return;
      if (field && !(e.ctrlKey || e.metaKey)) { e.stopImmediatePropagation(); return; }  // moving the caret is fine
      if (field && /^ctrl\+[acx]$/.test(combo)) return;         // select all / copy (cut is stopped as typing)
      e.stopImmediatePropagation();                              // the page's shortcut does not run
      if (combo === 'ctrl+s') e.preventDefault();                // nor the browser's "save page"
      const command = (!field && !(e.ctrlKey || e.metaKey) && (key.length === 1 || key === 'delete' || key === 'backspace'))
        || /^ctrl\+[szv]$/.test(combo);
      if (command) Roles.nudge();
    }, true);
  }

  // A page about one project names it in its address: ?project=<name>, or a
  // folder under projects/<name>/.
  const q = new URLSearchParams(location.search);
  const m = (q.get('folder') || '').replace(/\\/g, '/').match(/(?:^|\/)projects\/([^\/]+)/);
  Roles.project = q.get('project') || (m && m[1]) || null;
  Roles.pageProject = !!Roles.project;

  const css = document.createElement('style');
  css.textContent = `
    body[data-role="none"] [data-needs],
    body[data-role="view"] [data-needs="edit"],
    body[data-role="view"] [data-needs="manage"],
    body[data-role="edit"] [data-needs="manage"],
    body[data-admin="0"] [data-needs="admin"] { display: none !important; }
    #roles-bar { display: none; position: fixed; left: 50%; bottom: 22px; transform: translateX(-50%);
      z-index: 100000; max-width: min(720px, 92vw); background: #3b1d1d; color: #fecaca;
      border: 1px solid #7f1d1d; border-radius: 6px; padding: 9px 14px; font: 13px/1.4 system-ui, sans-serif;
      box-shadow: 0 6px 24px rgba(0,0,0,.5); cursor: pointer; }
    #roles-pill { display: none; position: fixed; left: 10px; bottom: 10px; z-index: 99999;
      background: #3a2f0b; color: #fde68a; border: 1px solid #a16207; border-radius: 12px;
      padding: 3px 10px; font: 600 12px/1.4 system-ui, sans-serif; white-space: nowrap; }
    #roles-pill.in-slot { position: static; margin-left: 10px; }
    #roles-pill.nudge { animation: roles-nudge .9s ease-out; }
    @keyframes roles-nudge { 0%, 40% { background: #a16207; color: #fff; transform: scale(1.08); }
      100% { background: #3a2f0b; color: #fde68a; transform: none; } }`;
  document.head.appendChild(css);

  Roles.ready = realFetch('/api/me').then(r => (r.ok ? r.json() : null)).catch(() => null)
    .then(me => { Roles.me = me; Roles.apply(); return me; });
  document.addEventListener('DOMContentLoaded', Roles.apply);
})();
