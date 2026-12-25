"""Active alert notifications for WeCom (企业微信) and Feishu (飞书) webhook bots."""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import datetime as _dt
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from diag_logger import log_debug_event

MAX_WECOM_IMAGE_BYTES = 2 * 1024 * 1024
MAX_WECOM_VIDEO_BYTES = 18 * 1024 * 1024
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
AI_NOTIFY_EVENTS = (
    "ai_person",
    "ai_pet",
    "ai_vehicle",
    "ai_package",
    "ai_custom",
)
VALID_NOTIFY_EVENTS = (
    *AI_NOTIFY_EVENTS,
    "motion",
    "ops_camera_offline",
    "ops_storage_low",
    "ops_storage_readonly",
)
VALID_CHANNEL_MODES = ("all", "first_success")
DEFAULT_MERGE_WINDOW_SEC = 5
MAX_MERGE_WINDOW_SEC = 15
MERGE_WINDOW_SEC = float(DEFAULT_MERGE_WINDOW_SEC)

EVENT_LABELS = {
    "ai_person": "AI 检测到人形",
    "ai_pet": "AI 检测到宠物",
    "ai_vehicle": "AI 检测到车辆",
    "ai_package": "AI 检测到包裹/箱包",
    "ai_custom": "AI 检测到自定义目标",
    "motion": "触发移动侦测",
    "ops_camera_offline": "摄像头掉线重连失败",
    "ops_storage_low": "存储空间低于阈值",
    "ops_storage_readonly": "磁盘只读或不可写",
    "schedule": "定时录像",
    "briefing": "每日定时巡检简报",
    "test": "推送通道测试",
}

CHANNEL_LABELS = {
    "wecom": "企业微信",
    "feishu": "飞书",
    "feishu_app": "飞书自建应用",
    "webhook": "自定义 Webhook",
    "bark": "Bark 推送",
    "ntfy": "Ntfy 推送",
}
VALID_BARK_LEVELS = ("active", "timeSensitive", "passive")


def normalize_hhmm(raw: Any, fallback: str) -> str:
    """Validate HH:MM time string and return fallback if invalid."""
    val = str(raw or "").strip()
    if HHMM_RE.match(val):
        return val
    return fallback


def normalize_notify_events(raw: Any) -> list[str]:
    """Normalize enabled alert event list against supported V3 event kinds."""
    if not isinstance(raw, list):
        return list(VALID_NOTIFY_EVENTS)
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s in VALID_NOTIFY_EVENTS and s not in out:
            out.append(s)
    return out


def normalize_merge_window_sec(raw: Any, fallback: int = DEFAULT_MERGE_WINDOW_SEC) -> int:
    """Normalize motion-to-AI merge wait window in seconds (0 disables waiting)."""
    if raw is None or raw == "":
        return max(0, min(MAX_MERGE_WINDOW_SEC, int(fallback)))
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        val = int(fallback)
    return max(0, min(MAX_MERGE_WINDOW_SEC, val))


def validate_wecom_url(url: str) -> tuple[bool, str]:
    """Verify WeCom group bot webhook URL format without logging the key."""
    raw = (url or "").strip()
    if not raw:
        return False, "请填写企业微信机器人 Webhook 地址"
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False, "企业微信 Webhook 地址格式无效"
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "qyapi.weixin.qq.com":
        return False, "企业微信 Webhook 必须为 https://qyapi.weixin.qq.com/..."
    if parsed.path != "/cgi-bin/webhook/send":
        return False, "企业微信 Webhook 路径必须为 /cgi-bin/webhook/send"
    qs = urllib.parse.parse_qs(parsed.query)
    if not any(v.strip() for v in qs.get("key", [])):
        return False, "企业微信 Webhook 缺少有效的 key 参数"
    return True, ""


def validate_feishu_url(url: str) -> tuple[bool, str]:
    """Verify Feishu/Lark bot v2 webhook URL format without logging the hook token."""
    raw = (url or "").strip()
    if not raw:
        return False, "请填写飞书机器人 Webhook 地址"
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False, "飞书 Webhook 地址格式无效"
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() not in ("open.feishu.cn", "open.larksuite.com"):
        return False, "飞书 Webhook 必须为 https://open.feishu.cn/... 或 https://open.larksuite.com/..."
    prefix = "/open-apis/bot/v2/hook/"
    if not parsed.path.startswith(prefix) or not parsed.path[len(prefix) :].strip("/"):
        return False, "飞书 Webhook 缺少有效的机器人 hook 标识"
    return True, ""


def _is_forbidden_notify_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    eff = getattr(addr, "ipv4_mapped", None) or addr
    if isinstance(eff, ipaddress.IPv4Address) and eff in ipaddress.IPv4Network("0.0.0.0/8"):
        return True
    return bool(eff.is_loopback or eff.is_link_local or eff.is_unspecified or eff.is_multicast)


def validate_custom_notify_url(
    url: str,
    label: str = "Webhook",
    require_path: bool = False,
) -> tuple[bool, str]:
    """Validate HTTP(S) push URL while blocking loopback/link-local/metadata SSRF."""
    raw = (url or "").strip()
    if not raw:
        return False, f"请填写 {label} 地址"
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False, f"{label} 地址包含非法控制字符"
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return False, f"{label} 地址格式无效"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"{label} 地址必须以 http:// 或 https:// 开头"
    if parsed.username or parsed.password:
        return False, f"{label} 地址不支持在 URL 中内嵌账号密码，请改用认证令牌字段"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, f"{label} 地址缺少主机名"
    if host == "localhost" or host.endswith(".localhost"):
        return False, f"禁止将 {label} 指向本机回环地址"
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        if _is_forbidden_notify_ip(host):
            return False, f"禁止将 {label} 指向本机回环或链路本地元数据地址"
    except ValueError:
        pass
    if port is not None and not (1 <= port <= 65535):
        return False, f"{label} 端口超出有效范围"
    if require_path and not (parsed.path or "").strip("/"):
        return False, f"{label} 地址缺少设备 Key 或 Topic 路径（例如 /your_topic）"
    return True, ""


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, pinned_ip: str, port: int, timeout: float) -> None:
        super().__init__(pinned_ip, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, pinned_ip: str, sni_host: str, port: int, timeout: float) -> None:
        super().__init__(sni_host, port=port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip
        self._sni_host = sni_host

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self._sni_host)


