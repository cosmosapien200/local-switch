import { TimeChart, StackedBars } from "./chart.js";

// ------------------------------------------------------------------ helpers
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (n, d = 0) => (n == null || isNaN(n) ? "—" : Number(n).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d }));
const bytes = (b) => {
  if (b == null) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = b;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
};
const dur = (s) => {
  if (s == null || isNaN(s)) return "—";
  s = Math.max(0, s);
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
  return `${Math.floor(s / 86400)} d ${Math.round((s % 86400) / 3600)} h`;
};
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "—");
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString();
const STATE_TEXT = { ready: "ready", loading: "loading", draining: "finishing requests", stopping: "stopping", crashed: "crashed", idle: "idle" };

async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) { opts.headers["content-type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(`/ui/api${path}`, opts);
  let data = null;
  try { data = await r.json(); } catch { data = {}; }
  if (!r.ok) { const e = new Error(data?.error || `HTTP ${r.status}`); e.data = data; e.status = r.status; throw e; }
  return data;
}

let toastTimer;
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 3500);
}

// ------------------------------------------------------------------ global state
let status = null;   // /status
let profiles = [];   // [{id,name,provider}]

// Refreshes can overlap and finish out of order: only apply a response newer than the last applied one.
let statusSeq = 0, statusApplied = 0;
async function refreshStatus() {
  const seq = ++statusSeq;
  try {
    const fresh = await api("GET", "/status");
    if (seq < statusApplied) return;
    statusApplied = seq;
    status = fresh;
    profiles = status.profiles;
    renderHeader();
    renderBanners();
  } catch (e) {
    $("state-text").textContent = "not reachable";
  }
}

function renderHeader() {
  const s = status.supervisor;
  const st = s.state;
  for (const id of ["state-dot", "brand-dot"]) $(id).className = `dot ${st}`;
  const name = s.profile_name || s.profile_id;
  let text = st === "idle" ? "Idle" : `${name}: ${STATE_TEXT[st] || st}`;
  if (s.detail && (st === "crashed" || st === "draining")) text += ` (${s.detail})`;
  $("state-text").textContent = text;
  $("state-pill").title = s.last_error || "";
  const sel = $("switch-select");
  const keep = sel.value;
  const optionsHtml = profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("") || `<option value="">no profiles</option>`;
  if (sel.dataset.html !== optionsHtml) { sel.innerHTML = optionsHtml; sel.dataset.html = optionsHtml; sel.value = keep; }
  // A pick made by the user sticks until that profile is the one loading/running;
  // otherwise the picker shows the running profile.
  const picked = sel.dataset.userPicked;
  if (picked && (s.profile_id === picked && st !== "idle" || !profiles.some((p) => p.id === picked))) delete sel.dataset.userPicked;
  if (!sel.dataset.userPicked && s.profile_id && profiles.some((p) => p.id === s.profile_id)) sel.value = s.profile_id;
  if (!sel.value && profiles.length) sel.value = profiles[0].id;
  $("switch-btn").disabled = !profiles.length;
  $("stop-btn").disabled = st === "idle";
  $("quit-btn").hidden = !status.can_quit;
  $("welcome").hidden = profiles.length > 0 || Object.keys(status.profile_errors || {}).length > 0;
  document.title = st === "idle" ? "Local Switch" : `Local Switch · ${name} ${STATE_TEXT[st] || st}`;
}

function renderBanners() {
  const out = [];
  if (status.settings_error) out.push(`<div class="banner err"><b>Settings file is invalid, defaults are in use:</b> ${esc(status.settings_error)}</div>`);
  const pe = Object.entries(status.profile_errors || {});
  if (pe.length) out.push(`<div class="banner err"><b>Some profile files could not be read:</b><ul>${pe.map(([f, e]) => `<li><code>${esc(f)}</code>: ${esc(e)}</li>`).join("")}</ul></div>`);
  if (status.supervisor.state === "crashed" && status.supervisor.last_error)
    out.push(`<div class="banner err"><b>${esc(status.supervisor.profile_name || status.supervisor.profile_id)}</b>: ${esc(status.supervisor.last_error)}. Load it again or pick another profile; the log below has details.</div>`);
  if (status.tray && status.tray.available === false && status.tray.note && status.tray.note !== "disabled")
    out.push(`<div class="banner warn">No tray icon: ${esc(status.tray.note)}. This window works without it.</div>`);
  if (!status.gpu.available) out.push(`<div class="banner warn">GPU readings unavailable: ${esc(status.gpu.error)}</div>`);
  const recent = (status.warnings || []).filter((w) => Date.now() / 1000 - w.ts < 600);
  if (recent.length) out.push(`<div class="banner warn"><b>Recent warnings</b><ul>${recent.map((w) => `<li>${esc(clock(w.ts))}: ${esc(w.message)}</li>`).join("")}</ul></div>`);
  $("banners").innerHTML = out.join("");
}

$("switch-select").addEventListener("change", (e) => { e.target.dataset.userPicked = e.target.value; });
$("switch-btn").onclick = async () => {
  const id = $("switch-select").value;
  if (!id) return;
  try { await api("POST", "/swap", { id }); toast(`Loading ${id}…`); } catch (e) { toast(e.message); }
};
$("stop-btn").onclick = async () => {
  try { await api("POST", "/stop", {}); toast("Stopping…"); } catch (e) { toast(e.message); }
};

