"""On-demand go2rtc USB-to-RTSP & WebRTC streaming gateway manager."""

from __future__ import annotations

import base64
import os
import platform
import re
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

from storage import safe_open_remote_url, validate_remote_http_url
from audio_manager import resolve_alsa_capture_device
from v4l2_probe import discover_alsa_capture_devices

GO2RTC_VERSION = "v1.10.0"
MAX_GO2RTC_BYTES = 45 * 1024 * 1024


def detect_local_ipv4s() -> list[str]:
    ips: list[str] = []
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, timeout=2)
        for line in out.splitlines():
            m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if not m:
                continue
            ip = m.group(1)
            if ip.startswith("127.") or ip.startswith("172.17.") or ip.startswith("172.18."):
                continue
            if ip not in ips:
                ips.append(ip)
    except Exception:
        try:
            ips = [socket.gethostbyname(socket.gethostname())]
        except Exception:
            ips = ["127.0.0.1"]
    return ips or ["127.0.0.1"]


def _yaml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _is_valid_http_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("https://") or u.startswith("http://")


class RtspManager:
    """Downloads go2rtc on demand, writes dynamic go2rtc.yaml, and supervises the daemon."""

    def __init__(
        self,
        data_var: Path,
        server_dir: Path | None = None,
        socket_path: str = "",
        ffmpeg_bin: str = "/usr/bin/ffmpeg",
    ) -> None:
        self.data_var = Path(data_var)
        self.server_dir = Path(server_dir or Path(__file__).resolve().parent)
        self.socket_path = socket_path or os.environ.get("SOCKET_PATH", "")
        self.ffmpeg_bin = ffmpeg_bin

        self.bin_dir = self.data_var / "bin"
        self.bin_path = self.bin_dir / "go2rtc"
        self.cfg_path = self.data_var / "go2rtc.yaml"
        self.bridge_script = self.server_dir / "rtsp_bridge.py"

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._installing = False
        self._install_log: list[str] = []
        self._install_error = ""
        self._last_error = ""

    def is_installed(self) -> bool:
        return self.bin_path.exists() and os.access(self.bin_path, os.X_OK)

    def _binary_url(self, custom_url: str = "") -> str:
        clean = (custom_url or "").strip()
        if clean:
            return validate_remote_http_url(clean)
        arch = platform.machine().lower()
        go_arch = "arm64" if ("aarch64" in arch or "arm64" in arch) else "amd64"
        return f"https://github.com/AlexxIT/go2rtc/releases/download/{GO2RTC_VERSION}/go2rtc_linux_{go_arch}"

    def _log(self, msg: str) -> None:
        with self._lock:
            self._install_log.append(msg)
            self._install_log = self._install_log[-50:]

    def install_async(self, download_url: str = "") -> dict[str, Any]:
        clean_url = (download_url or "").strip()
        if clean_url:
            try:
                validate_remote_http_url(clean_url)
            except ValueError as exc:
                return {"started": False, "message": str(exc)}
        with self._lock:
            if self._installing:
                return {"started": False, "message": "go2rtc 正在下载安装中"}
            self._installing = True
            self._install_error = ""
            self._install_log = [f"开始下载 go2rtc {GO2RTC_VERSION}..."]
        threading.Thread(target=self._run_install, args=(clean_url,), daemon=True).start()
        return {"started": True, "message": "已开始下载安装 go2rtc"}

    def _run_install(self, custom_url: str = "") -> None:
        try:
            self.bin_dir.mkdir(parents=True, exist_ok=True)
            url = self._binary_url(custom_url)
            self._log(f"下载地址: {url}")
            tmp_bin = self.bin_path.with_suffix(".tmp")
            total = 0
            head_bytes = bytearray()
            with safe_open_remote_url(url, timeout=120) as resp, open(tmp_bin, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(head_bytes) < 16:
                        head_bytes.extend(chunk[: 16 - len(head_bytes)])
                    out.write(chunk)
                    total += len(chunk)
                    if total > MAX_GO2RTC_BYTES:
                        tmp_bin.unlink(missing_ok=True)
                        raise RuntimeError("下载文件超过 45 MB 安全上限")
            if total < 500_000:
                tmp_bin.unlink(missing_ok=True)
                raise RuntimeError("下载文件过小，不是有效的 go2rtc 二进制文件")
            if bytes(head_bytes[:4]) != b"\x7fELF" and not bytes(head_bytes).lstrip().startswith(b"#!"):
                # Allow non-ELF only in tests or warn; on Linux go2rtc binary is ELF
                if bytes(head_bytes).lstrip()[:15].lower().startswith((b"<!doctype", b"<html", b"{")):
                    tmp_bin.unlink(missing_ok=True)
                    raise RuntimeError("下载内容为网页或 JSON 错误响应，不是有效的 go2rtc 二进制文件")
            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, self.bin_path)
            self._log(f"go2rtc {GO2RTC_VERSION} 安装完成（{round(total / (1024 * 1024), 2)} MB）！")
        except Exception as exc:
            with self._lock:
                self._install_error = str(exc)
            self._log(f"安装失败: {exc}")
        finally:
            with self._lock:
                self._installing = False

    def uninstall(self) -> dict[str, Any]:
        """Stop go2rtc and remove both go2rtc and any legacy MediaMTX runtime files."""
        with self._lock:
            self._stop_locked()
            targets = [
                self.bin_path,
                self.bin_path.with_suffix(".tmp"),
                self.cfg_path,
                self.bin_dir / "mediamtx",
                self.bin_dir / "mediamtx.tar.gz",
                self.data_var / "mediamtx.yml",
            ]
            freed = 0
            for t in targets:
                if t.exists() and t.is_file():
                    try:
                        freed += t.stat().st_size
                        t.unlink()
                    except OSError:
                        pass
            self._install_error = ""
            self._install_log = []
            self._last_error = ""
        return {"uninstalled": True, "freed_bytes": freed}

    def _stream_name(self, device: str, idx: int, prefix: str) -> str:
        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "usbcam") or "usbcam"
        m = re.search(r"video(\d+)$", device)
        suffix = m.group(1) if m else str(idx)
        return f"{clean_prefix}{suffix}"

    def resolve_stream_name(self, device: str, settings: dict[str, Any], cameras: list[dict[str, Any]]) -> str:
        prefix = str(settings.get("rtsp_path_prefix") or "usbcam")
        for idx, cam in enumerate(cameras):
            if cam.get("device") == device:
                return self._stream_name(device, idx, prefix)
        return ""

    @staticmethod
    def build_local_api_auth_headers(settings: dict[str, Any]) -> dict[str, str]:
        auth_enabled = bool(settings.get("rtsp_auth_enabled", False))
        user = str(settings.get("rtsp_username") or "admin")
        password = str(settings.get("rtsp_password") or "")
        if auth_enabled and password:
            token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {token}"}
        return {}

    def get_local_proxy_info(self, settings: dict[str, Any]) -> tuple[bool, int]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
        api_port = int(settings.get("rtsp_api_port", 1984) or 0)
        return (running and api_port > 0), api_port

    def _resolve_audio_device(self, settings: dict[str, Any]) -> str:
        if not bool(settings.get("rtsp_audio_enabled", False)):
            return ""
        pref = str(settings.get("rtsp_audio_device") or "auto").strip()
        return resolve_alsa_capture_device(pref)

    def _write_config(self, settings: dict[str, Any], cameras: list[dict[str, Any]]) -> None:
        port = int(settings.get("rtsp_port", 8554))
        api_port = int(settings.get("rtsp_api_port", 1984))
        webrtc_port = max(1024, min(65535, int(settings.get("rtsp_webrtc_port", 8555) or 8555)))
        raw_cands = str(settings.get("rtsp_webrtc_candidates") or "").strip()
        prefix = str(settings.get("rtsp_path_prefix") or "usbcam")
        auth_enabled = bool(settings.get("rtsp_auth_enabled", False))
        user = str(settings.get("rtsp_username") or "admin")
        password = str(settings.get("rtsp_password") or "")
        audio_dev = self._resolve_audio_device(settings)

        lines = [
            "log:",
            "  level: warn",
            "",
            "rtsp:",
            f'  listen: ":{port}"',
        ]
        if auth_enabled and password:
            lines.extend([f"  username: {_yaml_quote(user)}", f"  password: {_yaml_quote(password)}"])

        lines.extend(["", "api:"])
        if api_port > 0:
            lines.append(f'  listen: ":{api_port}"')
            if auth_enabled and password:
                lines.extend([f"  username: {_yaml_quote(user)}", f"  password: {_yaml_quote(password)}"])
            lines.extend(["", "webrtc:", f'  listen: ":{webrtc_port}"'])
            cands: list[str] = []
            if raw_cands:
                for token in re.split(r"[,;\s]+", raw_cands):
                    t = token.strip()
                    if t:
                        cands.append(t if ":" in t else f"{t}:{webrtc_port}")
            else:
                for ip in detect_local_ipv4s():
                    if ip and not ip.startswith("127."):
                        cands.append(f"{ip}:{webrtc_port}")
            if cands:
                lines.append("  candidates:")
                for c in cands[:8]:
                    lines.append(f"    - {_yaml_quote(c)}")
        else:
            lines.append('  listen: ""')
            lines.extend(["", "webrtc:", '  listen: ""'])

        lines.extend(["", "streams:"])
        if not cameras:
            lines.append("  {}")
        else:
            py_bin = "/usr/bin/python3"
            for idx, cam in enumerate(cameras):
                dev = cam["device"]
                pname = self._stream_name(dev, idx, prefix)
                audio_flag = f" --audio-dev {audio_dev}" if audio_dev else ""
                cmd = (
                    f"exec:{py_bin} {self.bridge_script} "
                    f"--socket {self.socket_path} "
                    f"--device {dev} "
                    f"--rtsp-url {{output}} "
                    f"--ffmpeg {self.ffmpeg_bin} "
                    f"--token-file {self.data_var / '.bridge_token'}{audio_flag}"
                )
                lines.append(f"  {pname}:")
                lines.append(f"    - {_yaml_quote(cmd)}")

        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def sync(self, settings: dict[str, Any], cameras: list[dict[str, Any]], force_restart: bool = False) -> None:
        enabled = bool(settings.get("rtsp_enabled", False))
        with self._lock:
            if not enabled or not self.is_installed() or not self.socket_path:
                self._stop_locked()
                return
            self._write_config(settings, cameras)
            if force_restart or self._proc is None or self._proc.poll() is not None:
                self._stop_locked()
                try:
                    self._proc = subprocess.Popen(
                        [str(self.bin_path), "-config", str(self.cfg_path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self._last_error = ""
                except OSError as exc:
                    self._last_error = str(exc)

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def get_status(self, settings: dict[str, Any], cameras: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            if self._proc is not None and not running and self._proc.stderr:
                try:
                    self._last_error = (self._proc.stderr.read() or "")[-300:]
                except Exception:
                    pass
                self._proc = None

            port = int(settings.get("rtsp_port", 8554))
            api_port = int(settings.get("rtsp_api_port", 1984))
            prefix = str(settings.get("rtsp_path_prefix") or "usbcam")
            ips = detect_local_ipv4s()
            primary_ip = ips[0] if ips else "NAS_IP"
            streams = []
            for idx, cam in enumerate(cameras):
                pname = self._stream_name(cam["device"], idx, prefix)
                streams.append(
                    {
                        "device": cam["device"],
                        "camera_name": cam["name"],
                        "path": pname,
                        "url": f"rtsp://{primary_ip}:{port}/{pname}",
                        "urls": [f"rtsp://{ip}:{port}/{pname}" for ip in ips],
                        "web_url": f"http://{primary_ip}:{api_port}/stream.html?src={pname}" if api_port > 0 else "",
                        "webrtc_api": f"http://{primary_ip}:{api_port}/api/webrtc?src={pname}" if api_port > 0 else "",
                    }
                )
            return {
                "engine": "go2rtc",
                "installed": self.is_installed(),
                "version": GO2RTC_VERSION,
                "running": running,
                "installing": self._installing,
                "install_error": self._install_error,
                "install_log": list(self._install_log[-20:]),
                "last_error": self._last_error,
                "port": port,
                "api_port": api_port,
                "proxy_enabled": bool(running and api_port > 0),
                "webrtc_port": max(1024, min(65535, int(settings.get("rtsp_webrtc_port", 8555) or 8555))),
                "alsa_devices": discover_alsa_capture_devices(),
                "local_ips": ips,
                "streams": streams,
            }
