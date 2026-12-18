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
  disconnectWs,
  exitMobileLandscapeFs,
  loadStatus,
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
  if ($("wrapRecordAudioDevice")) $("wrapRecordAudioDevice").hidden = !eff.record_audio_enabled;
  const alsaList = data.audio?.alsa_devices || data.rtsp?.alsa_devices || [];
  populateAlsaAudioSelect($("selRecordAudioDevice"), alsaList, eff.record_audio_device || "auto");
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

export function showAuthLock(errMsg = "") {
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