$("quit-btn").onclick = async () => {
  if (!confirm("Quit Local Switch? This stops the loaded model.")) return;
  try { await api("POST", "/quit", {}); } catch (e) { toast(e.message); }
};

// ------------------------------------------------------------------ setup prompt for a coding agent
async function copyText(text) {
  if (navigator.clipboard) return navigator.clipboard.writeText(text);
  const t = document.createElement("textarea");   // pages opened through a LAN address have no clipboard API
  t.value = text;
  document.body.append(t);
  t.select();
  const ok = document.execCommand("copy");
  t.remove();
  if (!ok) throw new Error("copying is blocked");
}

async function loadAgentSetup() {
  const r = await fetch("agent-setup.md");
  if (!r.ok) return;
  const prompt = (await r.text()).replaceAll("{{BASE}}", location.origin);
  document.querySelectorAll(".agent-setup").forEach((box) => {
    box.innerHTML = `<p><b>Paste this prompt into your coding agent</b> (Claude Code, OpenCode, Codex, …) for easier setup. The agent must run on the computer that runs Local Switch.
        It checks your hardware, asks you a few questions, helps you choose an engine (llama.cpp or Strata) and a model, and creates the profile. It is told to ask before large downloads.</p>
      <div class="row"><button class="btn primary">Copy setup prompt</button><span class="muted small">Uses the MCP server at <code>${esc(location.origin)}/mcp</code></span></div>
      <details><summary class="small">Read the prompt</summary><pre class="snippet prompt"></pre></details>`;
    box.querySelector("pre").textContent = prompt;
    box.querySelector("button").onclick = async () => {
      try { await copyText(prompt); toast("Copied. Paste it into your coding agent."); }
      catch { box.querySelector("details").open = true; toast("Could not copy: select the text below instead."); }
    };
  });
}

// ------------------------------------------------------------------ routing
const pages = ["live", "history", "profiles", "settings"];
let currentPage = null;
function route() {
  const page = pages.includes(location.hash.slice(1)) ? location.hash.slice(1) : "live";
  currentPage = page;
  for (const p of pages) $(`page-${p}`).classList.toggle("active", p === page);
  document.querySelectorAll("nav.tabs a").forEach((a) => a.classList.toggle("active", a.dataset.page === page));
  if (page === "history") loadHistory();
  if (page === "profiles") loadProfiles();
  if (page === "settings") loadSettings();
  if (page === "live") redrawLive();
}
window.addEventListener("hashchange", route);
// tab switches replace the history entry instead of adding one: a tab with one entry may close itself (see "ShuttingDown")
document.querySelectorAll("nav.tabs a").forEach((a) => a.addEventListener("click", (e) => {
  e.preventDefault();
  location.replace(a.getAttribute("href"));
}));

// ------------------------------------------------------------------ live page
const WINDOW = 300;
const live = { samples: [], requests: [], counters: { requests: 0, tokens_in: 0, tokens_out: 0, errors: 0 }, session_id: null };
const charts = {
  prefill: new TimeChart($("ch-prefill"), { series: [{ label: "prefill", color: "--s1" }], points: true, windowS: WINDOW, fmt: (v) => num(v, v < 10 ? 1 : 0) }),
  gen: new TimeChart($("ch-gen"), { series: [{ label: "generation", color: "--s2" }], points: true, windowS: WINDOW, fmt: (v) => num(v, v < 10 ? 1 : 0) }),
  cpu: new TimeChart($("ch-cpu"), { series: [{ label: "CPU", color: "--s3" }], windowS: WINDOW, fmt: (v) => `${num(v)}%`, yMin: 10 }),
  ram: new TimeChart($("ch-ram"), { series: [{ label: "RAM", color: "--s4" }], windowS: WINDOW, fmt: bytes, yMin: 2 ** 28, bytes: true }),
  gpu: new TimeChart($("ch-gpu"), { series: [{ label: "GPU", color: "--s5" }], windowS: WINDOW, fmt: (v) => `${num(v)}%`, yMax: 100 }),
  vram: new TimeChart($("ch-vram"), { series: [{ label: "VRAM (engine)", color: "--s6" }], windowS: WINDOW, fmt: bytes, yMin: 2 ** 28, bytes: true }),
};

async function loadLive() {
  try {
    const d = await api("GET", "/live");
    live.samples = d.samples;
    live.requests = d.requests;
    live.counters = d.counters;
    live.session_id = d.session_id;
    redrawLive();
  } catch (e) { /* server restarting */ }
}

function pruneLive() {
  const cutoff = Date.now() / 1000 - WINDOW;
  while (live.samples.length && live.samples[0].ts < cutoff) live.samples.shift();
  while (live.requests.length && live.requests[0].ts < cutoff) live.requests.shift();
}

