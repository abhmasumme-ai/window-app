/* ========= CONFIG & STATE ========= */
const SERVED = location.protocol === "http:" || location.protocol === "https:";
const _urlParams = new URLSearchParams(location.search || "");
const WS_TOKEN = _urlParams.get("token") || "";
const OVERS_OVERRIDE = Number(_urlParams.get("overs")) || 0;

const API_BASE = SERVED ? location.origin : "http://127.0.0.1:5000";
let LOCAL_WS_TOKEN = sessionStorage.getItem("widAppLocalToken") || "";
const buildWsUrl = () => (SERVED
  ? (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws"
  : "ws://127.0.0.1:5000/ws") + ((LOCAL_WS_TOKEN || WS_TOKEN)
    ? `?token=${encodeURIComponent(LOCAL_WS_TOKEN || WS_TOKEN)}`
    : "");
let WS_URL = buildWsUrl();

const TELEGRAM_ID = "@abc_trc123";
const MAX_LOG = 200;
const RECONNECT_MS = 3000;
const RECONNECT_JITTER = 0.6;
const SETTINGS_KEY = "cricketPanelSettings";
const FALLBACK_QUIET_MS = 8000;
const FIXTURE_POLL_MS = 15000;
const BASELINE_RETRY_MS = 3000;
const BASELINE_MAX_TRIES = 5;
const WICKET_HOLD_MS = 700;
const FETCH_TIMEOUT_MS = 10000;
const PING_INTERVAL_MS = 30000;
const SERVER_STATUS_POLL_MS = 3000;
const BROWSER_STATUS_POLL_MS = 1000;
const MAX_CACHED_MATCHES = 100;

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

const EL = {
  score: $("score"), overTxt: $("overTxt"), team: $("team"),
  status: $("status"), toss: $("tossStatus"), target: $("targetStatus"), ball: $("ball"),
  overNo: $("overNo"), overDots: $("overDots"),
  lgR: $("lgR"), lgB: $("lgB"),
  fixture: $("fixture"), terminal: $("terminal"),
};

let eventChart = null;
let chart = null;
let _serverClientLatencyMs = null;

const S = {
  started: false, ws: null, ping: null, reconnect: null,
  prevMs: null, label: "", matchKey: "", active: false, auto: false, idle: true,
  fmt: "", cur: null, isFreeHitNext: false, unk: new Set(),
  oversOverride: OVERS_OVERRIDE,
  pendingKey: "", pendingLabel: "", pendingFmt: "",
};
let matchPairLocked = false;
let verifiedMatchUrl = "";
let lockedSiteMatchKey = "";
let lockedServerMatchKey = "";
let matchTransitionInProgress = false;
let clickerStartsInFlight = 0;

let _evSeq = 0;
let _baselineTimer = null;
let _baselineAbort = null;
let _serverStatusPending = false;
let _browserStatusPending = false;
const _dec = new TextDecoder();

/* ========= Logging ========= */
function log(msg, err) {
  const t = EL.terminal;
  if (!t) return;
  const li = document.createElement("li");
  const time = new Date().toLocaleTimeString();
  if (err) { li.className = "err"; li.textContent = `[${time}] ${msg}`; }
  else li.innerHTML = `[${time}] ${msg}`;
  const atBottom = t.scrollTop + t.clientHeight >= t.scrollHeight - 20;
  t.appendChild(li);
  while (t.children.length > MAX_LOG) t.firstChild.remove();
  if (atBottom) t.scrollTop = t.scrollHeight;
}
function matchLabel() {
  return S.label || "match";
}

/* ========= Authentication ========= */
function authHeaders(headers = {}) {
  if (!LOCAL_WS_TOKEN) return headers;
  return { ...headers, "Authorization": `Bearer ${LOCAL_WS_TOKEN}` };
}

function setAuthenticatedView(authenticated, user = null) {
  const gate = $("authGate");
  const appRoot = $("appRoot");
  if (gate) gate.hidden = authenticated;
  if (appRoot) appRoot.style.display = authenticated ? "" : "none";
  if (!authenticated) {
    LOCAL_WS_TOKEN = "";
    sessionStorage.removeItem("widAppLocalToken");
    WS_URL = buildWsUrl();
    stopAuthenticatedApp();
    stopLiveListener();
    return;
  }

  const username = user?.username || "admin";
  if ($("adminUserName")) $("adminUserName").textContent = username;
  if ($("adminUserRole")) $("adminUserRole").textContent =
    user?.role ? String(user.role).replace(/^./, c => c.toUpper()) : "User";
  if ($("adminUserMeta")) $("adminUserMeta").textContent = user?.email || "Authenticated";
  if ($("adminAvatar")) $("adminAvatar").textContent = username.slice(0, 1).toUpperCase();
}

async function refreshAuthStatus() {
  try {
    const result = await _fetchJson(`${API_BASE}/api/auth/status`);
    if (!result.authenticated) {
      setAuthenticatedView(false);
      return false;
    }
    if (typeof result.local_token === "string" && result.local_token) {
      LOCAL_WS_TOKEN = result.local_token;
      sessionStorage.setItem("widAppLocalToken", LOCAL_WS_TOKEN);
      WS_URL = buildWsUrl();
    }
    setAuthenticatedView(true, result.user);
    return true;
  } catch (error) {
    setAuthenticatedView(false);
    if ($("authErr")) {
      $("authErr").textContent = error.message || "Unable to check login status.";
      $("authErr").hidden = false;
    }
    return false;
  }
}

async function login(identifier, password) {
  const response = await postJson("/api/auth/login", { identifier, password });
  if (response.status !== "ok" || !response.local_token) {
    throw new Error("Login succeeded without a session token.");
  }
  LOCAL_WS_TOKEN = response.local_token;
  sessionStorage.setItem("widAppLocalToken", LOCAL_WS_TOKEN);
  WS_URL = buildWsUrl();
  setAuthenticatedView(true, response.user);
  startAuthenticatedApp();
}

async function logout() {
  try {
    await postJson("/api/auth/logout", {});
  } finally {
    setAuthenticatedView(false);
  }
}

/* ========= Pie chart ========= */
const GREY = "#555";

function setPie(vals, cols) {
  if (!chart) return;
  chart.data.datasets[0].data = vals;
  chart.data.datasets[0].backgroundColor = cols;
  chart.update("none");
}

let _pieData = { r: null, b: null, dirty: false };
let _pieRaf = 0;

function pieOff() {
  _pieData.r = null;
  _pieData.dirty = true;
  if (_pieRaf) { cancelAnimationFrame(_pieRaf); _pieRaf = 0; }
  if (EL.lgR) EL.lgR.textContent = "0ms";
  _pieScheduleRaf();
}

function _pieRenderNow() {
  _pieRaf = 0;
  if (!_pieData.dirty) return;
  if (!chart) return;
  if (document.visibilityState !== "visible") return;
  _pieData.dirty = false;
  const r = Math.max(0, _pieData.r || 0) || 1;
  const b = Math.max(0, _pieData.b || 0) || 1;
  setPie([r, b], [_pieData.r == null ? GREY : "#ff2a2a", _pieData.b == null ? GREY : "#17f0e0"]);
}

function _pieScheduleRaf() {
  if (_pieRaf) return;
  _pieRaf = requestAnimationFrame(_pieRenderNow);
}

function pieOnFast(r) {
  _pieData.r = Math.max(0, r);
  _pieData.dirty = true;
  if (EL.lgR) EL.lgR.textContent = Math.round(_pieData.r) + "ms";
  _pieScheduleRaf();
}

function normalizeLatencyMs(value) {
  if (value == null || value === "") return null;
  const ms = Number(value);
  return Number.isFinite(ms) && ms >= 0 ? ms : null;
}

function updateServerClientLatency(value) {
  _serverClientLatencyMs = normalizeLatencyMs(value);
  _pieData.b = _serverClientLatencyMs;
  if (EL.lgB) EL.lgB.textContent = _serverClientLatencyMs == null ? "--" : `${Math.round(_serverClientLatencyMs)}ms`;
  if (chart) {
    chart.data.datasets[0].data[1] = Math.max(0, _serverClientLatencyMs || 0) || 1;
    chart.data.datasets[0].backgroundColor = [_pieData.r == null ? GREY : "#ff2a2a", _serverClientLatencyMs == null ? GREY : "#17f0e0"];
  }
  if (eventChart) {
    eventChart.data.datasets[0].data[0] = _serverClientLatencyMs;
    eventChart.update("none");
  }
  _pieData.dirty = true;
  _pieScheduleRaf();
  return _serverClientLatencyMs;
}

/* ========= Rings ========= */
const RINGS = [
  {key:"0.5 over", label:"0.5 OVER", color:"#e5102a", hl:"background:#bdbdf0;color:#000"},
  {key:"0.5 under", label:"0.5 UNDER", color:"#bdbdf0", hl:"background:#ff2a2a"},
  {key:"wicket in fall", label:"WICKET", color:"#e5102a", hl:"background:#ff2a2a"},
  {key:"2 run over", label:"2/3 OVER", color:"#e0962c", hl:"background:#17f0e0;color:#000"},
  {key:"4 run over", label:"4/6 OVER", color:"#e020e0", hl:"background:#16f055;color:#000"},
  {key:"batsman under", label:"BATSMAN", color:"#1ee0f5", hl:"background:#2a2af0"}
];
const RING_BASE_STROKE = 16;
const RING_CHART_SIZE = 52;
const RING_ARC_STEP_PERCENT = 100 / 11;
const RING_ARC_FULL_CLICKS = 10;
const ringCharts = new Map();

function ringCutout(strokeWidth) {
  const thickness = strokeWidth * RING_CHART_SIZE / 110;
  return `${Math.max(0, 100 - thickness / (RING_CHART_SIZE / 2) * 100)}%`;
}

function initRings() {
  const container = $("rings");
  if (!container) return;
  ringCharts.forEach(ringChart => ringChart.destroy());
  ringCharts.clear();
  container.innerHTML = "";
  RINGS.forEach(r => {
    const b = document.createElement("button");
    b.type = "button"; b.className = "ring";
    b.dataset.ringKey = r.key;
    b.innerHTML = `${r.label}<span class="ring-chart"><canvas width="${RING_CHART_SIZE}" height="${RING_CHART_SIZE}" role="img" aria-label="${r.label} click count chart"></canvas><span class="ring-count">0</span></span>`;
    b.onclick = () => clickAction(r);
    container.appendChild(b);
    if (window.Chart) {
      const canvas = b.querySelector("canvas");
      const ringChart = new Chart(canvas, {
        type: "doughnut",
        data: {
          labels: [r.label, "Remaining"],
          datasets: [{
            data: [RING_ARC_STEP_PERCENT, 100 - RING_ARC_STEP_PERCENT],
            backgroundColor: [r.color, "rgba(0,0,0,0)"],
            borderColor: ["transparent", "transparent"],
            borderWidth: 0,
            hoverOffset: 0,
          }]
        },
        options: {
          responsive: false,
          animation: false,
          rotation: 180,
          circumference: 360,
          cutout: ringCutout(RING_BASE_STROKE),
          plugins: { legend: { display: false }, tooltip: { enabled: false } }
        }
      });
      ringCharts.set(r.key, ringChart);
    }
  });
}
function updateRingCounts(counts) {
  const container = $("rings");
  if (!container) return;
  container.querySelectorAll(".ring").forEach(button => {
    const rawCount = Number(counts[button.dataset.ringKey]);
    const count = Number.isSafeInteger(rawCount) && rawCount >= 0 ? rawCount : 0;
    const text = button.querySelector(".ring-count");
    const ringChart = ringCharts.get(button.dataset.ringKey);
    if (text) text.textContent = String(count);
    if (ringChart) {
      const arcSteps = Math.min(count, RING_ARC_FULL_CLICKS) + 1;
      const arcPercent = Math.min(100, RING_ARC_STEP_PERCENT * arcSteps);
      ringChart.data.datasets[0].data = [arcPercent, 100 - arcPercent];
      ringChart.options.cutout = ringCutout(RING_BASE_STROKE + 2 * count);
      ringChart.update("none");
    }
  });
}

/* ========= Fetch helpers ========= */
async function _fetchJson(url, opts) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(url, {
      ...(opts || {}),
      headers: authHeaders((opts && opts.headers) || {}),
      signal: ctrl.signal,
    });
    if (!res.ok) {
      if (res.status === 401) setAuthenticatedView(false);
      throw new Error(`HTTP ${res.status}`);
    }
    return await res.json();
  } finally { clearTimeout(timer); }
}
async function postApi(path, body) {
  const t0 = performance.now();
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: authHeaders({"Content-Type": "application/json"}),
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    if (!res.ok) {
      if (res.status === 401) setAuthenticatedView(false);
      throw new Error(`HTTP ${res.status}`);
    }
    return performance.now() - t0;
  } finally { clearTimeout(timer); }
}

