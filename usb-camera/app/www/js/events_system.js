import {
  $,
  apiJson,
  apiUrl,
  askConfirm,
  checkAppUpdate,
  copyTextWithFeedback,
  mediaUrl,
  refreshMediaTicket,
  renderUpdateUi,
  safeSaveToken,
  saveDismissedUpdateVersion,
  state,
  toast,
  wireDialogDismissFallback,
  wireSecretToggle,
} from "./core.js";
import {
  loadStatus,
  resumeH264PreviewIfNeeded,
  sendGridVisibility,
  stopH264Preview,
  syncGridStreams,
} from "./live.js";
import {
  formatSessionMinutes,
  hideAuthLock,
  renderPinBoxes,
  saveSettingsPatch,
  setAuthLockError,
  setUnlockMode,
  showAuthLock,
  switchSettingSection,
  switchTab,
} from "./settings.js";

export function bindSystemEvents({ onUnlocked } = {}) {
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
      if (typeof onUnlocked === "function") await onUnlocked();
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
    sendGridVisibility(isHidden);
    if (isHidden) {
      state.hiddenAt = Date.now();
      stopH264Preview(false);
      return;
    }
    const resumeLiveOnVisible = () => {
      if (state.gridMode) {
        if (!state.paused && state.activeTab === "live") syncGridStreams(false);
      } else {
        resumeH264PreviewIfNeeded();
      }
    };
    if (state.authEnabled) {
      if (!state.authUnlocked) return;
      if (state.authSessionMinutes <= 0) {
        if (state.hiddenAt > 0 && Date.now() - state.hiddenAt >= 3000) {
          safeSaveToken("", false);
          showAuthLock("");
          return;
        }
        resumeLiveOnVisible();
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
          await refreshMediaTicket();
          resumeLiveOnVisible();
        }
      } catch (_e) {}
      return;
    }
    resumeLiveOnVisible();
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
  $("btnDlgExtra")?.addEventListener("click", () => {
    if (typeof state.confirmExtraCallback === "function") state.confirmExtraCallback();
  });
  $("btnDlgConfirm").addEventListener("click", () => {
    const cb = state.confirmCallback;
    state.confirmCallback = null;
    state.confirmCancelCallback = null;
    state.confirmExtraCallback = null;
    dlgConfirm.close();
    if (cb) cb();
  });
  dlgConfirm.addEventListener("close", () => {
    if (dlgConfirm.open) return;
    const cancelCb = state.confirmCancelCallback;
    state.confirmCallback = null;
    state.confirmCancelCallback = null;
    state.confirmExtraCallback = null;
    if (typeof cancelCb === "function") cancelCb();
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
