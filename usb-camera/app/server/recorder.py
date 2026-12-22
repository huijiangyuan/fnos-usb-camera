"""MP4 recorder (multi-GPU hardware/CPU encoder), ROI + light-suppression motion detector, and -lowres 3 sampler."""

from __future__ import annotations

from collections import deque
import csv
import os
import queue
import re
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


_ANNEXB_START_RE = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _extract_h264_nals(buf: bytearray) -> list[tuple[int, bytes]]:
    """Extract complete Annex-B NAL units (including start code) from ``buf`` and leave trailing tail."""
    matches = [m.start() for m in _ANNEXB_START_RE.finditer(buf)]
    if len(matches) < 2:
        if len(buf) > 2 * 1024 * 1024:
            buf.clear()
        return []
    nals: list[tuple[int, bytes]] = []
    for idx in range(len(matches) - 1):
        start = matches[idx]
        end = matches[idx + 1]
        if end <= start:
            continue
        nal_bytes = bytes(buf[start:end])
        sc_len = 4 if nal_bytes.startswith(b"\x00\x00\x00\x01") else 3
        if len(nal_bytes) <= sc_len:
            continue
        nal_type = nal_bytes[sc_len] & 0x1F
        nals.append((nal_type, nal_bytes))
    del buf[: matches[-1]]
    return nals


