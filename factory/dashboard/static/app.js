/* Ctrl+Alt+Build Control dashboard. Renders ONLY what the server reads from real factory state.
   Control actions (approvals, "work on next story", model and knowledge changes) are POSTed as
   requests for the Orchestrator. */
"use strict";

const TOKEN = document.querySelector('meta[name="factory-token"]').content;
const $ = (s, r = document) => r.querySelector(s);
const S = {
  meta: null, overview: null, runId: null, run: null, events: [], models: null, settings: null,
  artifacts: null, artifact: null, view: "overview", drawer: null, drafts: {}, tableView: {}, qaFilter: "all",
  knowledge: null, scopeSel: null,
};
const VIEWS = [
  ["overview", "Overview"], ["workflow", "Workflow"], ["stories", "Stories"], ["agents", "Agents"], ["models", "Model management"],
  ["tokens", "Token usage"], ["git", "Git & PRs"], ["qa", "QA"], ["knowledge", "Knowledge"], ["artifacts", "Artifacts"],
  ["history", "Run history"], ["settings", "Settings"],
];
const STATUS = {
  completed: ["Completed", "✓", "st-good"], complete: ["Complete", "✓", "st-good"], PASS: ["PASS", "✓", "st-good"],
  approved: ["Approved", "✓", "st-good"], merged: ["Merged", "✓", "st-good"], pass: ["Pass", "✓", "st-good"],
  passed: ["Passed", "✓", "st-good"], in_progress: ["In progress", "●", "st-run"], running: ["Running", "●", "st-run"],
  open: ["Open", "●", "st-run"], waiting_for_approval: ["Waiting for human", "⏸", "st-warn"],
  waiting_for_human: ["Waiting for human", "⏸", "st-warn"], waiting: ["Waiting for human", "⏸", "st-warn"],
  rework_required: ["Rework required", "↻", "st-serious"], rework: ["Rework", "↻", "st-serious"],
  changes_requested: ["Changes requested", "↻", "st-serious"], blocked: ["Blocked", "⊘", "st-serious"],
  escalated: ["Escalated", "⚑", "st-warn"], failed: ["Failed", "✕", "st-crit"], FAIL: ["FAIL", "✕", "st-crit"],
  fail: ["Fail", "✕", "st-crit"], rejected: ["Rejected", "✕", "st-crit"], not_started: ["Not started", "○", "st-idle"],
  not_applicable: ["Not applicable", "–", "st-idle"], pending: ["Pending", "○", "st-idle"],
  not_requested: ["Not requested", "○", "st-idle"], not_run: ["Not run", "○", "st-idle"],
  skipped: ["Skipped", "–", "st-idle"], removed: ["Removed", "–", "st-idle"], active: ["Active", "●", "st-run"],
  closed: ["Closed", "–", "st-idle"], abandoned: ["Abandoned", "–", "st-idle"],
  CHANGES_REQUIRED: ["Changes required", "↻", "st-serious"], proposed: ["Proposed", "?", "st-warn"],
  deactivated: ["Deactivated", "–", "st-idle"], deleted: ["Deleted", "✕", "st-idle"],
  delivered: ["Delivered", "✓", "st-good"],
};
const FLOW_V1 = [
  { t: "1 · Discovery", lanes: [["requirement_collection", "brd_preparation", "user_stories"]] },
  { t: "2 · Design + QA", lanes: [["uiux_design", "ba_design_review", "po_design_review"], ["qa_analysis"]], names: ["Track A · UI/UX", "Track B · QA"] },
  { t: "3 · Human gate", lanes: [["human_design_approval"]] },
  { t: "4 · Plan & isolate", lanes: [["task_decomposition", "worktree_creation"]] },
  { t: "5–6 · Build + review", lanes: [["frontend_development", "frontend_review"], ["backend_development", "backend_review"]], names: ["Frontend", "Backend"] },
  { t: "7 · PR gate", lanes: [["pr_review", "pr_score_approval", "merge_to_main"]] },
  { t: "8 · Integrate", lanes: [["integration_verification"]] },
  { t: "9 · Final QA", lanes: [["final_qa"]] },
  { t: "10 · Human gate", lanes: [["human_final_approval"]] },
];
const FLOW_V2 = [
  { t: "1 · Discovery", lanes: [["product_discovery", "brd_preparation", "user_stories"]] },
  { t: "2 · Human scope", lanes: [["story_selection"]] },
  { t: "3 · Design + QA", lanes: [["uiux_design", "design_review"], ["qa_analysis"]], names: ["Track A · Design", "Track B · QA"] },
  { t: "4 · Plan & isolate", lanes: [["task_decomposition", "worktree_creation"]] },
  { t: "5–6 · Build + review", lanes: [["frontend_development", "frontend_review"], ["backend_development", "backend_review"]], names: ["Frontend repository", "Backend repository"] },
  { t: "7 · PR gate", lanes: [["pr_review", "pr_score_approval", "merge_to_main"]] },
  { t: "8 · Integrate", lanes: [["integration_verification"]] },
  { t: "9 · Final QA", lanes: [["final_qa"]] },
  { t: "10 · Human gate", lanes: [["human_final_approval"]] },
  { t: "11 · Learning", lanes: [["knowledge_capture"]] },
];
/* Workflow v3: 1-3 run once per run; 4-7 repeat for every story on the human's "work on next story". */
const FLOW_V3 = [
  { t: "1 · Discovery", lanes: [["product_discovery"]] },
  { t: "2 · Requirements", lanes: [["brd_preparation", "user_stories"]] },
  { t: "3 · Design + QA prep", lanes: [["uiux_design", "design_review"], ["qa_analysis"]], names: ["Track A · Design", "Track B · QA"] },
  { t: "4 · Next story", story: true, lanes: [["story_selection", "task_decomposition", "worktree_creation"]] },
  { t: "4 · Build + review", story: true, lanes: [["frontend_development", "frontend_review"], ["backend_development", "backend_review"]], names: ["Frontend repository", "Backend repository"] },
  { t: "4 · PR review", story: true, lanes: [["pr_review"]] },
  { t: "5 · Integration", story: true, lanes: [["merge_to_main", "integration_verification"]] },
  { t: "6 · Final QA", story: true, lanes: [["final_qa"]] },
  { t: "7 · Delivery", story: true, lanes: [["human_final_approval"]] },
  { t: "Learning", lanes: [["knowledge_capture"]] },
];
const flowFor = (v) => ((v || 1) >= 3 ? FLOW_V3 : (v || 1) === 2 ? FLOW_V2 : FLOW_V1);
const SERIES = [
  { key: "input_tokens", label: "Input (uncached)", v: "--s1" },
  { key: "cache_creation_input_tokens", label: "Cache write", v: "--s2" },
  { key: "cache_read_input_tokens", label: "Cache read", v: "--s3" },
  { key: "output_tokens", label: "Output", v: "--s4" },
];
const RUN_FOLDERS = ["requirements", "discovery", "learning", "application", "brd", "stories", "designs", "qa", "implementation", "reviews", "pull-requests", "reports", "app", "config.snapshot.json"];

/* ---------------- utils ---------------- */
function esc(v) { return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
const fmtInt = (n) => (n == null ? "—" : Number(n).toLocaleString());
function fmtK(n) {
  if (n == null) return "—";
  const a = Math.abs(n);
  if (a >= 1e6) return (n / 1e6).toFixed(a >= 1e7 ? 1 : 2) + "M";
  if (a >= 1e3) return (n / 1e3).toFixed(a >= 1e4 ? 1 : 2) + "K";
  return String(n);
}
const fmtUSD = (n) => (n == null ? "Unavailable" : "$" + (n < 0.01 ? n.toFixed(4) : n.toFixed(n < 10 ? 3 : 2)));
function fmtDur(ms) {
  if (ms == null || isNaN(ms)) return "—";
  const s = Math.round(ms / 1000);
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m " + (s % 60) + "s";
  return Math.floor(m / 60) + "h " + (m % 60) + "m";
}
function ago(ts) {
  if (!ts) return "—";
  const d = (Date.now() - Date.parse(ts)) / 1000;
  if (d < 60) return Math.max(0, Math.round(d)) + "s ago";
  if (d < 3600) return Math.round(d / 60) + "m ago";
  if (d < 86400) return Math.round(d / 3600) + "h ago";
  return new Date(ts).toLocaleString();
}
const when = (ts) => (ts ? new Date(ts).toLocaleString() : "—");
const span = (a, b) => (a ? (b ? Date.parse(b) : Date.now()) - Date.parse(a) : null);
const title = (s) => String(s || "").replace(/[-_]/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
function pill(status, label) {
  const m = STATUS[status] || [title(status), "•", "st-idle"];
  return `<span class="pill ${m[2]}"><span class="ic" aria-hidden="true">${m[1]}</span>${esc(label || m[0])}</span>`;
}
const stCls = (status) => (STATUS[status] || [0, 0, "st-idle"])[2];
const agentName = (a) => (S.meta && S.meta.agents[a] && S.meta.agents[a].title) || (a === "orchestrator" ? "Orchestrator" : title(a));
const initials = (n) => n.split("-").map((p) => p[0]).join("").slice(0, 2).toUpperCase();
function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  t.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.hidden = true), err ? 7000 : 4000);
}
function store(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* storage unavailable */ } }
function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
const isArtifact = (p) => p && RUN_FOLDERS.some((f) => p === f || p.startsWith(f + "/"));
const artLink = (p, label) => (isArtifact(p) ? `<button class="linkbtn" data-action="artifact" data-path="${esc(p)}" title="${esc(p)}">${esc(label || p)}</button>` : `<code>${esc(p)}</code>`);
const linkList = (arr) => (arr && arr.length ? `<div class="links">${arr.map(artLink).join("")}</div>` : '<span class="muted">none</span>');

