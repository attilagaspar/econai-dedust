// ── Express mode: decide the open records one after the other ──────────────
// A full-screen window over the record browser. Left: the first crop of the
// record to decide, with three buttons (new / pass / undo last). Right: the
// first crop of its top candidates, one under the other; hovering one shows
// two buttons on it (same / successor). A click on new or same stores the
// decision and the next record comes up at once.
//
// Successor marks instead of storing: the record may follow several entities
// (a merger), so a click on "successor" marks that candidate as an origin
// firm and the record stays; a second click on it takes the mark off. While
// any is marked, "pass" stores the record as one new entity that follows all
// the marked ones, and new / same / undo wait. With no mark left, the record
// is back where it started.
//
// Why it is fast: the next record is shown before the server has answered
// (the writes go out one after the other in the background), the candidates
// of the records ahead are asked for in one call per few records, and the
// record browser is reloaded once, on leaving, not after every decision.
//
// A record with no name cannot become an entity. "New" (and "pass" with
// origin firms marked) on such a record asks for the name first, in a box
// over the candidates; the typed name is stored in the record's other names
// and the entity is made from it, in the same call.
//
// "Pass" leaves the record open and remembers it in this browser (keyed by
// the head box, so a resweep does not lose it): passed records do not come
// up again in express mode until they are brought back.
//
// Generic: works on whatever records the browser lists and whatever
// authority the project resolves against.

const _RXP_K = 5;            // candidates shown
const _RXP_AHEAD = 6;        // records whose candidates are kept loaded ahead
let _rxp = null;             // the open session, or null

function _rxpHeadKey(r) { const f = (r.fragments || [])[0] || {}; return `${f.stem}#${f.idx}`; }
function _rxpPassKey() { return 'recExpressPassed:' + (_recCtx.project || ''); }
function _rxpPassed() {
  try { const v = JSON.parse(localStorage.getItem(_rxpPassKey()) || '[]'); return Array.isArray(v) ? v : []; }
  catch (e) { return []; }
}
function _rxpSetPassed(list) {
  try {
    if (list.length) localStorage.setItem(_rxpPassKey(), JSON.stringify(list));
    else localStorage.removeItem(_rxpPassKey());
  } catch (e) {}
}
function _rxpCropSrc(folderPath, stem, idx) {
  return `${API}/api/cell?folder=${encodeURIComponent(folderPath)}&stem=${encodeURIComponent(stem)}&idx=${idx}`;
}

