/* Quarry web UI. No framework, no build step, no external scripts. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const state = { meta: null, provider: "offline", result: null, shown: null, tab: "table", editing: false };
const SERIES = ["--series-1", "--series-2", "--series-3", "--series-4"];
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

/* ------------------------------------------------------------------ formatting */
const isNum = (v) => typeof v === "number" && isFinite(v);
function fmt(v, col = "") {
  if (v === null || v === undefined) return "—";
  if (!isNum(v)) return String(v);
  if (/rate|pct|percent/i.test(col)) return v.toLocaleString(undefined, { maximumFractionDigits: 1 }) + "%";
  if (/revenue|mrr|refund|amount|price|spend|sales|income|value/i.test(col))
    return "$" + v.toLocaleString(undefined, { maximumFractionDigits: Math.abs(v) >= 100 ? 0 : 2 });
  if (!Number.isInteger(v)) return v.toLocaleString(undefined, { maximumFractionDigits: 2 });
  return v.toLocaleString();
}
function short(v, col = "") {
  if (!isNum(v)) return String(v);
  const money = /revenue|mrr|refund|amount|price|spend|sales|income|value/i.test(col);
  const a = Math.abs(v);
  let s = a >= 1e6 ? (v / 1e6).toFixed(1).replace(/\.0$/, "") + "M" : a >= 1e4 ? (v / 1e3).toFixed(0) + "k"
    : a >= 1e3 ? (v / 1e3).toFixed(1).replace(/\.0$/, "") + "k" : Number.isInteger(v) ? String(v) : v.toFixed(1);
  if (/rate|pct|percent/i.test(col)) s += "%";
  return (money ? "$" : "") + s;
}
const label = (c) => String(c).replace(/_/g, " ");

/* ------------------------------------------------------------------ theme */
function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem("quarry-theme"); } catch (e) { /* storage unavailable */ }
  if (saved) document.documentElement.dataset.theme = saved;
  $("#themeBtn").onclick = () => {
    const dark = document.documentElement.dataset.theme
      ? document.documentElement.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("quarry-theme", next); } catch (e) { /* ignore */ }
    if (state.shown) renderChart();
  };
}

/* ------------------------------------------------------------------ boot */
async function boot() {
  initTheme();
  const meta = await (await fetch("/api/meta")).json();
  state.meta = meta;
  const s = meta.semantic;
  $("#dataset").innerHTML = `Dataset: <b>${esc(s.name)}</b> · ${s.tables.length} tables · ` +
    `${s.metrics.length} governed metrics · data as of <b>${esc(s.anchor_date)}</b>`;
  renderProviders();
  renderExamples();
  renderDrawer();
  $("#askBtn").onclick = () => ask();
  $("#q").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) ask(); });
  $("#modelBtn").onclick = () => $("#drawer").classList.remove("hidden");
  $("#drawerClose").onclick = () => $("#drawer").classList.add("hidden");
  $("#drawer").onclick = (e) => { if (e.target.id === "drawer") $("#drawer").classList.add("hidden"); };
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#drawer").classList.add("hidden"); });
  window.addEventListener("resize", () => { if (state.shown) renderChart(); });
  loadHistory();
}

function renderProviders() {
  const box = $("#providers");
  box.innerHTML = "";
  for (const p of state.meta.providers) {
    const b = document.createElement("button");
    b.setAttribute("role", "radio");
    b.setAttribute("aria-checked", p.key === state.provider);
    b.className = p.available ? "" : "off";
    b.title = p.detail;
    b.innerHTML = `<span class="dot"></span><span>${esc(p.label)}<span class="sub">${esc(p.available ? shortDetail(p) : p.detail)}</span></span>`;
    b.onclick = () => {
      if (!p.available) { $("#providerHint").textContent = p.detail; return; }
      state.provider = p.key;
      renderProviders();
    };
    box.appendChild(b);
  }
  $("#kRow").classList.toggle("hidden", state.provider === "offline");
  const cur = state.meta.providers.find((p) => p.key === state.provider);
  $("#providerHint").textContent = state.provider === "offline"
    ? "Instant. Answers what the metrics contract covers and abstains on the rest."
    : `${$("#k").value} LLM drafts, plus the compiler as an extra voter when it can answer.`;
  $("#k").onchange = () => renderProviders();
  void cur;
}
const shortDetail = (p) => p.key === "offline" ? "no LLM · instant" : p.key === "ollama" ? "runs on this computer" : "Anthropic API";

