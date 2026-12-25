import {
  $,
  apiJson,
  ensureFreshMediaTicket,
  escapeHtml,
  formatBytes,
  formatClock,
  formatDuration,
  mediaUrl,
  primaryBadgeForItem,
  safeSavePreviewMode,
  setBtnLabel,
  setRecordBusy,
  state,
  thumbUrlForItem,
  toast,
  todayDateStr,
  wsStreamUrl,
} from "./core.js";
import { drawPolygonsOnCanvas } from "./roi.js";
import { loadTimeline } from "./timeline.js";
import { renderFeishuBotStatus, renderNotifyStatus } from "./settings_notify.js";
import { refreshAgentSnippets, renderAgentStatus } from "./settings_agent.js";
import {
  renderAllSettings,
  renderMqttStatus,
  saveSettingsPatch,
  switchSettingSection,
  switchTab,
} from "./settings.js";

export async function loadStatus(syncForms = false) {
  try {
    const data = await apiJson("/api/status");
    state.statusPayload = data;
    $("railVersion").textContent = `v${data.version || "2.6.0"}`;
    if ($("mobileVerBadge")) $("mobileVerBadge").textContent = `v${data.version || "2.6.0"}`;
    $("aboutVersion").textContent = `v${data.version || "2.6.0"}`;
    state.authEnabled = Boolean(data.auth?.enabled);
    state.authSessionMinutes = Number(data.auth?.session_minutes ?? 0);
    if ($("btnQuickLock")) $("btnQuickLock").hidden = !state.authEnabled;
    $("aboutFfmpeg").textContent = data.ffmpeg_exists ? data.ffmpeg_bin : `缺失: ${data.ffmpeg_bin}`;
    $("aboutEncoder").textContent = data.active_encoder?.gpu_name || data.hw_encoder || "libx264";
    $("aboutUser").textContent = data.user?.username || "admin";

    updateRuntimePill(data);
    syncPreviewModeSelector(data);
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
      if (data.mqtt) renderMqttStatus(data.mqtt);
      if (data.agent) renderAgentStatus(data.agent, false);
    }
    return data;
  } catch (err) {
    toast(`获取系统状态失败: ${err.message}`, "err");
    return null;
  }
}

export function updateRuntimePill(statusData) {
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

export function getAudioCapability(statusData) {
  const audio = statusData?.audio || {};
  const st = statusData?.settings || {};
  const list = Array.isArray(audio.alsa_devices)
    ? audio.alsa_devices
    : (Array.isArray(statusData?.rtsp?.alsa_devices) ? statusData.rtsp.alsa_devices : []);
  const accessible = list.filter((d) => d && d.accessible !== false);
  const usb = accessible.filter((d) => Boolean(d.is_usb));
  const hasAny = typeof audio.has_capture_device === "boolean" ? audio.has_capture_device : accessible.length > 0;
  const hasUsb = typeof audio.has_usb_capture_device === "boolean" ? audio.has_usb_capture_device : usb.length > 0;
  const prefRec = String(st.record_audio_device || "auto").trim();
  const prefRtsp = String(st.rtsp_audio_device || "auto").trim();
  const explicitDev = [prefRec, prefRtsp].find((p) => p && p !== "auto" && p !== "none") || "";
  const explicitOnboardOk = Boolean(
    explicitDev && accessible.some((d) => d.id === explicitDev || `plug${d.id}` === explicitDev)
  );
  const monitorAvailable = hasUsb || explicitOnboardOk;
  return { list, accessible, usb, hasAny, hasUsb, explicitDev, monitorAvailable };
}

export function stopLiveAudio() {
  state.liveAudioOn = false;
  if (state.liveAudioAbort) {
    try { state.liveAudioAbort.abort(); } catch (_e) {}
    state.liveAudioAbort = null;
  }
  if (state.liveAudioCtx) {
    const ctx = state.liveAudioCtx;
    state.liveAudioCtx = null;
    try { ctx.close(); } catch (_e) {}
  }
  state.liveAudioNextTime = 0;
  const btn = $("btnQuickAudio");
  if (btn) btn.classList.remove("active");
}

export async function startLiveAudio() {
  const cap = getAudioCapability(state.statusPayload);
  if (!cap.monitorAvailable) {
    toast(cap.hasAny ? "未检测到 USB 麦克风，可在设置中手动指定板载模拟口" : "未检测到可用麦克风或音频采集设备", "warn");
    return;
  }
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) {
    toast("当前浏览器不支持实时音频监听", "err");
    return;
  }
  stopLiveAudio();
  const st = state.statusPayload?.settings || {};
  const pref = String(st.record_audio_device || st.rtsp_audio_device || "auto").trim() || "auto";
  const ctrl = new AbortController();
  state.liveAudioAbort = ctrl;
  state.liveAudioOn = true;
  const btn = $("btnQuickAudio");
  if (btn) btn.classList.add("active");

  let ctx;
  try {
    ctx = new AudioCtx({ sampleRate: 16000 });
    state.liveAudioCtx = ctx;
    if (ctx.state === "suspended") await ctx.resume();
    await ensureFreshMediaTicket();
    const res = await fetch(mediaUrl(`/api/audio/stream?device=${encodeURIComponent(pref)}`), {
      signal: ctrl.signal,
      cache: "no-store",
    });
    if (!res.ok || !res.body) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.error || `HTTP ${res.status}`);
    }
    const rate = Number(res.headers.get("X-Audio-Rate") || 16000) || 16000;
    const reader = res.body.getReader();
    let leftover = new Uint8Array(0);
    state.liveAudioNextTime = ctx.currentTime + 0.08;
    if (!cap.hasUsb) {
      toast("未检测到 USB 麦克风，正在监听主板模拟输入口");
    }
    while (state.liveAudioOn && state.liveAudioAbort === ctrl) {
      const { value, done } = await reader.read();
      if (done) break;
      if (!value || !value.length) continue;
      const merged = new Uint8Array(leftover.length + value.length);
      merged.set(leftover, 0);
      merged.set(value, leftover.length);
      const sampleCount = Math.floor(merged.length / 2);
      const usedBytes = sampleCount * 2;
      leftover = merged.slice(usedBytes);
      if (sampleCount === 0) continue;
      const view = new DataView(merged.buffer, merged.byteOffset, usedBytes);
      const buf = ctx.createBuffer(1, sampleCount, rate);
      const chData = buf.getChannelData(0);
      for (let i = 0; i < sampleCount; i++) {
        chData[i] = view.getInt16(i * 2, true) / 32768;
      }
      const srcNode = ctx.createBufferSource();
      srcNode.buffer = buf;
      srcNode.connect(ctx.destination);
      const startAt = Math.max(ctx.currentTime + 0.02, state.liveAudioNextTime);
      srcNode.start(startAt);
      state.liveAudioNextTime = startAt + buf.duration;
    }
  } catch (err) {
    if (err?.name !== "AbortError") {
      toast(`声音监听已停止: ${err?.message || "连接失败"}`, "err");
    }
  } finally {
    if (state.liveAudioAbort === ctrl) stopLiveAudio();
  }
}