function redrawLive() {
  if (currentPage !== "live") return;
  pruneLive();
  const rq = live.requests;
  charts.prefill.setData(rq.map((r) => r.ts), [rq.map((r) => r.prefill_tps)]);
  charts.gen.setData(rq.map((r) => r.ts), [rq.map((r) => r.gen_tps)]);
  const sm = live.samples;
  const xs = sm.map((s) => s.ts);
  charts.cpu.setData(xs, [sm.map((s) => s.cpu_pct)]);
  charts.ram.setData(xs, [sm.map((s) => s.rss_bytes)]);
  charts.gpu.setData(xs, [sm.map((s) => s.gpu_util_pct)]);
  charts.vram.setData(xs, [sm.map((s) => s.vram_bytes)]);
  const last = sm[sm.length - 1];
  const fresh = last && Date.now() / 1000 - last.ts < 10;
  $("v-cpu").textContent = fresh && last.cpu_pct != null ? `${num(last.cpu_pct)}%` : "";
  $("v-ram").textContent = fresh && last.rss_bytes != null ? bytes(last.rss_bytes) : "";
  $("v-gpu").textContent = fresh && last.gpu_util_pct != null ? `${num(last.gpu_util_pct)}%` : "";
  $("v-vram").textContent = fresh && last.vram_bytes != null
    ? `${bytes(last.vram_bytes)}${last.gpu_mem_total_bytes ? ` of ${bytes(last.gpu_mem_total_bytes)}` : ""}` : "";

  const c = live.counters;
  $("st-requests").textContent = num(c.requests);
  $("st-errors").textContent = c.errors ? `${num(c.errors)} failed` : "";
  $("st-tokens").textContent = `${num(c.tokens_in)} / ${num(c.tokens_out)}`;
  if (status) {
    const s = status.supervisor;
    $("st-profile").textContent = s.state === "idle" ? "None" : (s.profile_name || s.profile_id);
    const age = Date.now() / 1000 - s.since;
    $("st-profile-sub").textContent =
      s.state === "ready" ? `ready for ${dur(age)}${s.last_load_s ? `, loaded in ${dur(s.last_load_s)}` : ""}` :
      s.state === "loading" ? `loading for ${dur(age)}` :
      s.state === "crashed" ? (s.last_error || "crashed") : STATE_TEXT[s.state];
  }
  const lr = rq[rq.length - 1];
  if (lr) {
    $("st-last").textContent = lr.gen_tps ? `${num(lr.gen_tps, 1)} tok/s` : `HTTP ${lr.status}`;
    $("st-last-sub").textContent = `${clock(lr.ts)} · ${num(lr.tokens_in)} in, ${num(lr.tokens_out)} out${lr.ttft_ms ? ` · first token ${num(lr.ttft_ms)} ms` : ""}`;
  } else {
    $("st-last").textContent = "—";
    $("st-last-sub").textContent = "no requests in the last 5 minutes";
  }
}
setInterval(redrawLive, 1000);

// ------------------------------------------------------------------ event stream
function connectEvents() {
  const es = new EventSource("/ui/api/events");
  es.addEventListener("hello", () => { refreshStatus(); loadLive(); });
  for (const t of ["StateChanged", "ProfilesChanged", "SettingsChanged", "LoadFinished", "EngineStopped", "Warning"]) {
    es.addEventListener(t, (e) => {
      refreshStatus();
      if (t === "StateChanged") {
        const d = JSON.parse(e.data);
        if (d.state === "ready") loadLive();
      }
      if (t === "ProfilesChanged" && currentPage === "profiles") loadProfiles();
    });
  }
  es.addEventListener("RequestFinished", (e) => {
    const r = JSON.parse(e.data);
    if (r.session_id !== live.session_id) {
      live.session_id = r.session_id;
      live.counters = { requests: 0, tokens_in: 0, tokens_out: 0, errors: 0 };
    }
    live.requests.push(r);
    live.counters.requests++;
    live.counters.tokens_in += r.tokens_in || 0;
    live.counters.tokens_out += r.tokens_out || 0;
    if (r.status >= 400 || r.status === 0) live.counters.errors++;
    redrawLive();
  });
  es.addEventListener("ResourceSample", (e) => {
    const s = JSON.parse(e.data);
    if (s.session_id != null) live.samples.push(s);
  });
  es.addEventListener("ShuttingDown", () => {
    quitting = true;
    es.close();
    if (logSource) logSource.close();
    window.close();   // allowed for a tab the app opened (one history entry); otherwise the notice below stays
    setTimeout(() => { document.body.innerHTML = '<div class="quit-note"><h2>Local Switch has quit</h2><p>You can close this tab.</p></div>'; }, 300);
  });
  es.onerror = () => { if (!quitting) $("state-text").textContent = "reconnecting…"; };
}
let quitting = false;
let logSource = null;   // the log stream, closed on quit

// ------------------------------------------------------------------ log viewer
const LOG_MAX = 5000;
const RANK = { debug: 0, info: 1, warn: 2, error: 3 };
const logState = { lines: [], paused: false, pending: [], lastSid: undefined };

function logMatches(l) {
  const lvl = $("log-level").value;
  if (lvl && RANK[l.level] < RANK[lvl]) return false;
  const q = $("log-q").value.trim().toLowerCase();
  return !q || l.line.toLowerCase().includes(q);
}

function highlight(text, q) {
  if (!q) return esc(text);
  const lower = text.toLowerCase(), ql = q.toLowerCase();
  let out = "", i = 0, j;
  while ((j = lower.indexOf(ql, i)) >= 0) {
    out += esc(text.slice(i, j)) + `<mark>${esc(text.slice(j, j + q.length))}</mark>`;
    i = j + q.length;
  }
  return out + esc(text.slice(i));
}

