import { $, HISTORY_COLLAPSED_LIMIT, apiJson, state, toast } from "./core.js";

export function stopFeishuBindPolling() {
  if (state.feishuBindPollTimer) {
    clearInterval(state.feishuBindPollTimer);
    state.feishuBindPollTimer = null;
  }
}

export function renderNotifyHistoryItems(listEl, items) {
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

export function renderNotifyHistoryDom() {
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

export async function loadMoreNotifyHistory() {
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

export function renderNotifyStatus(notify, resetList = false) {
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

export function renderFeishuBotStatus(bot) {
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