export function isH264PreviewMode(mode = state.previewMode) {
  return mode === "mse" || mode === "webrtc";
}

export function isGo2rtcProxyAvailable(statusData = state.statusPayload) {
  return Boolean(statusData?.rtsp?.proxy_enabled);
}

export function syncLiveVideoAudioBtn() {
  const btnAudio = $("btnQuickAudio");
  const vid = $("liveVideo");
  if (!btnAudio || !vid) return;
  btnAudio.disabled = false;
  btnAudio.classList.toggle("active", !vid.muted);
  btnAudio.title = vid.muted ? "开启预览声音" : "静音预览声音";
}

export function stopH264Preview(restoreCanvas = true) {
  state.h264PreviewToken = (state.h264PreviewToken || 0) + 1;
  if (state.h264WatchdogTimer) {
    clearTimeout(state.h264WatchdogTimer);
    state.h264WatchdogTimer = null;
  }
  if (state.webrtcPc) {
    const pc = state.webrtcPc;
    state.webrtcPc = null;
    try { pc.close(); } catch (_e) {}
  }
  const vid = $("liveVideo");
  if (vid) {
    try { vid.pause(); } catch (_e) {}
    vid.onloadedmetadata = null;
    vid.onplaying = null;
    vid.onerror = null;
    if (vid.srcObject) {
      vid.srcObject = null;
    }
    if (vid.getAttribute("src")) {
      vid.removeAttribute("src");
      try { vid.load(); } catch (_e) {}
    }
    vid.hidden = true;
  }
  const canvas = $("liveCanvas");
  if (restoreCanvas && canvas) {
    canvas.hidden = false;
  }
}

export function sendWsPreviewOpts() {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    try {
      state.ws.send(JSON.stringify({
        type: "preview_opts",
        eco: state.previewMode === "eco",
        mute_frames: isH264PreviewMode(state.previewMode),
      }));
    } catch (_e) {}
  }
}

export function syncPreviewModeSelector(statusData = state.statusPayload) {
  const sel = $("selPreviewMode");
  if (!sel) return;
  const proxyOk = isGo2rtcProxyAvailable(statusData);
  const mseOpt = sel.querySelector('option[value="mse"]');
  const rtcOpt = sel.querySelector('option[value="webrtc"]');
  if (mseOpt) {
    mseOpt.disabled = !proxyOk;
    mseOpt.textContent = proxyOk ? "H.264 省流 (MSE)" : "H.264 省流 (MSE)（需开启推流）";
  }
  if (rtcOpt) {
    rtcOpt.disabled = !proxyOk;
    rtcOpt.textContent = proxyOk ? "H.264 低延迟 (WebRTC)" : "H.264 低延迟 (WebRTC)（需开启推流）";
  }
  if (isH264PreviewMode(state.previewMode) && statusData?.rtsp && !proxyOk) {
    applyPreviewMode("mjpeg", { persist: false, silent: true });
    toast("go2rtc 推流未运行，已回退到标准 MJPEG 预览", "warn");
  } else {
    sel.value = state.previewMode;
  }
}

function showLiveVideoElement(vid) {
  const canvas = $("liveCanvas");
  if (canvas) canvas.hidden = true;
  if (vid) vid.hidden = false;
}

function handleH264Failure(token, message) {
  if (state.h264PreviewToken !== token) return;
  toast(`${message}，已回退到 MJPEG 预览`, "warn");
  applyPreviewMode("mjpeg", { persist: false, silent: true });
}

export async function startMsePreview() {
  if (!state.selectedDevice || state.paused || state.activeTab !== "live") return;
  stopLiveAudio();
  stopH264Preview(false);
  const vid = $("liveVideo");
  if (!vid) return;
  const token = state.h264PreviewToken;
  showLiveVideoElement(vid);
  sendWsPreviewOpts();
  syncLiveVideoAudioBtn();

  await ensureFreshMediaTicket();
  if (state.h264PreviewToken !== token || state.paused || state.activeTab !== "live") return;

  const src = mediaUrl(`/api/rtsp/mse?device=${encodeURIComponent(state.selectedDevice)}`);
  vid.onloadedmetadata = () => {
    if (state.h264PreviewToken !== token) return;
    if (vid.videoWidth > 0 && vid.videoHeight > 0) {
      state.actualFrameWidth = vid.videoWidth;
      state.actualFrameHeight = vid.videoHeight;
      syncOverlayCanvasSize();
      updateQualityHudText();
    }
  };
  vid.onplaying = () => {
    if (state.h264PreviewToken !== token) return;
    if (state.h264WatchdogTimer) {
      clearTimeout(state.h264WatchdogTimer);
      state.h264WatchdogTimer = null;
    }
  };
  vid.onerror = () => {
    handleH264Failure(token, "H.264 (MSE) 流播放失败");
  };
  state.h264WatchdogTimer = setTimeout(() => {
    if (state.h264PreviewToken === token && vid.readyState < 2) {
      handleH264Failure(token, "H.264 (MSE) 首帧超时");
    }
  }, 10000);
  vid.src = src;
  vid.play().catch((err) => {
    if (err?.name === "AbortError" || err?.name === "NotAllowedError") return;
    handleH264Failure(token, "H.264 (MSE) 启动失败");
  });
}

