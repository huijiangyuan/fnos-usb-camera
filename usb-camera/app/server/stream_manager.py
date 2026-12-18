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

from ai_detector import AiManager
from audio_manager import AudioManager
from diag_logger import log_debug_event, set_debug_logging_enabled
from feishu_app import FeishuBotRunner
from gpu_manager import GpuManager
from notifier import AlertNotifier
from recorder import MotionDetector, MotionSampler, Mp4Recorder
from rtsp_manager import RtspManager
from storage import (
    StorageManager,
    get_effective_camera_settings,
    is_in_motion_schedule,
    is_in_record_schedule,
    resolve_camera_name,
)
from v4l2_probe import scan_cameras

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
        self.debug_motion = False
        self.debug_ai = False

    def set_paused_bg(self, paused: bool) -> None:
        with self._ev_lock:
            changed = self.paused_bg != bool(paused)
            self.paused_bg = bool(paused)
            if changed and not self.paused_bg:
                self._cond.notify_all()

    def close(self) -> None:
        with self._ev_lock:
            self.closed.set()
            self._cond.notify_all()

    def push_frame(self, frame: bytes) -> None:
        if self.closed.is_set() or self.paused_bg:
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
            if not self.closed.is_set() and not self.paused_bg:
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
            if not self.paused_bg and self._latest_frame and self._frame_seq != last_frame_seq:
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
        self.session_id: str = uuid.uuid4().hex[:12]
        self._state_seq: int = 0
        self._reconnect_attempts: int = 0
        self._next_reconnect_ts: float = 0.0
        self._unexpected_disconnect: bool = False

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
        self.ai_targets = list(settings.get("ai_targets") or ["person", "pet"])
        self.ai_confidence = float(settings.get("ai_confidence", 0.45))
        self.ai_filter_mode = str(settings.get("ai_filter_mode") or "tag_only")
        self.ai_overlay_enabled = bool(settings.get("ai_overlay_enabled", True))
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

    def _create_recorder_locked(self, trigger: str, use_prebuffer: bool = False) -> Mp4Recorder:
        loc = self.storage.get_active_record_dir()
        pre_frames = list(self._prebuffer) if use_prebuffer else None
        audio_ch = None
        pre_audio: list[tuple[float, bytes]] | None = None
        if self.record_audio_enabled and self.audio_manager is not None:
            audio_ch = self.audio_manager.get_or_create_channel(pref=self.record_audio_device)
            if audio_ch is not None and pre_frames:
                pre_audio = audio_ch.get_prebuffer(since_ts=pre_frames[0][0])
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
            fps=int(round(self.current_fps)) if self.current_fps >= 1.0 else self.fps,
        )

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
    ) -> ViewerChannel:
        with self._lock:
            self._cancel_idle_timer()
            ch = ViewerChannel(viewer_id)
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

            if self.latest_frame and (time.time() - self.latest_frame_ts) < 2.0:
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

            self.ai_enabled = bool(eff.get("ai_enabled", False))
            self.ai_targets = list(eff.get("ai_targets") or ["person", "pet"])
            self.ai_confidence = float(eff.get("ai_confidence", 0.45))
            self.ai_filter_mode = str(eff.get("ai_filter_mode") or "tag_only")
            self.ai_overlay_enabled = bool(eff.get("ai_overlay_enabled", True))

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
            if self._recorder is not None:
                names.add(self._recorder.filename)
            return names

    def _finalize_recorder_async(self, rec: Mp4Recorder, broadcast_saved: bool = True) -> None:
        finished: dict[str, Any] | None = None
        try:
            finished = rec.stop()
        finally:
            with self._lock:
                self._closing_recorders.discard(rec.filename)
        if finished:
            if self.on_recording_saved:
                self.on_recording_saved(finished)
            if broadcast_saved:
                with self._lock:
                    self._broadcast_event_locked({"type": "record_saved", "data": finished})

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
            finished = rec.stop()
            if finished and self.on_recording_saved:
                threading.Thread(target=self.on_recording_saved, args=(finished,), daemon=True).start()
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
        self._detector.reset()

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

        if self.fmt == "mjpeg":
            cmd.extend(["-an", "-c:v", "copy", "-f", "image2pipe", "pipe:1"])
        else:
            cmd.extend(["-an", "-vcodec", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"])

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            self._running = False
            self.last_error = f"启动 ffmpeg 失败: {exc}"
            log_debug_event("stream", f"ffmpeg start failed device={self.device}: {exc}")
            self._broadcast_event_locked({"type": "error", "message": self.last_error})
            return

        self._proc = proc
        log_debug_event(
            "stream",
            f"pipeline started device={self.device} pid={getattr(proc, 'pid', None)} {self.fmt} {self.width}x{self.height}@{self.fps}fps",
        )
        self._reader_thread = threading.Thread(target=self._read_mjpeg_loop, args=(proc, gen), daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, args=(proc, gen), daemon=True)
        self._stderr_thread.start()

        if self._needs_motion_sampler_locked():
            self._start_motion_sampler_locked(gen)
        self._sync_audio_lease_locked()
        self._ensure_scheduled_recorder_locked(time.time())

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
        self._stop_motion_sampler_locked()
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

    def _broadcast_frame_locked(self, frame: bytes) -> None:
        for ch in list(self._viewers.values()):
            ch.push_frame(frame)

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
                    self._sync_audio_lease_locked()
                    if self._recorder:
                        self._stop_recorder_async_locked()
                    if not self.last_error:
                        self.last_error = f"摄像头采集已中断 (exit={rc})"
                    log_debug_event("stream", f"pipeline interrupted device={self.device} exit={rc} err={self.last_error}")
                    if self.should_run():
                        self._unexpected_disconnect = True
                        self._reconnect_attempts += 1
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
                self._next_reconnect_ts = cur + min(30.0, 3.0 * (2 ** min(3, self._reconnect_attempts - 1)))
                return False
            self._unexpected_disconnect = False
            self._start_pipeline_locked()
            return self._running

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
            self._reconnect_attempts = 0
            self._next_reconnect_ts = 0.0
            self._unexpected_disconnect = False
            self.frame_count += 1
            self._fps_window_frames += 1
            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                self.current_fps = round(self._fps_window_frames / elapsed, 1)
                self._fps_window_start = now
                self._fps_window_frames = 0
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

            if self._viewers or self._recorder or (now - self._last_prebuf_ts) >= 0.066:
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

            if self._viewers:
                self._broadcast_frame_locked(frame)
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

        def worker_call() -> None:
            try:
                res = self.ai_manager.detect(jpeg_bytes, conf=conf, targets=targets)
                self._on_ai_result(res, gen, source_frame=jpeg_bytes)
            finally:
                with self._lock:
                    self._ai_inflight = False

        threading.Thread(target=worker_call, daemon=True).start()

    def _on_ai_result(self, res: dict[str, Any], gen: int, source_frame: bytes = b"") -> None:
        now = time.time()
        notify_evt: tuple[bytes, str, str, str, list[list[float]]] | None = None
        with self._lock:
            debug_ai = self._has_debug_ai_viewer_locked()
            if gen != self._gen or not self._running or (not self.ai_enabled and not debug_ai):
                return
            raw_detections = res.get("detections") or []
            raw_tags = res.get("tags") or []
            has_roi = self._detector.has_roi()
            annotated_detections: list[dict[str, Any]] = []
            active_detections: list[dict[str, Any]] = []
            for det in raw_detections:
                if not isinstance(det, dict):
                    continue
                det_copy = dict(det)
                if has_roi and not self._detector.bbox_in_roi(det_copy.get("bbox")):
                    det_copy["outside_roi"] = True
                else:
                    active_detections.append(det_copy)
                annotated_detections.append(det_copy)

            if has_roi:
                tags: list[str] = []
                for det in active_detections:
                    t = det.get("tag")
                    if t and t not in tags:
                        tags.append(str(t))
            else:
                tags = list(raw_tags)

            self._last_ai_result = {
                "detections": annotated_detections,
                "tags": tags,
                "ms": res.get("ms", 0),
                "ts": now,
                "debug_only": not self.ai_enabled,
            }
            if tags and self.ai_enabled:
                self._last_ai_hit_ts = now
                if self._recorder:
                    self._recorder.add_ai_detections(tags, active_detections)
                elif not self.manual_recording and now >= self._auto_record_suppress_until and (self.ai_filter_mode == "filter_record" or not self.motion_enabled):
                    self._recorder = self._create_recorder_locked("ai", use_prebuffer=True)
                    self._recorder.add_ai_detections(tags, active_detections)
                    self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

                if self.notifier is not None:
                    ev_kind = "ai_person" if "person" in tags else "ai_pet"
                    names = " / ".join("人形" if t == "person" else "宠物" for t in tags)
                    max_score = max((float(d.get("score", 0.0)) for d in active_detections), default=0.0)
                    conf_text = f"（最高置信度 {int(round(max_score * 100))}%）" if max_score > 0 else ""
                    ai_boxes = [d["bbox"] for d in active_detections if d.get("bbox")]
                    snap = source_frame or self.latest_frame
                    notify_evt = (snap, self.camera_name, ev_kind, f"识别目标: {names}{conf_text}", ai_boxes)

            self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})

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
            if (now - rec.start_ts) >= self.record_segment_sec:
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
                "encoder": self.encoder_resolver().get("encoder", "libx264"),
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
        threading.Thread(target=self._schedule_watchdog_loop, daemon=True).start()

    def _schedule_watchdog_loop(self) -> None:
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
                    s.try_reconnect(now)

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
            except Exception:
                pass

    def active_encoder(self, refresh_gpu: bool = False) -> dict[str, Any]:
        return self.gpu_manager.resolve(self.storage.get_settings(), refresh=refresh_gpu)

    def _on_recording_saved(self, _entry: dict[str, Any]) -> None:
        active: set[str] = set()
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            active.update(s.active_recording_filenames())
        self.storage.enforce_quota(active_filenames=active)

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
        updated = self.storage.update_settings(patch)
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
        self.notifier.shutdown(wait=False)
        self.storage.close()
