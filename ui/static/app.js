/* Ctrl+Alt+Build dashboard - vanilla JS, no dependencies. Never uses innerHTML with API data. */
'use strict';

/* ---------- helpers ---------- */
const UNAVAIL = 'unavailable';

function el(tag, attrs, children) {
  const n = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
      else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
      else if (k === 'value') n.value = v;
      else if (v === true) n.setAttribute(k, '');
      else n.setAttribute(k, String(v));
    }
  }
  append(n, children);
  return n;
}
function append(n, children) {
  if (children === null || children === undefined || children === false) return;
  if (Array.isArray(children)) { children.forEach((c) => append(n, c)); return; }
  if (children instanceof Node) { n.appendChild(children); return; }
  const s = String(children);
  if (s === UNAVAIL) n.appendChild(el('span', { class: 'unavail', text: s }));
  else n.appendChild(document.createTextNode(s));
}

function fmtNum(v) {
  if (v === null || v === undefined || typeof v !== 'number' || !isFinite(v)) return UNAVAIL;
  return v.toLocaleString();
}
function fmtDuration(s) {
  if (s === null || s === undefined || typeof s !== 'number' || !isFinite(s)) return UNAVAIL;
  if (s < 60) return (Math.round(s * 10) / 10) + 's';
  const t = Math.round(s);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = t % 60;
  if (h) return h + 'h ' + m + 'm';
  return m + 'm ' + sec + 's';
}
function fmtBytes(b) {
  if (b === null || b === undefined || typeof b !== 'number') return UNAVAIL;
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}
/* Returns a <time> element (local time, ISO in tooltip). Missing timestamps show "-" (not yet happened). */
function fmtTime(iso) {
  if (!iso) return '-';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  return el('time', { datetime: iso, title: iso, text: d.toLocaleString([], { dateStyle: 'short', timeStyle: 'medium' }) });
}
function orU(v) { return v === null || v === undefined || v === '' ? UNAVAIL : v; }
function $(sel, root) { return (root || document).querySelector(sel); }
function sortedCopy(a) { return Array.isArray(a) ? a.slice() : []; }

const PILL = {
  RUNNING: 'blue', PASSED: 'green', COMPLETED: 'green', OK: 'green', APPROVED: 'green', PASS: 'green',
  WAITING_FOR_REVIEW: 'purple', WAITING: 'purple',
  CHANGES_REQUIRED: 'amber', CHANGES: 'amber',
  BLOCKED: 'red', FAILED: 'red', FAIL: 'red', ERROR: 'red',
  PENDING: 'grey', NOT_STARTED: 'grey', NOT_REQUESTED: 'grey',
  CANCELLED: 'rose', REJECTED: 'rose', REJECT: 'rose',
};
const GLYPH = { blue: '●', green: '✓', purple: '⏸', amber: '↻', red: '✕', grey: '○', rose: '⊘' };
function pill(status) {
  const s = status === null || status === undefined || status === '' ? UNAVAIL : String(status);
  const key = s.toUpperCase().replace(/[\s-]+/g, '_');
  const c = PILL[key] || 'grey';
  return el('span', { class: 'pill ' + c }, [el('span', { class: 'ic', 'aria-hidden': 'true', text: GLYPH[c] }), s.replace(/_/g, ' ').toUpperCase()]);
}
/* "5m ago" with the ISO time in the tooltip. Missing timestamp: "-". */
function ago(iso) {
  if (!iso) return '-';
  const t = new Date(iso).getTime();
  if (isNaN(t)) return String(iso);
  const d = Math.max(0, (Date.now() - t) / 1000);
  let txt;
  if (d < 10) txt = 'just now';
  else if (d < 60) txt = Math.round(d) + 's ago';
  else if (d < 3600) txt = Math.round(d / 60) + 'm ago';
  else if (d < 86400) txt = Math.round(d / 3600) + 'h ago';
  else txt = Math.round(d / 86400) + 'd ago';
  return el('time', { datetime: iso, title: iso, text: txt });
}
function skeleton(n) {
  const w = el('div', { class: 'stack', 'aria-busy': 'true', 'aria-label': 'Loading' });
  w.appendChild(el('span', { class: 'skel block' }));
  for (let i = 0; i < (n || 3); i++) w.appendChild(el('span', { class: 'skel line', style: { width: (92 - i * 14) + '%' } }));
  return w;
}
function stageDot(status) {
  const k = String(status || '').toUpperCase();
  if (k === 'RUNNING') return 's-running';
  if (k === 'PASSED' || k === 'COMPLETED') return 's-ok';
  if (['BLOCKED', 'FAILED', 'REJECTED', 'CANCELLED'].includes(k)) return 's-bad';
  if (k === 'WAITING_FOR_REVIEW') return 's-wait';
  return '';
}

/* ---------- storage ---------- */
function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* ignore */ } }
function ssGet(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } }
function ssSet(k, v) { try { sessionStorage.setItem(k, v); } catch (e) { /* ignore */ } }
function ssDel(k) { try { sessionStorage.removeItem(k); } catch (e) { /* ignore */ } }
const KEY_NAME = 'fx.actionKey';

/* ---------- API ---------- */
async function readJson(res) {
  let data = null;
  try { data = await res.json(); } catch (e) { /* non-JSON */ }
  if (!res.ok) {
    const err = new Error((data && data.error) || ('Request failed (HTTP ' + res.status + ')'));
    err.status = res.status;
    throw err;
  }
  return data;
}
async function api(path) {
  const res = await fetch(path, { cache: 'no-store', headers: { Accept: 'application/json' } });
  return readJson(res);
}
async function post(path, body, retried) {
  let key = ssGet(KEY_NAME);
  if (!key) {
    key = await askKey(retried ? 'The action key was rejected. Paste the action key printed in the terminal where the dashboard was started.' : null);
    if (!key) throw new Error('Action key required; nothing was changed.');
    ssSet(KEY_NAME, key);
  }
  let res;
  try {
    res = await fetch(path, {
      method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-Action-Key': key },
      body: JSON.stringify(body || {}),
    });
  } catch (e) { throw new Error('Could not reach the dashboard server.'); }
  if (res.status === 403) {
    ssDel(KEY_NAME);
    if (!retried) return post(path, body, true);
  }
  return readJson(res);
}