/* ★ NEW: postJson helper for clicker control */
async function postJson(path, body, timeoutMs = FETCH_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {}),
      signal: ctrl.signal,
    });
    const j = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401) setAuthenticatedView(false);
      throw new Error(j.detail || j.message || `HTTP ${res.status}`);
    }
    return j;
  } finally { clearTimeout(t); }
}

async function stopAllClickers() {
  const result = await postJson("/api/clicker/stop", {}, 45000);
  if (result.stopped !== "all") throw new Error("Server did not confirm stopping all clickers");
}

async function stopClickersForMatchTransition() {
  if (matchTransitionInProgress) throw new Error("A match transition is already in progress");
  matchTransitionInProgress = true;
  updateMatchLockControls();
  try {
    while (clickerStartsInFlight > 0) {
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    await stopAllClickers();
  } finally {
    matchTransitionInProgress = false;
    updateMatchLockControls();
  }
}

/* ★ NEW: clicker kind map */
const CLICKER_KIND = {
  "Delivery Run Over/Under": "delivery",
  "Wicket in Fall":          "wicket",
  "Batsman Under":           "batsman",
  "Custom Selection":        "custom",
};

function setEventMetrics(res, delivery, batsman, wicket) {
  if (!eventChart) return;
  eventChart.data.datasets[0].data = [res, delivery, batsman, wicket].map(normalizeLatencyMs);
  eventChart.update("none");
}

async function clickAction(r) {
  try {
    await postApi("/api/click", { action: r.key, telegram: TELEGRAM_ID, match: matchLabel() });
    log(`clicked on <span class="hl" style="${r.hl}">${esc(r.key)}</span> on ${esc(matchLabel())}`);
  } catch (e) {
    log(`# ERROR click "${esc(r.key)}" failed: ${esc(e.message)}`, true);
  }
}

let _clickerMetricsPending = false;
let _clickerMetricsFailureLogged = false;
const _clickerTerminals = new Map();
const CLICKER_LABELS = {
  delivery: "Delivery",
  wicket: "Wicket",
  batsman: "Batsman",
  custom: "Custom",
};

function createClickerTerminal(kind, pid, container) {
  const pane = document.createElement("section");
  pane.className = "terminal-pane";
  pane.dataset.kind = kind;

  const title = document.createElement("div");
  title.className = "terminal-pane-title";
  const label = document.createElement("span");
  label.textContent = `${CLICKER_LABELS[kind] || kind} ${matchLabel()}`;

  const clearButton = document.createElement("button");
  clearButton.type = "button";
  clearButton.className = "terminal-clear-btn";
  clearButton.textContent = "Clear";

  const output = document.createElement("ul");
  output.className = "terminal clicker-terminal";
  output.setAttribute("aria-label", `${CLICKER_LABELS[kind] || kind} clicker output`);
  title.append(label, clearButton);
  pane.append(title, output);
  container.appendChild(pane);
  const terminal = { pid, pane, output, lastSeq: 0 };
  clearButton.addEventListener("click", () => output.replaceChildren());
  return terminal;
}

function renderClickerTerminals(clickers) {
  const container = $("terminalPanes");
  if (!container) return;

  const running = Object.entries(clickers).filter(([, state]) => state?.running);
  container.dataset.clickerCount = String(running.length);
  const clearButton = $("clearTerminal");
  if (clearButton) clearButton.hidden = running.length > 0;
  const runningKinds = new Set(running.map(([kind]) => kind));
  for (const [kind, terminal] of _clickerTerminals) {
    if (!runningKinds.has(kind)) {
      terminal.pane.remove();
      _clickerTerminals.delete(kind);
    }
  }

  running.forEach(([kind, state]) => {
    const pid = String(state.pid || "");
    let terminal = _clickerTerminals.get(kind);
    if (!terminal || terminal.pid !== pid) {
      if (terminal) terminal.pane.remove();
      terminal = createClickerTerminal(kind, pid, container);
      _clickerTerminals.set(kind, terminal);
    }

    const atBottom = terminal.output.scrollTop + terminal.output.clientHeight
      >= terminal.output.scrollHeight - 20;
    let lastSeq = terminal.lastSeq;
    (Array.isArray(state.output) ? state.output : []).forEach(entry => {
      const seq = Number(entry.seq) || 0;
      if (seq <= terminal.lastSeq) return;
      const line = document.createElement("li");
      line.textContent = String(entry.text || "");
      terminal.output.appendChild(line);
      lastSeq = Math.max(lastSeq, seq);
    });
    terminal.lastSeq = lastSeq;
    while (terminal.output.children.length > MAX_LOG) terminal.output.firstChild.remove();
    if (atBottom) terminal.output.scrollTop = terminal.output.scrollHeight;
  });
}

function renderEngineClickerState(clickers) {
  document.querySelectorAll(".engine-radio[data-kind]").forEach(button => {
    button.classList.toggle("running", Boolean(clickers[button.dataset.kind]?.running));
  });
}

function setPillState(pill, stateClass, title) {
  if (!pill) return;
  pill.classList.remove("pill-online", "pill-warning", "pill-offline", "pill-cyan");
  pill.classList.add(stateClass);
  pill.title = title;
}

function updateEnginePill(clickers) {
  const activeCount = ["delivery", "wicket", "batsman"]
    .filter(kind => clickers[kind]?.running).length;
  const stateClass = activeCount === 1 ? "pill-cyan"
    : activeCount === 2 ? "pill-warning"
      : activeCount === 3 ? "pill-online" : "pill-offline";
  setPillState($("pillEngine"), stateClass, `Engine: ${activeCount} of 3 clickers active`);
}

function updateGuardPill(guard, proxy) {
  const limit = Number(guard.max_bets_per_match) || 0;
  if (guard.limit_reached) {
    const limitState = Number(guard.used) > limit ? "exceeded" : "reached";
    setPillState(
      $("pillGuard"),
      "pill-warning",
      `WARNING: Match click limit ${limitState} (${guard.used}/${limit}); guard is monitoring only and does not block clicks`,
    );
  } else if (guard.indicator === "proxy" && proxy.enabled) {
    setPillState($("pillGuard"), "pill-warning", "Clicker-only proxy active; proxy was applied last");
  } else if (limit > 0) {
    setPillState($("pillGuard"), "pill-online", `Bet limit monitor active (warning-only): ${limit} clicks per match`);
  } else if (proxy.enabled) {
    setPillState($("pillGuard"), "pill-warning", "Clicker-only proxy active; bet limit disabled");
  } else {
    setPillState($("pillGuard"), "pill-offline", "Bet limit warning disabled and clicker proxy inactive");
  }
}

function setSettingsStatus(element, message, state = "") {
  if (!element) return;
  element.textContent = message;
  element.classList.toggle("success", state === "success");
  element.classList.toggle("warning", state === "warning");
  element.classList.toggle("error", state === "error");
}

function updateGuardLimitWarning(guard) {
  const status = $("guardSettingsStatus");
  if (!status) return;
  const reached = guard.limit_reached === true;
  const wasReached = status.dataset.limitReached === "true";
  status.dataset.limitReached = String(reached);
  if (reached) {
    const limitState = Number(guard.used) > Number(guard.max_bets_per_match)
      ? "exceeded"
      : "reached";
    setSettingsStatus(
      status,
      `WARNING: Combined clicker total ${limitState} the match limit (${guard.used}/${guard.max_bets_per_match}). Guard is monitoring only; clicks are not blocked.`,
      "warning",
    );
  } else if (wasReached) {
    const limit = Number(guard.max_bets_per_match) || 0;
    setSettingsStatus(
      status,
      limit > 0 ? `Warning-only monitor set to ${limit} clicks per match.` : "Bet limit warning disabled (0).",
      limit > 0 ? "success" : "",
    );
  }
}

async function refreshClickerMetrics() {
  if (_clickerMetricsPending) return;
  _clickerMetricsPending = true;
  try {
    const matchKey = ($("entityKey")?.value || "").trim();
    const matchQuery = matchKey ? `?match_key=${encodeURIComponent(matchKey)}` : "";
    const data = await _fetchJson(`${API_BASE}/api/clicker/status${matchQuery}`);
    const clickers = data.clickers || {};
    renderClickerTerminals(clickers);
    renderEngineClickerState(clickers);
    updateEnginePill(clickers);
    const guard = data.guard || {};
    const proxy = data.proxy || {};
    updateGuardPill(guard, proxy);
    updateGuardLimitWarning(guard);
    const guardInput = $("guardMaxBetsInput");
    if (guardInput && guardInput.dataset.loaded !== "true"
      && document.activeElement !== guardInput && !guardInput.value) {
      guardInput.value = String(Number(guard.max_bets_per_match) || 0);
      guardInput.dataset.loaded = "true";
    }
    const proxyStatus = $("proxyStatus");
    if (proxyStatus && proxyStatus.dataset.loaded !== "true") {
      setSettingsStatus(proxyStatus, proxy.enabled ? "Proxy active for clickers" : "No proxy active");
      proxyStatus.dataset.loaded = "true";
    }
    const metrics = data.metrics || {};
    updateRingCounts(data.ring_counts || {});
    const delivery = metrics.delivery || {};
    const wicket = metrics.wicket || {};
    const batsman = metrics.batsman || {};
    if ($("deliveryRun")) $("deliveryRun").textContent = delivery.last_run || "--";
    if ($("wicketClicks")) $("wicketClicks").textContent = String(wicket.clicks || 0);
    if ($("batsmanClicks")) $("batsmanClicks").textContent = String(batsman.clicks || 0);
    setEventMetrics(_serverClientLatencyMs, delivery.last_duration_ms, batsman.last_duration_ms, wicket.last_duration_ms);
    _clickerMetricsFailureLogged = false;
  } catch (e) {
    if (!_clickerMetricsFailureLogged) {
      log(`# Clicker metrics unavailable: ${esc(e.message)}`, true);
      _clickerMetricsFailureLogged = true;
    }
  } finally {
    _clickerMetricsPending = false;
  }
}

/* ========= Fixtures ========= */
let _warnedEmpty = false;
let _lastFixtureKeys = "";

async function loadFixtures(quiet, forceRender) {
  try {
    const result = await _fetchJson(`${API_BASE}/api/matches`);
    let matches = [];
    if (result.data && result.data.matches) matches = result.data.matches;
    else if (result.matches) matches = result.matches;
    else if (Array.isArray(result)) matches = result;
    else if (result.data && Array.isArray(result.data)) matches = result.data;

    if (matches.length > 0) {
      const keys = matches.map(m => String(m.key || m.id || "")).join(",");
      if (forceRender || keys !== _lastFixtureKeys) {
        renderMatches(matches);
        _lastFixtureKeys = keys;
        if (!quiet) log(`Loaded ${matches.length} matches into fixtures.`);
      }
      _warnedEmpty = false;
      _evictMatchCaches(matches);
    } else if (!_warnedEmpty) {
      _warnedEmpty = true;
      log("# Fixture empty: no data from push/REST yet");
    }
  } catch (err) {
    log(`# Error fetching fixtures: ${esc(err.message)}`, true);
  }
}

function _evictMatchCaches(matches) {
  const keep = new Set(matches.map(m => String(m.key || m.id || "")));
  keep.add(S.matchKey);
  keep.add(S.pendingKey);
  [MS, TEAMS, STATUS, START].forEach(store => {
    Object.keys(store).forEach(k => { if (!keep.has(k)) delete store[k]; });
  });
  if (Object.keys(MS).length > MAX_CACHED_MATCHES) {
    Object.keys(MS).forEach(k => { if (k !== S.matchKey && k !== S.pendingKey) delete MS[k]; });
  }
}

function renderMatches(matches) {
  const tbody = EL.fixture;
  if (!tbody) return;
  const order = { started: 0, not_started: 1, completed: 2, cancelled: 3 };
  matches = [...matches].sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9));
  const scrollTop = tbody.parentElement ? tbody.parentElement.scrollTop : 0;

  let html = "";
  matches.forEach(m => {
    const matchId = String(m.key || m.id || "N/A");
    TEAMS[matchId] = { a: m.teams?.a?.name, b: m.teams?.b?.name };
    const title = m.title || m.name ||
      `${m.teams?.a?.name || "Team 1"} vs ${m.teams?.b?.name || "Team 2"}`;
    const format = String(m.format || m.type || "-").toUpperCase();
    const status = String(m.status || "not_started").toLowerCase();
    STATUS[matchId] = status;
    if (m.start_at) START[matchId] = m.start_at;
    const [stTxt, stCol] = statusView(status);
    const isActive = S.matchKey === matchId || S.pendingKey === matchId;
    const isCurrentMatch = S.active && S.matchKey === matchId;
    const buttonHidden = S.pendingKey !== matchId && S.matchKey !== matchId;
    const rowStyle = isActive ? "cursor:pointer;background:rgba(23,240,224,.08)" : "cursor:pointer";

    html += `<tr style="${rowStyle}" data-key="${esc(matchId)}" data-title="${esc(title)}" data-type="${esc(format)}" data-status="${esc(status)}">
      <td><code>${esc(matchId)}</code></td>
      <td><strong>${esc(title)}</strong><button type="button" class="fixture-active-btn${isCurrentMatch ? " on" : ""}" data-key="${esc(matchId)}" aria-pressed="${isCurrentMatch}"${buttonHidden ? " hidden" : ""}>${isCurrentMatch ? "ACTIVE MATCH" : "ACTIVE"}</button></td>
      <td>${esc(format)}</td>
      <td><span style="color:${stCol}">${esc(stTxt)}</span></td>
    </tr>`;
  });
  tbody.innerHTML = html;
  if (tbody.parentElement) tbody.parentElement.scrollTop = scrollTop;

  tbody.querySelectorAll("tr").forEach(tr =>
    tr.addEventListener("click", () => selectMatch(tr.dataset.key, tr.dataset.title, tr.dataset.type))
  );
  tbody.querySelectorAll(".fixture-active-btn").forEach(button =>
    button.addEventListener("click", event => {
      event.stopPropagation();
      const row = button.closest("tr");
      if (!row) return;
      selectMatch(row.dataset.key, row.dataset.title, row.dataset.type);
      activateMatch();
    })
  );
}

