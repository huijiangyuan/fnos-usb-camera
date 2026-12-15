#!/usr/bin/env python3
"""On-demand bridge launched by go2rtc exec: pulls MJPEG from app.sock -> ffmpeg -> RTSP ({output})."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import urllib.parse

DEFAULT_LIBVA_DRIVERS_PATH = "/usr/trim/lib/mediasrv/lib/dri:/usr/lib/x86_64-linux-gnu/dri"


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
    s.sendall(f"GET /app/usb-camera/api/status HTTP/1.1\r\nHost: localhost\r\n{auth_hdr}Connection: close\r\n\r\n".encode("ascii"))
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


def build_rtsp_ffmpeg_cmd(
    ffmpeg_bin: str,
    enc_cfg: dict,
    rtsp_url: str,
    audio_dev: str = "",
) -> list[str]:
    enc = enc_cfg.get("encoder", "libx264")
    dev = enc_cfg.get("device", "")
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

    cmd.extend(["-use_wallclock_as_timestamps", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-i", "pipe:0"])
    if audio_dev:
        cmd.extend(["-thread_queue_size", "256", "-f", "alsa", "-ac", "1", "-i", audio_dev])

    if enc == "h264_vaapi" and dev:
        cmd.extend(["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "25"])
    elif enc == "h264_qsv" and dev:
        cmd.extend(["-vf", "format=nv12,hwupload=extra_hw_frames=64", "-c:v", "h264_qsv", "-global_quality", "25"])
    elif enc == "h264_nvenc":
        cmd.extend(["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-cq", "25", "-pix_fmt", "yuv420p"])
    else:
        cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "24", "-threads", "2", "-pix_fmt", "yuv420p"])

    if audio_dev:
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "64k", "-ar", "16000"])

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

    ff_proc = subprocess.Popen(
        build_rtsp_ffmpeg_cmd(args.ffmpeg, enc_cfg, args.rtsp_url, audio_dev=args.audio_dev),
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

    running = True

    def on_stop(_sig: int, _frame) -> None:
        nonlocal running
        running = False
        try:
            stream_sock.close()
        except OSError:
            pass
        if ff_proc.poll() is None:
            try:
                ff_proc.terminate()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)

    buf = bytearray()
    header_done = False
    try:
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
                ff_proc.stdin.write(jpeg)
                ff_proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            stream_sock.close()
        except OSError:
            pass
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