/* ---------- layers: dialogs, drawer, toasts ---------- */
const layers = $('#layers');
const stack = []; // {overlay, opener, onClose}
function syncInert() {
  const top = stack.length ? stack[stack.length - 1].overlay : null;
  ['.shell', '#banner', '#toasts'].forEach((s) => {
    const n = $(s); if (n) n.inert = stack.length > 0 && s !== '#toasts';
  });
  stack.forEach((l) => { l.overlay.inert = l.overlay !== top; });
}
function focusables(root) {
  return Array.from(root.querySelectorAll('button, [href], input, select, textarea, summary, [tabindex]:not([tabindex="-1"])'))
    .filter((n) => !n.disabled && !n.hidden && n.offsetParent !== null);
}
function openLayer(overlay, box, opts) {
  opts = opts || {};
  const entry = { overlay, opener: document.activeElement, onClose: opts.onClose };
  stack.push(entry);
  layers.appendChild(overlay);
  syncInert();
  overlay.addEventListener('mousedown', (e) => { if (e.target === overlay && !opts.sticky) close(); });
  overlay.addEventListener('keydown', (e) => {
    if (e.key === 'Tab') {
      const f = focusables(box);
      if (!f.length) { e.preventDefault(); return; }
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || !box.contains(document.activeElement))) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (document.activeElement === last || !box.contains(document.activeElement))) { e.preventDefault(); first.focus(); }
    }
  });
  function close() {
    const i = stack.indexOf(entry);
    if (i < 0) return;
    stack.splice(i, 1);
    overlay.remove();
    syncInert();
    if (entry.opener && entry.opener.isConnected && typeof entry.opener.focus === 'function') entry.opener.focus();
    if (entry.onClose) entry.onClose();
  }
  entry.close = close;
  const f = opts.initialFocus || focusables(box)[0] || box;
  setTimeout(() => f.focus(), 0);
  return close;
}
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && stack.length) { e.preventDefault(); stack[stack.length - 1].close(); }
});
let dlgSeq = 0;
/* dialog({title, body, footer, wide, onClose}) -> {close, box, body} */
function dialog(o) {
  const id = 'dlg-' + (++dlgSeq);
  const closeBtn = el('button', { type: 'button', class: 'btn small', 'aria-label': 'Close dialog', text: 'Close' });
  const bodyEl = el('div', { class: 'dbody' }, o.body);
  const box = el('div', { class: 'dialog' + (o.wide ? ' wide' : ''), role: o.alert ? 'alertdialog' : 'dialog', 'aria-modal': 'true', 'aria-labelledby': id }, [
    el('header', null, [el('h2', { id, text: o.title }), closeBtn]),
    bodyEl,
    o.footer ? el('footer', null, o.footer) : null,
  ]);
  const overlay = el('div', { class: 'overlay' }, box);
  const close = openLayer(overlay, box, { onClose: o.onClose, sticky: o.sticky, initialFocus: o.initialFocus || bodyEl.querySelector('input, textarea, select') });
  closeBtn.addEventListener('click', close);
  return { close, box, body: bodyEl };
}
/* formDialog: confirm/submit dialog; submit button enabled only while validate() is true. */
function formDialog(o) {
  const cancel = el('button', { type: 'button', class: 'btn', text: o.cancelLabel || 'Cancel' });
  const ok = el('button', { type: 'button', class: 'btn ' + (o.danger ? 'danger' : 'primary'), text: o.confirmLabel || 'Confirm' });
  const errBox = el('div', { class: 'errbox', role: 'alert', hidden: true });
  const footer = o.noConfirm ? [cancel] : [cancel, ok];
  const d = dialog({ title: o.title, body: [o.content, errBox], footer, wide: o.wide, alert: o.danger });
  cancel.addEventListener('click', d.close);
  const refresh = () => { ok.disabled = !(o.validate ? o.validate() : true); };
  d.box.addEventListener('input', refresh);
  d.box.addEventListener('change', refresh);
  refresh();
  ok.addEventListener('click', async () => {
    if (ok.disabled) return;
    ok.disabled = true; errBox.hidden = true;
    try { await o.onSubmit(); d.close(); }
    catch (e) { errBox.textContent = e.message; errBox.hidden = false; refresh(); }
  });
  return d;
}
/* drawer({title, body, footer, wide, onClose}) -> {close, box, body}: right-side sliding panel with scrim. */
function drawer(o) {
  const id = 'drw-' + (++dlgSeq);
  const closeB = el('button', { type: 'button', class: 'btn small', 'aria-label': 'Close ' + o.title, text: 'Close' });
  const bodyEl = el('div', { class: 'dbody' }, o.body);
  const box = el('div', { class: 'drawer' + (o.wide ? ' wide' : ''), role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': id }, [
    el('header', null, [el('h2', { id, text: o.title }), closeB]),
    bodyEl,
    o.footer ? el('footer', null, o.footer) : null,
  ]);
  const overlay = el('div', { class: 'overlay drawer-overlay' }, box);
  const close = openLayer(overlay, box, { onClose: o.onClose, initialFocus: closeB });
  closeB.addEventListener('click', close);
  return { close, box, body: bodyEl };
}
function askKey(message) {
  return new Promise((resolve) => {
    let done = false;
    const input = el('input', { type: 'password', id: 'key-input', autocomplete: 'off', spellcheck: 'false' });
    const ok = el('button', { type: 'button', class: 'btn primary', text: 'Use key' });
    const cancel = el('button', { type: 'button', class: 'btn', text: 'Cancel' });
    const d = dialog({
      title: 'Action key required',
      body: [
        message ? el('div', { class: 'errbox', role: 'alert', text: message }) : null,
        el('p', { text: 'Paste the action key printed in the terminal where the dashboard was started' }),
        el('div', { class: 'field' }, [el('label', { for: 'key-input', text: 'Action key' }), input]),
        el('p', { class: 'muted', text: 'It is kept only for this browser tab (session) and sent only with actions.' }),
      ],
      footer: [cancel, ok], initialFocus: input,
      onClose: () => { if (!done) { done = true; resolve(null); } },
    });
    const submit = () => { const v = input.value.trim(); if (!v) return; done = true; d.close(); resolve(v); };
    ok.addEventListener('click', submit);
    cancel.addEventListener('click', d.close);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
  });
}
function toast(msg, kind) {
  const t = el('div', { class: 'toast ' + (kind || 'ok'), text: msg });
  $('#toasts').appendChild(t);
  setTimeout(() => t.remove(), kind === 'err' ? 9000 : 5000);
}
async function act(label, fn) {
  try { const r = await fn(); toast(label + ': done'); pollNow(); return r; }
  catch (e) { toast(label + ' failed: ' + e.message, 'err'); throw e; }
}

/* ---------- table helpers ---------- */
function table(headers, rows, opts) {
  opts = opts || {};
  const num = opts.num || [];
  const head = el('tr', null, headers.map((h, i) => el('th', { scope: 'col', class: num.includes(i) ? 'num' : '', text: h })));
  const body = rows.map((r) => el('tr', null, r.map((c, i) => el('td', { class: num.includes(i) ? 'num' : '' }, c))));
  const t = el('table', opts.cls ? { class: opts.cls } : null, [el('thead', null, head), el('tbody', null, body)]);
  if (opts.caption) t.insertBefore(el('caption', { class: 'muted', text: opts.caption, style: { captionSide: 'top', textAlign: 'left', padding: '4px 10px' } }), t.firstChild);
  return el('div', { class: 'tablewrap', role: 'region', tabindex: '0', 'aria-label': opts.label || 'Table (scrollable)' }, t);
}
function emptyNote(t) { return el('p', { class: 'muted', text: t }); }
function kv(k, v) { return el('div', { class: 'kv' }, [el('span', { class: 'k', text: k }), el('span', { class: 'v' }, v)]); }
function tile(k, v, small) {
  const isU = v === UNAVAIL;
  return el('div', { class: 'tile' }, [el('div', { class: 'k', text: k }), el('div', { class: 'v' + (small ? ' small' : '') + (isU ? ' unavail' : '') }, v)]);
}

/* ---------- state ---------- */
const state = {
  overview: null, job: null, tokens: null, tokensFor: null, settings: null,
  selected: lsGet('fx.run') || '', tab: lsGet('fx.tab') || 'overview',
  expanded: new Set(), eventsOpen: false, logsOpen: false,
  pkg: null, lastSig: {}, failed: false,
};
const params = new URLSearchParams(location.search);
if (params.get('theme') === 'dark' || params.get('theme') === 'light') document.documentElement.setAttribute('data-theme', params.get('theme'));
if (['overview', 'workflow', 'tokens'].includes(params.get('tab'))) state.tab = params.get('tab');
if (params.get('tab') === 'tokenburn') state.tab = 'tokens';
if (params.get('job')) state.selected = params.get('job');
const keyOf = (id) => (state.job ? state.job.id : '') + ':' + id;
const expandIds = (params.get('expand') || '').split(',').filter(Boolean);

/* ---------- panel rendering with state preservation ---------- */
function renderPanel(name, sig, build) {
  if (state.lastSig[name] === sig) return;
  state.lastSig[name] = sig;
  const panel = $('#panel-' + name);
  const sy = window.scrollY;
  const active = document.activeElement;
  const fk = active && panel.contains(active) ? active.getAttribute('data-fk') : null;
  const scrolls = Array.from(panel.querySelectorAll('.tablewrap, pre.text, .events ol')).map((n) => [n.scrollLeft, n.scrollTop]);
  panel.replaceChildren(build());
  Array.from(panel.querySelectorAll('.tablewrap, pre.text, .events ol')).forEach((n, i) => {
    if (scrolls[i]) { n.scrollLeft = scrolls[i][0]; n.scrollTop = scrolls[i][1]; }
  });
  if (fk) { const n = panel.querySelector('[data-fk="' + CSS.escape(fk) + '"]'); if (n) n.focus({ preventScroll: true }); }
  window.scrollTo(0, sy);
}
function fk(node, key) { node.setAttribute('data-fk', key); return node; }

/* ---------- header: run selector, tabs ---------- */
const sel = $('#run-select');
function renderSelector() {
  const jobs = state.overview ? state.overview.jobs : [];
  const sig = JSON.stringify(jobs.map((j) => [j.id, j.status])) + '|' + state.selected;
  if (state.lastSig.sel === sig) return;
  state.lastSig.sel = sig;
  sel.replaceChildren();
  if (!jobs.length) sel.appendChild(el('option', { value: '', text: 'No runs' }));
  jobs.forEach((j) => sel.appendChild(el('option', { value: j.id, text: j.id + ' - ' + j.status })));
  sel.value = state.selected;
}
sel.addEventListener('change', () => selectRun(sel.value));
function selectRun(id) {
  state.selected = id;
  lsSet('fx.run', id);
  state.job = null; state.tokens = null; state.tokensFor = null; state.pkg = null;
  state.lastSig.workflow = state.lastSig.tokens = state.lastSig.overview = null;
  renderAll(); pollNow();
}
function setTab(tab, focus) {
  state.tab = tab; lsSet('fx.tab', tab);
  document.querySelectorAll('[role=tab]').forEach((t) => {
    const on = t.dataset.tab === tab;
    t.setAttribute('aria-selected', on ? 'true' : 'false');
    t.tabIndex = on ? 0 : -1;
    if (on && focus) t.focus();
  });
  document.querySelectorAll('[role=tabpanel]').forEach((p) => { p.hidden = p.id !== 'panel-' + tab; });
  renderAll(); pollNow();
}
$('#tablist').addEventListener('click', (e) => { const t = e.target.closest('[role=tab]'); if (t) setTab(t.dataset.tab); });
$('#tablist').addEventListener('keydown', (e) => {
  const tabs = Array.from(document.querySelectorAll('[role=tab]'));
  let i = tabs.findIndex((t) => t.dataset.tab === state.tab);
  if (e.key === 'ArrowDown' || e.key === 'ArrowRight') i = (i + 1) % tabs.length;
  else if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') i = (i + tabs.length - 1) % tabs.length;
  else if (e.key === 'Home') i = 0;
  else if (e.key === 'End') i = tabs.length - 1;
  else return;
  e.preventDefault(); setTab(tabs[i].dataset.tab, true);
});

