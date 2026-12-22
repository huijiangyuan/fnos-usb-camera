import {
  $,
  apiJson,
  askConfirm,
  downloadUrlForItem,
  ensureFreshMediaTicket,
  escapeHtml,
  formatBytes,
  formatClock,
  formatDuration,
  mediaUrl,
  primaryBadgeForItem,
  state,
  thumbUrlForItem,
  toast,
  todayDateStr,
} from "./core.js";
import { loadRecentEvents } from "./live.js";

export async function loadTimeline(append = false) {
  if (append && (state.tlLoadingMore || !state.tlHasMore)) return;
  if (append) {
    state.tlLoadingMore = true;
    const btn = $("btnLoadMoreTimeline");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "加载中...";
    }
  } else {
    state.tlOffset = 0;
  }
  try {
    const qs = new URLSearchParams();
    if (state.tlDate) qs.set("date", state.tlDate);
    if (state.tlDevice) qs.set("device", state.tlDevice);
    if (state.tlTags.length > 0) qs.set("tags", state.tlTags.join(","));
    qs.set("limit", String(state.tlLimit));
    qs.set("offset", String(append ? state.tlOffset : 0));

    const data = await apiJson(`/api/timeline?${qs.toString()}`);
    const pageItems = data.items || [];
    if (append) {
      const seen = new Set(state.tlItems.map((i) => i.id));
      pageItems.forEach((it) => {
        if (!seen.has(it.id)) {
          seen.add(it.id);
          state.tlItems.push(it);
        }
      });
    } else {
      state.tlDates = data.dates || [];
      state.tlItems = pageItems;
      state.tlRulerItems = data.ruler_items || pageItems;
      state.tlCounts = data.counts || { all: 0, snapshot: 0, manual: 0, motion: 0, schedule: 0, ai_person: 0, ai_pet: 0, ai_vehicle: 0, ai_package: 0, ai_custom: 0 };
    }
    state.tlOffset = state.tlItems.length;
    state.tlHasMore = Boolean(data.has_more);

    renderTimelineDateOptions();
    renderTagCounts();
    renderTimelineRuler();
    renderTimelineGrid();
    renderTimelinePagination();

    if (!append) {
      if (state.tlItems.length > 0) {
        const active = state.tlItems.find((i) => i.id === state.tlActiveItemId) || state.tlItems[0];
        selectTimelineItem(active, false);
      } else {
        clearTimelineViewer();
      }
    }
  } catch (err) {
    toast(`加载时间轴失败: ${err.message}`, "err");
  } finally {
    state.tlLoadingMore = false;
    const btn = $("btnLoadMoreTimeline");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "加载更多";
    }
  }
}

export function renderTimelinePagination() {
  const wrap = $("wrapLoadMoreTimeline");
  const summary = $("tlPageSummary");
  if (!wrap) return;
  const total = Number(state.tlCounts.all ?? state.tlItems.length);
  wrap.hidden = !state.tlHasMore && state.tlItems.length <= state.tlLimit;
  if (summary) {
    summary.textContent = state.tlHasMore
      ? `已加载 ${state.tlItems.length} / ${total} 条`
      : `已全部加载 (${state.tlItems.length} 条)`;
  }
  if ($("btnLoadMoreTimeline")) {
    $("btnLoadMoreTimeline").hidden = !state.tlHasMore;
  }
}