export async function startWebrtcPreview() {
  if (!state.selectedDevice || state.paused || state.activeTab !== "live") return;
  if (!window.RTCPeerConnection) {
    toast("当前浏览器不支持 WebRTC，已回退到 MJPEG 预览", "warn");
    applyPreviewMode("mjpeg", { persist: false, silent: true });
    return;
  }
  stopLiveAudio();
  stopH264Preview(false);
  const vid = $("liveVideo");
  if (!vid) return;
  const token = state.h264PreviewToken;
  showLiveVideoElement(vid);
  sendWsPreviewOpts();
  syncLiveVideoAudioBtn();

  let pc;
  try {
    pc = new RTCPeerConnection({ iceServers: [] });
    state.webrtcPc = pc;
    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });

    pc.ontrack = (ev) => {
      if (state.h264PreviewToken !== token) return;
      if (ev.streams && ev.streams[0]) {
        vid.srcObject = ev.streams[0];
      } else {
        const ms = vid.srcObject instanceof MediaStream ? vid.srcObject : new MediaStream();
        ms.addTrack(ev.track);
        vid.srcObject = ms;
      }
      vid.play().catch(() => {});
    };
    pc.onconnectionstatechange = () => {
      if (state.h264PreviewToken !== token) return;
      if (pc.connectionState === "failed") {
        handleH264Failure(token, "WebRTC 连接失败");
      }
    };
    vid.onloadedmetadata = () => {
      if (state.h264PreviewToken !== token) return;
      if (vid.videoWidth > 0 && vid.videoHeight > 0) {
        state.actualFrameWidth = vid.videoWidth;
        state.actualFrameHeight = vid.videoHeight;
        syncOverlayCanvasSize();
        updateQualityHudText();
      }
    };
    vid.onplaying = () => {
      if (state.h264PreviewToken !== token) return;
      if (state.h264WatchdogTimer) {
        clearTimeout(state.h264WatchdogTimer);
        state.h264WatchdogTimer = null;
      }
    };

    state.h264WatchdogTimer = setTimeout(() => {
      if (state.h264PreviewToken === token && vid.readyState < 2) {
        handleH264Failure(token, "WebRTC 首帧超时（外网未映射 8555 端口时可改用 MSE 或省流 MJPEG）");
      }
    }, 9000);

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await new Promise((resolve) => {
      if (pc.iceGatheringState === "complete") {
        resolve();
        return;
      }
      const timer = setTimeout(resolve, 1800);
      pc.onicegatheringstatechange = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timer);
          resolve();
        }
      };
    });
    if (state.h264PreviewToken !== token || state.webrtcPc !== pc) return;

    const sdpOffer = pc.localDescription?.sdp || offer.sdp || "";
    const res = await apiJson(`/api/rtsp/webrtc?device=${encodeURIComponent(state.selectedDevice)}`, {
      method: "POST",
      body: JSON.stringify({ sdp: sdpOffer }),
    });
    if (state.h264PreviewToken !== token || state.webrtcPc !== pc) return;
    if (!res?.sdp) throw new Error("未收到 WebRTC Answer SDP");
    await pc.setRemoteDescription({ type: "answer", sdp: res.sdp });
  } catch (err) {
    handleH264Failure(token, `WebRTC 协商失败: ${err?.message || "连接异常"}`);
  }
}

export function resumeH264PreviewIfNeeded() {
  if (document.hidden || state.paused || state.activeTab !== "live" || !state.selectedDevice) return;
  if (!isH264PreviewMode(state.previewMode)) return;
  if (!isGo2rtcProxyAvailable(state.statusPayload)) return;
  if (state.previewMode === "mse") startMsePreview();
  else if (state.previewMode === "webrtc") startWebrtcPreview();
}

export function applyPreviewMode(mode, { persist = true, silent = false } = {}) {
  const clean = ["mjpeg", "eco", "mse", "webrtc"].includes(mode) ? mode : "mjpeg";
  if (isH264PreviewMode(clean) && !isGo2rtcProxyAvailable(state.statusPayload)) {
    toast("请先在「系统设置 → RTSP 推流」安装并启动 go2rtc", "warn");
    const sel = $("selPreviewMode");
    if (sel) sel.value = state.previewMode;
    return;
  }
  if (persist) safeSavePreviewMode(clean);
  else state.previewMode = clean;

  const sel = $("selPreviewMode");
  if (sel) sel.value = clean;
  updateQualityHudText();

  if (clean === "mse") {
    startMsePreview();
    if (!silent) toast("已切换至 H.264 省流 (MSE) 预览");
  } else if (clean === "webrtc") {
    startWebrtcPreview();
    if (!silent) toast("已切换至 H.264 低延迟 (WebRTC) 预览");
  } else {
    stopH264Preview(true);
    syncOverlayCanvasSize();
    sendWsPreviewOpts();
    updateLiveDockFromSettings(state.statusPayload);
    if (!silent) toast(clean === "eco" ? "已切换至省流 MJPEG 预览（不影响后台高清录像）" : "已切换至标准 MJPEG 预览");
  }
}

export function toggleLiveAudio() {
  if (isH264PreviewMode(state.previewMode)) {
    const vid = $("liveVideo");
    if (!vid) return;
    vid.muted = !vid.muted;
    if (!vid.muted) vid.play().catch(() => {});
    syncLiveVideoAudioBtn();
    return;
  }
  if (state.liveAudioOn) {
    stopLiveAudio();
    return;
  }
  startLiveAudio();
}

export function updateLiveDockFromSettings(statusData) {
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

  const btnAudio = $("btnQuickAudio");
  if (btnAudio) {
    if (isH264PreviewMode(state.previewMode)) {
      syncLiveVideoAudioBtn();
      return;
    }
    const cap = getAudioCapability(statusData);
    btnAudio.disabled = !cap.monitorAvailable;
    if (!cap.monitorAvailable) {
      btnAudio.title = cap.hasAny
        ? "未检测到 USB 麦克风（若已接 3.5mm 麦，请在设置中手动指定板载模拟口）"
        : "未检测到可用麦克风或音频采集设备";
      if (state.liveAudioOn) stopLiveAudio();
    } else if (!cap.hasUsb) {
      btnAudio.title = state.liveAudioOn ? "关闭实时声音监听" : `开启实时声音监听（手动指定 ${cap.explicitDev}）`;
    } else {
      btnAudio.title = state.liveAudioOn ? "关闭实时声音监听" : "开启实时声音监听";
    }
    btnAudio.classList.toggle("active", Boolean(state.liveAudioOn && cap.monitorAvailable));
  }
}

export function resolvePreferredProfileForCam(cam) {
  const rec = cam?.recommended || { format: "mjpeg", width: 1280, height: 720, fps: 30 };
  if (!cam) {
    return {
      format: rec.format || "mjpeg",
      width: Number(rec.width || 1280),
      height: Number(rec.height || 720),
      fps: Number(rec.fps || 30),
    };
  }
  const pref = state.statusPayload?.settings || {};
  const camKey = cam.id || cam.device;
  const camProf = (pref.camera_profiles && (pref.camera_profiles[camKey] || pref.camera_profiles[cam.device])) || null;
  if (camProf && camProf.preferred_width && camProf.preferred_height) {
    return {
      format: camProf.preferred_format || rec.format || "mjpeg",
      width: Number(camProf.preferred_width || rec.width || 1280),
      height: Number(camProf.preferred_height || rec.height || 720),
      fps: Number(camProf.preferred_fps || rec.fps || 30),
    };
  }
  if (pref.preferred_device === cam.device && pref.preferred_format) {
    return {
      format: pref.preferred_format,
      width: Number(pref.preferred_width || rec.width || 1280),
      height: Number(pref.preferred_height || rec.height || 720),
      fps: Number(pref.preferred_fps || rec.fps || 30),
    };
  }
  return {
    format: rec.format || "mjpeg",
    width: Number(rec.width || 1280),
    height: Number(rec.height || 720),
    fps: Number(rec.fps || 30),
  };
}

export function syncGridToggleUi() {
  const wrap = $("gridModeWrap");
  if (wrap) wrap.hidden = (state.cameras || []).length < 2;
  const b1 = $("btnLayout1x1");
  const b2 = $("btnLayout2x2");
  if (b1) {
    b1.classList.toggle("active", !state.gridMode);
    b1.setAttribute("aria-pressed", state.gridMode ? "false" : "true");
  }
  if (b2) {
    b2.classList.toggle("active", Boolean(state.gridMode));
    b2.setAttribute("aria-pressed", state.gridMode ? "true" : "false");
  }
}

