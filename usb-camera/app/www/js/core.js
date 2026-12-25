import { showAuthLock } from "./settings.js";

export const BASE_PATH = (() => {
  let p = window.location.pathname || "/";
  if (p.endsWith("/index.html")) p = p.slice(0, -"/index.html".length);
  return p.replace(/\/+$/, "");
})();

export const apiUrl = (sub) => `${BASE_PATH}${sub.startsWith("/") ? sub : "/" + sub}`;

export const mediaUrl = (sub) => {
  const base = apiUrl(sub);
  if (!state.authEnabled || base.includes("ticket=") || base.includes("token=")) return base;
  if (state.mediaTicket) {
    return `${base}${base.includes("?") ? "&" : "?"}ticket=${encodeURIComponent(state.mediaTicket)}`;
  }
  if (state.authSessionMinutes <= 0 && state.authToken) {
    return `${base}${base.includes("?") ? "&" : "?"}token=${encodeURIComponent(state.authToken)}`;
  }
  return base;
};

export const wsStreamUrl = (params) => {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const qsObj = { ...params };
  if (state.authEnabled) {
    if (state.mediaTicket) qsObj.ticket = state.mediaTicket;
    else if (state.authSessionMinutes <= 0 && state.authToken) qsObj.token = state.authToken;
  }
  const qs = new URLSearchParams(qsObj).toString();
  return `${proto}//${window.location.host}${BASE_PATH}/ws/stream?${qs}`;
};

export function safeReadToken() {
  try {
    return localStorage.getItem("usbcam_auth_token") || "";
  } catch (_e) {
    return "";
  }
}

export function safeSaveToken(tok, persist = true) {
  state.authToken = tok || "";
  if (!tok) {
    state.mediaTicket = "";
    state.mediaTicketTs = 0;
  }
  try {
    if (tok && persist) localStorage.setItem("usbcam_auth_token", tok);
    else localStorage.removeItem("usbcam_auth_token");
  } catch (_e) {}
}

