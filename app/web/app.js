const params = new URLSearchParams(location.search);
const incoming = params.get("token");
if (incoming) {
  localStorage.setItem("tvagent.token", incoming);
  // Do not leave the token in the address bar or browser history.
  params.delete("token");
  const rest = params.toString();
  history.replaceState(null, "", location.pathname + (rest ? `?${rest}` : ""));
}
let token = localStorage.getItem("tvagent.token") || "";

const $ = (id) => document.getElementById(id);

let online = false;
let shotBusy = false;
let shotUrl = null;
let apkFile = null;
let installing = false;
let activePane = "remote";

// ---------- helpers -------------------------------------------------------
function withToken(url) {
  if (!token) return url;
  const u = new URL(url, location.origin);
  u.searchParams.set("token", token);
  return u.toString();
}

function authHeaders(extra = {}) {
  const headers = { ...extra };
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

function handleUnauthorized() {
  localStorage.removeItem("tvagent.token");
  token = "";
  stopStatusRefresh();
  statusEvents?.close();
  statusEvents = null;
  clearTimeout(jobsTimer);
  clearTimeout(sourcesTimer);
  clearTimeout(logTimer);
  clearTimeout(trackTimer);
  clearTimeout(rateTimer);
  showGate();
}

async function api(path, options = {}) {
  const headers = authHeaders({
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...(options.headers || {}),
  });
  const res = await fetch(path, {
    ...options,
    headers,
  });
  if (res.status === 401) {
    handleUnauthorized();
    throw new Error("访问令牌无效或已过期，请重新认证");
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

let toastTimer = null;
function toast(message, isError = false) {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast show${isError ? " err" : ""}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = "toast"), 2200);
}

function escapeHtml(value) {
  return String(value).replace(
    /[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch])
  );
}

