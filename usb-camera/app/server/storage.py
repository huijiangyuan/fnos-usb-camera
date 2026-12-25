"""Storage management, custom/same-dir compatibility, unified timeline, and circular quota cleanup."""

from __future__ import annotations

import errno
import ipaddress
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VIDEO_META_RE = re.compile(
    r"^(REC|MD|AI|SCH)_(\d{8})_(\d{6})_([A-Za-z0-9_-]+?)(?:_(\d+))?\.mp4$"
)
VIDEO_THUMB_RE = re.compile(
    r"^(REC|MD|AI|SCH)_(\d{8})_(\d{6})_([A-Za-z0-9_-]+?)(?:_\d+)?\.(?:jpg|jpeg)$",
    re.IGNORECASE,
)
CAP_META_RE = re.compile(
    r"^CAP_(\d{8})_(\d{6})_([A-Za-z0-9_-]+?)(?:_\d+)?\.(?:jpg|jpeg|png)$",
    re.IGNORECASE,
)

FORBIDDEN_CUSTOM_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/usr",
    "/bin",
    "/sbin",
    "/boot",
    "/root",
    "/var/run",
    "/lib",
    "/lib64",
)


@dataclass(frozen=True)
class StorageLocation:
    id: str
    label: str
    path: str
    source: str  # "share" | "authorized" | "custom" | "appdata"
    writable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "path": self.path,
            "source": self.source,
            "writable": self.writable,
        }


def is_safe_filename(name: str) -> bool:
    return bool(name and SAFE_NAME_RE.match(name) and ".." not in name and "/" not in name and "\\" not in name)


def resolve_safe_child(base_dir: str | Path, filename: str) -> Path | None:
    if not is_safe_filename(filename):
        return None
    base = Path(base_dir).resolve()
    target = (base / filename).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    if target == base:
        return None
    return target


def validate_custom_path(path_str: str) -> tuple[bool, str, Path | None]:
    raw = (path_str or "").strip()
    if not raw:
        return False, "路径不能为空", None
    if "\x00" in raw or ".." in Path(raw).parts:
        return False, "路径包含非法字符", None
    if not os.path.isabs(raw):
        return False, "必须填写以 / 开头的绝对路径", None
    norm = os.path.normpath(raw)
    if norm == "/":
        return False, "不允许直接使用根目录 /", None
    for forbidden in FORBIDDEN_CUSTOM_PREFIXES:
        if norm == forbidden or norm.startswith(forbidden + "/"):
            return False, f"禁止使用系统目录 {forbidden}", None
    try:
        resolved = str(Path(norm).resolve(strict=False))
    except OSError:
        resolved = norm
    if resolved == "/":
        return False, "不允许直接使用根目录 /", None
    for forbidden in FORBIDDEN_CUSTOM_PREFIXES:
        fb_real = os.path.realpath(forbidden)
        if (
            resolved == forbidden
            or resolved.startswith(forbidden + "/")
            or (fb_real != "/" and (resolved == fb_real or resolved.startswith(fb_real + "/")))
        ):
            return False, f"禁止使用指向系统目录 {forbidden} 的路径", None
    return True, "", Path(norm)


def _split_colon_paths(raw: str) -> list[str]:
    if not raw:
        return []
    parts: list[str] = []
    for item in raw.split(":"):
        cleaned = item.strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return parts


def _ensure_dir_writable(path: Path, probe_write: bool = False) -> bool:
    try:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
        if not probe_write:
            return os.access(path, os.W_OK | os.X_OK)
        probe = path / ".write_probe"
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def test_custom_path(path_str: str) -> dict[str, Any]:
    ok, err, p = validate_custom_path(path_str)
    if not ok or p is None:
        return {"ok": False, "path": path_str, "writable": False, "free_gb": 0.0, "message": err}
    writable = _ensure_dir_writable(p, probe_write=True)
    free_gb = 0.0
    try:
        usage = shutil.disk_usage(p if p.exists() else p.parent)
        free_gb = round(usage.free / (1024**3), 2)
    except OSError:
        pass
    if not writable:
        return {
            "ok": False,
            "path": str(p),
            "writable": False,
            "free_gb": free_gb,
            "message": "目录不可写（若是用户目录，请先在飞牛「应用设置 → 授权目录」授予 usb-camera 读写权限）",
        }
    return {
        "ok": True,
        "path": str(p),
        "writable": True,
        "free_gb": free_gb,
        "message": f"目录可正常读写（剩余可用 {free_gb} GB）",
    }


def _is_video_thumbnail_file(entry: Path, mp4_stems: set[str]) -> bool:
    if entry.name.startswith("."):
        return True
    if VIDEO_THUMB_RE.match(entry.name):
        return True
    if entry.stem in mp4_stems:
        return True
    return False


def inspect_storage_path(path_str: str) -> dict[str, Any]:
    """Read-only summary of recordings and captures directly inside a custom storage path."""
    ok, err, p = validate_custom_path(path_str)
    if not ok or p is None:
        return {"ok": False, "path": path_str, "exists": False, "video_count": 0, "capture_count": 0, "total_bytes": 0, "message": err}
    if not p.exists():
        return {"ok": True, "path": str(p), "exists": False, "video_count": 0, "capture_count": 0, "total_bytes": 0, "message": "目录不存在"}
    if not p.is_dir():
        return {"ok": False, "path": str(p), "exists": True, "video_count": 0, "capture_count": 0, "total_bytes": 0, "message": "目标路径不是目录"}
    try:
        entries = list(p.iterdir())
    except OSError as exc:
        return {
            "ok": False,
            "path": str(p),
            "exists": True,
            "video_count": 0,
            "capture_count": 0,
            "total_bytes": 0,
            "message": f"无法读取目录: {exc.strerror or exc}",
        }
    mp4_stems: set[str] = set()
    for e in entries:
        try:
            if e.is_file() and e.suffix.lower() == ".mp4":
                mp4_stems.add(e.stem)
        except OSError:
            continue
    video_count = 0
    capture_count = 0
    total_bytes = 0
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            suf = entry.suffix.lower()
            if suf == ".mp4":
                sz = entry.stat().st_size
                if sz > 0:
                    video_count += 1
                    total_bytes += sz
            elif suf in {".jpg", ".jpeg", ".png"} and not _is_video_thumbnail_file(entry, mp4_stems):
                capture_count += 1
                total_bytes += entry.stat().st_size
        except OSError:
            continue
    return {
        "ok": True,
        "path": str(p),
        "exists": True,
        "video_count": video_count,
        "capture_count": capture_count,
        "total_bytes": total_bytes,
        "message": "",
    }


def _normalize_roi_mask(raw: Any) -> list[int]:
    if isinstance(raw, list) and len(raw) == 48:
        out = [1 if int(bool(v)) else 0 for v in raw]
        return out if any(out) else [1] * 48
    return [1] * 48


def _normalize_roi_polygons(raw: Any) -> list[list[list[float]]]:
    if not isinstance(raw, list):
        return []
    out: list[list[list[float]]] = []
    for poly in raw[:16]:
        if not isinstance(poly, list) or len(poly) < 3:
            continue
        pts: list[list[float]] = []
        for pt in poly[:64]:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                continue
            try:
                x = max(0.0, min(1.0, float(pt[0])))
                y = max(0.0, min(1.0, float(pt[1])))
            except (TypeError, ValueError):
                continue
            pts.append([round(x, 4), round(y, 4)])
        if len(pts) >= 3:
            out.append(pts)
    return out


AUTH_INTERNAL_KEYS = {"auth_enabled", "auth_password_hash", "auth_session_minutes", "auth_session_hours", "auth_version"}


def normalize_auth_session_minutes(raw: Any, fallback_hours: Any = 24) -> int:
    """Normalize session unlock TTL in minutes (0 = prompt every open, 1..43200 = minutes)."""
    def _from_hours(val_h: Any) -> int:
        try:
            hrs = int(val_h)
        except (TypeError, ValueError):
            hrs = 24
        if hrs <= 0:
            return 0
        return max(1, min(720, hrs)) * 60

    if raw is None or raw == "":
        return _from_hours(fallback_hours)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return _from_hours(fallback_hours)
    if val <= 0:
        return 0
    return max(1, min(43200, val))


def normalize_schedule_days(raw: Any) -> list[int]:
    """Normalize weekday list (0=Mon .. 6=Sun)."""
    if not isinstance(raw, list):
        return [0, 1, 2, 3, 4, 5, 6]
    days: set[int] = set()
    for item in raw:
        try:
            d = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= d <= 6:
            days.add(d)
    return sorted(days)


def is_in_time_window(
    start_raw: Any,
    end_raw: Any,
    days_raw: Any,
    now_dt: datetime | None = None,
) -> bool:
    """Evaluate weekday + HH:MM time window (supports same-day, equal 24h, and cross-midnight)."""
    days = normalize_schedule_days(days_raw)
    if not days:
        return False

    from notifier import normalize_hhmm

    start_s = normalize_hhmm(start_raw, "08:00")
    end_s = normalize_hhmm(end_raw, "22:00")
    sm = int(start_s[:2]) * 60 + int(start_s[3:])
    em = int(end_s[:2]) * 60 + int(end_s[3:])

    cur = now_dt or datetime.now()
    wd = cur.weekday()
    cm = cur.hour * 60 + cur.minute

    if sm == em:
        return wd in days
    if sm < em:
        return (wd in days) and (sm <= cm < em)
    # Cross-midnight window: evening portion on wd, early-morning portion belongs to previous weekday
    prev_wd = (wd - 1) % 7
    return ((wd in days) and (cm >= sm)) or ((prev_wd in days) and (cm < em))


def is_in_motion_schedule(settings: dict[str, Any], now_dt: datetime | None = None) -> bool:
    """Check whether motion/background arming is currently active under schedule rules."""
    if not bool(settings.get("motion_schedule_enabled", False)):
        return True
    return is_in_time_window(
        settings.get("motion_schedule_start"),
        settings.get("motion_schedule_end"),
        settings.get("motion_schedule_days"),
        now_dt=now_dt,
    )


def is_in_record_schedule(settings: dict[str, Any], now_dt: datetime | None = None) -> bool:
    """Check whether scheduled recording is currently within its active time window."""
    if not bool(settings.get("record_schedule_enabled", False)):
        return False
    return is_in_time_window(
        settings.get("record_schedule_start"),
        settings.get("record_schedule_end"),
        settings.get("record_schedule_days"),
        now_dt=now_dt,
    )


