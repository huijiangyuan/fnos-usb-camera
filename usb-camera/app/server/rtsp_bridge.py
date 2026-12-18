#!/usr/bin/env python3
"""On-demand bridge launched by go2rtc exec: pulls MJPEG (+ internal PCM audio) from app.sock -> ffmpeg -> RTSP."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from recorder import AUDIO_CHANNELS, AUDIO_SAMPLE_RATE, AUDIO_SILENCE_100MS, MkvStreamMuxer, parse_jpeg_size  # noqa: E402

DEFAULT_LIBVA_DRIVERS_PATH = "/usr/trim/lib/mediasrv/lib/dri:/usr/lib/x86_64-linux-gnu/dri"
PCM_CHUNK_BYTES = AUDIO_SAMPLE_RATE * AUDIO_CHANNELS * 2 * 50 // 1000  # 50ms = 1600 bytes


def _read_bridge_token(token_file: str) -> str:
    if not token_file:
        return ""
    try:
        with open(token_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def fetch_bridge_context(sock_path: str, device: str, token: str = "") -> tuple[dict, dict]:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(sock_path)
    auth_hdr = f"X-Internal-Bridge-Token: {token}\r\n" if token else ""
    s.sendall(
        f"GET /app/usb-camera/api/status HTTP/1.1\r\nHost: localhost\r\n{auth_hdr}Connection: close\r\n\r\n".encode("ascii")
    )
    buf = bytearray()
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf.extend(chunk)
    s.close()
    _, _, body = bytes(buf).partition(b"\r\n\r\n")
    data = json.loads(body.decode("utf-8"))
    enc = data.get("active_encoder") or {"encoder": "libx264", "device": ""}
    st = data.get("settings") or {}
    profile: dict = {}
    sess_list = (data.get("runtime") or {}).get("sessions") or []
    active_sess = next((ss for ss in sess_list if ss.get("device") == device and ss.get("running")), None)
    if active_sess:
        profile = {
            "format": active_sess.get("format"),
            "width": active_sess.get("width"),
            "height": active_sess.get("height"),
            "fps": active_sess.get("fps"),
        }
    elif st.get("preferred_device") == device and st.get("preferred_width") and st.get("preferred_height"):
        profile = {
            "format": st.get("preferred_format") or "",
            "width": st.get("preferred_width"),
            "height": st.get("preferred_height"),
            "fps": st.get("preferred_fps") or 30,
        }
    return enc, profile


def open_internal_audio_stream(
    sock_path: str,
    audio_dev: str,
    token: str = "",
) -> tuple[socket.socket, bytes] | None:
    """Connect to app.sock /api/audio/stream; returns (sock, initial_body_bytes) on HTTP 200 else None."""
    if not audio_dev:
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(3.0)
        s.connect(sock_path)
        qs = urllib.parse.urlencode({"device": audio_dev})
        auth_hdr = f"X-Internal-Bridge-Token: {token}\r\n" if token else ""
        s.sendall(
            f"GET /app/usb-camera/api/audio/stream?{qs} HTTP/1.1\r\n"
            f"Host: localhost\r\n{auth_hdr}Connection: close\r\n\r\n".encode("ascii")
        )
        buf = bytearray()
        while len(buf) < 8192:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            idx = buf.find(b"\r\n\r\n")
            if idx != -1:
                hdr_text = bytes(buf[:idx]).decode("ascii", errors="ignore")
                first_line = hdr_text.splitlines()[0] if hdr_text else ""
                if " 200 " in first_line:
                    s.settimeout(None)
                    return s, bytes(buf[idx + 4 :])
                s.close()
                return None
        s.close()
        return None
    except OSError:
        try:
            s.close()
        except OSError:
            pass
        return None


def build_rtsp_ffmpeg_cmd(
    ffmpeg_bin: str,
    enc_cfg: dict,
    rtsp_url: str,
    audio_dev: str = "",
    has_audio: bool = False,
) -> list[str]:
    enc = enc_cfg.get("encoder", "libx264")
    dev = enc_cfg.get("device", "")
    use_audio = bool(has_audio or audio_dev)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
    ]
    if enc == "h264_vaapi" and dev:
        cmd.extend(["-vaapi_device", dev])
    elif enc == "h264_qsv" and dev:
        cmd.extend(["-init_hw_device", f"qsv=hw:{dev}", "-filter_hw_device", "hw"])

    if use_audio:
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
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0?"])
    else:
        cmd.extend(["-use_wallclock_as_timestamps", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-i", "pipe:0"])

    if enc == "h264_vaapi" and dev:
        cmd.extend(["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "25"])
    elif enc == "h264_qsv" and dev:
        cmd.extend(["-vf", "format=nv12,hwupload=extra_hw_frames=64", "-c:v", "h264_qsv", "-global_quality", "25"])
    elif enc == "h264_nvenc":
        cmd.extend(["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-cq", "25", "-pix_fmt", "yuv420p"])
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-crf",
                "24",
                "-threads",
                "2",
                "-pix_fmt",
                "yuv420p",
            ]
        )

    if use_audio:
        cmd.extend(
            [
                "-vsync",
                "passthrough",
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

    cmd.extend(["-g", "30", "-f", "rtsp", "-rtsp_transport", "tcp", rtsp_url])
    return cmd


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--rtsp-url", required=True)
    parser.add_argument("--ffmpeg", default="/usr/bin/ffmpeg")
    parser.add_argument("--token-file", default="")
    parser.add_argument("--audio-dev", default="")
    args = parser.parse_args()

    token = _read_bridge_token(args.token_file)
    enc_cfg, profile = fetch_bridge_context(args.socket, args.device, token=token)
    env = dict(os.environ)
    if not env.get("LIBVA_DRIVERS_PATH"):
        env["LIBVA_DRIVERS_PATH"] = DEFAULT_LIBVA_DRIVERS_PATH

    audio_conn = open_internal_audio_stream(args.socket, args.audio_dev, token=token) if args.audio_dev else None
    audio_sock = audio_conn[0] if audio_conn is not None else None
    audio_init_buf = bytearray(audio_conn[1]) if audio_conn is not None else bytearray()
    has_audio = audio_sock is not None

    ff_proc: subprocess.Popen[bytes] | None = None
    stream_sock: socket.socket | None = None
    audio_thread: threading.Thread | None = None
    running = True
    write_lock = threading.Lock()
    mux_state: dict = {
        "mux": None,
        "origin_mono": None,
        "last_v_pts": -1,
        "audio_end_pts": 0,
        "any_audio": False,
    }

    def on_stop(_sig: int, _frame) -> None:
        nonlocal running
        running = False
        for s in (stream_sock, audio_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if ff_proc is not None and ff_proc.poll() is None:
            try:
                ff_proc.terminate()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)

    def audio_pump_loop() -> None:
        if audio_sock is None or ff_proc is None or ff_proc.stdin is None:
            return
        abuf = audio_init_buf
        try:
            while running and ff_proc.poll() is None:
                n_chunks = len(abuf) // PCM_CHUNK_BYTES
                if n_chunks > 0:
                    now_m = time.monotonic()
                    for idx in range(n_chunks):
                        pcm = bytes(abuf[:PCM_CHUNK_BYTES])
                        del abuf[:PCM_CHUNK_BYTES]
                        with write_lock:
                            mux: MkvStreamMuxer | None = mux_state["mux"]
                            origin = mux_state["origin_mono"]
                            if mux is not None and origin is not None:
                                est_ms = max(0, int(round((now_m - origin) * 1000)) - (n_chunks - idx) * 50)
                                end_pts = mux_state["audio_end_pts"]
                                if not mux_state["any_audio"]:
                                    pts_ms = est_ms
                                elif est_ms > end_pts + 200:
                                    pts_ms = est_ms
                                else:
                                    pts_ms = end_pts
                                mux_state["audio_end_pts"] = pts_ms + 50
                                mux_state["any_audio"] = True
                                ff_proc.stdin.write(mux.packet(2, pts_ms, pcm))
                                ff_proc.stdin.flush()
                chunk = audio_sock.recv(4096)
                if not chunk:
                    break
                abuf.extend(chunk)
        except (BrokenPipeError, OSError):
            pass

    buf = bytearray()
    header_done = False
    try:
        ff_proc = subprocess.Popen(
            build_rtsp_ffmpeg_cmd(args.ffmpeg, enc_cfg, args.rtsp_url, has_audio=has_audio),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )

        stream_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream_sock.connect(args.socket)
        qs_dict = {"device": args.device}
        if profile.get("format"):
            qs_dict["format"] = str(profile["format"])
        if profile.get("width") and profile.get("height"):
            qs_dict["width"] = str(profile["width"])
            qs_dict["height"] = str(profile["height"])
        if profile.get("fps"):
            qs_dict["fps"] = str(profile["fps"])
        qs = urllib.parse.urlencode(qs_dict)
        auth_hdr = f"X-Internal-Bridge-Token: {token}\r\n" if token else ""
        stream_sock.sendall(
            f"GET /app/usb-camera/api/stream?{qs} HTTP/1.1\r\nHost: localhost\r\n{auth_hdr}Connection: close\r\n\r\n".encode("ascii")
        )

        if has_audio:
            audio_thread = threading.Thread(target=audio_pump_loop, daemon=True)
            audio_thread.start()

        assert ff_proc.stdin is not None
        while running and ff_proc.poll() is None:
            chunk = stream_sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if not header_done:
                idx = buf.find(b"\r\n\r\n")
                if idx == -1:
                    continue
                del buf[: idx + 4]
                header_done = True

            while True:
                part_end = buf.find(b"\r\n\r\n")
                if part_end == -1:
                    break
                part_hdr = bytes(buf[:part_end]).decode("ascii", errors="ignore")
                cl = 0
                for line in part_hdr.splitlines():
                    if line.lower().startswith("content-length:"):
                        try:
                            cl = int(line.split(":", 1)[1].strip())
                        except ValueError:
                            cl = 0
                if cl <= 0:
                    del buf[: part_end + 4]
                    continue
                frame_start = part_end + 4
                if len(buf) < frame_start + cl:
                    break
                jpeg = bytes(buf[frame_start : frame_start + cl])
                del buf[: frame_start + cl]

                if not has_audio:
                    ff_proc.stdin.write(jpeg)
                    ff_proc.stdin.flush()
                else:
                    now_m = time.monotonic()
                    with write_lock:
                        mux = mux_state["mux"]
                        if mux is None:
                            jw, jh = parse_jpeg_size(jpeg)
                            w = jw or int(profile.get("width") or 1280)
                            h = jh or int(profile.get("height") or 720)
                            mux = MkvStreamMuxer(width=w, height=h, has_audio=True)
                            mux_state["mux"] = mux
                            mux_state["origin_mono"] = now_m
                            ff_proc.stdin.write(mux.header())
                            # Seed 100ms silence (>1 AAC frame) so RTSP stream outputs immediately even if mic lags/fails
                            ff_proc.stdin.write(mux.packet(2, 0, AUDIO_SILENCE_100MS))
                            mux_state["audio_end_pts"] = 100
                            mux_state["any_audio"] = True
                        origin = mux_state["origin_mono"]
                        raw_pts = max(0, int(round((now_m - origin) * 1000)))
                        pts_ms = max(raw_pts, mux_state["last_v_pts"] + 1)
                        mux_state["last_v_pts"] = pts_ms
                        ff_proc.stdin.write(mux.packet(1, pts_ms, jpeg))
                        # Keep audio track advancing if real ALSA stalls >300ms so RTSP never blocks
                        if (pts_ms - mux_state["audio_end_pts"]) >= 300:
                            keep_pts = max(mux_state["audio_end_pts"], pts_ms - 100)
                            ff_proc.stdin.write(mux.packet(2, keep_pts, AUDIO_SILENCE_100MS))
                            mux_state["audio_end_pts"] = keep_pts + 100
                            mux_state["any_audio"] = True
                        ff_proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        running = False
        for s in (stream_sock, audio_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if audio_thread is not None and audio_thread.is_alive():
            audio_thread.join(timeout=1.5)
        if ff_proc is not None:
            if ff_proc.stdin:
                try:
                    ff_proc.stdin.close()
                except OSError:
                    pass
            if ff_proc.poll() is None:
                ff_proc.terminate()
                try:
                    ff_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    ff_proc.kill()


if __name__ == "__main__":
    main()