export async function refreshMediaTicket() {
  if (!state.authEnabled || !state.authUnlocked) {
    state.mediaTicket = "";
    state.mediaTicketTs = 0;
    return "";
  }
  try {
    const hdrs = { "Content-Type": "application/json" };
    if (state.authToken) hdrs["X-Auth-Token"] = state.authToken;
    const res = await fetch(apiUrl("/api/auth/ticket"), {
      method: "POST",
      headers: hdrs,
      body: "{}",
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.ok && data.ticket) {
      state.mediaTicket = String(data.ticket);
      state.mediaTicketTs = Date.now();
      return state.mediaTicket;
    }
  } catch (_e) {}
  return state.mediaTicket || "";
}

export async function ensureFreshMediaTicket(maxAgeMs = 15000) {
  if (!state.authEnabled || !state.authUnlocked) return "";
  if (state.mediaTicket && Date.now() - (state.mediaTicketTs || 0) < maxAgeMs) {
    return state.mediaTicket;
  }
  return refreshMediaTicket();
}

export function safeReadPreviewMode() {
  try {
    const val = localStorage.getItem("usbcam_preview_mode") || "mjpeg";
    return ["mjpeg", "eco", "mse", "webrtc"].includes(val) ? val : "mjpeg";
  } catch (_e) {
    return "mjpeg";
  }
}

export function safeSavePreviewMode(mode) {
  const clean = ["mjpeg", "eco", "mse", "webrtc"].includes(mode) ? mode : "mjpeg";
  state.previewMode = clean;
  try {
    localStorage.setItem("usbcam_preview_mode", clean);
  } catch (_e) {}
}

export function safeReadBrowserNotify() {
  try {
    return localStorage.getItem("usbcam_browser_notify") === "1";
  } catch (_e) {
    return false;
  }
}

export function safeSaveBrowserNotify(enabled) {
  state.browserNotifyEnabled = Boolean(enabled);
  try {
    if (enabled) localStorage.setItem("usbcam_browser_notify", "1");
    else localStorage.removeItem("usbcam_browser_notify");
  } catch (_e) {}
}

export const todayDateStr = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export const state = {
  activeTab: "live",
  activeSettingSection: "storage",
  statusPayload: null,
  cameras: [],
  fingerprint: "",
  selectedDevice: "",
  selectedFormat: "",
  selectedWidth: 1280,
  selectedHeight: 720,
  selectedFps: 30,
  actualFrameWidth: 0,
  actualFrameHeight: 0,
  applyingProfile: false,
  paused: false,
  flipH: false,
  flipV: false,
  rotateDeg: 0,
  showRoiPreview: false,
  showMotionDebug: false,
  showMotionChart: false,
  showAiDebug: false,
  ptzOpen: false,
  drawerCollapsed: window.innerWidth < 1200,
  ws: null,
  wsReconnectTimer: null,
  wsHeartbeatTimer: null,
  drawingFrame: false,
  pendingFrameBlob: null,
  sessionState: null,
  lastSessionId: "",
  lastStateSeq: 0,
  authEnabled: false,
  authUnlocked: true,
  authSessionMinutes: 0,
  hiddenAt: 0,
  unlockPin: "",
  unlockShowDigits: false,
  unlockLegacyMode: false,
  unlockBusy: false,
  authToken: safeReadToken(),
  mediaTicket: "",
  mediaTicketTs: 0,
  ticketRefreshTimer: null,
  pollTimersStarted: false,
  liveAudioOn: false,
  liveAudioAbort: null,
  liveAudioCtx: null,
  liveAudioNextTime: 0,
  previewMode: safeReadPreviewMode(),
  webrtcPc: null,
  h264PreviewToken: 0,
  h264WatchdogTimer: null,
  aiDetections: [],
  lastAiMeta: null,
  lastAiOverlayTs: 0,
  motionBoxes: [],
  lastMotionMeta: null,
  lastMotionOverlayTs: 0,
  motionHistory: [],
  dbgSensSaveTimer: null,
  dbgSensPending: false,
  overlayPruneTimer: null,
  recTickTimer: null,
  // Timeline
  tlDate: todayDateStr(),
  tlDevice: "",
  tlTags: [], // [] means all
  tlDates: [],
  tlItems: [],
  tlRulerItems: [],
  tlOffset: 0,
  tlHasMore: false,
  tlLimit: 60,
  tlLoadingMore: false,
  tlCounts: { all: 0, snapshot: 0, manual: 0, motion: 0, schedule: 0, ai_person: 0, ai_pet: 0, ai_vehicle: 0, ai_package: 0, ai_custom: 0 },
  recProfileScope: "",
  motionProfileScope: "",
  tlZoomHours: 24,
  tlWindowStartHour: 0,
  tlActiveItemId: "",
  // Settings working state
  roiPolygonsDraft: [],
  roiCurrentPoly: [],
  roiHoverPt: null,
  roiDrawMode: "poly", // "poly" | "rect"
  roiRectStart: null,
  roiRectEnd: null,
  roiInvertDraft: false,
  mobileFsActive: false,
  fsHudVisible: true,
  fsHudTimer: null,
  recordPending: false,
  aiPollTimer: null,
  rtspPollTimer: null,
  confirmCallback: null,
  confirmCancelCallback: null,
  confirmExtraCallback: null,
  settingsDirtySections: new Set(),
  settingsSaving: false,
  updateInfo: null,
  updateChecking: false,
  lastCreatedAgentSecret: "",
  lastCreatedAgentScope: "",
  lastAgentData: null,
  feishuBindPollTimer: null,
  feishuBindSessionId: "",
  notifyHistoryItems: [],
  notifyHistoryTotal: 0,
  notifyHistoryHasMore: false,
  notifyHistoryLoading: false,
  agentAuditExpanded: false,
  lastNotifyData: null,
  lastDebugReport: "",
  lastDebugFilename: "",
  gridMode: false,
  gridTiles: new Map(),
  browserNotifyEnabled: safeReadBrowserNotify(),
  lastBrowserNotifyTs: 0,
  swRegistration: null,
};

export const HISTORY_COLLAPSED_LIMIT = 5;

export const SAVEABLE_SECTIONS = new Set(["storage", "recording", "gpu", "motion", "ai", "rtsp", "notify", "mqtt", "agent"]);

export const SECTION_TITLES = {
  storage: "存储路径",
  recording: "定时录像",
  gpu: "硬件加速",
  motion: "移动侦测",
  ai: "AI 识别",
  rtsp: "RTSP 推流",
  notify: "报警与飞书",
  mqtt: "Home Assistant",
  agent: "Agent 访问",
};

export const $ = (id) => document.getElementById(id);

export function escapeHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function safeHttpUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  try {
    const u = new URL(s, window.location.origin);
    if (u.protocol === "http:" || u.protocol === "https:") return u.href;
  } catch (_e) {}
  return "";
}

