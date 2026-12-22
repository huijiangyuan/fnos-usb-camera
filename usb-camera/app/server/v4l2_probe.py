"""Pure-Python V4L2 device scanner & capability prober with ffmpeg fallback."""

from __future__ import annotations

import ctypes
import fcntl
import glob
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

# Linux V4L2 ioctl constants (standard across x86_64 and aarch64)
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_ENUM_FMT = 0xC0405602
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C
VIDIOC_QUERYCTRL = 0xC0445624
VIDIOC_ENUM_FRAMESIZES = 0xC02C564A
VIDIOC_ENUM_FRAMEINTERVALS = 0xC034564B

V4L2_CTRL_FLAG_DISABLED = 0x0001
V4L2_CTRL_FLAG_READ_ONLY = 0x0004
V4L2_CTRL_FLAG_WRITE_ONLY = 0x0040

V4L2_CID_PAN_RELATIVE = 0x009A0904
V4L2_CID_TILT_RELATIVE = 0x009A0905
V4L2_CID_PAN_RESET = 0x009A0906
V4L2_CID_TILT_RESET = 0x009A0907
V4L2_CID_PAN_ABSOLUTE = 0x009A0908
V4L2_CID_TILT_ABSOLUTE = 0x009A0909
V4L2_CID_ZOOM_ABSOLUTE = 0x009A090D
V4L2_CID_ZOOM_RELATIVE = 0x009A090E
V4L2_CID_ZOOM_CONTINUOUS = 0x009A090F
V4L2_CID_PAN_SPEED = 0x009A0920
V4L2_CID_TILT_SPEED = 0x009A0921

# Standard UVC imaging control IDs (Linux videodev2.h)
V4L2_CID_BRIGHTNESS = 0x00980900
V4L2_CID_CONTRAST = 0x00980901
V4L2_CID_SATURATION = 0x00980902
V4L2_CID_AUTO_WHITE_BALANCE = 0x0098090C
V4L2_CID_GAIN = 0x00980913
V4L2_CID_POWER_LINE_FREQUENCY = 0x00980918
V4L2_CID_WHITE_BALANCE_TEMPERATURE = 0x0098091A
V4L2_CID_SHARPNESS = 0x0098091B
V4L2_CID_BACKLIGHT_COMPENSATION = 0x0098091C
V4L2_CID_EXPOSURE_AUTO = 0x009A0901
V4L2_CID_EXPOSURE_ABSOLUTE = 0x009A0902
V4L2_CID_FOCUS_ABSOLUTE = 0x009A090A
V4L2_CID_FOCUS_AUTO = 0x009A090C

# Mode switches appear before dependent absolute controls so firmware accepts writes
IMAGE_CONTROL_SPECS: tuple[tuple[str, int, str, str, list[tuple[int, str]] | None], ...] = (
    ("exposure_auto", V4L2_CID_EXPOSURE_AUTO, "曝光模式", "menu", [(1, "手动"), (3, "自动")]),
    ("exposure_absolute", V4L2_CID_EXPOSURE_ABSOLUTE, "曝光值", "int", None),
    ("gain", V4L2_CID_GAIN, "增益", "int", None),
    ("brightness", V4L2_CID_BRIGHTNESS, "亮度", "int", None),
    ("contrast", V4L2_CID_CONTRAST, "对比度", "int", None),
    ("saturation", V4L2_CID_SATURATION, "饱和度", "int", None),
    ("sharpness", V4L2_CID_SHARPNESS, "锐度", "int", None),
    ("backlight_compensation", V4L2_CID_BACKLIGHT_COMPENSATION, "背光补偿", "int", None),
    ("auto_white_balance", V4L2_CID_AUTO_WHITE_BALANCE, "自动白平衡", "bool", None),
    ("white_balance_temperature", V4L2_CID_WHITE_BALANCE_TEMPERATURE, "色温 (K)", "int", None),
    ("power_line_frequency", V4L2_CID_POWER_LINE_FREQUENCY, "抗闪烁频率", "menu", [(0, "关闭"), (1, "50Hz"), (2, "60Hz")]),
    ("focus_auto", V4L2_CID_FOCUS_AUTO, "自动对焦", "bool", None),
    ("focus_absolute", V4L2_CID_FOCUS_ABSOLUTE, "手动焦距", "int", None),
)
IMAGE_CONTROL_KEYS = frozenset(spec[0] for spec in IMAGE_CONTROL_SPECS)

V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000

V4L2_FRMSIZE_TYPE_DISCRETE = 1
V4L2_FRMSIZE_TYPE_CONTINUOUS = 2
V4L2_FRMSIZE_TYPE_STEPWISE = 3

