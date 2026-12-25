"""On-demand camera stream manager: GPU encoder routing, ROI motion detection, AI person/pet worker, RTSP & quota."""

from __future__ import annotations

import collections
import os
import queue
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ai_detector import AiManager, ObjectTracker, normalize_ai_targets, normalize_tripwire_line
from audio_manager import AudioManager
from diag_logger import log_debug_event, set_debug_logging_enabled
from feishu_app import FeishuBotRunner
from gpu_manager import GpuManager
from notifier import AlertNotifier
from recorder import EcoFrameScaler, H264Prebuffer, MotionDetector, MotionSampler, Mp4Recorder
from rtsp_manager import RtspManager
from storage import (
    StorageManager,
    get_effective_camera_settings,
    is_image_daytime,
    is_in_motion_schedule,
    is_in_record_schedule,
    resolve_camera_name,
)
from v4l2_probe import apply_image_controls, scan_cameras

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


class ViewerChannel:
    """Thread-safe non-blocking frame & event queue for one connected viewer."""

    def __init__(self, viewer_id: str) -> None:
        self.viewer_id = viewer_id
        self.frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._ev_lock = threading.Lock()
        self._cond = threading.Condition(self._ev_lock)
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=32)
        self._latest_frame: bytes = b""
        self._frame_seq: int = 0
        self.closed = threading.Event()
        self.paused_bg = False
        self.eco = False
        self.mute_frames = False
        self.debug_motion = False
        self.debug_ai = False

    def set_paused_bg(self, paused: bool) -> None:
        with self._ev_lock:
            changed = self.paused_bg != bool(paused)
            self.paused_bg = bool(paused)
            if changed and not self.paused_bg:
                self._cond.notify_all()

    def set_preview_opts(self, eco: bool | None = None, mute_frames: bool | None = None) -> None:
        with self._ev_lock:
            if eco is not None:
                self.eco = bool(eco)
            if mute_frames is not None:
                self.mute_frames = bool(mute_frames)
            if not self.mute_frames and not self.paused_bg:
                self._cond.notify_all()

    def close(self) -> None:
        with self._ev_lock:
            self.closed.set()
            self._cond.notify_all()

    def push_frame(self, frame: bytes) -> None:
        if self.closed.is_set() or self.paused_bg or self.mute_frames:
            return
        try:
            self.frames.put_nowait(frame)
        except queue.Full:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
            try:
                self.frames.put_nowait(frame)
            except queue.Full:
                pass
        with self._ev_lock:
            if not self.closed.is_set() and not self.paused_bg and not self.mute_frames:
                self._latest_frame = frame
                self._frame_seq += 1
                self._cond.notify_all()

    def push_event(self, event: dict[str, Any]) -> None:
        if self.closed.is_set():
            return
        ev_type = event.get("type")
        with self._ev_lock:
            if ev_type == "state":
                kept = [ev for ev in self._events if ev.get("type") != "state"]
                self._events.clear()
                self._events.extend(kept)
            self._events.append(event)
            self._cond.notify_all()

    def pop_events(self) -> list[dict[str, Any]]:
        with self._ev_lock:
            if not self._events:
                return []
            items = list(self._events)
            self._events.clear()
            return items

    def wait_next(
        self,
        timeout: float = 15.0,
        last_frame_seq: int = 0,
    ) -> tuple[bytes | None, list[dict[str, Any]], int]:
        """Block until either events arrive, a newer frame arrives (when active), close, or timeout."""
        deadline = time.time() + max(0.05, float(timeout))
        with self._ev_lock:
            while not self.closed.is_set():
                has_events = bool(self._events)
                has_frame = (
                    not self.paused_bg
                    and not self.mute_frames
                    and bool(self._latest_frame)
                    and self._frame_seq != last_frame_seq
                )
                if has_events or has_frame:
                    break
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            events = list(self._events)
            self._events.clear()
            frame: bytes | None = None
            next_seq = last_frame_seq
            if not self.paused_bg and not self.mute_frames and self._latest_frame and self._frame_seq != last_frame_seq:
                frame = self._latest_frame
                next_seq = self._frame_seq
            return frame, events, next_seq