function renderExamples() {
  const box = $("#examples");
  box.innerHTML = "";
  state.meta.examples.forEach((g, i) => {
    const d = document.createElement("details");
    d.className = "ex-group";
    if (i < 2) d.open = true;
    d.innerHTML = `<summary>${esc(g.group)}</summary><div class="ex-list"></div>`;
    for (const q of g.questions) {
      const b = document.createElement("button");
      b.textContent = q;
      b.onclick = () => { $("#q").value = q; ask(); };
      $(".ex-list", d).appendChild(b);
    }
    box.appendChild(d);
  });
}

async function loadHistory() {
  const h = await (await fetch("/api/history")).json();
  const ul = $("#history");
  if (!h.length) { ul.innerHTML = `<li class="muted">Nothing yet.</li>`; return; }
  ul.innerHTML = "";
  for (const item of h.slice(0, 12)) {
    const li = document.createElement("li");
    li.innerHTML = `<button><span class="t">${esc(item.at)}</span><span>${esc(item.question)}</span></button>`;
    li.firstChild.onclick = () => { $("#q").value = item.question; ask(); };
    ul.appendChild(li);
  }
}

/* ------------------------------------------------------------------ ask */
let stepTimer = null;
async function ask() {
  const q = $("#q").value.trim();
  if (q.length < 2) { $("#q").focus(); return; }
  const btn = $("#askBtn");
  btn.disabled = true;
  showLoading(q);
  try {
    const r = await fetch("/api/ask", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: q, provider: state.provider, k: +$("#k").value }),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail ? JSON.stringify(data.detail) : r.statusText);
    state.result = data;
    state.tab = "table";
    state.editing = false;
    if (data.ok) {
      const win = data.candidates.find((c) => c.id === data.answer.winner);
      state.shown = { ...data.answer, candidateId: win ? win.id : null };
    } else state.shown = null;
    render();
  } catch (e) {
    state.result = { ok: false, question: q, message: "Request failed: " + e.message, candidates: [], stages: [] };
    state.shown = null;
    render();
  } finally {
    clearInterval(stepTimer);
    btn.disabled = false;
    loadHistory();
  }
}

function showLoading(q) {
  $("#welcome").classList.add("hidden");
  $("#result").classList.add("hidden");
  $("#loading").classList.remove("hidden");
  $("#loadingQ").textContent = q;
  if (innerWidth <= 960) $("#loading").scrollIntoView({ behavior: "smooth", block: "start" });
  const llm = state.provider !== "offline";
  const steps = ["Reading the question against the semantic layer", "Compiling SQL from the metrics contract"];
  if (llm) steps.push(`Drafting ${$("#k").value} candidates with the LLM (different strategies)`, "Guardrails + repair loop on each candidate");
  steps.push("Executing every candidate in the read-only sandbox", "Voting on results and explaining the winner");
  $("#steps").innerHTML = steps.map((s) => `<li><span class="s"></span>${esc(s)}</li>`).join("");
  const lis = [...document.querySelectorAll("#steps li")];
  let i = 0;
  const tick = () => {
    lis.forEach((li, j) => { li.className = j < i ? "done" : j === i ? "active" : ""; });
    if (i < lis.length - 1) i++;
  };
  tick();
  clearInterval(stepTimer);
  stepTimer = setInterval(tick, llm ? 2600 : 250);
}

