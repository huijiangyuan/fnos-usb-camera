"""On-demand unified ALSA microphone capture & fan-out manager (zero-idle, shared by recorder & RTSP)."""

from __future__ import annotations

import collections
import queue
import re
import subprocess
import threading
import time
from typing import Any, Callable

from diag_logger import log_debug_event
from v4l2_probe import discover_alsa_capture_devices

AUDIO_SAMPLE_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH = 2  # s16le (16-bit signed little-endian)
AUDIO_CHUNK_MS = 50
AUDIO_CHUNK_BYTES = AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * AUDIO_SAMPLE_WIDTH * AUDIO_CHUNK_MS // 1000  # 1600 B
AUDIO_PREBUFFER_CHUNKS = 90  # ~4.5 seconds (~144 KB RAM)

_ALSA_DEV_RE = re.compile(r"^(?:plug)?hw:\d+,\d+$")


def normalize_alsa_device_pref(raw: Any) -> str:
    """Normalize persisted ALSA audio device preference ('auto' | 'none' | 'hw:X,Y' | 'plughw:X,Y')."""
    pref = str(raw or "auto").strip()[:64]
    if not pref:
        return "auto"
    low = pref.lower()
    if low in ("auto", "none"):
        return low
    if _ALSA_DEV_RE.match(pref):
        return pref
    return "auto"


def canonical_alsa_device_key(dev_id: str) -> str:
    """Map 'plughw:X,Y' and 'hw:X,Y' onto the same physical ALSA key 'hw:X,Y'."""
    s = str(dev_id or "").strip()
    if s.startswith("plughw:"):
        return s[4:]
    return s


def resolve_alsa_capture_device(
    pref: str = "auto",
    discovered: list[dict[str, Any]] | None = None,
) -> str:
    """Resolve an ALSA capture preference into an accessible ALSA device string, or '' if unavailable."""
    norm = normalize_alsa_device_pref(pref)
    if norm == "none":
        return ""
    devs = discovered if discovered is not None else discover_alsa_capture_devices()
    readable = [d for d in devs if d.get("accessible")]
    readable_ids = {str(d.get("id") or "") for d in readable}
    if norm != "auto":
        canon = canonical_alsa_device_key(norm)
        if canon in readable_ids:
            return norm
        return ""
    if not readable:
        return ""
    usb_readable = [d for d in readable if d.get("is_usb")]
    picked = usb_readable[0] if usb_readable else readable[0]
    return str(picked["id"])


class AudioSubscriber:
    """Consumer handle receiving timestamped 50ms s16le PCM chunks."""

    def __init__(
        self,
        sub_id: str,
        callback: Callable[[float, bytes], None] | None = None,
        queue_maxsize: int = 60,
    ) -> None:
        self.sub_id = sub_id
        self.callback = callback
        self.queue: queue.Queue[tuple[float, bytes] | None] | None = (
            None if callback is not None else queue.Queue(maxsize=max(4, queue_maxsize))
        )
        self.closed = threading.Event()

    def push(self, ts_mono: float, pcm: bytes) -> None:
        if self.closed.is_set() or not pcm:
            return
        if self.callback is not None:
            try:
                self.callback(ts_mono, pcm)
            except Exception:
                pass
            return
        q = self.queue
        if q is None:
            return
        try:
            q.put_nowait((ts_mono, pcm))
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait((ts_mono, pcm))
            except queue.Full:
                pass

    def close(self) -> None:
        self.closed.set()
        q = self.queue
        if q is not None:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass


class AudioCaptureChannel:
    """Single on-demand ffmpeg ALSA capture process with 4.5s ring buffer and fan-out."""

    def __init__(
        self,
        device_id: str,
        ffmpeg_bin: str = "/usr/bin/ffmpeg",
        use_plughw: bool = False,
        on_idle_stopped: Callable[[str], None] | None = None,
    ) -> None:
        self.device_id = canonical_alsa_device_key(device_id)
        self.ffmpeg_bin = ffmpeg_bin
        self._on_idle_stopped = on_idle_stopped

        self._lock = threading.RLock()
        self._leases: set[str] = set()
        self._subscribers: dict[str, AudioSubscriber] = {}
        self._prebuffer: collections.deque[tuple[float, bytes]] = collections.deque(maxlen=AUDIO_PREBUFFER_CHUNKS)

        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._idle_timer: threading.Timer | None = None
        self._reconnect_timer: threading.Timer | None = None

        self._running = False
        self._gen = 0
        self._use_plughw = bool(use_plughw or str(device_id).startswith("plughw:"))
        self._chunks_read = 0
        self._reconnect_attempts = 0
        self.last_error: str = ""
        self.last_chunk_ts: float = 0.0

    @staticmethod
    def build_command(ffmpeg_bin: str, alsa_dev: str) -> list[str]:
        """Capture native ALSA format and resample on output side so any USB mic rate/channels work."""
        return [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "alsa",
            "-i",
            alsa_dev,
            "-ac",
            str(AUDIO_CHANNELS),
            "-ar",
            str(AUDIO_SAMPLE_RATE),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "pipe:1",
        ]

    def _effective_alsa_dev(self) -> str:
        if self._use_plughw and self.device_id.startswith("hw:"):
            return "plug" + self.device_id
        return self.device_id

    def _should_run_locked(self) -> bool:
        return bool(self._leases or self._subscribers)

    def _cancel_timers_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
            self._reconnect_timer = None

    def _schedule_idle_stop_locked(self, delay: float = 2.0) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        timer = threading.Timer(delay, self._check_idle_stop)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _check_idle_stop(self) -> None:
        notify_idle = False
        with self._lock:
            self._idle_timer = None
            if not self._should_run_locked():
                self._stop_capture_locked()
                notify_idle = True
        if notify_idle and self._on_idle_stopped is not None:
            try:
                self._on_idle_stopped(self.device_id)
            except Exception:
                pass

    def _schedule_reconnect_locked(self, delay: float) -> None:
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
        timer = threading.Timer(delay, self._try_reconnect)
        timer.daemon = True
        self._reconnect_timer = timer
        timer.start()

    def _try_reconnect(self) -> None:
        with self._lock:
            self._reconnect_timer = None
            if self._should_run_locked() and not self._running:
                self._start_capture_locked()

    def acquire_lease(self, lease_id: str) -> None:
        with self._lock:
            self._leases.add(lease_id)
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if not self._running and self._reconnect_timer is None:
                self._start_capture_locked()

    def release_lease(self, lease_id: str) -> None:
        notify_idle = False
        with self._lock:
            self._leases.discard(lease_id)
            if not self._should_run_locked():
                if self._running:
                    self._schedule_idle_stop_locked(2.0)
                else:
                    self._cancel_timers_locked()
                    self._prebuffer.clear()
                    self._reconnect_attempts = 0
                    notify_idle = True
        if notify_idle and self._on_idle_stopped is not None:
            try:
                self._on_idle_stopped(self.device_id)
            except Exception:
                pass

    def subscribe(
        self,
        sub_id: str,
        callback: Callable[[float, bytes], None] | None = None,
        queue_maxsize: int = 60,
    ) -> AudioSubscriber:
        sub = AudioSubscriber(sub_id=sub_id, callback=callback, queue_maxsize=queue_maxsize)
        with self._lock:
            old = self._subscribers.pop(sub_id, None)
            if old is not None:
                old.close()
            self._subscribers[sub_id] = sub
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if not self._running and self._reconnect_timer is None:
                self._start_capture_locked()
        return sub

    def unsubscribe(self, sub_id: str) -> None:
        notify_idle = False
        with self._lock:
            sub = self._subscribers.pop(sub_id, None)
            if sub is not None:
                sub.close()
            if not self._should_run_locked():
                if self._running:
                    self._schedule_idle_stop_locked(2.0)
                else:
                    self._cancel_timers_locked()
                    self._prebuffer.clear()
                    self._reconnect_attempts = 0
                    notify_idle = True
        if notify_idle and self._on_idle_stopped is not None:
            try:
                self._on_idle_stopped(self.device_id)
            except Exception:
                pass

    def get_prebuffer(self, since_ts: float | None = None) -> list[tuple[float, bytes]]:
        with self._lock:
            if since_ts is None:
                return list(self._prebuffer)
            cutoff = float(since_ts) - (AUDIO_CHUNK_MS / 1000.0)
            return [(ts, pcm) for ts, pcm in self._prebuffer if ts >= cutoff]

    def _start_capture_locked(self) -> None:
        if self._running:
            return
        self._gen += 1
        gen = self._gen
        self._running = True
        self._chunks_read = 0
        alsa_dev = self._effective_alsa_dev()
        cmd = self.build_command(self.ffmpeg_bin, alsa_dev)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            self._running = False
            self.last_error = f"启动音频采集失败: {exc}"
            log_debug_event("audio", f"start failed dev={alsa_dev}: {exc}")
            return

        self._proc = proc
        self.last_error = ""
        log_debug_event("audio", f"capture started dev={alsa_dev} pid={getattr(proc, 'pid', None)}")
        self._reader_thread = threading.Thread(target=self._read_loop, args=(proc, gen, alsa_dev), daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop, args=(proc, gen), daemon=True)
        self._stderr_thread.start()

    def _stop_capture_locked(self) -> None:
        self._gen += 1
        self._running = False
        self._cancel_timers_locked()
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        self._prebuffer.clear()
        log_debug_event("audio", f"capture stopped dev={self.device_id}")

    def stop(self) -> None:
        with self._lock:
            self._leases.clear()
            for sub in list(self._subscribers.values()):
                sub.close()
            self._subscribers.clear()
            self._stop_capture_locked()

    def _stderr_loop(self, proc: subprocess.Popen[bytes], gen: int) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for raw in stderr:
                text = raw.decode("utf-8", errors="ignore").strip()
                if text:
                    with self._lock:
                        if gen == self._gen:
                            self.last_error = text[-240:]
        except Exception:
            pass

    def is_idle(self) -> bool:
        with self._lock:
            return (not self._running) and (not self._should_run_locked()) and (self._idle_timer is None) and (self._reconnect_timer is None)

    def _read_loop(self, proc: subprocess.Popen[bytes], gen: int, alsa_dev: str) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        chunk_dur = AUDIO_CHUNK_MS / 1000.0
        buf = bytearray()
        next_chunk_ts: float | None = None
        chunks_this_run = 0
        try:
            while True:
                data = stdout.read1(AUDIO_CHUNK_BYTES * 2) if hasattr(stdout, "read1") else stdout.read(AUDIO_CHUNK_BYTES)
                if not data:
                    break
                buf.extend(data)
                now_mono = time.monotonic()
                n_chunks = len(buf) // AUDIO_CHUNK_BYTES
                for idx in range(n_chunks):
                    chunk = bytes(buf[:AUDIO_CHUNK_BYTES])
                    del buf[:AUDIO_CHUNK_BYTES]
                    # Tail-align burst chunks to now_mono and never move audio timestamps backwards
                    est_ts = now_mono - (n_chunks - idx) * chunk_dur
                    if next_chunk_ts is None:
                        chunk_ts = est_ts
                    elif est_ts > next_chunk_ts + 0.2:
                        chunk_ts = est_ts
                    else:
                        chunk_ts = next_chunk_ts
                    next_chunk_ts = chunk_ts + chunk_dur
                    chunks_this_run += 1
                    self._on_chunk(chunk_ts, chunk, gen)
        except Exception as exc:
            with self._lock:
                if gen == self._gen:
                    self.last_error = f"音频读取异常: {exc}"
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stderr:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        rc = proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            rc = proc.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            rc = -1
            with self._lock:
                if gen != self._gen:
                    return
                self._running = False
                self._proc = None
                if self._should_run_locked():
                    # If raw hw:X,Y exited before emitting any PCM, retry once immediately with plughw:X,Y
                    if chunks_this_run == 0 and not self._use_plughw and self.device_id.startswith("hw:"):
                        self._use_plughw = True
                        log_debug_event(
                            "audio",
                            f"raw {alsa_dev} exited early (rc={rc}), switching to plug{self.device_id}: {self.last_error}",
                        )
                        self._schedule_reconnect_locked(0.2)
                    else:
                        self._reconnect_attempts += 1
                        delay = min(15.0, 2.0 * (2 ** min(3, self._reconnect_attempts - 1)))
                        log_debug_event(
                            "audio",
                            f"capture exited dev={alsa_dev} rc={rc} chunks={chunks_this_run} retry={delay:.1f}s err={self.last_error}",
                        )
                        self._schedule_reconnect_locked(delay)

    def _on_chunk(self, ts_mono: float, chunk: bytes, gen: int) -> None:
        with self._lock:
            if gen != self._gen or not self._running:
                return
            self._reconnect_attempts = 0
            self._chunks_read += 1
            self.last_chunk_ts = ts_mono
            self._prebuffer.append((ts_mono, chunk))
            subs = list(self._subscribers.values())
        for sub in subs:
            sub.push(ts_mono, chunk)

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "device_id": self.device_id,
                "effective_device": self._effective_alsa_dev(),
                "running": self._running,
                "pid": self._proc.pid if (self._proc and self._proc.poll() is None) else None,
                "leases": len(self._leases),
                "subscribers": len(self._subscribers),
                "prebuffer_chunks": len(self._prebuffer),
                "chunks_read": self._chunks_read,
                "last_error": self.last_error,
            }


