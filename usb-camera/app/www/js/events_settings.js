import {
  $,
  apiJson,
  apiUrl,
  askConfirm,
  askConfirmAsync,
  copyTextWithFeedback,
  formatBytes,
  safeSaveBrowserNotify,
  state,
  toast,
  wireSecretToggle,
} from "./core.js";
import { commitCurrentPoly, normCanvasPoint, refreshRoiBackground, renderRoiCanvas } from "./roi.js";
import { drawOverlayCanvas, loadStatus } from "./live.js";
import { renderFeishuBotStatus, renderNotifyStatus, stopFeishuBindPolling } from "./settings_notify.js";
import { populateAgentBindSelect, refreshAgentSnippets, renderAgentStatus } from "./settings_agent.js";
import {
  clearAllSettingsDirty,
  clearSectionDirty,
  findDroppedCustomPaths,
  formatQuotaRuleSummary,
  markSectionDirty,
  renderAiStatus,
  renderAllSettings,
  renderBrowserNotifyUi,
  renderGpuSection,
  renderMotionScopedFields,
  renderMqttStatus,
  renderQuotaStats,
  renderRecordingScopedFields,
  renderRtspStatus,
  saveSettingsPatch,
  updateMotionScheduleHint,
  updateQuotaActionLabels,
  updateStorageSwitchHint,
} from "./settings.js";