function humanSize(bytes) {
  if (bytes >= 1048576) return `${(bytes / 1048576).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

function humanDuration(seconds) {
  const total = Math.max(0, Math.round(seconds || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours) return `${hours} 小时 ${minutes} 分`;
  return `${minutes} 分`;
}

function renderKv(el, rows) {
  el.innerHTML = rows
    .map(
      ([key, value]) =>
        `<dt>${escapeHtml(key)}</dt><dd class="${value ? "" : "dim"}">${escapeHtml(
          value || "—"
        )}</dd>`
    )
    .join("");
}

// ---------- theme ---------------------------------------------------------
const THEME_KEY = "tvagent.theme";
const THEME_ORDER = ["auto", "light", "dark"];
const THEME_ICON = { auto: "◐", light: "☀", dark: "☾" };
const THEME_LABEL = { auto: "跟随系统", light: "浅色", dark: "深色" };
const LIGHT_QUERY = window.matchMedia("(prefers-color-scheme: light)");

let themeMode = localStorage.getItem(THEME_KEY) || "auto";

function applyTheme(mode) {
  themeMode = THEME_ORDER.includes(mode) ? mode : "auto";
  localStorage.setItem(THEME_KEY, themeMode);

  const light = themeMode === "light" || (themeMode === "auto" && LIGHT_QUERY.matches);
  document.documentElement.dataset.theme = light ? "light" : "dark";

  const btn = $("themeBtn");
  if (btn) {
    btn.textContent = THEME_ICON[themeMode];
    btn.title = `主题：${THEME_LABEL[themeMode]}`;
  }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = light ? "#f4f5f7" : "#121212";
}

$("themeBtn").addEventListener("click", () => {
  const next = THEME_ORDER[(THEME_ORDER.indexOf(themeMode) + 1) % THEME_ORDER.length];
  applyTheme(next);
});

// Only follow the OS while the user has not picked a fixed theme.
LIGHT_QUERY.addEventListener("change", () => {
  if (themeMode === "auto") applyTheme("auto");
});

applyTheme(themeMode);

// `?theme=light|dark|auto` overrides the remembered choice, for links and for
// taking screenshots of a specific theme.
const urlTheme = params.get("theme");
if (urlTheme) applyTheme(urlTheme);

// ---------- tabs ----------------------------------------------------------
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => switchPane(btn.dataset.pane));
});

function switchPane(pane) {
  activePane = pane;
  localStorage.setItem("tvagent.pane", pane);
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.pane === pane);
  });
  document.querySelectorAll(".pane").forEach((el) => {
    const on = el.dataset.pane === pane;
    el.hidden = !on;
    el.classList.toggle("is-active", on);
  });
  if (pane === "apps") loadApps();
  if (pane === "updates") loadSources();
  if (pane === "system") {
    runDiagnose();
    loadDeviceInfo();
    refreshStatus();
    loadLogTail();
    loadPresets();
    loadSnapshots();
    loadEventsHistory();
    loadSleep();
  }
}

// ---------- status --------------------------------------------------------
let statusTimer;
let statusRequest = null;
let statusEvents = null;

function setOnline(next, reason) {
  online = next;
  const pill = $("statusPill");
  pill.className = `status ${next ? "on" : "off"}`;
  $("stateText").textContent = next ? "在线" : "离线";

  document.querySelectorAll("[data-key]").forEach((btn) => {
    if (btn.dataset.key === "power") return;
    btn.disabled = !next;
  });
  const standbyBtn = $("standbyBtn");
  if (standbyBtn) standbyBtn.disabled = !next;
  const volSlider = $("volSlider");
  if (volSlider) volSlider.disabled = !next;

  const shotBtn = $("shotBtn");
  if (shotBtn) shotBtn.disabled = !next || shotBusy;
  const shotNote = $("shotNote");
  if (shotNote) {
    shotNote.textContent = next ? "点了才抓，不自动刷新" : reason || "电视不可达";
  }

  const queueOpt = $("queueOpt");
  if (queueOpt) queueOpt.hidden = next || !apkFile;

  if (!next) {
    releaseShot();
    $("screenCard").classList.remove("live");
  }
}

function releaseShot() {
  if (shotUrl) {
    URL.revokeObjectURL(shotUrl);
    shotUrl = null;
  }
  $("shot").removeAttribute("src");
}

async function refreshStatus() {
  if (document.hidden || statusRequest) return;
  clearTimeout(statusTimer);
  const request = new AbortController();
  statusRequest = request;
  try {
    const data = await api("/api/status", { signal: request.signal });
    if (request.signal.aborted) return;
    if (!data.online) {
      setOnline(false, data.reason || "设备不可达");
      $("metaText").textContent = data.reason || "—";
      return;
    }
    setOnline(true);

    const bits = [];
    if (data.package) bits.push(data.package);
    if (data.volume !== null && data.volume !== undefined) {
      const maxSuffix = data.volume_max ? `/${data.volume_max}` : "";
      bits.push(`音量 ${data.volume}${maxSuffix}${data.muted ? " (静音)" : ""}`);
      const slider = $("volSlider");
      if (slider) {
        if (data.volume_max > 0) slider.max = String(data.volume_max);
        if (document.activeElement !== slider) {
          slider.value = String(data.volume);
          $("volVal").textContent = `${data.volume}${maxSuffix}`;
        }
      }
    }
    if (data.storage_used_pct !== null) bits.push(`存储 ${data.storage_used_pct}%`);
    $("metaText").textContent = bits.join(" · ") || "—";

    if (activePane === "system") {
      renderStatusDetail(data);
    }
  } catch (err) {
    if (request.signal.aborted) return;
    setOnline(false, err.message);
    $("metaText").textContent = err.message;
  } finally {
    if (statusRequest === request) {
      statusRequest = null;
      if (!document.hidden) {
        const standby = !online && statusEvents && statusEvents.readyState === EventSource.OPEN;
        statusTimer = setTimeout(refreshStatus, standby ? 30000 : 5000);
      }
    }
  }
}

function stopStatusRefresh() {
  clearTimeout(statusTimer);
  statusRequest?.abort();
  statusRequest = null;
}

function sseConnected() {
  return Boolean(statusEvents && statusEvents.readyState === EventSource.OPEN);
}

function syncStatusVisibility() {
  if (document.hidden) {
    stopStatusRefresh();
    statusEvents?.close();
    statusEvents = null;
    clearTimeout(jobsTimer);
    clearTimeout(sourcesTimer);
    clearTimeout(logTimer);
    return;
  }
  if (!statusEvents && window.EventSource) {
    const events = new EventSource(withToken("/api/events"));
    statusEvents = events;
    events.onmessage = ({ data }) => {
      if (events !== statusEvents) return;
      const evt = JSON.parse(data);
      const { kind, state } = evt;
      if (kind === "job.updated") {
        if (activePane === "apps") loadInstallJobs();
        if (activeTrackJob && evt.job_id === activeTrackJob.jobId) {
          activeTrackJob.trigger();
        }
        if (evt.status === "done") {
          clearIconCache();
          if (activePane === "apps") loadApps();
        }
        return;
      }
      if (kind === "transfer.updated") {
        if (activePane === "updates") loadSources();
        if (evt.delivery?.state === "done") {
          clearIconCache();
          if (activePane === "apps") loadApps();
        }
        return;
      }
      if (!state) return;
      if (state.online) {
        if (kind === "device.online") stopStatusRefresh();
        setOnline(true);
        refreshStatus();
      } else {
        stopStatusRefresh();
        setOnline(false, state.reason);
        $("metaText").textContent = state.reason || "设备不可达";
        // Periodically reconcile in case the stream misses a transition.
        statusTimer = setTimeout(refreshStatus, 30000);
      }
    };
  }
  refreshStatus();
}

function renderStatusDetail(data) {
  const uptime = data.uptime_s
    ? `${Math.floor(data.uptime_s / 3600)} 小时 ${Math.floor((data.uptime_s % 3600) / 60)} 分`
    : null;
  renderKv($("statusDetail"), [
    ["前台应用", data.package],
    ["Activity", data.activity],
    ["屏幕", data.screen === "on" ? "亮" : "灭"],
    [
      "音量",
      data.volume === null
        ? null
        : `${data.volume}${data.volume_max ? ` / ${data.volume_max}` : ""}${data.muted ? " (静音)" : ""}`,
    ],
    ["亮度", data.brightness === null ? null : String(data.brightness)],
    ["存储", data.storage_used_pct === null ? null : `${data.storage_used_pct}%`],
    ["CPU 温度", data.cpu_temp_c === null ? null : `${data.cpu_temp_c} °C`],
    ["运行时长", uptime],
    ["已连接通路", data.tv_inputs ? data.tv_inputs.join(", ") : null],
  ]);
}

// ---------- screenshot & touch tap ----------------------------------------
let shotDeviceSize = { width: 1920, height: 1080 };
let tapMode = false;
let tapDotTimer = null;

function syncTapModeBtn() {
  const btn = $("tapModeBtn");
  if (!btn) return;
  btn.classList.toggle("is-on", tapMode);
  btn.textContent = tapMode ? "触摸模式：开" : "点击重截";
}

async function grabShot() {
  if (shotBusy || !online) return;
  shotBusy = true;
  const btn = $("shotBtn");
  const note = $("shotNote");
  btn.disabled = true;
  btn.textContent = "截取中…";

  try {
    const res = await fetch(`/api/screenshot?fresh=1&t=${Date.now()}`, {
      headers: authHeaders(),
    });
    if (res.status === 401) {
      handleUnauthorized();
      throw new Error("访问令牌无效或已过期，请重新认证");
    }
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail || `HTTP ${res.status}`);
    }
    const dw = Number(res.headers.get("X-Device-Width"));
    const dh = Number(res.headers.get("X-Device-Height"));
    if (dw > 0 && dh > 0) shotDeviceSize = { width: dw, height: dh };
    const blob = await res.blob();
    const previous = shotUrl;
    shotUrl = URL.createObjectURL(blob);
    $("shot").src = shotUrl;
    if (previous) URL.revokeObjectURL(previous);
    $("screenCard").classList.add("live");
  } catch (err) {
    $("screenCard").classList.remove("live");
    note.textContent = err.message;
    toast(err.message, true);
  } finally {
    shotBusy = false;
    btn.disabled = false;
    btn.textContent = "截取画面";
  }
}

$("shotBtn").addEventListener("click", (event) => {
  event.stopPropagation();
  grabShot();
});

$("reshotBtn").addEventListener("click", (event) => {
  event.stopPropagation();
  grabShot();
});

$("tapModeBtn").addEventListener("click", (event) => {
  event.stopPropagation();
  tapMode = !tapMode;
  syncTapModeBtn();
  toast(tapMode ? "已切换为点击画面模拟触摸" : "已切换为点击画面重新截取");
});
syncTapModeBtn();

$("screenCard").addEventListener("click", async (event) => {
  if (!$("screenCard").classList.contains("live")) return;
  if (!tapMode) {
    grabShot();
    return;
  }
  const img = $("shot");
  const rect = img.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  // Compute actual rendered image box inside object-fit: contain.
  const imgRatio = (img.naturalWidth || shotDeviceSize.width) / (img.naturalHeight || shotDeviceSize.height);
  const boxRatio = rect.width / rect.height;
  let drawW = rect.width;
  let drawH = rect.height;
  let offsetX = 0;
  let offsetY = 0;
  if (imgRatio > boxRatio) {
    drawH = rect.width / imgRatio;
    offsetY = (rect.height - drawH) / 2;
  } else {
    drawW = rect.height * imgRatio;
    offsetX = (rect.width - drawW) / 2;
  }
  const relX = (event.clientX - rect.left - offsetX) / drawW;
  const relY = (event.clientY - rect.top - offsetY) / drawH;
  if (relX < 0 || relX > 1 || relY < 0 || relY > 1) return;

  const x = Math.round(relX * shotDeviceSize.width);
  const y = Math.round(relY * shotDeviceSize.height);

  const cardRect = $("screenCard").getBoundingClientRect();
  const dot = $("tapDot");
  dot.style.left = `${event.clientX - cardRect.left}px`;
  dot.style.top = `${event.clientY - cardRect.top}px`;
  dot.hidden = false;
  clearTimeout(tapDotTimer);
  tapDotTimer = setTimeout(() => (dot.hidden = true), 500);

  try {
    await api("/api/tap", { method: "POST", body: JSON.stringify({ x, y }) });
  } catch (err) {
    toast(err.message, true);
  }
});

// ---------- remote keys, long-press repeat, volume, touchpad --------------
async function sendKey(name) {
  if (name === "power") {
    const ok = window.confirm(
      "确认发送电源键？如果电视进入待机，Wi-Fi 会断开，后续无法通过网络远程唤醒。"
    );
    if (!ok) return;
  }
  try {
    await api(`/api/key/${name}`, { method: "POST" });
  } catch (err) {
    toast(err.message, true);
  }
}

document.querySelectorAll("[data-key]").forEach((btn) => {
  const keyName = btn.dataset.key;
  if (btn.dataset.repeat === "1") {
    let holdTimer = null;
    let repeatTimer = null;
    let repeated = false;
    const stopRepeat = () => {
      clearTimeout(holdTimer);
      clearInterval(repeatTimer);
      holdTimer = null;
      repeatTimer = null;
    };
    btn.addEventListener("pointerdown", () => {
      if (btn.disabled) return;
      repeated = false;
      holdTimer = setTimeout(() => {
        repeated = true;
        sendKey(keyName);
        repeatTimer = setInterval(() => sendKey(keyName), 180);
      }, 400);
    });
    ["pointerup", "pointercancel", "pointerleave"].forEach((ev) =>
      btn.addEventListener(ev, stopRepeat)
    );
    btn.addEventListener("click", () => {
      if (repeated) {
        repeated = false;
        return;
      }
      sendKey(keyName);
    });
  } else {
    btn.addEventListener("click", () => sendKey(keyName));
  }
});

const volSlider = $("volSlider");
volSlider.addEventListener("input", () => {
  const maxSuffix = volSlider.max ? `/${volSlider.max}` : "";
  $("volVal").textContent = `${volSlider.value}${maxSuffix}`;
});
volSlider.addEventListener("change", async () => {
  const level = Number(volSlider.value);
  try {
    await api("/api/volume", { method: "POST", body: JSON.stringify({ level, stream: 3 }) });
  } catch (err) {
    toast(err.message, true);
  }
});

const touchpad = $("touchpad");
if (touchpad) {
  let sx = 0;
  let sy = 0;
  let active = false;
  touchpad.addEventListener("pointerdown", (event) => {
    if (!online) return;
    active = true;
    sx = event.clientX;
    sy = event.clientY;
    touchpad.setPointerCapture?.(event.pointerId);
  });
  touchpad.addEventListener("pointerup", (event) => {
    if (!active) return;
    active = false;
    const dx = event.clientX - sx;
    const dy = event.clientY - sy;
    const threshold = 28;
    if (Math.abs(dx) < threshold && Math.abs(dy) < threshold) {
      sendKey("ok");
    } else if (Math.abs(dx) > Math.abs(dy)) {
      sendKey(dx > 0 ? "right" : "left");
    } else {
      sendKey(dy > 0 ? "down" : "up");
    }
  });
  touchpad.addEventListener("pointercancel", () => {
    active = false;
  });
}

$("standbyBtn").addEventListener("click", async () => {
  const ok = window.confirm(
    "确认让电视立即待机（SLEEP）？待机后电视断网，无法远程唤醒，只能用物理遥控器开机。"
  );
  if (!ok) return;
  try {
    await api("/api/screen", { method: "POST", body: JSON.stringify({ on: false }) });
    toast("已发送待机指令");
  } catch (err) {
    toast(err.message, true);
  }
});

document.addEventListener("keydown", (event) => {
  const tag = (event.target.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  const map = {
    ArrowUp: "up",
    ArrowDown: "down",
    ArrowLeft: "left",
    ArrowRight: "right",
    Enter: "ok",
    Escape: "back",
    Backspace: "back",
    h: "home",
    H: "home",
    m: "mute",
  };
  const key = map[event.key];
  if (!key) return;
  event.preventDefault();
  sendKey(key);
});

$("typeForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("typeInput");
  const value = input.value;
  if (!value) return;
  try {
    await api("/api/text", { method: "POST", body: JSON.stringify({ value }) });
    input.value = "";
  } catch (err) {
    toast(err.message, true);
  }
});

$("pushVideoForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("pushVideoSrc");
  const btn = $("pushVideoBtn");
  const src = input.value.trim();
  if (!src) return;
  btn.disabled = true;
  btn.textContent = "推送中…";
  try {
    const res = await api("/api/push", {
      method: "POST",
      body: JSON.stringify({ kind: "video", src }),
    });
    toast(`已推送播放：${res.playing || src}`);
    input.value = "";
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "推送";
  }
});

// ---------- apps ----------------------------------------------------------
let appRetries = 0;
let cachedApps = [];
const iconBlobCache = new Map();

function clearIconCache(pkg = null) {
  if (pkg) {
    const existing = iconBlobCache.get(pkg);
    if (existing) URL.revokeObjectURL(existing);
    iconBlobCache.delete(pkg);
    return;
  }
  for (const url of iconBlobCache.values()) {
    if (url) URL.revokeObjectURL(url);
  }
  iconBlobCache.clear();
}

async function attachAppIcon(imgEl, pkg) {
  if (iconBlobCache.has(pkg)) {
    const cached = iconBlobCache.get(pkg);
    if (cached) imgEl.src = cached;
    else imgEl.remove();
    return;
  }
  try {
    const res = await fetch(`/api/apps/${encodeURIComponent(pkg)}/icon`, {
      headers: authHeaders(),
    });
    if (!res.ok) {
      iconBlobCache.set(pkg, null);
      imgEl.remove();
      return;
    }
    const url = URL.createObjectURL(await res.blob());
    iconBlobCache.set(pkg, url);
    imgEl.src = url;
  } catch {
    imgEl.remove();
  }
}

function renderAppsList() {
  const query = ($("appSearch")?.value || "").trim().toLowerCase();
  const filtered = query
    ? cachedApps.filter(
        (item) =>
          (item.label || "").toLowerCase().includes(query) ||
          item.package.toLowerCase().includes(query)
      )
    : cachedApps;
  $("appCount").textContent = cachedApps.length
    ? query
      ? `${filtered.length} / ${cachedApps.length} 个`
      : `${cachedApps.length} 个`
    : "";
  const list = $("appList");
  list.innerHTML = "";
  if (!filtered.length) {
    list.innerHTML = '<div class="empty">没有匹配的应用</div>';
    return;
  }
  filtered.forEach(({ package: pkg, label, version, disabled, icon }) => {
    const card = document.createElement("div");
    card.className = `app-card${disabled ? " is-disabled" : ""}`;

    const main = document.createElement("button");
    main.className = "key app";
    if (icon) {
      const iconImg = document.createElement("img");
      iconImg.className = "app-icon";
      iconImg.alt = "";
      iconImg.loading = "lazy";
      main.appendChild(iconImg);
      attachAppIcon(iconImg, pkg);
    }
    const textWrap = document.createElement("span");
    textWrap.className = "app-text";
    const title = document.createElement("span");
    title.className = "app-title";
    title.textContent = label || pkg;
    textWrap.appendChild(title);
    if (disabled || version) {
      const sub = document.createElement("span");
      sub.className = "app-sub";
      const parts = [];
      if (version) parts.push(`v${version}`);
      if (disabled) parts.push("已停用");
      sub.textContent = parts.join(" · ");
      textWrap.appendChild(sub);
    }
    main.appendChild(textWrap);
    main.title = disabled ? `${pkg}（已停用）` : pkg;
    main.disabled = !!disabled;
    main.addEventListener("click", async () => {
      try {
        await api("/api/launch", { method: "POST", body: JSON.stringify({ package: pkg }) });
        toast(`启动 ${label || pkg}`);
      } catch (err) {
        toast(err.message, true);
      }
    });

    const more = document.createElement("button");
    more.className = "app-more";
    more.textContent = "⋯";
    more.title = "更多操作";
    more.setAttribute("aria-label", `对 ${label || pkg} 执行操作`);
    more.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleAppMenu(card, pkg, label, !!disabled);
    });

    card.append(main, more);
    list.appendChild(card);
  });
}

async function loadApps() {
  loadInstallJobs();
  try {
    const { apps, missing_labels: missing } = await api("/api/apps");
    cachedApps = apps;
    renderAppsList();

    if (missing > 0 && appRetries < 6) {
      appRetries += 1;
      setTimeout(loadApps, 8000);
    }
  } catch (err) {
    $("appCount").textContent = "";
    toast(err.message, true);
  }
}

$("appSearch")?.addEventListener("input", renderAppsList);

function closeAppMenus() {
  document.querySelectorAll(".app-menu").forEach((menu) => menu.remove());
}

function toggleAppMenu(card, pkg, label, disabled = false) {
  const existing = card.querySelector(".app-menu");
  closeAppMenus();
  if (existing) return;

  const name = label || pkg;
  const menu = document.createElement("div");
  menu.className = "app-menu";
  const toggleAction = disabled
    ? ["启用", "enable?enabled=true", `重新启用 ${name}？`]
    : ["停用", "enable?enabled=false", `停用 ${name}？它不会出现在电视桌面上。`];
  [
    ["强行停止", "force-stop", `强行停止 ${name}？`],
    toggleAction,
    ["清数据", "clear", `清除 ${name} 的全部数据？`],
    ["卸载", "uninstall", `从电视卸载 ${name}？`],
  ].forEach(([text, action, question]) => {
    const btn = document.createElement("button");
    btn.className = "key small";
    btn.textContent = text;
    btn.addEventListener("click", (event) => {
      event.stopPropagation();
      closeAppMenus();
      if (!window.confirm(question)) return;
      runAppAction(pkg, action, `${text} ${name}`);
    });
    menu.appendChild(btn);
  });
  card.appendChild(menu);
}

async function runAppAction(pkg, action, label) {
  try {
    const result = await api(`/api/apps/${encodeURIComponent(pkg)}/${action}`, {
      method: "POST",
    });
    if (!result.ok) throw new Error(result.output || "设备没有确认操作结果");
    if (action === "uninstall") clearIconCache(pkg);
    toast(`${label} 成功`);
    loadApps();
  } catch (err) {
    toast(err.message, true);
  }
}

document.addEventListener("click", closeAppMenus);

$("refreshAppsBtn").addEventListener("click", async (event) => {
  const btn = event.currentTarget;
  btn.disabled = true;
  btn.textContent = "刷新中…";
  toast("正在拉取 APK 解析应用信息，约需 20–40 秒…");
  try {
    const res = await api("/api/apps/refresh?force=1", { method: "POST" });
    clearIconCache();
    if (res.skipped) toast(res.skipped);
    else toast(`刷新完成：解析 ${res.resolved ?? 0}/${res.total ?? 0}`);
    await loadApps();
    await loadPkgOptions();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新缓存";
  }
});

// ---------- install -------------------------------------------------------
const dropzone = $("dropzone");
const apkInput = $("apkInput");

const JOB_LABEL = {
  pending: "已排队",
  running: "正在安装",
  done: "安装成功",
  failed: "安装失败",
};
let jobsBusy = false;
let jobsTimer;

async function loadInstallJobs() {
  if (activePane !== "apps" || document.hidden || jobsBusy) return;
  clearTimeout(jobsTimer);
  jobsBusy = true;
  const list = $("installJobs");
  const note = $("installJobsNote");
  try {
    const { jobs } = await api("/api/jobs");
    list.replaceChildren(...jobs.map((job) => {
      const row = document.createElement("li");
      const summary = document.createElement("div");
      summary.textContent = `#${job.id} · ${job.payload?.name || "APK"} · ${JOB_LABEL[job.status] || job.status}`;
      row.append(summary);
      const detail = document.createElement("div");
      detail.className = "note";
      const time = new Date(job.updated_at * 1000).toLocaleString();
      const extra = job.error || job.warning;
      detail.textContent = extra ? `${time} · ${extra}` : time;
      row.append(detail);
      return row;
    }));
    note.textContent = jobs.length ? "" : "暂无排队记录";
  } catch (err) {
    note.textContent = `获取安装记录失败：${err.message}`;
  } finally {
    jobsBusy = false;
    if (activePane === "apps" && !document.hidden) {
      // SSE job.updated drives immediate updates; keep only a slow safety poll.
      jobsTimer = setTimeout(loadInstallJobs, sseConnected() ? 30000 : 10000);
    }
  }
}