function highlightFixtureRow(key) {
  document.querySelectorAll("#fixture tr").forEach(tr => {
    if (tr.dataset.key === key) tr.style.background = "rgba(23,240,224,.08)";
    else if (tr.style.background && tr.style.background.includes("rgba(23,240,224")) tr.style.background = "";
    const button = tr.querySelector(".fixture-active-btn");
    if (button) button.hidden = tr.dataset.key !== key;
  });
}

function extractSiteMatchKey(rawUrl) {
  const url = new URL(rawUrl);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("Use an http or https match URL.");
  }
  const segments = url.pathname.split("/").filter(Boolean);
  const lastSegment = decodeURIComponent(segments[segments.length - 1] || "");
  const match = lastSegment.match(/^(\d+)(?:-|$)/);
  if (!match) throw new Error("Could not find a numeric match ID at the end of the URL.");
  return match[1];
}

function updateMatchLockControls() {
  const lockButton = $("lockBtn");

  if (lockButton) {
    lockButton.disabled = matchTransitionInProgress;
    lockButton.classList.toggle("locked", matchPairLocked);
    lockButton.classList.toggle("unlocked", !matchPairLocked);
    lockButton.setAttribute("aria-pressed", String(matchPairLocked));
    lockButton.innerHTML = matchPairLocked
      ? '<i class="fa-solid fa-lock"></i> UNLOCK'
      : '<i class="fa-solid fa-lock-open"></i> LOCK';
  }
  if ($("matchUrl")) $("matchUrl").disabled = matchPairLocked || matchTransitionInProgress;
  if ($("verifyBtn")) $("verifyBtn").disabled = matchPairLocked || matchTransitionInProgress;
}

function setMatchPairLocked(locked) {
  matchPairLocked = locked;
  lockedSiteMatchKey = locked ? ($("matchKey")?.value || "").trim() : "";
  lockedServerMatchKey = locked ? ($("entityKey")?.value || "").trim() : "";
  updateMatchLockControls();
}

async function unlockMatchPair() {
  const wasLocked = matchPairLocked;
  await stopClickersForMatchTransition();
  if (!wasLocked) return;
  setMatchPairLocked(false);
  log("# All clickers stopped; match keys unlocked.");
}

async function verifyMatchUrl() {
  const urlInput = $("matchUrl");
  const keyInput = $("matchKey");
  const error = $("errMatchUrl");
  if (!urlInput || !keyInput) return;
  if (matchPairLocked) {
    log("# Unlock the match keys before verifying another URL.", true);
    return;
  }
  if (matchTransitionInProgress) {
    log("# Wait for the current match transition to finish.", true);
    return;
  }

  const rawUrl = urlInput.value.trim();
  urlInput.classList.remove("need");
  if (error) error.hidden = true;

  let newKey;
  try {
    if (!rawUrl) throw new Error("Enter the match URL first.");
    newKey = extractSiteMatchKey(rawUrl);
  } catch (e) {
    updateMatchLockControls();
    if (error) {
      error.textContent = e.message;
      error.hidden = false;
    }
    urlInput.classList.add("need");
    log(`# Match URL verification failed: ${esc(e.message)}`, true);
    return;
  }

  if (newKey !== keyInput.value.trim()) {
    try {
      await stopClickersForMatchTransition();
    } catch (e) {
      updateMatchLockControls();
      if (error) {
        error.textContent = `Could not stop clickers before changing the match ID: ${e.message}`;
        error.hidden = false;
      }
      urlInput.classList.add("need");
      log(`# Match ID change failed: ${esc(e.message)}`, true);
      return;
    }
  }

  keyInput.value = newKey;
  verifiedMatchUrl = rawUrl;
  if ($("errMatchKey")) $("errMatchKey").hidden = true;
  setMatchPairLocked(false);
  log(`Verified SITE MATCH KEY: ${esc(keyInput.value)}`);
}

/* ========= Viewport blank state ========= */
function blankViewport() {
  if (EL.score) EL.score.textContent = "--";
  if (EL.overTxt) EL.overTxt.textContent = "-- OVER";
  if (EL.team) EL.team.textContent = "--";
  if ($("matchTeams")) $("matchTeams").textContent = "-- vs --";
  if (EL.status) EL.status.textContent = "Click ACTIVE to load";
  if (EL.toss) { EL.toss.textContent = ""; EL.toss.hidden = true; }
  if (EL.target) { EL.target.textContent = ""; EL.target.hidden = true; }
  if (EL.overNo) EL.overNo.textContent = "-- OVER";
  if (EL.overDots) { EL.overDots.dataset.h = ""; EL.overDots.innerHTML = ""; }
  paintBall({ text: "--", kind: "msg" });
}

/* ========= Match selection / activation ========= */
function selectMatch(key, title, type) {
  if (matchTransitionInProgress) {
    log("# Wait for the current match transition to finish.", true);
    return;
  }
  const currentServerKey = $("entityKey")?.value || "";
  if (matchPairLocked && String(key) !== currentServerKey) {
    log("# Unlock the match keys before selecting another server match.", true);
    return;
  }
  if (String(key) !== currentServerKey) setMatchPairLocked(false);

  S.pendingKey = key;
  S.pendingLabel = title;
  S.pendingFmt = type || "";

  if ($("entityKey")) $("entityKey").value = key;
  if ($("type")) $("type").value = type || "";
  if ($("errEntityKey")) $("errEntityKey").hidden = true;
  updateMatchLockControls();

  if (S.matchKey === key && S.active) {
    log(`Selected: ${esc(title)} (already active)`);
    highlightFixtureRow(key);
    return;
  }

  S.matchKey = "";
  S.label = "";
  S.fmt = "";
  S.active = false;
  setActive(false);
  sendWatch();
  resetBall();
  blankViewport();

  log(`Selected: ${esc(title)} — click ACTIVE to load`);
  highlightFixtureRow(key);
}

function activateMatch() {
  if (matchTransitionInProgress) {
    log("# Wait for the current match transition to finish.", true);
    return;
  }
  if (!S.pendingKey) {
    log("# Select a match from Fixture first", true);
    return;
  }
  if (matchPairLocked && S.pendingKey !== lockedServerMatchKey) {
    log("# Activate the locked server match before starting its pipeline.", true);
    return;
  }
  if (S.active && S.matchKey === S.pendingKey) {
    log("# Already active for this match");
    return;
  }

  S.matchKey = S.pendingKey;
  S.label = S.pendingLabel;
  S.fmt = S.pendingFmt;

  const st = ms(S.matchKey);
  st.dots = []; st.dotsOver = null; st.order = null; st.seen.clear();
  st.objTs = 0; st.lastCommId = null; st.evAt = 0;
  st.has = false; st.runs = 0; st.wk = 0; st.ov = "0.0"; st.bat = null;
  st.target = 0;
  st.result = ""; st.toss = ""; st.brk = ""; st.sum = [];
  st.day = null; st.session = null; st.dayLine = ""; st.rawState = ""; st.maxOv = 0;
  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
  S.isFreeHitNext = false;

  if ($("matchTeams")) $("matchTeams").textContent = S.label;

  resetBall();
  startAll();
  setActive(true);
  resetViewport();
  showStatus(S.matchKey);
  sendWatch();
  renderLive(S.matchKey);
  fetchBaseline(S.matchKey, 0);
  log(`Activated: ${esc(S.label)}`);
}

/* ========= WebSocket ========= */
function sendWatch() {
  if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send("watch:" + (S.matchKey || ""));
}

function _handleRawMessage(raw) {
  if (raw === "pong") return;
  const receivedAt = Date.now();
  let m;
  try { m = JSON.parse(raw); }
  catch { log("# Data parse error", true); return; }

  if (m.t === "reset") {
    log(`# reset ${esc(String(m.from || ""))} -> ${esc(String(m.to || ""))}`);
    return;
  }
  if (S.matchKey && m.id && String(m.id) !== S.matchKey) return;

  updateViewport(m);
  if (typeof m._server_ts === "number" && Number.isFinite(m._server_ts)) {
    const delay = Math.max(1, Math.round(receivedAt - m._server_ts));
    updateServerClientLatency(delay);
    if (typeof m._lag_ms === "number") {
      pieOnFast(m._lag_ms);
    }
  }
}

function startLiveListener() {
  if (S.ws) { S.ws.onclose = null; try { S.ws.close(); } catch (e) {} }
  clearInterval(S.ping);
  clearTimeout(S.reconnect);
  setWsStatus(false);

  S.ws = new WebSocket(WS_URL);
  S.ws.binaryType = "arraybuffer";

  S.ws.onopen = () => {
    setWsStatus(true);
    log("# WebSocket connected.");
    clearInterval(S.ping);
    S.ping = setInterval(() => {
      if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send("ping");
    }, PING_INTERVAL_MS);
    sendWatch();
  };

  S.ws.onmessage = (event) => {
    const d = event.data;
    if (typeof d === "string") { _handleRawMessage(d); return; }
    if (d instanceof ArrayBuffer) {
      try { _handleRawMessage(_dec.decode(d)); }
      catch { log("# binary decode error", true); }
      return;
    }
    if (d instanceof Blob) {
      d.text().then(_handleRawMessage).catch(() => log("# blob decode error", true));
      return;
    }
  };

  S.ws.onerror = () => {
    setWsStatus(false);
    log("# WebSocket Error", true);
  };
  S.ws.onclose = () => {
    setWsStatus(false);
    clearInterval(S.ping);
    log("# WebSocket Disconnected");
    if (S.started) {
      const jitter = RECONNECT_MS * (0.7 + Math.random() * RECONNECT_JITTER);
      S.reconnect = setTimeout(startLiveListener, jitter);
    }
  };
}

function stopLiveListener() {
  clearInterval(S.ping);
  clearTimeout(S.reconnect);
  setWsStatus(false);
  if (S.ws) {
    S.ws.onclose = null;
    try { S.ws.close(); } catch (e) {}
    S.ws = null;
    log("# Live Listener Stopped.");
  }
}