def _send_safe_http(
    url: str,
    method: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float = 10.0,
) -> tuple[bool, int, str, str]:
    """Send HTTP(S) request pinned to a validated non-loopback IP (prevents DNS rebinding & redirects)."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip()
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return False, 0, "", f"解析 {host} 失败: {exc}"
    valid_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]) if sockaddr else ""
        if not ip_str:
            continue
        if _is_forbidden_notify_ip(ip_str):
            return False, 0, "", f"目标主机 {host} 解析到受限的回环或链路本地地址"
        clean_ip = ip_str.split("%", 1)[0]
        if clean_ip not in valid_ips:
            valid_ips.append(clean_ip)
    if not valid_ips:
        return False, 0, "", f"解析 {host} 未返回可用地址"

    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    host_fmt = f"[{host}]" if (":" in host and not host.startswith("[")) else host
    default_port = 443 if scheme == "https" else 80
    host_hdr = host_fmt if port == default_port else f"{host_fmt}:{port}"
    req_headers = {
        "User-Agent": "fnos-usb-camera/2.5",
        "Connection": "close",
        **headers,
        "Host": host_hdr,
    }
    if body is not None and not any(k.lower() == "content-length" for k in req_headers):
        req_headers["Content-Length"] = str(len(body))

    last_exc: Exception | None = None
    for pinned_ip in valid_ips[:3]:
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = _PinnedHTTPSConnection(pinned_ip, host, port, timeout=timeout)
            else:
                conn = _PinnedHTTPConnection(pinned_ip, port, timeout=timeout)
            conn.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
            for hk, hv in req_headers.items():
                conn.putheader(hk, hv)
            conn.endheaders(body)
            resp = conn.getresponse()
            status = int(resp.status)
            if 300 <= status < 400:
                return False, status, "", f"请求 {host} 失败 (HTTP {status}): 禁止重定向跳转"
            if 200 <= status < 300:
                raw_txt = resp.read(65536).decode("utf-8", errors="replace")
                return True, status, raw_txt, ""
            err_body = resp.read(512).decode("utf-8", errors="replace").strip()[:180]
            return False, status, err_body, f"请求 {host} 失败 (HTTP {status}): {err_body or resp.reason}"
        except ssl.SSLError as exc:
            return False, 0, "", f"连接 {host} TLS 校验失败: {exc}"
        except (OSError, http.client.HTTPException) as exc:
            last_exc = exc
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    return False, 0, "", f"连接 {host} 失败: {last_exc or '网络不可达'}"


def is_in_quiet_hours(settings: dict[str, Any], now_dt: _dt.datetime | None = None) -> bool:
    """Check whether current local time falls inside the configured quiet window."""
    if not bool(settings.get("notify_quiet_enabled", False)):
        return False
    start_str = normalize_hhmm(settings.get("notify_quiet_start"), "23:00")
    end_str = normalize_hhmm(settings.get("notify_quiet_end"), "07:00")
    sm = int(start_str[:2]) * 60 + int(start_str[3:])
    em = int(end_str[:2]) * 60 + int(end_str[3:])
    if sm == em:
        return False
    cur_dt = now_dt or _dt.datetime.now()
    cm = cur_dt.hour * 60 + cur_dt.minute
    if sm < em:
        return sm <= cm < em
    return cm >= sm or cm < em


def sign_feishu(timestamp: str, secret: str) -> str:
    """Compute official Feishu bot v2 HMAC-SHA256 base64 signature."""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _safe_host(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).netloc or "webhook"
    except ValueError:
        return "webhook"


def _wecom_upload_url(webhook_url: str, media_type: str = "file") -> str:
    parsed = urllib.parse.urlsplit((webhook_url or "").strip())
    qs = urllib.parse.parse_qs(parsed.query)
    key = next((v.strip() for v in qs.get("key", []) if v.strip()), "")
    if not key:
        raise ValueError("企业微信 Webhook 缺少 key 参数")
    return f"https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media?key={urllib.parse.quote(key, safe='')}&type={media_type}"


def annotate_jpeg_boxes(
    ffmpeg_bin: str,
    jpeg_bytes: bytes,
    boxes: list[list[float]] | None,
    color: str = "0x10B981",
) -> bytes:
    """Burn normalized [x1, y1, x2, y2] target boxes onto JPEG frame using ffmpeg drawbox."""
    if not jpeg_bytes:
        return b""
    filters: list[str] = []
    for box in (boxes or [])[:5]:
        if not isinstance(box, (list, tuple)) or len(box) < 4:
            continue
        try:
            x1 = max(0.0, min(0.99, float(box[0])))
            y1 = max(0.0, min(0.99, float(box[1])))
            x2 = max(x1 + 0.01, min(1.0, float(box[2])))
            y2 = max(y1 + 0.01, min(1.0, float(box[3])))
        except (TypeError, ValueError):
            continue
        bw = max(0.01, x2 - x1)
        bh = max(0.01, y2 - y1)
        filters.append(f"drawbox=x=iw*{x1:.4f}:y=ih*{y1:.4f}:w=iw*{bw:.4f}:h=ih*{bh:.4f}:color={color}@0.95:t=4")
    if len(jpeg_bytes) > MAX_WECOM_IMAGE_BYTES:
        filters.append("scale='trunc(min(1280,iw)/2)*2':-2")
    if not filters:
        return jpeg_bytes
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-i",
        "pipe:0",
        "-vf",
        ",".join(filters),
        "-q:v",
        "4",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, input=jpeg_bytes, capture_output=True, timeout=5)
        if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
            out = proc.stdout
            if len(out) > MAX_WECOM_IMAGE_BYTES:
                return compress_jpeg_for_wecom(ffmpeg_bin, out, MAX_WECOM_IMAGE_BYTES)
            return out
    except (OSError, subprocess.TimeoutExpired):
        pass
    if len(jpeg_bytes) > MAX_WECOM_IMAGE_BYTES:
        return compress_jpeg_for_wecom(ffmpeg_bin, jpeg_bytes, MAX_WECOM_IMAGE_BYTES)
    return jpeg_bytes


def compress_jpeg_for_wecom(
    ffmpeg_bin: str,
    jpeg_bytes: bytes,
    max_bytes: int = MAX_WECOM_IMAGE_BYTES,
) -> bytes:
    """Progressively downscale/recompress JPEG until it fits within WeCom's 2MB image limit."""
    if not jpeg_bytes or len(jpeg_bytes) <= max_bytes:
        return jpeg_bytes
    best = jpeg_bytes
    for max_w, qv in ((1280, 5), (960, 6), (720, 8), (640, 10)):
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-i",
            "pipe:0",
            "-vf",
            f"scale='trunc(min({max_w},iw)/2)*2':-2",
            "-q:v",
            str(qv),
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, input=jpeg_bytes, capture_output=True, timeout=5)
            if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8"):
                if len(proc.stdout) < len(best):
                    best = proc.stdout
                if len(best) <= max_bytes:
                    return best
        except (OSError, subprocess.TimeoutExpired):
            continue
    return best


def encode_alert_clip(ffmpeg_bin: str, frames: list[bytes], fps: float = 10.0) -> bytes:
    """Encode collected MJPEG frames into a compact faststart H.264 MP4 clip for alert push."""
    if not frames or len(frames) < 4:
        return b""
    use_fps = max(2.0, min(20.0, float(fps or 10.0)))
    payload = b"".join(frames)
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_mp4 = Path(tmp_dir) / "alert.mp4"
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
            "-framerate",
            f"{use_fps:.2f}",
            "-i",
            "pipe:0",
            "-vf",
            "scale='trunc(min(960,iw)/2)*2':-2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        try:
            proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=20)
            if proc.returncode == 0 and out_mp4.exists():
                sz = out_mp4.stat().st_size
                if 0 < sz <= MAX_WECOM_VIDEO_BYTES:
                    return out_mp4.read_bytes()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return b""