class CameraSession:
    """Manages a single /dev/videoX ffmpeg producer on demand."""

    def __init__(
        self,
        device: str,
        camera_name: str,
        ffmpeg_bin: str,
        storage: StorageManager,
        encoder_resolver: Callable[[], dict[str, Any]],
        ai_manager: AiManager,
        notifier: AlertNotifier | None = None,
        on_recording_saved: Callable[[dict[str, Any]], None] | None = None,
        fmt: str = "mjpeg",
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        camera_id: str = "",
        audio_manager: AudioManager | None = None,
        on_detection_event: Callable[[str, list[str], bytes], None] | None = None,
    ) -> None:
        self.device = device
        self.camera_id = str(camera_id or "")
        self.camera_name = camera_name
        self.ffmpeg_bin = ffmpeg_bin
        self.storage = storage
        self.encoder_resolver = encoder_resolver
        self.ai_manager = ai_manager
        self.notifier = notifier
        self.on_recording_saved = on_recording_saved
        self.audio_manager = audio_manager
        self.on_detection_event = on_detection_event

        self.fmt = fmt or "mjpeg"
        self.width = int(width or 1280)
        self.height = int(height or 720)
        self.fps = int(fps or 30)

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)
        self._viewers: dict[str, ViewerChannel] = {}
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._motion_sampler: MotionSampler | None = None
        self._eco_scaler: EcoFrameScaler | None = None
        self._h264_thread: threading.Thread | None = None
        self._h264_active = False
        self._h264_prebuffer = H264Prebuffer()
        self._idle_timer: threading.Timer | None = None

        self._running = False
        self._gen = 0

        self.latest_frame: bytes = b""
        self.latest_frame_ts: float = 0.0
        self.frame_count: int = 0
        self.current_fps: float = 0.0
        self.last_error: str = ""
        self._fps_window_start: float = 0.0
        self._fps_window_frames: int = 0
        self._last_prebuf_ts: float = 0.0
        self._last_timer_check_ts: float = 0.0

        self._prebuffer: collections.deque[tuple[float, bytes]] = collections.deque(maxlen=90)
        self._prebuffer_bytes: int = 0
        self._prebuffer_max_bytes: int = 16 * 1024 * 1024

        self.manual_recording = False
        self._recorder: Mp4Recorder | None = None
        self._auto_record_suppress_until: float = 0.0
        self._closing_recorders: set[str] = set()
        self._closing_rec_objs: list[Mp4Recorder] = []
        self.session_id: str = uuid.uuid4().hex[:12]
        self._state_seq: int = 0
        self._reconnect_attempts: int = 0
        self._next_reconnect_ts: float = 0.0
        self._unexpected_disconnect: bool = False
        self._offline_alert_pending: bool = False
        self._offline_alerted: bool = False
        self._offline_recovered_pending: bool = False

        settings = get_effective_camera_settings(self.storage.get_settings(), self.camera_id, self.device)
        self.motion_enabled = bool(settings.get("motion_enabled", False))
        self.motion_background_armed = bool(settings.get("motion_background_armed", False))
        self.motion_cooldown_sec = int(settings.get("motion_cooldown_sec", 10))
        self.motion_max_clip_sec = int(settings.get("motion_max_clip_sec", 120))
        self.motion_schedule_enabled = bool(settings.get("motion_schedule_enabled", False))
        self.motion_schedule_start = str(settings.get("motion_schedule_start") or "08:00")
        self.motion_schedule_end = str(settings.get("motion_schedule_end") or "22:00")
        self.motion_schedule_days = list(settings.get("motion_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
        self.record_schedule_enabled = bool(settings.get("record_schedule_enabled", False))
        self.record_schedule_mode = str(settings.get("record_schedule_mode") or "motion_only")
        self.record_schedule_start = str(settings.get("record_schedule_start") or "08:00")
        self.record_schedule_end = str(settings.get("record_schedule_end") or "22:00")
        self.record_schedule_days = list(settings.get("record_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
        self.record_segment_sec = int(settings.get("record_segment_sec", 300) or 300)
        self.record_audio_enabled = bool(settings.get("record_audio_enabled", False))
        self.record_audio_device = str(settings.get("record_audio_device") or "auto")
        self._audio_lease_id = f"session:{self.session_id}"
        self._detector = MotionDetector(
            sensitivity=int(settings.get("motion_sensitivity", 55)),
            roi_mask=settings.get("motion_roi_mask"),
            light_suppression=bool(settings.get("motion_light_suppression", True)),
            roi_polygons=settings.get("motion_roi_polygons"),
            roi_invert=bool(settings.get("motion_roi_invert", False)),
        )
        self._last_motion_event: dict[str, Any] = {"triggered": False, "score": 0.0, "changed_ratio": 0.0, "light_jump": False}
        self._last_motion_ts: float = 0.0

        # AI settings & async worker dispatch
        self.ai_enabled = bool(settings.get("ai_enabled", False))
        self.ai_targets = normalize_ai_targets(settings.get("ai_targets"))
        self.ai_custom_classes = str(settings.get("ai_custom_classes") or "").strip()
        self.ai_dwell_sec = max(0, min(300, int(settings.get("ai_dwell_sec", 0) or 0)))
        self.ai_tripwire_enabled = bool(settings.get("ai_tripwire_enabled", False))
        self.ai_tripwire_line = normalize_tripwire_line(settings.get("ai_tripwire_line"))
        self.ai_confidence = float(settings.get("ai_confidence", 0.45))
        self.ai_filter_mode = str(settings.get("ai_filter_mode") or "tag_only")
        self.ai_overlay_enabled = bool(settings.get("ai_overlay_enabled", True))
        self.image_presets = dict(settings.get("image_presets") or {})
        self.image_auto_enabled = bool(settings.get("image_auto_enabled", False))
        self.image_day_start = str(settings.get("image_day_start") or "07:00")
        self.image_night_start = str(settings.get("image_night_start") or "19:00")
        self._last_applied_preset = ""
        self._tracker = ObjectTracker()
        self._ai_inflight = False
        self._last_ai_dispatch_ts = 0.0
        self._last_ai_hit_ts = 0.0
        self._last_ai_result: dict[str, Any] = {"detections": [], "tags": [], "ms": 0}

    def is_motion_schedule_active(self, now_dt: datetime | None = None) -> bool:
        return is_in_motion_schedule(
            {
                "motion_schedule_enabled": self.motion_schedule_enabled,
                "motion_schedule_start": self.motion_schedule_start,
                "motion_schedule_end": self.motion_schedule_end,
                "motion_schedule_days": self.motion_schedule_days,
            },
            now_dt=now_dt,
        )

    def is_record_schedule_active(self, now_dt: datetime | None = None) -> bool:
        return is_in_record_schedule(
            {
                "record_schedule_enabled": self.record_schedule_enabled,
                "record_schedule_start": self.record_schedule_start,
                "record_schedule_end": self.record_schedule_end,
                "record_schedule_days": self.record_schedule_days,
            },
            now_dt=now_dt,
        )

    def _has_debug_motion_viewer_locked(self) -> bool:
        return any(ch.debug_motion and not ch.closed.is_set() for ch in self._viewers.values())

    def _has_debug_ai_viewer_locked(self) -> bool:
        return any(ch.debug_ai and not ch.closed.is_set() for ch in self._viewers.values())

    def has_debug_ai_viewer(self) -> bool:
        with self._lock:
            return self._has_debug_ai_viewer_locked()

    def _needs_motion_sampler_locked(self) -> bool:
        if self.motion_enabled:
            return True
        if self.record_schedule_enabled and self.record_schedule_mode == "motion_only" and self.is_record_schedule_active():
            return True
        return self._has_debug_motion_viewer_locked()

    def _has_active_mjpeg_viewer_locked(self) -> bool:
        return any(
            not ch.closed.is_set() and not ch.paused_bg and not ch.mute_frames
            for ch in self._viewers.values()
        )

    def _needs_eco_scaler_locked(self) -> bool:
        return self._running and any(
            not ch.closed.is_set() and not ch.paused_bg and not ch.mute_frames and ch.eco
            for ch in self._viewers.values()
        )

    def _start_eco_scaler_locked(self) -> None:
        if self._eco_scaler is not None:
            return

        scaler_ref: list[EcoFrameScaler | None] = [None]

        def on_eco_frame(frame: bytes) -> None:
            with self._lock:
                cur = scaler_ref[0]
                if cur is None or self._eco_scaler is not cur:
                    return
                for ch in list(self._viewers.values()):
                    if ch.eco:
                        ch.push_frame(frame)

        scaler = EcoFrameScaler(ffmpeg_bin=self.ffmpeg_bin, on_eco_frame=on_eco_frame)
        scaler_ref[0] = scaler
        try:
            scaler.start()
            self._eco_scaler = scaler
        except OSError as exc:
            log_debug_event("stream", f"eco scaler start failed device={self.device}: {exc}")
            self._eco_scaler = None

    def _stop_eco_scaler_locked(self) -> None:
        scaler = self._eco_scaler
        self._eco_scaler = None
        if scaler is not None:
            # Stop ffmpeg outside session lock so on_eco_frame cannot block or deadlock
            threading.Thread(target=scaler.stop, daemon=True).start()

    def set_viewer_preview_opts(
        self,
        viewer_id: str,
        eco: bool | None = None,
        mute_frames: bool | None = None,
    ) -> None:
        with self._lock:
            ch = self._viewers.get(viewer_id)
            if not ch:
                return
            ch.set_preview_opts(eco=eco, mute_frames=mute_frames)
            if self._needs_eco_scaler_locked():
                self._start_eco_scaler_locked()
            elif self._eco_scaler is not None:
                self._stop_eco_scaler_locked()

    def set_viewer_visibility(self, viewer_id: str, hidden: bool) -> None:
        with self._lock:
            ch = self._viewers.get(viewer_id)
            if not ch:
                return
            ch.set_paused_bg(hidden)
            if self._needs_eco_scaler_locked():
                self._start_eco_scaler_locked()
            elif self._eco_scaler is not None:
                self._stop_eco_scaler_locked()

    def set_viewer_debug(self, viewer_id: str, debug_motion: bool | None = None, debug_ai: bool | None = None) -> None:
        with self._lock:
            ch = self._viewers.get(viewer_id)
            if not ch:
                return
            if debug_motion is not None:
                ch.debug_motion = bool(debug_motion)
            if debug_ai is not None:
                ch.debug_ai = bool(debug_ai)
            if self._running:
                if self._needs_motion_sampler_locked() and self._motion_sampler is None:
                    self._start_motion_sampler_locked(self._gen)
                elif not self._needs_motion_sampler_locked() and self._motion_sampler is not None:
                    self._stop_motion_sampler_locked()
            if not self._has_debug_motion_viewer_locked() and not self.motion_enabled:
                self._last_motion_event = {"triggered": False, "score": 0.0, "changed_ratio": 0.0, "light_jump": False, "boxes": []}
                self._broadcast_event_locked({"type": "motion", "data": self._last_motion_event})
            if not self._has_debug_ai_viewer_locked() and not self.ai_enabled:
                self._last_ai_result = {"detections": [], "tags": [], "ms": 0}
                self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})

    def should_run(self) -> bool:
        in_sched = self.is_motion_schedule_active()
        motion_armed = self.motion_enabled and self.motion_background_armed and in_sched
        ai_armed = self.ai_enabled and self.motion_background_armed and (in_sched if self.motion_schedule_enabled else True)
        sched_rec_armed = self.record_schedule_enabled and self.is_record_schedule_active()
        return bool(self._viewers) or self.manual_recording or motion_armed or ai_armed or sched_rec_armed

    def _needs_audio_prebuffer_locked(self) -> bool:
        if not (self._running and self.record_audio_enabled and self.audio_manager is not None):
            return False
        motion_active = self.motion_enabled and self.is_motion_schedule_active()
        ai_active = self.ai_enabled and (self.is_motion_schedule_active() if self.motion_schedule_enabled else True)
        sched_active = self.record_schedule_enabled and self.is_record_schedule_active()
        return motion_active or ai_active or sched_active

    def _sync_audio_lease_locked(self) -> None:
        if self.audio_manager is None:
            return
        if self._needs_audio_prebuffer_locked():
            self.audio_manager.acquire_lease(self._audio_lease_id, pref=self.record_audio_device)
        else:
            self.audio_manager.release_lease(self._audio_lease_id)

    def _on_segment_saved(self, entry: dict[str, Any]) -> None:
        if self.on_recording_saved:
            threading.Thread(target=self.on_recording_saved, args=(entry,), daemon=True).start()
        with self._lock:
            self._broadcast_event_locked({"type": "record_saved", "data": entry})

    def _create_recorder_locked(self, trigger: str, use_prebuffer: bool = False) -> Mp4Recorder:
        loc = self.storage.get_active_record_dir()
        pre_frames = list(self._prebuffer) if use_prebuffer else None
        audio_ch = None
        pre_audio: list[tuple[float, bytes]] | None = None
        if self.record_audio_enabled and self.audio_manager is not None:
            audio_ch = self.audio_manager.get_or_create_channel(pref=self.record_audio_device)
            if audio_ch is not None and pre_frames:
                pre_audio = audio_ch.get_prebuffer(since_ts=pre_frames[0][0])
        use_h264_copy = self.fmt == "h264" and self._h264_active
        h264_pre = self._h264_prebuffer.snapshot_with_tail() if (use_h264_copy and use_prebuffer) else None
        seg_sec = (
            self.record_segment_sec
            if (trigger == "schedule" and self.record_schedule_mode == "continuous" and self.record_segment_sec >= 60)
            else 0
        )
        return Mp4Recorder(
            ffmpeg_bin=self.ffmpeg_bin,
            device=self.device,
            camera_name=self.camera_name,
            trigger=trigger,
            loc=loc,
            storage=self.storage,
            prebuffer_frames=pre_frames,
            encoder_cfg=self.encoder_resolver(),
            prebuffer_audio=pre_audio,
            audio_channel=audio_ch,
            width=self.width,
            height=self.height,
            fps=int(round(self.current_fps)) if self.current_fps >= 5.0 else self.fps,
            video_mode="h264_copy" if use_h264_copy else "mjpeg_encode",
            h264_prebuffer=h264_pre,
            segment_sec=seg_sec,
            on_segment_saved=self._on_segment_saved if seg_sec > 0 else None,
        )

    def sync_image_preset(self, now_dt: datetime | None = None, force: bool = False) -> str | None:
        with self._lock:
            if not self.image_auto_enabled or not self.image_presets:
                return None
            target_name = "day" if is_image_daytime(self.image_day_start, self.image_night_start, now_dt=now_dt) else "night"
            preset_vals = self.image_presets.get(target_name)
            if not preset_vals:
                return None
            if not force and self._last_applied_preset == target_name:
                return None
            dev = self.device
        if not dev or not os.path.exists(dev):
            return None
        try:
            res = apply_image_controls(dev, preset_vals)
            with self._lock:
                self._last_applied_preset = target_name
            log_debug_event("image", f"auto preset={target_name} dev={dev} applied={list(res.get('applied', {}).keys())}")
            return target_name
        except Exception as exc:
            log_debug_event("image", f"auto preset={target_name} dev={dev} failed: {exc}")
            return None

    def sync_schedule_state(self) -> None:
        with self._lock:
            if self._running:
                if self._needs_motion_sampler_locked() and self._motion_sampler is None:
                    self._start_motion_sampler_locked(self._gen)
                elif not self._needs_motion_sampler_locked() and self._motion_sampler is not None:
                    self._stop_motion_sampler_locked()
                self._sync_audio_lease_locked()
                self._ensure_scheduled_recorder_locked(time.time())
                self._check_motion_clip_timers_locked(time.time())
                if not self.should_run():
                    self._schedule_idle_stop(1.0)
            elif self.should_run():
                self._start_pipeline_locked()

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_stop(self, delay: float = 2.5) -> None:
        self._cancel_idle_timer()
        if self.should_run():
            return
        timer = threading.Timer(delay, self._check_idle_stop)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _check_idle_stop(self) -> None:
        with self._lock:
            self._idle_timer = None
            if not self.should_run() and self._running:
                self._stop_pipeline_locked(stop_manual_rec=False)

    def add_viewer(
        self,
        viewer_id: str,
        fmt: str | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
        eco: bool = False,
        mute_frames: bool = False,
    ) -> ViewerChannel:
        with self._lock:
            self._cancel_idle_timer()
            ch = ViewerChannel(viewer_id)
            ch.set_preview_opts(eco=eco, mute_frames=mute_frames)
            has_active_session = self._running or bool(self._viewers) or (self._recorder is not None)
            if not has_active_session:
                if fmt:
                    self.fmt = fmt
                if width:
                    self.width = int(width)
                if height:
                    self.height = int(height)
                if fps:
                    self.fps = int(fps)

            self._viewers[viewer_id] = ch
            if not self._running:
                self._start_pipeline_locked()
            elif self._needs_eco_scaler_locked():
                self._start_eco_scaler_locked()

            if not mute_frames and self.latest_frame and (time.time() - self.latest_frame_ts) < 2.0:
                ch.push_frame(self.latest_frame)
            ch.push_event({"type": "state", "data": self.status_dict()})
            return ch

    def remove_viewer(self, viewer_id: str) -> None:
        with self._lock:
            ch = self._viewers.pop(viewer_id, None)
            if ch:
                ch.close()
            if self._running and not self._needs_motion_sampler_locked() and self._motion_sampler is not None:
                self._stop_motion_sampler_locked()
            if self._eco_scaler is not None and not self._needs_eco_scaler_locked():
                self._stop_eco_scaler_locked()
            if not self.should_run():
                self._schedule_idle_stop(2.5)

    def switch_profile(self, fmt: str, width: int, height: int, fps: int) -> dict[str, Any]:
        with self._lock:
            if self._recorder is not None:
                raise RuntimeError("当前正在录像，请先停止录像后再切换分辨率或帧率")
            clean_fmt = str(fmt or "mjpeg").strip() or "mjpeg"
            width_i = int(width)
            height_i = int(height)
            fps_i = int(fps)
            if width_i <= 0 or height_i <= 0 or fps_i <= 0:
                raise ValueError("分辨率与帧率必须为正整数")
            if self._running and clean_fmt == self.fmt and width_i == self.width and height_i == self.height and fps_i == self.fps:
                return self.status_dict()
            self.fmt = clean_fmt
            self.width = width_i
            self.height = height_i
            self.fps = fps_i
            log_debug_event("stream", f"switch_profile device={self.device} -> {self.fmt} {self.width}x{self.height}@{self.fps}fps")
            if self._running:
                self._restart_pipeline_locked()
            elif self.should_run():
                self._start_pipeline_locked()
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            return self.status_dict()

    def apply_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            eff = get_effective_camera_settings(settings, self.camera_id, self.device)
            self.motion_enabled = bool(eff.get("motion_enabled", False))
            self.motion_background_armed = bool(eff.get("motion_background_armed", False))
            self.motion_cooldown_sec = int(eff.get("motion_cooldown_sec", 10))
            self.motion_max_clip_sec = int(eff.get("motion_max_clip_sec", 120))
            self.motion_schedule_enabled = bool(eff.get("motion_schedule_enabled", False))
            self.motion_schedule_start = str(eff.get("motion_schedule_start") or "08:00")
            self.motion_schedule_end = str(eff.get("motion_schedule_end") or "22:00")
            self.motion_schedule_days = list(eff.get("motion_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
            self.record_schedule_enabled = bool(eff.get("record_schedule_enabled", False))
            self.record_schedule_mode = str(eff.get("record_schedule_mode") or "motion_only")
            self.record_schedule_start = str(eff.get("record_schedule_start") or "08:00")
            self.record_schedule_end = str(eff.get("record_schedule_end") or "22:00")
            self.record_schedule_days = list(eff.get("record_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
            self.record_segment_sec = int(eff.get("record_segment_sec", 300) or 300)
            self.record_audio_enabled = bool(eff.get("record_audio_enabled", False))
            self.record_audio_device = str(eff.get("record_audio_device") or "auto")
            self._detector.set_sensitivity(int(eff.get("motion_sensitivity", 55)))
            self._detector.set_light_suppression(bool(eff.get("motion_light_suppression", True)))
            self._detector.set_roi_mask(eff.get("motion_roi_mask"))
            self._detector.set_roi_polygons(
                eff.get("motion_roi_polygons"),
                invert=bool(eff.get("motion_roi_invert", False)),
            )

            prev_tracker_key = (
                self.ai_enabled,
                tuple(self.ai_targets),
                self.ai_custom_classes,
                self.ai_dwell_sec,
                self.ai_tripwire_enabled,
                tuple(tuple(pt) for pt in self.ai_tripwire_line),
            )
            self.ai_enabled = bool(eff.get("ai_enabled", False))
            self.ai_targets = normalize_ai_targets(eff.get("ai_targets"))
            self.ai_custom_classes = str(eff.get("ai_custom_classes") or "").strip()
            self.ai_dwell_sec = max(0, min(300, int(eff.get("ai_dwell_sec", 0) or 0)))
            self.ai_tripwire_enabled = bool(eff.get("ai_tripwire_enabled", False))
            self.ai_tripwire_line = normalize_tripwire_line(eff.get("ai_tripwire_line"))
            self.ai_confidence = float(eff.get("ai_confidence", 0.45))
            self.ai_filter_mode = str(eff.get("ai_filter_mode") or "tag_only")
            self.ai_overlay_enabled = bool(eff.get("ai_overlay_enabled", True))
            self.image_presets = dict(eff.get("image_presets") or {})
            self.image_auto_enabled = bool(eff.get("image_auto_enabled", False))
            self.image_day_start = str(eff.get("image_day_start") or "07:00")
            self.image_night_start = str(eff.get("image_night_start") or "19:00")
            new_tracker_key = (
                self.ai_enabled,
                tuple(self.ai_targets),
                self.ai_custom_classes,
                self.ai_dwell_sec,
                self.ai_tripwire_enabled,
                tuple(tuple(pt) for pt in self.ai_tripwire_line),
            )
            if new_tracker_key != prev_tracker_key:
                self._tracker.reset()

            if not self._needs_motion_sampler_locked():
                self._stop_motion_sampler_locked()
                self._detector.reset()
                self._last_motion_event = {"triggered": False, "score": 0.0, "changed_ratio": 0.0, "light_jump": False, "boxes": []}
                if self._recorder and self._recorder.trigger == "motion":
                    self._stop_recorder_async_locked()
            elif not self.motion_enabled and self._recorder and self._recorder.trigger == "motion":
                self._stop_recorder_async_locked()

            if not self.record_schedule_enabled and self._recorder and self._recorder.trigger == "schedule":
                self._stop_recorder_async_locked()

            if not self.ai_enabled and not self._has_debug_ai_viewer_locked():
                self._last_ai_result = {"detections": [], "tags": [], "ms": 0}
                self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})
                if self._recorder and self._recorder.trigger == "ai":
                    self._stop_recorder_async_locked()
            elif not self.ai_enabled and self._recorder and self._recorder.trigger == "ai":
                self._stop_recorder_async_locked()

            if self._running:
                if self._needs_motion_sampler_locked() and self._motion_sampler is None:
                    self._start_motion_sampler_locked(self._gen)
                self._sync_audio_lease_locked()
                self._ensure_scheduled_recorder_locked(time.time())
                if not self.should_run():
                    self._schedule_idle_stop(1.0)
            elif self.should_run():
                self._start_pipeline_locked()
            else:
                self._sync_audio_lease_locked()

            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            return self.status_dict()

    def active_recording_filenames(self) -> set[str]:
        with self._lock:
            names = set(self._closing_recorders)
            for crec in self._closing_rec_objs:
                names.update(crec.active_filenames())
            if self._recorder is not None:
                names.update(self._recorder.active_filenames())
            return names

    def _finalize_recorder_async(self, rec: Mp4Recorder, broadcast_saved: bool = True) -> None:
        finished: dict[str, Any] | None = None
        deferred: list[dict[str, Any]] = []
        try:
            finished = rec.stop(emit_callbacks=False)
            deferred = rec.drain_deferred_segments()
        finally:
            with self._lock:
                self._closing_recorders.discard(rec.filename)
                if rec in self._closing_rec_objs:
                    self._closing_rec_objs.remove(rec)
        entries = list(deferred)
        if finished:
            entries.append(finished)
        for entry in entries:
            if self.on_recording_saved:
                self.on_recording_saved(entry)
            if broadcast_saved:
                with self._lock:
                    self._broadcast_event_locked({"type": "record_saved", "data": entry})

    def start_manual_recording(self) -> dict[str, Any]:
        old_rec: Mp4Recorder | None = None
        with self._lock:
            self._auto_record_suppress_until = 0.0
            self._cancel_idle_timer()
            self.manual_recording = True
            if not self._running:
                self._start_pipeline_locked()
            if self._recorder and self._recorder.trigger in ("motion", "ai"):
                old_rec = self._recorder
                self._recorder = None
                self._closing_recorders.add(old_rec.filename)
                self._closing_rec_objs.append(old_rec)
            if not self._recorder:
                self._recorder = self._create_recorder_locked("manual", use_prebuffer=False)
            state = self.status_dict()
            self._broadcast_event_locked({"type": "state", "data": state})
        if old_rec is not None:
            threading.Thread(target=self._finalize_recorder_async, args=(old_rec, True), daemon=True).start()
        return state

    def stop_manual_recording(self, stop_any: bool = True) -> dict[str, Any]:
        rec_to_close: Mp4Recorder | None = None
        trigger: str | None = None
        filename: str | None = None
        with self._lock:
            self.manual_recording = False
            if self._recorder and (stop_any or self._recorder.trigger == "manual"):
                rec_to_close = self._recorder
                trigger = rec_to_close.trigger
                filename = rec_to_close.filename
                self._recorder = None
                self._closing_recorders.add(filename)
                self._closing_rec_objs.append(rec_to_close)
                if trigger in ("motion", "ai", "schedule"):
                    self._auto_record_suppress_until = time.time() + max(8.0, float(self.motion_cooldown_sec))
            session_state = self.status_dict()
            self._broadcast_event_locked({"type": "state", "data": session_state})
            if not self.should_run():
                self._schedule_idle_stop(2.0)
        if rec_to_close is not None:
            threading.Thread(target=self._finalize_recorder_async, args=(rec_to_close, True), daemon=True).start()
        return {
            "stopped": rec_to_close is not None,
            "finalizing": rec_to_close is not None,
            "filename": filename,
            "trigger": trigger,
            "session": session_state,
        }

    def stop_all(self) -> None:
        with self._lock:
            self._cancel_idle_timer()
            self.manual_recording = False
            self.motion_background_armed = False
            for ch in self._viewers.values():
                ch.close()
            self._viewers.clear()
            self._stop_pipeline_locked(stop_manual_rec=True)

    def active_recording_filename(self) -> str | None:
        with self._lock:
            return self._recorder.filename if self._recorder else None

    def _stop_recorder_async_locked(self) -> Mp4Recorder | None:
        rec = self._recorder
        if rec is None:
            return None
        self._recorder = None
        self._closing_recorders.add(rec.filename)
        self._closing_rec_objs.append(rec)
        threading.Thread(
            target=self._finalize_recorder_async,
            args=(rec, True),
            daemon=True,
        ).start()
        return rec

    def _stop_recorder_locked(self) -> dict[str, Any] | None:
        rec = self._recorder
        self._recorder = None
        if rec:
            finished = rec.stop(emit_callbacks=False)
            deferred = rec.drain_deferred_segments()
            entries = list(deferred)
            if finished:
                entries.append(finished)
            if entries and self.on_recording_saved:
                cb = self.on_recording_saved
                def _emit_all() -> None:
                    for item in entries:
                        cb(item)
                threading.Thread(target=_emit_all, daemon=True).start()
            return finished
        return None

    def _restart_pipeline_locked(self) -> None:
        self._stop_pipeline_locked(stop_manual_rec=False)
        if self.should_run():
            self._start_pipeline_locked()

    def _start_pipeline_locked(self) -> None:
        if self._running:
            return
        if not os.path.exists(self.device):
            self.last_error = f"设备不存在: {self.device}"
            self._broadcast_event_locked({"type": "error", "message": self.last_error})
            return

        self._gen += 1
        gen = self._gen
        self._running = True
        self.latest_frame = b""
        self.latest_frame_ts = 0.0
        self.last_error = ""
        self._fps_window_start = time.time()
        self._fps_window_frames = 0
        self.current_fps = 0.0
        self._prebuffer.clear()
        self._prebuffer_bytes = 0
        self._h264_prebuffer.clear()
        self._h264_active = False
        self._detector.reset()
        self._tracker.reset()

        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-f",
            "v4l2",
        ]
        if self.fmt:
            cmd.extend(["-input_format", self.fmt])
        cmd.extend(
            [
                "-video_size",
                f"{self.width}x{self.height}",
                "-framerate",
                str(self.fps),
                "-i",
                self.device,
            ]
        )

        h264_r_fd: int | None = None
        h264_w_fd: int | None = None
        if self.fmt == "mjpeg":
            cmd.extend(["-an", "-c:v", "copy", "-f", "image2pipe", "pipe:1"])
        elif self.fmt == "h264":
            cmd.extend(["-map", "0:v:0", "-an", "-vcodec", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"])
            try:
                h264_r_fd, h264_w_fd = os.pipe()
                cmd.extend(
                    [
                        "-map",
                        "0:v:0",
                        "-an",
                        "-c:v",
                        "copy",
                        "-bsf:v",
                        "dump_extra=freq=keyframe",
                        "-f",
                        "h264",
                        f"pipe:{h264_w_fd}",
                    ]
                )
            except OSError as exc:
                log_debug_event("stream", f"h264 pipe unavailable device={self.device}: {exc}")
                h264_r_fd = None
                h264_w_fd = None
        else:
            cmd.extend(["-an", "-vcodec", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"])

        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            }
            if h264_w_fd is not None:
                popen_kwargs["pass_fds"] = (h264_w_fd,)
                popen_kwargs["close_fds"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            if h264_r_fd is not None:
                os.close(h264_r_fd)
            if h264_w_fd is not None:
                os.close(h264_w_fd)
            self._running = False
            self.last_error = f"启动 ffmpeg 失败: {exc}"
            log_debug_event("stream", f"ffmpeg start failed device={self.device}: {exc}")
            self._broadcast_event_locked({"type": "error", "message": self.last_error})
            return

        if h264_w_fd is not None:
            os.close(h264_w_fd)

        self._proc = proc
        log_debug_event(
            "stream",
            f"pipeline started device={self.device} pid={getattr(proc, 'pid', None)} {self.fmt} {self.width}x{self.height}@{self.fps}fps h264_pipe={h264_r_fd is not None}",
        )
        self._reader_thread = threading.Thread(target=self._read_mjpeg_loop, args=(proc, gen), daemon=True)
        self._reader_thread.start()
        if h264_r_fd is not None:
            self._h264_active = True
            self._h264_thread = threading.Thread(target=self._read_h264_loop, args=(h264_r_fd, gen), daemon=True)
            self._h264_thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, args=(proc, gen), daemon=True)
        self._stderr_thread.start()

        if self._needs_motion_sampler_locked():
            self._start_motion_sampler_locked(gen)
        if self._needs_eco_scaler_locked():
            self._start_eco_scaler_locked()
        self._sync_audio_lease_locked()
        self._ensure_scheduled_recorder_locked(time.time())
        if self.image_auto_enabled and self.image_presets:
            threading.Thread(target=self.sync_image_preset, kwargs={"force": True}, daemon=True).start()

    def _start_motion_sampler_locked(self, gen: int) -> None:
        self._stop_motion_sampler_locked()

        def on_gray(gray: bytes) -> None:
            self._handle_motion_frame(gray, gen)

        def on_gray_pair(gray: bytes, src_jpeg: bytes) -> None:
            self._handle_motion_frame(gray, gen, source_frame=src_jpeg)

        def on_tick() -> None:
            with self._lock:
                if gen == self._gen and self._running:
                    now = time.time()
                    self._ensure_scheduled_recorder_locked(now)
                    self._check_motion_clip_timers_locked(now)

        sampler = MotionSampler(
            ffmpeg_bin=self.ffmpeg_bin,
            on_gray_frame=on_gray,
            on_tick=on_tick,
            sample_interval=0.5,
            on_gray_with_jpeg=on_gray_pair,
        )
        sampler.start()
        self._motion_sampler = sampler

    def _stop_motion_sampler_locked(self) -> None:
        sampler = self._motion_sampler
        self._motion_sampler = None
        if sampler is not None:
            sampler.stop()

    def _stop_pipeline_locked(self, stop_manual_rec: bool = True) -> None:
        self._gen += 1
        self._running = False
        self._h264_active = False
        self._stop_motion_sampler_locked()
        self._stop_eco_scaler_locked()
        self._sync_audio_lease_locked()
        if self._recorder and (stop_manual_rec or self._recorder.trigger in ("motion", "ai", "manual", "schedule")):
            self._stop_recorder_locked()

        proc = self._proc
        self._proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        self.current_fps = 0.0

    def _broadcast_frame_locked(self, frame: bytes, fallback_eco: bool = False) -> None:
        for ch in list(self._viewers.values()):
            if not ch.eco or fallback_eco:
                ch.push_frame(frame)

    def _read_h264_loop(self, r_fd: int, gen: int) -> None:
        try:
            while True:
                chunk = os.read(r_fd, 65536)
                if not chunk:
                    break
                now_mono = time.monotonic()
                with self._lock:
                    if gen != self._gen:
                        break
                    self._h264_prebuffer.feed(chunk, now_mono)
                    rec = self._recorder
                if rec is not None and rec.video_mode == "h264_copy":
                    rec.push_h264(chunk, ts_mono=now_mono)
        except OSError:
            pass
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass
            with self._lock:
                if gen == self._gen:
                    self._h264_active = False

    def _broadcast_event_locked(self, event: dict[str, Any]) -> None:
        for ch in list(self._viewers.values()):
            ch.push_event(event)

    def _append_prebuffer_locked(self, frame: bytes, ts_mono: float) -> None:
        while self._prebuffer and (
            len(self._prebuffer) >= (self._prebuffer.maxlen or 90)
            or self._prebuffer_bytes + len(frame) > self._prebuffer_max_bytes
        ):
            _old_ts, dropped = self._prebuffer.popleft()
            self._prebuffer_bytes = max(0, self._prebuffer_bytes - len(dropped))
        self._prebuffer.append((ts_mono, frame))
        self._prebuffer_bytes += len(frame)

    def _read_mjpeg_loop(self, proc: subprocess.Popen[bytes], gen: int) -> None:
        buf = bytearray()
        eoi_search_pos = 2
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while True:
                chunk = stdout.read1(65536) if hasattr(stdout, "read1") else stdout.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    start = buf.find(SOI)
                    if start == -1:
                        if len(buf) > 4:
                            del buf[:-2]
                        eoi_search_pos = 2
                        break
                    if start > 0:
                        del buf[:start]
                        eoi_search_pos = 2
                    end = buf.find(EOI, eoi_search_pos)
                    if end == -1:
                        if len(buf) > 8 * 1024 * 1024:
                            buf.clear()
                            eoi_search_pos = 2
                        else:
                            eoi_search_pos = max(2, len(buf) - 1)
                        break
                    frame = bytes(buf[: end + 2])
                    del buf[: end + 2]
                    eoi_search_pos = 2
                    self._on_frame(frame, gen)
        except Exception:
            pass
        finally:
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    rc = -1
            with self._lock:
                if gen == self._gen and self._running:
                    self._running = False
                    self._proc = None
                    self._stop_motion_sampler_locked()
                    self._stop_eco_scaler_locked()
                    self._h264_active = False
                    self._sync_audio_lease_locked()
                    if self._recorder:
                        self._stop_recorder_async_locked()
                    if not self.last_error:
                        self.last_error = f"摄像头采集已中断 (exit={rc})"
                    log_debug_event("stream", f"pipeline interrupted device={self.device} exit={rc} err={self.last_error}")
                    if self.should_run():
                        self._unexpected_disconnect = True
                        self._reconnect_attempts += 1
                        if self._reconnect_attempts >= 3:
                            self._offline_alert_pending = True
                        delay = min(30.0, 3.0 * (2 ** min(3, self._reconnect_attempts - 1)))
                        self._next_reconnect_ts = time.time() + delay
                    self._broadcast_event_locked({"type": "error", "message": self.last_error})
                    self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
                    self._frame_cond.notify_all()

    def try_reconnect(self, now: float | None = None) -> bool:
        cur = time.time() if now is None else now
        with self._lock:
            if self._running or not self._unexpected_disconnect or not self.should_run():
                return False
            if cur < self._next_reconnect_ts:
                return False
            if not os.path.exists(self.device):
                self._reconnect_attempts += 1
                if self._reconnect_attempts >= 3:
                    self._offline_alert_pending = True
                self._next_reconnect_ts = cur + min(30.0, 3.0 * (2 ** min(3, self._reconnect_attempts - 1)))
                return False
            self._unexpected_disconnect = False
            self._start_pipeline_locked()
            if not self._running:
                self._unexpected_disconnect = True
                self._reconnect_attempts += 1
                if self._reconnect_attempts >= 3:
                    self._offline_alert_pending = True
                self._next_reconnect_ts = cur + min(30.0, 3.0 * (2 ** min(3, self._reconnect_attempts - 1)))
            return self._running

    def consume_offline_alert(self) -> tuple[bool, int, str]:
        with self._lock:
            pending = bool(self._offline_alert_pending and not self._running and self.should_run())
            attempts = self._reconnect_attempts
            last_err = self.last_error
            if not self.should_run():
                self._offline_alert_pending = False
                return False, attempts, last_err
            if pending:
                self._offline_alert_pending = False
                self._offline_alerted = True
            return pending, attempts, last_err

    def consume_offline_recovered(self) -> bool:
        with self._lock:
            if self._offline_recovered_pending:
                self._offline_recovered_pending = False
                return True
            return False

    def wait_for_frame(self, timeout: float = 4.0) -> bytes:
        deadline = time.time() + timeout
        with self._lock:
            while self._running:
                if self.latest_frame and (time.time() - self.latest_frame_ts) < 2.0:
                    return self.latest_frame
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._frame_cond.wait(timeout=min(0.25, rem))
            if self.latest_frame and (time.time() - self.latest_frame_ts) < 2.0:
                return self.latest_frame
            return b""

    def _on_frame(self, frame: bytes, gen: int) -> None:
        now = time.time()
        now_mono = time.monotonic()
        sampler: MotionSampler | None = None
        should_dispatch_ai = False
        ai_min_interval = 0.85
        with self._lock:
            if gen != self._gen:
                return
            self.latest_frame = frame
            self.latest_frame_ts = now
            if self._offline_alerted or self._reconnect_attempts >= 3:
                self._offline_recovered_pending = True
            self._reconnect_attempts = 0
            self._next_reconnect_ts = 0.0
            self._unexpected_disconnect = False
            self._offline_alert_pending = False
            self._offline_alerted = False
            self.frame_count += 1
            self._fps_window_frames += 1
            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                self.current_fps = round(self._fps_window_frames / elapsed, 1)
                self._fps_window_start = now
                self._fps_window_frames = 0
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

            # Drop idle armed prebuffer to 5fps when no active MJPEG viewer or recorder is running
            has_active_mjpeg = self._has_active_mjpeg_viewer_locked()
            if has_active_mjpeg or self._recorder or (now - self._last_prebuf_ts) >= 0.2:
                self._append_prebuffer_locked(frame, now_mono)
                self._last_prebuf_ts = now

            if self._recorder:
                self._recorder.push_frame(frame, ts_mono=now_mono)
                if (now - self._last_timer_check_ts) >= 1.0:
                    self._last_timer_check_ts = now
                    self._ensure_scheduled_recorder_locked(now)
                    self._check_motion_clip_timers_locked(now)
            elif (now - self._last_timer_check_ts) >= 1.0:
                self._last_timer_check_ts = now
                self._ensure_scheduled_recorder_locked(now)

            eco_scaler = self._eco_scaler
            if eco_scaler is not None and not eco_scaler.is_alive:
                self._stop_eco_scaler_locked()
                eco_scaler = None
            if self._viewers:
                fallback_eco = eco_scaler is None or (eco_scaler.frames_out == 0 and (now_mono - eco_scaler.started_at) >= 1.5)
                self._broadcast_frame_locked(frame, fallback_eco=fallback_eco)
            sampler = self._motion_sampler
            debug_ai = self._has_debug_ai_viewer_locked()
            if (self.ai_enabled or debug_ai) and self.ai_manager.is_ready():
                if self._recorder is not None and self._recorder.trigger in ("motion", "ai", "schedule"):
                    # Keep-alive polling while auto-recording so stationary targets remain tracked
                    should_dispatch_ai = True
                    ai_min_interval = 1.2
                elif debug_ai and bool(self._viewers):
                    should_dispatch_ai = True
                    ai_min_interval = 1.0
                elif self.ai_enabled and bool(self._viewers) and self.ai_overlay_enabled:
                    should_dispatch_ai = True
                    ai_min_interval = 1.0
                elif self.ai_enabled and (not self.motion_enabled) and self.motion_background_armed:
                    should_dispatch_ai = True
                    ai_min_interval = 1.5
            self._frame_cond.notify_all()

        if eco_scaler is not None:
            eco_scaler.submit_frame(frame, now=now_mono)
        if sampler is not None:
            sampler.submit_frame(frame)
        if should_dispatch_ai:
            self._maybe_dispatch_ai(frame, gen, now, min_interval=ai_min_interval)

    def _ensure_scheduled_recorder_locked(self, now: float) -> None:
        if (
            self._running
            and self.record_schedule_enabled
            and self.record_schedule_mode == "continuous"
            and self.is_record_schedule_active()
            and self._recorder is None
            and not self.manual_recording
            and now >= self._auto_record_suppress_until
        ):
            self._recorder = self._create_recorder_locked("schedule", use_prebuffer=True)
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

    def collect_alert_clip_frames(self, total_sec: int = 5) -> tuple[list[bytes], float]:
        """Collect ~2s prebuffer + post-trigger frames for short alert video push."""
        dur = max(3, min(10, int(total_sec or 5)))
        with self._lock:
            pre = [f for _ts, f in self._prebuffer]
        if len(pre) > 20:
            step = max(1, len(pre) // 20)
            pre = pre[::step][:20]
        frames: list[bytes] = list(pre)
        last_ref: bytes = frames[-1] if frames else b""

        post_sec = max(1, min(8, dur - 2))
        deadline = time.time() + post_sec
        while time.time() < deadline and len(frames) < 90:
            time.sleep(0.1)
            with self._lock:
                if not self._running:
                    break
                cur = self.latest_frame
            if cur and cur is not last_ref:
                frames.append(cur)
                last_ref = cur
        est_fps = min(15.0, max(5.0, len(frames) / float(dur)))
        return frames, est_fps

    def _read_stderr_loop(self, proc: subprocess.Popen[bytes], gen: int) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for raw in stderr:
                text = raw.decode("utf-8", errors="ignore").strip()
                if text:
                    with self._lock:
                        if gen == self._gen:
                            self.last_error = text
        except Exception:
            pass

    def _maybe_dispatch_ai(self, jpeg_bytes: bytes, gen: int, now: float, min_interval: float = 0.85) -> None:
        with self._lock:
            if (
                (not self.ai_enabled and not self._has_debug_ai_viewer_locked())
                or not jpeg_bytes
                or self._ai_inflight
                or (now - self._last_ai_dispatch_ts) < min_interval
                or not self.ai_manager.is_ready()
            ):
                return
            self._ai_inflight = True
            self._last_ai_dispatch_ts = now
            conf = self.ai_confidence
            targets = list(self.ai_targets)
            custom_classes = self.ai_custom_classes

        def worker_call() -> None:
            try:
                res = self.ai_manager.detect(jpeg_bytes, conf=conf, targets=targets, custom_classes=custom_classes)
                self._on_ai_result(res, gen, source_frame=jpeg_bytes)
            finally:
                with self._lock:
                    self._ai_inflight = False

        threading.Thread(target=worker_call, daemon=True).start()

    def _on_ai_result(self, res: dict[str, Any], gen: int, source_frame: bytes = b"") -> None:
        now = time.time()
        notify_evt: tuple[bytes, str, str, str, list[list[float]]] | None = None
        mqtt_ai_evt: tuple[list[str], bytes] | None = None
        with self._lock:
            debug_ai = self._has_debug_ai_viewer_locked()
            if gen != self._gen or not self._running or (not self.ai_enabled and not debug_ai):
                return
            raw_detections = res.get("detections") or []
            has_roi = self._detector.has_roi()
            annotated_detections: list[dict[str, Any]] = []
            active_detections: list[dict[str, Any]] = []
            for det in raw_detections:
                if not isinstance(det, dict):
                    continue
                det_copy = dict(det)
                bbox = det_copy.get("bbox")
                valid_bbox = (
                    isinstance(bbox, (list, tuple))
                    and len(bbox) == 4
                    and all(isinstance(v, (int, float)) for v in bbox)
                )
                if not valid_bbox:
                    det_copy["_skip_track"] = True
                elif has_roi and not self._detector.bbox_in_roi(bbox):
                    det_copy["outside_roi"] = True
                else:
                    active_detections.append(det_copy)
                annotated_detections.append(det_copy)

            trip_line = self.ai_tripwire_line if self.ai_tripwire_enabled else None
            track_res = self._tracker.update(
                active_detections,
                now=now,
                dwell_sec=float(self.ai_dwell_sec),
                tripwire_line=trip_line,
            )
            tracked_by_idx = track_res["detections"]
            # Merge tracking metadata back into annotated_detections (preserving outside_roi/invalid entries)
            in_idx = 0
            merged_annotated: list[dict[str, Any]] = []
            for d in annotated_detections:
                if d.pop("_skip_track", False) or d.get("outside_roi"):
                    merged_annotated.append(d)
                elif in_idx < len(tracked_by_idx):
                    merged_annotated.append(tracked_by_idx[in_idx])
                    in_idx += 1
                else:
                    merged_annotated.append(d)

            alert_dets = track_res["alert_detections"]
            tags = list(track_res["alert_tags"])
            tripwire_hits = int(track_res["tripwire_hits"])

            self._last_ai_result = {
                "detections": merged_annotated,
                "tags": tags,
                "tripwire_line": trip_line or [],
                "tripwire_hits": tripwire_hits,
                "ms": res.get("ms", 0),
                "ts": now,
                "debug_only": not self.ai_enabled,
            }
            if tags and self.ai_enabled:
                self._last_ai_hit_ts = now
                mqtt_ai_evt = ([f"ai_{t}" for t in tags], source_frame or self.latest_frame)
                if self._recorder:
                    self._recorder.add_ai_detections(tags, alert_dets)
                elif not self.manual_recording and now >= self._auto_record_suppress_until and (self.ai_filter_mode == "filter_record" or not self.motion_enabled):
                    self._recorder = self._create_recorder_locked("ai", use_prebuffer=True)
                    self._recorder.add_ai_detections(tags, alert_dets)
                    self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

                if self.notifier is not None:
                    label_map = {"person": "人形", "pet": "宠物", "vehicle": "车辆", "package": "包裹/箱包", "custom": "自定义目标"}
                    if "person" in tags:
                        ev_kind = "ai_person"
                    elif "vehicle" in tags:
                        ev_kind = "ai_vehicle"
                    elif "package" in tags:
                        ev_kind = "ai_package"
                    elif "pet" in tags:
                        ev_kind = "ai_pet"
                    else:
                        ev_kind = "ai_custom"
                    names = " / ".join(label_map.get(t, t) for t in tags)
                    max_score = max((float(d.get("score", 0.0)) for d in alert_dets), default=0.0)
                    max_dwell = max((float(d.get("dwell_sec", 0.0)) for d in alert_dets), default=0.0)
                    conf_text = f"（最高置信度 {int(round(max_score * 100))}%）" if max_score > 0 else ""
                    extra_parts: list[str] = []
                    if tripwire_hits > 0:
                        extra_parts.append("触发越线")
                    if self.ai_dwell_sec > 0 and max_dwell >= self.ai_dwell_sec:
                        extra_parts.append(f"滞留 {max_dwell:.1f}s")
                    extra_text = f" · {' / '.join(extra_parts)}" if extra_parts else ""
                    ai_boxes = [d["bbox"] for d in alert_dets if d.get("bbox")]
                    snap = source_frame or self.latest_frame
                    notify_evt = (snap, self.camera_name, ev_kind, f"识别目标: {names}{conf_text}{extra_text}", ai_boxes)

            self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})

        if mqtt_ai_evt is not None and self.on_detection_event is not None:
            self.on_detection_event(self.device, mqtt_ai_evt[0], mqtt_ai_evt[1])
        if notify_evt is not None and self.notifier is not None:
            snap, cam_name, ev_kind, detail, ai_boxes = notify_evt
            self.notifier.dispatch_event(
                self.storage.get_settings(),
                device=self.device,
                camera_name=cam_name,
                event_kind=ev_kind,
                detail=detail,
                jpeg_bytes=snap,
                boxes=ai_boxes,
                ffmpeg_bin=self.ffmpeg_bin,
                video_collector=self.collect_alert_clip_frames,
                counterpart_active=bool(self.motion_enabled and self.is_motion_schedule_active()),
            )

    def _handle_motion_frame(self, gray: bytes, gen: int, source_frame: bytes = b"") -> None:
        now = time.time()
        frame_for_ai: bytes = b""
        motion_notify: tuple[bytes, str, float, list[list[float]]] | None = None
        mqtt_motion_snap: bytes | None = None
        with self._lock:
            if gen != self._gen or not self._running:
                return
            motion_active = self.motion_enabled and self.is_motion_schedule_active()
            sched_motion_rec = (
                self.record_schedule_enabled
                and self.record_schedule_mode == "motion_only"
                and self.is_record_schedule_active()
            )
            dbg_motion = self._has_debug_motion_viewer_locked()
            if not motion_active and not sched_motion_rec and not dbg_motion:
                if self.motion_enabled and not self.is_motion_schedule_active():
                    self._detector.reset()
                    self._last_motion_event = {
                        "triggered": False,
                        "score": 0.0,
                        "changed_ratio": 0.0,
                        "light_jump": False,
                        "boxes": [],
                        "outside_schedule": True,
                    }
                    self._check_motion_clip_timers_locked(now)
                    self._broadcast_event_locked({"type": "motion", "data": self._last_motion_event})
                return

            res = self._detector.process_frame(gray, now=now)
            res["debug_only"] = (not motion_active) and (not sched_motion_rec)
            res["outside_schedule"] = self.motion_enabled and (not self.is_motion_schedule_active())
            self._last_motion_event = res

            if res["triggered"] and (motion_active or sched_motion_rec):
                self._last_motion_ts = now
                if motion_active:
                    mqtt_motion_snap = source_frame or self.latest_frame
                    if self.ai_enabled and self.ai_manager.is_ready():
                        frame_for_ai = source_frame or self.latest_frame
                    if self.notifier is not None:
                        m_boxes = [b["bbox"] for b in (res.get("boxes") or []) if isinstance(b, dict) and b.get("bbox")]
                        motion_notify = (source_frame or self.latest_frame, self.camera_name, float(res.get("changed_ratio", 0.0)), m_boxes)
                    if not self._recorder and not self.manual_recording and now >= self._auto_record_suppress_until:
                        if not (self.ai_enabled and self.ai_filter_mode == "filter_record" and self.ai_manager.is_ready()):
                            self._recorder = self._create_recorder_locked("motion", use_prebuffer=True)
                            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
                elif sched_motion_rec:
                    if not self._recorder and not self.manual_recording and now >= self._auto_record_suppress_until:
                        self._recorder = self._create_recorder_locked("schedule", use_prebuffer=True)
                        self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

            self._check_motion_clip_timers_locked(now)
            self._broadcast_event_locked({"type": "motion", "data": res})

        if frame_for_ai:
            self._maybe_dispatch_ai(frame_for_ai, gen, now, min_interval=0.2)
        if mqtt_motion_snap is not None and self.on_detection_event is not None:
            self.on_detection_event(self.device, ["motion"], mqtt_motion_snap)
        if motion_notify is not None and self.notifier is not None:
            snap, cam_name, ratio, m_boxes = motion_notify
            self.notifier.dispatch_event(
                self.storage.get_settings(),
                device=self.device,
                camera_name=cam_name,
                event_kind="motion",
                detail=f"画面变化占比 {ratio}%",
                jpeg_bytes=snap,
                boxes=m_boxes,
                ffmpeg_bin=self.ffmpeg_bin,
                video_collector=self.collect_alert_clip_frames,
                counterpart_active=bool(frame_for_ai),
            )

    def _check_motion_clip_timers_locked(self, now: float) -> None:
        rec = self._recorder
        if not rec or rec.trigger not in ("motion", "ai", "schedule"):
            return
        if rec.trigger == "schedule":
            if not (self.record_schedule_enabled and self.is_record_schedule_active()):
                self._stop_recorder_async_locked()
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
                return
            if self.record_schedule_mode == "motion_only" and (now - self._last_motion_ts) >= self.motion_cooldown_sec:
                self._stop_recorder_async_locked()
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
                return
            if (not rec.is_segmented) and (now - rec.start_ts) >= self.record_segment_sec:
                self._stop_recorder_async_locked()
                self._recorder = self._create_recorder_locked("schedule", use_prebuffer=False)
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            return

        if rec.trigger == "ai":
            last_activity = self._last_ai_hit_ts
        elif self.ai_enabled and self._last_ai_hit_ts >= rec.start_ts:
            last_activity = max(self._last_motion_ts, self._last_ai_hit_ts)
        else:
            last_activity = self._last_motion_ts

        if (now - last_activity) >= self.motion_cooldown_sec:
            self._stop_recorder_async_locked()
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            return
        if (now - rec.start_ts) >= self.motion_max_clip_sec:
            trig = rec.trigger
            self._stop_recorder_async_locked()
            self._recorder = self._create_recorder_locked(trig, use_prebuffer=False)
            if self.ai_enabled and (now - self._last_ai_hit_ts) <= self.motion_cooldown_sec and self._last_ai_result.get("tags"):
                self._recorder.add_ai_detections(
                    list(self._last_ai_result["tags"]),
                    list(self._last_ai_result.get("detections") or []),
                )
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            self._state_seq += 1
            return {
                "session_id": self.session_id,
                "camera_id": self.camera_id,
                "state_seq": self._state_seq,
                "state_ts": round(time.time(), 3),
                "device": self.device,
                "camera_name": self.camera_name,
                "running": self._running,
                "pid": self._proc.pid if (self._proc and self._proc.poll() is None) else None,
                "viewers": len(self._viewers),
                "format": self.fmt,
                "width": self.width,
                "height": self.height,
                "fps": self.fps,
                "current_fps": self.current_fps,
                "manual_recording": self.manual_recording,
                "motion_enabled": self.motion_enabled,
                "motion_background_armed": self.motion_background_armed,
                "motion_schedule_active": self.is_motion_schedule_active(),
                "record_schedule_enabled": self.record_schedule_enabled,
                "record_schedule_active": self.is_record_schedule_active(),
                "record_audio_enabled": self.record_audio_enabled,
                "motion": self._last_motion_event,
                "ai_enabled": self.ai_enabled,
                "ai": self._last_ai_result,
                "encoder": "h264_copy" if (self.fmt == "h264" and self._h264_active) else self.encoder_resolver().get("encoder", "libx264"),
                "h264_passthrough": bool(self.fmt == "h264" and self._h264_active),
                "eco_active": self._eco_scaler is not None,
                "recording": self._recorder.status_dict() if self._recorder else None,
                "last_error": self.last_error,
            }


class StreamManager:
    """Coordinates camera sessions, GPU selection, AI engine, RTSP server, snapshots, and quota cleanup."""

    def __init__(
        self,
        storage: StorageManager,
        ffmpeg_bin: str = "/usr/bin/ffmpeg",
        socket_path: str = "",
    ) -> None:
        self.storage = storage
        self.ffmpeg_bin = ffmpeg_bin
        self.gpu_manager = GpuManager(ffmpeg_bin=self.ffmpeg_bin)
        self.audio_manager = AudioManager(ffmpeg_bin=self.ffmpeg_bin)
        self.ai_manager = AiManager(data_var=self.storage.data_var)
        init_settings = self.storage.get_settings()
        self.ai_manager.configure(
            provider=str(init_settings.get("ai_provider") or "auto"),
            input_size=int(init_settings.get("ai_input_size", 640) or 640),
        )
        set_debug_logging_enabled(bool(init_settings.get("debug_log_enabled", False)))
        self.notifier = AlertNotifier(
            data_var=self.storage.data_var,
            retention_days=int(init_settings.get("notify_history_retention_days", 7) or 7),
        )
        self.rtsp_manager = RtspManager(
            data_var=self.storage.data_var,
            socket_path=socket_path,
            ffmpeg_bin=self.ffmpeg_bin,
        )
        self.feishu_bot = FeishuBotRunner(storage=self.storage, streams=self)
        from briefing import BriefingStateStore
        from mqtt_bridge import MqttBridge

        self.briefing_store = BriefingStateStore(data_var=self.storage.data_var)
        self._briefing_running = threading.Lock()
        self.mqtt_bridge = MqttBridge(storage=self.storage, streams=self)
        self._on_settings_updated: Callable[[dict[str, Any]], None] | None = None

        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._sessions: dict[str, CameraSession] = {}
        self._cached_scan: dict[str, Any] = {"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}
        self._last_scan_ts = 0.0
        self._stop_event = threading.Event()

        # Initial sync for RTSP and Feishu Bot if enabled in persisted settings
        self.get_cameras(force=True)
        init_settings = self.storage.get_settings()
        self.rtsp_manager.sync(init_settings, self._cached_scan["cameras"])
        self.feishu_bot.sync(init_settings)
        self.mqtt_bridge.sync(init_settings)
        threading.Thread(target=self._schedule_watchdog_loop, daemon=True).start()

    def _schedule_watchdog_loop(self) -> None:
        last_storage_check = 0.0
        last_write_probe = 0.0
        last_ro_failed = False
        last_briefing_check = 0.0
        while not self._stop_event.wait(5.0):
            try:
                now = time.time()
                settings = self.storage.get_settings()
                cams = self.get_cameras(force=False).get("cameras", [])
                cam_devs = {c["device"] for c in cams}

                with self._lock:
                    for old_dev, sess in list(self._sessions.items()):
                        if old_dev not in cam_devs and sess.camera_id:
                            moved = next(
                                (c for c in cams if c.get("id") == sess.camera_id and c["device"] not in self._sessions),
                                None,
                            )
                            if moved:
                                self._sessions.pop(old_dev, None)
                                sess.device = moved["device"]
                                sess.camera_name = moved.get("name") or sess.camera_name
                                sess._next_reconnect_ts = 0.0
                                self._sessions[moved["device"]] = sess
                    sessions = list(self._sessions.values())

                for s in sessions:
                    s.sync_schedule_state()
                    s.sync_image_preset()
                    s.try_reconnect(now)
                    if s.consume_offline_recovered():
                        self.notifier.clear_ops_state(s.camera_id or s.device, "ops_camera_offline")
                    else:
                        should_alert, attempts, err_text = s.consume_offline_alert()
                        if should_alert:
                            self.notifier.dispatch_ops_event(
                                settings,
                                key=s.camera_id or s.device,
                                target_name=s.camera_name,
                                event_kind="ops_camera_offline",
                                detail=f"已连续重试 {attempts} 次仍无法连接（{err_text or '设备节点不存在或采集进程退出'}）",
                                now=now,
                            )

                if (now - last_storage_check) >= 60.0:
                    last_storage_check = now
                    events = settings.get("notify_events") or []
                    want_ro = bool(settings.get("notify_enabled")) and "ops_storage_readonly" in events
                    want_low = bool(settings.get("notify_enabled")) and "ops_storage_low" in events
                    if want_ro or want_low:
                        do_write_probe = bool(
                            want_ro and (last_write_probe == 0.0 or last_ro_failed or (now - last_write_probe) >= 600.0)
                        )
                        if do_write_probe:
                            last_write_probe = now
                        health = self.storage.check_storage_health(
                            min_free_gb=float(settings.get("ops_alert_min_free_gb", 5.0) or 0.0),
                            probe_write=do_write_probe,
                        )
                        key = f"storage:{health['path']}"
                        if want_ro:
                            if not health["writable"]:
                                last_ro_failed = True
                                self.notifier.dispatch_ops_event(
                                    settings,
                                    key=key,
                                    target_name=health["label"],
                                    event_kind="ops_storage_readonly",
                                    detail=f"{health['write_error']}，路径：{health['path']}",
                                    now=now,
                                )
                            else:
                                last_ro_failed = False
                                self.notifier.clear_ops_state(key, "ops_storage_readonly")
                        if want_low:
                            if health["low_space"]:
                                self.notifier.dispatch_ops_event(
                                    settings,
                                    key=key,
                                    target_name=health["label"],
                                    event_kind="ops_storage_low",
                                    detail=f"剩余空间 {health['free_gb']} GB，低于告警阈值 {health['min_free_gb']} GB（路径：{health['path']}）",
                                    now=now,
                                )
                            else:
                                self.notifier.clear_ops_state(key, "ops_storage_low")

                for c in cams:
                    eff = get_effective_camera_settings(settings, str(c.get("id") or ""), c["device"])
                    armed = bool(
                        eff.get("motion_background_armed")
                        and (eff.get("motion_enabled") or eff.get("ai_enabled"))
                        and is_in_motion_schedule(eff)
                    )
                    if armed or is_in_record_schedule(eff):
                        sess = self.get_or_create_session(c["device"])
                        sess.sync_schedule_state()

                if (now - last_briefing_check) >= 15.0 and not self._briefing_running.locked():
                    last_briefing_check = now
                    if bool(settings.get("briefing_enabled", False)) and self.notifier._has_active_channel(settings):
                        if cams:
                            any_armed = any(
                                bool(
                                    eff_c.get("motion_background_armed")
                                    and (eff_c.get("motion_enabled") or eff_c.get("ai_enabled"))
                                )
                                for eff_c in (
                                    get_effective_camera_settings(settings, str(c.get("id") or ""), c["device"])
                                    for c in cams
                                )
                            )
                        else:
                            any_armed = bool(
                                settings.get("motion_background_armed")
                                and (settings.get("motion_enabled") or settings.get("ai_enabled"))
                            )
                        if self.briefing_store.is_scheduled_due(settings, any_armed=any_armed):
                            threading.Thread(target=self._run_scheduled_briefing_safe, daemon=True).start()
            except Exception:
                pass

    def _run_scheduled_briefing_safe(self) -> None:
        try:
            self.run_briefing(manual=False)
        except Exception as exc:
            log_debug_event("briefing", f"scheduled briefing failed: {exc}")

    def run_briefing(
        self,
        override_settings: dict[str, Any] | None = None,
        *,
        manual: bool = False,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """Collect today's stats, optional multi-camera contact sheet & VLM summary, and push briefing."""
        from briefing import format_briefing_lines, query_multimodal_summary, stitch_contact_sheet

        if not self._briefing_running.acquire(blocking=False):
            return {
                "ok": False,
                "results": [],
                "error": "正在生成并推送上一份巡检简报，请稍后再试",
            }
        try:
            cur_dt = now_dt or datetime.now()
            eff_settings = self.storage.get_settings()
            if isinstance(override_settings, dict):
                for k, v in override_settings.items():
                    if v is not None:
                        eff_settings[k] = v

            cams = self.get_cameras(force=False).get("cameras", [])
            armed_count = 0
            for c in cams:
                eff_c = get_effective_camera_settings(eff_settings, str(c.get("id") or ""), c["device"])
                if bool(eff_c.get("motion_background_armed") and (eff_c.get("motion_enabled") or eff_c.get("ai_enabled"))):
                    armed_count += 1

            if not manual:
                any_armed = (
                    armed_count > 0
                    if cams
                    else bool(
                        eff_settings.get("motion_background_armed")
                        and (eff_settings.get("motion_enabled") or eff_settings.get("ai_enabled"))
                    )
                )
                if not self.briefing_store.should_run_scheduled(eff_settings, any_armed=any_armed, now_dt=cur_dt):
                    return {"ok": False, "skipped": True, "results": [], "error": ""}

            today_str = cur_dt.strftime("%Y-%m-%d")
            tl = self.storage.list_timeline(date_str=today_str, limit=1)
            counts = tl.get("counts") or {}
            quota_stats = self.storage.get_quota_stats()

            sheet_bytes = b""
            if bool(eff_settings.get("briefing_attach_snapshot", True)) and cams:
                frames: list[bytes] = []
                for c in cams[:4]:
                    dev = c["device"]
                    sess = self.get_session(dev)
                    if sess and sess._running and sess.latest_frame:
                        frames.append(sess.latest_frame)
                    else:
                        try:
                            snap = self.capture_snapshot(dev, save_to_nas=False)
                            if snap.get("bytes"):
                                frames.append(snap["bytes"])
                        except Exception:
                            pass
                if frames:
                    sheet_bytes = stitch_contact_sheet(self.ffmpeg_bin, frames)

            title, lines, plain_prompt = format_briefing_lines(
                now_dt=cur_dt,
                cameras=cams,
                armed_count=armed_count,
                counts=counts,
                quota_stats=quota_stats,
                manual=manual,
            )

            ai_summary = ""
            ai_err = ""
            llm_url = str(eff_settings.get("briefing_llm_url") or "").strip()
            if bool(eff_settings.get("briefing_llm_enabled", False)) and llm_url:
                ok_llm, ai_summary, ai_err = query_multimodal_summary(
                    llm_url=llm_url,
                    api_key=str(eff_settings.get("briefing_llm_api_key") or "").strip(),
                    model=str(eff_settings.get("briefing_llm_model") or "gpt-4o-mini").strip(),
                    stats_text=plain_prompt,
                    jpeg_bytes=sheet_bytes or None,
                )
                if ok_llm and ai_summary:
                    lines.append(f"- AI 巡检结论：{ai_summary}")
                elif ai_err:
                    lines.append(f"- AI 巡检结论：摘要暂不可用（{ai_err}）")

            send_res = self.notifier.send_briefing(
                eff_settings,
                title=title,
                lines=lines,
                detail=ai_summary or plain_prompt.replace("\n", " · "),
                jpeg_bytes=sheet_bytes or None,
            )
            return {
                "ok": send_res["ok"],
                "all_ok": send_res.get("all_ok", send_res["ok"]),
                "title": title,
                "lines": lines,
                "ai_summary": ai_summary,
                "ai_error": ai_err,
                "image_attached": bool(sheet_bytes),
                "results": send_res["results"],
                "error": send_res.get("error", ""),
            }
        finally:
            self._briefing_running.release()

    def active_encoder(self, refresh_gpu: bool = False) -> dict[str, Any]:
        return self.gpu_manager.resolve(self.storage.get_settings(), refresh=refresh_gpu)

    def _on_detection_event(self, device: str, event_kinds: list[str], jpeg_bytes: bytes) -> None:
        self.mqtt_bridge.notify_detection(device, event_kinds, jpeg_bytes)

    def _on_recording_saved(self, _entry: dict[str, Any]) -> None:
        active: set[str] = set()
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            active.update(s.active_recording_filenames())
        self.storage.enforce_quota(active_filenames=active)
        self.mqtt_bridge.request_state_sync()

    def get_cameras(self, force: bool = False) -> dict[str, Any]:
        now = time.time()
        settings = self.storage.get_settings()
        with self._lock:
            need_scan = force or (now - self._last_scan_ts) >= 2.0
            prev_scan = self._cached_scan

        rtsp_sync_cams: list[dict[str, Any]] | None = None
        if need_scan:
            with self._scan_lock:
                with self._lock:
                    now = time.time()
                    still_needed = force or (now - self._last_scan_ts) >= 2.0
                    prev_scan = self._cached_scan
                if still_needed:
                    scanned = scan_cameras(self.ffmpeg_bin, cached_scan=prev_scan)
                    fp_changed = False
                    with self._lock:
                        prev_fp = self._cached_scan.get("fingerprint", "")
                        new_fp = scanned.get("fingerprint", "")
                        self._cached_scan = scanned
                        self._last_scan_ts = time.time()
                        fp_changed = new_fp != prev_fp
                        if prev_fp and fp_changed:
                            rtsp_sync_cams = list(scanned.get("cameras") or [])
                    if fp_changed:
                        cam_briefs = []
                        for c_item in scanned.get("cameras") or []:
                            fmts = [f.get("ffmpeg_format") for f in (c_item.get("formats") or [])]
                            ptz_sup = bool((c_item.get("ptz") or {}).get("supported"))
                            cam_briefs.append(f"{c_item.get('device')}({c_item.get('driver')},fmts={fmts},ptz={ptz_sup})")
                        log_debug_event(
                            "probe",
                            f"cameras={len(cam_briefs)} [{', '.join(cam_briefs)}] errors={scanned.get('errors') or []}",
                        )

        if rtsp_sync_cams is not None:
            self.rtsp_manager.sync(settings, rtsp_sync_cams, force_restart=True)
            self.mqtt_bridge.request_state_sync(include_discovery=True)

        with self._lock:
            resolved_cams = []
            for cam in self._cached_scan.get("cameras", []):
                c_copy = dict(cam)
                raw_name = c_copy.get("raw_name") or c_copy.get("name") or c_copy["device"]
                c_copy["raw_name"] = raw_name
                c_copy["name"] = resolve_camera_name(c_copy, settings)
                c_copy["custom_name"] = c_copy["name"] if c_copy["name"] != raw_name else ""
                resolved_cams.append(c_copy)
            by_dev = {c["device"]: c for c in resolved_cams}
            for dev, sess in list(self._sessions.items()):
                if dev in by_dev:
                    sess.camera_name = by_dev[dev]["name"]
                    if not sess.camera_id and by_dev[dev].get("id"):
                        sess.camera_id = str(by_dev[dev]["id"])
            out = dict(self._cached_scan)
            out["cameras"] = resolved_cams
            return out

    def _resolve_preferred_profile(self, cam: dict[str, Any]) -> dict[str, Any]:
        rec = dict(cam.get("recommended") or {"format": "mjpeg", "width": 1280, "height": 720, "fps": 30})
        settings = self.storage.get_settings()
        cid = str(cam.get("id") or "").strip()
        dev = str(cam.get("device") or "").strip()
        raw_profiles = settings.get("camera_profiles")
        profiles = raw_profiles if isinstance(raw_profiles, dict) else {}
        cam_prof = (profiles.get(cid) if cid else None) or (profiles.get(dev) if dev else None)

        cand_fmt = ""
        cand_w = 0
        cand_h = 0
        cand_fps = 0
        if isinstance(cam_prof, dict) and cam_prof.get("preferred_width") and cam_prof.get("preferred_height"):
            cand_fmt = str(cam_prof.get("preferred_format") or rec.get("format") or "mjpeg").strip()
            cand_w = int(cam_prof.get("preferred_width") or 0)
            cand_h = int(cam_prof.get("preferred_height") or 0)
            cand_fps = int(cam_prof.get("preferred_fps") or rec.get("fps") or 30)
        elif str(settings.get("preferred_device") or "") == dev and settings.get("preferred_format"):
            cand_fmt = str(settings.get("preferred_format") or rec.get("format") or "mjpeg").strip()
            cand_w = int(settings.get("preferred_width") or rec.get("width") or 1280)
            cand_h = int(settings.get("preferred_height") or rec.get("height") or 720)
            cand_fps = int(settings.get("preferred_fps") or rec.get("fps") or 30)

        if not (cand_fmt and cand_w > 0 and cand_h > 0):
            return rec

        formats = cam.get("formats") or []
        if formats:
            fmt_obj = next((f for f in formats if f.get("ffmpeg_format") == cand_fmt), None)
            if fmt_obj is None:
                return rec
            res_list = fmt_obj.get("resolutions") or []
            if res_list:
                res_obj = next(
                    (r for r in res_list if int(r.get("width", 0)) == cand_w and int(r.get("height", 0)) == cand_h),
                    None,
                )
                if res_obj is None:
                    return rec
                fps_list = [int(x) for x in (res_obj.get("fps") or []) if int(x) > 0]
                if fps_list and cand_fps not in fps_list:
                    cand_fps = fps_list[0]
        return {
            "format": cand_fmt,
            "width": cand_w,
            "height": cand_h,
            "fps": cand_fps if cand_fps > 0 else int(rec.get("fps") or 30),
        }

    def get_or_create_session(
        self,
        device: str,
        fmt: str | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: int | None = None,
    ) -> CameraSession:
        with self._lock:
            sess = self._sessions.get(device)
            if sess is not None:
                return sess
            scan = self.get_cameras(force=False)
            cam = next((c for c in scan["cameras"] if c["device"] == device), None)
            if cam is None:
                scan = self.get_cameras(force=True)
                cam = next((c for c in scan["cameras"] if c["device"] == device), None)
            if cam is None:
                raise ValueError(f"未找到可用摄像头设备: {device}")
            pref = self._resolve_preferred_profile(cam)
            sess = CameraSession(
                device=device,
                camera_name=cam["name"],
                ffmpeg_bin=self.ffmpeg_bin,
                storage=self.storage,
                encoder_resolver=self.active_encoder,
                ai_manager=self.ai_manager,
                notifier=self.notifier,
                on_recording_saved=self._on_recording_saved,
                fmt=fmt or pref["format"],
                width=int(width or pref["width"]),
                height=int(height or pref["height"]),
                fps=int(fps or pref["fps"]),
                camera_id=str(cam.get("id") or ""),
                audio_manager=self.audio_manager,
                on_detection_event=self._on_detection_event,
            )
            self._sessions[device] = sess
            return sess

    def get_session(self, device: str) -> CameraSession | None:
        with self._lock:
            return self._sessions.get(device)

    def apply_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        rtsp_keys = {
            "rtsp_enabled",
            "rtsp_port",
            "rtsp_api_port",
            "rtsp_webrtc_port",
            "rtsp_webrtc_candidates",
            "rtsp_audio_enabled",
            "rtsp_audio_device",
            "rtsp_path_prefix",
            "rtsp_auth_enabled",
            "rtsp_username",
            "rtsp_password",
        }
        rtsp_changed = any(k in patch for k in rtsp_keys)
        feishu_keys = {"notify_feishu_bot_enabled", "notify_feishu_app_id", "notify_feishu_app_secret"}
        feishu_changed = any(k in patch for k in feishu_keys)
        mqtt_keys = {
            "mqtt_enabled",
            "mqtt_host",
            "mqtt_port",
            "mqtt_tls",
            "mqtt_username",
            "mqtt_password",
            "mqtt_topic_prefix",
            "mqtt_discovery_prefix",
            "camera_aliases",
        }
        mqtt_changed = any(k in patch for k in mqtt_keys)
        updated = self.storage.update_settings(patch)
        self.ai_manager.configure(
            provider=str(updated.get("ai_provider") or "auto"),
            input_size=int(updated.get("ai_input_size", 640) or 640),
        )
        if "debug_log_enabled" in patch:
            set_debug_logging_enabled(bool(updated.get("debug_log_enabled", False)))
        cams = self.get_cameras(force=False).get("cameras", [])
        with self._lock:
            for sess in self._sessions.values():
                sess.apply_settings(updated)
        if not updated.get("ai_enabled", False) and not any(s.has_debug_ai_viewer() for s in self._sessions.values()):
            self.ai_manager.stop()
        if rtsp_changed:
            self.rtsp_manager.sync(updated, cams, force_restart=True)
        if feishu_changed:
            self.feishu_bot.sync(updated)
        if mqtt_changed:
            self.mqtt_bridge.sync(updated)
        else:
            self.mqtt_bridge.request_state_sync()
        if "notify_history_retention_days" in patch:
            self.notifier.set_retention_days(int(updated.get("notify_history_retention_days", 7) or 7))
        if self._on_settings_updated:
            try:
                self._on_settings_updated(updated)
            except Exception:
                pass
        return self.storage.get_public_settings()

    def capture_snapshot(
        self,
        device: str,
        save_to_nas: bool = True,
        fmt: str | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        scan = self.get_cameras(force=False)
        cam = next((c for c in scan["cameras"] if c["device"] == device), None)
        if cam is None:
            scan = self.get_cameras(force=True)
            cam = next((c for c in scan["cameras"] if c["device"] == device), None)
        if cam is None:
            raise ValueError(f"未找到摄像头设备: {device}")

        jpeg_bytes: bytes = b""
        sess = self.get_session(device)
        if sess and sess._running:
            jpeg_bytes = sess.wait_for_frame(timeout=4.5)
            if not jpeg_bytes and sess._running:
                raise RuntimeError("画面帧正在初始化，请稍后重试")

        if not jpeg_bytes:
            pref = self._resolve_preferred_profile(cam)
            use_fmt = fmt or pref["format"]
            use_w = int(width or pref["width"])
            use_h = int(height or pref["height"])
            cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "v4l2",
            ]
            if use_fmt:
                cmd.extend(["-input_format", use_fmt])
            cmd.extend(
                [
                    "-video_size",
                    f"{use_w}x{use_h}",
                    "-i",
                    device,
                    "-frames:v",
                    "1",
                    "-f",
                    "image2",
                    "-vcodec",
                    "mjpeg",
                    "pipe:1",
                ]
            )
            proc = subprocess.run(cmd, capture_output=True, timeout=8)
            if proc.returncode != 0 or not proc.stdout:
                err_text = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
                raise RuntimeError(err_text or "抓拍失败，请检查摄像头状态")
            jpeg_bytes = proc.stdout

        dt = datetime.now()
        dev_tag = Path(device).name or "cam"
        filename = f"CAP_{dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}.jpg"
        saved_info: dict[str, Any] = {"filename": filename, "size_bytes": len(jpeg_bytes), "saved": False}

        if save_to_nas:
            loc = self.storage.get_active_capture_dir()
            out_dir = Path(loc.path)
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / filename
            idx = 1
            while out_path.exists():
                filename = f"CAP_{dt.strftime('%Y%m%d_%H%M%S')}_{dev_tag}_{idx}.jpg"
                out_path = out_dir / filename
                idx += 1
            out_path.write_bytes(jpeg_bytes)
            saved_info.update(
                {
                    "saved": True,
                    "filename": filename,
                    "dir_id": loc.id,
                    "dir_label": loc.label,
                    "path": str(out_path),
                    "time_text": dt.strftime("%Y-%m-%d %H:%M:%S"),
                }
            )

        return {"bytes": jpeg_bytes, "meta": saved_info}

    def test_ai_on_device(self, device: str) -> dict[str, Any]:
        if not self.ai_manager.is_ready():
            raise RuntimeError("AI 引擎尚未安装，请先在设置页点击安装")
        snap = self.capture_snapshot(device=device, save_to_nas=False)
        settings = self.storage.get_settings()
        res = self.ai_manager.detect(
            snap["bytes"],
            conf=float(settings.get("ai_confidence", 0.45)),
            targets=list(settings.get("ai_targets") or ["person", "pet"]),
            custom_classes=str(settings.get("ai_custom_classes") or ""),
        )
        return res

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            sessions = [s.status_dict() for s in self._sessions.values()]
        active_procs = sum(1 for s in sessions if s["running"])
        if active_procs == 0:
            self.ai_manager.stop()
        return {
            "active_ffmpeg_count": active_procs,
            "idle_zero_cpu": active_procs == 0,
            "sessions": sessions,
        }

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            for sess in self._sessions.values():
                sess.stop_all()
            self._sessions.clear()
        self.ai_manager.stop()
        self.audio_manager.shutdown()
        self.rtsp_manager.stop()
        self.feishu_bot.stop()
        self.mqtt_bridge.stop()
        self.notifier.shutdown(wait=False)
        self.storage.close()