function closeGridTileWs(tile) {
  if (!tile) return;
  if (tile.reconnectTimer) {
    clearTimeout(tile.reconnectTimer);
    tile.reconnectTimer = null;
  }
  if (tile.heartbeatTimer) {
    clearInterval(tile.heartbeatTimer);
    tile.heartbeatTimer = null;
  }
  tile.pendingBlob = null;
  if (tile.ws) {
    const old = tile.ws;
    tile.ws = null;
    try { old.close(); } catch (_e) {}
  }
}

export function stopGridStreams(clearDom = false) {
  for (const tile of state.gridTiles.values()) {
    closeGridTileWs(tile);
  }
  if (clearDom) {
    state.gridTiles.clear();
    const vp = $("gridViewport");
    if (vp) vp.innerHTML = "";
  }
}

export function sendGridVisibility(isHidden) {
  const payload = JSON.stringify({ type: "visibility", hidden: Boolean(isHidden) });
  for (const tile of state.gridTiles.values()) {
    if (tile.ws && tile.ws.readyState === WebSocket.OPEN) {
      try { tile.ws.send(payload); } catch (_e) {}
    }
  }
}

async function renderGridTileFrame(tile) {
  if (!tile || !tile.pendingBlob) {
    if (tile) tile.drawing = false;
    return;
  }
  tile.drawing = true;
  const blob = tile.pendingBlob;
  tile.pendingBlob = null;
  const canvas = tile.canvas;
  const ctx = canvas?.getContext("2d");
  if (canvas && ctx) {
    try {
      if (window.createImageBitmap) {
        const bmp = await createImageBitmap(blob);
        if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
          canvas.width = bmp.width;
          canvas.height = bmp.height;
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
    } catch (_e) {}
  }
  if (tile.pendingBlob && state.gridTiles.get(tile.device) === tile) {
    requestAnimationFrame(() => renderGridTileFrame(tile));
  } else {
    tile.drawing = false;
  }
}

function updateGridTileBadge(tile, text, modifier = "") {
  if (!tile?.badgeEl) return;
  tile.badgeEl.textContent = text;
  tile.badgeEl.className = modifier ? `grid-tile-badge ${modifier}` : "grid-tile-badge";
}

function connectGridTileWs(tile) {
  closeGridTileWs(tile);
  if (!state.gridMode || state.paused || state.activeTab !== "live" || !state.authUnlocked) return;
  const cam = state.cameras.find((c) => c.device === tile.device);
  if (!cam) return;
  const prof = resolvePreferredProfileForCam(cam);
  updateGridTileBadge(tile, "连接中");
  const url = wsStreamUrl({
    device: cam.device,
    format: prof.format,
    width: prof.width,
    height: prof.height,
    fps: prof.fps,
    eco: "1",
    mute_frames: "0",
    debug_motion: "0",
    debug_ai: "0",
  });
  const ws = new WebSocket(url);
  ws.binaryType = "blob";
  tile.ws = ws;

  ws.onopen = () => {
    if (tile.ws !== ws) return;
    updateGridTileBadge(tile, "省流实时", "is-live");
    if (document.visibilityState === "hidden") {
      try { ws.send(JSON.stringify({ type: "visibility", hidden: true })); } catch (_e) {}
    }
    tile.heartbeatTimer = setInterval(() => {
      if (tile.ws === ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: "ping" })); } catch (_e) {}
      }
    }, 15000);
  };

  ws.onmessage = (ev) => {
    if (tile.ws !== ws) return;
    if (typeof ev.data === "string") {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state" && msg.data) {
          const sess = msg.data;
          if (sess.recording?.active || sess.manual_recording) {
            updateGridTileBadge(tile, "REC", "is-rec");
          } else if (sess.running) {
            const fpsVal = sess.current_fps ? `${sess.current_fps}fps` : "省流";
            updateGridTileBadge(tile, `实时 · ${fpsVal}`, "is-live");
          }
        } else if (msg.type === "motion" && msg.data) {
          const m = msg.data;
          if (m.triggered && !m.debug_only && !state.statusPayload?.settings?.ai_enabled) {
            const camTitle = cam.name || cam.device.replace("/dev/", "");
            maybeFireBrowserNotification(
              `监控告警 · ${camTitle}`,
              `检测到画面移动（变化占比 ${m.changed_ratio || 0}%）`
            );
          }
        } else if (msg.type === "ai_detections" && msg.data && state.statusPayload?.settings?.ai_enabled) {
          const validDets = (msg.data.detections || []).filter((d) => !d.outside_roi);
          if (validDets.length > 0) {
            const camTitle = cam.name || cam.device.replace("/dev/", "");
            const summary = validDets
              .slice(0, 3)
              .map((d) => `${d.label || d.tag} ${Math.round((d.score || 0) * 100)}%`)
              .join("、");
            maybeFireBrowserNotification(`AI 识别告警 · ${camTitle}`, `检测到目标：${summary}`);
          }
        }
      } catch (_e) {}
    } else {
      tile.pendingBlob = ev.data;
      if (!tile.drawing) renderGridTileFrame(tile);
    }
  };

  ws.onerror = () => {};
  ws.onclose = () => {
    if (tile.heartbeatTimer) {
      clearInterval(tile.heartbeatTimer);
      tile.heartbeatTimer = null;
    }
    if (tile.ws === ws) {
      tile.ws = null;
      if (
        state.gridMode &&
        !state.paused &&
        state.activeTab === "live" &&
        state.authUnlocked &&
        state.gridTiles.get(tile.device) === tile
      ) {
        updateGridTileBadge(tile, "重连中");
        tile.reconnectTimer = setTimeout(() => connectGridTileWs(tile), 2000);
      }
    }
  };
}

