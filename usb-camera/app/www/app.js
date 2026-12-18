(() => {
  "use strict";

  const BASE_PATH = (() => {
    let p = window.location.pathname || "/";
    if (p.endsWith("/index.html")) p = p.slice(0, -"/index.html".length);
    return p.replace(/\/+$/, "");
  })();

  const apiUrl = (sub) => `${BASE_PATH}${sub.startsWith("/") ? sub : "/" + sub}`;
  const mediaUrl = (sub) => {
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
  const wsStreamUrl = (params) => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const qsObj = { ...params };
    if (state.authEnabled) {
      if (state.mediaTicket) qsObj.ticket = state.mediaTicket;
      else if (state.authSessionMinutes <= 0 && state.authToken) qsObj.token = state.authToken;
    }
    const qs = new URLSearchParams(qsObj).toString();
    return `${proto}//${window.location.host}${BASE_PATH}/ws/stream?${qs}`;
  };

  function safeReadToken() {
    try {
      return localStorage.getItem("usbcam_auth_token") || "";
    } catch (_e) {
      return "";
    }
  }

  function safeSaveToken(tok, persist = true) {
    state.authToken = tok || "";
    if (!tok) state.mediaTicket = "";
    try {
      if (tok && persist) localStorage.setItem("usbcam_auth_token", tok);
      else localStorage.removeItem("usbcam_auth_token");
    } catch (_e) {}
  }

  async function refreshMediaTicket() {
    if (!state.authEnabled || !state.authUnlocked) {
      state.mediaTicket = "";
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
        return state.mediaTicket;
      }
    } catch (_e) {}
    return state.mediaTicket || "";
  }

  const todayDateStr = () => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  };

  const state = {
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
    ticketRefreshTimer: null,
    pollTimersStarted: false,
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
    tlCounts: { all: 0, snapshot: 0, manual: 0, motion: 0, schedule: 0, ai_person: 0, ai_pet: 0 },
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
  };

  const HISTORY_COLLAPSED_LIMIT = 5;

  const SAVEABLE_SECTIONS = new Set(["storage", "recording", "gpu", "motion", "ai", "rtsp", "notify", "agent"]);
  const SECTION_TITLES = {
    storage: "存储路径",
    recording: "定时录像",
    gpu: "硬件加速",
    motion: "移动侦测",
    ai: "AI 识别",
    rtsp: "RTSP 推流",
    notify: "报警与飞书",
    agent: "Agent 访问",
  };

  const $ = (id) => document.getElementById(id);

  function setBtnLabel(btn, text) {
    if (!btn) return;
    const span = btn.querySelector(".dock-label");
    if (span) {
      span.textContent = text;
    } else {
      btn.textContent = text;
    }
  }

  function setRecordBusy(busy, label = "") {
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

  function toast(msg, kind = "ok") {
    const box = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  async function apiJson(path, options = {}) {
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

  function formatDuration(sec) {
    const total = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(total / 3600);
    const m = String(Math.floor((total % 3600) / 60)).padStart(2, "0");
    const s = String(total % 60).padStart(2, "0");
    return h > 0 ? `${h}:${m}:${s}` : `${m}:${s}`;
  }

  function formatBytes(n) {
    if (!n) return "0 B";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function formatClock(ts) {
    if (!ts) return "--:--:--";
    const d = new Date(ts * 1000);
    return [d.getHours(), d.getMinutes(), d.getSeconds()]
      .map((v) => String(v).padStart(2, "0"))
      .join(":");
  }

  function primaryBadgeForItem(item) {
    const tags = item.tags || [];
    if (item.kind === "snapshot") return { label: "抓拍", cls: "tb-snapshot" };
    if (tags.includes("ai_person")) return { label: "AI 人形", cls: "tb-ai_person" };
    if (tags.includes("ai_pet")) return { label: "AI 宠物", cls: "tb-ai_pet" };
    if (item.trigger === "motion" || tags.includes("motion")) return { label: "移动侦测", cls: "tb-motion" };
    if (item.trigger === "schedule" || tags.includes("schedule")) return { label: "定时录像", cls: "tb-schedule" };
    return { label: "手动录像", cls: "tb-manual" };
  }

  function thumbUrlForItem(item, fullRes = false) {
    if (item.kind === "snapshot") {
      const thumbSuffix = fullRes ? "" : "&thumb=1";
      return mediaUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}${thumbSuffix}`);
    }
    return mediaUrl(`/api/records/thumb?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
  }

  function downloadUrlForItem(item) {
    if (item.kind === "snapshot") {
      return mediaUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
    }
    return mediaUrl(`/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
  }

  // ---- Native Dialog Helpers ----
  function wireDialogDismissFallback(dialogEl) {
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

  function askConfirm(title, message, onConfirm) {
    const dlg = $("dlgConfirm");
    $("dlgConfirmTitle").textContent = title;
    $("dlgConfirmMessage").textContent = message;
    state.confirmCallback = onConfirm;
    dlg.showModal();
  }

  function openLightbox(src, caption) {
    const dlg = $("dlgLightbox");
    $("lightboxImg").src = src;
    $("lightboxCaption").textContent = caption || "";
    dlg.showModal();
  }

  function readDismissedUpdateVersion() {
    try {
      return localStorage.getItem("usbcam_dismissed_update") || "";
    } catch (_e) {
      return "";
    }
  }

  function saveDismissedUpdateVersion(ver) {
    try {
      if (ver) localStorage.setItem("usbcam_dismissed_update", String(ver));
      else localStorage.removeItem("usbcam_dismissed_update");
    } catch (_e) {}
  }

  function renderUpdateUi(info) {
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

  async function checkAppUpdate(force = false, silent = true) {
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

  // ---- Navigation ----
  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".rail-btn").forEach((btn) => {
      const active = btn.dataset.tab === tab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".view-pane").forEach((pane) => {
      pane.hidden = pane.id !== `view-${tab}`;
    });

    if (tab === "timeline") {
      loadTimeline();
    } else if (tab === "settings") {
      loadStatus(state.settingsDirtySections.size === 0);
      syncSettingsSaveBar();
    }
  }

  function syncSettingsSaveBar() {
    document.querySelectorAll(".snav-btn").forEach((b) => {
      b.classList.toggle("has-dirty", state.settingsDirtySections.has(b.dataset.section));
    });
    const bar = $("settingsSaveBar");
    if (!bar) return;
    const sec = state.activeSettingSection;
    const dirty = SAVEABLE_SECTIONS.has(sec) && state.settingsDirtySections.has(sec);
    bar.hidden = !dirty;
    if (dirty && $("settingsDirtyLabel")) {
      const title = SECTION_TITLES[sec] || "当前页面";
      $("settingsDirtyLabel").textContent = `${title} · 有未保存的更改`;
    }
  }

  function markSectionDirty(sec = state.activeSettingSection) {
    if (!SAVEABLE_SECTIONS.has(sec)) return;
    state.settingsDirtySections.add(sec);
    syncSettingsSaveBar();
  }

  function clearSectionDirty(sec) {
    state.settingsDirtySections.delete(sec);
    syncSettingsSaveBar();
  }

  function clearAllSettingsDirty() {
    state.settingsDirtySections.clear();
    syncSettingsSaveBar();
  }

  function stopFeishuBindPolling() {
    if (state.feishuBindPollTimer) {
      clearInterval(state.feishuBindPollTimer);
      state.feishuBindPollTimer = null;
    }
  }

  function switchSettingSection(sec) {
    state.activeSettingSection = sec;
    document.querySelectorAll(".snav-btn").forEach((b) => {
      const isAct = b.dataset.section === sec;
      b.classList.toggle("active", isAct);
      if (isAct) {
        b.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
      }
    });
    document.querySelectorAll(".settings-panel").forEach((p) => {
      p.hidden = p.id !== `sec-${sec}`;
    });
    if (sec === "motion") {
      refreshRoiBackground();
      setTimeout(renderRoiCanvas, 30);
    }
    if (sec !== "notify") {
      stopFeishuBindPolling();
    }
    syncSettingsSaveBar();
  }

  // ---- Status & Camera Discovery ----
  async function loadStatus(syncForms = false) {
    try {
      const data = await apiJson("/api/status");
      state.statusPayload = data;
      $("railVersion").textContent = `v${data.version || "2.5.1"}`;
      if ($("mobileVerBadge")) $("mobileVerBadge").textContent = `v${data.version || "2.5.1"}`;
      $("aboutVersion").textContent = `v${data.version || "2.5.1"}`;
      state.authEnabled = Boolean(data.auth?.enabled);
      state.authSessionMinutes = Number(data.auth?.session_minutes ?? 0);
      if ($("btnQuickLock")) $("btnQuickLock").hidden = !state.authEnabled;
      $("aboutFfmpeg").textContent = data.ffmpeg_exists ? data.ffmpeg_bin : `缺失: ${data.ffmpeg_bin}`;
      $("aboutEncoder").textContent = data.active_encoder?.gpu_name || data.hw_encoder || "libx264";
      $("aboutUser").textContent = data.user?.username || "admin";

      updateRuntimePill(data);
      updateLiveDockFromSettings(data);
      if (!state.dbgSensPending) {
        syncPreviewSensitivityUi(data?.settings?.motion_sensitivity ?? 55);
      }
      const curSess = Array.isArray(data.runtime?.sessions)
        ? data.runtime.sessions.find((s) => s.device === state.selectedDevice)
        : null;
      if (curSess) applySessionState(curSess);

      if (syncForms) {
        renderAllSettings(data);
      } else {
        if (data.notify) renderNotifyStatus(data.notify);
        if (data.feishu_bot) renderFeishuBotStatus(data.feishu_bot);
        if (data.agent) renderAgentStatus(data.agent, false);
      }
      return data;
    } catch (err) {
      toast(`获取系统状态失败: ${err.message}`, "err");
      return null;
    }
  }

  function updateRuntimePill(statusData) {
    const rt = statusData?.runtime || {};
    const pill = $("pillRuntime");
    const dot = $("globalDot");
    const activeCount = rt.active_ffmpeg_count || 0;
    const encLabel = statusData?.active_encoder?.label || statusData?.hw_encoder || "CPU";

    if (activeCount === 0) {
      pill.textContent = "待机 · 0% 占用";
      pill.className = "runtime-pill is-idle";
      dot.className = state.cameras.length > 0 ? "cam-dot online" : "cam-dot";
    } else {
      const fpsText = state.sessionState?.current_fps ? `${state.sessionState.current_fps}fps` : `${state.selectedFps}fps`;
      pill.textContent = `实时 · ${fpsText} · ${encLabel}`;
      pill.className = "runtime-pill is-active";
      dot.className = "cam-dot busy";
    }
  }

  function updateLiveDockFromSettings(statusData) {
    const st = statusData?.settings || {};
    const aiReady = Boolean(statusData?.ai?.ready);
    const motionOn = Boolean(st.motion_enabled);
    const aiOn = Boolean(st.ai_enabled) && aiReady;
    $("btnQuickMotion").classList.toggle("active", motionOn);
    if ($("btnFsMotion")) $("btnFsMotion").classList.toggle("active", motionOn);
    const btnAi = $("btnQuickAi");
    btnAi.classList.toggle("active", aiOn);
    btnAi.title = aiReady ? "快速开关 AI 人形/宠物识别" : "需先在「系统设置 → AI 识别」一键安装引擎";
    if ($("btnFsAi")) $("btnFsAi").classList.toggle("active", aiOn);
  }

  async function scanCameras(force = false) {
    try {
      const data = await apiJson(`/api/cameras?force=${force ? 1 : 0}`);
      const prevFp = state.fingerprint;
      state.cameras = data.cameras || [];
      state.fingerprint = data.fingerprint || "";

      renderCameraSelectors(force);
      if (state.lastAgentData) refreshAgentSnippets();
      if (state.cameras.length === 0) {
        $("emptyState").hidden = false;
        $("liveViewport").hidden = true;
        $("hudDock").hidden = true;
        if ($("btnRenameCamera")) $("btnRenameCamera").disabled = true;
        if ($("popoverDebug")) $("popoverDebug").hidden = true;
        if ($("hudDebugBar")) $("hudDebugBar").hidden = true;
        if ($("motionChartCard")) $("motionChartCard").hidden = true;
        syncPtzUiForCamera(null);
        disconnectWs();
      } else {
        $("emptyState").hidden = true;
        $("liveViewport").hidden = false;
        $("hudDock").hidden = false;
        if ($("btnRenameCamera")) $("btnRenameCamera").disabled = false;
        const stillExists = state.cameras.some((c) => c.device === state.selectedDevice);
        if (!stillExists) {
          const pref = state.statusPayload?.settings?.preferred_device;
          const picked = state.cameras.find((c) => c.device === pref) || state.cameras[0];
          selectCamera(picked.device, true);
        } else {
          const curCam = currentCameraObj();
          if (curCam && $("fsCamName")) $("fsCamName").textContent = curCam.name || "USB 摄像头";
          syncPtzUiForCamera(curCam);
          if (force && prevFp !== state.fingerprint && !state.paused) {
            connectWs();
          }
        }
      }
    } catch (err) {
      if (force) toast(`扫描设备失败: ${err.message}`, "err");
    }
  }

  function renderCameraSelectors(force = false) {
    const selTop = $("selCamera");
    const selTl = $("tlDeviceSelect");
    const prevTl = selTl.value;
    const sig = JSON.stringify((state.cameras || []).map((c) => [c.device, c.name || ""]));
    if (!force) {
      if (document.activeElement === selTop || document.activeElement === selTl) return;
      if (selTop.dataset.renderSig === sig && (state.cameras.length === 0 || selTop.value === (state.selectedDevice || ""))) {
        return;
      }
    }
    selTop.dataset.renderSig = sig;

    selTop.innerHTML = "";
    selTl.innerHTML = '<option value="">全部摄像头</option>';

    if (state.cameras.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "等待接入 USB 摄像头...";
      selTop.appendChild(opt);
      return;
    }

    state.cameras.forEach((cam) => {
      const shortDev = cam.device.replace("/dev/", "");
      const o1 = document.createElement("option");
      o1.value = cam.device;
      o1.textContent = `${cam.name} (${shortDev})`;
      selTop.appendChild(o1);

      const o2 = document.createElement("option");
      o2.value = cam.device;
      o2.textContent = `${cam.name} (${shortDev})`;
      selTl.appendChild(o2);
    });

    if (state.selectedDevice) selTop.value = state.selectedDevice;
    if (prevTl) selTl.value = prevTl;
  }

  function currentCameraObj() {
    return state.cameras.find((c) => c.device === state.selectedDevice) || null;
  }

  function selectCamera(device, autoConnect = true) {
    if (state.selectedDevice !== device) {
      state.sessionState = null;
      state.lastSessionId = "";
      state.lastStateSeq = 0;
      state.actualFrameWidth = 0;
      state.actualFrameHeight = 0;
      state.motionHistory = [];
      state.motionBoxes = [];
      state.lastMotionMeta = null;
      renderDebugHud();
      if (state.showMotionChart) drawMotionChart();
    }
    state.selectedDevice = device;
    $("selCamera").value = device;
    const cam = currentCameraObj();
    if (!cam) return;
    if ($("fsCamName")) $("fsCamName").textContent = cam.name || "USB 摄像头";

    const pref = state.statusPayload?.settings || {};
    const rec = cam.recommended || { format: "mjpeg", width: 1280, height: 720, fps: 30 };
    const camKey = cam.id || cam.device;
    const camProf = (pref.camera_profiles && (pref.camera_profiles[camKey] || pref.camera_profiles[device])) || null;
    if (camProf && camProf.preferred_width && camProf.preferred_height) {
      state.selectedFormat = camProf.preferred_format || rec.format;
      state.selectedWidth = Number(camProf.preferred_width || rec.width);
      state.selectedHeight = Number(camProf.preferred_height || rec.height);
      state.selectedFps = Number(camProf.preferred_fps || rec.fps);
    } else if (pref.preferred_device === device && pref.preferred_format) {
      state.selectedFormat = pref.preferred_format;
      state.selectedWidth = Number(pref.preferred_width || rec.width);
      state.selectedHeight = Number(pref.preferred_height || rec.height);
      state.selectedFps = Number(pref.preferred_fps || rec.fps);
    } else {
      state.selectedFormat = rec.format;
      state.selectedWidth = Number(rec.width);
      state.selectedHeight = Number(rec.height);
      state.selectedFps = Number(rec.fps);
    }

    populateProfileSelectors(cam);
    updateQualityHudText();
    syncPtzUiForCamera(cam);
    if (autoConnect && !state.paused && state.activeTab === "live") {
      connectWs();
    }
  }

  function formatPtzSummary(ptz) {
    if (!ptz || !ptz.supported) return "";
    const parts = [];
    if (ptz.pan && ptz.pan.value !== null && ptz.pan.value !== undefined) parts.push(`水平:${ptz.pan.value}`);
    if (ptz.tilt && ptz.tilt.value !== null && ptz.tilt.value !== undefined) parts.push(`垂直:${ptz.tilt.value}`);
    if (ptz.zoom && ptz.zoom.value !== null && ptz.zoom.value !== undefined) parts.push(`变焦:${ptz.zoom.value}`);
    return parts.join(" · ");
  }

  function syncPtzUiForCamera(cam) {
    const btn = $("btnPtzToggle");
    const panel = $("ptzPanel");
    if (!btn || !panel) return;
    const supported = Boolean(cam?.ptz?.supported);
    btn.hidden = !supported;
    if (!supported) {
      state.ptzOpen = false;
      btn.classList.remove("active");
      panel.hidden = true;
      return;
    }
    const zGroup = $("ptzZoomGroup");
    if (zGroup) zGroup.hidden = !cam.ptz.zoom;
    if ($("ptzLiveVals")) $("ptzLiveVals").textContent = formatPtzSummary(cam.ptz);
    panel.hidden = !state.ptzOpen;
    btn.classList.toggle("active", state.ptzOpen);
  }

  function populateProfileSelectors(cam, draft = null) {
    const selFmt = $("selFormat");
    selFmt.innerHTML = "";
    const formats = cam.formats || [];
    formats.forEach((f) => {
      const opt = document.createElement("option");
      opt.value = f.ffmpeg_format;
      opt.textContent = `${f.ffmpeg_format.toUpperCase()} (${f.description || f.fourcc})`;
      selFmt.appendChild(opt);
    });
    let targetFmt = draft?.format ?? state.selectedFormat;
    if (!formats.some((f) => f.ffmpeg_format === targetFmt) && formats[0]) {
      targetFmt = formats[0].ffmpeg_format;
    }
    if (!draft) {
      state.selectedFormat = targetFmt;
    }
    selFmt.value = targetFmt;
    populateResolutionSelector(cam, draft ? { ...draft, format: targetFmt } : null);
  }

  function populateResolutionSelector(cam, draft = null) {
    const selRes = $("selResolution");
    selRes.innerHTML = "";
    const fmtName = draft?.format ?? state.selectedFormat;
    const fmtObj = (cam.formats || []).find((f) => f.ffmpeg_format === fmtName) || cam.formats?.[0];
    const resolutions = fmtObj?.resolutions || [];
    resolutions.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = `${r.width}x${r.height}`;
      opt.textContent = `${r.width} × ${r.height}`;
      selRes.appendChild(opt);
    });
    let targetW = Number(draft?.width ?? state.selectedWidth);
    let targetH = Number(draft?.height ?? state.selectedHeight);
    const curKey = `${targetW}x${targetH}`;
    if (!resolutions.some((r) => `${r.width}x${r.height}` === curKey) && resolutions[0]) {
      targetW = resolutions[0].width;
      targetH = resolutions[0].height;
    }
    if (!draft) {
      state.selectedWidth = targetW;
      state.selectedHeight = targetH;
    }
    selRes.value = `${targetW}x${targetH}`;
    populateFpsSelector(fmtObj, draft ? { ...draft, width: targetW, height: targetH } : null);
  }

  function populateFpsSelector(fmtObj, draft = null) {
    const selFps = $("selFps");
    selFps.innerHTML = "";
    const targetW = Number(draft?.width ?? state.selectedWidth);
    const targetH = Number(draft?.height ?? state.selectedHeight);
    let targetFps = Number(draft?.fps ?? state.selectedFps);
    const resObj = (fmtObj?.resolutions || []).find(
      (r) => r.width === targetW && r.height === targetH
    );
    const fpsList = resObj?.fps?.length ? resObj.fps : [30, 25, 15, 10];
    fpsList.forEach((fps) => {
      const opt = document.createElement("option");
      opt.value = String(fps);
      opt.textContent = `${fps} fps`;
      selFps.appendChild(opt);
    });
    if (!fpsList.includes(targetFps)) {
      targetFps = fpsList[0];
    }
    if (!draft) {
      state.selectedFps = targetFps;
    }
    selFps.value = String(targetFps);
  }

  function updateQualityHudText() {
    const text = window.innerWidth <= 768
      ? `${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps`
      : `${(state.selectedFormat || "MJPG").toUpperCase()} · ${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps`;
    $("hudQualityText").textContent = text;
    const trig = $("btnQualityTrigger");
    if (trig) {
      trig.title = state.actualFrameWidth > 0 && state.actualFrameHeight > 0
        ? `调整格式、分辨率与帧率（实收帧像素: ${state.actualFrameWidth}×${state.actualFrameHeight}）`
        : "调整格式、分辨率与帧率";
    }
  }

  // ---- WebSocket Live Stream + Canvas Overlay ----
  function connectWs() {
    disconnectWs();
    if (!state.selectedDevice || state.paused) return;

    const url = wsStreamUrl({
      device: state.selectedDevice,
      format: state.selectedFormat,
      width: state.selectedWidth,
      height: state.selectedHeight,
      fps: state.selectedFps,
      debug_motion: (state.showMotionDebug || state.showMotionChart) ? "1" : "0",
      debug_ai: state.showAiDebug ? "1" : "0",
    });
    const ws = new WebSocket(url);
    ws.binaryType = "blob";
    state.ws = ws;

    ws.onopen = () => {
      sendWsDebugOpts();
      if (document.visibilityState === "hidden") {
        try {
          ws.send(JSON.stringify({ type: "visibility", hidden: true }));
        } catch (_e) {}
      }
      state.wsHeartbeatTimer = setInterval(() => {
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 15000);
    };

    ws.onmessage = (ev) => {
      if (state.ws !== ws) return;
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data);
          handleWsEvent(msg);
        } catch (_e) {}
      } else {
        queueFrameForCanvas(ev.data);
      }
    };

    ws.onerror = () => {};
    ws.onclose = () => {
      if (state.wsHeartbeatTimer) {
        clearInterval(state.wsHeartbeatTimer);
        state.wsHeartbeatTimer = null;
      }
      if (state.ws === ws) {
        state.ws = null;
        if (!state.paused && state.selectedDevice && state.cameras.length > 0) {
          state.wsReconnectTimer = setTimeout(() => connectWs(), 2000);
        }
      }
    };
  }

  function disconnectWs() {
    if (state.wsReconnectTimer) {
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = null;
    }
    if (state.wsHeartbeatTimer) {
      clearInterval(state.wsHeartbeatTimer);
      state.wsHeartbeatTimer = null;
    }
    if (state.ws) {
      const old = state.ws;
      state.ws = null;
      try { old.close(); } catch (_e) {}
    }
  }

  function queueFrameForCanvas(blob) {
    state.pendingFrameBlob = blob;
    if (!state.drawingFrame) {
      renderNextFrame();
    }
  }

  async function renderNextFrame() {
    if (!state.pendingFrameBlob) {
      state.drawingFrame = false;
      return;
    }
    state.drawingFrame = true;
    const blob = state.pendingFrameBlob;
    state.pendingFrameBlob = null;

    const canvas = $("liveCanvas");
    const ctx = canvas.getContext("2d");
    try {
      if (window.createImageBitmap) {
        const bmp = await createImageBitmap(blob);
        if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
          canvas.width = bmp.width;
          canvas.height = bmp.height;
          syncOverlayCanvasSize();
        }
        if (state.actualFrameWidth !== bmp.width || state.actualFrameHeight !== bmp.height) {
          state.actualFrameWidth = bmp.width;
          state.actualFrameHeight = bmp.height;
          updateQualityHudText();
        }
        ctx.drawImage(bmp, 0, 0);
        bmp.close();
      } else {
        const imgUrl = URL.createObjectURL(blob);
        await new Promise((resolve) => {
          const img = new Image();
          img.onload = () => {
            if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
              canvas.width = img.naturalWidth;
              canvas.height = img.naturalHeight;
              syncOverlayCanvasSize();
            }
            if (state.actualFrameWidth !== img.naturalWidth || state.actualFrameHeight !== img.naturalHeight) {
              state.actualFrameWidth = img.naturalWidth;
              state.actualFrameHeight = img.naturalHeight;
              updateQualityHudText();
            }
            ctx.drawImage(img, 0, 0);
            URL.revokeObjectURL(imgUrl);
            resolve();
          };
          img.onerror = () => {
            URL.revokeObjectURL(imgUrl);
            resolve();
          };
          img.src = imgUrl;
        });
      }
      drawOverlayCanvas();
    } catch (_e) {}

    if (state.pendingFrameBlob) {
      requestAnimationFrame(renderNextFrame);
    } else {
      state.drawingFrame = false;
    }
  }

  function syncOverlayCanvasSize() {
    const live = $("liveCanvas");
    const ov = $("overlayCanvas");
    ov.width = live.width || 1280;
    ov.height = live.height || 720;
  }

  function sendWsDebugOpts() {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      try {
        state.ws.send(JSON.stringify({
          type: "debug_opts",
          motion: Boolean(state.showMotionDebug || state.showMotionChart),
          ai: Boolean(state.showAiDebug),
        }));
      } catch (_e) {}
    }
  }

  function scheduleOverlayPrune() {
    if (state.overlayPruneTimer) return;
    state.overlayPruneTimer = setInterval(() => {
      const now = Date.now();
      let dirty = false;
      if (state.motionBoxes.length > 0 && (now - state.lastMotionOverlayTs) > 1500) {
        state.motionBoxes = [];
        dirty = true;
      }
      if (state.aiDetections.length > 0 && (now - state.lastAiOverlayTs) > 3000) {
        state.aiDetections = [];
        dirty = true;
      }
      if (dirty) {
        drawOverlayCanvas();
        renderDebugHud();
      }
    }, 500);
  }

  function renderDebugHud() {
    const bar = $("hudDebugBar");
    if (!bar) return;
    const anyOn = state.showRoiPreview || state.showMotionDebug || state.showAiDebug;
    if (!anyOn) {
      bar.hidden = true;
      bar.textContent = "";
      return;
    }
    const parts = [];
    const st = state.statusPayload?.settings || {};
    if (state.showRoiPreview) {
      const cnt = (st.motion_roi_polygons || []).length;
      const sem = st.motion_roi_invert ? "屏蔽模式" : "警戒模式";
      parts.push(cnt > 0 ? `ROI: ${cnt}区(${sem})` : "ROI: 全屏");
    }
    if (state.showMotionDebug) {
      const m = state.lastMotionMeta;
      if (m) {
        const light = m.light_jump ? " · 光照抑制" : "";
        const boxes = (m.boxes || []).length;
        parts.push(`变化 ${m.changed_ratio ?? 0}% / 阈值 ${m.ratio_thresh ?? "-"}% · 评分 ${m.score ?? 0} · 框 ${boxes}${light}`);
      } else {
        parts.push("移动调试: 等待采样帧...");
      }
    }
    if (state.showAiDebug) {
      const aiReady = Boolean(state.statusPayload?.ai?.ready);
      if (!aiReady) {
        parts.push("AI识别: 引擎未就绪");
      } else {
        const ai = state.lastAiMeta;
        parts.push(ai ? `AI: ${(ai.detections || []).length} 目标 (${ai.ms || 0}ms)` : "AI识别: 待命");
      }
    }
    bar.textContent = parts.join(" | ");
    bar.hidden = false;
  }

  function motionThreshPctForSensitivity(sens) {
    const s = Math.max(1, Math.min(100, Number(sens || 55)));
    const ratio = Math.max(0.006, 0.105 - s * 0.00097);
    return (ratio * 100).toFixed(2);
  }

  function syncPreviewSensitivityUi(sens, forceRange = false) {
    const val = Math.max(1, Math.min(100, Math.round(Number(sens ?? 55))));
    const rng = $("rngDbgSensitivity");
    if (rng && (forceRange || document.activeElement !== rng)) {
      rng.value = String(val);
    }
    if ($("valDbgSensitivity")) $("valDbgSensitivity").textContent = String(val);
    if ($("dbgSensThreshHint")) $("dbgSensThreshHint").textContent = `(阈值 ≥${motionThreshPctForSensitivity(val)}%)`;
    if ($("motionChartFootRight")) $("motionChartFootRight").textContent = `灵敏度 ${val}`;
  }

  function drawMotionChart() {
    const card = $("motionChartCard");
    const canvas = $("motionChartCanvas");
    if (!card || !canvas || !state.showMotionChart) return;

    const latest = state.lastMotionMeta;
    const sens = Math.max(1, Math.min(100, Number($("rngDbgSensitivity")?.value ?? state.statusPayload?.settings?.motion_sensitivity ?? 55)));
    const score = latest ? Number(latest.score || 0) : 0;
    const changed = latest ? Number(latest.changed_ratio || 0) : 0;
    const thresh = latest && latest.ratio_thresh != null ? latest.ratio_thresh : motionThreshPctForSensitivity(sens);

    if ($("motionChartScoreVal")) $("motionChartScoreVal").textContent = `强度 ${score.toFixed(1)} / 50`;
    if ($("motionChartFootLeft")) $("motionChartFootLeft").textContent = `变化 ${changed}% / 阈值 ${thresh}%`;
    if ($("motionChartFootRight")) $("motionChartFootRight").textContent = `灵敏度 ${sens}`;
    const badge = $("motionChartStateBadge");
    if (badge) {
      if (!latest) {
        badge.textContent = "等待采样";
        badge.className = "status-badge";
      } else if (latest.light_jump) {
        badge.textContent = "光照抑制";
        badge.className = "status-badge busy";
      } else if (latest.triggered) {
        badge.textContent = "移动触发";
        badge.className = "status-badge alert";
      } else {
        badge.textContent = "待命";
        badge.className = "status-badge ready";
      }
    }

    const rect = canvas.getBoundingClientRect();
    const cssW = Math.max(240, Math.round(rect.width || 300));
    const cssH = Math.max(64, Math.round(rect.height || 84));
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    if (canvas.width !== cssW * dpr || canvas.height !== cssH * dpr) {
      canvas.width = cssW * dpr;
      canvas.height = cssH * dpr;
    }

    const ctx = canvas.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, cssW, cssH);

    const padL = 6;
    const padR = 6;
    const padT = 8;
    const padB = 6;
    const plotW = Math.max(40, cssW - padL - padR);
    const plotH = Math.max(20, cssH - padT - padB);
    const yForScore = (v) => padT + plotH * (1 - Math.max(0, Math.min(100, v)) / 100);

    // Subtle gridlines at 25 and 75
    ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
    ctx.lineWidth = 1;
    [25, 75].forEach((g) => {
      const gy = Math.round(yForScore(g)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padL, gy);
      ctx.lineTo(cssW - padR, gy);
      ctx.stroke();
    });

    // Trigger threshold line at score = 50
    const threshY = Math.round(yForScore(50)) + 0.5;
    ctx.save();
    ctx.strokeStyle = "rgba(248, 113, 113, 0.72)";
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(padL, threshY);
    ctx.lineTo(cssW - padR, threshY);
    ctx.stroke();
    ctx.restore();

    ctx.fillStyle = "rgba(252, 165, 165, 0.85)";
    ctx.font = "600 10px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.textAlign = "right";
    ctx.fillText("触发线 50", cssW - padR - 2, threshY - 3);

    const maxSamples = 60;
    const hist = state.motionHistory.slice(-maxSamples);
    if (hist.length === 0) {
      ctx.fillStyle = "rgba(148, 163, 184, 0.75)";
      ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("等待 2fps 采样数据...", cssW / 2, cssH / 2 + 4);
      ctx.restore();
      return;
    }

    const slotW = plotW / maxSamples;
    const barW = Math.max(1.5, slotW - 1.2);
    const startSlot = maxSamples - hist.length;
    const pts = [];

    hist.forEach((pt, idx) => {
      const slot = startSlot + idx;
      const x = padL + slot * slotW;
      const y = yForScore(pt.score);
      const bh = Math.max(1.5, padT + plotH - y);
      pts.push([x + barW / 2, y, pt]);

      if (pt.lightJump) {
        ctx.fillStyle = "rgba(148, 163, 184, 0.45)";
      } else if (pt.triggered) {
        ctx.fillStyle = "rgba(239, 68, 68, 0.55)";
      } else if (pt.score >= 35) {
        ctx.fillStyle = "rgba(245, 158, 11, 0.45)";
      } else {
        ctx.fillStyle = "rgba(56, 189, 248, 0.35)";
      }
      ctx.fillRect(x, y, barW, bh);
    });

    // Smooth polyline overlay
    if (pts.length >= 2) {
      ctx.beginPath();
      pts.forEach(([px, py], idx) => {
        if (idx === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.strokeStyle = latest?.triggered ? "#f87171" : "#38bdf8";
      ctx.lineWidth = 1.6;
      ctx.stroke();
    }

    // Latest point dot
    const lastPt = pts[pts.length - 1];
    if (lastPt) {
      ctx.beginPath();
      ctx.arc(lastPt[0], lastPt[1], 3, 0, Math.PI * 2);
      ctx.fillStyle = lastPt[2].triggered ? "#ef4444" : "#60a5fa";
      ctx.fill();
    }

    ctx.restore();
  }

  function syncDebugDockUi() {
    const active = state.showRoiPreview || state.showMotionDebug || state.showMotionChart || state.showAiDebug;
    if ($("btnDebugOverlay")) $("btnDebugOverlay").classList.toggle("active", active);
    if ($("chkDbgRoi")) $("chkDbgRoi").checked = state.showRoiPreview;
    if ($("chkDbgMotion")) $("chkDbgMotion").checked = state.showMotionDebug;
    if ($("chkDbgMotionChart")) $("chkDbgMotionChart").checked = state.showMotionChart;
    if ($("chkDbgAi")) $("chkDbgAi").checked = state.showAiDebug;
    if ($("motionChartCard")) {
      $("motionChartCard").hidden = !state.showMotionChart;
    }
    if (state.showMotionChart) {
      drawMotionChart();
    }
    renderDebugHud();
  }

  function drawOverlayCanvas() {
    const ov = $("overlayCanvas");
    const ctx = ov.getContext("2d");
    const w = ov.width;
    const h = ov.height;
    ctx.clearRect(0, 0, w, h);
    if (w <= 0 || h <= 0) return;

    // 1. Optional ROI preview overlay (custom polygons)
    const settings = state.statusPayload?.settings || {};
    if (state.showRoiPreview) {
      const polys = settings.motion_roi_polygons || [];
      const isInvert = Boolean(settings.motion_roi_invert);
      if (polys.length > 0) {
        drawPolygonsOnCanvas(ctx, w, h, polys, isInvert);
      } else {
        ctx.save();
        ctx.strokeStyle = "rgba(59, 130, 246, 0.55)";
        ctx.lineWidth = 2;
        ctx.setLineDash([8, 6]);
        ctx.strokeRect(4, 4, w - 8, h - 8);
        ctx.restore();
      }
    }

    // 2. Motion detection debug boxes
    if (state.showMotionDebug && state.motionBoxes.length > 0) {
      const triggered = Boolean(state.lastMotionMeta?.triggered);
      const col = triggered ? "#ef4444" : "#f59e0b";
      ctx.save();
      ctx.font = "600 12px -apple-system, BlinkMacSystemFont, sans-serif";
      state.motionBoxes.forEach((item, idx) => {
        const [x1, y1, x2, y2] = item.bbox || [0, 0, 0, 0];
        const px = x1 * w;
        const py = y1 * h;
        const pw = Math.max(4, (x2 - x1) * w);
        const ph = Math.max(4, (y2 - y1) * h);
        ctx.strokeStyle = col;
        ctx.lineWidth = triggered ? 2.5 : 1.8;
        ctx.setLineDash(triggered ? [] : [5, 4]);
        ctx.strokeRect(px, py, pw, ph);
        ctx.setLineDash([]);
        const label = triggered ? `移动 #${idx + 1}` : `微动`;
        const tw = ctx.measureText(label).width + 10;
        const ty = py > 20 ? py - 18 : py + 2;
        ctx.fillStyle = col;
        ctx.fillRect(px, ty, tw, 17);
        ctx.fillStyle = "#04060a";
        ctx.fillText(label, px + 5, ty + 13);
      });
      ctx.restore();
    }

    // 3. AI detection bounding boxes
    const showAi = state.showAiDebug || (settings.ai_enabled && settings.ai_overlay_enabled);
    if (showAi && state.aiDetections.length > 0) {
      ctx.save();
      ctx.font = "600 13px -apple-system, BlinkMacSystemFont, sans-serif";
      for (const det of state.aiDetections) {
        const [x1, y1, x2, y2] = det.bbox || [0, 0, 0, 0];
        const px = x1 * w;
        const py = y1 * h;
        const pw = Math.max(2, (x2 - x1) * w);
        const ph = Math.max(2, (y2 - y1) * h);
        const isOut = Boolean(det.outside_roi);
        const color = isOut ? "#94a3b8" : (det.tag === "person" ? "#10b981" : "#f59e0b");

        ctx.strokeStyle = color;
        ctx.lineWidth = isOut ? 1.8 : 2.5;
        ctx.setLineDash(isOut ? [6, 4] : []);
        ctx.strokeRect(px, py, pw, ph);
        ctx.setLineDash([]);

        const text = `${det.label || det.tag} ${Math.round((det.score || 0) * 100)}%${isOut ? " (ROI外)" : ""}`;
        const tw = ctx.measureText(text).width + 12;
        const ty = py > 24 ? py - 22 : py + 2;
        ctx.fillStyle = color;
        ctx.fillRect(px, ty, tw, 20);
        ctx.fillStyle = "#04060a";
        ctx.fillText(text, px + 6, ty + 14);
      }
      ctx.restore();
    }
  }

  function applyStageTransform() {
    const parts = [];
    if (state.flipH) parts.push("scaleX(-1)");
    if (state.flipV) parts.push("scaleY(-1)");
    if (state.rotateDeg !== 0) parts.push(`rotate(${state.rotateDeg}deg)`);
    $("stageTransformWrap").style.transform = parts.join(" ");
  }

  function handleWsEvent(msg) {
    if (msg.type === "state") {
      applySessionState(msg.data);
    } else if (msg.type === "motion") {
      const m = msg.data || null;
      state.lastMotionMeta = m;
      if (m) {
        state.motionHistory.push({
          score: Number(m.score || 0),
          changedRatio: Number(m.changed_ratio || 0),
          ratioThresh: m.ratio_thresh,
          triggered: Boolean(m.triggered),
          lightJump: Boolean(m.light_jump),
        });
        if (state.motionHistory.length > 60) {
          state.motionHistory.splice(0, state.motionHistory.length - 60);
        }
      }
      state.motionBoxes = Array.isArray(m?.boxes) ? m.boxes : [];
      state.lastMotionOverlayTs = Date.now();
      scheduleOverlayPrune();
      drawOverlayCanvas();
      if (state.showMotionChart) drawMotionChart();
      renderDebugHud();
      syncAlertBadge(m, state.sessionState?.ai);
    } else if (msg.type === "ai_detections") {
      state.lastAiMeta = msg.data || null;
      state.aiDetections = msg.data?.detections || [];
      state.lastAiOverlayTs = Date.now();
      scheduleOverlayPrune();
      drawOverlayCanvas();
      renderDebugHud();
      syncAlertBadge(state.sessionState?.motion, msg.data);
    } else if (msg.type === "record_saved") {
      toast(`已保存录像: ${msg.data?.filename || ""}`, "ok");
      loadRecentEvents();
      if (state.activeTab === "timeline") loadTimeline();
    } else if (msg.type === "error") {
      toast(msg.message || "流错误", "err");
    }
  }

  function applySessionState(sess) {
    if (!sess) return false;
    if (sess.device && state.selectedDevice && sess.device !== state.selectedDevice) {
      return false;
    }
    if (sess.session_id && state.lastSessionId && sess.session_id !== state.lastSessionId) {
      state.lastStateSeq = 0;
    }
    if (typeof sess.state_seq === "number" && sess.state_seq < state.lastStateSeq) {
      return false;
    }
    if (sess.session_id) state.lastSessionId = sess.session_id;
    if (typeof sess.state_seq === "number") state.lastStateSeq = sess.state_seq;
    state.sessionState = sess;
    syncHudFromSession(sess);
    return true;
  }

  function syncHudFromSession(sess) {
    if (!sess) return;
    if (
      sess.running &&
      sess.width &&
      sess.height &&
      sess.fps &&
      (sess.format !== state.selectedFormat ||
        Number(sess.width) !== Number(state.selectedWidth) ||
        Number(sess.height) !== Number(state.selectedHeight) ||
        Number(sess.fps) !== Number(state.selectedFps))
    ) {
      state.selectedFormat = sess.format || state.selectedFormat;
      state.selectedWidth = Number(sess.width);
      state.selectedHeight = Number(sess.height);
      state.selectedFps = Number(sess.fps);
      const popEl = $("popoverQuality");
      const cam = currentCameraObj();
      if (cam && (!popEl || popEl.hidden)) {
        populateProfileSelectors(cam);
      }
      updateQualityHudText();
    }

    if (typeof sess.motion_enabled === "boolean") {
      if (state.statusPayload?.settings) state.statusPayload.settings.motion_enabled = sess.motion_enabled;
      $("btnQuickMotion").classList.toggle("active", sess.motion_enabled);
      if ($("btnFsMotion")) $("btnFsMotion").classList.toggle("active", sess.motion_enabled);
    }
    if (typeof sess.ai_enabled === "boolean") {
      if (state.statusPayload?.settings) state.statusPayload.settings.ai_enabled = sess.ai_enabled;
      const aiReady = state.statusPayload ? Boolean(state.statusPayload?.ai?.ready) : true;
      const aiOn = sess.ai_enabled && aiReady;
      $("btnQuickAi").classList.toggle("active", aiOn);
      if ($("btnFsAi")) $("btnFsAi").classList.toggle("active", aiOn);
    }

    if (state.statusPayload) {
      updateRuntimePill({
        ...state.statusPayload,
        runtime: { active_ffmpeg_count: sess.running ? 1 : 0 },
      });
    }

    const rec = sess.recording;
    const recBadge = $("hudRecBadge");
    const recBtn = $("btnRecordToggle");
    const fsRecBadge = $("fsRecBadge");
    const fsRecBtn = $("btnFsRec");
    const dock = $("hudDock");

    if (rec) {
      const recTag = rec.trigger === "ai"
        ? "AI REC"
        : rec.trigger === "motion"
          ? "侦测 REC"
          : rec.trigger === "schedule"
            ? "定时 REC"
            : "REC";
      if ($("hudRecTag")) $("hudRecTag").textContent = recTag;
      if ($("fsRecTag")) $("fsRecTag").textContent = recTag;
      recBadge.hidden = false;
      if (fsRecBadge) fsRecBadge.hidden = false;
      if (!state.recordPending) {
        recBtn.classList.add("recording");
        setBtnLabel(recBtn, "停止录像");
        if (fsRecBtn) {
          fsRecBtn.classList.add("recording");
          setBtnLabel(fsRecBtn, "停止");
        }
      }
      dock.classList.add("pinned");
      if (!state.recTickTimer) {
        state.recTickTimer = setInterval(() => {
          const s = state.sessionState?.recording;
          if (!s) return;
          const durText = formatDuration(Date.now() / 1000 - s.start_ts);
          $("hudRecTimer").textContent = durText;
          if ($("fsRecTimer")) $("fsRecTimer").textContent = durText;
        }, 500);
      }
      const initDur = formatDuration(rec.elapsed_sec ?? rec.duration ?? 0);
      $("hudRecTimer").textContent = initDur;
      if ($("fsRecTimer")) $("fsRecTimer").textContent = initDur;
    } else {
      recBadge.hidden = true;
      if (fsRecBadge) fsRecBadge.hidden = true;
      if (!state.recordPending) {
        recBtn.classList.remove("recording");
        setBtnLabel(recBtn, "录像");
        if (fsRecBtn) {
          fsRecBtn.classList.remove("recording");
          setBtnLabel(fsRecBtn, "录像");
        }
      }
      dock.classList.remove("pinned");
      if (state.recTickTimer) {
        clearInterval(state.recTickTimer);
        state.recTickTimer = null;
      }
    }

    syncAlertBadge(sess.motion, sess.ai);
  }

  function syncAlertBadge(motionData, aiData) {
    const badge = $("hudAlertBadge");
    const fsBadge = $("fsAlertBadge");
    const aiTags = (aiData && !aiData.debug_only) ? (aiData.tags || []) : [];
    if (aiTags.length > 0) {
      const names = aiTags.map((t) => (t === "person" ? "人形" : "宠物")).join(" / ");
      const msg = `AI 识别: ${names}`;
      badge.textContent = msg;
      badge.hidden = false;
      if (fsBadge) {
        fsBadge.textContent = msg;
        fsBadge.hidden = false;
      }
      return;
    }
    if (motionData?.triggered && !motionData?.debug_only) {
      const msg = `移动侦测 (${motionData.changed_ratio}%)`;
      badge.textContent = msg;
      badge.hidden = false;
      if (fsBadge) {
        fsBadge.textContent = msg;
        fsBadge.hidden = false;
      }
      return;
    }
    badge.hidden = true;
    if (fsBadge) fsBadge.hidden = true;
  }

  // ---- Live Actions ----
  async function applyProfileChange() {
    if (!state.selectedDevice || state.applyingProfile) return;
    const prevFmt = state.selectedFormat;
    const prevW = state.selectedWidth;
    const prevH = state.selectedHeight;
    const prevFps = state.selectedFps;

    const nextFmt = $("selFormat").value || prevFmt;
    const [nextW, nextH] = ($("selResolution").value || `${prevW}x${prevH}`).split("x").map(Number);
    const nextFps = Number($("selFps").value || prevFps || 30);
    const btn = $("btnApplyProfile");
    state.applyingProfile = true;
    if (btn) {
      btn.disabled = true;
      btn.textContent = "应用中...";
    }

    try {
      const res = await apiJson("/api/camera/switch-profile", {
        method: "POST",
        body: JSON.stringify({
          device: state.selectedDevice,
          format: nextFmt,
          width: nextW,
          height: nextH,
          fps: nextFps,
        }),
      });
      state.selectedFormat = nextFmt;
      state.selectedWidth = nextW;
      state.selectedHeight = nextH;
      state.selectedFps = nextFps;
      const popEl = $("popoverQuality");
      if (popEl) popEl.hidden = true;
      if (res.session) {
        applySessionState(res.session);
      }
      const cam = currentCameraObj();
      if (cam) {
        populateProfileSelectors(cam);
      }
      updateQualityHudText();

      const profilePatch = {
        preferred_format: state.selectedFormat,
        preferred_width: state.selectedWidth,
        preferred_height: state.selectedHeight,
        preferred_fps: state.selectedFps,
      };
      const settingsBody = {
        preferred_device: state.selectedDevice,
        ...profilePatch,
      };
      const camKey = cam?.id || state.selectedDevice;
      if (camKey) {
        settingsBody.camera_profile_patch = {
          key: camKey,
          patch: profilePatch,
        };
      }
      await saveSettingsPatch(settingsBody);
      if (!state.paused && (!state.ws || state.ws.readyState !== WebSocket.OPEN)) {
        connectWs();
      }
      toast(`已切换规格: ${state.selectedWidth}×${state.selectedHeight} @ ${state.selectedFps}fps`);
    } catch (err) {
      state.selectedFormat = prevFmt;
      state.selectedWidth = prevW;
      state.selectedHeight = prevH;
      state.selectedFps = prevFps;
      const cam = currentCameraObj();
      if (cam) populateProfileSelectors(cam);
      updateQualityHudText();
      toast(`切换规格失败: ${err.message}`, "err");
    } finally {
      state.applyingProfile = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = "应用规格";
      }
    }
  }

  async function takeSnapshotSave() {
    if (!state.selectedDevice) return;
    const flash = $("shutterFlash");
    flash.classList.remove("flash");
    void flash.offsetWidth;
    flash.classList.add("flash");
    try {
      const res = await apiJson("/api/snapshot", {
        method: "POST",
        body: JSON.stringify({
          device: state.selectedDevice,
          save_to_nas: true,
          format: state.selectedFormat,
          width: state.selectedWidth,
          height: state.selectedHeight,
        }),
      });
      toast(`抓拍已保存: ${res.filename}`);
      loadRecentEvents();
    } catch (err) {
      toast(`抓拍失败: ${err.message}`, "err");
    }
  }

  function downloadSnapshotDirect() {
    if (!state.selectedDevice) return;
    const qs = new URLSearchParams({
      device: state.selectedDevice,
      format: state.selectedFormat,
      width: String(state.selectedWidth),
      height: String(state.selectedHeight),
    }).toString();
    const a = document.createElement("a");
    a.href = mediaUrl(`/api/snapshot/download?${qs}`);
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function toggleManualRecord() {
    if (!state.selectedDevice || state.recordPending) return;
    const isRecording = Boolean(state.sessionState?.recording || state.sessionState?.manual_recording);
    setRecordBusy(true, isRecording ? "停止中..." : "启动中...");
    try {
      if (isRecording) {
        const res = await apiJson("/api/record/stop", {
          method: "POST",
          body: JSON.stringify({ device: state.selectedDevice, stop_any: true }),
        });
        if (res.session) {
          applySessionState(res.session);
        }
        if (res.finalizing) {
          toast("已停止录像，正在后台保存 MP4...");
        } else if (res.saved?.filename) {
          toast(`录像已保存: ${res.saved.filename}`);
          loadRecentEvents();
        } else {
          toast("当前未在录像");
        }
      } else {
        const res = await apiJson("/api/record/start", {
          method: "POST",
          body: JSON.stringify({
            device: state.selectedDevice,
            format: state.selectedFormat,
            width: state.selectedWidth,
            height: state.selectedHeight,
            fps: state.selectedFps,
          }),
        });
        if (res.session) {
          applySessionState(res.session);
        }
        toast("开始手动录像");
      }
      loadStatus(false);
    } catch (err) {
      toast(`录像操作失败: ${err.message}`, "err");
    } finally {
      setRecordBusy(false);
      if (state.sessionState) syncHudFromSession(state.sessionState);
    }
  }

  async function quickToggleMotion() {
    const cur = Boolean(state.statusPayload?.settings?.motion_enabled);
    try {
      await saveSettingsPatch({ motion_enabled: !cur });
      toast(!cur ? "已开启移动侦测" : "已关闭移动侦测");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  async function quickToggleAi() {
    if (!state.statusPayload?.ai?.ready) {
      toast("AI 引擎尚未安装，请前往「系统设置 → AI 识别」一键安装", "warn");
      switchTab("settings");
      switchSettingSection("ai");
      return;
    }
    const cur = Boolean(state.statusPayload?.settings?.ai_enabled);
    try {
      await saveSettingsPatch({ ai_enabled: !cur });
      if (cur) {
        state.aiDetections = [];
        drawOverlayCanvas();
      }
      toast(!cur ? "已开启 AI 人形/宠物识别" : "已关闭 AI 识别");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  function setPaused(paused) {
    state.paused = paused;
    $("pausedMask").hidden = !paused;
    const toggleBtn = $("btnTogglePreview");
    setBtnLabel(toggleBtn, paused ? "恢复" : "待机");
    toggleBtn.classList.toggle("active", paused);
    if (paused) {
      disconnectWs();
      setTimeout(() => loadStatus(false), 2800);
    } else {
      connectWs();
    }
  }

  function isCompactViewport() {
    return window.innerWidth <= 900 || window.innerHeight <= 520;
  }

  function syncMobileFsGeometry() {
    const stage = $("stageContainer");
    if (!stage) return;
    if (!state.mobileFsActive) {
      stage.classList.remove("mobile-fs-rotated");
      stage.style.removeProperty("--fs-vw");
      stage.style.removeProperty("--fs-vh");
      return;
    }
    const vw = window.innerWidth || document.documentElement.clientWidth || 390;
    const vh = window.innerHeight || document.documentElement.clientHeight || 844;
    stage.style.setProperty("--fs-vw", `${vw}px`);
    stage.style.setProperty("--fs-vh", `${vh}px`);
    stage.classList.toggle("mobile-fs-rotated", vh > vw);
  }

  function showMobileFsHud(autoHide = true) {
    const hud = $("mobileFsHud");
    if (!hud) return;
    state.fsHudVisible = true;
    hud.classList.remove("hud-faded");
    if (state.fsHudTimer) {
      clearTimeout(state.fsHudTimer);
      state.fsHudTimer = null;
    }
    if (autoHide && state.mobileFsActive) {
      state.fsHudTimer = setTimeout(() => {
        state.fsHudVisible = false;
        hud.classList.add("hud-faded");
      }, 4000);
    }
  }

  function enterMobileLandscapeFs() {
    const stage = $("stageContainer");
    if (!stage) return;
    state.mobileFsActive = true;
    stage.classList.add("mobile-fs-active");
    document.body.classList.add("mobile-fs-lock");
    syncMobileFsGeometry();
    const hud = $("mobileFsHud");
    if (hud) hud.hidden = false;
    const cam = currentCameraObj();
    if (cam && $("fsCamName")) $("fsCamName").textContent = cam.name || "USB 摄像头";
    try {
      screen.orientation?.lock?.("landscape")?.catch?.(() => {});
    } catch (_e) {}
    showMobileFsHud(true);
  }

  function exitMobileLandscapeFs() {
    const stage = $("stageContainer");
    state.mobileFsActive = false;
    if (state.fsHudTimer) {
      clearTimeout(state.fsHudTimer);
      state.fsHudTimer = null;
    }
    if (stage) {
      stage.classList.remove("mobile-fs-active", "mobile-fs-rotated");
      stage.style.removeProperty("--fs-vw");
      stage.style.removeProperty("--fs-vh");
    }
    document.body.classList.remove("mobile-fs-lock");
    const hud = $("mobileFsHud");
    if (hud) {
      hud.hidden = true;
      hud.classList.remove("hud-faded");
    }
    try {
      screen.orientation?.unlock?.();
    } catch (_e) {}
  }

  function toggleFullscreen() {
    if (state.mobileFsActive) {
      exitMobileLandscapeFs();
      return;
    }
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
      return;
    }
    if (isCompactViewport()) {
      enterMobileLandscapeFs();
      return;
    }
    const target = $("stageContainer");
    target.requestFullscreen?.().catch(() => enterMobileLandscapeFs());
  }

  // ---- Recent Events Drawer ----
  function syncDrawerState() {
    $("recentDrawer").classList.toggle("collapsed", state.drawerCollapsed);
  }

  async function loadRecentEvents() {
    try {
      const data = await apiJson(`/api/timeline?date=${encodeURIComponent(todayDateStr())}&limit=15`);
      const items = (data.items || []).slice(0, 15);
      $("recentCountBadge").textContent = String(data.total || 0);
      const list = $("recentList");
      list.innerHTML = "";
      if (items.length === 0) {
        list.innerHTML = '<div class="muted small center-empty">暂无今日录像或抓拍</div>';
        return;
      }
      items.forEach((it) => {
        const badge = primaryBadgeForItem(it);
        const el = document.createElement("div");
        el.className = "recent-item";
        el.innerHTML = `
          <img class="recent-thumb" src="${thumbUrlForItem(it)}" loading="lazy" alt="" />
          <div class="recent-info">
            <div class="recent-top">
              <span class="recent-time">${formatClock(it.start_ts)}</span>
              <span class="type-badge ${badge.cls}">${badge.label}</span>
            </div>
            <div class="recent-sub">${it.kind === "snapshot" ? formatBytes(it.size_bytes) : `${formatDuration(it.duration)} · ${formatBytes(it.size_bytes)}`}</div>
          </div>
        `;
        el.addEventListener("click", () => {
          state.tlDate = it.date || todayDateStr();
          state.tlActiveItemId = it.id;
          state.tlTags = [];
          switchTab("timeline");
        });
        list.appendChild(el);
      });
    } catch (_e) {}
  }

  // ---- View 2: Unified Timeline & Gallery ----
  async function loadTimeline(append = false) {
    if (append && (state.tlLoadingMore || !state.tlHasMore)) return;
    if (append) {
      state.tlLoadingMore = true;
      const btn = $("btnLoadMoreTimeline");
      if (btn) {
        btn.disabled = true;
        btn.textContent = "加载中...";
      }
    } else {
      state.tlOffset = 0;
    }
    try {
      const qs = new URLSearchParams();
      if (state.tlDate) qs.set("date", state.tlDate);
      if (state.tlDevice) qs.set("device", state.tlDevice);
      if (state.tlTags.length > 0) qs.set("tags", state.tlTags.join(","));
      qs.set("limit", String(state.tlLimit));
      qs.set("offset", String(append ? state.tlOffset : 0));

      const data = await apiJson(`/api/timeline?${qs.toString()}`);
      const pageItems = data.items || [];
      if (append) {
        const seen = new Set(state.tlItems.map((i) => i.id));
        pageItems.forEach((it) => {
          if (!seen.has(it.id)) {
            seen.add(it.id);
            state.tlItems.push(it);
          }
        });
      } else {
        state.tlDates = data.dates || [];
        state.tlItems = pageItems;
        state.tlRulerItems = data.ruler_items || pageItems;
        state.tlCounts = data.counts || { all: 0, snapshot: 0, manual: 0, motion: 0, schedule: 0, ai_person: 0, ai_pet: 0 };
      }
      state.tlOffset = state.tlItems.length;
      state.tlHasMore = Boolean(data.has_more);

      renderTimelineDateOptions();
      renderTagCounts();
      renderTimelineRuler();
      renderTimelineGrid();
      renderTimelinePagination();

      if (!append) {
        if (state.tlItems.length > 0) {
          const active = state.tlItems.find((i) => i.id === state.tlActiveItemId) || state.tlItems[0];
          selectTimelineItem(active, false);
        } else {
          clearTimelineViewer();
        }
      }
    } catch (err) {
      toast(`加载时间轴失败: ${err.message}`, "err");
    } finally {
      state.tlLoadingMore = false;
      const btn = $("btnLoadMoreTimeline");
      if (btn) {
        btn.disabled = false;
        btn.textContent = "加载更多";
      }
    }
  }

  function renderTimelinePagination() {
    const wrap = $("wrapLoadMoreTimeline");
    const summary = $("tlPageSummary");
    if (!wrap) return;
    const total = Number(state.tlCounts.all ?? state.tlItems.length);
    wrap.hidden = !state.tlHasMore && state.tlItems.length <= state.tlLimit;
    if (summary) {
      summary.textContent = state.tlHasMore
        ? `已加载 ${state.tlItems.length} / ${total} 条`
        : `已全部加载 (${state.tlItems.length} 条)`;
    }
    if ($("btnLoadMoreTimeline")) {
      $("btnLoadMoreTimeline").hidden = !state.tlHasMore;
    }
  }

  function renderTimelineDateOptions() {
    const sel = $("tlDateSelect");
    const dates = state.tlDates.length ? state.tlDates : [todayDateStr()];
    if (!dates.includes(state.tlDate) && dates.length > 0) {
      state.tlDate = dates[0];
    }
    sel.innerHTML = "";
    dates.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d;
      opt.textContent = d;
      sel.appendChild(opt);
    });
    sel.value = state.tlDate;
  }

  function renderTagCounts() {
    document.querySelectorAll("#tagFilterBar .tag-pill").forEach((btn) => {
      const tag = btn.dataset.tag;
      const cntEl = btn.querySelector(".cnt");
      if (cntEl) cntEl.textContent = String(state.tlCounts[tag] ?? 0);
      const active = tag === "all" ? state.tlTags.length === 0 : state.tlTags.includes(tag);
      btn.classList.toggle("active", active);
    });
  }

  function clearTimelineViewer() {
    $("viewerEmpty").hidden = false;
    $("viewerVideoWrap").hidden = true;
    $("viewerPhotoWrap").hidden = true;
    $("viewerMetaBar").hidden = true;
    $("playbackVideo").removeAttribute("src");
    $("rulerPlayhead").hidden = true;
  }

  function selectTimelineItem(item, autoplay = true) {
    if (!item) return;
    state.tlActiveItemId = item.id;
    $("viewerEmpty").hidden = true;
    $("viewerMetaBar").hidden = false;

    const badge = primaryBadgeForItem(item);
    const badgeEl = $("viewerTypeBadge");
    badgeEl.textContent = badge.label;
    badgeEl.className = `type-badge ${badge.cls}`;
    $("viewerTitle").textContent = item.filename;
    $("btnViewerDownload").href = downloadUrlForItem(item);
    $("btnViewerDownload").download = item.filename;

    const videoEl = $("playbackVideo");
    if (item.kind === "video") {
      $("viewerVideoWrap").hidden = false;
      $("viewerPhotoWrap").hidden = true;
      $("wrapAutoNext").hidden = false;
      $("selPlaybackRate").hidden = false;
      $("btnViewerZoom").hidden = true;

      $("viewerMetaText").textContent = `${formatClock(item.start_ts)} · ${formatDuration(item.duration)} · ${formatBytes(item.size_bytes)}`;
      const src = mediaUrl(`/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
      if (!videoEl.src.endsWith(src)) {
        videoEl.src = src;
        videoEl.playbackRate = Number($("selPlaybackRate").value || 1);
      }
      if (autoplay) {
        videoEl.play().catch(() => {});
      }
    } else {
      videoEl.pause();
      videoEl.removeAttribute("src");
      $("viewerVideoWrap").hidden = true;
      $("viewerPhotoWrap").hidden = false;
      $("wrapAutoNext").hidden = true;
      $("selPlaybackRate").hidden = true;
      $("btnViewerZoom").hidden = false;

      $("viewerMetaText").textContent = `${formatClock(item.start_ts)} · ${formatBytes(item.size_bytes)}`;
      $("viewerPhotoImg").src = thumbUrlForItem(item, true);
      $("rulerPlayhead").hidden = true;
    }

    document.querySelectorAll(".tl-card, .ruler-seg, .ruler-pin").forEach((el) => {
      el.classList.toggle("active", el.dataset.id === item.id);
    });
    updateRulerPlayhead(item, 0);
  }

  function stepPhoto(delta) {
    const photos = state.tlItems.filter((i) => i.kind === "snapshot");
    if (photos.length === 0) return;
    const idx = photos.findIndex((p) => p.id === state.tlActiveItemId);
    const nextIdx = idx === -1 ? 0 : (idx + delta + photos.length) % photos.length;
    selectTimelineItem(photos[nextIdx], false);
  }

  function dayStartEpoch(dateStr) {
    const [y, m, d] = dateStr.split("-").map(Number);
    return new Date(y, m - 1, d, 0, 0, 0).getTime() / 1000;
  }

  function renderTimelineRuler() {
    const track = $("rulerTrack");
    const ticks = $("rulerTicks");
    const segs = $("rulerSegments");
    ticks.innerHTML = "";
    segs.innerHTML = "";

    const scaleFactor = 24 / state.tlZoomHours;
    track.style.width = `${scaleFactor * 100}%`;

    const tickStepHours = state.tlZoomHours === 24 ? 2 : state.tlZoomHours === 6 ? 1 : 0.25;
    const totalTicks = Math.floor(24 / tickStepHours);
    for (let i = 0; i <= totalTicks; i++) {
      const hr = i * tickStepHours;
      const pct = (hr / 24) * 100;
      const tEl = document.createElement("div");
      tEl.className = "ruler-tick";
      tEl.style.left = `${pct}%`;
      const wholeH = Math.floor(hr);
      const mins = Math.round((hr - wholeH) * 60);
      tEl.textContent = `${String(wholeH).padStart(2, "0")}:${String(mins).padStart(2, "0")}`;
      ticks.appendChild(tEl);
    }

    const dayStart = dayStartEpoch(state.tlDate);
    const daySecs = 86400;
    const rulerList = (state.tlRulerItems && state.tlRulerItems.length > 0) ? state.tlRulerItems : state.tlItems;

    rulerList.forEach((item) => {
      const startSec = Math.max(0, Math.min(daySecs, item.start_ts - dayStart));
      const leftPct = (startSec / daySecs) * 100;

      if (item.kind === "snapshot") {
        const pin = document.createElement("div");
        pin.className = `ruler-pin${item.id === state.tlActiveItemId ? " active" : ""}`;
        pin.dataset.id = item.id;
        pin.style.left = `${leftPct}%`;
        pin.addEventListener("click", () => selectTimelineItem(item, false));
        attachRulerHover(pin, item);
        segs.appendChild(pin);
      } else {
        const dur = Math.max(5, Number(item.duration || 10));
        const widthPct = Math.max(0.18, (dur / daySecs) * 100);
        const seg = document.createElement("div");
        const hasAi = (item.tags || []).some((t) => t.startsWith("ai_"));
        const cls = hasAi
          ? "seg-ai"
          : item.trigger === "motion"
            ? "seg-motion"
            : item.trigger === "schedule"
              ? "seg-schedule"
              : "seg-manual";
        seg.className = `ruler-seg ${cls}${item.id === state.tlActiveItemId ? " active" : ""}`;
        seg.dataset.id = item.id;
        seg.style.left = `${leftPct}%`;
        seg.style.width = `${widthPct}%`;
        seg.addEventListener("click", () => selectTimelineItem(item, true));
        attachRulerHover(seg, item);
        segs.appendChild(seg);
      }
    });
  }

  let hoverCardEl = null;
  function attachRulerHover(targetEl, item) {
    targetEl.addEventListener("mouseenter", (e) => {
      if (!hoverCardEl) {
        hoverCardEl = document.createElement("div");
        hoverCardEl.className = "ruler-hover-card";
        document.body.appendChild(hoverCardEl);
      }
      const badge = primaryBadgeForItem(item);
      hoverCardEl.innerHTML = `
        <img src="${thumbUrlForItem(item)}" alt="" />
        <div class="hover-meta">
          <strong>${formatClock(item.start_ts)}</strong>
          <span>${badge.label}</span>
        </div>
      `;
      hoverCardEl.hidden = false;
      positionHoverCard(e);
    });
    targetEl.addEventListener("mousemove", positionHoverCard);
    targetEl.addEventListener("mouseleave", () => {
      if (hoverCardEl) hoverCardEl.hidden = true;
    });
  }

  function positionHoverCard(e) {
    if (!hoverCardEl) return;
    const x = Math.min(window.innerWidth - 190, Math.max(8, e.clientX - 88));
    const y = Math.max(8, e.clientY - 140);
    hoverCardEl.style.left = `${x}px`;
    hoverCardEl.style.top = `${y}px`;
  }

  function updateRulerPlayhead(item, offsetSec) {
    const head = $("rulerPlayhead");
    if (!item || item.kind !== "video") {
      head.hidden = true;
      return;
    }
    const dayStart = dayStartEpoch(state.tlDate);
    const pct = Math.max(0, Math.min(100, ((item.start_ts + offsetSec - dayStart) / 86400) * 100));
    head.style.left = `${pct}%`;
    head.hidden = false;
  }

  function renderTimelineGrid() {
    const grid = $("timelineGrid");
    grid.innerHTML = "";
    if (state.tlItems.length === 0) {
      grid.innerHTML = '<div class="muted center-empty" style="grid-column:1/-1;">当前日期及筛选条件下没有录像或抓拍记录</div>';
      return;
    }

    state.tlItems.forEach((item) => {
      const badge = primaryBadgeForItem(item);
      const card = document.createElement("article");
      card.className = `tl-card${item.id === state.tlActiveItemId ? " active" : ""}`;
      card.dataset.id = item.id;
      card.innerHTML = `
        <div class="tl-card-thumb">
          <img src="${thumbUrlForItem(item)}" loading="lazy" alt="${item.filename}" />
          <span class="tl-card-dur">${item.kind === "snapshot" ? "照片" : formatDuration(item.duration)}</span>
        </div>
        <div class="tl-card-body">
          <div class="tl-card-top">
            <span class="tl-card-time">${formatClock(item.start_ts)}</span>
            <span class="type-badge ${badge.cls}">${badge.label}</span>
          </div>
          <div class="tl-card-foot">
            <span>${formatBytes(item.size_bytes)}</span>
            <span>${item.device ? item.device.replace("/dev/", "") : "-"}</span>
          </div>
        </div>
      `;
      card.addEventListener("click", () => selectTimelineItem(item, item.kind === "video"));
      grid.appendChild(card);
    });
  }

  function deleteTimelineItem(item) {
    if (!item) return;
    askConfirm("确认删除", `确定永久删除 ${item.filename} 吗？`, async () => {
      try {
        const endpoint = item.kind === "snapshot" ? "/api/captures" : "/api/records";
        await apiJson(`${endpoint}?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`, {
          method: "DELETE",
        });
        toast(`已删除 ${item.filename}`);
        if (state.tlActiveItemId === item.id) state.tlActiveItemId = "";
        await loadTimeline();
        loadRecentEvents();
      } catch (err) {
        toast(`删除失败: ${err.message}`, "err");
      }
    });
  }

  // ---- View 3: Settings Rendering & Persistence ----
  async function saveSettingsPatch(patch) {
    const res = await apiJson("/api/settings", {
      method: "POST",
      body: JSON.stringify(patch),
    });
    if (state.statusPayload) {
      state.statusPayload.settings = res.settings;
      if (res.active_encoder) state.statusPayload.active_encoder = res.active_encoder;
      if (res.storage) state.statusPayload.storage = res.storage;
    }
    updateLiveDockFromSettings(state.statusPayload);
    updateRuntimePill(state.statusPayload);
    return res;
  }

  function effectiveSettingsForScope(st, scopeKey) {
    if (!scopeKey) return st || {};
    const profiles = (st && st.camera_profiles) || {};
    return { ...(st || {}), ...(profiles[scopeKey] || {}) };
  }

  function populateProfileScopeSelect(sel, resetBtn, scopeVal, st) {
    if (!sel) return;
    const profiles = (st && st.camera_profiles) || {};
    const prev = scopeVal || "";
    sel.innerHTML = '<option value="">全局默认（所有摄像头）</option>';
    (state.cameras || []).forEach((cam) => {
      const key = cam.id || cam.device;
      const opt = document.createElement("option");
      opt.value = key;
      const hasCustom = Boolean(profiles[key]);
      opt.textContent = `仅 ${cam.name} (${cam.device})${hasCustom ? " [已自定义]" : ""}`;
      sel.appendChild(opt);
    });
    const matched = Array.from(sel.options).some((o) => o.value === prev);
    sel.value = matched ? prev : "";
    if (resetBtn) {
      resetBtn.hidden = !sel.value || !profiles[sel.value];
    }
    return sel.value;
  }

  function populateAlsaAudioSelect(selectEl, alsaDevices, selectedValue) {
    if (!selectEl) return;
    const curVal = selectedValue || selectEl.value || "auto";
    selectEl.innerHTML = '<option value="auto">自动探测首个可用麦克风 (auto)</option>';
    if (Array.isArray(alsaDevices)) {
      alsaDevices.forEach((ad) => {
        const devId = ad.id || (ad.card != null && ad.device != null ? `hw:${ad.card},${ad.device}` : String(ad.device || ""));
        if (!devId) return;
        const opt = document.createElement("option");
        opt.value = devId;
        const suffix = ad.accessible === false ? "（无权限）" : "";
        opt.textContent = `${ad.label || devId}${suffix}`;
        selectEl.appendChild(opt);
      });
    }
    if (curVal && curVal !== "auto" && !Array.from(selectEl.options).some((o) => o.value === curVal)) {
      const extra = document.createElement("option");
      extra.value = curVal;
      extra.textContent = `${curVal}（未检测到）`;
      selectEl.appendChild(extra);
    }
    selectEl.value = Array.from(selectEl.options).some((o) => o.value === curVal) ? curVal : "auto";
  }

  function renderRecordingScopedFields(data) {
    const st = data.settings || {};
    state.recProfileScope = populateProfileScopeSelect(
      $("selRecProfileScope"),
      $("btnRecScopeReset"),
      state.recProfileScope,
      st
    ) || "";
    const eff = effectiveSettingsForScope(st, state.recProfileScope);
    $("chkRecScheduleEnabled").checked = Boolean(eff.record_schedule_enabled);
    if ($("wrapRecSchedule")) $("wrapRecSchedule").hidden = !eff.record_schedule_enabled;
    const recMode = eff.record_schedule_mode === "continuous" ? "continuous" : "motion_only";
    const recRadio = document.querySelector(`input[name="recScheduleMode"][value="${recMode}"]`);
    if (recRadio) recRadio.checked = true;
    $("inpRecStart").value = eff.record_schedule_start || "08:00";
    $("inpRecEnd").value = eff.record_schedule_end || "22:00";
    const recDays = Array.isArray(eff.record_schedule_days) ? eff.record_schedule_days.map(Number) : [0, 1, 2, 3, 4, 5, 6];
    document.querySelectorAll('#recDaysGroup input[type="checkbox"]').forEach((chk) => {
      chk.checked = recDays.includes(Number(chk.value));
    });
    if ($("selRecSegmentSec")) $("selRecSegmentSec").value = String(eff.record_segment_sec ?? 300);
    if ($("chkRecordAudioEnabled")) $("chkRecordAudioEnabled").checked = Boolean(eff.record_audio_enabled);
    if ($("wrapRecordAudioDevice")) $("wrapRecordAudioDevice").hidden = !eff.record_audio_enabled;
    const alsaList = data.audio?.alsa_devices || data.rtsp?.alsa_devices || [];
    populateAlsaAudioSelect($("selRecordAudioDevice"), alsaList, eff.record_audio_device || "auto");
    updateRecScheduleHint(data.record_schedule_active);
  }

  function renderMotionScopedFields(data) {
    const st = data.settings || {};
    state.motionProfileScope = populateProfileScopeSelect(
      $("selMotionProfileScope"),
      $("btnMotionScopeReset"),
      state.motionProfileScope,
      st
    ) || "";
    const eff = effectiveSettingsForScope(st, state.motionProfileScope);
    $("chkMotionEnabled").checked = Boolean(eff.motion_enabled);
    $("chkBgArmed").checked = Boolean(eff.motion_background_armed);
    $("chkLightSuppression").checked = eff.motion_light_suppression !== false;
    $("rngSensitivity").value = eff.motion_sensitivity ?? 55;
    $("valSensitivity").textContent = String(eff.motion_sensitivity ?? 55);
    syncPreviewSensitivityUi(eff.motion_sensitivity ?? 55, true);
    $("numCooldown").value = eff.motion_cooldown_sec ?? 10;
    $("numMaxClip").value = eff.motion_max_clip_sec ?? 120;
    state.roiPolygonsDraft = Array.isArray(eff.motion_roi_polygons)
      ? eff.motion_roi_polygons.map((p) => p.map((pt) => [Number(pt[0]), Number(pt[1])]))
      : [];
    state.roiCurrentPoly = [];
    state.roiInvertDraft = Boolean(eff.motion_roi_invert);
    const roiSemRadio = document.querySelector(`input[name="roiSemantics"][value="${state.roiInvertDraft ? "ignore" : "alert"}"]`);
    if (roiSemRadio) roiSemRadio.checked = true;
    $("chkMotionScheduleEnabled").checked = Boolean(eff.motion_schedule_enabled);
    $("inpMotionStart").value = eff.motion_schedule_start || "08:00";
    $("inpMotionEnd").value = eff.motion_schedule_end || "22:00";
    $("wrapMotionSchedule").hidden = !eff.motion_schedule_enabled;
    const schedDays = Array.isArray(eff.motion_schedule_days) ? eff.motion_schedule_days.map(Number) : [0, 1, 2, 3, 4, 5, 6];
    document.querySelectorAll('#motionDaysGroup input[type="checkbox"]').forEach((chk) => {
      chk.checked = schedDays.includes(Number(chk.value));
    });
    updateMotionScheduleHint(data.motion_schedule_active);
    renderRoiCanvas();
  }

  function renderAllSettings(data) {
    const st = data.settings || {};

    // 1. Storage & Quota
    $("chkSameStorageDir").checked = Boolean(st.same_storage_dir);
    $("grpCaptureDir").hidden = Boolean(st.same_storage_dir);
    populateDirSelect($("selRecordDir"), data.storage?.records || [], st.record_dir_id || data.storage?.active_record_dir?.id);
    populateDirSelect($("selCaptureDir"), data.storage?.captures || [], st.capture_dir_id || data.storage?.active_capture_dir?.id);
    $("inpCustomRecordPath").value = st.custom_record_path || "";
    $("inpCustomCapturePath").value = st.custom_capture_path || "";
    $("boxCustomRecord").hidden = $("selRecordDir").value !== "custom";
    $("boxCustomCapture").hidden = $("selCaptureDir").value !== "custom";

    $("chkQuotaEnabled").checked = Boolean(st.quota_enabled);
    if ($("wrapQuotaFields")) $("wrapQuotaFields").hidden = !st.quota_enabled;
    $("numQuotaDays").value = st.quota_max_days ?? 14;
    $("numQuotaGb").value = st.quota_max_gb ?? 10;
    const qs = data.quota_stats || {};
    $("quotaUsageLabel").textContent = `当前录像占用: ${qs.total_gb ?? 0} GB (${qs.clip_count ?? 0} 段)`;
    $("quotaFreeLabel").textContent = `所在分区剩余: ${qs.free_gb ?? "-"} GB`;
    const maxGb = Number(st.quota_max_gb || 0);
    const pct = maxGb > 0 ? Math.min(100, Math.round(((qs.total_gb || 0) / maxGb) * 100)) : 0;
    $("quotaMeterFill").style.width = `${pct}%`;

    // 1.5 Scheduled Recording
    renderRecordingScopedFields(data);

    // 2. GPU
    $("chkHwAccelEnabled").checked = Boolean(st.hw_accel_enabled);
    if ($("wrapGpuPolicy")) $("wrapGpuPolicy").hidden = !st.hw_accel_enabled;
    const modeVal = st.hw_accel_mode || "auto";
    const modeRadio = document.querySelector(`input[name="gpuMode"][value="${modeVal}"]`);
    if (modeRadio) modeRadio.checked = true;
    $("selGpuBackend").value = st.hw_accel_backend || "auto";
    $("wrapCustomGpuDevice").hidden = modeVal !== "custom";
    renderGpuSection(data.gpus || [], data.active_encoder || {}, st);

    // 3. Motion & Custom ROI
    renderMotionScopedFields(data);

    // 4. AI
    $("chkAiEnabled").checked = Boolean(st.ai_enabled);
    $("chkAiOverlay").checked = st.ai_overlay_enabled !== false;
    $("inpAiModelUrl").value = st.ai_model_url || "";
    const targets = st.ai_targets || ["person", "pet"];
    $("chkAiTargetPerson").checked = targets.includes("person");
    $("chkAiTargetPet").checked = targets.includes("pet");
    $("rngAiConfidence").value = st.ai_confidence ?? 0.45;
    $("valAiConfidence").textContent = String(st.ai_confidence ?? 0.45);
    const aiMode = st.ai_filter_mode || "tag_only";
    const aiRadio = document.querySelector(`input[name="aiFilterMode"][value="${aiMode}"]`);
    if (aiRadio) aiRadio.checked = true;
    const detAi = $("detailsAiModel");
    if (detAi && !detAi.dataset.userToggled) {
      detAi.open = !Boolean(data.ai?.model_exists);
    }
    renderAiStatus(data.ai || {});

    // 5. RTSP / go2rtc
    $("chkRtspEnabled").checked = Boolean(st.rtsp_enabled);
    $("numRtspPort").value = st.rtsp_port ?? 8554;
    $("numRtspApiPort").value = st.rtsp_api_port ?? 1984;
    if ($("numRtspWebrtcPort")) $("numRtspWebrtcPort").value = st.rtsp_webrtc_port ?? 8555;
    if ($("inpRtspWebrtcCandidates")) $("inpRtspWebrtcCandidates").value = st.rtsp_webrtc_candidates || "";
    if ($("chkRtspAudioEnabled")) $("chkRtspAudioEnabled").checked = Boolean(st.rtsp_audio_enabled);
    if ($("wrapRtspAudioDevice")) $("wrapRtspAudioDevice").hidden = !st.rtsp_audio_enabled;
    if ($("selRtspAudioDevice")) $("selRtspAudioDevice").value = st.rtsp_audio_device || "auto";
    $("inpRtspDownloadUrl").value = st.rtsp_download_url || "";
    $("inpRtspPrefix").value = st.rtsp_path_prefix || "usbcam";
    $("chkRtspAuth").checked = Boolean(st.rtsp_auth_enabled);
    $("inpRtspUser").value = st.rtsp_username || "admin";
    $("inpRtspPass").value = st.rtsp_password || "";
    $("wrapRtspAuthFields").hidden = !st.rtsp_auth_enabled;
    renderRtspStatus(data.rtsp || {});

    // 6. V3 Active Alert Push
    $("chkNotifyEnabled").checked = Boolean(st.notify_enabled);
    if ($("wrapNotifyOptions")) $("wrapNotifyOptions").hidden = !st.notify_enabled;
    const nEvents = Array.isArray(st.notify_events) ? st.notify_events : ["ai_person", "ai_pet", "motion"];
    $("chkNotifyPerson").checked = nEvents.includes("ai_person");
    $("chkNotifyPet").checked = nEvents.includes("ai_pet");
    $("chkNotifyMotion").checked = nEvents.includes("motion");
    if ($("selNotifyChannelMode")) {
      $("selNotifyChannelMode").value = st.notify_channel_mode === "first_success" ? "first_success" : "all";
    }
    const mergeSel = $("selNotifyMergeWindow");
    if (mergeSel) {
      const mergeSec = String(st.notify_merge_window_sec ?? 5);
      if (![...mergeSel.options].some((o) => o.value === mergeSec)) {
        const opt = document.createElement("option");
        opt.value = mergeSec;
        opt.textContent = `${mergeSec} 秒`;
        mergeSel.appendChild(opt);
      }
      mergeSel.value = mergeSec;
    }
    $("numNotifyCooldown").value = st.notify_cooldown_sec ?? 60;
    $("chkNotifyAttachImage").checked = st.notify_attach_image !== false;
    if ($("chkNotifyDrawBoxes")) $("chkNotifyDrawBoxes").checked = st.notify_draw_boxes !== false;
    const attachVid = st.notify_attach_video !== false;
    if ($("chkNotifyAttachVideo")) $("chkNotifyAttachVideo").checked = attachVid;
    if ($("wrapNotifyVideoSec")) $("wrapNotifyVideoSec").hidden = !attachVid;
    if ($("selNotifyVideoSec")) $("selNotifyVideoSec").value = String(st.notify_video_sec ?? 5);
    $("chkNotifyQuietEnabled").checked = Boolean(st.notify_quiet_enabled);
    $("inpQuietStart").value = st.notify_quiet_start || "23:00";
    $("inpQuietEnd").value = st.notify_quiet_end || "07:00";
    $("wrapQuietHours").hidden = !st.notify_quiet_enabled;
    $("chkWecomEnabled").checked = Boolean(st.notify_wecom_enabled);
    $("inpWecomWebhook").value = st.notify_wecom_webhook || "";
    if ($("wrapWecomBody")) $("wrapWecomBody").hidden = !st.notify_wecom_enabled && !(st.notify_wecom_webhook || "").trim();
    $("chkFeishuEnabled").checked = Boolean(st.notify_feishu_enabled);
    $("inpFeishuWebhook").value = st.notify_feishu_webhook || "";
    $("inpFeishuSecret").value = st.notify_feishu_secret || "";
    if ($("wrapFeishuBody")) $("wrapFeishuBody").hidden = !st.notify_feishu_enabled && !(st.notify_feishu_webhook || "").trim();
    if ($("chkFeishuAppEnabled")) $("chkFeishuAppEnabled").checked = Boolean(st.notify_feishu_app_enabled);
    if ($("inpFeishuAppId")) $("inpFeishuAppId").value = st.notify_feishu_app_id || "";
    if ($("inpFeishuAppSecret")) $("inpFeishuAppSecret").value = st.notify_feishu_app_secret || "";
    if ($("selFeishuAppReceiveType")) $("selFeishuAppReceiveType").value = st.notify_feishu_app_receive_type || "chat_id";
    if ($("inpFeishuAppChatId")) $("inpFeishuAppChatId").value = st.notify_feishu_app_chat_id || "";
    if ($("wrapFeishuAppBody")) {
      const showFeishuApp =
        Boolean(st.notify_feishu_app_enabled) ||
        Boolean(st.notify_feishu_bot_enabled) ||
        Boolean((st.notify_feishu_app_id || "").trim());
      $("wrapFeishuAppBody").hidden = !showFeishuApp;
    }
    if ($("chkFeishuBotEnabled")) $("chkFeishuBotEnabled").checked = Boolean(st.notify_feishu_bot_enabled);
    if ($("inpFeishuBotAllowedIds")) $("inpFeishuBotAllowedIds").value = st.notify_feishu_bot_allowed_ids || "";
    if ($("wrapFeishuBotBody")) $("wrapFeishuBotBody").hidden = !st.notify_feishu_bot_enabled;
    const retSel = $("selNotifyHistoryRetention");
    if (retSel) {
      const retDays = String(st.notify_history_retention_days ?? data.notify?.retention_days ?? 7);
      if (![...retSel.options].some((o) => o.value === retDays)) {
        const opt = document.createElement("option");
        opt.value = retDays;
        opt.textContent = `保存 ${retDays} 天`;
        retSel.appendChild(opt);
      }
      retSel.value = retDays;
    }
    renderNotifyStatus(data.notify || {}, true);
    renderFeishuBotStatus(data.feishu_bot || {});

    // 7. AI Agent Open Access
    if ($("chkAgentApiEnabled")) $("chkAgentApiEnabled").checked = Boolean(st.agent_api_enabled);
    populateAgentBindSelect(data.agent?.interfaces, st.agent_api_bind || "0.0.0.0");
    if ($("numAgentApiPort")) $("numAgentApiPort").value = st.agent_api_port ?? 8556;
    if ($("wrapAgentApiBody")) $("wrapAgentApiBody").hidden = !st.agent_api_enabled;
    renderAgentStatus(data.agent || {}, true);

    // 8. Security & Privacy Lock
    renderSecuritySection(st);
    if ($("chkDebugLogEnabled")) {
      $("chkDebugLogEnabled").checked = Boolean(st.debug_log_enabled);
    }
    clearAllSettingsDirty();
  }

  function updateMotionScheduleHint(activeFromServer) {
    const hint = $("motionScheduleHint");
    if (!hint) return;
    if (!$("chkMotionScheduleEnabled").checked) {
      hint.textContent = "当前状态：全天候侦测（未限定时段）";
      return;
    }
    const active = typeof activeFromServer === "boolean" ? activeFromServer : Boolean(state.statusPayload?.motion_schedule_active);
    const s = $("inpMotionStart").value || "08:00";
    const e = $("inpMotionEnd").value || "22:00";
    const motionOn = Boolean($("chkMotionEnabled")?.checked);
    const aiOn = Boolean($("chkAiEnabled")?.checked);
    if (!motionOn && !aiOn) {
      hint.textContent = `布防窗口 ${s} - ${e} · 注意：尚未开启上方“开启移动侦测”总开关，当前不会触发侦测`;
      return;
    }
    hint.textContent = `布防窗口 ${s} - ${e} · 当前${active ? "处于布防时段内（活跃）" : "处于布防时段外（暂停侦测 / 后台 0 占用）"}`;
  }

  function formatSessionMinutes(mins) {
    const m = Number(mins || 0);
    if (m <= 0) return "每次打开均需验证";
    if (m < 60) return `${m} 分钟`;
    if (m % 1440 === 0) return `${m / 1440} 天`;
    if (m % 60 === 0) return `${m / 60} 小时`;
    return `${m} 分钟`;
  }

  function renderSecuritySection(st) {
    const enabled = Boolean(st?.auth_enabled);
    const mins = Number(st?.auth_session_minutes ?? 0);
    state.authEnabled = enabled;
    state.authSessionMinutes = mins;
    if ($("btnQuickLock")) $("btnQuickLock").hidden = !enabled;

    const badge = $("secAuthBadge");
    const desc = $("secAuthDesc");
    const btnLockAll = $("btnLockAllDevices");
    const boxEn = $("boxAuthEnable");
    const boxMgr = $("boxAuthManage");
    if (!badge) return;

    if (enabled) {
      badge.textContent = "已启用密码保护";
      badge.className = "status-badge ready";
      const ttlDesc = mins <= 0 ? "每次打开或从后台切回均需输入 6 位数字密码" : `同一设备 ${formatSessionMinutes(mins)}内免重复输入`;
      desc.textContent = `${ttlDesc} · 连续输错 5 次锁定 60 秒`;
      if (btnLockAll) btnLockAll.hidden = false;
      if (boxEn) boxEn.hidden = true;
      if (boxMgr) boxMgr.hidden = false;
      const sel = $("selAuthSessionMinutes");
      if (sel) {
        const valStr = String(mins);
        if (![...sel.options].some((o) => o.value === valStr)) {
          const opt = document.createElement("option");
          opt.value = valStr;
          opt.textContent = formatSessionMinutes(mins);
          sel.appendChild(opt);
        }
        sel.value = valStr;
      }
    } else {
      badge.textContent = "未开启";
      badge.className = "status-badge";
      desc.textContent = "当前未启用独立访问密码，进入应用直接访问监控台。";
      if (btnLockAll) btnLockAll.hidden = true;
      if (boxEn) boxEn.hidden = false;
      if (boxMgr) boxMgr.hidden = true;
    }
    ["inpAuthNewPass", "inpAuthConfirmPass", "inpAuthCurPass", "inpAuthChangeNew", "inpAuthChangeConfirm", "inpAuthDisablePass"].forEach((id) => {
      if ($(id)) $(id).value = "";
    });
  }

  function renderPinBoxes() {
    const box = $("unlockPinBoxes");
    if (!box) return;
    const val = state.unlockPin;
    box.querySelectorAll(".pin-box").forEach((el, idx) => {
      const ch = val[idx] || "";
      el.textContent = ch ? (state.unlockShowDigits ? ch : "●") : "";
      el.classList.toggle("filled", Boolean(ch));
      el.classList.toggle("active", idx === Math.min(val.length, 5) && val.length < 6);
    });
  }

  function setAuthLockError(errMsg = "") {
    const pinErr = $("authLockError");
    const legErr = $("authLockErrorLegacy");
    [pinErr, legErr].forEach((el) => {
      if (!el) return;
      if (errMsg) {
        el.textContent = errMsg;
        el.hidden = false;
      } else {
        el.hidden = true;
        el.textContent = "";
      }
    });
  }

  function setUnlockMode(legacy) {
    state.unlockLegacyMode = Boolean(legacy);
    if ($("pinUnlockMode")) $("pinUnlockMode").hidden = state.unlockLegacyMode;
    if ($("legacyUnlockMode")) $("legacyUnlockMode").hidden = !state.unlockLegacyMode;
    if ($("authLockSub")) {
      $("authLockSub").textContent = state.unlockLegacyMode
        ? "请输入原字符密码（建议解锁后在「安全与隐私」修改为 6 位数字密码）"
        : "请输入 6 位数字访问密码以进入实时监控、录像回放与系统设置";
    }
    if ($("btnToggleLegacyUnlock")) {
      $("btnToggleLegacyUnlock").textContent = state.unlockLegacyMode ? "返回 6 位数字密码" : "使用旧版字符密码解锁";
    }
    if (state.unlockLegacyMode && $("inpUnlockPassword")) {
      setTimeout(() => $("inpUnlockPassword")?.focus(), 40);
    }
  }

  function showAuthLock(errMsg = "") {
    state.authUnlocked = false;
    state.unlockPin = "";
    state.unlockBusy = false;
    disconnectWs();
    if (state.mobileFsActive) exitMobileLandscapeFs();
    const ov = $("authLockOverlay");
    if (ov) ov.hidden = false;
    setUnlockMode(false);
    renderPinBoxes();
    setAuthLockError(errMsg);
    if ($("inpUnlockPassword")) $("inpUnlockPassword").value = "";
  }

  function hideAuthLock() {
    state.authUnlocked = true;
    state.unlockPin = "";
    state.unlockBusy = false;
    const ov = $("authLockOverlay");
    if (ov) ov.hidden = true;
    setAuthLockError("");
  }

  function renderHistoryToggle(wrapEl, listEl, totalCount, expanded, onToggle) {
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

  function renderNotifyHistoryItems(listEl, items) {
    items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "notify-hist-item";

      const meta = document.createElement("div");
      meta.className = "notify-hist-meta";

      const top = document.createElement("div");
      top.className = "notify-hist-top";
      const chEl = document.createElement("strong");
      chEl.textContent = it.channel_label || it.channel || "-";
      const evEl = document.createElement("span");
      evEl.textContent = `${it.event_label || it.event || "-"} · ${it.camera_name || "USB 摄像头"}`;
      const tmEl = document.createElement("span");
      tmEl.className = "muted";
      tmEl.textContent = it.time_str || "";
      top.append(chEl, evEl, tmEl);

      const msgEl = document.createElement("div");
      msgEl.className = "notify-hist-msg";
      msgEl.textContent = it.message || "";
      meta.append(top, msgEl);

      const resEl = document.createElement("span");
      resEl.className = it.ok ? "notify-badge-ok" : "notify-badge-fail";
      resEl.textContent = it.ok ? (it.video_sent ? "成功 (含视频)" : it.image_sent ? "成功 (含图)" : "成功") : "失败";

      row.append(meta, resEl);
      listEl.appendChild(row);
    });
  }

  function renderNotifyHistoryDom() {
    const list = $("notifyHistoryList");
    const toggleWrap = $("notifyHistoryToggleWrap");
    if (!list) return;
    list.innerHTML = "";
    const items = Array.isArray(state.notifyHistoryItems) ? state.notifyHistoryItems : [];
    const total = Number(state.notifyHistoryTotal ?? items.length);
    const clearBtn = $("btnClearNotifyHistory");
    if (clearBtn) clearBtn.disabled = total === 0;

    if (items.length === 0) {
      list.classList.remove("is-expanded");
      if (toggleWrap) {
        toggleWrap.innerHTML = "";
        toggleWrap.hidden = true;
      }
      const empty = document.createElement("div");
      empty.className = "muted small";
      empty.textContent = "暂无报警推送记录";
      list.appendChild(empty);
      return;
    }

    renderNotifyHistoryItems(list, items);
    list.classList.toggle("is-expanded", items.length > HISTORY_COLLAPSED_LIMIT);
    if (!toggleWrap) return;
    toggleWrap.innerHTML = "";
    const showBtn = Boolean(state.notifyHistoryHasMore) || items.length > HISTORY_COLLAPSED_LIMIT;
    toggleWrap.hidden = !showBtn;
    if (!showBtn) return;

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-ghost btn-sm hist-toggle-btn";
    if (state.notifyHistoryHasMore) {
      btn.disabled = Boolean(state.notifyHistoryLoading);
      btn.textContent = state.notifyHistoryLoading
        ? "加载中..."
        : `加载更多（已显示 ${items.length} / 共 ${total} 条）`;
      btn.addEventListener("click", loadMoreNotifyHistory);
    } else {
      btn.textContent = `收起至最新 ${HISTORY_COLLAPSED_LIMIT} 条`;
      btn.addEventListener("click", () => {
        state.notifyHistoryItems = state.notifyHistoryItems.slice(0, HISTORY_COLLAPSED_LIMIT);
        state.notifyHistoryHasMore = total > state.notifyHistoryItems.length;
        renderNotifyHistoryDom();
      });
    }
    toggleWrap.appendChild(btn);
  }

  async function loadMoreNotifyHistory() {
    if (state.notifyHistoryLoading) return;
    state.notifyHistoryLoading = true;
    renderNotifyHistoryDom();
    try {
      const offset = state.notifyHistoryItems.length;
      const res = await apiJson(`/api/notify/history?offset=${offset}&limit=10`);
      const more = Array.isArray(res.items) ? res.items : [];
      state.notifyHistoryItems = [...state.notifyHistoryItems, ...more];
      state.notifyHistoryTotal = Number(res.total ?? state.notifyHistoryItems.length);
      state.notifyHistoryHasMore = Boolean(res.has_more);
    } catch (err) {
      toast(`加载更多推送记录失败: ${err.message}`, "err");
    } finally {
      state.notifyHistoryLoading = false;
      renderNotifyHistoryDom();
    }
  }

  function renderNotifyStatus(notify, resetList = false) {
    state.lastNotifyData = notify || {};
    const badge = $("notifyStatsBadge");
    if (badge) {
      const quietText = notify?.quiet_active ? " · 静默中" : "";
      badge.textContent = `成功 ${notify?.sent_count ?? 0} · 失败 ${notify?.failed_count ?? 0}${quietText}`;
      badge.className = notify?.enabled ? "status-badge ready" : "status-badge";
    }
    const head = Array.isArray(notify?.history) ? notify.history : [];
    const total = Number(notify?.history_total ?? head.length);
    const hasMore = Boolean(notify?.history_has_more ?? (total > head.length));
    if (resetList || state.notifyHistoryItems.length <= HISTORY_COLLAPSED_LIMIT) {
      state.notifyHistoryItems = head.slice();
      state.notifyHistoryTotal = total;
      state.notifyHistoryHasMore = hasMore;
    } else {
      state.notifyHistoryTotal = total;
      state.notifyHistoryHasMore = total > state.notifyHistoryItems.length;
    }
    renderNotifyHistoryDom();
  }

  function renderFeishuBotStatus(bot) {
    const badge = $("feishuBotStateBadge");
    if (badge) {
      if (!bot?.enabled) {
        badge.textContent = "未启用";
        badge.className = "status-badge";
      } else if (bot?.connected) {
        badge.textContent = "长连接在线";
        badge.className = "status-badge ready";
      } else {
        badge.textContent = bot?.state === "reconnecting" ? "重连中" : "连接中";
        badge.className = "status-badge warn";
      }
    }
    const detail = $("feishuBotDetailText");
    if (detail) {
      if (bot?.last_error) {
        detail.textContent = `连接提示：${bot.last_error}`;
      } else if (bot?.last_command_at && bot?.last_command_text) {
        detail.textContent = `最近指令 (${bot.last_command_at})：${bot.last_command_text} · 共处理 ${bot.commands_handled ?? 0} 次`;
      } else {
        detail.textContent = "需在飞书开放平台开启「机器人」，事件订阅选长连接并添加 im.message.receive_v1；如需直接点击卡片菜单按钮，请在「回调配置」选长连接并添加 card.action.trigger。";
      }
    }
  }

  function populateAgentBindSelect(interfaces, selectedBind) {
    const sel = $("selAgentApiBind");
    if (!sel) return;
    const list =
      Array.isArray(interfaces) && interfaces.length > 0
        ? interfaces
        : [
            { ip: "0.0.0.0", ifname: "all", kind: "all", label: "0.0.0.0 — 所有网卡（局域网 / Tailscale / 本机均可连）" },
            { ip: "127.0.0.1", ifname: "lo", kind: "loopback", label: "127.0.0.1 — lo（仅 NAS 本机回环）" },
          ];
    const target = String(selectedBind || "0.0.0.0").trim() || "0.0.0.0";
    sel.innerHTML = "";
    const seen = new Set();
    list.forEach((it) => {
      const ip = String(it?.ip || "").trim();
      if (!ip) return;
      const opt = document.createElement("option");
      opt.value = ip;
      opt.textContent = it.label || `${ip} — ${it.ifname || "iface"}`;
      sel.appendChild(opt);
      seen.add(ip);
    });
    if (!seen.has(target)) {
      const opt = document.createElement("option");
      opt.value = target;
      opt.textContent = `${target}（当前离线 / 已保存）`;
      sel.appendChild(opt);
    }
    sel.value = target;
  }

  function buildAgentSnippetUrls(agentData) {
    const origin = window.location.origin;
    const prefix = BASE_PATH || "";
    const gwBase = `${origin}${prefix}`;
    const gwMcp = `${gwBase}/mcp`;
    const gwOpenApi = `${gwBase}/api/agent/openapi.json`;
    const standaloneOn = $("chkAgentApiEnabled")
      ? Boolean($("chkAgentApiEnabled").checked)
      : Boolean(agentData?.enabled);
    const bind = ($("selAgentApiBind")?.value || agentData?.bind || "0.0.0.0").trim() || "0.0.0.0";
    const port = Number($("numAgentApiPort")?.value || agentData?.port || 8556) || 8556;
    const ifaces = Array.isArray(agentData?.interfaces) ? agentData.interfaces : [];

    let primaryBase = gwBase;
    const altBases = [];
    if (standaloneOn) {
      let host = "";
      if (bind !== "0.0.0.0") {
        host = bind;
      } else {
        const winHost = window.location.hostname || "";
        const reachable = ifaces.filter((it) => ["tailscale", "vpn", "lan"].includes(it.kind) && it.ip);
        if (winHost && !winHost.endsWith(".fnos.net")) {
          host = winHost;
        } else if (reachable.length > 0) {
          host = reachable[0].ip;
        } else {
          host = winHost || "NAS_IP";
        }
        reachable.forEach((it) => {
          if (it.ip !== host) {
            const url = `http://${it.ip}:${port}`;
            if (!altBases.some((a) => a.base === url)) {
              altBases.push({ label: it.label || it.ifname || it.ip, base: url });
            }
          }
        });
      }
      primaryBase = `http://${host}:${port}`;
    }

    return {
      mcpUrl: `${primaryBase}/mcp`,
      openApiUrl: `${primaryBase}/api/agent/openapi.json`,
      restBase: primaryBase,
      gwMcpUrl: gwMcp,
      gwOpenApiUrl: gwOpenApi,
      standaloneOn,
      bind,
      port,
      altBases,
    };
  }

  function buildAgentPromptText(urls, tokenVal) {
    const tok = tokenVal || "<在此替换为生成的Token>";
    const stPayload = state.statusPayload || {};
    const st = stPayload.settings || {};
    const agentState = state.lastAgentData || stPayload.agent || {};
    const cams = Array.isArray(state.cameras) ? state.cameras : [];
    const defaultCam = cams.find((c) => c.device === state.selectedDevice) || cams[0] || null;
    const defaultDev = defaultCam ? defaultCam.device : "/dev/video0";
    const anyPtz = cams.some((c) => Boolean(c?.ptz?.supported));

    const unsavedChanged =
      Boolean(stPayload.settings) &&
      (urls.standaloneOn !== Boolean(st.agent_api_enabled) ||
        urls.bind !== String(st.agent_api_bind || "0.0.0.0") ||
        urls.port !== Number(st.agent_api_port ?? 8556));

    const modeDesc = urls.standaloneOn
      ? `独立 TCP 端口直连（监听网卡 \`${urls.bind}\`，端口 \`${urls.port}\`）`
      : "未开启独立 TCP 端口（注意：飞牛统一网关 /app/usb-camera 会校验 NAS 登录态，外部 Agent 直接携带 Bearer Token 会被网关返回 invalid token；请先开启独立端口并通过 Tailscale / 局域网 / 自建 HTTPS 反代直连）";
    const unsavedLine = unsavedChanged
      ? "\n- 注：当前独立端口配置有未保存修改，请先点击页面底部「保存设置」使其生效。"
      : "";
    const altLines =
      urls.altBases.length > 0
        ? urls.altBases.map((a) => `  - ${a.label}: ${a.base}/mcp`).join("\n")
        : "";
    const altBlock = altLines ? `\n- 其他可用直连网卡：\n${altLines}` : "";

    const embedActive = Boolean($("chkAgentEmbedNewSecret")?.checked && state.lastCreatedAgentSecret);
    const scopeRank = { readonly: 1, arming: 2, admin: 3 };
    const scopeDescMap = {
      readonly: "readonly（只读查看状态、时间轴与实时抓拍；布防/录像/云台修改会返回 403）",
      arming: "arming（含全部查询/抓拍，以及布防切换、AI 开关、手动录像与云台控制）",
      admin: "admin（完整只读、抓拍、布防、录像与云台控制权限）",
    };
    const tokenList = Array.isArray(agentState.tokens) ? agentState.tokens : [];
    let effectiveScope = "";
    if (embedActive && state.lastCreatedAgentScope) {
      effectiveScope = state.lastCreatedAgentScope;
    } else if (tokenList.length > 0) {
      effectiveScope = tokenList.reduce((best, item) => {
        const s = String(item?.scope || "readonly");
        return (scopeRank[s] || 0) >= (scopeRank[best] || 0) ? s : best;
      }, "readonly");
    }
    const scopeSummary = effectiveScope
      ? `${scopeDescMap[effectiveScope] || effectiveScope}${!embedActive && tokenList.length > 1 ? `（当前共 ${tokenList.length} 个有效令牌，以上为最高权限）` : ""}`
      : "尚未创建有效令牌（请先在「Agent 访问」生成 Bearer Token 并替换上方占位符）";

    const camLines =
      cams.length > 0
        ? cams.map((c) => `- ${c.name || "USB 摄像头"}（\`${c.device}\`${c.ptz?.supported ? "，支持云台 PTZ" : "，无云台"}）`)
        : ["- 当前暂未检测到在线 USB 摄像头（调用前请先执行 list_cameras 确认设备挂载）"];

    const motionStatus = `${st.motion_enabled ? "已开启" : "未开启"}${st.motion_background_armed ? "（含后台持续布防）" : ""}${st.motion_schedule_enabled ? `，定时 ${st.motion_schedule_start || "08:00"}-${st.motion_schedule_end || "22:00"}` : ""}`;
    const aiTargets = Array.isArray(st.ai_targets) && st.ai_targets.length ? st.ai_targets.join(" / ") : "无";
    const aiStatus = `${st.ai_enabled ? "已开启" : "未开启"}（${stPayload.ai?.ready ? "引擎与模型已就绪" : "引擎或模型未就绪"}，检测目标：${aiTargets}）`;
    const recMode = st.record_schedule_mode === "continuous" ? "全时录像" : "仅画面变化录像";
    const recStatus = st.record_schedule_enabled
      ? `已开启（${st.record_schedule_start || "08:00"}-${st.record_schedule_end || "22:00"}，${recMode}）`
      : "未开启";
    const rtspStatus = st.rtsp_enabled ? `已开启（端口 ${st.rtsp_port ?? 8554}）` : "未开启";
    const enabledChannels = [];
    if (st.notify_wecom_enabled) enabledChannels.push("企业微信");
    if (st.notify_feishu_enabled) enabledChannels.push("飞书 Webhook");
    if (st.notify_feishu_app_enabled) enabledChannels.push("飞书自建应用");
    if (st.notify_feishu_bot_enabled) enabledChannels.push("飞书长连接机器人");
    const notifyStatus = enabledChannels.length ? enabledChannels.join("、") : "未启用";

    const ptzNote = anyPtz ? "" : "（当前已接入摄像头不支持 PTZ）";

    return [
      "你现在可以接入并控制我的飞牛 NAS「USB 摄像头」监控系统。以下信息已按当前设备与系统配置自动生成：",
      "",
      "## 1. 接入端点与鉴权",
      `- 当前接入方式：${modeDesc}${unsavedLine}`,
      `- MCP (Streamable HTTP JSON-RPC 2.0)：${urls.mcpUrl}`,
      `- OpenAPI 3.0 描述文件：${urls.openApiUrl}`,
      `- REST API 基址：${urls.restBase}`,
      `- 鉴权请求头：Authorization: Bearer ${tok}`,
      `- 令牌权限说明：${scopeSummary}${altBlock}`,
      "",
      "## 2. 当前已接入摄像头",
      ...camLines,
      "",
      "## 3. 当前系统运行策略",
      `- 移动侦测：${motionStatus}`,
      `- AI 人形/宠物识别：${aiStatus}`,
      `- 定时录像：${recStatus}`,
      `- RTSP / go2rtc 推流：${rtspStatus}`,
      `- 主动告警通道：${notifyStatus}`,
      "",
      "## 4. 工具清单与调用格式",
      `- 查询设备列表：\`list_cameras\` ｜ \`GET ${urls.restBase}/api/agent/cameras\``,
      `- 查询实时状态：\`get_camera_status\` ｜ \`GET ${urls.restBase}/api/agent/status?device=${encodeURIComponent(defaultDev)}\``,
      `- 实时抓拍识图：\`capture_snapshot\` ｜ \`POST ${urls.restBase}/api/agent/snapshot\`，Body: \`{"device":"${defaultDev}","save_to_nas":false}\`（MCP 直接返回 Base64 JPEG 图片块）`,
      `- 查询时间轴事件：\`query_timeline\` ｜ \`GET ${urls.restBase}/api/agent/timeline?date=YYYY-MM-DD&tags=ai_person,ai_pet,motion&limit=20\``,
      `- 切换布防/AI（需 arming）：\`set_arming\` ｜ \`POST ${urls.restBase}/api/agent/arming\`，Body: \`{"motion_enabled":true,"motion_background_armed":true,"ai_enabled":true}\``,
      `- 启停手动录像（需 arming）：\`start_recording\` / \`stop_recording\` ｜ \`POST ${urls.restBase}/api/agent/record/start\` 与 \`/stop\`，Body: \`{"device":"${defaultDev}"}\``,
      `- 云台控制（需 arming）${ptzNote}：\`control_ptz\` ｜ \`POST ${urls.restBase}/api/agent/ptz\`，Body: \`{"device":"${defaultDev}","action":"left|right|up|down|zoom_in|zoom_out|reset"}\``,
      "",
      "## 5. 快速连通性自检（curl）",
      `\`\`\`bash\ncurl -sS -H "Authorization: Bearer ${tok}" "${urls.restBase}/api/agent/status?device=${encodeURIComponent(defaultDev)}"\n\`\`\``,
      "",
      "## 6. 操作约定",
      "1. 询问实时画面、门口快递或人员/宠物情况时，请先调用 `capture_snapshot` 抓图并基于画面直接回答。",
      "2. 询问今日监控动态或告警记录时，请调用 `query_timeline` 汇总事件次数、时间段与标签。",
      "3. 涉及撤防、关闭 AI 识别或停止录像等降低安防覆盖的操作，除非用户指令明确，否则执行前先向用户确认。",
    ].join("\n");
  }

  function refreshAgentSnippets(agentData) {
    const data = agentData || state.lastAgentData || {};
    const urls = buildAgentSnippetUrls(data);
    const embed = Boolean($("chkAgentEmbedNewSecret")?.checked && state.lastCreatedAgentSecret);
    const tokStr = embed ? state.lastCreatedAgentSecret : "<在此替换为生成的Token>";
    if ($("agentOpenApiUrl")) $("agentOpenApiUrl").textContent = urls.openApiUrl;
    if ($("agentMcpSnippet")) {
      const mcpObj = {
        mcpServers: {
          "fnos-usb-camera": {
            transport: "streamable-http",
            url: urls.mcpUrl,
            headers: {
              Authorization: `Bearer ${tokStr}`,
            },
          },
        },
      };
      $("agentMcpSnippet").textContent = JSON.stringify(mcpObj, null, 2);
    }
    if ($("agentPromptSnippet")) {
      $("agentPromptSnippet").textContent = buildAgentPromptText(urls, tokStr);
    }
  }

  function formatUnixTimeShort(ts) {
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

  function renderAgentStatus(agentData, syncSnippets = false) {
    const data = agentData || {};
    state.lastAgentData = data;
    const srv = data.server || {};
    const listening = Boolean(srv.listening ?? srv.running);
    const listenErr = srv.error || srv.last_error || "";
    const badge = $("agentListenerBadge");
    if (badge) {
      if (listenErr) {
        badge.textContent = "端口冲突/异常";
        badge.className = "status-badge err";
      } else if (data.enabled && listening) {
        badge.textContent = `独立监听 :${data.port}`;
        badge.className = "status-badge ready";
      } else if (data.enabled) {
        badge.textContent = "待启动";
        badge.className = "status-badge warn";
      } else {
        badge.textContent = "未开启独立端口";
        badge.className = "status-badge";
      }
    }
    const errEl = $("agentListenError");
    if (errEl) {
      errEl.hidden = !listenErr;
      errEl.textContent = listenErr;
    }

    const tokens = Array.isArray(data.tokens) ? data.tokens : [];
    if (tokens.length === 0 && state.lastCreatedAgentSecret) {
      state.lastCreatedAgentSecret = "";
      state.lastCreatedAgentScope = "";
      if ($("agentNewSecretBox")) $("agentNewSecretBox").hidden = true;
    }
    const sumEl = $("agentTokenSummary");
    if (sumEl) sumEl.textContent = `共 ${tokens.length} 个有效令牌`;

    const tokList = $("agentTokenList");
    if (tokList) {
      tokList.innerHTML = "";
      if (tokens.length === 0) {
        const empty = document.createElement("div");
        empty.className = "muted small";
        empty.textContent = "暂无访问令牌，请在上方生成 Bearer Token 后接入外部 Agent。";
        tokList.appendChild(empty);
      } else {
        const scopeNames = { readonly: "只读", arming: "布防/录像", admin: "完全控制" };
        tokens.forEach((tk) => {
          const row = document.createElement("div");
          row.className = "agent-token-row";
          const meta = document.createElement("div");
          meta.className = "agent-token-meta";
          const top = document.createElement("div");
          top.className = "agent-token-top";
          const nameEl = document.createElement("strong");
          nameEl.textContent = tk.name || "Agent Token";
          const scEl = document.createElement("span");
          scEl.className = "agent-scope-pill";
          scEl.textContent = scopeNames[tk.scope] || tk.scope;
          const pfxEl = document.createElement("code");
          pfxEl.textContent = tk.prefix || "usbc_***";
          top.append(nameEl, scEl, pfxEl);

          const sub = document.createElement("div");
          sub.className = "muted small";
          const usedInfo = tk.last_used_at ? `最近使用 ${formatUnixTimeShort(tk.last_used_at)} (${tk.call_count ?? 0}次)` : "尚未使用";
          sub.textContent = `创建于 ${formatUnixTimeShort(tk.created_at)} · ${usedInfo}`;
          meta.append(top, sub);

          const revBtn = document.createElement("button");
          revBtn.type = "button";
          revBtn.className = "btn btn-danger btn-sm";
          revBtn.textContent = "吊销";
          revBtn.addEventListener("click", async () => {
            revBtn.disabled = true;
            try {
              const res = await apiJson(`/api/agent/admin/tokens?id=${encodeURIComponent(tk.id)}`, {
                method: "DELETE",
              });
              if (res.agent) renderAgentStatus(res.agent, true);
              toast(`已吊销令牌：${tk.name}`);
            } catch (err) {
              toast(`吊销失败: ${err.message}`, "err");
              revBtn.disabled = false;
            }
          });
          row.append(meta, revBtn);
          tokList.appendChild(row);
        });
      }
    }

    if (syncSnippets || ($("agentOpenApiUrl") && $("agentOpenApiUrl").textContent === "-")) {
      refreshAgentSnippets(data);
    }

    const auditList = $("agentAuditList");
    const auditToggleWrap = $("agentAuditToggleWrap");
    if (auditList) {
      auditList.innerHTML = "";
      const audits = Array.isArray(data.audit) ? data.audit : [];
      if (audits.length === 0) {
        renderHistoryToggle(auditToggleWrap, auditList, 0, false, () => {});
        const empty = document.createElement("div");
        empty.className = "muted small";
        empty.textContent = "暂无 Agent 接口调用记录";
        auditList.appendChild(empty);
      } else {
        const visibleAudits = state.agentAuditExpanded ? audits : audits.slice(0, HISTORY_COLLAPSED_LIMIT);
        visibleAudits.forEach((au) => {
          const row = document.createElement("div");
          row.className = "notify-hist-item";
          const meta = document.createElement("div");
          meta.className = "notify-hist-meta";
          const top = document.createElement("div");
          top.className = "notify-hist-top";
          const nmEl = document.createElement("strong");
          nmEl.textContent = au.token_name || "Agent";
          const toolEl = document.createElement("span");
          toolEl.textContent = `${String(au.protocol || "rest").toUpperCase()} · ${au.action || "-"}`;
          const tmEl = document.createElement("span");
          tmEl.className = "muted";
          tmEl.textContent = au.time_str || "";
          top.append(nmEl, toolEl, tmEl);
          const msgEl = document.createElement("div");
          msgEl.className = "notify-hist-msg";
          msgEl.textContent = au.summary || "";
          meta.append(top, msgEl);
          const resEl = document.createElement("span");
          resEl.className = au.ok ? "notify-badge-ok" : "notify-badge-fail";
          resEl.textContent = au.ok ? "允许" : "拒绝";
          row.append(meta, resEl);
          auditList.appendChild(row);
        });
        renderHistoryToggle(auditToggleWrap, auditList, audits.length, state.agentAuditExpanded, () => {
          state.agentAuditExpanded = !state.agentAuditExpanded;
          renderAgentStatus(state.lastAgentData || {}, false);
        });
      }
    }
  }

  function populateDirSelect(sel, locs, activeId) {
    sel.innerHTML = "";
    locs.forEach((loc) => {
      if (loc.id.startsWith("custom:")) return;
      const opt = document.createElement("option");
      opt.value = loc.id;
      opt.textContent = loc.writable ? loc.label : `${loc.label} [不可写]`;
      sel.appendChild(opt);
    });
    const customOpt = document.createElement("option");
    customOpt.value = "custom";
    customOpt.textContent = "自定义绝对路径...";
    sel.appendChild(customOpt);

    if (activeId === "custom" || activeId?.startsWith("custom:")) {
      sel.value = "custom";
    } else if ([...sel.options].some((o) => o.value === activeId)) {
      sel.value = activeId;
    } else if (sel.options[0]) {
      sel.value = sel.options[0].value;
    }
  }

  function renderGpuSection(gpus, activeEnc, st) {
    $("gpuBannerTitle").textContent = `当前生效编码器: ${activeEnc.label || "CPU (libx264)"} — ${activeEnc.gpu_name || ""}`;
    $("gpuBannerSub").textContent = activeEnc.fallback_reason || "硬件编码路径就绪，录像与 RTSP 转码将按此策略执行。";

    const selDev = $("selGpuDevice");
    selDev.innerHTML = "";
    gpus.forEach((g) => {
      const opt = document.createElement("option");
      opt.value = g.device;
      opt.textContent = `${g.kind_label} · ${g.name} (${g.device})`;
      selDev.appendChild(opt);
    });
    if (st.hw_accel_device) selDev.value = st.hw_accel_device;

    const tbody = $("gpuTableBody");
    tbody.innerHTML = "";
    if (gpus.length === 0) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted">未探测到 /dev/dri/renderD* 或 NVIDIA GPU 设备，将使用 CPU 软件编码。</td></tr>';
      return;
    }
    gpus.forEach((g) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${g.kind_label}</td>
        <td>${g.name}</td>
        <td><code>${g.device}</code></td>
        <td>${(g.backends || []).map((b) => b.toUpperCase()).join(", ") || "无可用硬编"}</td>
        <td>${g.accessible ? '<span style="color:#6ee7b7">可读写</span>' : '<span style="color:#fca5a5">无权限</span>'}</td>
      `;
      tbody.appendChild(tr);
    });
  }

  function drawPolygonsOnCanvas(ctx, w, h, polygons, isInvert) {
    const strokeCol = isInvert ? "#fb7185" : "#60a5fa";
    const fillCol = isInvert ? "rgba(244, 63, 94, 0.24)" : "rgba(59, 130, 246, 0.26)";
    ctx.save();
    ctx.font = "600 12px -apple-system, BlinkMacSystemFont, sans-serif";
    polygons.forEach((poly, idx) => {
      if (!poly || poly.length < 3) return;
      ctx.beginPath();
      poly.forEach((pt, i) => {
        const px = pt[0] * w;
        const py = pt[1] * h;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.closePath();
      ctx.fillStyle = fillCol;
      ctx.fill();
      ctx.strokeStyle = strokeCol;
      ctx.lineWidth = 2;
      ctx.stroke();

      poly.forEach((pt) => {
        ctx.beginPath();
        ctx.arc(pt[0] * w, pt[1] * h, 4, 0, Math.PI * 2);
        ctx.fillStyle = strokeCol;
        ctx.fill();
      });

      const label = `${isInvert ? "屏蔽" : "警戒"} ${idx + 1}`;
      ctx.fillStyle = strokeCol;
      ctx.fillRect(poly[0][0] * w, Math.max(0, poly[0][1] * h - 20), 56, 18);
      ctx.fillStyle = "#04060a";
      ctx.fillText(label, poly[0][0] * w + 5, Math.max(13, poly[0][1] * h - 6));
    });
    ctx.restore();
  }

  function renderRoiCanvas() {
    const canvas = $("roiDrawCanvas");
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(640, Math.round(rect.width || 640));
    const h = Math.max(360, Math.round(rect.height || 360));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, w, h);

    if (state.roiPolygonsDraft.length > 0) {
      drawPolygonsOnCanvas(ctx, w, h, state.roiPolygonsDraft, state.roiInvertDraft);
    }

    // In-progress polygon preview
    if (state.roiDrawMode === "poly" && state.roiCurrentPoly.length > 0) {
      const col = state.roiInvertDraft ? "#fda4af" : "#93c5fd";
      ctx.save();
      ctx.strokeStyle = col;
      ctx.lineWidth = 2;
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      state.roiCurrentPoly.forEach((pt, i) => {
        const px = pt[0] * w;
        const py = pt[1] * h;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      if (state.roiHoverPt) {
        ctx.lineTo(state.roiHoverPt[0] * w, state.roiHoverPt[1] * h);
      }
      ctx.stroke();
      ctx.setLineDash([]);
      state.roiCurrentPoly.forEach((pt, i) => {
        ctx.beginPath();
        ctx.arc(pt[0] * w, pt[1] * h, i === 0 ? 6 : 4, 0, Math.PI * 2);
        ctx.fillStyle = i === 0 ? "#10b981" : col;
        ctx.fill();
      });
      ctx.restore();
    }

    // In-progress rectangle drag preview
    if (state.roiDrawMode === "rect" && state.roiRectStart && state.roiRectEnd) {
      const x1 = Math.min(state.roiRectStart[0], state.roiRectEnd[0]) * w;
      const y1 = Math.min(state.roiRectStart[1], state.roiRectEnd[1]) * h;
      const rw = Math.abs(state.roiRectEnd[0] - state.roiRectStart[0]) * w;
      const rh = Math.abs(state.roiRectEnd[1] - state.roiRectStart[1]) * h;
      ctx.save();
      ctx.fillStyle = state.roiInvertDraft ? "rgba(244, 63, 94, 0.2)" : "rgba(59, 130, 246, 0.22)";
      ctx.strokeStyle = state.roiInvertDraft ? "#fb7185" : "#60a5fa";
      ctx.lineWidth = 2;
      ctx.setLineDash([6, 4]);
      ctx.fillRect(x1, y1, rw, rh);
      ctx.strokeRect(x1, y1, rw, rh);
      ctx.restore();
    }

    const cnt = state.roiPolygonsDraft.length;
    const modeLabel = state.roiInvertDraft ? "屏蔽区" : "警戒区";
    $("roiZoneSummary").textContent = cnt === 0
      ? "当前: 全屏侦测 (0 个自定义区域)"
      : `当前: ${modeLabel}模式 · 已绘制 ${cnt} 个区域`;
    const finishBtn = $("btnRoiFinishPoly");
    if (finishBtn) {
      finishBtn.hidden = !(state.roiDrawMode === "poly" && state.roiCurrentPoly.length >= 3);
    }
  }

  function normCanvasPoint(canvas, clientX, clientY) {
    const r = canvas.getBoundingClientRect();
    const x = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
    const y = Math.max(0, Math.min(1, (clientY - r.top) / Math.max(1, r.height)));
    return [Number(x.toFixed(4)), Number(y.toFixed(4))];
  }

  function commitCurrentPoly() {
    if (state.roiCurrentPoly.length >= 3) {
      if (state.roiPolygonsDraft.length >= 16) {
        toast("最多支持 16 个自定义 ROI 区域", "warn");
      } else {
        state.roiPolygonsDraft.push([...state.roiCurrentPoly]);
        markSectionDirty("motion");
      }
    }
    state.roiCurrentPoly = [];
    state.roiHoverPt = null;
    renderRoiCanvas();
  }

  function refreshRoiBackground() {
    const dev = state.selectedDevice || state.cameras[0]?.device;
    if (!dev) return;
    const img = $("roiBgImg");
    img.onload = () => {
      if (img.naturalWidth > 0 && img.naturalHeight > 0 && $("roiEditorWrap")) {
        $("roiEditorWrap").style.aspectRatio = `${img.naturalWidth} / ${img.naturalHeight}`;
        setTimeout(renderRoiCanvas, 20);
      }
    };
    img.src = mediaUrl(`/api/snapshot/download?device=${encodeURIComponent(dev)}&t=${Date.now()}`);
  }

  function updateRecScheduleHint(activeFromServer) {
    const hint = $("recScheduleHint");
    if (!hint) return;
    if (!$("chkRecScheduleEnabled")?.checked) {
      hint.textContent = "当前状态：未开启定时录像";
      return;
    }
    const mode = document.querySelector('input[name="recScheduleMode"]:checked')?.value || "motion_only";
    const active = typeof activeFromServer === "boolean" ? activeFromServer : Boolean(state.statusPayload?.record_schedule_active);
    const s = $("inpRecStart")?.value || "08:00";
    const e = $("inpRecEnd")?.value || "22:00";
    const modeLabel = mode === "continuous" ? "持续分段录像" : "仅画面变化录像";
    hint.textContent = `定时窗口 ${s} - ${e} · 策略：${modeLabel} · 当前${active ? "处于窗口内（已激活）" : "处于窗口外（待机 0 占用）"}`;
  }

  function renderAiStatus(ai) {
    const badge = $("aiStatusBadge");
    const desc = $("aiRuntimeDesc");
    const modelDesc = $("aiModelDesc");
    const btnInstall = $("btnAiInstall");
    const btnUninstall = $("btnAiUninstall");
    const logEl = $("aiInstallLog");

    if (ai.installing) {
      badge.textContent = "处理中...";
      badge.className = "status-badge busy";
      desc.textContent = "正在后台执行 AI 运行时或模型下载...";
      btnInstall.disabled = true;
      btnUninstall.hidden = true;
      logEl.hidden = false;
      logEl.textContent = (ai.install_log || []).join("\n");
      scheduleAiPoll();
    } else if (ai.venv_exists) {
      badge.textContent = ai.ready ? "全部就绪" : "运行时就绪";
      badge.className = ai.ready ? "status-badge ready" : "status-badge busy";
      desc.textContent = ai.running_pid
        ? `运行时 (${ai.runtime_size_mb || 0} MB) · 推理常驻 PID ${ai.running_pid}`
        : `onnxruntime 已安装 (${ai.runtime_size_mb || 0} MB) · 当前按需待机 0 内存`;
      btnInstall.textContent = "重装/修复运行时";
      btnInstall.disabled = false;
      btnUninstall.hidden = false;
      logEl.hidden = !(ai.install_error);
      if (ai.install_error) logEl.textContent = ai.install_error;
      stopAiPoll();
    } else {
      badge.textContent = "未安装";
      badge.className = "status-badge";
      desc.textContent = "包内未预置推理库，点击安装独立 AI 虚拟环境 (onnxruntime + numpy + pillow)";
      btnInstall.textContent = "安装推理运行时";
      btnInstall.disabled = false;
      btnUninstall.hidden = !ai.model_exists;
      if (ai.install_error || (ai.install_log && ai.install_log.length)) {
        logEl.hidden = false;
        logEl.textContent = [...(ai.install_log || []), ai.install_error ? `错误: ${ai.install_error}` : ""].filter(Boolean).join("\n");
      } else {
        logEl.hidden = true;
      }
      stopAiPoll();
    }

    if (ai.model_exists) {
      modelDesc.textContent = `已加载 ONNX 模型 (${ai.model_size_mb} MB)，可直接识别或更换模型`;
    } else {
      modelDesc.textContent = "尚未提供 .onnx 模型文件：请选择下方 URL 下载、本地上传或路径导入";
    }
    $("chkAiEnabled").disabled = !ai.ready;
  }

  function scheduleAiPoll() {
    if (state.aiPollTimer) return;
    state.aiPollTimer = setInterval(async () => {
      try {
        const ai = await apiJson("/api/ai/status");
        if (state.statusPayload) state.statusPayload.ai = ai;
        renderAiStatus(ai);
        updateLiveDockFromSettings(state.statusPayload);
      } catch (_e) {}
    }, 1500);
  }

  function stopAiPoll() {
    if (state.aiPollTimer) {
      clearInterval(state.aiPollTimer);
      state.aiPollTimer = null;
    }
  }

  function renderRtspStatus(rtsp) {
    const badge = $("rtspStatusBadge");
    const desc = $("rtspRuntimeDesc");
    const btnInstall = $("btnRtspInstall");
    const btnRestart = $("btnRtspRestart");
    const btnUninstall = $("btnRtspUninstall");
    const logEl = $("rtspInstallLog");

    if (rtsp.installing) {
      badge.textContent = "安装中...";
      badge.className = "status-badge busy";
      desc.textContent = `正在下载 go2rtc ${rtsp.version || ""}...`;
      btnInstall.disabled = true;
      btnRestart.hidden = true;
      btnUninstall.hidden = true;
      logEl.hidden = false;
      logEl.textContent = (rtsp.install_log || []).join("\n");
      scheduleRtspPoll();
    } else if (rtsp.installed) {
      badge.textContent = rtsp.running ? "运行中" : "已安装(未启用)";
      badge.className = rtsp.running ? "status-badge ready" : "status-badge";
      const apiPart = rtsp.api_port > 0 ? ` · WebUI :${rtsp.api_port}` : "";
      const rtcPart = rtsp.webrtc_port > 0 ? ` · WebRTC :${rtsp.webrtc_port}` : "";
      desc.textContent = rtsp.last_error
        ? `异常: ${rtsp.last_error}`
        : `go2rtc ${rtsp.version} · RTSP :${rtsp.port}${apiPart}${rtcPart} · 按需转码零空闲占用`;
      btnInstall.textContent = "已安装";
      btnInstall.disabled = true;
      btnRestart.hidden = !rtsp.running;
      btnUninstall.hidden = false;
      logEl.hidden = true;
      stopRtspPoll();
    } else {
      badge.textContent = "未安装";
      badge.className = "status-badge";
      desc.textContent = "包内未预置推流网关，点击按需下载 go2rtc (~6 MB)";
      btnInstall.textContent = "一键安装 go2rtc";
      btnInstall.disabled = false;
      btnRestart.hidden = true;
      btnUninstall.hidden = true;
      if (rtsp.install_error || (rtsp.install_log && rtsp.install_log.length)) {
        logEl.hidden = false;
        logEl.textContent = [...(rtsp.install_log || []), rtsp.install_error ? `错误: ${rtsp.install_error}` : ""].filter(Boolean).join("\n");
      } else {
        logEl.hidden = true;
      }
      stopRtspPoll();
    }

    const list = $("rtspStreamsList");
    const audioSel = $("selRtspAudioDevice");
    if (audioSel && Array.isArray(rtsp.alsa_devices)) {
      const curVal = state.settingsDirtySections.has("rtsp")
        ? (audioSel.value || state.statusPayload?.settings?.rtsp_audio_device || "auto")
        : (state.statusPayload?.settings?.rtsp_audio_device || audioSel.value || "auto");
      populateAlsaAudioSelect(audioSel, rtsp.alsa_devices, curVal);
    }
    list.innerHTML = "";
    const streams = rtsp.streams || [];
    if (streams.length === 0) {
      list.innerHTML = '<div class="muted small">暂未检测到 USB 摄像头设备</div>';
      return;
    }
    streams.forEach((s) => {
      const card = document.createElement("div");
      card.className = "rtsp-item";
      const webRow = s.web_url
        ? `<div class="rtsp-url-row">
             <code>${s.web_url}</code>
             <a class="btn btn-ghost btn-sm" href="${s.web_url}" target="_blank" rel="noopener">WebRTC 预览 ↗</a>
           </div>`
        : "";
      card.innerHTML = `
        <div class="row-between small">
          <strong>${s.camera_name} (${s.device})</strong>
          <span class="muted">路径 /${s.path}</span>
        </div>
        <div class="rtsp-url-row">
          <code>${s.url}</code>
          <button class="btn btn-secondary btn-sm copy-rtsp-btn">复制 RTSP</button>
        </div>
        ${webRow}
      `;
      card.querySelector(".copy-rtsp-btn").addEventListener("click", () => {
        navigator.clipboard?.writeText(s.url).then(
          () => toast(`已复制: ${s.url}`),
          () => toast("复制失败，请手动选中复制", "warn")
        );
      });
      list.appendChild(card);
    });
  }

  function scheduleRtspPoll() {
    if (state.rtspPollTimer) return;
    state.rtspPollTimer = setInterval(async () => {
      try {
        const rtsp = await apiJson("/api/rtsp/status");
        if (state.statusPayload) state.statusPayload.rtsp = rtsp;
        renderRtspStatus(rtsp);
      } catch (_e) {}
    }, 1500);
  }

  function stopRtspPoll() {
    if (state.rtspPollTimer) {
      clearInterval(state.rtspPollTimer);
      state.rtspPollTimer = null;
    }
  }

  // ---- Event Wiring ----
  function bindEvents() {
    document.querySelectorAll(".rail-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll(".snav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchSettingSection(btn.dataset.section));
    });

    $("selCamera").addEventListener("change", (e) => selectCamera(e.target.value, true));
    $("btnRescan").addEventListener("click", () => scanCameras(true));
    $("btnRescanEmpty").addEventListener("click", () => scanCameras(true));
    $("btnGoTimelineEmpty").addEventListener("click", () => switchTab("timeline"));

    // Universal Quality Popover Toggle (safe on all mobile WebViews)
    const pop = $("popoverQuality");
    const trig = $("btnQualityTrigger");
    trig.addEventListener("click", (e) => {
      e.stopPropagation();
      const willShow = pop.hidden;
      if (willShow) {
        const cam = currentCameraObj();
        if (cam) populateProfileSelectors(cam);
      }
      pop.hidden = !willShow;
    });
    document.addEventListener("click", (e) => {
      if (!pop.hidden && !pop.contains(e.target) && !trig.contains(e.target)) {
        pop.hidden = true;
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !pop.hidden) pop.hidden = true;
    });

    $("selFormat").addEventListener("change", () => {
      const cam = currentCameraObj();
      if (!cam) return;
      const [curW, curH] = ($("selResolution").value || `${state.selectedWidth}x${state.selectedHeight}`).split("x").map(Number);
      const curFps = Number($("selFps").value || state.selectedFps);
      populateResolutionSelector(cam, {
        format: $("selFormat").value,
        width: curW,
        height: curH,
        fps: curFps,
      });
    });
    $("selResolution").addEventListener("change", () => {
      const cam = currentCameraObj();
      const fmtVal = $("selFormat").value || state.selectedFormat;
      const [w, h] = ($("selResolution").value || `${state.selectedWidth}x${state.selectedHeight}`).split("x").map(Number);
      const curFps = Number($("selFps").value || state.selectedFps);
      const fmtObj = (cam?.formats || []).find((f) => f.ffmpeg_format === fmtVal) || cam?.formats?.[0];
      if (fmtObj) {
        populateFpsSelector(fmtObj, { width: w, height: h, fps: curFps });
      }
    });
    $("btnApplyProfile").addEventListener("click", applyProfileChange);

    const setRecPresetDays = (daysArr) => {
      document.querySelectorAll('#recDaysGroup input[type="checkbox"]').forEach((chk) => {
        chk.checked = daysArr.includes(Number(chk.value));
      });
      markSectionDirty("recording");
    };
    $("btnRecPresetAll")?.addEventListener("click", () => setRecPresetDays([0, 1, 2, 3, 4, 5, 6]));
    $("btnRecPresetWork")?.addEventListener("click", () => setRecPresetDays([0, 1, 2, 3, 4]));
    $("btnRecPresetWeekend")?.addEventListener("click", () => setRecPresetDays([5, 6]));
    $("chkRecScheduleEnabled")?.addEventListener("change", (e) => {
      if ($("wrapRecSchedule")) $("wrapRecSchedule").hidden = !e.target.checked;
      updateRecScheduleHint();
    });
    document.querySelectorAll('input[name="recScheduleMode"]').forEach((r) => {
      r.addEventListener("change", () => updateRecScheduleHint());
    });

    // Quick Rename Dialog (do not dismiss on backdrop tap while mobile keyboard is active)
    const dlgRename = $("dlgRenameCam");
    $("btnRenameCamera")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const cam = currentCameraObj();
      if (!cam || !dlgRename) return;
      const key = cam.id || cam.device;
      $("renameCamSubtitle").textContent = `硬件名称：${cam.raw_name || cam.name} (${cam.device})`;
      $("inpRenameCam").value = cam.custom_name || "";
      dlgRename.dataset.aliasKey = key;
      dlgRename.dataset.device = cam.device;
      dlgRename.showModal();
    });
    $("btnRenameCamCancel")?.addEventListener("click", () => dlgRename?.close());
    const saveQuickAlias = async (newName) => {
      const key = dlgRename?.dataset.aliasKey;
      const dev = dlgRename?.dataset.device;
      if (!key) return;
      const aliases = { ...(state.statusPayload?.settings?.camera_aliases || {}) };
      if (newName) aliases[key] = newName;
      else {
        delete aliases[key];
        if (dev) delete aliases[dev];
      }
      try {
        await saveSettingsPatch({ camera_aliases: aliases });
        await scanCameras(true);
        await loadStatus(true);
        dlgRename.close();
        toast(newName ? `已将摄像头命名为「${newName}」` : "已恢复默认硬件名称");
      } catch (err) {
        toast(`修改失败: ${err.message}`, "err");
      }
    };
    $("inpRenameCam")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        saveQuickAlias($("inpRenameCam").value.trim());
      }
    });
    $("btnRenameCamReset")?.addEventListener("click", () => saveQuickAlias(""));
    $("btnRenameCamSave")?.addEventListener("click", () => saveQuickAlias($("inpRenameCam").value.trim()));

    // Debug Overlay Panel & PTZ Floating Control Pad
    const dbgPop = $("popoverDebug");
    const dbgBtn = $("btnDebugOverlay");
    dbgBtn?.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!dbgPop) return;
      dbgPop.hidden = !dbgPop.hidden;
      syncDebugDockUi();
      if (!dbgPop.hidden && window.innerWidth <= 768) {
        setTimeout(() => dbgPop.scrollIntoView({ behavior: "smooth", block: "nearest" }), 20);
      }
    });
    $("btnCloseDebugPop")?.addEventListener("click", () => {
      if (dbgPop) dbgPop.hidden = true;
    });
    document.addEventListener("click", (e) => {
      if (window.innerWidth > 768 && dbgPop && !dbgPop.hidden && !dbgPop.contains(e.target) && !dbgBtn?.contains(e.target)) {
        dbgPop.hidden = true;
      }
    });
    $("chkDbgRoi")?.addEventListener("change", (e) => {
      state.showRoiPreview = Boolean(e.target.checked);
      syncDebugDockUi();
      drawOverlayCanvas();
    });
    $("chkDbgMotion")?.addEventListener("change", (e) => {
      state.showMotionDebug = Boolean(e.target.checked);
      if (!state.showMotionDebug) state.motionBoxes = [];
      syncDebugDockUi();
      sendWsDebugOpts();
      drawOverlayCanvas();
    });
    $("chkDbgMotionChart")?.addEventListener("change", (e) => {
      state.showMotionChart = Boolean(e.target.checked);
      syncDebugDockUi();
      sendWsDebugOpts();
      if (state.showMotionChart && window.innerWidth <= 768) {
        setTimeout(() => $("motionChartCard")?.scrollIntoView({ behavior: "smooth", block: "nearest" }), 20);
      }
    });
    $("btnCloseMotionChart")?.addEventListener("click", () => {
      state.showMotionChart = false;
      syncDebugDockUi();
      sendWsDebugOpts();
    });
    const commitPreviewSensitivity = async (rawVal) => {
      const val = Math.max(1, Math.min(100, Math.round(Number(rawVal || 55))));
      clearTimeout(state.dbgSensSaveTimer);
      state.dbgSensSaveTimer = null;
      syncPreviewSensitivityUi(val, true);
      if ($("rngSensitivity")) $("rngSensitivity").value = String(val);
      if ($("valSensitivity")) $("valSensitivity").textContent = String(val);
      state.dbgSensPending = true;
      try {
        await saveSettingsPatch({ motion_sensitivity: val });
      } catch (err) {
        toast(`灵敏度更新失败: ${err.message}`, "err");
      } finally {
        state.dbgSensPending = false;
      }
    };
    $("rngDbgSensitivity")?.addEventListener("input", (e) => {
      const val = Math.max(1, Math.min(100, Math.round(Number(e.target.value || 55))));
      syncPreviewSensitivityUi(val, false);
      if ($("rngSensitivity")) $("rngSensitivity").value = String(val);
      if ($("valSensitivity")) $("valSensitivity").textContent = String(val);
      clearTimeout(state.dbgSensSaveTimer);
      state.dbgSensSaveTimer = setTimeout(() => commitPreviewSensitivity(val), 200);
    });
    $("rngDbgSensitivity")?.addEventListener("change", (e) => {
      commitPreviewSensitivity(e.target.value);
    });
    $("btnDbgSensDown")?.addEventListener("click", () => {
      const cur = Number($("rngDbgSensitivity")?.value ?? 55);
      commitPreviewSensitivity(Math.max(1, cur - 5));
    });
    $("btnDbgSensUp")?.addEventListener("click", () => {
      const cur = Number($("rngDbgSensitivity")?.value ?? 55);
      commitPreviewSensitivity(Math.min(100, cur + 5));
    });
    $("chkDbgAi")?.addEventListener("change", (e) => {
      if (e.target.checked && !state.statusPayload?.ai?.ready) {
        e.target.checked = false;
        toast("AI 引擎尚未安装，请先前往「系统设置 → AI 识别」安装", "warn");
        return;
      }
      state.showAiDebug = Boolean(e.target.checked);
      if (!state.showAiDebug && !state.statusPayload?.settings?.ai_enabled) {
        state.aiDetections = [];
      }
      syncDebugDockUi();
      sendWsDebugOpts();
      drawOverlayCanvas();
    });
    $("btnDbgGotoRoi")?.addEventListener("click", () => {
      if (dbgPop) dbgPop.hidden = true;
      switchTab("settings");
      switchSettingSection("motion");
    });

    $("btnPtzToggle")?.addEventListener("click", () => {
      state.ptzOpen = !state.ptzOpen;
      syncPtzUiForCamera(currentCameraObj());
    });
    $("ptzPanel")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-ptz]");
      if (!btn || !state.selectedDevice) return;
      const action = btn.dataset.ptz;
      const stepScale = Number($("selPtzStep")?.value || 2);
      try {
        const res = await apiJson("/api/ptz/control", {
          method: "POST",
          body: JSON.stringify({
            device: state.selectedDevice,
            action,
            step_scale: stepScale,
          }),
        });
        const cam = currentCameraObj();
        if (cam && res.ptz) {
          cam.ptz = res.ptz;
          syncPtzUiForCamera(cam);
        }
      } catch (err) {
        toast(`云台控制失败: ${err.message}`, "err");
      }
    });

    // Live Dock Controls
    $("btnFlipH").addEventListener("click", (e) => {
      state.flipH = !state.flipH;
      e.currentTarget.classList.toggle("active", state.flipH);
      applyStageTransform();
    });
    $("btnFlipV").addEventListener("click", (e) => {
      state.flipV = !state.flipV;
      e.currentTarget.classList.toggle("active", state.flipV);
      applyStageTransform();
    });
    $("btnRotate").addEventListener("click", () => {
      state.rotateDeg = (state.rotateDeg + 90) % 360;
      applyStageTransform();
    });
    $("btnResetView").addEventListener("click", () => {
      state.flipH = false;
      state.flipV = false;
      state.rotateDeg = 0;
      $("btnFlipH").classList.remove("active");
      $("btnFlipV").classList.remove("active");
      applyStageTransform();
    });
    $("btnSnapSave").addEventListener("click", takeSnapshotSave);
    $("btnSnapDownload").addEventListener("click", downloadSnapshotDirect);
    $("btnRecordToggle").addEventListener("click", toggleManualRecord);
    $("btnQuickMotion").addEventListener("click", quickToggleMotion);
    $("btnQuickAi").addEventListener("click", quickToggleAi);
    $("btnTogglePreview").addEventListener("click", () => setPaused(!state.paused));
    $("btnResumePreview").addEventListener("click", () => setPaused(false));
    if ($("btnVideoFs")) $("btnVideoFs").addEventListener("click", toggleFullscreen);
    if ($("btnExitMobileFs")) $("btnExitMobileFs").addEventListener("click", exitMobileLandscapeFs);
    if ($("btnFsSnap")) {
      $("btnFsSnap").addEventListener("click", () => {
        showMobileFsHud(true);
        takeSnapshotSave();
      });
    }
    if ($("btnFsRec")) {
      $("btnFsRec").addEventListener("click", () => {
        showMobileFsHud(true);
        toggleManualRecord();
      });
    }
    if ($("btnFsMotion")) {
      $("btnFsMotion").addEventListener("click", () => {
        showMobileFsHud(true);
        quickToggleMotion();
      });
    }
    if ($("btnFsAi")) {
      $("btnFsAi").addEventListener("click", () => {
        showMobileFsHud(true);
        quickToggleAi();
      });
    }
    $("liveViewport").addEventListener("click", (e) => {
      if (!state.mobileFsActive) return;
      if (e.target.closest(".mobile-fs-top") || e.target.closest(".mobile-fs-bottom")) return;
      if (state.fsHudVisible) {
        state.fsHudVisible = false;
        $("mobileFsHud").classList.add("hud-faded");
        clearTimeout(state.fsHudTimer);
      } else {
        showMobileFsHud(true);
      }
    });
    const onViewportResize = () => {
      updateQualityHudText();
      if (state.showMotionChart) drawMotionChart();
      if (state.mobileFsActive) syncMobileFsGeometry();
    };
    window.addEventListener("resize", onViewportResize);
    window.addEventListener("orientationchange", onViewportResize);
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && state.mobileFsActive) exitMobileLandscapeFs();
    });

    // Recent Drawer
    $("btnDrawerToggle").addEventListener("click", () => {
      state.drawerCollapsed = !state.drawerCollapsed;
      syncDrawerState();
    });
    $("btnCloseDrawer").addEventListener("click", () => {
      state.drawerCollapsed = true;
      syncDrawerState();
    });
    $("btnRefreshRecent").addEventListener("click", loadRecentEvents);
    $("btnViewFullTimeline").addEventListener("click", () => switchTab("timeline"));

    // Timeline Controls
    $("tlDateSelect").addEventListener("change", (e) => {
      state.tlDate = e.target.value;
      loadTimeline();
    });
    $("tlDeviceSelect").addEventListener("change", (e) => {
      state.tlDevice = e.target.value;
      loadTimeline();
    });
    $("btnTlRefresh").addEventListener("click", () => loadTimeline(false));
    $("btnLoadMoreTimeline")?.addEventListener("click", () => loadTimeline(true));

    document.querySelectorAll("#tagFilterBar .tag-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tag = btn.dataset.tag;
        if (tag === "all") {
          state.tlTags = [];
        } else if (state.tlTags.includes(tag)) {
          state.tlTags = state.tlTags.filter((t) => t !== tag);
        } else {
          state.tlTags = [...state.tlTags, tag];
        }
        loadTimeline();
      });
    });

    document.querySelectorAll(".zoom-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tlZoomHours = Number(btn.dataset.zoom || 24);
        document.querySelectorAll(".zoom-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderTimelineRuler();
      });
    });

    $("selPlaybackRate").addEventListener("change", (e) => {
      $("playbackVideo").playbackRate = Number(e.target.value || 1);
    });

    const videoEl = $("playbackVideo");
    videoEl.addEventListener("timeupdate", () => {
      const item = state.tlItems.find((i) => i.id === state.tlActiveItemId);
      if (item && item.kind === "video") {
        updateRulerPlayhead(item, videoEl.currentTime || 0);
      }
    });
    videoEl.addEventListener("ended", () => {
      if (!$("chkAutoNext").checked) return;
      const videos = state.tlItems.filter((i) => i.kind === "video");
      const idx = videos.findIndex((v) => v.id === state.tlActiveItemId);
      if (idx > 0) {
        // Items are sorted newest-first; play chronologically next (index - 1) or next in list
        selectTimelineItem(videos[idx - 1], true);
      }
    });

    $("btnPhotoPrev").addEventListener("click", () => stepPhoto(-1));
    $("btnPhotoNext").addEventListener("click", () => stepPhoto(1));
    $("viewerPhotoImg").addEventListener("click", () => {
      const item = state.tlItems.find((i) => i.id === state.tlActiveItemId);
      if (item) openLightbox($("viewerPhotoImg").src, `${item.filename} (${formatClock(item.start_ts)})`);
    });
    $("btnViewerZoom").addEventListener("click", () => {
      const item = state.tlItems.find((i) => i.id === state.tlActiveItemId);
      if (item) openLightbox($("viewerPhotoImg").src, `${item.filename} (${formatClock(item.start_ts)})`);
    });
    $("btnViewerDelete").addEventListener("click", () => {
      const item = state.tlItems.find((i) => i.id === state.tlActiveItemId);
      deleteTimelineItem(item);
    });

    // Settings Section 1: Storage & Quota
    $("chkSameStorageDir").addEventListener("change", (e) => {
      $("grpCaptureDir").hidden = e.target.checked;
    });
    $("chkQuotaEnabled")?.addEventListener("change", (e) => {
      if ($("wrapQuotaFields")) $("wrapQuotaFields").hidden = !e.target.checked;
    });
    $("selRecordDir").addEventListener("change", (e) => {
      $("boxCustomRecord").hidden = e.target.value !== "custom";
    });
    $("selCaptureDir").addEventListener("change", (e) => {
      $("boxCustomCapture").hidden = e.target.value !== "custom";
    });
    $("btnTestRecordPath").addEventListener("click", async () => {
      const el = $("msgTestRecordPath");
      try {
        const res = await apiJson("/api/storage/test-path", {
          method: "POST",
          body: JSON.stringify({ path: $("inpCustomRecordPath").value.trim() }),
        });
        el.textContent = res.message;
        el.className = "probe-msg ok";
      } catch (err) {
        el.textContent = err.message;
        el.className = "probe-msg err";
      }
    });
    $("btnTestCapturePath").addEventListener("click", async () => {
      const el = $("msgTestCapturePath");
      try {
        const res = await apiJson("/api/storage/test-path", {
          method: "POST",
          body: JSON.stringify({ path: $("inpCustomCapturePath").value.trim() }),
        });
        el.textContent = res.message;
        el.className = "probe-msg ok";
      } catch (err) {
        el.textContent = err.message;
        el.className = "probe-msg err";
      }
    });
    $("btnPruneNow").addEventListener("click", async () => {
      try {
        await saveSettingsPatch({
          quota_enabled: $("chkQuotaEnabled").checked,
          quota_max_days: Number($("numQuotaDays").value || 0),
          quota_max_gb: Number($("numQuotaGb").value || 0),
        });
        const res = await apiJson("/api/storage/prune", { method: "POST", body: "{}" });
        toast(`清理完成: 删除 ${res.deleted_count} 个片段，释放 ${formatBytes(res.freed_bytes)}`);
        await loadStatus(true);
      } catch (err) {
        toast(`清理失败: ${err.message}`, "err");
      }
    });
    // Settings Section 2: GPU
    $("chkHwAccelEnabled")?.addEventListener("change", (e) => {
      if ($("wrapGpuPolicy")) $("wrapGpuPolicy").hidden = !e.target.checked;
    });
    document.querySelectorAll('input[name="gpuMode"]').forEach((r) => {
      r.addEventListener("change", () => {
        $("wrapCustomGpuDevice").hidden = r.value !== "custom";
      });
    });
    $("btnRefreshGpu").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/gpu/refresh", { method: "POST", body: "{}" });
        if (state.statusPayload) {
          state.statusPayload.gpus = res.gpus;
          state.statusPayload.active_encoder = res.active_encoder;
        }
        renderGpuSection(res.gpus, res.active_encoder, state.statusPayload?.settings || {});
        toast(`探测完成，发现 ${res.gpus.length} 个 GPU 设备`);
      } catch (err) {
        toast(`探测失败: ${err.message}`, "err");
      }
    });

    // Settings Section 3: Custom ROI Drawing
    $("rngSensitivity").addEventListener("input", (e) => {
      $("valSensitivity").textContent = e.target.value;
    });

    const syncDrawModeBtns = () => {
      $("btnRoiModePoly").classList.toggle("active", state.roiDrawMode === "poly");
      $("btnRoiModePoly").classList.toggle("btn-secondary", state.roiDrawMode === "poly");
      $("btnRoiModePoly").classList.toggle("btn-ghost", state.roiDrawMode !== "poly");
      $("btnRoiModeRect").classList.toggle("active", state.roiDrawMode === "rect");
      $("btnRoiModeRect").classList.toggle("btn-secondary", state.roiDrawMode === "rect");
      $("btnRoiModeRect").classList.toggle("btn-ghost", state.roiDrawMode !== "rect");
    };

    $("btnRoiModePoly").addEventListener("click", () => {
      state.roiDrawMode = "poly";
      state.roiRectStart = null;
      state.roiRectEnd = null;
      syncDrawModeBtns();
      renderRoiCanvas();
    });
    $("btnRoiModeRect").addEventListener("click", () => {
      state.roiDrawMode = "rect";
      state.roiCurrentPoly = [];
      state.roiHoverPt = null;
      syncDrawModeBtns();
      renderRoiCanvas();
    });
    document.querySelectorAll('input[name="roiSemantics"]').forEach((r) => {
      r.addEventListener("change", () => {
        state.roiInvertDraft = r.value === "ignore";
        renderRoiCanvas();
      });
    });

    const roiCanvas = $("roiDrawCanvas");
    roiCanvas.addEventListener("pointerdown", (e) => {
      if (e.button && e.button !== 0) return;
      const pt = normCanvasPoint(roiCanvas, e.clientX, e.clientY);
      if (state.roiDrawMode === "rect") {
        state.roiRectStart = pt;
        state.roiRectEnd = pt;
        roiCanvas.setPointerCapture?.(e.pointerId);
        renderRoiCanvas();
        return;
      }
      // Polygon mode: if >=3 pts and near start pt, close polygon
      if (state.roiCurrentPoly.length >= 3) {
        const s0 = state.roiCurrentPoly[0];
        const dist = Math.hypot(pt[0] - s0[0], pt[1] - s0[1]);
        if (dist < 0.04) {
          commitCurrentPoly();
          return;
        }
      }
      state.roiCurrentPoly.push(pt);
      renderRoiCanvas();
    });

    roiCanvas.addEventListener("pointermove", (e) => {
      const pt = normCanvasPoint(roiCanvas, e.clientX, e.clientY);
      if (state.roiDrawMode === "rect" && state.roiRectStart) {
        state.roiRectEnd = pt;
        renderRoiCanvas();
      } else if (state.roiDrawMode === "poly" && state.roiCurrentPoly.length > 0 && e.pointerType !== "touch") {
        state.roiHoverPt = pt;
        renderRoiCanvas();
      }
    });

    const finishRectDrag = () => {
      if (state.roiDrawMode === "rect" && state.roiRectStart && state.roiRectEnd) {
        const x1 = Math.min(state.roiRectStart[0], state.roiRectEnd[0]);
        const y1 = Math.min(state.roiRectStart[1], state.roiRectEnd[1]);
        const x2 = Math.max(state.roiRectStart[0], state.roiRectEnd[0]);
        const y2 = Math.max(state.roiRectStart[1], state.roiRectEnd[1]);
        if ((x2 - x1) >= 0.02 && (y2 - y1) >= 0.02) {
          if (state.roiPolygonsDraft.length >= 16) {
            toast("最多支持 16 个自定义 ROI 区域", "warn");
          } else {
            state.roiPolygonsDraft.push([[x1, y1], [x2, y1], [x2, y2], [x1, y2]]);
            markSectionDirty("motion");
          }
        }
        state.roiRectStart = null;
        state.roiRectEnd = null;
        renderRoiCanvas();
      }
    };
    window.addEventListener("pointerup", finishRectDrag);
    window.addEventListener("pointercancel", finishRectDrag);

    roiCanvas.addEventListener("dblclick", (e) => {
      e.preventDefault();
      if (state.roiDrawMode === "poly" && state.roiCurrentPoly.length >= 3) {
        commitCurrentPoly();
      }
    });

    $("btnRoiFinishPoly").addEventListener("click", commitCurrentPoly);
    window.addEventListener("resize", () => {
      if (state.activeTab === "settings" && state.activeSettingSection === "motion") {
        renderRoiCanvas();
      }
    });

    $("btnRoiUndoPt").addEventListener("click", () => {
      if (state.roiCurrentPoly.length > 0) {
        state.roiCurrentPoly.pop();
        renderRoiCanvas();
      }
    });
    $("btnRoiDelLast").addEventListener("click", () => {
      if (state.roiCurrentPoly.length > 0) {
        state.roiCurrentPoly = [];
      } else if (state.roiPolygonsDraft.length > 0) {
        state.roiPolygonsDraft.pop();
        markSectionDirty("motion");
      }
      renderRoiCanvas();
    });
    $("btnRoiClear").addEventListener("click", () => {
      state.roiCurrentPoly = [];
      if (state.roiPolygonsDraft.length > 0) markSectionDirty("motion");
      state.roiPolygonsDraft = [];
      renderRoiCanvas();
    });
    $("btnRoiRefreshBg").addEventListener("click", refreshRoiBackground);
    $("chkMotionScheduleEnabled").addEventListener("change", (e) => {
      $("wrapMotionSchedule").hidden = !e.target.checked;
      updateMotionScheduleHint();
    });
    const setPresetDays = (daysArr) => {
      document.querySelectorAll('#motionDaysGroup input[type="checkbox"]').forEach((chk) => {
        chk.checked = daysArr.includes(Number(chk.value));
      });
      markSectionDirty("motion");
    };
    $("btnSchedPresetAll").addEventListener("click", () => setPresetDays([0, 1, 2, 3, 4, 5, 6]));
    $("btnSchedPresetWork").addEventListener("click", () => setPresetDays([0, 1, 2, 3, 4]));
    $("btnSchedPresetWeekend").addEventListener("click", () => setPresetDays([5, 6]));

    // Settings Section 4: AI
    $("rngAiConfidence").addEventListener("input", (e) => {
      $("valAiConfidence").textContent = e.target.value;
    });
    $("btnAiInstall").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/ai/install", {
          method: "POST",
          body: JSON.stringify({ download_model: false }),
        });
        renderAiStatus(res);
        toast(res.message || "已启动 AI 运行时安装");
      } catch (err) {
        toast(`启动安装失败: ${err.message}`, "err");
      }
    });
    $("btnAiUninstall").addEventListener("click", () => {
      askConfirm("卸载 AI 组件", "确定删除 AI 虚拟环境及已保存的 .onnx 模型文件以释放空间吗？", async () => {
        try {
          const res = await apiJson("/api/ai/uninstall", { method: "POST", body: "{}" });
          toast(`AI 组件已卸载，释放 ${formatBytes(res.freed_bytes)}`);
          await loadStatus(true);
        } catch (err) {
          toast(`卸载失败: ${err.message}`, "err");
        }
      });
    });
    $("detailsAiModel")?.addEventListener("toggle", (e) => {
      e.currentTarget.dataset.userToggled = "1";
    });
    $("btnAiFillMirror").addEventListener("click", () => {
      const def = state.statusPayload?.ai?.default_model_url || "";
      if (def) {
        $("inpAiModelUrl").value = def;
        markSectionDirty("ai");
      }
    });
    $("btnAiDownloadModel").addEventListener("click", async () => {
      const url = $("inpAiModelUrl").value.trim();
      if (!url) {
        toast("请先输入模型 .onnx 下载链接（或点击“填入推荐镜像”）", "warn");
        return;
      }
      try {
        await saveSettingsPatch({ ai_model_url: url });
        const res = await apiJson("/api/ai/download-model", {
          method: "POST",
          body: JSON.stringify({ model_url: url }),
        });
        renderAiStatus(res);
        toast("已开始后台下载 ONNX 模型");
      } catch (err) {
        toast(`下载启动失败: ${err.message}`, "err");
      }
    });
    $("btnAiUploadModel").addEventListener("click", async () => {
      const file = $("inpAiModelFile").files?.[0];
      if (!file) {
        toast("请先选择一个 .onnx 模型文件", "warn");
        return;
      }
      try {
        const res = await fetch(apiUrl("/api/ai/upload-model"), {
          method: "POST",
          headers: { "X-Model-Filename": encodeURIComponent(file.name) },
          body: file,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.ok === false) throw new Error(data.error || "上传失败");
        toast(`模型已上传 (${data.model_size_mb} MB)`);
        await loadStatus(true);
      } catch (err) {
        toast(`上传模型失败: ${err.message}`, "err");
      }
    });
    $("btnAiImportModel").addEventListener("click", async () => {
      const path = $("inpAiModelLocalPath").value.trim();
      if (!path) {
        toast("请填写 NAS 本地 .onnx 文件绝对路径", "warn");
        return;
      }
      try {
        const res = await apiJson("/api/ai/import-model", {
          method: "POST",
          body: JSON.stringify({ path }),
        });
        toast(`已从本地路径导入模型 (${res.model_size_mb} MB)`);
        await loadStatus(true);
      } catch (err) {
        toast(`导入失败: ${err.message}`, "err");
      }
    });
    $("btnAiTest").addEventListener("click", async () => {
      const dev = state.selectedDevice || state.cameras[0]?.device;
      if (!dev) {
        toast("请先接入 USB 摄像头", "warn");
        return;
      }
      $("aiTestResultText").textContent = "正在抓拍并运行 YOLOv8n 推理...";
      try {
        const res = await apiJson("/api/ai/test", {
          method: "POST",
          body: JSON.stringify({ device: dev }),
        });
        const dets = res.detections || [];
        if (dets.length === 0) {
          $("aiTestResultText").textContent = `推理完成 (${res.ms} ms)：当前画面未检测到人形或宠物`;
        } else {
          const summary = dets.map((d) => `${d.label}(${Math.round(d.score * 100)}%)`).join("、");
          $("aiTestResultText").textContent = `推理完成 (${res.ms} ms)：识别到 ${summary}`;
        }
      } catch (err) {
        $("aiTestResultText").textContent = `测试失败: ${err.message}`;
      }
    });

    // Settings Section 5: RTSP / go2rtc
    $("chkRtspAuth").addEventListener("change", (e) => {
      $("wrapRtspAuthFields").hidden = !e.target.checked;
    });
    $("btnRtspInstall").addEventListener("click", async () => {
      const dlUrl = $("inpRtspDownloadUrl").value.trim();
      try {
        if (dlUrl) await saveSettingsPatch({ rtsp_download_url: dlUrl });
        const res = await apiJson("/api/rtsp/install", {
          method: "POST",
          body: JSON.stringify({ download_url: dlUrl }),
        });
        renderRtspStatus(res);
        toast(res.message || "已启动 go2rtc 安装");
      } catch (err) {
        toast(`安装失败: ${err.message}`, "err");
      }
    });
    $("btnRtspUninstall").addEventListener("click", () => {
      askConfirm("卸载 go2rtc 推流网关", "确定删除 go2rtc 二进制与配置文件吗？", async () => {
        try {
          const res = await apiJson("/api/rtsp/uninstall", { method: "POST", body: "{}" });
          toast(`已卸载 go2rtc，释放 ${formatBytes(res.freed_bytes)}`);
          await loadStatus(true);
        } catch (err) {
          toast(`卸载失败: ${err.message}`, "err");
        }
      });
    });
    $("btnRtspRestart").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/rtsp/restart", { method: "POST", body: "{}" });
        renderRtspStatus(res);
        toast("go2rtc 服务已重启");
      } catch (err) {
        toast(`重启失败: ${err.message}`, "err");
      }
    });
    // Settings Section 6: V3 Active Alert Push
    const wireSecretToggle = (btnId, inpId) => {
      const btn = $(btnId);
      const inp = $(inpId);
      if (!btn || !inp) return;
      btn.addEventListener("click", () => {
        const showing = inp.type === "text";
        inp.type = showing ? "password" : "text";
        btn.textContent = showing ? "显示" : "隐藏";
      });
    };
    wireSecretToggle("btnToggleWecomVis", "inpWecomWebhook");
    wireSecretToggle("btnToggleFeishuVis", "inpFeishuWebhook");
    wireSecretToggle("btnToggleFeishuSecretVis", "inpFeishuSecret");
    wireSecretToggle("btnToggleFeishuAppSecretVis", "inpFeishuAppSecret");

    $("chkNotifyEnabled")?.addEventListener("change", (e) => {
      if ($("wrapNotifyOptions")) $("wrapNotifyOptions").hidden = !e.target.checked;
    });
    $("chkNotifyAttachVideo")?.addEventListener("change", (e) => {
      if ($("wrapNotifyVideoSec")) $("wrapNotifyVideoSec").hidden = !e.target.checked;
    });
    $("chkNotifyQuietEnabled").addEventListener("change", (e) => {
      $("wrapQuietHours").hidden = !e.target.checked;
    });
    $("chkWecomEnabled")?.addEventListener("change", (e) => {
      if ($("wrapWecomBody")) $("wrapWecomBody").hidden = !e.target.checked && !$("inpWecomWebhook").value.trim();
    });
    $("chkFeishuEnabled")?.addEventListener("change", (e) => {
      if ($("wrapFeishuBody")) $("wrapFeishuBody").hidden = !e.target.checked && !$("inpFeishuWebhook").value.trim();
    });
    $("chkFeishuAppEnabled")?.addEventListener("change", (e) => {
      if ($("wrapFeishuAppBody")) {
        $("wrapFeishuAppBody").hidden = !e.target.checked && !$("chkFeishuBotEnabled")?.checked && !$("inpFeishuAppId")?.value.trim();
      }
    });
    $("chkFeishuBotEnabled")?.addEventListener("change", (e) => {
      if ($("wrapFeishuBotBody")) $("wrapFeishuBotBody").hidden = !e.target.checked;
    });
    $("selFeishuAppChatPicker")?.addEventListener("change", (e) => {
      if (e.target.value && $("inpFeishuAppChatId")) {
        $("inpFeishuAppChatId").value = e.target.value;
        if ($("selFeishuAppReceiveType")) $("selFeishuAppReceiveType").value = "chat_id";
        markSectionDirty("notify");
      }
    });
    $("chkAgentApiEnabled")?.addEventListener("change", (e) => {
      if ($("wrapAgentApiBody")) $("wrapAgentApiBody").hidden = !e.target.checked;
    });

    const collectNotifyPatch = () => {
      const events = [];
      if ($("chkNotifyPerson").checked) events.push("ai_person");
      if ($("chkNotifyPet").checked) events.push("ai_pet");
      if ($("chkNotifyMotion").checked) events.push("motion");
      return {
        notify_enabled: $("chkNotifyEnabled").checked,
        notify_events: events,
        notify_channel_mode: $("selNotifyChannelMode")?.value === "first_success" ? "first_success" : "all",
        notify_merge_window_sec: Number($("selNotifyMergeWindow")?.value ?? 5),
        notify_cooldown_sec: Number($("numNotifyCooldown").value || 60),
        notify_attach_image: $("chkNotifyAttachImage").checked,
        notify_draw_boxes: $("chkNotifyDrawBoxes") ? $("chkNotifyDrawBoxes").checked : true,
        notify_attach_video: $("chkNotifyAttachVideo") ? $("chkNotifyAttachVideo").checked : true,
        notify_video_sec: Number($("selNotifyVideoSec")?.value || 5),
        notify_quiet_enabled: $("chkNotifyQuietEnabled").checked,
        notify_quiet_start: $("inpQuietStart").value || "23:00",
        notify_quiet_end: $("inpQuietEnd").value || "07:00",
        notify_wecom_enabled: $("chkWecomEnabled").checked,
        notify_wecom_webhook: $("inpWecomWebhook").value.trim(),
        notify_feishu_enabled: $("chkFeishuEnabled").checked,
        notify_feishu_webhook: $("inpFeishuWebhook").value.trim(),
        notify_feishu_secret: $("inpFeishuSecret").value.trim(),
        notify_feishu_app_enabled: Boolean($("chkFeishuAppEnabled")?.checked),
        notify_feishu_app_id: ($("inpFeishuAppId")?.value || "").trim(),
        notify_feishu_app_secret: ($("inpFeishuAppSecret")?.value || "").trim(),
        notify_feishu_app_receive_type: $("selFeishuAppReceiveType")?.value || "chat_id",
        notify_feishu_app_chat_id: ($("inpFeishuAppChatId")?.value || "").trim(),
        notify_feishu_bot_enabled: Boolean($("chkFeishuBotEnabled")?.checked),
        notify_feishu_bot_allowed_ids: ($("inpFeishuBotAllowedIds")?.value || "").trim(),
        notify_history_retention_days: Number($("selNotifyHistoryRetention")?.value || 7),
      };
    };

    const saveSection = async (sec) => {
      if (sec === "storage") {
        const recSel = $("selRecordDir").value;
        const capSel = $("selCaptureDir").value;
        await saveSettingsPatch({
          same_storage_dir: $("chkSameStorageDir").checked,
          record_dir_id: recSel === "custom" ? "custom:records" : recSel,
          capture_dir_id: capSel === "custom" ? "custom:captures" : capSel,
          custom_record_path: $("inpCustomRecordPath").value.trim(),
          custom_capture_path: $("inpCustomCapturePath").value.trim(),
          quota_enabled: $("chkQuotaEnabled").checked,
          quota_max_days: Number($("numQuotaDays").value || 0),
          quota_max_gb: Number($("numQuotaGb").value || 0),
        });
        toast("存储与配额设置已保存");
        await loadStatus(true);
      } else if (sec === "recording") {
        const days = [];
        document.querySelectorAll('#recDaysGroup input[type="checkbox"]:checked').forEach((chk) => {
          days.push(Number(chk.value));
        });
        if ($("chkRecScheduleEnabled").checked && days.length === 0) {
          toast("定时录像请至少勾选 1 个生效星期", "warn");
          return false;
        }
        const mode = document.querySelector('input[name="recScheduleMode"]:checked')?.value || "motion_only";
        const recPatch = {
          record_schedule_enabled: $("chkRecScheduleEnabled").checked,
          record_schedule_mode: mode,
          record_schedule_start: $("inpRecStart").value || "08:00",
          record_schedule_end: $("inpRecEnd").value || "22:00",
          record_schedule_days: days,
          record_segment_sec: Number($("selRecSegmentSec").value || 300),
          record_audio_enabled: Boolean($("chkRecordAudioEnabled")?.checked),
          record_audio_device: ($("selRecordAudioDevice")?.value || "auto").trim() || "auto",
        };
        const recScope = state.recProfileScope || "";
        await saveSettingsPatch(
          recScope
            ? { camera_profile_patch: { key: recScope, patch: recPatch } }
            : recPatch
        );
        toast(recScope ? "当前摄像头定时录像档案已保存" : "定时录像设置已保存");
        await loadStatus(true);
      } else if (sec === "gpu") {
        const mode = document.querySelector('input[name="gpuMode"]:checked')?.value || "auto";
        await saveSettingsPatch({
          hw_accel_enabled: $("chkHwAccelEnabled").checked,
          hw_accel_mode: mode,
          hw_accel_device: $("selGpuDevice").value || "",
          hw_accel_backend: $("selGpuBackend").value || "auto",
        });
        toast("显卡编码策略已更新");
        await loadStatus(true);
      } else if (sec === "motion") {
        if (state.roiCurrentPoly.length >= 3) commitCurrentPoly();
        const schedDays = [];
        document.querySelectorAll('#motionDaysGroup input[type="checkbox"]:checked').forEach((chk) => {
          schedDays.push(Number(chk.value));
        });
        if ($("chkMotionScheduleEnabled").checked && schedDays.length === 0) {
          toast("请至少勾选 1 个生效星期", "warn");
          return false;
        }
        const motionPatch = {
          motion_enabled: $("chkMotionEnabled").checked,
          motion_background_armed: $("chkBgArmed").checked,
          motion_light_suppression: $("chkLightSuppression").checked,
          motion_sensitivity: Number($("rngSensitivity").value || 55),
          motion_cooldown_sec: Number($("numCooldown").value || 10),
          motion_max_clip_sec: Number($("numMaxClip").value || 120),
          motion_schedule_enabled: $("chkMotionScheduleEnabled").checked,
          motion_schedule_start: $("inpMotionStart").value || "08:00",
          motion_schedule_end: $("inpMotionEnd").value || "22:00",
          motion_schedule_days: schedDays,
          motion_roi_polygons: state.roiPolygonsDraft,
          motion_roi_invert: state.roiInvertDraft,
        };
        const motionScope = state.motionProfileScope || "";
        await saveSettingsPatch(
          motionScope
            ? { camera_profile_patch: { key: motionScope, patch: motionPatch } }
            : motionPatch
        );
        drawOverlayCanvas();
        toast(motionScope ? "当前摄像头移动侦测档案已保存" : "移动侦测、布防时段与 ROI 设置已保存");
        await loadStatus(true);
      } else if (sec === "ai") {
        const targets = [];
        if ($("chkAiTargetPerson").checked) targets.push("person");
        if ($("chkAiTargetPet").checked) targets.push("pet");
        const mode = document.querySelector('input[name="aiFilterMode"]:checked')?.value || "tag_only";
        await saveSettingsPatch({
          ai_enabled: $("chkAiEnabled").checked,
          ai_overlay_enabled: $("chkAiOverlay").checked,
          ai_model_url: $("inpAiModelUrl").value.trim(),
          ai_targets: targets.length ? targets : ["person"],
          ai_confidence: Number($("rngAiConfidence").value || 0.45),
          ai_filter_mode: mode,
        });
        toast("AI 识别配置已保存");
        await loadStatus(true);
      } else if (sec === "rtsp") {
        await saveSettingsPatch({
          rtsp_enabled: $("chkRtspEnabled").checked,
          rtsp_port: Number($("numRtspPort").value || 8554),
          rtsp_api_port: Number($("numRtspApiPort").value ?? 1984),
          rtsp_webrtc_port: Number($("numRtspWebrtcPort")?.value || 8555),
          rtsp_webrtc_candidates: ($("inpRtspWebrtcCandidates")?.value || "").trim(),
          rtsp_audio_enabled: Boolean($("chkRtspAudioEnabled")?.checked),
          rtsp_audio_device: ($("selRtspAudioDevice")?.value || "auto").trim() || "auto",
          rtsp_download_url: $("inpRtspDownloadUrl").value.trim(),
          rtsp_path_prefix: $("inpRtspPrefix").value.trim() || "usbcam",
          rtsp_auth_enabled: $("chkRtspAuth").checked,
          rtsp_username: $("inpRtspUser").value.trim() || "admin",
          rtsp_password: $("inpRtspPass").value,
        });
        toast("go2rtc 推流设置已保存");
        await loadStatus(true);
      } else if (sec === "notify") {
        await saveSettingsPatch(collectNotifyPatch());
        toast("报警与飞书设置已保存");
        await loadStatus(true);
      } else if (sec === "agent") {
        const portVal = Number($("numAgentApiPort")?.value || 8556);
        if (!Number.isInteger(portVal) || portVal < 1024 || portVal > 65535) {
          toast("Agent 独立端口须为 1024 - 65535 之间的整数", "warn");
          return false;
        }
        await saveSettingsPatch({
          agent_api_enabled: Boolean($("chkAgentApiEnabled")?.checked),
          agent_api_bind: $("selAgentApiBind")?.value || "0.0.0.0",
          agent_api_port: portVal,
        });
        toast("Agent 访问配置已保存");
        await loadStatus(true);
      }
      return true;
    };

    const settingsRoot = $("view-settings");
    const onSettingsFieldMutated = (e) => {
      const target = e.target;
      if (!target || target.closest("#settingsSaveBar")) return;
      if (
        target.id === "inpAiModelFile" ||
        target.id === "inpAiModelLocalPath" ||
        target.id === "selRecProfileScope" ||
        target.id === "selMotionProfileScope" ||
        target.id === "inpAgentTokenName" ||
        target.id === "selAgentTokenScope" ||
        target.id === "selFeishuAppChatPicker" ||
        target.id === "chkAgentEmbedNewSecret" ||
        target.id === "selDebugLogLines" ||
        target.id === "chkDebugLogEnabled"
      ) return;
      const panel = target.closest(".settings-panel");
      if (!panel) return;
      const sec = panel.id.replace(/^sec-/, "");
      markSectionDirty(sec);
    };
    settingsRoot?.addEventListener("input", onSettingsFieldMutated);
    settingsRoot?.addEventListener("change", onSettingsFieldMutated);

    $("selRecProfileScope")?.addEventListener("change", (e) => {
      state.recProfileScope = e.target.value || "";
      clearSectionDirty("recording");
      if (state.statusPayload) renderRecordingScopedFields(state.statusPayload);
    });
    $("btnRecScopeReset")?.addEventListener("click", async () => {
      const key = state.recProfileScope;
      if (!key) return;
      await saveSettingsPatch({ camera_profile_patch: { key, reset: true } });
      clearSectionDirty("recording");
      toast("已恢复使用全局默认定时录像计划");
      await loadStatus(true);
    });
    $("selMotionProfileScope")?.addEventListener("change", (e) => {
      state.motionProfileScope = e.target.value || "";
      clearSectionDirty("motion");
      if (state.statusPayload) renderMotionScopedFields(state.statusPayload);
    });
    $("btnMotionScopeReset")?.addEventListener("click", async () => {
      const key = state.motionProfileScope;
      if (!key) return;
      await saveSettingsPatch({ camera_profile_patch: { key, reset: true } });
      clearSectionDirty("motion");
      toast("已恢复使用全局默认移动侦测与 ROI 配置");
      await loadStatus(true);
    });
    $("chkRecordAudioEnabled")?.addEventListener("change", (e) => {
      if ($("wrapRecordAudioDevice")) $("wrapRecordAudioDevice").hidden = !e.target.checked;
    });
    $("chkRtspAudioEnabled")?.addEventListener("change", (e) => {
      if ($("wrapRtspAudioDevice")) $("wrapRtspAudioDevice").hidden = !e.target.checked;
    });

    $("btnSettingsSave")?.addEventListener("click", async () => {
      if (state.settingsSaving) return;
      const sec = state.activeSettingSection;
      const btn = $("btnSettingsSave");
      state.settingsSaving = true;
      if (btn) {
        btn.disabled = true;
        btn.textContent = "保存中...";
      }
      try {
        const ok = await saveSection(sec);
        if (ok !== false) clearSectionDirty(sec);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      } finally {
        state.settingsSaving = false;
        if (btn) {
          btn.disabled = false;
          btn.textContent = "保存设置";
        }
      }
    });

    $("btnSettingsDiscard")?.addEventListener("click", () => {
      clearAllSettingsDirty();
      if (state.statusPayload) {
        renderAllSettings(state.statusPayload);
      }
      toast("已放弃未保存的修改");
    });

    const runNotifyTest = async (channel, btnEl) => {
      const origText = btnEl.textContent;
      btnEl.disabled = true;
      btnEl.textContent = "发送中...";
      try {
        const res = await apiJson("/api/notify/test", {
          method: "POST",
          body: JSON.stringify({
            channel,
            device: state.selectedDevice || "",
            attach_image: $("chkNotifyAttachImage").checked,
            wecom_webhook: $("inpWecomWebhook").value.trim(),
            feishu_webhook: $("inpFeishuWebhook").value.trim(),
            feishu_secret: $("inpFeishuSecret").value.trim(),
            feishu_app_id: ($("inpFeishuAppId")?.value || "").trim(),
            feishu_app_secret: ($("inpFeishuAppSecret")?.value || "").trim(),
            feishu_app_chat_id: ($("inpFeishuAppChatId")?.value || "").trim(),
            feishu_app_receive_type: $("selFeishuAppReceiveType")?.value || "chat_id",
          }),
        });
        if (res.notify) renderNotifyStatus(res.notify, true);
        const msg = (res.results || []).map((r) => r.message).filter(Boolean).join("；") || "测试消息已发送";
        toast(msg, "ok");
      } catch (err) {
        toast(`测试失败: ${err.message}`, "err");
        loadStatus(false);
      } finally {
        btnEl.disabled = false;
        btnEl.textContent = origText;
      }
    };
    $("btnTestWecom").addEventListener("click", (e) => runNotifyTest("wecom", e.currentTarget));
    $("btnTestFeishu").addEventListener("click", (e) => runNotifyTest("feishu", e.currentTarget));
    $("btnTestFeishuApp")?.addEventListener("click", (e) => runNotifyTest("feishu_app", e.currentTarget));
    $("btnRefreshNotify").addEventListener("click", () => loadStatus(true));
    $("btnClearNotifyHistory")?.addEventListener("click", () => {
      askConfirm("清理推送记录", "确定清空全部已保存的报警推送历史与成功/失败计数吗？", async () => {
        try {
          const res = await apiJson("/api/notify/history", { method: "DELETE" });
          if (res.notify) renderNotifyStatus(res.notify, true);
          toast(`已清理 ${res.cleared ?? 0} 条推送记录`);
        } catch (err) {
          toast(`清理失败: ${err.message}`, "err");
        }
      });
    });

    $("btnFeishuLoadChats")?.addEventListener("click", async () => {
      const btn = $("btnFeishuLoadChats");
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "拉取中...";
      try {
        const res = await apiJson("/api/feishu/app/chats", {
          method: "POST",
          body: JSON.stringify({
            app_id: ($("inpFeishuAppId")?.value || "").trim(),
            app_secret: ($("inpFeishuAppSecret")?.value || "").trim(),
          }),
        });
        const chats = Array.isArray(res.chats) ? res.chats : [];
        const sel = $("selFeishuAppChatPicker");
        const wrap = $("wrapFeishuChatPicker");
        if (sel && wrap) {
          sel.innerHTML = "";
          const defOpt = document.createElement("option");
          defOpt.value = "";
          defOpt.textContent = chats.length ? `请选择群聊（共 ${chats.length} 个）` : "未查到机器人加入的群聊";
          sel.appendChild(defOpt);
          chats.forEach((c) => {
            const opt = document.createElement("option");
            opt.value = c.chat_id;
            opt.textContent = `${c.name || "未命名群聊"} (${c.chat_id})`;
            sel.appendChild(opt);
          });
          wrap.hidden = false;
        }
        toast(chats.length ? `已拉取 ${chats.length} 个机器人所在群聊` : "未查到机器人所在群，请先将应用机器人拉入飞书群", chats.length ? "ok" : "warn");
      } catch (err) {
        toast(`拉取群列表失败: ${err.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });

    const copyTextWithFeedback = async (text, label) => {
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
    };

    const startFeishuBindPolling = (sessionId) => {
      stopFeishuBindPolling();
      state.feishuBindSessionId = sessionId || "";
      const pollOnce = async () => {
        if (!state.feishuBindSessionId || state.feishuBindSessionId !== sessionId) return;
        try {
          const res = await apiJson("/api/feishu/app/bind-status");
          if (res.feishu_bot) renderFeishuBotStatus(res.feishu_bot);
          const b = res.binding || {};
          if (b.bound && b.result && b.result.session_id === sessionId) {
            stopFeishuBindPolling();
            if ($("feishuBindCodeBox")) $("feishuBindCodeBox").hidden = true;
            const tgt = res.target || {};
            if ($("chkFeishuAppEnabled")) $("chkFeishuAppEnabled").checked = Boolean(tgt.notify_feishu_app_enabled);
            if ($("chkFeishuBotEnabled")) $("chkFeishuBotEnabled").checked = Boolean(tgt.notify_feishu_bot_enabled);
            if ($("wrapFeishuBotBody")) $("wrapFeishuBotBody").hidden = !tgt.notify_feishu_bot_enabled;
            if ($("selFeishuAppReceiveType")) $("selFeishuAppReceiveType").value = tgt.notify_feishu_app_receive_type || "chat_id";
            if ($("inpFeishuAppChatId")) $("inpFeishuAppChatId").value = tgt.notify_feishu_app_chat_id || "";
            if ($("inpFeishuBotAllowedIds")) $("inpFeishuBotAllowedIds").value = tgt.notify_feishu_bot_allowed_ids || "";
            clearSectionDirty("notify");
            toast(`飞书已成功绑定${b.result.target_desc || "接收目标"}：${b.result.receive_id}`);
            loadStatus(false);
            return;
          }
          const txtEl = $("feishuBindStatusText");
          if (txtEl) {
            if (!b.active) {
              stopFeishuBindPolling();
              txtEl.textContent = "当前配对口令已过期，请再次点击「自动配对绑定」生成新口令。";
              return;
            }
            const botOnline = Boolean(res.feishu_bot?.connected);
            const connHint = botOnline ? "飞书长连接已在线" : "正在建立飞书长连接...";
            txtEl.textContent = `${connHint} · 剩余 ${b.remaining_sec ?? 0} 秒，请在飞书私聊机器人或在目标群发送上方口令`;
          }
        } catch (_err) {
          // ignore transient poll failures
        }
      };
      state.feishuBindPollTimer = setInterval(pollOnce, 2500);
      pollOnce();
    };

    window.addEventListener("beforeunload", stopFeishuBindPolling);

    $("btnFeishuBindCode")?.addEventListener("click", async () => {
      const btn = $("btnFeishuBindCode");
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "启动中...";
      try {
        const res = await apiJson("/api/feishu/app/bind-code", {
          method: "POST",
          body: JSON.stringify({
            app_id: ($("inpFeishuAppId")?.value || "").trim(),
            app_secret: ($("inpFeishuAppSecret")?.value || "").trim(),
          }),
        });
        if ($("chkFeishuBotEnabled")) $("chkFeishuBotEnabled").checked = true;
        if ($("wrapFeishuBotBody")) $("wrapFeishuBotBody").hidden = false;
        if ($("feishuBindCommand")) $("feishuBindCommand").textContent = res.command || `/绑定 ${res.code || ""}`;
        if ($("feishuBindCodeBox")) $("feishuBindCodeBox").hidden = false;
        if ($("feishuBindStatusText")) {
          $("feishuBindStatusText").textContent = "已生成 6 位配对口令，请在飞书私聊机器人或在目标群 @机器人 发送上方口令（5 分钟内有效）";
        }
        if (res.feishu_bot) renderFeishuBotStatus(res.feishu_bot);
        startFeishuBindPolling(res.session_id || "");
        toast("已生成飞书配对口令并启动长连接监听");
      } catch (err) {
        toast(`生成配对口令失败: ${err.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
    $("btnCopyFeishuBindCmd")?.addEventListener("click", () => {
      copyTextWithFeedback($("feishuBindCommand")?.textContent || "", "飞书配对口令");
    });
    $("btnCreateAgentToken")?.addEventListener("click", async () => {
      const btn = $("btnCreateAgentToken");
      const name = ($("inpAgentTokenName")?.value || "").trim() || "Agent Token";
      const scope = $("selAgentTokenScope")?.value || "readonly";
      btn.disabled = true;
      btn.textContent = "生成中...";
      try {
        const res = await apiJson("/api/agent/admin/tokens", {
          method: "POST",
          body: JSON.stringify({ name, scope }),
        });
        if ($("inpAgentTokenName")) $("inpAgentTokenName").value = "";
        state.lastCreatedAgentSecret = res.secret || "";
        state.lastCreatedAgentScope = res.token?.scope || scope;
        if ($("chkAgentEmbedNewSecret") && res.secret) $("chkAgentEmbedNewSecret").checked = true;
        if ($("agentNewSecretValue")) $("agentNewSecretValue").textContent = res.secret || "";
        if ($("agentNewSecretBox")) $("agentNewSecretBox").hidden = !res.secret;
        if (res.agent) {
          populateAgentBindSelect(res.agent.interfaces, $("selAgentApiBind")?.value || res.agent.bind);
          renderAgentStatus(res.agent, true);
        } else {
          refreshAgentSnippets();
        }
        toast(`已生成令牌「${name}」，请立即复制保存明文 Token`);
      } catch (err) {
        toast(`生成令牌失败: ${err.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "生成 Token";
      }
    });
    $("chkAgentEmbedNewSecret")?.addEventListener("change", () => refreshAgentSnippets());
    $("selAgentApiBind")?.addEventListener("change", () => refreshAgentSnippets());
    $("numAgentApiPort")?.addEventListener("input", () => refreshAgentSnippets());
    $("chkAgentApiEnabled")?.addEventListener("change", () => refreshAgentSnippets());
    $("btnCopyAgentSecret")?.addEventListener("click", () => {
      copyTextWithFeedback($("agentNewSecretValue")?.textContent || "", "明文 Token");
    });
    $("btnCopyAgentOpenApi")?.addEventListener("click", () => {
      copyTextWithFeedback($("agentOpenApiUrl")?.textContent || "", "OpenAPI URL");
    });
    $("btnCopyAgentMcp")?.addEventListener("click", () => {
      copyTextWithFeedback($("agentMcpSnippet")?.textContent || "", "MCP 客户端配置");
    });
    $("btnCopyAgentPrompt")?.addEventListener("click", () => {
      copyTextWithFeedback($("agentPromptSnippet")?.textContent || "", "Agent 接入提示词");
    });
    $("btnRefreshAgentIfaces")?.addEventListener("click", async () => {
      const btn = $("btnRefreshAgentIfaces");
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "扫描中...";
      try {
        const curBind = $("selAgentApiBind")?.value || "";
        const res = await apiJson("/api/agent/admin/status");
        populateAgentBindSelect(res.interfaces, curBind || res.bind);
        renderAgentStatus(res, true);
        const count = Array.isArray(res.interfaces) ? res.interfaces.length : 0;
        toast(`已扫描系统网卡（共 ${count} 个可绑定地址）`);
      } catch (err) {
        toast(`扫描网卡失败: ${err.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
    $("btnRefreshAgent")?.addEventListener("click", async () => {
      try {
        const curBind = $("selAgentApiBind")?.value || "";
        const res = await apiJson("/api/agent/admin/status");
        populateAgentBindSelect(res.interfaces, curBind || res.bind);
        renderAgentStatus(res, true);
        toast("已刷新 Agent 状态与审计记录");
      } catch (err) {
        toast(`刷新失败: ${err.message}`, "err");
      }
    });

    // Settings Section 7: Security & Privacy Lock
    wireSecretToggle("btnToggleUnlockVis", "inpUnlockPassword");
    ["inpAuthNewPass", "inpAuthConfirmPass", "inpAuthChangeNew", "inpAuthChangeConfirm"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("input", () => {
        const clean = el.value.replace(/\D/g, "").slice(0, 6);
        if (el.value !== clean) el.value = clean;
      });
    });

    const attemptUnlock = async (pinOverride = null) => {
      if (state.unlockBusy) return;
      const pw = pinOverride !== null ? String(pinOverride) : $("inpUnlockPassword").value;
      if (!pw) {
        setAuthLockError("请输入访问密码");
        return;
      }
      state.unlockBusy = true;
      const btn = $("btnUnlockApp");
      const kpBtns = document.querySelectorAll("#unlockPinKeypad .pin-key");
      kpBtns.forEach((b) => { b.disabled = true; });
      if (btn) {
        btn.disabled = true;
        btn.textContent = "验证中...";
      }
      try {
        const res = await fetch(apiUrl("/api/auth/unlock"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: pw }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.ok === false) {
          throw new Error(data.error || "密码验证失败");
        }
        state.authSessionMinutes = Number(data.session_minutes ?? state.authSessionMinutes ?? 0);
        if (data.token) safeSaveToken(data.token, Boolean(data.persist));
        hideAuthLock();
        await bootWorkspace();
        toast("已解锁进入控制台");
      } catch (err) {
        setAuthLockError(err.message);
        if (pinOverride !== null) {
          const box = $("unlockPinBoxes");
          if (box) {
            box.classList.remove("shake");
            void box.offsetWidth;
            box.classList.add("shake");
          }
          setTimeout(() => {
            state.unlockPin = "";
            renderPinBoxes();
          }, 320);
        }
      } finally {
        state.unlockBusy = false;
        kpBtns.forEach((b) => { b.disabled = false; });
        if (btn) {
          btn.disabled = false;
          btn.textContent = "解锁进入控制台";
        }
      }
    };

    const appendPinDigit = (digit) => {
      if (state.unlockBusy || state.unlockLegacyMode) return;
      if (!/^\d$/.test(digit) || state.unlockPin.length >= 6) return;
      setAuthLockError("");
      state.unlockPin += digit;
      renderPinBoxes();
      if (state.unlockPin.length === 6) {
        attemptUnlock(state.unlockPin);
      }
    };

    $("unlockPinKeypad")?.addEventListener("click", (e) => {
      const btn = e.target.closest(".pin-key");
      if (!btn || state.unlockBusy) return;
      const digit = btn.dataset.digit;
      const action = btn.dataset.action;
      if (digit !== undefined) {
        appendPinDigit(digit);
      } else if (action === "backspace") {
        setAuthLockError("");
        state.unlockPin = state.unlockPin.slice(0, -1);
        renderPinBoxes();
      } else if (action === "clear") {
        setAuthLockError("");
        state.unlockPin = "";
        renderPinBoxes();
      }
    });

    $("btnToggleUnlockPinVis")?.addEventListener("click", () => {
      state.unlockShowDigits = !state.unlockShowDigits;
      $("btnToggleUnlockPinVis").textContent = state.unlockShowDigits ? "隐藏数字" : "显示数字";
      renderPinBoxes();
    });

    $("btnToggleLegacyUnlock")?.addEventListener("click", () => {
      setAuthLockError("");
      setUnlockMode(!state.unlockLegacyMode);
    });

    document.addEventListener("keydown", (e) => {
      const ov = $("authLockOverlay");
      if (!ov || ov.hidden || state.unlockLegacyMode || state.unlockBusy) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (/^\d$/.test(e.key)) {
        e.preventDefault();
        appendPinDigit(e.key);
      } else if (e.key === "Backspace") {
        e.preventDefault();
        setAuthLockError("");
        state.unlockPin = state.unlockPin.slice(0, -1);
        renderPinBoxes();
      } else if (e.key === "Escape") {
        e.preventDefault();
        state.unlockPin = "";
        renderPinBoxes();
      }
    });

    $("btnUnlockApp").addEventListener("click", () => attemptUnlock(null));
    $("inpUnlockPassword").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        attemptUnlock(null);
      }
    });

    $("btnQuickLock").addEventListener("click", async () => {
      try {
        await fetch(apiUrl("/api/auth/logout"), { method: "POST" });
      } catch (_e) {}
      safeSaveToken("", false);
      showAuthLock("");
    });

    $("btnEnableAuth").addEventListener("click", async () => {
      const p1 = $("inpAuthNewPass").value.trim();
      const p2 = $("inpAuthConfirmPass").value.trim();
      if (!/^\d{6}$/.test(p1)) {
        toast("访问密码须为 6 位数字", "warn");
        return;
      }
      if (p1 !== p2) {
        toast("两次输入的密码不一致", "warn");
        return;
      }
      const mins = Number($("selAuthSessionMinutesEnable").value || 0);
      try {
        const res = await apiJson("/api/auth/config", {
          method: "POST",
          body: JSON.stringify({
            action: "enable",
            new_password: p1,
            session_minutes: mins,
          }),
        });
        state.authSessionMinutes = mins;
        if (res.token) safeSaveToken(res.token, Boolean(res.persist));
        toast(
          mins <= 0
            ? "已开启 6 位数字密码保护：每次打开应用均需输入密码"
            : `已开启 6 位数字密码保护（本设备 ${formatSessionMinutes(mins)}内免重复输入，点顶栏「立即锁定」可立即测试）`
        );
        await loadStatus(true);
      } catch (err) {
        toast(`开启失败: ${err.message}`, "err");
      }
    });

    $("btnUpdateAuthSession").addEventListener("click", async () => {
      const mins = Number($("selAuthSessionMinutes").value || 0);
      try {
        const res = await apiJson("/api/auth/config", {
          method: "POST",
          body: JSON.stringify({
            action: "update_session",
            session_minutes: mins,
          }),
        });
        state.authSessionMinutes = mins;
        if (res.token) safeSaveToken(res.token, Boolean(res.persist));
        else safeSaveToken("", false);
        toast(`已更新有效期策略：${formatSessionMinutes(mins)}`);
        await loadStatus(true);
      } catch (err) {
        toast(`更新失败: ${err.message}`, "err");
      }
    });

    $("btnChangeAuthPass").addEventListener("click", async () => {
      const cur = $("inpAuthCurPass").value;
      const n1 = $("inpAuthChangeNew").value.trim();
      const n2 = $("inpAuthChangeConfirm").value.trim();
      if (!cur) {
        toast("请填写当前访问密码", "warn");
        return;
      }
      if (!/^\d{6}$/.test(n1)) {
        toast("新密码须为 6 位数字", "warn");
        return;
      }
      if (n1 !== n2) {
        toast("两次输入的新密码不一致", "warn");
        return;
      }
      try {
        const res = await apiJson("/api/auth/config", {
          method: "POST",
          body: JSON.stringify({
            action: "change",
            current_password: cur,
            new_password: n1,
          }),
        });
        if (res.token) safeSaveToken(res.token, Boolean(res.persist));
        toast("访问密码已更新为 6 位数字密码（其他设备需重新输入新密码）");
        await loadStatus(true);
      } catch (err) {
        toast(`修改失败: ${err.message}`, "err");
      }
    });

    $("btnDisableAuth").addEventListener("click", async () => {
      const cur = $("inpAuthDisablePass").value;
      if (!cur) {
        toast("请输入当前访问密码以确认关闭", "warn");
        return;
      }
      try {
        await apiJson("/api/auth/config", {
          method: "POST",
          body: JSON.stringify({ action: "disable", current_password: cur }),
        });
        safeSaveToken("", false);
        toast("已关闭访问密码保护");
        await loadStatus(true);
      } catch (err) {
        toast(`关闭失败: ${err.message}`, "err");
      }
    });

    $("btnLockAllDevices").addEventListener("click", () => {
      askConfirm("立即锁定全部设备", "所有已解锁的 PC 与手机端将立刻退出并需重新输入密码，确定继续吗？", async () => {
        try {
          await apiJson("/api/auth/lock-all", { method: "POST", body: "{}" });
          safeSaveToken("", false);
          showAuthLock("已注销全部登录会话，请重新解锁");
        } catch (err) {
          toast(`操作失败: ${err.message}`, "err");
        }
      });
    });

    document.addEventListener("visibilitychange", async () => {
      const isHidden = document.visibilityState === "hidden";
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        try {
          state.ws.send(JSON.stringify({ type: "visibility", hidden: isHidden }));
        } catch (_e) {}
      }
      if (isHidden) {
        state.hiddenAt = Date.now();
        return;
      }
      if (state.authEnabled && state.authUnlocked) {
        if (state.authSessionMinutes <= 0) {
          if (state.hiddenAt > 0 && Date.now() - state.hiddenAt >= 3000) {
            safeSaveToken("", false);
            showAuthLock("");
          }
          return;
        }
        try {
          const hdrs = state.authToken ? { "X-Auth-Token": state.authToken } : {};
          const res = await fetch(apiUrl("/api/auth/status"), { cache: "no-store", headers: hdrs });
          const st = await res.json().catch(() => ({}));
          if (st.auth_enabled && !st.unlocked) {
            safeSaveToken("", false);
            showAuthLock("会话已过期，请重新输入 6 位数字密码");
          } else {
            refreshMediaTicket();
          }
        } catch (_e) {}
      }
    });

    window.addEventListener("pageshow", (e) => {
      if (e.persisted && state.authEnabled && state.authSessionMinutes <= 0) {
        safeSaveToken("", false);
        showAuthLock("");
      }
    });

    // Native Dialogs
    const dlgConfirm = $("dlgConfirm");
    wireDialogDismissFallback(dlgConfirm);
    $("btnDlgCancel").addEventListener("click", () => dlgConfirm.close());
    $("btnDlgConfirm").addEventListener("click", () => {
      dlgConfirm.close();
      const cb = state.confirmCallback;
      state.confirmCallback = null;
      if (cb) cb();
    });

    const dlgLightbox = $("dlgLightbox");
    wireDialogDismissFallback(dlgLightbox);
    $("btnLightboxClose").addEventListener("click", () => dlgLightbox.close());

    // In-app Update Checker
    const openAboutUpdateSection = () => {
      switchTab("settings");
      switchSettingSection("about");
    };
    $("railVersion")?.addEventListener("click", openAboutUpdateSection);
    $("mobileVerBadge")?.addEventListener("click", openAboutUpdateSection);
    $("btnUpdateBannerView")?.addEventListener("click", openAboutUpdateSection);
    $("btnUpdateBannerDismiss")?.addEventListener("click", () => {
      const ver = state.updateInfo?.latest_version || "";
      if (ver) saveDismissedUpdateVersion(ver);
      renderUpdateUi(state.updateInfo);
    });
    $("btnCheckUpdate")?.addEventListener("click", () => checkAppUpdate(true, false));

    const fetchDebugReport = async (showViewer = true) => {
      const btn = $("btnLoadDebugLogs");
      const lines = Number($("selDebugLogLines")?.value || 300);
      if (btn) {
        btn.disabled = true;
        btn.textContent = "获取中...";
      }
      try {
        const res = await apiJson(`/api/debug/logs?lines=${lines}`);
        state.lastDebugReport = res.report || "";
        state.lastDebugFilename = res.filename || `fnos-usb-camera-debug-${Date.now()}.log`;
        if ($("debugLogMeta")) {
          $("debugLogMeta").textContent = `已生成诊断报告（${res.generated_at || "-"} · 诊断事件 ${res.event_count ?? 0} 条 · 日志尾部 ${res.log_line_count ?? 0} 行 · 已自动脱敏）`;
        }
        const viewer = $("preDebugLogs");
        if (viewer) {
          viewer.textContent = state.lastDebugReport;
          if (showViewer) viewer.hidden = false;
        }
        return res;
      } catch (err) {
        toast(`获取调试日志失败: ${err.message}`, "err");
        return null;
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.textContent = "刷新调试日志";
        }
      }
    };

    $("btnLoadDebugLogs")?.addEventListener("click", async () => {
      const res = await fetchDebugReport(true);
      if (res) toast("已获取脱敏调试日志");
    });

    $("chkDebugLogEnabled")?.addEventListener("change", async (e) => {
      const enabled = Boolean(e.target.checked);
      try {
        await saveSettingsPatch({ debug_log_enabled: enabled });
        toast(enabled ? "已开启详细调试日志记录" : "已关闭详细调试日志记录");
      } catch (err) {
        e.target.checked = !enabled;
        toast(`切换调试日志开关失败: ${err.message}`, "err");
      }
    });

    $("btnClearDebugLogs")?.addEventListener("click", () => {
      askConfirm("清理调试日志", "确定清空内存诊断事件与服务端 app.log 日志内容吗？此操作不影响录像与配置。", async () => {
        try {
          const res = await apiJson("/api/debug/logs", { method: "DELETE" });
          state.lastDebugReport = "";
          state.lastDebugFilename = "";
          const viewer = $("preDebugLogs");
          if (viewer) {
            viewer.textContent = "";
            viewer.hidden = true;
          }
          if ($("debugLogMeta")) {
            const kb = ((res.cleared_bytes || 0) / 1024).toFixed(1);
            $("debugLogMeta").textContent = `已清理诊断事件 ${res.cleared_events ?? 0} 条、服务端日志 ${kb} KB。`;
          }
          toast("已清理调试日志");
        } catch (err) {
          toast(`清理调试日志失败: ${err.message}`, "err");
        }
      });
    });

    $("selDebugLogLines")?.addEventListener("change", () => {
      const viewer = $("preDebugLogs");
      if (viewer && !viewer.hidden) {
        fetchDebugReport(true);
      }
    });

    $("btnCopyDebugLogs")?.addEventListener("click", async () => {
      if (!state.lastDebugReport) {
        const res = await fetchDebugReport(true);
        if (!res) return;
      }
      await copyTextWithFeedback(state.lastDebugReport, "脱敏诊断日志");
    });

    $("btnDownloadDebugLogs")?.addEventListener("click", async () => {
      const lines = Number($("selDebugLogLines")?.value || 300);
      const res = await fetchDebugReport(false);
      if (res && res.report) {
        try {
          const blob = new Blob([res.report], { type: "text/plain;charset=utf-8" });
          const blobUrl = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = blobUrl;
          a.download = res.filename || "fnos-usb-camera-debug.log";
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(blobUrl), 2000);
          toast("已开始下载诊断日志文件");
          return;
        } catch (_e) {}
      }
      await refreshMediaTicket();
      const a = document.createElement("a");
      a.href = mediaUrl(`/api/debug/logs?lines=${lines}&download=1`);
      a.download = state.lastDebugFilename || "fnos-usb-camera-debug.log";
      document.body.appendChild(a);
      a.click();
      a.remove();
    });
  }

  // ---- Init & Hotplug Poll ----
  async function bootWorkspace() {
    await refreshMediaTicket();
    await loadStatus(true);
    await scanCameras(true);
    await loadRecentEvents();
    setTimeout(() => {
      if (state.authUnlocked) checkAppUpdate(false, true);
    }, 1500);
    if (!state.ticketRefreshTimer) {
      state.ticketRefreshTimer = setInterval(() => {
        if (state.authEnabled && state.authUnlocked && document.visibilityState !== "hidden") {
          refreshMediaTicket();
        }
      }, 20000);
    }
    if (!state.pollTimersStarted) {
      state.pollTimersStarted = true;
      setInterval(() => {
        if (state.authUnlocked) scanCameras(false);
      }, 3000);
      setInterval(() => {
        if (state.authUnlocked) loadStatus(false);
      }, 5000);
    }
  }

  async function init() {
    syncDrawerState();
    bindEvents();
    try {
      const hdrs = state.authToken ? { "X-Auth-Token": state.authToken } : {};
      const res = await fetch(apiUrl("/api/auth/status"), { cache: "no-store", headers: hdrs });
      const authSt = await res.json().catch(() => ({}));
      state.authEnabled = Boolean(authSt.auth_enabled);
      state.authSessionMinutes = Number(authSt.session_minutes ?? 0);
      if (state.authSessionMinutes <= 0) {
        safeSaveToken("", false);
      }
      if ($("btnQuickLock")) $("btnQuickLock").hidden = !state.authEnabled;
      if (state.authEnabled && !authSt.unlocked) {
        safeSaveToken("", false);
        showAuthLock("");
        return;
      }
      hideAuthLock();
      await bootWorkspace();
    } catch (_e) {
      hideAuthLock();
      await bootWorkspace();
    }
  }

  init();
})();