function setWsStatus(connected) {
  const badge = $("pillWs");
  if (!badge) return;
  badge.classList.toggle("pill-online", connected);
  badge.classList.toggle("pill-warning", !connected);
  badge.classList.remove("pill-offline");
  badge.title = connected ? "WebSocket connected" : "WebSocket disconnected";
}

function setServerStatus(connected, detail = "") {
  const status = $("entityStatus");
  if (!status) return;
  status.classList.toggle("status-connected", connected);
  status.classList.toggle("status-disconnected", !connected);
  status.textContent = connected ? "● Connected" : "○ Disconnected";
  status.title = detail || (connected ? "Relay server connected" : "Relay server disconnected");
}

async function refreshServerStatus() {
  if (_serverStatusPending) return;
  _serverStatusPending = true;
  try {
    const result = await _fetchJson(`${API_BASE}/api/relay/status`);
    setServerStatus(result.connected === true);
  } catch (e) {
    setServerStatus(false, `Relay status unavailable: ${e.message}`);
  } finally {
    _serverStatusPending = false;
  }
}

function setBrowserStatus(running, detail = "") {
  const badge = $("pillBrowser");
  if (!badge) return;
  badge.classList.toggle("pill-online", running);
  badge.classList.toggle("pill-offline", !running);
  badge.title = detail || (running ? "Browser is open" : "Browser is closed");
  $("submitSiteBtn")?.classList.toggle("launched", running);
}

async function refreshBrowserStatus() {
  if (_browserStatusPending) return;
  _browserStatusPending = true;
  try {
    const result = await _fetchJson(`${API_BASE}/api/browser/status`);
    setBrowserStatus(result.running === true);
  } catch (e) {
    setBrowserStatus(false, `Browser status unavailable: ${e.message}`);
  } finally {
    _browserStatusPending = false;
  }
}

async function launchSite() {
  const input = $("site");
  const error = $("errSite");
  const button = $("submitSiteBtn");
  const timeoutMs = 45000;
  const value = (input?.value || "").trim();
  if (error) {
    error.hidden = true;
    error.textContent = "";
  }

  let url;
  try {
    if (!value) throw new Error("Enter the website URL first.");
    const parsed = new URL(value);
    if (!["http:", "https:"].includes(parsed.protocol) || !parsed.hostname) {
      throw new Error("Website URL must start with http:// or https://");
    }
    url = parsed.href;
  } catch (e) {
    if (error) {
      error.textContent = e.message;
      error.hidden = false;
    }
    return;
  }

  if (button) button.disabled = true;
  try {
    await postJson("/api/browser/launch", { url }, timeoutMs);
    setBrowserStatus(true);
    log(`# Browser launched for ${esc(new URL(url).hostname)}; old browser page and clickers replaced.`);
  } catch (e) {
    refreshBrowserStatus();
    if (error) {
      error.textContent = e.message;
      error.hidden = false;
    }
    log(`# Browser launch failed: ${esc(e.message)}`, true);
  } finally {
    if (button) button.disabled = false;
  }
}

/* ========= Per-match state ========= */
const TEAMS = {};
const MS = {};
function ms(key) {
  return (MS[key] ||= {
    runs: 0, wk: 0, ov: "0.0", bat: null, target: 0,
    seen: new Set(), has: false, lastBallAt: 0, evAt: 0, objTs: 0, lastCommId: null,
    phase: "cold",
    cur: null, curOv: null, curBall: null,
    timers: [], overNo: 0, dots: [], dotsOver: null, order: null,
    toss: "", result: "", sum: [], brk: "",
    day: null, session: null, dayLine: "", rawState: "", maxOv: 0,
    _dismissTimer: null,
  });
}

const BREAKS = [
  { re: /innings break/, label: "INNINGS BREAK" },
  { re: /lunch/,         label: "LUNCH BREAK" },
  { re: /\btea\b/,       label: "TEA BREAK" },
  { re: /dinner/,        label: "DINNER BREAK" },
  { re: /drink/,         label: "DRINKS BREAK" },
  { re: /stump/,         label: null },
  { re: /time ?out|strategic/, label: "TIME OUT", skipTest: true },
  { re: /\brain\b/,      label: "RAIN DELAY" },
  { re: /bad ?light/,    label: "BAD LIGHT" },
  { re: /delay|interrupt|suspend/, label: "PLAY DELAYED" }
];
const isTest = () => /test|first[\s-]?class/i.test(S.fmt || "");

function breakLabel(txt, st) {
  for (const b of BREAKS) {
    if (!b.re.test(txt)) continue;
    if (b.skipTest && isTest()) continue;
    return b.label ?? (st.day !== null ? `Day ${st.day}: Stumps` : "STUMPS");
  }
  return "";
}

function applyPlayState(m, key) {
  const st = ms(key);
  const dayN = Number(m.day);
  if (dayN > 0) st.day = dayN;
  const sesN = Number(m.session);
  if (sesN > 0) st.session = sesN;
  if (st.day !== null) st.dayLine = `Day ${st.day}${st.session === null ? "" : ` · Session ${st.session}`}`;

  const sig = String(m.game || "");
  if (!sig) return;
  if (sig !== st.rawState) { st.rawState = sig; log(`# play state: ${esc(sig)}`); }
  const brk = breakLabel(sig.toLowerCase().replace(/[_-]+/g, " "), st);
  st.brk = (brk && Date.now() - st.lastBallAt < 10000) ? "" : brk;
}

function normOv(ov) {
  const [o, b] = String(ov).split(".");
  const oi = parseInt(o, 10) || 0, bi = parseInt(b, 10) || 0;
  return bi >= 6 ? `${oi + 1}.0` : `${oi}.${bi}`;
}
const fmtOvers = ov => normOv(ov);
const ovVal = ov => {
  const [o, b] = String(ov).split(".");
  return (parseInt(o, 10) || 0) * 6 + (parseInt(b, 10) || 0);
};

function showStatus(key) {
  if (key !== S.matchKey) return;
  const st = ms(key);
  const el = EL.status;
  const secondOrLaterInnings = st.order != null && st.order > 1;
  if (EL.toss) {
    EL.toss.hidden = !secondOrLaterInnings || !st.toss;
    EL.toss.textContent = secondOrLaterInnings ? st.toss : "";
  }
  if (EL.target) {
    const showTarget = secondOrLaterInnings && st.target > 0;
    EL.target.hidden = !showTarget;
    EL.target.textContent = showTarget ? `Target ${st.target}` : "";
  }
  if (el) {
    const lines = [];
    if (st.toss && !secondOrLaterInnings) lines.push(`<div>${esc(st.toss)}</div>`);
    if (secondOrLaterInnings && st.target > 0) {
      lines.push(`<div>${Math.max(0, st.target - st.runs)} RUNS REQUIRED TO WIN</div>`);
    }
    if (STATUS[key] === "not_started" && START[key]) lines.push(`<div class="sub">Starts: ${esc(fmtStart(START[key]))}</div>`);
    if (STATUS[key] === "completed") (st.sum || []).forEach(t => lines.push(`<div class="sub">${esc(t)}</div>`));
    if (isTest() && st.dayLine && !st.result) lines.push(`<div class="sub">${esc(st.dayLine)}</div>`);
    el.innerHTML = lines.join("");
  }
  renderBall(key);
}

function renderLive(key) {
  const st = ms(key);
  const teams = TEAMS[key] || {};
  const aName = teams.a || "Team A";
  const bName = teams.b || "Team B";
  const status = STATUS[key] || "started";

  if (EL.team) {
    if (st.has && st.bat) EL.team.textContent = teams[st.bat] || "--";
    else if (status === "not_started") EL.team.textContent = `${aName} vs ${bName}`;
    else EL.team.textContent = aName !== "Team A" ? `${aName} vs ${bName}` : "--";
  }

  if (EL.score) {
    if (st.has) EL.score.textContent = `${st.runs}-${st.wk}`;
    else if (status === "not_started") EL.score.textContent = "UPCOMING";
    else if (status === "completed") EL.score.textContent = "FINISHED";
    else EL.score.textContent = "--";
  }

  if (EL.overTxt) {
    if (st.has) EL.overTxt.textContent = `${st.ov} OVER`;
    else EL.overTxt.textContent = "-- OVER";
  }
}

/* ========= Ball box ========= */
function fitBallText(el) {
  const span = el?.querySelector("span");
  if (!span) return;
  span.style.fontSize = "";
  const ballStyle = getComputedStyle(el);
  const availableHeight = el.clientHeight
    - parseFloat(ballStyle.paddingTop)
    - parseFloat(ballStyle.paddingBottom);
  let fontSize = parseFloat(getComputedStyle(span).fontSize);
  while (availableHeight > 0 && span.scrollHeight > availableHeight && fontSize > 2) {
    fontSize = Math.max(2, fontSize - 0.5);
    span.style.fontSize = `${fontSize}px`;
  }
}

window.addEventListener("resize", () => fitBallText(EL.ball));

function paintBall(info) {
  const el = EL.ball;
  if (!el) return;
  const k = info.idle ? "idle" : `${info.kind || ""}|${info.text}|${_evSeq}`;
  if (el.dataset.k === k) return;
  if (info.idle && el.dataset.k === "idle") return;
  el.dataset.k = k;
  S.cur = info;

  el.style.animation = "none";
  el.style.background = "";
  el.style.color = "";

  if (info.idle) {
    el.className = "ball idle";
    el.innerHTML = `<span>Ball<i>.</i><i>.</i><i>.</i><i>.</i></span>`;
  } else {
    el.className = `ball ${info.kind || "raw"}`;
    el.innerHTML = `<span>${esc(info.text)}</span>`;
  }

  fitBallText(el);
  void el.offsetHeight;
  el.style.animation = "";
}

function maxOvers() {
  if (S.oversOverride > 0) return S.oversOverride;
  const mo = S.matchKey ? ms(S.matchKey).maxOv : 0;
  if (mo > 0) return mo;
  if (/T10/i.test(S.fmt)) return 10;
  if (/T20/i.test(S.fmt)) return 20;
  if (/ONE[\s_-]?DAY|ODI/i.test(S.fmt)) return 50;
  return 0;
}
function inningsEnded(st, prov) {
  const wk = prov ? prov.wk : st.wk;
  const ov = prov ? prov.ov : st.ov;
  if (wk >= 10) return true;
  const mo = maxOvers();
  return mo > 0 && ovVal(ov) >= mo * 6;
}
function breakApplies(st) {
  if (isTest()) return st.order == null || st.order < 4;
  return st.order == null || st.order === 1;
}

function ballView(key) {
  const st = ms(key);
  if (st.result) return { text: st.result, kind: "msg" };
  if (st.brk) return { text: st.brk, kind: "brk" };
  switch (st.phase) {
    case "wait":    return { idle: true };
    case "freehit": return { text: "FREE HIT", kind: "freehit" };
    case "result":  if (st.cur) return st.cur; break;
    case "over":    return { text: `${st.overNo} OVER COMPLETE`, kind: "overdone" };
    case "inn":     return { text: "INNINGS BREAK", kind: "brk" };
  }
  if (STATUS[key] === "not_started" && !st.has) return { text: "UPCOMING", kind: "msg" };
  if (STATUS[key] === "completed") return { text: "MATCH FINISHED", kind: "msg" };
  return { text: "--", kind: "msg" };
}

function renderBall(key) {
  if (!S.matchKey || key !== S.matchKey) return;
  paintBall(ballView(key));
  renderDots(key);
}
function setBallIdle() {
  if (!S.matchKey) { paintBall({ text: "--", kind: "msg" }); renderDots(null); return; }
  renderBall(S.matchKey);
}
function clearBallTimers(st) { (st.timers || []).forEach(clearTimeout); st.timers = []; }
function resetBall() {
  const st = S.matchKey ? ms(S.matchKey) : null;
  if (st) {
    clearBallTimers(st);
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    st.phase = "cold"; st.cur = null; st.curOv = null; st.curBall = null;
  }
  setBallIdle();
}