function logNode(l, q) {
  const d = document.createElement("div");
  d.className = `l ${l.level} ${l.stream === "S" ? "S" : ""}`;
  d.innerHTML = `<span class="t">${esc(new Date(l.ts * 1000).toLocaleTimeString())}</span>${highlight(l.line, q)}`;
  return d;
}

function sepNode(l) {
  const d = document.createElement("div");
  d.className = "sep";
  d.textContent = `session ${l.session_id ?? ""}${l.profile_id ? ` · ${l.profile_id}` : ""}`;
  return d;
}

function renderLogs() {
  const box = $("logbox");
  const q = $("log-q").value.trim();
  const frag = document.createDocumentFragment();
  let sid;
  let shown = 0;
  const matching = logState.lines.filter(logMatches).slice(-LOG_MAX);
  for (const l of matching) {
    if (l.session_id !== sid) { if (sid !== undefined) frag.append(sepNode(l)); sid = l.session_id; }
    frag.append(logNode(l, q));
    shown++;
  }
  box.replaceChildren(frag);
  logState.lastSid = sid;
  $("log-count").textContent = `${num(shown)} of ${num(logState.lines.length)} lines`;
  if ($("log-follow").checked) box.scrollTop = box.scrollHeight;
}

let logFlushQueued = false;
function addLogLines(lines) {
  for (const l of lines) logState.lines.push(l);
  if (logState.lines.length > LOG_MAX * 2) logState.lines.splice(0, logState.lines.length - LOG_MAX * 2);
  if (logState.paused) return;
  logState.pending.push(...lines);
  if (!logFlushQueued) { logFlushQueued = true; requestAnimationFrame(flushLogs); }
}

function flushLogs() {
  logFlushQueued = false;
  const box = $("logbox");
  const q = $("log-q").value.trim();
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const frag = document.createDocumentFragment();
  for (const l of logState.pending) {
    if (!logMatches(l)) continue;
    if (l.session_id !== logState.lastSid) { if (logState.lastSid !== undefined) frag.append(sepNode(l)); logState.lastSid = l.session_id; }
    frag.append(logNode(l, q));
  }
  logState.pending = [];
  box.append(frag);
  while (box.childElementCount > LOG_MAX) box.firstElementChild.remove();
  $("log-count").textContent = `${num(logState.lines.length)} lines`;
  if ($("log-follow").checked && atBottom !== false) box.scrollTop = box.scrollHeight;
}

async function connectLogs() {
  // Subscribe first and buffer, so no line falls between the snapshot and the stream.
  let early = [];
  const es = new EventSource("/ui/api/logs/stream");
  logSource = es;
  es.addEventListener("log", (e) => {
    const l = JSON.parse(e.data);
    if (early) early.push(l); else addLogLines([l]);
  });
  try {
    const d = await api("GET", "/logs/current?n=3000");
    logState.lines = d.lines.map((l) => ({ ...l, session_id: d.session_id }));
  } catch { /* ignore */ }
  const lastTs = logState.lines.length ? logState.lines[logState.lines.length - 1].ts : 0;
  const rest = early.filter((l) => l.ts > lastTs);
  early = null;
  logState.lines.push(...rest);
  renderLogs();
}

let logFilterTimer;
$("log-q").oninput = () => { clearTimeout(logFilterTimer); logFilterTimer = setTimeout(renderLogs, 150); };
$("log-level").onchange = renderLogs;
$("log-pause").onclick = () => {
  logState.paused = !logState.paused;
  $("log-pause").textContent = logState.paused ? "Resume" : "Pause";
  if (!logState.paused) renderLogs();
};
$("log-clear").onclick = () => { logState.lines = []; logState.pending = []; renderLogs(); };
$("log-follow").onchange = () => { if ($("log-follow").checked) $("logbox").scrollTop = $("logbox").scrollHeight; };

