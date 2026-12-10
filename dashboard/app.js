(function () {
"use strict";
var REFRESH_MS = 60000, STALE_MIN = 30;
var S = null;            // current status
var fetchedAt = 0;       // client time of last successful fetch
var demo = false, fetchErr = "";
var $ = function (id) { return document.getElementById(id); };

/* ---------- helpers ---------- */
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
function num(v) { v = Number(v); return isFinite(v) ? v : 0; }
function has(v) { return v !== null && v !== undefined && v !== ""; }
function fmt(v, d) { if (!has(v)) return "–"; return Number(v).toLocaleString("en-US", { maximumFractionDigits: d || 0, minimumFractionDigits: d || 0 }); }
function usd(v, d) { if (!has(v)) return "–"; return "$" + fmt(v, d == null ? 2 : d); }
function compact(v) {
  if (!has(v)) return "–"; v = Number(v);
  var a = Math.abs(v);
  if (a >= 1e9) return (v / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return (v / 1e6).toFixed(a >= 1e8 ? 0 : 1) + "M";
  if (a >= 1e4) return (v / 1e3).toFixed(0) + "k";
  return fmt(v);
}
function dur(s) {
  if (!has(s) || !isFinite(s)) return "–"; s = Math.max(0, Math.round(s));
  var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  if (d) return d + "d " + h + "h";
  if (h) return h + "h " + (m < 10 ? "0" : "") + m + "m";
  if (m) return m + "m " + (x < 10 ? "0" : "") + x + "s";
  return x + "s";
}
function ts(v) { var t = Date.parse(v); return isNaN(t) ? null : t; }
function pct(a, b) { return b > 0 ? Math.min(100, 100 * a / b) : 0; }
function pctTxt(a, b) { return b > 0 ? Math.round(100 * a / b) + "%" : "–"; }
function shortDate(t) { var d = new Date(t); return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }); }
var STATE_ICON = { done: "✓", running: "▶", failed: "✕", pending: "○", paused: "❚❚", skipped: "–", stopped: "■", idle: "◌" };
function chip(st) { st = st || "pending"; return '<span class="chip ' + esc(st) + '"><span aria-hidden="true">' + (STATE_ICON[st] || "○") + "</span>" + esc(st) + "</span>"; }
function g(o, path, d) { var c = o; for (var i = 0; i < path.length; i++) { if (c == null) return d; c = c[path[i]]; } return c == null ? d : c; }

/* ---------- fetch ---------- */
function load(url) {
  return fetch(url + "?t=" + Date.now(), { cache: "no-store" }).then(function (r) {
    if (!r.ok) { var e = new Error("HTTP " + r.status); e.status = r.status; throw e; }
    return r.json();
  });
}
function refresh() {
  load("./status.json").then(function (j) { demo = false; fetchErr = ""; return j; }, function (e) {
    if (e && e.status === 404) return load("./mock/status.json").then(function (j) { demo = true; fetchErr = ""; return j; });
    throw e;
  }).then(function (j) { S = j; fetchedAt = Date.now(); render(); }, function (e) {
    fetchErr = "Could not load status (" + (e && e.message || e) + "). Showing last known data.";
    renderBanners();
  });
}

/* ---------- header ---------- */
function elapsedNow() {
  var run = S.run || {};
  var base = num(run.elapsed_s);
  var gen = ts(S.generated_at);
  if (run.state === "running") {
    // elapsed at generation time, plus time since generation
    if (gen) return base + Math.max(0, (Date.now() - gen) / 1000);
    return base + (Date.now() - fetchedAt) / 1000;
  }
  return base;
}
function stepTimerNow() {
  var c = g(S, ["run", "current"], {}), t = ts(c.step_started_at);
  if (t && g(S, ["run", "state"]) === "running") return Math.max(0, (Date.now() - t) / 1000);
  return null;
}
function agoMin() { var t = ts(S && S.generated_at); return t ? (Date.now() - t) / 60000 : null; }
function agoTxt(m) {
  if (m == null) return "unknown";
  if (m < 1) return "just now";
  if (m < 60) return Math.floor(m) + " min ago";
  if (m < 1440) return Math.floor(m / 60) + " h " + Math.floor(m % 60) + " min ago";
  return Math.floor(m / 1440) + " d ago";
}
function renderBanners() {
  var h = "";
  if (demo) h += '<div class="banner info">Demo data: ./status.json not found, showing the bundled sample.</div>';
  var m = agoMin();
  if (S && (m == null || m > STALE_MIN)) h += '<div class="banner warn"><span aria-hidden="true">⚠</span> Stale: last update ' + esc(agoTxt(m)) + '. The pipeline or the publisher may have stopped.</div>';
  if (fetchErr) h += '<div class="banner bad"><span aria-hidden="true">✕</span> ' + esc(fetchErr) + "</div>";
  var el = $("banners"), old = el.getAttribute("data-h");
  if (old !== h) { el.innerHTML = h; el.setAttribute("data-h", h); }
}
function renderHeader() {
  var run = S.run || {}, st = run.state || "unknown", c = run.current || {};
  var pill = $("state-pill");
  pill.className = "pill s-" + st;
  pill.innerHTML = '<span aria-hidden="true"' + (st === "running" ? ' class="pulse"' : "") + ">" + (STATE_ICON[st] || "●") + "</span> " + esc(st.charAt(0).toUpperCase() + st.slice(1));
  $("run-message").textContent = run.message || "";
  var cur = [];
  if (c.batch) cur.push(esc(c.batch));
  if (c.wave) cur.push("wave " + esc(c.wave));
  var curTxt = cur.join(" · ");
  var stepTxt = c.step ? esc(c.step) + ' <span class="muted" data-tick="step"></span>' : "–";
  var act = (run.active || []).filter(function (x) { return x && x.batch; });
  if (act.length > 1) {   // several batches in flight (LS_INFLIGHT > 1): one line each, with its own step timer
    curTxt = act.map(function (x) { return esc(x.batch); }).join(" · ");
    stepTxt = act.map(function (x) {
      return esc(x.batch) + ": " + (x.step ? esc(x.step) + ' <span class="muted" data-since="' + esc(x.step_started_at || "") + '"></span>' : "–");
    }).join("<br>");
  }
  var eta = g(S, ["rates", "eta_s"]);
  var items = [
    ["Batch", curTxt || "–"], ["Step", stepTxt], ["City", esc(c.city || "–")],
    ["Elapsed", '<span data-tick="elapsed"></span>'],
    ["ETA", has(eta) ? esc(dur(eta)) + (g(S, ["rates", "eta_basis"]) ? '<br><small class="muted">' + esc(g(S, ["rates", "eta_basis"])) + "</small>" : "") : "–"],
    ["Last update", '<span data-tick="ago"></span><br><small class="muted">updates every ~10 min</small>']
  ];
  $("meta").innerHTML = items.map(function (i) { return "<div><dt>" + i[0] + "</dt><dd>" + i[1] + "</dd></div>"; }).join("");
  tick();
}
function tick() {
  if (!S) return;
  var q = function (k) { return document.querySelector('[data-tick="' + k + '"]'); };
  var e = q("elapsed"); if (e) e.textContent = dur(elapsedNow());
  var s = q("step"); if (s) { var v = stepTimerNow(); s.textContent = v == null ? "" : "(" + dur(v) + ")"; }
  var a = q("ago"); if (a) a.textContent = agoTxt(agoMin());
  document.querySelectorAll("[data-since]").forEach(function (n) {
    var t = ts(n.getAttribute("data-since"));
    n.textContent = t && g(S, ["run", "state"]) === "running" ? "(" + dur(Math.max(0, (Date.now() - t) / 1000)) + ")" : "";
  });
  document.querySelectorAll("[data-live-step]").forEach(function (n) { var v = stepTimerNow(); if (v != null) n.textContent = dur(v); });
  renderBanners();
}

/* ---------- KPIs ---------- */
function kpi(l, v, s, cls) { return '<div class="kpi ' + (cls || "") + '"><div class="l">' + l + '</div><div class="v">' + v + '</div>' + (s ? '<div class="s">' + s + "</div>" : "") + "</div>"; }
function renderKpis() {
  var t = S.totals || {}, c = S.cost || {}, r = S.rates || {}, bt = t.by_tier || {};
  var h = kpi("Leads found", fmt(t.leads), has(t.candidates) ? fmt(t.candidates) + " candidates, " + fmt(t.excluded) + " excluded" : "");
  h += '<div class="kpi wide"><div class="l">Tiers</div><div class="tiers">' + ["A", "B", "C", "D"].map(function (k) {
    return '<div class="t' + k + '"><span class="dot t' + k + '"></span>' + k + " <b>" + fmt(bt[k]) + "</b></div>";
  }).join("") + "</div></div>";
  var tot = num(c.usd_total), bud = num(c.budget_usd), p = pct(tot, bud);
  h += '<div class="kpi wide"><div class="l">Cost vs budget</div><div class="v">' + usd(tot, 2) + ' <span class="muted" style="font-size:14px">of ' + usd(bud, 0) + "</span></div>" +
    '<div class="meter ' + (p > 90 ? "bad" : p > 75 ? "warn" : "") + '" role="progressbar" aria-label="Budget used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + Math.round(p) + '"><i style="width:' + p.toFixed(1) + '%"></i></div><div class="s">' + p.toFixed(1) + "% used" + (p > 75 ? " (⚠ high)" : "") + "</div></div>";
  h += kpi("Tokens", compact(num(c.tokens_in) + num(c.tokens_out)), "in " + compact(c.tokens_in) + " · out " + compact(c.tokens_out) + (has(c.tokens_cached) ? " · cached " + compact(c.tokens_cached) : ""));
  h += kpi("Web searches", fmt(c.web_searches), has(c.batch_requests) ? fmt(c.batch_requests) + " batch / " + fmt(c.sync_requests) + " sync req." : "");
  h += kpi("$ per lead", has(c.usd_per_lead) ? usd(c.usd_per_lead, 3) : "–", "");
  h += kpi("Leads per hour", has(r.leads_per_hour) ? fmt(r.leads_per_hour, 1) : "–", has(r.usd_per_hour) ? usd(r.usd_per_hour, 2) + " / hour" : "");
  h += kpi("With direct contact", fmt(t.with_direct_contact), has(t.leads) ? pctTxt(t.with_direct_contact, t.leads) + " of leads" : "");
  h += kpi("With website", fmt(t.with_website), has(t.leads) ? pctTxt(t.with_website, t.leads) + " of leads" : "");
  $("kpis").innerHTML = h;
}

/* ---------- progress ---------- */
function renderProgress() {
  var p = S.plan || {}, w = p.waves || [];
  var h = '<div class="overall"><b>' + fmt(p.batches_done) + " / " + fmt(p.batches_total) + '</b><span class="muted">batches done (' + pctTxt(p.batches_done, p.batches_total) + ")</span></div>";
  h += bar("Overall", p.batches_done, p.batches_total, "");
  h += w.map(function (x) {
    return '<div class="wave"><div class="name">' + (x.wave ? "Wave " + esc(x.wave) : "") + '<small>' + esc(x.label || "") + "</small></div><div class=\"bars\">" +
      bar("Batches", x.batches_done, x.batches, fmt(x.batches_done) + " / " + fmt(x.batches)) +
      bar("Cities", x.cities_done, x.cities, fmt(x.cities_done) + " / " + fmt(x.cities)) +
      bar("Population", x.population_done, x.population, compact(x.population_done) + " / " + compact(x.population)) + "</div></div>";
  }).join("");
  $("progress").innerHTML = h;
}
function bar(l, a, b, txt) {
  var p = pct(num(a), num(b));
  return '<div class="bar-row"><span>' + l + '</span><div class="meter" role="progressbar" aria-label="' + esc(l) + ' progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + Math.round(p) + '"><i style="width:' + p.toFixed(1) + '%"></i></div><span>' + (txt ? esc(txt) + " · " : "") + pctTxt(num(a), num(b)) + "</span></div>";
}

/* ---------- stepper ---------- */
function renderStepper() {
  var order = g(S, ["plan", "steps_order"], []), c = g(S, ["run", "current"], {}), key = c.batch;
  var bs = S.batches || [];
  var b = bs.filter(function (x) { return x.key === key; })[0] || bs.filter(function (x) { return x.status === "running"; })[0];
  $("step-batch").textContent = b ? "· " + b.key + (b.cities && b.cities.length ? " (" + b.cities.length + " cities)" : "") : "";
  if (!b || !order.length) { $("stepper").innerHTML = '<li class="empty">No batch is running.</li>'; return; }
  var seen = {};
  $("stepper").innerHTML = order.map(function (n) {
    var k = seen[n] || 0; seen[n] = k + 1;
    var steps = b.steps || {};
    var e = k === 0 ? steps[n] : (steps[n + "_" + (k + 1)] || steps[n + "#" + (k + 1)] || steps[n + (k + 1)]);
    var st = e ? e.status || "pending" : "pending";
    if (!e && b.status === "done") st = "done";
    var isCur = st === "running";
    var d = e && has(e.seconds) ? dur(e.seconds) : "";
    var cnt = e && has(e.count) ? " · " + fmt(e.count) : "";
    var label = n + (k ? " (2)" : "");
    return '<li class="' + esc(st) + '" aria-label="' + esc(label + ": " + st) + '"><span class="ic" aria-hidden="true">' + (STATE_ICON[st] || "○") + '</span><span class="nm">' + esc(label) + '</span><span class="du">' +
      (isCur && stepTimerNow() != null && c.step === n ? '<span data-live-step>' + dur(stepTimerNow()) + "</span>" : esc(d)) + '</span><span class="du" style="font-size:11px">' + esc(cnt.replace(" · ", "")) + "</span></li>";
  }).join("");
}

/* ---------- charts ---------- */
function niceMax(v) { if (v <= 0) return 1; var p = Math.pow(10, Math.floor(Math.log10(v))), f = v / p; return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p; }
function lineChart(el, pts, key, color, isUsd) {
  pts = (pts || []).map(function (p) { return { t: ts(p.t), v: num(p[key]) }; }).filter(function (p) { return p.t != null; });
  if (pts.length < 2) { el.innerHTML = '<p class="empty">Not enough data yet.</p>'; return; }
  var W = 600, H = 220, L = 48, R = 10, T = 10, B = 24;
  var t0 = pts[0].t, t1 = pts[pts.length - 1].t, ymax = niceMax(Math.max.apply(null, pts.map(function (p) { return p.v; })));
  var X = function (t) { return L + (t - t0) / ((t1 - t0) || 1) * (W - L - R); }, Y = function (v) { return T + (1 - v / ymax) * (H - T - B); };
  var s = '<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(key) + ' over time, latest ' + esc(isUsd ? usd(pts[pts.length - 1].v) : fmt(pts[pts.length - 1].v)) + '">';
  for (var i = 0; i <= 4; i++) {
    var v = ymax * i / 4, y = Y(v);
    s += '<line class="grid" x1="' + L + '" x2="' + (W - R) + '" y1="' + y + '" y2="' + y + '"/><text x="' + (L - 6) + '" y="' + (y + 4) + '" text-anchor="end">' + (isUsd ? "$" + compact(v) : compact(v)) + "</text>";
  }
  for (var j = 0; j <= 3; j++) { var tt = t0 + (t1 - t0) * j / 3; s += '<text x="' + X(tt) + '" y="' + (H - 6) + '" text-anchor="' + (j === 0 ? "start" : j === 3 ? "end" : "middle") + '">' + shortDate(tt) + "</text>"; }
  var d = pts.map(function (p, i) { return (i ? "L" : "M") + X(p.t).toFixed(1) + " " + Y(p.v).toFixed(1); }).join("");
  s += '<path d="' + d + 'L' + X(t1).toFixed(1) + " " + Y(0) + "L" + X(t0).toFixed(1) + " " + Y(0) + 'Z" fill="' + color + '" opacity=".12"/>';
  s += '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="2" stroke-linejoin="round"/>';
  s += '<line id="cur" class="axis" y1="' + T + '" y2="' + (H - B) + '" style="display:none"/><circle r="4" fill="' + color + '" style="display:none"/></svg>';
  el.innerHTML = s;
  var svg = el.firstChild, cur = svg.querySelector("#cur"), dot = svg.querySelector("circle");
  svg.addEventListener("pointermove", function (ev) {
    var r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) / r.width * W, best = 0, bd = 1e18;
    pts.forEach(function (p, i) { var dd = Math.abs(X(p.t) - x); if (dd < bd) { bd = dd; best = i; } });
    var p = pts[best];
    cur.setAttribute("x1", X(p.t)); cur.setAttribute("x2", X(p.t)); cur.style.display = ""; dot.setAttribute("cx", X(p.t)); dot.setAttribute("cy", Y(p.v)); dot.style.display = "";
    showTip(ev.clientX, ev.clientY, shortDate(p.t) + "\n" + (isUsd ? usd(p.v) : fmt(p.v)));
  });
  svg.addEventListener("pointerleave", function () { cur.style.display = dot.style.display = "none"; hideTip(); });
}
function showTip(x, y, txt) { var t = $("tip"); t.textContent = txt; t.hidden = false; var w = t.offsetWidth; t.style.left = Math.max(4, Math.min(innerWidth - w - 4, x + 12)) + "px"; t.style.top = (y + 14) + "px"; }
function hideTip() { $("tip").hidden = true; }

