"""Active alert notifications for WeCom (企业微信) and Feishu (飞书) webhook bots."""

from __future__ import annotations

import base64
import collections
import datetime as _dt
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MAX_WECOM_IMAGE_BYTES = 2 * 1024 * 1024
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
VALID_NOTIFY_EVENTS = ("ai_person", "ai_pet", "motion")

EVENT_LABELS = {
    "ai_person": "AI 检测到人形",
    "ai_pet": "AI 检测到宠物",
    "motion": "触发移动侦测",
    "test": "推送通道测试",
}

CHANNEL_LABELS = {
    "wecom": "企业微信",
    "feishu": "飞书",
}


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


def _post_json(url: str, payload: dict[str, Any], timeout: float = 10.0) -> tuple[bool, dict[str, Any] | None, str]:
    """POST JSON payload while keeping secret query/token values out of error text."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "fnos-usb-camera/2.1",
        },
    )
    host = _safe_host(url)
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
        return False, None, f"请求 {host} 失败 (HTTP {exc.code}): {err_body or exc.reason}"
    except urllib.error.URLError as exc:
        return False, None, f"连接 {host} 失败: {exc.reason}"
    except OSError as exc:
        return False, None, f"请求 {host} 网络异常: {exc}"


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


class AlertNotifier:
    """Coordinates alert cooldowns, quiet hours, async multi-channel delivery, and recent history."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_sent: dict[str, tuple[float, str]] = {}
        self._last_ai_sent: dict[str, float] = {}
        self._history: collections.deque[dict[str, Any]] = collections.deque(maxlen=20)
        self._stats = {"sent": 0, "failed": 0}

    def _record_history(
        self,
        channel: str,
        event_kind: str,
        camera_name: str,
        ok: bool,
        image_sent: bool,
        message: str,
    ) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "time_str": _dt.datetime.now().strftime("%H:%M:%S"),
            "channel": channel,
            "channel_label": CHANNEL_LABELS.get(channel, channel),
            "event": event_kind,
            "event_label": EVENT_LABELS.get(event_kind, event_kind),
            "camera_name": camera_name,
            "ok": bool(ok),
            "image_sent": bool(image_sent),
            "message": str(message or "")[:180],
        }
        with self._lock:
            self._history.appendleft(entry)
            if ok:
                self._stats["sent"] += 1
            else:
                self._stats["failed"] += 1

    @staticmethod
    def _has_active_channel(settings: dict[str, Any]) -> bool:
        wecom_on = bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip())
        feishu_on = bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip())
        return wecom_on or feishu_on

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
        is_ai = event_kind in ("ai_person", "ai_pet")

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
    ) -> tuple[str, list[str], str]:
        now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title_map = {
            "ai_person": "监控告警 · AI 检测到人形",
            "ai_pet": "监控告警 · AI 检测到宠物",
            "motion": "监控告警 · 触发移动侦测",
            "test": "监控测试 · 主动推送测试",
        }
        template_map = {
            "ai_person": "red",
            "ai_pet": "orange",
            "motion": "yellow",
            "test": "blue",
        }
        dev_short = device or "默认设备"
        lines = [
            f"- 摄像头：{camera_name or 'USB 摄像头'} ({dev_short})",
            f"- 事件类型：{EVENT_LABELS.get(event_kind, event_kind)}",
            f"- 详情：{detail or '-'}",
            f"- 触发时间：{now_str}",
        ]
        if has_image:
            lines.append("- 现场抓拍：已附带当前画面")
        return title_map.get(event_kind, "USB 摄像头监控告警"), lines, template_map.get(event_kind, "red")

    def dispatch_event(
        self,
        settings: dict[str, Any],
        device: str,
        camera_name: str,
        event_kind: str,
        detail: str,
        jpeg_bytes: bytes | None = None,
    ) -> bool:
        """Asynchronously push an alert event if all policy gates allow it."""
        if not self.should_dispatch(settings, device, event_kind):
            return False

        attach = bool(settings.get("notify_attach_image", True))
        snap = jpeg_bytes if (attach and jpeg_bytes) else None
        wecom_on = bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip())
        feishu_on = bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip())
        wecom_url = str(settings.get("notify_wecom_webhook") or "").strip()
        feishu_url = str(settings.get("notify_feishu_webhook") or "").strip()
        feishu_secret = str(settings.get("notify_feishu_secret") or "").strip()

        title, lines, header_tpl = self._build_message_parts(
            camera_name=camera_name,
            device=device,
            event_kind=event_kind,
            detail=detail,
            has_image=bool(snap) and wecom_on,
        )

        def runner() -> None:
            if wecom_on:
                res = send_wecom(wecom_url, title, lines, jpeg_bytes=snap)
                self._record_history(
                    "wecom",
                    event_kind,
                    camera_name,
                    res["ok"],
                    res["image_sent"],
                    res["message"],
                )
            if feishu_on:
                res = send_feishu(feishu_url, feishu_secret, title, lines, header_template=header_tpl)
                self._record_history(
                    "feishu",
                    event_kind,
                    camera_name,
                    res["ok"],
                    False,
                    res["message"],
                )

        threading.Thread(target=runner, daemon=True).start()
        return True

    def send_test(
        self,
        settings: dict[str, Any],
        channel: str = "all",
        wecom_webhook: str = "",
        feishu_webhook: str = "",
        feishu_secret: str = "",
        attach_image: bool = True,
        jpeg_bytes: bytes | None = None,
        camera_name: str = "USB 摄像头",
        device: str = "",
    ) -> dict[str, Any]:
        """Synchronously send a test notification without mutating persisted settings."""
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
            else:
                results.append({"channel": item, "ok": False, "image_sent": False, "message": f"不支持的推送通道: {item}"})

        all_ok = bool(results) and all(r["ok"] for r in results)
        return {"ok": all_ok, "results": results}

    def get_status(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Return sanitized notification status and recent history (never exposes URLs/secrets)."""
        with self._lock:
            history = list(self._history)
            sent_count = self._stats["sent"]
            failed_count = self._stats["failed"]
        return {
            "enabled": bool(settings.get("notify_enabled", False)),
            "wecom_configured": bool(settings.get("notify_wecom_enabled")) and bool((settings.get("notify_wecom_webhook") or "").strip()),
            "feishu_configured": bool(settings.get("notify_feishu_enabled")) and bool((settings.get("notify_feishu_webhook") or "").strip()),
            "quiet_active": is_in_quiet_hours(settings),
            "sent_count": sent_count,
            "failed_count": failed_count,
            "history": history,
        }
