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
from gpu_manager import GpuManager
from notifier import AlertNotifier
from recorder import MotionDetector, MotionSampler, Mp4Recorder
from rtsp_manager import RtspManager
from storage import StorageManager, is_in_motion_schedule
from v4l2_probe import scan_cameras

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


class ViewerChannel:
    """Thread-safe non-blocking frame & event queue for one connected viewer."""

    def __init__(self, viewer_id: str) -> None:
        self.viewer_id = viewer_id
        self.frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._ev_lock = threading.Lock()
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=32)
        self.closed = threading.Event()

    def push_frame(self, frame: bytes) -> None:
        if self.closed.is_set():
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

    def pop_events(self) -> list[dict[str, Any]]:
        with self._ev_lock:
            if not self._events:
                return []
            items = list(self._events)
            self._events.clear()
            return items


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
    ) -> None:
        self.device = device
        self.camera_name = camera_name
        self.ffmpeg_bin = ffmpeg_bin
        self.storage = storage
        self.encoder_resolver = encoder_resolver
        self.ai_manager = ai_manager
        self.notifier = notifier
        self.on_recording_saved = on_recording_saved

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

        self._prebuffer: collections.deque[bytes] = collections.deque(maxlen=90)
        self._prebuffer_bytes: int = 0
        self._prebuffer_max_bytes: int = 16 * 1024 * 1024

        self.manual_recording = False
        self._recorder: Mp4Recorder | None = None
        self._auto_record_suppress_until: float = 0.0
        self._closing_recorders: set[str] = set()
        self.session_id: str = uuid.uuid4().hex[:12]
        self._state_seq: int = 0

        settings = self.storage.get_settings()
        self.motion_enabled = bool(settings.get("motion_enabled", False))
        self.motion_background_armed = bool(settings.get("motion_background_armed", False))
        self.motion_cooldown_sec = int(settings.get("motion_cooldown_sec", 10))
        self.motion_max_clip_sec = int(settings.get("motion_max_clip_sec", 120))
        self.motion_schedule_enabled = bool(settings.get("motion_schedule_enabled", False))
        self.motion_schedule_start = str(settings.get("motion_schedule_start") or "08:00")
        self.motion_schedule_end = str(settings.get("motion_schedule_end") or "22:00")
        self.motion_schedule_days = list(settings.get("motion_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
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

    def should_run(self) -> bool:
        in_sched = self.is_motion_schedule_active()
        motion_armed = self.motion_enabled and self.motion_background_armed and in_sched
        ai_armed = self.ai_enabled and self.motion_background_armed and (in_sched if self.motion_schedule_enabled else True)
        return bool(self._viewers) or self.manual_recording or motion_armed or ai_armed

    def sync_schedule_state(self) -> None:
        with self._lock:
            if self._running and not self.should_run():
                self._schedule_idle_stop(1.0)
            elif not self._running and self.should_run():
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
                ch.closed.set()
            if not self.should_run():
                self._schedule_idle_stop(2.5)

    def switch_profile(self, fmt: str, width: int, height: int, fps: int) -> dict[str, Any]:
        with self._lock:
            if self._recorder is not None:
                raise RuntimeError("当前正在录像，请先停止录像后再切换分辨率或帧率")
            width_i = int(width)
            height_i = int(height)
            fps_i = int(fps)
            if self._running and fmt == self.fmt and width_i == self.width and height_i == self.height and fps_i == self.fps:
                return self.status_dict()
            self.fmt = fmt
            self.width = width_i
            self.height = height_i
            self.fps = fps_i
            if self._running:
                self._restart_pipeline_locked()
            elif self.should_run():
                self._start_pipeline_locked()
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            return self.status_dict()

    def apply_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.motion_enabled = bool(settings.get("motion_enabled", False))
            self.motion_background_armed = bool(settings.get("motion_background_armed", False))
            self.motion_cooldown_sec = int(settings.get("motion_cooldown_sec", 10))
            self.motion_max_clip_sec = int(settings.get("motion_max_clip_sec", 120))
            self.motion_schedule_enabled = bool(settings.get("motion_schedule_enabled", False))
            self.motion_schedule_start = str(settings.get("motion_schedule_start") or "08:00")
            self.motion_schedule_end = str(settings.get("motion_schedule_end") or "22:00")
            self.motion_schedule_days = list(settings.get("motion_schedule_days") or [0, 1, 2, 3, 4, 5, 6])
            self._detector.set_sensitivity(int(settings.get("motion_sensitivity", 55)))
            self._detector.set_light_suppression(bool(settings.get("motion_light_suppression", True)))
            self._detector.set_roi_mask(settings.get("motion_roi_mask"))
            self._detector.set_roi_polygons(
                settings.get("motion_roi_polygons"),
                invert=bool(settings.get("motion_roi_invert", False)),
            )

            self.ai_enabled = bool(settings.get("ai_enabled", False))
            self.ai_targets = list(settings.get("ai_targets") or ["person", "pet"])
            self.ai_confidence = float(settings.get("ai_confidence", 0.45))
            self.ai_filter_mode = str(settings.get("ai_filter_mode") or "tag_only")
            self.ai_overlay_enabled = bool(settings.get("ai_overlay_enabled", True))

            if not self.motion_enabled:
                self._stop_motion_sampler_locked()
                self._detector.reset()
                self._last_motion_event = {"triggered": False, "score": 0.0, "changed_ratio": 0.0, "light_jump": False}
                if self._recorder and self._recorder.trigger == "motion":
                    self._stop_recorder_locked()

            if not self.ai_enabled:
                self._last_ai_result = {"detections": [], "tags": [], "ms": 0}
                self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})
                if self._recorder and self._recorder.trigger == "ai":
                    self._stop_recorder_locked()

            if self._running:
                if self.motion_enabled and self._motion_sampler is None:
                    self._start_motion_sampler_locked(self._gen)
                if not self.should_run():
                    self._schedule_idle_stop(1.0)
            elif self.should_run():
                self._start_pipeline_locked()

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
                loc = self.storage.get_active_record_dir()
                self._recorder = Mp4Recorder(
                    ffmpeg_bin=self.ffmpeg_bin,
                    device=self.device,
                    camera_name=self.camera_name,
                    trigger="manual",
                    loc=loc,
                    storage=self.storage,
                    encoder_cfg=self.encoder_resolver(),
                )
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
                if trigger in ("motion", "ai"):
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
                ch.closed.set()
            self._viewers.clear()
            self._stop_pipeline_locked(stop_manual_rec=True)

    def active_recording_filename(self) -> str | None:
        with self._lock:
            return self._recorder.filename if self._recorder else None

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
            self._broadcast_event_locked({"type": "error", "message": self.last_error})
            return

        self._proc = proc
        self._reader_thread = threading.Thread(target=self._read_mjpeg_loop, args=(proc, gen), daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, args=(proc, gen), daemon=True)
        self._stderr_thread.start()

        if self.motion_enabled:
            self._start_motion_sampler_locked(gen)

    def _start_motion_sampler_locked(self, gen: int) -> None:
        self._stop_motion_sampler_locked()

        def on_gray(gray: bytes) -> None:
            self._handle_motion_frame(gray, gen)

        def on_tick() -> None:
            with self._lock:
                if gen == self._gen and self._running:
                    self._check_motion_clip_timers_locked(time.time())

        sampler = MotionSampler(
            ffmpeg_bin=self.ffmpeg_bin,
            on_gray_frame=on_gray,
            on_tick=on_tick,
            sample_interval=0.5,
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
        if self._recorder and (stop_manual_rec or self._recorder.trigger in ("motion", "ai", "manual")):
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

    def _append_prebuffer_locked(self, frame: bytes) -> None:
        while self._prebuffer and (
            len(self._prebuffer) >= (self._prebuffer.maxlen or 90)
            or self._prebuffer_bytes + len(frame) > self._prebuffer_max_bytes
        ):
            dropped = self._prebuffer.popleft()
            self._prebuffer_bytes = max(0, self._prebuffer_bytes - len(dropped))
        self._prebuffer.append(frame)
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
                    if self._recorder:
                        self._stop_recorder_locked()
                    if not self.last_error:
                        self.last_error = f"摄像头采集已中断 (exit={rc})"
                    self._broadcast_event_locked({"type": "error", "message": self.last_error})
                    self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
                    self._frame_cond.notify_all()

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
        sampler: MotionSampler | None = None
        should_dispatch_ai = False
        ai_min_interval = 0.85
        with self._lock:
            if gen != self._gen:
                return
            self.latest_frame = frame
            self.latest_frame_ts = now
            self.frame_count += 1
            self._fps_window_frames += 1
            elapsed = now - self._fps_window_start
            if elapsed >= 1.0:
                self.current_fps = round(self._fps_window_frames / elapsed, 1)
                self._fps_window_start = now
                self._fps_window_frames = 0
                self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

            if self._viewers or self._recorder or (now - self._last_prebuf_ts) >= 0.066:
                self._append_prebuffer_locked(frame)
                self._last_prebuf_ts = now

            if self._recorder:
                self._recorder.push_frame(frame)
                if (now - self._last_timer_check_ts) >= 1.0:
                    self._last_timer_check_ts = now
                    self._check_motion_clip_timers_locked(now)

            if self._viewers:
                self._broadcast_frame_locked(frame)
            sampler = self._motion_sampler
            if self.ai_enabled and self.ai_manager.is_ready():
                if self._recorder is not None and self._recorder.trigger in ("motion", "ai"):
                    # Keep-alive polling while auto-recording so stationary targets remain tracked
                    should_dispatch_ai = True
                    ai_min_interval = 1.2
                elif not self.motion_enabled:
                    if bool(self._viewers) or self.motion_background_armed:
                        should_dispatch_ai = True
                        ai_min_interval = 1.0 if self._viewers else 1.5
                elif bool(self._viewers) and self.ai_overlay_enabled and (now - self._last_ai_hit_ts) < 5.0:
                    should_dispatch_ai = True
                    ai_min_interval = 1.0
            self._frame_cond.notify_all()

        if sampler is not None:
            sampler.submit_frame(frame)
        if should_dispatch_ai:
            self._maybe_dispatch_ai(frame, gen, now, min_interval=ai_min_interval)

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
                not self.ai_enabled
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
                self._on_ai_result(res, gen)
            finally:
                with self._lock:
                    self._ai_inflight = False

        threading.Thread(target=worker_call, daemon=True).start()

    def _on_ai_result(self, res: dict[str, Any], gen: int) -> None:
        now = time.time()
        notify_evt: tuple[bytes, str, str, str] | None = None
        with self._lock:
            if gen != self._gen or not self._running or not self.ai_enabled:
                return
            detections = res.get("detections") or []
            tags = res.get("tags") or []
            self._last_ai_result = {
                "detections": detections,
                "tags": tags,
                "ms": res.get("ms", 0),
                "ts": now,
            }
            if tags:
                self._last_ai_hit_ts = now
                if self._recorder:
                    self._recorder.add_ai_detections(tags, detections)
                elif not self.manual_recording and now >= self._auto_record_suppress_until and (self.ai_filter_mode == "filter_record" or not self.motion_enabled):
                    loc = self.storage.get_active_record_dir()
                    self._recorder = Mp4Recorder(
                        ffmpeg_bin=self.ffmpeg_bin,
                        device=self.device,
                        camera_name=self.camera_name,
                        trigger="ai",
                        loc=loc,
                        storage=self.storage,
                        prebuffer_frames=list(self._prebuffer),
                        encoder_cfg=self.encoder_resolver(),
                    )
                    self._recorder.add_ai_detections(tags, detections)
                    self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

                if self.notifier is not None:
                    ev_kind = "ai_person" if "person" in tags else "ai_pet"
                    names = " / ".join("人形" if t == "person" else "宠物" for t in tags)
                    max_score = max((float(d.get("score", 0.0)) for d in detections), default=0.0)
                    conf_text = f"（最高置信度 {int(round(max_score * 100))}%）" if max_score > 0 else ""
                    notify_evt = (self.latest_frame, self.camera_name, ev_kind, f"识别目标: {names}{conf_text}")

            self._broadcast_event_locked({"type": "ai_detections", "data": self._last_ai_result})

        if notify_evt is not None and self.notifier is not None:
            snap, cam_name, ev_kind, detail = notify_evt
            self.notifier.dispatch_event(
                self.storage.get_settings(),
                device=self.device,
                camera_name=cam_name,
                event_kind=ev_kind,
                detail=detail,
                jpeg_bytes=snap,
            )

    def _handle_motion_frame(self, gray: bytes, gen: int) -> None:
        now = time.time()
        frame_for_ai: bytes = b""
        motion_notify: tuple[bytes, str, float] | None = None
        with self._lock:
            if gen != self._gen or not self.motion_enabled:
                return
            if not self.is_motion_schedule_active():
                self._detector.reset()
                self._last_motion_event = {
                    "triggered": False,
                    "score": 0.0,
                    "changed_ratio": 0.0,
                    "light_jump": False,
                    "outside_schedule": True,
                }
                self._check_motion_clip_timers_locked(now)
                self._broadcast_event_locked({"type": "motion", "data": self._last_motion_event})
                return
            res = self._detector.process_frame(gray, now=now)
            self._last_motion_event = res
            if res["triggered"]:
                self._last_motion_ts = now
                if self.ai_enabled and self.ai_manager.is_ready():
                    frame_for_ai = self.latest_frame
                if self.notifier is not None:
                    motion_notify = (self.latest_frame, self.camera_name, float(res.get("changed_ratio", 0.0)))
                if not self._recorder and not self.manual_recording and now >= self._auto_record_suppress_until:
                    if not (self.ai_enabled and self.ai_filter_mode == "filter_record" and self.ai_manager.is_ready()):
                        loc = self.storage.get_active_record_dir()
                        self._recorder = Mp4Recorder(
                            ffmpeg_bin=self.ffmpeg_bin,
                            device=self.device,
                            camera_name=self.camera_name,
                            trigger="motion",
                            loc=loc,
                            storage=self.storage,
                            prebuffer_frames=list(self._prebuffer),
                            encoder_cfg=self.encoder_resolver(),
                        )
                        self._broadcast_event_locked({"type": "state", "data": self.status_dict()})

            self._check_motion_clip_timers_locked(now)
            self._broadcast_event_locked({"type": "motion", "data": res})

        if motion_notify is not None and self.notifier is not None:
            snap, cam_name, ratio = motion_notify
            self.notifier.dispatch_event(
                self.storage.get_settings(),
                device=self.device,
                camera_name=cam_name,
                event_kind="motion",
                detail=f"画面变化占比 {ratio}%",
                jpeg_bytes=snap,
            )
        if frame_for_ai:
            self._maybe_dispatch_ai(frame_for_ai, gen, now, min_interval=0.85)

    def _check_motion_clip_timers_locked(self, now: float) -> None:
        rec = self._recorder
        if not rec or rec.trigger not in ("motion", "ai"):
            return
        if rec.trigger == "ai":
            last_activity = self._last_ai_hit_ts
        elif self.ai_enabled and self._last_ai_hit_ts >= rec.start_ts:
            last_activity = max(self._last_motion_ts, self._last_ai_hit_ts)
        else:
            last_activity = self._last_motion_ts

        if (now - last_activity) >= self.motion_cooldown_sec:
            finished = self._stop_recorder_locked()
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            if finished:
                self._broadcast_event_locked({"type": "record_saved", "data": finished})
            return
        if (now - rec.start_ts) >= self.motion_max_clip_sec:
            trig = rec.trigger
            finished = self._stop_recorder_locked()
            loc = self.storage.get_active_record_dir()
            self._recorder = Mp4Recorder(
                ffmpeg_bin=self.ffmpeg_bin,
                device=self.device,
                camera_name=self.camera_name,
                trigger=trig,
                loc=loc,
                storage=self.storage,
                encoder_cfg=self.encoder_resolver(),
            )
            if self.ai_enabled and (now - self._last_ai_hit_ts) <= self.motion_cooldown_sec and self._last_ai_result.get("tags"):
                self._recorder.add_ai_detections(
                    list(self._last_ai_result["tags"]),
                    list(self._last_ai_result.get("detections") or []),
                )
            self._broadcast_event_locked({"type": "state", "data": self.status_dict()})
            if finished:
                self._broadcast_event_locked({"type": "record_saved", "data": finished})

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            self._state_seq += 1
            return {
                "session_id": self.session_id,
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
        self.ai_manager = AiManager(data_var=self.storage.data_var)
        self.notifier = AlertNotifier()
        self.rtsp_manager = RtspManager(
            data_var=self.storage.data_var,
            socket_path=socket_path,
            ffmpeg_bin=self.ffmpeg_bin,
        )

        self._lock = threading.RLock()
        self._sessions: dict[str, CameraSession] = {}
        self._cached_scan: dict[str, Any] = {"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}
        self._last_scan_ts = 0.0
        self._stop_event = threading.Event()

        # Initial sync for RTSP if enabled in persisted settings
        self.get_cameras(force=True)
        self.rtsp_manager.sync(self.storage.get_settings(), self._cached_scan["cameras"])
        threading.Thread(target=self._schedule_watchdog_loop, daemon=True).start()

    def _schedule_watchdog_loop(self) -> None:
        while not self._stop_event.wait(15.0):
            try:
                settings = self.storage.get_settings()
                with self._lock:
                    sessions = list(self._sessions.values())
                for s in sessions:
                    s.sync_schedule_state()
                if (
                    not sessions
                    and settings.get("motion_background_armed")
                    and (settings.get("motion_enabled") or settings.get("ai_enabled"))
                    and is_in_motion_schedule(settings)
                ):
                    cams = self.get_cameras(force=False).get("cameras", [])
                    if cams:
                        pref = str(settings.get("preferred_device") or "")
                        target = next((c["device"] for c in cams if c["device"] == pref), cams[0]["device"])
                        sess = self.get_or_create_session(target)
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
        with self._lock:
            prev_fp = self._cached_scan.get("fingerprint", "")
            if force or (now - self._last_scan_ts) >= 2.0:
                self._cached_scan = scan_cameras(self.ffmpeg_bin)
                self._last_scan_ts = now
                by_dev = {c["device"]: c for c in self._cached_scan["cameras"]}
                for dev, sess in list(self._sessions.items()):
                    if dev in by_dev:
                        sess.camera_name = by_dev[dev]["name"]
                if prev_fp and self._cached_scan.get("fingerprint") != prev_fp:
                    self.rtsp_manager.sync(self.storage.get_settings(), self._cached_scan["cameras"], force_restart=True)
            return dict(self._cached_scan)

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
            rec = cam["recommended"]
            sess = CameraSession(
                device=device,
                camera_name=cam["name"],
                ffmpeg_bin=self.ffmpeg_bin,
                storage=self.storage,
                encoder_resolver=self.active_encoder,
                ai_manager=self.ai_manager,
                notifier=self.notifier,
                on_recording_saved=self._on_recording_saved,
                fmt=fmt or rec["format"],
                width=int(width or rec["width"]),
                height=int(height or rec["height"]),
                fps=int(fps or rec["fps"]),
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
            "rtsp_path_prefix",
            "rtsp_auth_enabled",
            "rtsp_username",
            "rtsp_password",
        }
        rtsp_changed = any(k in patch for k in rtsp_keys)
        updated = self.storage.update_settings(patch)
        with self._lock:
            for sess in self._sessions.values():
                sess.apply_settings(updated)
            cams = list(self._cached_scan.get("cameras") or [])
        if not updated.get("ai_enabled", False):
            self.ai_manager.stop()
        if rtsp_changed:
            self.rtsp_manager.sync(updated, cams, force_restart=True)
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
            rec = cam["recommended"]
            use_fmt = fmt or rec["format"]
            use_w = int(width or rec["width"])
            use_h = int(height or rec["height"])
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
        self.rtsp_manager.stop()