function _rxpStyle() {
  if (document.getElementById('rxp-style')) return;
  const st = document.createElement('style');
  st.id = 'rxp-style';
  st.textContent =
    '#rec-express{position:fixed;inset:0;z-index:2600;background:#0a1128;color:#ccc;font-size:12px;display:flex;flex-direction:column;}' +
    '#rec-express .rxp-head{display:flex;align-items:center;gap:12px;padding:8px 14px;border-bottom:1px solid #1a3a6e;}' +
    '#rec-express .rxp-body{flex:1;min-height:0;display:flex;position:relative;}' +
    '#rxp-name{position:absolute;top:0;bottom:0;left:50%;right:0;z-index:5;background:rgba(5,9,24,.84);display:flex;align-items:flex-start;justify-content:center;padding-top:90px;}' +
    '#rxp-name .rxp-name-box{width:min(540px,86%);background:#101c3d;border:1px solid #fbbf24;border-radius:8px;padding:16px 18px;box-shadow:0 10px 40px rgba(0,0,0,.7);}' +
    '#rxp-name-in{width:100%;box-sizing:border-box;font-size:16px;padding:9px 10px;border-radius:6px;border:1px solid #2a4a8e;background:#0a1128;color:#eef;}' +
    '#rec-express .rxp-pane{flex:1;min-width:0;overflow-y:auto;padding:0 14px 40px;}' +
    '#rec-express .rxp-bar{position:sticky;top:0;z-index:2;background:#0a1128;display:flex;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid #16264f;margin-bottom:8px;}' +
    '#rec-express .rxp-btn{font-size:15px;font-weight:600;padding:9px 20px;border-radius:6px;border:1px solid #2a4a8e;background:#12224a;color:#dde;cursor:pointer;}' +
    '#rec-express .rxp-btn:disabled{opacity:.4;cursor:default;}' +
    '#rec-express .rxp-new{background:#4a3a08;border-color:#fbbf24;color:#fde68a;}' +
    '#rec-express .rxp-same{background:#0b3d22;border-color:#22c55e;color:#bbf7d0;}' +
    '#rec-express .rxp-succ{background:#3b1147;border-color:#e879f9;color:#f5d0fe;}' +
    '#rec-express .rxp-img{width:100%;display:block;background:#fff;border:1px solid #2a2a4a;border-radius:2px;cursor:zoom-in;}' +
    '#rec-express .rxp-cand{margin:0 0 16px;padding:6px;border:1px solid #16264f;border-radius:6px;}' +
    '#rec-express .rxp-cand:hover{border-color:#93c5fd;}' +
    '#rec-express .rxp-people{margin:10px 0 6px;font-size:13px;color:#8a94a6;line-height:1.45;}' +
    '#rec-express .rxp-people table{width:100%;border-collapse:collapse;margin-top:6px;}' +
    '#rec-express .rxp-people th{text-align:left;font-weight:400;color:#667;padding:2px 10px 4px 0;border-bottom:1px solid #16264f;}' +
    '#rec-express .rxp-people td{vertical-align:top;padding:5px 10px 5px 0;border-bottom:1px solid #111d3d;width:50%;}' +
    '#rec-express .rxp-people .rxp-pn{color:#fde68a;}' +
    '#rec-express .rxp-people .rxp-pr{color:#8a94a6;}' +
    '#rec-express .rxp-crop{position:relative;min-height:64px;}' +
    '#rec-express .rxp-over{display:none;position:absolute;inset:0;pointer-events:none;}' +
    '#rec-express .rxp-cand:hover .rxp-over{display:block;}' +
    '#rec-express .rxp-over-row{position:sticky;top:60px;display:flex;justify-content:flex-end;gap:14px;padding:8px 10px;}' +
    '#rec-express .rxp-over .rxp-btn{pointer-events:auto;font-size:17px;padding:12px 26px;box-shadow:0 4px 18px rgba(0,0,0,.75);opacity:.88;}' +
    '#rec-express .rxp-over .rxp-btn:hover{opacity:1;}' +
    '#rec-express .rxp-cand.rxp-origin{border-color:#e879f9 !important;box-shadow:0 0 0 2px #e879f9;}' +
    '#rec-express .rxp-obadge{display:none;color:#f5d0fe;background:#3b1147;border:1px solid #e879f9;border-radius:4px;padding:0 7px;font-weight:600;white-space:nowrap;}' +
    '#rec-express .rxp-origin .rxp-obadge{display:inline-block;}' +
    '#rec-express.rxp-marking .rxp-same{display:none;}' +
    '#rec-express .rxp-hint{color:#f87171;font-weight:600;font-size:13px;}' +
    '#rec-express .rxp-nocrop{padding:22px 10px;color:#8a94a6;background:#0d1b35;border:1px dashed #2a4a8e;border-radius:2px;}';
  document.head.appendChild(st);
}

function openRecordExpress(opts = {}) {
  const d = _recData;
  if (!d) return;
  if (!d.record_authority) { showToast('Pick the authority the records resolve against first'); return; }
  if (d.source_year == null) { showToast('Set the source year of this project first (⚙ Batch → Records: resolve)', 7000); return; }
  if (opts.withPassed) _rxpSetPassed([]);
  const passed = new Set(_rxpPassed());
  // the open records the browser lists (its text filter applies)
  const open = _recVisible(d).filter(r => !r.authority && (r.fragments || []).length);
  const queue = open.filter(r => !passed.has(_rxpHeadKey(r)));
  document.getElementById('rec-express')?.remove();
  _rxpStyle();
  _rxp = {queue, i: 0, hist: [], cand: {}, chain: Promise.resolve(), pending: 0, busy: false,
          passedEarlier: open.length - queue.length, extra: {}, origins: [], markAt: {},
          info: {}, naming: null};
  const m = document.createElement('div');
  m.id = 'rec-express';
  m.innerHTML =
    '<div class="rxp-head">' +
      '<b style="color:#fca5a5;font-size:14px;">⚡ Express mode</b>' +
      '<span id="rxp-status" style="color:#8a94a6;"></span>' +
      '<div style="flex:1"></div>' +
      '<span id="rxp-save"></span>' +
      '<button class="nav-btn" onclick="_rxpClose()" title="Back to the record browser (Esc)">✕ Exit</button>' +
    '</div>' +
    '<div class="rxp-body">' +
      '<div class="rxp-pane" id="rxp-left" style="border-right:1px solid #1a3a6e;"></div>' +
      '<div class="rxp-pane" id="rxp-right"></div>' +
    '</div>';
  document.body.appendChild(m);
  document.addEventListener('keydown', _rxpKey);
  _rxpRender();
}