/* ------------------------------------------------------------------ render */
function render() {
  $("#loading").classList.add("hidden");
  const box = $("#result");
  box.classList.remove("hidden");
  const r = state.result;
  if (!r.ok) { box.innerHTML = failCard(r); wireFail(); return; }
  box.innerHTML = `
    <div class="stack">
      <section class="card answer-head" id="answerHead"></section>
      <section class="card chart-card" id="chartCard"></section>
      <section class="card panel-card">
        <nav class="tabs" role="tablist" id="tabs"></nav>
        <div class="tab-body" id="tabBody"></div>
      </section>
    </div>`;
  renderHead();
  renderChart();
  renderTabs();
  if (innerWidth <= 960) box.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderHead() {
  const r = state.result, a = state.shown;
  const conf = r.confidence;
  const isWinner = a.candidateId === r.answer.winner;
  const cand = r.candidates.find((c) => c.id === a.candidateId);
  const pct = Math.round(conf.score * 100);
  const confLabel = conf.label === "single reading" ? "single" : conf.label;
  const notes = (a.notes || []).map((n) => `<li>${esc(n)}</li>`);
  const warns = (a.checks || []).filter((c) => c.status === "warn").map((c) => `<li class="warn">⚠ ${esc(c.detail)}</li>`);
  $("#answerHead").innerHTML = `
    <div class="q-title">${esc(r.question)}</div>
    <p class="headline">${esc(a.headline)}</p>
    <div class="meta">
      ${a.candidateId === "user" ? `<span class="pill">Your edited SQL</span>` : `
      ${confLabel === "single" ? `<span class="pill conf single" title="${esc(conf.reason)}">Single reading · no vote</span>` : `
      <span class="pill conf ${confLabel}" title="${esc(conf.reason)}">
        Confidence: ${esc(conf.label)} <span class="bar"><i style="width:${pct}%"></i></span> ${pct}%</span>`}
      <span class="pill">${isWinner ? "Winner" : "Showing"}: ${esc(cand ? cand.label : a.winner_label)}</span>`}
      <span class="pill">${a.row_count.toLocaleString()} row${a.row_count === 1 ? "" : "s"}</span>
      ${r.total_ms != null ? `<span class="pill">${(r.total_ms / 1000).toFixed(r.total_ms < 1000 ? 2 : 1)} s</span>` : ""}
      ${r.model ? `<span class="pill">${esc(r.model)}</span>` : `<span class="pill">offline</span>`}
      ${!isWinner && a.candidateId !== "user" ? `<button class="link" id="backToWinner">Back to the winning reading</button>` : ""}
    </div>
    <div class="small muted" style="margin-top:8px">${esc(a.candidateId === "user" ? "Ran through the same guardrails as generated SQL." : conf.reason)}</div>
    ${notes.length || warns.length ? `<ul class="notes">${warns.join("")}${notes.join("")}</ul>` : ""}`;
  const back = $("#backToWinner");
  if (back) back.onclick = () => showCandidate(r.answer.winner);
}

function renderTabs() {
  const r = state.result, a = state.shown;
  const nCand = r.candidates.length;
  const warn = (a.checks || []).filter((c) => c.status === "warn" || c.status === "fail").length;
  const tabs = [
    ["table", "Result"],
    ["sql", "SQL"],
    ["explain", "How it was computed"],
    ["consensus", `Consensus<span class="count">${nCand}</span>`],
    ["checks", `Checks${warn ? `<span class="count">${warn}⚠</span>` : ""}`],
    ["timing", "Pipeline"],
  ];
  $("#tabs").innerHTML = tabs.map(([k, t]) =>
    `<button role="tab" data-tab="${k}" aria-selected="${state.tab === k}">${t}</button>`).join("");
  document.querySelectorAll("#tabs button").forEach((b) => b.onclick = () => { state.tab = b.dataset.tab; state.editing = false; renderTabs(); });
  const body = $("#tabBody");
  if (state.tab === "table") body.innerHTML = tableHtml(a.columns, a.rows) +
    (a.masked && a.masked.length ? `<p class="small muted">Masked for privacy: ${esc(a.masked.join(", "))}</p>` : "");
  if (state.tab === "sql") renderSqlTab(body);
  if (state.tab === "explain") body.innerHTML = `<ol class="explain">${(a.explanation || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
      <p class="explain-note">This explanation is generated from the SQL's syntax tree, not by an LLM, so it describes exactly what ran.</p>
      ${r.compiler && r.compiler.ok ? compilerPlan(r.compiler.plan) : ""}`;
  if (state.tab === "consensus") renderConsensus(body);
  if (state.tab === "checks") body.innerHTML = checksHtml(a.checks);
  if (state.tab === "timing") renderTiming(body);
}

function compilerPlan(p) {
  const rows = [["Metric", p.metric + (p.extra_metrics.length ? " + " + p.extra_metrics.join(", ") : "")],
    ["Grouped by", [p.time_grain, ...p.group_by].filter(Boolean).join(", ") || "—"],
    ["Filters", Object.entries(p.filters).map(([k, v]) => `${k} = ${v.join(" or ")}`).join("; ") || "—"],
    ["Time range", p.time_range || "all time"],
    ["Order / limit", p.order ? `${p.order}${p.limit ? `, top ${p.limit}` : ""}` : "—"]];
  return `<h4 style="margin:18px 0 8px;font-size:13px">How the semantic compiler read the question</h4>
    <table class="data">${rows.map(([k, v]) => `<tr><td style="width:140px;color:var(--text-muted)">${k}</td><td>${esc(v)}</td></tr>`).join("")}</table>`;
}

function renderSqlTab(body) {
  const a = state.shown;
  if (state.editing) {
    body.innerHTML = `<textarea class="sql-edit" id="sqlEdit" spellcheck="false">${esc(a.sql)}</textarea>
      <div class="sql-actions"><button class="primary" style="width:auto" id="runSql">Run through guardrails</button>
      <button class="ghost" id="cancelEdit">Cancel</button><span class="small muted" id="sqlMsg"></span></div>`;
    $("#cancelEdit").onclick = () => { state.editing = false; renderTabs(); };
    $("#runSql").onclick = runEdited;
    return;
  }
  body.innerHTML = `<pre class="sql">${highlight(a.sql)}</pre>
    <div class="sql-actions"><button class="ghost" id="copySql">Copy</button><button class="ghost" id="editSql">Edit and run</button>
    <span class="small muted">Executed read-only, with a ${5}s time limit and a 1,000-row cap.</span></div>`;
  $("#copySql").onclick = async (e) => {
    try { await navigator.clipboard.writeText(a.sql); e.target.textContent = "Copied"; } catch (err) { e.target.textContent = "Copy failed"; }
  };
  $("#editSql").onclick = () => { state.editing = true; renderTabs(); };
}

async function runEdited() {
  const sql = $("#sqlEdit").value;
  $("#sqlMsg").textContent = "Running…";
  const r = await (await fetch("/api/sql", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sql, question: state.result.question }),
  })).json();
  if (!r.ok) {
    $("#sqlMsg").innerHTML = `<span style="color:var(--critical)">Blocked: ${esc(r.error)}</span>`;
    return;
  }
  state.shown = { ...r.answer, candidateId: "user" };
  state.editing = false;
  state.tab = "table";
  renderHead(); renderChart(); renderTabs();
}

