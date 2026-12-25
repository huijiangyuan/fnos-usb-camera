"""Sanitized in-memory diagnostic ring buffer and GitHub-issue debug report builder."""

from __future__ import annotations

import collections
import datetime as _dt
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

PROCESS_START_TS = time.time()
MAX_RING_EVENTS = 300

_LOCK = threading.Lock()
_EVENT_RING: collections.deque[str] = collections.deque(maxlen=MAX_RING_EVENTS)
_FFMPEG_VER_CACHE: dict[str, str] = {}
_DEBUG_ENABLED = False


def set_debug_logging_enabled(enabled: bool) -> bool:
    global _DEBUG_ENABLED
    with _LOCK:
        _DEBUG_ENABLED = bool(enabled)
        return _DEBUG_ENABLED


def is_debug_logging_enabled() -> bool:
    with _LOCK:
        return _DEBUG_ENABLED

_SENSITIVE_SETTING_KEYS = {
    "auth_password_hash",
    "notify_wecom_webhook",
    "notify_feishu_webhook",
    "notify_feishu_secret",
    "notify_feishu_app_id",
    "notify_feishu_app_secret",
    "notify_feishu_app_chat_id",
    "notify_feishu_bot_allowed_ids",
    "notify_webhook_url",
    "notify_webhook_token",
    "notify_bark_url",
    "notify_ntfy_url",
    "notify_ntfy_token",
    "briefing_llm_url",
    "briefing_llm_api_key",
    "mqtt_username",
    "mqtt_password",
    "rtsp_username",
    "rtsp_password",
}

_REDACT_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"([?&]key=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(/open-apis/bot/v2/hook/)[A-Za-z0-9_-]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"\b(usbc|fnuc)_[A-Za-z0-9_-]+\b"), r"\1_[REDACTED]"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@\"']+:)[^@\s/\"']+(@)"), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"(?i)\b(x-auth-token|x-internal-bridge-token|usbcam_session|bridge_token|app_secret|feishu_secret|rtsp_password|ticket|token)"
            r"(\s*[=:]\s*[\"']?)[^&\s\"',;}\]]+"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(
            r'(?i)("(?:[a-z0-9_]*?(?:secret|password|password_hash|webhook|webhook_url|bark_url|ntfy_url|llm_url|api_key|token|allowed_ids|chat_id))"\s*:\s*)"[^"]*"'
        ),
        r'\1"[REDACTED]"',
    ),
    (re.compile(r"\btk_[A-Za-z0-9]{12,}\b"), "tk_[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "sk-[REDACTED]"),
    (re.compile(r"(?i)(https?://(?:api\.day\.app|ntfy\.sh)/)[^\s\"'/?#]+"), r"\1[REDACTED]"),
    (re.compile(r"\b(cli|oc|ou|on)_[A-Za-z0-9]{6,}\b"), r"\1_***"),
]


def sanitize_debug_text(text: str) -> str:
    """Scrub webhooks, tokens, secrets, passwords, and Feishu IDs from diagnostic text."""
    out = str(text or "")
    if not out:
        return ""
    for pat, repl in _REDACT_REGEXES:
        out = pat.sub(repl, out)
    return out


def log_debug_event(category: str, message: str, echo_stdout: bool | None = None, force: bool = False) -> str:
    """Record a sanitized timestamped event when debug logging is enabled (or forced)."""
    if not force and not is_debug_logging_enabled():
        return ""
    cat = re.sub(r"[^A-Za-z0-9_.-]", "", str(category or "app")).upper()[:20] or "APP"
    clean_msg = sanitize_debug_text(str(message or "").replace("\r", " ").replace("\n", " ").strip())
    now_dt = _dt.datetime.now()
    ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{int(now_dt.microsecond / 1000):03d}"
    line = f"{ts_str} [{cat}] {clean_msg}"
    with _LOCK:
        _EVENT_RING.append(line)
    if echo_stdout is None:
        echo_stdout = bool(os.environ.get("SOCKET_PATH") or os.environ.get("DATA_VAR"))
    if echo_stdout:
        try:
            print(line, file=sys.stdout, flush=True)
        except Exception:
            pass
    return line


def get_recent_debug_events(limit: int = 200) -> list[str]:
    lim = max(1, min(MAX_RING_EVENTS, int(limit or 200)))
    with _LOCK:
        items = list(_EVENT_RING)
    return items[-lim:]