export async function syncGridStreams(forceReconnect = false) {
  const vp = $("gridViewport");
  if (!vp || !state.gridMode) return;
  await ensureFreshMediaTicket();
  if (!state.gridMode) return;

  const targetCams = (state.cameras || []).slice(0, 4);
  const keepDevices = new Set(targetCams.map((c) => c.device));

  for (const [dev, tile] of Array.from(state.gridTiles.entries())) {
    if (!keepDevices.has(dev)) {
      closeGridTileWs(tile);
      tile.el?.remove();
      state.gridTiles.delete(dev);
    }
  }

  targetCams.forEach((cam) => {
    const shortDev = cam.device.replace("/dev/", "");
    const titleText = `${cam.name || shortDev} (${shortDev})`;
    let tile = state.gridTiles.get(cam.device);
    if (!tile) {
      const el = document.createElement("div");
      el.className = "grid-tile";
      el.tabIndex = 0;
      el.setAttribute("role", "button");
      el.dataset.device = cam.device;
      el.title = `点击进入「${cam.name || shortDev}」单路高清主控视图`;

      const canvas = document.createElement("canvas");
      canvas.className = "grid-tile-canvas";
      canvas.width = 640;
      canvas.height = 360;

      const hud = document.createElement("div");
      hud.className = "grid-tile-hud";
      const titleEl = document.createElement("span");
      titleEl.className = "grid-tile-title";
      titleEl.textContent = titleText;
      const badgeEl = document.createElement("span");
      badgeEl.className = "grid-tile-badge";
      badgeEl.textContent = "待连接";
      hud.appendChild(titleEl);
      hud.appendChild(badgeEl);

      el.appendChild(canvas);
      el.appendChild(hud);
      const enterSingle = () => {
        setGridMode(false, { connect: false });
        selectCamera(cam.device, true);
      };
      el.addEventListener("click", enterSingle);
      el.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          enterSingle();
        }
      });

      tile = {
        device: cam.device,
        el,
        canvas,
        titleEl,
        badgeEl,
        ws: null,
        heartbeatTimer: null,
        reconnectTimer: null,
        pendingBlob: null,
        drawing: false,
      };
      state.gridTiles.set(cam.device, tile);
    } else {
      tile.titleEl.textContent = titleText;
      tile.el.title = `点击进入「${cam.name || shortDev}」单路高清主控视图`;
    }
    vp.appendChild(tile.el);
    const isConnected = tile.ws && (tile.ws.readyState === WebSocket.OPEN || tile.ws.readyState === WebSocket.CONNECTING);
    if (forceReconnect || (!isConnected && !tile.reconnectTimer)) {
      if (!state.paused && state.activeTab === "live" && state.authUnlocked) {
        connectGridTileWs(tile);
      }
    }
  });
}

export function setGridMode(enabled, { connect = true } = {}) {
  const next = Boolean(enabled) && (state.cameras || []).length >= 2;
  state.gridMode = next;
  syncGridToggleUi();

  if (next) {
    if (state.mobileFsActive) exitMobileLandscapeFs();
    stopLiveAudio();
    stopH264Preview(true);
    disconnectWs();
    if ($("popoverQuality")) $("popoverQuality").hidden = true;
    if ($("popoverDebug")) $("popoverDebug").hidden = true;
    if ($("hudDebugBar")) $("hudDebugBar").hidden = true;
    if ($("motionChartCard")) $("motionChartCard").hidden = true;
    if ($("imageCtrlPanel")) $("imageCtrlPanel").hidden = true;
    if ($("ptzPanel")) $("ptzPanel").hidden = true;

    if (state.paused) {
      setPaused(false);
      return;
    }
    $("emptyState").hidden = true;
    $("liveViewport").hidden = true;
    $("hudDock").hidden = true;
    if ($("gridViewport")) $("gridViewport").hidden = false;
    if (connect && state.activeTab === "live" && state.authUnlocked) {
      syncGridStreams(true);
    }
  } else {
    stopGridStreams(true);
    if ($("gridViewport")) $("gridViewport").hidden = true;
    if ((state.cameras || []).length === 0) {
      $("emptyState").hidden = false;
      $("liveViewport").hidden = true;
      $("hudDock").hidden = true;
    } else {
      $("emptyState").hidden = true;
      $("liveViewport").hidden = false;
      $("hudDock").hidden = false;
      renderDebugHud();
      if (state.showMotionChart && $("motionChartCard")) $("motionChartCard").hidden = false;
      if (connect && !state.paused && state.activeTab === "live" && state.authUnlocked) {
        connectWs();
        resumeH264PreviewIfNeeded();
      }
    }
  }
}

export async function scanCameras(force = false) {
  try {
    const data = await apiJson(`/api/cameras?force=${force ? 1 : 0}`);
    const prevFp = state.fingerprint;
    state.cameras = data.cameras || [];
    state.fingerprint = data.fingerprint || "";

    const exitedGrid = state.cameras.length < 2 && state.gridMode;
    if (exitedGrid) {
      state.gridMode = false;
      stopGridStreams(true);
    }
    syncGridToggleUi();
    renderCameraSelectors(force);
    if (state.lastAgentData) refreshAgentSnippets();
    if (state.cameras.length === 0) {
      $("emptyState").hidden = false;
      $("liveViewport").hidden = true;
      if ($("gridViewport")) $("gridViewport").hidden = true;
      $("hudDock").hidden = true;
      if ($("btnRenameCamera")) $("btnRenameCamera").disabled = true;
      if ($("popoverDebug")) $("popoverDebug").hidden = true;
      if ($("hudDebugBar")) $("hudDebugBar").hidden = true;
      if ($("motionChartCard")) $("motionChartCard").hidden = true;
      syncPtzUiForCamera(null);
      stopLiveAudio();
      stopH264Preview(true);
      stopGridStreams(true);
      disconnectWs();
    } else {
      $("emptyState").hidden = true;
      if ($("btnRenameCamera")) $("btnRenameCamera").disabled = false;
      const stillExists = state.cameras.some((c) => c.device === state.selectedDevice);
      if (state.gridMode) {
        $("liveViewport").hidden = !state.paused;
        if ($("gridViewport")) $("gridViewport").hidden = state.paused;
        $("hudDock").hidden = true;
        if (!stillExists) {
          const pref = state.statusPayload?.settings?.preferred_device;
          const picked = state.cameras.find((c) => c.device === pref) || state.cameras[0];
          selectCamera(picked.device, false);
        }
        if (!state.paused && state.activeTab === "live" && state.authUnlocked) {
          syncGridStreams(Boolean(force && prevFp !== state.fingerprint));
        }
      } else {
        if ($("gridViewport")) $("gridViewport").hidden = true;
        $("liveViewport").hidden = false;
        $("hudDock").hidden = false;
        if (exitedGrid) {
          renderDebugHud();
          if (state.showMotionChart && $("motionChartCard")) $("motionChartCard").hidden = false;
        }
        if (!stillExists) {
          const pref = state.statusPayload?.settings?.preferred_device;
          const picked = state.cameras.find((c) => c.device === pref) || state.cameras[0];
          selectCamera(picked.device, true);
        } else {
          const curCam = currentCameraObj();
          if (curCam && $("fsCamName")) $("fsCamName").textContent = curCam.name || "USB 摄像头";
          syncPtzUiForCamera(curCam);
          if (
            (exitedGrid || (force && prevFp !== state.fingerprint)) &&
            !state.paused &&
            state.activeTab === "live" &&
            state.authUnlocked
          ) {
            connectWs();
            if (exitedGrid) resumeH264PreviewIfNeeded();
          }
        }
      }
    }
  } catch (err) {
    if (force) toast(`扫描设备失败: ${err.message}`, "err");
  }
}

