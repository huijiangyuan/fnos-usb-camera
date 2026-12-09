"""GPU discovery (iGPU / dGPU / NVENC / VAAPI / QSV) and encoder policy resolver."""

from __future__ import annotations

import glob
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

DEFAULT_LIBVA_DRIVERS_PATH = "/usr/trim/lib/mediasrv/lib/dri:/usr/lib/x86_64-linux-gnu/dri"

VENDOR_NAMES = {
    "0x8086": "Intel",
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
}


def build_hw_env() -> dict[str, str]:
    """Return environment with fallback LIBVA_DRIVERS_PATH for Intel/AMD VAAPI."""
    env = dict(os.environ)
    if not env.get("LIBVA_DRIVERS_PATH"):
        env["LIBVA_DRIVERS_PATH"] = DEFAULT_LIBVA_DRIVERS_PATH
    return env


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _lspci_name(pci_slot: str) -> str:
    if not pci_slot:
        return ""
    try:
        proc = subprocess.run(["lspci", "-s", pci_slot], capture_output=True, text=True, timeout=2)
        if proc.returncode == 0 and proc.stdout:
            line = proc.stdout.strip().splitlines()[0]
            # Format: "00:02.0 VGA compatible controller: Intel Corporation ..."
            parts = line.split(":", 2)
            if len(parts) >= 3:
                return parts[2].strip()
    except Exception:
        pass
    return ""


def _probe_ffmpeg_encoder(ffmpeg_bin: str, args: list[str]) -> bool:
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", *args]
    try:
        proc = subprocess.run(cmd, env=build_hw_env(), capture_output=True, timeout=4)
        return proc.returncode == 0
    except Exception:
        return False


def _probe_vaapi_device(ffmpeg_bin: str, render_dev: str) -> bool:
    if not render_dev or not os.path.exists(render_dev) or not os.access(render_dev, os.R_OK | os.W_OK):
        return False
    return _probe_ffmpeg_encoder(
        ffmpeg_bin,
        [
            "-vaapi_device",
            render_dev,
            "-f",
            "lavfi",
            "-i",
            "color=black:s=64x64:d=0.1",
            "-frames:v",
            "1",
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "h264_vaapi",
            "-f",
            "null",
            "-",
        ],
    )


def _probe_qsv_device(ffmpeg_bin: str, render_dev: str) -> bool:
    if not render_dev or not os.path.exists(render_dev) or not os.access(render_dev, os.R_OK | os.W_OK):
        return False
    return _probe_ffmpeg_encoder(
        ffmpeg_bin,
        [
            "-init_hw_device",
            f"qsv=hw:{render_dev}",
            "-filter_hw_device",
            "hw",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=64x64:d=0.1",
            "-frames:v",
            "1",
            "-vf",
            "format=nv12,hwupload=extra_hw_frames=64",
            "-c:v",
            "h264_qsv",
            "-f",
            "null",
            "-",
        ],
    )


def _probe_nvenc(ffmpeg_bin: str) -> list[dict[str, Any]]:
    gpus: list[dict[str, Any]] = []
    names: list[str] = []
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        pass

    if not names and os.path.exists("/dev/nvidia0"):
        names = ["NVIDIA GPU"]

    if not names:
        return gpus

    nvenc_ok = _probe_ffmpeg_encoder(
        ffmpeg_bin,
        [
            "-f",
            "lavfi",
            "-i",
            "color=black:s=128x128:d=0.1",
            "-frames:v",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "h264_nvenc",
            "-f",
            "null",
            "-",
        ],
    )
    for idx, name in enumerate(names):
        gpus.append(
            {
                "id": f"nvenc:{idx}",
                "device": f"cuda:{idx}",
                "name": name,
                "vendor": "NVIDIA",
                "kind": "dgpu",
                "kind_label": "独立显卡",
                "accessible": True,
                "backends": ["nvenc"] if nvenc_ok else [],
                "vaapi": False,
                "qsv": False,
                "nvenc": nvenc_ok,
            }
        )
    return gpus


def _render_sort_key(path: str) -> int:
    m = re.search(r"renderD(\d+)$", path)
    return int(m.group(1)) if m else 9999


