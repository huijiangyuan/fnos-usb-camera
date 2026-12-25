"""Daily multimodal inspection briefing: multi-camera contact sheet, stats summary, and optional VLM digest."""

from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from diag_logger import log_debug_event
from notifier import (
    MAX_WECOM_IMAGE_BYTES,
    _send_safe_http,
    compress_jpeg_for_wecom,
    normalize_hhmm,
    validate_custom_notify_url,
)


def stitch_contact_sheet(
    ffmpeg_bin: str,
    frames: list[bytes],
    max_bytes: int = MAX_WECOM_IMAGE_BYTES,
) -> bytes:
    """Combine 1..4 camera JPEG frames into a single <=2MB contact-sheet JPEG."""
    valid = [f for f in (frames or []) if isinstance(f, (bytes, bytearray)) and len(f) > 0][:4]
    if not valid:
        return b""
    if len(valid) == 1:
        raw = bytes(valid[0])
        if len(raw) > max_bytes:
            return compress_jpeg_for_wecom(ffmpeg_bin, raw, max_bytes)
        return raw

    cell_vf = (
        "scale=640:360:force_original_aspect_ratio=decrease,"
        "pad=640:360:(ow-iw)/2:(oh-ih)/2:color=0x0b101b,setsar=1"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="usbcam-brief-") as tmpdir:
            tmp_path = Path(tmpdir)
            inputs: list[str] = []
            for idx, data in enumerate(valid):
                in_file = tmp_path / f"in_{idx}.jpg"
                in_file.write_bytes(bytes(data))
                inputs.extend(["-i", str(in_file)])

            n = len(valid)
            if n == 2:
                fc = (
                    f"[0:v]{cell_vf}[v0];"
                    f"[1:v]{cell_vf}[v1];"
                    "[v0][v1]hstack=inputs=2[vout]"
                )
            elif n == 3:
                inputs.extend(["-f", "lavfi", "-i", "color=c=0x0b101b:s=640x360:d=1"])
                fc = (
                    f"[0:v]{cell_vf}[v0];"
                    f"[1:v]{cell_vf}[v1];"
                    f"[2:v]{cell_vf}[v2];"
                    "[3:v]setsar=1[v3];"
                    "[v0][v1][v2][v3]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[vout]"
                )
            else:
                fc = (
                    f"[0:v]{cell_vf}[v0];"
                    f"[1:v]{cell_vf}[v1];"
                    f"[2:v]{cell_vf}[v2];"
                    f"[3:v]{cell_vf}[v3];"
                    "[v0][v1][v2][v3]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[vout]"
                )

            out_file = tmp_path / "sheet.jpg"
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *inputs,
                "-filter_complex",
                fc,
                "-map",
                "[vout]",
                "-frames:v",
                "1",
                "-q:v",
                "4",
                str(out_file),
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=12)
            if proc.returncode == 0 and out_file.exists() and out_file.stat().st_size > 0:
                sheet = out_file.read_bytes()
                if len(sheet) > max_bytes:
                    sheet = compress_jpeg_for_wecom(ffmpeg_bin, sheet, max_bytes)
                if 0 < len(sheet) <= max_bytes:
                    return sheet
    except (OSError, subprocess.TimeoutExpired) as exc:
        log_debug_event("briefing", f"contact sheet stitch fallback: {exc}")

    fallback = bytes(valid[0])
    if len(fallback) > max_bytes:
        return compress_jpeg_for_wecom(ffmpeg_bin, fallback, max_bytes)
    return fallback