function hbars(el, obj, fmtFn, color) {
  var ents = Object.keys(obj || {}).map(function (k) { return [k, num(obj[k])]; }).sort(function (a, b) { return b[1] - a[1]; });
  if (!ents.length) { el.innerHTML = '<p class="empty">No data.</p>'; return; }
  var max = ents[0][1] || 1;
  el.innerHTML = '<div class="hb">' + ents.map(function (e) {
    return '<div class="row"><span class="nm" title="' + esc(e[0]) + '">' + esc(e[0]) + '</span><div class="track" aria-hidden="true"><i style="width:' + pct(e[1], max).toFixed(1) + "%;" + (color ? "background:" + color : "") + '"></i></div><span>' + fmtFn(e[1]) + "</span></div>";
  }).join("") + "</div>";
}
function stacked(el, obj, order, cls) {
  var tot = order.reduce(function (a, k) { return a + num(obj[k]); }, 0);
  if (!tot) { el.innerHTML = '<p class="empty">No data.</p>'; return; }
  el.innerHTML = '<div class="stack" role="img" aria-label="' + esc(order.map(function (k) { return k + " " + fmt(obj[k]); }).join(", ")) + '">' +
    order.map(function (k) { return '<span class="' + (cls ? cls(k) : "") + '" style="width:' + pct(num(obj[k]), tot).toFixed(2) + '%" title="' + esc(k + ": " + fmt(obj[k])) + '"></span>'; }).join("") +
    '</div><div class="legend">' + order.map(function (k) { return '<span><span class="dot ' + (cls ? cls(k) : "") + '"></span>' + esc(k.replace(/_/g, " ")) + " <b>" + fmt(obj[k]) + "</b> (" + pctTxt(num(obj[k]), tot) + ")</span>"; }).join("") + "</div>";
}
function renderCharts() {
  var css = getComputedStyle(document.documentElement);
  var acc = css.getPropertyValue("--accent").trim() || "#2f5fd0", okc = css.getPropertyValue("--tB").trim() || "#168a8a";
  lineChart($("ch-leads"), S.timeline, "leads", acc, false);
  lineChart($("ch-cost"), S.timeline, "usd", okc, true);
  stacked($("ch-tiers"), g(S, ["totals", "by_tier"], {}), ["A", "B", "C", "D"], function (k) { return "t" + k; });
  var bs = g(S, ["totals", "by_status"], {});
  var order = ["not_started", "qualify_done", "deep_done", "failed"].filter(function (k) { return k in bs; });
  Object.keys(bs).forEach(function (k) { if (order.indexOf(k) < 0) order.push(k); });
  stacked($("ch-status"), bs, order, function (k) { return { not_started: "tD", qualify_done: "tC", deep_done: "tB", failed: "tF" }[k] || "tD"; });
  hbars($("ch-step"), g(S, ["cost", "by_step"], {}), function (v) { return usd(v, 2); }, "var(--tA)");
  hbars($("ch-model"), g(S, ["cost", "by_model"], {}), function (v) { return usd(v, 2); }, "var(--tB)");
}