function _rxpKey(e) {
  if (e.key !== 'Escape' || !_rxp || document.getElementById('rec-crop-overlay')) return;
  if (_rxp.naming) _rxpNameCancel();                 // Esc closes the name box, not the window
  else _rxpClose();
}

function _rxpStatus() {
  const x = _rxp;
  if (!x) return;
  const st = document.getElementById('rxp-status'), sv = document.getElementById('rxp-save');
  const nPass = x.hist.filter(h => h.kind === 'pass').length;
  const failed = x.hist.filter(h => h.failed);
  const nDec = x.hist.length - nPass - failed.length;
  if (st) st.innerHTML = `${Math.min(x.i + 1, x.queue.length)} of ${x.queue.length} open record(s) · ${nDec} decided · ${nPass} passed` +
    (x.passedEarlier ? ` · <span title="Passed in an earlier express session; they are left out here">${x.passedEarlier} passed earlier</span>` : '');
  if (sv) sv.innerHTML =
    (failed.length ? `<span style="color:#f87171;" title="${_escHtml(failed.map(h => `record ${h.r.id}: ${h.failed}`).join('\n'))}">⚠ ${failed.length} not stored (still open)</span> ` : '') +
    (x.busy ? '<span style="color:#fbbf24;">working…</span>' : (x.pending ? `<span style="color:#8a94a6;">saving ${x.pending}…</span>` : '<span style="color:#4b5a78;">all saved</span>'));
  const u = document.getElementById('rxp-undo');
  if (u) u.disabled = x.busy || !x.hist.length || x.origins.length > 0;
}

// Show which candidates are marked as origin firms of the record on screen,
// and what the buttons do meanwhile. Changes the page in place: the crops are
// not drawn again, so nothing jumps under the mouse.
function _rxpMarkDraw() {
  const x = _rxp;
  if (!x) return;
  const on = x.origins.length > 0;
  document.getElementById('rec-express')?.classList.toggle('rxp-marking', on);
  document.querySelectorAll('#rxp-right .rxp-cand').forEach((el, i) => {
    const m = x.origins.includes(i);
    el.classList.toggle('rxp-origin', m);
    const b = el.querySelector('.rxp-succ');
    if (b) b.textContent = m ? '✓ origin firm' : '→ successor';
  });
  const hint = document.getElementById('rxp-hint');
  if (hint) hint.textContent = on ? 'finish marking all origin firms then click pass' : '';
  const nb = document.getElementById('rxp-new'), pb = document.getElementById('rxp-pass');
  if (nb) nb.disabled = on;
  if (pb) {
    pb.classList.toggle('rxp-succ', on);
    pb.title = on
      ? `Store this record as a NEW entity that follows the ${x.origins.length} marked origin firm${x.origins.length === 1 ? '' : 's'}, go to the next`
      : 'Decide later, outside express mode: the record stays open, go to the next';
  }
  _rxpStatus();
}

// Ask for the candidates of the records from position i on: at once when
// the one shown has none yet, otherwise when three or more ahead are missing.
function _rxpWant(i) {
  const x = _rxp;
  const need = [];
  for (let j = i; j < Math.min(x.queue.length, i + _RXP_AHEAD); j++) {
    if (!(x.queue[j].id in x.cand)) need.push(x.queue[j].id);
  }
  if (!need.length) return;
  if (need[0] !== (x.queue[i] || {}).id && need.length < 3) return;
  const p = fetch(`${API}/api/project/${encodeURIComponent(_recCtx.project)}/records/candidates-many?gids=${need.join(',')}&k=${_RXP_K}`)
    .then(async r => {
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
      return d;
    });
  need.forEach(g => {
    x.cand[g] = p.then(d => Object.assign({source_year: d.source_year}, (d.items || {})[g] || {error: 'no answer for this record'}),
                       e => ({error: e?.message || String(e)}))
      .then(c => { x.info[g] = c; return c; });
  });
}