document.addEventListener("visibilitychange", loadInstallJobs);

function pickFile(file) {
  if (!file || installing) return;
  if (!file.name.toLowerCase().endsWith(".apk")) {
    toast("只支持 .apk 文件", true);
    return;
  }
  apkFile = file;
  $("fileName").textContent = file.name;
  $("fileSize").textContent = humanSize(file.size);
  $("fileRow").hidden = false;
  $("installResult").innerHTML = "";
  $("progressWrap").hidden = true;
  $("progressBar").style.width = "0%";
  $("queueOpt").hidden = online;
}

function clearFile() {
  apkFile = null;
  apkInput.value = "";
  $("fileRow").hidden = true;
  $("progressWrap").hidden = true;
  $("queueOpt").hidden = true;
}

function installFailed(message) {
  $("installResult").innerHTML =
    `<div class="line"><span class="mark bad">✗</span><span>${escapeHtml(message)}</span></div>`;
  $("progressWrap").hidden = true;
}

let trackTimer = null;
let activeTrackJob = null;

function trackJob(jobId) {
  clearTimeout(trackTimer);
  const started = Date.now();
  const target = $("installResult");

  const tick = async () => {
    clearTimeout(trackTimer);
    if (Date.now() - started > 5 * 60 * 1000) {
      installing = false;
      activeTrackJob = null;
      $("installBtn").disabled = false;
      $("clearBtn").disabled = false;
      installFailed("任务超时，请到排队记录里查看结果");
      return;
    }
    try {
      const { jobs } = await api("/api/jobs?limit=50");
      const job = jobs.find((item) => item.id === jobId);
      if (!job) {
        installing = false;
        activeTrackJob = null;
        $("installBtn").disabled = false;
        $("clearBtn").disabled = false;
        installFailed(`任务 #${jobId} 已不存在`);
        return;
      }
      const seconds = Math.round((Date.now() - started) / 1000);
      const label = JOB_LABEL[job.status] || job.status;
      target.innerHTML =
        `<div class="line"><span class="mark">·</span>` +
        `<span>#${job.id} ${escapeHtml(label)}（${seconds}s）</span></div>` +
        (job.error ? `<div class="warn">${escapeHtml(job.error)}</div>` : "") +
        (job.warning ? `<div class="warn">${escapeHtml(job.warning)}</div>` : "");
      if (job.status === "done" || job.status === "failed") {
        installing = false;
        activeTrackJob = null;
        $("installBtn").disabled = false;
        $("clearBtn").disabled = false;
        $("progressWrap").hidden = true;
        if (job.status === "done") {
          toast(job.warning ? "安装完成，但安装器未恢复" : "安装完成", !!job.warning);
          clearFile();
          loadApps();
        } else {
          toast("安装失败", true);
          loadInstallJobs();
        }
        return;
      }
      trackTimer = setTimeout(tick, sseConnected() ? 10000 : 3000);
    } catch {
      trackTimer = setTimeout(tick, 6000);
    }
  };
  activeTrackJob = { jobId, trigger: tick };
  tick();
}