function highlight(sql) {
  const kw = /\b(SELECT|FROM|WHERE|AND|OR|NOT|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|LIMIT|AS|WITH|CASE|WHEN|THEN|ELSE|END|IN|IS|NULL|DISTINCT|HAVING|UNION|ALL|ASC|DESC|CAST|INTEGER|REAL|TEXT|COUNT|SUM|AVG|MIN|MAX|ROUND|COALESCE|STRFTIME|SUBSTR|OVER|PARTITION|EXISTS|BETWEEN|LIKE)\b/gi;
  return sql.split("\n").map((line) => {
    const ci = line.indexOf("--");
    const code = ci >= 0 ? line.slice(0, ci) : line;
    const cm = ci >= 0 ? line.slice(ci) : "";
    let out = "";
    const parts = code.split(/('(?:[^']|'')*')/g);
    parts.forEach((p, i) => {
      if (i % 2) out += `<span class="str">${esc(p)}</span>`;
      else out += esc(p).replace(kw, (m) => `<span class="kw">${m}</span>`).replace(/\b(\d+(?:\.\d+)?)\b/g, `<span class="num">$1</span>`);
    });
    return out + (cm ? `<span class="cm">${esc(cm)}</span>` : "");
  }).join("\n");
}

function checksHtml(checks) {
  const icon = { pass: "✓", info: "i", warn: "!", fail: "✕" };
  return `<ul class="checks">${(checks || []).map((c) => `<li class="${c.status}"><span class="ic">${icon[c.status] || "·"}</span>
    <span class="nm">${esc(c.name)}</span><span class="dt">${esc(c.detail)}</span></li>`).join("")}</ul>`;
}

function renderConsensus(body) {
  const r = state.result;
  const byId = Object.fromEntries(r.candidates.map((c) => [c.id, c]));
  const letters = "ABCDEFGH";
  let html = `<p class="small muted" style="margin-top:0">${esc(r.confidence.reason)} Results are compared on their values (column names and order are ignored), so different SQL that computes the same answer counts as agreement.</p><div class="clusters">`;
  r.clusters.forEach((ids, i) => {
    const win = i === 0;
    const first = byId[ids[0]];
    html += `<div class="cluster ${win ? "win" : ""}"><div class="cluster-head">
      <span><b>Reading ${letters[i]}</b> ${win ? "· winner" : ""} — ${ids.length} candidate${ids.length > 1 ? "s" : ""} agree</span>
      <button class="ghost" data-show="${ids[0]}">${state.shown.candidateId && ids.includes(state.shown.candidateId) ? "Showing" : "Show this reading"}</button></div>
      ${ids.map((id) => candHtml(byId[id])).join("")}</div>`;
    void first;
  });
  const failed = r.candidates.filter((c) => !c.ok);
  if (failed.length) html += `<div class="cluster"><div class="cluster-head"><span><b>Failed</b> — ${failed.length} candidate${failed.length > 1 ? "s" : ""}</span></div>${failed.map(candHtml).join("")}</div>`;
  if (r.compiler && !r.compiler.ok) html += `<div class="callout info"><b>Semantic compiler abstained.</b> ${esc(r.compiler.reason)}</div>`;
  html += "</div>";
  body.innerHTML = html;
  body.querySelectorAll("[data-show]").forEach((b) => b.onclick = () => showCandidate(b.dataset.show));
}

