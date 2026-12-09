"""On-demand MediaMTX USB-to-RTSP manager."""

from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import tarfile
import threading
import urllib.request
from pathlib import Path
from typing import Any

MEDIAMTX_VERSION = "v1.22.1"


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


class RtspManager:
    """Downloads MediaMTX on demand, writes dynamic config, and supervises the RTSP daemon."""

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
        self.bin_path = self.bin_dir / "mediamtx"
        self.cfg_path = self.data_var / "mediamtx.yml"
        self.bridge_script = self.server_dir / "rtsp_bridge.py"

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._installing = False
        self._install_log: list[str] = []
        self._install_error = ""
        self._last_error = ""

    def is_installed(self) -> bool:
        return self.bin_path.exists() and os.access(self.bin_path, os.X_OK)

    def _tarball_url(self) -> str:
        arch = platform.machine().lower()
        mtx_arch = "arm64" if ("aarch64" in arch or "arm64" in arch) else "amd64"
        ver_no_v = MEDIAMTX_VERSION.lstrip("v")
        return f"https://github.com/bluenviron/mediamtx/releases/download/{MEDIAMTX_VERSION}/mediamtx_{MEDIAMTX_VERSION}_linux_{mtx_arch}.tar.gz"

    def _log(self, msg: str) -> None:
        with self._lock:
            self._install_log.append(msg)
            self._install_log = self._install_log[-50:]

    def install_async(self) -> dict[str, Any]:
        with self._lock:
            if self._installing:
                return {"started": False, "message": "MediaMTX 正在下载安装中"}
            self._installing = True
            self._install_error = ""
            self._install_log = [f"开始下载 MediaMTX {MEDIAMTX_VERSION}..."]
        threading.Thread(target=self._run_install, daemon=True).start()
        return {"started": True, "message": "已开始下载安装 MediaMTX"}

    def _run_install(self) -> None:
        try:
            self.bin_dir.mkdir(parents=True, exist_ok=True)
            url = self._tarball_url()
            tgz = self.bin_dir / "mediamtx.tar.gz"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tgz, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
            self._log("下载完成，正在解压 mediamtx 二进制...")
            tmp_bin = self.bin_path.with_suffix(".tmp")
            extracted = False
            with tarfile.open(tgz, "r:gz") as tf:
                for member in tf.getmembers():
                    if os.path.basename(member.name) == "mediamtx":
                        src = tf.extractfile(member)
                        if src:
                            tmp_bin.write_bytes(src.read())
                            os.chmod(tmp_bin, 0o755)
                            os.replace(tmp_bin, self.bin_path)
                            extracted = True
                            break
            tgz.unlink(missing_ok=True)
            if not extracted:
                raise RuntimeError("压缩包中未找到 mediamtx 二进制文件")
            self._log("MediaMTX 安装完成！")
        except Exception as exc:
            with self._lock:
                self._install_error = str(exc)
            self._log(f"安装失败: {exc}")
        finally:
            with self._lock:
                self._installing = False

    def _stream_name(self, device: str, idx: int, prefix: str) -> str:
        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "usbcam") or "usbcam"
        m = re.search(r"video(\d+)$", device)
        suffix = m.group(1) if m else str(idx)
        return f"{clean_prefix}{suffix}"

    def _write_config(self, settings: dict[str, Any], cameras: list[dict[str, Any]]) -> None:
        port = int(settings.get("rtsp_port", 8554))
        prefix = str(settings.get("rtsp_path_prefix") or "usbcam")
        auth_enabled = bool(settings.get("rtsp_auth_enabled", False))
        user = str(settings.get("rtsp_username") or "admin").replace('"', "")
        password = str(settings.get("rtsp_password") or "").replace('"', "")

        lines = [
            "logLevel: warn",
            f"rtspAddress: :{port}",
            "rtmp: no",
            "hls: no",
            "webrtc: no",
            "srt: no",
        ]
        if auth_enabled and password:
            lines.extend(
                [
                    "authMethod: internal",
                    "authInternalUsers:",
                    "  - user: any",
                    "    ips: ['127.0.0.1', '::1']",
                    "    permissions:",
                    "      - action: publish",
                    f"  - user: \"{user}\"",
                    f"    pass: \"{password}\"",
                    "    permissions:",
                    "      - action: read",
                ]
            )

        lines.append("paths:")
        if not cameras:
            lines.append("  all_others:")
        else:
            py_bin = "/usr/bin/python3"
            for idx, cam in enumerate(cameras):
                dev = cam["device"]
                pname = self._stream_name(dev, idx, prefix)
                rtsp_push = f"rtsp://127.0.0.1:{port}/{pname}"
                cmd = (
                    f"{py_bin} {self.bridge_script} "
                    f"--socket {self.socket_path} "
                    f"--device {dev} "
                    f"--rtsp-url {rtsp_push} "
                    f"--ffmpeg {self.ffmpeg_bin}"
                )
                lines.extend(
                    [
                        f"  {pname}:",
                        f"    runOnDemand: {cmd}",
                        "    runOnDemandRestart: yes",
                        "    runOnDemandStartTimeout: 12s",
                        "    runOnDemandCloseAfter: 8s",
                    ]
                )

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
                        [str(self.bin_path), str(self.cfg_path)],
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
                    }
                )
            return {
                "installed": self.is_installed(),
                "version": MEDIAMTX_VERSION,
                "running": running,
                "installing": self._installing,
                "install_error": self._install_error,
                "install_log": list(self._install_log[-20:]),
                "last_error": self._last_error,
                "port": port,
                "local_ips": ips,
                "streams": streams,
            }