function installApk() {
  if (!apkFile || installing) return;
  const queue = !online && $("queueChk").checked;

  installing = true;
  $("installBtn").disabled = true;
  $("clearBtn").disabled = true;
  $("progressWrap").hidden = false;
  $("progressBar").style.width = "0%";
  $("installResult").innerHTML =
    `<div class="line"><span class="mark">·</span><span>正在上传…</span></div>`;

  const xhr = new XMLHttpRequest();
  xhr.open("POST", `/api/install${queue ? "?queue=true" : ""}`);
  if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);

  xhr.upload.onprogress = (event) => {
    if (event.lengthComputable) {
      $("progressBar").style.width = `${((event.loaded / event.total) * 100).toFixed(1)}%`;
    }
  };
  xhr.upload.onload = () => {
    $("installResult").innerHTML =
      `<div class="line"><span class="mark">·</span><span>上传完成，等待电视执行…</span></div>`;
  };
  xhr.onload = () => {
    if (xhr.status === 401) {
      installing = false;
      $("installBtn").disabled = false;
      $("clearBtn").disabled = false;
      handleUnauthorized();
      installFailed("访问令牌无效或已过期，请重新认证");
      return;
    }
    let body = {};
    try {
      body = JSON.parse(xhr.responseText);
    } catch {
      body = {};
    }
    if (xhr.status === 200 && body.queued && body.job_id) {
      $("progressBar").style.width = "100%";
      $("installResult").innerHTML =
        `<div class="line"><span class="mark">·</span><span>#${body.job_id} 已入队，开始安装…</span></div>`;
      toast(`已入队（#${body.job_id}）`);
      trackJob(body.job_id);
      return;
    }
    installing = false;
    $("installBtn").disabled = false;
    $("clearBtn").disabled = false;
    installFailed(body.detail || (xhr.status === 200 ? "无法确认安装结果" : `HTTP ${xhr.status}`));
  };
  xhr.onerror = () => {
    installing = false;
    $("installBtn").disabled = false;
    $("clearBtn").disabled = false;
    installFailed("上传失败，检查网络或容器状态");
  };

  const form = new FormData();
  form.append("file", apkFile);
  xhr.send(form);
}

dropzone.addEventListener("click", () => apkInput.click());
apkInput.addEventListener("change", () => pickFile(apkInput.files[0]));
["dragenter", "dragover"].forEach((name) =>
  dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    dropzone.classList.add("over");
  })
);
["dragleave", "drop"].forEach((name) =>
  dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    dropzone.classList.remove("over");
  })
);
dropzone.addEventListener("drop", (event) => pickFile(event.dataTransfer.files[0]));
$("installBtn").addEventListener("click", installApk);
$("clearBtn").addEventListener("click", clearFile);

// ---------- updates -------------------------------------------------------
const deliveryLabels = {
  downloading: "正在下载到宿主机", cached: "已缓存，待手动安装",
  waiting_tv: "已缓存，等待电视上线", queued: "已排队，等待安装",
  installing: "正在安装", done: "已完成", failed: "更新失败",
};

function sourceStatus(source) {
  if (!source.enabled) return `<span class="tag">已停用</span>`;
  const delivery = source.delivery;
  if (delivery && deliveryLabels[delivery.state] &&
      (delivery.state !== "done" || (!source.update_available && delivery.version === source.latest))) {
    return `<span class="${delivery.state === "failed" ? "err" : "ver"}">${deliveryLabels[delivery.state]}</span>`;
  }
  if (source.error) return `<span class="err">检查失败</span>`;

  // The version shown may come from the last successful read rather than a
  // live one; say so inline instead of refusing to judge.
  const stale = source.installed_stale === true;
  const hint = stale ? ` <span class="src-hint">按上次读数</span>` : "";
  if (source.update_available) return `<span class="new">有新版本</span>${hint}`;
  if (source.latest) return `<span>已是最新</span>${hint}`;
  return `<span>未检查</span>`;
}