export function bindSettingsEvents() {
  // Settings Section 1: Storage & Quota
  $("chkSameStorageDir").addEventListener("change", (e) => {
    $("grpCaptureDir").hidden = e.target.checked;
    updateStorageSwitchHint();
  });
  $("chkQuotaEnabled")?.addEventListener("change", () => {
    updateQuotaActionLabels();
  });
  $("numQuotaDays")?.addEventListener("input", updateQuotaActionLabels);
  $("numQuotaDays")?.addEventListener("change", updateQuotaActionLabels);
  $("numQuotaGb")?.addEventListener("input", updateQuotaActionLabels);
  $("numQuotaGb")?.addEventListener("change", updateQuotaActionLabels);
  $("selRecordDir").addEventListener("change", (e) => {
    $("boxCustomRecord").hidden = e.target.value !== "custom";
    updateStorageSwitchHint();
  });
  $("selCaptureDir").addEventListener("change", (e) => {
    $("boxCustomCapture").hidden = e.target.value !== "custom";
    updateStorageSwitchHint();
  });
  $("inpCustomRecordPath")?.addEventListener("input", updateStorageSwitchHint);
  $("inpCustomCapturePath")?.addEventListener("input", updateStorageSwitchHint);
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
  let pruneBusy = false;
  const setPruneBusy = (busy) => {
    pruneBusy = Boolean(busy);
    if ($("btnPrune7d")) $("btnPrune7d").disabled = pruneBusy;
    if ($("btnPrune14d")) $("btnPrune14d").disabled = pruneBusy;
    if ($("btnPruneNow")) {
      if (pruneBusy) $("btnPruneNow").disabled = true;
      else updateQuotaActionLabels();
    }
  };
  const refreshAfterPrune = async (quotaStats) => {
    if (quotaStats) renderQuotaStats(quotaStats);
    if (state.settingsDirtySections.size === 0) {
      await loadStatus(true);
    }
  };
  const runPruneByDays = async (days) => {
    if (pruneBusy || state.settingsSaving) return;
    setPruneBusy(true);
    try {
      const preview = await apiJson("/api/storage/prune", {
        method: "POST",
        body: JSON.stringify({ max_days: days, max_gb: 0, dry_run: true }),
      });
      if (!preview.deleted_count) {
        toast(`没有超过 ${days} 天的旧录像（当前共 ${preview.remaining_count} 段，${formatBytes(preview.remaining_bytes)}）`);
        return;
      }
      const msg = [
        `将永久删除所有已注册录像目录中超过 ${days} 天的 ${preview.deleted_count} 个录像（约 ${formatBytes(preview.freed_bytes)}）。`,
        "不会删除抓拍图片，也不会影响正在录制的片段；此操作不可恢复。",
      ].join("\n");
      const ok = await askConfirmAsync(`确认清理 ${days} 天前录像？`, msg, {
        confirmText: "确认删除",
        cancelText: "取消",
        danger: true,
        multiline: true,
      });
      if (!ok) return;
      const res = await apiJson("/api/storage/prune", {
        method: "POST",
        body: JSON.stringify({ max_days: days, max_gb: 0, dry_run: false }),
      });
      toast(`已清理 ${res.deleted_count} 个 ${days} 天前录像，释放 ${formatBytes(res.freed_bytes)}`);
      await refreshAfterPrune(res.quota_stats);
    } catch (err) {
      toast(`清理失败: ${err.message}`, "err");
    } finally {
      setPruneBusy(false);
    }
  };
  $("btnPrune7d")?.addEventListener("click", () => runPruneByDays(7));
  $("btnPrune14d")?.addEventListener("click", () => runPruneByDays(14));
  $("btnPruneNow").addEventListener("click", async () => {
    if (pruneBusy || state.settingsSaving) return;
    setPruneBusy(true);
    try {
      const days = Math.max(0, Math.floor(Number($("numQuotaDays").value || 0)));
      const gb = Math.max(0, Number($("numQuotaGb").value || 0));
      const ruleText = formatQuotaRuleSummary(days, gb);
      if (!ruleText) {
        toast("保留天数和容量上限均为 0，无需清理", "warn");
        return;
      }
      await saveSettingsPatch({
        quota_enabled: $("chkQuotaEnabled").checked,
        quota_max_days: days,
        quota_max_gb: gb,
      });
      const res = await apiJson("/api/storage/prune", { method: "POST", body: "{}" });
      if (res.deleted_count > 0) {
        toast(`已按规则（${ruleText}）删除 ${res.deleted_count} 个录像，释放 ${formatBytes(res.freed_bytes)}`);
      } else {
        toast(`无需清理：当前 ${res.remaining_count} 段共 ${formatBytes(res.remaining_bytes)}，均未满足（${ruleText}）`);
      }
      await refreshAfterPrune(res.quota_stats);
    } catch (err) {
      toast(`清理失败: ${err.message}`, "err");
    } finally {
      setPruneBusy(false);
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
      const extraMeta = [
        res.provider ? res.provider.replace(/ExecutionProvider$/, "") : "",
        Array.isArray(res.input_size) && res.input_size.length === 2 ? `${res.input_size[0]}×${res.input_size[1]}` : "",
      ].filter(Boolean).join(" · ");
      const metaPart = extraMeta ? ` · ${extraMeta}` : "";
      if (dets.length === 0) {
        $("aiTestResultText").textContent = `推理完成 (${res.ms} ms${metaPart})：当前画面未检测到目标`;
      } else {
        const summary = dets.map((d) => `${d.label}(${Math.round(d.score * 100)}%)`).join("、");
        $("aiTestResultText").textContent = `推理完成 (${res.ms} ms${metaPart})：识别到 ${summary}`;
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
  $("btnCopyFrigateTpl")?.addEventListener("click", () => {
    copyTextWithFeedback($("preFrigateTpl")?.textContent || "", "Frigate 配置模板");
  });
  $("btnCopyScryptedTpl")?.addEventListener("click", () => {
    copyTextWithFeedback($("preScryptedTpl")?.textContent || "", "Scrypted 配置模板");
  });
  // Settings Section 6: V3 Active Alert Push
  wireSecretToggle("btnToggleWecomVis", "inpWecomWebhook");
  wireSecretToggle("btnToggleFeishuVis", "inpFeishuWebhook");
  wireSecretToggle("btnToggleFeishuSecretVis", "inpFeishuSecret");
  wireSecretToggle("btnToggleFeishuAppSecretVis", "inpFeishuAppSecret");
  wireSecretToggle("btnToggleWebhookUrlVis", "inpWebhookUrl");
  wireSecretToggle("btnToggleWebhookTokenVis", "inpWebhookToken");
  wireSecretToggle("btnToggleBarkUrlVis", "inpBarkUrl");
  wireSecretToggle("btnToggleNtfyUrlVis", "inpNtfyUrl");
  wireSecretToggle("btnToggleNtfyTokenVis", "inpNtfyToken");
  wireSecretToggle("btnToggleBriefingKeyVis", "inpBriefingLlmKey");
  wireSecretToggle("btnToggleMqttPassVis", "inpMqttPass");

  $("chkNotifyEnabled")?.addEventListener("change", (e) => {
    if ($("wrapNotifyOptions")) $("wrapNotifyOptions").hidden = !e.target.checked;
  });
  $("chkNotifyAttachVideo")?.addEventListener("change", (e) => {
    if ($("wrapNotifyVideoSec")) $("wrapNotifyVideoSec").hidden = !e.target.checked;
  });
  $("chkAiTripwireEnabled")?.addEventListener("change", (e) => {
    if ($("wrapAiTripwire")) $("wrapAiTripwire").hidden = !e.target.checked;
  });
  $("btnTripwireHoriz")?.addEventListener("click", () => {
    if ($("numTripwireX1")) $("numTripwireX1").value = 10;
    if ($("numTripwireY1")) $("numTripwireY1").value = 50;
    if ($("numTripwireX2")) $("numTripwireX2").value = 90;
    if ($("numTripwireY2")) $("numTripwireY2").value = 50;
    markSectionDirty("ai");
  });
  $("btnTripwireVert")?.addEventListener("click", () => {
    if ($("numTripwireX1")) $("numTripwireX1").value = 50;
    if ($("numTripwireY1")) $("numTripwireY1").value = 10;
    if ($("numTripwireX2")) $("numTripwireX2").value = 50;
    if ($("numTripwireY2")) $("numTripwireY2").value = 90;
    markSectionDirty("ai");
  });
  $("chkNotifyOpsStorageLow")?.addEventListener("change", (e) => {
    if ($("wrapOpsMinFreeGb")) $("wrapOpsMinFreeGb").hidden = !e.target.checked;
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
  $("chkWebhookEnabled")?.addEventListener("change", (e) => {
    if ($("wrapWebhookBody")) $("wrapWebhookBody").hidden = !e.target.checked && !($("inpWebhookUrl")?.value || "").trim();
  });
  $("chkBarkEnabled")?.addEventListener("change", (e) => {
    if ($("wrapBarkBody")) $("wrapBarkBody").hidden = !e.target.checked && !($("inpBarkUrl")?.value || "").trim();
  });
  $("chkNtfyEnabled")?.addEventListener("change", (e) => {
    if ($("wrapNtfyBody")) $("wrapNtfyBody").hidden = !e.target.checked && !($("inpNtfyUrl")?.value || "").trim();
  });
  $("chkBriefingEnabled")?.addEventListener("change", (e) => {
    if ($("wrapBriefingBody")) {
      $("wrapBriefingBody").hidden =
        !e.target.checked && !Boolean($("chkBriefingLlmEnabled")?.checked) && !($("inpBriefingLlmUrl")?.value || "").trim();
    }
  });
  $("chkBriefingLlmEnabled")?.addEventListener("change", (e) => {
    if ($("wrapBriefingLlmFields")) $("wrapBriefingLlmFields").hidden = !e.target.checked;
  });
  $("chkMqttEnabled")?.addEventListener("change", (e) => {
    if ($("wrapMqttBody")) $("wrapMqttBody").hidden = !e.target.checked && !($("inpMqttHost")?.value || "").trim();
  });
  $("btnCopyHaAutomationTpl")?.addEventListener("click", () => {
    copyTextWithFeedback($("preHaAutomationTpl")?.textContent || "", "Home Assistant 自动化示例");
  });
  $("btnTestMqtt")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "测试中...";
    try {
      const res = await apiJson("/api/mqtt/test", {
        method: "POST",
        body: JSON.stringify({
          mqtt_host: ($("inpMqttHost")?.value || "").trim(),
          mqtt_port: Number($("numMqttPort")?.value || 1883),
          mqtt_tls: Boolean($("chkMqttTls")?.checked),
          mqtt_username: ($("inpMqttUser")?.value || "").trim(),
          mqtt_password: $("inpMqttPass")?.value || "",
        }),
      });
      if (res.mqtt) renderMqttStatus(res.mqtt);
      toast(res.message || "MQTT 连接测试成功", "ok");
    } catch (err) {
      toast(`MQTT 测试失败: ${err.message}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });
  $("chkBrowserNotify")?.addEventListener("change", async (e) => {
    const want = Boolean(e.target.checked);
    if (!want) {
      safeSaveBrowserNotify(false);
      renderBrowserNotifyUi();
      toast("已关闭当前浏览器桌面弹窗通知");
      return;
    }
    if (typeof Notification === "undefined") {
      e.target.checked = false;
      renderBrowserNotifyUi();
      toast("当前浏览器访问环境不支持系统通知（需 HTTPS 或 localhost）", "warn");
      return;
    }
    let perm = Notification.permission;
    if (perm === "default") {
      try {
        perm = await Notification.requestPermission();
      } catch (_err) {
        perm = Notification.permission;
      }
    }
    if (perm !== "granted") {
      e.target.checked = false;
      safeSaveBrowserNotify(false);
      renderBrowserNotifyUi();
      toast("浏览器通知权限未开启，请在地址栏网站权限中允许通知", "warn");
      return;
    }
    safeSaveBrowserNotify(true);
    renderBrowserNotifyUi();
    toast("已开启当前浏览器桌面告警通知", "ok");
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
    if ($("chkNotifyVehicle")?.checked) events.push("ai_vehicle");
    if ($("chkNotifyPackage")?.checked) events.push("ai_package");
    if ($("chkNotifyCustom")?.checked) events.push("ai_custom");
    if ($("chkNotifyMotion").checked) events.push("motion");
    if ($("chkNotifyOpsOffline")?.checked) events.push("ops_camera_offline");
    if ($("chkNotifyOpsStorageLow")?.checked) events.push("ops_storage_low");
    if ($("chkNotifyOpsReadonly")?.checked) events.push("ops_storage_readonly");
    return {
      notify_enabled: $("chkNotifyEnabled").checked,
      notify_events: events,
      ops_alert_min_free_gb: (() => {
        const raw = $("numOpsMinFreeGb")?.value?.trim() ?? "";
        if (raw === "") return 5;
        const n = Number(raw);
        return Number.isFinite(n) && n >= 0 ? n : 5;
      })(),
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
      notify_webhook_enabled: Boolean($("chkWebhookEnabled")?.checked),
      notify_webhook_url: ($("inpWebhookUrl")?.value || "").trim(),
      notify_webhook_token: ($("inpWebhookToken")?.value || "").trim(),
      notify_webhook_template: ($("inpWebhookTemplate")?.value || "").trim(),
      notify_bark_enabled: Boolean($("chkBarkEnabled")?.checked),
      notify_bark_url: ($("inpBarkUrl")?.value || "").trim(),
      notify_bark_level: $("selBarkLevel")?.value || "active",
      notify_ntfy_enabled: Boolean($("chkNtfyEnabled")?.checked),
      notify_ntfy_url: ($("inpNtfyUrl")?.value || "").trim(),
      notify_ntfy_token: ($("inpNtfyToken")?.value || "").trim(),
      briefing_enabled: Boolean($("chkBriefingEnabled")?.checked),
      briefing_time: $("inpBriefingTime")?.value || "21:00",
      briefing_only_armed: Boolean($("chkBriefingOnlyArmed")?.checked),
      briefing_attach_snapshot: $("chkBriefingAttachSnap") ? $("chkBriefingAttachSnap").checked : true,
      briefing_llm_enabled: Boolean($("chkBriefingLlmEnabled")?.checked),
      briefing_llm_url: ($("inpBriefingLlmUrl")?.value || "").trim(),
      briefing_llm_model: ($("inpBriefingLlmModel")?.value || "").trim() || "gpt-4o-mini",
      briefing_llm_api_key: ($("inpBriefingLlmKey")?.value || "").trim(),
      notify_history_retention_days: Number($("selNotifyHistoryRetention")?.value || 7),
    };
  };

  const saveSection = async (sec) => {
    if (sec === "storage") {
      const recSel = $("selRecordDir").value;
      const capSel = $("selCaptureDir").value;
      const newRecCustom = $("inpCustomRecordPath").value.trim();
      const newCapCustom = $("inpCustomCapturePath").value.trim();
      const prevSt = state.statusPayload?.settings || {};
      const droppedEntries = findDroppedCustomPaths(prevSt, newRecCustom, newCapCustom);
      if (droppedEntries.length > 0) {
        const lines = [];
        const flaggedPaths = [];
        for (const entry of droppedEntries) {
          const oldPath = entry.path;
          try {
            const info = await apiJson("/api/storage/inspect-path", {
              method: "POST",
              body: JSON.stringify({ path: oldPath }),
            });
            const vCnt = entry.losesVideos ? Number(info.video_count || 0) : 0;
            const cCnt = entry.losesCaptures ? Number(info.capture_count || 0) : 0;
            if (info.ok && (vCnt > 0 || cCnt > 0)) {
              flaggedPaths.push(oldPath);
              const detailParts = [];
              if (vCnt > 0) detailParts.push(`${vCnt} 个录像`);
              if (cCnt > 0) detailParts.push(`${cCnt} 张抓拍`);
              lines.push(
                `• ${oldPath}\n  含 ${detailParts.join("、")}（目录总计 ${formatBytes(info.total_bytes)}）`,
              );
            }
          } catch (err) {
            flaggedPaths.push(oldPath);
            lines.push(`• ${oldPath}\n  暂无法统计文件数（${err.message || "读取失败"}）`);
          }
        }
        if (lines.length > 0) {
          const msg = [
            "以下原自定义路径将被覆盖或清空，其中文件不会自动搬迁或删除；保存后对应录像/抓拍将从时间轴隐藏且不再参与配额清理：",
            "",
            ...lines,
            "",
            "如需迁移或清理，请先复制原路径并在文件管理器处理，或取消保存。",
          ].join("\n");
          const proceed = await askConfirmAsync("确认更换自定义路径？", msg, {
            confirmText: "仅切换路径",
            cancelText: "取消",
            danger: false,
            multiline: true,
            extraLabel: "复制原路径",
            onExtra: () => copyTextWithFeedback(flaggedPaths.join("\n"), "原存储路径"),
          });
          if (!proceed) return false;
        }
      }
      await saveSettingsPatch({
        same_storage_dir: $("chkSameStorageDir").checked,
        record_dir_id: recSel === "custom" ? "custom:records" : recSel,
        capture_dir_id: capSel === "custom" ? "custom:captures" : capSel,
        custom_record_path: newRecCustom,
        custom_capture_path: newCapCustom,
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
      if ($("chkAiTargetVehicle")?.checked) targets.push("vehicle");
      if ($("chkAiTargetPackage")?.checked) targets.push("package");
      if ($("chkAiTargetCustom")?.checked) targets.push("custom");
      const mode = document.querySelector('input[name="aiFilterMode"]:checked')?.value || "tag_only";
      const twEnabled = Boolean($("chkAiTripwireEnabled")?.checked);
      const clamp01 = (v, fb) => {
        const raw = String(v ?? "").trim();
        if (raw === "") return fb;
        const n = Number(raw);
        if (!Number.isFinite(n)) return fb;
        return Math.max(0, Math.min(1, n / 100));
      };
      const twLine = twEnabled
        ? [
            [clamp01($("numTripwireX1")?.value, 0.1), clamp01($("numTripwireY1")?.value, 0.5)],
            [clamp01($("numTripwireX2")?.value, 0.9), clamp01($("numTripwireY2")?.value, 0.5)],
          ]
        : (Array.isArray(state.statusPayload?.settings?.ai_tripwire_line) ? state.statusPayload.settings.ai_tripwire_line : []);
      await saveSettingsPatch({
        ai_enabled: $("chkAiEnabled").checked,
        ai_overlay_enabled: $("chkAiOverlay").checked,
        ai_model_url: $("inpAiModelUrl").value.trim(),
        ai_targets: targets.length ? targets : ["person"],
        ai_custom_classes: ($("inpAiCustomClasses")?.value || "").trim(),
        ai_dwell_sec: Number($("numAiDwellSec")?.value || 0),
        ai_tripwire_enabled: twEnabled,
        ai_tripwire_line: twLine,
        ai_confidence: Number($("rngAiConfidence").value || 0.45),
        ai_provider: $("selAiProvider")?.value || "auto",
        ai_input_size: Number($("selAiInputSize")?.value || 640),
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
    } else if (sec === "mqtt") {
      const mqttEnabled = Boolean($("chkMqttEnabled")?.checked);
      const mqttHost = ($("inpMqttHost")?.value || "").trim();
      const mqttPort = Number($("numMqttPort")?.value || 1883);
      if (mqttEnabled && !mqttHost) {
        toast("开启 Home Assistant 接入前请填写 MQTT Broker 地址", "warn");
        return false;
      }
      if (!Number.isInteger(mqttPort) || mqttPort < 1 || mqttPort > 65535) {
        toast("MQTT 端口须为 1 - 65535 之间的整数", "warn");
        return false;
      }
      await saveSettingsPatch({
        mqtt_enabled: mqttEnabled,
        mqtt_host: mqttHost,
        mqtt_port: mqttPort,
        mqtt_tls: Boolean($("chkMqttTls")?.checked),
        mqtt_username: ($("inpMqttUser")?.value || "").trim(),
        mqtt_password: $("inpMqttPass")?.value || "",
        mqtt_topic_prefix: ($("inpMqttTopicPrefix")?.value || "").trim() || "usb_camera",
        mqtt_discovery_prefix: ($("inpMqttDiscoveryPrefix")?.value || "").trim() || "homeassistant",
      });
      toast("Home Assistant MQTT 设置已保存");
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
      target.id === "chkBrowserNotify" ||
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
    if (state.settingsSaving || pruneBusy) {
      if (pruneBusy) toast("正在执行录像清理，请稍后再保存", "warn");
      return;
    }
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
          webhook_url: ($("inpWebhookUrl")?.value || "").trim(),
          webhook_token: ($("inpWebhookToken")?.value || "").trim(),
          webhook_template: ($("inpWebhookTemplate")?.value || "").trim(),
          bark_url: ($("inpBarkUrl")?.value || "").trim(),
          bark_level: $("selBarkLevel")?.value || "active",
          ntfy_url: ($("inpNtfyUrl")?.value || "").trim(),
          ntfy_token: ($("inpNtfyToken")?.value || "").trim(),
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
  $("btnTestWebhook")?.addEventListener("click", (e) => runNotifyTest("webhook", e.currentTarget));
  $("btnTestBark")?.addEventListener("click", (e) => runNotifyTest("bark", e.currentTarget));
  $("btnTestNtfy")?.addEventListener("click", (e) => runNotifyTest("ntfy", e.currentTarget));
  $("btnSendBriefingNow")?.addEventListener("click", async (e) => {
    const btnEl = e.currentTarget;
    const origText = btnEl.textContent;
    btnEl.disabled = true;
    btnEl.textContent = "生成中...";
    try {
      const draft = collectNotifyPatch();
      const res = await apiJson("/api/notify/briefing", {
        method: "POST",
        body: JSON.stringify(draft),
      });
      if (res.notify) renderNotifyStatus(res.notify, true);
      const msg = (res.results || []).map((r) => r.message).filter(Boolean).join("；") || "巡检简报已发送";
      toast(msg, res.all_ok === false ? "warn" : "ok");
    } catch (err) {
      toast(`简报推送失败: ${err.message}`, "err");
      loadStatus(false);
    } finally {
      btnEl.disabled = false;
      btnEl.textContent = origText;
    }
  });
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

}