def discover_gpus(ffmpeg_bin: str = "/usr/bin/ffmpeg") -> list[dict[str, Any]]:
    """Enumerate DRI render devices (Intel/AMD iGPU & dGPU) and NVIDIA NVENC GPUs."""
    gpus: list[dict[str, Any]] = []
    render_nodes = sorted(glob.glob("/dev/dri/renderD*"), key=_render_sort_key)

    for dev_path in render_nodes:
        node_name = os.path.basename(dev_path)
        sys_dev = Path(f"/sys/class/drm/{node_name}/device")
        vendor_hex = _read_text(sys_dev / "vendor").lower()
        vendor = VENDOR_NAMES.get(vendor_hex, vendor_hex or "GPU")
        pci_slot = os.path.basename(os.path.realpath(sys_dev)) if sys_dev.exists() else ""
        model_name = _lspci_name(pci_slot) or f"{vendor} Graphics ({node_name})"

        is_igpu = (
            (vendor_hex == "0x8086" and pci_slot.endswith("00:02.0"))
            or any(k in model_name.upper() for k in ("UHD", "HD GRAPHICS", "IRIS", "VEGA", "RADEON GRAPHICS"))
        )
        kind = "igpu" if is_igpu else "dgpu"
        accessible = os.access(dev_path, os.R_OK | os.W_OK)

        vaapi_ok = _probe_vaapi_device(ffmpeg_bin, dev_path) if accessible else False
        qsv_ok = _probe_qsv_device(ffmpeg_bin, dev_path) if (accessible and vendor_hex == "0x8086") else False
        backends = [b for b, ok in (("vaapi", vaapi_ok), ("qsv", qsv_ok)) if ok]

        gpus.append(
            {
                "id": node_name,
                "device": dev_path,
                "name": model_name,
                "vendor": vendor,
                "pci_slot": pci_slot,
                "kind": kind,
                "kind_label": "核显" if kind == "igpu" else "独显",
                "accessible": accessible,
                "backends": backends,
                "vaapi": vaapi_ok,
                "qsv": qsv_ok,
                "nvenc": False,
            }
        )

    gpus.extend(_probe_nvenc(ffmpeg_bin))
    return gpus


def _pick_backend_for_gpu(gpu: dict[str, Any], preferred_backend: str) -> str | None:
    backends: list[str] = gpu.get("backends") or []
    if not backends:
        return None
    if preferred_backend and preferred_backend != "auto":
        return preferred_backend if preferred_backend in backends else None
    for candidate in ("nvenc", "vaapi", "qsv"):
        if candidate in backends:
            return candidate
    return backends[0]


def resolve_encoder_config(settings: dict[str, Any], gpus: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve active H.264 encoder configuration from user policy + probed GPUs."""
    hw_enabled = bool(settings.get("hw_accel_enabled", True))
    mode = str(settings.get("hw_accel_mode") or "auto").lower()
    custom_dev = str(settings.get("hw_accel_device") or "").strip()
    pref_backend = str(settings.get("hw_accel_backend") or "auto").lower()

    cpu_cfg = {
        "encoder": "libx264",
        "backend": "cpu",
        "device": "",
        "gpu_name": "CPU 软件编码 (libx264)",
        "kind": "cpu",
        "label": "CPU (libx264)",
        "fallback_reason": "",
    }

    if not hw_enabled or mode == "cpu":
        return cpu_cfg

    candidates: list[dict[str, Any]] = []
    usable = [g for g in gpus if g.get("accessible") and g.get("backends")]

    if mode == "custom":
        candidates = [g for g in usable if g.get("device") == custom_dev]
        if not candidates:
            return {**cpu_cfg, "fallback_reason": f"指定加速设备不可用: {custom_dev or '未选择'}"}
    elif mode == "dgpu":
        candidates = [g for g in usable if g.get("kind") == "dgpu"]
        if not candidates:
            return {**cpu_cfg, "fallback_reason": "未检测到可用独立显卡，已回退 CPU 编码"}
    elif mode == "igpu":
        candidates = [g for g in usable if g.get("kind") == "igpu"]
        if not candidates:
            return {**cpu_cfg, "fallback_reason": "未检测到可用核显，已回退 CPU 编码"}
    else:
        # "auto": prefer discrete GPU if available, otherwise integrated GPU
        dgpu_list = [g for g in usable if g.get("kind") == "dgpu"]
        igpu_list = [g for g in usable if g.get("kind") == "igpu"]
        candidates = dgpu_list + igpu_list
        if not candidates:
            return {**cpu_cfg, "fallback_reason": "当前无可用硬件编码器，使用 CPU 编码"}

    for gpu in candidates:
        backend = _pick_backend_for_gpu(gpu, pref_backend)
        if not backend:
            continue
        encoder_map = {
            "vaapi": "h264_vaapi",
            "qsv": "h264_qsv",
            "nvenc": "h264_nvenc",
        }
        enc = encoder_map.get(backend, "libx264")
        return {
            "encoder": enc,
            "backend": backend,
            "device": str(gpu.get("device") or ""),
            "gpu_name": str(gpu.get("name") or "GPU"),
            "kind": str(gpu.get("kind") or "igpu"),
            "label": f"{gpu.get('kind_label', 'GPU')} ({enc})",
            "fallback_reason": "",
        }

    return {**cpu_cfg, "fallback_reason": f"所选后端 ({pref_backend}) 在当前显卡上不可用，已回退 CPU"}


class GpuManager:
    """Thread-safe GPU probe cache and encoder policy resolver."""

    def __init__(self, ffmpeg_bin: str = "/usr/bin/ffmpeg") -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self._lock = threading.Lock()
        self._gpus: list[dict[str, Any]] | None = None

    def get_gpus(self, refresh: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if self._gpus is None or refresh:
                self._gpus = discover_gpus(self.ffmpeg_bin)
            return [dict(g) for g in self._gpus]

    def resolve(self, settings: dict[str, Any], refresh: bool = False) -> dict[str, Any]:
        gpus = self.get_gpus(refresh=refresh)
        return resolve_encoder_config(settings, gpus)