function renderSource(source) {
  const name = source.label || source.package;
  const github = source.kind === "github";
  const current = github ? source.installed_tag || source.installed : source.installed;
  const versions = [`<span class="ver">${escapeHtml(current || "未安装")}</span>`];
  const target = github ? source.latest : source.apk_version || source.latest;
  if (target && target !== current) {
    versions.push(`<span class="arrow">→</span>`);
    versions.push(
      `<span class="${source.update_available ? "new" : "ver"}">${escapeHtml(target)}</span>`
    );
  }
  if (github && source.installed && source.installed_tag && source.installed !== source.installed_tag) {
    versions.push(`<span class="src-hint">电视版本 ${escapeHtml(source.installed)}</span>`);
  } else if (!github && source.apk_version && source.apk_version !== source.latest) {
    versions.push(`<span class="src-hint">发布标签 ${escapeHtml(source.latest)}</span>`);
  }
  // Two separate labels: the source type is always shown, and auto-install is
  // an extra badge. Merging them into one slot read as "this source is of type
  // automatic, the others are github".
  const tags = [`<span class="tag">${escapeHtml(source.kind)}</span>`];
  if (source.auto_install) {
    tags.push(`<span class="tag on" title="检测到新版本会自动安装">自动装</span>`);
  }
  if (source.include_prerelease) {
    tags.push(`<span class="tag" title="包含预发布版本">预发布</span>`);
  }

  const actions = [];
  const state = source.delivery?.state;
  if ((source.update_available || state === "cached" || state === "failed") && source.enabled &&
      !["downloading", "waiting_tv", "queued", "installing"].includes(state)) {
    const action = state === "failed" ? "重试" : state === "cached" ? "安装缓存" : "更新";
    actions.push(
      `<button class="key small primary" data-act="install" data-id="${source.id}">${action}</button>`
    );
  }
  actions.push(`<button class="key small" data-act="check" data-id="${source.id}">检查</button>`);
  actions.push(
    `<button class="key small" data-act="toggle-auto" data-id="${source.id}" data-val="${source.auto_install ? "0" : "1"}">${source.auto_install ? "关自动装" : "开自动装"}</button>`
  );
  actions.push(
    `<button class="key small" data-act="toggle-enabled" data-id="${source.id}" data-val="${source.enabled ? "0" : "1"}">${source.enabled ? "停用" : "启用"}</button>`
  );
  actions.push(`<button class="key small" data-act="edit" data-id="${source.id}">编辑</button>`);
  actions.push(
    `<button class="key small ghost" data-act="delete" data-id="${source.id}">删除</button>`
  );

  const error = [source.delivery?.error, source.error].filter(Boolean).join(" · ");
  const errLine = error ? `<div class="src-err">${escapeHtml(error)}</div>` : "";
  const warning = source.delivery?.warning;
  const warnLine = warning ? `<div class="src-warn">${escapeHtml(warning)}</div>` : "";
  const editing = editingSourceId === source.id;
  const editForm = editing
    ? `<form class="src-edit" data-edit-form="${source.id}">` +
      `<input name="spec" value="${escapeHtml(source.spec || "")}" placeholder="spec" required>` +
      `<input name="asset_pattern" value="${escapeHtml(source.asset_pattern || "")}" placeholder="asset_pattern（留空自动）">` +
      `<input name="version_regex" value="${escapeHtml(source.version_regex || "")}" placeholder="version_regex（可选）">` +
      `<label class="qopt"><input type="checkbox" name="include_prerelease"${source.include_prerelease ? " checked" : ""}> 预发布</label>` +
      `<label class="qopt"><input type="checkbox" name="auto_install"${source.auto_install ? " checked" : ""}> 自动装</label>` +
      `<label class="qopt"><input type="checkbox" name="enabled"${source.enabled ? " checked" : ""}> 启用</label>` +
      `<button class="key small primary" type="submit">保存</button>` +
      `<button class="key small ghost" type="button" data-act="cancel-edit" data-id="${source.id}">取消</button>` +
      `</form>`
    : "";

  return (
    `<div class="src-row">` +
    `<div class="src-main">` +
    `<div class="src-name">${escapeHtml(name)} ${tags.join(" ")}</div>` +
    `<div class="src-meta">${versions.join("")} · ${sourceStatus(source)}</div>` +
    errLine +
    warnLine +
    `</div>` +
    `<div class="src-actions">${actions.join("")}</div>` +
    editForm +
    `</div>`
  );
}

let rateTimer = null;

function renderRateBanner(rate) {
  const banner = $("rateBanner");
  const tab = document.querySelector('.tab[data-pane="updates"]');
  if (!rate || !rate.limited) {
    banner.hidden = true;
    if (tab) tab.classList.remove("alert");
    clearTimeout(rateTimer);
    rateTimer = null;
    return;
  }
  const reset = new Date(rate.reset_at * 1000);
  const when = reset.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  const minutes = Math.max(1, Math.round(rate.retry_in_seconds / 60));
  banner.hidden = false;
  banner.innerHTML =
    `<span>⏳</span><span>GitHub 接口配额已用完，<strong>${escapeHtml(when)}</strong>` +
    `（约 ${minutes} 分钟后）自动恢复。期间检查全部会失败，但已安装的应用不受影响。<br>` +
    `当前使用匿名调用（60 次/小时）；在 <code>.env</code> 里配置 ` +
    `<code>TVAGENT_GITHUB_TOKEN</code> 可提升到 5000 次/小时。</span>`;
  if (tab) tab.classList.add("alert");

  // Re-poll so the banner clears itself once the window rolls over.
  clearTimeout(rateTimer);
  rateTimer = setTimeout(loadSources, 60000);
}

let subscribedPackages = new Set();
let sourcesLoading = false;
let sourcesTimer = null;
let editingSourceId = null;
let cachedSources = [];

function scheduleSourcesFallback() {
  clearTimeout(sourcesTimer);
  if (activePane === "updates" && !document.hidden) {
    sourcesTimer = setTimeout(loadSources, sseConnected() ? 30000 : 12000);
  }
}

// Fill the package picker from the installed app list. Typing still works, so
// an app that is not installed yet can be subscribed ahead of time.
async function loadPkgOptions() {
  const list = $("pkgOptions");
  if (!list) return;
  try {
    const { apps } = await api("/api/apps");
    list.innerHTML = apps
      .map(
        (app) =>
          `<option value="${escapeHtml(app.package)}" label="${escapeHtml(
            app.label || app.package
          )}"></option>`
      )
      .join("");
  } catch {
    /* the datalist is a convenience; manual entry still works */
  }
}

async function loadSources({ forceRender = false } = {}) {
  if (sourcesLoading) return;
  sourcesLoading = true;
  try {
    const { sources, rate_limit: rateLimit } = await api("/api/sources");
    cachedSources = sources;
    subscribedPackages = new Set(sources.map((item) => item.package));
    renderRateBanner(rateLimit);
    if (!sources.length) {
      editingSourceId = null;
      $("sourceList").innerHTML =
        '<div class="empty">还没有订阅源，展开下面的「添加订阅源」。</div>';
      return;
    }
    // Keep the user's open edit form intact during background SSE/timer refreshes.
    if (editingSourceId === null || forceRender) {
      renderSourceList();
    }
  } catch (err) {
    if (editingSourceId === null || forceRender) {
      $("sourceList").innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
    }
  } finally {
    sourcesLoading = false;
    scheduleSourcesFallback();
  }
}

function renderSourceList() {
  $("sourceList").innerHTML = cachedSources.map(renderSource).join("");
  $("sourceList").querySelectorAll("[data-act]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = Number(btn.dataset.id);
      const act = btn.dataset.act;
      if (act === "check") checkSource(id, btn);
      else if (act === "install") installSource(id, btn);
      else if (act === "toggle-auto") patchSource(id, { auto_install: btn.dataset.val === "1" });
      else if (act === "toggle-enabled") patchSource(id, { enabled: btn.dataset.val === "1" });
      else if (act === "edit") {
        editingSourceId = editingSourceId === id ? null : id;
        renderSourceList();
      } else if (act === "cancel-edit") {
        editingSourceId = null;
        renderSourceList();
      } else if (act === "delete") deleteSource(id);
    });
  });
  $("sourceList").querySelectorAll("[data-edit-form]").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const id = Number(form.dataset.editForm);
      const body = {
        spec: form.elements.spec.value.trim(),
        asset_pattern: form.elements.asset_pattern.value.trim(),
        version_regex: form.elements.version_regex.value.trim(),
        include_prerelease: form.elements.include_prerelease.checked,
        auto_install: form.elements.auto_install.checked,
        enabled: form.elements.enabled.checked,
      };
      await patchSource(id, body, { closeEdit: true });
    });
  });
}