def normalize_camera_aliases(raw: Any) -> dict[str, str]:
    """Normalize custom camera alias mapping {stable_id_or_device: display_name}."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if len(out) >= 64:
            break
        key = str(k or "").strip()[:160]
        val = str(v or "").strip()[:40]
        if key and val:
            out[key] = val
    return out


def resolve_camera_name(cam: dict[str, Any], settings: dict[str, Any]) -> str:
    """Resolve display name using camera_aliases (id first, then device), falling back to hardware name."""
    aliases = normalize_camera_aliases(settings.get("camera_aliases"))
    cid = str(cam.get("id") or "").strip()
    dev = str(cam.get("device") or "").strip()
    if cid and cid in aliases:
        return aliases[cid]
    if dev and dev in aliases:
        return aliases[dev]
    return str(cam.get("raw_name") or cam.get("name") or dev or "USB 摄像头")


PER_CAMERA_PROFILE_KEYS = {
    "motion_enabled",
    "motion_background_armed",
    "motion_sensitivity",
    "motion_cooldown_sec",
    "motion_max_clip_sec",
    "motion_light_suppression",
    "motion_roi_mask",
    "motion_roi_polygons",
    "motion_roi_invert",
    "motion_schedule_enabled",
    "motion_schedule_start",
    "motion_schedule_end",
    "motion_schedule_days",
    "record_schedule_enabled",
    "record_schedule_mode",
    "record_schedule_start",
    "record_schedule_end",
    "record_schedule_days",
    "record_segment_sec",
    "record_audio_enabled",
    "record_audio_device",
    "preferred_format",
    "preferred_width",
    "preferred_height",
    "preferred_fps",
    "image_presets",
    "image_auto_enabled",
    "image_day_start",
    "image_night_start",
}
VALID_IMAGE_PRESETS = ("day", "night", "backlight")


def normalize_image_presets(raw: Any) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        return {}
    from v4l2_probe import IMAGE_CONTROL_KEYS

    out: dict[str, dict[str, int]] = {}
    for pname, pvals in raw.items():
        if pname not in VALID_IMAGE_PRESETS or not isinstance(pvals, dict):
            continue
        cleaned: dict[str, int] = {}
        for ck, cv in pvals.items():
            if ck not in IMAGE_CONTROL_KEYS or cv is None:
                continue
            try:
                cleaned[str(ck)] = int(round(float(cv)))
            except (TypeError, ValueError):
                continue
        if cleaned:
            out[str(pname)] = cleaned
    return out


def is_image_daytime(day_start: Any, night_start: Any, now_dt: datetime | None = None) -> bool:
    return is_in_time_window(day_start or "07:00", night_start or "19:00", [0, 1, 2, 3, 4, 5, 6], now_dt=now_dt)


def normalize_camera_profiles(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize per-camera profile overrides keyed by stable cam.id or device path."""
    if not isinstance(raw, dict):
        return {}
    from notifier import normalize_hhmm

    out: dict[str, dict[str, Any]] = {}
    for k, prof in raw.items():
        if len(out) >= 32:
            break
        key = str(k or "").strip()[:160]
        if not key or not isinstance(prof, dict):
            continue
        cleaned: dict[str, Any] = {}
        for pk, pv in prof.items():
            if pk not in PER_CAMERA_PROFILE_KEYS:
                continue
            if pk in ("motion_enabled", "motion_background_armed", "motion_light_suppression", "motion_roi_invert", "motion_schedule_enabled", "record_schedule_enabled", "record_audio_enabled", "image_auto_enabled"):
                cleaned[pk] = bool(pv)
            elif pk == "motion_sensitivity":
                try:
                    cleaned[pk] = max(1, min(100, int(pv)))
                except (TypeError, ValueError):
                    pass
            elif pk == "motion_cooldown_sec":
                try:
                    cleaned[pk] = max(3, min(120, int(pv)))
                except (TypeError, ValueError):
                    pass
            elif pk == "motion_max_clip_sec":
                try:
                    cleaned[pk] = max(15, min(1800, int(pv)))
                except (TypeError, ValueError):
                    pass
            elif pk == "motion_roi_mask":
                cleaned[pk] = _normalize_roi_mask(pv)
            elif pk == "motion_roi_polygons":
                cleaned[pk] = _normalize_roi_polygons(pv)
            elif pk in ("motion_schedule_start", "motion_schedule_end", "record_schedule_start", "record_schedule_end"):
                cleaned[pk] = normalize_hhmm(pv, "08:00" if pk.endswith("start") else "22:00")
            elif pk in ("motion_schedule_days", "record_schedule_days"):
                cleaned[pk] = normalize_schedule_days(pv)
            elif pk == "record_schedule_mode":
                cleaned[pk] = pv if pv in ("continuous", "motion_only") else "motion_only"
            elif pk == "record_segment_sec":
                try:
                    cleaned[pk] = max(60, min(3600, int(pv or 300)))
                except (TypeError, ValueError):
                    pass
            elif pk == "record_audio_device":
                from audio_manager import normalize_alsa_device_pref

                cleaned[pk] = normalize_alsa_device_pref(pv)
            elif pk == "preferred_format":
                cleaned[pk] = str(pv or "").strip()[:24]
            elif pk in ("preferred_width", "preferred_height", "preferred_fps"):
                try:
                    cleaned[pk] = max(1, int(pv))
                except (TypeError, ValueError):
                    pass
            elif pk == "image_presets":
                cleaned[pk] = normalize_image_presets(pv)
            elif pk in ("image_day_start", "image_night_start"):
                cleaned[pk] = normalize_hhmm(pv, "07:00" if pk == "image_day_start" else "19:00")
        if cleaned:
            out[key] = cleaned
    return out


def get_effective_camera_settings(
    settings: dict[str, Any],
    camera_id: str = "",
    device: str = "",
) -> dict[str, Any]:
    """Return global settings overlaid with per-camera profile overrides when configured."""
    merged = dict(settings)
    profiles = settings.get("camera_profiles")
    if not isinstance(profiles, dict):
        return merged
    cid = str(camera_id or "").strip()
    dev = str(device or "").strip()
    override = (profiles.get(cid) if cid else None) or (profiles.get(dev) if dev else None)
    if isinstance(override, dict):
        for k, v in override.items():
            if k in PER_CAMERA_PROFILE_KEYS:
                merged[k] = v
    return merged


def _dir_mtime_ns(path_str: str) -> int:
    try:
        return os.stat(path_str).st_mtime_ns
    except OSError:
        return -1


