#!/usr/bin/env python3
"""Persistent on-demand YOLOv8n ONNX worker for person & pet detection."""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import time
from typing import Any

import numpy as np
import onnxruntime as ort
from PIL import Image

COCO_TARGET_MAP = {
    0: ("person", "人形"),
    1: ("vehicle", "自行车"),
    2: ("vehicle", "汽车"),
    3: ("vehicle", "摩托车"),
    5: ("vehicle", "公交车"),
    7: ("vehicle", "卡车"),
    14: ("pet", "鸟"),
    15: ("pet", "猫"),
    16: ("pet", "狗"),
    24: ("package", "背包"),
    26: ("package", "手提包"),
    28: ("package", "行李箱"),
}
_SAFE_TAG_RE = re.compile(r"^[a-z0-9_]{1,24}$")
VALID_PROVIDER_PREFS = ("auto", "cpu", "openvino", "cuda")


def normalize_input_size(raw: Any, fallback: int = 640) -> int:
    """Normalize dynamic ONNX input resolution to a 32-aligned integer in [160, 1280]."""
    try:
        if isinstance(raw, bool):
            raise ValueError("bool not allowed")
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return fallback
    if val <= 0:
        return fallback
    aligned = int(round(val / 32.0)) * 32
    return max(160, min(1280, aligned))


def select_execution_providers(available: list[str] | None, preferred: str = "auto") -> list[str]:
    """Choose ordered ONNX Runtime ExecutionProviders with guaranteed CPU fallback."""
    pref = str(preferred or "auto").strip().lower()
    avail = [str(p) for p in (available or []) if str(p)]
    if pref == "cpu":
        ordered = ["CPUExecutionProvider"]
    elif pref == "openvino":
        ordered = [p for p in ("OpenVINOExecutionProvider", "CPUExecutionProvider") if p in avail]
    elif pref == "cuda":
        ordered = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in avail]
    else:
        ordered = [
            p
            for p in ("CUDAExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider")
            if p in avail
        ]
    if "CPUExecutionProvider" not in ordered:
        ordered.append("CPUExecutionProvider")
    return ordered


def resolve_input_hw(input_shape: Any, fallback_size: int = 640) -> tuple[int, int, bool]:
    """Inspect ONNX NCHW input shape -> ``(height, width, is_dynamic)``."""
    fb = normalize_input_size(fallback_size, 640)
    if isinstance(input_shape, (list, tuple)) and len(input_shape) >= 4:
        h_dim, w_dim = input_shape[2], input_shape[3]
        if (
            isinstance(h_dim, int)
            and not isinstance(h_dim, bool)
            and 64 <= h_dim <= 2048
            and isinstance(w_dim, int)
            and not isinstance(w_dim, bool)
            and 64 <= w_dim <= 2048
        ):
            return int(h_dim), int(w_dim), False
    return fb, fb, True


def parse_custom_class_map(raw_map: Any) -> dict[int, tuple[str, str]]:
    """Validate optional custom class mapping dict/JSON into ``{class_id: (tag, label)}``."""
    if not raw_map:
        return {}
    items: list[tuple[Any, Any]] = []
    if isinstance(raw_map, dict):
        items = list(raw_map.items())
    elif isinstance(raw_map, list):
        for entry in raw_map:
            if isinstance(entry, dict) and "id" in entry:
                items.append((entry["id"], [entry.get("tag") or "custom", entry.get("label") or ""]))
    parsed: dict[int, tuple[str, str]] = {}
    for k, v in items[:64]:
        try:
            cid = int(k)
        except (TypeError, ValueError):
            continue
        if cid < 0 or cid >= 1000:
            continue
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            raw_tag, raw_label = str(v[0] or "custom").strip().lower(), str(v[1] or "").strip()[:20]
        else:
            raw_tag, raw_label = "custom", str(v or "").strip()[:20]
        tag = raw_tag if _SAFE_TAG_RE.match(raw_tag) else "custom"
        label = raw_label or f"目标{cid}"
        parsed[cid] = (tag, label)
    return parsed