/* ========= Over dots ========= */
function dotEntry(info, legal) {
  let t = info.chipText || info.text, c = "r";
  switch (info.kind) {
    case "wicket":  t = info.chipText || "W"; c = "w"; break;
    case "six":     t = "6"; c = "s"; break;
    case "four":    t = "4"; c = "f"; break;
    case "noball":  t = "NB"; c = "x"; break;
    case "wide":    t = "WD"; c = "x"; break;
    case "dot":     t = "0"; c = "d"; break;
    case "raw":
      if (String(info.text) === "0") { t = "0"; c = "d"; }
      break;
  }
  return { t, c, legal };
}

function makeDotId(ovIdx, ballNo, legal, codeOrKey, xballNo) {
  if (legal) return `p${ovIdx}.${ballNo}`;
  const xb = Number(xballNo);
  if (!isNaN(xb) && xb > 0) return `p${ovIdx}.x${xb}`;
  const key = String(codeOrKey || "").replace(/\s+/g, "_").slice(0, 24);
  return `p${ovIdx}.${ballNo}_${key || Math.random().toString(36).slice(2, 10)}`;
}

function ordinal(n) {
  const v = n % 100;
  if (v >= 11 && v <= 13) return n + "th";
  return n + (["th", "st", "nd", "rd"][n % 10] || "th");
}
function curOverNo(st) {
  if (st.dotsOver != null) return Number(st.dotsOver) + 1;
  return Math.floor(ovVal(st.ov) / 6) + 1;
}
function renderDots(key) {
  const no = EL.overNo;
  if (no) {
    const t = key && isLiveKey(key) ? `${ordinal(curOverNo(ms(key)))} OVER` : "-- OVER";
    if (no.textContent !== t) no.textContent = t;
  }
  const el = EL.overDots;
  if (!el) return;
  const dots = key && isLiveKey(key) ? ms(key).dots : [];
  const legalCount = dots.filter(x => x.legal).length;
  let h = dots.map(x => `<span class="od ${x.c}">${esc(x.t)}</span>`).join("");
  for (let i = legalCount; i < 6; i++) h += `<span class="od e">&middot;</span>`;
  if (el.dataset.h !== h) { el.dataset.h = h; el.innerHTML = h; }
}

/* ========= Parser ========= */
const DISMISS_RE = /^(bowled|lbw|caught|c ?& ?b|caught behind|caught and bowled|run ?out|stumped?|hit ?wicket|retired|handled|obstruct|timed ?out|hit the ball twice)/i;

function wicketChipText(e) {
  const r = Number(e.run) || 0;
  return r > 0 ? `W+${r}` : "W";
}

function resultFromEvent(low, ev) {
  if (/^(dot|0)( ball)?[.!]*$/.test(low)) return { legal: true, info: { text: "0", kind: "dot" } };
  const num = /^(\d+)(?:\s+(?:runs?))?[.!]*$/.exec(low);
  if (num) {
    const n = Number(num[1]);
    if (n === 4) return { legal: true, info: { text: "4", kind: "four" } };
    if (n === 6) return { legal: true, info: { text: "6", kind: "six" } };
    return { legal: true, info: { text: String(n), kind: "run" } };
  }
  if (/^four/.test(low)) return { legal: true, info: { text: "4", kind: "four" } };
  if (/^six/.test(low))  return { legal: true, info: { text: "6", kind: "six" } };
  if (/^(wicket|out|w)[.!]*$/.test(low)) return { legal: true, info: { text: "W", kind: "wicket" } };
  if (DISMISS_RE.test(low)) return { legal: true, info: { text: "W", kind: "wicket" } };
  if (/^wide/.test(low)) return { legal: false, info: { text: "WD", kind: "wide" } };
  if (/^no[\s_-]?ball|^nb\b/.test(low)) return { legal: false, info: { text: "NB", kind: "noball" } };
  if (/^leg[\s_-]?bye/i.test(low)) {
    const m = /(\d+)/.exec(ev);
    const cnt = m ? m[1] : "1";
    return { legal: true, info: { text: "Legbye", kind: "raw", chipText: `${cnt}LB` } };
  }
  if (/^bye/i.test(low)) {
    const m = /(\d+)/.exec(ev);
    const cnt = m ? m[1] : "1";
    return { legal: true, info: { text: "bye", kind: "raw", chipText: `${cnt}B` } };
  }
  return null;
}

function wicketLabel(t) {
  const s = t ? String(t).replace(/[_-]+/g, " ").trim().toUpperCase() : "";
  if (s === "RUNOUT") return "RUN OUT";
  if (s === "HITWICKET") return "HIT WICKET";
  if (s === "C & B" || s === "C AND B") return "CAUGHT & BOWLED";
  return s;
}

function classifyEvent(ev) {
  const low = ev.toLowerCase().trim();
  if (/^ball\b/i.test(low) && /\b(chalu|start|chalo|shuru|shuro)\b/i.test(low)) return { idle: true };
  if (/^confirm(ing)?\b|^checking\b/i.test(low)) return { text: "Confirming", kind: "raw" };
  if (/^no[\s_-]?ball|^nb\b/.test(low)) return { text: "NB", kind: "noball" };
  if (DISMISS_RE.test(low)) return { text: "W", kind: "wicket", sub: wicketLabel(ev) };
  if (/^(wicket|out|w)[.!]*$/.test(low)) return { text: "W", kind: "wicket" };
  if (/^four/.test(low) || /^4(?:\s+(?:runs?))?[.!]*$/.test(low)) return { text: "4", kind: "four" };
  if (/^six/.test(low) || /^6(?:\s+(?:runs?))?[.!]*$/.test(low)) return { text: "6", kind: "six" };
  if (/^(dot|0)( ball)?[.!]*$/.test(low)) return { text: "0", kind: "dot" };
  if (/^wide/.test(low)) return { text: "WIDE", kind: "wide" };
  if (/^leg[\s_-]?bye/i.test(low)) return { text: "legbye", kind: "raw" };
  if (/^bye/i.test(low)) return { text: "bye", kind: "raw" };
  const num = /^(\d+)(?:\s+(?:runs?))?[.!]*$/.exec(low);
  if (num) return { text: num[1], kind: "raw" };
  return { text: ev, kind: "raw" };
}

function addWicketToChip(st, rawOv, rawBall, code, xballNo) {
  let ovIdx = null, ballNo = null;

  if (rawOv != null && String(rawOv).includes(".")) {
    const parts = String(rawOv).split(".");
    ovIdx = parseInt(parts[0], 10);
    ballNo = parseInt(parts[1], 10);
  } else if (rawBall != null) {
    if (st.dotsOver != null) ovIdx = st.dotsOver;
    else if (rawOv != null && !isNaN(parseInt(rawOv, 10))) ovIdx = parseInt(rawOv, 10);
    ballNo = parseInt(rawBall, 10);
  }

  if (isNaN(ovIdx) || isNaN(ballNo)) return;

  if (st.dotsOver == null || ovIdx > st.dotsOver) {
    st.dots = [];
    st.dotsOver = ovIdx;
  }
  if (ovIdx === st.dotsOver) {
    const dotId = makeDotId(ovIdx, ballNo, true, code || "W", xballNo);
    const existing = st.dots.findIndex(d => d.id === dotId);
    const entry = { id: dotId, ballNo, xball: xballNo, ...dotEntry({ text: "W", kind: "wicket" }, true) };
    if (existing >= 0) {
      st.dots[existing] = entry;
    } else {
      const legalCount = st.dots.filter(x => x.legal).length;
      if (legalCount < ballNo) {
        st.dots.push(entry);
      } else {
        let seen = 0, replaced = false;
        for (let i = 0; i < st.dots.length; i++) {
          if (st.dots[i].legal) {
            seen++;
            if (seen === ballNo) { st.dots[i] = entry; replaced = true; break; }
          }
        }
        if (!replaced) st.dots.push(entry);
      }
    }
  }
}

/* ========= Ball event handler ========= */
function handleEvent(key, e) {
  if (!S.matchKey || key !== S.matchKey) return;
  const st = ms(key);
  const ev = String(e.ev || "").trim();
  if (!ev) return;

  const info = classifyEvent(ev);

  if (info.idle) {
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    st.phase = "wait"; st.cur = null; st.curOv = null; st.curBall = null; st.brk = "";
    renderBall(key);
    return;
  }

  if (info.kind === "wicket") {
    if (st.cur && st.cur.kind === "wicket" && info.sub) {
      if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
      _evSeq++;
      st.cur = { text: info.sub, kind: "raw" };
      renderBall(key);
      return;
    }

    _evSeq++;
    st.lastBallAt = Date.now();
    st.evAt = Date.now();
    st.brk = "";

    const rawOv = e.over != null ? String(e.over) : "";
    const ballRef = e.ball != null ? e.ball : e.xball;
    addWicketToChip(st, rawOv, ballRef, e.code, e.xball);

    st.phase = "result";
    st.cur = { text: "W", kind: "wicket" };
    const ovIdx = parseInt(rawOv, 10);
    const ballNo = rawOv.includes(".")
      ? parseInt(rawOv.split(".")[1], 10)
      : (ballRef != null ? parseInt(ballRef, 10) : NaN);
    st.curOv = !isNaN(ovIdx) ? ovIdx : null;
    st.curBall = !isNaN(ballNo) ? ballNo : null;

    if (e.batsman_out) {
      log(`# out: <b>${esc(e.batsman_out)}</b>${e.bowler ? ` (b ${esc(e.bowler)})` : ""}`);
    } else if (e.striker) {
      log(`# wicket :: striker ${esc(e.striker)}${e.bowler ? ` / bowler ${esc(e.bowler)}` : ""}`);
    }

    renderBall(key);

    if (info.sub) {
      if (st._dismissTimer) clearTimeout(st._dismissTimer);
      const sub = info.sub;
      st._dismissTimer = setTimeout(() => {
        st._dismissTimer = null;
        if (st.cur && st.cur.kind === "wicket") {
          _evSeq++;
          st.cur = { text: sub, kind: "raw" };
          renderBall(key);
        }
      }, WICKET_HOLD_MS);
    }
    return;
  }

  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }

  _evSeq++;
  st.lastBallAt = Date.now();
  st.evAt = Date.now();
  st.brk = "";

  const rawOv = e.over != null ? String(e.over) : "";
  const ballRef = e.ball != null ? e.ball : e.xball;
  const low = ev.toLowerCase();
  const parsed = resultFromEvent(low, ev);
  let ovIdx = parseInt(rawOv, 10);
  let ballNo = rawOv.includes(".")
    ? parseInt(rawOv.split(".")[1], 10)
    : (ballRef != null ? parseInt(ballRef, 10) : NaN);

  if (isNaN(ovIdx) && st.dotsOver != null) ovIdx = Number(st.dotsOver);
  if (isNaN(ovIdx) && st.ov) ovIdx = Math.floor(ovVal(st.ov) / 6);
  if (isNaN(ballNo)) {
    const legalCount = st.dots.filter(x => x.legal).length;
    ballNo = legalCount + (parsed && parsed.legal ? 1 : 0);
    if (ballNo < 1) ballNo = 1;
  }

  if (parsed && !isNaN(ovIdx) && !isNaN(ballNo)) {
    if (st.dotsOver == null || ovIdx > st.dotsOver) {
      st.dots = [];
      st.dotsOver = ovIdx;
    }
    if (ovIdx === st.dotsOver) {
      const dotId = makeDotId(ovIdx, ballNo, parsed.legal, e.code || ev, e.xball);
      const existing = st.dots.findIndex(d => d.id === dotId);
      const entry = { id: dotId, ballNo, xball: e.xball, ...dotEntry(parsed.info, parsed.legal) };
      if (existing >= 0) {
        const old = st.dots[existing];
        st.dots[existing] = entry;
        if (old.c === "w" && entry.c !== "w") {
          log(`# wicket corrected at ${esc(rawOv)}: "${esc(ev)}"`);
        } else if (old.t !== entry.t) {
          log(`# correction ball ${esc(rawOv)}: "${esc(ev)}"`);
        }
      } else {
        const legalCount = st.dots.filter(x => x.legal).length;
        if (parsed.legal ? (legalCount < ballNo) : true) st.dots.push(entry);
      }
    }
  }

  st.phase = "result";
  st.cur = { text: info.text, kind: info.kind };
  st.curOv = !isNaN(ovIdx) ? ovIdx : null;
  st.curBall = !isNaN(ballNo) ? ballNo : null;
  renderBall(key);
}

