import { $, apiUrl, checkAppUpdate, refreshMediaTicket, safeSaveToken, state } from "./js/core.js";
import { loadRecentEvents, loadStatus, scanCameras, syncDrawerState } from "./js/live.js";
import { hideAuthLock, showAuthLock } from "./js/settings.js";
import { bindLiveAndTimelineEvents } from "./js/events_live.js";
import { bindSettingsEvents } from "./js/events_settings.js";
import { bindSystemEvents } from "./js/events_system.js";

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
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker
      .register("sw.js", { scope: "./" })
      .then((reg) => {
        state.swRegistration = reg;
      })
      .catch(() => {});
  }
  syncDrawerState();
  bindLiveAndTimelineEvents();
  bindSettingsEvents();
  bindSystemEvents({ onUnlocked: bootWorkspace });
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