/* ---------- tables ---------- */
var sortB = { k: "key", d: 1 }, sortC = { k: "population", d: -1 }, shown = 50;
function cmp(a, b) { if (typeof a === "string" || typeof b === "string") return String(a == null ? "" : a).localeCompare(String(b == null ? "" : b), "de", { numeric: true }); return num(a) - num(b); }
function thead(cols, st, id) {
  return "<thead><tr>" + cols.map(function (c) {
    var on = st.k === c[0];
    return '<th class="' + (c[2] ? "n" : "") + '"' + (on ? ' aria-sort="' + (st.d > 0 ? "ascending" : "descending") + '"' : "") + '><button type="button" data-t="' + id + '" data-k="' + c[0] + '">' + esc(c[1]) + (on ? (st.d > 0 ? " ▲" : " ▼") : "") + "</button></th>";
  }).join("") + "</tr></thead>";
}
var BCOLS = [["key", "Batch"], ["wave", "Wave", 1], ["cities", "Cities"], ["status", "Status"], ["leads", "Leads", 1], ["cost_usd", "Cost", 1], ["seconds", "Duration", 1]];
function renderBatches() {
  var rows = (S.batches || []).slice();
  rows.sort(function (a, b) {
    var k = sortB.k, va = k === "cities" ? (a.cities || []).length : a[k], vb = k === "cities" ? (b.cities || []).length : b[k];
    return cmp(va, vb) * sortB.d;
  });
  var runKey = g(S, ["run", "current", "batch"]);
  $("tbl-batches").innerHTML = thead(BCOLS, sortB, "b") + "<tbody>" + (rows.map(function (b) {
    var cs = (b.cities || []).join(", "), running = b.status === "running";
    return '<tr class="' + (running ? "running" : "") + '"><td><b>' + esc(b.key) + "</b></td><td class=\"n\">" + esc(b.wave) + '</td><td class="cities" title="' + esc(cs) + '">' + esc(cs || "–") + "</td><td>" + chip(b.status) + '</td><td class="n">' + fmt(b.leads) + '</td><td class="n">' + (has(b.cost_usd) ? usd(b.cost_usd) : "–") + '</td><td class="n">' + (b.seconds ? dur(b.seconds) : "–") + "</td></tr>";
  }).join("") || '<tr><td colspan="7" class="empty">No batches yet.</td></tr>') + "</tbody>";
}
var CCOLS = [["name", "City"], ["state", "State"], ["population", "Population", 1], ["wave", "Wave", 1], ["status", "Status"], ["leads", "Leads", 1], ["A", "A", 1], ["B", "B", 1], ["C", "C", 1], ["D", "D", 1]];
function cityVal(c, k) { return "ABCD".indexOf(k) >= 0 && k.length === 1 ? num(g(c, ["by_tier", k], 0)) : c[k]; }
function filtered() {
  var q = $("q").value.trim().toLowerCase(), fs = $("fstate").value, ft = $("fstatus").value;
  return (S.cities || []).filter(function (c) {
    return (!fs || c.state === fs) && (!ft || (c.status || "pending") === ft) && (!q || (c.name + " " + (c.state || "")).toLowerCase().indexOf(q) >= 0);
  });
}
function renderCities() {
  var all = filtered();
  all.sort(function (a, b) { return cmp(cityVal(a, sortC.k), cityVal(b, sortC.k)) * sortC.d; });
  var rows = all.slice(0, shown);
  $("cities-count").textContent = "· " + fmt(all.length) + " of " + fmt((S.cities || []).length) + " listed";
  $("tbl-cities").innerHTML = thead(CCOLS, sortC, "c") + "<tbody>" + (rows.map(function (c) {
    var t = c.by_tier || {};
    return "<tr><td><b>" + esc(c.name) + "</b></td><td>" + esc(c.state || "–") + '</td><td class="n">' + fmt(c.population) + '</td><td class="n">' + esc(c.wave || "–") + "</td><td>" + chip(c.status) + '</td><td class="n">' + fmt(c.leads) + "</td>" +
      ["A", "B", "C", "D"].map(function (k) { return '<td class="n">' + (has(t[k]) ? fmt(t[k]) : "–") + "</td>"; }).join("") + "</tr>";
  }).join("") || '<tr><td colspan="10" class="empty">No matching cities.</td></tr>') + "</tbody>";
  var more = $("more"); more.hidden = all.length <= shown; more.textContent = "Show more (" + fmt(all.length - shown) + " left)";
}
function renderFilters() {
  var cs = S.cities || [], fs = $("fstate"), ft = $("fstatus"), v1 = fs.value, v2 = ft.value;
  var states = {}, sts = {}; cs.forEach(function (c) { if (c.state) states[c.state] = 1; sts[c.status || "pending"] = 1; });
  fs.innerHTML = '<option value="">All states</option>' + Object.keys(states).sort(function (a, b) { return a.localeCompare(b, "de"); }).map(function (s) { return '<option>' + esc(s) + "</option>"; }).join("");
  ft.innerHTML = '<option value="">Any status</option>' + Object.keys(sts).sort().map(function (s) { return "<option>" + esc(s) + "</option>"; }).join("");
  fs.value = v1; ft.value = v2;
}
function renderStates() {
  var m = {};
  (S.cities || []).forEach(function (c) {
    var k = c.state || "Unknown", o = m[k] || (m[k] = { n: 0, done: 0, leads: 0 });
    o.n++; o.leads += num(c.leads); if (c.status === "done") o.done++;
  });
  var ks = Object.keys(m).sort(function (a, b) { return a.localeCompare(b, "de"); });
  $("states").innerHTML = ks.length ? ks.map(function (k) {
    var o = m[k], p = pct(o.done, o.n);
    return '<button type="button" class="st" data-state="' + esc(k) + '" title="Filter city table"><div class="n">' + esc(k) + '</div><div class="p">' + o.done + " / " + o.n + " cities · " + Math.round(p) + "% · " + fmt(o.leads) + ' leads</div><div class="meter" aria-hidden="true"><i style="width:' + p.toFixed(1) + '%"></i></div></button>';
  }).join("") : '<p class="empty">No city data.</p>';
}