export function wireSecretToggle(btnId, inpId) {
  const btn = $(btnId);
  const inp = $(inpId);
  if (!btn || !inp) return;
  btn.addEventListener("click", () => {
    const showing = inp.type === "text";
    inp.type = showing ? "password" : "text";
    btn.textContent = showing ? "显示" : "隐藏";
  });
}

export async function copyTextWithFeedback(text, label) {
  if (!text || text === "-") return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      toast(`已复制${label}`);
      return;
    }
  } catch (_e) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "readonly");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand && document.execCommand("copy");
    ta.remove();
    if (ok) {
      toast(`已复制${label}`);
      return;
    }
  } catch (_e2) {}
  toast(`复制失败，请手动选中${label}复制`, "warn");
}

export function setBtnLabel(btn, text) {
  if (!btn) return;
  const span = btn.querySelector(".dock-label");
  if (span) {
    span.textContent = text;
  } else {
    btn.textContent = text;
  }
}

export function setRecordBusy(busy, label = "") {
  state.recordPending = busy;
  [$("btnRecordToggle"), $("btnFsRec")].forEach((btn) => {
    if (!btn) return;
    btn.classList.toggle("is-busy", busy);
    btn.disabled = busy;
    if (busy && label) {
      setBtnLabel(btn, label);
    }
  });
}

export function toast(msg, kind = "ok") {
  const box = $("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

export async function apiJson(path, options = {}) {
  const hdrs = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.authToken) hdrs["X-Auth-Token"] = state.authToken;
  const res = await fetch(apiUrl(path), {
    headers: hdrs,
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && data.locked) {
    showAuthLock("会话已锁定或已过期，请重新输入访问密码");
  }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || data.message || `请求失败 (${res.status})`);
  }
  return data;
}

export function formatDuration(sec) {
  const total = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(total / 3600);
  const m = String(Math.floor((total % 3600) / 60)).padStart(2, "0");
  const s = String(total % 60).padStart(2, "0");
  return h > 0 ? `${h}:${m}:${s}` : `${m}:${s}`;
}

