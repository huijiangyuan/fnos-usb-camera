"""MP4 recorder (multi-GPU hardware/CPU encoder), ROI + light-suppression motion detector, and -lowres 3 sampler."""

from __future__ import annotations

from collections import deque
import os
import queue
import select
import struct
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from diag_logger import log_debug_event
from gpu_manager import build_hw_env
from storage import StorageLocation, StorageManager, scale_jpeg_bytes

AUDIO_SAMPLE_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_SILENCE_100MS = b"\x00" * (AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * 2 // 10)  # 3200B = 100ms (>1 AAC frame)

_JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
}


def parse_jpeg_size(jpeg_bytes: bytes) -> tuple[int, int]:
    """Parse (width, height) from JPEG SOF header without external dependencies."""
    n = len(jpeg_bytes)
    if n < 4 or jpeg_bytes[0] != 0xFF or jpeg_bytes[1] != 0xD8:
        return 0, 0
    pos = 2
    while pos + 4 <= n:
        if jpeg_bytes[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and jpeg_bytes[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = jpeg_bytes[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
            continue
        if marker == 0xDA:  # Start of Scan — no SOF beyond here
            break
        if pos + 2 > n:
            break
        seg_len = (jpeg_bytes[pos] << 8) | jpeg_bytes[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
            height, width = struct.unpack(">HH", jpeg_bytes[pos + 3 : pos + 7])
            if width > 0 and height > 0:
                return int(width), int(height)
        pos += seg_len
    return 0, 0


def _ebml_vint_size(n: int) -> bytes:
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return struct.pack(">H", 0x4000 | n)
    if n < 0x1FFFFF:
        return struct.pack(">I", 0x200000 | n)[1:]
    if n < 0x0FFFFFFF:
        return struct.pack(">I", 0x10000000 | n)
    raise ValueError(f"EBML payload too large: {n}")


def _ebml_el(eid: bytes, payload: bytes) -> bytes:
    return eid + _ebml_vint_size(len(payload)) + payload


def _ebml_uint(eid: bytes, val: int) -> bytes:
    b = b"\x00" if val <= 0 else val.to_bytes((val.bit_length() + 7) // 8, "big")
    return _ebml_el(eid, b)


def _ebml_float64(eid: bytes, val: float) -> bytes:
    return _ebml_el(eid, struct.pack(">d", float(val)))


class MkvStreamMuxer:
    """Minimal pure-Python Matroska streaming muxer for V_MJPEG + optional A_PCM/INT/LIT with ms PTS."""

    def __init__(
        self,
        width: int,
        height: int,
        has_audio: bool = False,
        sample_rate: int = AUDIO_SAMPLE_RATE,
        channels: int = AUDIO_CHANNELS,
    ) -> None:
        self.width = max(16, int(width or 1280))
        self.height = max(16, int(height or 720))
        self.has_audio = bool(has_audio)
        self.sample_rate = int(sample_rate or AUDIO_SAMPLE_RATE)
        self.channels = int(channels or AUDIO_CHANNELS)
        self._cluster_ts: int | None = None

    def header(self) -> bytes:
        ebml_hdr = _ebml_el(
            b"\x1a\x45\xdf\xa3",
            _ebml_uint(b"\x42\x86", 1)
            + _ebml_uint(b"\x42\xf7", 1)
            + _ebml_uint(b"\x42\xf2", 4)
            + _ebml_uint(b"\x42\xf3", 8)
            + _ebml_el(b"\x42\x82", b"matroska")
            + _ebml_uint(b"\x42\x87", 4)
            + _ebml_uint(b"\x42\x85", 2),
        )
        # Segment with unknown size (streaming mode)
        seg_hdr = b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"
        info = _ebml_el(
            b"\x15\x49\xa9\x66",
            _ebml_uint(b"\x2a\xd7\xb1", 1_000_000)  # TimecodeScale = 1ms
            + _ebml_el(b"\x4d\x80", b"fnos-usb-camera"),
        )
        v_video = _ebml_el(
            b"\xe0",
            _ebml_uint(b"\xb0", self.width) + _ebml_uint(b"\xba", self.height),
        )
        track1 = _ebml_el(
            b"\xae",
            _ebml_uint(b"\xd7", 1)
            + _ebml_uint(b"\x73\xc5", 1)
            + _ebml_uint(b"\x83", 1)  # Video
            + _ebml_el(b"\x86", b"V_MJPEG")
            + v_video,
        )
        tracks_payload = track1
        if self.has_audio:
            a_info = _ebml_el(
                b"\xe1",
                _ebml_float64(b"\xb5", float(self.sample_rate))
                + _ebml_uint(b"\x9f", self.channels)
                + _ebml_uint(b"\x62\x64", 16),
            )
            track2 = _ebml_el(
                b"\xae",
                _ebml_uint(b"\xd7", 2)
                + _ebml_uint(b"\x73\xc5", 2)
                + _ebml_uint(b"\x83", 2)  # Audio
                + _ebml_el(b"\x86", b"A_PCM/INT/LIT")
                + a_info,
            )
            tracks_payload += track2
        tracks = _ebml_el(b"\x16\x54\xae\x6b", tracks_payload)
        return ebml_hdr + seg_hdr + info + tracks

    def packet(self, track_num: int, pts_ms: int, payload: bytes) -> bytes:
        pts_ms = max(0, int(pts_ms))
        out = bytearray()
        if (
            self._cluster_ts is None
            or pts_ms < self._cluster_ts - 5000
            or (pts_ms - self._cluster_ts) >= 20000
        ):
            self._cluster_ts = pts_ms
            # Cluster with unknown size + Cluster Timecode
            out.extend(b"\x1f\x43\xb6\x75\x01\xff\xff\xff\xff\xff\xff\xff")
            out.extend(_ebml_uint(b"\xe7", self._cluster_ts))
        rel = max(-32768, min(32767, pts_ms - self._cluster_ts))
        block = bytes([0x80 | track_num]) + struct.pack(">hB", rel, 0x80) + payload
        out.extend(_ebml_el(b"\xa3", block))
        return bytes(out)


def _point_in_polygon(x: float, y: float, poly: list[list[float]]) -> bool:
    """Ray-casting point-in-polygon check in normalized [0, 1] coordinates."""
    n = len(poly)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i][0], poly[i][1]
        xj, yj = poly[j][0], poly[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


class MotionDetector:
    """Zero-dependency motion detector on 64x48 grayscale frames with custom ROI polygons, 8x6 fallback & light suppression."""

    FRAME_WIDTH = 64
    FRAME_HEIGHT = 48
    FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT
    ROI_COLS = 8
    ROI_ROWS = 6

    def __init__(
        self,
        sensitivity: int = 55,
        roi_mask: list[int] | None = None,
        light_suppression: bool = True,
        roi_polygons: list[list[list[float]]] | None = None,
        roi_invert: bool = False,
    ) -> None:
        self.sensitivity = max(1, min(100, int(sensitivity)))
        self.light_suppression = bool(light_suppression)
        self._roi_mask: list[int] = [1] * (self.ROI_COLS * self.ROI_ROWS)
        self._roi_polygons: list[list[list[float]]] = []
        self._roi_invert: bool = bool(roi_invert)
        self._active_indices: list[int] = list(range(self.FRAME_BYTES))
        self._active_pairs: list[tuple[int, int]] = []
        self.set_roi_mask(roi_mask)
        if roi_polygons is not None:
            self.set_roi_polygons(roi_polygons, invert=roi_invert)

        self._prev_frame: bytes | None = None
        self._last_score: float = 0.0
        self._last_changed_ratio: float = 0.0
        self._last_motion_ts: float = 0.0

    def set_sensitivity(self, sensitivity: int) -> None:
        self.sensitivity = max(1, min(100, int(sensitivity)))

    def set_light_suppression(self, enabled: bool) -> None:
        self.light_suppression = bool(enabled)

    def set_roi_mask(self, roi_mask: list[int] | None) -> None:
        if isinstance(roi_mask, list) and len(roi_mask) == self.ROI_COLS * self.ROI_ROWS:
            normalized = [1 if int(bool(v)) else 0 for v in roi_mask]
            if not any(normalized):
                normalized = [1] * (self.ROI_COLS * self.ROI_ROWS)
        else:
            normalized = [1] * (self.ROI_COLS * self.ROI_ROWS)
        self._roi_mask = normalized
        self._rebuild_active_indices()

    def set_roi_polygons(self, polygons: list[list[list[float]]] | None, invert: bool = False) -> None:
        cleaned: list[list[list[float]]] = []
        if isinstance(polygons, list):
            for poly in polygons[:16]:
                if isinstance(poly, list) and len(poly) >= 3:
                    pts = [[float(p[0]), float(p[1])] for p in poly if isinstance(p, (list, tuple)) and len(p) >= 2]
                    if len(pts) >= 3:
                        cleaned.append(pts)
        self._roi_polygons = cleaned
        self._roi_invert = bool(invert)
        self._rebuild_active_indices()

    def _rebuild_active_pairs(self) -> None:
        w = self.FRAME_WIDTH
        self._active_pairs = [
            (idx, ((idx // w) >> 2) * 16 + ((idx % w) >> 2))
            for idx in self._active_indices
        ]

    def _rebuild_active_indices(self) -> None:
        if self._roi_polygons:
            indices: list[int] = []
            for y in range(self.FRAME_HEIGHT):
                ny = (y + 0.5) / self.FRAME_HEIGHT
                row_offset = y * self.FRAME_WIDTH
                for x in range(self.FRAME_WIDTH):
                    nx = (x + 0.5) / self.FRAME_WIDTH
                    inside_any = any(_point_in_polygon(nx, ny, p) for p in self._roi_polygons)
                    keep = (not inside_any) if self._roi_invert else inside_any
                    if keep:
                        indices.append(row_offset + x)
            self._active_indices = indices or list(range(self.FRAME_BYTES))
            self._rebuild_active_pairs()
            return

        if all(self._roi_mask):
            self._active_indices = list(range(self.FRAME_BYTES))
            self._rebuild_active_pairs()
            return
        indices = []
        cell_w = self.FRAME_WIDTH // self.ROI_COLS
        cell_h = self.FRAME_HEIGHT // self.ROI_ROWS
        for y in range(self.FRAME_HEIGHT):
            row_offset = y * self.FRAME_WIDTH
            cy = min(self.ROI_ROWS - 1, y // cell_h)
            for x in range(self.FRAME_WIDTH):
                cx = min(self.ROI_COLS - 1, x // cell_w)
                if self._roi_mask[cy * self.ROI_COLS + cx]:
                    indices.append(row_offset + x)
        self._active_indices = indices or list(range(self.FRAME_BYTES))
        self._rebuild_active_pairs()

    def has_roi(self) -> bool:
        return bool(self._roi_polygons) or (not all(self._roi_mask))

    def point_in_roi(self, nx: float, ny: float) -> bool:
        x = max(0.0, min(1.0, float(nx)))
        y = max(0.0, min(1.0, float(ny)))
        if self._roi_polygons:
            inside_any = any(_point_in_polygon(x, y, p) for p in self._roi_polygons)
            return (not inside_any) if self._roi_invert else inside_any
        if not all(self._roi_mask):
            cx = min(self.ROI_COLS - 1, max(0, int(x * self.ROI_COLS)))
            cy = min(self.ROI_ROWS - 1, max(0, int(y * self.ROI_ROWS)))
            return bool(self._roi_mask[cy * self.ROI_COLS + cx])
        return True

    def bbox_in_roi(self, bbox: list[float] | tuple[float, ...] | None) -> bool:
        if not self.has_roi():
            return True
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            return False
        try:
            x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        except (TypeError, ValueError):
            return False
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        return self.point_in_roi(cx, cy) or self.point_in_roi(cx, y2)

    def reset(self) -> None:
        self._prev_frame = None
        self._last_score = 0.0
        self._last_changed_ratio = 0.0

    def process_frame(self, gray_frame: bytes, now: float | None = None) -> dict[str, Any]:
        pixel_thresh = max(10, int(46 - (self.sensitivity * 0.34)))
        ratio_thresh = max(0.006, 0.105 - (self.sensitivity * 0.00097))
        ratio_thresh_pct = round(ratio_thresh * 100.0, 2)
        roi_active_pct = round((len(self._active_indices) / self.FRAME_BYTES) * 100.0, 1)

        if len(gray_frame) != self.FRAME_BYTES:
            return {
                "triggered": False,
                "score": 0.0,
                "changed_ratio": 0.0,
                "light_jump": False,
                "global_shift": 0.0,
                "boxes": [],
                "ratio_thresh": ratio_thresh_pct,
                "pixel_thresh": pixel_thresh,
                "roi_active_pct": roi_active_pct,
            }

        now_ts = now if now is not None else time.time()
        if self._prev_frame is None:
            self._prev_frame = gray_frame
            return {
                "triggered": False,
                "score": 0.0,
                "changed_ratio": 0.0,
                "light_jump": False,
                "global_shift": 0.0,
                "boxes": [],
                "ratio_thresh": ratio_thresh_pct,
                "pixel_thresh": pixel_thresh,
                "roi_active_pct": roi_active_pct,
            }

        prev = self._prev_frame
        pairs = self._active_pairs
        changed = 0
        pos_changes = 0
        neg_changes = 0
        total_diff = 0
        signed_sum = 0
        grid_cols = 16
        grid_rows = 12
        cell_counts = [0] * (grid_cols * grid_rows)

        for idx, cell_i in pairs:
            a = prev[idx]
            b = gray_frame[idx]
            signed = b - a
            signed_sum += signed
            if signed >= 0:
                d = signed
                if d >= pixel_thresh:
                    changed += 1
                    pos_changes += 1
                    cell_counts[cell_i] += 1
            else:
                d = -signed
                if d >= pixel_thresh:
                    changed += 1
                    neg_changes += 1
                    cell_counts[cell_i] += 1
            total_diff += d

        self._prev_frame = gray_frame
        active_count = max(1, len(pairs))
        changed_ratio = changed / active_count
        mean_diff = total_diff / active_count

        # Detect sudden uniform lighting jumps (e.g. room lights switched on/off)
        light_jump = False
        if self.light_suppression and changed_ratio >= 0.65:
            dominant = max(pos_changes, neg_changes) / max(1, changed)
            if dominant >= 0.85:
                light_jump = True

        # Compensate moderate global AE/AWB brightness drift within ROI via O(N) median shift
        global_shift = 0.0
        if self.light_suppression and (not light_jump) and changed > 0 and abs(signed_sum / active_count) >= 2.0:
            hist = [0] * 511
            for idx, _cell_i in pairs:
                hist[gray_frame[idx] - prev[idx] + 255] += 1
            half_rank = (active_count - 1) // 2 + 1
            acc = 0
            median_shift = 0
            for bkt, cnt in enumerate(hist):
                acc += cnt
                if acc >= half_rank:
                    median_shift = bkt - 255
                    break
            if abs(median_shift) >= 3:
                global_shift = float(median_shift)
                changed = 0
                pos_changes = 0
                neg_changes = 0
                total_diff = 0
                cell_counts = [0] * (grid_cols * grid_rows)
                for idx, cell_i in pairs:
                    signed_adj = (gray_frame[idx] - prev[idx]) - median_shift
                    if signed_adj >= 0:
                        d = signed_adj
                        if d >= pixel_thresh:
                            changed += 1
                            pos_changes += 1
                            cell_counts[cell_i] += 1
                    else:
                        d = -signed_adj
                        if d >= pixel_thresh:
                            changed += 1
                            neg_changes += 1
                            cell_counts[cell_i] += 1
                    total_diff += d
                changed_ratio = changed / active_count
                mean_diff = total_diff / active_count

        score = min(100.0, round((changed_ratio / max(0.001, ratio_thresh)) * 50.0, 1))
        triggered = (not light_jump) and changed_ratio >= ratio_thresh and mean_diff >= 1.2

        boxes: list[dict[str, Any]] = []
        if (not light_jump) and changed > 0:
            min_hits = 2 if any(c >= 2 for c in cell_counts) else 1
            visited = [False] * (grid_cols * grid_rows)
            for gy in range(grid_rows):
                for gx in range(grid_cols):
                    start_i = gy * grid_cols + gx
                    if visited[start_i] or cell_counts[start_i] < min_hits:
                        continue
                    visited[start_i] = True
                    q = deque([(gx, gy)])
                    min_x = max_x = gx
                    min_y = max_y = gy
                    comp_cells = 0
                    while q:
                        cx, cy = q.popleft()
                        comp_cells += 1
                        if cx < min_x:
                            min_x = cx
                        if cx > max_x:
                            max_x = cx
                        if cy < min_y:
                            min_y = cy
                        if cy > max_y:
                            max_y = cy
                        for dy in (-1, 0, 1):
                            for dx in (-1, 0, 1):
                                if dx == 0 and dy == 0:
                                    continue
                                nx, ny = cx + dx, cy + dy
                                if 0 <= nx < grid_cols and 0 <= ny < grid_rows:
                                    ni = ny * grid_cols + nx
                                    if not visited[ni] and cell_counts[ni] >= min_hits:
                                        visited[ni] = True
                                        q.append((nx, ny))
                    bbox = [
                        round(min_x / grid_cols, 4),
                        round(min_y / grid_rows, 4),
                        round((max_x + 1) / grid_cols, 4),
                        round((max_y + 1) / grid_rows, 4),
                    ]
                    boxes.append({"bbox": bbox, "cells": comp_cells})
            boxes.sort(key=lambda b: (b["bbox"][2] - b["bbox"][0]) * (b["bbox"][3] - b["bbox"][1]), reverse=True)
            boxes = boxes[:6]

        self._last_score = score
        self._last_changed_ratio = round(changed_ratio * 100.0, 2)
        if triggered:
            self._last_motion_ts = now_ts

        return {
            "triggered": triggered,
            "light_jump": light_jump,
            "global_shift": round(global_shift, 1),
            "score": score,
            "changed_ratio": self._last_changed_ratio,
            "ratio_thresh": ratio_thresh_pct,
            "pixel_thresh": pixel_thresh,
            "roi_active_pct": roi_active_pct,
            "boxes": boxes,
            "last_motion_ts": self._last_motion_ts,
        }


class Mp4Recorder:
    """Writes timestamped JPEG frames (+ optional PCM audio) into a crash-safe fragmented MP4."""

    def __init__(
        self,
        ffmpeg_bin: str,
        device: str,
        camera_name: str,
        trigger: str,
        loc: StorageLocation,
        storage: StorageManager,
        prebuffer_frames: list[Any] | None = None,
        encoder_cfg: dict[str, Any] | None = None,
        prebuffer_audio: list[tuple[float, bytes]] | None = None,
        audio_channel: Any | None = None,
        width: int = 0,
        height: int = 0,
        fps: int = 15,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.device = device
        self.camera_name = camera_name
        self.trigger = trigger  # "manual" | "motion" | "ai" | "schedule"
        self.loc = loc
        self.storage = storage
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.fps = max(1, int(fps or 15))

        cfg = encoder_cfg or {"encoder": "libx264", "device": ""}
        self.encoder = str(cfg.get("encoder") or "libx264")
        self._enc_dev = str(cfg.get("device") or "")
        self._audio_channel = audio_channel
        self._audio_sub_id = ""
        self.has_audio = bool(audio_channel is not None or prebuffer_audio)

        now_ts = time.time()
        trigger_mono = time.monotonic()
        dt = datetime.fromtimestamp(now_ts)
        prefix = (
            "SCH"
            if trigger == "schedule"
            else ("MD" if trigger == "motion" else ("AI" if trigger == "ai" else "REC"))
        )
        dev_tag = Path(device).name or "cam"
        self.filename = f"{prefix}_{dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}.mp4"
        out_dir = Path(loc.path)
        out_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir = out_dir / ".thumbs"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.filepath = out_dir / self.filename

        suffix_idx = 1
        while self.filepath.exists():
            self.filename = f"{prefix}_{dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}_{suffix_idx}.mp4"
            self.filepath = out_dir / self.filename
            suffix_idx += 1

        self.thumb_path = self.thumbs_dir / f"{self.filepath.stem}.jpg"
        self.start_ts = now_ts
        self.date_str = dt.strftime("%Y-%m-%d")
        self._thumb_saved = False
        self._queue: queue.Queue[tuple[int, float, bytes] | None] = queue.Queue(maxsize=240)
        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._writer_thread: threading.Thread | None = None
        self._frames_written = 0
        self._audio_chunks_written = 0
        self._closed = False
        self._fallback_attempted = False

        self._ai_lock = threading.Lock()
        self._ai_tags: set[str] = set()
        self._ai_confidence: float = 0.0

        # Normalize prebuffer video frames (supports both [(ts_mono, jpeg), ...] and legacy [jpeg, ...])
        pre_video: list[tuple[float, bytes]] = []
        if prebuffer_frames:
            n_pre = len(prebuffer_frames)
            step = 1.0 / float(self.fps)
            for idx, item in enumerate(prebuffer_frames):
                if isinstance(item, tuple) and len(item) == 2:
                    ts_val, frame_b = float(item[0]), item[1]
                else:
                    ts_val = trigger_mono - (n_pre - idx) * step
                    frame_b = item
                if frame_b:
                    pre_video.append((ts_val, frame_b))

        self._initial_packets: list[tuple[float, int, bytes]] = []
        self._origin_mono: float | None = None
        self._prebuffer_span_sec: float = 0.0

        if pre_video:
            first_v_ts = pre_video[0][0]
            self._origin_mono = first_v_ts
            self._prebuffer_span_sec = min(15.0, max(0.0, trigger_mono - first_v_ts))
            self._save_thumb_once(pre_video[0][1])
            for ts_v, fb in pre_video:
                self._initial_packets.append((ts_v, 1, fb))
            if prebuffer_audio:
                min_a_ts = first_v_ts - 0.1
                for ts_a, ab in prebuffer_audio:
                    if ab and ts_a >= min_a_ts:
                        self._initial_packets.append((ts_a, 2, ab))
                        if ts_a < self._origin_mono:
                            self._origin_mono = ts_a
        elif prebuffer_audio:
            for ts_a, ab in prebuffer_audio:
                if ab:
                    self._initial_packets.append((ts_a, 2, ab))

        self._initial_packets.sort(key=lambda item: (item[0], item[1]))

        self._proc = self._spawn_ffmpeg(self.encoder, self._enc_dev)
        if self._audio_channel is not None:
            self._audio_sub_id = f"rec:{self.filename}:{id(self)}"
            try:
                self._audio_channel.subscribe(self._audio_sub_id, callback=self.push_audio)
            except Exception as exc:
                log_debug_event("record", f"audio subscribe failed {self.filename}: {exc}")
                self._audio_sub_id = ""

        self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._writer_thread.start()

    def _spawn_ffmpeg(self, encoder: str, enc_dev: str) -> subprocess.Popen[bytes]:
        cmd, proc_env = self.build_command(
            self.ffmpeg_bin,
            encoder,
            enc_dev,
            self.filepath,
            has_audio=self.has_audio,
        )
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=proc_env,
        )

    @staticmethod
    def build_command(
        ffmpeg_bin: str,
        encoder: str,
        enc_dev: str,
        filepath: Path,
        has_audio: bool = False,
    ) -> tuple[list[str], dict[str, str] | None]:
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
        proc_env: dict[str, str] | None = None

        if encoder == "h264_vaapi" and enc_dev:
            cmd.extend(["-vaapi_device", enc_dev])
            proc_env = build_hw_env()
        elif encoder == "h264_qsv" and enc_dev:
            cmd.extend(["-init_hw_device", f"qsv=hw:{enc_dev}", "-filter_hw_device", "hw"])
            proc_env = build_hw_env()

        cmd.extend(
            [
                "-fflags",
                "+genpts",
                "-probesize",
                "131072",
                "-analyzeduration",
                "300000",
                "-f",
                "matroska",
                "-i",
                "pipe:0",
            ]
        )
        cmd.extend(["-map", "0:v:0"])
        if has_audio:
            cmd.extend(["-map", "0:a:0?"])

        if encoder == "h264_vaapi" and enc_dev:
            cmd.extend(["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "24", "-g", "60"])
        elif encoder == "h264_qsv" and enc_dev:
            cmd.extend(["-vf", "format=nv12,hwupload=extra_hw_frames=64", "-c:v", "h264_qsv", "-global_quality", "24", "-g", "60"])
        elif encoder == "h264_nvenc":
            cmd.extend(["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "24", "-g", "60", "-pix_fmt", "yuv420p"])
        else:
            cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-g", "60", "-threads", "2", "-pix_fmt", "yuv420p"])

        cmd.extend(["-vsync", "passthrough"])

        if has_audio:
            cmd.extend(
                [
                    "-af",
                    "aresample=async=1000:first_pts=0",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-ar",
                    str(AUDIO_SAMPLE_RATE),
                    "-ac",
                    str(AUDIO_CHANNELS),
                ]
            )

        cmd.extend(["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-flush_packets", "1", str(filepath)])
        return cmd, proc_env

    def add_ai_detections(self, tags: list[str], detections: list[dict[str, Any]]) -> None:
        with self._ai_lock:
            for t in tags:
                if t:
                    self._ai_tags.add(t)
            for d in detections:
                sc = float(d.get("score", 0.0))
                if sc > self._ai_confidence:
                    self._ai_confidence = sc

    def _save_thumb_once(self, jpeg_bytes: bytes) -> None:
        if self._thumb_saved or not jpeg_bytes:
            return
        self._thumb_saved = True
        try:
            self.thumb_path.write_bytes(jpeg_bytes)
        except OSError:
            pass
        if len(jpeg_bytes) > 64 * 1024:
            threading.Thread(
                target=scale_jpeg_bytes,
                args=(self.ffmpeg_bin, jpeg_bytes, self.thumb_path, 480),
                daemon=True,
            ).start()

    def _enqueue_packet(self, item: tuple[int, float, bytes]) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(item)
            except (queue.Empty, queue.Full):
                pass

    def push_frame(self, jpeg_bytes: bytes, ts_mono: float | None = None) -> None:
        if self._closed or self._stop_event.is_set() or not jpeg_bytes:
            return
        self._save_thumb_once(jpeg_bytes)
        ts = time.monotonic() if ts_mono is None else float(ts_mono)
        self._enqueue_packet((1, ts, jpeg_bytes))

    def push_audio(self, ts_mono: float, pcm_bytes: bytes) -> None:
        if self._closed or self._stop_event.is_set() or not self.has_audio or not pcm_bytes:
            return
        self._enqueue_packet((2, float(ts_mono), pcm_bytes))

    def _read_proc_stderr(self, proc: subprocess.Popen[bytes] | None) -> str:
        if not proc or not proc.stderr:
            return ""
        try:
            raw = proc.stderr.read(2048)
            if isinstance(raw, bytes):
                return raw.decode("utf-8", errors="ignore").strip()[-300:]
            return str(raw).strip()[-300:]
        except Exception:
            return ""

    def _fallback_to_libx264(
        self,
        mux_w: int,
        mux_h: int,
        replay_packets: list[tuple[int, int, bytes]],
    ) -> tuple[subprocess.Popen[bytes], MkvStreamMuxer] | None:
        if self._stop_event.is_set():
            return None
        with self._proc_lock:
            if self._stop_event.is_set():
                return None
            old_proc = self._proc
        err_text = ""
        if old_proc is not None:
            try:
                if old_proc.stdin:
                    old_proc.stdin.close()
            except OSError:
                pass
            try:
                old_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                old_proc.kill()
                try:
                    old_proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            err_text = self._read_proc_stderr(old_proc)
            if old_proc.stderr:
                try:
                    old_proc.stderr.close()
                except OSError:
                    pass

        log_debug_event(
            "record",
            f"hw encoder {self.encoder} failed early for {self.filename}, falling back to libx264: {err_text}",
        )
        self.encoder = "libx264"
        self._enc_dev = ""
        self._fallback_attempted = True
        try:
            with self._proc_lock:
                if self._stop_event.is_set():
                    return None
                new_proc = self._spawn_ffmpeg("libx264", "")
                self._proc = new_proc
            new_mux = MkvStreamMuxer(width=mux_w, height=mux_h, has_audio=self.has_audio)
            assert new_proc.stdin is not None
            new_proc.stdin.write(new_mux.header())
            for trk, pts_ms, payload in replay_packets:
                new_proc.stdin.write(new_mux.packet(trk, pts_ms, payload))
            new_proc.stdin.flush()
            return new_proc, new_mux
        except Exception as exc:
            log_debug_event("record", f"libx264 fallback failed for {self.filename}: {exc}")
            return None

    def _writer_loop(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if not proc or not proc.stdin:
            return

        mux: MkvStreamMuxer | None = None
        mux_w = self.width
        mux_h = self.height
        origin_mono = self._origin_mono
        last_v_pts_ms = -1
        audio_end_pts_ms = 0
        any_audio_written = False
        pending_audio: deque[tuple[float, bytes]] = deque(maxlen=40)
        replay_packets: list[tuple[int, int, bytes]] = []
        replay_bytes = 0
        max_replay_bytes = 4 * 1024 * 1024
        has_initial_audio = any(t == 2 for _, t, _ in self._initial_packets)

        def _pcm_duration_ms(pcm: bytes) -> int:
            # 16kHz * 1ch * 2B = 32 bytes/ms
            return max(1, len(pcm) // (AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * 2 // 1000))

        def write_packet(trk: int, ts_mono: float, payload: bytes) -> bool:
            nonlocal proc, mux, mux_w, mux_h, origin_mono, last_v_pts_ms, audio_end_pts_ms, any_audio_written
            if mux is None:
                if trk == 2:
                    pending_audio.append((ts_mono, payload))
                    return True
                # First video frame determines exact pixel dimensions and opens Matroska stream
                jw, jh = parse_jpeg_size(payload)
                mux_w = jw or self.width or 1280
                mux_h = jh or self.height or 720
                if origin_mono is None:
                    origin_mono = ts_mono
                    if pending_audio and pending_audio[0][0] < origin_mono:
                        origin_mono = max(ts_mono - 0.5, pending_audio[0][0])
                mux = MkvStreamMuxer(width=mux_w, height=mux_h, has_audio=self.has_audio)
                try:
                    assert proc is not None and proc.stdin is not None
                    proc.stdin.write(mux.header())
                    if self.encoder != "libx264" and not self._fallback_attempted:
                        proc.stdin.flush()
                        if proc.poll() is not None:
                            raise BrokenPipeError("hw encoder exited on header")
                except (BrokenPipeError, OSError):
                    if self.encoder != "libx264" and not self._fallback_attempted and not self._stop_event.is_set():
                        res = self._fallback_to_libx264(mux_w, mux_h, [])
                        if res is None:
                            return False
                        proc, mux = res
                    else:
                        return False
                # Flush any audio that arrived just before the first video frame
                if pending_audio:
                    for a_ts, a_pcm in list(pending_audio):
                        if a_ts >= origin_mono - 0.05:
                            raw_a = max(0, int(round((a_ts - origin_mono) * 1000)))
                            a_pts = max(raw_a, audio_end_pts_ms) if any_audio_written else raw_a
                            if not _emit(2, a_pts, a_pcm):
                                return False
                            audio_end_pts_ms = a_pts + _pcm_duration_ms(a_pcm)
                            any_audio_written = True
                    pending_audio.clear()
                elif self.has_audio and not has_initial_audio:
                    # Seed 100ms silence (>1 AAC frame) so ffmpeg initializes audio filtergraph immediately
                    if not _emit(2, 0, AUDIO_SILENCE_100MS):
                        return False
                    audio_end_pts_ms = 100
                    any_audio_written = True

            assert origin_mono is not None
            raw_pts = max(0, int(round((ts_mono - origin_mono) * 1000)))
            if trk == 1:
                pts_ms = max(raw_pts, last_v_pts_ms + 1)
                last_v_pts_ms = pts_ms
                if not _emit(1, pts_ms, payload):
                    return False
                # Keep audio track advancing during prolonged mic silence/disconnect so fragmented MP4 never stalls
                if self.has_audio and (not any_audio_written or (pts_ms - audio_end_pts_ms) >= 500):
                    keep_pts = max(audio_end_pts_ms, pts_ms - 100) if any_audio_written else 0
                    if not _emit(2, keep_pts, AUDIO_SILENCE_100MS):
                        return False
                    audio_end_pts_ms = keep_pts + 100
                    any_audio_written = True
                return True

            a_pts = max(raw_pts, audio_end_pts_ms) if any_audio_written else raw_pts
            if not _emit(2, a_pts, payload):
                return False
            audio_end_pts_ms = a_pts + _pcm_duration_ms(payload)
            any_audio_written = True
            return True

        def _emit(trk: int, pts_ms: int, payload: bytes) -> bool:
            nonlocal proc, mux, replay_bytes
            assert mux is not None and proc is not None and proc.stdin is not None
            hw_watching = self.encoder != "libx264" and not self._fallback_attempted
            if hw_watching:
                if self._frames_written < 20:
                    if replay_bytes + len(payload) <= max_replay_bytes:
                        replay_packets.append((trk, pts_ms, payload))
                        replay_bytes += len(payload)
                elif replay_packets:
                    replay_packets.clear()
                    replay_bytes = 0
            try:
                proc.stdin.write(mux.packet(trk, pts_ms, payload))
                if hw_watching and trk == 1 and self._frames_written < 20:
                    proc.stdin.flush()
                    if proc.poll() is not None:
                        raise BrokenPipeError(f"hw encoder exited early rc={proc.returncode}")
                if trk == 1:
                    self._frames_written += 1
                else:
                    self._audio_chunks_written += 1
                return True
            except (BrokenPipeError, OSError):
                if (
                    self.encoder != "libx264"
                    and not self._fallback_attempted
                    and self._frames_written < 20
                    and not self._stop_event.is_set()
                ):
                    res = self._fallback_to_libx264(mux_w, mux_h, replay_packets)
                    if res is not None:
                        proc, mux = res
                        self._frames_written = sum(1 for t, _, _ in replay_packets if t == 1)
                        self._audio_chunks_written = sum(1 for t, _, _ in replay_packets if t == 2)
                        replay_packets.clear()
                        replay_bytes = 0
                        return True
                return False

        try:
            # Drain all prebuffer packets first so prebuffer frames & audio are never dropped
            for ts_mono, trk, payload in self._initial_packets:
                if not write_packet(trk, ts_mono, payload):
                    return
            self._initial_packets.clear()

            while True:
                item = self._queue.get()
                if item is None:
                    break
                trk, ts_mono, payload = item
                if not write_packet(trk, ts_mono, payload):
                    break
        except (BrokenPipeError, OSError):
            pass
        finally:
            with self._proc_lock:
                cur_proc = self._proc
            if cur_proc and cur_proc.stdin:
                try:
                    cur_proc.stdin.flush()
                except OSError:
                    pass
                try:
                    cur_proc.stdin.close()
                except OSError:
                    pass

    def stop(self) -> dict[str, Any] | None:
        if self._closed:
            return None
        self._closed = True
        self._stop_event.set()
        try:
            if self._audio_channel is not None and self._audio_sub_id:
                try:
                    self._audio_channel.unsubscribe(self._audio_sub_id)
                except Exception:
                    pass
                self._audio_sub_id = ""

            try:
                self._queue.put(None, timeout=1)
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self._queue.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass

            if self._writer_thread and self._writer_thread.is_alive():
                self._writer_thread.join(timeout=4)

            with self._proc_lock:
                proc = self._proc
            if proc:
                try:
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                if proc.returncode not in (0, None):
                    err_text = self._read_proc_stderr(proc)
                    if err_text:
                        log_debug_event("record", f"ffmpeg exit={proc.returncode} file={self.filename}: {err_text}")
                if proc.stderr:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
            with self._proc_lock:
                latest_proc = self._proc
            if latest_proc is not None and latest_proc is not proc and latest_proc.poll() is None:
                latest_proc.terminate()
                try:
                    latest_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    latest_proc.kill()
                    latest_proc.wait(timeout=1)
        finally:
            if self._audio_channel is not None and self._audio_sub_id:
                try:
                    self._audio_channel.unsubscribe(self._audio_sub_id)
                except Exception:
                    pass
                self._audio_sub_id = ""

        end_ts = time.time()
        if not self.filepath.exists() or self.filepath.stat().st_size == 0:
            self.filepath.unlink(missing_ok=True)
            self.thumb_path.unlink(missing_ok=True)
            return None

        with self._ai_lock:
            ai_tags = sorted(self._ai_tags)
            ai_conf = round(self._ai_confidence, 3)

        size_bytes = self.filepath.stat().st_size
        tags = []
        if self.trigger in ("manual", "motion", "schedule"):
            tags.append(self.trigger)
        elif self.trigger == "ai":
            tags.append("motion")
        for t in ai_tags:
            tags.append(f"ai_{t}")

        entry = {
            "id": f"{self.loc.id}:{self.filename}",
            "kind": "video",
            "dir_id": self.loc.id,
            "dir_label": self.loc.label,
            "filename": self.filename,
            "device": self.device,
            "camera_name": self.camera_name,
            "trigger": self.trigger,
            "ai_tags": ai_tags,
            "ai_confidence": ai_conf,
            "tags": tags,
            "encoder": self.encoder,
            "date": self.date_str,
            "start_ts": round(self.start_ts, 3),
            "end_ts": round(end_ts, 3),
            "duration": round(max(1.0, (end_ts - self.start_ts) + self._prebuffer_span_sec), 1),
            "size_bytes": size_bytes,
            "has_thumb": self.thumb_path.exists(),
        }
        self.storage.add_recording_entry(entry)
        return entry

    def status_dict(self) -> dict[str, Any]:
        with self._ai_lock:
            ai_tags = sorted(self._ai_tags)
        return {
            "active": not self._closed,
            "trigger": self.trigger,
            "encoder": self.encoder,
            "has_audio": self.has_audio,
            "ai_tags": ai_tags,
            "filename": self.filename,
            "dir_id": self.loc.id,
            "start_ts": round(self.start_ts, 3),
            "elapsed_sec": round(max(0.0, time.time() - self.start_ts), 1),
        }


class MotionSampler:
    """Decoupled 2fps MJPEG->64x48 grayscale sampler using -lowres 3 (1/8 IDCT)."""

    def __init__(
        self,
        ffmpeg_bin: str,
        on_gray_frame: Callable[[bytes], None],
        on_tick: Callable[[], None] | None = None,
        sample_interval: float = 0.5,
        on_gray_with_jpeg: Callable[[bytes, bytes], None] | None = None,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.on_gray_frame = on_gray_frame
        self.on_gray_with_jpeg = on_gray_with_jpeg
        self.on_tick = on_tick
        self.sample_interval = max(0.1, float(sample_interval))

        self._last_submit_ts = 0.0
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
        self._ring_lock = threading.Lock()
        self._sent_ring: deque[bytes] = deque(maxlen=8)
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._writer_thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None

    def build_command(self) -> list[str]:
        return [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-fflags",
            "nobuffer",
            "-threads",
            "1",
            "-lowres",
            "3",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-i",
            "pipe:0",
            "-vf",
            f"scale={MotionDetector.FRAME_WIDTH}:{MotionDetector.FRAME_HEIGHT},format=gray",
            "-f",
            "rawvideo",
            "-flush_packets",
            "1",
            "pipe:1",
        ]

    def start(self) -> None:
        if self._proc is not None:
            return
        self._stop_event.clear()
        self._proc = subprocess.Popen(
            self.build_command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._writer_thread.start()
        self._reader_thread.start()

    def submit_frame(self, jpeg_bytes: bytes, now: float | None = None) -> bool:
        """Throttle incoming MJPEG frames to sample_interval and enqueue non-blockingly."""
        if self._stop_event.is_set() or not jpeg_bytes:
            return False
        ts = now if now is not None else time.monotonic()
        if (ts - self._last_submit_ts) < self.sample_interval:
            return False
        self._last_submit_ts = ts
        try:
            self._queue.put_nowait(jpeg_bytes)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(jpeg_bytes)
            except queue.Full:
                return False
        return True

    def _writer_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stdin:
            return
        try:
            while not self._stop_event.is_set():
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if item is None:
                    break
                with self._ring_lock:
                    self._sent_ring.append(item)
                proc.stdin.write(item)
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _reader_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        fd = proc.stdout.fileno()
        frame_bytes = MotionDetector.FRAME_BYTES
        buf = bytearray()
        try:
            while not self._stop_event.is_set():
                rlist, _, _ = select.select([fd], [], [], 1.0)
                if self.on_tick and not self._stop_event.is_set():
                    self.on_tick()
                if not rlist:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= frame_bytes:
                    gray = bytes(buf[:frame_bytes])
                    del buf[:frame_bytes]
                    with self._ring_lock:
                        src_jpeg = self._sent_ring.popleft() if self._sent_ring else b""
                    if not self._stop_event.is_set():
                        if self.on_gray_with_jpeg is not None:
                            self.on_gray_with_jpeg(gray, src_jpeg)
                        else:
                            self.on_gray_frame(gray)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(None)
            except queue.Empty:
                pass
        proc = self._proc
        self._proc = None
        if proc:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
        if self._writer_thread and self._writer_thread.is_alive():
            self._writer_thread.join(timeout=1.5)
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.5)