/* ---------- file viewer ---------- */
function openFile(jobId, path) {
  const pre = el('pre', { class: 'text', tabindex: '0', 'aria-busy': 'true', text: 'Loading...' });
  const note = el('div', { class: 'notice warn', hidden: true, text: 'This file was truncated by the server (200 KB limit); only the beginning is shown.' });
  const copy = el('button', { type: 'button', class: 'btn', text: 'Copy', disabled: true });
  const meta = el('p', { class: 'muted', text: path });
  const closeB = el('button', { type: 'button', class: 'btn', text: 'Close' });
  const d = drawer({ title: 'File: ' + path.split('/').pop(), body: [meta, note, pre], footer: [copy, closeB], wide: true });
  closeB.addEventListener('click', d.close);
  copy.addEventListener('click', async () => {
    const text = pre.textContent;
    try { await navigator.clipboard.writeText(text); toast('Copied to clipboard'); }
    catch (e) {
      const ta = el('textarea', { style: { position: 'fixed', opacity: '0' } }); ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); toast('Copied to clipboard'); } catch (e2) { toast('Copy failed', 'err'); }
      ta.remove();
    }
  });
  api('/api/jobs/' + encodeURIComponent(jobId) + '/file?path=' + encodeURIComponent(path)).then((r) => {
    pre.removeAttribute('aria-busy'); pre.textContent = r.text === null || r.text === undefined ? UNAVAIL : r.text;
    meta.textContent = r.path + ' - ' + fmtBytes(r.size);
    note.hidden = !r.truncated; copy.disabled = false;
  }).catch((e) => { pre.textContent = 'Could not load file: ' + e.message; });
}
function fileLink(jobId, path, label) {
  if (!path) return UNAVAIL;
  return el('button', { type: 'button', class: 'linkbtn', title: 'Open ' + path, onclick: () => openFile(jobId, path), text: label || path });
}