def clear_debug_logs(log_path: Path | str | None = None) -> dict[str, Any]:
    """Clear in-memory debug event ring and safely truncate app.log in place without unlinking its inode."""
    with _LOCK:
        cleared_events = len(_EVENT_RING)
        _EVENT_RING.clear()
    cleared_bytes = 0
    if log_path:
        p = Path(log_path)
        if p.exists() and p.is_file():
            try:
                cleared_bytes = p.stat().st_size
                with open(p, "r+b") as fh:
                    fh.truncate(0)
            except OSError:
                pass
    return {
        "ok": True,
        "cleared_events": cleared_events,
        "cleared_bytes": cleared_bytes,
    }


def clear_debug_events_for_test() -> None:
    with _LOCK:
        _EVENT_RING.clear()


def read_log_file_tail(log_path: Path | str, max_lines: int = 250, max_bytes: int = 65536) -> list[str]:
    """Read up to max_bytes from the end of app.log and return sanitized tail lines."""
    p = Path(log_path)
    if not p.exists() or not p.is_file():
        return []
    lim_lines = max(10, min(1000, int(max_lines or 250)))
    lim_bytes = max(4096, min(262144, int(max_bytes or 65536)))
    try:
        size = p.stat().st_size
        if size <= 0:
            return []
        with open(p, "rb") as fh:
            if size > lim_bytes:
                fh.seek(size - lim_bytes)
                raw = fh.read(lim_bytes)
                # Drop potentially partial first line after seek
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read(lim_bytes)
        lines = raw.decode("utf-8", errors="replace").splitlines()
        return [sanitize_debug_text(ln) for ln in lines[-lim_lines:]]
    except OSError as exc:
        return [f"[读取日志文件失败: {sanitize_debug_text(str(exc))}]"]


def _probe_ffmpeg_version(ffmpeg_bin: str) -> str:
    cached = _FFMPEG_VER_CACHE.get(ffmpeg_bin)
    if cached is not None:
        return cached
    if not ffmpeg_bin or not os.path.exists(ffmpeg_bin):
        return "not found"
    try:
        out = subprocess.check_output([ffmpeg_bin, "-version"], stderr=subprocess.STDOUT, text=True, timeout=2.5)
        first = (out.splitlines()[0] if out else "unknown").strip()[:160]
    except Exception as exc:
        first = f"probe error: {exc}"[:160]
    _FFMPEG_VER_CACHE[ffmpeg_bin] = first
    return first