def resolve_chat_completions_url(raw_url: str) -> str:
    """Accept either an OpenAI base URL (/v1 or root) or a full /chat/completions endpoint."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    clean_path = parsed.path.rstrip("/")
    if clean_path.endswith("/chat/completions"):
        return url
    if clean_path.endswith("/v1"):
        new_path = clean_path + "/chat/completions"
    elif clean_path == "":
        new_path = "/v1/chat/completions"
    else:
        return url
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ""))


def query_multimodal_summary(
    llm_url: str,
    api_key: str,
    model: str,
    stats_text: str,
    jpeg_bytes: bytes | None = None,
    timeout: float = 18.0,
) -> tuple[bool, str, str]:
    """Request a concise inspection digest from an OpenAI-compatible multimodal endpoint."""
    endpoint = resolve_chat_completions_url(llm_url)
    ok, err = validate_custom_notify_url(endpoint, "多模态模型接口", require_path=False)
    if not ok:
        return False, "", err

    clean_model = (model or "gpt-4o-mini").strip()[:120] or "gpt-4o-mini"
    hdrs: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}
    clean_key = (api_key or "").strip()
    if clean_key:
        if "\r" in clean_key or "\n" in clean_key:
            return False, "", "多模态 API Key 包含非法换行符"
        hdrs["Authorization"] = (
            clean_key if clean_key.lower().startswith(("bearer ", "basic ")) else f"Bearer {clean_key}"
        )

    user_content: Any
    if jpeg_bytes and len(jpeg_bytes) <= MAX_WECOM_IMAGE_BYTES:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        user_content = [
            {"type": "text", "text": stats_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = stats_text

    payload = {
        "model": clean_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是家庭与办公安防巡检助手。请根据提供的今日事件统计、存储健康状态与现场抓拍画面（如有），"
                    "用 2 至 3 句简明客观的中文输出巡检摘要（120 字以内，不要使用 Markdown 标题，不要虚构画面细节）。"
                ),
            },
            {"role": "user", "content": user_content},
        ],
        "max_tokens": 220,
        "temperature": 0.3,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ok_http, status, resp_txt, http_err = _send_safe_http(endpoint, "POST", body, hdrs, timeout=timeout)
    if not ok_http or not (200 <= status < 300):
        return False, "", http_err or f"多模态接口返回 HTTP {status}"

    try:
        parsed = json.loads(resp_txt or "{}")
    except json.JSONDecodeError:
        return False, "", "多模态接口返回非 JSON 响应"

    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices:
        err_obj = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err_obj, dict) and err_obj.get("message"):
            return False, "", str(err_obj["message"])[:140]
        return False, "", "多模态接口未返回有效 choices 内容"

    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    raw_content = msg.get("content") if isinstance(msg, dict) else ""
    if isinstance(raw_content, list):
        parts = [str(p.get("text") or "") for p in raw_content if isinstance(p, dict)]
        text = " ".join(parts)
    else:
        text = str(raw_content or "")
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split()).strip()
    if not cleaned:
        return False, "", "多模态接口返回内容为空"
    return True, cleaned[:260], ""


def format_briefing_lines(
    *,
    now_dt: _dt.datetime,
    cameras: list[dict[str, Any]],
    armed_count: int,
    counts: dict[str, Any],
    quota_stats: dict[str, Any],
    manual: bool = False,
) -> tuple[str, list[str], str]:
    """Format human-readable briefing title, bullet lines, and plain LLM stats context."""
    date_str = now_dt.strftime("%Y-%m-%d")
    time_str = now_dt.strftime("%Y-%m-%d %H:%M")
    title = f"每日安防巡检简报 · {date_str}"

    if cameras:
        names = "、".join(str(c.get("name") or c.get("device") or "摄像头") for c in cameras[:4])
        extra = f" 等 {len(cameras)} 台" if len(cameras) > 4 else f"（{names}）"
        arm_txt = f"后台布防 {armed_count} 台" if armed_count > 0 else "当前未开启后台布防"
        cam_line = f"{len(cameras)} 台在线{extra} · {arm_txt}"
    else:
        cam_line = "当前未检测到在线 USB 摄像头"

    total_events = int(counts.get("all", 0) or 0)
    tag_labels = (
        ("ai_person", "人形"),
        ("ai_pet", "宠物"),
        ("ai_vehicle", "车辆"),
        ("ai_package", "包裹"),
        ("ai_custom", "自定义AI"),
        ("motion", "移动侦测"),
        ("schedule", "定时录像"),
        ("manual", "手动录像"),
        ("snapshot", "手动抓拍"),
    )
    parts = [f"{label} {int(counts.get(k, 0) or 0)}" for k, label in tag_labels if int(counts.get(k, 0) or 0) > 0]
    event_line = f"共 {total_events} 条（{' / '.join(parts)}）" if parts else (
        f"共 {total_events} 条" if total_events > 0 else "今日暂无触发录像或抓拍记录"
    )

    total_gb = quota_stats.get("total_gb", 0)
    clip_cnt = quota_stats.get("clip_count", 0)
    free_gb = quota_stats.get("free_gb", "-")
    writable = quota_stats.get("record_writable", True)
    avg_daily = float(quota_stats.get("avg_daily_gb", 0) or 0)
    est_days = int(quota_stats.get("estimated_days_left", 0) or 0)
    storage_bits = [f"录像占用 {total_gb} GB ({clip_cnt} 段)", f"分区剩余 {free_gb} GB"]
    if writable is False:
        storage_bits.append("警告：当前录像目录不可写")
    elif avg_daily > 0 and est_days > 0:
        days_txt = "超过 1 年" if est_days >= 365 else f"约 {est_days} 天"
        storage_bits.append(f"预计可录 {days_txt}")
    storage_line = " · ".join(storage_bits)

    trigger_label = "手动即时触发" if manual else "定时自动巡检"
    lines = [
        f"- 巡检时间：{time_str}（{trigger_label}）",
        f"- 设备状态：{cam_line}",
        f"- 今日动态：{event_line}",
        f"- 存储健康：{storage_line}",
    ]
    plain_prompt = "\n".join(
        [
            f"巡检日期时间：{time_str}",
            f"设备状态：{cam_line}",
            f"今日动态统计：{event_line}",
            f"存储健康状态：{storage_line}",
        ]
    )
    return title, lines, plain_prompt


class BriefingStateStore:
    """Persists daily scheduled briefing trigger marker so restarts never duplicate pushes."""

    SCHEDULE_WINDOW_MIN = 20

    def __init__(self, data_var: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._state_file: Path | None = (Path(data_var) / "briefing_state.json") if data_var else None
        self._last_sent_date = ""
        self._last_sent_time = ""
        self._last_sent_ts = 0.0
        self._load()

    def _load(self) -> None:
        if not self._state_file or not self._state_file.exists():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._last_sent_date = str(raw.get("last_sent_date") or "")
                self._last_sent_time = str(raw.get("last_sent_time") or "")
                self._last_sent_ts = float(raw.get("last_sent_ts", 0.0) or 0.0)
        except Exception:
            pass

    def _save_locked(self) -> None:
        if not self._state_file:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {
                    "last_sent_date": self._last_sent_date,
                    "last_sent_time": self._last_sent_time,
                    "last_sent_ts": round(self._last_sent_ts, 3),
                },
                ensure_ascii=False,
            )
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._state_file)
        except OSError:
            pass

    def is_scheduled_due(
        self,
        settings: dict[str, Any],
        *,
        any_armed: bool,
        now_dt: _dt.datetime | None = None,
    ) -> bool:
        """Read-only check whether today's scheduled briefing is currently due and unsent."""
        if not bool(settings.get("briefing_enabled", False)):
            return False
        if bool(settings.get("briefing_only_armed", False)) and not any_armed:
            return False

        cur_dt = now_dt or _dt.datetime.now()
        target_hhmm = normalize_hhmm(settings.get("briefing_time"), "21:00")
        t_hour, t_min = (int(x) for x in target_hhmm.split(":"))
        now_min = cur_dt.hour * 60 + cur_dt.minute
        target_min = t_hour * 60 + t_min
        diff = now_min - target_min
        if diff < 0 or diff >= self.SCHEDULE_WINDOW_MIN:
            return False

        today_str = cur_dt.strftime("%Y-%m-%d")
        with self._lock:
            return not (self._last_sent_date == today_str and self._last_sent_time == target_hhmm)

    def should_run_scheduled(
        self,
        settings: dict[str, Any],
        *,
        any_armed: bool,
        now_dt: _dt.datetime | None = None,
    ) -> bool:
        """Atomically check and claim today's scheduled briefing slot if due."""
        cur_dt = now_dt or _dt.datetime.now()
        if not self.is_scheduled_due(settings, any_armed=any_armed, now_dt=cur_dt):
            return False
        target_hhmm = normalize_hhmm(settings.get("briefing_time"), "21:00")
        today_str = cur_dt.strftime("%Y-%m-%d")
        with self._lock:
            if self._last_sent_date == today_str and self._last_sent_time == target_hhmm:
                return False
            self._last_sent_date = today_str
            self._last_sent_time = target_hhmm
            self._last_sent_ts = time.time()
            self._save_locked()
            return True