def letterbox_rgb(
    img: Image.Image,
    target_size: int | tuple[int, int] = 640,
) -> tuple[np.ndarray, float, float, float]:
    if isinstance(target_size, (tuple, list)) and len(target_size) >= 2:
        target_h = max(64, int(target_size[0]))
        target_w = max(64, int(target_size[1]))
    else:
        target_h = target_w = max(64, int(target_size))
    w, h = img.size
    scale = min(target_w / max(1, w), target_h / max(1, h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

    canvas = Image.new("RGB", (target_w, target_h), (114, 114, 114))
    pad_x = (target_w - new_w) // 2
    pad_y = (target_h - new_h) // 2
    canvas.paste(resized, (pad_x, pad_y))

    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    chw = np.transpose(arr, (2, 0, 1))[None, ...]  # (1, 3, H, W)
    return np.ascontiguousarray(chw), scale, float(pad_x), float(pad_y)


def nms_boxes(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.45) -> list[int]:
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[order[1:]] - inter
        iou = np.where(union > 0, inter / union, 0.0)
        inds = np.where(iou <= iou_thresh)[0]
        order = order[inds + 1]
    return keep


def run_detect(
    session: ort.InferenceSession,
    input_name: str,
    jpeg_bytes: bytes,
    conf_thresh: float,
    targets: set[str],
    custom_map: dict[int, tuple[str, str]] | None = None,
    input_hw: tuple[int, int] = (640, 640),
    active_provider: str = "CPUExecutionProvider",
) -> dict[str, Any]:
    t0 = time.monotonic()
    in_h, in_w = max(64, int(input_hw[0])), max(64, int(input_hw[1]))
    img = Image.open(io.BytesIO(jpeg_bytes))
    try:
        img.draft("RGB", (in_w, in_h))
    except Exception:
        pass
    img = img.convert("RGB")
    orig_w, orig_h = img.size
    tensor, scale, pad_x, pad_y = letterbox_rgb(img, (in_h, in_w))

    raw_out = session.run(None, {input_name: tensor})[0]
    pred = np.squeeze(raw_out)
    meta = {"provider": active_provider, "input_size": [in_w, in_h]}
    if pred.ndim != 2:
        return {"ok": True, "detections": [], "tags": [], "ms": 0, **meta}
    if pred.shape[0] < pred.shape[1] and pred.shape[0] >= 5 and pred.shape[0] <= 256:
        pred = pred.T  # (N, 4 + num_classes)

    num_classes = int(pred.shape[1]) - 4
    if num_classes <= 0:
        return {"ok": True, "detections": [], "tags": [], "ms": 0, **meta}

    active_map = custom_map if custom_map else COCO_TARGET_MAP
    target_cids = [
        cid
        for cid, (tag, _lbl) in active_map.items()
        if 0 <= cid < num_classes and (tag in targets or (custom_map and "custom" in targets))
    ]
    if not target_cids:
        return {"ok": True, "detections": [], "tags": [], "ms": 0, **meta}

    cls_scores = pred[:, 4 : 4 + num_classes]
    sub_scores = cls_scores[:, target_cids]
    best_rel_idx = np.argmax(sub_scores, axis=1)
    best_scores = sub_scores[np.arange(len(sub_scores)), best_rel_idx]
    mask = best_scores >= conf_thresh
    if not np.any(mask):
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {"ok": True, "detections": [], "tags": [], "ms": ms, **meta}

    filtered = pred[mask]
    f_scores = best_scores[mask]
    f_cids = np.array(target_cids)[best_rel_idx[mask]]

    cx, cy, bw, bh = filtered[:, 0], filtered[:, 1], filtered[:, 2], filtered[:, 3]
    x1 = (cx - bw / 2.0 - pad_x) / scale / max(1, orig_w)
    y1 = (cy - bh / 2.0 - pad_y) / scale / max(1, orig_h)
    x2 = (cx + bw / 2.0 - pad_x) / scale / max(1, orig_w)
    y2 = (cy + bh / 2.0 - pad_y) / scale / max(1, orig_h)
    boxes = np.stack([np.clip(x1, 0, 1), np.clip(y1, 0, 1), np.clip(x2, 0, 1), np.clip(y2, 0, 1)], axis=1)

    keep = nms_boxes(boxes, f_scores, iou_thresh=0.45)
    detections: list[dict[str, Any]] = []
    tags_seen: list[str] = []
    for idx in keep[:15]:
        cid = int(f_cids[idx])
        tag, label = active_map[cid]
        score = round(float(f_scores[idx]), 3)
        bx = [round(float(v), 4) for v in boxes[idx]]
        detections.append({"tag": tag, "label": label, "class_id": cid, "score": score, "bbox": bx})
        if tag not in tags_seen:
            tags_seen.append(tag)

    ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {"ok": True, "detections": detections, "tags": tags_seen, "ms": ms, **meta}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider", default="auto")
    parser.add_argument("--imgsz", type=int, default=640)
    args = parser.parse_args()

    opts = ort.SessionOptions()
    cpu_cnt = os.cpu_count() or 2
    opts.intra_op_num_threads = max(2, min(4, cpu_cnt // 2))
    opts.inter_op_num_threads = 1
    avail_fn = getattr(ort, "get_available_providers", None)
    available = list(avail_fn() or ["CPUExecutionProvider"]) if callable(avail_fn) else ["CPUExecutionProvider"]
    providers = select_execution_providers(available, args.provider)
    try:
        session = ort.InferenceSession(args.model, sess_options=opts, providers=providers)
    except Exception:
        if providers == ["CPUExecutionProvider"]:
            raise
        providers = ["CPUExecutionProvider"]
        session = ort.InferenceSession(args.model, sess_options=opts, providers=providers)

    sess_provs_fn = getattr(session, "get_providers", None)
    sess_provs = list(sess_provs_fn() or providers) if callable(sess_provs_fn) else providers
    active_provider = str(sess_provs[0]) if sess_provs else "CPUExecutionProvider"
    inp0 = session.get_inputs()[0]
    input_name = inp0.name
    in_h, in_w, is_dynamic = resolve_input_hw(getattr(inp0, "shape", None), args.imgsz)

    ready_payload = {
        "ready": True,
        "provider": active_provider,
        "available_providers": available,
        "input_size": [in_w, in_h],
        "dynamic_input": is_dynamic,
    }
    sys.stdout.buffer.write((json.dumps(ready_payload) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()

    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        raw_line = stdin_buf.readline()
        if not raw_line:
            break
        raw = raw_line.decode("utf-8", errors="replace").strip()
        if not raw:
            continue
        if raw.startswith("BIN "):
            parts = raw.split(" ", 4)
            try:
                byte_len = int(parts[1])
                if byte_len < 0 or byte_len > 32 * 1024 * 1024:
                    raise ValueError(f"invalid frame length: {byte_len}")
                # Drain frame payload first so malformed metadata never desynchronizes the pipe
                jpeg_bytes = stdin_buf.read(byte_len)
                if len(jpeg_bytes) != byte_len:
                    res = {"ok": False, "error": "incomplete frame payload", "detections": [], "tags": []}
                else:
                    conf = float(parts[2]) if len(parts) > 2 else 0.45
                    targets_str = parts[3] if len(parts) > 3 else "person,pet"
                    targets = {t.strip() for t in targets_str.split(",") if t.strip()} or {"person", "pet"}
                    custom_map: dict[int, tuple[str, str]] = {}
                    if len(parts) > 4 and parts[4]:
                        decoded = base64.b64decode(parts[4]).decode("utf-8", errors="ignore")
                        custom_map = parse_custom_class_map(json.loads(decoded))
                    res = run_detect(session, input_name, jpeg_bytes, conf, targets, custom_map=custom_map or None, input_hw=(in_h, in_w), active_provider=active_provider)
            except Exception as exc:
                res = {"ok": False, "error": str(exc), "detections": [], "tags": []}
            stdout_buf.write((json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout_buf.flush()
            continue

        try:
            req = json.loads(raw)
        except Exception as exc:
            stdout_buf.write((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
            stdout_buf.flush()
            continue

        if req.get("cmd") == "quit":
            break

        try:
            jpeg_bytes = base64.b64decode(req["jpeg_b64"])
            conf = float(req.get("conf", 0.45))
            targets = set(req.get("targets") or ["person", "pet"])
            custom_map = parse_custom_class_map(req.get("custom_map"))
            res = run_detect(session, input_name, jpeg_bytes, conf, targets, custom_map=custom_map or None, input_hw=(in_h, in_w), active_provider=active_provider)
        except Exception as exc:
            res = {"ok": False, "error": str(exc), "detections": [], "tags": []}

        stdout_buf.write((json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8"))
        stdout_buf.flush()


if __name__ == "__main__":
    main()