/* ========= Match object handler ========= */
function newInnings(st) {
  st.wk = 0; st.runs = 0; st.ov = "0.0"; st.has = false;
  st.result = ""; st.brk = "";
  st.seen.clear(); st.dots = []; st.dotsOver = null; st.lastCommId = null;
  st.curOv = null; st.curBall = null;
  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
  S.isFreeHitNext = false;
}

function infoFromComm(e) {
  if (e.w) {
    return {
      text: "W",
      kind: "wicket",
      chipText: wicketChipText(e),
      sub: e.dis ? wicketLabel(e.dis) : ""
    };
  }
  if (e.nb > 0) return { text: e.bat > 0 ? `NO BALL +${e.bat}` : "NO BALL", kind: "noball" };
  if (e.wd > 0) {
    const wr = Math.max(0, e.run - 1);
    return { text: wr > 0 ? `WIDE +${wr}` : "WIDE", kind: "wide" };
  }
  if (e.six)  return { text: "6", kind: "six" };
  if (e.four) return { text: "4", kind: "four" };
  if (e.by > 0) return { text: "bye", kind: "raw", chipText: `${e.by}B` };
  if (e.lb > 0) return { text: "legbye", kind: "raw", chipText: `${e.lb}LB` };
  if (e.run === 0) return { text: "0", kind: "dot" };
  return { text: String(e.run), kind: "raw" };
}
const commLegal = e => !(e.wd > 0 || e.nb > 0);

function applyComm(key, m) {
  const st = ms(key);
  const list = (m.comm || []).slice().sort((a, b) => {
    const na = Number(a.id), nb = Number(b.id);
    if (!isNaN(na) && !isNaN(nb)) return na - nb;
    return String(a.id || "").localeCompare(String(b.id || ""));
  });
  if (!list.length) return;

  const maxOv = Math.max(...list.map(e => e.ov));
  const commLegalCount = list.filter(e => e.ov === maxOv && commLegal(e)).length;
  const chipLegalCount = st.dots.filter(x => x.legal).length;
  const chipOver = st.dotsOver;

  let hasValueDiff = false;
  if (chipOver === maxOv) {
    const chipByBall = {};
    st.dots.forEach(d => {
      if (!d.legal || d.ballNo == null) return;
      chipByBall[d.ballNo] = d;
    });
    for (const e of list) {
      if (e.ov !== maxOv || !commLegal(e)) continue;
      const cb = chipByBall[e.b];
      if (cb) {
        const expect = e.w ? wicketChipText(e)
                           : (e.six ? "6" : e.four ? "4" : String(e.run));
        if (cb.t !== expect) { hasValueDiff = true; break; }
      }
    }
  }

  const shouldRebuild = (chipOver == null
    || maxOv > chipOver
    || (maxOv === chipOver && commLegalCount > chipLegalCount)
    || hasValueDiff);

  if (shouldRebuild) {
    const prevWs = (st.dotsOver === maxOv)
      ? st.dots.filter(d => d.c === "w")
      : [];

    st.dots = list.filter(e => e.ov === maxOv)
      .map(e => ({
        id: makeDotId(e.ov, e.b, commLegal(e), e.id, e.x),
        ballNo: e.b,
        xball: e.x,
        ord: e.x || 0,
        ...dotEntry(infoFromComm(e), commLegal(e))
      }));

    prevWs.forEach(w => {
      const idx = st.dots.findIndex(d => d.id === w.id);
      if (idx >= 0) {
        if (st.dots[idx].c !== "w") {
          log(`# wicket corrected by commentary at ${w.id}`);
        }
      } else {
        const ballNo = (w.ballNo != null) ? w.ballNo : NaN;
        let insertAt = st.dots.length;
        if (!isNaN(ballNo) && ballNo > 0) {
          let seen = 0;
          for (let i = 0; i < st.dots.length; i++) {
            if (st.dots[i].legal) {
              seen++;
              if (seen >= ballNo) { insertAt = i; break; }
            }
          }
        }
        st.dots.splice(insertAt, 0, w);
      }
    });

    st.dotsOver = maxOv;

    if (st.phase === "result" && st.cur
        && st.cur.text !== "legbye"
        && st.cur.text !== "bye"
        && st.curOv !== null && st.curBall !== null) {
      const match = list.find(e => e.ov === st.curOv && e.b === st.curBall);
      if (match) {
        const chipInfo = infoFromComm(match);
        if (chipInfo.text.toLowerCase() !== st.cur.text.toLowerCase()) {
          _evSeq++;
          st.cur = chipInfo;
          st.lastBallAt = Date.now();
          renderBall(key);
          log(`# commentary sync ball ${st.curOv}.${st.curBall}: "${esc(st.cur.text)}"`);
        }
      }
    }
  }

  const newest = list[list.length - 1];
  const isNewBall = newest.id !== st.lastCommId;
  st.lastCommId = newest.id;

  if (isNewBall && !isTest()) {
    if (newest.nb > 0) S.isFreeHitNext = true;
    else if (newest.wd === 0) S.isFreeHitNext = false;
  }

  if (isNewBall && (!st.evAt || Date.now() - st.evAt > FALLBACK_QUIET_MS)) {
    _evSeq++;
    const info = infoFromComm(newest);
    st.lastBallAt = Date.now();
    st.brk = "";
    st.cur = info;
    st.curOv = newest.ov;
    st.curBall = newest.b;
    st.phase = "result";
    renderBall(key);

    if (info.kind === "wicket" && info.sub) {
      if (st._dismissTimer) clearTimeout(st._dismissTimer);
      const sub = info.sub;
      st._dismissTimer = setTimeout(() => {
        st._dismissTimer = null;
        if (st.cur && st.cur.kind === "wicket") {
          _evSeq++;
          st.cur = { text: sub, kind: "raw" };
          renderBall(key);
        }
      }, WICKET_HOLD_MS);
    }
  }
}

function applySummary(key, m) {
  const st = ms(key);
  const parts = [];
  let last = null;
  ["a", "b"].forEach(side => {
    const t = m[side];
    if (!t || !t.sc) return;
    parts.push(`${t.name || side.toUpperCase()} ${String(t.sc).replace(/^\*/, "")}`);
    const re = /(\d+)\s*\/\s*(\d+)\s*\(\s*([\d.]+)\s*ov/gi;
    let mm, lm = null;
    while ((mm = re.exec(t.sc))) lm = mm;
    if (lm) last = { side, runs: Number(lm[1]), wk: Number(lm[2]), ov: fmtOvers(lm[3]) };
  });
  st.sum = parts;
  if (last && !(m.inn > 0 && m.score)) {
    st.runs = last.runs; st.wk = last.wk; st.ov = last.ov;
    st.bat = last.side; st.has = true;
  }
}

function handleMatch(key, m) {
  if (!key || (m.id && String(m.id) !== key)) return;
  const st = ms(key);
  if (m.ts && st.objTs && m.ts < st.objTs) return;
  if (m.ts) st.objTs = m.ts;

  if (m.a || m.b) TEAMS[key] = { a: m.a?.name || TEAMS[key]?.a, b: m.b?.name || TEAMS[key]?.b };
  if (m.fmt && !S.fmt) { S.fmt = m.fmt; if ($("type")) $("type").value = m.fmt; }
  if (m.start) START[key] = m.start;
  if (m.status) setMatchStatus(key, m.status);

  const mo = Number(m.max) || 0;
  if (mo > 0 && mo !== st.maxOv) { st.maxOv = mo; log(`# overs limit: ${mo}`); }

  if (m.toss) st.toss = String(m.toss);
  if (m.result) {
    if (m.result !== st.result && key === S.matchKey) log(`# result: ${esc(m.result)}`);
    st.result = String(m.result);
  }
  applySummary(key, m);
  applyPlayState(m, key);

  const inn = Number(m.inn) || 0;
  if (inn > 0 && m.score) {
    if (st.order != null && inn !== st.order) newInnings(st);
    st.order = inn;
    st.runs = m.score.runs;
    st.wk = m.score.wk;
    st.ov = fmtOvers(m.score.ov);
    st.target = Math.max(0, Number(m.score.target) || 0);
    if (m.bat) st.bat = m.bat;
    st.has = true;
  }

  applyComm(key, m);
  showStatus(key);
  renderLive(key);
}

/* ========= Match status ========= */
const STATUS = {};
const START = {};
const STATUS_VIEW = {
  started:     ["LIVE",     "var(--green)"],
  not_started: ["UPCOMING", "var(--yellow)"],
  completed:   ["FINISHED", "var(--text-muted)"],
  cancelled:   ["CANCELLED", "var(--red)"]
};
const statusView = s => STATUS_VIEW[s] || [String(s || "-").toUpperCase(), "var(--cyan)"];
const isLiveKey = key => !STATUS[key] || STATUS[key] === "started";

function fmtStart(v) {
  const n = Number(v);
  if (!n) return String(v);
  const d = new Date(n > 1e11 ? n : n * 1000);
  return isNaN(d) ? String(v) : d.toLocaleString();
}
function setMatchStatus(key, s) {
  s = String(s || "").toLowerCase();
  if (!STATUS_VIEW[s] || STATUS[key] === s) return;
  STATUS[key] = s;
  const [txt, col] = STATUS_VIEW[s];
  document.querySelectorAll("#fixture tr").forEach(tr => {
    if (tr.dataset.key !== key) return;
    tr.dataset.status = s;
    const sp = tr.querySelector("td:last-child span");
    if (sp) { sp.textContent = txt; sp.style.color = col; }
  });
  if (key === S.matchKey) log(`# status: ${esc(txt)}`);
}

function resetViewport() {
  if (EL.score) EL.score.textContent = "0-0";
  if (EL.overTxt) EL.overTxt.textContent = "0.0 OVER";
  if (EL.team) EL.team.textContent = "--";
  if (EL.status) EL.status.innerHTML = "";
  if (EL.toss) { EL.toss.textContent = ""; EL.toss.hidden = true; }
  if (EL.target) { EL.target.textContent = ""; EL.target.hidden = true; }
}

async function fetchBaseline(key, tries) {
  tries = tries || 0;
  if (!S.matchKey || key !== S.matchKey) return;
  if (_baselineTimer) { clearTimeout(_baselineTimer); _baselineTimer = null; }
  if (_baselineAbort) { _baselineAbort.abort(); _baselineAbort = null; }
  const ctrl = new AbortController();
  _baselineAbort = ctrl;
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(`${API_BASE}/api/match/${encodeURIComponent(key)}`, {
      headers: authHeaders(),
      signal: ctrl.signal,
    });
    clearTimeout(timer);
    if (!res.ok) {
      const errMsg = res.status === 404 ? "backend cache miss (set REST_TOKEN)" : `backend HTTP ${res.status}`;
      log(`# baseline fail: ${errMsg}`, true);
      if (tries < BASELINE_MAX_TRIES) _baselineTimer = setTimeout(() => fetchBaseline(key, tries + 1), BASELINE_RETRY_MS);
      return;
    }
    const json = await res.json();
    if (!json.data) { log(`# baseline empty for ${esc(key)}`, true); return; }
    if (key === S.matchKey) {
      log(`# baseline loaded (${tries} retries)`);
      handleMatch(key, json.data);
    }
  } catch (e) {
    clearTimeout(timer);
    if (e.name === "AbortError") return;
    log(`# baseline error: ${esc(e.message)}`, true);
  } finally {
    if (_baselineAbort === ctrl) _baselineAbort = null;
  }
}

let _hinted = false;
function updateViewport(m) {
  if (!S.matchKey) {
    if (S.pendingKey) return;
    if (!_hinted) { log("# Select a match from Fixture."); _hinted = true; }
    if (EL.status) EL.status.textContent = "Select a match from Fixture";
    setBallIdle();
    return;
  }
  if (m.id && String(m.id) !== S.matchKey) return;
  if (m.t === "ev") handleEvent(S.matchKey, m);
  else if (m.t === "match") handleMatch(S.matchKey, m);
}

/* ========= Controls ========= */
function startAll() {
  if (S.started) return;
  S.started = true;
  startLiveListener();
  log("# Live listener started.");
}
function stopAll() {
  S.started = false;
  stopLiveListener();
  pieOff();
  S.prevMs = null;
  if (_baselineTimer) { clearTimeout(_baselineTimer); _baselineTimer = null; }
  if (_baselineAbort) { _baselineAbort.abort(); _baselineAbort = null; }
  setActive(false);
  resetBall();
  log("# Live listener stopped.");
}