class AudioManager:
    """Coordinates shared on-demand ALSA capture channels across recorders and RTSP bridge."""

    def __init__(self, ffmpeg_bin: str = "/usr/bin/ffmpeg") -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self._lock = threading.RLock()
        self._channels: dict[str, AudioCaptureChannel] = {}

    def resolve_device(self, pref: str = "auto") -> str:
        return resolve_alsa_capture_device(pref)

    def _on_channel_idle(self, canon_key: str) -> None:
        with self._lock:
            ch = self._channels.get(canon_key)
            if ch is not None and ch.is_idle():
                self._channels.pop(canon_key, None)

    def get_or_create_channel(self, pref: str = "auto") -> AudioCaptureChannel | None:
        dev_id = self.resolve_device(pref)
        if not dev_id:
            return None
        canon_key = canonical_alsa_device_key(dev_id)
        want_plug = dev_id.startswith("plughw:")
        with self._lock:
            ch = self._channels.get(canon_key)
            if ch is None:
                ch = AudioCaptureChannel(
                    device_id=canon_key,
                    ffmpeg_bin=self.ffmpeg_bin,
                    use_plughw=want_plug,
                    on_idle_stopped=self._on_channel_idle,
                )
                self._channels[canon_key] = ch
            return ch

    def acquire_lease(self, lease_id: str, pref: str = "auto") -> AudioCaptureChannel | None:
        dev_id = self.resolve_device(pref)
        canon_key = canonical_alsa_device_key(dev_id) if dev_id else ""
        want_plug = dev_id.startswith("plughw:")
        with self._lock:
            for existing_key, ch in list(self._channels.items()):
                if existing_key != canon_key:
                    ch.release_lease(lease_id)
            if not canon_key:
                return None
            ch = self._channels.get(canon_key)
            if ch is None:
                ch = AudioCaptureChannel(
                    device_id=canon_key,
                    ffmpeg_bin=self.ffmpeg_bin,
                    use_plughw=want_plug,
                    on_idle_stopped=self._on_channel_idle,
                )
                self._channels[canon_key] = ch
            ch.acquire_lease(lease_id)
            return ch

    def release_lease(self, lease_id: str) -> None:
        with self._lock:
            channels = list(self._channels.values())
        for ch in channels:
            ch.release_lease(lease_id)

    def get_status(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        alsa_devices = discover_alsa_capture_devices()
        readable = [d for d in alsa_devices if d.get("accessible")]
        has_capture = bool(readable)
        has_usb_capture = any(bool(d.get("is_usb")) for d in readable)
        with self._lock:
            active_channels = [ch.status_dict() for ch in self._channels.values()]
        last_err = next((c["last_error"] for c in active_channels if c.get("last_error")), "")
        st = settings or {}
        return {
            "sample_rate": AUDIO_SAMPLE_RATE,
            "channels": AUDIO_CHANNELS,
            "alsa_devices": alsa_devices,
            "has_capture_device": has_capture,
            "has_usb_capture_device": has_usb_capture,
            "resolved_record_device": resolve_alsa_capture_device(
                str(st.get("record_audio_device") or "auto"),
                discovered=alsa_devices,
            )
            if bool(st.get("record_audio_enabled", False))
            else "",
            "resolved_rtsp_device": resolve_alsa_capture_device(
                str(st.get("rtsp_audio_device") or "auto"),
                discovered=alsa_devices,
            )
            if bool(st.get("rtsp_audio_enabled", False))
            else "",
            "active_channels": active_channels,
            "last_error": last_err,
        }

    def shutdown(self) -> None:
        with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
        for ch in channels:
            ch.stop()