/* ---------- rules & errors ---------- */
function renderRules() {
  var r = S.stop_rules || [];
  $("rules").innerHTML = r.length ? r.map(function (x) {
    var ok = x.ok !== false;
    return '<li class="' + (ok ? "" : "bad") + '"><span class="' + (ok ? "ok" : "no") + '" aria-hidden="true">' + (ok ? "✓" : "✕") + '</span><span>' + esc(x.label || x.key) + '<br><small>' + (ok ? "OK" : "Not OK (rule triggered)") + '</small></span><span>' + esc(fmt(x.value, Number(x.value) % 1 ? 2 : 0)) + ' <small>/ ' + esc(fmt(x.limit, Number(x.limit) % 1 ? 2 : 0)) + "</small></span></li>";
  }).join("") : '<li class="empty">No stop rules reported.</li>';
}
function renderErrors() {
  var e = S.errors || {}, by = e.by_step || {}, rec = e.recent || [];
  var tot = Object.keys(by).reduce(function (a, k) { return a + num(by[k]); }, 0);
  var h = '<h3>By step (' + fmt(tot) + " total)</h3><div id=\"err-by\"></div><h3 style=\"margin-top:14px\">Recent</h3>";
  h += rec.length ? '<div class="tablewrap"><table class="data"><thead><tr><th>When</th><th>Batch</th><th>Step</th><th>Kind</th><th class="n">Count</th></tr></thead><tbody>' + rec.slice(0, 12).map(function (x) {
    var t = ts(x.t);
    return "<tr><td title=\"" + esc(x.t) + '">' + (t ? esc(agoTxt((Date.now() - t) / 60000)) : "–") + "</td><td>" + esc(x.batch) + "</td><td>" + esc(x.step) + "</td><td>" + esc(x.kind) + '</td><td class="n">' + fmt(x.count) + "</td></tr>";
  }).join("") + "</tbody></table></div>" : '<p class="empty">No recent errors.</p>';
  $("errors").innerHTML = h;
  hbars($("err-by"), by, function (v) { return fmt(v); }, "var(--bad)");
}