async function patchSource(id, fields, { closeEdit = false } = {}) {
  try {
    await api(`/api/sources/${id}`, {
      method: "PATCH",
      body: JSON.stringify(fields),
    });
    if (closeEdit) editingSourceId = null;
    toast("订阅源已更新");
    await loadSources({ forceRender: true });
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

async function checkSource(id, btn) {
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "检查中…";
  try {
    const result = await api(`/api/sources/${id}/check`, { method: "POST" });
    if (result.error) toast(result.error, true);
    else if (result.unknown) toast("已按上次记录检查，电视上线后核对版本");
    else if (result.update_available) {
      const target = result.kind === "github" ? result.latest : result.apk_version || result.latest;
      toast(`可更新到 ${target}`);
    }
    else toast("已是最新");
    await loadSources();
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
    btn.textContent = original;
  }
}

async function installSource(id, btn) {
  btn.disabled = true;
  btn.textContent = "提交中…";
  try {
    const result = await api(`/api/sources/${id}/install`, { method: "POST" });
    if (result.already_current) toast("已是最新");
    else if (result.delivery?.state) {
      toast(deliveryLabels[result.delivery.state] || "已转入后台执行");
    } else if (result.queued) toast("已转入后台下载/安装");
    else toast(`已完成，设备版本 ${result.installed}`);
    await loadSources();
  } catch (err) {
    toast(err.message, true);
    await loadSources();
  }
}

async function deleteSource(id) {
  if (!confirm("删除这个订阅源？不影响已安装的应用。")) return;
  try {
    await api(`/api/sources/${id}`, { method: "DELETE" });
    toast("已删除");
    await loadSources();
  } catch (err) {
    toast(err.message, true);
  }
}

$("checkAllBtn").addEventListener("click", async (event) => {
  const btn = event.currentTarget;
  btn.disabled = true;
  btn.textContent = "检查中…";
  try {
    const { results } = await api("/api/sources/check", { method: "POST" });
    const pending = results.filter((item) => item.update_available).length;
    toast(pending ? `${pending} 个应用有更新` : "全部已是最新");
    await loadSources();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "检查全部";
  }
});

$("addSourceForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const body = {
    package: $("srcPkg").value.trim(),
    kind: $("srcKind").value,
    spec: $("srcSpec").value.trim(),
    asset_pattern: $("srcPattern").value.trim(),
    version_regex: $("srcVerRegex").value.trim(),
    include_prerelease: $("srcPrerelease").checked,
    auto_install: $("srcAuto").checked,
  };
  try {
    if (subscribedPackages.has(body.package)) {
      toast("这个应用已经在订阅列表里了", true);
      return;
    }
    const { id } = await api("/api/sources", { method: "POST", body: JSON.stringify(body) });
    event.target.reset();
    toast("已添加，正在检查…");
    await api(`/api/sources/${id}/check`, { method: "POST" });
    await loadSources();
  } catch (err) {
    toast(err.message, true);
  }
});

// ---------- device / diagnosis -------------------------------------------
async function loadDeviceInfo() {
  const line = $("devLine");
  try {
    const info = await api("/api/device");
    const abi = info.abi || "arm64-v8a";
    if (line) {
      line.innerHTML =
        `<span>本机 ${escapeHtml(info.model || "未知机型")} · Android ${escapeHtml(
          info.android || "?"
        )} · ${escapeHtml(abi)}</span><br>` +
        `<span>留空即按 <b>${escapeHtml(abi)}</b> 自动挑包</span>`;
    }
    if (activePane === "system") {
      const probe = info.probe || {};
      renderKv($("deviceInfo"), [
        ["IP", `${info.ip}:${info.port}`],
        ["机型", info.model],
        ["系统", info.android ? `Android ${info.android}` : null],
        ["ABI", info.abi],
        ["ABI 列表", (info.abilist || []).join(", ")],
        ["本次在线", humanDuration(probe.online_seconds)],
        ["离线次数", String(probe.offline_count ?? 0)],
        [
          "最后离线",
          probe.last_offline_at
            ? new Date(probe.last_offline_at * 1000).toLocaleString()
            : null,
        ],
      ]);
    }
  } catch (err) {
    if (line) line.textContent = `本机信息读取失败：${err.message}`;
  }
}

let logTimer = null;

async function loadLogTail() {
  if (activePane !== "system" || document.hidden) return;
  clearTimeout(logTimer);
  try {
    const { lines } = await api("/api/logs/tail?lines=200");
    const box = $("logTail");
    box.textContent = lines.length ? lines.join("\n") : "（暂无日志）";
    box.scrollTop = box.scrollHeight;
  } catch (err) {
    $("logTail").textContent = `读取失败：${err.message}`;
  }
  if ($("logAuto").checked && activePane === "system" && !document.hidden) {
    logTimer = setTimeout(loadLogTail, 5000);
  }
}

async function loadSleep() {
  try {
    const { sleep_at: sleepAt } = await api("/api/schedule");
    $("sleepAt").value = sleepAt || "";
    $("sleepNote").textContent = sleepAt
      ? `每天 ${sleepAt} 发送待机；待机后电视断网，无法远程唤醒。`
      : "未启用。到点只发 SLEEP；待机后电视断网，无法远程唤醒。";
  } catch (err) {
    $("sleepNote").textContent = `读取失败：${err.message}`;
  }
}

async function saveSleep() {
  const btn = $("sleepSave");
  btn.disabled = true;
  try {
    const { sleep_at: sleepAt } = await api("/api/schedule", {
      method: "PUT",
      body: JSON.stringify({ sleep_at: $("sleepAt").value }),
    });
    toast(sleepAt ? `已设为每天 ${sleepAt} 待机` : "已取消定时待机");
    await loadSleep();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

$("logBtn").addEventListener("click", loadLogTail);
$("logAuto").addEventListener("change", () => {
  if ($("logAuto").checked) loadLogTail();
  else clearTimeout(logTimer);
});
$("sleepSave").addEventListener("click", saveSleep);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && activePane === "system") loadLogTail();
});

// ---------- archive log search / presets / home / events ------------------
$("archiveLogForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const btn = $("archiveLogBtn");
  btn.disabled = true;
  btn.textContent = "检索中…";
  try {
    const q = new URLSearchParams({
      needle: $("archiveNeedle").value.trim(),
      package: $("archivePkg").value.trim(),
      limit: String(Math.max(1, Math.min(2000, Number($("archiveLimit").value) || 200))),
    });
    const { count, lines } = await api(`/api/logs?${q.toString()}`);
    $("archiveLogCount").textContent = `${count} 行`;
    const out = $("archiveLogOut");
    out.textContent = lines.length ? lines.join("\n") : "（归档日志中无匹配结果）";
    out.scrollTop = out.scrollHeight;
  } catch (err) {
    $("archiveLogOut").textContent = `检索失败：${err.message}`;
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "检索";
  }
});