function candHtml(c) {
  const tags = [];
  if (c.ok) tags.push(`<span class="tag good">ran · ${c.row_count} rows</span>`);
  else tags.push(`<span class="tag bad">failed</span>`);
  if (c.attempts.length > 1) tags.push(`<span class="tag">${c.attempts.length - 1} repair${c.attempts.length > 2 ? "s" : ""}</span>`);
  if (c.warnings) tags.push(`<span class="tag warn">${c.warnings} warning${c.warnings > 1 ? "s" : ""}</span>`);
  if (c.contract_violations) tags.push(`<span class="tag bad">breaks metric contract</span>`);
  const preview = c.ok && c.rows.length ? c.rows.slice(0, 3).map((r) => r.map((v) => isNum(v) ? short(v) : v).join(" | ")).join("   ·   ") : "";
  const attempts = c.attempts.filter((a) => a.error).map((a) =>
    `<div class="attempt">Attempt ${a.attempt}: <span class="err">${esc(a.error)}</span></div>`).join("");
  return `<div class="cand"><div class="cand-top"><span class="name">${esc(c.label)}</span><span class="tags">${tags.join("")}</span></div>
    ${preview ? `<div class="preview">${esc(preview)}</div>` : ""}
    ${!c.ok && c.error ? `<div class="attempt"><span class="err">${esc(c.error)}</span></div>` : ""}
    ${c.sql ? `<details><summary>SQL and attempts</summary>${attempts}<pre class="sql">${highlight(c.sql)}</pre></details>` : ""}</div>`;
}

function showCandidate(id) {
  const r = state.result;
  const c = r.candidates.find((x) => x.id === id);
  if (!c || !c.ok) return;
  const winnerAnswer = r.answer;
  state.shown = id === winnerAnswer.winner ? { ...winnerAnswer, candidateId: id } : {
    headline: `Alternative reading from ${c.label}.`, columns: c.columns, rows: c.rows, row_count: c.row_count,
    chart: guessChart(c.columns, c.rows), sql: c.sql, explanation: c.explanation, checks: c.checks, masked: c.masked,
    winner: winnerAnswer.winner, winner_label: c.label, notes: [], candidateId: id,
  };
  renderHead(); renderChart(); renderTabs();
}

function renderTiming(body) {
  const r = state.result;
  const max = Math.max(1, ...r.stages.map((s) => s.ms));
  body.innerHTML = `<div class="timeline">${r.stages.map((s) => `<div class="row"><span>${esc(s.stage)}</span>
    <span class="track"><i style="width:${Math.max(2, (s.ms / max) * 100)}%"></i></span><span class="ms">${s.ms.toLocaleString()} ms</span>
    <span class="detail">${esc(s.detail || "")}</span></div>`).join("")}</div>`;
}