// ------------------------------------------------------------------ history page
const PALETTE = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6"];
const tokensChart = new StackedBars($("ch-tokens"), { fmt: (v) => (v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(0)}k` : String(Math.round(v))) });
let sessBefore = null;

async function loadHistory() {
  const days = $("hist-days").value;
  try {
    const [stats, tokens] = await Promise.all([api("GET", `/history/profiles?days=${days}`), api("GET", `/history/tokens?days=${days}`)]);
    renderProfileStats(stats.profiles);
    renderTokens(tokens.rows, Number(days));
  } catch (e) { toast(e.message); }
  const sel = $("sess-profile");
  const keep = sel.value;
  sel.innerHTML = `<option value="">All profiles</option>` + profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  sel.value = keep;
  sessBefore = null;
  await Promise.all([loadSessions(false), loadLogsSize()]);
}

function renderProfileStats(rows) {
  const t = $("hist-profiles");
  if (!rows.length) { t.innerHTML = `<tr><td class="empty">Nothing recorded in this range yet.</td></tr>`; return; }
  t.innerHTML = `<tr><th>Profile</th><th class="num">Sessions</th><th class="num">Avg load</th><th class="num">Last load</th><th class="num">Crashes</th>
    <th class="num">Requests</th><th class="num">Tokens in</th><th class="num">Tokens out</th><th class="num">Avg prefill</th>
    <th class="num">Avg generation</th><th class="num">Avg first token</th><th>Last used</th></tr>` +
    rows.map((r) => `<tr><td><b>${esc(r.name)}</b><div class="muted small mono">${esc(r.profile_id)}${r.exists ? "" : " (deleted)"}</div></td>
      <td class="num">${num(r.sessions)}</td><td class="num">${dur(r.avg_load_s)}</td><td class="num">${dur(r.last_load_s)}</td>
      <td class="num">${r.crashes ? `<span class="err-text">${num(r.crashes)}</span>` : "0"}${r.load_failures ? ` <span class="muted small">+${num(r.load_failures)} failed loads</span>` : ""}</td>
      <td class="num">${num(r.requests)}${r.failed_requests ? ` <span class="muted small">(${num(r.failed_requests)} failed)</span>` : ""}</td>
      <td class="num">${num(r.tokens_in)}</td><td class="num">${num(r.tokens_out)}</td>
      <td class="num">${r.avg_prefill_tps ? `${num(r.avg_prefill_tps, 1)} t/s` : "—"}</td>
      <td class="num">${r.avg_gen_tps ? `${num(r.avg_gen_tps, 1)} t/s` : "—"}</td>
      <td class="num">${r.avg_ttft_ms ? `${num(r.avg_ttft_ms)} ms` : "—"}</td>
      <td>${esc(when(r.last_used || r.last_started))}</td></tr>`).join("");
}

function renderTokens(rows, days) {
  const cats = [];
  const today = new Date();
  for (let i = Math.min(days, 90) - 1; i >= 0; i--) {
    const d = new Date(today);
    d.setDate(today.getDate() - i);
    cats.push(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`);
  }
  const ids = [...new Set(rows.map((r) => r.profile_id))];
  const series = ids.map((id, i) => ({
    label: (profiles.find((p) => p.id === id) || {}).name || id,
    color: PALETTE[i % PALETTE.length],
    values: cats.map((c) => rows.filter((r) => r.day === c && r.profile_id === id).reduce((a, r) => a + r.tokens_in + r.tokens_out, 0)),
  }));
  $("tokens-legend").innerHTML = series.map((s) => `<span><i style="background:var(${s.color})"></i>${esc(s.label)}</span>`).join("");
  tokensChart.setData(cats, series);
}

async function loadLogsSize() {
  let d;
  try { d = await api("GET", "/history/logs"); } catch { $("logs-size").textContent = ""; return; }
  const mb = (b) => `${num(b / 1048576, 1)} MB`;
  const split = d.structured_bytes ? ` (text ${mb(d.text_bytes)}, structured ${mb(d.structured_bytes)})` : "";
  $("logs-size").textContent = `Logs on disk: ${mb(d.total_bytes)}${split}, ${num(d.sessions)} session${d.sessions === 1 ? "" : "s"}`;
}

async function loadSessions(append) {
  const prof = $("sess-profile").value;
  const q = new URLSearchParams({ limit: "50" });
  if (prof) q.set("profile", prof);
  if (append && sessBefore) q.set("before", String(sessBefore));
  let rows = [];
  try { rows = (await api("GET", `/history/sessions?${q}`)).sessions; } catch (e) { toast(e.message); return; }
  const t = $("hist-sessions");
  const head = `<tr><th>Started</th><th>Profile</th><th class="num">Load time</th><th class="num">Ran for</th><th>Ended by</th>
    <th class="num">Requests</th><th class="num">Tokens in / out</th><th></th></tr>`;
  const body = rows.map((s) => {
    const end = s.ended_at;
    const ran = s.ready_at ? (end || Date.now() / 1000) - s.ready_at : null;
    const reason = end ? (s.end_reason || "") : "running";
    const cls = reason === "crash" || reason === "load_failed" ? "err-text" : reason === "running" ? "ok-text" : "";
    return `<tr><td>${esc(when(s.started_at))}</td><td>${esc(s.name)}</td>
      <td class="num">${s.ready_at ? dur(s.ready_at - s.started_at) : "—"}</td><td class="num">${dur(ran)}</td>
      <td class="${cls}">${esc(reason.replace("_", " "))}${s.exit_code != null && reason === "crash" ? ` (${s.exit_code})` : ""}</td>
      <td class="num">${num(s.requests)}</td><td class="num">${num(s.tokens_in || 0)} / ${num(s.tokens_out || 0)}</td>
      <td>${s.has_log ? `<button class="btn small" data-log="${s.id}">Log</button>` : `<span class="muted small">log removed</span>`}</td></tr>`;
  }).join("");
  if (append) t.insertAdjacentHTML("beforeend", body);
  else t.innerHTML = rows.length ? head + body : `<tr><td class="empty">No sessions yet.</td></tr>`;
  if (rows.length) sessBefore = rows[rows.length - 1].started_at;
  $("sess-more").disabled = rows.length < 50;
  t.querySelectorAll("button[data-log]").forEach((b) => (b.onclick = () => openLog(Number(b.dataset.log))));
}

$("hist-days").onchange = loadHistory;
$("hist-refresh").onclick = loadHistory;
$("sess-profile").onchange = () => { sessBefore = null; loadSessions(false); };
$("sess-more").onclick = () => loadSessions(true);