export function formatBytes(n) {
  if (!n) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatClock(ts) {
  if (!ts) return "--:--:--";
  const d = new Date(ts * 1000);
  return [d.getHours(), d.getMinutes(), d.getSeconds()]
    .map((v) => String(v).padStart(2, "0"))
    .join(":");
}

export function formatUnixTimeShort(ts) {
  const n = Number(ts || 0);
  if (!n) return "-";
  try {
    return new Date(n * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return String(n);
  }
}

export function primaryBadgeForItem(item) {
  const tags = item.tags || [];
  if (item.kind === "snapshot") return { label: "抓拍", cls: "tb-snapshot" };
  if (tags.includes("ai_person")) return { label: "AI 人形", cls: "tb-ai_person" };
  if (tags.includes("ai_vehicle")) return { label: "AI 车辆", cls: "tb-ai_vehicle" };
  if (tags.includes("ai_package")) return { label: "AI 包裹", cls: "tb-ai_package" };
  if (tags.includes("ai_pet")) return { label: "AI 宠物", cls: "tb-ai_pet" };
  if (tags.includes("ai_custom")) return { label: "AI 目标", cls: "tb-ai_custom" };
  if (item.trigger === "motion" || tags.includes("motion")) return { label: "移动侦测", cls: "tb-motion" };
  if (item.trigger === "schedule" || tags.includes("schedule")) return { label: "定时录像", cls: "tb-schedule" };
  return { label: "手动录像", cls: "tb-manual" };
}

export function thumbUrlForItem(item, fullRes = false) {
  if (item.kind === "snapshot") {
    const thumbSuffix = fullRes ? "" : "&thumb=1";
    return mediaUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}${thumbSuffix}`);
  }
  return mediaUrl(`/api/records/thumb?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
}

export function downloadUrlForItem(item) {
  if (item.kind === "snapshot") {
    return mediaUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
  }
  return mediaUrl(`/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
}

export function wireDialogDismissFallback(dialogEl) {
  if (!dialogEl) return;
  let downOutside = false;
  const isOutsideRect = (e) => {
    if (e.clientX === 0 && e.clientY === 0) return false;
    const r = dialogEl.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  dialogEl.addEventListener("pointerdown", (e) => {
    downOutside = e.target === dialogEl && isOutsideRect(e);
  });
  dialogEl.addEventListener("click", (e) => {
    const shouldClose = downOutside && e.target === dialogEl && isOutsideRect(e);
    downOutside = false;
    if (shouldClose) {
      dialogEl.close();
    }
  });
}

export function askConfirm(title, message, onConfirm, opts = {}) {
  const dlg = $("dlgConfirm");
  if (dlg.open && typeof state.confirmCancelCallback === "function") {
    const prevCancel = state.confirmCancelCallback;
    state.confirmCallback = null;
    state.confirmCancelCallback = null;
    state.confirmExtraCallback = null;
    prevCancel();
  }
  const msgEl = $("dlgConfirmMessage");
  const confirmBtn = $("btnDlgConfirm");
  const cancelBtn = $("btnDlgCancel");
  const extraBtn = $("btnDlgExtra");
  $("dlgConfirmTitle").textContent = title;
  msgEl.textContent = message;
  msgEl.style.whiteSpace = opts.multiline ? "pre-line" : "";
  const isDanger = opts.danger !== false;
  confirmBtn.textContent = opts.confirmText || "确认删除";
  confirmBtn.classList.toggle("btn-danger", isDanger);
  confirmBtn.classList.toggle("btn-primary", !isDanger);
  if (cancelBtn) cancelBtn.textContent = opts.cancelText || "取消";
  if (extraBtn) {
    const hasExtra = Boolean(opts.extraLabel && typeof opts.onExtra === "function");
    extraBtn.hidden = !hasExtra;
    extraBtn.textContent = hasExtra ? opts.extraLabel : "";
  }
  state.confirmCallback = onConfirm;
  state.confirmCancelCallback = typeof opts.onCancel === "function" ? opts.onCancel : null;
  state.confirmExtraCallback = typeof opts.onExtra === "function" ? opts.onExtra : null;
  if (!dlg.open) dlg.showModal();
}

export function askConfirmAsync(title, message, opts = {}) {
  return new Promise((resolve) => {
    askConfirm(title, message, () => resolve(true), { ...opts, onCancel: () => resolve(false) });
  });
}

export function openLightbox(src, caption) {
  const dlg = $("dlgLightbox");
  $("lightboxImg").src = src;
  $("lightboxCaption").textContent = caption || "";
  dlg.showModal();
}

export function renderHistoryToggle(wrapEl, listEl, totalCount, expanded, onToggle) {
  if (!wrapEl) return;
  wrapEl.innerHTML = "";
  const overflow = totalCount > HISTORY_COLLAPSED_LIMIT;
  if (listEl) listEl.classList.toggle("is-expanded", Boolean(expanded && overflow));
  wrapEl.hidden = !overflow;
  if (!overflow) return;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn btn-ghost btn-sm hist-toggle-btn";
  btn.textContent = expanded
    ? `收起（仅显示最新 ${HISTORY_COLLAPSED_LIMIT} 条）`
    : `展开其余 ${totalCount - HISTORY_COLLAPSED_LIMIT} 条（共保留最近 ${totalCount} 条）`;
  btn.addEventListener("click", onToggle);
  wrapEl.appendChild(btn);
}

export function readDismissedUpdateVersion() {
  try {
    return localStorage.getItem("usbcam_dismissed_update") || "";
  } catch (_e) {
    return "";
  }
}

export function saveDismissedUpdateVersion(ver) {
  try {
    if (ver) localStorage.setItem("usbcam_dismissed_update", String(ver));
    else localStorage.removeItem("usbcam_dismissed_update");
  } catch (_e) {}
}

export function renderUpdateUi(info) {
  state.updateInfo = info || null;
  const badge = $("aboutUpdateBadge");
  const desc = $("aboutUpdateDesc");
  const notes = $("aboutUpdateNotes");
  const dlLink = $("linkUpdateDownload");
  const relLink = $("linkUpdateRelease");
  const banner = $("updateBanner");
  const bannerText = $("updateBannerText");
  const hasUpdate = Boolean(info && info.has_update && info.latest_version);
  const dismissed = hasUpdate && readDismissedUpdateVersion() === info.latest_version;

  if (badge && desc && notes && dlLink && relLink) {
    if (!info) {
      badge.textContent = "未检测";
      badge.className = "status-badge";
      desc.textContent = "自动联网检查 GitHub Release 与应用源最新正式版";
      notes.hidden = true;
      dlLink.hidden = true;
      relLink.hidden = true;
    } else if (info.error && !info.latest_version) {
      badge.textContent = "检查失败";
      badge.className = "status-badge";
      desc.textContent = info.error;
      notes.hidden = true;
      dlLink.hidden = true;
      relLink.hidden = info.release_url ? false : true;
      if (info.release_url) relLink.href = info.release_url;
    } else if (hasUpdate) {
      badge.textContent = `发现 v${info.latest_version}`;
      badge.className = "status-badge busy";
      const pubText = info.published_at ? ` · 发布于 ${String(info.published_at).slice(0, 10)}` : "";
      desc.textContent = `当前版本 v${info.current_version}，最新正式版 v${info.latest_version}${pubText}`;
      if (info.changelog) {
        notes.textContent = info.changelog;
        notes.hidden = false;
      } else {
        notes.hidden = true;
      }
      if (info.download_url) {
        dlLink.href = info.download_url;
        dlLink.hidden = false;
      } else {
        dlLink.hidden = true;
      }
      if (info.release_url) {
        relLink.href = info.release_url;
        relLink.hidden = false;
      } else {
        relLink.hidden = true;
      }
    } else {
      badge.textContent = "已是最新";
      badge.className = "status-badge ready";
      desc.textContent = `当前已是最新版本 v${info.current_version}（远端最新 v${info.latest_version || info.current_version}）`;
      notes.hidden = true;
      dlLink.hidden = true;
      relLink.hidden = !info.release_url;
      if (info.release_url) relLink.href = info.release_url;
    }
  }

  if (banner && bannerText) {
    banner.hidden = !(hasUpdate && !dismissed);
    if (hasUpdate && !dismissed) {
      bannerText.textContent = `发现 USB摄像头 新版本 v${info.latest_version}（当前 v${info.current_version}）`;
    }
  }

  $("railVersion")?.classList.toggle("has-update", hasUpdate);
  $("mobileVerBadge")?.classList.toggle("has-update", hasUpdate);
  document.querySelector('.rail-btn[data-tab="settings"]')?.classList.toggle("has-update", hasUpdate && !dismissed);
  document.querySelector('.snav-btn[data-section="about"]')?.classList.toggle("has-update", hasUpdate);
}

export async function checkAppUpdate(force = false, silent = true) {
  if (state.updateChecking) return null;
  state.updateChecking = true;
  const btn = $("btnCheckUpdate");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "检查中...";
  }
  try {
    const data = await apiJson(`/api/update/check?force=${force ? 1 : 0}`);
    renderUpdateUi(data);
    if (!silent) {
      if (data.error && !data.latest_version) {
        toast(data.error, "warn");
      } else if (data.has_update) {
        toast(`发现新版本 v${data.latest_version}`, "ok");
      } else {
        toast(`当前已是最新版本 v${data.current_version}`, "ok");
      }
    }
    return data;
  } catch (err) {
    if (!silent) {
      toast(`检查更新失败: ${err.message}`, "err");
    }
    return null;
  } finally {
    state.updateChecking = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "检查更新";
    }
  }
}
