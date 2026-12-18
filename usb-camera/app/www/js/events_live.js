import { $, apiJson, formatClock, openLightbox, state, toast } from "./core.js";
import {
  deleteTimelineItem,
  loadTimeline,
  renderTimelineRuler,
  selectTimelineItem,
  stepPhoto,
  updateRulerPlayhead,
} from "./timeline.js";
import {
  applyProfileChange,
  applyStageTransform,
  currentCameraObj,
  downloadSnapshotDirect,
  drawMotionChart,
  drawOverlayCanvas,
  exitMobileLandscapeFs,
  loadRecentEvents,
  loadStatus,
  populateFpsSelector,
  populateProfileSelectors,
  populateResolutionSelector,
  quickToggleAi,
  quickToggleMotion,
  scanCameras,
  selectCamera,
  sendWsDebugOpts,
  setPaused,
  showMobileFsHud,
  syncDebugDockUi,
  syncDrawerState,
  syncMobileFsGeometry,
  syncPreviewSensitivityUi,
  syncPtzUiForCamera,
  takeSnapshotSave,
  toggleFullscreen,
  toggleManualRecord,
  updateQualityHudText,
} from "./live.js";
import {
  markSectionDirty,
  saveSettingsPatch,
  switchSettingSection,
  switchTab,
  updateRecScheduleHint,
} from "./settings.js";

export function bindLiveAndTimelineEvents() {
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

}