function _rxpPreload(i) {
  // warm the browser's image cache for the record after this one
  const x = _rxp, r = x && x.queue[i];
  if (!r) return;
  const f = r.fragments[0];
  new Image().src = _rxpCropSrc(folder, f.stem, f.idx);
  const p = x.cand[r.id];
  if (p) p.then(c => (c.candidates || []).slice(0, _RXP_K + 1).forEach(k => {
    if (k.crop && k.crop.stem && k.crop.idx != null) new Image().src = _rxpCropSrc(k.crop.folder, k.crop.stem, k.crop.idx);
  }));
}

function _rxpBar() {
  return '<div class="rxp-bar">' +
    '<button class="rxp-btn rxp-new" id="rxp-new" data-needs="edit" onclick="_rxpDecide(\'new\')" title="None of the candidates: store this record as a NEW entity, go to the next">＋ new</button>' +
    '<button class="rxp-btn" id="rxp-pass" onclick="_rxpDecide(\'pass\')" title="Decide later, outside express mode: the record stays open, go to the next">pass ▶</button>' +
    '<button class="rxp-btn" id="rxp-undo" data-needs="edit" onclick="_rxpUndo()" title="Take back the last stored decision (what it stored is removed) and show that record again">↶ undo last</button>' +
    '<span class="rxp-hint" id="rxp-hint"></span>' +
    '</div>';
}

function _rxpRender() {
  const x = _rxp;
  const left = document.getElementById('rxp-left'), right = document.getElementById('rxp-right');
  if (!x || !left || !right) return;
  const r = x.queue[x.i];
  x.origins = []; x.markAt = {};                          // marks belong to the record on screen
  document.getElementById('rec-express')?.classList.remove('rxp-marking');
  if (!r) {                                               // through the list
    const nPass = x.hist.filter(h => h.kind === 'pass').length;
    const nFail = x.hist.filter(h => h.failed).length;
    const stored = _rxpPassed().length;
    left.innerHTML = _rxpBar() +
      `<div style="padding:26px 4px;font-size:15px;color:#cde;">` +
        (x.queue.length ? `Through all ${x.queue.length} open record(s).` : 'No open record to decide.') +
        `<div style="margin-top:10px;font-size:13px;color:#8a94a6;">${x.hist.length - nPass - nFail} decided · ${nPass} passed` +
          (nFail ? ` · <span style="color:#f87171;">${nFail} not stored</span>` : '') + `</div>` +
        (stored ? `<div style="margin-top:14px;font-size:13px;color:#8a94a6;">${stored} passed record(s) stay open. Do them in the record browser ` +
          `(tick “unresolved only”), or <button class="nav-btn" onclick="openRecordExpress({withPassed:true})">bring them back here</button></div>` : '') +
        `<div style="margin-top:18px;"><button class="rxp-btn" onclick="_rxpClose()">✕ Exit</button></div>` +
      `</div>`;
    right.innerHTML = '';
    const nb = document.getElementById('rxp-new'), pb = document.getElementById('rxp-pass');
    if (nb) nb.disabled = true;
    if (pb) pb.disabled = true;
    _rxpStatus();
    return;
  }
  const pg = _recPageNo();
  const f0 = r.fragments[0];
  const span = r.page_span[0] === r.page_span[1] ? pg(r.page_span[0]) : `${pg(r.page_span[0])}–${pg(r.page_span[1])}`;
  const more = r.fragments.slice(1);
  const s = r.suggestion;
  const vals = r.values
    ? Object.entries(r.values).filter(([, v]) => v).map(([k, v]) => `<span style="color:#667;">${_escHtml(k)}</span> ${_escHtml(String(v).slice(0, 140))}`).join(' · ')
    : '';
  left.innerHTML = _rxpBar() +
    `<div style="display:flex;gap:10px;align-items:baseline;margin-bottom:4px;">` +
      `<b style="color:#93c5fd;font-size:13px;white-space:nowrap;">record ${r.id}</b>` +
      `<span style="color:#667;white-space:nowrap;">${_escHtml(span)}</span>` +
      `<span style="color:#e0e6f5;font-size:14px;">${_escHtml(r.name || '')}</span></div>` +
    `<div id="rxp-ident" style="color:#8a94a6;margin-bottom:4px;min-height:1em;">${vals}</div>` +
    (s ? `<div style="color:#c4b5fd;margin-bottom:6px;" title="${_escHtml(`${s.stage || ''} model ${s.model || ''} · ${s.reason || ''}`)}">🤖 the model suggests: ${_escHtml(s.verdict || '')}` +
         `${s.entity_id ? ' ' + _escHtml(s.entity_id) + ' ' + _escHtml(s.entity_name || '') : ''}${s.confidence != null ? ' (' + Number(s.confidence).toFixed(2) + ')' : ''}</div>` : '') +
    `<img class="rxp-img" src="${_rxpCropSrc(folder, f0.stem, f0.idx)}" onclick="_recShowCrop(this.src)" title="Click to enlarge">` +
    `<div id="rxp-people" class="rxp-people"></div>` +
    (more.length
      ? `<div style="margin:8px 0 4px;"><button class="nav-btn" onclick="const b=document.getElementById('rxp-more');b.style.display=b.style.display==='none'?'block':'none';">` +
          `+ ${more.length} more fragment${more.length === 1 ? '' : 's'} of this record</button></div>` +
        `<div id="rxp-more" style="display:none;">` +
          more.map(f => `<img class="rxp-img" loading="lazy" style="margin-bottom:6px;" src="${_rxpCropSrc(folder, f.stem, f.idx)}" onclick="_recShowCrop(this.src)">`).join('') +
        `</div>`
      : '');
  left.scrollTop = 0;
  right.scrollTop = 0;
  x.shownAt = Date.now();
  right.innerHTML = '<div style="padding:18px 4px;color:#8a94a6;">Looking up candidates…</div>';
  _rxpStatus();
  _rxpWant(x.i);
  x.cand[r.id].then(c => { if (_rxp === x && x.queue[x.i] === r) _rxpDrawCands(r, c); });
  _rxpPreload(x.i + 1);
}

