import {
  $,
  SAVEABLE_SECTIONS,
  SECTION_TITLES,
  apiJson,
  copyTextWithFeedback,
  escapeHtml,
  safeHttpUrl,
  state,
  toast,
} from "./core.js";
import { refreshRoiBackground, renderRoiCanvas } from "./roi.js";
import { loadTimeline } from "./timeline.js";
import {
  connectWs,
  disconnectWs,
  exitMobileLandscapeFs,
  loadStatus,
  resumeH264PreviewIfNeeded,
  stopGridStreams,
  stopH264Preview,
  stopLiveAudio,
  syncGridStreams,
  syncPreviewSensitivityUi,
  updateLiveDockFromSettings,
  updateRuntimePill,
} from "./live.js";
import { renderFeishuBotStatus, renderNotifyStatus, stopFeishuBindPolling } from "./settings_notify.js";
import { populateAgentBindSelect, renderAgentStatus } from "./settings_agent.js";

export function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".rail-btn").forEach((btn) => {
    const active = btn.dataset.tab === tab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".view-pane").forEach((pane) => {
    pane.hidden = pane.id !== `view-${tab}`;
  });

  if (tab !== "live") {
    stopLiveAudio();
    stopH264Preview(false);
    if (state.gridMode) stopGridStreams(false);
  } else if (state.gridMode) {
    if (!state.paused && state.authUnlocked) syncGridStreams(false);
  } else {
    if (!state.ws && !state.paused && state.authUnlocked && state.selectedDevice && state.cameras.length > 0) {
      connectWs();
    }
    resumeH264PreviewIfNeeded();
  }
  if (tab === "timeline") {
    loadTimeline();
  } else if (tab === "settings") {
    loadStatus(state.settingsDirtySections.size === 0);
    syncSettingsSaveBar();
  }
}