def sanitize_settings_for_report(settings: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of settings with all secrets/webhooks/IDs replaced by presence indicators."""
    out: dict[str, Any] = {}
    for k in sorted(settings.keys()):
        v = settings[k]
        if k in _SENSITIVE_SETTING_KEYS or any(tok in k.lower() for tok in ("secret", "password", "webhook", "token")):
            has_val = bool(str(v or "").strip())
            out[k] = "[已配置(已脱敏)]" if has_val else "[未配置]"
        elif k == "camera_aliases" and isinstance(v, dict):
            out[k] = {str(ak): f"[别名len={len(str(av))}]" for ak, av in v.items()}
        else:
            out[k] = v
    return out


def build_diagnostic_report(ctx: Any, tail_lines: int = 250, app_version: str = "") -> dict[str, Any]:
    """Assemble a sanitized diagnostic text report suitable for attaching to GitHub Issues."""
    lim = max(20, min(800, int(tail_lines or 250)))
    now_dt = _dt.datetime.now()
    gen_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    uptime_sec = max(0, int(time.time() - PROCESS_START_TS))

    storage = ctx.storage
    streams = ctx.streams
    settings = storage.get_settings()
    safe_settings = sanitize_settings_for_report(settings)
    cam_scan = streams.get_cameras(force=False)
    cams = cam_scan.get("cameras") or []
    scan_errors = cam_scan.get("errors") or []
    runtime = streams.status_summary()
    active_enc = streams.active_encoder()
    gpus = streams.gpu_manager.get_gpus(refresh=False)
    ai_st = streams.ai_manager.get_status()
    rtsp_st = streams.rtsp_manager.get_status(settings, cams)
    notify_st = streams.notifier.get_status(settings)
    feishu_bot_st = streams.feishu_bot.get_status()
    mqtt_st = streams.mqtt_bridge.get_status(settings) if hasattr(streams, "mqtt_bridge") else {}
    agent_srv_st = ctx.agent_server.status() if getattr(ctx, "agent_server", None) else {}
    locs = storage.list_storage_locations()
    quota_st = storage.get_quota_stats()

    log_file = Path(storage.data_var) / "app.log"
    ring_events = get_recent_debug_events(limit=min(300, lim))
    file_lines = read_log_file_tail(log_file, max_lines=lim)

    ver_str = app_version or getattr(ctx.updater, "current_version", "") or "unknown"
    ff_bin = streams.ffmpeg_bin
    ff_ver = _probe_ffmpeg_version(ff_bin)
    dbg_enabled = bool(settings.get("debug_log_enabled", False))

    sections: list[str] = []
    sections.append("============================================================")
    sections.append(f"fnOS USB Camera 诊断报告 (v{ver_str})")
    sections.append(
        f"生成时间: {gen_at} | 进程 PID: {os.getpid()} | 运行时长: {uptime_sec}s | "
        f"详细调试记录: {'已开启' if dbg_enabled else '未开启（仅实时硬件快照与基础日志）'}"
    )
    sections.append("说明: 所有密码、Token、Webhook、AppSecret 与会话 ID 均已自动脱敏")
    sections.append("============================================================")

    sections.append("\n[1. 系统与运行环境]")
    sections.append(f"- OS / 内核: {platform.platform()} ({platform.machine()})")
    sections.append(f"- Python: {sys.version.split()[0]} ({sys.executable})")
    sections.append(f"- FFmpeg: {ff_bin} (exists={os.path.exists(ff_bin)}) | {ff_ver}")
    sections.append(f"- 当前编码器: {json.dumps(active_enc, ensure_ascii=False)}")
    sections.append(f"- GPU 列表: {json.dumps(gpus, ensure_ascii=False)}")
    sections.append(f"- Agent 独立监听: {json.dumps(agent_srv_st, ensure_ascii=False)}")

    sections.append("\n[2. 摄像头硬件能力、云台 (PTZ) 与音频探测]")
    from v4l2_probe import discover_alsa_capture_devices, get_ptz_status, probe_v4l2_node_diagnostics

    raw_nodes = list(cam_scan.get("raw_nodes") or [])
    sections.append(
        f"- 发现节点: {raw_nodes} | 可用视频采集设备: {len(cams)} | 探测报错: {json.dumps(scan_errors, ensure_ascii=False)}"
    )
    node_diags = probe_v4l2_node_diagnostics(raw_nodes)
    for nd in node_diags:
        sections.append(f"  * 物理节点拓扑: {json.dumps(nd, ensure_ascii=False)}")

    for idx, c in enumerate(cams):
        dev_path = str(c.get("device") or "")
        eff_pref = streams._resolve_preferred_profile(c) if hasattr(streams, "_resolve_preferred_profile") else {}
        sections.append(
            f"  * Cam#{idx} 概览: device={dev_path} | id={c.get('id')} | raw_name={c.get('raw_name') or c.get('name')} | "
            f"driver={c.get('driver')} | bus_info={c.get('bus_info')} | is_usb={c.get('is_usb')}"
        )
        sections.append(
            f"    规格选择: 系统推荐={json.dumps(c.get('recommended') or {}, ensure_ascii=False)} | "
            f"当前偏好生效={json.dumps(eff_pref, ensure_ascii=False)}"
        )
        fmts = c.get("formats") or []
        sections.append(f"    编码格式与全量分辨率/帧率 ({len(fmts)} 种格式):")
        for f in fmts:
            res_list = f.get("resolutions") or []
            res_txt = ", ".join(f"{r.get('width')}x{r.get('height')}@{r.get('fps')}" for r in res_list)
            sections.append(
                f"      - [{f.get('fourcc') or '-'} -> {f.get('ffmpeg_format')} | {f.get('description') or '-'}] "
                f"(共 {len(res_list)} 档): {res_txt or '无'}"
            )
        live_ptz = None
        if dev_path and os.path.exists(dev_path):
            try:
                live_ptz = get_ptz_status(dev_path)
            except Exception as exc:
                live_ptz = {**(c.get("ptz") or {}), "live_query_error": str(exc)}
        ptz_info = live_ptz if live_ptz is not None else (c.get("ptz") or {"supported": False})
        sections.append(f"    UVC 云台 (PTZ) 能力与轴参数: {json.dumps(ptz_info, ensure_ascii=False)}")

    alsa_devs = discover_alsa_capture_devices()
    sections.append(f"- ALSA 音频采集设备 (麦克风, 共 {len(alsa_devs)} 个): {json.dumps(alsa_devs, ensure_ascii=False)}")

    sections.append(f"- 活跃 FFmpeg 采集会话数: {runtime.get('active_ffmpeg_count', 0)}")
    for s in runtime.get("sessions") or []:
        s_clean = {
            k: s.get(k)
            for k in (
                "device",
                "camera_id",
                "running",
                "pid",
                "viewers",
                "format",
                "width",
                "height",
                "fps",
                "current_fps",
                "encoder",
                "manual_recording",
                "motion_enabled",
                "motion_background_armed",
                "ai_enabled",
                "recording",
                "last_error",
            )
        }
        sections.append(f"  * Session: {sanitize_debug_text(json.dumps(s_clean, ensure_ascii=False))}")

    sections.append("\n[3. 扩展模块与存储状态]")
    ai_summary = {k: ai_st.get(k) for k in ("installed", "runtime_ready", "model_ready", "ready", "installing", "model_size_mb", "last_error")}
    sections.append(f"- AI 引擎: {sanitize_debug_text(json.dumps(ai_summary, ensure_ascii=False))}")
    if ai_st.get("install_log"):
        sections.append(f"  AI 安装日志尾部: {sanitize_debug_text(json.dumps((ai_st.get('install_log') or [])[-10:], ensure_ascii=False))}")

    rtsp_summary = {k: rtsp_st.get(k) for k in ("installed", "enabled", "running", "installing", "port", "webrtc_port", "audio_device", "last_error", "install_error")}
    sections.append(f"- go2rtc / RTSP: {sanitize_debug_text(json.dumps(rtsp_summary, ensure_ascii=False))}")

    bot_summary = {k: feishu_bot_st.get(k) for k in ("enabled", "configured", "running", "connected", "reconnect_count", "last_error")}
    sections.append(f"- 飞书长连接机器人: {sanitize_debug_text(json.dumps(bot_summary, ensure_ascii=False))}")

    if mqtt_st:
        mqtt_summary = {
            k: mqtt_st.get(k)
            for k in ("enabled", "configured", "connected", "tls", "entities_registered", "published_count", "received_cmd_count", "last_error")
        }
        sections.append(f"- Home Assistant MQTT: {sanitize_debug_text(json.dumps(mqtt_summary, ensure_ascii=False))}")

    loc_summary = {
        "active_record": {"id": storage.get_active_record_dir().id, "source": storage.get_active_record_dir().source, "writable": storage.get_active_record_dir().writable},
        "active_capture": {"id": storage.get_active_capture_dir().id, "source": storage.get_active_capture_dir().source, "writable": storage.get_active_capture_dir().writable},
        "record_candidates": [{"id": l.id, "source": l.source, "writable": l.writable} for l in locs.get("records") or []],
        "quota_stats": quota_st,
    }
    sections.append(f"- 存储与配额: {sanitize_debug_text(json.dumps(loc_summary, ensure_ascii=False))}")

    sections.append("\n[4. 脱敏配置摘要]")
    sections.append(sanitize_debug_text(json.dumps(safe_settings, ensure_ascii=False, indent=2)))

    sections.append("\n[5. 最近推送状态与记录 (最多 15 条)]")
    notify_meta = {
        k: notify_st.get(k)
        for k in (
            "enabled",
            "channel_mode",
            "wecom_configured",
            "feishu_configured",
            "feishu_app_configured",
            "webhook_configured",
            "bark_configured",
            "ntfy_configured",
            "quiet_active",
            "sent_count",
            "failed_count",
        )
    }
    sections.append(f"- 推送概览: {json.dumps(notify_meta, ensure_ascii=False)}")
    hist = streams.notifier.query_history(offset=0, limit=15).get("items") or []
    if not hist:
        sections.append("  (暂无推送记录)")
    for h in hist:
        sections.append(
            sanitize_debug_text(
                f"  * [{h.get('time_str')}] {h.get('channel_label')} | {h.get('event_label')} | "
                f"ok={h.get('ok')} img={h.get('image_sent')} vid={h.get('video_sent')} | {h.get('message')}"
            )
        )

    sections.append(f"\n[6. 进程内诊断事件缓冲 ({len(ring_events)} 条)]")
    if ring_events:
        sections.extend(ring_events)
    else:
        sections.append("  (暂无进程内诊断事件)")

    sections.append(f"\n[7. 服务端 app.log 尾部 (最多 {lim} 行)]")
    if file_lines:
        sections.extend(file_lines)
    else:
        sections.append("  (app.log 暂无内容或未在守护进程模式运行)")

    report_text = sanitize_debug_text("\n".join(sections) + "\n")
    return {
        "ok": True,
        "generated_at": gen_at,
        "filename": f"fnos-usb-camera-debug-{now_dt.strftime('%Y%m%d_%H%M%S')}.log",
        "debug_log_enabled": dbg_enabled,
        "event_count": len(ring_events),
        "log_line_count": len(file_lines),
        "report": report_text,
    }