let loadedPresets = null;
async function loadPresets() {
  const sel = $("presetSelect");
  if (!sel || loadedPresets) return;
  try {
    const { presets } = await api("/api/presets");
    loadedPresets = presets;
    sel.innerHTML = Object.keys(presets)
      .map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`)
      .join("");
  } catch (err) {
    $("presetResult").innerHTML = `<div class="note">预设加载失败：${escapeHtml(err.message)}</div>`;
  }
}

$("presetForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = $("presetSelect").value;
  if (!name) return;
  const pkg = $("presetPkg").value.trim();
  const btn = $("presetRunBtn");
  btn.disabled = true;
  btn.textContent = "执行中…";
  try {
    const q = pkg ? `?package=${encodeURIComponent(pkg)}` : "";
    const { results } = await api(`/api/preset/${encodeURIComponent(name)}${q}`, { method: "POST" });
    $("presetResult").innerHTML = results
      .map(
        (r) =>
          `<div class="line"><span class="mark ${r.ok ? "ok" : "bad"}">${r.ok ? "✓" : "✗"}</span>` +
          `<div><div><code>${escapeHtml(r.cmd)}</code></div>` +
          (r.output ? `<div class="note">${escapeHtml(r.output)}</div>` : "") +
          `</div></div>`
      )
      .join("");
    toast(`预设 ${name} 执行完毕`);
  } catch (err) {
    $("presetResult").innerHTML = `<div class="warn">${escapeHtml(err.message)}</div>`;
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "执行预设";
  }
});

$("homeForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const component = $("homeComponent").value.trim();
  if (!component) return;
  const btn = $("homeSetBtn");
  btn.disabled = true;
  btn.textContent = "设置中…";
  try {
    const res = await api("/api/home", {
      method: "POST",
      body: JSON.stringify({ component }),
    });
    $("homeResult").innerHTML =
      `<div class="line"><span class="mark ${res.ok ? "ok" : "bad"}">${res.ok ? "✓" : "✗"}</span>` +
      `<span>${escapeHtml(res.component)}${res.output ? ` · ${escapeHtml(res.output)}` : ""}</span></div>`;
    toast(res.ok ? "默认桌面已更新" : "设置失败", !res.ok);
  } catch (err) {
    $("homeResult").innerHTML = `<div class="warn">${escapeHtml(err.message)}</div>`;
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "设为主桌面";
  }
});

const EVENT_LABEL = {
  "device.online": "设备上线",
  "device.offline": "设备离线",
  "device.sleep": "定时待机",
  "job.done": "装包完成",
  "job.failed": "装包失败",
  "update.available": "发现应用更新",
  "update.succeeded": "应用更新完成",
  "update.failed": "应用更新失败",
  "verifier.disabled": "安装器异常禁用",
  "snapshot.created": "创建配置快照",
  "snapshot.restored": "回滚配置快照",
};

const JOB_KIND_LABEL = {
  install: "安装 APK",
};

const EVENT_STAGE_LABEL = {
  download: "下载失败",
  install: "安装失败",
};

const EVENT_REASON_LABEL = {
  "tcp open": "端口正常",
  "tcp closed": "端口未响应（电视关机或断网）",
  starting: "初始化中",
};

const ADB_STATE_LABEL = {
  device: "ADB 已连接",
  offline: "ADB 离线",
  unknown: "ADB 未连接",
};

const EVENT_KEY_LABEL = {
  id: "编号",
  job_id: "任务编号",
  source_id: "订阅编号",
  kind: "类型",
  name: "名称",
  label: "应用",
  package: "包名",
  packages: "包名",
  version: "版本",
  installed: "当前版本",
  latest: "最新版本",
  requested: "目标版本",
  schedule: "计划时间",
  reason: "原因",
  adb_state: "连接状态",
  error: "失败原因",
  warning: "告警",
  sections: "回滚项",
};

function formatEventDetail(evt) {
  const p = evt.payload || {};
  const kind = evt.kind;
  const parts = [];

  if (kind === "job.done" || kind === "job.failed") {
    if (p.id !== undefined && p.id !== null) parts.push(`任务 #${p.id}`);
    if (p.kind) parts.push(JOB_KIND_LABEL[p.kind] || p.kind);
    const appText = p.label
      ? `${p.label}${p.version ? ` v${p.version}` : ""}`
      : p.name || p.package;
    if (appText) parts.push(appText);
    if (p.label && p.name && p.name !== p.label) parts.push(p.name);
    if (p.warning) parts.push(`告警：${p.warning}`);
    if (p.error) parts.push(`原因：${p.error}`);
    return parts.join(" · ");
  }

  if (kind === "update.available" || kind === "update.succeeded" || kind === "update.failed") {
    parts.push(p.auto ? "自动更新" : "手动订阅");
    const appName = p.label
      ? `${p.label}${p.package ? `（${p.package}）` : ""}`
      : p.package || (p.source_id ? `订阅 #${p.source_id}` : "");
    if (appName) parts.push(appName);
    if (kind === "update.available") {
      parts.push(`${p.installed || "未安装"} → ${p.latest || "未知"}`);
    } else if (kind === "update.succeeded") {
      const ver = p.version || p.requested;
      if (ver) parts.push(`已更新至 ${ver}`);
      if (p.warning) parts.push(`告警：${p.warning}`);
    } else {
      if (p.version) parts.push(`目标 ${p.version}`);
      const stagePrefix = EVENT_STAGE_LABEL[p.stage] || "失败原因";
      if (p.error) parts.push(`${stagePrefix}：${p.error}`);
    }
    return parts.join(" · ");
  }

  if (kind === "device.online" || kind === "device.offline") {
    if (p.reason) parts.push(EVENT_REASON_LABEL[p.reason] || p.reason);
    if (p.adb_state) parts.push(ADB_STATE_LABEL[p.adb_state] || `ADB 状态：${p.adb_state}`);
    return parts.join(" · ");
  }

  if (kind === "device.sleep") {
    if (p.schedule) parts.push(`计划时间 ${p.schedule}`);
    return parts.join(" · ");
  }

  if (kind === "verifier.disabled") {
    if (Array.isArray(p.packages) && p.packages.length) {
      parts.push(`被禁用安装器：${p.packages.join("、")}`);
    }
    if (p.job_id) parts.push(`任务 #${p.job_id}`);
    if (p.package) parts.push(`应用 ${p.package}`);
    if (p.warning) parts.push(p.warning);
    return parts.join(" · ");
  }

  if (kind === "snapshot.created" || kind === "snapshot.restored") {
    if (p.id !== undefined && p.id !== null) parts.push(`快照 #${p.id}`);
    if (p.name) parts.push(p.name);
    if (Array.isArray(p.sections) && p.sections.length) {
      const secMap = Object.fromEntries(SNAP_SECTIONS);
      parts.push(`回滚项：${p.sections.map((s) => secMap[s] || s).join("、")}`);
    }
    return parts.join(" · ");
  }

  return Object.entries(p)
    .filter(([k, v]) => k !== "at" && v !== null && v !== undefined && v !== "")
    .map(([k, v]) => {
      const keyName = EVENT_KEY_LABEL[k] || k;
      const val = Array.isArray(v) ? v.join("、") : v;
      return `${keyName}：${val}`;
    })
    .join(" · ");
}

// ---------- snapshots & selective rollback --------------------------------
const SNAP_SECTIONS = [
  ["home", "默认桌面"],
  ["apps_disabled", "应用启停状态"],
  ["settings", "关键系统设置"],
  ["appops", "关键应用权限"],
  ["sources", "更新订阅源"],
];

async function loadSnapshots() {
  const list = $("snapList");
  if (!list) return;
  try {
    const { snapshots } = await api("/api/snapshots");
    if (!snapshots.length) {
      list.innerHTML = '<div class="empty">暂无配置快照，点击上方「保存当前快照」。</div>';
      return;
    }
    list.innerHTML = snapshots
      .map((s) => {
        const ts = new Date(s.created_at * 1000).toLocaleString();
        const sum = s.summary || {};
        return (
          `<div class="src-row">` +
          `<div class="src-main">` +
          `<div class="src-name">#${s.id} ${escapeHtml(s.name)}</div>` +
          `<div class="src-meta">${escapeHtml(ts)} · 桌面 ${escapeHtml(sum.home || "未知")} · 停用 ${sum.disabled_count ?? 0} · 订阅 ${sum.sources_count ?? 0}</div>` +
          `</div>` +
          `<div class="src-actions">` +
          `<button class="key small" data-snap-act="diff" data-id="${s.id}">对比 / 回滚</button>` +
          `<button class="key small" data-snap-act="export" data-id="${s.id}">导出</button>` +
          `<button class="key small ghost" data-snap-act="delete" data-id="${s.id}">删除</button>` +
          `</div>` +
          `</div>`
        );
      })
      .join("");
    list.querySelectorAll("[data-snap-act]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = Number(btn.dataset.id);
        const act = btn.dataset.snapAct;
        if (act === "diff") diffSnapshot(id);
        else if (act === "export") exportSnapshot(id);
        else if (act === "delete") deleteSnapshot(id);
      });
    });
  } catch (err) {
    list.innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
  }
}

$("snapCreateForm")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const btn = $("snapCreateBtn");
  btn.disabled = true;
  btn.textContent = "采集中…";
  try {
    const name = $("snapName").value.trim();
    const res = await api("/api/snapshots", {
      method: "POST",
      body: JSON.stringify({ name }),
    });
    $("snapName").value = "";
    toast(`已保存快照 #${res.id}`);
    await loadSnapshots();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存当前快照";
  }
});

$("snapRefreshBtn")?.addEventListener("click", loadSnapshots);