// past session log dialog
let logDlgSession = null;
async function openLog(id) {
  logDlgSession = id;
  $("ld-q").value = "";
  $("ld-level").value = "";
  $("ld-kind").value = "text";
  $("ld-type").value = "";
  $("logdlg").showModal();
  await renderLogDialog();
}
async function renderLogDialog() {
  const q = $("ld-q").value.trim();
  const p = new URLSearchParams({ limit: "5000", q, level: $("ld-level").value, kind: $("ld-kind").value, type: $("ld-type").value });
  const box = $("ld-box");
  try {
    const d = await api("GET", `/sessions/${logDlgSession}/log?${p}`);
    $("ld-title").textContent = `Log · ${d.session.profile_id} · ${when(d.session.started_at)}`;
    $("ld-info").textContent = d.total > d.lines.length ? `Showing the last ${num(d.lines.length)} of ${num(d.total)} matching lines` : `${num(d.total)} matching lines`;
    const kinds = d.kinds || ["text"];
    if (d.kind) $("ld-kind").value = d.kind;
    $("ld-kind").style.display = kinds.length > 1 ? "" : "none";
    $("ld-type").style.display = d.types ? "" : "none";
    if (d.types) {
      const keep = $("ld-type").value;
      $("ld-type").innerHTML = `<option value="">All records</option>` + d.types.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
      $("ld-type").value = d.types.includes(keep) ? keep : "";
    }
    const frag = document.createDocumentFragment();
    for (const l of d.lines) {
      const div = document.createElement("div");
      div.className = `l ${l.level} ${l.stream === "S" ? "S" : ""}`;
      const tag = l.type && l.type !== "log" ? `<span class="tag on">${esc(l.type)}</span> ` : "";
      div.innerHTML = `<span class="t">${esc((l.time || "").slice(11, 19))}</span>${tag}${highlight(tag ? fields(l.data) : l.line, q)}`;
      frag.append(div);
    }
    box.replaceChildren(frag);
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    box.textContent = e.message;
  }
}
// a record's fields as "name=value", without the empty ones
function fields(o) {
  if (o === null || typeof o !== "object" || Array.isArray(o)) return JSON.stringify(o);
  return Object.entries(o).filter(([, v]) => v !== null && v !== "")
    .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : typeof v === "number" ? Number(v.toFixed(3)) : v}`).join("  ");
}
let ldTimer;
$("ld-q").oninput = () => { clearTimeout(ldTimer); ldTimer = setTimeout(renderLogDialog, 250); };
$("ld-level").onchange = renderLogDialog;
$("ld-kind").onchange = () => { $("ld-type").value = ""; renderLogDialog(); };
$("ld-type").onchange = renderLogDialog;
$("ld-close").onclick = () => $("logdlg").close();

// ------------------------------------------------------------------ profiles page
let profileViews = [];
async function loadProfiles() {
  let d;
  try { d = await api("GET", "/profiles"); } catch (e) { toast(e.message); return; }
  profileViews = d.profiles;
  $("profiles-dir").textContent = `stored in ${d.dir}`;
  const errs = Object.entries(d.errors || {});
  $("profile-errors").innerHTML = errs.length
    ? `<div class="banner err"><b>Files that could not be read</b><ul>${errs.map(([f, e]) => `<li><code>${esc(f)}</code>: ${esc(e)}</li>`).join("")}</ul></div>` : "";
  const s = status?.supervisor || {};
  const favs = status?.favourites;
  $("profile-list").innerHTML = profileViews.length ? profileViews.map((v) => {
    const p = v.profile;
    const running = s.profile_id === p.id && s.state !== "idle";
    const caps = [p.tools ? "tools" : null, p.vision ? "images" : null, p.video ? "video" : null, p.context ? `${num(p.context)} ctx` : null].filter(Boolean);
    return `<div class="panel pcard">
      <div class="title"><span class="dot ${running ? s.state : ""}"></span>${esc(p.name)} <span class="tag">${esc(p.provider)}</span>${running ? `<span class="tag on">${esc(STATE_TEXT[s.state])}</span>` : ""}
        ${favs ? `<div class="spacer"></div><button class="star ${favs.includes(p.id) ? "on" : ""}" data-act="fav" data-id="${esc(p.id)}" aria-pressed="${favs.includes(p.id)}"
          title="${favs.includes(p.id) ? "Remove from favourites" : "Add to favourites (shown in the tray menu)"}">${favs.includes(p.id) ? "★" : "☆"}</button>` : ""}</div>
      <div class="meta mono">${esc(p.id)} · ${esc(p.endpoint)}${caps.length ? ` · ${esc(caps.join(", "))}` : ""}</div>
      <pre>${esc(p.command)}</pre>
      ${v.errors.length ? `<ul class="errlist">${v.errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
      ${v.warnings.length ? `<ul class="warnlist">${v.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}
      <div class="row">
        <button class="btn small primary" data-act="load" data-id="${esc(p.id)}" ${running && s.state === "ready" ? "disabled" : ""}>Load</button>
        <button class="btn small" data-act="edit" data-id="${esc(p.id)}">Edit</button>
        <button class="btn small" data-act="dup" data-id="${esc(p.id)}">Duplicate</button>
        <div class="spacer"></div>
        <button class="btn small danger" data-act="del" data-id="${esc(p.id)}" ${running ? "disabled title='Stop it first'" : ""}>Delete</button>
      </div></div>`;
  }).join("") : `<div class="panel empty">No profiles yet. Create one, or let your coding agent do it: the Live page has a prompt for it.</div>`;
  $("profile-list").querySelectorAll("button[data-act]").forEach((b) => (b.onclick = () => profileAction(b.dataset.act, b.dataset.id)));
}

async function profileAction(act, id) {
  const v = profileViews.find((x) => x.profile.id === id);
  if (act === "load") {
    try { await api("POST", "/swap", { id }); toast(`Loading ${id}…`); } catch (e) { toast(e.message); }
  } else if (act === "fav") {
    const favourite = !status.favourites.includes(id);
    try { await api("PUT", `/profiles/${encodeURIComponent(id)}/favourite`, { favourite }); await refreshStatus(); loadProfiles(); } catch (e) { toast(e.message); }
  } else if (act === "edit") {
    openEditor(v.profile, id);
  } else if (act === "dup") {
    let n = 2;
    while (profileViews.some((x) => x.profile.id === `${id}-${n}`)) n++;
    openEditor({ ...v.profile, id: `${id}-${n}`, name: `${v.profile.name} (copy)` }, null);
  } else if (act === "del") {
    if (!confirm(`Delete profile "${v.profile.name}"? Its YAML file is removed; its history stays.`)) return;
    try { await api("DELETE", `/profiles/${encodeURIComponent(id)}`); toast("Deleted"); loadProfiles(); } catch (e) { toast(e.message); }
  }
}

// editor
let editingId = null;
const F = { id: "f-id", name: "f-name", provider: "f-provider", command: "f-command", endpoint: "f-endpoint", health: "f-health",
  upstream_model: "f-upstream", context: "f-context", load_timeout_s: "f-timeout" };

function openEditor(p, originalId) {
  editingId = originalId;
  $("ed-title").textContent = originalId ? `Edit ${originalId}` : "New profile";
  $("ed-yaml-mode").checked = false;
  showYaml(false);
  fillForm(p || { provider: "llama.cpp", load_timeout_s: 600, tools: true, vision: false, video: false });
  $("ed-errors").innerHTML = "";
  $("ed-warnings").innerHTML = "";
  $("ed-note").textContent = originalId && status?.supervisor.profile_id === originalId && status.supervisor.state !== "idle" ? "Changes apply the next time this profile loads." : "";
  $("editor").showModal();
  validateSoon();
}

function formProfile() {
  const p = {};
  for (const [k, id] of Object.entries(F)) {
    const val = $(id).value.trim();
    if (val === "") continue;
    p[k] = k === "context" || k === "load_timeout_s" ? Number(val) : val;
  }
  p.tools = $("f-tools").checked;
  p.vision = $("f-vision").checked;
  p.video = $("f-video").checked;
  return p;
}

function editorBody() {
  const b = $("ed-yaml-mode").checked ? { yaml: $("ed-yaml").value } : { profile: formProfile() };
  if (editingId) b.original_id = editingId;
  return b;
}

function fillForm(v) {
  for (const [k, id] of Object.entries(F)) $(id).value = v[k] ?? "";
  $("f-timeout").value = v.load_timeout_s ?? 600;
  $("f-tools").checked = v.tools ?? true;
  $("f-vision").checked = !!v.vision;
  $("f-video").checked = !!v.video;
}

function showYaml(on) {
  $("ed-form").style.display = on ? "none" : "";
  $("ed-yaml").style.display = on ? "" : "none";
}

$("ed-yaml-mode").onchange = async () => {
  const toYaml = $("ed-yaml-mode").checked;
  try {
    if (toYaml) {
      // form -> YAML (the server writes it the way it stores it)
      const r = await api("POST", "/profiles/validate", { profile: formProfile() });
      $("ed-yaml").value = r.yaml || "";
      if (!r.yaml) {
        // the form isn't a valid profile yet: start the YAML from what is filled in
        $("ed-yaml").value = Object.entries(formProfile()).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join("\n");
      }
    } else {
      // YAML -> form; stay in YAML mode if it can't be read
      const r = await api("POST", "/profiles/validate", { yaml: $("ed-yaml").value });
      if (!r.profile) { $("ed-yaml-mode").checked = true; renderChecks(r); return; }
      fillForm(r.profile);
    }
  } catch (e) { toast(e.message); }
  showYaml(toYaml);
  validateSoon();
};

function renderChecks(r) {
  $("ed-errors").innerHTML = (r.errors || []).filter(Boolean).map((e) => `<li>${esc(e)}</li>`).join("");
  $("ed-warnings").innerHTML = (r.warnings || []).map((w) => `<li>${esc(w)}</li>`).join("");
}

let validateTimer;
function validateSoon() {
  clearTimeout(validateTimer);
  validateTimer = setTimeout(async () => {
    try { renderChecks(await api("POST", "/profiles/validate", editorBody())); } catch { /* ignore */ }
  }, 300);
}
$("editor").addEventListener("input", validateSoon);
$("ed-cancel").onclick = () => $("editor").close();
$("ed-save").onclick = async () => {
  const target = editingId ? encodeURIComponent(editingId) : "new";
  try {
    const r = await api("PUT", `/profiles/${target}`, editorBody());
    $("editor").close();
    toast(r.note || `Saved ${r.id}`);
    loadProfiles();
  } catch (e) {
    renderChecks({ errors: e.data?.errors || [e.message], warnings: e.data?.warnings || [] });
  }
};
$("welcome-new").onclick = () => $("new-profile").click();
$("new-profile").onclick = () => openEditor(null, null);

// ------------------------------------------------------------------ settings page
async function loadSettings() {
  let d, a;
  try { [d, a] = await Promise.all([api("GET", "/settings"), api("GET", "/autostart")]); } catch (e) { toast(e.message); return; }
  const s = d.settings;
  const sel = $("s-startup");
  sel.innerHTML = `<option value="none">None (start idle)</option><option value="last">Last used profile</option>` +
    profiles.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  sel.value = s.startup_profile;
  $("s-restart").checked = s.auto_restart_on_crash;
  $("s-grace").value = s.drain_grace_s;
  $("s-term").value = s.term_timeout_s;
  $("s-vram").value = s.vram_release_timeout_s;
  $("s-queue").value = s.queue_timeout_s;
  $("s-usage").checked = s.inject_usage;
  for (const k of ["loading", "ready", "terminated", "crashed", "warnings"]) $(`n-${k}`).checked = s.notifications[k];
  $("r-req").value = s.retention.requests_days;
  $("r-samples").value = s.retention.samples_raw_days;
  $("r-logs").value = s.retention.log_sessions;
  $("s-logfmt").value = s.log_format || "text";
  $("s-logfmt").disabled = !s.log_format;
  if (!s.log_format) $("s-logfmt-hint").textContent = "Restart Local Switch to use this setting.";
  $("s-host").value = s.listen_host;
  $("s-port").value = s.listen_port;
  $("s-origins").value = (s.allowed_origins || []).join(", ");
  $("s-autostart").checked = a.enabled;
  $("s-autostart-path").textContent = a.enabled ? a.path : "";
  const base = location.origin;   // how this browser reaches the app (a LAN address when opened from another machine)
  $("snip-opencode").textContent = JSON.stringify({ $schema: "https://opencode.ai/config.json", provider: { ollama: { options: { baseURL: `${base}/v1` } } } }, null, 2);
  $("snip-openai").textContent = `${base}/v1`;
  $("snip-ollama").textContent = base;
  const mcp = status && status.mcp_path ? base + status.mcp_path : null;
  $("mcp-panel").style.display = mcp ? "" : "none";
  $("s-mcp-link").value = s.mcp?.download_link_minutes ?? 10;
  $("mcp-msg").textContent = "";
  if (mcp) {
    $("mcp-url").href = mcp;
    $("mcp-url").firstElementChild.textContent = mcp;
    $("snip-mcp-claude").textContent = `claude mcp add --transport http --scope user local-switch ${mcp}`;
    $("snip-mcp-opencode").textContent = JSON.stringify({ mcp: { servers: { "local-switch": { type: "remote", url: mcp } } } }, null, 2);
  }
  const lan = (status && status.lan_urls) || [];
  $("lan-info").textContent = lan.length ? `From other machines on your network: ${lan.join(", ")}` : "Listening on this machine only (set the listen host to 0.0.0.0 above and restart to allow your network).";
  $("paths-info").textContent = `Settings: ${d.path}` + (status ? ` · Data and logs: ${status.paths.data}` : "");
  $("settings-msg").textContent = d.error ? `Settings file had errors: ${d.error}` : "";
}

$("settings-save").onclick = async () => {
  const n = (id) => Number($(id).value);
  const body = {
    startup_profile: $("s-startup").value,
    auto_restart_on_crash: $("s-restart").checked,
    drain_grace_s: n("s-grace"), term_timeout_s: n("s-term"), vram_release_timeout_s: n("s-vram"), queue_timeout_s: n("s-queue"),
    inject_usage: $("s-usage").checked,
    notifications: Object.fromEntries(["loading", "ready", "terminated", "crashed", "warnings"].map((k) => [k, $(`n-${k}`).checked])),
    retention: { requests_days: n("r-req"), samples_raw_days: n("r-samples"), log_sessions: n("r-logs") },
    ...($("s-logfmt").disabled ? {} : { log_format: $("s-logfmt").value }),
    listen_host: $("s-host").value.trim(), listen_port: n("s-port"),
    allowed_origins: $("s-origins").value.split(",").map((x) => x.trim()).filter(Boolean),
  };
  try {
    const r = await api("PUT", "/settings", body);
    const auto = await api("PUT", "/autostart", { enabled: $("s-autostart").checked });
    $("s-autostart-path").textContent = auto.enabled ? auto.path : "";
    $("settings-msg").innerHTML = `<span class="ok-text">Saved.</span>${r.restart_needed ? " Restart Local Switch to use the new address." : ""}`;
  } catch (e) {
    $("settings-msg").innerHTML = `<span class="err-text">${esc(e.message)}</span>`;
  }
};

$("mcp-save").onclick = async () => {
  try {
    await api("PUT", "/settings", { mcp: { download_link_minutes: Number($("s-mcp-link").value) } });
    $("mcp-msg").innerHTML = `<span class="ok-text">Saved.</span>`;
  } catch (e) {
    $("mcp-msg").innerHTML = `<span class="err-text">${esc(e.message)}</span>`;
  }
};

// ------------------------------------------------------------------ start
await refreshStatus();
route();
loadAgentSetup();
loadLive();
connectEvents();
connectLogs();
setInterval(() => { if (status) renderHeader(); }, 5000);
