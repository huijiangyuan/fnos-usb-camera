(() => {
  "use strict";

  const BASE_PATH = (() => {
    let p = window.location.pathname || "/";
    if (p.endsWith("/index.html")) p = p.slice(0, -"/index.html".length);
    return p.replace(/\/+$/, "");
  })();

  const apiUrl = (sub) => `${BASE_PATH}${sub.startsWith("/") ? sub : "/" + sub}`;
  const wsStreamUrl = (params) => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const qs = new URLSearchParams(params).toString();
    return `${proto}//${window.location.host}${BASE_PATH}/ws/stream?${qs}`;
  };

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
    roiMaskDraft: new Array(48).fill(1),
    roiPainting: false,
    roiPaintValue: 1,
    aiPollTimer: null,
    rtspPollTimer: null,
    confirmCallback: null,
  };

  const $ = (id) => document.getElementById(id);

  function toast(msg, kind = "ok") {
    const box = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  async function apiJson(path, options = {}) {
    const res = await fetch(apiUrl(path), {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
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
    }
  }

  // ---- Status & Camera Discovery ----
  async function loadStatus(syncForms = false) {
    try {
      const data = await apiJson("/api/status");
      state.statusPayload = data;
      $("railVersion").textContent = `v${data.version || "2.0.0"}`;
      $("aboutVersion").textContent = `v${data.version || "2.0.0"}`;
      $("aboutFfmpeg").textContent = data.ffmpeg_exists ? data.ffmpeg_bin : `缺失: ${data.ffmpeg_bin}`;
      $("aboutEncoder").textContent = data.active_encoder?.gpu_name || data.hw_encoder || "libx264";
      $("aboutUser").textContent = data.user?.username || "admin";

      updateRuntimePill(data);
      updateLiveDockFromSettings(data);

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
    $("btnQuickMotion").classList.toggle("active", Boolean(st.motion_enabled));
    const btnAi = $("btnQuickAi");
    btnAi.classList.toggle("active", Boolean(st.ai_enabled) && aiReady);
    btnAi.title = aiReady ? "快速开关 AI 人形/宠物识别" : "需先在「系统设置 → AI 识别」一键安装引擎";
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
        disconnectWs();
      } else {
        $("emptyState").hidden = true;
        $("liveViewport").hidden = false;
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
    state.selectedDevice = device;
    $("selCamera").value = device;
    const cam = currentCameraObj();
    if (!cam) return;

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
    $("hudQualityText").textContent = `${(state.selectedFormat || "MJPG").toUpperCase()} · ${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps`;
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

    // Optional ROI preview overlay
    if (state.showRoiPreview && w > 0 && h > 0) {
      const mask = state.statusPayload?.settings?.motion_roi_mask || [];
      const cw = w / 8;
      const ch = h / 6;
      ctx.save();
      ctx.lineWidth = 1;
      for (let r = 0; r < 6; r++) {
        for (let c = 0; c < 8; c++) {
          const active = mask[r * 8 + c] !== 0;
          if (!active) {
            ctx.fillStyle = "rgba(15, 23, 42, 0.48)";
            ctx.fillRect(c * cw, r * ch, cw, ch);
          } else {
            ctx.strokeStyle = "rgba(59, 130, 246, 0.35)";
            ctx.strokeRect(c * cw, r * ch, cw, ch);
          }
        }
      }
      ctx.restore();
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
      state.sessionState = msg.data;
      syncHudFromSession(msg.data);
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

  function syncHudFromSession(sess) {
    if (!sess) return;
    if (state.statusPayload) {
      updateRuntimePill({
        ...state.statusPayload,
        runtime: { active_ffmpeg_count: sess.running ? 1 : 0 },
      });
    }

    const rec = sess.recording;
    const recBadge = $("hudRecBadge");
    const recBtn = $("btnRecordToggle");
    const dock = $("hudDock");

    if (rec) {
      recBadge.hidden = false;
      recBtn.classList.add("recording");
      recBtn.textContent = "■ 停止录像";
      dock.classList.add("pinned");
      if (!state.recTickTimer) {
        state.recTickTimer = setInterval(() => {
          const s = state.sessionState?.recording;
          if (!s) return;
          $("hudRecTimer").textContent = formatDuration(Date.now() / 1000 - s.start_ts);
        }, 500);
      }
      $("hudRecTimer").textContent = formatDuration(rec.duration || 0);
    } else {
      recBadge.hidden = true;
      recBtn.classList.remove("recording");
      recBtn.textContent = "● 录像";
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
    const aiTags = aiData?.tags || [];
    if (aiTags.length > 0) {
      const names = aiTags.map((t) => (t === "person" ? "人形" : "宠物")).join(" / ");
      badge.textContent = `AI 识别: ${names}`;
      badge.hidden = false;
      return;
    }
    if (motionData?.triggered) {
      badge.textContent = `移动侦测 (${motionData.changed_ratio}%)`;
      badge.hidden = false;
      return;
    }
    badge.hidden = true;
  }

  // ---- Live Actions ----
  async function applyProfileChange() {
    if (!state.selectedDevice) return;
    state.selectedFormat = $("selFormat").value;
    const [w, h] = ($("selResolution").value || "1280x720").split("x").map(Number);
    state.selectedWidth = w;
    state.selectedHeight = h;
    state.selectedFps = Number($("selFps").value || 30);
    updateQualityHudText();

    try {
      await apiJson("/api/camera/switch-profile", {
        method: "POST",
        body: JSON.stringify({
          device: state.selectedDevice,
          format: state.selectedFormat,
          width: state.selectedWidth,
          height: state.selectedHeight,
          fps: state.selectedFps,
        }),
      });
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
      $("popoverQuality")?.hidePopover?.();
      connectWs();
      toast(`已切换规格: ${state.selectedWidth}×${state.selectedHeight} @ ${state.selectedFps}fps`);
    } catch (err) {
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
    if (!state.selectedDevice) return;
    const isManualRec = Boolean(state.sessionState?.manual_recording);
    try {
      if (isManualRec) {
        const res = await apiJson("/api/record/stop", {
          method: "POST",
          body: JSON.stringify({ device: state.selectedDevice }),
        });
        toast(`录像已保存: ${res.saved?.filename || "完成"}`);
        loadRecentEvents();
      } else {
        await apiJson("/api/record/start", {
          method: "POST",
          body: JSON.stringify({
            device: state.selectedDevice,
            format: state.selectedFormat,
            width: state.selectedWidth,
            height: state.selectedHeight,
            fps: state.selectedFps,
          }),
        });
        toast("开始手动录像");
      }
      await loadStatus(false);
    } catch (err) {
      toast(`录像操作失败: ${err.message}`, "err");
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
    $("btnTogglePreview").textContent = paused ? "恢复" : "待机";
    if (paused) {
      disconnectWs();
      setTimeout(() => loadStatus(false), 2800);
    } else {
      connectWs();
    }
  }

  function toggleFullscreen() {
    const target = $("stageContainer");
    if (!document.fullscreenElement) {
      target.requestFullscreen?.().catch(() => {});
    } else {
      document.exitFullscreen?.().catch(() => {});
    }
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

    // 3. Motion & ROI
    $("chkMotionEnabled").checked = Boolean(st.motion_enabled);
    $("chkBgArmed").checked = Boolean(st.motion_background_armed);
    $("chkLightSuppression").checked = st.motion_light_suppression !== false;
    $("rngSensitivity").value = st.motion_sensitivity ?? 55;
    $("valSensitivity").textContent = String(st.motion_sensitivity ?? 55);
    $("numCooldown").value = st.motion_cooldown_sec ?? 10;
    $("numMaxClip").value = st.motion_max_clip_sec ?? 120;
    state.roiMaskDraft = Array.isArray(st.motion_roi_mask) && st.motion_roi_mask.length === 48
      ? [...st.motion_roi_mask]
      : new Array(48).fill(1);
    renderRoiGrid();

    // 4. AI
    $("chkAiEnabled").checked = Boolean(st.ai_enabled);
    $("chkAiOverlay").checked = st.ai_overlay_enabled !== false;
    const targets = st.ai_targets || ["person", "pet"];
    $("chkAiTargetPerson").checked = targets.includes("person");
    $("chkAiTargetPet").checked = targets.includes("pet");
    $("rngAiConfidence").value = st.ai_confidence ?? 0.45;
    $("valAiConfidence").textContent = String(st.ai_confidence ?? 0.45);
    const aiMode = st.ai_filter_mode || "tag_only";
    const aiRadio = document.querySelector(`input[name="aiFilterMode"][value="${aiMode}"]`);
    if (aiRadio) aiRadio.checked = true;
    renderAiStatus(data.ai || {});

    // 5. RTSP
    $("chkRtspEnabled").checked = Boolean(st.rtsp_enabled);
    $("numRtspPort").value = st.rtsp_port ?? 8554;
    $("inpRtspPrefix").value = st.rtsp_path_prefix || "usbcam";
    $("chkRtspAuth").checked = Boolean(st.rtsp_auth_enabled);
    $("inpRtspUser").value = st.rtsp_username || "admin";
    $("inpRtspPass").value = st.rtsp_password || "";
    $("wrapRtspAuthFields").hidden = !st.rtsp_auth_enabled;
    renderRtspStatus(data.rtsp || {});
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

  function renderRoiGrid() {
    const grid = $("roiGrid");
    grid.innerHTML = "";
    for (let i = 0; i < 48; i++) {
      const cell = document.createElement("div");
      const active = state.roiMaskDraft[i] !== 0;
      cell.className = `roi-cell${active ? " active" : ""}`;
      cell.dataset.idx = String(i);
      cell.addEventListener("mousedown", (e) => {
        e.preventDefault();
        state.roiPainting = true;
        state.roiPaintValue = state.roiMaskDraft[i] ? 0 : 1;
        state.roiMaskDraft[i] = state.roiPaintValue;
        cell.classList.toggle("active", Boolean(state.roiPaintValue));
      });
      cell.addEventListener("mouseenter", () => {
        if (!state.roiPainting) return;
        state.roiMaskDraft[i] = state.roiPaintValue;
        cell.classList.toggle("active", Boolean(state.roiPaintValue));
      });
      grid.appendChild(cell);
    }
  }

  function refreshRoiBackground() {
    const dev = state.selectedDevice || state.cameras[0]?.device;
    if (!dev) return;
    $("roiBgImg").src = apiUrl(`/api/snapshot/download?device=${encodeURIComponent(dev)}&t=${Date.now()}`);
  }

  function renderAiStatus(ai) {
    const badge = $("aiStatusBadge");
    const desc = $("aiRuntimeDesc");
    const btnInstall = $("btnAiInstall");
    const logEl = $("aiInstallLog");

    if (ai.installing) {
      badge.textContent = "正在安装...";
      badge.className = "status-badge busy";
      desc.textContent = "正在后台创建独立 Python venv 并下载 YOLOv8n 模型...";
      btnInstall.disabled = true;
      logEl.hidden = false;
      logEl.textContent = (ai.install_log || []).join("\n");
      scheduleAiPoll();
    } else if (ai.ready) {
      badge.textContent = "已就绪";
      badge.className = "status-badge ready";
      desc.textContent = ai.running_pid
        ? `YOLOv8n (${ai.model_size_mb} MB) 推理驻留中 · PID ${ai.running_pid}`
        : `YOLOv8n (${ai.model_size_mb} MB) 按需待机 · 当前 0 内存占用`;
      btnInstall.textContent = "重新校验/修复";
      btnInstall.disabled = false;
      logEl.hidden = !(ai.install_error);
      if (ai.install_error) logEl.textContent = ai.install_error;
      stopAiPoll();
    } else {
      badge.textContent = "未安装";
      badge.className = "status-badge";
      desc.textContent = "需先安装独立 AI 推理环境 (onnxruntime + yolov8n.onnx，约 150MB 空间)";
      btnInstall.textContent = "一键安装 AI 引擎与模型";
      btnInstall.disabled = false;
      if (ai.install_error || (ai.install_log && ai.install_log.length)) {
        logEl.hidden = false;
        logEl.textContent = [...(ai.install_log || []), ai.install_error ? `错误: ${ai.install_error}` : ""].filter(Boolean).join("\n");
      } else {
        logEl.hidden = true;
      }
      stopAiPoll();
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
    const logEl = $("rtspInstallLog");

    if (rtsp.installing) {
      badge.textContent = "安装中...";
      badge.className = "status-badge busy";
      desc.textContent = `正在下载 MediaMTX ${rtsp.version || ""}...`;
      btnInstall.disabled = true;
      btnRestart.hidden = true;
      logEl.hidden = false;
      logEl.textContent = (rtsp.install_log || []).join("\n");
      scheduleRtspPoll();
    } else if (rtsp.installed) {
      badge.textContent = rtsp.running ? "运行中" : "已安装(未启用)";
      badge.className = rtsp.running ? "status-badge ready" : "status-badge";
      desc.textContent = rtsp.last_error
        ? `异常: ${rtsp.last_error}`
        : `MediaMTX ${rtsp.version} · 端口 ${rtsp.port} · 按需转码零空闲占用`;
      btnInstall.textContent = "已安装";
      btnInstall.disabled = true;
      btnRestart.hidden = !rtsp.running;
      logEl.hidden = true;
      stopRtspPoll();
    } else {
      badge.textContent = "未安装";
      badge.className = "status-badge";
      desc.textContent = "需安装轻量化 MediaMTX 二进制 (~15MB) 以提供标准 RTSP 流";
      btnInstall.textContent = "一键安装 MediaMTX";
      btnInstall.disabled = false;
      btnRestart.hidden = true;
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
      card.innerHTML = `
        <div class="row-between small">
          <strong>${s.camera_name} (${s.device})</strong>
          <span class="muted">路径 /${s.path}</span>
        </div>
        <div class="rtsp-url-row">
          <code>${s.url}</code>
          <button class="btn btn-secondary btn-sm copy-rtsp-btn">复制地址</button>
        </div>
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
    window.addEventListener("mouseup", () => {
      state.roiPainting = false;
    });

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

    // Quality Popover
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

    // Settings Section 3: Motion & ROI
    $("rngSensitivity").addEventListener("input", (e) => {
      $("valSensitivity").textContent = e.target.value;
    });
    $("btnRoiAll").addEventListener("click", () => {
      state.roiMaskDraft = new Array(48).fill(1);
      renderRoiGrid();
    });
    $("btnRoiClear").addEventListener("click", () => {
      state.roiMaskDraft = new Array(48).fill(0);
      renderRoiGrid();
    });
    $("btnRoiInvert").addEventListener("click", () => {
      state.roiMaskDraft = state.roiMaskDraft.map((v) => (v ? 0 : 1));
      renderRoiGrid();
    });
    $("btnRoiRefreshBg").addEventListener("click", refreshRoiBackground);
    $("btnSaveMotion").addEventListener("click", async () => {
      try {
        await saveSettingsPatch({
          motion_enabled: $("chkMotionEnabled").checked,
          motion_background_armed: $("chkBgArmed").checked,
          motion_light_suppression: $("chkLightSuppression").checked,
          motion_sensitivity: Number($("rngSensitivity").value || 55),
          motion_cooldown_sec: Number($("numCooldown").value || 10),
          motion_max_clip_sec: Number($("numMaxClip").value || 120),
          motion_roi_mask: [...state.roiMaskDraft],
        });
        drawOverlayCanvas();
        toast("移动侦测与 ROI 区域已保存");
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
        const res = await apiJson("/api/ai/install", { method: "POST", body: "{}" });
        renderAiStatus(res);
        toast(res.message || "已启动 AI 引擎后台安装");
      } catch (err) {
        toast(`启动安装失败: ${err.message}`, "err");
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
          ai_targets: targets.length ? targets : ["person"],
          ai_confidence: Number($("rngAiConfidence").value || 0.45),
          ai_filter_mode: mode,
        });
        toast("AI 识别配置已保存");
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
    });

    // Settings Section 5: RTSP
    $("chkRtspAuth").addEventListener("change", (e) => {
      $("wrapRtspAuthFields").hidden = !e.target.checked;
    });
    $("btnRtspInstall").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/rtsp/install", { method: "POST", body: "{}" });
        renderRtspStatus(res);
        toast(res.message || "已启动 MediaMTX 安装");
      } catch (err) {
        toast(`安装失败: ${err.message}`, "err");
      }
    });
    $("btnRtspRestart").addEventListener("click", async () => {
      try {
        const res = await apiJson("/api/rtsp/restart", { method: "POST", body: "{}" });
        renderRtspStatus(res);
        toast("RTSP 服务已重启");
      } catch (err) {
        toast(`重启失败: ${err.message}`, "err");
      }
    });
    $("btnSaveRtsp").addEventListener("click", async () => {
      try {
        await saveSettingsPatch({
          rtsp_enabled: $("chkRtspEnabled").checked,
          rtsp_port: Number($("numRtspPort").value || 8554),
          rtsp_path_prefix: $("inpRtspPrefix").value.trim() || "usbcam",
          rtsp_auth_enabled: $("chkRtspAuth").checked,
          rtsp_username: $("inpRtspUser").value.trim() || "admin",
          rtsp_password: $("inpRtspPass").value,
        });
        toast("RTSP 推流设置已保存");
        await loadStatus(true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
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
  async function init() {
    syncDrawerState();
    bindEvents();
    await loadStatus(true);
    await scanCameras(true);
    await loadRecentEvents();

    // Hotplug scan every 3 seconds
    setInterval(() => scanCameras(false), 3000);
    // Periodic status refresh every 5 seconds
    setInterval(() => loadStatus(false), 5000);
  }

  init();
})();