function confirmStopEverything() {
  const modal = $("modal");
  const confirmButton = $("modalOk");
  const cancelButton = $("modalCancel");

  return new Promise(resolve => {
    const finish = confirmed => {
      modal.hidden = true;
      confirmButton.removeEventListener("click", onConfirm);
      cancelButton.removeEventListener("click", onCancel);
      modal.removeEventListener("click", onBackdropClick);
      document.removeEventListener("keydown", onKeyDown);
      $("bStop")?.focus();
      resolve(confirmed);
    };
    const onConfirm = () => finish(true);
    const onCancel = () => finish(false);
    const onBackdropClick = event => {
      if (event.target === modal) finish(false);
    };
    const onKeyDown = event => {
      if (event.key === "Escape") finish(false);
    };

    confirmButton.addEventListener("click", onConfirm);
    cancelButton.addEventListener("click", onCancel);
    modal.addEventListener("click", onBackdropClick);
    document.addEventListener("keydown", onKeyDown);
    modal.hidden = false;
    cancelButton.focus();
  });
}

async function stopEverything() {
  if (!await confirmStopEverything()) return;

  const stopButton = $("bStop");
  if (stopButton) stopButton.disabled = true;
  try {
    S.auto = false;
    const autoButton = $("bAuto");
    if (autoButton) {
      autoButton.style.background = "";
      autoButton.style.color = "";
    }

    stopAll();
    await stopAllClickers();
    log("# All clickers stopped.");
  } catch (err) {
    log(`# Stop all failed: ${esc(err.message)}`, true);
  } finally {
    if (stopButton) stopButton.disabled = false;
  }
}

async function clearActiveMatchSelection() {
  const button = $("resetActiveMatch");
  if (button) button.disabled = true;
  try {
    await unlockMatchPair();
    stopAll();
    S.matchKey = "";
    S.pendingKey = "";
    S.label = "";
    S.pendingLabel = "";
    S.fmt = "";
    S.pendingFmt = "";
    S.isFreeHitNext = false;
    if ($("entityKey")) $("entityKey").value = "";
    if ($("type")) $("type").value = "";
    updateMatchLockControls();
    blankViewport();
    highlightFixtureRow("");
  } catch (err) {
    log(`# Match reset failed: ${esc(err.message)}`, true);
  } finally {
    if (button) button.disabled = false;
  }
}

function setActive(on) {
  S.active = !!on;
  document.querySelectorAll("#fixture .fixture-active-btn").forEach(button => {
    const isCurrentMatch = !!on && button.dataset.key === S.matchKey;
    button.classList.toggle("on", isCurrentMatch);
    button.textContent = isCurrentMatch ? "ACTIVE MATCH" : "ACTIVE";
    button.setAttribute("aria-pressed", String(isCurrentMatch));
  });
}

/* ========= Dropdown settings persistence ========= */
function _readSettings() {
  try { return JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}'); }
  catch (e) { return {}; }
}
function _writeSettings(data) {
  try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(data)); } catch (e) {}
}
function saveDropdownSetting(name, url, percent) {
  const data = _readSettings();
  data[name] = { url, percent, ts: Date.now() };
  _writeSettings(data);
}
function removeDropdownSetting(name) {
  const data = _readSettings();
  delete data[name];
  _writeSettings(data);
}
function loadDropdownSettings() {
  const data = _readSettings();
  document.querySelectorAll(".option-group").forEach(group => {
    const name = group.dataset.group;
    if (data[name]?.url) {
      const inp = group.querySelector(".url-input");
      if (inp) inp.value = data[name].url;
    }
  });
}

let _authenticatedAppStarted = false;
let _authenticatedIntervals = [];

function startAuthenticatedApp() {
  if (_authenticatedAppStarted) return;
  _authenticatedAppStarted = true;
  loadDropdownSettings();
  refreshServerStatus();
  _authenticatedIntervals.push(setInterval(refreshServerStatus, SERVER_STATUS_POLL_MS));
  refreshBrowserStatus();
  _authenticatedIntervals.push(setInterval(refreshBrowserStatus, BROWSER_STATUS_POLL_MS));
  refreshClickerMetrics();
  _authenticatedIntervals.push(setInterval(refreshClickerMetrics, 1000));
  loadFixtures();
  _authenticatedIntervals.push(setInterval(() => loadFixtures(true), FIXTURE_POLL_MS));
  setBallIdle();
}

function stopAuthenticatedApp() {
  _authenticatedIntervals.forEach(clearInterval);
  _authenticatedIntervals = [];
  _authenticatedAppStarted = false;
}