export function syncSettingsSaveBar() {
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

export function markSectionDirty(sec = state.activeSettingSection) {
  if (!SAVEABLE_SECTIONS.has(sec)) return;
  state.settingsDirtySections.add(sec);
  syncSettingsSaveBar();
}

export function clearSectionDirty(sec) {
  state.settingsDirtySections.delete(sec);
  syncSettingsSaveBar();
}

export function clearAllSettingsDirty() {
  state.settingsDirtySections.clear();
  syncSettingsSaveBar();
}

export function switchSettingSection(sec) {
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

export async function saveSettingsPatch(patch) {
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

export function effectiveSettingsForScope(st, scopeKey) {
  if (!scopeKey) return st || {};
  const profiles = (st && st.camera_profiles) || {};
  return { ...(st || {}), ...(profiles[scopeKey] || {}) };
}

export function populateProfileScopeSelect(sel, resetBtn, scopeVal, st) {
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

export function populateAlsaAudioSelect(selectEl, alsaDevices, selectedValue) {
  if (!selectEl) return;
  const curVal = selectedValue || selectEl.value || "auto";
  selectEl.innerHTML = '<option value="auto">自动探测首个可用麦克风 (auto)</option>';
  if (Array.isArray(alsaDevices)) {
    alsaDevices.forEach((ad) => {
      const devId = ad.id || (ad.card != null && ad.device != null ? `hw:${ad.card},${ad.device}` : String(ad.device || ""));
      if (!devId) return;
      const opt = document.createElement("option");
      opt.value = devId;
      const suffix = ad.accessible === false ? "（无权限）" : (ad.is_usb === false ? "（板载模拟口）" : "");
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

export function syncAudioSettingRow(rowEl, wrapEl, hintEl, alsaDevices, enabled) {
  const list = Array.isArray(alsaDevices) ? alsaDevices : [];
  const readable = list.filter((d) => d && d.accessible !== false);
  const hasAny = readable.length > 0;
  const hasUsb = readable.some((d) => Boolean(d.is_usb));
  if (!hasAny && !enabled) {
    if (rowEl) rowEl.hidden = true;
    if (wrapEl) wrapEl.hidden = true;
    if (hintEl) {
      hintEl.hidden = false;
      hintEl.textContent = "未检测到可用的麦克风或音频采集设备，接入后自动显示开关。";
    }
    return;
  }
  if (rowEl) rowEl.hidden = false;
  if (wrapEl) wrapEl.hidden = !enabled;
  if (hintEl) {
    if (!hasAny) {
      hintEl.hidden = false;
      hintEl.textContent = "当前未检测到可用采集设备，建议关闭此开关。";
    } else if (!hasUsb) {
      hintEl.hidden = false;
      hintEl.textContent = "未检测到 USB 麦克风，仅发现主板模拟输入口（未插 3.5mm 麦时录制为静音）。";
    } else {
      hintEl.hidden = true;
      hintEl.textContent = "";
    }
  }
}

export function renderRecordingScopedFields(data) {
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
  const alsaList = data.audio?.alsa_devices || data.rtsp?.alsa_devices || [];
  populateAlsaAudioSelect($("selRecordAudioDevice"), alsaList, eff.record_audio_device || "auto");
  syncAudioSettingRow(
    $("rowRecordAudioToggle"),
    $("wrapRecordAudioDevice"),
    $("hintRecordAudio"),
    alsaList,
    Boolean(eff.record_audio_enabled)
  );
  updateRecScheduleHint(data.record_schedule_active);
}

export function renderMotionScopedFields(data) {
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

export function formatQuotaRuleSummary(days, gb) {
  const parts = [];
  if (days > 0) parts.push(`>${days}天`);
  if (gb > 0) parts.push(`>${gb}GB`);
  return parts.join(" / ");
}

export function updateQuotaActionLabels() {
  const btn = $("btnPruneNow");
  if (!btn) return;
  const days = Math.max(0, Math.floor(Number($("numQuotaDays")?.value || 0)));
  const gb = Math.max(0, Number($("numQuotaGb")?.value || 0));
  const summary = formatQuotaRuleSummary(days, gb);
  if (!summary) {
    btn.textContent = "按配额立即清理（未设上限）";
    btn.disabled = true;
    btn.title = "保留天数和容量上限均为 0，请先设置至少一项规则";
  } else {
    btn.textContent = `按配额立即清理（${summary}）`;
    btn.disabled = false;
    btn.title = `立即保存规则并删除符合 ${summary} 的最旧 .mp4 录像（不删抓拍）`;
  }
}

export function normStoragePath(v) {
  const raw = String(v || "").trim();
  if (!raw) return "";
  const parts = raw.replace(/\/+/g, "/").split("/");
  const out = [];
  for (const part of parts) {
    if (part === "." || part === "") continue;
    out.push(part);
  }
  return raw.startsWith("/") ? `/${out.join("/")}` : out.join("/");
}

export function findDroppedCustomPaths(savedSettings, nextRecCustom, nextCapCustom) {
  const savedRecCustom = String(savedSettings?.custom_record_path || "").trim();
  const savedCapCustom = String(savedSettings?.custom_capture_path || "").trim();
  const nextRecNorm = normStoragePath(nextRecCustom);
  const nextAllSet = new Set([nextRecNorm, normStoragePath(nextCapCustom)].filter(Boolean));
  const dropped = new Map();
  const add = (rawPath, kind) => {
    const np = normStoragePath(rawPath);
    if (!np) return;
    const prev = dropped.get(np) || { path: String(rawPath).trim(), losesVideos: false, losesCaptures: false };
    if (kind === "video") prev.losesVideos = true;
    if (kind === "capture") prev.losesCaptures = true;
    dropped.set(np, prev);
  };
  const savedRecNorm = normStoragePath(savedRecCustom);
  // _reconcile_videos_locked() scans only records locations, so moving out of custom_record_path drops video visibility even if kept in custom_capture_path
  if (savedRecNorm && savedRecNorm !== nextRecNorm) {
    add(savedRecCustom, "video");
  }
  if (savedRecNorm && !nextAllSet.has(savedRecNorm)) {
    add(savedRecCustom, "capture");
  }
  const savedCapNorm = normStoragePath(savedCapCustom);
  if (savedCapNorm && !nextAllSet.has(savedCapNorm)) {
    add(savedCapCustom, "capture");
  }
  return Array.from(dropped.values());
}

export function renderQuotaStats(qs, maxGbOverride = null) {
  const data = qs || {};
  if ($("quotaUsageLabel")) $("quotaUsageLabel").textContent = `当前录像占用: ${data.total_gb ?? 0} GB (${data.clip_count ?? 0} 段)`;
  if ($("quotaFreeLabel")) $("quotaFreeLabel").textContent = `所在分区剩余: ${data.free_gb ?? "-"} GB`;
  const forecastEl = $("quotaForecastLabel");
  if (forecastEl) {
    if (data.record_writable === false) {
      forecastEl.textContent = "⚠ 当前录像目录不可写或为只读状态，请检查授权或挂载。";
      forecastEl.style.color = "#fca5a5";
    } else if (Number(data.avg_daily_gb || 0) > 0) {
      const daysTxt = data.estimated_days_left >= 365 ? "超过 1 年" : `约 ${data.estimated_days_left} 天`;
      forecastEl.textContent = `近 7 天日均增长: ${data.avg_daily_gb} GB/天 · 预计剩余可录: ${daysTxt}`;
      forecastEl.style.color = "";
    } else {
      forecastEl.textContent = "近 7 天日均增长: 暂无新增录像";
      forecastEl.style.color = "";
    }
  }
  const maxGb = maxGbOverride !== null ? Number(maxGbOverride || 0) : Number($("numQuotaGb")?.value ?? state.statusPayload?.settings?.quota_max_gb ?? 0);
  const pct = maxGb > 0 ? Math.min(100, Math.round(((data.total_gb || 0) / maxGb) * 100)) : 0;
  if ($("quotaMeterFill")) $("quotaMeterFill").style.width = `${pct}%`;
}

export function updateStorageSwitchHint() {
  const el = $("msgStorageSwitchHint");
  if (!el) return;
  const saved = state.statusPayload?.settings || {};
  const normDir = (v) => (v === "custom" ? "custom:records" : String(v || ""));
  const normCapDir = (v) => (v === "custom" ? "custom:captures" : String(v || ""));

  const curSame = Boolean($("chkSameStorageDir")?.checked);
  const curRecId = normDir($("selRecordDir")?.value);
  const curCapId = normCapDir($("selCaptureDir")?.value);
  const curRecCustom = String($("inpCustomRecordPath")?.value || "").trim();
  const curCapCustom = String($("inpCustomCapturePath")?.value || "").trim();

  const savedRecId = normDir(saved.record_dir_id || state.statusPayload?.storage?.active_record_dir?.id || "");
  const savedCapId = normCapDir(saved.capture_dir_id || state.statusPayload?.storage?.active_capture_dir?.id || "");
  const savedRecCustom = String(saved.custom_record_path || "").trim();
  const savedCapCustom = String(saved.custom_capture_path || "").trim();

  const changed =
    curSame !== Boolean(saved.same_storage_dir) ||
    curRecId !== savedRecId ||
    (!curSame && curCapId !== savedCapId) ||
    normStoragePath(curRecCustom) !== normStoragePath(savedRecCustom) ||
    normStoragePath(curCapCustom) !== normStoragePath(savedCapCustom);

  if (!changed) {
    el.hidden = true;
    el.textContent = "";
    el.className = "probe-msg";
    return;
  }

  const dropped = findDroppedCustomPaths(saved, curRecCustom, curCapCustom);
  el.hidden = false;
  if (dropped.length > 0) {
    el.className = "probe-msg warn";
    el.textContent = `待保存：新文件将写入新目录，旧文件不会自动搬迁或删除；原自定义路径（${dropped.map((d) => d.path).join("、")}）保存后相关文件将脱离时间轴管理，点保存时会统计并提示确认。`;
  } else {
    el.className = "probe-msg ok";
    el.textContent = "待保存：新录像/抓拍将写入新目录，正在录制的片段不受影响；原目录旧文件保留原位，仍可在时间轴查看与删除（配额清理仅针对录像）。";
  }
}

export function renderAllSettings(data) {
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
  updateStorageSwitchHint();

  $("chkQuotaEnabled").checked = Boolean(st.quota_enabled);
  if ($("wrapQuotaFields")) $("wrapQuotaFields").hidden = false;
  $("numQuotaDays").value = st.quota_max_days ?? 14;
  $("numQuotaGb").value = st.quota_max_gb ?? 10;
  updateQuotaActionLabels();
  renderQuotaStats(data.quota_stats || {}, st.quota_max_gb ?? 10);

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
  if ($("chkAiTargetVehicle")) $("chkAiTargetVehicle").checked = targets.includes("vehicle");
  if ($("chkAiTargetPackage")) $("chkAiTargetPackage").checked = targets.includes("package");
  if ($("chkAiTargetCustom")) $("chkAiTargetCustom").checked = targets.includes("custom");
  if ($("inpAiCustomClasses")) $("inpAiCustomClasses").value = st.ai_custom_classes || "";
  if ($("numAiDwellSec")) $("numAiDwellSec").value = st.ai_dwell_sec ?? 0;
  const twOn = Boolean(st.ai_tripwire_enabled);
  if ($("chkAiTripwireEnabled")) $("chkAiTripwireEnabled").checked = twOn;
  if ($("wrapAiTripwire")) $("wrapAiTripwire").hidden = !twOn;
  const twLine = Array.isArray(st.ai_tripwire_line) && st.ai_tripwire_line.length === 2
    ? st.ai_tripwire_line
    : [[0.1, 0.5], [0.9, 0.5]];
  if ($("numTripwireX1")) $("numTripwireX1").value = Math.round((twLine[0][0] ?? 0.1) * 100);
  if ($("numTripwireY1")) $("numTripwireY1").value = Math.round((twLine[0][1] ?? 0.5) * 100);
  if ($("numTripwireX2")) $("numTripwireX2").value = Math.round((twLine[1][0] ?? 0.9) * 100);
  if ($("numTripwireY2")) $("numTripwireY2").value = Math.round((twLine[1][1] ?? 0.5) * 100);
  $("rngAiConfidence").value = st.ai_confidence ?? 0.45;
  $("valAiConfidence").textContent = String(st.ai_confidence ?? 0.45);
  if ($("selAiProvider")) $("selAiProvider").value = st.ai_provider || "auto";
  if ($("selAiInputSize")) {
    const szStr = String(st.ai_input_size ?? 640);
    if (![...$("selAiInputSize").options].some((o) => o.value === szStr)) {
      const opt = document.createElement("option");
      opt.value = szStr;
      opt.textContent = `${szStr} × ${szStr}`;
      $("selAiInputSize").appendChild(opt);
    }
    $("selAiInputSize").value = szStr;
  }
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
  if ($("selRtspAudioDevice")) $("selRtspAudioDevice").value = st.rtsp_audio_device || "auto";
  syncAudioSettingRow(
    $("rowRtspAudioToggle"),
    $("wrapRtspAudioDevice"),
    $("hintRtspAudio"),
    data.audio?.alsa_devices || data.rtsp?.alsa_devices || [],
    Boolean(st.rtsp_audio_enabled)
  );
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
  if ($("chkNotifyVehicle")) $("chkNotifyVehicle").checked = nEvents.includes("ai_vehicle");
  if ($("chkNotifyPackage")) $("chkNotifyPackage").checked = nEvents.includes("ai_package");
  if ($("chkNotifyCustom")) $("chkNotifyCustom").checked = nEvents.includes("ai_custom");
  $("chkNotifyMotion").checked = nEvents.includes("motion");
  const opsLowOn = nEvents.includes("ops_storage_low");
  if ($("chkNotifyOpsOffline")) $("chkNotifyOpsOffline").checked = nEvents.includes("ops_camera_offline");
  if ($("chkNotifyOpsStorageLow")) $("chkNotifyOpsStorageLow").checked = opsLowOn;
  if ($("chkNotifyOpsReadonly")) $("chkNotifyOpsReadonly").checked = nEvents.includes("ops_storage_readonly");
  if ($("wrapOpsMinFreeGb")) $("wrapOpsMinFreeGb").hidden = !opsLowOn;
  if ($("numOpsMinFreeGb")) $("numOpsMinFreeGb").value = st.ops_alert_min_free_gb ?? 5;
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
  if ($("chkWebhookEnabled")) $("chkWebhookEnabled").checked = Boolean(st.notify_webhook_enabled);
  if ($("inpWebhookUrl")) $("inpWebhookUrl").value = st.notify_webhook_url || "";
  if ($("inpWebhookToken")) $("inpWebhookToken").value = st.notify_webhook_token || "";
  if ($("inpWebhookTemplate")) $("inpWebhookTemplate").value = st.notify_webhook_template || "";
  if ($("wrapWebhookBody")) $("wrapWebhookBody").hidden = !st.notify_webhook_enabled && !(st.notify_webhook_url || "").trim();
  if ($("chkBarkEnabled")) $("chkBarkEnabled").checked = Boolean(st.notify_bark_enabled);
  if ($("inpBarkUrl")) $("inpBarkUrl").value = st.notify_bark_url || "";
  if ($("selBarkLevel")) $("selBarkLevel").value = st.notify_bark_level || "active";
  if ($("wrapBarkBody")) $("wrapBarkBody").hidden = !st.notify_bark_enabled && !(st.notify_bark_url || "").trim();
  if ($("chkNtfyEnabled")) $("chkNtfyEnabled").checked = Boolean(st.notify_ntfy_enabled);
  if ($("inpNtfyUrl")) $("inpNtfyUrl").value = st.notify_ntfy_url || "";
  if ($("inpNtfyToken")) $("inpNtfyToken").value = st.notify_ntfy_token || "";
  if ($("wrapNtfyBody")) $("wrapNtfyBody").hidden = !st.notify_ntfy_enabled && !(st.notify_ntfy_url || "").trim();
  const briefOn = Boolean(st.briefing_enabled);
  const briefLlmOn = Boolean(st.briefing_llm_enabled);
  if ($("chkBriefingEnabled")) $("chkBriefingEnabled").checked = briefOn;
  if ($("inpBriefingTime")) $("inpBriefingTime").value = st.briefing_time || "21:00";
  if ($("chkBriefingOnlyArmed")) $("chkBriefingOnlyArmed").checked = Boolean(st.briefing_only_armed);
  if ($("chkBriefingAttachSnap")) $("chkBriefingAttachSnap").checked = st.briefing_attach_snapshot !== false;
  if ($("chkBriefingLlmEnabled")) $("chkBriefingLlmEnabled").checked = briefLlmOn;
  if ($("inpBriefingLlmUrl")) $("inpBriefingLlmUrl").value = st.briefing_llm_url || "";
  if ($("inpBriefingLlmModel")) $("inpBriefingLlmModel").value = st.briefing_llm_model || "gpt-4o-mini";
  if ($("inpBriefingLlmKey")) $("inpBriefingLlmKey").value = st.briefing_llm_api_key || "";
  if ($("wrapBriefingBody")) $("wrapBriefingBody").hidden = !briefOn && !briefLlmOn && !(st.briefing_llm_url || "").trim();
  if ($("wrapBriefingLlmFields")) $("wrapBriefingLlmFields").hidden = !briefLlmOn;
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
  renderBrowserNotifyUi();

  // 6.5 Home Assistant MQTT Discovery
  const mqttOn = Boolean(st.mqtt_enabled);
  if ($("chkMqttEnabled")) $("chkMqttEnabled").checked = mqttOn;
  if ($("inpMqttHost")) $("inpMqttHost").value = st.mqtt_host || "";
  if ($("numMqttPort")) $("numMqttPort").value = st.mqtt_port ?? 1883;
  if ($("chkMqttTls")) $("chkMqttTls").checked = Boolean(st.mqtt_tls);
  if ($("inpMqttUser")) $("inpMqttUser").value = st.mqtt_username || "";
  if ($("inpMqttPass")) $("inpMqttPass").value = st.mqtt_password || "";
  if ($("inpMqttTopicPrefix")) $("inpMqttTopicPrefix").value = st.mqtt_topic_prefix || "usb_camera";
  if ($("inpMqttDiscoveryPrefix")) $("inpMqttDiscoveryPrefix").value = st.mqtt_discovery_prefix || "homeassistant";
  if ($("wrapMqttBody")) $("wrapMqttBody").hidden = !mqttOn && !(st.mqtt_host || "").trim();
  renderMqttStatus(data.mqtt || {});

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

export function updateMotionScheduleHint(activeFromServer) {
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

export function formatSessionMinutes(mins) {
  const m = Number(mins || 0);
  if (m <= 0) return "每次打开均需验证";
  if (m < 60) return `${m} 分钟`;
  if (m % 1440 === 0) return `${m / 1440} 天`;
  if (m % 60 === 0) return `${m / 60} 小时`;
  return `${m} 分钟`;
}

export function renderSecuritySection(st) {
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

export function renderPinBoxes() {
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

export function setAuthLockError(errMsg = "") {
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

export function setUnlockMode(legacy) {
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

export function renderBrowserNotifyUi() {
  const chk = $("chkBrowserNotify");
  const badge = $("browserNotifyBadge");
  const desc = $("browserNotifyDesc");
  if (!chk || !badge) return;
  if (typeof Notification === "undefined") {
    chk.checked = false;
    badge.textContent = "环境不支持";
    badge.className = "status-badge";
    if (desc) {
      desc.textContent = "当前访问地址非安全上下文（HTTP 局域网需通过 HTTPS 反代、FN Connect 或 localhost 访问方可调用系统通知）。";
    }
    return;
  }
  const perm = Notification.permission;
  const active = Boolean(state.browserNotifyEnabled && perm === "granted");
  chk.checked = active;
  if (active) {
    badge.textContent = "本机已启用";
    badge.className = "status-badge ok";
  } else if (perm === "denied") {
    badge.textContent = "权限已禁";
    badge.className = "status-badge warn";
  } else {
    badge.textContent = "未开启";
    badge.className = "status-badge";
  }
}

export function renderMqttStatus(mqtt = {}) {
  const badge = $("mqttStatusBadge");
  const desc = $("mqttRuntimeDesc");
  const meta = $("mqttMetaHint");
  const pre = $("preHaAutomationTpl");
  const nodeId = mqtt.node_id || "fnos_usbcam";
  const prefix = mqtt.topic_prefix || $("inpMqttTopicPrefix")?.value?.trim() || "usb_camera";

  if (badge) {
    if (!mqtt.enabled) {
      badge.textContent = "未启用";
      badge.className = "status-badge";
    } else if (mqtt.connected) {
      badge.textContent = "已连接";
      badge.className = "status-badge ok";
    } else if (mqtt.last_error) {
      badge.textContent = "连接异常";
      badge.className = "status-badge err";
    } else {
      badge.textContent = "连接中";
      badge.className = "status-badge warn";
    }
  }
  if (desc) {
    if (!mqtt.enabled) {
      desc.textContent = "未启用时保持 0 后台线程与 0 网络开销；开启后支持 HA 离家自动布防、回家自动撤防。";
    } else if (mqtt.connected) {
      desc.textContent = `已连接 ${mqtt.broker || ""} · 已自动注册 ${mqtt.entities_registered ?? 0} 个 HA 实体 · 累计上报 ${mqtt.published_count ?? 0} 条 / 接收指令 ${mqtt.received_cmd_count ?? 0} 条`;
    } else if (mqtt.last_error) {
      desc.textContent = `连接失败（自动重连中）：${mqtt.last_error}`;
    } else {
      desc.textContent = `正在连接 MQTT Broker ${mqtt.broker || ""}...`;
    }
  }
  if (meta) {
    meta.textContent = `节点标识：${nodeId} · 可用性主题：${prefix}/availability · 布防指令：${prefix}/cmd/arming`;
  }
  if (pre) {
    pre.textContent = [
      "- alias: 飞牛 USB 摄像头 · 全家离家自动开启后台布防",
      "  trigger:",
      "    - platform: state",
      "      entity_id: zone.home",
      '      to: "0"',
      "  action:",
      "    - service: mqtt.publish",
      "      data:",
      `        topic: "${prefix}/cmd/arming"`,
      '        payload: "ON"',
      "",
      "- alias: 飞牛 USB 摄像头 · 回家自动撤防省电",
      "  trigger:",
      "    - platform: numeric_state",
      "      entity_id: zone.home",
      "      above: 0",
      "  action:",
      "    - service: mqtt.publish",
      "      data:",
      `        topic: "${prefix}/cmd/arming"`,
      '        payload: "OFF"',
    ].join("\n");
  }
}

export function showAuthLock(errMsg = "") {
  state.authUnlocked = false;
  state.unlockPin = "";
  state.unlockBusy = false;
  stopGridStreams(false);
  disconnectWs();
  if (state.mobileFsActive) exitMobileLandscapeFs();
  const ov = $("authLockOverlay");
  if (ov) ov.hidden = false;
  setUnlockMode(false);
  renderPinBoxes();
  setAuthLockError(errMsg);
  if ($("inpUnlockPassword")) $("inpUnlockPassword").value = "";
}

export function hideAuthLock() {
  state.authUnlocked = true;
  state.unlockPin = "";
  state.unlockBusy = false;
  const ov = $("authLockOverlay");
  if (ov) ov.hidden = true;
  setAuthLockError("");
}

export function populateDirSelect(sel, locs, activeId) {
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

export function renderGpuSection(gpus, activeEnc, st) {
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
      <td>${escapeHtml(g.kind_label)}</td>
      <td>${escapeHtml(g.name)}</td>
      <td><code>${escapeHtml(g.device)}</code></td>
      <td>${escapeHtml((g.backends || []).map((b) => String(b).toUpperCase()).join(", ") || "无可用硬编")}</td>
      <td>${g.accessible ? '<span style="color:#6ee7b7">可读写</span>' : '<span style="color:#fca5a5">无权限</span>'}</td>
    `;
    tbody.appendChild(tr);
  });
}

export function updateRecScheduleHint(activeFromServer) {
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

export function renderAiStatus(ai) {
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
    const provSuffix = ai.active_provider ? ` · ${ai.active_provider}` : "";
    desc.textContent = ai.running_pid
      ? `运行时 (${ai.runtime_size_mb || 0} MB) · 推理常驻 PID ${ai.running_pid}${provSuffix}`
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
    const dimTxt = Array.isArray(ai.input_size) && ai.input_size.length === 2
      ? ` · 输入 ${ai.input_size[0]}×${ai.input_size[1]}${ai.dynamic_input ? " (动态)" : " (固定)"}`
      : "";
    modelDesc.textContent = `已加载 ONNX 模型 (${ai.model_size_mb} MB)${dimTxt}，可直接识别或更换模型`;
  } else {
    modelDesc.textContent = "尚未提供 .onnx 模型文件：请选择下方 URL 下载、本地上传或路径导入";
  }
  $("chkAiEnabled").disabled = !ai.ready;
}

export function scheduleAiPoll() {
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

export function stopAiPoll() {
  if (state.aiPollTimer) {
    clearInterval(state.aiPollTimer);
    state.aiPollTimer = null;
  }
}

export function renderRtspStatus(rtsp) {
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
    syncAudioSettingRow(
      $("rowRtspAudioToggle"),
      $("wrapRtspAudioDevice"),
      $("hintRtspAudio"),
      rtsp.alsa_devices,
      Boolean($("chkRtspAudioEnabled")?.checked)
    );
  }
  list.innerHTML = "";
  const streams = rtsp.streams || [];
  const tplDetails = $("detailsRtspTemplates");
  if (streams.length === 0) {
    list.innerHTML = '<div class="muted small">暂未检测到 USB 摄像头设备</div>';
    if (tplDetails) tplDetails.hidden = true;
    return;
  }
  streams.forEach((s) => {
    const card = document.createElement("div");
    card.className = "rtsp-item";
    const safeWebUrl = safeHttpUrl(s.web_url);
    const webRow = safeWebUrl
      ? `<div class="rtsp-url-row">
           <code>${escapeHtml(s.web_url)}</code>
           <a class="btn btn-ghost btn-sm" href="${escapeHtml(safeWebUrl)}" target="_blank" rel="noopener">WebRTC 预览 ↗</a>
         </div>`
      : "";
    card.innerHTML = `
      <div class="row-between small">
        <strong>${escapeHtml(s.camera_name)} (${escapeHtml(s.device)})</strong>
        <span class="muted">路径 /${escapeHtml(s.path)}</span>
      </div>
      <div class="rtsp-url-row">
        <code>${escapeHtml(s.url)}</code>
        <button class="btn btn-secondary btn-sm copy-rtsp-btn">复制 RTSP</button>
      </div>
      ${webRow}
    `;
    card.querySelector(".copy-rtsp-btn").addEventListener("click", () => {
      copyTextWithFeedback(s.url, ` ${s.url}`);
    });
    list.appendChild(card);
  });

  if (tplDetails) {
    tplDetails.hidden = false;
    const authOn = Boolean($("chkRtspAuth")?.checked ?? state.statusPayload?.settings?.rtsp_auth_enabled);
    const withAuthPlaceholder = (rawUrl) =>
      authOn ? String(rawUrl || "").replace(/^rtsp:\/\//i, "rtsp://<RTSP_USER>:<RTSP_PASSWORD>@") : String(rawUrl || "");
    const frigateLines = ["cameras:"];
    streams.forEach((s, idx) => {
      const key = String(s.path || `usbcam${idx}`).replace(/[^A-Za-z0-9_-]/g, "_") || `usbcam${idx}`;
      frigateLines.push(
        `  ${key}:`,
        "    enabled: true",
        "    ffmpeg:",
        "      inputs:",
        `        - path: ${withAuthPlaceholder(s.url)}`,
        "          roles:",
        "            - detect",
        "            - record",
        "    detect:",
        "      enabled: true"
      );
    });
    const scryptedObj = {
      plugin: "@scrypted/rtsp",
      note: authOn ? "已开启拉流认证，请将 <RTSP_USER>:<RTSP_PASSWORD> 替换为实际账号密码" : "在 Scrypted 安装 RTSP Camera 插件后按以下参数添加摄像头",
      cameras: streams.map((s) => ({
        name: `${s.camera_name || "USB 摄像头"} (${s.device})`,
        rtspUrl: withAuthPlaceholder(s.url),
        rtspTransport: "tcp",
      })),
    };
    if ($("preFrigateTpl")) $("preFrigateTpl").textContent = frigateLines.join("\n");
    if ($("preScryptedTpl")) $("preScryptedTpl").textContent = JSON.stringify(scryptedObj, null, 2);
  }
}

export function scheduleRtspPoll() {
  if (state.rtspPollTimer) return;
  state.rtspPollTimer = setInterval(async () => {
    try {
      const rtsp = await apiJson("/api/rtsp/status");
      if (state.statusPayload) state.statusPayload.rtsp = rtsp;
      renderRtspStatus(rtsp);
    } catch (_e) {}
  }, 1500);
}

export function stopRtspPoll() {
  if (state.rtspPollTimer) {
    clearInterval(state.rtspPollTimer);
    state.rtspPollTimer = null;
  }
}