class StorageManager:
    """Manages NAS share/authorized/custom directories, settings, unified timeline, and quota cleanup."""

    def __init__(
        self,
        etc_dir: str | None = None,
        data_var: str | None = None,
        share_paths: str | None = None,
        accessible_paths: str | None = None,
    ) -> None:
        default_var = Path(data_var or os.environ.get("DATA_VAR") or os.environ.get("TRIM_PKGVAR") or "./data/var")
        default_etc = Path(etc_dir or os.environ.get("ETC_DIR") or os.environ.get("TRIM_PKGETC") or str(default_var))
        self.data_var = default_var
        self.etc_dir = default_etc
        self.data_var.mkdir(parents=True, exist_ok=True)
        self.etc_dir.mkdir(parents=True, exist_ok=True)

        self.share_paths = _split_colon_paths(
            share_paths if share_paths is not None else os.environ.get("SHARE_PATHS", os.environ.get("TRIM_DATA_SHARE_PATHS", ""))
        )
        self.accessible_paths = _split_colon_paths(
            accessible_paths
            if accessible_paths is not None
            else os.environ.get("ACCESSIBLE_PATHS", os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS", ""))
        )

        self.settings_file = self.etc_dir / "settings.json"
        self.index_file = self.data_var / "recordings.json"
        self.db_file = self.data_var / "recordings.db"
        self._lock = threading.RLock()
        self._conn = self._init_sqlite_db()
        self._index_dirty = True
        self._last_dir_sig: tuple[tuple[str, str, int], ...] = ()
        self._last_reconcile_ts = 0.0
        self._last_disk_free_ts = 0.0
        self._cached_free_gb = 0.0
        self._settings = self._load_settings()

    def _default_settings(self) -> dict[str, Any]:
        return {
            # Storage & Quota
            "capture_dir_id": "",
            "record_dir_id": "",
            "custom_capture_path": "",
            "custom_record_path": "",
            "same_storage_dir": False,
            "quota_enabled": False,
            "quota_max_days": 14,
            "quota_max_gb": 10.0,
            # GPU & Hardware Acceleration
            "hw_accel_enabled": True,
            "hw_accel_mode": "auto",  # auto | igpu | dgpu | custom | cpu
            "hw_accel_device": "",
            "hw_accel_backend": "auto",  # auto | vaapi | qsv | nvenc
            # Motion Detection V2
            "motion_enabled": False,
            "motion_sensitivity": 55,
            "motion_cooldown_sec": 10,
            "motion_max_clip_sec": 120,
            "motion_background_armed": False,
            "motion_light_suppression": True,
            "motion_roi_mask": [1] * 48,
            "motion_roi_polygons": [],
            "motion_roi_invert": False,
            "motion_schedule_enabled": False,
            "motion_schedule_start": "08:00",
            "motion_schedule_end": "22:00",
            "motion_schedule_days": [0, 1, 2, 3, 4, 5, 6],
            # App Access Privacy Lock V2.2
            "auth_enabled": False,
            "auth_password_hash": "",
            "auth_session_minutes": 0,
            "auth_session_hours": 0,
            "auth_version": 1,
            # AI Object Detection V2 / V6
            "ai_enabled": False,
            "ai_targets": ["person", "pet"],
            "ai_custom_classes": "",
            "ai_dwell_sec": 0,
            "ai_tripwire_enabled": False,
            "ai_tripwire_line": [],
            "ai_confidence": 0.45,
            "ai_filter_mode": "tag_only",  # tag_only | filter_record
            "ai_overlay_enabled": True,
            "ai_model_url": "",
            "ai_provider": "auto",  # auto | cpu | openvino | cuda
            "ai_input_size": 640,  # 320 | 416 | 512 | 640 (used when ONNX input is dynamic)
            # USB-to-RTSP / WebRTC (go2rtc) V2
            "rtsp_enabled": False,
            "rtsp_port": 8554,
            "rtsp_api_port": 1984,
            "rtsp_webrtc_port": 8555,
            "rtsp_webrtc_candidates": "",
            "rtsp_audio_enabled": False,
            "rtsp_audio_device": "auto",
            "rtsp_download_url": "",
            "rtsp_path_prefix": "usbcam",
            "rtsp_auth_enabled": False,
            "rtsp_username": "admin",
            "rtsp_password": "",
            # Camera Custom Aliases, Per-Camera Profiles & Scheduled Recording
            "camera_aliases": {},
            "camera_profiles": {},
            "record_schedule_enabled": False,
            "record_schedule_mode": "motion_only",  # motion_only | continuous
            "record_schedule_start": "08:00",
            "record_schedule_end": "22:00",
            "record_schedule_days": [0, 1, 2, 3, 4, 5, 6],
            "record_segment_sec": 300,
            "record_audio_enabled": False,
            "record_audio_device": "auto",
            # Camera preferences
            "preferred_device": "",
            "preferred_format": "",
            "preferred_width": 1280,
            "preferred_height": 720,
            "preferred_fps": 30,
            # UVC Imaging Presets & Day/Night Auto-Switch
            "image_presets": {},
            "image_auto_enabled": False,
            "image_day_start": "07:00",
            "image_night_start": "19:00",
            # Active Alert Push V3
            "notify_enabled": False,
            "notify_events": ["ai_person", "ai_pet", "motion"],
            "notify_channel_mode": "all",  # all | first_success
            "notify_merge_window_sec": 5,  # 0..15 seconds: defer motion alert waiting for AI confirmation
            "notify_cooldown_sec": 60,
            "notify_attach_image": True,
            "notify_draw_boxes": True,
            "notify_attach_video": True,
            "notify_video_sec": 5,
            "notify_quiet_enabled": False,
            "notify_quiet_start": "23:00",
            "notify_quiet_end": "07:00",
            "notify_wecom_enabled": False,
            "notify_wecom_webhook": "",
            "notify_feishu_enabled": False,
            "notify_feishu_webhook": "",
            "notify_feishu_secret": "",
            "notify_history_retention_days": 7,
            "ops_alert_min_free_gb": 5.0,
            # Feishu Open Platform Self-Built App & Long-Connection Bot (V4)
            "notify_feishu_app_enabled": False,
            "notify_feishu_app_id": "",
            "notify_feishu_app_secret": "",
            "notify_feishu_app_chat_id": "",
            "notify_feishu_app_receive_type": "chat_id",  # chat_id | open_id
            "notify_feishu_bot_enabled": False,
            "notify_feishu_bot_allowed_ids": "",
            # Extended Notification Channels (V5)
            "notify_webhook_enabled": False,
            "notify_webhook_url": "",
            "notify_webhook_token": "",
            "notify_webhook_template": "",
            "notify_bark_enabled": False,
            "notify_bark_url": "",
            "notify_bark_level": "active",  # active | timeSensitive | passive
            "notify_ntfy_enabled": False,
            "notify_ntfy_url": "",
            "notify_ntfy_token": "",
            # Daily Multimodal Inspection Briefing (V5.3)
            "briefing_enabled": False,
            "briefing_time": "21:00",
            "briefing_only_armed": False,
            "briefing_attach_snapshot": True,
            "briefing_llm_enabled": False,
            "briefing_llm_url": "",
            "briefing_llm_api_key": "",
            "briefing_llm_model": "gpt-4o-mini",
            # Home Assistant MQTT Discovery (V5.1)
            "mqtt_enabled": False,
            "mqtt_host": "",
            "mqtt_port": 1883,
            "mqtt_tls": False,
            "mqtt_username": "",
            "mqtt_password": "",
            "mqtt_topic_prefix": "usb_camera",
            "mqtt_discovery_prefix": "homeassistant",
            # Agent Open Access (MCP + OpenAPI) V4
            "agent_api_enabled": False,
            "agent_api_port": 8556,
            "agent_api_bind": "0.0.0.0",  # 0.0.0.0 | 127.0.0.1
            # Diagnostics
            "debug_log_enabled": False,
        }

    def _load_settings(self) -> dict[str, Any]:
        defaults = self._default_settings()
        loaded_dict: dict[str, Any] = {}
        if self.settings_file.exists():
            try:
                with open(self.settings_file, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    loaded_dict = loaded
                    defaults.update(loaded)
            except Exception:
                pass
        defaults["motion_roi_mask"] = _normalize_roi_mask(defaults.get("motion_roi_mask"))
        defaults["motion_roi_polygons"] = _normalize_roi_polygons(defaults.get("motion_roi_polygons"))
        defaults["motion_roi_invert"] = bool(defaults.get("motion_roi_invert", False))
        from ai_detector import normalize_ai_input_size, normalize_ai_provider
        from notifier import VALID_BARK_LEVELS, normalize_hhmm, normalize_merge_window_sec, normalize_notify_events

        defaults["ai_provider"] = normalize_ai_provider(defaults.get("ai_provider"))
        defaults["ai_input_size"] = normalize_ai_input_size(defaults.get("ai_input_size"), 640)
        defaults["notify_events"] = normalize_notify_events(defaults.get("notify_events"))
        defaults["notify_webhook_enabled"] = bool(defaults.get("notify_webhook_enabled", False))
        defaults["notify_webhook_url"] = str(defaults.get("notify_webhook_url") or "").strip()[:1000]
        defaults["notify_webhook_token"] = str(defaults.get("notify_webhook_token") or "").strip()[:500]
        defaults["notify_webhook_template"] = str(defaults.get("notify_webhook_template") or "").strip()[:4000]
        defaults["notify_bark_enabled"] = bool(defaults.get("notify_bark_enabled", False))
        defaults["notify_bark_url"] = str(defaults.get("notify_bark_url") or "").strip()[:1000]
        if defaults.get("notify_bark_level") not in VALID_BARK_LEVELS:
            defaults["notify_bark_level"] = "active"
        defaults["notify_ntfy_enabled"] = bool(defaults.get("notify_ntfy_enabled", False))
        defaults["notify_ntfy_url"] = str(defaults.get("notify_ntfy_url") or "").strip()[:1000]
        defaults["notify_ntfy_token"] = str(defaults.get("notify_ntfy_token") or "").strip()[:500]
        defaults["briefing_enabled"] = bool(defaults.get("briefing_enabled", False))
        defaults["briefing_time"] = normalize_hhmm(defaults.get("briefing_time"), "21:00")
        defaults["briefing_only_armed"] = bool(defaults.get("briefing_only_armed", False))
        defaults["briefing_attach_snapshot"] = bool(defaults.get("briefing_attach_snapshot", True))
        defaults["briefing_llm_enabled"] = bool(defaults.get("briefing_llm_enabled", False))
        defaults["briefing_llm_url"] = str(defaults.get("briefing_llm_url") or "").strip()[:1000]
        defaults["briefing_llm_api_key"] = str(defaults.get("briefing_llm_api_key") or "").strip()[:500]
        defaults["briefing_llm_model"] = str(defaults.get("briefing_llm_model") or "gpt-4o-mini").strip()[:120] or "gpt-4o-mini"
        from mqtt_bridge import normalize_mqtt_host, sanitize_mqtt_prefix

        defaults["mqtt_enabled"] = bool(defaults.get("mqtt_enabled", False))
        defaults["mqtt_host"] = normalize_mqtt_host(defaults.get("mqtt_host"))
        try:
            defaults["mqtt_port"] = max(1, min(65535, int(defaults.get("mqtt_port", 1883) or 1883)))
        except (TypeError, ValueError):
            defaults["mqtt_port"] = 1883
        defaults["mqtt_tls"] = bool(defaults.get("mqtt_tls", False))
        defaults["mqtt_username"] = str(defaults.get("mqtt_username") or "").strip()[:128]
        defaults["mqtt_password"] = str(defaults.get("mqtt_password") or "")[:256]
        defaults["mqtt_topic_prefix"] = sanitize_mqtt_prefix(defaults.get("mqtt_topic_prefix"), "usb_camera")
        defaults["mqtt_discovery_prefix"] = sanitize_mqtt_prefix(defaults.get("mqtt_discovery_prefix"), "homeassistant")
        defaults["notify_merge_window_sec"] = normalize_merge_window_sec(defaults.get("notify_merge_window_sec"))
        try:
            raw_min_free = float(defaults.get("ops_alert_min_free_gb", 5.0) or 0.0)
            defaults["ops_alert_min_free_gb"] = max(0.0, min(10000.0, round(raw_min_free, 2))) if math.isfinite(raw_min_free) else 5.0
        except (TypeError, ValueError):
            defaults["ops_alert_min_free_gb"] = 5.0
        defaults["notify_quiet_start"] = normalize_hhmm(defaults.get("notify_quiet_start"), "23:00")
        defaults["notify_quiet_end"] = normalize_hhmm(defaults.get("notify_quiet_end"), "07:00")
        defaults["motion_schedule_enabled"] = bool(defaults.get("motion_schedule_enabled", False))
        defaults["motion_schedule_start"] = normalize_hhmm(defaults.get("motion_schedule_start"), "08:00")
        defaults["motion_schedule_end"] = normalize_hhmm(defaults.get("motion_schedule_end"), "22:00")
        defaults["motion_schedule_days"] = normalize_schedule_days(defaults.get("motion_schedule_days"))
        defaults["camera_aliases"] = normalize_camera_aliases(defaults.get("camera_aliases"))
        defaults["camera_profiles"] = normalize_camera_profiles(defaults.get("camera_profiles"))
        defaults["image_presets"] = normalize_image_presets(defaults.get("image_presets"))
        defaults["image_auto_enabled"] = bool(defaults.get("image_auto_enabled", False))
        defaults["image_day_start"] = normalize_hhmm(defaults.get("image_day_start"), "07:00")
        defaults["image_night_start"] = normalize_hhmm(defaults.get("image_night_start"), "19:00")
        defaults["rtsp_webrtc_port"] = max(1024, min(65535, int(defaults.get("rtsp_webrtc_port", 8555) or 8555)))
        defaults["rtsp_webrtc_candidates"] = str(defaults.get("rtsp_webrtc_candidates") or "").strip()[:400]
        from audio_manager import normalize_alsa_device_pref

        defaults["rtsp_audio_enabled"] = bool(defaults.get("rtsp_audio_enabled", False))
        defaults["rtsp_audio_device"] = normalize_alsa_device_pref(defaults.get("rtsp_audio_device"))
        defaults["record_schedule_enabled"] = bool(defaults.get("record_schedule_enabled", False))
        if defaults.get("record_schedule_mode") not in ("continuous", "motion_only"):
            defaults["record_schedule_mode"] = "motion_only"
        defaults["record_schedule_start"] = normalize_hhmm(defaults.get("record_schedule_start"), "08:00")
        defaults["record_schedule_end"] = normalize_hhmm(defaults.get("record_schedule_end"), "22:00")
        defaults["record_schedule_days"] = normalize_schedule_days(defaults.get("record_schedule_days"))
        defaults["record_segment_sec"] = max(60, min(3600, int(defaults.get("record_segment_sec", 300) or 300)))
        defaults["record_audio_enabled"] = bool(defaults.get("record_audio_enabled", False))
        defaults["record_audio_device"] = normalize_alsa_device_pref(defaults.get("record_audio_device"))
        defaults["notify_draw_boxes"] = bool(defaults.get("notify_draw_boxes", True))
        defaults["notify_attach_video"] = bool(defaults.get("notify_attach_video", True))
        defaults["notify_video_sec"] = max(3, min(10, int(defaults.get("notify_video_sec", 5) or 5)))
        defaults["auth_enabled"] = bool(defaults.get("auth_enabled", False))
        defaults["auth_password_hash"] = str(defaults.get("auth_password_hash") or "")
        if "auth_session_minutes" in loaded_dict:
            mins = normalize_auth_session_minutes(loaded_dict.get("auth_session_minutes"))
        elif "auth_session_hours" in loaded_dict:
            mins = normalize_auth_session_minutes(None, fallback_hours=loaded_dict.get("auth_session_hours", 24))
        else:
            mins = 0
        defaults["auth_session_minutes"] = mins
        defaults["auth_session_hours"] = 0 if mins == 0 else max(1, round(mins / 60))
        defaults["auth_version"] = max(1, int(defaults.get("auth_version", 1) or 1))
        return defaults

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._settings)

    def get_public_settings(self) -> dict[str, Any]:
        """Return settings safe to expose to frontend (strips password hash)."""
        with self._lock:
            out = dict(self._settings)
        out.pop("auth_password_hash", None)
        return out

    def update_settings(self, patch: dict[str, Any], allow_auth_keys: bool = False) -> dict[str, Any]:
        with self._lock:
            allowed_keys = set(self._default_settings().keys())
            for k, v in patch.items():
                if k in allowed_keys and (allow_auth_keys or k not in AUTH_INTERNAL_KEYS):
                    self._settings[k] = v

            self._settings["motion_sensitivity"] = max(1, min(100, int(self._settings.get("motion_sensitivity", 55))))
            self._settings["motion_cooldown_sec"] = max(3, min(120, int(self._settings.get("motion_cooldown_sec", 10))))
            self._settings["motion_max_clip_sec"] = max(15, min(1800, int(self._settings.get("motion_max_clip_sec", 120))))
            self._settings["motion_roi_mask"] = _normalize_roi_mask(self._settings.get("motion_roi_mask"))
            self._settings["motion_roi_polygons"] = _normalize_roi_polygons(self._settings.get("motion_roi_polygons"))
            self._settings["motion_roi_invert"] = bool(self._settings.get("motion_roi_invert", False))

            self._settings["quota_max_days"] = max(0, min(3650, int(self._settings.get("quota_max_days", 14))))
            self._settings["quota_max_gb"] = max(0.0, min(100000.0, float(self._settings.get("quota_max_gb", 10.0))))
            self._settings["ai_confidence"] = max(0.15, min(0.95, float(self._settings.get("ai_confidence", 0.45))))
            self._settings["rtsp_port"] = max(1024, min(65535, int(self._settings.get("rtsp_port", 8554))))
            raw_api_port = int(self._settings.get("rtsp_api_port", 1984))
            self._settings["rtsp_api_port"] = 0 if raw_api_port <= 0 else max(1024, min(65535, raw_api_port))

            if self._settings.get("hw_accel_mode") not in ("auto", "igpu", "dgpu", "custom", "cpu"):
                self._settings["hw_accel_mode"] = "auto"
            if self._settings.get("hw_accel_backend") not in ("auto", "vaapi", "qsv", "nvenc"):
                self._settings["hw_accel_backend"] = "auto"
            if self._settings.get("ai_filter_mode") not in ("tag_only", "filter_record"):
                self._settings["ai_filter_mode"] = "tag_only"
            from ai_detector import (
                normalize_ai_input_size,
                normalize_ai_provider,
                normalize_ai_targets,
                normalize_tripwire_line,
            )

            self._settings["ai_targets"] = normalize_ai_targets(self._settings.get("ai_targets"))
            self._settings["ai_provider"] = normalize_ai_provider(self._settings.get("ai_provider"))
            self._settings["ai_input_size"] = normalize_ai_input_size(self._settings.get("ai_input_size"), 640)
            self._settings["ai_custom_classes"] = str(self._settings.get("ai_custom_classes") or "").strip()[:1000]
            try:
                self._settings["ai_dwell_sec"] = max(0, min(300, int(float(self._settings.get("ai_dwell_sec", 0) or 0))))
            except (TypeError, ValueError):
                self._settings["ai_dwell_sec"] = 0
            self._settings["ai_tripwire_enabled"] = bool(self._settings.get("ai_tripwire_enabled", False))
            self._settings["ai_tripwire_line"] = normalize_tripwire_line(self._settings.get("ai_tripwire_line"))

            from notifier import VALID_BARK_LEVELS, normalize_hhmm, normalize_merge_window_sec, normalize_notify_events

            self._settings["notify_enabled"] = bool(self._settings.get("notify_enabled", False))
            self._settings["notify_webhook_enabled"] = bool(self._settings.get("notify_webhook_enabled", False))
            self._settings["notify_webhook_url"] = str(self._settings.get("notify_webhook_url") or "").strip()[:1000]
            self._settings["notify_webhook_token"] = str(self._settings.get("notify_webhook_token") or "").strip()[:500]
            self._settings["notify_webhook_template"] = str(self._settings.get("notify_webhook_template") or "").strip()[:4000]
            self._settings["notify_bark_enabled"] = bool(self._settings.get("notify_bark_enabled", False))
            self._settings["notify_bark_url"] = str(self._settings.get("notify_bark_url") or "").strip()[:1000]
            if self._settings.get("notify_bark_level") not in VALID_BARK_LEVELS:
                self._settings["notify_bark_level"] = "active"
            self._settings["notify_ntfy_enabled"] = bool(self._settings.get("notify_ntfy_enabled", False))
            self._settings["notify_ntfy_url"] = str(self._settings.get("notify_ntfy_url") or "").strip()[:1000]
            self._settings["notify_ntfy_token"] = str(self._settings.get("notify_ntfy_token") or "").strip()[:500]
            self._settings["briefing_enabled"] = bool(self._settings.get("briefing_enabled", False))
            self._settings["briefing_time"] = normalize_hhmm(self._settings.get("briefing_time"), "21:00")
            self._settings["briefing_only_armed"] = bool(self._settings.get("briefing_only_armed", False))
            self._settings["briefing_attach_snapshot"] = bool(self._settings.get("briefing_attach_snapshot", True))
            self._settings["briefing_llm_enabled"] = bool(self._settings.get("briefing_llm_enabled", False))
            self._settings["briefing_llm_url"] = str(self._settings.get("briefing_llm_url") or "").strip()[:1000]
            self._settings["briefing_llm_api_key"] = str(self._settings.get("briefing_llm_api_key") or "").strip()[:500]
            self._settings["briefing_llm_model"] = (
                str(self._settings.get("briefing_llm_model") or "gpt-4o-mini").strip()[:120] or "gpt-4o-mini"
            )
            from mqtt_bridge import normalize_mqtt_host, sanitize_mqtt_prefix

            self._settings["mqtt_enabled"] = bool(self._settings.get("mqtt_enabled", False))
            self._settings["mqtt_host"] = normalize_mqtt_host(self._settings.get("mqtt_host"))
            try:
                self._settings["mqtt_port"] = max(1, min(65535, int(self._settings.get("mqtt_port", 1883) or 1883)))
            except (TypeError, ValueError):
                self._settings["mqtt_port"] = 1883
            self._settings["mqtt_tls"] = bool(self._settings.get("mqtt_tls", False))
            self._settings["mqtt_username"] = str(self._settings.get("mqtt_username") or "").strip()[:128]
            self._settings["mqtt_password"] = str(self._settings.get("mqtt_password") or "")[:256]
            self._settings["mqtt_topic_prefix"] = sanitize_mqtt_prefix(self._settings.get("mqtt_topic_prefix"), "usb_camera")
            self._settings["mqtt_discovery_prefix"] = sanitize_mqtt_prefix(
                self._settings.get("mqtt_discovery_prefix"), "homeassistant"
            )
            self._settings["notify_events"] = normalize_notify_events(self._settings.get("notify_events"))
            if self._settings.get("notify_channel_mode") not in ("all", "first_success"):
                self._settings["notify_channel_mode"] = "all"
            self._settings["notify_merge_window_sec"] = normalize_merge_window_sec(
                self._settings.get("notify_merge_window_sec")
            )
            try:
                raw_min_free = float(self._settings.get("ops_alert_min_free_gb", 5.0) or 0.0)
                self._settings["ops_alert_min_free_gb"] = (
                    max(0.0, min(10000.0, round(raw_min_free, 2))) if math.isfinite(raw_min_free) else 5.0
                )
            except (TypeError, ValueError):
                self._settings["ops_alert_min_free_gb"] = 5.0
            self._settings["notify_cooldown_sec"] = max(10, min(3600, int(self._settings.get("notify_cooldown_sec", 60))))
            self._settings["notify_attach_image"] = bool(self._settings.get("notify_attach_image", True))
            self._settings["notify_draw_boxes"] = bool(self._settings.get("notify_draw_boxes", True))
            self._settings["notify_attach_video"] = bool(self._settings.get("notify_attach_video", True))
            self._settings["notify_video_sec"] = max(3, min(10, int(self._settings.get("notify_video_sec", 5) or 5)))
            self._settings["notify_quiet_enabled"] = bool(self._settings.get("notify_quiet_enabled", False))
            self._settings["notify_quiet_start"] = normalize_hhmm(self._settings.get("notify_quiet_start"), "23:00")
            self._settings["notify_quiet_end"] = normalize_hhmm(self._settings.get("notify_quiet_end"), "07:00")
            self._settings["notify_wecom_enabled"] = bool(self._settings.get("notify_wecom_enabled", False))
            self._settings["motion_schedule_enabled"] = bool(self._settings.get("motion_schedule_enabled", False))
            self._settings["motion_schedule_start"] = normalize_hhmm(self._settings.get("motion_schedule_start"), "08:00")
            self._settings["motion_schedule_end"] = normalize_hhmm(self._settings.get("motion_schedule_end"), "22:00")
            self._settings["motion_schedule_days"] = normalize_schedule_days(self._settings.get("motion_schedule_days"))
            self._settings["camera_aliases"] = normalize_camera_aliases(self._settings.get("camera_aliases"))
            if isinstance(patch.get("camera_profile_patch"), dict):
                cp_patch = patch["camera_profile_patch"]
                cp_key = str(cp_patch.get("key") or "").strip()[:160]
                cur_profiles = dict(self._settings.get("camera_profiles") or {})
                if cp_key:
                    if cp_patch.get("reset"):
                        cur_profiles.pop(cp_key, None)
                    elif isinstance(cp_patch.get("patch"), dict):
                        merged_prof = {**(cur_profiles.get(cp_key) or {}), **cp_patch["patch"]}
                        cur_profiles[cp_key] = merged_prof
                self._settings["camera_profiles"] = cur_profiles
            self._settings["camera_profiles"] = normalize_camera_profiles(self._settings.get("camera_profiles"))
            self._settings["image_presets"] = normalize_image_presets(self._settings.get("image_presets"))
            self._settings["image_auto_enabled"] = bool(self._settings.get("image_auto_enabled", False))
            self._settings["image_day_start"] = normalize_hhmm(self._settings.get("image_day_start"), "07:00")
            self._settings["image_night_start"] = normalize_hhmm(self._settings.get("image_night_start"), "19:00")
            self._settings["rtsp_webrtc_port"] = max(1024, min(65535, int(self._settings.get("rtsp_webrtc_port", 8555) or 8555)))
            self._settings["rtsp_webrtc_candidates"] = str(self._settings.get("rtsp_webrtc_candidates") or "").strip()[:400]
            from audio_manager import normalize_alsa_device_pref

            self._settings["rtsp_audio_enabled"] = bool(self._settings.get("rtsp_audio_enabled", False))
            self._settings["rtsp_audio_device"] = normalize_alsa_device_pref(self._settings.get("rtsp_audio_device"))
            self._settings["record_schedule_enabled"] = bool(self._settings.get("record_schedule_enabled", False))
            if self._settings.get("record_schedule_mode") not in ("continuous", "motion_only"):
                self._settings["record_schedule_mode"] = "motion_only"
            self._settings["record_schedule_start"] = normalize_hhmm(self._settings.get("record_schedule_start"), "08:00")
            self._settings["record_schedule_end"] = normalize_hhmm(self._settings.get("record_schedule_end"), "22:00")
            self._settings["record_schedule_days"] = normalize_schedule_days(self._settings.get("record_schedule_days"))
            self._settings["record_segment_sec"] = max(60, min(3600, int(self._settings.get("record_segment_sec", 300) or 300)))
            self._settings["record_audio_enabled"] = bool(self._settings.get("record_audio_enabled", False))
            self._settings["record_audio_device"] = normalize_alsa_device_pref(self._settings.get("record_audio_device"))
            self._settings["auth_enabled"] = bool(self._settings.get("auth_enabled", False))
            self._settings["auth_password_hash"] = str(self._settings.get("auth_password_hash") or "")
            if allow_auth_keys:
                if "auth_session_minutes" in patch:
                    self._settings["auth_session_minutes"] = normalize_auth_session_minutes(patch.get("auth_session_minutes"))
                elif "auth_session_hours" in patch:
                    self._settings["auth_session_minutes"] = normalize_auth_session_minutes(None, fallback_hours=patch.get("auth_session_hours"))
            mins = normalize_auth_session_minutes(self._settings.get("auth_session_minutes"))
            self._settings["auth_session_minutes"] = mins
            self._settings["auth_session_hours"] = 0 if mins == 0 else max(1, round(mins / 60))
            self._settings["auth_version"] = max(1, int(self._settings.get("auth_version", 1) or 1))
            self._settings["notify_wecom_webhook"] = str(self._settings.get("notify_wecom_webhook") or "").strip()
            self._settings["notify_feishu_enabled"] = bool(self._settings.get("notify_feishu_enabled", False))
            self._settings["notify_feishu_webhook"] = str(self._settings.get("notify_feishu_webhook") or "").strip()
            self._settings["notify_feishu_secret"] = str(self._settings.get("notify_feishu_secret") or "").strip()
            try:
                ret_days = int(self._settings.get("notify_history_retention_days", 7) or 7)
            except (TypeError, ValueError):
                ret_days = 7
            self._settings["notify_history_retention_days"] = max(1, min(3650, ret_days))
            self._settings["notify_feishu_app_enabled"] = bool(self._settings.get("notify_feishu_app_enabled", False))
            self._settings["notify_feishu_app_id"] = str(self._settings.get("notify_feishu_app_id") or "").strip()[:128]
            self._settings["notify_feishu_app_secret"] = str(self._settings.get("notify_feishu_app_secret") or "").strip()[:256]
            self._settings["notify_feishu_app_chat_id"] = str(self._settings.get("notify_feishu_app_chat_id") or "").strip()[:128]
            if self._settings.get("notify_feishu_app_receive_type") not in ("chat_id", "open_id"):
                self._settings["notify_feishu_app_receive_type"] = "chat_id"
            self._settings["notify_feishu_bot_enabled"] = bool(self._settings.get("notify_feishu_bot_enabled", False))
            self._settings["notify_feishu_bot_allowed_ids"] = str(self._settings.get("notify_feishu_bot_allowed_ids") or "").strip()[:1000]
            self._settings["agent_api_enabled"] = bool(self._settings.get("agent_api_enabled", False))
            self._settings["agent_api_port"] = max(1024, min(65535, int(self._settings.get("agent_api_port", 8556) or 8556)))
            bind_val = str(self._settings.get("agent_api_bind") or "0.0.0.0").strip()
            try:
                ipaddress.IPv4Address(bind_val)
                self._settings["agent_api_bind"] = bind_val
            except (ValueError, ipaddress.AddressValueError):
                self._settings["agent_api_bind"] = "0.0.0.0"
            self._settings["debug_log_enabled"] = bool(self._settings.get("debug_log_enabled", False))

            if any(k in patch for k in ("record_dir_id", "custom_record_path", "capture_dir_id", "custom_capture_path", "same_storage_dir")):
                self._index_dirty = True

            tmp = self.settings_file.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._settings, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.settings_file)
            return dict(self._settings)

    def list_storage_locations(self) -> dict[str, list[StorageLocation]]:
        captures: list[StorageLocation] = []
        records: list[StorageLocation] = []

        # 1. fnOS shared directories (config/resource data-share)
        for idx, raw in enumerate(self.share_paths):
            p = Path(raw)
            name_lower = p.name.lower()
            if name_lower == "captures":
                captures.append(
                    StorageLocation(
                        id=f"share:captures:{idx}",
                        label=f"共享目录 · 抓拍 ({raw})",
                        path=str(p),
                        source="share",
                        writable=_ensure_dir_writable(p),
                    )
                )
            elif name_lower == "records":
                records.append(
                    StorageLocation(
                        id=f"share:records:{idx}",
                        label=f"共享目录 · 录像 ({raw})",
                        path=str(p),
                        source="share",
                        writable=_ensure_dir_writable(p),
                    )
                )

        # 2. User-authorized NAS directories from App Settings
        for idx, raw in enumerate(self.accessible_paths):
            base = Path(raw)
            cap_sub = base / "usb-camera-captures"
            rec_sub = base / "usb-camera-records"
            captures.append(
                StorageLocation(
                    id=f"auth:cap:{idx}",
                    label=f"授权目录 ({cap_sub})",
                    path=str(cap_sub),
                    source="authorized",
                    writable=_ensure_dir_writable(cap_sub),
                )
            )
            records.append(
                StorageLocation(
                    id=f"auth:rec:{idx}",
                    label=f"授权目录 ({rec_sub})",
                    path=str(rec_sub),
                    source="authorized",
                    writable=_ensure_dir_writable(rec_sub),
                )
            )

        # 3. Custom paths configured by user
        settings = self.get_settings()
        custom_cap = str(settings.get("custom_capture_path") or "").strip()
        if custom_cap:
            ok, _err, cp = validate_custom_path(custom_cap)
            if ok and cp is not None:
                captures.append(
                    StorageLocation(
                        id="custom:captures",
                        label=f"自定义路径 ({cp})",
                        path=str(cp),
                        source="custom",
                        writable=_ensure_dir_writable(cp),
                    )
                )

        custom_rec = str(settings.get("custom_record_path") or "").strip()
        if custom_rec:
            ok, _err, rp = validate_custom_path(custom_rec)
            if ok and rp is not None:
                records.append(
                    StorageLocation(
                        id="custom:records",
                        label=f"自定义路径 ({rp})",
                        path=str(rp),
                        source="custom",
                        writable=_ensure_dir_writable(rp),
                    )
                )

        # 4. Internal appdata fallback
        app_cap = self.data_var / "captures"
        app_rec = self.data_var / "records"
        captures.append(
            StorageLocation(
                id="appdata:captures",
                label=f"应用默认存储 ({app_cap})",
                path=str(app_cap),
                source="appdata",
                writable=_ensure_dir_writable(app_cap),
            )
        )
        records.append(
            StorageLocation(
                id="appdata:records",
                label=f"应用默认存储 ({app_rec})",
                path=str(app_rec),
                source="appdata",
                writable=_ensure_dir_writable(app_rec),
            )
        )

        return {"captures": captures, "records": records}

    def get_active_record_dir(self) -> StorageLocation:
        locs = self.list_storage_locations()["records"]
        selected_id = self._settings.get("record_dir_id", "")
        if selected_id == "custom" or selected_id == "custom:records":
            for loc in locs:
                if loc.id == "custom:records" and loc.writable:
                    return loc
        for loc in locs:
            if loc.id == selected_id and loc.writable:
                return loc
        for loc in locs:
            if loc.writable:
                return loc
        return locs[0]

    def get_active_capture_dir(self) -> StorageLocation:
        if self._settings.get("same_storage_dir"):
            return self.get_active_record_dir()
        locs = self.list_storage_locations()["captures"]
        selected_id = self._settings.get("capture_dir_id", "")
        if selected_id == "custom" or selected_id == "custom:captures":
            for loc in locs:
                if loc.id == "custom:captures" and loc.writable:
                    return loc
        for loc in locs:
            if loc.id == selected_id and loc.writable:
                return loc
        for loc in locs:
            if loc.writable:
                return loc
        return locs[0]

    def resolve_location_by_id(self, kind: str, dir_id: str | None) -> StorageLocation:
        all_locs = self.list_storage_locations()
        primary = all_locs[kind]
        other = all_locs["records" if kind == "captures" else "captures"]
        if dir_id:
            for loc in primary:
                if loc.id == dir_id:
                    return loc
            # Support same_storage_dir where a capture lives inside a records dir_id (or vice versa)
            for loc in other:
                if loc.id == dir_id:
                    return loc
        return primary[0]

    # ---- Captures Management (Same-Dir Safe) ----

    def _is_video_thumbnail(self, entry: Path, mp4_stems: set[str]) -> bool:
        return _is_video_thumbnail_file(entry, mp4_stems)

    def _all_capture_search_locs(self) -> list[StorageLocation]:
        all_locs = self.list_storage_locations()
        combined: list[StorageLocation] = []
        seen_paths: set[str] = set()
        for loc in all_locs["captures"] + all_locs["records"]:
            real = str(Path(loc.path).resolve()) if Path(loc.path).exists() else loc.path
            if real not in seen_paths:
                seen_paths.add(real)
                combined.append(loc)
        return combined

    def list_captures(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen_files: set[str] = set()
        for loc in self._all_capture_search_locs():
            d = Path(loc.path)
            if not d.exists():
                continue
            try:
                entries = list(d.iterdir())
            except OSError:
                continue
            mp4_stems = {e.stem for e in entries if e.is_file() and e.suffix.lower() == ".mp4"}
            for entry in entries:
                if not entry.is_file():
                    continue
                if entry.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                    continue
                if self._is_video_thumbnail(entry, mp4_stems):
                    continue
                try:
                    real = str(entry.resolve())
                    if real in seen_files:
                        continue
                    seen_files.add(real)
                    st = entry.stat()
                except OSError:
                    continue
                meta = self._infer_capture_meta(loc, entry, st)
                results.append(meta)
        results.sort(key=lambda item: item["start_ts"], reverse=True)
        return results

    def _infer_capture_meta(self, loc: StorageLocation, entry: Path, st: os.stat_result) -> dict[str, Any]:
        m = CAP_META_RE.match(entry.name)
        if m:
            d_part, t_part, dev_tag = m.groups()
            dt = datetime.strptime(f"{d_part}{t_part}", "%Y%m%d%H%M%S")
            ts = dt.timestamp()
            dev_path = f"/dev/{dev_tag}" if dev_tag.startswith("video") else dev_tag
        else:
            ts = float(st.st_mtime)
            dt = datetime.fromtimestamp(ts)
            dev_path = ""
        return {
            "id": f"cap:{loc.id}:{entry.name}",
            "kind": "snapshot",
            "trigger": "snapshot",
            "tags": ["snapshot"],
            "ai_tags": [],
            "ai_confidence": 0.0,
            "name": entry.name,
            "filename": entry.name,
            "dir_id": loc.id,
            "dir_label": loc.label,
            "device": dev_path,
            "camera_name": dev_path or "抓拍图片",
            "date": dt.strftime("%Y-%m-%d"),
            "start_ts": round(ts, 3),
            "end_ts": round(ts, 3),
            "duration": 0.0,
            "size_bytes": st.st_size,
            "mtime": int(st.st_mtime),
            "time_text": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "has_thumb": True,
        }

    # ---- Recordings Index (SQLite), Directory-mtime Cache & Unified Timeline ----

    def _init_sqlite_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_file), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recordings (
                dir_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'video',
                dir_label TEXT DEFAULT '',
                device TEXT DEFAULT '',
                camera_name TEXT DEFAULT '',
                trigger TEXT DEFAULT 'manual',
                ai_tags TEXT DEFAULT '[]',
                ai_confidence REAL DEFAULT 0.0,
                tags TEXT DEFAULT '[]',
                encoder TEXT DEFAULT 'libx264',
                date TEXT DEFAULT '',
                start_ts REAL DEFAULT 0.0,
                end_ts REAL DEFAULT 0.0,
                duration REAL DEFAULT 0.0,
                size_bytes INTEGER DEFAULT 0,
                has_thumb INTEGER DEFAULT 0,
                PRIMARY KEY (dir_id, filename)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_recordings_date_ts ON recordings(date, start_ts DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_recordings_start_ts ON recordings(start_ts DESC)")
        conn.commit()
        cur = conn.execute("SELECT COUNT(*) FROM recordings")
        cnt = int(cur.fetchone()[0])
        if cnt == 0 and self.index_file.exists():
            legacy = self._load_index_raw()
            if legacy:
                self._upsert_sqlite_rows(conn, legacy)
                conn.commit()
        return conn

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_conn", None) is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None  # type: ignore[assignment]

    def _row_to_item(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            ai_tags = json.loads(row["ai_tags"] or "[]")
        except Exception:
            ai_tags = []
        try:
            tags = json.loads(row["tags"] or "[]")
        except Exception:
            tags = []
        item = {
            "id": row["id"],
            "kind": row["kind"] or "video",
            "dir_id": row["dir_id"],
            "dir_label": row["dir_label"] or "",
            "filename": row["filename"],
            "device": row["device"] or "",
            "camera_name": row["camera_name"] or "",
            "trigger": row["trigger"] or "manual",
            "ai_tags": ai_tags if isinstance(ai_tags, list) else [],
            "ai_confidence": float(row["ai_confidence"] or 0.0),
            "encoder": row["encoder"] or "libx264",
            "date": row["date"] or "",
            "start_ts": float(row["start_ts"] or 0.0),
            "end_ts": float(row["end_ts"] or 0.0),
            "duration": float(row["duration"] or 0.0),
            "size_bytes": int(row["size_bytes"] or 0),
            "has_thumb": bool(row["has_thumb"]),
        }
        item["tags"] = tags if isinstance(tags, list) and tags else self._compute_item_tags(item)
        return item

    def _upsert_sqlite_rows(self, conn: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
        params = []
        for it in items:
            d_id = str(it.get("dir_id") or "")
            fname = str(it.get("filename") or "")
            if not d_id or not fname:
                continue
            tags = it.get("tags") or self._compute_item_tags(it)
            params.append(
                (
                    d_id,
                    fname,
                    str(it.get("id") or f"{d_id}:{fname}"),
                    str(it.get("kind") or "video"),
                    str(it.get("dir_label") or ""),
                    str(it.get("device") or ""),
                    str(it.get("camera_name") or ""),
                    str(it.get("trigger") or "manual"),
                    json.dumps(list(it.get("ai_tags") or []), ensure_ascii=False),
                    float(it.get("ai_confidence") or 0.0),
                    json.dumps(list(tags), ensure_ascii=False),
                    str(it.get("encoder") or "libx264"),
                    str(it.get("date") or ""),
                    float(it.get("start_ts") or 0.0),
                    float(it.get("end_ts") or 0.0),
                    float(it.get("duration") or 0.0),
                    int(it.get("size_bytes") or 0),
                    1 if it.get("has_thumb") else 0,
                )
            )
        if params:
            conn.executemany(
                """
                INSERT OR REPLACE INTO recordings (
                    dir_id, filename, id, kind, dir_label, device, camera_name, trigger,
                    ai_tags, ai_confidence, tags, encoder, date, start_ts, end_ts, duration, size_bytes, has_thumb
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )

    def _load_index_raw(self) -> list[dict[str, Any]]:
        if not self.index_file.exists():
            return []
        try:
            with open(self.index_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        except Exception:
            pass
        return []

    def _query_sqlite_all_locked(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM recordings ORDER BY start_ts DESC").fetchall()
        return [self._row_to_item(r) for r in rows]

    def resolve_record_thumb(self, dir_id: str, video_filename: str) -> Path | None:
        if not is_safe_filename(video_filename):
            return None
        loc = self.resolve_location_by_id("records", dir_id)
        stem = Path(video_filename).stem
        hidden_thumb = Path(loc.path) / ".thumbs" / f"{stem}.jpg"
        if hidden_thumb.exists() and hidden_thumb.is_file():
            return hidden_thumb
        legacy_thumb = resolve_safe_child(loc.path, f"{stem}.jpg")
        if legacy_thumb and legacy_thumb.exists() and legacy_thumb.is_file():
            return legacy_thumb
        return None

    def resolve_capture_thumb(self, dir_id: str, capture_filename: str, ffmpeg_bin: str = "/usr/bin/ffmpeg") -> Path | None:
        if not is_safe_filename(capture_filename):
            return None
        loc = self.resolve_location_by_id("captures", dir_id)
        orig = resolve_safe_child(loc.path, capture_filename)
        if not orig or not orig.exists() or not orig.is_file():
            return None
        thumbs_dir = Path(loc.path) / ".thumbs"
        thumb = thumbs_dir / f"cap_{orig.stem}.jpg"
        if thumb.exists() and thumb.is_file() and thumb.stat().st_size > 0:
            return thumb
        if orig.stat().st_size <= 64 * 1024:
            return orig
        if scale_jpeg_file(ffmpeg_bin, orig, thumb, max_width=400):
            return thumb
        return orig

    def add_recording_entry(self, entry: dict[str, Any]) -> None:
        with self._lock:
            item = dict(entry)
            item["tags"] = self._compute_item_tags(item)
            self._upsert_sqlite_rows(self._conn, [item])
            self._conn.commit()
            self._index_dirty = True

    def delete_recording_entry(self, dir_id: str, filename: str) -> bool:
        loc = self.resolve_location_by_id("records", dir_id)
        target = resolve_safe_child(loc.path, filename)
        if not target:
            return False
        deleted = False
        try:
            if target.is_file():
                target.unlink()
                deleted = True
        except FileNotFoundError:
            deleted = False
        hidden_thumb = Path(loc.path) / ".thumbs" / f"{target.stem}.jpg"
        hidden_thumb.unlink(missing_ok=True)
        target.with_suffix(".jpg").unlink(missing_ok=True)
        with self._lock:
            self._conn.execute("DELETE FROM recordings WHERE dir_id = ? AND filename = ?", (loc.id, filename))
            self._conn.commit()
            self._index_dirty = True
        return deleted

    def delete_capture_file(self, dir_id: str, filename: str) -> bool:
        loc = self.resolve_location_by_id("captures", dir_id)
        target = resolve_safe_child(loc.path, filename)
        if not target or not target.exists() or not target.is_file():
            return False
        target.unlink()
        thumb = Path(loc.path) / ".thumbs" / f"cap_{target.stem}.jpg"
        thumb.unlink(missing_ok=True)
        return True

    def _compute_item_tags(self, item: dict[str, Any]) -> list[str]:
        tags: list[str] = []
        trig = str(item.get("trigger") or "manual")
        if trig in ("manual", "motion", "snapshot", "schedule"):
            tags.append(trig)
        elif trig == "ai":
            tags.append("motion")
        for ai_tag in item.get("ai_tags") or []:
            mapped = f"ai_{ai_tag}"
            if mapped not in tags:
                tags.append(mapped)
        return tags

    def _prune_orphan_thumbs_in_dir(self, base_dir: Path, valid_video_stems: set[str], valid_cap_stems: set[str], now: float) -> None:
        thumbs_dir = base_dir / ".thumbs"
        if not thumbs_dir.exists() or not thumbs_dir.is_dir():
            return
        try:
            for th in thumbs_dir.iterdir():
                if not th.is_file() or th.suffix.lower() not in (".jpg", ".jpeg"):
                    continue
                stem = th.stem
                if stem.startswith("cap_"):
                    orig_stem = stem[4:]
                    if orig_stem not in valid_cap_stems:
                        th.unlink(missing_ok=True)
                elif stem not in valid_video_stems:
                    try:
                        if (now - th.stat().st_mtime) > 15.0:
                            th.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def _reconcile_videos_locked(self, force: bool = False, prune_thumbs: bool = True) -> list[dict[str, Any]]:
        locs = self.list_storage_locations()["records"]
        dir_sig = tuple((loc.id, loc.path, _dir_mtime_ns(loc.path)) for loc in locs)
        now_mono = time.monotonic()
        if (
            not force
            and not self._index_dirty
            and self._last_dir_sig == dir_sig
            and (now_mono - self._last_reconcile_ts) < 300.0
        ):
            return self._query_sqlite_all_locked()

        loc_map = {loc.id: loc for loc in locs}
        existing = self._query_sqlite_all_locked()
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        seen_real: set[str] = set()
        now_wall = time.time()
        changed = False

        for item in existing:
            d_id = str(item.get("dir_id") or "")
            fname = str(item.get("filename") or "")
            loc = loc_map.get(d_id)
            if not loc:
                changed = True
                continue
            target = resolve_safe_child(loc.path, fname)
            if target and target.exists() and target.is_file() and target.stat().st_size > 0:
                real = str(target.resolve())
                if real in seen_real:
                    changed = True
                    continue
                seen_real.add(real)
                sz = target.stat().st_size
                has_thumb = self.resolve_record_thumb(d_id, fname) is not None
                tags = self._compute_item_tags(item)
                if item.get("size_bytes") != sz or item.get("has_thumb") != has_thumb or item.get("tags") != tags:
                    changed = True
                item["kind"] = "video"
                item["size_bytes"] = sz
                item["has_thumb"] = has_thumb
                item["tags"] = tags
                by_key[(d_id, fname)] = item
            else:
                changed = True

        for loc in locs:
            d = Path(loc.path)
            if not d.exists():
                continue
            valid_video_stems: set[str] = set()
            valid_cap_stems: set[str] = set()
            try:
                entries = list(d.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file():
                    continue
                suf = entry.suffix.lower()
                if suf in (".jpg", ".jpeg", ".png") and CAP_META_RE.match(entry.name):
                    valid_cap_stems.add(entry.stem)
                    continue
                if suf != ".mp4":
                    continue
                valid_video_stems.add(entry.stem)
                real = str(entry.resolve())
                if real in seen_real:
                    continue
                st = entry.stat()
                if st.st_size <= 0:
                    continue
                key = (loc.id, entry.name)
                if key in by_key:
                    continue
                seen_real.add(real)
                by_key[key] = self._infer_recording_meta(loc, entry, st)
                changed = True
            if prune_thumbs:
                self._prune_orphan_thumbs_in_dir(d, valid_video_stems, valid_cap_stems, now_wall)

        all_items = list(by_key.values())
        all_items.sort(key=lambda x: float(x.get("start_ts", 0)), reverse=True)
        if changed or not existing:
            self._conn.execute("DELETE FROM recordings")
            self._upsert_sqlite_rows(self._conn, all_items)
            self._conn.commit()
        self._index_dirty = False
        self._last_dir_sig = dir_sig
        self._last_reconcile_ts = now_mono
        return all_items

    def reconcile_and_list_recordings(
        self, date_str: str | None = None, device: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        with self._lock:
            all_items = self._reconcile_videos_locked(force=force)

        dates = sorted({str(it.get("date")) for it in all_items if it.get("date")}, reverse=True)
        filtered = all_items
        if date_str:
            filtered = [it for it in filtered if it.get("date") == date_str]
        if device:
            filtered = [it for it in filtered if it.get("device") == device]

        return {"dates": dates, "items": filtered, "total": len(filtered)}

    def list_timeline(
        self,
        date_str: str | None = None,
        device: str | None = None,
        tags: list[str] | None = None,
        limit: int = 0,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Unified timeline combining video recordings and snapshots with optional pagination."""
        with self._lock:
            videos = self._reconcile_videos_locked(force=False)
        captures = self.list_captures()
        all_items = videos + captures
        all_items.sort(key=lambda x: float(x.get("start_ts", 0)), reverse=True)

        dates = sorted({str(it.get("date")) for it in all_items if it.get("date")}, reverse=True)

        scoped = all_items
        if date_str:
            scoped = [it for it in scoped if it.get("date") == date_str]
        if device:
            scoped = [it for it in scoped if it.get("device") == device]

        counts = {
            "all": len(scoped),
            "snapshot": 0,
            "manual": 0,
            "motion": 0,
            "schedule": 0,
            "ai_person": 0,
            "ai_pet": 0,
            "ai_vehicle": 0,
            "ai_package": 0,
            "ai_custom": 0,
        }
        for it in scoped:
            item_tags = it.get("tags") or []
            for key in ("snapshot", "manual", "motion", "schedule", "ai_person", "ai_pet", "ai_vehicle", "ai_package", "ai_custom"):
                if key in item_tags:
                    counts[key] += 1

        clean_tags = [t.strip() for t in (tags or []) if t.strip() and t.strip() != "all"]
        if clean_tags:
            filtered = [it for it in scoped if any(t in (it.get("tags") or []) for t in clean_tags)]
        else:
            filtered = scoped

        total_filtered = len(filtered)
        safe_off = max(0, int(offset or 0))
        safe_lim = max(0, int(limit or 0))
        if safe_lim > 0:
            page_items = filtered[safe_off : safe_off + safe_lim]
            has_more = (safe_off + safe_lim) < total_filtered
        else:
            page_items = filtered
            has_more = False

        ruler_items = [
            {
                "id": it.get("id"),
                "kind": it.get("kind"),
                "trigger": it.get("trigger"),
                "tags": it.get("tags") or [],
                "start_ts": it.get("start_ts"),
                "end_ts": it.get("end_ts"),
                "duration": it.get("duration"),
                "filename": it.get("filename"),
                "date": it.get("date"),
            }
            for it in filtered
        ]

        return {
            "dates": dates,
            "counts": counts,
            "items": page_items,
            "ruler_items": ruler_items,
            "total": total_filtered,
            "offset": safe_off,
            "limit": safe_lim,
            "has_more": has_more,
        }

    def get_quota_stats(self, now: float | None = None) -> dict[str, Any]:
        cur_ts = time.time() if now is None else float(now)
        with self._lock:
            was_dirty = self._index_dirty
            videos = self._reconcile_videos_locked(force=False)
            target_rec = self._get_configured_record_loc_locked()
            target_path_str = str(target_rec.path)
            now_mono = time.monotonic()
            if (
                was_dirty
                or target_path_str != getattr(self, "_cached_free_path", "")
                or (now_mono - self._last_disk_free_ts) >= 30.0
            ):
                stat_target = Path(target_rec.path)
                if not stat_target.exists():
                    stat_target = stat_target.parent
                try:
                    usage = shutil.disk_usage(stat_target)
                    self._cached_free_gb = round(usage.free / (1024**3), 2)
                except OSError:
                    try:
                        usage = shutil.disk_usage(self.get_active_record_dir().path)
                        self._cached_free_gb = round(usage.free / (1024**3), 2)
                    except OSError:
                        pass
                self._cached_free_path = target_path_str
                self._last_disk_free_ts = now_mono
            free_gb = self._cached_free_gb
        total_bytes = sum(int(it.get("size_bytes", 0)) for it in videos)
        cutoff_7d = cur_ts - 7 * 86400
        recent = [it for it in videos if float(it.get("start_ts", 0)) >= cutoff_7d]
        recent_7d_bytes = sum(int(it.get("size_bytes", 0)) for it in recent)
        if recent:
            oldest_recent = min(float(it.get("start_ts", cur_ts)) for it in recent)
            span_days = max(1.0, min(7.0, (cur_ts - oldest_recent) / 86400.0))
            avg_daily_gb = round((recent_7d_bytes / (1024**3)) / span_days, 3)
        else:
            avg_daily_gb = 0.0
        est_days_left: float | None = None
        if avg_daily_gb > 0 and free_gb >= 0:
            est_days_left = round(min(3650.0, free_gb / avg_daily_gb), 1)
        return {
            "clip_count": len(videos),
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024**3), 3),
            "free_gb": free_gb,
            "recent_7d_gb": round(recent_7d_bytes / (1024**3), 3),
            "avg_daily_gb": avg_daily_gb,
            "estimated_days_left": est_days_left,
            "record_writable": bool(target_rec.writable),
            "record_path": str(target_rec.path),
        }

    def _get_configured_record_loc_locked(self) -> StorageLocation:
        locs = self.list_storage_locations()["records"]
        selected_id = str(self._settings.get("record_dir_id") or "")
        if selected_id in ("custom", "custom:records"):
            for loc in locs:
                if loc.id == "custom:records":
                    return loc
        for loc in locs:
            if loc.id == selected_id:
                return loc
        return locs[0]

    def check_storage_health(self, min_free_gb: float = 0.0, probe_write: bool = True) -> dict[str, Any]:
        """Inspect configured record directory writability (ROFS/EACCES/ENOSPC) and free disk space."""
        with self._lock:
            target_loc = self._get_configured_record_loc_locked()
        target_path = Path(target_loc.path)
        writable = True
        write_error = ""
        free_gb: float | None = None
        try:
            if not target_path.exists():
                target_path.mkdir(parents=True, exist_ok=True)
            st_rdonly = getattr(os, "ST_RDONLY", 0)
            if st_rdonly and hasattr(os, "statvfs"):
                vfs = os.statvfs(target_path)
                if getattr(vfs, "f_flag", 0) & st_rdonly:
                    writable = False
                    write_error = "文件系统已处于只读挂载状态 (ST_RDONLY)"
            if writable and probe_write:
                probe = target_path / f".ops_probe_{os.getpid()}"
                try:
                    with open(probe, "w", encoding="utf-8") as fh:
                        fh.write("ok")
                finally:
                    probe.unlink(missing_ok=True)
            elif writable and not os.access(target_path, os.W_OK | os.X_OK):
                writable = False
                write_error = "目录缺少读写权限"
        except OSError as exc:
            writable = False
            if exc.errno == errno.EROFS:
                write_error = "磁盘已变为只读文件系统 (EROFS)"
            elif exc.errno == errno.ENOSPC:
                write_error = "磁盘空间已满 (ENOSPC)"
            elif exc.errno in (errno.EACCES, errno.EPERM):
                write_error = "目录缺少写入权限 (EACCES)"
            else:
                write_error = f"写入探测失败: {exc.strerror or exc}"

        stat_path = target_path if target_path.exists() else target_path.parent
        try:
            usage = shutil.disk_usage(stat_path)
            free_gb = round(usage.free / (1024**3), 2)
        except OSError:
            free_gb = None

        threshold = max(0.0, float(min_free_gb or 0.0))
        low_space = bool(threshold > 0 and free_gb is not None and free_gb < threshold)
        return {
            "path": str(target_path),
            "label": target_loc.label,
            "writable": writable,
            "write_error": write_error,
            "free_gb": free_gb,
            "min_free_gb": threshold,
            "low_space": low_space,
        }

    def enforce_quota(
        self,
        active_filenames: set[str] | None = None,
        force: bool = False,
        override_max_days: int | None = None,
        override_max_gb: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        settings = self.get_settings()
        max_days_src = settings.get("quota_max_days", 14) if override_max_days is None else override_max_days
        try:
            if isinstance(max_days_src, bool):
                raise ValueError("bool not allowed")
            max_days = max(0, int(max_days_src))
        except (TypeError, ValueError, OverflowError):
            max_days = 0
        raw_gb = settings.get("quota_max_gb", 10.0) if override_max_gb is None else override_max_gb
        try:
            if isinstance(raw_gb, bool):
                raise ValueError("bool not allowed")
            max_gb = float(raw_gb)
            if not math.isfinite(max_gb) or max_gb < 0:
                max_gb = 0.0
        except (TypeError, ValueError, OverflowError):
            max_gb = 0.0
        if not force and not settings.get("quota_enabled", False):
            return {
                "deleted_count": 0,
                "freed_bytes": 0,
                "remaining_count": 0,
                "remaining_bytes": 0,
                "max_days": max_days,
                "max_gb": max_gb,
                "dry_run": bool(dry_run),
            }

        max_bytes = int(max_gb * (1024**3))
        protected = active_filenames or set()
        now = time.time()

        with self._lock:
            videos = self._reconcile_videos_locked(force=True, prune_thumbs=not dry_run)

        # Process oldest first (tie-break by filename for same-session indexed segments)
        oldest_first = sorted(videos, key=lambda x: (float(x.get("start_ts", 0)), str(x.get("filename") or "")))
        total_bytes = sum(int(it.get("size_bytes", 0)) for it in oldest_first)
        deleted_count = 0
        freed_bytes = 0

        for it in oldest_first:
            fname = str(it.get("filename") or "")
            if fname in protected:
                continue
            too_old = max_days > 0 and (now - float(it.get("start_ts", now))) > (max_days * 86400)
            over_size = max_bytes > 0 and total_bytes > max_bytes
            if not (too_old or over_size):
                continue
            sz = int(it.get("size_bytes", 0))
            if dry_run:
                deleted_count += 1
                freed_bytes += sz
                total_bytes = max(0, total_bytes - sz)
            elif self.delete_recording_entry(str(it.get("dir_id") or ""), fname):
                deleted_count += 1
                freed_bytes += sz
                total_bytes = max(0, total_bytes - sz)

        return {
            "deleted_count": deleted_count,
            "freed_bytes": freed_bytes,
            "remaining_count": max(0, len(oldest_first) - deleted_count),
            "remaining_bytes": total_bytes,
            "max_days": max_days,
            "max_gb": max_gb,
            "dry_run": bool(dry_run),
        }

    def _infer_recording_meta(self, loc: StorageLocation, entry: Path, st: os.stat_result) -> dict[str, Any]:
        m = VIDEO_META_RE.match(entry.name)
        if m:
            prefix, d_part, t_part, dev_tag, seq_str = m.groups()
            base_dt = datetime.strptime(f"{d_part}{t_part}", "%Y%m%d%H%M%S")
            base_ts = base_dt.timestamp()
            end_ts = max(base_ts + 1.0, float(st.st_mtime))
            if seq_str and len(seq_str) == 5 and int(seq_str) > 0:
                # Indexed continuation segment: approximate start from mtime to avoid 24h inflated duration
                seg_hint = max(60.0, float(self._settings.get("record_segment_sec", 300) or 300))
                start_ts = max(base_ts, end_ts - seg_hint)
                dt = datetime.fromtimestamp(start_ts)
            else:
                start_ts = base_ts
                dt = base_dt
            if prefix == "MD":
                trigger = "motion"
            elif prefix == "AI":
                trigger = "ai"
            elif prefix == "SCH":
                trigger = "schedule"
            else:
                trigger = "manual"
            dev_path = f"/dev/{dev_tag}" if dev_tag.startswith("video") else dev_tag
        else:
            end_ts = float(st.st_mtime)
            start_ts = max(0.0, end_ts - 10.0)
            dt = datetime.fromtimestamp(start_ts)
            lower_name = entry.name.lower()
            trigger = "schedule" if lower_name.startswith(("schedule_", "sched_")) else "manual"
            dev_path = ""

        item = {
            "id": f"{loc.id}:{entry.name}",
            "kind": "video",
            "dir_id": loc.id,
            "dir_label": loc.label,
            "filename": entry.name,
            "device": dev_path,
            "camera_name": dev_path or "本地录像",
            "trigger": trigger,
            "ai_tags": [],
            "ai_confidence": 0.0,
            "date": dt.strftime("%Y-%m-%d"),
            "start_ts": round(start_ts, 3),
            "end_ts": round(end_ts, 3),
            "duration": round(max(1.0, end_ts - start_ts), 1),
            "size_bytes": st.st_size,
            "has_thumb": self.resolve_record_thumb(loc.id, entry.name) is not None,
        }
        item["tags"] = self._compute_item_tags(item)
        return item


def scale_jpeg_file(ffmpeg_bin: str, src_path: Path, dst_path: Path, max_width: int = 400) -> bool:
    """Create a scaled JPEG thumbnail atomically via ffmpeg; returns True on success."""
    if not ffmpeg_bin or not src_path.exists():
        return False
    import subprocess

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_path.with_suffix(".tmp.jpg")
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src_path),
        "-vf",
        f"scale='min({int(max_width)},iw)':-2",
        "-q:v",
        "5",
        "-frames:v",
        "1",
        str(tmp_dst),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=5)
        if proc.returncode == 0 and tmp_dst.exists() and tmp_dst.stat().st_size > 0:
            os.replace(tmp_dst, dst_path)
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        tmp_dst.unlink(missing_ok=True)
    return False


def scale_jpeg_bytes(ffmpeg_bin: str, jpeg_bytes: bytes, dst_path: Path, max_width: int = 480) -> bool:
    """Create a scaled JPEG thumbnail from in-memory JPEG bytes via ffmpeg."""
    if not ffmpeg_bin or not jpeg_bytes:
        return False
    import subprocess

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_path.with_suffix(".tmp.jpg")
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-i",
        "pipe:0",
        "-vf",
        f"scale='min({int(max_width)},iw)':-2",
        "-q:v",
        "5",
        "-frames:v",
        "1",
        str(tmp_dst),
    ]
    try:
        proc = subprocess.run(cmd, input=jpeg_bytes, capture_output=True, timeout=4)
        if proc.returncode == 0 and tmp_dst.exists() and tmp_dst.stat().st_size > 0:
            os.replace(tmp_dst, dst_path)
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        tmp_dst.unlink(missing_ok=True)
    return False


def validate_remote_http_url(url: str) -> str:
    """Validate public HTTP(S) URL and reject private, loopback, link-local, or reserved hosts (SSRF guard)."""
    import ipaddress
    import socket
    import urllib.parse

    clean = (url or "").strip()
    if not clean:
        raise ValueError("下载地址不能为空")
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("下载地址必须以 http:// 或 https:// 开头")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("下载地址缺少主机名")
    lower_host = host.lower()
    if lower_host in ("localhost", "localhost.localdomain") or lower_host.endswith(".local"):
        raise ValueError("出于安全限制，不允许访问本机或局域网主机")

    def _check_ip(ip_text: str) -> None:
        ip_obj = ipaddress.ip_address(ip_text)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"出于安全限制，禁止下载内网或保留地址 ({ip_text})")

    try:
        _check_ip(host)
        return clean
    except ValueError as exc:
        if "禁止下载内网" in str(exc):
            raise

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析主机名 {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"无法解析主机名: {host}")
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr, tuple):
            _check_ip(str(sockaddr[0]).split("%", 1)[0])
    return clean


def safe_open_remote_url(url: str, timeout: float = 120.0):
    """Open public HTTP(S) URL while re-validating every HTTP redirect hop against SSRF rules."""
    import urllib.request

    safe_url = validate_remote_http_url(url)

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
            if next_req is not None:
                validate_remote_http_url(next_req.full_url)
            return next_req

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0"})
    return opener.open(req, timeout=timeout)