/* ========= Init ========= */
window.addEventListener("DOMContentLoaded", () => {
  initRings();
  const authForm = $("authForm");
  authForm?.addEventListener("submit", async event => {
    event.preventDefault();
    const error = $("authErr");
    const submit = authForm.querySelector("button[type='submit']");
    const identifier = ($("authUser")?.value || "").trim();
    const password = $("authPass")?.value || "";
    if (error) {
      error.hidden = true;
      error.textContent = "";
    }
    if (submit) submit.disabled = true;
    try {
      await login(identifier, password);
    } catch (loginError) {
      if (error) {
        error.textContent = loginError.message || "Login failed.";
        error.hidden = false;
      }
    } finally {
      if (submit) submit.disabled = false;
    }
  });
  $("adminLogoutBtn")?.addEventListener("click", logout);
  $("adminRefreshUsers")?.addEventListener("click", async () => {
    const authenticated = await refreshAuthStatus();
    if (authenticated) log("# User details refreshed.");
  });
  $("adminAddUser")?.addEventListener("click", () => {
    log("# User administration must be configured on the relay server.", true);
  });
  refreshAuthStatus().then(authenticated => {
    if (authenticated) startAuthenticatedApp();
  });
  $("refreshFixtures")?.addEventListener("click", () => loadFixtures(false, true));
  $("resetActiveMatch")?.addEventListener("click", clearActiveMatchSelection);
  $("clearTerminal")?.addEventListener("click", () => {
    EL.terminal?.replaceChildren();
    for (const terminal of _clickerTerminals.values()) terminal.output.replaceChildren();
  });
  $("clearRegularTerminal")?.addEventListener("click", () => EL.terminal?.replaceChildren());

  $("applyProxyBtn")?.addEventListener("click", async () => {
    const input = $("proxyInput");
    const status = $("proxyStatus");
    const button = $("applyProxyBtn");
    const proxy = (input?.value || "").trim();
    if (!proxy) {
      setSettingsStatus(status, "Enter a proxy URL before applying.", "error");
      input?.focus();
      return;
    }
    if (button) button.disabled = true;
    try {
      const result = await postJson("/api/proxy/apply", { proxy });
      if (result.status !== "ok" || result.enabled !== true) {
        throw new Error("Proxy was not applied.");
      }
      const stopped = Number(result.stopped_clickers) || 0;
      const message = stopped
        ? `Proxy active for clickers. Stopped ${stopped} running clicker(s); restart them to use it.`
        : "Proxy active for clickers.";
      setSettingsStatus(status, message, "success");
      status.dataset.loaded = "true";
      log("# Clicker-only proxy applied. The website browser remains unchanged.");
      await refreshClickerMetrics();
    } catch (error) {
      setSettingsStatus(status, error.message || "Unable to apply proxy.", "error");
      log(`# Proxy apply failed: ${esc(error.message)}`, true);
    } finally {
      if (button) button.disabled = false;
    }
  });
  $("resetProxyBtn")?.addEventListener("click", async () => {
    const input = $("proxyInput");
    const status = $("proxyStatus");
    const button = $("resetProxyBtn");
    if (button) button.disabled = true;
    try {
      const result = await postJson("/api/proxy/reset", {});
      if (result.status !== "ok" || result.enabled !== false) {
        throw new Error("Proxy reset was not confirmed.");
      }
      if (input) input.value = "";
      const stopped = Number(result.stopped_clickers) || 0;
      const message = stopped
        ? `Proxy cleared. Stopped ${stopped} running clicker(s).`
        : "No proxy active.";
      setSettingsStatus(status, message, "success");
      status.dataset.loaded = "true";
      log("# Clicker-only proxy cleared.");
      await refreshClickerMetrics();
    } catch (error) {
      setSettingsStatus(status, error.message || "Unable to reset proxy.", "error");
      log(`# Proxy reset failed: ${esc(error.message)}`, true);
    } finally {
      if (button) button.disabled = false;
    }
  });
  $("engineForm")?.addEventListener("submit", event => event.preventDefault());
  $("saveGuardSettingsBtn")?.addEventListener("click", async () => {
    const input = $("guardMaxBetsInput");
    const status = $("guardSettingsStatus");
    const button = $("saveGuardSettingsBtn");
    const rawLimit = (input?.value || "").trim();
    const limit = Number(rawLimit);
    if (!rawLimit || !Number.isSafeInteger(limit) || limit < 0) {
      setSettingsStatus(status, "Enter a whole number greater than or equal to 0.", "error");
      input?.focus();
      return;
    }
    if (button) button.disabled = true;
    try {
      const result = await postJson("/api/guard/apply", { max_bets_per_match: limit });
      if (result.status !== "ok" || result.max_bets_per_match !== limit) {
        throw new Error("Bet limit was not applied.");
      }
      setSettingsStatus(
        status,
        limit > 0 ? `Warning-only monitor set to ${limit} clicks per match.` : "Bet limit warning disabled (0).",
        "success",
      );
      log(limit > 0
        ? `# Warning-only click monitor applied: ${limit} clicks per match.`
        : "# Bet limit warning disabled.");
      await refreshClickerMetrics();
    } catch (error) {
      setSettingsStatus(status, error.message || "Unable to apply bet limit.", "error");
      log(`# Bet limit apply failed: ${esc(error.message)}`, true);
    } finally {
      if (button) button.disabled = false;
    }
  });

  $("submitSiteBtn")?.addEventListener("click", launchSite);
  $("refreshSiteBtn")?.addEventListener("click", () => {
    const error = $("errSite");
    if (error) {
      error.hidden = true;
      error.textContent = "";
    }
    $("site")?.focus();
  });
  $("site")?.addEventListener("input", () => {
    const error = $("errSite");
    if (error) {
      error.hidden = true;
      error.textContent = "";
    }
  });
  $("verifyBtn")?.addEventListener("click", verifyMatchUrl);
  $("matchUrl")?.addEventListener("input", () => {
    if ($("errMatchUrl")) $("errMatchUrl").hidden = true;
    if ($("errMatchKey")) $("errMatchKey").hidden = true;
    $("matchUrl").classList.remove("need");
    setMatchPairLocked(false);
    updateMatchLockControls();
  });
  $("resetVerifyBtn")?.addEventListener("click", async () => {
    const resetButton = $("resetVerifyBtn");
    if (resetButton) resetButton.disabled = true;
    try {
      await unlockMatchPair();
    } catch (err) {
      log(`# Could not reset match verification: ${esc(err.message)}`, true);
      return;
    } finally {
      if (resetButton) resetButton.disabled = false;
    }
    if ($("errMatchUrl")) $("errMatchUrl").hidden = true;
    $("matchUrl")?.classList.remove("need");
    updateMatchLockControls();
    $("matchUrl")?.focus();
  });
  $("lockBtn")?.addEventListener("click", async () => {
    if (matchTransitionInProgress) {
      log("# Wait for the current match transition to finish.", true);
      return;
    }
    if (matchPairLocked) {
      const lockButton = $("lockBtn");
      if (lockButton) lockButton.disabled = true;
      try {
        await unlockMatchPair();
      } catch (err) {
        log(`# Could not unlock match keys: ${esc(err.message)}`, true);
      } finally {
        updateMatchLockControls();
      }
      return;
    }

    const siteKey = ($("matchKey")?.value || "").trim();
    const serverKey = ($("entityKey")?.value || "").trim();
    const urlIsVerified = Boolean(verifiedMatchUrl)
      && ($("matchUrl")?.value || "").trim() === verifiedMatchUrl;
    if (!siteKey || !urlIsVerified) {
      const error = $("errMatchKey");
      if (error) {
        error.textContent = "Verify the match URL to get the site match key before locking.";
        error.hidden = false;
      }
      log("# Verify the match URL before locking.", true);
      return;
    }
    if (!serverKey) {
      const error = $("errEntityKey");
      if (error) {
        error.textContent = "Select a fixture to get the server match key before locking.";
        error.hidden = false;
      }
      log("# Select a fixture before locking.", true);
      return;
    }
    if ($("errMatchKey")) $("errMatchKey").hidden = true;
    if ($("errEntityKey")) $("errEntityKey").hidden = true;
    setMatchPairLocked(true);
    log(`# Match keys locked: SITE ${esc(siteKey)} ↔ SERVER ${esc(serverKey)}`);
  });
  $("resetLockBtn")?.addEventListener("click", async () => {
    const resetButton = $("resetLockBtn");
    if (resetButton) resetButton.disabled = true;
    try {
      await unlockMatchPair();
    } catch (err) {
      log(`# Could not reset match lock: ${esc(err.message)}`, true);
      return;
    } finally {
      if (resetButton) resetButton.disabled = false;
    }
    $("matchUrl")?.focus();
    log("# Match keys unlocked; edit or verify the match URL.");
  });
  updateMatchLockControls();

  const eventCanvas = $("eventChart");
  if (eventCanvas && window.Chart) {
    const eventValueLabels = {
      id: "eventValueLabels",
      afterDatasetsDraw(chartInstance) {
        const dataset = chartInstance.data.datasets[0];
        const bars = chartInstance.getDatasetMeta(0).data;
        const context = chartInstance.ctx;
        context.save();
        context.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--text-muted").trim() || "#94a3b8";
        context.font = "10px sans-serif";
        context.textAlign = "center";
        context.textBaseline = "bottom";
        bars.forEach((bar, index) => {
          const value = dataset.data[index];
          const label = value == null ? "--" : `${Math.round(value)}ms`;
          const y = value == null ? chartInstance.chartArea.bottom - 2 : Math.max(chartInstance.chartArea.top + 10, bar.y - 3);
          context.fillText(label, bar.x, y);
        });
        context.restore();
      }
    };
    eventChart = new Chart(eventCanvas, {
      type: "bar",
      data: {
        labels: ["Res", "D", "B", "W"],
        datasets: [{
          data: [null, null, null, null],
          backgroundColor: ["#17f0e0", "#f0d317", "#a855f7", "#ff2a2a"],
          borderRadius: 3,
          maxBarThickness: 24,
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        layout: { padding: { top: 14, left: 2, right: 2, bottom: 0 } },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: context => context.parsed.y == null ? "--" : `${Math.round(context.parsed.y)}ms` } }
        },
        scales: {
          x: {
            grid: { display: false },
            border: { display: false },
            ticks: { color: getComputedStyle(document.documentElement).getPropertyValue("--text-muted").trim(), font: { size: 10 } }
          },
          y: {
            beginAtZero: true,
            grace: "20%",
            grid: { color: "rgba(148,163,184,.12)" },
            border: { display: false },
            ticks: { display: false }
          }
        }
      },
      plugins: [eventValueLabels]
    });
  } else if (eventCanvas && !window.Chart) {
    log("# Chart.js not loaded — Event movement chart disabled", true);
  }

  const canvasEl = $("latChart");
  if (canvasEl && window.Chart) {
    chart = new Chart(canvasEl, {
      type: "pie",
      data: {
        labels: ["S", "C"],
        datasets: [{ data: [1, 1], backgroundColor: [GREY, GREY], borderColor: "#fff", borderWidth: 1 }]
      },
      options: { responsive: false, animation: false, plugins: { legend: { display: false }, tooltip: { enabled: false } } }
    });
  } else if (canvasEl && !window.Chart) {
    log("# Chart.js not loaded — pie chart disabled", true);
  }

  document.querySelectorAll(".engine-radio[data-target]").forEach(button => {
    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.target);
      if (!target) return;
      document.querySelectorAll(".engine-radio[data-target]").forEach(other => {
        const selected = other === button;
        other.setAttribute("aria-pressed", String(selected));
        other.setAttribute("aria-expanded", String(selected));
        const otherTarget = document.getElementById(other.dataset.target);
        if (otherTarget) otherTarget.hidden = !selected;
      });

      const siteUrl = ($("site")?.value || "").trim();
      const status = target.querySelector(".service-key-status");
      if (!siteUrl) {
        if (status) {
          status.textContent = "Enter the website URL first.";
          status.classList.add("error");
        }
        log("# Enter the website URL before choosing a clicker.", true);
        return;
      }

      button.disabled = true;
      try {
        const result = await postJson(
          "/api/browser/prepare-clicker",
          { kind: button.dataset.kind, site_url: siteUrl },
          45000
        );
        if (status) {
          status.textContent = result.browser === "separate"
            ? "New browser ready. Log in there, then choose SOLO or HYBRID."
            : "Using the Launch browser. Choose SOLO or HYBRID.";
          status.classList.remove("error");
        }
        log(result.browser === "separate"
          ? `# ${esc(button.dataset.kind)} browser opened. Log in there, then start the clicker.`
          : `# ${esc(button.dataset.kind)} will use the Launch browser.`);
      } catch (error) {
        if (status) {
          status.textContent = error.message || "Unable to prepare the browser.";
          status.classList.add("error");
        }
        log(`# Browser setup failed: ${esc(error.message)}`, true);
      } finally {
        button.disabled = false;
      }
    });
  });

  /* Clicker controls */
  document.querySelectorAll(".dropdown").forEach(dd => {
    const group = dd.closest(".option-group");
    const groupName = group?.dataset.group || "";
    const kind = group?.querySelector("[data-kind]")?.dataset.kind || CLICKER_KIND[groupName];
    const urlInput = dd.querySelector(".url-input");
    const serviceKeyInput = dd.querySelector(".service-key-input");
    const serviceKeyStatus = dd.querySelector(".service-key-status");
    const setServiceKeyStatus = (message, state = "") => {
      if (!serviceKeyStatus) return;
      serviceKeyStatus.textContent = message;
      serviceKeyStatus.classList.toggle("error", state === "error");
      serviceKeyStatus.classList.toggle("success", state === "success");
    };

    if (urlInput) {
      urlInput.addEventListener("input", () => urlInput.classList.remove("need"));
    }

    serviceKeyInput?.addEventListener("input", () => setServiceKeyStatus(""));
    dd.querySelector(".service-key-toggle")?.addEventListener("click", (event) => {
      if (!serviceKeyInput) return;
      const toggle = event.currentTarget;
      const showKey = serviceKeyInput.type === "password";
      serviceKeyInput.type = showKey ? "text" : "password";
      toggle.setAttribute("aria-label", showKey ? "Hide service key" : "Show service key");
      toggle.setAttribute("aria-pressed", String(showKey));
      toggle.title = showKey ? "Hide service key" : "Show service key";
      const icon = toggle.querySelector("i");
      if (icon) {
        icon.classList.toggle("fa-eye", !showKey);
        icon.classList.toggle("fa-eye-slash", showKey);
      }
    });

    const startClicker = async (mode) => {
      const modeButtons = dd.querySelectorAll(".start-mode");
      modeButtons.forEach(button => { button.disabled = true; });
      if (matchTransitionInProgress) {
        log("# Wait for the current match transition to finish before starting a clicker.", true);
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      const currentSiteKey = ($("matchKey")?.value || "").trim();
      const currentServerKey = ($("entityKey")?.value || "").trim();
      if (!matchPairLocked || !lockedSiteMatchKey || !lockedServerMatchKey
        || currentSiteKey !== lockedSiteMatchKey || currentServerKey !== lockedServerMatchKey
        || ($("matchUrl")?.value || "").trim() !== verifiedMatchUrl) {
        log("# Verify both match IDs and lock the pair before starting a clicker.", true);
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      if (!S.active || S.matchKey !== lockedServerMatchKey) {
        log("# Activate the locked server match first, then start the clicker.", true);
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      const siteUrl = ($("site")?.value || "").trim();
      if (!siteUrl) {
        log("# Website URL required", true);
        $("site")?.classList.add("need");
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      const url = ($("matchUrl")?.value || urlInput?.value || "").trim();
      if (!url) {
        log(`# Match URL required for ${esc(groupName)}`, true);
        urlInput?.classList.add("need");
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      const serviceKey = (serviceKeyInput?.value || "").trim();
      if (!serviceKey) {
        setServiceKeyStatus("Enter the service key to continue.", "error");
        serviceKeyInput?.focus();
        modeButtons.forEach(button => { button.disabled = false; });
        return;
      }
      urlInput?.classList.remove("need");
      saveDropdownSetting(groupName, url, mode);
      setServiceKeyStatus("Validating key and starting clicker...");

      clickerStartsInFlight += 1;
      try {
        const r = await postJson("/api/clicker/start", {
          type: kind,
          mode,
          match_key: lockedServerMatchKey,
          site_url: siteUrl,
          match_url: url,
          service_key: serviceKey,
        });
        if (serviceKeyInput) serviceKeyInput.disabled = true;
        setServiceKeyStatus("Key verified.", "success");
        log(`# ${esc(groupName)} [${esc(mode)}] started pid=${r.pid} match=${esc(lockedServerMatchKey)}`);
      } catch (err) {
        setServiceKeyStatus(err.message || "Unable to start clicker.", "error");
        log(`# Start failed (${esc(groupName)}): ${esc(err.message)}`, true);
      } finally {
        clickerStartsInFlight -= 1;
        modeButtons.forEach(button => { button.disabled = false; });
      }
    };

    dd.querySelectorAll(".start-mode").forEach(button => {
      button.addEventListener("click", (e) => {
        e.preventDefault();
        startClicker(button.dataset.mode === "hybrid" ? "hybrid" : "solo");
      });
    });

    dd.querySelector(".edit")?.addEventListener("click", () => {
      if (serviceKeyInput) {
        serviceKeyInput.disabled = false;
        serviceKeyInput.focus();
      }
      setServiceKeyStatus("Edit the key, then choose SOLO or HYBRID.");
    });

    dd.querySelector(".stop")?.addEventListener("click", async () => {
      try {
        const r = await postJson("/api/clicker/stop", { type: kind });
        setServiceKeyStatus(r.stopped ? "Clicker stopped." : "No clicker is running.");
        log(`# Stop: ${esc(groupName)} → ` + (r.stopped ? "killed" : "not running"));
      } catch (err) {
        setServiceKeyStatus(err.message || "Unable to stop clicker.", "error");
        log(`# Stop failed (${esc(groupName)}): ${esc(err.message)}`, true);
      }
    });
  });

  $("bStop")?.addEventListener("click", stopEverything);
  const adminButton = $("bAdmin");
  const adminDropdown = $("adminDropdown");
  const adminWrap = adminButton?.closest(".admin-wrap");
  if (adminButton && adminDropdown && adminWrap) {
    const closeAdminDropdown = restoreFocus => {
      adminDropdown.hidden = true;
      adminButton.setAttribute("aria-expanded", "false");
      if (restoreFocus) adminButton.focus();
    };

    adminButton.addEventListener("click", () => {
      const willOpen = adminDropdown.hidden;
      adminDropdown.hidden = !willOpen;
      adminButton.setAttribute("aria-expanded", String(willOpen));
    });
    document.addEventListener("click", event => {
      if (!adminDropdown.hidden && !adminWrap.contains(event.target)) closeAdminDropdown(false);
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && !adminDropdown.hidden) closeAdminDropdown(true);
    });
  }

  $("bRestart")?.addEventListener("click", async () => {
    const button = $("bRestart");
    if (button) button.disabled = true;
    try {
      await stopAllClickers();
      log("# Kill: all clickers stopped and their browser tabs closed.");
    } catch (err) {
      log(`# Kill failed: ${esc(err.message)}`, true);
    } finally {
      if (button) button.disabled = false;
    }
  });
  $("bAuto")?.addEventListener("click", () => {
    S.auto = !S.auto;
    const btn = $("bAuto");
    if (btn) {
      btn.style.background = S.auto ? "var(--cyan)" : "";
      btn.style.color = S.auto ? "#000" : "";
    }
    if (S.auto && !S.started && S.pendingKey) activateMatch();
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      if (!LOCAL_WS_TOKEN) return;
      loadFixtures(true);
      refreshBrowserStatus();
      if (_pieData.dirty) _pieScheduleRaf();
      if (S.started && (!S.ws || S.ws.readyState !== WebSocket.OPEN)) startLiveListener();
    }
  });

  setBallIdle();
});