function tableHtml(cols, rows) {
  if (!cols || !cols.length) return `<p class="muted">No columns.</p>`;
  const numeric = cols.map((_, i) => rows.length && rows.every((r) => r[i] === null || isNum(r[i])));
  return `<div class="table-wrap"><table class="data"><thead><tr>${cols.map((c, i) => `<th class="${numeric[i] ? "num" : ""}">${esc(label(c))}</th>`).join("")}</tr></thead>
    <tbody>${rows.slice(0, 500).map((r) => `<tr>${r.map((v, i) => `<td class="${numeric[i] ? "num" : ""}">${esc(numeric[i] ? fmt(v, cols[i]) : v ?? "—")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
    ${rows.length > 500 ? `<p class="small muted">Showing 500 of ${rows.length} rows.</p>` : ""}`;
}

function failCard(r) {
  const llmReady = state.meta.providers.some((p) => p.key !== "offline" && p.available);
  const cands = (r.candidates || []).filter((c) => c.error);
  return `<section class="card fail-card">
    <div class="q-title" style="font-size:15px;color:var(--text-secondary);font-weight:500">${esc(r.question)}</div>
    <h2>No answer I can stand behind</h2>
    <p>${esc(r.message)}</p>
    ${r.compiler && !r.compiler.ok && r.compiler.reason && r.compiler.reason !== r.message ? `<div class="callout">Semantic compiler: ${esc(r.compiler.reason)}</div>` : ""}
    ${cands.map((c) => `<div class="callout">${esc(c.label)}: ${esc(c.error)}</div>`).join("")}
    ${r.provider === "offline" && llmReady ? `<div class="callout info">The offline compiler only answers what the metrics contract covers. <button class="link" id="retryLlm">Ask again with the local LLM</button></div>` : ""}
  </section>`;
}
function wireFail() {
  const b = $("#retryLlm");
  if (b) b.onclick = () => {
    const p = state.meta.providers.find((x) => x.key !== "offline" && x.available);
    state.provider = p.key; renderProviders(); ask();
  };
}

/* ------------------------------------------------------------------ charts (inline SVG) */
function guessChart(cols, rows) {
  if (!rows.length) return { type: "empty" };
  const num = cols.map((_, i) => rows.every((r) => r[i] === null || isNum(r[i])) && rows.some((r) => isNum(r[i])));
  const txt = cols.map((_, i) => !num[i]);
  if (rows.length === 1 && num.every(Boolean)) return { type: "kpi", values: cols.map((_, i) => i) };
  const x = txt.indexOf(true) >= 0 ? txt.indexOf(true) : 0;
  const ys = num.map((n, i) => (n && i !== x ? i : -1)).filter((i) => i >= 0);
  if (!ys.length) return { type: "table" };
  const timeLike = rows.every((r) => /^\d{4}(-\d{2})?(-Q\d|-W\d{2})?$/.test(String(r[x])));
  return timeLike ? { type: "line", x, y: ys.slice(0, 3), series: null } : rows.length <= 30 ? { type: "bar", x, y: ys.slice(0, 1), series: null } : { type: "table" };
}

function renderChart() {
  const a = state.shown, card = $("#chartCard");
  if (!card) return;
  const ch = a.chart || { type: "table" };
  if (ch.type === "table" || ch.type === "empty" || !a.rows.length) { card.classList.add("hidden"); return; }
  card.classList.remove("hidden");
  if (ch.type === "kpi") {
    card.innerHTML = `<div class="kpis">${ch.values.map((i) => `<div class="kpi"><div class="v">${esc(fmt(a.rows[0][i], a.columns[i]))}</div><div class="l">${esc(label(a.columns[i]))}</div></div>`).join("")}</div>`;
    return;
  }
  const ycol = a.columns[ch.y[0]];
  const title = ch.series != null ? `${label(ycol)} by ${label(a.columns[ch.x])} and ${label(a.columns[ch.series])}`
    : `${ch.y.map((i) => label(a.columns[i])).join(", ")} by ${label(a.columns[ch.x])}`;
  card.innerHTML = `<div class="chart-title"><span>${esc(title)}</span><span class="muted">${a.rows.length} ${a.rows.length === 1 ? "point" : "points"}</span></div><div class="legend" id="legend"></div><div class="chart" id="chart"></div>`;
  if (ch.type === "line") lineChart($("#chart"), a, ch); else barChart($("#chart"), a, ch);
}

function seriesFrom(a, ch) {
  // returns {xs:[], series:[{name, values: Map(x -> v), col}]}
  const xs = [...new Set(a.rows.map((r) => String(r[ch.x])))];
  if (ch.series != null) {
    const names = [...new Set(a.rows.map((r) => String(r[ch.series])))];
    const totals = names.map((n) => [n, a.rows.filter((r) => String(r[ch.series]) === n).reduce((s, r) => s + (r[ch.y[0]] || 0), 0)]);
    totals.sort((p, q) => q[1] - p[1]);
    let keep = totals.map((t) => t[0]);
    const other = keep.length > 4 ? keep.slice(3) : [];
    if (other.length) keep = keep.slice(0, 3);
    const series = keep.map((n) => ({ name: n, col: a.columns[ch.y[0]], values: new Map() }));
    if (other.length) series.push({ name: "Other", col: a.columns[ch.y[0]], values: new Map() });
    for (const r of a.rows) {
      const n = String(r[ch.series]);
      const s = series.find((x) => x.name === n) || (other.includes(n) ? series[series.length - 1] : null);
      if (s) s.values.set(String(r[ch.x]), (s.values.get(String(r[ch.x])) || 0) + (r[ch.y[0]] || 0));
    }
    return { xs, series };
  }
  return { xs, series: ch.y.map((i) => ({ name: label(a.columns[i]), col: a.columns[i], values: new Map(a.rows.map((r) => [String(r[ch.x]), r[i]])) })) };
}

function legend(series) {
  const el = $("#legend");
  if (series.length < 2) { el.innerHTML = ""; return; }
  el.innerHTML = series.map((s, i) => `<span><i style="background:var(${SERIES[i]})"></i>${esc(s.name)}</span>`).join("");
}

function niceTicks(min, max, n = 5) {
  if (min === max) { max = min + 1; }
  const span = max - min, step0 = span / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= n) || 10 * mag;
  const lo = Math.floor(min / step) * step, hi = Math.ceil(max / step) * step;
  const out = [];
  for (let v = lo; v <= hi + step / 2; v += step) out.push(+v.toFixed(10));
  return out;
}

function tooltip(html, ev) {
  const t = $("#tooltip");
  if (!html) { t.classList.add("hidden"); return; }
  t.innerHTML = html;
  t.classList.remove("hidden");
  const w = t.offsetWidth, h = t.offsetHeight;
  let x = ev.clientX + 14, y = ev.clientY + 14;
  if (x + w > innerWidth - 8) x = ev.clientX - w - 14;
  if (y + h > innerHeight - 8) y = ev.clientY - h - 14;
  t.style.left = x + "px"; t.style.top = y + "px";
}

function lineChart(el, a, ch) {
  const { xs, series } = seriesFrom(a, ch);
  legend(series);
  const W = el.clientWidth || 700, H = 300;
  const direct = series.length >= 2 && series.length <= 4;
  const m = { l: 56, r: direct ? 90 : 18, t: 12, b: 34 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const all = series.flatMap((s) => [...s.values.values()].filter(isNum));
  const lo = Math.min(0, ...all), hi = Math.max(...all);
  const ticks = niceTicks(lo, hi);
  const y0 = ticks[0], y1 = ticks[ticks.length - 1];
  const X = (i) => m.l + (xs.length === 1 ? iw / 2 : (i / (xs.length - 1)) * iw);
  const Y = (v) => m.t + ih - ((v - y0) / (y1 - y0)) * ih;
  const col = series[0].col;
  const xLabel = (v) => a.columns[ch.x] === "hour" ? `${v}:00` : v;
  let svg = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Line chart">`;
  for (const t of ticks) svg += `<line class="grid" x1="${m.l}" x2="${W - m.r}" y1="${Y(t)}" y2="${Y(t)}"/><text class="axis-label" x="${m.l - 8}" y="${Y(t) + 4}" text-anchor="end">${esc(short(t, col))}</text>`;
  svg += `<line class="baseline" x1="${m.l}" x2="${W - m.r}" y1="${Y(Math.max(y0, 0))}" y2="${Y(Math.max(y0, 0))}"/>`;
  const every = Math.max(1, Math.ceil(xs.length / Math.max(2, Math.floor(iw / 70))));
  xs.forEach((x, i) => { if (i % every === 0 || i === xs.length - 1) svg += `<text class="axis-label" x="${X(i)}" y="${H - 10}" text-anchor="middle">${esc(xLabel(x))}</text>`; });
  series.forEach((s, si) => {
    const pts = xs.map((x, i) => [X(i), s.values.get(x)]).filter((p) => isNum(p[1]));
    const d = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    svg += `<path d="${d}" fill="none" stroke="var(${SERIES[si]})" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    if (xs.length <= 24) pts.forEach((p) => { svg += `<circle cx="${p[0]}" cy="${Y(p[1])}" r="3" fill="var(${SERIES[si]})" stroke="var(--surface-1)" stroke-width="2"/>`; });
    if (direct && pts.length) { const p = pts[pts.length - 1]; svg += `<text x="${p[0] + 8}" y="${Y(p[1]) + 4}" class="value-label">${esc(s.name.length > 12 ? s.name.slice(0, 11) + "…" : s.name)}</text>`; }
  });
  svg += `<line id="xh" class="baseline" y1="${m.t}" y2="${m.t + ih}" x1="0" x2="0" visibility="hidden" style="stroke:var(--text-muted);stroke-dasharray:3 3"/>`;
  svg += `<rect x="${m.l}" y="${m.t}" width="${iw}" height="${ih}" fill="transparent" id="hit"/></svg>`;
  el.innerHTML = svg;
  const hit = $("#hit", el), xh = $("#xh", el);
  hit.addEventListener("mousemove", (ev) => {
    const box = el.querySelector("svg").getBoundingClientRect();
    const px = (ev.clientX - box.left) * (W / box.width);
    const i = Math.max(0, Math.min(xs.length - 1, Math.round(((px - m.l) / iw) * (xs.length - 1))));
    xh.setAttribute("x1", X(i)); xh.setAttribute("x2", X(i)); xh.setAttribute("visibility", "visible");
    tooltip(`<div class="tt-title">${esc(xLabel(xs[i]))}</div>` + series.map((s, si) =>
      `<div class="tt-row"><span><i style="background:var(${SERIES[si]})"></i>${esc(s.name)}</span><b>${esc(fmt(s.values.get(xs[i]), s.col))}</b></div>`).join(""), ev);
  });
  hit.addEventListener("mouseleave", () => { tooltip(null); xh.setAttribute("visibility", "hidden"); });
}

function barChart(el, a, ch) {
  const { xs, series } = seriesFrom(a, ch);
  legend(series);
  const stacked = series.length > 1;
  const W = el.clientWidth || 700;
  const rowH = 30, gap = 8;
  const labelW = Math.min(200, Math.max(60, Math.max(...xs.map((x) => x.length)) * 7.2 + 10));
  const m = { l: labelW, r: 78, t: 4, b: 22 };
  const iw = W - m.l - m.r;
  const totals = xs.map((x) => series.reduce((s, se) => s + (isNum(se.values.get(x)) ? se.values.get(x) : 0), 0));
  const hi = Math.max(...totals, 0), lo = Math.min(0, ...totals);
  const ticks = niceTicks(lo, hi, 4);
  const v0 = ticks[0], v1 = ticks[ticks.length - 1];
  const Xs = (v) => m.l + ((v - v0) / (v1 - v0)) * iw;
  const H = m.t + xs.length * (rowH + gap) + m.b;
  const col = series[0].col;
  let svg = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Bar chart">`;
  for (const t of ticks) svg += `<line class="grid" x1="${Xs(t)}" x2="${Xs(t)}" y1="${m.t}" y2="${H - m.b}"/><text class="axis-label" x="${Xs(t)}" y="${H - 6}" text-anchor="middle">${esc(short(t, col))}</text>`;
  xs.forEach((x, i) => {
    const y = m.t + i * (rowH + gap);
    const name = x.length > 28 ? x.slice(0, 27) + "…" : x;
    svg += `<text x="${m.l - 10}" y="${y + rowH / 2 + 4}" text-anchor="end">${esc(name)}</text>`;
    let acc = 0;
    series.forEach((s, si) => {
      const v = s.values.get(x);
      if (!isNum(v)) return;
      const xa = Xs(acc), xb = Xs(acc + v);
      const w = Math.max(1, xb - xa - (stacked && si < series.length - 1 ? 2 : 0));
      const last = si === series.length - 1 || !stacked;
      const r = last ? Math.min(4, w / 2) : 0;
      svg += `<path class="bar" data-i="${i}" d="M${xa},${y} h${w - r} q${r},0 ${r},${r} v${rowH - 2 * r} q0,${r} -${r},${r} h-${w - r} z" fill="var(${SERIES[stacked ? si : 0]})"/>`;
      acc += v;
    });
    svg += `<text class="value-label" x="${Xs(acc) + 8}" y="${y + rowH / 2 + 4}">${esc(fmt(totals[i], col))}</text>`;
    svg += `<rect class="hitrow" data-i="${i}" x="0" y="${y - gap / 2}" width="${W}" height="${rowH + gap}" fill="transparent"/>`;
  });
  svg += `<line class="baseline" x1="${Xs(Math.max(0, v0))}" x2="${Xs(Math.max(0, v0))}" y1="${m.t}" y2="${H - m.b}"/></svg>`;
  el.innerHTML = svg;
  el.querySelectorAll(".hitrow").forEach((r) => {
    const i = +r.dataset.i;
    r.addEventListener("mousemove", (ev) => {
      el.querySelectorAll(".bar").forEach((b) => b.style.opacity = +b.dataset.i === i ? 1 : 0.45);
      tooltip(`<div class="tt-title">${esc(xs[i])}</div>` + series.map((s, si) =>
        `<div class="tt-row"><span><i style="background:var(${SERIES[stacked ? si : 0]})"></i>${esc(s.name)}</span><b>${esc(fmt(s.values.get(xs[i]), s.col))}</b></div>`).join(""), ev);
    });
    r.addEventListener("mouseleave", () => { el.querySelectorAll(".bar").forEach((b) => b.style.opacity = 1); tooltip(null); });
  });
}

/* ------------------------------------------------------------------ data model drawer */
function renderDrawer() {
  const s = state.meta.semantic;
  $("#drawerBody").innerHTML = `
    <p class="muted" style="margin-top:0">${esc(s.description)} All relative dates ("last quarter") are relative to <b>${esc(s.anchor_date)}</b>.</p>
    <h3>Tables</h3>
    <div class="tables">${s.tables.map((t) => `<div class="tbl"><div class="tn"><span>${esc(t.name)}</span><span class="kind ${t.kind}">${t.kind}</span></div>
      <div class="muted small">${t.rows.toLocaleString()} rows</div>
      <ul>${t.columns.map((c) => `<li>${esc(c.name)}${c.pii ? '<span class="pii">PII</span>' : ""}</li>`).join("")}</ul></div>`).join("")}</div>
    <h3>Joins (many-to-one)</h3>
    <ul class="small" style="font-family:var(--mono);color:var(--text-secondary)">${s.relationships.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
    <h3>Governed metrics (the metrics contract)</h3>
    <div class="metric-list">${s.metrics.map((m) => `<div class="metric"><div class="mh"><b>${esc(m.label)}</b>
      ${m.has_contract ? '<span class="tag warn">enforced on every query</span>' : ""}</div>
      <div class="muted small">${esc(m.description)} Also called: ${esc(m.synonyms.join(", "))}</div>
      <code>${esc(m.sql)} FROM ${esc(m.base)}${m.filters.length ? " WHERE " + esc(m.filters.join(" AND ")) : ""}</code></div>`).join("")}</div>`;
}

boot();