function _rxpDrawCands(r, c) {
  const right = document.getElementById('rxp-right');
  if (!right) return;
  if (c.error) {
    right.innerHTML = `<div style="padding:18px 4px;color:#f87171;">${_escHtml(c.error)} ` +
      `<button class="nav-btn" onclick="delete _rxp.cand[${r.id}]; _rxpRender()">try again</button></div>`;
    return;
  }
  const id = c.identity || {};
  const identTxt = ['name_hu', 'name_de', 'legal_form', 'seat', 'county', 'founded', 'capital_nominal'].filter(k => id[k] != null && id[k] !== '')
    .map(k => `<span style="color:#667;">${k}</span> ${_escHtml(String(id[k]))}`).join(' · ');
  const ib = document.getElementById('rxp-ident');
  if (ib && identTxt) ib.innerHTML = identTxt;
  const cands = (c.candidates || []).slice(0, _RXP_K + 1);     // the top five, plus a suggested entity outside them
  const sug = r.suggestion || {};
  _rxp.extra[r.id] = cands;
  let html = `<div class="rxp-bar" style="color:#8a94a6;">` +
    (cands.length ? `${cands.length} candidate${cands.length === 1 ? '' : 's'}${cands.some(k => k.suggested) ? ', the model’s pick first' : ''} · move the mouse over one to decide`
                  : 'no candidate in the authority: “new” or “pass”') +
    (c.auto && cands.length ? ` · <span title="${_escHtml(c.auto.reason || '')}">the batch would say <b style="color:${c.auto.verdict === 'same' ? '#86efac' : '#fbbf24'};">${_escHtml(c.auto.verdict)}</b></span>` : '') +
    `</div>`;
  cands.forEach((k, i) => {
    const facts = Object.entries(k.facts || {}).map(([a, b]) => `${a} ${b}`).join(', ');
    const ls = k.last_slice || {};
    const hasCrop = k.crop && k.crop.stem && k.crop.idx != null;
    const flagsTxt = (k.seat_agree === false ? ' <span style="color:#f87171;" title="the record\'s seat differs">seat≠</span>' : '') +
                     (k.year_agree === false ? ' <span style="color:#f87171;" title="the record\'s founding year differs">year≠</span>' : '') +
                     (k.in_source_gid != null ? ` <span style="color:#fbbf24;" title="this entity already holds another record of this volume, so it is not a candidate on its own: it is listed because the model named it">already in this volume: record ${_escHtml(String(k.in_source_gid))}</span>` : '');
    const isSug = k.suggested || (sug.entity_id && sug.entity_id === k.id);
    html += `<div class="rxp-cand" onmouseenter="_rxpPeople(${i})"${isSug ? ' style="border-color:#a78bfa;"' : ''}>` +
      `<div style="display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;margin-bottom:5px;">` +
        (k.score != null ? `<b style="color:#e0e6f5;" title="raw similarity ${k.score}${k.boost ? ' + boost ' + k.boost + ' (' + (k.boost_why || []).join(', ') + ')' : ''}">` +
          `${k.score}${k.boost ? `<span style="color:#86efac;">+${k.boost}</span>` : ''}</b>` : '') +
        `<span style="font-size:13px;">${_recEntityLink(k.id, k.name || k.raw)}</span>` +
        `<span style="color:#8a94a6;white-space:nowrap;">${ls.as_of ?? ''} ${_escHtml(ls.source || '')}${k.n_slices > 1 ? ` (${k.n_slices} listings)` : ''}</span>` +
        `<span style="color:#8a94a6;">${_escHtml(facts)}${flagsTxt}</span>` +
        (isSug ? `<span style="color:#c4b5fd;white-space:nowrap;">🤖 suggested: ${_escHtml(sug.verdict || '')}</span>` : '') +
        `<span class="rxp-obadge">origin firm</span>` +
      `</div>` +
      `<div class="rxp-crop">` +
        (hasCrop
          ? `<img class="rxp-img" src="${_rxpCropSrc(k.crop.folder, k.crop.stem, k.crop.idx)}" onclick="_recShowCrop(this.src)" title="Click to enlarge">`
          : `<div class="rxp-nocrop">no crop for this entity${(k.aliases || []).length ? ' · also known as: ' + _escHtml(k.aliases.join(' · ')) : ''}</div>`) +
        `<div class="rxp-over"><div class="rxp-over-row">` +
          `<button class="rxp-btn rxp-same" data-needs="edit" onclick="_rxpDecide('same', ${i})" title="This record IS this entity: store it, go to the next">= same</button>` +
          `<button class="rxp-btn rxp-succ" data-needs="edit" onclick="_rxpDecide('successor', ${i})" title="This record is a NEW entity that follows this one. The click marks this candidate as an origin firm; mark every origin firm (a second click takes a mark off), then “pass ▶” stores the record with all of them. The links are stored as plain “successor”; set a closer kind (rename, merger, split) in the entity browser if you need it">→ successor</button>` +
        `</div></div>` +
      `</div></div>`;
  });
  right.innerHTML = html;
  _rxpMarkDraw();
  _rxp.nPeople = c.n_people || 0;
  _rxpPeople(null);
}

