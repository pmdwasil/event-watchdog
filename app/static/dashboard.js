/* Event Watchdog dashboard: plain JS, no build step, no external libraries.
   Everything read from the API (service names, log messages) is untrusted, so it is only
   ever inserted with textContent / createTextNode, never parsed as HTML. */
(() => {
  "use strict";

  const API = "/api/v1";
  const REFRESH_MS = 5000;
  const RANGE_WINDOW = { 15: 1, 60: 1, 360: 5, 1440: 15 }; // range minutes -> bucket minutes
  const SERIES_SLOTS = 8; // a 9th service reuses no hue: it shows in the table only
  const KIND_LABEL = { error_rate_spike: "Error-rate spike", latency_spike: "Latency spike", new_signature: "New error signature", behaviour_anomaly: "Behaviour anomaly (ML)" };
  const STATUS_LABEL = { critical: "Critical", degraded: "Degraded", healthy: "Healthy", idle: "No traffic", warning: "Warning", resolved: "Resolved" };
  const STATUS_ICON = { critical: "✕", degraded: "!", warning: "!", healthy: "✓", idle: "–", resolved: "✓" };

  const state = {
    minutes: 60,
    service: "",
    endMode: "auto",      // auto | now | latest
    autoResolved: null,   // what "auto" chose last time: "now" | "latest"
    incFilter: "unresolved",
    paused: false,
    showTable: false,
    colorIndex: new Map(), // service -> palette slot, assigned once (colour follows the entity)
    data: null,
    timer: null,
    inflight: false,
  };

  // ------------------------------------------------------------------ helpers
  const $ = (id) => document.getElementById(id);
  function el(tag, attrs = {}, ...children) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) if (c != null) n.append(c instanceof Node ? c : document.createTextNode(String(c)));
    return n;
  }
  const SVG_NS = "http://www.w3.org/2000/svg";
  function svg(tag, attrs = {}) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v != null) n.setAttribute(k, v);
    return n;
  }
  const fmtInt = (n) => (n == null ? "-" : n >= 10000 ? compact(n) : n.toLocaleString());
  function compact(n) {
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "K";
    return String(n);
  }
  const fmtPct = (r, dp = 1) => (r == null ? "-" : (r * 100).toFixed(r > 0 && r < 0.001 ? 2 : dp) + "%");
  const fmtMs = (v) => (v == null ? "-" : v >= 1000 ? (v / 1000).toFixed(v >= 10000 ? 0 : 1) + "s" : Math.round(v) + "ms");
  const parse = (iso) => (iso ? new Date(iso) : null);
  function fmtTime(d, withDate) {
    if (!d) return "-";
    const sameDay = d.toDateString() === new Date().toDateString();
    const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return withDate || !sameDay ? d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + t : t;
  }
  const fmtClock = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  function seriesColor(service) {
    const slot = state.colorIndex.get(service);
    return slot == null || slot >= SERIES_SLOTS ? null : `var(--series-${slot + 1})`;
  }
  function assignColors(services) {
    // Stable: new services take the next free slot; existing ones never move.
    for (const s of [...services].sort()) if (!state.colorIndex.has(s)) state.colorIndex.set(s, state.colorIndex.size);
  }
  function statusPill(status, label) {
    return el("span", { class: `status ${status}` },
      el("span", { class: "ico", "aria-hidden": "true", text: STATUS_ICON[status] || "" }),
      label || STATUS_LABEL[status] || status);
  }
  function toast(msg) {
    const t = $("toast");
    t.textContent = msg;
    t.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => t.classList.add("hidden"), 3000);
  }
  // Write endpoints need an X-API-Key when the server sets WATCHDOG_API_KEY. The dashboard
  // asks for it on the first 401 and keeps it for this tab only (sessionStorage).
  const KEY_STORE = "watchdog.apiKey";
  async function api(path, params = {}, opts = {}, retried = false) {
    const url = new URL(API + path, location.origin);
    for (const [k, v] of Object.entries(params)) if (v !== "" && v != null) url.searchParams.set(k, v);
    const headers = { "Content-Type": "application/json" };
    const write = opts.method && opts.method !== "GET";
    const key = sessionStorage.getItem(KEY_STORE);
    if (write && key) headers["X-API-Key"] = key;
    const res = await fetch(url, { ...opts, headers });
    const body = await res.json().catch(() => ({}));
    const code = body.error && body.error.code;
    if (write && res.status === 401 && (code === "missing_api_key" || code === "invalid_api_key") && !retried) {
      const entered = window.prompt(code === "invalid_api_key"
        ? "That API key was not accepted. Enter the server's API key (WATCHDOG_API_KEY):"
        : "This server requires an API key for changes. Enter it (WATCHDOG_API_KEY):");
      if (entered) {
        sessionStorage.setItem(KEY_STORE, entered.trim());
        return api(path, params, opts, true);
      }
    }
    if (write && res.status === 401) sessionStorage.removeItem(KEY_STORE);
    if (!res.ok) throw new Error((body.error && body.error.message) || `HTTP ${res.status}`);
    return body;
  }

  // ------------------------------------------------------------------ data
  function rangeParams(until) {
    return { minutes: state.minutes, service: state.service, until: until ? until.toISOString() : null };
  }

  async function chooseEnd() {
    if (state.endMode === "now") return { until: new Date(), mode: "now" };
    const probe = await api("/health/summary", { minutes: state.minutes, service: state.service });
    const latest = parse(probe.latest_log_at);
    const latestEnd = latest ? new Date(Math.floor(latest.getTime() / 60000) * 60000 + 60000) : new Date();
    if (state.endMode === "latest") return { until: latestEnd, mode: "latest", probe };
    // auto: follow "now" while there's traffic in the range, else jump to the latest data
    if (probe.totals.logs > 0 || !latest) return { until: new Date(), mode: "now", probe };
    return { until: latestEnd, mode: "latest" };
  }

  async function refresh() {
    if (state.inflight) return;
    state.inflight = true;
    $("main").classList.add("loading");
    try {
      const { until, mode, probe } = await chooseEnd();
      state.autoResolved = mode;
      const win = RANGE_WINDOW[state.minutes];
      const p = rangeParams(until);
      const summaryP = mode === "now" && probe ? Promise.resolve(probe) : api("/health/summary", p);
      const [summary, trends, incidents, signatures, deliveries] = await Promise.all([
        summaryP,
        api("/health/trends", { ...p, window: win }),
        api("/anomalies", { service: state.service, limit: 100 }), // filtered client-side (Unresolved / All)
        api("/logs/signatures", { service: state.service, since: new Date(until - state.minutes * 60000).toISOString(), limit: 8 }),
        api("/webhooks/deliveries", { limit: 10 }),
      ]);
      state.data = { summary, trends, incidents, signatures, deliveries, until, mode, win };
      render();
      setLive("ok");
    } catch (err) {
      console.error(err);
      setLive("error", err.message);
    } finally {
      state.inflight = false;
      $("main").classList.remove("loading");
    }
  }

  function setLive(kind, msg) {
    const live = $("live");
    live.classList.toggle("paused", state.paused);
    live.classList.toggle("error", kind === "error");
    $("live-text").textContent = kind === "error" ? "Connection problem" : state.paused ? "Paused" : "Live";
    if (kind === "error") $("updated").textContent = msg || "";
    else $("updated").textContent = "Updated " + new Date().toLocaleTimeString();
  }

  // ------------------------------------------------------------------ render
  function render() {
    const { summary, trends, incidents, signatures, deliveries, until, mode, win } = state.data;
    assignColors(summary.services.map((s) => s.service).concat(trends.services.map((s) => s.service)));
    renderServiceOptions(summary.services);
    renderRangeNote(summary, until, mode);
    renderTiles(summary);
    renderServices(summary, trends);
    renderTrends(summary, trends, incidents, win);
    renderIncidents(incidents);
    renderSignatures(signatures);
    renderDeliveries(deliveries);
    focusLinkedIncident();
  }

  function renderServiceOptions(services) {
    const sel = $("service");
    const known = new Set([...sel.options].map((o) => o.value));
    for (const name of services.map((s) => s.service).sort()) {
      if (!known.has(name)) sel.append(el("option", { value: name, text: name }));
    }
  }

  function renderRangeNote(summary, until, mode) {
    const start = parse(summary.start);
    let note = `${fmtTime(start, true)} – ${fmtTime(until, true)}`;
    if (state.endMode === "auto" && mode === "latest") note += " · no recent logs, showing the latest data";
    $("range-note").textContent = note;
  }

  function renderTiles(s) {
    const t = s.totals;
    $("k-rate").textContent = fmtPct(t.error_rate);
    $("k-rate-sub").textContent = `${fmtInt(t.errors)} errors · alert threshold ${fmtPct(s.thresholds.error_rate_threshold, 0)}`;
    $("k-logs").textContent = fmtInt(t.logs);
    const c = s.status_counts;
    $("k-logs-sub").textContent = `${s.services.length} services · ${c.critical} critical, ${c.degraded} degraded`;
    $("k-lat").textContent = t.avg_latency_ms == null ? "-" : `${fmtMs(t.avg_latency_ms)} / ${fmtMs(t.p95_latency_ms)}`;
    $("k-lat-sub").textContent = t.avg_latency_ms == null ? "no response times in range" : "across all services";
    const inc = s.incidents;
    $("k-inc").textContent = fmtInt(inc.open_critical + inc.open_warning);
    $("k-inc-sub").textContent = `${inc.open_critical} critical · ${inc.open_warning} warning`;
    $("k-wh").textContent = fmtInt(s.webhooks.sent);
    $("k-wh-sub").textContent = s.webhooks.failed ? `${s.webhooks.failed} failed` : "sent, none failed";
    $("k-wh-sub").className = "tile-sub" + (s.webhooks.failed ? " bad-text" : "");
  }

  function sparkline(points) {
    const w = 96, h = 22, pad = 2;
    const vals = points.map((p) => p.errors);
    const max = Math.max(1, ...vals);
    const x = (i) => pad + (i * (w - 2 * pad)) / Math.max(1, vals.length - 1);
    const y = (v) => h - pad - (v / max) * (h - 2 * pad);
    const s = svg("svg", { class: "spark", width: w, height: h, viewBox: `0 0 ${w} ${h}`, "aria-hidden": "true" });
    if (!vals.length) return s;
    s.append(svg("path", { d: vals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("") }));
    s.append(svg("circle", { cx: x(vals.length - 1), cy: y(vals[vals.length - 1]), r: 2.5 }));
    return s;
  }

  function renderServices(summary, trends) {
    const body = $("svc-table").tBodies[0];
    body.replaceChildren();
    const byName = new Map(trends.services.map((s) => [s.service, s.points]));
    if (!summary.services.length) {
      body.append(el("tr", {}, el("td", { colspan: 8, class: "empty", text: "No logs yet. Send some to POST /api/v1/logs/ingest or upload a file." })));
      return;
    }
    for (const s of summary.services) {
      const color = seriesColor(s.service);
      const open = s.open_critical + s.open_warning;
      body.append(el("tr", {},
        el("td", { class: "svc" }, color ? el("span", { class: "swatch", style: `background:${color}`, "aria-hidden": "true" }) : null, s.service),
        el("td", {}, statusPill(s.status)),
        el("td", { class: "num", text: fmtInt(s.logs) }),
        el("td", { class: "num", text: s.logs ? fmtPct(s.error_rate) : "-" }),
        el("td", {}, sparkline(byName.get(s.service) || [])),
        el("td", { class: "num", text: fmtMs(s.avg_latency_ms) }),
        el("td", { class: "num", text: fmtMs(s.p95_latency_ms) }),
        el("td", { class: "num", text: open ? `${open} (${s.open_critical} crit)` : "0" }),
      ));
    }
    $("svc-note").textContent = `status: critical = unresolved critical incident; degraded = unresolved warning or ≥${fmtPct(summary.thresholds.degraded_error_rate, 0)} errors`;
  }

  // ------------------------------------------------------------------ line chart
  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
    return 10 * p;
  }

  function lineChart(fig, { times, series, yMax, yFormat, ref, markers }) {
    const plot = fig.querySelector(".plot");
    plot.replaceChildren();
    const W = Math.max(280, plot.clientWidth || 480), H = 230;
    const m = { l: 52, r: 16, t: 14, b: 26 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const n = times.length;
    const x = (i) => m.l + (n <= 1 ? iw / 2 : (i * iw) / (n - 1));
    const y = (v) => m.t + ih - (v / yMax) * ih;
    const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-hidden": "true" });

    // gridlines and y ticks
    // round steps: maxima led by 1, 2.5 or 5 split in 5 (0.2 / 0.5 / 1), led by 2 split in 4 (0.5)
    const lead = yMax / Math.pow(10, Math.floor(Math.log10(yMax) + 1e-9));
    const steps = Math.abs(lead - 2) < 1e-6 ? 4 : 5;
    for (let k = 0; k <= steps; k++) {
      const v = (yMax * k) / steps, yy = y(v);
      root.append(svg("line", { class: k === 0 ? "baseline" : "gridline", x1: m.l, x2: W - m.r, y1: yy, y2: yy }));
      const t = svg("text", { class: "tick", x: m.l - 6, y: yy + 3.5, "text-anchor": "end" });
      t.textContent = yFormat(v);
      root.append(t);
    }
    // x ticks: about 6 labels
    const every = Math.max(1, Math.ceil(n / 6));
    for (let i = 0; i < n; i += every) {
      const t = svg("text", { class: "tick", x: x(i), y: H - 8, "text-anchor": i === 0 ? "start" : "middle" });
      t.textContent = fmtClock(times[i]);
      root.append(t);
    }
    // reference line (alert threshold): over the grid, under the data
    let refLabel = null;
    if (ref && ref.value <= yMax) {
      const yy = y(ref.value);
      root.append(svg("line", { class: "ref", x1: m.l, x2: W - m.r, y1: yy, y2: yy }));
      refLabel = svg("text", { class: "ref-label", x: W - m.r, y: yy - 5, "text-anchor": "end" });
      refLabel.textContent = ref.label; // appended after the data, so lines pass under its halo
    }
    const hasData = series.some((s) => s.values.some((v) => v != null && v > 0));
    // series: 2px lines, gaps where a value is missing
    for (const s of series) {
      let d = "", pen = false;
      s.values.forEach((v, i) => {
        if (v == null) { pen = false; return; }
        d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(Math.min(v, yMax)).toFixed(1)}`;
        pen = true;
      });
      if (d) root.append(svg("path", { class: "series", d, stroke: s.color }));
      // a value with no neighbour on either side draws no line: give it a dot so it is visible
      s.values.forEach((v, i) => {
        if (v == null || s.values[i - 1] != null || s.values[i + 1] != null) return;
        root.append(svg("circle", { class: "dot", cx: x(i), cy: y(Math.min(v, yMax)), r: 4, fill: s.color }));
      });
    }
    if (refLabel) root.append(refLabel);
    // incident markers: ring on the series at the minute the incident started
    const sevOrder = { warning: 0, critical: 1 }; // critical rings drawn last, so they stay on top
    for (const mk of [...markers].sort((a, b) => sevOrder[a.severity] - sevOrder[b.severity])) {
      const s = series.find((q) => q.name === mk.service);
      if (!s) continue;
      const v = s.values[mk.index];
      root.append(svg("circle", { class: `marker ${mk.severity}`, cx: x(mk.index), cy: y(Math.min(v == null ? 0 : v, yMax)), r: 5 }));
    }
    if (!hasData) {
      const t = svg("text", { class: "nodata", x: m.l + iw / 2, y: m.t + ih / 2, "text-anchor": "middle" });
      t.textContent = series.length ? "All zero in this range" : "No data in this range";
      root.append(t);
    }
    // hover / keyboard layer
    const cross = svg("line", { class: "crosshair", y1: m.t, y2: m.t + ih, visibility: "hidden" });
    const dots = series.map((s) => svg("circle", { class: "dot", r: 4, fill: s.color, visibility: "hidden" }));
    root.append(cross, ...dots);
    const hit = svg("rect", { x: m.l - 8, y: m.t, width: iw + 16, height: ih, fill: "transparent" });
    root.append(hit);
    plot.append(root);

    const tip = $("tooltip");
    const show = (i, clientX, clientY) => {
      if (i < 0 || i >= n) return;
      fig._idx = i;
      cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
      series.forEach((s, k) => {
        const v = s.values[i];
        if (v == null) { dots[k].setAttribute("visibility", "hidden"); return; }
        dots[k].setAttribute("cx", x(i)); dots[k].setAttribute("cy", y(Math.min(v, yMax))); dots[k].setAttribute("visibility", "visible");
      });
      tip.replaceChildren(el("div", { class: "tt-head", text: fmtTime(times[i], true) }));
      const rows = series.map((s) => ({ s, v: s.values[i] })).sort((a, b) => (b.v ?? -1) - (a.v ?? -1));
      for (const { s, v } of rows) {
        tip.append(el("div", { class: "tt-row" },
          el("i", { class: "tt-key", style: `background:${s.color}` }),
          el("b", { text: v == null ? "-" : yFormat(v, true) }),
          el("span", { text: s.name })));
      }
      for (const mk of markers.filter((q) => q.index === i)) {
        tip.append(el("div", { class: "tt-inc" }, statusPill(mk.severity), " ", mk.text));
      }
      tip.classList.remove("hidden");
      const r = tip.getBoundingClientRect();
      let left = clientX + 14, top = clientY + 14;
      if (left + r.width > innerWidth - 8) left = clientX - r.width - 14;
      if (top + r.height > innerHeight - 8) top = clientY - r.height - 14;
      tip.style.left = Math.max(8, left) + "px";
      tip.style.top = Math.max(8, top) + "px";
    };
    const hide = () => {
      cross.setAttribute("visibility", "hidden");
      dots.forEach((d) => d.setAttribute("visibility", "hidden"));
      tip.classList.add("hidden");
    };
    const indexAt = (clientX) => {
      const box = root.getBoundingClientRect();
      const px = ((clientX - box.left) / box.width) * W;
      return Math.max(0, Math.min(n - 1, Math.round(((px - m.l) / Math.max(1, iw)) * (n - 1))));
    };
    hit.addEventListener("pointermove", (e) => show(indexAt(e.clientX), e.clientX, e.clientY));
    hit.addEventListener("pointerleave", hide);
    fig.onkeydown = (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      const i = Math.max(0, Math.min(n - 1, (fig._idx ?? n - 1) + (e.key === "ArrowRight" ? 1 : -1)));
      const box = root.getBoundingClientRect();
      show(i, box.left + (x(i) / W) * box.width, box.top + 20);
    };
    fig.onblur = hide;
  }

  function renderTrends(summary, trends, incidents, win) {
    document.querySelectorAll(".win").forEach((w) => (w.textContent = win === 1 ? "minute" : `${win} minutes`));
    const svcs = trends.services.filter((s) => seriesColor(s.service));
    const times = (trends.services[0]?.points || []).map((p) => parse(p.window_start));
    if (!times.length) {
      const start = parse(trends.start);
      const steps = Math.ceil(state.minutes / win);
      for (let i = 0; i < steps; i++) times.push(new Date(start.getTime() + i * win * 60000));
    }
    const indexOf = (iso) => {
      const t = parse(iso).getTime(), first = times[0]?.getTime() ?? 0;
      const i = Math.floor((t - first) / (win * 60000));
      return i >= 0 && i < times.length ? i : -1;
    };
    const markersFor = (kinds) => incidents.items
      .filter((inc) => kinds.includes(inc.kind))
      .map((inc) => ({ index: indexOf(inc.started_at), service: inc.service, severity: inc.severity,
                       text: `#${inc.id} ${KIND_LABEL[inc.kind]}` }))
      .filter((mk) => mk.index >= 0);

    // legend: only for two or more series (one series is named by the chart title)
    const legend = $("legend");
    legend.replaceChildren();
    if (svcs.length >= 2) {
      for (const s of svcs) legend.append(el("span", {}, el("i", { style: `background:${seriesColor(s.service)}` }), s.service));
    }

    const errSeries = svcs.map((s) => ({ name: s.service, color: seriesColor(s.service), values: s.points.map((p) => (p.total ? p.error_rate : null)) }));
    const maxRate = Math.max(0, ...errSeries.flatMap((s) => s.values.filter((v) => v != null)));
    const thr = summary.thresholds.error_rate_threshold;
    const errMax = Math.min(1, niceMax(Math.max(maxRate, maxRate > thr * 0.5 ? thr : 0, 0.01) * 1.1));
    lineChart($("chart-errors"), {
      times, series: errSeries,
      yMax: errMax,
      yFormat: (v, precise) => fmtPct(v, precise || errMax < 0.05 ? 1 : 0),
      ref: { value: thr, label: `Alert threshold ${fmtPct(thr, 0)}` },
      markers: markersFor(["error_rate_spike", "new_signature", "behaviour_anomaly"]),
    });

    const latSeries = svcs.map((s) => ({ name: s.service, color: seriesColor(s.service), values: s.points.map((p) => p.avg_latency_ms) }));
    const maxLat = Math.max(0, ...latSeries.flatMap((s) => s.values.filter((v) => v != null)));
    lineChart($("chart-latency"), {
      times, series: latSeries, yMax: niceMax(Math.max(maxLat, 10) * 1.1), yFormat: (v) => fmtMs(v), ref: null,
      markers: markersFor(["latency_spike"]),
    });

    renderTrendTable(svcs, times);
  }

  function renderTrendTable(svcs, times) {
    const wrap = $("trend-table");
    wrap.replaceChildren();
    const head = el("tr", {}, el("th", { scope: "col", text: "Window" }),
      ...svcs.flatMap((s) => [el("th", { scope: "col", class: "num", text: `${s.service} errors` }), el("th", { scope: "col", class: "num", text: `${s.service} avg latency` })]));
    const rows = times.map((t, i) => el("tr", {}, el("td", { text: fmtTime(t, true) }),
      ...svcs.flatMap((s) => {
        const p = s.points[i] || {};
        return [el("td", { class: "num", text: p.total ? `${fmtPct(p.error_rate)} (${p.errors}/${p.total})` : "-" }), el("td", { class: "num", text: fmtMs(p.avg_latency_ms) })];
      })));
    wrap.append(el("table", { class: "grid" }, el("thead", {}, head), el("tbody", {}, rows)));
  }

  // ------------------------------------------------------------------ incidents
  async function setIncidentStatus(id, status, btn) {
    btn.disabled = true;
    try {
      await api(`/anomalies/${id}`, {}, { method: "PATCH", body: JSON.stringify({ status }) });
      toast(`Incident #${id} ${status}`);
      await refresh();
    } catch (err) {
      toast(`Could not update #${id}: ${err.message}`);
      btn.disabled = false;
    }
  }

  function renderIncidents(incidents) {
    const list = $("incidents");
    list.replaceChildren();
    const items = incidents.items.filter((i) => state.incFilter === "all" || i.status !== "resolved");
    if (!items.length) {
      list.append(el("li", { class: "empty", text: state.incFilter === "all" ? "No incidents yet." : "No unresolved incidents. All clear." }));
      return;
    }
    for (const inc of items) {
      const sevPill = inc.status === "resolved" ? statusPill("resolved", `Resolved (${inc.severity})`) : statusPill(inc.severity === "critical" ? "critical" : "warning", STATUS_LABEL[inc.severity === "critical" ? "critical" : "warning"]);
      const actions = el("span", { class: "inc-actions" });
      const btn = (label, status) => el("button", { type: "button", class: "btn small", text: label, onclick: (e) => setIncidentStatus(inc.id, status, e.currentTarget) });
      if (inc.status === "open") actions.append(btn("Acknowledge", "acknowledged"));
      if (inc.status !== "resolved") actions.append(btn("Resolve", "resolved"));
      else actions.append(btn("Reopen", "open"));
      const alert = inc.notified_at ? el("span", { class: "badge", text: "alert sent" }) : el("span", { class: "badge", text: "no alert sent" });
      const aiOn = state.data && state.data.summary && state.data.summary.features && state.data.summary.features.ai_summary;
      if (aiOn && inc.status !== "resolved") {
        actions.prepend(el("button", { type: "button", class: "btn small", text: inc.ai_summary ? "Re-explain" : "Explain with AI",
          title: "Ask Claude for a probable cause (sends masked error templates and health numbers)",
          onclick: (e) => explainIncident(inc.id, e.currentTarget) }));
      }
      list.append(el("li", { id: `incident-${inc.id}` },
        el("div", { class: "inc-top" }, sevPill, el("span", { class: "inc-svc", text: inc.service }), el("span", { class: "inc-kind", text: KIND_LABEL[inc.kind] || inc.kind }),
           inc.status === "acknowledged" ? el("span", { class: "badge", text: "acknowledged" }) : null, el("span", { class: "inc-id", text: `#${inc.id}` })),
        el("div", { class: "inc-summary", text: inc.summary }),
        aiBlock(inc.ai_summary),
        el("div", { class: "inc-meta" },
          el("span", { text: `started ${fmtTime(parse(inc.started_at), true)}` }),
          el("span", { text: inc.occurrences > 1 ? `${inc.occurrences} minutes, last ${fmtTime(parse(inc.last_seen_at))}` : "1 minute" }),
          alert, actions)));
    }
  }

  function aiBlock(s) {
    if (!s) return null;
    if (s.status !== "ok") return el("div", { class: "ai-box ai-error", text: `AI summary unavailable: ${s.error || "unknown error"}` });
    const box = el("div", { class: "ai-box" },
      el("div", { class: "ai-head" }, el("span", { class: "ai-tag", text: "AI summary" }),
        el("span", { class: "ai-conf", text: `${s.confidence} confidence` })),
      el("div", { class: "ai-cause", text: s.probable_cause }));
    if (s.impact) box.append(el("div", { class: "ai-line" }, el("strong", { text: "Impact: " }), s.impact));
    if (s.evidence && s.evidence.length) box.append(el("ul", { class: "ai-list" }, ...s.evidence.map((x) => el("li", { text: x }))));
    if (s.next_steps && s.next_steps.length) {
      box.append(el("div", { class: "ai-line" }, el("strong", { text: "Next steps" })),
        el("ol", { class: "ai-list" }, ...s.next_steps.map((x) => el("li", { text: x }))));
    }
    box.append(el("div", { class: "ai-foot", text: `${s.model || "Claude"} · may be wrong; check the evidence` }));
    return box;
  }

  async function explainIncident(id, button) {
    button.disabled = true;
    const label = button.textContent;
    button.textContent = "Asking Claude…";
    try {
      await api(`/anomalies/${id}/summarize`, {}, { method: "POST" });
      await refresh();
    } catch (err) {
      button.textContent = label;
      button.disabled = false;
      toast(`Couldn't get an AI summary: ${err.message}`);
    }
  }

  function focusLinkedIncident() {
    const m = location.hash.match(/^#incident-(\d+)$/);
    if (!m || state._focused === m[1]) return;
    const li = $(`incident-${m[1]}`);
    if (!li) {
      if (state.incFilter !== "all") { state.incFilter = "all"; syncSeg("inc-filter", "all"); renderIncidents(state.data.incidents); return focusLinkedIncident(); }
      return;
    }
    state._focused = m[1];
    li.classList.add("flash");
    li.scrollIntoView({ block: "center", behavior: "smooth" });
    setTimeout(() => li.classList.remove("flash"), 4000);
  }

  function renderSignatures(sigs) {
    const ol = $("signatures");
    ol.replaceChildren();
    if (!sigs.length) { ol.append(el("li", { class: "empty", text: "No errors in this range." })); return; }
    for (const s of sigs) {
      ol.append(el("li", {}, el("span", { class: "sig-count", text: `${fmtInt(s.count)}×` }),
        el("div", {}, el("div", { class: "sig-tpl", text: s.template }), el("div", { class: "sig-svc", text: `${s.service} · last ${fmtTime(parse(s.last_seen), true)}` }))));
    }
  }

  function renderDeliveries(page) {
    const body = $("wh-table").tBodies[0];
    body.replaceChildren();
    if (!page.items.length) { body.append(el("tr", {}, el("td", { colspan: 7, class: "empty", text: "No webhook alerts sent yet." }))); return; }
    for (const d of page.items) {
      let target = d.target_url;
      try { const u = new URL(d.target_url); target = u.host + u.pathname + u.search; } catch (_) { /* keep raw */ }
      const result = d.success
        ? el("span", { class: "ok-text" }, "✓ ", `Delivered (${d.status_code})`)
        : el("span", { class: "bad-text", title: d.error || "" }, "✕ ", d.status_code ? `Failed (${d.status_code})` : "Failed (no response)");
      body.append(el("tr", {},
        el("td", { text: fmtTime(parse(d.created_at)) }),
        el("td", { text: d.event }),
        el("td", {}, d.incident_id ? el("a", { href: `#incident-${d.incident_id}`, text: `#${d.incident_id}`, onclick: () => { state._focused = null; } }) : "-"),
        el("td", {}, el("span", { class: "target", title: d.target_url, text: target })),
        el("td", {}, result),
        el("td", { class: "num", text: d.attempts }),
        el("td", { class: "num", text: d.duration_ms == null ? "-" : `${Math.round(d.duration_ms)}ms` })));
    }
  }

  // ------------------------------------------------------------------ controls
  function syncSeg(id, value) {
    for (const b of $(id).querySelectorAll("button")) {
      const on = (b.dataset.min || b.dataset.v) === String(value);
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on);
    }
  }
  function schedule() {
    clearInterval(state.timer);
    if (!state.paused) state.timer = setInterval(refresh, REFRESH_MS);
  }
  function applyTheme(mode) {
    if (mode === "auto") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", mode);
    $("theme").textContent = `Theme: ${mode}`;
    localStorage.setItem("watchdog-theme", mode);
  }

  function init() {
    $("range").addEventListener("click", (e) => {
      const b = e.target.closest("button"); if (!b) return;
      state.minutes = Number(b.dataset.min); syncSeg("range", state.minutes); refresh();
    });
    $("inc-filter").addEventListener("click", (e) => {
      const b = e.target.closest("button"); if (!b) return;
      state.incFilter = b.dataset.v; syncSeg("inc-filter", state.incFilter);
      if (state.data) renderIncidents(state.data.incidents);
    });
    $("service").addEventListener("change", (e) => { state.service = e.target.value; refresh(); });
    $("end").addEventListener("change", (e) => { state.endMode = e.target.value; refresh(); });
    $("pause").addEventListener("click", (e) => {
      state.paused = !state.paused;
      e.currentTarget.textContent = state.paused ? "Resume" : "Pause";
      e.currentTarget.setAttribute("aria-pressed", state.paused);
      setLive("ok"); schedule();
      if (!state.paused) refresh();
    });
    $("table-toggle").addEventListener("click", (e) => {
      state.showTable = !state.showTable;
      $("charts").classList.toggle("hidden", state.showTable);
      $("trend-table").classList.toggle("hidden", !state.showTable);
      e.currentTarget.textContent = state.showTable ? "Show as chart" : "Show as table";
      e.currentTarget.setAttribute("aria-pressed", state.showTable);
    });
    $("wh-test").addEventListener("click", async (e) => {
      const btn = e.currentTarget; btn.disabled = true;
      try {
        const d = await api("/webhooks/test", {}, { method: "POST", body: "{}" });
        toast(d.success ? `Test alert delivered (${d.status_code})` : `Test alert failed: ${d.error}`);
        await refresh();
      } catch (err) { toast(`Test alert failed: ${err.message}`); }
      finally { btn.disabled = false; }
    });
    const themes = ["auto", "light", "dark"];
    $("theme").addEventListener("click", () => {
      const cur = localStorage.getItem("watchdog-theme") || "auto";
      applyTheme(themes[(themes.indexOf(cur) + 1) % themes.length]);
    });
    applyTheme(localStorage.getItem("watchdog-theme") || "auto");
    addEventListener("hashchange", () => { state._focused = null; focusLinkedIncident(); });
    let resizeT;
    addEventListener("resize", () => { clearTimeout(resizeT); resizeT = setTimeout(() => state.data && render(), 150); });
    refresh();
    schedule();
  }

  init();
})();