def send_wecom_file(
    webhook_url: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "video/mp4",
    timeout: float = 20.0,
) -> tuple[bool, str]:
    """Upload MP4/file to WeCom webhook media API (5B..20MB) and push as file message."""
    url = (webhook_url or "").strip()
    ok, err = validate_wecom_url(url)
    if not ok:
        return False, err
    if not file_bytes or len(file_bytes) < 5:
        return False, "告警视频为空"
    if len(file_bytes) > MAX_WECOM_VIDEO_BYTES:
        return False, "告警视频超出企业微信 20MB 限制"

    upload_url = _wecom_upload_url(url, media_type="file")
    host = _safe_host(url)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "alert.mp4")
    boundary = f"----FnUsbCam{uuid.uuid4().hex}"
    part_head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="media"; filename="{safe_name}"; filelength={len(file_bytes)}\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    part_tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = part_head + file_bytes + part_tail

    parsed: Any = None
    last_err = ""
    for attempt in range(2):
        req = urllib.request.Request(
            upload_url,
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
                "User-Agent": "fnos-usb-camera/2.4",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
            break
        except urllib.error.HTTPError as exc:
            last_err = f"上传视频至 {host} 失败 (HTTP {exc.code})"
            if attempt == 0 and exc.code in (429, 500, 502, 503, 504):
                time.sleep(0.6)
                continue
            return False, last_err
        except urllib.error.URLError as exc:
            last_err = f"连接 {host} 失败: {exc.reason}"
            if attempt == 0:
                time.sleep(0.6)
                continue
            return False, last_err
        except (OSError, json.JSONDecodeError) as exc:
            last_err = f"上传视频至 {host} 异常: {exc}"
            if attempt == 0 and isinstance(exc, OSError):
                time.sleep(0.6)
                continue
            return False, last_err

    if not isinstance(parsed, dict) or parsed.get("errcode") != 0 or not parsed.get("media_id"):
        msg = parsed.get("errmsg", "未知错误") if isinstance(parsed, dict) else "响应格式异常"
        return False, f"企业微信上传视频失败: {msg}"

    media_id = str(parsed["media_id"])
    ok_send, send_parsed, send_err = _post_json(
        url,
        {"msgtype": "file", "file": {"media_id": media_id}},
        timeout=timeout,
    )
    if not ok_send or not send_parsed:
        return False, send_err
    if send_parsed.get("errcode") != 0:
        return False, f"企业微信推送视频失败 ({send_parsed.get('errcode')}): {send_parsed.get('errmsg', '未知错误')}"
    return True, "企业微信短视频发送成功"


def _post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float = 10.0,
    retries: int = 1,
) -> tuple[bool, dict[str, Any] | None, str]:
    """POST JSON payload with 1 transient retry while keeping secret query/token values out of errors."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    host = _safe_host(url)
    for attempt in range(max(1, int(retries) + 1)):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "fnos-usb-camera/2.4",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw_text) if raw_text else {}
                except json.JSONDecodeError:
                    parsed = None
                if not isinstance(parsed, dict):
                    return False, None, f"{host} 返回非 JSON 响应 (HTTP {resp.status})"
                return True, parsed, ""
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:180]
            except OSError:
                pass
            if attempt < retries and exc.code in (429, 500, 502, 503, 504):
                time.sleep(0.6)
                continue
            return False, None, f"请求 {host} 失败 (HTTP {exc.code}): {err_body or exc.reason}"
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(0.6)
                continue
            return False, None, f"连接 {host} 失败: {exc.reason}"
        except OSError as exc:
            if attempt < retries:
                time.sleep(0.6)
                continue
            return False, None, f"请求 {host} 网络异常: {exc}"
    return False, None, f"请求 {host} 失败"


def send_wecom(
    webhook_url: str,
    title: str,
    lines: list[str],
    jpeg_bytes: bytes | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send markdown alert and optional <=2MB snapshot image via WeCom webhook."""
    url = (webhook_url or "").strip()
    ok, err = validate_wecom_url(url)
    if not ok:
        return {"channel": "wecom", "ok": False, "image_sent": False, "message": err}

    md_content = "\n".join([f"**{title}**", *lines])
    ok_post, parsed, post_err = _post_json(
        url,
        {"msgtype": "markdown", "markdown": {"content": md_content}},
        timeout=timeout,
    )
    if not ok_post or parsed is None:
        return {"channel": "wecom", "ok": False, "image_sent": False, "message": post_err}
    if parsed.get("errcode") != 0:
        return {
            "channel": "wecom",
            "ok": False,
            "image_sent": False,
            "message": f"企业微信返回错误 ({parsed.get('errcode')}): {parsed.get('errmsg', '未知错误')}",
        }

    image_sent = False
    msg_suffix = ""
    if jpeg_bytes:
        if len(jpeg_bytes) > MAX_WECOM_IMAGE_BYTES:
            msg_suffix = "（抓拍图片超过 2MB 限制，已跳过图片）"
        else:
            img_b64 = base64.b64encode(jpeg_bytes).decode("ascii")
            img_md5 = hashlib.md5(jpeg_bytes).hexdigest()
            img_ok, img_parsed, img_err = _post_json(
                url,
                {"msgtype": "image", "image": {"base64": img_b64, "md5": img_md5}},
                timeout=timeout,
            )
            if img_ok and img_parsed and img_parsed.get("errcode") == 0:
                image_sent = True
            else:
                reason = (
                    f"{img_parsed.get('errmsg', '未知错误')}"
                    if img_parsed
                    else (img_err or "图片推送失败")
                )
                msg_suffix = f"（文字已发送，附图失败: {reason}）"

    summary = "企业微信图文发送成功" if image_sent else f"企业微信消息发送成功{msg_suffix}"
    return {"channel": "wecom", "ok": True, "image_sent": image_sent, "message": summary}