export function renderTimelineDateOptions() {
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

export function renderTagCounts() {
  document.querySelectorAll("#tagFilterBar .tag-pill").forEach((btn) => {
    const tag = btn.dataset.tag;
    const cntEl = btn.querySelector(".cnt");
    if (cntEl) cntEl.textContent = String(state.tlCounts[tag] ?? 0);
    const active = tag === "all" ? state.tlTags.length === 0 : state.tlTags.includes(tag);
    btn.classList.toggle("active", active);
  });
}

export function clearPlaybackError() {
  const errEl = $("viewerVideoError");
  if (errEl) {
    errEl.hidden = true;
    errEl.textContent = "";
  }
}

export function showPlaybackError(message, notify = true) {
  const text = message || "录像加载或播放失败，请点击「下载」使用本地播放器打开";
  const errEl = $("viewerVideoError");
  if (errEl) {
    errEl.textContent = text;
    errEl.hidden = false;
  }
  if (notify) toast(text, "err");
}

export function clearTimelineViewer() {
  $("viewerEmpty").hidden = false;
  $("viewerVideoWrap").hidden = true;
  $("viewerPhotoWrap").hidden = true;
  $("viewerMetaBar").hidden = true;
  clearPlaybackError();
  $("playbackVideo").removeAttribute("src");
  $("rulerPlayhead").hidden = true;
}

export function selectTimelineItem(item, autoplay = true) {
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
    clearPlaybackError();

    $("viewerMetaText").textContent = `${formatClock(item.start_ts)} · ${formatDuration(item.duration)} · ${formatBytes(item.size_bytes)}`;
    const baseSub = `/api/records/stream?dir=${encodeURIComponent(item.dir_id)}&name=${encodeURIComponent(item.filename)}`;
    const attachAndPlay = () => {
      if (state.tlActiveItemId !== item.id) return;
      const src = mediaUrl(baseSub);
      const currentRaw = videoEl.getAttribute("src") || "";
      if (currentRaw !== src) {
        videoEl.src = src;
        videoEl.playbackRate = Number($("selPlaybackRate").value || 1);
      }
      if (autoplay) {
        videoEl.play().catch((err) => {
          if (state.tlActiveItemId !== item.id) return;
          const name = err?.name || "";
          if (name === "AbortError" || name === "NotAllowedError") return;
          showPlaybackError(`录像播放失败（${err?.message || name || "浏览器不支持"}），可点击「下载」用本地播放器查看`);
        });
      }
    };
    if (state.authEnabled && state.authUnlocked && (!state.mediaTicket || Date.now() - (state.mediaTicketTs || 0) >= 15000)) {
      ensureFreshMediaTicket().finally(attachAndPlay);
    } else {
      attachAndPlay();
    }
  } else {
    videoEl.pause();
    videoEl.removeAttribute("src");
    clearPlaybackError();
    $("viewerVideoWrap").hidden = true;
    $("viewerPhotoWrap").hidden = false;
    $("wrapAutoNext").hidden = true;
    $("selPlaybackRate").hidden = true;
    $("btnViewerZoom").hidden = false;

    $("viewerMetaText").textContent = `${formatClock(item.start_ts)} · ${formatBytes(item.size_bytes)}`;
    $("viewerPhotoImg").src = thumbUrlForItem(item, true);
    $("rulerPlayhead").hidden = true;
  }

  document.querySelectorAll(".tl-card, .ruler-seg, .ruler-pin").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === item.id);
  });
  updateRulerPlayhead(item, 0);
}

export function stepPhoto(delta) {
  const photos = state.tlItems.filter((i) => i.kind === "snapshot");
  if (photos.length === 0) return;
  const idx = photos.findIndex((p) => p.id === state.tlActiveItemId);
  const nextIdx = idx === -1 ? 0 : (idx + delta + photos.length) % photos.length;
  selectTimelineItem(photos[nextIdx], false);
}

export function dayStartEpoch(dateStr) {
  const [y, m, d] = dateStr.split("-").map(Number);
  return new Date(y, m - 1, d, 0, 0, 0).getTime() / 1000;
}

export function renderTimelineRuler() {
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
  const rulerList = (state.tlRulerItems && state.tlRulerItems.length > 0) ? state.tlRulerItems : state.tlItems;

  rulerList.forEach((item) => {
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
      const cls = hasAi
        ? "seg-ai"
        : item.trigger === "motion"
          ? "seg-motion"
          : item.trigger === "schedule"
            ? "seg-schedule"
            : "seg-manual";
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

export function attachRulerHover(targetEl, item) {
  targetEl.addEventListener("mouseenter", (e) => {
    if (!hoverCardEl) {
      hoverCardEl = document.createElement("div");
      hoverCardEl.className = "ruler-hover-card";
      document.body.appendChild(hoverCardEl);
    }
    const badge = primaryBadgeForItem(item);
    hoverCardEl.innerHTML = `
      <img src="${escapeHtml(thumbUrlForItem(item))}" alt="" />
      <div class="hover-meta">
        <strong>${escapeHtml(formatClock(item.start_ts))}</strong>
        <span>${escapeHtml(badge.label)}</span>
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

export function positionHoverCard(e) {
  if (!hoverCardEl) return;
  const x = Math.min(window.innerWidth - 190, Math.max(8, e.clientX - 88));
  const y = Math.max(8, e.clientY - 140);
  hoverCardEl.style.left = `${x}px`;
  hoverCardEl.style.top = `${y}px`;
}

export function updateRulerPlayhead(item, offsetSec) {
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

export function renderTimelineGrid() {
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
        ${
          item.kind === "video" && !item.has_thumb
            ? '<div style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;color:var(--muted,#9aa4b2);font-size:20px;background:rgba(255,255,255,0.04);" aria-hidden="true">▶</div>'
            : `<img src="${escapeHtml(thumbUrlForItem(item))}" loading="lazy" alt="${escapeHtml(item.filename)}" />`
        }
        <span class="tl-card-dur">${escapeHtml(item.kind === "snapshot" ? "照片" : formatDuration(item.duration))}</span>
      </div>
      <div class="tl-card-body">
        <div class="tl-card-top">
          <span class="tl-card-time">${escapeHtml(formatClock(item.start_ts))}</span>
          <span class="type-badge ${escapeHtml(badge.cls)}">${escapeHtml(badge.label)}</span>
        </div>
        <div class="tl-card-foot">
          <span>${escapeHtml(formatBytes(item.size_bytes))}</span>
          <span>${escapeHtml(item.device ? item.device.replace("/dev/", "") : "-")}</span>
        </div>
      </div>
    `;
    card.addEventListener("click", () => selectTimelineItem(item, item.kind === "video"));
    grid.appendChild(card);
  });
}

export function deleteTimelineItem(item) {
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
