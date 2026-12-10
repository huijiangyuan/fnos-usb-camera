(() => {
  "use strict";

  const BASE_PATH = (() => {
    let p = window.location.pathname || "/";
    if (p.endsWith("/index.html")) p = p.slice(0, -"/index.html".length);
    return p.replace(/\/+$/, "");
  })();

  const apiUrl = (sub) => {
    const base = `${BASE_PATH}${sub.startsWith("/") ? sub : "/" + sub}`;
    if (!state.authToken || base.includes("token=")) return base;
    const sep = base.includes("?") ? "&" : "?";
    return `${base}${sep}token=${encodeURIComponent(state.authToken)}`;
  };
  const wsStreamUrl = (params) => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const qsObj = { ...params };
    if (state.authToken) qsObj.token = state.authToken;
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
    try {
      if (tok && persist) localStorage.setItem("usbcam_auth_token", tok);
      else localStorage.removeItem("usbcam_auth_token");
    } catch (_e) {}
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
    paused: false,
    flipH: false,
    flipV: false,
    rotateDeg: 0,
    showRoiPreview: false,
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
    pollTimersStarted: false,
    aiDetections: [],
    recTickTimer: null,
    // Timeline
    tlDate: todayDateStr(),
    tlDevice: "",
    tlTags: [], // [] means all
    tlDates: [],
    tlItems: [],
    tlCounts: { all: 0, snapshot: 0, manual: 0, motion: 0, ai_person: 0, ai_pet: 0 },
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
    return { label: "手动录像", cls: "tb-manual" };
  }

  function thumbUrlForItem(item) {
    if (item.kind === "snapshot") {
      return apiUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
    }
    return apiUrl(`/api/records/thumb?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
  }

  function downloadUrlForItem(item) {
    if (item.kind === "snapshot") {
      return apiUrl(`/api/captures/file?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
    }
    return apiUrl(`/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}&download=1`);
  }

  // ---- Native Dialog Helpers ----
  function wireDialogDismissFallback(dialogEl) {
    if (!dialogEl) return;
    dialogEl.addEventListener("click", (e) => {
      if (e.target === dialogEl) {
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
      loadStatus(true);
    }
  }

  function switchSettingSection(sec) {
    state.activeSettingSection = sec;
    document.querySelectorAll(".snav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.section === sec);
    });
    document.querySelectorAll(".settings-panel").forEach((p) => {
      p.hidden = p.id !== `sec-${sec}`;
    });
    if (sec === "motion") {
      refreshRoiBackground();
      setTimeout(renderRoiCanvas, 30);
    }
  }

  // ---- Status & Camera Discovery ----
  async function loadStatus(syncForms = false) {
    try {
      const data = await apiJson("/api/status");
      state.statusPayload = data;
      $("railVersion").textContent = `v${data.version || "2.2.0"}`;
      if ($("mobileVerBadge")) $("mobileVerBadge").textContent = `v${data.version || "2.2.0"}`;
      $("aboutVersion").textContent = `v${data.version || "2.2.0"}`;
      state.authEnabled = Boolean(data.auth?.enabled);
      state.authSessionMinutes = Number(data.auth?.session_minutes ?? 0);
      if ($("btnQuickLock")) $("btnQuickLock").hidden = !state.authEnabled;
      $("aboutFfmpeg").textContent = data.ffmpeg_exists ? data.ffmpeg_bin : `缺失: ${data.ffmpeg_bin}`;
      $("aboutEncoder").textContent = data.active_encoder?.gpu_name || data.hw_encoder || "libx264";
      $("aboutUser").textContent = data.user?.username || "admin";

      updateRuntimePill(data);
      updateLiveDockFromSettings(data);
      const curSess = Array.isArray(data.runtime?.sessions)
        ? data.runtime.sessions.find((s) => s.device === state.selectedDevice)
        : null;
      if (curSess) applySessionState(curSess);

      if (syncForms) {
        renderAllSettings(data);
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

      renderCameraSelectors();
      if (state.cameras.length === 0) {
        $("emptyState").hidden = false;
        $("liveViewport").hidden = true;
        $("hudDock").hidden = true;
        disconnectWs();
      } else {
        $("emptyState").hidden = true;
        $("liveViewport").hidden = false;
        $("hudDock").hidden = false;
        const stillExists = state.cameras.some((c) => c.device === state.selectedDevice);
        if (!stillExists) {
          const pref = state.statusPayload?.settings?.preferred_device;
          const picked = state.cameras.find((c) => c.device === pref) || state.cameras[0];
          selectCamera(picked.device, true);
        } else if (force && prevFp !== state.fingerprint && !state.paused) {
          connectWs();
        }
      }
    } catch (err) {
      if (force) toast(`扫描设备失败: ${err.message}`, "err");
    }
  }

  function renderCameraSelectors() {
    const selTop = $("selCamera");
    const selTl = $("tlDeviceSelect");
    const prevTl = selTl.value;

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
    }
    state.selectedDevice = device;
    $("selCamera").value = device;
    const cam = currentCameraObj();
    if (!cam) return;
    if ($("fsCamName")) $("fsCamName").textContent = cam.name || "USB 摄像头";

    const pref = state.statusPayload?.settings || {};
    const rec = cam.recommended || { format: "mjpeg", width: 1280, height: 720, fps: 30 };
    if (pref.preferred_device === device && pref.preferred_format) {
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
    if (autoConnect && !state.paused && state.activeTab === "live") {
      connectWs();
    }
  }

  function populateProfileSelectors(cam) {
    const selFmt = $("selFormat");
    selFmt.innerHTML = "";
    const formats = cam.formats || [];
    formats.forEach((f) => {
      const opt = document.createElement("option");
      opt.value = f.ffmpeg_format;
      opt.textContent = `${f.ffmpeg_format.toUpperCase()} (${f.description || f.fourcc})`;
      selFmt.appendChild(opt);
    });
    if (!formats.some((f) => f.ffmpeg_format === state.selectedFormat) && formats[0]) {
      state.selectedFormat = formats[0].ffmpeg_format;
    }
    selFmt.value = state.selectedFormat;
    populateResolutionSelector(cam);
  }

  function populateResolutionSelector(cam) {
    const selRes = $("selResolution");
    selRes.innerHTML = "";
    const fmtObj = (cam.formats || []).find((f) => f.ffmpeg_format === state.selectedFormat) || cam.formats?.[0];
    const resolutions = fmtObj?.resolutions || [];
    resolutions.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = `${r.width}x${r.height}`;
      opt.textContent = `${r.width} × ${r.height}`;
      selRes.appendChild(opt);
    });
    const curKey = `${state.selectedWidth}x${state.selectedHeight}`;
    if (!resolutions.some((r) => `${r.width}x${r.height}` === curKey) && resolutions[0]) {
      state.selectedWidth = resolutions[0].width;
      state.selectedHeight = resolutions[0].height;
    }
    selRes.value = `${state.selectedWidth}x${state.selectedHeight}`;
    populateFpsSelector(fmtObj);
  }

  function populateFpsSelector(fmtObj) {
    const selFps = $("selFps");
    selFps.innerHTML = "";
    const resObj = (fmtObj?.resolutions || []).find(
      (r) => r.width === state.selectedWidth && r.height === state.selectedHeight
    );
    const fpsList = resObj?.fps?.length ? resObj.fps : [30, 25, 15, 10];
    fpsList.forEach((fps) => {
      const opt = document.createElement("option");
      opt.value = String(fps);
      opt.textContent = `${fps} fps`;
      selFps.appendChild(opt);
    });
    if (!fpsList.includes(state.selectedFps)) {
      state.selectedFps = fpsList[0];
    }
    selFps.value = String(state.selectedFps);
  }

  function updateQualityHudText() {
    const text = window.innerWidth <= 768
      ? `${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps`
      : `${(state.selectedFormat || "MJPG").toUpperCase()} · ${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps`;
    $("hudQualityText").textContent = text;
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
    });
    const ws = new WebSocket(url);
    ws.binaryType = "blob";
    state.ws = ws;

    ws.onopen = () => {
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

  function drawOverlayCanvas() {
    const ov = $("overlayCanvas");
    const ctx = ov.getContext("2d");
    const w = ov.width;
    const h = ov.height;
    ctx.clearRect(0, 0, w, h);

    // Optional ROI preview overlay (custom polygons)
    if (state.showRoiPreview && w > 0 && h > 0) {
      const st = state.statusPayload?.settings || {};
      const polys = st.motion_roi_polygons || [];
      const isInvert = Boolean(st.motion_roi_invert);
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

    // AI detection bounding boxes
    const settings = state.statusPayload?.settings || {};
    if (settings.ai_enabled && settings.ai_overlay_enabled && state.aiDetections.length > 0 && w > 0 && h > 0) {
      ctx.save();
      ctx.font = "600 13px -apple-system, BlinkMacSystemFont, sans-serif";
      for (const det of state.aiDetections) {
        const [x1, y1, x2, y2] = det.bbox || [0, 0, 0, 0];
        const px = x1 * w;
        const py = y1 * h;
        const pw = Math.max(2, (x2 - x1) * w);
        const ph = Math.max(2, (y2 - y1) * h);
        const color = det.tag === "person" ? "#10b981" : "#f59e0b";

        ctx.strokeStyle = color;
        ctx.lineWidth = 2.5;
        ctx.strokeRect(px, py, pw, ph);

        const text = `${det.label || det.tag} ${Math.round((det.score || 0) * 100)}%`;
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
      syncAlertBadge(msg.data, state.sessionState?.ai);
    } else if (msg.type === "ai_detections") {
      state.aiDetections = msg.data?.detections || [];
      drawOverlayCanvas();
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
      const cam = currentCameraObj();
      if (cam) {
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
      const recTag = rec.trigger === "ai" ? "AI REC" : rec.trigger === "motion" ? "侦测 REC" : "REC";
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
    const aiTags = aiData?.tags || [];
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
    if (motionData?.triggered) {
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
    if (!state.selectedDevice) return;
    const prevFmt = state.selectedFormat;
    const prevW = state.selectedWidth;
    const prevH = state.selectedHeight;
    const prevFps = state.selectedFps;

    const nextFmt = $("selFormat").value;
    const [nextW, nextH] = ($("selResolution").value || "1280x720").split("x").map(Number);
    const nextFps = Number($("selFps").value || 30);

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
      if (res.session) {
        applySessionState(res.session);
      }
      updateQualityHudText();

      await apiJson("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          preferred_device: state.selectedDevice,
          preferred_format: state.selectedFormat,
          preferred_width: state.selectedWidth,
          preferred_height: state.selectedHeight,
          preferred_fps: state.selectedFps,
        }),
      });
      const popEl = $("popoverQuality");
      if (popEl) popEl.hidden = true;
      if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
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
    a.href = apiUrl(`/api/snapshot/download?${qs}`);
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
      const data = await apiJson(`/api/timeline?date=${encodeURIComponent(todayDateStr())}`);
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
  async function loadTimeline() {
    try {
      const qs = new URLSearchParams();
      if (state.tlDate) qs.set("date", state.tlDate);
      if (state.tlDevice) qs.set("device", state.tlDevice);
      if (state.tlTags.length > 0) qs.set("tags", state.tlTags.join(","));

      const data = await apiJson(`/api/timeline?${qs.toString()}`);
      state.tlDates = data.dates || [];
      state.tlItems = data.items || [];
      state.tlCounts = data.counts || { all: 0, snapshot: 0, manual: 0, motion: 0, ai_person: 0, ai_pet: 0 };

      renderTimelineDateOptions();
      renderTagCounts();
      renderTimelineRuler();
      renderTimelineGrid();

      if (state.tlItems.length > 0) {
        const active = state.tlItems.find((i) => i.id === state.tlActiveItemId) || state.tlItems[0];
        selectTimelineItem(active, false);
      } else {
        clearTimelineViewer();
      }
    } catch (err) {
      toast(`加载时间轴失败: ${err.message}`, "err");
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
      const src = apiUrl(`/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`);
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
      $("viewerPhotoImg").src = thumbUrlForItem(item);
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

    state.tlItems.forEach((item) => {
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
        const cls = hasAi ? "seg-ai" : item.trigger === "motion" ? "seg-motion" : "seg-manual";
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
    $("numQuotaDays").value = st.quota_max_days ?? 14;
    $("numQuotaGb").value = st.quota_max_gb ?? 10;
    const qs = data.quota_stats || {};
    $("quotaUsageLabel").textContent = `当前录像占用: ${qs.total_gb ?? 0} GB (${qs.clip_count ?? 0} 段)`;
    $("quotaFreeLabel").textContent = `所在分区剩余: ${qs.free_gb ?? "-"} GB`;
    const maxGb = Number(st.quota_max_gb || 0);
    const pct = maxGb > 0 ? Math.min(100, Math.round(((qs.total_gb || 0) / maxGb) * 100)) : 0;
    $("quotaMeterFill").style.width = `${pct}%`;

    // 2. GPU
    $("chkHwAccelEnabled").checked = Boolean(st.hw_accel_enabled);
    const modeVal = st.hw_accel_mode || "auto";
    const modeRadio = document.querySelector(`input[name="gpuMode"][value="${modeVal}"]`);
    if (modeRadio) modeRadio.checked = true;
    $("selGpuBackend").value = st.hw_accel_backend || "auto";
    $("wrapCustomGpuDevice").hidden = modeVal !== "custom";
    renderGpuSection(data.gpus || [], data.active_encoder || {}, st);

    // 3. Motion & Custom ROI
    $("chkMotionEnabled").checked = Boolean(st.motion_enabled);
    $("chkBgArmed").checked = Boolean(st.motion_background_armed);
    $("chkLightSuppression").checked = st.motion_light_suppression !== false;
    $("rngSensitivity").value = st.motion_sensitivity ?? 55;
    $("valSensitivity").textContent = String(st.motion_sensitivity ?? 55);
    $("numCooldown").value = st.motion_cooldown_sec ?? 10;
    $("numMaxClip").value = st.motion_max_clip_sec ?? 120;
    state.roiPolygonsDraft = Array.isArray(st.motion_roi_polygons)
      ? st.motion_roi_polygons.map((p) => p.map((pt) => [Number(pt[0]), Number(pt[1])]))
      : [];
    state.roiCurrentPoly = [];
    state.roiInvertDraft = Boolean(st.motion_roi_invert);
    const roiSemRadio = document.querySelector(`input[name="roiSemantics"][value="${state.roiInvertDraft ? "ignore" : "alert"}"]`);
    if (roiSemRadio) roiSemRadio.checked = true;
    $("chkMotionScheduleEnabled").checked = Boolean(st.motion_schedule_enabled);
    $("inpMotionStart").value = st.motion_schedule_start || "08:00";
    $("inpMotionEnd").value = st.motion_schedule_end || "22:00";
    $("wrapMotionSchedule").hidden = !st.motion_schedule_enabled;
    const schedDays = Array.isArray(st.motion_schedule_days) ? st.motion_schedule_days.map(Number) : [0, 1, 2, 3, 4, 5, 6];
    document.querySelectorAll('#motionDaysGroup input[type="checkbox"]').forEach((chk) => {
      chk.checked = schedDays.includes(Number(chk.value));
    });
    updateMotionScheduleHint(data.motion_schedule_active);
    renderRoiCanvas();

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
    renderAiStatus(data.ai || {});

    // 5. RTSP / go2rtc
    $("chkRtspEnabled").checked = Boolean(st.rtsp_enabled);
    $("numRtspPort").value = st.rtsp_port ?? 8554;
    $("numRtspApiPort").value = st.rtsp_api_port ?? 1984;
    $("inpRtspDownloadUrl").value = st.rtsp_download_url || "";
    $("inpRtspPrefix").value = st.rtsp_path_prefix || "usbcam";
    $("chkRtspAuth").checked = Boolean(st.rtsp_auth_enabled);
    $("inpRtspUser").value = st.rtsp_username || "admin";
    $("inpRtspPass").value = st.rtsp_password || "";
    $("wrapRtspAuthFields").hidden = !st.rtsp_auth_enabled;
    renderRtspStatus(data.rtsp || {});

    // 6. V3 Active Alert Push
    $("chkNotifyEnabled").checked = Boolean(st.notify_enabled);
    const nEvents = Array.isArray(st.notify_events) ? st.notify_events : ["ai_person", "ai_pet", "motion"];
    $("chkNotifyPerson").checked = nEvents.includes("ai_person");
    $("chkNotifyPet").checked = nEvents.includes("ai_pet");
    $("chkNotifyMotion").checked = nEvents.includes("motion");
    $("numNotifyCooldown").value = st.notify_cooldown_sec ?? 60;
    $("chkNotifyAttachImage").checked = st.notify_attach_image !== false;
    $("chkNotifyQuietEnabled").checked = Boolean(st.notify_quiet_enabled);
    $("inpQuietStart").value = st.notify_quiet_start || "23:00";
    $("inpQuietEnd").value = st.notify_quiet_end || "07:00";
    $("wrapQuietHours").hidden = !st.notify_quiet_enabled;
    $("chkWecomEnabled").checked = Boolean(st.notify_wecom_enabled);
    $("inpWecomWebhook").value = st.notify_wecom_webhook || "";
    $("chkFeishuEnabled").checked = Boolean(st.notify_feishu_enabled);
    $("inpFeishuWebhook").value = st.notify_feishu_webhook || "";
    $("inpFeishuSecret").value = st.notify_feishu_secret || "";
    renderNotifyStatus(data.notify || {});

    // 7. Security & Privacy Lock
    renderSecuritySection(st);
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

  function renderNotifyStatus(notify) {
    const badge = $("notifyStatsBadge");
    if (badge) {
      const quietText = notify?.quiet_active ? " · 静默中" : "";
      badge.textContent = `成功 ${notify?.sent_count ?? 0} · 失败 ${notify?.failed_count ?? 0}${quietText}`;
      badge.className = notify?.enabled ? "status-badge ready" : "status-badge";
    }
    const list = $("notifyHistoryList");
    if (!list) return;
    list.innerHTML = "";
    const items = notify?.history || [];
    if (items.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted small";
      empty.textContent = "暂无报警推送记录";
      list.appendChild(empty);
      return;
    }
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
      resEl.textContent = it.ok ? (it.image_sent ? "成功 (含图)" : "成功") : "失败";

      row.append(meta, resEl);
      list.appendChild(row);
    });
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
      }
    }
    state.roiCurrentPoly = [];
    state.roiHoverPt = null;
    renderRoiCanvas();
  }

  function refreshRoiBackground() {
    const dev = state.selectedDevice || state.cameras[0]?.device;
    if (!dev) return;
    $("roiBgImg").src = apiUrl(`/api/snapshot/download?device=${encodeURIComponent(dev)}&t=${Date.now()}`);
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
      const apiPart = rtsp.api_port > 0 ? ` · WebRTC :${rtsp.api_port}` : "";
      desc.textContent = rtsp.last_error
        ? `异常: ${rtsp.last_error}`
        : `go2rtc ${rtsp.version} · RTSP :${rtsp.port}${apiPart} · 按需转码零空闲占用`;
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
      pop.hidden = !pop.hidden;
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
      state.selectedFormat = $("selFormat").value;
      const cam = currentCameraObj();
      if (cam) populateResolutionSelector(cam);
    });
    $("selResolution").addEventListener("change", () => {
      const [w, h] = ($("selResolution").value || "1280x720").split("x").map(Number);
      state.selectedWidth = w;
      state.selectedHeight = h;
      const cam = currentCameraObj();
      const fmtObj = (cam?.formats || []).find((f) => f.ffmpeg_format === state.selectedFormat);
      if (fmtObj) populateFpsSelector(fmtObj);
    });
    $("btnApplyProfile").addEventListener("click", applyProfileChange);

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
    $("btnRoiPreview").addEventListener("click", (e) => {
      state.showRoiPreview = !state.showRoiPreview;
      e.currentTarget.classList.toggle("active", state.showRoiPreview);
      drawOverlayCanvas();
    });
    $("btnSnapSave").addEventListener("click", takeSnapshotSave);
    $("btnSnapDownload").addEventListener("click", downloadSnapshotDirect);
    $("btnRecordToggle").addEventListener("click", toggleManualRecord);
    $("btnQuickMotion").addEventListener("click", quickToggleMotion);
    $("btnQuickAi").addEventListener("click", quickToggleAi);
    $("btnTogglePreview").addEventListener("click", () => setPaused(!state.paused));
    $("btnResumePreview").addEventListener("click", () => setPaused(false));
    $("btnFullscreen").addEventListener("click", toggleFullscreen);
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
    $("btnTlRefresh").addEventListener("click", loadTimeline);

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
    $("btnSaveStorage").addEventListener("click", async () => {
      const recSel = $("selRecordDir").value;
      const capSel = $("selCaptureDir").value;
      try {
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
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
    });

    // Settings Section 2: GPU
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
    $("btnSaveGpu").addEventListener("click", async () => {
      const mode = document.querySelector('input[name="gpuMode"]:checked')?.value || "auto";
      try {
        await saveSettingsPatch({
          hw_accel_enabled: $("chkHwAccelEnabled").checked,
          hw_accel_mode: mode,
          hw_accel_device: $("selGpuDevice").value || "",
          hw_accel_backend: $("selGpuBackend").value || "auto",
        });
        toast("显卡编码策略已更新");
        await loadStatus(true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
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
      } else {
        state.roiPolygonsDraft.pop();
      }
      renderRoiCanvas();
    });
    $("btnRoiClear").addEventListener("click", () => {
      state.roiCurrentPoly = [];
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
    };
    $("btnSchedPresetAll").addEventListener("click", () => setPresetDays([0, 1, 2, 3, 4, 5, 6]));
    $("btnSchedPresetWork").addEventListener("click", () => setPresetDays([0, 1, 2, 3, 4]));
    $("btnSchedPresetWeekend").addEventListener("click", () => setPresetDays([5, 6]));
    $("btnSaveMotion").addEventListener("click", async () => {
      if (state.roiCurrentPoly.length >= 3) commitCurrentPoly();
      const schedDays = [];
      document.querySelectorAll('#motionDaysGroup input[type="checkbox"]:checked').forEach((chk) => {
        schedDays.push(Number(chk.value));
      });
      if ($("chkMotionScheduleEnabled").checked && schedDays.length === 0) {
        toast("请至少勾选 1 个生效星期", "warn");
        return;
      }
      try {
        await saveSettingsPatch({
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
        });
        drawOverlayCanvas();
        toast("移动侦测、布防时段与 ROI 设置已保存");
        await loadStatus(true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
    });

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
    $("btnAiFillMirror").addEventListener("click", () => {
      const def = state.statusPayload?.ai?.default_model_url || "";
      if (def) $("inpAiModelUrl").value = def;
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
    $("btnSaveAi").addEventListener("click", async () => {
      const targets = [];
      if ($("chkAiTargetPerson").checked) targets.push("person");
      if ($("chkAiTargetPet").checked) targets.push("pet");
      const mode = document.querySelector('input[name="aiFilterMode"]:checked')?.value || "tag_only";
      try {
        await saveSettingsPatch({
          ai_enabled: $("chkAiEnabled").checked,
          ai_overlay_enabled: $("chkAiOverlay").checked,
          ai_model_url: $("inpAiModelUrl").value.trim(),
          ai_targets: targets.length ? targets : ["person"],
          ai_confidence: Number($("rngAiConfidence").value || 0.45),
          ai_filter_mode: mode,
        });
        toast("AI 识别配置已保存");
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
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
    $("btnSaveRtsp").addEventListener("click", async () => {
      try {
        await saveSettingsPatch({
          rtsp_enabled: $("chkRtspEnabled").checked,
          rtsp_port: Number($("numRtspPort").value || 8554),
          rtsp_api_port: Number($("numRtspApiPort").value ?? 1984),
          rtsp_download_url: $("inpRtspDownloadUrl").value.trim(),
          rtsp_path_prefix: $("inpRtspPrefix").value.trim() || "usbcam",
          rtsp_auth_enabled: $("chkRtspAuth").checked,
          rtsp_username: $("inpRtspUser").value.trim() || "admin",
          rtsp_password: $("inpRtspPass").value,
        });
        toast("go2rtc 推流设置已保存");
        await loadStatus(true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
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

    $("chkNotifyQuietEnabled").addEventListener("change", (e) => {
      $("wrapQuietHours").hidden = !e.target.checked;
    });

    const collectNotifyPatch = () => {
      const events = [];
      if ($("chkNotifyPerson").checked) events.push("ai_person");
      if ($("chkNotifyPet").checked) events.push("ai_pet");
      if ($("chkNotifyMotion").checked) events.push("motion");
      return {
        notify_enabled: $("chkNotifyEnabled").checked,
        notify_events: events,
        notify_cooldown_sec: Number($("numNotifyCooldown").value || 60),
        notify_attach_image: $("chkNotifyAttachImage").checked,
        notify_quiet_enabled: $("chkNotifyQuietEnabled").checked,
        notify_quiet_start: $("inpQuietStart").value || "23:00",
        notify_quiet_end: $("inpQuietEnd").value || "07:00",
        notify_wecom_enabled: $("chkWecomEnabled").checked,
        notify_wecom_webhook: $("inpWecomWebhook").value.trim(),
        notify_feishu_enabled: $("chkFeishuEnabled").checked,
        notify_feishu_webhook: $("inpFeishuWebhook").value.trim(),
        notify_feishu_secret: $("inpFeishuSecret").value.trim(),
      };
    };

    $("btnSaveNotify").addEventListener("click", async () => {
      try {
        await saveSettingsPatch(collectNotifyPatch());
        toast("报警推送设置已保存");
        await loadStatus(true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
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
          }),
        });
        if (res.notify) renderNotifyStatus(res.notify);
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
    $("btnRefreshNotify").addEventListener("click", () => loadStatus(true));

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
      if (document.visibilityState === "hidden") {
        state.hiddenAt = Date.now();
        return;
      }
      if (document.visibilityState === "visible" && state.authEnabled && state.authUnlocked) {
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
  }

  // ---- Init & Hotplug Poll ----
  async function bootWorkspace() {
    await loadStatus(true);
    await scanCameras(true);
    await loadRecentEvents();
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