export function renderCameraSelectors(force = false) {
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

export function currentCameraObj() {
  return state.cameras.find((c) => c.device === state.selectedDevice) || null;
}

export function selectCamera(device, autoConnect = true) {
  if (state.selectedDevice !== device) {
    clearPendingImageControls();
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
    if (isH264PreviewMode(state.previewMode) && isGo2rtcProxyAvailable(state.statusPayload)) {
      resumeH264PreviewIfNeeded();
    } else {
      stopH264Preview(true);
    }
  }
  const imgPanel = $("imageCtrlPanel");
  if (imgPanel && !imgPanel.hidden) {
    loadImageControls(device);
  }
}

let _imgCtrlTimer = null;
let _imgCtrlPending = { device: "", values: {} };
let _imgCtrlReqSeq = 0;

export function clearPendingImageControls() {
  if (_imgCtrlTimer) {
    clearTimeout(_imgCtrlTimer);
    _imgCtrlTimer = null;
  }
  _imgCtrlPending = { device: "", values: {} };
  _imgCtrlReqSeq += 1;
}

export function renderImageControlsPanel(data) {
  const list = $("imgCtrlList");
  if (!list) return;
  const presets = data?.image_presets || {};
  document.querySelectorAll("[data-img-preset]").forEach((btn) => {
    const p = btn.dataset.imgPreset;
    const saved = Boolean(presets[p] && Object.keys(presets[p]).length > 0);
    btn.classList.toggle("has-preset", saved);
    btn.title = saved ? `应用已保存的「${btn.textContent}」预设` : "尚未保存此预设";
  });
  const autoChk = $("chkImageAutoEnabled");
  if (autoChk) autoChk.checked = Boolean(data?.image_auto_enabled);
  if ($("wrapImageAutoTimes")) $("wrapImageAutoTimes").hidden = !Boolean(data?.image_auto_enabled);
  if ($("inpImageDayStart") && data?.image_day_start) $("inpImageDayStart").value = data.image_day_start;
  if ($("inpImageNightStart") && data?.image_night_start) $("inpImageNightStart").value = data.image_night_start;

  list.innerHTML = "";
  const controls = Array.isArray(data?.controls) ? data.controls : [];
  if (controls.length === 0) {
    const empty = document.createElement("div");
    empty.className = "muted small";
    empty.textContent = "当前摄像头未开放可调节的 UVC 成像控制项";
    list.appendChild(empty);
    return;
  }

  controls.forEach((ctrl) => {
    const row = document.createElement("div");
    row.className = "imgctrl-row";
    const head = document.createElement("div");
    head.className = "imgctrl-row-head";
    const label = document.createElement("span");
    label.textContent = ctrl.label || ctrl.key;
    head.appendChild(label);

    if (ctrl.kind === "bool") {
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = Number(ctrl.value || 0) !== 0;
      chk.dataset.ctrlKey = ctrl.key;
      chk.addEventListener("change", () => {
        queueImageControlChange(ctrl.key, chk.checked ? 1 : 0, true);
      });
      head.appendChild(chk);
      row.appendChild(head);
    } else if (ctrl.kind === "menu" && Array.isArray(ctrl.options) && ctrl.options.length > 0) {
      const sel = document.createElement("select");
      sel.className = "select-compact";
      sel.dataset.ctrlKey = ctrl.key;
      ctrl.options.forEach((opt) => {
        const o = document.createElement("option");
        o.value = String(opt.value);
        o.textContent = opt.label;
        sel.appendChild(o);
      });
      sel.value = String(ctrl.value ?? ctrl.default ?? ctrl.options[0].value);
      sel.addEventListener("change", () => {
        queueImageControlChange(ctrl.key, Number(sel.value), true);
      });
      head.appendChild(sel);
      row.appendChild(head);
    } else {
      const valEl = document.createElement("strong");
      valEl.textContent = ctrl.value === null || ctrl.value === undefined ? "-" : String(ctrl.value);
      head.appendChild(valEl);
      row.appendChild(head);
      const rng = document.createElement("input");
      rng.type = "range";
      rng.min = String(ctrl.min);
      rng.max = String(ctrl.max);
      rng.step = String(ctrl.step || 1);
      rng.value = String(ctrl.value ?? ctrl.default ?? ctrl.min);
      rng.dataset.ctrlKey = ctrl.key;
      rng.addEventListener("input", () => {
        valEl.textContent = rng.value;
        queueImageControlChange(ctrl.key, Number(rng.value), false);
      });
      row.appendChild(rng);
    }
    list.appendChild(row);
  });
}

function queueImageControlChange(key, value, immediate = false) {
  const targetDevice = state.selectedDevice;
  if (!targetDevice) return;
  if (_imgCtrlPending.device !== targetDevice) {
    clearPendingImageControls();
    _imgCtrlPending.device = targetDevice;
  }
  _imgCtrlPending.values[key] = value;
  if (_imgCtrlTimer) clearTimeout(_imgCtrlTimer);
  _imgCtrlTimer = setTimeout(async () => {
    const reqDevice = _imgCtrlPending.device;
    const batch = { ..._imgCtrlPending.values };
    _imgCtrlPending = { device: "", values: {} };
    _imgCtrlTimer = null;
    if (!reqDevice || reqDevice !== state.selectedDevice || Object.keys(batch).length === 0) return;
    const reqId = ++_imgCtrlReqSeq;
    try {
      const res = await apiJson("/api/camera/controls", {
        method: "POST",
        body: JSON.stringify({ device: reqDevice, action: "set", values: batch }),
      });
      if (reqId !== _imgCtrlReqSeq || reqDevice !== state.selectedDevice) return;
      const errKeys = Object.keys(res.errors || {});
      if (errKeys.length > 0) {
        toast(`部分参数未生效（请先关闭对应自动模式）: ${errKeys.join(", ")}`, "warn");
      }
      if (immediate) renderImageControlsPanel(res);
    } catch (err) {
      if (reqId !== _imgCtrlReqSeq || reqDevice !== state.selectedDevice) return;
      toast(`调校失败: ${err.message}`, "err");
    }
  }, immediate ? 20 : 120);
}

export async function loadImageControls(device = state.selectedDevice) {
  if (!device) return;
  const reqId = ++_imgCtrlReqSeq;
  const list = $("imgCtrlList");
  if (list && !list.children.length) {
    list.textContent = "读取硬件参数中...";
  }
  try {
    const data = await apiJson(`/api/camera/controls?device=${encodeURIComponent(device)}`);
    if (reqId !== _imgCtrlReqSeq || device !== state.selectedDevice) return;
    renderImageControlsPanel(data);
  } catch (err) {
    if (reqId !== _imgCtrlReqSeq || device !== state.selectedDevice) return;
    if (list) list.textContent = `读取失败: ${err.message}`;
  }
}

export async function runImageControlAction(action, extra = {}) {
  const reqDevice = state.selectedDevice;
  if (!reqDevice) return;
  clearPendingImageControls();
  const reqId = _imgCtrlReqSeq;
  try {
    const res = await apiJson("/api/camera/controls", {
      method: "POST",
      body: JSON.stringify({ device: reqDevice, action, ...extra }),
    });
    if (reqId !== _imgCtrlReqSeq || reqDevice !== state.selectedDevice) return null;
    renderImageControlsPanel(res);
    return res;
  } catch (err) {
    if (reqId !== _imgCtrlReqSeq || reqDevice !== state.selectedDevice) return null;
    toast(`操作失败: ${err.message}`, "err");
    return null;
  }
}

export function collectImagePanelValues() {
  const vals = {};
  document.querySelectorAll("#imgCtrlList [data-ctrl-key]").forEach((el) => {
    const k = el.dataset.ctrlKey;
    if (!k) return;
    if (el.type === "checkbox") vals[k] = el.checked ? 1 : 0;
    else vals[k] = Number(el.value);
  });
  return vals;
}

export function toggleImageCtrlPanel() {
  const panel = $("imageCtrlPanel");
  if (!panel) return;
  const willShow = panel.hidden;
  panel.hidden = !willShow;
  $("btnImageCtrlToggle")?.classList.toggle("active", willShow);
  if (willShow) {
    loadImageControls(state.selectedDevice);
  }
}

export function formatPtzSummary(ptz) {
  if (!ptz || !ptz.supported) return "";
  const parts = [];
  if (ptz.pan && ptz.pan.value !== null && ptz.pan.value !== undefined) parts.push(`水平:${ptz.pan.value}`);
  if (ptz.tilt && ptz.tilt.value !== null && ptz.tilt.value !== undefined) parts.push(`垂直:${ptz.tilt.value}`);
  if (ptz.zoom && ptz.zoom.value !== null && ptz.zoom.value !== undefined) parts.push(`变焦:${ptz.zoom.value}`);
  return parts.join(" · ");
}

export function syncPtzUiForCamera(cam) {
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

export function populateProfileSelectors(cam, draft = null) {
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

export function populateResolutionSelector(cam, draft = null) {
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

export function populateFpsSelector(fmtObj, draft = null) {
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

export function updateQualityHudText() {
  const modeSuffix = state.previewMode === "eco"
    ? " · 省流"
    : state.previewMode === "mse"
      ? " · MSE"
      : state.previewMode === "webrtc"
        ? " · WebRTC"
        : "";
  const text = window.innerWidth <= 768
    ? `${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps${modeSuffix}`
    : `${(state.selectedFormat || "MJPG").toUpperCase()} · ${state.selectedWidth}×${state.selectedHeight} · ${state.selectedFps}fps${modeSuffix}`;
  $("hudQualityText").textContent = text;
  const trig = $("btnQualityTrigger");
  if (trig) {
    trig.title = state.actualFrameWidth > 0 && state.actualFrameHeight > 0
      ? `调整格式、分辨率与帧率（实收帧像素: ${state.actualFrameWidth}×${state.actualFrameHeight}）`
      : "调整格式、分辨率与帧率";
  }
}

export function connectWs() {
  disconnectWs();
  if (!state.selectedDevice || state.paused) return;

  const url = wsStreamUrl({
    device: state.selectedDevice,
    format: state.selectedFormat,
    width: state.selectedWidth,
    height: state.selectedHeight,
    fps: state.selectedFps,
    eco: state.previewMode === "eco" ? "1" : "0",
    mute_frames: isH264PreviewMode(state.previewMode) ? "1" : "0",
    debug_motion: (state.showMotionDebug || state.showMotionChart) ? "1" : "0",
    debug_ai: state.showAiDebug ? "1" : "0",
  });
  const ws = new WebSocket(url);
  ws.binaryType = "blob";
  state.ws = ws;

  ws.onopen = () => {
    sendWsDebugOpts();
    sendWsPreviewOpts();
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

export function disconnectWs() {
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

export function queueFrameForCanvas(blob) {
  state.pendingFrameBlob = blob;
  if (!state.drawingFrame) {
    renderNextFrame();
  }
}

export async function renderNextFrame() {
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

export function syncOverlayCanvasSize() {
  const ov = $("overlayCanvas");
  if (isH264PreviewMode(state.previewMode)) {
    const vid = $("liveVideo");
    ov.width = vid?.videoWidth || state.actualFrameWidth || 1280;
    ov.height = vid?.videoHeight || state.actualFrameHeight || 720;
    return;
  }
  const live = $("liveCanvas");
  ov.width = live.width || 1280;
  ov.height = live.height || 720;
}

export function sendWsDebugOpts() {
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

export function scheduleOverlayPrune() {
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

export function renderDebugHud() {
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

export function motionThreshPctForSensitivity(sens) {
  const s = Math.max(1, Math.min(100, Number(sens || 55)));
  const ratio = Math.max(0.006, 0.105 - s * 0.00097);
  return (ratio * 100).toFixed(2);
}

export function syncPreviewSensitivityUi(sens, forceRange = false) {
  const val = Math.max(1, Math.min(100, Math.round(Number(sens ?? 55))));
  const rng = $("rngDbgSensitivity");
  if (rng && (forceRange || document.activeElement !== rng)) {
    rng.value = String(val);
  }
  if ($("valDbgSensitivity")) $("valDbgSensitivity").textContent = String(val);
  if ($("dbgSensThreshHint")) $("dbgSensThreshHint").textContent = `(阈值 ≥${motionThreshPctForSensitivity(val)}%)`;
  if ($("motionChartFootRight")) $("motionChartFootRight").textContent = `灵敏度 ${val}`;
}

export function drawMotionChart() {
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

export function syncDebugDockUi() {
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

export function drawOverlayCanvas() {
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

  // 3. AI tripwire line & detection bounding boxes
  const showAi = state.showAiDebug || (settings.ai_enabled && settings.ai_overlay_enabled);
  const twLine = settings.ai_tripwire_enabled && Array.isArray(settings.ai_tripwire_line) && settings.ai_tripwire_line.length === 2
    ? settings.ai_tripwire_line
    : (Array.isArray(state.lastAiMeta?.tripwire_line) && state.lastAiMeta.tripwire_line.length === 2 ? state.lastAiMeta.tripwire_line : null);
  if (showAi && twLine) {
    ctx.save();
    ctx.strokeStyle = "#facc15";
    ctx.lineWidth = 2.5;
    ctx.setLineDash([8, 6]);
    ctx.beginPath();
    ctx.moveTo(twLine[0][0] * w, twLine[0][1] * h);
    ctx.lineTo(twLine[1][0] * w, twLine[1][1] * h);
    ctx.stroke();
    ctx.setLineDash([]);
    twLine.forEach((pt) => {
      ctx.beginPath();
      ctx.arc(pt[0] * w, pt[1] * h, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = "#facc15";
      ctx.fill();
    });
    const mx = ((twLine[0][0] + twLine[1][0]) / 2) * w;
    const my = ((twLine[0][1] + twLine[1][1]) / 2) * h;
    ctx.fillStyle = "#facc15";
    ctx.fillRect(mx - 18, Math.max(2, my - 20), 36, 17);
    ctx.fillStyle = "#04060a";
    ctx.font = "600 11px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.fillText("绊线", mx - 11, Math.max(14, my - 7));
    ctx.restore();
  }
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
      const color = isOut
        ? "#94a3b8"
        : (det.tag === "person"
          ? "#10b981"
          : (det.tag === "vehicle" ? "#38bdf8" : (det.tag === "package" ? "#fb923c" : "#f59e0b")));

      ctx.strokeStyle = color;
      ctx.lineWidth = isOut ? 1.8 : 2.5;
      ctx.setLineDash(isOut ? [6, 4] : []);
      ctx.strokeRect(px, py, pw, ph);
      ctx.setLineDash([]);

      const dwellTxt = Number(det.dwell_sec || 0) >= 1.0 ? ` · ${Number(det.dwell_sec).toFixed(1)}s` : "";
      const crossTxt = det.crossed_line ? " · 越线" : "";
      const text = `${det.label || det.tag} ${Math.round((det.score || 0) * 100)}%${dwellTxt}${crossTxt}${isOut ? " (ROI外)" : ""}`;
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

export function applyStageTransform() {
  const parts = [];
  if (state.flipH) parts.push("scaleX(-1)");
  if (state.flipV) parts.push("scaleY(-1)");
  if (state.rotateDeg !== 0) parts.push(`rotate(${state.rotateDeg}deg)`);
  $("stageTransformWrap").style.transform = parts.join(" ");
}

export function maybeFireBrowserNotification(title, body) {
  if (!state.browserNotifyEnabled) return;
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  const now = Date.now();
  if (now - (state.lastBrowserNotifyTs || 0) < 15000) return;
  state.lastBrowserNotifyTs = now;
  const opts = { body, icon: "icon.svg", tag: "usbcam-alert", renotify: true };
  try {
    if (state.swRegistration && typeof state.swRegistration.showNotification === "function") {
      state.swRegistration.showNotification(title, opts).catch(() => {});
    } else {
      new Notification(title, opts);
    }
  } catch (_e) {}
}

export function handleWsEvent(msg) {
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
    if (m?.triggered && !m?.debug_only && !state.statusPayload?.settings?.ai_enabled) {
      const camTitle = currentCameraObj()?.name || "USB 摄像头";
      maybeFireBrowserNotification(
        `监控告警 · ${camTitle}`,
        `检测到画面移动（变化占比 ${m.changed_ratio || 0}%）`
      );
    }
  } else if (msg.type === "ai_detections") {
    state.lastAiMeta = msg.data || null;
    state.aiDetections = msg.data?.detections || [];
    state.lastAiOverlayTs = Date.now();
    scheduleOverlayPrune();
    drawOverlayCanvas();
    renderDebugHud();
    syncAlertBadge(state.sessionState?.motion, msg.data);
    if (state.statusPayload?.settings?.ai_enabled) {
      const validDets = (msg.data?.detections || []).filter((d) => !d.outside_roi);
      if (validDets.length > 0) {
        const camTitle = currentCameraObj()?.name || "USB 摄像头";
        const summary = validDets
          .slice(0, 3)
          .map((d) => `${d.label || d.tag} ${Math.round((d.score || 0) * 100)}%`)
          .join("、");
        maybeFireBrowserNotification(`AI 识别告警 · ${camTitle}`, `检测到目标：${summary}`);
      }
    }
  } else if (msg.type === "record_saved") {
    toast(`已保存录像: ${msg.data?.filename || ""}`, "ok");
    loadRecentEvents();
    if (state.activeTab === "timeline") loadTimeline();
  } else if (msg.type === "error") {
    toast(msg.message || "流错误", "err");
  }
}

export function applySessionState(sess) {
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

export function syncHudFromSession(sess) {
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

export function syncAlertBadge(motionData, aiData) {
  const badge = $("hudAlertBadge");
  const fsBadge = $("fsAlertBadge");
  const aiTags = (aiData && !aiData.debug_only) ? (aiData.tags || []) : [];
  if (aiTags.length > 0) {
    const labelMap = { person: "人形", pet: "宠物", vehicle: "车辆", package: "包裹", custom: "自定义目标" };
    const names = aiTags.map((t) => labelMap[t] || t).join(" / ");
    const crossTxt = Number(aiData?.tripwire_hits || 0) > 0 ? "（越线）" : "";
    const msg = `AI 识别: ${names}${crossTxt}`;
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

export async function applyProfileChange() {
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
    if (!state.paused && isH264PreviewMode(state.previewMode) && isGo2rtcProxyAvailable(state.statusPayload)) {
      resumeH264PreviewIfNeeded();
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

export async function takeSnapshotSave() {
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

export function downloadSnapshotDirect() {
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

export async function toggleManualRecord() {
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

export async function quickToggleMotion() {
  const cur = Boolean(state.statusPayload?.settings?.motion_enabled);
  try {
    await saveSettingsPatch({ motion_enabled: !cur });
    toast(!cur ? "已开启移动侦测" : "已关闭移动侦测");
  } catch (err) {
    toast(err.message, "err");
  }
}

export async function quickToggleAi() {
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

export function setPaused(paused) {
  state.paused = paused;
  $("pausedMask").hidden = !paused;
  const toggleBtn = $("btnTogglePreview");
  setBtnLabel(toggleBtn, paused ? "恢复" : "待机");
  toggleBtn.classList.toggle("active", paused);
  if (paused) {
    stopLiveAudio();
    stopH264Preview(true);
    stopGridStreams(false);
    disconnectWs();
    if ($("gridViewport")) $("gridViewport").hidden = true;
    if ((state.cameras || []).length > 0) $("liveViewport").hidden = false;
    setTimeout(() => loadStatus(false), 2800);
  } else if (state.gridMode && (state.cameras || []).length >= 2) {
    $("liveViewport").hidden = true;
    $("hudDock").hidden = true;
    if ($("gridViewport")) $("gridViewport").hidden = false;
    syncGridStreams(true);
  } else {
    if ($("gridViewport")) $("gridViewport").hidden = true;
    if ((state.cameras || []).length > 0) {
      $("liveViewport").hidden = false;
      $("hudDock").hidden = false;
    }
    connectWs();
    resumeH264PreviewIfNeeded();
  }
}

export function isCompactViewport() {
  return window.innerWidth <= 900 || window.innerHeight <= 520;
}

export function syncMobileFsGeometry() {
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

export function showMobileFsHud(autoHide = true) {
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

export function enterMobileLandscapeFs() {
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

export function exitMobileLandscapeFs() {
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

export function toggleFullscreen() {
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

export function syncDrawerState() {
  $("recentDrawer").classList.toggle("collapsed", state.drawerCollapsed);
}

export async function loadRecentEvents() {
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
        <img class="recent-thumb" src="${escapeHtml(thumbUrlForItem(it))}" loading="lazy" alt="" />
        <div class="recent-info">
          <div class="recent-top">
            <span class="recent-time">${escapeHtml(formatClock(it.start_ts))}</span>
            <span class="type-badge ${escapeHtml(badge.cls)}">${escapeHtml(badge.label)}</span>
          </div>
          <div class="recent-sub">${escapeHtml(it.kind === "snapshot" ? formatBytes(it.size_bytes) : `${formatDuration(it.duration)} · ${formatBytes(it.size_bytes)}`)}</div>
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