/* ---------------- data ---------------- */
async function api(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
  return r.json();
}
async function post(body) {
  const r = await fetch("/api/requests", {
    method: "POST", headers: { "Content-Type": "application/json", "X-Factory-Token": TOKEN }, body: JSON.stringify(body),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
function pickRun() {
  const runs = S.overview.runs;
  if (!runs.length) return null;
  const saved = load("fx-run");
  if (saved && runs.some((r) => r.run_id === saved)) return saved;
  const live = runs.filter((r) => r.status === "in_progress" || r.status === "waiting_for_human");
  const pool = live.length ? live : runs;
  return pool.slice().sort((a, b) => (b.updated_at || "").localeCompare(a.updated_at || ""))[0].run_id;
}
let busy = false, again = false;
async function refresh() {
  if (busy) { again = true; return; }
  busy = true;
  try {
    if (!S.meta) S.meta = await api("/api/meta");
    S.overview = await api("/api/overview");
    if (!S.runId || !S.overview.runs.some((r) => r.run_id === S.runId)) S.runId = pickRun();
    if (S.runId) {
      [S.run, S.events] = await Promise.all([api(`/api/runs/${S.runId}`), api(`/api/runs/${S.runId}/events`)]);
    } else { S.run = null; S.events = []; }
    if (S.view === "models" || !S.models) S.models = await api("/api/models");
    if (S.view === "settings") S.settings = await api("/api/settings");
    if (S.view === "artifacts" && S.runId) S.artifacts = await api(`/api/runs/${S.runId}/artifacts`);
    if (S.view === "knowledge" || (S.drawer && S.drawer.kind === "lesson")) S.knowledge = await api("/api/knowledge");
    render();
  } catch (e) {
    toast("Could not load factory state: " + e.message, true);
  } finally {
    busy = false;
    if (again) { again = false; refresh(); }
  }
}

/* ---------------- shell ---------------- */
function waitingApprovals() { return S.run ? S.run.approvals.filter((a) => a.status === "waiting") : []; }
function renderNav() {
  const n = waitingApprovals().length;
  const ready = S.run && S.run.stories && S.run.stories.next.can_start ? 1 : 0;
  const badge = (id) => (id === "overview" && n ? n : id === "stories" && ready ? "▶" : "");
  $("#nav").innerHTML = VIEWS.map(([id, label]) =>
    `<a href="#/${id}" ${S.view === id ? 'aria-current="page"' : ""}><span>${esc(label)}</span>${badge(id) ? `<span class="badge">${badge(id)}</span>` : ""}</a>`).join("");
}
function renderTop() {
  const sel = $("#run-select");
  const runs = S.overview ? S.overview.runs : [];
  sel.innerHTML = runs.length ? runs.slice().reverse().map((r) =>
    `<option value="${esc(r.run_id)}" ${r.run_id === S.runId ? "selected" : ""}>${esc(r.run_id)} · ${esc((STATUS[r.status] || [r.status])[0])}</option>`).join("")
    : "<option>No runs yet</option>";
  sel.disabled = !runs.length;
  const r = S.run && S.run.run;
  $("#run-meta").innerHTML = r ? `${pill(r.status)} <span class="tag">${esc(r.current_phase)}</span><span class="problem" title="${esc(r.problem_statement)}">${esc(r.problem_statement)}</span>` : "";
  const u = S.run && S.run.usage.totals;
  const active = S.run ? S.run.agents.filter((a) => a.status === "running").length : 0;
  $("#top-metrics").innerHTML = S.run ? `
    <div class="metric"><span>Tokens</span><b>${u ? fmtK(u.total_tokens) : "—"}</b></div>
    <div class="metric"><span>Est. cost</span><b>${u ? esc(fmtUSD(u.cost_usd)) : "—"}</b></div>
    <div class="metric"><span>Active agents</span><b>${active}</b></div>` : "";
  const n = waitingApprovals().length;
  $("#approvals-count").textContent = n;
  $("#approvals-btn").classList.toggle("attention", n > 0);
}
function render() {
  const a = document.activeElement;
  const key = a && a.dataset ? a.dataset.key : null;
  const caret = a && "selectionStart" in a ? a.selectionStart : null;
  renderNav();
  renderTop();
  const fn = VIEW_RENDER[S.view] || VIEW_RENDER.overview;
  $("#view").innerHTML = S.overview ? fn() : '<div class="empty">Loading…</div>';
  if (S.drawer) renderDrawer();
  if (key) {
    const el = document.querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (el) { el.focus(); if (caret != null && el.setSelectionRange) try { el.setSelectionRange(caret, caret); } catch (e) { /* select */ } }
  }
}
function head(h, p, extra = "") { return `<div class="view-head"><div><h1>${esc(h)}</h1>${p ? `<p>${p}</p>` : ""}</div>${extra}</div>`; }
function noRun() {
  return `<div class="empty"><p><strong>No factory runs yet.</strong></p>
    <p>Start one from Claude Code in this repository:<br><code>/software-factory Build a … for …</code></p>
    <p class="small muted">This dashboard only shows real execution records written by the Orchestrator — nothing is simulated.</p></div>`;
}

/* ---------------- charts ---------------- */
function legend(series) {
  return `<div class="chart-legend">${series.map((s) => `<span><i style="background:var(${s.v})"></i>${esc(s.label)}</span>`).join("")}</div>`;
}
function tipFor(row, series) {
  return [row.label, ...series.map((s) => `${s.label}: ${fmtInt(row.values[s.key])}`), `Total: ${fmtInt(row.total)}`,
    ...(row.extra || [])].join("\n");
}
function chartBox(id, titleText, body, table) {
  const tv = S.tableView[id];
  return `<div class="panel"><div class="chart-head"><h2 style="margin:0">${esc(titleText)}</h2>
    <button class="btn ghost small" data-action="toggle-table" data-chart="${esc(id)}">${tv ? "Chart view" : "Table view"}</button></div>
    ${tv ? table : body}</div>`;
}
function stackedBars(id, titleText, rows, series = SERIES) {
  if (!rows.length) return chartBox(id, titleText, '<div class="empty small">No usage recorded yet.</div>', "");
  rows.forEach((r) => (r.total = series.reduce((t, s) => t + (r.values[s.key] || 0), 0)));
  const max = Math.max(1, ...rows.map((r) => r.total));
  const body = legend(series) + `<div class="hbars" style="margin-top:10px">${rows.map((r) => {
    const tip = esc(tipFor(r, series));
    const segs = series.filter((s) => r.values[s.key] > 0).map((s) =>
      `<span class="seg" data-tip="${tip}" style="width:${(100 * r.values[s.key]) / max}%;background:var(${s.v})"></span>`).join("");
    return `<div class="hbar"><span class="lbl" title="${esc(r.label)}">${esc(r.label)}</span><span class="track" tabindex="0" data-tip="${tip}">${segs}</span><span class="val">${fmtK(r.total)}</span></div>`;
  }).join("")}</div>`;
  const table = `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>${esc(titleText.split(" by ").pop() || "Item")}</th>${series.map((s) => `<th class="num">${esc(s.label)}</th>`).join("")}<th class="num">Total</th>${rows[0].cost !== undefined ? '<th class="num">Est. cost</th>' : ""}</tr></thead>
    <tbody>${rows.map((r) => `<tr><td>${esc(r.label)}</td>${series.map((s) => `<td class="num">${fmtInt(r.values[s.key])}</td>`).join("")}<td class="num">${fmtInt(r.total)}</td>${r.cost !== undefined ? `<td class="num">${esc(fmtUSD(r.cost))}</td>` : ""}</tr>`).join("")}</tbody></table></div>`;
  return chartBox(id, titleText, body, table);
}
function niceMax(v) { if (v <= 0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v))); for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p; return 10 * p; }
function callsChart(calls) {
  const id = "calls";
  if (!calls.length) return chartBox(id, "Tokens per model call", '<div class="empty small">No model calls recorded yet.</div>', "");
  const sorted = calls.slice().sort((a, b) => (a.ts || "").localeCompare(b.ts || ""));
  const max = niceMax(Math.max(...sorted.map((c) => c.total_tokens || 0)));
  const W = sorted.length * 10, H = 100;
  const grid = [0.25, 0.5, 0.75, 1].map((f) => `<line x1="0" x2="${W}" y1="${H - f * H}" y2="${H - f * H}" stroke="var(--grid)" vector-effect="non-scaling-stroke"/>`).join("");
  const bars = sorted.map((c, i) => {
    const h = Math.max(0.6, (H * (c.total_tokens || 0)) / max);
    const tip = `${c.agent} · ${c.invocation} call ${c.call}\n${c.model || "model ?"}\n${when(c.ts)}\nInput ${fmtInt(c.input_tokens)} · cache write ${fmtInt(c.cache_creation_input_tokens)}\ncache read ${fmtInt(c.cache_read_input_tokens)} · output ${fmtInt(c.output_tokens)}\nTotal ${fmtInt(c.total_tokens)} · ${fmtUSD(c.cost_usd)}${c.response_ms != null ? `\nResponse ${fmtDur(c.response_ms)}` : ""}`;
    return `<rect class="bar" x="${i * 10 + 1}" y="${H - h}" width="8" height="${h}" fill="var(--s1)" data-tip="${esc(tip)}"/>`;
  }).join("");
  const yl = [0, 0.5, 1].map((f) => `<span class="yl" style="top:${100 - f * 100}%">${fmtK(Math.round(max * f))}</span>`).join("");
  const body = `<div class="colchart">${yl}<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Total tokens per model call in time order">${grid}<line x1="0" x2="${W}" y1="${H}" y2="${H}" stroke="var(--axis)" vector-effect="non-scaling-stroke"/>${bars}</svg></div><div class="xcap">${sorted.length} model calls in time order → (hover a bar for details)</div>`;
  const table = `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Time</th><th>Agent</th><th>Inv.</th><th>Model</th><th class="num">Input</th><th class="num">Cache W</th><th class="num">Cache R</th><th class="num">Output</th><th class="num">Total</th><th class="num">Response</th><th class="num">Cost</th></tr></thead><tbody>${sorted.map((c) => `<tr><td>${esc(when(c.ts))}</td><td>${esc(c.agent)}</td><td>${esc(c.invocation)}</td><td>${esc(c.model)}</td><td class="num">${fmtInt(c.input_tokens)}</td><td class="num">${fmtInt(c.cache_creation_input_tokens)}</td><td class="num">${fmtInt(c.cache_read_input_tokens)}</td><td class="num">${fmtInt(c.output_tokens)}</td><td class="num">${fmtInt(c.total_tokens)}</td><td class="num">${fmtDur(c.response_ms)}</td><td class="num">${esc(fmtUSD(c.cost_usd))}</td></tr>`).join("")}</tbody></table></div>`;
  return chartBox(id, "Tokens per model call", body, table);
}
const rowsFrom = (groups, label) => groups.map((g) => ({
  label: label ? label(g.key) : g.key, values: g, cost: g.cost_usd,
  extra: [`Calls: ${g.calls}`, `Est. cost: ${fmtUSD(g.cost_usd)}`, g.models ? `Models: ${g.models.join(", ")}` : ""].filter(Boolean),
}));

/* ---------------- views ---------------- */
const VIEW_RENDER = {
  overview() {
    const c = S.overview.cards;
    const cards = [
      ["Total runs", c.total_runs], ["Active runs", c.active_runs], ["Completed", c.completed_runs], ["Failed", c.failed_runs],
      ["Waiting for human", c.waiting_runs], ["Total agents", c.total_agents], ["Active agents", c.active_agents],
      ["Total tokens", fmtK(c.total_tokens), fmtInt(c.total_tokens)], ["Est. model cost", fmtUSD(c.total_cost_usd), c.total_cost_usd == null && c.total_tokens ? "pricing missing for some calls" : "API-equivalent estimate"],
      ["Approved lessons", c.lessons_approved, c.lessons_proposed ? `${c.lessons_proposed} awaiting approval` : "knowledge base"],
    ].map(([l, v, sub]) => `<div class="card"><div class="label">${esc(l)}</div><div class="value">${esc(v)}</div>${sub ? `<div class="sub">${esc(sub)}</div>` : ""}</div>`).join("");
    let out = head("Factory overview", "Live view of every Ctrl+Alt+Build run. All values come from the Orchestrator's execution records.") + `<div class="cards">${cards}</div>`;
    if (!S.run) return out + noRun();
    const r = S.run.run;
    const done = S.run.stages.filter((s) => s.status === "completed" || s.status === "not_applicable").length;
    const strip = S.run.stages.map((s, i) => `<i class="${stCls(s.status)}" data-action="stage" data-id="${esc(s.id)}" data-tip="${esc(`${i + 1}. ${s.label}\n${(STATUS[s.status] || [s.status])[0]}`)}" role="button" tabindex="0" aria-label="${esc(s.label)}"></i>`).join("");
    const counts = {};
    S.run.stages.forEach((s) => (counts[s.status] = (counts[s.status] || 0) + 1));
    const lg = Object.entries(counts).map(([k, n]) => `<span class="${stCls(k)}"><span class="sw"></span>${esc((STATUS[k] || [k])[0])} ${n}</span>`).join("");
    const approvals = waitingApprovals();
    const blockers = [];
    if (r.waiting) blockers.push(`<div class="note warn"><strong>Waiting for human:</strong> ${esc(r.waiting.reason)} <span class="muted">(since ${esc(ago(r.waiting.since))})</span>${r.waiting.kind === "next_story" ? ' <a class="btn small primary" href="#/stories">Open stories</a>' : ""}</div>`);
    if (!S.run.integrity.ok) blockers.push(`<div class="note crit"><strong>State integrity failure:</strong> ${esc(S.run.integrity.detail)}</div>`);
    S.run.stages.filter((s) => ["failed", "blocked", "rework_required"].includes(s.status)).forEach((s) =>
      blockers.push(`<div class="note ${s.status === "failed" ? "crit" : "warn"}">${pill(s.status)} <strong>${esc(s.label)}</strong>${s.note ? " — " + esc(s.note) : ""}</div>`));
    S.run.git.pull_requests.filter((p) => p.blocked_below_5).forEach((p) =>
      blockers.push(`<div class="note warn"><strong>${esc(p.id)}</strong> blocked at ${esc(p.score)} — below the 5/5 merge gate</div>`));
    const activeAgents = S.run.agents.filter((a) => a.status === "running");
    out += `<div class="panel"><h2>Active run <span class="tag">${esc(r.run_id)}</span></h2>
      <div class="row" style="margin-bottom:10px">${pill(r.status)}<span class="tag">Phase ${esc(r.current_phase)}</span>${storyTag()}<span class="muted small">started ${esc(ago(r.created_at))} · updated ${esc(ago(r.updated_at))}</span></div>
      <p style="margin:0 0 12px">${esc(r.problem_statement)}</p>
      <div class="small muted" style="margin-bottom:6px">${done} of ${S.run.stages.length} stages completed${(r.workflow_version || 1) >= 3 ? " (stages 4–7 show the current story's cycle)" : ""} — click a segment for details</div>
      <div class="strip">${strip}</div><div class="legend">${lg}</div></div>
      ${(r.workflow_version || 1) >= 3 ? nextStoryPanel(true) : ""}
      <div class="grid two">
        <div class="panel"><h2>Pending approvals <span class="tag">${approvals.length}</span></h2>${approvals.length ? approvals.map((a) => `
          <div class="note warn" style="margin-bottom:8px"><div class="row"><strong>${esc(gateLabel(a.gate))}</strong><span class="spacer"></span>
          ${a.pending_request ? `<span class="tag">decision sent: ${esc(a.pending_request.decision)}</span>` : ""}
          <button class="btn warn small" data-action="approval" data-gate="${esc(a.gate)}">Review &amp; decide</button></div>
          <div class="small muted">requested ${esc(ago(a.requested_at))}</div></div>`).join("") : '<div class="muted">Nothing is waiting for a human decision.</div>'}</div>
        <div class="panel"><h2>Current blockers</h2>${blockers.join("") || '<div class="muted">No blockers recorded.</div>'}</div>
      </div>
      <div class="panel"><h2>Active agents <span class="tag">${activeAgents.length}</span></h2>${activeAgents.length ? `<div class="agent-grid">${activeAgents.map(agentCard).join("")}</div>` : '<div class="muted">No agent is running right now.</div>'}</div>
      <div class="panel"><h2>Live activity</h2>${feed(S.events.slice(-40).reverse())}</div>`;
    return out;
  },

  workflow() {
    if (!S.run) return head("Workflow") + noRun();
    const by = Object.fromEntries(S.run.stages.map((s, i) => [s.id, { ...s, n: i + 1 }]));
    const card = (id) => {
      const s = by[id];
      if (!s) return "";
      const gate = s.owner === "human";
      const rv = s.review && s.review.attempts ? `<span>Attempt ${s.review.attempts} · ${esc(s.review.latest.verdict)}</span>` : "";
      const d = s.started_at ? `<span>${fmtDur(span(s.started_at, s.ended_at))}</span>` : "";
      return `<button class="stage ${stCls(s.status)} ${s.status !== "not_started" && s.status !== "not_applicable" ? "glow" : ""} ${gate ? "gate" : ""}" data-action="stage" data-id="${esc(id)}">
        <div class="top"><span class="n">${s.n}</span>${pill(s.status)}</div>
        <div class="name">${esc(s.label)}</div>
        <div class="meta"><span>${esc(gate ? "Human decision" : agentName(s.owner))}</span>${d}${rv}</div>
        ${s.note && ["rework_required", "failed", "blocked", "waiting_for_approval", "not_applicable"].includes(s.status) ? `<div class="note small">${esc(s.note)}</div>` : ""}</button>`;
    };
    const v = S.run.run.workflow_version || 1;
    const cyc = S.run.stories && S.run.stories.cycle_story;
    const cols = flowFor(v).map((p) => {
      const multi = p.lanes.length > 1;
      const par = multi && p.lanes.filter((l) => l.some((id) => by[id].status === "in_progress")).length > 1;
      const st = p.story ? `<span class="tag" title="Repeats for every story">${esc(cyc || "per story")}</span>` : "";
      return `<section class="phase ${p.story ? "per-story" : ""}"><div class="phase-title">${esc(p.t)}${st}${par ? '<span class="parallel">running in parallel</span>' : ""}</div><div class="lanes">${
        p.lanes.map((l, i) => `<div class="lane ${multi ? "" : "single"}">${multi ? `<div class="lane-name">${esc(p.names[i])}</div>` : ""}${l.map(card).join("")}</div>`).join("")}</div></section>`;
    }).join("");
    const lg = ["completed", "in_progress", "waiting_for_approval", "rework_required", "blocked", "failed", "not_started", "not_applicable"].map((k) => pill(k)).join(" ");
    const intro = v < 3 ? `Archived workflow v${v} run (read-only). All ${S.run.stages.length} stages with their recorded status.`
      : `Discovery, requirements, design and QA preparation run once. Stages 4–7 (tagged) repeat for every story on your command “work on next story”${cyc ? ` — they show the cycle of <strong>${esc(cyc)}</strong>` : ""}.`;
    return head("Workflow progress", intro + " Parallel tracks are stacked; dashed cards are human decisions. Click any stage for its agent, timing, artifacts, review history and logs.")
      + `<div class="row">${lg}</div><div class="panel"><div class="flow">${cols}</div></div>`;
  },

  stories() {
    if (!S.run) return head("Stories") + noRun();
    const R = S.run.stories, v = S.run.run.workflow_version || 1;
    if (v < 3) return head("Stories", `Archived workflow v${v} run — stories were built together after a scope selection, not one by one.`)
      + `<div class="panel">${storyTable(R.rows)}</div>`;
    const c = R.counts;
    const tiles = [["Stories", R.rows.length], ["Delivered", c.delivered], ["In progress", c.in_progress], ["Pending", c.pending], ["Rejected", c.rejected]]
      .map(([l, n]) => `<div class="card"><div class="label">${esc(l)}</div><div class="value">${esc(n)}</div></div>`).join("");
    const hist = R.rows.flatMap((s) => (s.history || []).map((h) => ({ s, h }))).sort((a, b) => (b.h.at || "").localeCompare(a.h.at || ""))
      .map(({ s, h }) => `<li class="${h.outcome === "delivered" ? "st-good" : "st-crit"}"><span class="ic">${h.outcome === "delivered" ? "✓" : "✕"}</span><span><strong>${esc(s.id)}</strong> ${esc(h.outcome)} (cycle ${esc(h.cycle)}) via ${esc(h.source)}${h.comment ? ` — “${esc(h.comment)}”` : ""}${(h.prs || []).length ? ` <span class="muted small">PRs ${esc(h.prs.join(", "))}</span>` : ""}</span><time>${esc(ago(h.at))}</time></li>`).join("");
    return head("Story execution", "Each story goes through task decomposition → frontend + backend development, review and 5/5 PR review → merge + build/smoke tests → final QA of its acceptance criteria → your delivery approval. The next story starts only on your command.")
      + `<div class="cards">${tiles}</div>` + nextStoryPanel(false)
      + `<div class="panel"><h2>Backlog</h2>${storyTable(R.rows, R.current)}</div>`
      + `<div class="panel"><h2>Delivery history</h2>${hist ? `<ul class="feed">${hist}</ul>` : '<div class="muted">No story delivered yet.</div>'}</div>`;
  },

  agents() {
    if (!S.run) return head("Agents") + noRun();
    const rows = S.run.agents.map((a) => {
      const m = a.configured_model.error ? "config error" : `${a.configured_model.model} (${a.configured_model.source})`;
      const tokens = a.usage ? fmtInt(a.usage.total_tokens) : a.reported_tokens != null ? `${fmtInt(a.reported_tokens)}*` : a.attempts ? "Unavailable" : "0";
      return `<tr class="click" data-action="agent" data-id="${esc(a.agent)}"><td><strong>${esc(agentName(a.agent))}</strong></td><td>${esc(m)}${a.models_used.length ? `<div class="small muted">ran: ${esc(a.models_used.join(", "))}</div>` : ""}</td><td>${pill(a.status)}</td><td class="num">${tokens}</td><td class="num">${fmtDur(a.duration_ms)}</td><td class="num">${a.attempts}</td><td>${a.result ? pill(a.result === "Done" ? "completed" : a.result === "Running" ? "running" : a.result) : '<span class="muted">—</span>'}</td></tr>`;
    }).join("");
    return head("Agent monitor", "Each specialist agent with its assigned model, live status, real token usage and review results.")
      + `<div class="agent-grid">${S.run.agents.map(agentCard).join("")}</div>
      <div class="panel"><h2>Agent table</h2><div class="tbl-wrap"><table class="tbl"><thead><tr><th>Agent</th><th>Assigned model</th><th>Status</th><th class="num">Tokens used</th><th class="num">Duration</th><th class="num">Invocations</th><th>Result</th></tr></thead><tbody>${rows}</tbody></table></div>
      <p class="small muted">* Claude Code's own reported total, shown when per-call usage could not be read from the transcript.</p></div>`;
  },

  models() {
    const M = S.models;
    if (!M) return head("Model management") + '<div class="empty">Loading…</div>';
    const provs = Object.entries(M.providers);
    const provSel = (key, cur) => `<select data-key="${esc(key)}" aria-label="Provider">${provs.map(([id, p]) => `<option value="${esc(id)}" ${id === cur ? "selected" : ""}>${esc(p.label || id)}</option>`).join("")}</select>`;
    const modelSel = (key, provider, cur) => {
      const p = M.providers[provider];
      return `<select data-key="${esc(key)}" aria-label="Model">${(p ? p.models : []).map((m) => `<option value="${esc(m.id)}" ${m.id === cur ? "selected" : ""}>${esc(m.label || m.id)}</option>`).join("")}</select>`;
    };
    const d = M.default || {};
    const gp = S.drafts["gdef-p"] || d.provider, gm = S.drafts["gdef-m"] || d.model;
    const pendingFor = (agent) => M.pending.filter((r) => r.agent === agent || (!r.agent && agent === "*"));
    const rows = M.agents.map((a) => {
      const eff = a.effective.error ? `<span class="pill st-crit">config error</span>` : `<strong>${esc(a.effective.model)}</strong> <span class="small muted">${esc(a.effective.provider)} · ${esc(a.effective.source)}</span>`;
      const p = S.drafts[`m-${a.agent}-p`] || (a.override || d).provider;
      const m = S.drafts[`m-${a.agent}-m`] || (a.override || d).model;
      const pend = pendingFor(a.agent);
      return `<tr><td><strong>${esc(agentName(a.agent))}</strong></td><td>${eff}${pend.length ? `<div class="small"><span class="tag local">pending: ${esc(pend.map((x) => x.type === "model_clear" ? "use default" : x.model).join(", "))}</span></div>` : ""}</td>
        <td><div class="row">${provSel(`m-${a.agent}-p`, p)}${modelSel(`m-${a.agent}-m`, p, m)}</div></td>
        <td><div class="row"><button class="btn small primary" data-action="model-save" data-agent="${esc(a.agent)}">Request change</button>${a.override ? `<button class="btn small ghost" data-action="model-clear" data-agent="${esc(a.agent)}">Use global default</button>` : ""}</div></td></tr>`;
    }).join("");
    const prov = provs.map(([id, p]) => `<div class="note ${p.ready ? "" : "crit"}"><div class="row"><strong>${esc(p.label || id)}</strong>${pill(p.ready ? "completed" : "failed", p.ready ? "Ready" : "Not usable")}</div>
      <div class="small">${esc(p.status)}</div><div class="small muted">${esc(p.mechanism || "")}</div><div class="small muted">Model list: ${esc(p.models_source || "")}</div></div>`).join("");
    const hist = M.history.slice().reverse().map((e) => `<li class="st-idle"><span class="ic">⚙</span><span>${esc(e.summary)}</span><time>${esc(ago(e.ts))}</time></li>`).join("");
    const pend = M.pending.map((r) => `<li class="st-warn"><span class="ic">⏳</span><span>${esc(r.type)} ${esc(r.agent || "")} ${esc(r.model || "")} — waiting for the Orchestrator</span><time>${esc(ago(r.created_at))}</time></li>`).join("");
    return head("Agent model configuration", "Choose the model each agent uses. Changes are sent to the Orchestrator as requests; it validates and applies them at its next checkpoint (or run <code>/software-factory sync</code>). Agents already running keep their model — the change applies to their next invocation or retry, and every invocation records the model it actually used.")
      + `<div class="grid two"><div class="panel"><h2>Providers</h2>${prov}</div>
         <div class="panel"><h2>Global default</h2><p class="small muted" style="margin-top:0">Used by every agent without an individual override.</p>
         <div class="row">${provSel("gdef-p", gp)}${modelSel("gdef-m", gp, gm)}<button class="btn primary small" data-action="model-default-save">Request change</button></div>
         <p class="small">Current: <strong>${esc(d.provider)}/${esc(d.model)}</strong></p>
         <button class="btn danger small" data-action="model-reset">Reset all agents to factory defaults</button></div></div>
       <div class="panel"><h2>Individual agent configuration</h2><div class="tbl-wrap"><table class="tbl"><thead><tr><th>Agent</th><th>Current model</th><th>Change model</th><th></th></tr></thead><tbody>${rows}</tbody></table></div></div>
       <div class="grid two"><div class="panel"><h2>Pending requests</h2>${pend ? `<ul class="feed">${pend}</ul>` : '<div class="muted">None.</div>'}</div>
       <div class="panel"><h2>Applied changes</h2>${hist ? `<ul class="feed">${hist}</ul>` : '<div class="muted">No changes yet.</div>'}</div></div>`;
  },

  tokens() {
    if (!S.run) return head("Token usage") + noRun();
    const U = S.run.usage, t = U.totals;
    const tiles = t ? [["Model calls", fmtInt(t.calls)], ["Total tokens", fmtK(t.total_tokens), fmtInt(t.total_tokens)], ["Input (uncached)", fmtK(t.input_tokens)],
      ["Cache write", fmtK(t.cache_creation_input_tokens)], ["Cache read", fmtK(t.cache_read_input_tokens)], ["Output", fmtK(t.output_tokens)],
      ["Avg response", fmtDur(t.avg_response_ms)], ["Est. cost", fmtUSD(t.cost_usd), t.unpriced_calls ? `${t.unpriced_calls} call(s) without pricing` : "configured list prices"]]
      .map(([l, v, s]) => `<div class="card"><div class="label">${esc(l)}</div><div class="value">${esc(v)}</div>${s ? `<div class="sub">${esc(s)}</div>` : ""}</div>`).join("") : "";
    const missing = U.invocations_without_usage.length ? `<div class="note warn">Usage unavailable for ${esc(U.invocations_without_usage.join(", "))} — no matching subagent transcript was found (the dashboard never estimates tokens from text length).</div>` : "";
    const runRows = S.overview.runs.filter((r) => r.tokens).map((r) => ({ label: r.run_id, values: r, cost: r.cost_usd, extra: [`Calls: ${r.calls}`, `Est. cost: ${fmtUSD(r.cost_usd)}`, r.problem_statement.slice(0, 80)] }));
    const invRows = S.run.agents.flatMap((a) => a.invocations.map((i) => ({ a: a.agent, i }))).sort((x, y) => x.i.id.localeCompare(y.i.id)).map(({ a, i }) => {
      const u = i.usage;
      return `<tr><td>${esc(i.id)}</td><td>${esc(agentName(a))}</td><td class="num">${i.attempt}</td><td>${esc(i.model_requested)} → ${esc((i.model_actual || []).join(", ") || "—")}</td><td class="num">${u ? fmtInt(u.calls) : "—"}</td><td class="num">${u ? fmtInt(u.input_tokens) : "Unavailable"}</td><td class="num">${u ? fmtInt(u.cache_creation_input_tokens) : "—"}</td><td class="num">${u ? fmtInt(u.cache_read_input_tokens) : "—"}</td><td class="num">${u ? fmtInt(u.output_tokens) : "Unavailable"}</td><td class="num">${u ? fmtInt(u.total_tokens) : i.reported && i.reported.total_tokens != null ? fmtInt(i.reported.total_tokens) + "*" : "Unavailable"}</td><td class="num">${u ? esc(fmtUSD(u.cost_usd)) : "—"}</td></tr>`;
    }).join("");
    return head("Token usage and cost", "Per-call usage copied from the provider's usage metadata in each subagent transcript. Retries are separate invocations. Cost appears only where the model has configured pricing (factory/config/pricing.json).")
      + (t ? `<div class="cards">${tiles}</div>` : '<div class="empty">No token usage recorded for this run yet.</div>') + missing
      + `<div class="grid two">${stackedBars("by-agent", "Tokens by agent", rowsFrom(U.by_agent, agentName))}${stackedBars("by-model", "Tokens by model", rowsFrom(U.by_model))}</div>`
      + `<div class="grid two">${stackedBars("by-stage", "Tokens by workflow stage", rowsFrom(U.by_stage))}${callsChart(U.calls)}</div>`
      + stackedBars("by-run", "Token consumption by run (comparison)", runRows)
      + `<div class="panel"><h2>Per invocation</h2><div class="tbl-wrap"><table class="tbl"><thead><tr><th>Inv.</th><th>Agent</th><th class="num">Attempt</th><th>Model requested → actual</th><th class="num">Calls</th><th class="num">Input</th><th class="num">Cache W</th><th class="num">Cache R</th><th class="num">Output</th><th class="num">Total</th><th class="num">Cost</th></tr></thead><tbody>${invRows || '<tr><td colspan="11" class="muted">No invocations yet.</td></tr>'}</tbody></table></div><p class="small muted">* Claude Code's reported total for the invocation (no per-call breakdown available).</p></div>`;
  },

  git() {
    if (!S.run) return head("Git & pull requests") + noRun();
    const G = S.run.git;
    const repoCards = G.repos.map((r) => `<div class="card"><div class="label">${esc(r.name)} repository</div><div class="value" style="font-size:18px">${esc(r.main_branch)} <code style="font-size:13px">${esc(r.head || "—")}</code></div>
      <div class="sub">${r.pr_mode === "github" ? "hosted PRs" : '<span class="tag local">LOCAL reviews</span>'} · ${esc(r.target || "")}</div><div class="sub small" title="${esc(r.path)}" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.path)}</div></div>`).join("");
    const wt = G.worktrees.map((w) => `<tr><td>${esc(w.repo)}</td><td><code>${esc(w.branch)}</code></td><td>${esc(agentName(w.agent))}</td><td>${esc((w.stories || []).join(", "))}</td><td class="small">${esc((w.tasks || []).join(", "))}</td><td>${w.latest_commit ? `<code>${esc(w.latest_commit[0])}</code> ${esc(w.latest_commit[1])} <span class="muted small">${esc(w.latest_commit[2])}</span>` : "—"}</td><td class="num" title="${esc((w.changed_files || []).map((f) => f.join(" ")).join("\n"))}">${(w.changed_files || []).length}</td><td>${pill(w.status)}</td></tr>`).join("");
    const prs = G.pull_requests.map((p) => `<tr class="click ${p.blocked_below_5 ? "blocked" : ""}" data-action="pr" data-id="${esc(p.id)}"><td><strong>${esc(p.id)}</strong> ${p.kind === "local" ? '<span class="tag local">LOCAL</span>' : p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">hosted</a>` : ""}</td><td>${esc(p.repo)}</td><td><code>${esc(p.branch)}</code></td><td>${esc(agentName(p.author))}</td><td class="num"><strong>${esc(p.score || "Pending")}</strong></td><td class="num">${p.attempts}</td><td>${pill(p.status)}${p.blocked_below_5 ? ' <span class="small">blocked: below 5/5</span>' : ""}</td><td>${p.merged_sha ? `<code>${esc(p.merged_sha.slice(0, 7))}</code>` : "—"}</td></tr>`).join("");
    const integ = G.integration.slice().reverse().map((r) => `<tr><td>#${r.n}</td><td class="small">${Object.entries(r.main_shas).map(([k, v]) => `${esc(k)} <code>${esc(String(v).slice(0, 7))}</code>`).join("<br>")}</td><td>${r.checks.map((c) => `${pill(c.passed ? "pass" : "fail", (c.repo && c.repo !== "application" ? c.repo + ":" : "") + c.name)} `).join("")}</td><td>${pill(r.passed ? "PASS" : "FAIL")}</td><td>${esc(ago(r.at))}</td><td>${r.checks.map((c) => artLink(c.log, "log")).join(" ")}</td></tr>`).join("");
    const logs = G.repos.map((r) => `<div class="panel"><h2>Recent commits · ${esc(r.name)} / ${esc(r.main_branch)}</h2>${r.log.length ? `<ul class="feed">${r.log.map((l) => `<li class="st-idle"><span class="ic">◆</span><span><code>${esc(l[0])}</code> ${esc(l[1])}</span><time>${esc(l[2])}</time></li>`).join("")}</ul>` : '<div class="muted">—</div>'}</div>`).join("");
    const blockers = G.repos.filter((r) => r.blocker).map((r) => `<div class="note warn">${esc(r.blocker)}</div>`).join("");
    return head("Git and pull requests", "Independent repositories, native worktrees per feature branch (created by the deterministic Git Worktree Manager), PR scores against the 5/5 gate, and integration across both main branches.")
      + blockers
      + `<div class="cards">${repoCards}
        <div class="card"><div class="label">Worktrees</div><div class="value">${G.worktrees.filter((w) => w.status === "active").length}</div><div class="sub">active of ${G.worktrees.length}</div></div>
        <div class="card"><div class="label">Pull requests</div><div class="value">${G.pull_requests.length}</div><div class="sub">${G.pull_requests.filter((p) => p.status === "merged").length} merged · ${G.pull_requests.filter((p) => p.blocked_below_5).length} blocked below 5/5</div></div>
        <div class="card"><div class="label">Integration</div><div class="value" style="font-size:16px">${pill(G.integration_status)}</div><div class="sub">${G.all_merged ? "all PRs merged" : "PRs pending merge"}</div></div></div>
      <div class="panel"><h2>Pull requests</h2>${prs ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>PR</th><th>Repo</th><th>Branch</th><th>Developer</th><th class="num">Score</th><th class="num">Reviews</th><th>Status</th><th>Merge</th></tr></thead><tbody>${prs}</tbody></table></div>` : '<div class="muted">No pull requests yet.</div>'}</div>
      <div class="panel"><h2>Worktrees</h2>${wt ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Repo</th><th>Branch</th><th>Developer</th><th>Stories</th><th>Tasks</th><th>Latest commit</th><th class="num">Changed files</th><th>Status</th></tr></thead><tbody>${wt}</tbody></table></div>` : '<div class="muted">No worktrees yet — the Git Worktree Manager creates them from the Builder\'s plan.</div>'}</div>
      <div class="panel"><h2>Integration runs</h2>${integ ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Run</th><th>Main heads</th><th>Checks</th><th>Result</th><th>When</th><th>Logs</th></tr></thead><tbody>${integ}</tbody></table></div>` : '<div class="muted">Not run yet.</div>'}</div>
      <div class="grid two">${logs}</div>`;
  },

  qa() {
    if (!S.run) return head("QA") + noRun();
    const Q = S.run.qa, s = Q.summary;
    const planned = Q.test_cases.length;
    const tiles = [["Test cases", planned], ["Passed", s ? s.passed : "—"], ["Failed", s ? s.failed : "—"], ["Blocked", s ? s.blocked : "—"],
      ["Skipped", s ? s.skipped : "—"], ["Pass rate", s && s.pass_pct != null ? s.pass_pct + "%" : "—"], ["Defects", s ? s.defects : Q.defects.length],
      ["Open defects", s ? s.defects_open : "—"], ["Fixed", s ? s.defects_fixed : "—"], ["Reopened", s ? s.defects_reopened : "—"],
      ["Story coverage", Q.stories_total ? `${Q.stories_covered}/${Q.stories_total}` : "—"]]
      .map(([l, v]) => `<div class="card"><div class="label">${esc(l)}</div><div class="value">${esc(v)}</div></div>`).join("");
    const f = S.qaFilter;
    const cases = Q.test_cases.filter((c) => f === "all" || c.status === f).map((c) => `<tr class="click" data-action="test" data-id="${esc(c.id)}"><td><strong>${esc(c.id)}</strong></td><td>${esc(c.title || "")}</td><td>${esc(c.story || "")}</td><td>${esc(c.requirement || "")}</td><td>${esc(c.type || "")}</td><td>${pill(c.status)}</td><td class="num">${c.evidence.length}</td></tr>`).join("");
    const stories = Q.per_story.map((p) => `<tr><td>${esc(p.story)}</td><td class="num">${p.total}</td><td class="num">${p.pass}</td><td class="num">${p.fail}</td><td class="num">${p.blocked}</td><td class="num">${p.skipped}</td><td class="num">${p.not_run}</td></tr>`).join("");
    const defects = Q.defects.map((d) => `<tr><td><strong>${esc(d.id)}</strong></td><td>${esc(d.title)}</td><td>${esc(d.severity)}</td><td>${pill(d.status === "open" ? "failed" : d.status === "reopened" ? "rework" : "completed", d.status)}</td><td>${esc(d.test_case || "")}</td><td>${esc(title(d.owner || ""))}</td></tr>`).join("");
    return head("QA monitoring", "Early QA analysis and final verification of the integrated main branch. A test case counts as passed only with recorded execution evidence.")
      + `<div class="row">${pill(Q.analysis_status, "QA analysis: " + (STATUS[Q.analysis_status] || [Q.analysis_status])[0])} ${Q.verdict ? pill(Q.verdict, "Final QA: " + Q.verdict) : pill("not_started", "Final QA: not run")} ${Q.tested_commits ? Object.entries(Q.tested_commits).map(([k, v]) => `<span class="tag">tested ${esc(k)} <code>${esc(String(v).slice(0, 7))}</code></span>`).join(" ") : ""}</div>
      <div class="cards">${tiles}</div>
      <div class="panel"><h2>Test cases <select data-key="qa-filter" aria-label="Filter test cases">${["all", "pass", "fail", "blocked", "skipped", "not_run"].map((o) => `<option ${o === f ? "selected" : ""}>${o}</option>`).join("")}</select></h2>${cases ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>ID</th><th>Title</th><th>Story</th><th>Req.</th><th>Type</th><th>Status</th><th class="num">Evidence</th></tr></thead><tbody>${cases}</tbody></table></div>` : '<div class="muted">No test cases yet (QA writes qa/test-cases.json during early analysis).</div>'}</div>
      <div class="grid two"><div class="panel"><h2>Execution by story</h2>${stories ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Story</th><th class="num">Total</th><th class="num">Pass</th><th class="num">Fail</th><th class="num">Blocked</th><th class="num">Skipped</th><th class="num">Not run</th></tr></thead><tbody>${stories}</tbody></table></div>` : '<div class="muted">—</div>'}</div>
      <div class="panel"><h2>Defects</h2>${defects ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>ID</th><th>Title</th><th>Severity</th><th>Status</th><th>Test</th><th>Owner</th></tr></thead><tbody>${defects}</tbody></table></div>` : '<div class="muted">No defects recorded.</div>'}</div></div>`;
  },

  knowledge() {
    const K = S.knowledge;
    if (!K) return head("Knowledge") + '<div class="empty">Loading…</div>';
    const q = (S.drafts["kb-q"] || "").toLowerCase(), cat = S.drafts["kb-cat"] || "all", stf = S.drafts["kb-status"] || "all";
    const list = K.lessons.filter((l) => (cat === "all" || l.category === cat) && (stf === "all" || l.status === stf)
      && (!q || [l.id, l.title, l.description, (l.tags || []).join(" "), l.origin_run].join(" ").toLowerCase().includes(q)));
    const tiles = [["Approved", K.counts.approved, "used in future runs"], ["Proposed", K.counts.proposed, "awaiting human approval"],
      ["Deactivated", K.counts.deactivated], ["Deleted", K.counts.deleted, "kept for audit"], ["Version", "v" + K.version, K.updated_at ? "updated " + ago(K.updated_at) : "empty"]]
      .map(([l, v, sub]) => `<div class="card"><div class="label">${esc(l)}</div><div class="value">${esc(v)}</div>${sub ? `<div class="sub">${esc(sub)}</div>` : ""}</div>`).join("");
    const rows = list.map((l) => `<tr class="click" data-action="lesson" data-id="${esc(l.id)}"><td><strong>${esc(l.id)}</strong></td><td>${esc(l.title)}</td><td class="small">${esc(K.categories[l.category] || l.category)}</td><td>${esc(l.scope)}${l.project ? `<div class="small muted">${esc(l.project)}</div>` : ""}</td><td>${esc(l.kind)}</td><td>${esc(l.confidence)}</td><td>${pill(l.status)}</td><td class="num">${l.reuse_count || 0}</td><td class="num">${(l.outcomes || {}).helped || 0} / ${(l.outcomes || {}).harmful || 0}</td><td class="small">${esc(l.origin_run)}</td></tr>`).join("");
    const pend = K.pending.map((r) => `<li class="st-warn"><span class="ic">⏳</span><span>${esc(r.type.replace("kb_", ""))} ${esc(r.lesson || "")} — waiting for the Orchestrator (factoryctl sync)</span><time>${esc(ago(r.created_at))}</time></li>`).join("");
    const props = K.proposals.map((p) => `<li class="st-idle"><span class="ic">✎</span><span><strong>${esc(p.id)}</strong> ${esc(p.target || "")} ${esc(p.name || "")}: ${esc(p.proposal)} <span class="muted small">(${esc(p.run)}, ${esc(p.status)})</span></span><time>${esc(ago(p.created_at))}</time></li>`).join("");
    const hist = K.history.slice().reverse().map((h) => `<li class="st-idle"><span class="ic">•</span><span>v${h.version} <strong>${esc(h.action)}</strong> ${esc(h.lesson || (h.lessons || []).join(", ") || h.run || "")} <span class="muted small">by ${esc(h.actor)}</span></span><time>${esc(ago(h.ts))}</time></li>`).join("");
    const opts = (key, values, cur) => `<select data-key="${key}" aria-label="${key}">${values.map(([v, l]) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
    return head("Factory memory & learning", "Lessons the Learning Agent proposed from finished runs. Only lessons you approve are reused — and only the few relevant to each agent and stage. Actions are sent to the Orchestrator as requests (applied by <code>factoryctl sync</code>).",
      '<button class="btn danger small" data-action="kb-clear">Clear knowledge base…</button>')
      + `<div class="cards">${tiles}</div>`
      + `<div class="panel"><div class="row" style="margin-bottom:10px"><input type="text" data-key="kb-q" placeholder="Search lessons…" value="${esc(S.drafts["kb-q"] || "")}" aria-label="Search lessons" style="min-width:220px">
         ${opts("kb-cat", [["all", "All categories"], ...Object.entries(K.categories)], cat)}
         ${opts("kb-status", [["all", "Any status"], ["proposed", "Proposed"], ["approved", "Approved"], ["deactivated", "Deactivated"]], stf)}
         <span class="muted small">${list.length} shown</span></div>
         ${rows ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>ID</th><th>Lesson</th><th>Category</th><th>Scope</th><th>Kind</th><th>Confidence</th><th>Status</th><th class="num">Reused</th><th class="num">Helped / harmful</th><th>From run</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty">No lessons yet. They appear after a finished run goes through the Learning Agent (<code>/software-factory learn &lt;run-id&gt;</code>).</div>'}</div>
      <div class="grid two"><div class="panel"><h2>Pending requests</h2>${pend ? `<ul class="feed">${pend}</ul>` : '<div class="muted">None.</div>'}</div>
      <div class="panel"><h2>Improvement proposals <span class="tag">never auto-applied</span></h2>${props ? `<ul class="feed">${props}</ul>` : '<div class="muted">None.</div>'}</div></div>
      <div class="panel"><h2>Audit history</h2>${hist ? `<ul class="feed">${hist}</ul>` : '<div class="muted">No changes yet.</div>'}</div>`;
  },

  artifacts() {
    if (!S.run) return head("Artifacts") + noRun();
    const list = S.artifacts || [];
    const groups = {};
    list.forEach((a) => (groups[a.folder] = groups[a.folder] || []).push(a));
    const order = ["requirements", "brd", "stories", "designs", "qa", "implementation", "reviews", "pull-requests", "reports", "app", "(run)"];
    const cur = S.artifact && S.artifact.path;
    const tree = Object.keys(groups).sort((a, b) => order.indexOf(a) - order.indexOf(b)).map((g) => `<details ${!cur || cur.startsWith(g + "/") || g === "(run)" ? "open" : ""}><summary>${esc(g)} <span class="muted small">${groups[g].length}</span></summary>${groups[g].map((a) => `<button class="linkbtn" data-action="artifact" data-path="${esc(a.path)}" ${a.path === cur ? 'aria-current="true"' : ""}>${esc(a.path.split("/").slice(g === "(run)" ? 0 : 1).join("/"))}</button>`).join("")}</details>`).join("");
    return head("Artifact explorer", "Everything the agents and the Orchestrator produced for this run. Agent-generated HTML opens in a sandbox.")
      + `<div class="explorer"><div class="panel tree">${tree || '<div class="muted">No artifacts yet.</div>'}</div><div class="panel viewer">${viewer()}</div></div>`;
  },

  history() {
    const runs = S.overview.runs.slice().reverse();
    if (!runs.length) return head("Run history") + noRun();
    const rows = runs.map((r) => `<tr class="click" data-action="select-run" data-run="${esc(r.run_id)}"><td><strong>${esc(r.run_id)}</strong>${r.run_id === S.runId ? ' <span class="tag">selected</span>' : ""}</td><td>${esc(r.problem_statement.slice(0, 90))}</td><td>${esc(when(r.created_at))}</td><td>${pill(r.status)}</td><td>${esc(r.current_phase)}</td><td class="num">${(r.workflow_version || 1) >= 3 ? `${r.stories_delivered}/${r.stories_total}` : "—"}</td><td class="num">${r.stages_completed}/${r.stages_total}</td><td class="num">${fmtK(r.tokens)}</td><td class="num">${esc(r.tokens ? fmtUSD(r.cost_usd) : "—")}</td><td class="num">${r.prs_merged}</td><td>${r.qa_verdict ? pill(r.qa_verdict) : "—"}</td></tr>`).join("");
    return head("Run history", "Every factory run keeps its own folder, state, events, tokens and artifacts. Click a run to inspect it.")
      + `<div class="panel"><div class="tbl-wrap"><table class="tbl"><thead><tr><th>Run</th><th>Problem statement</th><th>Started</th><th>Status</th><th>Phase</th><th class="num">Stories delivered</th><th class="num">Stages</th><th class="num">Tokens</th><th class="num">Cost</th><th class="num">PRs merged</th><th>Last QA</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
  },

  settings() {
    const st = S.settings;
    if (!st) return head("Settings") + '<div class="empty">Loading…</div>';
    const pr = Object.entries((st.pricing || {}).models || {}).map(([m, p]) => `<tr><td><code>${esc(m)}</code></td><td class="num">$${p.input}</td><td class="num">$${p.output}</td><td class="num">$${p.cache_write_5m}</td><td class="num">$${p.cache_write_1h}</td><td class="num">$${p.cache_read}</td><td>${p.long_context ? `above ${fmtInt(p.long_context.above_prompt_tokens)} prompt tokens: $${p.long_context.input} / $${p.long_context.output}` : ""}</td></tr>`).join("");
    return head("Settings", "Read-only view of factory configuration. Configuration is owned by the Orchestrator; ask it (or use Model management) to change things.")
      + `<div class="grid two"><div class="panel"><h2>Factory</h2><dl class="kvs"><dt>Retry limit</dt><dd>${esc(st.settings.retry_limit)} failed attempts per review loop, then human escalation</dd><dt>Main branch</dt><dd><code>${esc(st.settings.main_branch)}</code></dd><dt>Check timeout</dt><dd>${esc(st.settings.check_timeout_seconds)}s</dd><dt>Factory root</dt><dd><code>${esc(st.root)}</code></dd><dt>Runs</dt><dd><code>${esc(st.runs_dir)}</code></dd><dt>Dashboard inbox</dt><dd><code>${esc(st.inbox)}</code></dd><dt>Transcripts</dt><dd><code>${esc(st.transcripts)}</code></dd><dt>Python</dt><dd>${esc(st.python)}</dd></dl></div>
       <div class="panel"><h2>Appearance</h2><button class="btn" data-action="theme">Switch to ${document.documentElement.dataset.theme === "dark" ? "light" : "dark"} theme</button>
       <h3>Security</h3><p class="small">Bound to localhost. Control actions need the per-launch token, are validated by the server and applied only by the Orchestrator. Secrets are redacted from everything shown here.</p></div></div>
       <div class="panel"><h2>Pricing used for cost estimates</h2><p class="small muted" style="margin-top:0">${esc((st.pricing || {}).source || "No pricing configured — cost shows as Unavailable.")}</p>${pr ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Model</th><th class="num">Input /1M</th><th class="num">Output /1M</th><th class="num">Cache write 5m</th><th class="num">Cache write 1h</th><th class="num">Cache read</th><th>Tier</th></tr></thead><tbody>${pr}</tbody></table></div>` : ""}</div>`;
  },
};

function gateLabel(g) {
  if (g === "story_delivery") {
    const a = S.run && S.run.approvals.find((x) => x.gate === g);
    return "Story delivery approval" + (a && a.story ? ` — ${a.story}` : "");
  }
  if (g === "human_scope") return "Story selection & scope (v2)";
  if (g === "human_design") return "Human design approval (v1)";
  if (g === "human_final") return "Human final approval";
  if (g.startsWith("escalation:")) return "Escalation — " + g.slice(11);
  return g;
}
function storyTag() {
  const R = S.run && S.run.stories;
  if (!R || (S.run.run.workflow_version || 1) < 3) return "";
  return R.current ? `<span class="tag">Story ${esc(R.current)}</span>` : `<span class="tag">${R.counts.delivered}/${R.rows.length} stories delivered</span>`;
}
function storyTable(rows, current) {
  if (!rows.length) return '<div class="muted">No stories yet — the Business Analyst writes stories/stories.json.</div>';
  return `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Story</th><th>Title</th><th>Priority</th><th>Depends on</th><th>Status</th><th class="num">Cycles</th><th>Pull requests</th><th>Final QA</th><th>Delivered</th></tr></thead><tbody>${rows.map((s) =>
    `<tr${s.id === current ? ' class="blocked"' : ""}><td><strong>${esc(s.id)}</strong></td><td>${esc(s.title || "")}</td><td>${esc(s.priority || "—")}</td><td class="small">${esc((s.depends_on || []).join(", ") || "—")}</td><td>${pill(s.status)}</td><td class="num">${s.cycle || 0}</td>
     <td class="small">${s.prs.length ? s.prs.map((p) => `<button class="linkbtn" data-action="pr" data-id="${esc(p.id)}">${esc(p.id)}</button> ${esc(p.repo || "")} ${esc(p.score || "")} ${esc(p.status)}`).join("<br>") : "—"}</td>
     <td>${s.qa_verdict ? pill(s.qa_verdict) + (s.qa_summary ? ` <span class="small muted">${s.qa_summary.passed}/${s.qa_summary.total}</span>` : "") : "—"}</td><td class="small">${esc(s.delivered_at ? when(s.delivered_at) : "—")}</td></tr>`).join("")}</tbody></table></div>`;
}
function nextStoryPanel(compact) {
  const R = S.run.stories, N = R.next;
  if (R.current && compact) return "";
  if (!R.rows.length && compact) return "";
  let body;
  if (N.pending_request) {
    body = `<div class="note warn">Command sent ${esc(ago(N.pending_request.created_at))}: <strong>work on ${esc(N.pending_request.story || "the next story")}</strong>. Waiting for the Orchestrator to pick it up (it runs <code>factoryctl story-start</code>).</div>`;
  } else if (N.can_start) {
    const opts = [["", `Next by priority — ${N.next}`], ...N.eligible.map((id) => [id, id])];
    const cur = S.drafts["next-story"] || "";
    body = `<div class="row"><select data-key="next-story" aria-label="Story to work on">${opts.map(([v, l]) => `<option value="${esc(v)}" ${v === cur ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>
      <button class="btn primary" data-action="story-next">▶ Work on next story</button><span class="muted small">${N.eligible.length} eligible (pending, dependencies delivered)</span></div>
      <p class="small muted" style="margin-bottom:0">Sent to the Orchestrator as your command; it records it and starts the story's cycle. Nothing starts on its own.</p>`;
  } else {
    body = `<div class="muted small">Not available right now:</div><ul class="small">${N.blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>`;
  }
  return `<div class="panel"><h2>Next story ${R.current ? `<span class="tag">working on ${esc(R.current)}</span>` : ""}</h2>${body}</div>`;
}
async function storyNext() {
  const N = S.run.stories.next;
  const pick = selected("next-story", "");
  if (!confirm(`Work on ${pick || N.next}${pick ? "" : " (next by priority)"}?`)) return;
  try {
    await post({ type: "story_next", run: S.runId, ...(pick ? { story: pick } : {}) });
    delete S.drafts["next-story"];
    toast("Command sent to the Orchestrator.");
    refresh();
  } catch (e) { toast(e.message, true); }
}
function agentCard(a) {
  const cat = (S.meta && S.meta.agents[a.agent]) || {};
  const status = a.status === "pending" ? "pending" : a.status;
  const tokens = a.usage ? fmtK(a.usage.total_tokens) : a.reported_tokens != null ? fmtK(a.reported_tokens) + "*" : a.attempts ? "Unavailable" : "0";
  const model = a.configured_model.error ? "config error" : a.configured_model.model;
  return `<button class="agent-card ${stCls(status)} ${status !== "pending" ? "glow" : ""}" data-action="agent" data-id="${esc(a.agent)}">
    <div class="head"><span class="avatar">${esc(initials(a.agent))}</span><div><div class="title">${esc(cat.title || title(a.agent))}</div>${pill(status)}</div></div>
    ${a.current_task ? `<div class="task">${esc(a.current_task)}</div>` : ""}
    <div class="kv"><span>Model</span><b>${esc(model)}</b><span>Tokens</span><b>${esc(tokens)}</b><span>Invocations</span><b>${a.attempts}</b><span>Duration</span><b>${fmtDur(a.duration_ms)}</b><span>Result</span><b>${esc(a.result || "—")}</b></div></button>`;
}
const EV_ICON = { story_started: ["▶", "st-run"], agent_started: ["▶", "st-run"], agent_finished: ["■", "st-good"], review_recorded: ["✎", "st-idle"], pr_reviewed: ["★", "st-idle"], pr_merged: ["⇢", "st-good"], gate_requested: ["⏸", "st-warn"], gate_decided: ["✓", "st-good"], loop_escalated: ["⚑", "st-warn"], run_completed: ["✓", "st-good"], run_failed: ["✕", "st-crit"], integration_ran: ["⚙", "st-idle"], qa_ingested: ["✔", "st-idle"], worktree_created: ["⎇", "st-idle"], pr_opened: ["⇄", "st-run"], check_ran: ["⚙", "st-idle"], stage_changed: ["•", "st-idle"], usage_collected: ["Σ", "st-idle"], model_config_changed: ["⚙", "st-idle"] };
function feed(events) {
  if (!events.length) return '<div class="muted">No events yet.</div>';
  return `<ul class="feed">${events.map((e) => {
    const [ic, cls] = EV_ICON[e.type] || ["•", "st-idle"];
    const bad = /FAIL|fail|rework|refused|escalat/.test(e.summary) ? "st-serious" : cls;
    return `<li class="${bad}"><span class="ic" aria-hidden="true">${ic}</span><span>${esc(e.summary)}</span><time title="${esc(when(e.ts))}">${esc(ago(e.ts))}</time></li>`;
  }).join("")}</ul>`;
}

/* ---------------- markdown (escaped first, then a small safe subset) ---------------- */
function md(src) {
  const lines = esc(src).split(/\r?\n/);
  const out = [];
  let i = 0;
  const inline = (s) => s.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  while (i < lines.length) {
    const l = lines[i];
    if (/^```/.test(l)) { const buf = []; i++; while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]); i++; out.push(`<pre><code>${buf.join("\n")}</code></pre>`); continue; }
    const h = l.match(/^(#{1,6})\s+(.*)$/);
    if (h) { out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`); i++; continue; }
    if (/^\s*\|.*\|\s*$/.test(l)) {
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]);
      const cells = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
      const body = rows.filter((r) => !/^\s*\|[\s:|-]+\|\s*$/.test(r));
      out.push(`<table>${body.map((r, k) => `<tr>${cells(r).map((c) => (k === 0 ? `<th>${c}</th>` : `<td>${c}</td>`)).join("")}</tr>`).join("")}</table>`);
      continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
      const ordered = /^\s*\d+\./.test(l);
      const items = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, ""));
      out.push(`<${ordered ? "ol" : "ul"}>${items.map((x) => `<li>${inline(x)}</li>`).join("")}</${ordered ? "ol" : "ul"}>`);
      continue;
    }
    if (!l.trim()) { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|```|\s*\||\s*([-*]|\d+\.)\s)/.test(lines[i])) para.push(lines[i++]);
    out.push(`<p>${inline(para.join(" "))}</p>`);
  }
  return out.join("");
}

/* ---------------- artifact viewer ---------------- */
function rawUrl(p, mode = "raw") { return `/api/runs/${encodeURIComponent(S.runId)}/artifact?path=${encodeURIComponent(p)}&mode=${mode}`; }
function viewer() {
  const a = S.artifact;
  if (!a) return '<div class="muted">Select an artifact to view it.</div>';
  const p = a.path;
  const ext = (p.split(".").pop() || "").toLowerCase();
  const bar = `<div class="row" style="margin-bottom:10px"><code>${esc(p)}</code><span class="spacer"></span><a class="btn small" href="${rawUrl(p)}" target="_blank" rel="noopener">Open</a><a class="btn small" href="${rawUrl(p, "download")}">Download</a></div>`;
  if (["html", "htm"].includes(ext)) return bar + `<iframe src="${rawUrl(p)}" sandbox title="${esc(p)}"></iframe>`;
  if (["png", "jpg", "jpeg", "gif", "webp", "svg"].includes(ext)) return bar + `<img src="${rawUrl(p)}" alt="${esc(p)}">`;
  if (a.error) return bar + `<div class="note crit">${esc(a.error)}</div>`;
  if (a.binary) return bar + '<div class="muted">Binary file — use Download.</div>';
  if (a.text == null) return bar + '<div class="muted">Loading…</div>';
  if (ext === "md") return bar + `<div class="md">${md(a.text)}</div>`;
  if (ext === "json") { try { return bar + `<pre>${esc(JSON.stringify(JSON.parse(a.text), null, 2))}</pre>`; } catch (e) { /* fall through */ } }
  return bar + `<pre>${esc(a.text)}</pre>`;
}
async function openArtifact(path) {
  S.artifact = { path };
  closeDrawer();
  if (S.view !== "artifacts") { location.hash = "#/artifacts"; } else render();
  const ext = (path.split(".").pop() || "").toLowerCase();
  if (!["html", "htm", "png", "jpg", "jpeg", "gif", "webp", "svg"].includes(ext)) {
    try { Object.assign(S.artifact, await api(`/api/runs/${encodeURIComponent(S.runId)}/artifact?path=${encodeURIComponent(path)}`)); }
    catch (e) { S.artifact.error = e.message; }
  }
  if (!S.artifacts) S.artifacts = await api(`/api/runs/${S.runId}/artifacts`).catch(() => []);
  render();
}

/* ---------------- drawer ---------------- */
let lastFocus = null;
function openDrawer(kind, id) {
  lastFocus = document.activeElement;
  S.drawer = { kind, id };
  S.scopeSel = null;
  renderDrawer();
  $("#drawer").hidden = false;
  $("#scrim").hidden = false;
  $("#drawer-close").focus();
}
function closeDrawer() {
  if (!S.drawer) return;
  S.drawer = null;
  $("#drawer").hidden = true;
  $("#scrim").hidden = true;
  if (lastFocus && lastFocus.focus) lastFocus.focus();
}
function kvs(pairs) { return `<dl class="kvs">${pairs.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>`; }
function renderDrawer() {
  const d = S.drawer;
  if (!d || !S.run) return;
  const R = S.run;
  let t = "", b = "";
  if (d.kind === "stage") {
    const s = R.stages.find((x) => x.id === d.id);
    if (!s) return closeDrawer();
    t = s.label;
    const rv = s.review;
    b = kvs([["Status", pill(s.status)], ["Phase", esc(s.phase) + (s.track ? ` · track ${esc(s.track)}` : "")], ["Assigned agent", esc(s.owner === "human" ? "Human (explicit decision)" : agentName(s.owner))],
      ["Agents that ran", esc(s.agents.map(agentName).join(", ") || "—")], ["Started", esc(when(s.started_at))], ["Ended", esc(when(s.ended_at))],
      ["Duration", fmtDur(span(s.started_at, s.ended_at))], ["Note", esc(s.note || "—")]])
      + (rv ? `<div class="panel"><h2>Review loop</h2>${kvs([["Attempts", rv.attempts], ["Latest result", rv.latest ? pill(rv.latest.verdict) : "—"], ["Loops", Object.entries(rv.loops).map(([k, v]) => `${esc(k)}: ${pill(v.status)} fails ${v.fails}/${v.allowance}`).join("<br>") || "—"]])}
        ${rv.history.length ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>#</th><th>Loop</th><th>Verdict</th><th>Subject</th><th>Report</th></tr></thead><tbody>${rv.history.map((a) => `<tr><td>${a.n}</td><td>${esc(a.loop)}</td><td>${pill(a.verdict)}${a.score != null ? ` ${a.score}/5` : ""}</td><td><code>${esc(String(a.subject || a.sha || "").slice(0, 12))}</code></td><td>${a.report ? artLink(a.report) : "—"}</td></tr>`).join("")}</tbody></table></div>` : ""}</div>` : "")
      + `<div class="panel"><h2>Input artifacts</h2>${linkList(s.inputs)}</div><div class="panel"><h2>Output artifacts</h2>${linkList(s.outputs)}</div>`
      + `<div class="panel"><h2>Related log</h2>${feed(s.events.slice().reverse())}</div>`;
  } else if (d.kind === "agent") {
    const a = R.agents.find((x) => x.agent === d.id);
    if (!a) return closeDrawer();
    const cat = (S.meta && S.meta.agents[a.agent]) || {};
    t = cat.title || title(a.agent);
    const latest = a.invocations[a.invocations.length - 1];
    const u = a.usage;
    b = `<p class="small muted" style="margin:0">${esc(cat.description || "")}</p>`
      + kvs([["Status", pill(a.status)], ["Current task", esc(a.current_task || "—")], ["Assigned model", a.configured_model.error ? `<span class="pill st-crit">${esc(a.configured_model.error)}</span>` : `${esc(a.configured_model.provider)} / <strong>${esc(a.configured_model.model)}</strong> (${esc(a.configured_model.source)})`],
        ["Models actually used", esc(a.models_used.join(", ") || "—")], ["Invocations", a.attempts], ["Total duration", fmtDur(a.duration_ms)],
        ["Tokens", u ? `${fmtInt(u.total_tokens)} total · in ${fmtInt(u.input_tokens)} · cache W ${fmtInt(u.cache_creation_input_tokens)} · cache R ${fmtInt(u.cache_read_input_tokens)} · out ${fmtInt(u.output_tokens)}` : a.reported_tokens != null ? `${fmtInt(a.reported_tokens)} (Claude Code reported total)` : a.attempts ? "Unavailable" : "0"],
        ["Model calls", u ? fmtInt(u.calls) : "—"], ["Avg response time", u ? fmtDur(u.avg_response_ms) : "—"], ["Est. cost", u ? esc(fmtUSD(u.cost_usd)) : "—"]])
      + `<div class="panel"><h2>Responsibilities</h2><div class="md small">${md(cat.responsibilities || "")}</div></div>`
      + (latest ? `<div class="grid two"><div class="panel"><h2>Inputs (latest)</h2>${linkList(latest.inputs)}</div><div class="panel"><h2>Outputs (latest)</h2>${linkList(latest.outputs)}</div></div>` : "")
      + `<div class="panel"><h2>Execution log</h2>${a.invocations.length ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Inv.</th><th>Stages</th><th>Model</th><th>Status</th><th class="num">Tokens</th><th class="num">Time</th><th>Summary / error</th></tr></thead><tbody>${a.invocations.slice().reverse().map((i) => `<tr><td>${esc(i.id)}<div class="small muted">attempt ${i.attempt}</div></td><td class="small">${esc(i.stages.join(", "))}${i.worktree ? `<div><code>${esc(i.worktree)}</code></div>` : ""}</td><td class="small">${esc(i.model_requested)}${i.model_actual && i.model_actual.length ? ` → ${esc(i.model_actual.join(", "))}` : ""}</td><td>${pill(i.status)}</td><td class="num">${i.usage ? fmtInt(i.usage.total_tokens) : i.reported && i.reported.total_tokens != null ? fmtInt(i.reported.total_tokens) + "*" : "—"}</td><td class="num">${fmtDur(span(i.started_at, i.ended_at))}</td><td class="small">${esc(i.error || i.summary || i.task || "")}</td></tr>`).join("")}</tbody></table></div>` : '<div class="muted">Not invoked yet.</div>'}</div>`
      + `<div class="panel"><h2>Review history</h2>${a.reviews.length ? `<div class="tbl-wrap"><table class="tbl"><thead><tr><th>Loop</th><th>Role</th><th>#</th><th>Verdict</th><th>Report</th></tr></thead><tbody>${a.reviews.slice().reverse().map((r) => `<tr><td>${esc(r.loop)}</td><td>${esc(r.role)}</td><td>${r.n}</td><td>${pill(r.verdict)}${r.score != null ? ` ${r.score}/5` : ""}</td><td>${r.report ? artLink(r.report) : "—"}</td></tr>`).join("")}</tbody></table></div>` : '<div class="muted">No reviews involving this agent yet.</div>'}</div>`;
  } else if (d.kind === "approval") {
    const a = R.approvals.find((x) => x.gate === d.id);
    if (!a) return closeDrawer();
    t = gateLabel(a.gate);
    const key = `appr-${a.gate}`;
    const can = a.status === "waiting" && !a.pending_request;
    b = kvs([["Status", pill(a.status)], ...(a.story ? [["Story", `<strong>${esc(a.story)}</strong>`]] : []), ["Requested", esc(when(a.requested_at))], ["Summary", esc(a.summary || "—")]])
      + `<div class="panel"><h2>Submitted artifacts</h2>${linkList(a.artifacts)}</div>`
      + `<div class="panel"><h2>Review results</h2>${a.reviews.length ? `<div class="tbl-wrap"><table class="tbl"><tbody>${a.reviews.map((r) => `<tr><td>${esc(r.label)}</td><td>${pill(r.status)}</td><td class="small">${esc(r.detail || "")}</td><td>${r.report ? artLink(r.report, "report") : ""}</td></tr>`).join("")}</tbody></table></div>` : '<div class="muted">—</div>'}</div>`
      + `<div class="panel"><h2>Outstanding issues</h2>${a.issues.length ? `<ul>${a.issues.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : '<div class="muted">None recorded.</div>'}</div>`
      + (a.history && a.history.length ? `<div class="panel"><h2>Decision history</h2><ul>${a.history.map((h) => `<li>${esc(when(h.at))}: ${h.story ? `${esc(h.story)} ` : ""}<strong>${esc(h.decision)}</strong> via ${esc(h.source)}${h.comment ? ` — “${esc(h.comment)}”` : ""}</li>`).join("")}</ul></div>` : "")
      + (a.gate === "human_scope" ? scopePanel(a, can) : "")
      + `<div class="panel"><h2>Your decision</h2>${a.pending_request ? `<div class="note warn">Decision sent: <strong>${esc(a.pending_request.decision)}</strong> (${esc(ago(a.pending_request.created_at))}). Waiting for the Orchestrator to record it and resume.</div>` : ""}
        <label class="small" for="cmt">Comment (required to reject or request changes)</label>
        <textarea id="cmt" data-key="${esc(key)}" ${can ? "" : "disabled"} placeholder="What should change, or why you approve…">${esc(S.drafts[key] || "")}</textarea>
        <div class="row" style="margin-top:10px"><button class="btn good" data-action="decide" data-gate="${esc(a.gate)}" data-decision="approve" ${can ? "" : "disabled"}>Approve</button>
        <button class="btn warn" data-action="decide" data-gate="${esc(a.gate)}" data-decision="changes" ${can ? "" : "disabled"}>Request changes</button>
        <button class="btn danger" data-action="decide" data-gate="${esc(a.gate)}" data-decision="reject" ${can ? "" : "disabled"}>Reject</button></div>
        <p class="small muted">Nothing is ever approved automatically. Your decision goes to the Orchestrator, which records it with your comment and resumes (or reroutes) the run.</p></div>`;
  } else if (d.kind === "pr") {
    const p = R.git.pull_requests.find((x) => x.id === d.id);
    if (!p) return closeDrawer();
    t = `${p.id} · ${p.title}`;
    const rub = S.meta ? S.meta.rubric : {};
    b = kvs([["Kind", p.kind === "local" ? '<span class="tag local">LOCAL review request — not a hosted PR</span>' : p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.url)}</a>` : "hosted"], ["Branch", `<code>${esc(p.branch)}</code> → <code>${esc(p.base)}</code>`], ["Developer", esc(agentName(p.author))], ["Stories", esc(p.stories.join(", "))], ["Status", pill(p.status)], ["Score", `<strong>${esc(p.score || "Pending")}</strong>`], ["Head", `<code>${esc((p.head_sha || "").slice(0, 10))}</code>`], ["Merged", p.merged_sha ? `<code>${esc(p.merged_sha.slice(0, 10))}</code> ${esc(when(p.merged_at))}` : "—"], ["Description", p.body ? artLink(p.body) : "—"]])
      + `<div class="panel"><h2>Review history</h2>${p.reviews.length ? p.reviews.slice().reverse().map((r) => `<div class="note ${r.verdict === "PASS" ? "" : "warn"}" style="margin-bottom:8px"><div class="row"><strong>Attempt ${r.attempt}</strong>${pill(r.verdict)}<strong>${r.total}/5</strong><code>${esc(r.sha.slice(0, 7))}</code><span class="spacer"></span>${artLink(r.report)}</div>
          <table class="tbl small"><tbody>${Object.entries(r.scores).map(([k, v]) => `<tr><td>${esc(rub[k] || k)}</td><td class="num">${v}/1</td></tr>`).join("")}</tbody></table>
          ${r.reasons.length ? `<div class="small">Blocked by: ${esc(r.reasons.join("; "))}</div>` : ""}</div>`).join("") : '<div class="muted">Not reviewed yet.</div>'}</div>`
      + `<div class="panel"><h2>Automated checks</h2>${p.checks.length ? `<table class="tbl"><thead><tr><th>Check</th><th>Commit</th><th>Result</th><th>Log</th></tr></thead><tbody>${p.checks.slice().reverse().map((c) => `<tr><td>${esc(c.name)}<div class="small muted"><code>${esc(c.cmd)}</code></div></td><td><code>${esc(c.sha.slice(0, 7))}</code></td><td>${pill(c.passed ? "pass" : "fail")}</td><td>${artLink(c.log)}</td></tr>`).join("")}</tbody></table>` : '<div class="muted">No checks recorded.</div>'}</div>`;
  } else if (d.kind === "lesson") {
    const l = S.knowledge && S.knowledge.lessons.find((x) => x.id === d.id);
    if (!l) return closeDrawer();
    t = `${l.id} · ${l.title}`;
    const act = (a, label, cls, ok) => (ok ? `<button class="btn ${cls}" data-action="kb" data-kb="${a}" data-lesson="${esc(l.id)}">${label}</button>` : "");
    const hist = S.knowledge.history.filter((h) => h.lesson === l.id || (h.lessons || []).includes(l.id));
    b = kvs([["Status", pill(l.status)], ["Category", esc(S.knowledge.categories[l.category] || l.category)], ["Scope", esc(l.scope) + (l.project ? ` (${esc(l.project)})` : "")],
      ["Kind", esc(l.kind)], ["Confidence", esc(l.confidence)], ["Applies to", esc([...(l.applies_to.agents || []).map(agentName), ...(l.applies_to.stages || [])].join(", ") || "any agent")],
      ["Origin run", esc(l.origin_run)], ["Seen in runs", esc((l.runs || []).join(", "))], ["Created", esc(when(l.created_at))], ["Last validated", esc(when(l.last_validated_at))],
      ["Reused", `${l.reuse_count || 0} time(s)`], ["Outcomes", `helped ${(l.outcomes || {}).helped || 0} · no effect ${(l.outcomes || {}).no_effect || 0} · harmful ${(l.outcomes || {}).harmful || 0}`],
      ["Approved by", esc(l.approved_by || "—")]])
      + `<div class="panel"><h2>Lesson</h2><p style="margin:0">${esc(l.description)}</p>${(l.tags || []).length ? `<p class="small">${l.tags.map((x) => `<span class="tag">${esc(x)}</span>`).join(" ")}</p>` : ""}</div>`
      + `<div class="panel"><h2>Supporting evidence</h2><ul>${l.evidence.map((e) => `<li><code>${esc(e.run)}</code> · <code>${esc(e.artifact)}</code>${e.detail ? ` — ${esc(e.detail)}` : ""}</li>`).join("")}</ul></div>`
      + `<div class="panel"><h2>Actions</h2><div class="row">${act("approve", "Approve", "good", ["proposed", "deactivated"].includes(l.status))}${act("deactivate", "Deactivate", "warn", l.status === "approved")}${act("reactivate", "Reactivate", "", l.status === "deactivated")}${act("delete", "Delete", "danger", l.status !== "deleted")}</div><p class="small muted">Sent to the Orchestrator as a request; every change is versioned and kept in the audit history.</p></div>`
      + `<div class="panel"><h2>History</h2>${hist.length ? `<ul class="feed">${hist.slice().reverse().map((h) => `<li class="st-idle"><span class="ic">•</span><span>v${h.version} ${esc(h.action)} ${h.run ? esc(h.run) : ""} <span class="muted small">${esc(h.actor)}</span></span><time>${esc(ago(h.ts))}</time></li>`).join("")}</ul>` : '<div class="muted">—</div>'}</div>`;
  } else if (d.kind === "test") {
    const c = R.qa.test_cases.find((x) => x.id === d.id);
    if (!c) return closeDrawer();
    t = `${c.id} ${c.title || ""}`;
    b = kvs([["Status", pill(c.status)], ["Story", esc(c.story || "—")], ["Requirement", esc(c.requirement || "—")], ["Type", esc(c.type || "—")], ["Priority", esc(c.priority || "—")], ["Defect", esc(c.defect || "—")], ["Notes", esc(c.notes || "—")]])
      + `<div class="panel"><h2>Execution evidence</h2>${linkList(c.evidence)}</div>`;
  }
  $("#drawer-title").textContent = t;
  $("#drawer-body").innerHTML = b;
}

/* ---------------- actions ---------------- */
function scopePanel(a, can) {
  const stories = a.stories || [];
  if (!stories.length) return '<div class="panel"><h2>Stories</h2><div class="note warn">stories/stories.json lists no stories.</div></div>';
  const sel = S.scopeSel || new Set(a.selected && a.selected.length ? a.selected : stories.map((x) => x.id));
  const rows = stories.map((x) => `<tr><td><input type="checkbox" data-scope-story="${esc(x.id)}" ${sel.has(x.id) ? "checked" : ""} ${can ? "" : "disabled"} aria-label="Select ${esc(x.id)}"></td><td><strong>${esc(x.id)}</strong></td><td>${esc(x.title || "")}</td><td>${esc(x.priority || "")}</td><td>${esc(x.type || "")}</td><td class="small">${esc((x.depends_on || []).join(", "))}</td></tr>`).join("");
  return `<div class="panel"><h2>Select stories to build <span class="tag">${sel.size}/${stories.length}</span></h2>
    <div class="row" style="margin-bottom:8px"><button class="btn small" data-action="scope-all" ${can ? "" : "disabled"}>Select all</button><button class="btn small ghost" data-action="scope-none" ${can ? "" : "disabled"}>Clear</button></div>
    <div class="tbl-wrap"><table class="tbl"><thead><tr><th></th><th>Story</th><th>Title</th><th>Priority</th><th>Type</th><th>Depends on</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p class="small muted">Design, QA and development cover exactly the stories you select.</p></div>`;
}
function scopeSelection() { return [...document.querySelectorAll("[data-scope-story]:checked")].map((el) => el.dataset.scopeStory); }
async function decide(gate, decision) {
  const comment = (S.drafts[`appr-${gate}`] || "").trim();
  if (decision !== "approve" && !comment) return toast("Please add a comment explaining what should change.", true);
  const body = { type: "approval", run: S.runId, gate, decision, comment };
  if (gate === "human_scope" && decision === "approve") {
    const picked = scopeSelection();
    const total = document.querySelectorAll("[data-scope-story]").length;
    if (!picked.length) return toast("Select at least one story to build.", true);
    body.stories = picked.length === total ? "all" : picked;
  }
  const verb = { approve: "APPROVE", changes: "REQUEST CHANGES for", reject: "REJECT" }[decision];
  if (!confirm(`${verb} ${gateLabel(gate)}?`)) return;
  try {
    await post(body);
    S.scopeSel = null;
    toast("Decision sent to the Orchestrator.");
    refresh();
  } catch (e) { toast(e.message, true); }
}
async function kbRequest(action, lesson) {
  if (!confirm(`${action.toUpperCase()} lesson ${lesson}?`)) return;
  try { await post({ type: `kb_${action}`, lesson }); toast(`Request sent: ${action} ${lesson}. The Orchestrator applies it (factoryctl sync).`); S.knowledge = await api("/api/knowledge"); render(); }
  catch (e) { toast(e.message, true); }
}
async function kbClear() {
  const phrase = (S.knowledge && S.knowledge.confirm_phrase) || "CLEAR KNOWLEDGE BASE";
  const typed = prompt(`This removes every lesson from the knowledge base (the previous version is kept in versions/).\nType ${phrase} to confirm:`);
  if (typed === null) return;
  try { await post({ type: "kb_clear", confirm: typed }); toast("Clear request sent to the Orchestrator."); S.knowledge = await api("/api/knowledge"); render(); }
  catch (e) { toast(e.message, true); }
}
async function modelRequest(body, msg) {
  try { await post(body); toast(msg); S.models = await api("/api/models"); render(); } catch (e) { toast(e.message, true); }
}
function selected(key, fallback) { const el = document.querySelector(`[data-key="${CSS.escape(key)}"]`); return el ? el.value : fallback; }

document.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-action]");
  if (!el) return;
  const a = el.dataset.action;
  if (a === "stage") openDrawer("stage", el.dataset.id);
  else if (a === "agent") openDrawer("agent", el.dataset.id);
  else if (a === "approval") openDrawer("approval", el.dataset.gate);
  else if (a === "pr") openDrawer("pr", el.dataset.id);
  else if (a === "test") openDrawer("test", el.dataset.id);
  else if (a === "lesson") openDrawer("lesson", el.dataset.id);
  else if (a === "kb") kbRequest(el.dataset.kb, el.dataset.lesson);
  else if (a === "kb-clear") kbClear();
  else if (a === "scope-all" || a === "scope-none") {
    document.querySelectorAll("[data-scope-story]").forEach((x) => (x.checked = a === "scope-all"));
    S.scopeSel = new Set(scopeSelection());
    renderDrawer();
  }
  else if (a === "artifact") openArtifact(el.dataset.path);
  else if (a === "decide") decide(el.dataset.gate, el.dataset.decision);
  else if (a === "story-next") storyNext();
  else if (a === "toggle-table") { S.tableView[el.dataset.chart] = !S.tableView[el.dataset.chart]; render(); }
  else if (a === "select-run") { S.runId = el.dataset.run; store("fx-run", S.runId); S.artifact = null; S.artifacts = null; location.hash = "#/overview"; refresh(); }
  else if (a === "theme") toggleTheme();
  else if (a === "model-save") {
    const ag = el.dataset.agent;
    modelRequest({ type: "model_assign", agent: ag, provider: selected(`m-${ag}-p`), model: selected(`m-${ag}-m`) }, `Model change for ${ag} sent to the Orchestrator.`);
  } else if (a === "model-clear") modelRequest({ type: "model_clear", agent: el.dataset.agent }, "Request sent: use the global default.");
  else if (a === "model-default-save") modelRequest({ type: "model_default", provider: selected("gdef-p"), model: selected("gdef-m") }, "Global default change sent to the Orchestrator.");
  else if (a === "model-reset") { if (confirm("Reset every agent to the factory default model configuration?")) modelRequest({ type: "model_reset" }, "Reset request sent to the Orchestrator."); }
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") closeDrawer();
  if ((ev.key === "Enter" || ev.key === " ") && ev.target.matches('[role="button"][data-action]')) { ev.preventDefault(); ev.target.click(); }
});
document.addEventListener("input", (ev) => {
  const k = ev.target.dataset && ev.target.dataset.key;
  if (k) S.drafts[k] = ev.target.value;
  if (k === "kb-q") render();
});
document.addEventListener("change", (ev) => {
  if (ev.target.matches && ev.target.matches("[data-scope-story]")) { S.scopeSel = new Set(scopeSelection()); renderDrawer(); }
});
document.addEventListener("change", (ev) => {
  const k = ev.target.dataset && ev.target.dataset.key;
  if (!k) return;
  S.drafts[k] = ev.target.value;
  if (k === "qa-filter") { S.qaFilter = ev.target.value; render(); }
  if (k === "kb-cat" || k === "kb-status") render();
  if (k.endsWith("-p")) { delete S.drafts[k.slice(0, -2) + "-m"]; render(); }
});
$("#run-select").addEventListener("change", (ev) => { S.runId = ev.target.value; store("fx-run", S.runId); S.artifact = null; S.artifacts = null; closeDrawer(); refresh(); });
$("#approvals-btn").addEventListener("click", () => {
  const w = waitingApprovals();
  if (w.length) openDrawer("approval", w[0].gate); else toast("No approvals are waiting in this run.");
});
$("#drawer-close").addEventListener("click", closeDrawer);
$("#scrim").addEventListener("click", closeDrawer);

/* tooltips */
const tip = $("#tooltip");
document.addEventListener("mousemove", (ev) => {
  const el = ev.target.closest && ev.target.closest("[data-tip]");
  if (!el) { tip.hidden = true; return; }
  tip.textContent = el.dataset.tip;
  tip.hidden = false;
  const x = Math.min(ev.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
  const y = Math.min(ev.clientY + 14, window.innerHeight - tip.offsetHeight - 8);
  tip.style.left = x + "px";
  tip.style.top = y + "px";
});
document.addEventListener("focusin", (ev) => {
  const el = ev.target.closest && ev.target.closest("[data-tip]");
  if (!el) return;
  const r = el.getBoundingClientRect();
  tip.textContent = el.dataset.tip; tip.hidden = false;
  tip.style.left = Math.min(r.left, window.innerWidth - tip.offsetWidth - 8) + "px";
  tip.style.top = Math.min(r.bottom + 6, window.innerHeight - tip.offsetHeight - 8) + "px";
});
document.addEventListener("focusout", () => (tip.hidden = true));

/* theme */
function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  store("fx-theme", next);
  $("#theme-toggle").textContent = next === "dark" ? "Light theme" : "Dark theme";
  render();
}
$("#theme-toggle").addEventListener("click", toggleTheme);
$("#theme-toggle").textContent = document.documentElement.dataset.theme === "dark" ? "Light theme" : "Dark theme";

/* routing */
function route() {
  const v = (location.hash.match(/^#\/(\w+)/) || [])[1];
  S.view = VIEWS.some(([id]) => id === v) ? v : "overview";
  if (["models", "settings", "artifacts", "knowledge"].includes(S.view)) refresh(); else render();
  $("#view").focus({ preventScroll: true });
}
window.addEventListener("hashchange", route);

/* live updates: Server-Sent Events, with polling fallback */
let pollTimer = null;
function setLive(on) {
  const l = $("#live");
  l.className = "live " + (on ? "on" : "off");
  l.textContent = on ? "Live" : "Reconnecting…";
  clearInterval(pollTimer);
  if (!on) pollTimer = setInterval(refresh, 8000);
}
let debounce = null;
function connect() {
  if (!window.EventSource) { setLive(false); return; }
  const es = new EventSource("/api/stream");
  es.addEventListener("open", () => setLive(true));
  es.addEventListener("change", () => { clearTimeout(debounce); debounce = setTimeout(refresh, 250); });
  es.addEventListener("error", () => setLive(false));
}
S.view = ((location.hash.match(/^#\/(\w+)/) || [])[1]) || "overview";
refresh().then(connect);
