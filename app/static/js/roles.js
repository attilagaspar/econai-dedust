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
//   * on a page about one project, a person who may only view it is told so.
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
    }
    return r;
  };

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
    setProject(name) { Roles.project = name || null; Roles.apply(); },
    apply() {
      if (!document.body) return;
      const me = Roles.me;
      const role = Roles.project ? Roles.roleIn(Roles.project)
        : (!me || me.admin || me.any_manage) ? 'manage' : me.any_edit ? 'edit' : 'view';
      document.body.dataset.role = role;
      document.body.dataset.admin = (!me || me.admin) ? '1' : '0';
      let pill = document.getElementById('roles-pill');
      const viewOnly = Roles.pageProject && me && role === 'view';
      if (viewOnly && !pill) {
        pill = document.createElement('div');
        pill.id = 'roles-pill';
        pill.textContent = '👁 View only';
        pill.title = `You may look at project “${Roles.project}” but not change it. Ask an admin of this Dedust instance if you need to edit.`;
        document.body.appendChild(pill);
      }
      if (pill) pill.style.display = viewOnly ? 'block' : 'none';
    },
  };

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
      background: #1e293b; color: #cbd5e1; border: 1px solid #475569; border-radius: 12px;
      padding: 3px 10px; font: 12px/1.4 system-ui, sans-serif; opacity: .92; }`;
  document.head.appendChild(css);

  Roles.ready = realFetch('/api/me').then(r => (r.ok ? r.json() : null)).catch(() => null)
    .then(me => { Roles.me = me; Roles.apply(); return me; });
  document.addEventListener('DOMContentLoaded', Roles.apply);
})();