// Under the record's crop: the surnames the record shares with the candidate
// the mouse is over, with the full names and roles on both sides. The server
// compares (candidates-many: `shared_surnames`); the candidate's side is the
// listing its crop shows. Stays on screen until another candidate is entered.
function _rxpPeople(ci) {
  const x = _rxp, box = document.getElementById('rxp-people');
  const r = x && x.queue[x.i];
  if (!box || !r) return;
  const mine = x.nPeople || 0;
  const k = ci == null ? null : (x.extra[r.id] || [])[ci];
  if (!k) {
    box.innerHTML = mine
      ? `${mine} ${mine === 1 ? 'person' : 'people'} named in this record · move the mouse over a candidate to see the surnames they share`
      : 'no names extracted for this record, so no surnames to compare';
    return;
  }
  const ls = k.last_slice || {};
  const who = `${_escHtml(k.id || '')} ${_escHtml(k.name || k.raw || '')}`;
  const listing = `${ls.as_of ?? ''} ${_escHtml(ls.source || '')}`.trim();
  const sh = k.shared_surnames || [];
  if (!mine) { box.innerHTML = 'no names extracted for this record, so no surnames to compare'; return; }
  if (k.n_people == null) { box.innerHTML = `${who}: no listing to read names from`; return; }
  if (!k.n_people) { box.innerHTML = `${who}: no names extracted for its listing${listing ? ' (' + listing + ')' : ''}`; return; }
  if (!sh.length) {
    box.innerHTML = `<span style="color:#cde;">no shared surname</span> with ${who} · ${mine} named here, ${k.n_people} in its listing${listing ? ' (' + listing + ')' : ''}`;
    return;
  }
  const side = list => list.map(p => `<span class="rxp-pn">${_escHtml(p.name)}</span>` +
    ((p.roles || []).length ? ` <span class="rxp-pr">${_escHtml(p.roles.join(', '))}</span>` : '')).join('<br>');
  box.innerHTML = `<b style="color:#86efac;">${sh.length} shared surname${sh.length === 1 ? '' : 's'}</b> with ${who}` +
    `<table><tr><th>this record · ${mine} named</th><th>the candidate${listing ? ' · ' + listing : ''} · ${k.n_people} named</th></tr>` +
    sh.map(e => `<tr><td>${side(e.a)}</td><td>${side(e.b)}</td></tr>`).join('') + `</table>`;
}