/* ---------- main render ---------- */
function render() {
  try {
    renderHeader(); renderKpis(); renderProgress(); renderStepper(); renderCharts();
    renderBatches(); renderFilters(); renderStates(); renderCities(); renderRules(); renderErrors();
  } catch (e) { console.error(e); fetchErr = "Render error: " + e.message; }
  renderBanners();
}

document.addEventListener("click", function (ev) {
  var b = ev.target.closest && ev.target.closest("button[data-t]");
  if (b && S) {
    var st = b.dataset.t === "b" ? sortB : sortC, k = b.dataset.k;
    if (st.k === k) st.d = -st.d; else { st.k = k; st.d = /^(key|name|state|status|cities)$/.test(k) ? 1 : -1; }
    if (b.dataset.t === "b") renderBatches(); else renderCities();
    return;
  }
  var s = ev.target.closest && ev.target.closest("button[data-state]");
  if (s) { $("fstate").value = s.dataset.state; shown = 50; renderCities(); $("tbl-cities").scrollIntoView({ behavior: "smooth", block: "start" }); }
});
$("q").addEventListener("input", function () { shown = 50; if (S) renderCities(); });
$("fstate").addEventListener("change", function () { shown = 50; if (S) renderCities(); });
$("fstatus").addEventListener("change", function () { shown = 50; if (S) renderCities(); });
$("more").addEventListener("click", function () { shown += 100; renderCities(); });
if (window.matchMedia) { try { matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () { if (S) renderCharts(); }); } catch (e) {} }

refresh();
setInterval(refresh, REFRESH_MS);
setInterval(tick, 1000);
})();
