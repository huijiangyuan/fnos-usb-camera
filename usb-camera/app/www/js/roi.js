import { $, mediaUrl, state, toast } from "./core.js";
import { markSectionDirty } from "./settings.js";

export function drawPolygonsOnCanvas(ctx, w, h, polygons, isInvert) {
  const strokeCol = isInvert ? "#fb7185" : "#60a5fa";
  const fillCol = isInvert ? "rgba(244, 63, 94, 0.24)" : "rgba(59, 130, 246, 0.26)";
  ctx.save();
  ctx.font = "600 12px -apple-system, BlinkMacSystemFont, sans-serif";
  polygons.forEach((poly, idx) => {
    if (!poly || poly.length < 3) return;
    ctx.beginPath();
    poly.forEach((pt, i) => {
      const px = pt[0] * w;
      const py = pt[1] * h;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    });
    ctx.closePath();
    ctx.fillStyle = fillCol;
    ctx.fill();
    ctx.strokeStyle = strokeCol;
    ctx.lineWidth = 2;
    ctx.stroke();

    poly.forEach((pt) => {
      ctx.beginPath();
      ctx.arc(pt[0] * w, pt[1] * h, 4, 0, Math.PI * 2);
      ctx.fillStyle = strokeCol;
      ctx.fill();
    });

    const label = `${isInvert ? "屏蔽" : "警戒"} ${idx + 1}`;
    ctx.fillStyle = strokeCol;
    ctx.fillRect(poly[0][0] * w, Math.max(0, poly[0][1] * h - 20), 56, 18);
    ctx.fillStyle = "#04060a";
    ctx.fillText(label, poly[0][0] * w + 5, Math.max(13, poly[0][1] * h - 6));
  });
  ctx.restore();
}

export function renderRoiCanvas() {
  const canvas = $("roiDrawCanvas");
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(640, Math.round(rect.width || 640));
  const h = Math.max(360, Math.round(rect.height || 360));
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, w, h);

  if (state.roiPolygonsDraft.length > 0) {
    drawPolygonsOnCanvas(ctx, w, h, state.roiPolygonsDraft, state.roiInvertDraft);
  }

  // In-progress polygon preview
  if (state.roiDrawMode === "poly" && state.roiCurrentPoly.length > 0) {
    const col = state.roiInvertDraft ? "#fda4af" : "#93c5fd";
    ctx.save();
    ctx.strokeStyle = col;
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    state.roiCurrentPoly.forEach((pt, i) => {
      const px = pt[0] * w;
      const py = pt[1] * h;
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    });
    if (state.roiHoverPt) {
      ctx.lineTo(state.roiHoverPt[0] * w, state.roiHoverPt[1] * h);
    }
    ctx.stroke();
    ctx.setLineDash([]);
    state.roiCurrentPoly.forEach((pt, i) => {
      ctx.beginPath();
      ctx.arc(pt[0] * w, pt[1] * h, i === 0 ? 6 : 4, 0, Math.PI * 2);
      ctx.fillStyle = i === 0 ? "#10b981" : col;
      ctx.fill();
    });
    ctx.restore();
  }

  // In-progress rectangle drag preview
  if (state.roiDrawMode === "rect" && state.roiRectStart && state.roiRectEnd) {
    const x1 = Math.min(state.roiRectStart[0], state.roiRectEnd[0]) * w;
    const y1 = Math.min(state.roiRectStart[1], state.roiRectEnd[1]) * h;
    const rw = Math.abs(state.roiRectEnd[0] - state.roiRectStart[0]) * w;
    const rh = Math.abs(state.roiRectEnd[1] - state.roiRectStart[1]) * h;
    ctx.save();
    ctx.fillStyle = state.roiInvertDraft ? "rgba(244, 63, 94, 0.2)" : "rgba(59, 130, 246, 0.22)";
    ctx.strokeStyle = state.roiInvertDraft ? "#fb7185" : "#60a5fa";
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 4]);
    ctx.fillRect(x1, y1, rw, rh);
    ctx.strokeRect(x1, y1, rw, rh);
    ctx.restore();
  }

  const cnt = state.roiPolygonsDraft.length;
  const modeLabel = state.roiInvertDraft ? "屏蔽区" : "警戒区";
  $("roiZoneSummary").textContent = cnt === 0
    ? "当前: 全屏侦测 (0 个自定义区域)"
    : `当前: ${modeLabel}模式 · 已绘制 ${cnt} 个区域`;
  const finishBtn = $("btnRoiFinishPoly");
  if (finishBtn) {
    finishBtn.hidden = !(state.roiDrawMode === "poly" && state.roiCurrentPoly.length >= 3);
  }
}

export function normCanvasPoint(canvas, clientX, clientY) {
  const r = canvas.getBoundingClientRect();
  const x = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
  const y = Math.max(0, Math.min(1, (clientY - r.top) / Math.max(1, r.height)));
  return [Number(x.toFixed(4)), Number(y.toFixed(4))];
}

export function commitCurrentPoly() {
  if (state.roiCurrentPoly.length >= 3) {
    if (state.roiPolygonsDraft.length >= 16) {
      toast("最多支持 16 个自定义 ROI 区域", "warn");
    } else {
      state.roiPolygonsDraft.push([...state.roiCurrentPoly]);
      markSectionDirty("motion");
    }
  }
  state.roiCurrentPoly = [];
  state.roiHoverPt = null;
  renderRoiCanvas();
}

export function refreshRoiBackground() {
  const dev = state.selectedDevice || state.cameras[0]?.device;
  if (!dev) return;
  const img = $("roiBgImg");
  img.onload = () => {
    if (img.naturalWidth > 0 && img.naturalHeight > 0 && $("roiEditorWrap")) {
      $("roiEditorWrap").style.aspectRatio = `${img.naturalWidth} / ${img.naturalHeight}`;
      setTimeout(renderRoiCanvas, 20);
    }
  };
  img.src = mediaUrl(`/api/snapshot/download?device=${encodeURIComponent(dev)}&t=${Date.now()}`);
}