// One click: remember it, show the next record at once, store in the background.
// A click on "successor" only marks (or unmarks) an origin firm; "pass" then
// stores the record as the successor of every marked one.
function _rxpDecide(kind, ci, waited) {
  const x = _rxp;
  if (!x || x.busy || x.naming) return;
  const r = x.queue[x.i];
  if (!r) return;
  // a second click of a double click lands on the NEXT record's button: ignore it
  if (!waited && Date.now() - (x.shownAt || 0) < 350) return;
  const clicked = kind;
  const cands = x.extra[r.id] || [];
  const k = ci != null ? cands[ci] : null;
  if ((kind === 'same' || kind === 'successor') && !k) return;
  if (kind === 'successor') {
    if (Date.now() - (x.markAt[ci] || 0) < 350) return;   // a double click is one mark, not mark + unmark
    x.markAt[ci] = Date.now();
    const at = x.origins.indexOf(ci);
    if (at >= 0) x.origins.splice(at, 1); else x.origins.push(ci);
    _rxpMarkDraw();
    return;
  }
  let ids = null;
  if (x.origins.length) {                                 // origin firms are marked: only "pass" finishes
    if (kind !== 'pass') return;
    ids = x.origins.map(i => (cands[i] || {}).id).filter(Boolean);
    if (!ids.length) return;
    kind = 'successor';
  }
  const entityId = ids ? ids[0] : (k ? k.id : null);
  if (kind === 'new' || kind === 'successor') {           // an entity is about to be made: it needs a name
    const info = x.info[r.id];
    if (info === undefined && x.cand[r.id]) {             // the record's lookup is still on its way: wait for it
      x.busy = true; _rxpStatus();
      x.cand[r.id].then(() => {
        if (_rxp !== x) return;
        x.busy = false; _rxpStatus();
        if (x.queue[x.i] === r) _rxpDecide(clicked, ci, true);
      });
      return;
    }
    if (info && info.mintable === false) { _rxpAskName(r, kind, entityId, ids); return; }
  }
  _rxpCommit(r, kind, entityId, ids, null);
}

function _rxpCommit(r, kind, entityId, ids, typedName) {
  const x = _rxp;
  const h = {r, kind, entityId, entityIds: ids, typedName: typedName || null, done: false, failed: null};
  x.hist.push(h);
  if (kind === 'pass') {
    const list = _rxpPassed(), key = _rxpHeadKey(r);
    if (!list.includes(key)) { list.push(key); _rxpSetPassed(list); }
  } else {
    x.pending++;
    x.chain = x.chain.then(() => _rxpStore(x, h));
  }
  x.i++;
  _rxpRender();
}

