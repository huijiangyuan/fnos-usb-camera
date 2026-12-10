"""Storage management, custom/same-dir compatibility, unified timeline, and circular quota cleanup."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VIDEO_META_RE = re.compile(
    r"^(REC|MD|AI)_(\d{8})_(\d{6})_([A-Za-z0-9_-]+)(?:_\d+)?\.mp4$"
)
VIDEO_THUMB_RE = re.compile(
    r"^(REC|MD|AI)_(\d{8})_(\d{6})_([A-Za-z0-9_-]+)(?:_\d+)?\.(?:jpg|jpeg)$",
    re.IGNORECASE,
)
CAP_META_RE = re.compile(
    r"^CAP_(\d{8})_(\d{6})_([A-Za-z0-9_-]+)(?:_\d+)?\.(?:jpg|jpeg|png)$",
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


def _ensure_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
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
    writable = _ensure_dir_writable(p)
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


def is_in_motion_schedule(settings: dict[str, Any], now_dt: datetime | None = None) -> bool:
    """Check whether motion/background arming is currently active under schedule rules."""
    if not bool(settings.get("motion_schedule_enabled", False)):
        return True
    days = normalize_schedule_days(settings.get("motion_schedule_days"))
    if not days:
        return False

    from notifier import normalize_hhmm

    start_s = normalize_hhmm(settings.get("motion_schedule_start"), "08:00")
    end_s = normalize_hhmm(settings.get("motion_schedule_end"), "22:00")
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
        self._lock = threading.RLock()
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
            # AI Person / Pet Detection V2
            "ai_enabled": False,
            "ai_targets": ["person", "pet"],
            "ai_confidence": 0.45,
            "ai_filter_mode": "tag_only",  # tag_only | filter_record
            "ai_overlay_enabled": True,
            "ai_model_url": "",
            # USB-to-RTSP / WebRTC (go2rtc) V2
            "rtsp_enabled": False,
            "rtsp_port": 8554,
            "rtsp_api_port": 1984,
            "rtsp_download_url": "",
            "rtsp_path_prefix": "usbcam",
            "rtsp_auth_enabled": False,
            "rtsp_username": "admin",
            "rtsp_password": "",
            # Camera preferences
            "preferred_device": "",
            "preferred_format": "",
            "preferred_width": 1280,
            "preferred_height": 720,
            "preferred_fps": 30,
            # Active Alert Push V3
            "notify_enabled": False,
            "notify_events": ["ai_person", "ai_pet", "motion"],
            "notify_cooldown_sec": 60,
            "notify_attach_image": True,
            "notify_quiet_enabled": False,
            "notify_quiet_start": "23:00",
            "notify_quiet_end": "07:00",
            "notify_wecom_enabled": False,
            "notify_wecom_webhook": "",
            "notify_feishu_enabled": False,
            "notify_feishu_webhook": "",
            "notify_feishu_secret": "",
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
        from notifier import normalize_hhmm, normalize_notify_events

        defaults["notify_events"] = normalize_notify_events(defaults.get("notify_events"))
        defaults["notify_quiet_start"] = normalize_hhmm(defaults.get("notify_quiet_start"), "23:00")
        defaults["notify_quiet_end"] = normalize_hhmm(defaults.get("notify_quiet_end"), "07:00")
        defaults["motion_schedule_enabled"] = bool(defaults.get("motion_schedule_enabled", False))
        defaults["motion_schedule_start"] = normalize_hhmm(defaults.get("motion_schedule_start"), "08:00")
        defaults["motion_schedule_end"] = normalize_hhmm(defaults.get("motion_schedule_end"), "22:00")
        defaults["motion_schedule_days"] = normalize_schedule_days(defaults.get("motion_schedule_days"))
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
            if not isinstance(self._settings.get("ai_targets"), list):
                self._settings["ai_targets"] = ["person", "pet"]

            from notifier import normalize_hhmm, normalize_notify_events

            self._settings["notify_enabled"] = bool(self._settings.get("notify_enabled", False))
            self._settings["notify_events"] = normalize_notify_events(self._settings.get("notify_events"))
            self._settings["notify_cooldown_sec"] = max(10, min(3600, int(self._settings.get("notify_cooldown_sec", 60))))
            self._settings["notify_attach_image"] = bool(self._settings.get("notify_attach_image", True))
            self._settings["notify_quiet_enabled"] = bool(self._settings.get("notify_quiet_enabled", False))
            self._settings["notify_quiet_start"] = normalize_hhmm(self._settings.get("notify_quiet_start"), "23:00")
            self._settings["notify_quiet_end"] = normalize_hhmm(self._settings.get("notify_quiet_end"), "07:00")
            self._settings["notify_wecom_enabled"] = bool(self._settings.get("notify_wecom_enabled", False))
            self._settings["motion_schedule_enabled"] = bool(self._settings.get("motion_schedule_enabled", False))
            self._settings["motion_schedule_start"] = normalize_hhmm(self._settings.get("motion_schedule_start"), "08:00")
            self._settings["motion_schedule_end"] = normalize_hhmm(self._settings.get("motion_schedule_end"), "22:00")
            self._settings["motion_schedule_days"] = normalize_schedule_days(self._settings.get("motion_schedule_days"))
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
        if entry.name.startswith("."):
            return True
        if VIDEO_THUMB_RE.match(entry.name):
            return True
        if entry.stem in mp4_stems:
            return True
        return False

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

    # ---- Recordings Index & Unified Timeline ----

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

    def _save_index_raw(self, items: list[dict[str, Any]]) -> None:
        tmp = self.index_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.index_file)

    def resolve_record_thumb(self, dir_id: str, video_filename: str) -> Path | None:
        if not is_safe_filename(video_filename):
            return None
        loc = self.resolve_location_by_id("records", dir_id)
        stem = Path(video_filename).stem
        # Prefer hidden .thumbs/ dir (V2)
        hidden_thumb = Path(loc.path) / ".thumbs" / f"{stem}.jpg"
        if hidden_thumb.exists() and hidden_thumb.is_file():
            return hidden_thumb
        # Fallback to legacy V1 sibling .jpg
        legacy_thumb = resolve_safe_child(loc.path, f"{stem}.jpg")
        if legacy_thumb and legacy_thumb.exists() and legacy_thumb.is_file():
            return legacy_thumb
        return None

    def add_recording_entry(self, entry: dict[str, Any]) -> None:
        with self._lock:
            items = self._load_index_raw()
            items = [
                it
                for it in items
                if not (it.get("dir_id") == entry.get("dir_id") and it.get("filename") == entry.get("filename"))
            ]
            items.append(entry)
            items.sort(key=lambda x: float(x.get("start_ts", 0)), reverse=True)
            self._save_index_raw(items[:3000])

    def delete_recording_entry(self, dir_id: str, filename: str) -> bool:
        loc = self.resolve_location_by_id("records", dir_id)
        target = resolve_safe_child(loc.path, filename)
        if not target:
            return False
        deleted = False
        if target.exists() and target.is_file():
            target.unlink()
            deleted = True
        # Clean both V2 .thumbs/ and V1 sibling thumb
        hidden_thumb = Path(loc.path) / ".thumbs" / f"{target.stem}.jpg"
        hidden_thumb.unlink(missing_ok=True)
        target.with_suffix(".jpg").unlink(missing_ok=True)
        with self._lock:
            items = self._load_index_raw()
            new_items = [
                it for it in items if not (it.get("dir_id") == loc.id and it.get("filename") == filename)
            ]
            if len(new_items) != len(items):
                self._save_index_raw(new_items)
        return deleted

    def delete_capture_file(self, dir_id: str, filename: str) -> bool:
        loc = self.resolve_location_by_id("captures", dir_id)
        target = resolve_safe_child(loc.path, filename)
        if not target or not target.exists() or not target.is_file():
            return False
        target.unlink()
        return True

    def _compute_item_tags(self, item: dict[str, Any]) -> list[str]:
        tags: list[str] = []
        trig = str(item.get("trigger") or "manual")
        if trig in ("manual", "motion", "snapshot"):
            tags.append(trig)
        elif trig == "ai":
            tags.append("motion")
        for ai_tag in item.get("ai_tags") or []:
            mapped = f"ai_{ai_tag}"
            if mapped not in tags:
                tags.append(mapped)
        return tags

    def _reconcile_videos_locked(self) -> list[dict[str, Any]]:
        locs = self.list_storage_locations()["records"]
        loc_map = {loc.id: loc for loc in locs}
        existing = self._load_index_raw()
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        seen_real: set[str] = set()

        for item in existing:
            d_id = str(item.get("dir_id") or "")
            fname = str(item.get("filename") or "")
            loc = loc_map.get(d_id)
            if not loc:
                continue
            target = resolve_safe_child(loc.path, fname)
            if target and target.exists() and target.is_file() and target.stat().st_size > 0:
                real = str(target.resolve())
                if real in seen_real:
                    continue
                seen_real.add(real)
                item["kind"] = "video"
                item["size_bytes"] = target.stat().st_size
                item["has_thumb"] = self.resolve_record_thumb(d_id, fname) is not None
                item["tags"] = self._compute_item_tags(item)
                by_key[(d_id, fname)] = item

        for loc in locs:
            d = Path(loc.path)
            if not d.exists():
                continue
            try:
                for entry in d.iterdir():
                    if not entry.is_file() or entry.suffix.lower() != ".mp4":
                        continue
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
            except OSError:
                continue

        all_items = list(by_key.values())
        all_items.sort(key=lambda x: float(x.get("start_ts", 0)), reverse=True)
        self._save_index_raw(all_items[:3000])
        return all_items

    def reconcile_and_list_recordings(
        self, date_str: str | None = None, device: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            all_items = self._reconcile_videos_locked()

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
    ) -> dict[str, Any]:
        """Unified timeline combining video recordings (manual/motion/AI) and snapshots with tag counts."""
        with self._lock:
            videos = self._reconcile_videos_locked()
        captures = self.list_captures()
        all_items = videos + captures
        all_items.sort(key=lambda x: float(x.get("start_ts", 0)), reverse=True)

        dates = sorted({str(it.get("date")) for it in all_items if it.get("date")}, reverse=True)

        # Base filter by date & device before counting tags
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
            "ai_person": 0,
            "ai_pet": 0,
        }
        for it in scoped:
            item_tags = it.get("tags") or []
            for key in ("snapshot", "manual", "motion", "ai_person", "ai_pet"):
                if key in item_tags:
                    counts[key] += 1

        clean_tags = [t.strip() for t in (tags or []) if t.strip() and t.strip() != "all"]
        if clean_tags:
            filtered = [it for it in scoped if any(t in (it.get("tags") or []) for t in clean_tags)]
        else:
            filtered = scoped

        return {
            "dates": dates,
            "counts": counts,
            "items": filtered,
            "total": len(filtered),
        }

    def get_quota_stats(self) -> dict[str, Any]:
        with self._lock:
            videos = self._reconcile_videos_locked()
        total_bytes = sum(int(it.get("size_bytes", 0)) for it in videos)
        active_rec = self.get_active_record_dir()
        free_gb = 0.0
        try:
            usage = shutil.disk_usage(active_rec.path)
            free_gb = round(usage.free / (1024**3), 2)
        except OSError:
            pass
        return {
            "clip_count": len(videos),
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024**3), 3),
            "free_gb": free_gb,
        }

    def enforce_quota(self, active_filenames: set[str] | None = None, force: bool = False) -> dict[str, Any]:
        settings = self.get_settings()
        if not force and not settings.get("quota_enabled", False):
            return {"deleted_count": 0, "freed_bytes": 0}

        max_days = int(settings.get("quota_max_days", 14))
        max_bytes = int(float(settings.get("quota_max_gb", 10.0)) * (1024**3))
        protected = active_filenames or set()
        now = time.time()

        with self._lock:
            videos = self._reconcile_videos_locked()

        # Process oldest first
        oldest_first = sorted(videos, key=lambda x: float(x.get("start_ts", 0)))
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
            if self.delete_recording_entry(str(it.get("dir_id") or ""), fname):
                deleted_count += 1
                freed_bytes += sz
                total_bytes = max(0, total_bytes - sz)

        return {"deleted_count": deleted_count, "freed_bytes": freed_bytes}

    def _infer_recording_meta(self, loc: StorageLocation, entry: Path, st: os.stat_result) -> dict[str, Any]:
        m = VIDEO_META_RE.match(entry.name)
        if m:
            prefix, d_part, t_part, dev_tag = m.groups()
            dt = datetime.strptime(f"{d_part}{t_part}", "%Y%m%d%H%M%S")
            start_ts = dt.timestamp()
            end_ts = max(start_ts + 1.0, float(st.st_mtime))
            if prefix == "MD":
                trigger = "motion"
            elif prefix == "AI":
                trigger = "ai"
            else:
                trigger = "manual"
            dev_path = f"/dev/{dev_tag}" if dev_tag.startswith("video") else dev_tag
        else:
            end_ts = float(st.st_mtime)
            start_ts = max(0.0, end_ts - 10.0)
            dt = datetime.fromtimestamp(start_ts)
            trigger = "manual"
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