async function exportSnapshot(id) {
  try {
    const snap = await api(`/api/snapshots/${id}`);
    const blob = new Blob([JSON.stringify(snap, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `tvagent-snapshot-${id}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (err) {
    toast(err.message, true);
  }
}

async function deleteSnapshot(id) {
  if (!window.confirm(`删除快照 #${id}？`)) return;
  try {
    await api(`/api/snapshots/${id}`, { method: "DELETE" });
    $("snapDiffOut").innerHTML = "";
    toast("快照已删除");
    await loadSnapshots();
  } catch (err) {
    toast(err.message, true);
  }
}

async function diffSnapshot(id) {
  const box = $("snapDiffOut");
  box.innerHTML = '<div class="note">正在对比当前设备配置…</div>';
  try {
    const res = await api(`/api/snapshots/${id}/diff`);
    const diff = res.diff || {};
    const rows = SNAP_SECTIONS.map(([key, label]) => {
      const item = diff[key] || {};
      const changed = Boolean(item.changed);
      let detail = changed ? "有差异" : "一致";
      if (key === "home" && changed) detail = `${item.current || "无"} → ${item.saved || "无"}`;
      else if (key === "apps_disabled" && changed) {
        detail = `需停用 ${(item.to_disable || []).length} / 需启用 ${(item.to_enable || []).length}`;
      } else if (key === "settings" && changed) detail = `${(item.changes || []).length} 项设置不同`;
      else if (key === "appops" && changed) detail = `${(item.changes || []).length} 项权限不同`;
      else if (key === "sources" && changed) detail = `当前 ${item.current_count} → 快照 ${item.saved_count}`;
      return (
        `<div class="line">` +
        `<label class="qopt"><input type="checkbox" name="sec" value="${key}"${changed ? " checked" : ""}> ${escapeHtml(label)}</label>` +
        `<span class="note" style="margin-left:auto">${escapeHtml(detail)}</span>` +
        `</div>`
      );
    }).join("");
    box.innerHTML =
      `<form id="snapRestoreForm">` +
      `<div class="note" style="margin-bottom:6px">快照 #${res.id}（${escapeHtml(res.name)}）对比结果：勾选需要回滚的项</div>` +
      rows +
      `<div style="margin-top:8px;display:flex;gap:8px">` +
      `<button class="key small primary" type="submit">执行选择性回滚</button>` +
      `<button class="key small ghost" type="button" id="snapCloseDiff">收起</button>` +
      `</div></form>`;
    $("snapCloseDiff").addEventListener("click", () => (box.innerHTML = ""));
    $("snapRestoreForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const sections = [...event.target.querySelectorAll('input[name="sec"]:checked')].map(
        (el) => el.value
      );
      if (!sections.length) {
        toast("请至少勾选一项要回滚的配置", true);
        return;
      }
      if (!window.confirm(`确认将快照 #${res.id} 的 [${sections.join(", ")}] 回滚到设备？`)) return;
      try {
        const out = await api(`/api/snapshots/${id}/restore`, {
          method: "POST",
          body: JSON.stringify({ sections }),
        });
        toast(`快照 #${out.id} 回滚完成`);
        diffSnapshot(id);
        loadApps();
        loadSources();
      } catch (err) {
        toast(err.message, true);
      }
    });
  } catch (err) {
    box.innerHTML = `<div class="warn">${escapeHtml(err.message)}</div>`;
  }
}

async function loadEventsHistory() {
  const list = $("eventsList");
  const note = $("eventsNote");
  if (!list) return;
  try {
    const { events } = await api("/api/events/history?limit=40");
    list.replaceChildren(
      ...events.map((evt) => {
        const li = document.createElement("li");
        const title = document.createElement("div");
        const label = EVENT_LABEL[evt.kind] || evt.kind;
        const ts = new Date(evt.ts * 1000).toLocaleString();
        title.textContent = `${label} · ${ts}`;
        li.append(title);
        const detailText = formatEventDetail(evt);
        if (detailText) {
          const detail = document.createElement("div");
          detail.className = "note";
          detail.textContent = detailText;
          li.append(detail);
        }
        return li;
      })
    );
    note.textContent = events.length ? "" : "暂无历史事件";
  } catch (err) {
    note.textContent = `读取事件失败：${err.message}`;
  }
}

$("eventsRefreshBtn").addEventListener("click", loadEventsHistory);

function renderDiagnosis(diag) {
  const rows = diag.checks
    .map(
      (check) =>
        `<div class="diag-row"><span class="mark ${check.ok ? "ok" : "bad"}">${check.ok ? "✓" : "✗"}</span>` +
        `<span class="lbl">${escapeHtml(check.label)}</span>` +
        `<span class="detail">${escapeHtml(check.detail)}</span></div>`
    )
    .join("");
  const verdict =
    `<div class="diag-verdict ${diag.healthy ? "good" : "bad"}">${escapeHtml(diag.verdict)}</div>`;
  $("diagRows").innerHTML = rows + verdict;

  const repairBtn = $("repairBtn");
  repairBtn.hidden = !diag.can_repair;
  repairBtn.disabled = false;
  repairBtn.textContent = "一键修复";

  const verifierBtn = $("verifierBtn");
  const hasDisabledVerifier = Array.isArray(diag.verifier_disabled) && diag.verifier_disabled.length > 0;
  verifierBtn.hidden = !hasDisabledVerifier;
  verifierBtn.disabled = false;
  verifierBtn.textContent = "恢复安装器";

  $("diagHint").textContent = diag.hint || "";
}

async function runDiagnose() {
  $("diagRows").innerHTML = '<div class="diag-row"><span class="detail">检测中…</span></div>';
  $("repairBtn").hidden = true;
  $("verifierBtn").hidden = true;
  $("diagHint").textContent = "";
  try {
    renderDiagnosis(await api("/api/diagnose"));
  } catch (err) {
    $("diagRows").innerHTML =
      `<div class="diag-row"><span class="mark bad">✗</span><span>${escapeHtml(err.message)}</span></div>`;
  }
}

async function runRestoreVerifier() {
  const btn = $("verifierBtn");
  btn.disabled = true;
  btn.textContent = "恢复中…";
  try {
    const result = await api("/api/repair/verifier", { method: "POST" });
    if (result.diagnosis) renderDiagnosis(result.diagnosis);
    toast(result.ok ? "安装器已恢复启用" : "部分安装器恢复失败，请检查诊断信息", !result.ok);
  } catch (err) {
    btn.disabled = false;
    btn.textContent = "恢复安装器";
    toast(err.message, true);
  }
}

async function runRepair() {
  const btn = $("repairBtn");
  btn.disabled = true;
  btn.textContent = "修复中…";
  $("diagHint").textContent = "正在调用宿主机的 tv_connect.sh…";
  try {
    const result = await api("/api/repair", { method: "POST" });
    renderDiagnosis(result.diagnosis);
    const scriptNote = result.script_output ? `脚本输出：${result.script_output}` : "";
    toast(result.fixed ? "连接已恢复" : scriptNote || "修复未生效，请查看诊断结果");
    refreshStatus();
    loadDeviceInfo();
  } catch (err) {
    btn.disabled = false;
    btn.textContent = "一键修复";
    $("diagHint").textContent = err.message;
    toast(err.message, true);
  }
}

$("diagBtn").addEventListener("click", runDiagnose);
$("repairBtn").addEventListener("click", runRepair);
$("verifierBtn").addEventListener("click", runRestoreVerifier);

// ---------- boot ----------------------------------------------------------
// `?tab=updates` wins over the remembered pane so a link can deep-link.
const savedPane = params.get("tab") || localStorage.getItem("tvagent.pane") || "remote";

function showGate() {
  $("gate").hidden = false;
  $("gateInput").focus();
}

$("gateBtn").addEventListener("click", () => {
  const value = $("gateInput").value.trim();
  if (!value) return;
  localStorage.setItem("tvagent.token", value);
  location.reload();
});

$("gateInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") $("gateBtn").click();
});

(async function boot() {
  // Verify token upfront so a missing or stale token prompts the gate cleanly
  // instead of spraying 401 errors across every panel.
  try {
    const probe = await fetch("/api/health", { headers: authHeaders() });
    if (probe.status === 401) {
      handleUnauthorized();
      return;
    }
  } catch {
    /* network trouble is not an auth problem; let the normal flow report it */
  }

  switchPane(savedPane);
  document.addEventListener("visibilitychange", syncStatusVisibility);
  syncStatusVisibility();
  // Always fetch sources once: the rate-limit banner and the tab dot need to be
  // correct even when the user is not on that pane.
  loadSources();
  loadPkgOptions();
  loadDeviceInfo();
})();