// The record on screen has no name an entity could be made from: ask for it.
// The box covers the candidates and leaves the record's crop readable.
function _rxpAskName(r, kind, entityId, ids) {
  const x = _rxp, body = document.querySelector('#rec-express .rxp-body');
  if (!x || !body) return;
  x.naming = {r, kind, entityId, ids};
  document.getElementById('rxp-name')?.remove();
  const what = kind === 'successor' ? 'a successor' : 'new';
  const el = document.createElement('div');
  el.id = 'rxp-name';
  el.innerHTML =
    '<div class="rxp-name-box">' +
      '<div style="font-size:15px;font-weight:600;color:#fde68a;margin-bottom:6px;">This record has no name</div>' +
      `<div style="color:#b6c0d4;font-size:13px;line-height:1.45;margin-bottom:10px;">A new entity needs a name, and none was read for record ${r.id}. ` +
        `Type it as printed. It is added to the record’s other names, and the record is stored as ${what}.</div>` +
      '<input id="rxp-name-in" type="text" maxlength="300" autocomplete="off" spellcheck="false" placeholder="name as printed">' +
      '<div id="rxp-name-err" style="color:#f87171;min-height:16px;margin:4px 0 8px;"></div>' +
      '<div style="display:flex;gap:10px;justify-content:flex-end;">' +
        '<button class="rxp-btn" onclick="_rxpNameCancel()" title="Back to the record, nothing is stored (Esc)">Cancel</button>' +
        `<button class="rxp-btn rxp-new" data-needs="edit" onclick="_rxpNameOk()" title="Store the name and the decision, go to the next (Enter)">Store as ${what}</button>` +
      '</div>' +
    '</div>';
  body.appendChild(el);
  const inp = document.getElementById('rxp-name-in');
  inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); _rxpNameOk(); } });
  inp.focus();
}

function _rxpNameCancel() {
  if (_rxp) _rxp.naming = null;
  document.getElementById('rxp-name')?.remove();
}

function _rxpNameOk() {
  const x = _rxp, n = x && x.naming;
  if (!n) return;
  const inp = document.getElementById('rxp-name-in');
  const v = ((inp && inp.value) || '').replace(/\s+/g, ' ').trim();
  if (!v) {
    const err = document.getElementById('rxp-name-err');
    if (err) err.textContent = 'Type a name first.';
    if (inp) inp.focus();
    return;
  }
  _rxpNameCancel();
  if (x.queue[x.i] !== n.r) return;
  _rxpCommit(n.r, n.kind, n.entityId, n.ids, v);
}

async function _rxpStore(x, h) {
  try {
    const r = await fetch(`${API}/api/project/${encodeURIComponent(_recCtx.project)}/records/resolve`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({gid: h.r.id, outcome: h.kind, entity_id: h.entityId,
                            entity_ids: h.kind === 'successor' ? h.entityIds : null,
                            edge_type: h.kind === 'successor' ? 'successor' : null, source: 'human',
                            typed_name: h.typedName || undefined})});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
    h.done = true;
    const info = x.info[h.r.id];
    if (h.typedName && info) info.mintable = true;       // the record holds the name now, also after an undo
  } catch (e) {
    h.failed = e?.message || String(e);
    showToast(`record ${h.r.id} was NOT stored: ${h.failed}`, 9000);
  }
  x.pending--;
  if (_rxp === x) _rxpStatus();
}

async function _rxpUndo() {
  const x = _rxp;
  if (!x || x.busy || x.naming || !x.hist.length) return;
  x.busy = true; _rxpStatus();
  await x.chain;                                   // the last click must be stored before it can be taken back
  const h = x.hist[x.hist.length - 1];
  try {
    if (h.kind === 'pass') {
      _rxpSetPassed(_rxpPassed().filter(k => k !== _rxpHeadKey(h.r)));
    } else if (h.done) {
      const r = await fetch(`${API}/api/project/${encodeURIComponent(_recCtx.project)}/records/undo-decision`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gid: h.r.id})});
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
    }                                              // a click that was not stored: nothing to take back
    x.hist.pop();
    x.i = Math.max(0, x.queue.indexOf(h.r));
  } catch (e) { showToast('Undo error: ' + (e?.message || e), 9000); }
  x.busy = false;
  if (_rxp === x) _rxpRender();
}

async function _rxpClose() {
  const x = _rxp;
  if (!x || x.closing) return;
  x.closing = true; x.busy = true; _rxpStatus();
  await x.chain;                                   // nothing is lost: wait for the writes still under way
  document.removeEventListener('keydown', _rxpKey);
  document.getElementById('rec-express')?.remove();
  _rxp = null;
  if (x.hist.some(h => h.done)) {                  // the list changed: reload the record browser once
    const first = x.hist.find(h => h.kind === 'pass' || h.failed) || x.hist[x.hist.length - 1];
    _recFocus = {id: first.r.id};
    await openRecordBrowser();
    if (pageData) { await reloadPageData(); drawOverlay(); updatePanel(); }
  }
}