class H264Prebuffer:
    """GOP-aligned Annex-B H.264 ring prebuffer that always starts on SPS/PPS/IDR."""

    def __init__(self, max_bytes: int = 8 * 1024 * 1024, max_sec: float = 12.0) -> None:
        self.max_bytes = max(256 * 1024, int(max_bytes))
        self.max_sec = max(2.0, float(max_sec))
        self._buf = bytearray()
        self._sps = b""
        self._pps = b""
        self._gops: deque[list[tuple[float, bytes]]] = deque()
        self._gop_bytes: deque[int] = deque()
        self._total_bytes = 0
        self._saw_sps_since_idr = False
        self._saw_pps_since_idr = False

    def clear(self) -> None:
        self._buf.clear()
        self._sps = b""
        self._pps = b""
        self._gops.clear()
        self._gop_bytes.clear()
        self._total_bytes = 0
        self._saw_sps_since_idr = False
        self._saw_pps_since_idr = False

    def feed(self, chunk: bytes, ts_mono: float) -> list[tuple[float, bytes, bool]]:
        """Ingest raw Annex-B bytes and return extracted ``(ts_mono, data, is_keyframe_start)`` items."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        emitted: list[tuple[float, bytes, bool]] = []
        for nal_type, nal_bytes in _extract_h264_nals(self._buf):
            payload = nal_bytes
            is_key_start = False
            if nal_type == 7:  # SPS
                self._sps = nal_bytes
                self._saw_sps_since_idr = True
                is_key_start = True
            elif nal_type == 8:  # PPS
                self._pps = nal_bytes
                self._saw_pps_since_idr = True
            elif nal_type == 5:  # IDR slice
                if not (self._saw_sps_since_idr and self._saw_pps_since_idr) and self._sps and self._pps:
                    payload = self._sps + self._pps + nal_bytes
                    is_key_start = True
                elif not self._saw_sps_since_idr and self._sps:
                    payload = self._sps + nal_bytes
                    is_key_start = True
                self._saw_sps_since_idr = False
                self._saw_pps_since_idr = False
            emitted.append((ts_mono, payload, is_key_start))
            self._append_nal(ts_mono, payload, is_key_start)
        return emitted

    def _append_nal(self, ts_mono: float, payload: bytes, is_key_start: bool) -> None:
        if is_key_start:
            self._gops.append([(ts_mono, payload)])
            self._gop_bytes.append(len(payload))
            self._total_bytes += len(payload)
        elif self._gops:
            self._gops[-1].append((ts_mono, payload))
            self._gop_bytes[-1] += len(payload)
            self._total_bytes += len(payload)
        else:
            return

        while len(self._gops) > 1 and (
            self._total_bytes > self.max_bytes
            or (ts_mono - self._gops[0][0][0]) > self.max_sec
        ):
            self._gops.popleft()
            self._total_bytes = max(0, self._total_bytes - self._gop_bytes.popleft())

        # Cap single giant GOP to avoid unbounded memory growth
        while self._gops and self._total_bytes > self.max_bytes * 2 and len(self._gops[0]) > 1:
            _old_ts, old_b = self._gops[0].pop()
            self._gop_bytes[0] = max(0, self._gop_bytes[0] - len(old_b))
            self._total_bytes = max(0, self._total_bytes - len(old_b))

    def has_keyframe(self) -> bool:
        return bool(self._gops)

    def snapshot(self) -> list[tuple[float, bytes]]:
        out: list[tuple[float, bytes]] = []
        for gop in self._gops:
            out.extend(gop)
        return out

    def snapshot_with_tail(self) -> list[tuple[float, bytes]]:
        """Snapshot GOP-aligned NALs plus any buffered incomplete trailing NAL bytes."""
        out = self.snapshot()
        if out and self._buf:
            out.append((out[-1][0], bytes(self._buf)))
        return out


class Mp4Recorder:
    """Writes JPEG frames or native H.264 stream (+ optional PCM audio) into crash-safe fragmented/segmented MP4."""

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
        video_mode: str = "mjpeg_encode",
        h264_prebuffer: list[tuple[float, bytes]] | None = None,
        segment_sec: int = 0,
        on_segment_saved: Callable[[dict[str, Any]], None] | None = None,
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
        self.video_mode = "h264_copy" if video_mode == "h264_copy" else "mjpeg_encode"
        self.segment_sec = max(0, min(3600, int(segment_sec or 0)))
        self.on_segment_saved = on_segment_saved

        cfg = encoder_cfg or {"encoder": "libx264", "device": ""}
        if self.video_mode == "h264_copy":
            self.encoder = "h264_copy"
            self._enc_dev = ""
        else:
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
        self._file_prefix = prefix
        self._dev_tag = dev_tag
        self._seg_regex = re.compile(
            rf"^{re.escape(prefix)}_(\d{{8}})_(\d{{6}})_{re.escape(dev_tag)}(?:_\d+)?\.mp4$"
        )
        self._deferred_segments: list[dict[str, Any]] = []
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

        self._segment_pattern = ""
        self._segment_stem = ""
        self._segment_list_path: Path | None = None
        self._reported_segments: set[str] = set()
        self._preexisting_files: set[str] = set()
        self._last_seg_poll_ts = 0.0
        self._last_segment_end_ts = 0.0
        self._seg_lock = threading.Lock()
        self._current_segment_name = self.filename
        if self.segment_sec > 0:
            seg_ts = now_ts
            seg_dt = dt
            while any(out_dir.glob(f"{prefix}_{seg_dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}_*.mp4")):
                seg_ts += 1.0
                seg_dt = datetime.fromtimestamp(seg_ts)
            self._segment_stem = f"{prefix}_{seg_dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}"
            self.filename = f"{self._segment_stem}_00000.mp4"
            self.filepath = out_dir / self.filename
            self._current_segment_name = self.filename
            self._segment_pattern = str(out_dir / f"{self._segment_stem}_%05d.mp4")
            self._segment_list_path = self.thumbs_dir / f".seg_{os.getpid()}_{int(now_ts * 1000)}_{id(self)}.csv"
            self._preexisting_files = {
                p.name for p in out_dir.iterdir() if p.is_file() and self._seg_regex.match(p.name)
            }

        self.thumb_path = self.thumbs_dir / f"{self.filepath.stem}.jpg"
        self.start_ts = now_ts
        self.date_str = dt.strftime("%Y-%m-%d")
        self._thumb_saved = False
        q_max = 512 if self.video_mode == "h264_copy" else 240
        self._queue: queue.Queue[tuple[int, float, bytes] | None] = queue.Queue(maxsize=q_max)
        self._audio_fd_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=120)
        self._stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._writer_thread: threading.Thread | None = None
        self._audio_writer_thread: threading.Thread | None = None
        self._h264_audio_w_fd: int | None = None
        self._h264_started = False
        self._frames_written = 0
        self._audio_chunks_written = 0
        self._closed = False
        self._fallback_attempted = False

        self._ai_lock = threading.Lock()
        self._ai_tags: set[str] = set()
        self._ai_confidence: float = 0.0

        self._initial_packets: list[tuple[float, int, bytes]] = []
        self._initial_h264: list[tuple[float, bytes]] = []
        self._origin_mono: float | None = None
        self._prebuffer_span_sec: float = 0.0

        if self.video_mode == "h264_copy":
            if prebuffer_frames:
                first_item = prebuffer_frames[0]
                first_jpeg = first_item[1] if (isinstance(first_item, tuple) and len(first_item) == 2) else first_item
                if first_jpeg:
                    self._save_thumb_once(first_jpeg)
            if h264_prebuffer:
                self._initial_h264 = [(float(ts), bytes(b)) for ts, b in h264_prebuffer if b]
                if self._initial_h264:
                    self._prebuffer_span_sec = min(15.0, max(0.0, trigger_mono - self._initial_h264[0][0]))
            if prebuffer_audio:
                min_a_ts = (self._initial_h264[0][0] - 0.1) if self._initial_h264 else (trigger_mono - 2.0)
                for ts_a, ab in prebuffer_audio:
                    if ab and ts_a >= min_a_ts:
                        try:
                            self._audio_fd_queue.put_nowait(ab)
                        except queue.Full:
                            break
        else:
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

        if self.video_mode == "h264_copy":
            self._writer_thread = threading.Thread(target=self._h264_writer_loop, daemon=True)
            self._writer_thread.start()
            if self._h264_audio_w_fd is not None:
                self._audio_writer_thread = threading.Thread(target=self._h264_audio_writer_loop, daemon=True)
                self._audio_writer_thread.start()
        else:
            self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
            self._writer_thread.start()

    @property
    def is_segmented(self) -> bool:
        return self.segment_sec > 0

    def _spawn_ffmpeg(self, encoder: str, enc_dev: str) -> subprocess.Popen[bytes]:
        audio_r_fd: int | None = None
        audio_w_fd: int | None = None
        pass_fds: tuple[int, ...] = ()
        if self.video_mode == "h264_copy" and self.has_audio:
            audio_r_fd, audio_w_fd = os.pipe()
            pass_fds = (audio_r_fd,)
        cmd, proc_env = self.build_command(
            self.ffmpeg_bin,
            encoder,
            enc_dev,
            self.filepath,
            has_audio=self.has_audio,
            fps=self.fps,
            video_mode=self.video_mode,
            segment_sec=self.segment_sec,
            segment_list_path=self._segment_list_path,
            segment_pattern=self._segment_pattern,
            audio_fd=audio_r_fd,
        )
        try:
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE,
                "env": proc_env,
            }
            if pass_fds:
                popen_kwargs["pass_fds"] = pass_fds
                popen_kwargs["close_fds"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception:
            if audio_r_fd is not None:
                os.close(audio_r_fd)
            if audio_w_fd is not None:
                os.close(audio_w_fd)
            raise
        if audio_r_fd is not None:
            os.close(audio_r_fd)
        if audio_w_fd is not None:
            self._h264_audio_w_fd = audio_w_fd
        return proc

    @staticmethod
    def _build_mp4_output_args(
        filepath: Path,
        segment_sec: int = 0,
        segment_list_path: Path | None = None,
        segment_pattern: str = "",
    ) -> list[str]:
        seg_sec = max(0, min(3600, int(segment_sec or 0)))
        if seg_sec > 0 and segment_list_path is not None and segment_pattern:
            return [
                "-f",
                "segment",
                "-segment_time",
                str(seg_sec),
                "-segment_format",
                "mp4",
                "-segment_format_options",
                "movflags=+frag_keyframe+empty_moov+default_base_moof",
                "-reset_timestamps",
                "1",
                "-segment_list",
                str(segment_list_path),
                "-segment_list_type",
                "csv",
                "-flush_packets",
                "1",
                segment_pattern,
            ]
        return ["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-flush_packets", "1", str(filepath)]

    @staticmethod
    def build_command(
        ffmpeg_bin: str,
        encoder: str,
        enc_dev: str,
        filepath: Path,
        has_audio: bool = False,
        fps: int = 15,
        video_mode: str = "mjpeg_encode",
        segment_sec: int = 0,
        segment_list_path: Path | None = None,
        segment_pattern: str = "",
        audio_fd: int | None = None,
    ) -> tuple[list[str], dict[str, str] | None]:
        target_fps = max(1, min(60, int(fps or 15)))
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
        proc_env: dict[str, str] | None = None

        if video_mode == "h264_copy":
            cmd.extend(["-fflags", "+genpts", "-f", "h264", "-framerate", str(target_fps), "-i", "pipe:0"])
            if has_audio and audio_fd is not None:
                cmd.extend(
                    [
                        "-f",
                        "s16le",
                        "-ar",
                        str(AUDIO_SAMPLE_RATE),
                        "-ac",
                        str(AUDIO_CHANNELS),
                        "-i",
                        f"pipe:{audio_fd}",
                        "-map",
                        "0:v:0",
                        "-map",
                        "1:a:0",
                        "-c:v",
                        "copy",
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
            else:
                cmd.extend(["-map", "0:v:0", "-c:v", "copy", "-an"])
            cmd.extend(Mp4Recorder._build_mp4_output_args(filepath, segment_sec, segment_list_path, segment_pattern))
            return cmd, proc_env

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
            cmd.extend(
                [
                    "-vf",
                    "format=nv12,hwupload",
                    "-c:v",
                    "h264_vaapi",
                    "-qp",
                    "24",
                    "-g",
                    "60",
                    "-bf",
                    "0",
                    "-level",
                    "51",
                ]
            )
        elif encoder == "h264_qsv" and enc_dev:
            cmd.extend(
                [
                    "-vf",
                    "format=nv12,hwupload=extra_hw_frames=64",
                    "-c:v",
                    "h264_qsv",
                    "-global_quality",
                    "24",
                    "-g",
                    "60",
                    "-bf",
                    "0",
                ]
            )
        elif encoder == "h264_nvenc":
            cmd.extend(
                [
                    "-c:v",
                    "h264_nvenc",
                    "-preset",
                    "p4",
                    "-cq",
                    "24",
                    "-g",
                    "60",
                    "-bf",
                    "0",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-g",
                    "60",
                    "-bf",
                    "0",
                    "-threads",
                    "2",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )

        # Force CFR output to avoid 2000fps / Level 6.2 and non-monotonic DTS from 1ms MKV jitter
        cmd.extend(["-fps_mode", "cfr", "-r", str(target_fps)])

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

        cmd.extend(Mp4Recorder._build_mp4_output_args(filepath, segment_sec, segment_list_path, segment_pattern))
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
        if self.video_mode == "h264_copy":
            return
        ts = time.monotonic() if ts_mono is None else float(ts_mono)
        self._enqueue_packet((1, ts, jpeg_bytes))

    def push_h264(self, chunk: bytes, ts_mono: float | None = None) -> None:
        if self.video_mode != "h264_copy" or self._closed or self._stop_event.is_set() or not chunk:
            return
        ts = time.monotonic() if ts_mono is None else float(ts_mono)
        self._enqueue_packet((1, ts, chunk))

    def push_audio(self, ts_mono: float, pcm_bytes: bytes) -> None:
        if self._closed or self._stop_event.is_set() or not self.has_audio or not pcm_bytes:
            return
        if self.video_mode == "h264_copy":
            try:
                self._audio_fd_queue.put_nowait(pcm_bytes)
            except queue.Full:
                try:
                    self._audio_fd_queue.get_nowait()
                    self._audio_fd_queue.put_nowait(pcm_bytes)
                except (queue.Empty, queue.Full):
                    pass
            return
        self._enqueue_packet((2, float(ts_mono), pcm_bytes))

    def _build_entry(
        self,
        filepath: Path,
        start_ts: float,
        end_ts: float,
        duration: float,
        thumb_path: Path | None = None,
    ) -> dict[str, Any]:
        with self._ai_lock:
            ai_tags = sorted(self._ai_tags)
            ai_conf = round(self._ai_confidence, 3)

        tags = []
        if self.trigger in ("manual", "motion", "schedule"):
            tags.append(self.trigger)
        elif self.trigger == "ai":
            tags.append("motion")
        for t in ai_tags:
            tags.append(f"ai_{t}")

        dt_seg = datetime.fromtimestamp(start_ts)
        tp = thumb_path if thumb_path is not None else (self.thumbs_dir / f"{filepath.stem}.jpg")
        return {
            "id": f"{self.loc.id}:{filepath.name}",
            "kind": "video",
            "dir_id": self.loc.id,
            "dir_label": self.loc.label,
            "filename": filepath.name,
            "device": self.device,
            "camera_name": self.camera_name,
            "trigger": self.trigger,
            "ai_tags": ai_tags,
            "ai_confidence": ai_conf,
            "tags": tags,
            "encoder": self.encoder,
            "date": dt_seg.strftime("%Y-%m-%d"),
            "start_ts": round(start_ts, 3),
            "end_ts": round(end_ts, 3),
            "duration": round(max(0.5, duration), 1),
            "size_bytes": filepath.stat().st_size,
            "has_thumb": tp.exists(),
        }

    def active_filenames(self) -> set[str]:
        """Return all filenames currently owned/written by this recorder (including unindexed segments)."""
        with self._seg_lock:
            names = {self.filename, self._current_segment_name}
            if self.is_segmented:
                out_dir = Path(self.loc.path)
                try:
                    for cand in out_dir.iterdir():
                        if (
                            cand.is_file()
                            and self._seg_regex.match(cand.name)
                            and (not self._segment_stem or cand.name.startswith(self._segment_stem + "_"))
                            and cand.name not in self._preexisting_files
                            and cand.name not in self._reported_segments
                        ):
                            try:
                                if cand.stat().st_mtime >= self.start_ts - 2.0:
                                    names.add(cand.name)
                            except OSError:
                                pass
                except OSError:
                    pass
            return names

    def drain_deferred_segments(self) -> list[dict[str, Any]]:
        with self._seg_lock:
            items = list(self._deferred_segments)
            self._deferred_segments.clear()
            return items

    def _poll_segments(self, include_all: bool = False, emit_callbacks: bool = True) -> list[dict[str, Any]]:
        if not self.is_segmented or self._segment_list_path is None:
            return []
        now_m = time.monotonic()
        if not include_all and (now_m - self._last_seg_poll_ts) < 2.0:
            return []
        self._last_seg_poll_ts = now_m
        out_dir = Path(self.loc.path)
        new_entries: list[dict[str, Any]] = []
        with self._seg_lock:
            if self._segment_list_path.exists():
                try:
                    raw_text = self._segment_list_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    raw_text = ""
                for row in csv.reader(raw_text.splitlines()):
                    if not row or not row[0].strip():
                        continue
                    fname = Path(row[0].strip()).name
                    if fname in self._reported_segments:
                        continue
                    fpath = out_dir / fname
                    if not fpath.exists() or fpath.stat().st_size == 0:
                        continue
                    try:
                        rel_start = float(row[1]) if len(row) > 1 and row[1] else 0.0
                        rel_end = float(row[2]) if len(row) > 2 and row[2] else rel_start
                    except ValueError:
                        rel_start, rel_end = 0.0, 0.0
                    seg_start = self.start_ts + max(0.0, rel_start)
                    seg_end = max(seg_start + 0.5, self.start_ts + max(rel_start, rel_end))
                    dur = max(0.5, (rel_end - rel_start) if rel_end > rel_start else (seg_end - seg_start))
                    entry = self._build_entry(fpath, seg_start, seg_end, dur)
                    self._reported_segments.add(fname)
                    self._current_segment_name = fname
                    self._last_segment_end_ts = max(self._last_segment_end_ts, seg_end)
                    self.storage.add_recording_entry(entry)
                    new_entries.append(entry)
            if include_all:
                try:
                    candidates = sorted(
                        (p for p in out_dir.iterdir() if p.is_file() and self._seg_regex.match(p.name)),
                        key=lambda p: p.name,
                    )
                except OSError:
                    candidates = []
                for cand in candidates:
                    if cand.name in self._reported_segments or cand.name in self._preexisting_files:
                        continue
                    if self._segment_stem and not cand.name.startswith(self._segment_stem + "_"):
                        continue
                    m = self._seg_regex.match(cand.name)
                    if not m:
                        continue
                    try:
                        st = cand.stat()
                    except OSError:
                        continue
                    if st.st_size == 0 or st.st_mtime < self.start_ts - 2.0:
                        continue
                    try:
                        parsed_start = datetime.strptime(f"{m.group(1)}{m.group(2)}", "%Y%m%d%H%M%S").timestamp()
                    except ValueError:
                        parsed_start = self.start_ts
                    if parsed_start < self.start_ts - 2.0:
                        continue
                    end_ts = max(self.start_ts + 0.5, st.st_mtime)
                    base_seg_start = max(parsed_start, self._last_segment_end_ts) if self._last_segment_end_ts > 0 else parsed_start
                    seg_start = max(self.start_ts - 2.0, min(base_seg_start, max(self.start_ts - 2.0, end_ts - 0.5)))
                    dur = max(0.5, end_ts - seg_start)
                    entry = self._build_entry(cand, seg_start, end_ts, dur)
                    self._reported_segments.add(cand.name)
                    self._current_segment_name = cand.name
                    self._last_segment_end_ts = max(self._last_segment_end_ts, end_ts)
                    self.storage.add_recording_entry(entry)
                    new_entries.append(entry)
        if not include_all and new_entries:
            if emit_callbacks and not self._stop_event.is_set() and self.on_segment_saved is not None:
                for entry in new_entries:
                    try:
                        self.on_segment_saved(entry)
                    except Exception as exc:
                        log_debug_event("record", f"on_segment_saved failed {entry.get('filename')}: {exc}")
            elif not emit_callbacks or self._stop_event.is_set():
                with self._seg_lock:
                    self._deferred_segments.extend(new_entries)
        return new_entries

    def _h264_writer_loop(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if not proc or not proc.stdin:
            return
        gate = H264Prebuffer(max_bytes=2 * 1024 * 1024, max_sec=4.0)
        try:
            if self._initial_h264:
                for _ts, payload in self._initial_h264:
                    proc.stdin.write(payload)
                    self._frames_written += 1
                self._initial_h264.clear()
                self._h264_started = True
                proc.stdin.flush()

            while True:
                item = self._queue.get()
                if item is None:
                    break
                _trk, ts_mono, chunk = item
                if not self._h264_started:
                    emitted = gate.feed(chunk, ts_mono)
                    started_idx = next((i for i, it in enumerate(emitted) if it[2]), -1)
                    if started_idx >= 0:
                        for _e_ts, e_data, _e_key in emitted[started_idx:]:
                            proc.stdin.write(e_data)
                            self._frames_written += 1
                        if gate._buf:
                            proc.stdin.write(bytes(gate._buf))
                        proc.stdin.flush()
                        self._h264_started = True
                        gate.clear()
                    continue
                proc.stdin.write(chunk)
                self._frames_written += 1
                if self.is_segmented:
                    self._poll_segments(include_all=False)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _h264_audio_writer_loop(self) -> None:
        fd = self._h264_audio_w_fd
        if fd is None:
            return
        try:
            # Wait briefly for first H.264 keyframe so audio does not start seconds ahead of video
            wait_deadline = time.monotonic() + 3.0
            while not self._h264_started and not self._stop_event.is_set() and time.monotonic() < wait_deadline:
                time.sleep(0.05)
            # Seed 100ms silence so ffmpeg initializes AAC mux immediately even if mic lags
            if self._stop_event.is_set():
                return
            os.write(fd, AUDIO_SILENCE_100MS)
            while not self._stop_event.is_set():
                try:
                    pcm = self._audio_fd_queue.get(timeout=0.3)
                except queue.Empty:
                    continue
                if pcm is None:
                    break
                os.write(fd, pcm)
                self._audio_chunks_written += 1
        except (BrokenPipeError, OSError):
            pass
        finally:
            self._h264_audio_w_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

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
                if trk == 1 and self.is_segmented:
                    self._poll_segments(include_all=False)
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

    def stop(self, emit_callbacks: bool = True) -> dict[str, Any] | None:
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
            if self._audio_writer_thread is not None:
                try:
                    self._audio_fd_queue.put_nowait(None)
                except queue.Full:
                    try:
                        self._audio_fd_queue.get_nowait()
                        self._audio_fd_queue.put_nowait(None)
                    except (queue.Empty, queue.Full):
                        pass

            if self._writer_thread and self._writer_thread.is_alive():
                self._writer_thread.join(timeout=4)
            if self._audio_writer_thread and self._audio_writer_thread.is_alive():
                self._audio_writer_thread.join(timeout=2)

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
        if self.is_segmented:
            final_entries = self._poll_segments(include_all=True, emit_callbacks=False)
            if self._segment_list_path is not None:
                self._segment_list_path.unlink(missing_ok=True)
            if not final_entries:
                return None
            # Emit earlier finalized segments via callback unless caller defers callbacks outside locks
            if emit_callbacks and self.on_segment_saved is not None:
                pending = self.drain_deferred_segments() + final_entries[:-1]
                for entry in pending:
                    try:
                        self.on_segment_saved(entry)
                    except Exception as exc:
                        log_debug_event("record", f"on_segment_saved failed {entry.get('filename')}: {exc}")
            elif not emit_callbacks and final_entries[:-1]:
                with self._seg_lock:
                    self._deferred_segments.extend(final_entries[:-1])
            return final_entries[-1]

        if not self.filepath.exists() or self.filepath.stat().st_size == 0:
            self.filepath.unlink(missing_ok=True)
            self.thumb_path.unlink(missing_ok=True)
            return None

        entry = self._build_entry(
            self.filepath,
            self.start_ts,
            end_ts,
            max(1.0, (end_ts - self.start_ts) + self._prebuffer_span_sec),
            thumb_path=self.thumb_path,
        )
        self.storage.add_recording_entry(entry)
        return entry

    def status_dict(self) -> dict[str, Any]:
        with self._ai_lock:
            ai_tags = sorted(self._ai_tags)
        return {
            "active": not self._closed,
            "trigger": self.trigger,
            "encoder": self.encoder,
            "video_mode": self.video_mode,
            "segmented": self.is_segmented,
            "has_audio": self.has_audio,
            "ai_tags": ai_tags,
            "filename": self._current_segment_name if self.is_segmented else self.filename,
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


class EcoFrameScaler:
    """On-demand low-bandwidth MJPEG scaler (<=640px wide, q=10, ~8fps) shared by eco preview viewers."""

    SOI = b"\xff\xd8"
    EOI = b"\xff\xd9"

    def __init__(
        self,
        ffmpeg_bin: str,
        on_eco_frame: Callable[[bytes], None],
        max_width: int = 640,
        quality: int = 10,
        sample_interval: float = 0.125,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.on_eco_frame = on_eco_frame
        self.max_width = max(160, min(1280, int(max_width)))
        self.quality = max(4, min(31, int(quality)))
        self.sample_interval = max(0.05, float(sample_interval))

        self._last_submit_ts = 0.0
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._writer_thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None
        self.started_at = 0.0
        self.frames_out = 0
        self._dead = False

    @property
    def is_alive(self) -> bool:
        proc = self._proc
        return bool(not self._dead and not self._stop_event.is_set() and proc is not None and proc.poll() is None)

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
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-i",
            "pipe:0",
            "-vf",
            f"scale='min({self.max_width},iw)':-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            str(self.quality),
            "-flush_packets",
            "1",
            "pipe:1",
        ]

    def start(self) -> None:
        if self._proc is not None:
            return
        self._stop_event.clear()
        self._dead = False
        self.started_at = time.monotonic()
        self.frames_out = 0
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
        buf = bytearray()
        eoi_pos = 2
        stdout = proc.stdout
        try:
            while not self._stop_event.is_set():
                chunk = stdout.read1(32768) if hasattr(stdout, "read1") else stdout.read(32768)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    start = buf.find(self.SOI)
                    if start == -1:
                        if len(buf) > 4:
                            del buf[:-2]
                        eoi_pos = 2
                        break
                    if start > 0:
                        del buf[:start]
                        eoi_pos = 2
                    end = buf.find(self.EOI, eoi_pos)
                    if end == -1:
                        if len(buf) > 4 * 1024 * 1024:
                            buf.clear()
                            eoi_pos = 2
                        else:
                            eoi_pos = max(2, len(buf) - 1)
                        break
                    frame = bytes(buf[: end + 2])
                    del buf[: end + 2]
                    eoi_pos = 2
                    if not self._stop_event.is_set():
                        self.frames_out += 1
                        self.on_eco_frame(frame)
        except OSError:
            pass
        finally:
            self._dead = True

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(None)
            except (queue.Empty, queue.Full):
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