/* ---------- Overview ---------- */
function selectedSummary() {
  const jobs = state.overview ? state.overview.jobs : [];
  return jobs.find((j) => j.id === state.selected) || null;
}
function startCta(big) {
  return fk(el('button', { type: 'button', class: 'btn primary' + (big ? ' big' : ''), text: 'Start new run', onclick: startFlow }), 'cta-start');
}
const PIPE_LABEL = ['Planner', 'QA Analysis', 'Builder', 'Verification', 'Ship'];
function stageTone(status) {
  const k = String(status || '').toUpperCase();
  if (k === 'RUNNING') return 'st-run';
  if (k === 'PASSED' || k === 'COMPLETED') return 'st-good';
  if (['BLOCKED', 'FAILED', 'REJECTED', 'CANCELLED'].includes(k)) return 'st-crit';
  if (k === 'WAITING_FOR_REVIEW') return 'st-wait';
  if (k === 'CHANGES_REQUIRED') return 'st-warn';
  return 'st-idle';
}
/* Horizontal 5-stage pipeline strip. Uses the job detail when it is loaded for this run, else only the counts. */
function pipelineStrip(j, job, agentsRunning) {
  const stages = job && job.id === j.id ? (job.stages || []) : [];
  const items = PIPE_LABEL.map((label, i) => {
    const st = stages[i] || null;
    const status = st ? st.status : (j.progress && i < j.progress.done ? 'PASSED' : 'PENDING');
    const tone = stageTone(status);
    const running = tone === 'st-run' && agentsRunning;
    return el('li', { class: 'pstage ' + tone }, [
      el('span', { class: 'node', 'aria-hidden': 'true', text: tone === 'st-good' ? '✓' : String(i + 1) }),
      el('span', { class: 'pname', text: st ? st.label : label }),
      pill(status),
      running ? el('span', { class: 'running-tag', text: 'agent running' }) : null,
      st && st.duration_s !== null && st.duration_s !== undefined ? el('span', { class: 'pdur', text: fmtDuration(st.duration_s) }) : null,
    ]);
  });
  return el('ol', { class: 'pipeline', 'aria-label': 'Pipeline stages' }, items);
}
function miniProgress(p) {
  if (!p || !p.total) return UNAVAIL;
  const pct = Math.round((p.done / p.total) * 100);
  return el('div', { class: 'mini' + (pct === 100 ? ' ok' : ''), title: p.done + ' of ' + p.total + ' stages' }, [
    el('div', { class: 'track', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': String(pct), 'aria-label': 'Stage progress' }, el('div', { class: 'fill', style: { width: pct + '%' } })),
    el('span', { class: 'pct', text: p.done + '/' + p.total }),
  ]);
}
function svgLogo() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 32 32');
  const r = document.createElementNS(ns, 'rect'); r.setAttribute('width', '32'); r.setAttribute('height', '32'); r.setAttribute('rx', '8'); r.setAttribute('fill', '#6d8bff');
  const p = document.createElementNS(ns, 'text'); p.setAttribute('x', '16'); p.setAttribute('y', '20.5'); p.setAttribute('text-anchor', 'middle'); p.setAttribute('font-weight', '800'); p.setAttribute('font-size', '11.5'); p.setAttribute('fill', '#fff'); p.textContent = 'CAB';
  svg.append(r, p);
  return svg;
}
function renderOverview() {
  const ov = state.overview;
  const job = state.job && state.job.id === state.selected ? state.job : null;
  renderPanel('overview', JSON.stringify(ov ? [ov.jobs, ov.current, ov.mode, state.selected, job && job.stages && job.stages.map((s) => [s.id, s.status, s.duration_s]), Math.floor(Date.now() / 30000), state.learning && state.learning.summary] : null), () => {
    const wrap = el('div', { class: 'stack' });
    if (!ov) { wrap.appendChild(skeleton(4)); return wrap; }
    wrap.appendChild(el('div', { class: 'view-head' }, el('div', null, [el('h1', { text: 'Factory overview' }), el('p', { text: 'Live view of Ctrl+Alt+Build runs. Every value comes from the job records; nothing is estimated.' })])));
    if (!ov.jobs.length) {
      wrap.appendChild(el('div', { class: 'empty-state' }, [
        el('span', { 'aria-hidden': 'true' }, svgLogo()),
        el('h2', { text: 'No runs yet' }),
        el('p', { text: 'Start your first run: describe what should be built and point Ctrl+Alt+Build at the repositories. The Planner, QA Analysis, Builder, Verification and Ship stages then run in order.' }),
        startCta(true),
      ]));
      wrap.appendChild(learningCard());  // what the brain has learned is useful even before the first run
      return wrap;
    }
    const j = selectedSummary();
    if (j) {
      const pct = j.progress && j.progress.total ? Math.round((j.progress.done / j.progress.total) * 100) : 0;
      const running = !!(j.active_agents && j.active_agents.length);
      const card = el('div', { class: 'card' });
      card.append(
        el('div', { class: 'cardhead' }, [
          el('h2', { text: (ov.current === j.id ? 'Current run: ' : 'Selected run: ') + j.id }), pill(j.status),
          el('span', { class: 'muted', text: 'Mode: ' + orU(ov.mode) }),
          el('span', { class: 'spacer' }),
          fk(el('button', { type: 'button', class: 'btn small', text: 'Open workflow', onclick: () => setTab('workflow') }), 'open-wf'),
        ]),
        el('div', { class: 'notice', title: j.requirement || '', text: j.requirement || UNAVAIL }),
        pipelineStrip(j, job, running),
        el('div', { class: 'muted small', text: (j.progress ? j.progress.done : UNAVAIL) + ' of ' + (j.progress ? j.progress.total : 5) + ' stages done (' + pct + '%)' }),
        el('div', { class: 'grid' }, [
          kv('Current stage', orU(j.stage_label)),
          kv('Driver', j.driver_alive ? 'driver running' : 'driver not running'),
          kv('Tasks', j.tasks ? ('done ' + j.tasks.done + ' / pending ' + j.tasks.pending + ' / blocked ' + j.tasks.blocked + ' (of ' + j.tasks.total + ')') : UNAVAIL),
          kv('QA review', j.qa ? [pill(j.qa.status), ' round ' + orU(j.qa.round) + ' of ' + orU(j.qa.limit)] : UNAVAIL),
          kv('Verification', j.verification ? pill(j.verification.status) : UNAVAIL),
          kv('Ship', j.ship ? pill(j.ship.status) : UNAVAIL),
          kv('Started', fmtTime(j.created_at)), kv('Updated', fmtTime(j.updated_at)),
        ]),
        el('div', { class: 'sub' }, [
          el('h4', { text: 'Active agents' }),
          j.active_agents && j.active_agents.length
            ? table(['Agent', 'Task', 'Model', 'Started'], j.active_agents.map((a) => [a.agent, orU(a.task), orU(a.model), fmtTime(a.started_at)]), { label: 'Active agents' })
            : emptyNote('No agents are running right now.'),
        ]),
      );
      wrap.appendChild(card);
    }

    const head = el('div', { class: 'cardhead' }, [el('h2', { text: 'Recent runs' }), el('span', { class: 'spacer' }),
      fk(el('button', { type: 'button', class: 'btn small', text: 'Clear past runs', onclick: clearFlow }), 'clear')]);
    const rows = ov.jobs.map((r) => {
      const acts = [fk(el('button', { type: 'button', class: 'btn small', text: 'View', 'aria-label': 'View ' + r.id, onclick: () => { selectRun(r.id); setTab('workflow'); } }), 'view-' + r.id)];
      // a BLOCKED job needs a person to unblock it first; the server refuses Resume then
      if (!r.terminal && !r.driver_alive && r.status !== 'BLOCKED') acts.push(fk(el('button', { type: 'button', class: 'btn small', text: 'Resume', 'aria-label': 'Resume ' + r.id, onclick: () => resumeRun(r.id) }), 'resume-' + r.id));
      if (r.active) acts.push(fk(el('button', { type: 'button', class: 'btn small', text: 'Cancel', 'aria-label': 'Cancel ' + r.id, onclick: () => cancelFlow(r.id) }), 'cancel-' + r.id));
      if (r.terminal) acts.push(fk(el('button', { type: 'button', class: 'btn small danger', text: 'Delete', 'aria-label': 'Delete ' + r.id, onclick: () => deleteFlow(r.id) }), 'delete-' + r.id));
      const req = (r.requirement || '').slice(0, 120);
      return [
        el('span', { class: 'mono', text: r.id }), pill(r.status), orU(r.stage_label),
        miniProgress(r.progress),
        ago(r.created_at), ago(r.updated_at),
        el('span', { class: 'wrapcell', title: r.requirement || '', text: req || UNAVAIL }),
        el('div', { class: 'actions' }, acts),
      ];
    });
    wrap.appendChild(el('div', { class: 'card' }, [head, table(['Run', 'Status', 'Stage', 'Progress', 'Started', 'Updated', 'Requirement', 'Actions'], rows, { label: 'Recent runs', cls: 'runs-table' })]));
    wrap.appendChild(learningCard());
    return wrap;
  });
}
function learningCard() {
  const L = state.learning;
  const head = el('div', { class: 'cardhead' }, [el('h2', { text: 'Self-learning brain' }), el('span', { class: 'spacer' }),
    fk(el('button', { type: 'button', class: 'btn small danger', text: 'Clear learned lessons', onclick: clearLessonsFlow }), 'clear-lessons')]);
  if (!L) return el('div', { class: 'card' }, [head, emptyNote('Learning data is ' + UNAVAIL + '.')]);
  const s = L.summary || {};
  const kids = [head,
    el('p', { class: 'muted', text: 'After every run the factory mines what went wrong, a brain agent proposes more, and the best lessons are added to the right agents\u2019 instructions on the next run. Nobody approves them; unsafe or unhelpful lessons are rejected or switched off automatically.' }),
    el('div', { class: 'grid' }, [kv('Active lessons', fmtNum(s.active) + ' of ' + fmtNum(s.lessons)),
      kv('From code / from the brain', fmtNum((s.by_source || {}).mined) + ' / ' + fmtNum((s.by_source || {}).brain)),
      kv('Times given to agents', fmtNum(s.uses)), kv('Helped / did not help', fmtNum(s.wins) + ' / ' + fmtNum(s.losses))])];
  kids.push(el('div', { class: 'sub' }, [el('h4', { text: 'Learning curve (per run)' }), L.runs && L.runs.length
    ? table(['Run', 'Outcome', 'Agent runs', 'Refused', 'QA review rounds', 'Fix rounds', 'Lessons given'],
      L.runs.map((r) => [el('span', { class: 'mono', text: r.job }), pill(r.status), fmtNum(r.agent_runs), fmtNum(r.rejected_runs), fmtNum(r.qa_review_rounds), fmtNum(r.fix_rounds), fmtNum(r.lessons_given)]), { num: [2, 3, 4, 5, 6], label: 'Learning curve' })
    : emptyNote('No runs have been learned from yet. Fewer refused runs and fix rounds over time is the sign it is working.')]));
  kids.push(el('div', { class: 'sub' }, [el('h4', { text: 'Lessons' }), L.lessons && L.lessons.length
    ? table(['ID', 'For', 'Lesson', 'Source', 'Score', 'Used', 'Helped', 'On'],
      L.lessons.map((l) => [el('span', { class: 'mono', text: l.id }), (l.agents || []).join(', '), el('span', { class: 'wrapcell', title: l.guidance || '', text: l.guidance }), l.source, Number(l.score).toFixed(2), fmtNum(l.uses), fmtNum(l.wins), l.active ? 'yes' : 'off']), { num: [4, 5, 6], label: 'Lessons' })
    : emptyNote('No lessons yet.')]));
  return el('div', { class: 'card' }, kids);
}
function clearLessonsFlow() {
  const input = el('input', { type: 'text', id: 'confirm-text', autocomplete: 'off', spellcheck: 'false' });
  formDialog({
    title: 'Clear learned lessons', danger: true, confirmLabel: 'Clear lessons',
    content: [el('p', { text: 'All lessons and the learning curve are deleted. Past runs and the factory itself are not touched. The brain starts again from nothing.' }),
      el('div', { class: 'field' }, [el('label', { for: 'confirm-text', text: 'Type "CLEAR LESSONS" to confirm' }), input])],
    validate: () => input.value === 'CLEAR LESSONS',
    onSubmit: () => act('Clear lessons', () => post('/api/learning/clear', { confirm: input.value })),
  });
}
function resumeRun(id) { act('Resume ' + id, () => post('/api/jobs/' + encodeURIComponent(id) + '/resume', {})).catch(() => {}); }
function cancelFlow(id) {
  const ta = el('textarea', { id: 'cancel-reason', rows: '3' });
  formDialog({
    title: 'Cancel ' + id, danger: true, confirmLabel: 'Cancel run', cancelLabel: 'Keep running',
    content: [el('p', { text: 'This marks ' + id + ' as CANCELLED and stops its driver process. Work already done is kept.' }),
      el('div', { class: 'field' }, [el('label', { for: 'cancel-reason', text: 'Reason (optional)' }), ta])],
    onSubmit: () => act('Cancel ' + id, () => post('/api/jobs/' + encodeURIComponent(id) + '/cancel', { reason: ta.value.trim() })),
  });
}
async function deleteFlow(id) {
  let p;
  try { p = await api('/api/jobs/' + encodeURIComponent(id) + '/delete-preview'); }
  catch (e) { toast('Delete preview failed: ' + e.message, 'err'); return; }
  const input = el('input', { type: 'text', id: 'confirm-text', autocomplete: 'off', spellcheck: 'false' });
  const content = [
    el('div', { class: 'grid' }, [kv('Run', p.job_id), kv('Status', pill(p.status)), kv('Files', fmtNum(p.total_files)), kv('Size', fmtBytes(p.total_bytes))]),
    el('div', null, [el('h4', { text: 'Worktrees' }), p.worktrees && p.worktrees.length
      ? el('ul', { class: 'plain' }, p.worktrees.map((w) => el('li', null, [el('span', { class: 'mono', text: w.path }), ' - ' + w.action])))
      : emptyNote('No worktrees.')]),
  ];
  if (p.blockers && p.blockers.length) content.push(el('div', { class: 'errbox', role: 'alert' }, [el('strong', { text: 'Cannot delete:' }), el('ul', null, p.blockers.map((b) => el('li', { text: b })))]));
  const list = (title, arr) => arr && arr.length ? el('details', null, [el('summary', { text: title + ' (' + arr.length + ')' }), el('ul', { class: 'plain' }, arr.map((f) => el('li', { class: 'mono', text: f.path + ' (' + fmtBytes(f.size) + ')' })))]) : null;
  content.push(list('Artifacts to delete', p.artifacts), list('Logs to delete', p.logs));
  if (p.deletable) content.push(el('div', { class: 'field' }, [el('label', { for: 'confirm-text', text: 'Type ' + id + ' to confirm' }), input]));
  formDialog({
    title: 'Delete ' + id, danger: true, confirmLabel: 'Delete permanently', content, noConfirm: !p.deletable, wide: true,
    validate: () => input.value === id,
    onSubmit: async () => {
      await act('Delete ' + id, () => post('/api/jobs/' + encodeURIComponent(id) + '/delete', { confirm: input.value }));
    },
  });
}
async function clearFlow() {
  let p;
  try { p = await api('/api/runs/clear-preview'); }
  catch (e) { toast('Clear preview failed: ' + e.message, 'err'); return; }
  const need = 'CLEAR ' + p.count;
  const input = el('input', { type: 'text', id: 'confirm-text', autocomplete: 'off', spellcheck: 'false' });
  const content = [];
  const blockers = p.blockers || [];
  if (!p.count) content.push(emptyNote('There are no finished runs to clear.'));
  else content.push(el('p', { text: p.count + ' finished run(s) will be deleted permanently:' }), table(['Run', 'Status', 'Files', 'Size'], p.jobs.map((j) => [el('span', { class: 'mono', text: j.id }), pill(j.status), fmtNum(j.files), fmtBytes(j.bytes)]), { label: 'Runs to delete' }));
  if (p.excluded_active && p.excluded_active.length) content.push(el('div', { class: 'notice' }, ['Not touched (still active): ', p.excluded_active.join(', ')]));
  if (blockers.length) content.push(el('div', { class: 'errbox', role: 'alert' }, [el('strong', { text: 'Cannot clear:' }), el('ul', null, blockers.map((b) => el('li', { text: b })))]));
  const can = p.count > 0 && !blockers.length;
  if (can) content.push(el('div', { class: 'field' }, [el('label', { for: 'confirm-text', text: 'Type "' + need + '" to confirm' }), input]));
  formDialog({
    title: 'Clear past runs', danger: true, confirmLabel: 'Delete ' + p.count + ' run(s)', content, noConfirm: !can, wide: true,
    validate: () => input.value === need,
    onSubmit: () => act('Clear runs', () => post('/api/runs/clear', { confirm: input.value })),
  });
}

/* ---------- Start new run ---------- */
function startFlow() {
  const req = el('textarea', { id: 'req-text', rows: '5', placeholder: 'Describe what should be built' });
  const rowsBox = el('div');
  let n = 0;
  function addRow() {
    const i = ++n;
    const nameIn = el('input', { type: 'text', id: 'rn-' + i, 'data-f': 'name', placeholder: 'app' });
    const pathIn = el('input', { type: 'text', id: 'rp-' + i, 'data-f': 'path', placeholder: 'C:/work/app' });
    const cmdIn = el('input', { type: 'text', id: 'rc-' + i, 'data-f': 'cmd', placeholder: 'pnpm test' });
    const row = el('div', { class: 'reporow' }, [
      el('div', { class: 'field' }, [el('label', { for: 'rn-' + i, text: 'Repository name' }), nameIn]),
      el('div', { class: 'field' }, [el('label', { for: 'rp-' + i, text: 'Path' }), pathIn]),
      el('div', { class: 'field' }, [el('label', { for: 'rc-' + i, text: 'Build command' }), cmdIn]),
      el('button', { type: 'button', class: 'btn small', text: 'Remove', 'aria-label': 'Remove repository row ' + i, onclick: () => { row.remove(); d.box.dispatchEvent(new Event('input')); } }),
    ]);
    rowsBox.appendChild(row);
  }
  const addBtn = el('button', { type: 'button', class: 'btn', text: 'Add repository', onclick: () => { addRow(); } });
  const collect = () => Array.from(rowsBox.children).map((r) => ({
    name: r.querySelector('[data-f=name]').value.trim(), path: r.querySelector('[data-f=path]').value.trim(), cmd: r.querySelector('[data-f=cmd]').value.trim(),
  })).filter((r) => r.name || r.path || r.cmd);
  addRow();
  const d = formDialog({
    title: 'Start new run', confirmLabel: 'Start run', wide: true,
    content: [el('div', { class: 'field' }, [el('label', { for: 'req-text', text: 'Requirement' }), req]),
      el('h3', { text: 'Repositories' }), rowsBox, addBtn],
    validate: () => { const r = collect(); return req.value.trim().length > 0 && r.length > 0 && r.every((x) => x.name && x.path); },
    onSubmit: async () => {
      const rs = collect();
      const body = { requirement: req.value.trim(), repos: rs.map((r) => ({ name: r.name, path: r.path })), build_cmds: {} };
      rs.forEach((r) => { if (r.cmd) body.build_cmds[r.name] = r.cmd; });
      const res = await act('Start run', () => post('/api/runs/start', body));
      if (res && res.job_id) { selectRun(res.job_id); }
    },
  });
}

/* ---------- Workflow ---------- */
function stageKind(id) {
  id = String(id || '').toLowerCase();
  if (id.includes('qa')) return 'qa';
  if (id.includes('build')) return 'builder';
  if (id.includes('verif')) return 'verification';
  if (id.includes('ship')) return 'ship';
  return 'planner';
}
function agentRows(job, st) {
  return st.agents.map((a) => [
    el('span', { class: 'mono', text: a.invocation }), a.agent, orU(a.task), pill(a.status),
    a.model ? a.model + (a.actual_model && a.actual_model !== a.model ? ' / ' + a.actual_model : '') : (a.actual_model || UNAVAIL),
    fmtTime(a.started_at), fmtTime(a.ended_at), fmtDuration(a.duration_s),
    a.attempt === null || a.attempt === undefined ? '-' : String(a.attempt),
    a.tokens ? fmtNum(a.tokens.total) : UNAVAIL,
  ]);
}
function logsForStage(job, st) {
  const kind = stageKind(st.id);
  const tr = new Set((st.agents || []).map((a) => a.transcript).filter(Boolean));
  const invs = (st.agents || []).map((a) => a.invocation).filter(Boolean);
  return (job.logs || []).filter((l) => tr.has(l.path) || invs.some((i) => l.path.includes(i)) || (kind === 'builder' && /build/i.test(l.path)));
}
/* One-line health summary so a stage need not be expanded: "2 agents, 1 failed, 4 artifacts". */
function stageSummary(st) {
  const ag = st.agents || [];
  const failed = ag.filter((a) => /fail|error/i.test(String(a.status || ''))).length;
  const running = ag.filter((a) => /running|started|in_progress/i.test(String(a.status || ''))).length;
  const errs = (st.errors || []).length;
  const arts = (st.artifacts || []).length;
  const parts = [ag.length + (ag.length === 1 ? ' agent' : ' agents')];
  if (running) parts.push(running + ' running');
  const bits = [parts.join(', ')];
  const out = el('span', { class: 'summary' });
  out.appendChild(document.createTextNode(parts.join(', ')));
  if (failed) out.appendChild(el('span', { class: 'bad', text: ', ' + failed + ' failed' }));
  if (errs) out.appendChild(el('span', { class: 'bad', text: ', ' + errs + (errs === 1 ? ' error' : ' errors') }));
  out.appendChild(document.createTextNode(', ' + arts + (arts === 1 ? ' artifact' : ' artifacts')));
  void bits;
  return out;
}
function buildStage(job, st) {
  const k = job.id + ':' + st.id;
  const open = state.expanded.has(k);
  const bodyId = 'stage-body-' + st.id;
  const kind = stageKind(st.id);
  const head = fk(el('button', { type: 'button', class: 'stage-head', 'aria-expanded': open ? 'true' : 'false', 'aria-controls': bodyId }, [
    el('span', { class: 'chev', 'aria-hidden': 'true', text: '\u25B8' }),
    el('span', { class: 'title', text: st.label }), pill(st.status), stageSummary(st),
    el('span', { class: 'meta' }, [fmtDuration(st.duration_s), st.started_at ? ' - started ' : '', st.started_at ? fmtTime(st.started_at) : '']),
  ]), 'stage-' + st.id);
  const body = el('div', { class: 'stage-body', id: bodyId, hidden: !open });
  const meta = el('div', { class: 'grid' }, [kv('Start', fmtTime(st.started_at)), kv('End', fmtTime(st.ended_at)), kv('Duration', fmtDuration(st.duration_s))]);
  body.appendChild(meta);
  if (st.note) body.appendChild(el('p', { text: st.note }));
  if (kind === 'qa') body.appendChild(qaExtra(job, st));
  if (kind === 'builder') body.appendChild(builderExtra(job));
  if (kind === 'verification') body.appendChild(verifExtra(job));
  if (kind === 'ship') body.appendChild(shipExtra(job, st));
  body.appendChild(el('div', { class: 'sub' }, [el('h4', { text: 'Agents' }), st.agents && st.agents.length
    ? table(['Invocation', 'Agent', 'Task', 'Status', 'Model / actual', 'Start', 'End', 'Duration', 'Attempt', 'Tokens'], agentRows(job, st), { num: [8, 9], label: st.label + ' agents' })
    : emptyNote('No agent invocations yet.')]));
  body.appendChild(el('div', { class: 'sub' }, [el('h4', { text: 'Artifacts' }), st.artifacts && st.artifacts.length
    ? el('ul', { class: 'plain' }, st.artifacts.map((a) => el('li', null, [fileLink(job.id, a.path), el('span', { class: 'muted', text: ' ' + fmtBytes(a.size) + ' - ' }), fmtTime(a.modified)])))
    : emptyNote('No artifacts.')]));
  const logs = logsForStage(job, st);
  body.appendChild(el('div', { class: 'sub' }, [el('h4', { text: 'Logs' }), logs.length
    ? el('ul', { class: 'plain' }, logs.map((a) => el('li', null, [fileLink(job.id, a.path), el('span', { class: 'muted', text: ' ' + fmtBytes(a.size) })])))
    : emptyNote('No logs for this stage.')]));
  if (st.errors && st.errors.length) body.appendChild(el('div', { class: 'errbox', role: 'alert' }, [el('strong', { text: 'Errors (' + st.errors.length + ')' }), el('ul', null, st.errors.map((e) => el('li', { text: e })))]));
  head.addEventListener('click', () => {
    const now = head.getAttribute('aria-expanded') !== 'true';
    head.setAttribute('aria-expanded', now ? 'true' : 'false');
    body.hidden = !now;
    if (now) state.expanded.add(k); else state.expanded.delete(k);
    if (kind === 'ship' && now) ensurePackage();
  });
  const dot = stageDot(st.status);
  return el('li', { class: 'stage ' + dot, style: { listStyle: 'none' } }, el('div', { class: 'stage-card' }, [head, body]));
}
function qaExtra(job, st) {
  const q = job.qa || {};
  const role = (label, re) => {
    const as = (st.agents || []).filter((a) => re.test(a.agent));
    const last = as[as.length - 1];
    return [label, as.length ? String(as.length) : '0', last ? pill(last.status) : '-', last ? orU(last.model) : '-'];
  };
  return el('div', { class: 'extra' }, [
    el('h3', { text: 'QA analysis details' }),
    el('div', { class: 'tiles' }, [tile('Scenarios', fmtNum(q.scenarios)), tile('Test cases', fmtNum(q.test_cases)),
      tile('Review round', fmtNum(q.round) + ' of ' + fmtNum(q.limit)), tile('Review limit', fmtNum(q.limit)),
      el('div', { class: 'tile' }, [el('div', { class: 'k', text: 'Coverage status' }), el('div', { class: 'v small' }, pill(q.status))])]),
    table(['Role', 'Invocations', 'Latest status', 'Model'], [role('QA Analyser', /analy[sz]er|qa-analysis/i), role('QA Reviewer', /review/i)], { label: 'QA roles' }),
    el('div', null, [el('h4', { text: 'Review rounds' }), q.review_rounds && q.review_rounds.length
      ? table(['Round', 'Verdict', 'Report', 'At'], q.review_rounds.map((r) => [String(r.round), pill(r.verdict), fileLink(job.id, r.report), fmtTime(r.at)]), { label: 'Review rounds' })
      : emptyNote('No review rounds yet.')]),
  ]);
}
function builderExtra(job) {
  const b = job.builder || {};
  const c = [el('h3', { text: 'Builder details' })];
  c.push(el('div', null, [el('h4', { text: 'Repositories' }), b.repos && b.repos.length
    ? table(['Name', 'Path', 'Target branch', 'Integration branch'], b.repos.map((r) => [r.name, el('span', { class: 'mono', text: r.path }), orU(r.target_branch), orU(r.integration_branch)]), { label: 'Repositories' })
    : emptyNote('No repositories recorded.')]));
  c.push(el('div', null, [el('h4', { text: 'Worktrees' }), b.worktrees && b.worktrees.length
    ? table(['Task', 'Developer agent', 'Repository', 'Worktree path', 'Branch', 'Commits', 'Files changed', 'Uncommitted', 'Status'],
      b.worktrees.map((w) => [orU(w.task), orU(w.agent), orU(w.repo), el('span', { class: 'mono', style: { overflowWrap: 'anywhere' }, text: w.path }), el('span', { class: 'mono', text: w.branch }),
        w.commits && w.commits.length ? el('ul', { class: 'plain' }, w.commits.map((m) => el('li', null, [el('span', { class: 'mono', text: m.sha }), ' ' + m.subject]))) : 'none',
        fmtNum(w.files_changed), fmtNum(w.uncommitted), pill(w.status)]), { num: [6, 7], label: 'Worktrees' })
    : emptyNote('No worktrees yet.')]));
  c.push(el('div', null, [el('h4', { text: 'Build checks' }), b.builds && b.builds.length
    ? table(['#', 'Repository', 'Command', 'Result', 'Exit code', 'Seconds', 'Log'],
      b.builds.map((x) => [String(x.n), orU(x.repo), el('span', { class: 'mono', text: x.cmd }), pill(x.passed ? 'PASSED' : 'FAILED'), fmtNum(x.exit_code), fmtDuration(x.seconds), fileLink(job.id, x.log)]), { num: [4], label: 'Build checks' })
    : emptyNote('No build checks yet.')]));
  c.push(el('div', null, [el('h4', { text: 'Merge conflicts' }), b.conflicts && b.conflicts.length
    ? table(['Branch', 'Repository', 'Files', 'State'], b.conflicts.map((x) => [el('span', { class: 'mono', text: x.branch }), orU(x.repo), (x.files || []).join(', ') || UNAVAIL, pill(x.resolved ? 'PASSED' : 'BLOCKED')]), { label: 'Merge conflicts' })
    : emptyNote('No merge conflicts.')]));
  return el('div', { class: 'extra' }, c);
}
function verifExtra(job) {
  const v = job.verification || {};
  const t = v.totals;
  const c = [el('h3', { text: 'Verification details' })];
  c.push(el('div', { class: 'cardhead' }, [el('span', { text: 'Build: ' }), v.build_ok === null || v.build_ok === undefined ? UNAVAIL : pill(v.build_ok ? 'PASSED' : 'FAILED'),
    el('span', { class: 'muted', text: v.build_ok === null || v.build_ok === undefined ? '' : (v.build_ok ? 'build ok' : 'build failed') })]));
  c.push(t ? el('div', { class: 'tiles' }, [tile('Total', fmtNum(t.total)), tile('Passed', fmtNum(t.passed)), tile('Failed', fmtNum(t.failed)), tile('Blocked', fmtNum(t.blocked)), tile('Not executed', fmtNum(t.not_executed))])
    : emptyNote('Totals: ' + UNAVAIL + ' (no QA execution round yet).'));
  if (t === null || t === undefined) c[c.length - 1] = el('p', null, ['Totals: ', UNAVAIL, ' (no QA execution round yet).']);
  c.push(el('div', null, [el('h4', { text: 'Rounds' }), v.rounds && v.rounds.length
    ? table(['Round', 'Pass', 'Fail', 'Blocked', 'Not executed', 'Verdict', 'Execution report', 'Defects report'],
      v.rounds.map((r) => { const k = r.counts || {}; return [String(r.round), fmtNum(k.PASS), fmtNum(k.FAIL), fmtNum(k.BLOCKED), fmtNum(k.NOT_EXECUTED), r.verdict ? pill(r.verdict) : UNAVAIL, fileLink(job.id, r.execution_report), fileLink(job.id, r.defects_report)]; }), { num: [1, 2, 3, 4], label: 'Verification rounds' })
    : emptyNote('No rounds yet.')]));
  c.push(el('div', null, [el('h4', { text: 'Defects' }), v.defects && v.defects.length
    ? table(['Defect', 'Severity', 'Test case', 'Round', 'State'], v.defects.map((d) => [d.id, d.severity, orU(d.tc), orU(d.round), el('span', { class: 'pill ' + (d.resolved ? 'green' : 'red'), text: d.resolved ? 'RESOLVED' : 'OPEN' })]), { label: 'Defects' })
    : emptyNote('No defects.')]));
  c.push(el('div', null, [el('h4', { text: 'Retest rounds' }), v.retests && v.retests.length
    ? table(['Round', 'Report'], v.retests.map((r) => [String(r.round), fileLink(job.id, r.report)]), { label: 'Retest rounds' })
    : emptyNote('No retest rounds.')]));
  c.push(el('div', null, [el('h4', { text: 'Exceptions' }), v.exceptions && v.exceptions.length
    ? table(['Case', 'Reason'], v.exceptions.map((x) => [orU(x.case), el('span', { style: { overflowWrap: 'anywhere' }, text: x.reason })]), { label: 'Exceptions' })
    : emptyNote('No exceptions.')]));
  return el('div', { class: 'extra' }, c);
}
function ensurePackage() {
  const job = state.job;
  if (!job || !job.ship || !job.ship.package) return;
  const key = job.id + ':' + job.ship.package + ':' + job.updated_at;
  if (state.pkg && state.pkg.key === key) return;
  state.pkg = { key, text: null, err: null, loading: true };
  const jobId = job.id;
  api('/api/jobs/' + encodeURIComponent(jobId) + '/file?path=' + encodeURIComponent(job.ship.package)).then((r) => {
    if (!state.pkg || state.pkg.key !== key) return;
    state.pkg = { key, text: r.text, truncated: r.truncated }; state.lastSig.workflow = null; renderWorkflow();
  }).catch((e) => {
    if (!state.pkg || state.pkg.key !== key) return;
    state.pkg = { key, err: e.message }; state.lastSig.workflow = null; renderWorkflow();
  });
}
function shipExtra(job) {
  const h = job.ship || {};
  const c = [el('h3', { text: 'Ship' }), el('div', { class: 'cardhead' }, ['Status: ', pill(h.status)])];
  c.push(el('p', { class: 'muted', text: 'Ship runs by itself once Verification has passed: it merges to the target branch and commits. There is no approval step.' }));
  c.push(el('div', null, [el('h4', { text: 'Merged commits' }), h.merge_commits && h.merge_commits.length
    ? table(['Repository', 'Branch', 'Commit', 'Pushed'], h.merge_commits.map((x) => [orU(x.repo), orU(x.branch), el('span', { class: 'mono', text: orU(x.commit) }), x.pushed ? 'yes' : (x.push_note || 'no')]), { label: 'Merged commits' })
    : emptyNote('Nothing has been shipped yet.')]));
  c.push(el('div', null, [el('h4', { text: 'Ship report' }), (() => {
    if (!h.package) return emptyNote('No ship report has been produced yet.');
    const p = state.pkg;
    if (!p || p.loading) return el('pre', { class: 'text', text: 'Loading...' });
    if (p.err) return el('div', { class: 'errbox', text: 'Could not load the ship report: ' + p.err });
    return [el('pre', { class: 'text', tabindex: '0', 'aria-label': 'Ship report text', text: p.text === null ? UNAVAIL : p.text }), p.truncated ? el('p', { class: 'muted', text: 'Truncated by the server; open the file for the beginning only.' }) : null];
  })()]));
  return el('div', { class: 'extra' }, c);
}
function renderWorkflow() {
  const job = state.job;
  renderPanel('workflow', JSON.stringify([job, Array.from(state.expanded), state.pkg && [state.pkg.key, state.pkg.text, state.pkg.err, state.pkg.loading], state.eventsOpen, state.logsOpen]), () => {
    const wrap = el('div', { class: 'stack' });
    if (!job) { wrap.appendChild(state.selected ? skeleton(4) : emptyNote('No run selected. Pick a run above or start a new one.')); return wrap; }
    const top = el('div', { class: 'card' }, [
      el('div', { class: 'cardhead' }, [el('h2', { text: job.id }), pill(job.status), el('span', { class: 'muted' }, ['Updated ', fmtTime(job.updated_at)])]),
      el('div', { class: 'notice' }, job.requirement || UNAVAIL),
    ]);
    if (job.blocked && job.blocked.reason) top.appendChild(el('div', { class: 'notice danger big', role: 'alert' }, [el('strong', { text: 'Blocked: ' }), job.blocked.reason, job.blocked.at ? el('div', { class: 'muted' }, ['since ', fmtTime(job.blocked.at)]) : null]));
    top.appendChild(el('p', null, [el('strong', { text: 'Next: ' }), job.next || UNAVAIL]));
    wrap.appendChild(top);
    const allKeys = (job.stages || []).map((s) => job.id + ':' + s.id);
    const allOpen = allKeys.length > 0 && allKeys.every((k) => state.expanded.has(k));
    const setAll = (open) => {
      allKeys.forEach((k) => { if (open) state.expanded.add(k); else state.expanded.delete(k); });
      state.lastSig.workflow = null;
      if (open) ensurePackageIfOpen();
      renderWorkflow();
    };
    wrap.appendChild(el('div', { class: 'toolbar' }, [
      el('h2', { text: 'Stages' }), el('span', { class: 'spacer' }),
      fk(el('button', { type: 'button', class: 'btn small', text: 'Expand all', disabled: allOpen, onclick: () => setAll(true) }), 'exp-all'),
      fk(el('button', { type: 'button', class: 'btn small', text: 'Collapse all', disabled: !allKeys.some((k) => state.expanded.has(k)), onclick: () => setAll(false) }), 'col-all'),
    ]));
    wrap.appendChild(el('ol', { class: 'stages', 'aria-label': 'Workflow stages' }, (job.stages || []).map((s) => buildStage(job, s))));
    const ev = el('details', { class: 'card events', open: state.eventsOpen }, [el('summary', { text: 'Recent events (' + (job.events || []).length + ')' }),
      el('ol', null, (job.events || []).slice(-60).map((e) => el('li', null, [fmtTime(e.ts), ' ', el('span', { class: 'muted mono', text: e.type }), ' ' + (e.summary || '')])))]);
    ev.addEventListener('toggle', () => { state.eventsOpen = ev.open; });
    wrap.appendChild(ev);
    const lg = el('details', { class: 'card events', open: state.logsOpen }, [el('summary', { text: 'All logs (' + (job.logs || []).length + ')' }),
      (job.logs || []).length ? el('ul', { class: 'plain' }, job.logs.map((l) => el('li', null, [fileLink(job.id, l.path), el('span', { class: 'muted', text: ' ' + fmtBytes(l.size) })]))) : emptyNote('No logs.')]);
    lg.addEventListener('toggle', () => { state.logsOpen = lg.open; });
    wrap.appendChild(lg);
    return wrap;
  });
}

/* ---------- Token Burn ---------- */
function barCell(v, total) {
  if (typeof v !== 'number' || typeof total !== 'number' || total <= 0) return UNAVAIL;
  const pct = Math.max(0, Math.min(100, (v / total) * 100));
  return el('div', { class: 'barcell' }, [el('div', { class: 'bartrack', 'aria-hidden': 'true' }, el('div', { class: 'barfill', style: { width: pct.toFixed(1) + '%' } })), el('span', { class: 'barpct', text: pct.toFixed(1) + '%' })]);
}
/* Stacked CSS bar per agent: input vs output tokens (cached is not part of this bar). null stays "unavailable". */
function ioChart(rows) {
  const card = el('div', { class: 'card' }, [el('h3', { text: 'Input vs output tokens per agent' })]);
  rows = rows || [];
  if (!rows.length) { card.appendChild(emptyNote('No data.')); return card; }
  card.appendChild(el('div', { class: 'chart-legend' }, [el('span', null, [el('i', { style: { background: 'var(--s1)' } }), 'Input']), el('span', null, [el('i', { style: { background: 'var(--s2)' } }), 'Output']), el('span', { class: 'muted', text: 'Bar length is relative to the largest agent (input + output).' })]));
  const sum = (r) => (typeof r.input === 'number' && typeof r.output === 'number') ? r.input + r.output : null;
  const max = Math.max(1, ...rows.map((r) => sum(r) || 0));
  const list = el('div', { class: 'hbars', role: 'list' });
  rows.forEach((r) => {
    const tot = sum(r);
    const tip = r.agent + ': input ' + fmtNum(r.input) + ', output ' + fmtNum(r.output);
    let outer;
    if (tot === null) outer = el('span', { class: 'unavail', text: UNAVAIL });
    else {
      const w = Math.max(1, (tot / max) * 100);
      outer = el('div', { class: 'track', style: { width: w.toFixed(1) + '%' } }, [
        el('div', { class: 'seg in', style: { flex: String(r.input) + ' 1 0' }, title: 'Input ' + fmtNum(r.input) }),
        el('div', { class: 'seg out', style: { flex: String(r.output) + ' 1 0' }, title: 'Output ' + fmtNum(r.output) }),
      ]);
    }
    list.appendChild(el('div', { class: 'hbar', role: 'listitem', title: tip }, [
      el('span', { class: 'lbl', text: r.agent }), el('div', { class: 'outer' }, outer),
      el('span', { class: 'val' }, tot === null ? UNAVAIL : fmtNum(r.input) + ' in / ' + fmtNum(r.output) + ' out'),
    ]));
  });
  card.appendChild(list);
  return card;
}
function renderTokens() {
  const t = state.tokens && state.tokensFor === state.selected ? state.tokens : null;
  renderPanel('tokens', JSON.stringify([state.selected, t]), () => {
    const wrap = el('div', { class: 'stack' });
    wrap.appendChild(el('div', { class: 'cardhead' }, [el('h2', { text: 'Token usage' + (state.selected ? ' for ' + state.selected : '') }), el('span', { class: 'muted', text: 'Usage is per run and is never combined with other runs' })]));
    if (!state.selected) { wrap.appendChild(emptyNote('No run selected.')); return wrap; }
    if (!t) { wrap.appendChild(skeleton(3)); return wrap; }
    const tot = t.totals || {};
    if (t.available === false) {
      wrap.appendChild(el('div', { class: 'notice', role: 'note' }, 'No model calls have been recorded for this run yet. Usage appears here as agents finish; nothing is estimated.'));
    } else if (t.unreported_calls && t.unreported_calls > 0) {
      wrap.appendChild(el('div', { class: 'notice warn', role: 'note' }, 'The model server did not report token usage for ' + t.unreported_calls + ' call(s); nothing is estimated.'));
    }
    const models = (t.models || []).map((m) => m.model).join(', ');
    const cost = t.cost || {};
    wrap.appendChild(el('div', { class: 'tiles' }, [
      tile('Input', fmtNum(tot.input)), tile('Output', fmtNum(tot.output)), tile('Cached', fmtNum(tot.cached)), tile('Total', fmtNum(tot.total)),
      tile('Calls', fmtNum(tot.calls)), tile('Duration', fmtDuration(tot.duration_s)), tile('Provider', orU(t.provider), true), tile('Model(s)', models || UNAVAIL, true),
      tile('Cost', cost.available && typeof cost.total_usd === 'number' ? '$' + cost.total_usd.toFixed(4) : UNAVAIL),
    ]));
    if (!cost.available) wrap.appendChild(el('p', { class: 'muted' }, ['Cost: ', UNAVAIL, cost.reason ? ' - ' + cost.reason : '']));
    const sec = (title, node) => el('div', { class: 'card' }, [el('h3', { text: title }), node]);
    const n = ['input', 'output', 'cached', 'total', 'calls'].map((k) => (r) => fmtNum(r[k]));
    const common = (r) => [fmtNum(r.input), fmtNum(r.output), fmtNum(r.cached), fmtNum(r.total), fmtNum(r.calls), fmtDuration(r.duration_s)];
    const hdr = ['Input', 'Output', 'Cached', 'Total', 'Calls', 'Duration'];
    const ncols = (first) => first.map((_, i) => i).concat([]);
    void n; void ncols;
    const tbl = (title, firstHeads, firstCells, rows, withBar) => {
      const heads = firstHeads.concat(hdr, withBar ? ['Share of total'] : []);
      const nums = hdr.map((_, i) => firstHeads.length + i);
      return sec(title, rows && rows.length ? table(heads, rows.map((r) => firstCells(r).concat(common(r), withBar ? [barCell(r.total, tot.total)] : [])), { num: nums, label: title }) : emptyNote('No data.'));
    };
    wrap.appendChild(ioChart(t.by_agent));
    wrap.appendChild(tbl('Per agent', ['Agent'], (r) => [r.agent], t.by_agent, true));
    wrap.appendChild(tbl('Per stage', ['Stage'], (r) => [r.stage], t.by_stage, false));
    wrap.appendChild(tbl('Per subagent', ['Subagent', 'Agent'], (r) => [el('span', { class: 'mono', text: r.subagent }), orU(r.agent)], t.by_subagent, false));
    const inv = t.invocations || [];
    wrap.appendChild(sec('Per invocation (' + inv.length + ')', inv.length ? table(['Invocation', 'Agent', 'Stage', 'Task', 'Model', 'Status', 'Input', 'Output', 'Cached', 'Total', 'Calls', 'Duration', 'Time', 'Cost'],
      inv.map((r) => [el('span', { class: 'mono', text: r.invocation }), orU(r.agent), orU(r.stage), orU(r.task), orU(r.model), r.status ? pill(r.status) : UNAVAIL,
        fmtNum(r.input), fmtNum(r.output), fmtNum(r.cached), fmtNum(r.total), fmtNum(r.calls), fmtDuration(r.duration_s), fmtTime(r.timestamp),
        typeof r.cost === 'number' ? '$' + r.cost.toFixed(4) : (r.cost && typeof r.cost.total_usd === 'number' ? '$' + r.cost.total_usd.toFixed(4) : UNAVAIL)]),
      { num: [6, 7, 8, 9, 10, 11], label: 'Per invocation' }) : emptyNote('No data.')));
    return wrap;
  });
}

/* ---------- Settings drawer ---------- */
let drawerClose = null;
function openSettings() {
  if (drawerClose) return;
  const d = drawer({ title: 'Settings', body: skeleton(3), onClose: () => { drawerClose = null; } });
  drawerClose = d.close;
  const body = d.body;
  const load = () => api('/api/settings').then((s) => { state.settings = s; body.replaceChildren(...settingsBody(s, load).childNodes); }).catch((e) => { body.replaceChildren(el('div', { class: 'errbox', text: 'Could not load settings: ' + e.message })); });
  load();
}
function settingsBody(s, reload) {
  const ep = s.endpoint || {};
  const lim = s.limits || {};
  const w = el('div');
  w.appendChild(el('div', { class: 'card' }, [
    el('div', { class: 'grid' }, [
      kv('Runtime mode', orU(s.runtime_mode) + ' (read-only)'), kv('Profile', orU(s.profile)),
      kv('Endpoint base URL', orU(ep.base_url)), kv('Default model', orU(ep.default_model)),
      kv('API key', ep.key_present ? 'present' : 'missing'), kv('Factory Floor', ep.floor_configured ? 'configured' : 'not configured'),
    ]),
    el('p', { class: 'muted' }, ['Forbidden model names: ' + ((s.forbidden_models || []).join(', ') || 'none') + '. A model whose name contains one of these is refused.']),
  ]));
  w.appendChild(el('div', { class: 'card' }, [el('h3', { text: 'Limits' }), el('div', { class: 'grid' }, [
    kv('QA review rounds', fmtNum(lim.qa_review_rounds)), kv('Verification rounds', fmtNum(lim.verification_rounds)), kv('Max agent attempts', fmtNum(lim.max_agent_attempts))])]));
  w.appendChild(el('div', { class: 'card' }, [el('h3', { text: 'Agent models' }), el('p', { class: 'muted', text: 'Model changes apply to new agent runs only.' }),
    (s.agents || []).length ? table(['Agent', 'Model', 'Source', ''], s.agents.map((a) => [a.agent, orU(a.model), el('span', { text: a.source }),
      el('button', { type: 'button', class: 'btn small', text: 'Edit', 'aria-label': 'Edit model for ' + a.agent, onclick: () => editModel(a, reload) })]), { label: 'Agent models' }) : emptyNote('No agents.')]));
  return w;
}
function editModel(a, reload) {
  const input = el('input', { type: 'text', id: 'model-in', value: a.source === 'override' ? a.model : '', placeholder: a.model || '', autocomplete: 'off', spellcheck: 'false' });
  const useDef = el('button', { type: 'button', class: 'btn', text: 'Use default' });
  const d = formDialog({
    title: 'Model for ' + a.agent, confirmLabel: 'Save',
    content: [el('p', { class: 'muted', text: 'Model changes apply to new agent runs only.' }), el('div', { class: 'field' }, [el('label', { for: 'model-in', text: 'Model name' }), input])],
    validate: () => input.value.trim().length > 0,
    onSubmit: async () => { await act('Save model', () => post('/api/settings/model', { agent: a.agent, model: input.value.trim() })); reload(); },
  });
  d.box.querySelector('footer').insertBefore(useDef, d.box.querySelector('footer').firstChild);
  useDef.addEventListener('click', async () => {
    try { await act('Use default model', () => post('/api/settings/model', { agent: a.agent, model: null })); d.close(); reload(); } catch (e) { /* toast shown */ }
  });
}
$('#btn-settings').addEventListener('click', openSettings);
$('#btn-start').addEventListener('click', startFlow);

/* ---------- theme toggle ---------- */
function applyThemeLabel() {
  const t = document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
  $('#theme-toggle').textContent = t === 'light' ? 'Dark theme' : 'Light theme';
}
$('#theme-toggle').addEventListener('click', () => {
  const next = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  lsSet('fx-theme', next);
  applyThemeLabel();
});
applyThemeLabel();

/* ---------- top bar, live status ---------- */
const live = { ok: false, at: 0, started: false };
function renderTop() {
  const jobs = state.overview ? state.overview.jobs : [];
  const j = selectedSummary();
  const meta = $('#run-meta');
  const mk = j ? j.id + '|' + j.status + '|' + j.stage_label : '';
  if (meta.dataset.k !== mk) {
    meta.dataset.k = mk;
    meta.replaceChildren();
    if (j) meta.append(pill(j.status), el('span', { class: 'stg', text: 'Stage: ' + orU(j.stage_label) }));
    else meta.appendChild(el('span', { class: 'muted', text: jobs.length ? 'No run selected' : 'No runs yet' }));
  }
  const tm = $('#top-metrics');
  tm.replaceChildren();
  if (!j) return;
  const t = state.tokens && state.tokensFor === j.id ? state.tokens : null;
  const tok = t && t.available !== false && t.totals && typeof t.totals.total === 'number' ? fmtNum(t.totals.total) : (t ? UNAVAIL : '-');
  let elapsed = '-';
  const c = Date.parse(j.created_at);
  if (!isNaN(c)) {
    const e = j.terminal ? Date.parse(j.updated_at) : Date.now();
    if (!isNaN(e)) elapsed = fmtDuration(Math.max(0, (e - c) / 1000));
  }
  const m = (k, v) => el('div', { class: 'metric' }, [el('span', { text: k }), el('b', null, v)]);
  tm.append(
    m('Stages done', j.progress ? j.progress.done + '/' + j.progress.total : UNAVAIL),
    m('Active agents', String((j.active_agents || []).length)),
    m('Tokens', tok),
    m('Elapsed', elapsed),
  );
}
function renderLive() {
  const n = $('#live'), age = $('#live-age');
  let label, cls;
  if (!live.started) { label = 'Connecting...'; cls = 'live'; }
  else if (!live.ok) { label = 'Connection lost, retrying'; cls = 'live off'; }
  else { label = 'Live'; cls = 'live on'; }
  if (n.textContent !== label) n.textContent = label;
  n.className = cls;
  if (live.ok && live.at) {
    const s = Math.max(0, Math.round((Date.now() - live.at) / 1000));
    age.textContent = ' - updated ' + s + 's ago';
  } else age.textContent = '';
}
setInterval(() => { renderLive(); if (state.overview && !document.hidden) renderTop(); }, 1000);

/* ---------- polling ---------- */
function renderAll() {
  renderSelector();
  renderTop();
  if (state.tab === 'overview') renderOverview();
  else if (state.tab === 'workflow') { renderWorkflow(); if (state.job) { ensurePackageIfOpen(); } }
  else renderTokens();
}
function ensurePackageIfOpen() {
  if (state.job && state.expanded.has(state.job.id + ':' + ((state.job.stages || []).find((s) => stageKind(s.id) === 'ship') || {}).id)) ensurePackage();
}
let timer = null, inflight = null, again = false;
function poll() {
  if (inflight) { again = true; return inflight; }
  inflight = pollRun().then(() => { inflight = null; if (again) { again = false; pollNow(); } });
  return inflight;
}
async function pollRun() {
  try {
    const ov = await api('/api/overview');
    state.overview = ov;
    state.learning = await api('/api/learning').catch(() => null);
    const jobs = ov.jobs || [];
    if (!jobs.some((j) => j.id === state.selected)) {
      const pick = ov.current && jobs.some((j) => j.id === ov.current) ? ov.current : (jobs[0] ? jobs[0].id : '');
      if (pick !== state.selected) { state.selected = pick; if (pick) lsSet('fx.run', pick); state.job = null; state.tokens = null; }
    }
    if (state.selected) {
      const id = state.selected;
      const [j, t] = await Promise.all([
        api('/api/jobs/' + encodeURIComponent(id)),
        api('/api/jobs/' + encodeURIComponent(id) + '/tokens').catch(() => null),
      ]);
      if (id === state.selected) { state.job = j; if (t) { state.tokens = t; state.tokensFor = id; } }
    } else state.job = null;
    state.failed = false; live.ok = true; live.at = Date.now();
    $('#banner').hidden = true;
  } catch (e) {
    state.failed = true; live.ok = false; $('#banner').hidden = false;
  }
  live.started = true;
  renderLive();
  renderAll();
}
function schedule() {
  clearTimeout(timer);
  timer = setTimeout(async () => { if (!document.hidden) await poll(); schedule(); }, 3000);
}
function pollNow() { poll(); schedule(); }
document.addEventListener('visibilitychange', () => { if (!document.hidden) pollNow(); });

/* ---------- boot ---------- */
(async function boot() {
  setTab(state.tab);
  await poll();
  schedule();
  if (expandIds.length && state.selected) { expandIds.forEach((x) => state.expanded.add(state.selected + ':' + x)); state.lastSig.workflow = null; renderAll(); ensurePackageIfOpen(); }
  const open = params.get('open');
  if (!open) return;
  if (open === 'settings') openSettings();
  else if (open === 'start') startFlow();
  else if (open === 'clear') clearFlow();
  else if (open === 'key') askKey();
  else if (open.startsWith('delete:')) deleteFlow(open.slice(7));
  else if (open.startsWith('cancel:')) cancelFlow(open.slice(7));
  else if (open.startsWith('file:')) openFile(state.selected, open.slice(5));
})();