def send_feishu(
    webhook_url: str,
    secret: str,
    title: str,
    lines: list[str],
    header_template: str = "red",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send structured interactive alert card via Feishu/Lark bot v2 webhook."""
    url = (webhook_url or "").strip()
    ok, err = validate_feishu_url(url)
    if not ok:
        return {"channel": "feishu", "ok": False, "image_sent": False, "message": err}

    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": "来自飞牛 fnOS · USB 摄像头监控台"}],
                },
            ],
        },
    }
    clean_secret = (secret or "").strip()
    if clean_secret:
        ts_str = str(int(time.time()))
        payload["timestamp"] = ts_str
        payload["sign"] = sign_feishu(ts_str, clean_secret)

    ok_post, parsed, post_err = _post_json(url, payload, timeout=timeout)
    if not ok_post or parsed is None:
        return {"channel": "feishu", "ok": False, "image_sent": False, "message": post_err}

    code = parsed.get("code", parsed.get("StatusCode"))
    if code != 0:
        msg = parsed.get("msg") or parsed.get("StatusMessage") or "未知错误"
        return {
            "channel": "feishu",
            "ok": False,
            "image_sent": False,
            "message": f"飞书返回错误 ({code}): {msg}",
        }
    return {"channel": "feishu", "ok": True, "image_sent": False, "message": "飞书卡片发送成功"}


def render_webhook_payload(
    template_str: str,
    *,
    title: str,
    lines: list[str],
    event_kind: str,
    camera_name: str,
    device: str,
    detail: str,
    jpeg_bytes: bytes | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Build standard or user-templated JSON object safely (JSON-escaping placeholder values)."""
    now_ts = int(time.time())
    now_str = _dt.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    ev_label = EVENT_LABELS.get(event_kind, event_kind)
    msg_text = "\n".join([title, *lines])
    img_b64 = base64.b64encode(jpeg_bytes).decode("ascii") if jpeg_bytes else ""
    tpl = (template_str or "").strip()
    if not tpl:
        payload: dict[str, Any] = {
            "source": "fnos-usb-camera",
            "event": event_kind,
            "event_label": ev_label,
            "title": title,
            "camera_name": camera_name,
            "device": device,
            "detail": detail,
            "timestamp": now_ts,
            "time_str": now_str,
            "message": msg_text,
        }
        if img_b64:
            payload["image_base64"] = img_b64
        return True, payload, ""

    str_vars = {
        "title": title,
        "message": msg_text,
        "body": "\n".join(lines),
        "event": event_kind,
        "event_label": ev_label,
        "camera_name": camera_name,
        "device": device,
        "detail": detail,
        "time": now_str,
        "image_base64": img_b64,
    }
    var_pat = re.compile(
        r"\{\{(timestamp|title|message|body|event|event_label|camera_name|device|detail|time|image_base64)\}\}"
    )

    def _replace_var(match: re.Match[str]) -> str:
        key = match.group(1)
        if key == "timestamp":
            return str(now_ts)
        return json.dumps(str(str_vars.get(key, "") or ""), ensure_ascii=False)[1:-1]

    rendered = var_pat.sub(_replace_var, tpl)
    try:
        obj = json.loads(rendered)
    except json.JSONDecodeError as exc:
        return False, None, f"自定义 Webhook JSON 模板解析失败: {exc.msg}"
    if not isinstance(obj, dict):
        return False, None, "自定义 Webhook 模板根节点必须为 JSON 对象 {...}"
    return True, obj, ""


def send_custom_webhook(
    webhook_url: str,
    token: str,
    template_str: str,
    *,
    title: str,
    lines: list[str],
    event_kind: str,
    camera_name: str,
    device: str,
    detail: str,
    jpeg_bytes: bytes | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send customizable JSON payload (with optional Bearer token & Base64 snapshot) to any HTTP(S) webhook."""
    url = (webhook_url or "").strip()
    ok, err = validate_custom_notify_url(url, "自定义 Webhook", require_path=False)
    if not ok:
        return {"channel": "webhook", "ok": False, "image_sent": False, "message": err}

    snap = jpeg_bytes if (jpeg_bytes and len(jpeg_bytes) <= MAX_WECOM_IMAGE_BYTES) else None
    ok_tpl, payload, tpl_err = render_webhook_payload(
        template_str,
        title=title,
        lines=lines,
        event_kind=event_kind,
        camera_name=camera_name,
        device=device,
        detail=detail,
        jpeg_bytes=snap,
    )
    if not ok_tpl or payload is None:
        return {"channel": "webhook", "ok": False, "image_sent": False, "message": tpl_err}

    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    clean_tok = (token or "").strip()
    if clean_tok and "\r" not in clean_tok and "\n" not in clean_tok:
        hdrs["Authorization"] = clean_tok if clean_tok.lower().startswith(("bearer ", "basic ")) else f"Bearer {clean_tok}"

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ok_http, status, _resp_txt, http_err = _send_safe_http(url, "POST", body, hdrs, timeout=timeout)
    if not ok_http or not (200 <= status < 300):
        return {"channel": "webhook", "ok": False, "image_sent": False, "message": http_err or f"Webhook 返回 HTTP {status}"}
    has_img = bool(snap and ("image_base64" in payload or "{{image_base64}}" in (template_str or "")))
    return {
        "channel": "webhook",
        "ok": True,
        "image_sent": has_img,
        "message": "自定义 Webhook 图文发送成功" if has_img else "自定义 Webhook 发送成功",
    }


def send_bark(
    bark_url: str,
    level: str,
    title: str,
    lines: list[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Push iOS alert notification via official or self-hosted Bark v2 endpoint."""
    url = (bark_url or "").strip().rstrip("/")
    ok, err = validate_custom_notify_url(url, "Bark", require_path=True)
    if not ok:
        return {"channel": "bark", "ok": False, "image_sent": False, "message": err}
    clean_level = level if level in VALID_BARK_LEVELS else "active"
    payload = {
        "title": title,
        "body": "\n".join(lines),
        "group": "fnos-usb-camera",
        "level": clean_level,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ok_http, status, resp_txt, http_err = _send_safe_http(
        url,
        "POST",
        body,
        {"Content-Type": "application/json; charset=utf-8"},
        timeout=timeout,
    )
    if not ok_http or not (200 <= status < 300):
        return {"channel": "bark", "ok": False, "image_sent": False, "message": http_err or f"Bark 返回 HTTP {status}"}
    if resp_txt:
        try:
            parsed = json.loads(resp_txt)
            if isinstance(parsed, dict) and parsed.get("code") not in (None, 200):
                return {
                    "channel": "bark",
                    "ok": False,
                    "image_sent": False,
                    "message": f"Bark 返回错误 ({parsed.get('code')}): {parsed.get('message', '未知错误')}",
                }
        except json.JSONDecodeError:
            pass
    return {"channel": "bark", "ok": True, "image_sent": False, "message": "Bark 推送发送成功"}


def _rfc2047_utf8(text: str, max_bytes: int = 360) -> str:
    raw = str(text or "").replace("\r", " ").replace("\n", " / ").strip().encode("utf-8")[:max_bytes]
    # Trim trailing continuation bytes if sliced mid-character
    clean = raw.decode("utf-8", errors="ignore").encode("utf-8")
    return f"=?UTF-8?B?{base64.b64encode(clean).decode('ascii')}?="


def send_ntfy(
    ntfy_url: str,
    token: str,
    title: str,
    lines: list[str],
    event_kind: str = "motion",
    jpeg_bytes: bytes | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Send text or JPEG-attached notification to official ntfy.sh or self-hosted ntfy topic URL."""
    url = (ntfy_url or "").strip().rstrip("/")
    ok, err = validate_custom_notify_url(url, "Ntfy", require_path=True)
    if not ok:
        return {"channel": "ntfy", "ok": False, "image_sent": False, "message": err}

    prio = "4" if (event_kind in AI_NOTIFY_EVENTS or event_kind.startswith("ops_")) else "3"
    base_hdrs: dict[str, str] = {
        "Title": _rfc2047_utf8(title, max_bytes=180),
        "Priority": prio,
    }
    clean_tok = (token or "").strip()
    if clean_tok and "\r" not in clean_tok and "\n" not in clean_tok:
        base_hdrs["Authorization"] = clean_tok if clean_tok.lower().startswith(("bearer ", "basic ")) else f"Bearer {clean_tok}"

    if jpeg_bytes and len(jpeg_bytes) <= MAX_WECOM_IMAGE_BYTES:
        put_hdrs = {
            **base_hdrs,
            "Content-Type": "image/jpeg",
            "Filename": "alert.jpg",
            "Message": _rfc2047_utf8(" | ".join(line.lstrip("- ").strip() for line in lines), max_bytes=360),
        }
        ok_put, st_put, _txt_put, err_put = _send_safe_http(url, "PUT", jpeg_bytes, put_hdrs, timeout=timeout)
        if ok_put and 200 <= st_put < 300:
            return {"channel": "ntfy", "ok": True, "image_sent": True, "message": "Ntfy 图文推送发送成功"}
        if st_put not in (400, 403, 413, 415, 507):
            return {"channel": "ntfy", "ok": False, "image_sent": False, "message": err_put or f"Ntfy 返回 HTTP {st_put}"}
        # Fallback to plain text POST when server disables attachments or attachment quota is full
        txt_hdrs = {**base_hdrs, "Content-Type": "text/plain; charset=utf-8"}
        ok_fb, st_fb, _t_fb, err_fb = _send_safe_http(url, "POST", "\n".join(lines).encode("utf-8"), txt_hdrs, timeout=timeout)
        if ok_fb and 200 <= st_fb < 300:
            return {"channel": "ntfy", "ok": True, "image_sent": False, "message": "Ntfy 消息发送成功（服务端拒绝附件，已降级纯文字）"}
        return {"channel": "ntfy", "ok": False, "image_sent": False, "message": err_fb or f"Ntfy 返回 HTTP {st_fb}"}

    post_hdrs = {**base_hdrs, "Content-Type": "text/plain; charset=utf-8"}
    ok_post, status, _resp_txt, http_err = _send_safe_http(
        url,
        "POST",
        "\n".join(lines).encode("utf-8"),
        post_hdrs,
        timeout=timeout,
    )
    if not ok_post or not (200 <= status < 300):
        return {"channel": "ntfy", "ok": False, "image_sent": False, "message": http_err or f"Ntfy 返回 HTTP {status}"}
    return {"channel": "ntfy", "ok": True, "image_sent": False, "message": "Ntfy 消息发送成功"}


class AlertNotifier:
    """Coordinates alert cooldowns, quiet hours, async multi-channel delivery, and recent history."""

    MAX_HISTORY_ENTRIES = 5000
    DEFAULT_STATUS_HISTORY_LIMIT = 5

    def __init__(self, data_var: Path | None = None, retention_days: int = 7) -> None:
        self._lock = threading.Lock()
        self._last_sent: dict[str, tuple[float, str]] = {}
        self._last_ai_sent: dict[str, float] = {}
        self._ops_state: dict[tuple[str, str], float] = {}
        self._pending_merge: dict[str, dict[str, Any]] = {}
        self._retention_days = max(1, min(3650, int(retention_days or 7)))
        self._history: collections.deque[dict[str, Any]] = collections.deque(maxlen=self.MAX_HISTORY_ENTRIES)
        self._stats = {"sent": 0, "failed": 0}
        self._history_file: Path | None = (Path(data_var) / "notify_history.json") if data_var else None
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="alert-notify")
        self._load_history()

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            pending_items = list(self._pending_merge.values())
            self._pending_merge.clear()
        for item in pending_items:
            tmr = item.get("timer")
            if tmr is not None:
                try:
                    tmr.cancel()
                except Exception:
                    pass
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _prune_history_locked(self, retention_days: int | None = None) -> bool:
        if retention_days is not None:
            try:
                self._retention_days = max(1, min(3650, int(retention_days or 7)))
            except (TypeError, ValueError):
                self._retention_days = 7
        cutoff = time.time() - (self._retention_days * 86400.0)
        before_len = len(self._history)
        kept = [it for it in self._history if float(it.get("ts", 0) or 0) >= cutoff]
        if len(kept) == before_len:
            return False
        self._history = collections.deque(kept, maxlen=self.MAX_HISTORY_ENTRIES)
        return True

    def set_retention_days(self, days: int) -> int:
        with self._lock:
            pruned = self._prune_history_locked(days)
            if pruned:
                self._save_history_locked()
            return self._retention_days

    def _load_history(self) -> None:
        if not self._history_file or not self._history_file.exists():
            return
        try:
            data = json.loads(self._history_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for item in (data.get("history") or [])[: self.MAX_HISTORY_ENTRIES]:
                    if isinstance(item, dict):
                        self._history.append(item)
                stats = data.get("stats") or {}
                self._stats["sent"] = int(stats.get("sent", 0) or 0)
                self._stats["failed"] = int(stats.get("failed", 0) or 0)
                with self._lock:
                    if self._prune_history_locked():
                        self._save_history_locked()
        except Exception:
            pass

    def _save_history_locked(self) -> None:
        if not self._history_file:
            return
        try:
            self._history_file.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"history": list(self._history), "stats": dict(self._stats)},
                ensure_ascii=False,
            )
            tmp = self._history_file.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._history_file)
        except OSError:
            pass

    def _record_history(
        self,
        channel: str,
        event_kind: str,
        camera_name: str,
        ok: bool,
        image_sent: bool,
        message: str,
        video_sent: bool = False,
    ) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "time_str": _dt.datetime.now().strftime("%m-%d %H:%M:%S"),
            "channel": channel,
            "channel_label": CHANNEL_LABELS.get(channel, channel),
            "event": event_kind,
            "event_label": EVENT_LABELS.get(event_kind, event_kind),
            "camera_name": camera_name,
            "ok": bool(ok),
            "image_sent": bool(image_sent),
            "video_sent": bool(video_sent),
            "message": str(message or "")[:180],
        }
        with self._lock:
            self._history.appendleft(entry)
            if ok:
                self._stats["sent"] += 1
            else:
                self._stats["failed"] += 1
            self._prune_history_locked()
            self._save_history_locked()

    @staticmethod
    def _feishu_app_configured(settings: dict[str, Any]) -> bool:
        return (
            bool(settings.get("notify_feishu_app_enabled"))
            and bool((settings.get("notify_feishu_app_id") or "").strip())
            and bool((settings.get("notify_feishu_app_secret") or "").strip())
            and bool((settings.get("notify_feishu_app_chat_id") or "").strip())
        )

    @classmethod
    def _has_active_channel(cls, settings: dict[str, Any]) -> bool:
        wecom_on = bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip())
        feishu_on = bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip())
        webhook_on = bool(settings.get("notify_webhook_enabled")) and bool((settings.get("notify_webhook_url") or "").strip())
        bark_on = bool(settings.get("notify_bark_enabled")) and bool((settings.get("notify_bark_url") or "").strip())
        ntfy_on = bool(settings.get("notify_ntfy_enabled")) and bool((settings.get("notify_ntfy_url") or "").strip())
        return wecom_on or feishu_on or webhook_on or bark_on or ntfy_on or cls._feishu_app_configured(settings)

    def should_dispatch(
        self,
        settings: dict[str, Any],
        device: str,
        event_kind: str,
        now: float | None = None,
        now_dt: _dt.datetime | None = None,
    ) -> bool:
        """Check global switch, channel config, event filter, quiet window, and per-device cooldown."""
        if not bool(settings.get("notify_enabled", False)):
            return False
        if not self._has_active_channel(settings):
            return False
        allowed_events = normalize_notify_events(settings.get("notify_events"))
        if event_kind not in allowed_events:
            return False
        if is_in_quiet_hours(settings, now_dt=now_dt):
            return False

        cur_ts = time.time() if now is None else float(now)
        cooldown = max(10, int(settings.get("notify_cooldown_sec", 60)))
        is_ai = event_kind in AI_NOTIFY_EVENTS

        with self._lock:
            last = self._last_sent.get(device)
            if last and (cur_ts - last[0]) < cooldown:
                # Allow a single motion -> AI upgrade so high-confidence target alerts aren't lost
                if last[1] == "motion" and is_ai and (cur_ts - self._last_ai_sent.get(device, 0.0)) >= cooldown:
                    pass
                else:
                    return False
            self._last_sent[device] = (cur_ts, event_kind)
            if is_ai:
                self._last_ai_sent[device] = cur_ts
            return True

    @staticmethod
    def _build_message_parts(
        camera_name: str,
        device: str,
        event_kind: str,
        detail: str,
        has_image: bool,
        has_video: bool = False,
        merged_motion: bool = False,
    ) -> tuple[str, list[str], str]:
        now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title_map = {
            "ai_person": "监控告警 · AI 检测到人形",
            "ai_pet": "监控告警 · AI 检测到宠物",
            "ai_vehicle": "监控告警 · AI 检测到车辆",
            "ai_package": "监控告警 · AI 检测到包裹/箱包",
            "ai_custom": "监控告警 · AI 检测到自定义目标",
            "motion": "监控告警 · 触发移动侦测",
            "ops_camera_offline": "运维告警 · 摄像头掉线且重连失败",
            "ops_storage_low": "运维告警 · 存储空间低于阈值",
            "ops_storage_readonly": "运维告警 · 存储目录只读或不可写",
            "briefing": "监控巡检 · 每日安防简报",
            "test": "监控测试 · 主动推送测试",
        }
        template_map = {
            "ai_person": "red",
            "ai_pet": "orange",
            "ai_vehicle": "orange",
            "ai_package": "orange",
            "ai_custom": "orange",
            "motion": "yellow",
            "ops_camera_offline": "red",
            "ops_storage_low": "orange",
            "ops_storage_readonly": "red",
            "test": "blue",
        }
        dev_short = device or "默认设备"
        base_title = title_map.get(event_kind, "USB 摄像头监控告警")
        ev_label = EVENT_LABELS.get(event_kind, event_kind)
        if merged_motion and event_kind in AI_NOTIFY_EVENTS:
            base_title = f"{base_title}（含移动侦测）"
            ev_label = f"{ev_label} + {EVENT_LABELS['motion']}"
        target_label = "目标对象" if event_kind.startswith("ops_") else "摄像头"
        lines = [
            f"- {target_label}：{camera_name or 'USB 摄像头'} ({dev_short})",
            f"- 事件类型：{ev_label}",
            f"- 详情：{detail or '-'}",
            f"- 触发时间：{now_str}",
        ]
        if has_image:
            lines.append("- 现场抓拍：已附带目标框选画面")
        if has_video:
            lines.append("- 现场视频：稍后将追加发送告警短视频")
        return base_title, lines, template_map.get(event_kind, "red")

    def _submit_delivery(
        self,
        settings: dict[str, Any],
        device: str,
        camera_name: str,
        event_kind: str,
        detail: str,
        jpeg_bytes: bytes | None = None,
        boxes: list[list[float]] | None = None,
        ffmpeg_bin: str = "/usr/bin/ffmpeg",
        video_collector: Callable[[int], tuple[list[bytes], float]] | None = None,
        merged_motion: bool = False,
    ) -> None:
        attach = bool(settings.get("notify_attach_image", True))
        draw_boxes = bool(settings.get("notify_draw_boxes", True))
        attach_video = bool(settings.get("notify_attach_video", True))
        video_sec = max(3, min(10, int(settings.get("notify_video_sec", 5) or 5)))
        channel_mode = "first_success" if settings.get("notify_channel_mode") == "first_success" else "all"
        raw_snap = jpeg_bytes if (attach and jpeg_bytes) else None
        box_list = list(boxes or [])
        wecom_on = bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip())
        feishu_on = bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip())
        feishu_app_on = self._feishu_app_configured(settings)
        webhook_on = bool(settings.get("notify_webhook_enabled")) and bool((settings.get("notify_webhook_url") or "").strip())
        bark_on = bool(settings.get("notify_bark_enabled")) and bool((settings.get("notify_bark_url") or "").strip())
        ntfy_on = bool(settings.get("notify_ntfy_enabled")) and bool((settings.get("notify_ntfy_url") or "").strip())
        wecom_url = str(settings.get("notify_wecom_webhook") or "").strip()
        feishu_url = str(settings.get("notify_feishu_webhook") or "").strip()
        feishu_secret = str(settings.get("notify_feishu_secret") or "").strip()
        f_app_id = str(settings.get("notify_feishu_app_id") or "").strip()
        f_app_sec = str(settings.get("notify_feishu_app_secret") or "").strip()
        f_chat_id = str(settings.get("notify_feishu_app_chat_id") or "").strip()
        f_recv_type = str(settings.get("notify_feishu_app_receive_type") or "chat_id").strip() or "chat_id"
        webhook_url = str(settings.get("notify_webhook_url") or "").strip()
        webhook_token = str(settings.get("notify_webhook_token") or "").strip()
        webhook_tpl = str(settings.get("notify_webhook_template") or "")
        bark_url = str(settings.get("notify_bark_url") or "").strip()
        bark_level = str(settings.get("notify_bark_level") or "active").strip()
        ntfy_url = str(settings.get("notify_ntfy_url") or "").strip()
        ntfy_token = str(settings.get("notify_ntfy_token") or "").strip()

        # Priority order for first_success mode: rich-media channels first, text-only channels after
        active_channels: list[str] = []
        if feishu_app_on:
            active_channels.append("feishu_app")
        if wecom_on:
            active_channels.append("wecom")
        if ntfy_on:
            active_channels.append("ntfy")
        if webhook_on:
            active_channels.append("webhook")
        if bark_on:
            active_channels.append("bark")
        if feishu_on:
            active_channels.append("feishu")

        def runner() -> None:
            from feishu_app import FeishuAppClient

            snap = raw_snap
            if snap and any(ch in ("feishu_app", "wecom", "ntfy", "webhook") for ch in active_channels):
                if draw_boxes and box_list:
                    color = "0x10B981" if event_kind == "ai_person" else ("0x38BDF8" if event_kind == "ai_vehicle" else ("0xF59E0B" if event_kind in AI_NOTIFY_EVENTS else "0xEF4444"))
                    snap = annotate_jpeg_boxes(ffmpeg_bin, snap, box_list, color=color)
                elif len(snap) > MAX_WECOM_IMAGE_BYTES:
                    snap = compress_jpeg_for_wecom(ffmpeg_bin, snap, MAX_WECOM_IMAGE_BYTES)

            feishu_client: FeishuAppClient | None = None
            succeeded_channels: list[str] = []

            for ch in active_channels:
                supports_img = ch in ("feishu_app", "wecom", "ntfy", "webhook")
                supports_vid = ch in ("feishu_app", "wecom")
                title, lines, header_tpl = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind=event_kind,
                    detail=detail,
                    has_image=bool(snap) and supports_img,
                    has_video=bool(attach_video and video_collector is not None and supports_vid),
                    merged_motion=merged_motion,
                )
                if ch == "feishu_app":
                    feishu_client = FeishuAppClient(f_app_id, f_app_sec)
                    res = feishu_client.send_alert_card(
                        receive_id=f_chat_id,
                        receive_id_type=f_recv_type,
                        title=title,
                        lines=lines,
                        header_template=header_tpl,
                        jpeg_bytes=snap,
                    )
                    self._record_history(
                        "feishu_app",
                        event_kind,
                        camera_name,
                        res["ok"],
                        res["image_sent"],
                        res["message"],
                    )
                elif ch == "wecom":
                    res = send_wecom(wecom_url, title, lines, jpeg_bytes=snap)
                    self._record_history(
                        "wecom",
                        event_kind,
                        camera_name,
                        res["ok"],
                        res["image_sent"],
                        res["message"],
                    )
                elif ch == "ntfy":
                    res = send_ntfy(ntfy_url, ntfy_token, title, lines, event_kind=event_kind, jpeg_bytes=snap)
                    self._record_history(
                        "ntfy",
                        event_kind,
                        camera_name,
                        res["ok"],
                        res["image_sent"],
                        res["message"],
                    )
                elif ch == "webhook":
                    res = send_custom_webhook(
                        webhook_url,
                        webhook_token,
                        webhook_tpl,
                        title=title,
                        lines=lines,
                        event_kind=event_kind,
                        camera_name=camera_name,
                        device=device,
                        detail=detail,
                        jpeg_bytes=snap,
                    )
                    self._record_history(
                        "webhook",
                        event_kind,
                        camera_name,
                        res["ok"],
                        res["image_sent"],
                        res["message"],
                    )
                elif ch == "bark":
                    res = send_bark(bark_url, bark_level, title, lines)
                    self._record_history(
                        "bark",
                        event_kind,
                        camera_name,
                        res["ok"],
                        False,
                        res["message"],
                    )
                else:
                    res = send_feishu(feishu_url, feishu_secret, title, lines, header_template=header_tpl)
                    self._record_history(
                        "feishu",
                        event_kind,
                        camera_name,
                        res["ok"],
                        False,
                        res["message"],
                    )

                log_debug_event(
                    "notify",
                    f"push ch={ch} mode={channel_mode} event={event_kind} merged={merged_motion} ok={res['ok']} msg={res['message']}",
                )
                if res["ok"]:
                    succeeded_channels.append(ch)
                    if channel_mode == "first_success":
                        break

            video_targets = [ch for ch in succeeded_channels if ch in ("wecom", "feishu_app")]
            if video_targets and attach_video and video_collector is not None:
                try:
                    frames, clip_fps = video_collector(video_sec)
                    mp4_bytes = encode_alert_clip(ffmpeg_bin, frames, fps=clip_fps)
                    if mp4_bytes:
                        ts_tag = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                        clip_name = f"alert_{event_kind}_{ts_tag}.mp4"
                        for ch in video_targets:
                            if ch == "wecom":
                                v_ok, v_msg = send_wecom_file(
                                    wecom_url,
                                    filename=clip_name,
                                    file_bytes=mp4_bytes,
                                )
                                self._record_history(
                                    "wecom",
                                    event_kind,
                                    camera_name,
                                    v_ok,
                                    False,
                                    v_msg,
                                    video_sent=v_ok,
                                )
                            elif ch == "feishu_app" and feishu_client is not None:
                                f_ok, f_msg = feishu_client.send_alert_video(
                                    receive_id=f_chat_id,
                                    receive_id_type=f_recv_type,
                                    filename=clip_name,
                                    mp4_bytes=mp4_bytes,
                                    cover_jpeg=snap,
                                    duration_ms=video_sec * 1000,
                                )
                                self._record_history(
                                    "feishu_app",
                                    event_kind,
                                    camera_name,
                                    f_ok,
                                    False,
                                    f_msg,
                                    video_sent=f_ok,
                                )
                except Exception as exc:
                    log_debug_event("notify", f"video clip push error device={device}: {exc}")

        try:
            self._executor.submit(runner)
        except RuntimeError:
            pass

    def _flush_pending_merge(self, device: str, token: str) -> None:
        item: dict[str, Any] | None = None
        with self._lock:
            cur = self._pending_merge.get(device)
            if not cur or cur.get("token") != token:
                return
            item = self._pending_merge.pop(device, None)
            if not item:
                return
            ev_kind = str(item["event_kind"])
            ev_ts = float(item["ts"])
            win = max(0.0, float(item.get("window_sec") or 0.0))
            send_ts = ev_ts + win
            settings = item["settings"]
            cooldown = max(10, int(settings.get("notify_cooldown_sec", 60)))
            is_ai = ev_kind in AI_NOTIFY_EVENTS
            last = self._last_sent.get(device)
            if last and (send_ts - last[0]) < cooldown:
                if not (last[1] == "motion" and is_ai and (send_ts - self._last_ai_sent.get(device, 0.0)) >= cooldown):
                    return
            self._last_sent[device] = (send_ts, ev_kind)
            if is_ai:
                self._last_ai_sent[device] = send_ts

        log_debug_event("notify", f"flush deferred {item['event_kind']} after {win:g}s device={device} (no AI hit)")
        self._submit_delivery(
            settings=item["settings"],
            device=device,
            camera_name=item["camera_name"],
            event_kind=item["event_kind"],
            detail=item["detail"],
            jpeg_bytes=item["jpeg_bytes"],
            boxes=item["boxes"],
            ffmpeg_bin=item["ffmpeg_bin"],
            video_collector=item["video_collector"],
            merged_motion=False,
        )

    def dispatch_event(
        self,
        settings: dict[str, Any],
        device: str,
        camera_name: str,
        event_kind: str,
        detail: str,
        jpeg_bytes: bytes | None = None,
        boxes: list[list[float]] | None = None,
        ffmpeg_bin: str = "/usr/bin/ffmpeg",
        video_collector: Callable[[int], tuple[list[bytes], float]] | None = None,
        now: float | None = None,
        now_dt: _dt.datetime | None = None,
        merge_window_sec: float | None = None,
        counterpart_active: bool | None = None,
    ) -> bool:
        """Asynchronously push an alert event with AI-priority motion deferral.

        When both motion and AI alerts are active, motion waits up to ``merge_window_sec``
        (default 5s) for AI confirmation:
        - If AI hits during the wait window, the pending motion push is cancelled and only
          the final AI recognition alert is sent immediately.
        - If AI hits first, it is dispatched immediately and subsequent motion within the
          cooldown window is naturally suppressed.
        - If no AI hit arrives before the wait window expires, the deferred motion alert is
          sent as a fallback.
        """
        if not bool(settings.get("notify_enabled", False)):
            return False
        if not self._has_active_channel(settings):
            return False
        allowed_events = normalize_notify_events(settings.get("notify_events"))
        if event_kind not in allowed_events:
            return False
        if is_in_quiet_hours(settings, now_dt=now_dt):
            return False

        cur_ts = time.time() if now is None else float(now)
        cooldown = max(10, int(settings.get("notify_cooldown_sec", 60)))
        is_ai = event_kind in AI_NOTIFY_EVENTS
        if merge_window_sec is None:
            win = float(normalize_merge_window_sec(settings.get("notify_merge_window_sec"), DEFAULT_MERGE_WINDOW_SEC))
        else:
            win = max(0.0, min(float(MAX_MERGE_WINDOW_SEC), float(merge_window_sec)))

        immediate_args: dict[str, Any] | None = None
        with self._lock:
            pending = self._pending_merge.get(device)
            if is_ai:
                suppressed_motion = False
                if pending is not None and pending.get("event_kind") == "motion":
                    tmr = pending.get("timer")
                    if tmr is not None:
                        tmr.cancel()
                    self._pending_merge.pop(device, None)
                    suppressed_motion = True
                    log_debug_event(
                        "notify",
                        f"suppressed pending motion for AI alert device={device} -> {event_kind}",
                    )
                else:
                    last = self._last_sent.get(device)
                    if last and (cur_ts - last[0]) < cooldown:
                        if not (last[1] == "motion" and (cur_ts - self._last_ai_sent.get(device, 0.0)) >= cooldown):
                            return False

                self._last_sent[device] = (cur_ts, event_kind)
                self._last_ai_sent[device] = cur_ts
                m_snap = jpeg_bytes or (pending.get("jpeg_bytes") if suppressed_motion and pending else None)
                m_vc = video_collector or (pending.get("video_collector") if suppressed_motion and pending else None)
                immediate_args = {
                    "settings": settings,
                    "device": device,
                    "camera_name": camera_name,
                    "event_kind": event_kind,
                    "detail": detail,
                    "jpeg_bytes": m_snap,
                    "boxes": list(boxes or []),
                    "ffmpeg_bin": ffmpeg_bin,
                    "video_collector": m_vc,
                    "merged_motion": False,
                }
            else:
                if pending is not None:
                    return False

                last = self._last_sent.get(device)
                if last and (cur_ts - last[0]) < cooldown:
                    return False

                ai_subscribed = any(e in allowed_events for e in AI_NOTIFY_EVENTS)
                if counterpart_active is None:
                    ai_armed = bool(settings.get("ai_enabled", False))
                else:
                    ai_armed = bool(counterpart_active)

                if event_kind == "motion" and win > 0 and ai_subscribed and ai_armed:
                    token = uuid.uuid4().hex
                    timer = threading.Timer(win, self._flush_pending_merge, args=(device, token))
                    timer.daemon = True
                    self._pending_merge[device] = {
                        "token": token,
                        "timer": timer,
                        "ts": cur_ts,
                        "window_sec": win,
                        "settings": dict(settings),
                        "camera_name": camera_name,
                        "event_kind": event_kind,
                        "detail": detail,
                        "jpeg_bytes": jpeg_bytes,
                        "boxes": list(boxes or []),
                        "ffmpeg_bin": ffmpeg_bin,
                        "video_collector": video_collector,
                    }
                    timer.start()
                    log_debug_event("notify", f"deferred motion alert {win:g}s waiting for AI device={device}")
                    return True

                self._last_sent[device] = (cur_ts, event_kind)
                immediate_args = {
                    "settings": settings,
                    "device": device,
                    "camera_name": camera_name,
                    "event_kind": event_kind,
                    "detail": detail,
                    "jpeg_bytes": jpeg_bytes,
                    "boxes": list(boxes or []),
                    "ffmpeg_bin": ffmpeg_bin,
                    "video_collector": video_collector,
                    "merged_motion": False,
                }

        self._submit_delivery(**immediate_args)
        return True

    def clear_ops_state(self, key: str, event_kind: str) -> None:
        """Clear active fault dedup marker once health check recovers."""
        with self._lock:
            self._ops_state.pop((str(key or ""), str(event_kind or "")), None)

    def dispatch_ops_event(
        self,
        settings: dict[str, Any],
        key: str,
        target_name: str,
        event_kind: str,
        detail: str,
        now: float | None = None,
        now_dt: _dt.datetime | None = None,
        repeat_interval_sec: float = 1800.0,
    ) -> bool:
        """Push an operational health alert (offline / low disk / readonly) with edge-triggered dedup."""
        if not event_kind.startswith("ops_"):
            return False
        if not bool(settings.get("notify_enabled", False)):
            return False
        if not self._has_active_channel(settings):
            return False
        allowed_events = normalize_notify_events(settings.get("notify_events"))
        if event_kind not in allowed_events:
            return False
        if is_in_quiet_hours(settings, now_dt=now_dt):
            return False

        cur_ts = time.time() if now is None else float(now)
        cooldown = max(600.0, float(repeat_interval_sec or 1800.0), float(settings.get("notify_cooldown_sec", 60) or 60))
        dedup_key = (str(key or ""), event_kind)
        with self._lock:
            last_ts = self._ops_state.get(dedup_key)
            if last_ts is not None and (cur_ts - last_ts) < cooldown:
                return False
            self._ops_state[dedup_key] = cur_ts

        self._submit_delivery(
            settings=settings,
            device=str(key or ""),
            camera_name=target_name,
            event_kind=event_kind,
            detail=detail,
            jpeg_bytes=None,
            boxes=None,
            video_collector=None,
            merged_motion=False,
        )
        return True

    def send_test(
        self,
        settings: dict[str, Any],
        channel: str = "all",
        wecom_webhook: str = "",
        feishu_webhook: str = "",
        feishu_secret: str = "",
        feishu_app_id: str = "",
        feishu_app_secret: str = "",
        feishu_app_chat_id: str = "",
        feishu_app_receive_type: str = "",
        webhook_url: str = "",
        webhook_token: str = "",
        webhook_template: str | None = None,
        bark_url: str = "",
        bark_level: str = "",
        ntfy_url: str = "",
        ntfy_token: str = "",
        attach_image: bool = True,
        jpeg_bytes: bytes | None = None,
        camera_name: str = "USB 摄像头",
        device: str = "",
    ) -> dict[str, Any]:
        """Synchronously send a test notification without mutating persisted settings."""
        from feishu_app import FeishuAppClient

        ch = (channel or "all").strip().lower()
        targets = ["wecom", "feishu"] if ch == "all" else [ch]
        snap = jpeg_bytes if (attach_image and jpeg_bytes) else None
        results: list[dict[str, Any]] = []

        for item in targets:
            if item == "wecom":
                url = (wecom_webhook or settings.get("notify_wecom_webhook") or "").strip()
                title, lines, _ = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发推送通道连通性测试",
                    has_image=bool(snap),
                )
                res = send_wecom(url, title, lines, jpeg_bytes=snap)
                self._record_history("wecom", "test", camera_name, res["ok"], res["image_sent"], res["message"])
                results.append(res)
            elif item == "feishu":
                url = (feishu_webhook or settings.get("notify_feishu_webhook") or "").strip()
                sec = (feishu_secret or settings.get("notify_feishu_secret") or "").strip()
                title, lines, tpl = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发飞书机器人卡片测试",
                    has_image=False,
                )
                res = send_feishu(url, sec, title, lines, header_template=tpl)
                self._record_history("feishu", "test", camera_name, res["ok"], False, res["message"])
                results.append(res)
            elif item == "feishu_app":
                aid = (feishu_app_id or settings.get("notify_feishu_app_id") or "").strip()
                asec = (feishu_app_secret or settings.get("notify_feishu_app_secret") or "").strip()
                cid = (feishu_app_chat_id or settings.get("notify_feishu_app_chat_id") or "").strip()
                rtype = (feishu_app_receive_type or settings.get("notify_feishu_app_receive_type") or "chat_id").strip() or "chat_id"
                title, lines, tpl = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发飞书自建应用图文告警测试",
                    has_image=bool(snap),
                )
                client = FeishuAppClient(aid, asec)
                res = client.send_alert_card(cid, rtype, title, lines, header_template=tpl, jpeg_bytes=snap)
                self._record_history("feishu_app", "test", camera_name, res["ok"], res["image_sent"], res["message"])
                results.append(res)
            elif item == "webhook":
                url = (webhook_url or settings.get("notify_webhook_url") or "").strip()
                tok = (webhook_token or settings.get("notify_webhook_token") or "").strip()
                tpl_str = str(settings.get("notify_webhook_template") or "") if webhook_template is None else str(webhook_template)
                title, lines, _ = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发自定义 JSON Webhook 连通性测试",
                    has_image=bool(snap),
                )
                res = send_custom_webhook(
                    url,
                    tok,
                    tpl_str,
                    title=title,
                    lines=lines,
                    event_kind="test",
                    camera_name=camera_name,
                    device=device,
                    detail="手动触发自定义 JSON Webhook 连通性测试",
                    jpeg_bytes=snap,
                )
                self._record_history("webhook", "test", camera_name, res["ok"], res["image_sent"], res["message"])
                results.append(res)
            elif item == "bark":
                url = (bark_url or settings.get("notify_bark_url") or "").strip()
                lvl = (bark_level or settings.get("notify_bark_level") or "active").strip()
                title, lines, _ = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发 Bark 推送测试",
                    has_image=False,
                )
                res = send_bark(url, lvl, title, lines)
                self._record_history("bark", "test", camera_name, res["ok"], False, res["message"])
                results.append(res)
            elif item == "ntfy":
                url = (ntfy_url or settings.get("notify_ntfy_url") or "").strip()
                tok = (ntfy_token or settings.get("notify_ntfy_token") or "").strip()
                title, lines, _ = self._build_message_parts(
                    camera_name=camera_name,
                    device=device,
                    event_kind="test",
                    detail="手动触发 Ntfy 推送测试",
                    has_image=bool(snap),
                )
                res = send_ntfy(url, tok, title, lines, event_kind="test", jpeg_bytes=snap)
                self._record_history("ntfy", "test", camera_name, res["ok"], res["image_sent"], res["message"])
                results.append(res)
            else:
                results.append({"channel": item, "ok": False, "image_sent": False, "message": f"不支持的推送通道: {item}"})

        all_ok = bool(results) and all(r["ok"] for r in results)
        return {"ok": all_ok, "results": results}

    def send_briefing(
        self,
        settings: dict[str, Any],
        *,
        title: str,
        lines: list[str],
        detail: str,
        jpeg_bytes: bytes | None = None,
        camera_name: str = "全局巡检",
    ) -> dict[str, Any]:
        """Deliver a scheduled or manual inspection briefing across active notification channels."""
        from feishu_app import FeishuAppClient

        channel_mode = "first_success" if settings.get("notify_channel_mode") == "first_success" else "all"
        wecom_on = bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip())
        feishu_on = bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip())
        feishu_app_on = self._feishu_app_configured(settings)
        webhook_on = bool(settings.get("notify_webhook_enabled")) and bool((settings.get("notify_webhook_url") or "").strip())
        bark_on = bool(settings.get("notify_bark_enabled")) and bool((settings.get("notify_bark_url") or "").strip())
        ntfy_on = bool(settings.get("notify_ntfy_enabled")) and bool((settings.get("notify_ntfy_url") or "").strip())

        active_channels: list[str] = []
        if feishu_app_on:
            active_channels.append("feishu_app")
        if wecom_on:
            active_channels.append("wecom")
        if ntfy_on:
            active_channels.append("ntfy")
        if webhook_on:
            active_channels.append("webhook")
        if bark_on:
            active_channels.append("bark")
        if feishu_on:
            active_channels.append("feishu")

        if not active_channels:
            return {
                "ok": False,
                "all_ok": False,
                "results": [],
                "error": "请先启用并配置至少一个推送渠道（企业微信 / 飞书 / Webhook / Bark / Ntfy）",
            }

        snap = jpeg_bytes if (jpeg_bytes and len(jpeg_bytes) <= MAX_WECOM_IMAGE_BYTES) else None
        results: list[dict[str, Any]] = []
        for ch in active_channels:
            if ch == "feishu_app":
                client = FeishuAppClient(
                    str(settings.get("notify_feishu_app_id") or "").strip(),
                    str(settings.get("notify_feishu_app_secret") or "").strip(),
                )
                res = client.send_alert_card(
                    receive_id=str(settings.get("notify_feishu_app_chat_id") or "").strip(),
                    receive_id_type=str(settings.get("notify_feishu_app_receive_type") or "chat_id").strip() or "chat_id",
                    title=title,
                    lines=lines,
                    header_template="blue",
                    jpeg_bytes=snap,
                )
                self._record_history("feishu_app", "briefing", camera_name, res["ok"], res["image_sent"], res["message"])
            elif ch == "wecom":
                res = send_wecom(str(settings.get("notify_wecom_webhook") or "").strip(), title, lines, jpeg_bytes=snap)
                self._record_history("wecom", "briefing", camera_name, res["ok"], res["image_sent"], res["message"])
            elif ch == "ntfy":
                res = send_ntfy(
                    str(settings.get("notify_ntfy_url") or "").strip(),
                    str(settings.get("notify_ntfy_token") or "").strip(),
                    title,
                    lines,
                    event_kind="briefing",
                    jpeg_bytes=snap,
                )
                self._record_history("ntfy", "briefing", camera_name, res["ok"], res["image_sent"], res["message"])
            elif ch == "webhook":
                res = send_custom_webhook(
                    str(settings.get("notify_webhook_url") or "").strip(),
                    str(settings.get("notify_webhook_token") or "").strip(),
                    str(settings.get("notify_webhook_template") or ""),
                    title=title,
                    lines=lines,
                    event_kind="briefing",
                    camera_name=camera_name,
                    device="",
                    detail=detail,
                    jpeg_bytes=snap,
                )
                self._record_history("webhook", "briefing", camera_name, res["ok"], res["image_sent"], res["message"])
            elif ch == "bark":
                res = send_bark(
                    str(settings.get("notify_bark_url") or "").strip(),
                    str(settings.get("notify_bark_level") or "active").strip(),
                    title,
                    lines,
                )
                self._record_history("bark", "briefing", camera_name, res["ok"], False, res["message"])
            else:
                res = send_feishu(
                    str(settings.get("notify_feishu_webhook") or "").strip(),
                    str(settings.get("notify_feishu_secret") or "").strip(),
                    title,
                    lines,
                    header_template="blue",
                )
                self._record_history("feishu", "briefing", camera_name, res["ok"], False, res["message"])

            results.append(res)
            log_debug_event("briefing", f"push ch={ch} mode={channel_mode} ok={res['ok']} msg={res['message']}")
            if res["ok"] and channel_mode == "first_success":
                break

        any_ok = any(r["ok"] for r in results)
        all_ok = bool(results) and all(r["ok"] for r in results)
        err = "" if any_ok else ("；".join(r["message"] for r in results if not r["ok"]) or "巡检简报推送失败")
        return {"ok": any_ok, "all_ok": all_ok, "results": results, "error": err}

    def query_history(
        self,
        offset: int = 0,
        limit: int = 10,
        retention_days: int | None = None,
    ) -> dict[str, Any]:
        off = max(0, int(offset or 0))
        lim = max(1, min(100, int(limit or 10)))
        with self._lock:
            if self._prune_history_locked(retention_days):
                self._save_history_locked()
            all_items = list(self._history)
            total = len(all_items)
            page_items = all_items[off : off + lim]
            return {
                "items": page_items,
                "total": total,
                "offset": off,
                "limit": lim,
                "has_more": (off + len(page_items)) < total,
                "retention_days": self._retention_days,
                "sent_count": self._stats["sent"],
                "failed_count": self._stats["failed"],
            }

    def clear_history(self, reset_stats: bool = True) -> dict[str, Any]:
        with self._lock:
            cleared = len(self._history)
            self._history.clear()
            if reset_stats:
                self._stats = {"sent": 0, "failed": 0}
            self._save_history_locked()
            return {
                "cleared": cleared,
                "sent_count": self._stats["sent"],
                "failed_count": self._stats["failed"],
            }

    def get_status(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return sanitized notification status and recent history (never exposes URLs/secrets)."""
        ret_days = int(settings.get("notify_history_retention_days", self._retention_days) or self._retention_days)
        with self._lock:
            if self._prune_history_locked(ret_days):
                self._save_history_locked()
            total = len(self._history)
            history = list(self._history)[: self.DEFAULT_STATUS_HISTORY_LIMIT]
            sent_count = self._stats["sent"]
            failed_count = self._stats["failed"]
            cur_days = self._retention_days
        return {
            "enabled": bool(settings.get("notify_enabled", False)),
            "channel_mode": "first_success" if settings.get("notify_channel_mode") == "first_success" else "all",
            "merge_window_sec": normalize_merge_window_sec(settings.get("notify_merge_window_sec")),
            "wecom_configured": bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip()),
            "feishu_configured": bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip()),
            "feishu_app_configured": self._feishu_app_configured(settings),
            "webhook_configured": bool(settings.get("notify_webhook_enabled")) and bool((settings.get("notify_webhook_url") or "").strip()),
            "bark_configured": bool(settings.get("notify_bark_enabled")) and bool((settings.get("notify_bark_url") or "").strip()),
            "ntfy_configured": bool(settings.get("notify_ntfy_enabled")) and bool((settings.get("notify_ntfy_url") or "").strip()),
            "quiet_active": is_in_quiet_hours(settings),
            "sent_count": sent_count,
            "failed_count": failed_count,
            "retention_days": cur_days,
            "history_total": total,
            "history_has_more": total > len(history),
            "history": history,
        }