V4L2_FRMIVAL_TYPE_DISCRETE = 1
V4L2_FRMIVAL_TYPE_CONTINUOUS = 2
V4L2_FRMIVAL_TYPE_STEPWISE = 3

FOURCC_TO_FFMPEG = {
    "MJPG": "mjpeg",
    "JPEG": "mjpeg",
    "YUYV": "yuyv422",
    "UYVY": "uyvy422",
    "NV12": "nv12",
    "YU12": "yuv420p",
    "H264": "h264",
    "RGB3": "rgb24",
    "BGR3": "bgr24",
}

FORMAT_PRIORITY = {"mjpeg": 0, "yuyv422": 1, "nv12": 2, "yuv420p": 3, "h264": 4}
COMMON_RESOLUTIONS = [(1920, 1080), (1280, 720), (800, 600), (640, 480)]


class V4L2Capability(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_char * 16),
        ("card", ctypes.c_char * 32),
        ("bus_info", ctypes.c_char * 32),
        ("version", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("device_caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class V4L2FmtDesc(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("description", ctypes.c_char * 32),
        ("pixelformat", ctypes.c_uint32),
        ("mbus_code", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class V4L2Fract(ctypes.Structure):
    _fields_ = [
        ("numerator", ctypes.c_uint32),
        ("denominator", ctypes.c_uint32),
    ]


class V4L2FrmSizeDiscrete(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
    ]


class V4L2FrmSizeStepwise(ctypes.Structure):
    _fields_ = [
        ("min_width", ctypes.c_uint32),
        ("max_width", ctypes.c_uint32),
        ("step_width", ctypes.c_uint32),
        ("min_height", ctypes.c_uint32),
        ("max_height", ctypes.c_uint32),
        ("step_height", ctypes.c_uint32),
    ]


class _FrmSizeUnion(ctypes.Union):
    _fields_ = [
        ("discrete", V4L2FrmSizeDiscrete),
        ("stepwise", V4L2FrmSizeStepwise),
    ]


class V4L2FrmSizeEnum(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("pixel_format", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("u", _FrmSizeUnion),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2FrmIvalStepwise(ctypes.Structure):
    _fields_ = [
        ("min", V4L2Fract),
        ("max", V4L2Fract),
        ("step", V4L2Fract),
    ]


class _FrmIvalUnion(ctypes.Union):
    _fields_ = [
        ("discrete", V4L2Fract),
        ("stepwise", V4L2FrmIvalStepwise),
    ]


class V4L2FrmIvalEnum(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("pixel_format", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("u", _FrmIvalUnion),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2QueryCtrl(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("name", ctypes.c_char * 32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("step", ctypes.c_int32),
        ("default_value", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2Control(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("value", ctypes.c_int32),
    ]


def _query_ctrl(fd: int, cid: int) -> V4L2QueryCtrl | None:
    q = V4L2QueryCtrl()
    q.id = int(cid)
    try:
        fcntl.ioctl(fd, VIDIOC_QUERYCTRL, q)
    except OSError:
        return None
    if q.flags & (V4L2_CTRL_FLAG_DISABLED | V4L2_CTRL_FLAG_READ_ONLY):
        return None
    return q


def _get_ctrl(fd: int, cid: int) -> int | None:
    c = V4L2Control()
    c.id = int(cid)
    try:
        fcntl.ioctl(fd, VIDIOC_G_CTRL, c)
        return int(c.value)
    except OSError:
        return None


def _set_ctrl(fd: int, cid: int, value: int) -> None:
    c = V4L2Control()
    c.id = int(cid)
    c.value = int(value)
    fcntl.ioctl(fd, VIDIOC_S_CTRL, c)


def _pick_ptz_axis(fd: int, candidates: list[tuple[int, str]]) -> dict[str, Any] | None:
    for cid, mode in candidates:
        q = _query_ctrl(fd, cid)
        if q is None:
            continue
        mn = int(q.minimum)
        mx = int(q.maximum)
        step = int(q.step)
        if mode == "absolute" and mx <= mn:
            continue
        val = None if (q.flags & V4L2_CTRL_FLAG_WRITE_ONLY) else _get_ctrl(fd, cid)
        return {
            "mode": mode,
            "cid": int(cid),
            "min": mn,
            "max": mx,
            "step": max(1, step),
            "default": int(q.default_value),
            "value": val,
        }
    return None


def probe_ptz_controls(fd: int) -> dict[str, Any]:
    """Probe Pan / Tilt / Zoom UVC controls via pure-Python V4L2 ioctl."""
    pan = _pick_ptz_axis(
        fd,
        [
            (V4L2_CID_PAN_ABSOLUTE, "absolute"),
            (V4L2_CID_PAN_RELATIVE, "relative"),
            (V4L2_CID_PAN_SPEED, "speed"),
        ],
    )
    tilt = _pick_ptz_axis(
        fd,
        [
            (V4L2_CID_TILT_ABSOLUTE, "absolute"),
            (V4L2_CID_TILT_RELATIVE, "relative"),
            (V4L2_CID_TILT_SPEED, "speed"),
        ],
    )
    zoom = _pick_ptz_axis(
        fd,
        [
            (V4L2_CID_ZOOM_ABSOLUTE, "absolute"),
            (V4L2_CID_ZOOM_RELATIVE, "relative"),
            (V4L2_CID_ZOOM_CONTINUOUS, "speed"),
        ],
    )
    pan_reset = _query_ctrl(fd, V4L2_CID_PAN_RESET)
    tilt_reset = _query_ctrl(fd, V4L2_CID_TILT_RESET)
    pan_reset_cid = int(V4L2_CID_PAN_RESET) if pan_reset is not None else None
    tilt_reset_cid = int(V4L2_CID_TILT_RESET) if tilt_reset is not None else None
    supported = any(x is not None for x in (pan, tilt, zoom))
    can_reset = bool(
        pan_reset_cid
        or tilt_reset_cid
        or any(ax is not None and ax["mode"] == "absolute" for ax in (pan, tilt, zoom))
    )
    return {
        "supported": supported,
        "pan": pan,
        "tilt": tilt,
        "zoom": zoom,
        "can_reset": can_reset,
        "pan_reset_cid": pan_reset_cid,
        "tilt_reset_cid": tilt_reset_cid,
    }


def _empty_ptz_caps() -> dict[str, Any]:
    return {
        "supported": False,
        "pan": None,
        "tilt": None,
        "zoom": None,
        "can_reset": False,
        "pan_reset_cid": None,
        "tilt_reset_cid": None,
    }


def get_ptz_status(device_path: str) -> dict[str, Any]:
    """Read current PTZ capabilities & live axis values from a /dev/videoX device."""
    if not device_path or not os.path.exists(device_path):
        raise ValueError(f"摄像头设备不存在: {device_path}")
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        try:
            fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            raise RuntimeError(f"无法打开摄像头控制句柄: {exc}") from exc
    try:
        return probe_ptz_controls(fd)
    finally:
        os.close(fd)


def _step_axis(fd: int, ctrl: dict[str, Any], direction: int, step_scale: int) -> None:
    mode = ctrl["mode"]
    cid = int(ctrl["cid"])
    step = max(1, int(ctrl.get("step", 1)))
    mn = int(ctrl["min"])
    mx = int(ctrl["max"])
    if mode == "absolute":
        cur = ctrl.get("value")
        if cur is None:
            cur = int(ctrl.get("default", (mn + mx) // 2))
        span = max(1, mx - mn)
        delta = max(step, int(round(span * 0.06 * step_scale)))
        delta = ((delta + step - 1) // step) * step
        target = max(mn, min(mx, int(cur) + direction * delta))
        _set_ctrl(fd, cid, target)
    elif mode == "relative":
        _set_ctrl(fd, cid, direction * step * step_scale)
    else:
        speed = direction * step
        _set_ctrl(fd, cid, speed)
        time.sleep(0.25)
        try:
            _set_ctrl(fd, cid, 0)
        except OSError:
            pass


def control_ptz(
    device_path: str,
    action: str,
    step_scale: int = 1,
    pan: int | None = None,
    tilt: int | None = None,
    zoom: int | None = None,
) -> dict[str, Any]:
    """Execute pan/tilt/zoom/reset/set command on a UVC PTZ device and return refreshed status."""
    act = (action or "").strip().lower()
    if act not in ("left", "right", "up", "down", "zoom_in", "zoom_out", "reset", "set"):
        raise ValueError(f"不支持的云台指令: {action}")
    scale = max(1, min(5, int(step_scale or 1)))
    if not device_path or not os.path.exists(device_path):
        raise ValueError(f"摄像头设备不存在: {device_path}")

    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError as exc:
        raise RuntimeError(f"无法打开设备进行云台控制: {exc}") from exc

    try:
        caps = probe_ptz_controls(fd)
        if not caps.get("supported"):
            raise ValueError("当前摄像头不支持 UVC 云台 (PTZ) 控制")

        if act in ("left", "right"):
            ax = caps.get("pan")
            if not ax:
                raise ValueError("当前设备不支持水平转动 (Pan)")
            _step_axis(fd, ax, -1 if act == "left" else 1, scale)
        elif act in ("up", "down"):
            ax = caps.get("tilt")
            if not ax:
                raise ValueError("当前设备不支持垂直俯仰 (Tilt)")
            _step_axis(fd, ax, 1 if act == "up" else -1, scale)
        elif act in ("zoom_in", "zoom_out"):
            ax = caps.get("zoom")
            if not ax:
                raise ValueError("当前设备不支持光学/数字变焦 (Zoom)")
            _step_axis(fd, ax, 1 if act == "zoom_in" else -1, scale)
        elif act == "reset":
            did_reset = False
            if caps.get("pan_reset_cid"):
                _set_ctrl(fd, int(caps["pan_reset_cid"]), 1)
                did_reset = True
            if caps.get("tilt_reset_cid"):
                _set_ctrl(fd, int(caps["tilt_reset_cid"]), 1)
                did_reset = True
            for key in ("pan", "tilt", "zoom"):
                ax = caps.get(key)
                if ax and ax["mode"] == "absolute":
                    if (key == "pan" and caps.get("pan_reset_cid")) or (key == "tilt" and caps.get("tilt_reset_cid")):
                        continue
                    def_val = max(int(ax["min"]), min(int(ax["max"]), int(ax["default"])))
                    _set_ctrl(fd, int(ax["cid"]), def_val)
                    did_reset = True
            if not did_reset:
                raise ValueError("当前设备不支持云台一键归位")
        elif act == "set":
            for key, req_val in (("pan", pan), ("tilt", tilt), ("zoom", zoom)):
                if req_val is None:
                    continue
                ax = caps.get(key)
                if not ax:
                    raise ValueError(f"当前设备不支持 {key} 控制")
                clamped = max(int(ax["min"]), min(int(ax["max"]), int(req_val)))
                _set_ctrl(fd, int(ax["cid"]), clamped)

        return probe_ptz_controls(fd)
    except OSError as exc:
        raise RuntimeError(f"云台控制指令执行失败: {exc}") from exc
    finally:
        os.close(fd)


def probe_image_controls(fd: int) -> dict[str, Any]:
    """Probe supported UVC imaging controls (exposure, gain, brightness, WB, anti-flicker, focus)."""
    controls: list[dict[str, Any]] = []
    for key, cid, label, kind, raw_opts in IMAGE_CONTROL_SPECS:
        q = _query_ctrl(fd, cid)
        if q is None or (q.flags & (V4L2_CTRL_FLAG_DISABLED | V4L2_CTRL_FLAG_READ_ONLY)):
            continue
        mn = int(q.minimum)
        mx = int(q.maximum)
        if mn >= mx:
            continue
        step = max(1, int(q.step))
        val = None if (q.flags & V4L2_CTRL_FLAG_WRITE_ONLY) else _get_ctrl(fd, cid)
        item: dict[str, Any] = {
            "key": key,
            "cid": int(cid),
            "label": label,
            "kind": kind,
            "min": mn,
            "max": mx,
            "step": step,
            "default": int(q.default_value),
            "value": val,
        }
        if raw_opts:
            item["options"] = [{"value": v, "label": lbl} for v, lbl in raw_opts if mn <= v <= mx]
        controls.append(item)
    return {"supported": bool(controls), "controls": controls}


def get_image_controls(device_path: str) -> dict[str, Any]:
    """Read supported UVC imaging controls and current live values from a /dev/videoX device."""
    if not device_path or not os.path.exists(device_path):
        raise ValueError(f"摄像头设备不存在: {device_path}")
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        try:
            fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            raise RuntimeError(f"无法打开摄像头控制句柄: {exc}") from exc
    try:
        return probe_image_controls(fd)
    finally:
        os.close(fd)


def apply_image_controls(
    device_path: str,
    values: dict[str, Any] | None = None,
    reset_defaults: bool = False,
) -> dict[str, Any]:
    """Apply UVC imaging controls safely in dependency order (auto flags before absolute values)."""
    if not device_path or not os.path.exists(device_path):
        raise ValueError(f"摄像头设备不存在: {device_path}")
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError as exc:
        raise RuntimeError(f"无法打开设备进行成像调校: {exc}") from exc

    applied: dict[str, int] = {}
    errors: dict[str, str] = {}
    req_vals = values if isinstance(values, dict) else {}
    try:
        cur_caps = probe_image_controls(fd)
        by_key = {c["key"]: c for c in cur_caps["controls"]}
        dep_auto_modes = {
            "exposure_absolute": ("exposure_auto", lambda v: v != 1),
            "white_balance_temperature": ("auto_white_balance", lambda v: v != 0),
            "focus_absolute": ("focus_auto", lambda v: v != 0),
        }
        effective_mode_vals: dict[str, int] = {}
        # Follow IMAGE_CONTROL_SPECS ordering so auto switches apply before dependent absolute sliders
        for key, _cid, _label, _kind, _opts in IMAGE_CONTROL_SPECS:
            ctrl = by_key.get(key)
            if ctrl is None:
                continue
            if reset_defaults:
                dep = dep_auto_modes.get(key)
                if dep is not None:
                    mode_key, is_auto = dep
                    if mode_key in effective_mode_vals and is_auto(effective_mode_vals[mode_key]):
                        continue
                target = int(ctrl["default"])
            else:
                if key not in req_vals or req_vals[key] is None:
                    continue
                try:
                    target = int(round(float(req_vals[key])))
                except (TypeError, ValueError):
                    errors[key] = "参数必须为数值"
                    continue
            target = max(int(ctrl["min"]), min(int(ctrl["max"]), target))
            try:
                _set_ctrl(fd, int(ctrl["cid"]), target)
                applied[key] = target
                if key in ("exposure_auto", "auto_white_balance", "focus_auto"):
                    effective_mode_vals[key] = target
            except OSError as exc:
                errors[key] = exc.strerror or str(exc)
        refreshed = probe_image_controls(fd)
        refreshed["applied"] = applied
        refreshed["errors"] = errors
        return refreshed
    finally:
        os.close(fd)


def fourcc_to_str(code: int) -> str:
    return "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4)).strip("\x00 ")


def _fps_from_fract(num: int, den: int) -> int | None:
    if num <= 0 or den <= 0:
        return None
    val = round(den / num)
    return val if 1 <= val <= 240 else None


def _read_sysfs_text(path: Path) -> str:
    try:
        if path.exists():
            return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        pass
    return ""


def _read_sysfs_name(dev_name: str) -> str:
    return _read_sysfs_text(Path(f"/sys/class/video4linux/{dev_name}/name"))


def _read_sysfs_usb_info(dev_name: str) -> dict[str, str]:
    """Walk sysfs parent directories of /sys/class/video4linux/<dev> to read USB VID:PID and negotiated link speed."""
    v4l_dir = Path(f"/sys/class/video4linux/{dev_name}")
    out: dict[str, str] = {}
    if not v4l_dir.exists():
        return out
    idx_txt = _read_sysfs_text(v4l_dir / "index")
    if idx_txt:
        out["v4l_index"] = idx_txt
    dev_link = v4l_dir / "device"
    if not dev_link.exists():
        return out
    try:
        cur = dev_link.resolve()
    except OSError:
        return out
    for _ in range(5):
        vid = _read_sysfs_text(cur / "idVendor")
        pid = _read_sysfs_text(cur / "idProduct")
        if vid and pid:
            out["usb_vid_pid"] = f"{vid}:{pid}"
            spd = _read_sysfs_text(cur / "speed")
            if spd:
                out["usb_speed_mbps"] = spd
            prod = _read_sysfs_text(cur / "product")
            if prod:
                out["usb_product"] = prod
            mfg = _read_sysfs_text(cur / "manufacturer")
            if mfg:
                out["usb_manufacturer"] = mfg
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return out


def probe_v4l2_node_diagnostics(video_nodes: list[str] | None = None) -> list[dict[str, Any]]:
    """Collect read-only V4L2 capability masks, permissions, and USB link speed for all /dev/video* nodes."""
    nodes = list(video_nodes) if video_nodes is not None else sorted(glob.glob("/dev/video*"), key=_video_sort_key)
    by_path = _build_symlink_map("/dev/v4l/by-path")
    results: list[dict[str, Any]] = []
    for dev in nodes:
        dev_base = os.path.basename(dev)
        try:
            real = os.path.realpath(dev)
        except OSError:
            real = dev
        item: dict[str, Any] = {
            "device": dev,
            "readable": os.access(dev, os.R_OK),
            "writable": os.access(dev, os.W_OK),
            "sysfs_name": _read_sysfs_name(dev_base),
            "by_path": by_path.get(real, ""),
            **_read_sysfs_usb_info(dev_base),
        }
        fd: int | None = None
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            cap = V4L2Capability()
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
            eff = cap.device_caps if (cap.capabilities & V4L2_CAP_DEVICE_CAPS) else cap.capabilities
            item["driver"] = cap.driver.decode("utf-8", errors="ignore").strip("\x00 ")
            item["card"] = cap.card.decode("utf-8", errors="ignore").strip("\x00 ")
            item["bus_info"] = cap.bus_info.decode("utf-8", errors="ignore").strip("\x00 ")
            item["capabilities_hex"] = f"0x{int(cap.capabilities):08x}"
            item["device_caps_hex"] = f"0x{int(eff):08x}"
            item["is_video_capture"] = bool(eff & V4L2_CAP_VIDEO_CAPTURE)
        except OSError as exc:
            item["probe_error"] = str(exc)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        results.append(item)
    return results


def _build_symlink_map(directory: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not os.path.isdir(directory):
        return mapping
    for entry in sorted(glob.glob(os.path.join(directory, "*"))):
        try:
            target = os.path.realpath(entry)
            mapping.setdefault(target, os.path.basename(entry))
        except OSError:
            continue
    return mapping


def _enum_frame_intervals(fd: int, pixelformat: int, width: int, height: int) -> list[int]:
    fps_list: list[int] = []
    idx = 0
    while idx < 32:
        ival = V4L2FrmIvalEnum()
        ival.index = idx
        ival.pixel_format = pixelformat
        ival.width = width
        ival.height = height
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, ival)
        except OSError:
            break
        if ival.type == V4L2_FRMIVAL_TYPE_DISCRETE:
            fps = _fps_from_fract(ival.u.discrete.numerator, ival.u.discrete.denominator)
            if fps and fps not in fps_list:
                fps_list.append(fps)
        elif ival.type in (V4L2_FRMIVAL_TYPE_CONTINUOUS, V4L2_FRMIVAL_TYPE_STEPWISE):
            fps_max = _fps_from_fract(ival.u.stepwise.min.numerator, ival.u.stepwise.min.denominator)
            fps_min = _fps_from_fract(ival.u.stepwise.max.numerator, ival.u.stepwise.max.denominator)
            for candidate in (30, 25, 20, 15, 10):
                if (fps_min is None or candidate >= fps_min) and (fps_max is None or candidate <= fps_max):
                    if candidate not in fps_list:
                        fps_list.append(candidate)
            break
        idx += 1

    if not fps_list:
        fps_list = [30, 15]
    return sorted(fps_list, reverse=True)


def _probe_via_ioctl(device_path: str) -> dict[str, Any] | None:
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        try:
            fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            return {"device": device_path, "error": str(exc), "is_capture": False}

    try:
        cap = V4L2Capability()
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
        effective_caps = cap.device_caps if (cap.capabilities & V4L2_CAP_DEVICE_CAPS) else cap.capabilities
        if not (effective_caps & V4L2_CAP_VIDEO_CAPTURE):
            return None

        driver = cap.driver.decode("utf-8", errors="ignore").strip("\x00 ")
        card = cap.card.decode("utf-8", errors="ignore").strip("\x00 ")
        bus_info = cap.bus_info.decode("utf-8", errors="ignore").strip("\x00 ")

        formats: list[dict[str, Any]] = []
        fmt_idx = 0
        while fmt_idx < 32:
            fdesc = V4L2FmtDesc()
            fdesc.index = fmt_idx
            fdesc.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FMT, fdesc)
            except OSError:
                break

            fourcc = fourcc_to_str(fdesc.pixelformat)
            ffmpeg_fmt = FOURCC_TO_FFMPEG.get(fourcc, fourcc.lower())
            desc = fdesc.description.decode("utf-8", errors="ignore").strip("\x00 ")

            resolutions: list[dict[str, Any]] = []
            sz_idx = 0
            seen_res: set[tuple[int, int]] = set()
            while sz_idx < 64:
                fsize = V4L2FrmSizeEnum()
                fsize.index = sz_idx
                fsize.pixel_format = fdesc.pixelformat
                try:
                    fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, fsize)
                except OSError:
                    break

                if fsize.type == V4L2_FRMSIZE_TYPE_DISCRETE:
                    w = int(fsize.u.discrete.width)
                    h = int(fsize.u.discrete.height)
                    if w > 0 and h > 0 and (w, h) not in seen_res:
                        seen_res.add((w, h))
                        fps = _enum_frame_intervals(fd, fdesc.pixelformat, w, h)
                        resolutions.append({"width": w, "height": h, "fps": fps})
                elif fsize.type in (V4L2_FRMSIZE_TYPE_CONTINUOUS, V4L2_FRMSIZE_TYPE_STEPWISE):
                    sw = fsize.u.stepwise
                    for w, h in COMMON_RESOLUTIONS:
                        if sw.min_width <= w <= sw.max_width and sw.min_height <= h <= sw.max_height:
                            if (w, h) not in seen_res:
                                seen_res.add((w, h))
                                fps = _enum_frame_intervals(fd, fdesc.pixelformat, w, h)
                                resolutions.append({"width": w, "height": h, "fps": fps})
                    break
                sz_idx += 1

            if resolutions and ffmpeg_fmt in ("mjpeg", "yuyv422", "nv12", "yuv420p", "rgb24", "bgr24", "h264", "uyvy422"):
                resolutions.sort(key=lambda r: (r["width"] * r["height"], r["width"]), reverse=True)
                formats.append(
                    {
                        "fourcc": fourcc,
                        "ffmpeg_format": ffmpeg_fmt,
                        "description": desc or fourcc,
                        "resolutions": resolutions,
                    }
                )
            fmt_idx += 1

        ptz_caps = probe_ptz_controls(fd)
        formats.sort(key=lambda f: FORMAT_PRIORITY.get(f["ffmpeg_format"], 99))
        return {
            "is_capture": True,
            "device": device_path,
            "driver": driver,
            "name": card,
            "bus_info": bus_info,
            "formats": formats,
            "ptz": ptz_caps,
        }
    except OSError:
        return None
    finally:
        os.close(fd)


def parse_ffmpeg_list_formats_output(output: str) -> list[dict[str, Any]]:
    """Parse `ffmpeg -f v4l2 -list_formats all -i /dev/videoX` stderr text."""
    formats_map: dict[str, dict[str, Any]] = {}
    line_re = re.compile(
        r"\[(video4linux2|v4l2)[^\]]*\]\s+(?:Compressed|Raw)\s*:\s*([A-Za-z0-9_]+)\s*:\s*([^:]+?)\s*:\s*(.+)$"
    )
    for raw_line in output.splitlines():
        m = line_re.search(raw_line)
        if not m:
            continue
        _, codec, desc, sizes_str = m.groups()
        ffmpeg_fmt = FOURCC_TO_FFMPEG.get(codec.upper(), codec.lower())
        resolutions: list[dict[str, Any]] = []
        for token in sizes_str.split():
            if "x" not in token:
                continue
            w_s, h_s = token.split("x", 1)
            if w_s.isdigit() and h_s.isdigit():
                resolutions.append({"width": int(w_s), "height": int(h_s), "fps": [30, 15]})
        if not resolutions:
            resolutions = [{"width": 1280, "height": 720, "fps": [30, 15]}, {"width": 640, "height": 480, "fps": [30, 15]}]
        formats_map[ffmpeg_fmt] = {
            "fourcc": codec.upper(),
            "ffmpeg_format": ffmpeg_fmt,
            "description": desc.strip(),
            "resolutions": resolutions,
        }
    result = list(formats_map.values())
    result.sort(key=lambda f: FORMAT_PRIORITY.get(f["ffmpeg_format"], 99))
    return result


def _probe_via_ffmpeg(device_path: str, ffmpeg_bin: str) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-f", "v4l2", "-list_formats", "all", "-i", device_path],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return parse_ffmpeg_list_formats_output((proc.stderr or "") + "\n" + (proc.stdout or ""))
    except Exception:
        return []


def pick_recommended_profile(formats: list[dict[str, Any]]) -> dict[str, Any]:
    if not formats:
        return {"format": "mjpeg", "width": 1280, "height": 720, "fps": 30}
    fmt_item = formats[0]
    res_list = fmt_item.get("resolutions") or []
    chosen = None
    for res in res_list:
        if res["width"] == 1280 and res["height"] == 720:
            chosen = res
            break
    if chosen is None:
        for res in res_list:
            if res["width"] <= 1920 and res["height"] <= 1080:
                chosen = res
                break
    if chosen is None and res_list:
        chosen = res_list[0]
    if chosen is None:
        chosen = {"width": 640, "height": 480, "fps": [30]}

    fps_choices = chosen.get("fps") or [30]
    fps = 30 if 30 in fps_choices else (25 if 25 in fps_choices else fps_choices[0])
    return {
        "format": fmt_item["ffmpeg_format"],
        "width": chosen["width"],
        "height": chosen["height"],
        "fps": fps,
    }


def _video_sort_key(path: str) -> int:
    m = re.search(r"video(\d+)$", path)
    return int(m.group(1)) if m else 9999


def _build_node_snapshot(video_nodes: list[str], by_id: dict[str, str], by_path: dict[str, str]) -> tuple[Any, ...]:
    node_items: list[tuple[str, str]] = []
    for dev in video_nodes:
        try:
            node_items.append((dev, os.path.realpath(dev)))
        except OSError:
            node_items.append((dev, dev))
    return (
        tuple(node_items),
        tuple(sorted(by_id.items())),
        tuple(sorted(by_path.items())),
    )


def _is_usb_alsa_card(card_num: int) -> bool:
    """Return True if /sys/class/sound/cardN/device resolves through a USB bus path."""
    dev_link = Path(f"/sys/class/sound/card{card_num}/device")
    try:
        if dev_link.exists():
            resolved = os.path.realpath(str(dev_link)).lower()
            return "/usb" in resolved
    except OSError:
        pass
    return False


def discover_alsa_capture_devices() -> list[dict[str, Any]]:
    """Discover ALSA capture devices from /proc/asound/pcm without spawning external tools."""
    devices: list[dict[str, Any]] = []
    pcm_file = Path("/proc/asound/pcm")
    cards_file = Path("/proc/asound/cards")
    if not pcm_file.exists():
        return devices

    card_names: dict[int, str] = {}
    if cards_file.exists():
        try:
            for line in cards_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"^\s*(\d+)\s+\[[^\]]+\]:\s*(.+)$", line)
                if m:
                    card_names[int(m.group(1))] = m.group(2).strip()
        except OSError:
            pass

    try:
        for line in pcm_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "capture" not in line.lower():
                continue
            m = re.match(r"^(\d+)-(\d+):\s*([^:]+):\s*([^:]+)", line.strip())
            if not m:
                continue
            card_num = int(m.group(1))
            dev_num = int(m.group(2))
            pcm_name = m.group(3).strip()
            snd_node = Path(f"/dev/snd/pcmC{card_num}D{dev_num}c")
            accessible = snd_node.exists() and os.access(snd_node, os.R_OK)
            hw_id = f"hw:{card_num},{dev_num}"
            card_label = card_names.get(card_num, f"Card {card_num}")
            is_usb = _is_usb_alsa_card(card_num) or ("usb" in card_label.lower())
            devices.append(
                {
                    "id": hw_id,
                    "card": card_num,
                    "device": dev_num,
                    "label": f"{card_label} · {pcm_name} ({hw_id})",
                    "accessible": accessible,
                    "is_usb": is_usb,
                }
            )
    except OSError:
        pass
    return devices


def scan_cameras(
    ffmpeg_bin: str = "/usr/bin/ffmpeg",
    cached_scan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan /dev/video* and return capture-capable camera descriptors + hotplug fingerprint."""
    video_nodes = sorted(glob.glob("/dev/video*"), key=_video_sort_key)
    by_id = _build_symlink_map("/dev/v4l/by-id")
    by_path = _build_symlink_map("/dev/v4l/by-path")
    snap = _build_node_snapshot(video_nodes, by_id, by_path)
    if cached_scan and cached_scan.get("_node_snapshot") == snap:
        return dict(cached_scan)

    cameras: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for dev in video_nodes:
        real = os.path.realpath(dev)
        info = _probe_via_ioctl(dev)
        if info is None:
            continue
        if not info.get("is_capture"):
            if info.get("error"):
                errors.append({"device": dev, "error": info["error"]})
            continue

        formats = info.get("formats") or []
        if not formats:
            formats = _probe_via_ffmpeg(dev, ffmpeg_bin)
        if not formats:
            # Device has capture cap but didn't report formats (rare); skip virtual radio/non-video or provide safe default
            continue

        dev_base = os.path.basename(dev)
        sys_name = _read_sysfs_name(dev_base)
        friendly = info.get("name") or sys_name or dev_base
        stable_id = by_id.get(real) or by_path.get(real) or dev_base

        cameras.append(
            {
                "id": stable_id,
                "device": dev,
                "name": friendly,
                "raw_name": friendly,
                "driver": info.get("driver", ""),
                "bus_info": info.get("bus_info", ""),
                "is_usb": "usb" in str(info.get("bus_info", "")).lower() or real in by_id,
                "formats": formats,
                "recommended": pick_recommended_profile(formats),
                "ptz": info.get("ptz") or _empty_ptz_caps(),
            }
        )

    fp_raw = "|".join(f"{c['device']}:{c['id']}:{c['name']}" for c in cameras)
    fingerprint = hashlib.sha1(fp_raw.encode("utf-8")).hexdigest()[:12]
    return {
        "cameras": cameras,
        "count": len(cameras),
        "errors": errors,
        "fingerprint": fingerprint,
        "raw_nodes": video_nodes,
        "_node_snapshot": snap,
    }
