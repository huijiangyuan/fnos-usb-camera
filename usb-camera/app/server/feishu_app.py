"""Feishu Open Platform self-built app client (media upload, cards, MP4) & pbbp2 WebSocket command bot."""

from __future__ import annotations

import base64
import collections
import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

FEISHU_API_BASE = "https://open.feishu.cn"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
AT_MENTION_RE = re.compile(r"@_user_\d+\s*")
BIND_CMD_RE = re.compile(r"^/(?:绑定|bind)(?:\s*(\d{6}))?$", re.IGNORECASE)


# ---- Lightweight Protobuf pbbp2 Wire Codec ----

def encode_varint(val: int) -> bytes:
    v = int(val) & 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def decode_varint(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while offset < len(data):
        b = data[offset]
        offset += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, offset
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def _encode_bytes_field(field_no: int, raw: bytes) -> bytes:
    if not raw:
        return b""
    return encode_varint((field_no << 3) | 2) + encode_varint(len(raw)) + raw


def _encode_uint64_field(field_no: int, val: int, omit_zero: bool = True) -> bytes:
    if omit_zero and val == 0:
        return b""
    return encode_varint((field_no << 3) | 0) + encode_varint(val)


def _decode_header_msg(raw: bytes) -> tuple[str, str]:
    key = ""
    value = ""
    off = 0
    while off < len(raw):
        tag, off = decode_varint(raw, off)
        fno, wtype = tag >> 3, tag & 0x7
        if wtype == 2:
            ln, off = decode_varint(raw, off)
            chunk = raw[off : off + ln]
            off += ln
            if fno == 1:
                key = chunk.decode("utf-8", errors="replace")
            elif fno == 2:
                value = chunk.decode("utf-8", errors="replace")
        elif wtype == 0:
            _, off = decode_varint(raw, off)
        elif wtype == 5:
            off += 4
        elif wtype == 1:
            off += 8
        else:
            break
    return key, value


def encode_pbbp2_frame(
    seq_id: int = 0,
    log_id: int = 0,
    service: int = 0,
    method: int = 0,
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
    payload_encoding: str = "",
    payload_type: str = "",
    payload: bytes = b"",
    log_id_new: int = 0,
) -> bytes:
    parts = [
        _encode_uint64_field(1, seq_id, omit_zero=True),
        _encode_uint64_field(2, log_id, omit_zero=True),
        _encode_uint64_field(3, service, omit_zero=True),
        _encode_uint64_field(4, method, omit_zero=False) if method else b"",
    ]
    hdr_items = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    for k, v in hdr_items:
        h_msg = _encode_bytes_field(1, str(k).encode("utf-8")) + _encode_bytes_field(2, str(v).encode("utf-8"))
        parts.append(_encode_bytes_field(5, h_msg))
    if payload_encoding:
        parts.append(_encode_bytes_field(6, payload_encoding.encode("utf-8")))
    if payload_type:
        parts.append(_encode_bytes_field(7, payload_type.encode("utf-8")))
    if payload:
        parts.append(_encode_bytes_field(8, payload))
    if log_id_new:
        parts.append(_encode_uint64_field(9, log_id_new, omit_zero=True))
    return b"".join(parts)


def decode_pbbp2_frame(raw: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {
        "seq_id": 0,
        "log_id": 0,
        "service": 0,
        "method": 0,
        "headers": {},
        "header_list": [],
        "payload_encoding": "",
        "payload_type": "",
        "payload": b"",
        "log_id_new": 0,
    }
    off = 0
    while off < len(raw):
        tag, off = decode_varint(raw, off)
        fno, wtype = tag >> 3, tag & 0x7
        if wtype == 0:
            val, off = decode_varint(raw, off)
            if fno == 1:
                out["seq_id"] = val
            elif fno == 2:
                out["log_id"] = val
            elif fno == 3:
                out["service"] = val
            elif fno == 4:
                out["method"] = val
            elif fno == 9:
                out["log_id_new"] = val
        elif wtype == 2:
            ln, off = decode_varint(raw, off)
            chunk = raw[off : off + ln]
            off += ln
            if fno == 5:
                k, v = _decode_header_msg(chunk)
                if k:
                    out["headers"][k] = v
                    out["header_list"].append((k, v))
            elif fno == 6:
                out["payload_encoding"] = chunk.decode("utf-8", errors="replace")
            elif fno == 7:
                out["payload_type"] = chunk.decode("utf-8", errors="replace")
            elif fno == 8:
                out["payload"] = chunk
        elif wtype == 5:
            off += 4
        elif wtype == 1:
            off += 8
        else:
            break
    return out


# ---- Feishu OpenAPI App Client ----

class FeishuAppClient:
    """Zero-dependency Feishu OpenAPI client for tenant token, media uploads, cards & chats."""

    _token_lock = threading.Lock()
    _token_cache: dict[tuple[str, str], tuple[str, float]] = {}

    def __init__(self, app_id: str, app_secret: str, timeout: float = 15.0) -> None:
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.timeout = max(3.0, float(timeout))

    def _get_tenant_token(self, force_refresh: bool = False) -> tuple[bool, str, str]:
        if not self.app_id or not self.app_secret:
            return False, "", "请填写飞书自建应用 App ID 与 App Secret"
        cache_key = (self.app_id, self.app_secret)
        now = time.monotonic()
        with self._token_lock:
            cached = self._token_cache.get(cache_key)
            if not force_refresh and cached and now < cached[1]:
                return True, cached[0], ""

        body = json.dumps({"app_id": self.app_id, "app_secret": self.app_secret}).encode("utf-8")
        req = urllib.request.Request(
            f"{FEISHU_API_BASE}/open-apis/auth/v3/tenant_access_token/internal",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "fnos-usb-camera/2.4",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            return False, "", f"获取飞书 tenant_access_token 失败 (HTTP {exc.code})"
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            return False, "", f"连接飞书开放平台失败: {exc}"

        if not isinstance(parsed, dict) or parsed.get("code") != 0 or not parsed.get("tenant_access_token"):
            msg = parsed.get("msg", "未知错误") if isinstance(parsed, dict) else "响应格式异常"
            return False, "", f"飞书应用鉴权失败: {msg}"

        tok = str(parsed["tenant_access_token"])
        expire_sec = max(120, int(parsed.get("expire", 7200) or 7200) - 300)
        with self._token_lock:
            self._token_cache[cache_key] = (tok, time.monotonic() + expire_sec)
        return True, tok, ""

    def _api_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        retry_auth: bool = True,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        ok, tok, err = self._get_tenant_token()
        if not ok:
            return False, None, err
        url = f"{FEISHU_API_BASE}{path}"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {tok}",
            "User-Agent": "fnos-usb-camera/2.4",
        }
        if data_bytes is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"

        for attempt in range(2):
            req = urllib.request.Request(url, data=data_bytes, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not isinstance(parsed, dict):
                    return False, None, "飞书接口返回非 JSON 响应"
                code = parsed.get("code", 0)
                if code in (99991663, 99991664, 99991661) and retry_auth:
                    ok2, tok2, err2 = self._get_tenant_token(force_refresh=True)
                    if ok2:
                        headers["Authorization"] = f"Bearer {tok2}"
                        retry_auth = False
                        continue
                    return False, None, err2
                return True, parsed, ""
            except urllib.error.HTTPError as exc:
                err_text = ""
                try:
                    err_text = exc.read().decode("utf-8", errors="replace")[:200]
                except OSError:
                    pass
                if exc.code == 401 and retry_auth:
                    ok2, tok2, err2 = self._get_tenant_token(force_refresh=True)
                    if ok2:
                        headers["Authorization"] = f"Bearer {tok2}"
                        retry_auth = False
                        continue
                if attempt == 0 and exc.code in (429, 500, 502, 503, 504):
                    time.sleep(0.6)
                    continue
                return False, None, f"飞书接口请求失败 (HTTP {exc.code}): {err_text or exc.reason}"
            except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
                if attempt == 0 and isinstance(exc, (urllib.error.URLError, OSError)):
                    time.sleep(0.6)
                    continue
                return False, None, f"连接飞书接口异常: {exc}"
        return False, None, "飞书接口请求失败"

    def _upload_multipart(
        self,
        path: str,
        fields: list[tuple[str, str]],
        file_field: str,
        filename: str,
        file_bytes: bytes,
        content_type: str,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        ok, tok, err = self._get_tenant_token()
        if not ok:
            return False, None, err
        boundary = f"----FnUsbCamFeishu{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for k, v in fields:
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
            )
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "media.bin")
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(file_bytes)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)

        url = f"{FEISHU_API_BASE}{path}"
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(len(body)),
                    "User-Agent": "fnos-usb-camera/2.4",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=max(self.timeout, 25.0)) as resp:
                    parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not isinstance(parsed, dict):
                    return False, None, "飞书媒体上传返回非 JSON"
                return True, parsed, ""
            except urllib.error.HTTPError as exc:
                err_text = ""
                try:
                    err_text = exc.read().decode("utf-8", errors="replace")[:180]
                except OSError:
                    pass
                if attempt == 0 and exc.code in (429, 500, 502, 503, 504):
                    time.sleep(0.6)
                    continue
                return False, None, f"飞书上传媒体失败 (HTTP {exc.code}): {err_text or exc.reason}"
            except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
                if attempt == 0 and isinstance(exc, (urllib.error.URLError, OSError)):
                    time.sleep(0.6)
                    continue
                return False, None, f"飞书上传媒体异常: {exc}"
        return False, None, "飞书上传媒体失败"

    def upload_image(self, jpeg_bytes: bytes, image_type: str = "message") -> tuple[bool, str, str]:
        if not jpeg_bytes:
            return False, "", "图片数据为空"
        ok, parsed, err = self._upload_multipart(
            "/open-apis/im/v1/images",
            fields=[("image_type", image_type)],
            file_field="image",
            filename="snapshot.jpg",
            file_bytes=jpeg_bytes,
            content_type="image/jpeg",
        )
        if not ok or parsed is None:
            return False, "", err
        if parsed.get("code") != 0:
            return False, "", f"飞书上传图片失败 ({parsed.get('code')}): {parsed.get('msg', '未知错误')}"
        key = str(((parsed.get("data") or {}).get("image_key")) or "")
        if not key:
            return False, "", "飞书未返回 image_key"
        return True, key, ""

    def upload_file(
        self,
        file_bytes: bytes,
        filename: str,
        file_type: str = "mp4",
        duration_ms: int = 5000,
    ) -> tuple[bool, str, str]:
        if not file_bytes or len(file_bytes) < 5:
            return False, "", "媒体文件为空"
        fields = [("file_type", file_type), ("file_name", filename or "alert.mp4")]
        if duration_ms > 0 and file_type in ("mp4", "opus"):
            fields.append(("duration", str(int(duration_ms))))
        ok, parsed, err = self._upload_multipart(
            "/open-apis/im/v1/files",
            fields=fields,
            file_field="file",
            filename=filename or "alert.mp4",
            file_bytes=file_bytes,
            content_type="video/mp4" if file_type == "mp4" else "application/octet-stream",
        )
        if not ok or parsed is None:
            return False, "", err
        if parsed.get("code") != 0:
            return False, "", f"飞书上传文件失败 ({parsed.get('code')}): {parsed.get('msg', '未知错误')}"
        key = str(((parsed.get("data") or {}).get("file_key")) or "")
        if not key:
            return False, "", "飞书未返回 file_key"
        return True, key, ""

    def list_chats(self, page_size: int = 50) -> tuple[bool, list[dict[str, str]], str]:
        sz = max(1, min(100, int(page_size or 50)))
        ok, parsed, err = self._api_request("GET", f"/open-apis/im/v1/chats?page_size={sz}")
        if not ok or parsed is None:
            return False, [], err
        if parsed.get("code") != 0:
            return False, [], f"获取飞书群列表失败 ({parsed.get('code')}): {parsed.get('msg', '未知错误')}"
        items = ((parsed.get("data") or {}).get("items")) or []
        out: list[dict[str, str]] = []
        for ch in items:
            if not isinstance(ch, dict) or not ch.get("chat_id"):
                continue
            out.append(
                {
                    "chat_id": str(ch["chat_id"]),
                    "name": str(ch.get("name") or ch["chat_id"]),
                    "description": str(ch.get("description") or ""),
                }
            )
        return True, out, ""

    def send_message(
        self,
        receive_id: str,
        msg_type: str,
        content_obj: dict[str, Any],
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str]:
        rid = (receive_id or "").strip()
        if not rid:
            return False, "缺少接收对象 ID (chat_id / open_id)"
        rtype = "open_id" if receive_id_type == "open_id" else "chat_id"
        body = {
            "receive_id": rid,
            "msg_type": msg_type,
            "content": json.dumps(content_obj, ensure_ascii=False),
        }
        ok, parsed, err = self._api_request(
            "POST",
            f"/open-apis/im/v1/messages?receive_id_type={urllib.parse.quote(rtype)}",
            payload=body,
        )
        if not ok or parsed is None:
            return False, err
        if parsed.get("code") != 0:
            return False, f"飞书发送失败 ({parsed.get('code')}): {parsed.get('msg', '未知错误')}"
        return True, "飞书消息发送成功"

    def reply_message(self, message_id: str, msg_type: str, content_obj: dict[str, Any]) -> tuple[bool, str]:
        mid = (message_id or "").strip()
        if not mid:
            return False, "缺少 message_id"
        body = {
            "msg_type": msg_type,
            "content": json.dumps(content_obj, ensure_ascii=False),
        }
        ok, parsed, err = self._api_request(
            "POST",
            f"/open-apis/im/v1/messages/{urllib.parse.quote(mid)}/reply",
            payload=body,
        )
        if not ok or parsed is None:
            return False, err
        if parsed.get("code") != 0:
            return False, f"飞书回复失败 ({parsed.get('code')}): {parsed.get('msg', '未知错误')}"
        return True, "飞书回复成功"

    @staticmethod
    def build_card(
        title: str,
        lines: list[str],
        header_template: str = "red",
        image_key: str = "",
        footer_text: str = "来自飞牛 fnOS · USB 摄像头监控台",
    ) -> dict[str, Any]:
        elements: list[dict[str, Any]] = [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
        ]
        if image_key:
            elements.append(
                {
                    "tag": "img",
                    "img_key": image_key,
                    "alt": {"tag": "plain_text", "content": title},
                    "mode": "fit_horizontal",
                }
            )
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer_text}]})
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        }

    @staticmethod
    def build_menu_card(
        title: str,
        lines: list[str],
        header_template: str = "blue",
        footer_text: str = "点击下方按钮可直接执行；也可发送 /抓拍 /status /帮助 /菜单",
    ) -> dict[str, Any]:
        """Build Feishu Card JSON 2.0 interactive menu card with clickable callback buttons."""

        def make_btn(label: str, cmd: str, btn_type: str = "default") -> dict[str, Any]:
            return {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": btn_type,
                "width": "fill",
                "behaviors": [{"type": "callback", "value": {"cmd": cmd}}],
            }

        def make_row(specs: list[tuple[str, str, str]]) -> dict[str, Any]:
            return {
                "tag": "column_set",
                "flex_mode": "bisect",
                "horizontal_spacing": "8px",
                "margin": "8px 0px 0px 0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [make_btn(lbl, cmd, btype)],
                    }
                    for lbl, cmd, btype in specs
                ],
            }

        elements: list[dict[str, Any]] = []
        if lines:
            elements.append({"tag": "markdown", "content": "\n".join(lines)})
        elements.append(
            make_row(
                [
                    ("📷 实时抓拍", "/抓拍", "primary"),
                    ("📊 系统状态", "/status", "default"),
                    ("📅 今日动态", "/今日", "default"),
                ]
            )
        )
        elements.append(
            make_row(
                [
                    ("🛡️ 开启布防+AI", "/布防 ai", "primary"),
                    ("🔓 一键撤防", "/撤防", "danger"),
                ]
            )
        )
        elements.append(
            make_row(
                [
                    ("⏺️ 开始录像", "/录像", "default"),
                    ("⏹️ 停止录像", "/停录", "default"),
                ]
            )
        )
        if footer_text:
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"<font color='grey'>{footer_text}</font>",
                }
            )
        return {
            "schema": "2.0",
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_template,
                "title": {"tag": "plain_text", "content": title},
            },
            "body": {"elements": elements},
        }

    def send_alert_card(
        self,
        receive_id: str,
        receive_id_type: str,
        title: str,
        lines: list[str],
        header_template: str = "red",
        jpeg_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        image_key = ""
        img_err = ""
        if jpeg_bytes:
            img_ok, image_key, img_err = self.upload_image(jpeg_bytes)
            if not img_ok:
                image_key = ""
        card = self.build_card(title, lines, header_template=header_template, image_key=image_key)
        ok, err = self.send_message(receive_id, "interactive", card, receive_id_type=receive_id_type)
        if not ok:
            return {"channel": "feishu_app", "ok": False, "image_sent": False, "message": err}
        if image_key:
            return {"channel": "feishu_app", "ok": True, "image_sent": True, "message": "飞书应用图文卡片发送成功"}
        suffix = f"（文字卡片已发送，附图失败: {img_err}）" if img_err else ""
        return {"channel": "feishu_app", "ok": True, "image_sent": False, "message": f"飞书应用卡片发送成功{suffix}"}

    def send_alert_video(
        self,
        receive_id: str,
        receive_id_type: str,
        filename: str,
        mp4_bytes: bytes,
        cover_jpeg: bytes | None = None,
        duration_ms: int = 5000,
    ) -> tuple[bool, str]:
        ok_f, file_key, f_err = self.upload_file(mp4_bytes, filename=filename, file_type="mp4", duration_ms=duration_ms)
        if not ok_f:
            return False, f_err
        cover_key = ""
        if cover_jpeg:
            ok_c, cover_key, _ = self.upload_image(cover_jpeg)
            if not ok_c:
                cover_key = ""
        if cover_key:
            ok_m, _m_err = self.send_message(
                receive_id,
                "media",
                {"file_key": file_key, "image_key": cover_key},
                receive_id_type=receive_id_type,
            )
            if ok_m:
                return True, "飞书应用短视频发送成功"
        ok_file, file_err = self.send_message(
            receive_id,
            "file",
            {"file_key": file_key},
            receive_id_type=receive_id_type,
        )
        if ok_file:
            return True, "飞书应用视频文件发送成功"
        return False, file_err


# ---- Minimal Stdlib TLS WebSocket Client & Feishu Bot Runner ----

class _WsClient:
    """Minimal RFC6455 TLS/plain WebSocket client over Python stdlib socket."""

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("wss", "ws"):
            raise ValueError(f"不支持的 WebSocket 协议: {parsed.scheme}")
        host = parsed.hostname or ""
        if not host:
            raise ValueError("WebSocket URL 缺少主机名")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            self.sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self.sock = raw_sock
        self.sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = host if (port in (80, 443) and parsed.port is None) else f"{host}:{port}"
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            "User-Agent: fnos-usb-camera/2.4",
            "\r\n",
        ]
        self.sock.sendall("\r\n".join(req_lines).encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket 握手连接意外关闭")
            buf.extend(chunk)
            if len(buf) > 32768:
                raise ConnectionError("WebSocket 握手响应头过大")
        hdr_end = buf.index(b"\r\n\r\n")
        head_raw = bytes(buf[:hdr_end]).decode("latin-1")
        self._rx_buf = bytearray(buf[hdr_end + 4 :])
        lines = head_raw.split("\r\n")
        if "101" not in lines[0]:
            raise ConnectionError(f"WebSocket 握手失败: {lines[0]}")
        self._send_lock = threading.Lock()
        self.sock.settimeout(5.0)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        ln = len(payload)
        head = bytearray([0x80 | (opcode & 0x0F)])
        if ln < 126:
            head.append(0x80 | ln)
        elif ln <= 65535:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", ln))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", ln))
        head.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(bytes(head) + masked)

    def read_frame(self) -> tuple[int, bytes] | None:
        assembled = bytearray()
        msg_opcode = 0
        while True:
            hdr = self._recv_exact(2)
            fin = (hdr[0] & 0x80) != 0
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            ln = hdr[1] & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(ln) if ln else b""
            if masked and payload:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode in (0x8, 0x9, 0xA):
                return opcode, payload
            if opcode != 0:
                msg_opcode = opcode
                assembled = bytearray(payload)
            else:
                assembled.extend(payload)
            if fin:
                return msg_opcode or 0x2, bytes(assembled)

    def close(self) -> None:
        try:
            self.send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def negotiate_ws_endpoint(app_id: str, app_secret: str, timeout: float = 10.0) -> tuple[str, dict[str, Any]]:
    body = json.dumps({"AppID": app_id.strip(), "AppSecret": app_secret.strip()}).encode("utf-8")
    req = urllib.request.Request(
        f"{FEISHU_API_BASE}/callback/ws/endpoint",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "locale": "zh",
            "User-Agent": "fnos-usb-camera/2.4",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict) or parsed.get("code") != 0:
        msg = parsed.get("msg", "协商长连接地址失败") if isinstance(parsed, dict) else "响应格式异常"
        raise ValueError(f"飞书长连接认证失败: {msg}")
    data = parsed.get("data") or {}
    ws_url = str(data.get("URL") or "").strip()
    if not ws_url:
        raise ValueError("飞书未返回长连接 URL")
    client_cfg = data.get("ClientConfig") or {}
    return ws_url, client_cfg if isinstance(client_cfg, dict) else {}


class FeishuBotRunner:
    """Manages optional Feishu Open Platform WebSocket long-connection for slash commands."""

    def __init__(self, storage: Any, streams: Any) -> None:
        self.storage = storage
        self.streams = streams
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: _WsClient | None = None
        self._cred_sig: tuple[str, str] = ("", "")
        self._enabled = False
        self._connected = False
        self._state = "stopped"  # stopped | connecting | connected | error
        self._last_error = ""
        self._connected_at = 0.0
        self._commands_handled = 0
        self._last_command = ""
        self._recent_commands: collections.deque[dict[str, Any]] = collections.deque(maxlen=15)
        self._seen_events: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._frag_cache: dict[str, tuple[float, list[bytes | None]]] = {}
        self._bind_code: str = ""
        self._bind_expires_at: float = 0.0
        self._bind_session_id: str = ""
        self._last_bind_result: dict[str, Any] | None = None

    def create_bind_code(self, ttl_sec: int = 300) -> dict[str, Any]:
        ttl = max(30, min(900, int(ttl_sec or 300)))
        code = f"{secrets.randbelow(900000) + 100000}"
        sid = secrets.token_hex(6)
        exp = time.time() + ttl
        with self._lock:
            self._bind_code = code
            self._bind_expires_at = exp
            self._bind_session_id = sid
            self._last_bind_result = None
        return {
            "session_id": sid,
            "code": code,
            "command": f"/绑定 {code}",
            "expires_in": ttl,
            "expires_at": int(exp),
        }

    def get_bind_status(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            active = bool(self._bind_code and self._bind_expires_at > now)
            rem = max(0, int(self._bind_expires_at - now)) if active else 0
            res = dict(self._last_bind_result) if self._last_bind_result else None
            return {
                "active": active,
                "session_id": self._bind_session_id,
                "remaining_sec": rem,
                "bound": res is not None,
                "result": res,
            }

    def _consume_bind_code(self, candidate: str) -> tuple[bool, str, str]:
        cand = (candidate or "").strip()
        now = time.time()
        with self._lock:
            if not self._bind_code:
                return False, "", "当前未开启配对窗口，请在设置页点击「自动配对绑定」生成新口令"
            if now > self._bind_expires_at:
                self._bind_code = ""
                self._bind_expires_at = 0.0
                return False, "", "配对口令已过期，请回到设置页重新生成 6 位配对码"
            if not cand or not hmac.compare_digest(self._bind_code, cand):
                return False, "", "配对码不匹配，请核对设置页当前显示的 6 位数字口令"
            sid = self._bind_session_id
            self._bind_code = ""
            self._bind_expires_at = 0.0
            return True, sid, ""

    def sync(self, settings: dict[str, Any]) -> None:
        enabled = bool(settings.get("notify_feishu_bot_enabled", False))
        app_id = str(settings.get("notify_feishu_app_id") or "").strip()
        app_secret = str(settings.get("notify_feishu_app_secret") or "").strip()
        active = enabled and bool(app_id) and bool(app_secret)
        new_sig = (app_id, app_secret) if active else ("", "")

        with self._lock:
            same = (self._enabled == active) and (self._cred_sig == new_sig)
            if same and (not active or (self._thread and self._thread.is_alive())):
                return
            self._stop_locked()
            self._enabled = active
            self._cred_sig = new_sig
            if not active:
                self._state = "stopped"
                if enabled and (not app_id or not app_secret):
                    self._last_error = "请先填写飞书应用 App ID 与 App Secret"
                else:
                    self._last_error = ""
                return
            self._stop_evt.clear()
            self._state = "connecting"
            self._last_error = ""
            self._thread = threading.Thread(target=self._run_loop, args=(app_id, app_secret), daemon=True)
            self._thread.start()

    def _stop_locked(self) -> None:
        self._stop_evt.set()
        ws = self._ws
        self._ws = None
        self._connected = False
        if ws is not None:
            ws.close()
        th = self._thread
        self._thread = None
        if th is not None and th is not threading.current_thread():
            th.join(timeout=2.0)

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._state = "stopped"
            self._stop_locked()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "connected": self._connected,
                "state": self._state,
                "last_error": self._last_error,
                "connected_at": int(self._connected_at) if self._connected_at else 0,
                "commands_handled": self._commands_handled,
                "last_command": self._last_command,
                "recent_commands": list(self._recent_commands),
            }

    def _record_cmd(self, cmd_text: str, sender: str, ok: bool, detail: str) -> None:
        with self._lock:
            self._commands_handled += 1
            self._last_command = cmd_text[:80]
            self._recent_commands.appendleft(
                {
                    "ts": int(time.time()),
                    "time_str": _dt.datetime.now().strftime("%H:%M:%S"),
                    "command": cmd_text[:80],
                    "sender": sender[:40],
                    "ok": bool(ok),
                    "detail": detail[:120],
                }
            )

    def _run_loop(self, app_id: str, app_secret: str) -> None:
        backoff = 3.0
        while not self._stop_evt.is_set():
            ws: _WsClient | None = None
            try:
                with self._lock:
                    self._state = "connecting"
                ws_url, cfg = negotiate_ws_endpoint(app_id, app_secret, timeout=10.0)
                parsed_q = urllib.parse.parse_qs(urllib.parse.urlsplit(ws_url).query)
                service_id = int((parsed_q.get("service_id", ["0"])[0]) or 0)
                ping_interval = max(15.0, float(cfg.get("PingInterval", 120) or 120))
                ws = _WsClient(ws_url, timeout=12.0)
                with self._lock:
                    if self._stop_evt.is_set():
                        ws.close()
                        return
                    self._ws = ws
                    self._connected = True
                    self._state = "connected"
                    self._last_error = ""
                    self._connected_at = time.time()
                backoff = 3.0

                last_ping = time.monotonic()
                while not self._stop_evt.is_set():
                    now_mono = time.monotonic()
                    if (now_mono - last_ping) >= ping_interval:
                        ping_bytes = encode_pbbp2_frame(
                            seq_id=0,
                            log_id=0,
                            service=service_id,
                            method=0,
                            headers={"type": "ping"},
                        )
                        ws.send_frame(0x2, ping_bytes)
                        last_ping = now_mono
                    try:
                        frame = ws.read_frame()
                    except socket.timeout:
                        continue
                    if frame is None:
                        break
                    opcode, raw = frame
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        ws.send_frame(0xA, raw)
                        continue
                    if opcode != 0x2 or not raw:
                        continue
                    pb = decode_pbbp2_frame(raw)
                    method = pb["method"]
                    hdrs = pb["headers"]
                    if method == 0:
                        if hdrs.get("type") == "pong" and pb["payload"]:
                            try:
                                pc = json.loads(pb["payload"].decode("utf-8"))
                                if isinstance(pc, dict) and pc.get("PingInterval"):
                                    ping_interval = max(15.0, float(pc["PingInterval"]))
                            except Exception:
                                pass
                        continue
                    if method == 1:
                        assembled = self._reassemble_fragment(pb)
                        if assembled is None:
                            continue
                        t0 = time.monotonic()
                        is_card = hdrs.get("type") == "card"
                        if not is_card:
                            try:
                                peek = json.loads(assembled.decode("utf-8", errors="ignore"))
                                if isinstance(peek, dict) and (peek.get("header") or {}).get("event_type") == "card.action.trigger":
                                    is_card = True
                            except Exception:
                                pass
                        resp_data_b64 = ""
                        if is_card:
                            card_resp = self.handle_card_callback(
                                assembled,
                                client=FeishuAppClient(app_id, app_secret),
                                async_exec=True,
                            )
                            resp_data_b64 = base64.b64encode(
                                json.dumps(card_resp, ensure_ascii=False).encode("utf-8")
                            ).decode("ascii")
                        else:
                            threading.Thread(
                                target=self._safe_handle_event,
                                args=(assembled, app_id, app_secret),
                                daemon=True,
                            ).start()
                        biz_rt = str(max(1, int((time.monotonic() - t0) * 1000)))
                        ack_hdrs = list(pb["header_list"]) + [("biz_rt", biz_rt)]
                        ack = encode_pbbp2_frame(
                            seq_id=pb["seq_id"],
                            log_id=pb["log_id"],
                            service=pb["service"],
                            method=pb["method"],
                            headers=ack_hdrs,
                            payload_encoding=pb["payload_encoding"],
                            payload_type=pb["payload_type"],
                            payload=json.dumps({"code": 200, "headers": {}, "data": resp_data_b64}).encode("utf-8"),
                            log_id_new=pb["log_id_new"],
                        )
                        ws.send_frame(0x2, ack)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:180]
                    self._state = "error"
            finally:
                with self._lock:
                    self._connected = False
                    if self._ws is ws:
                        self._ws = None
                if ws is not None:
                    ws.close()
            if self._stop_evt.wait(backoff):
                break
            backoff = min(60.0, backoff * 1.8)

    def _reassemble_fragment(self, pb: dict[str, Any]) -> bytes | None:
        hdrs = pb["headers"]
        try:
            total = int(hdrs.get("sum", "1") or 1)
            seq = int(hdrs.get("seq", "0") or 0)
        except ValueError:
            return pb["payload"]
        if total <= 1:
            return pb["payload"]
        msg_id = hdrs.get("message_id") or str(pb["seq_id"])
        now = time.monotonic()
        with self._lock:
            stale = [k for k, (ts, _arr) in self._frag_cache.items() if (now - ts) > 30.0]
            for k in stale:
                self._frag_cache.pop(k, None)
            entry = self._frag_cache.get(msg_id)
            if entry is None or len(entry[1]) != total:
                buf: list[bytes | None] = [None] * total
            else:
                buf = entry[1]
            if 0 <= seq < total:
                buf[seq] = pb["payload"]
            self._frag_cache[msg_id] = (now, buf)
            if all(part is not None for part in buf):
                self._frag_cache.pop(msg_id, None)
                return b"".join(part for part in buf if part is not None)
        return None

    def _safe_handle_event(self, payload: bytes, app_id: str, app_secret: str) -> None:
        try:
            client = FeishuAppClient(app_id, app_secret)
            self.handle_event_payload(payload, client=client)
        except Exception:
            pass

    def _is_duplicate_event(self, event_id: str) -> bool:
        if not event_id:
            return False
        with self._lock:
            if event_id in self._seen_events:
                return True
            self._seen_events[event_id] = time.monotonic()
            while len(self._seen_events) > 512:
                self._seen_events.popitem(last=False)
            return False

    def _is_sender_allowed(self, settings: dict[str, Any], chat_id: str, open_id: str, chat_type: str) -> bool:
        raw_allow = str(settings.get("notify_feishu_bot_allowed_ids") or "").strip()
        if raw_allow:
            allow_set = {tok.strip() for tok in re.split(r"[\s,;]+", raw_allow) if tok.strip()}
            return bool((chat_id and chat_id in allow_set) or (open_id and open_id in allow_set))
        target_id = str(settings.get("notify_feishu_app_chat_id") or "").strip()
        if chat_type == "p2p":
            return True if not target_id else (open_id == target_id or chat_id == target_id)
        return bool(target_id and chat_id == target_id)

    def handle_event_payload(self, payload: bytes | str, client: FeishuAppClient | None = None) -> dict[str, Any]:
        """Parse im.message.receive_v1 JSON event, enforce permissions, execute slash command and reply."""
        raw_text = payload.decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else str(payload)
        evt = json.loads(raw_text)
        header = evt.get("header") or {}
        event_id = str(header.get("event_id") or "")
        event_type = str(header.get("event_type") or "")
        if event_type != "im.message.receive_v1":
            return {"handled": False, "reason": f"ignored event_type={event_type}"}
        if self._is_duplicate_event(event_id):
            return {"handled": False, "reason": "duplicate event"}

        body = evt.get("event") or {}
        sender = body.get("sender") or {}
        if sender.get("sender_type") == "app":
            return {"handled": False, "reason": "ignore bot self message"}
        sender_id_obj = sender.get("sender_id") or {}
        open_id = str(sender_id_obj.get("open_id") or "").strip()
        msg = body.get("message") or {}
        message_id = str(msg.get("message_id") or "").strip()
        chat_id = str(msg.get("chat_id") or "").strip()
        chat_type = str(msg.get("chat_type") or "").strip()
        if msg.get("message_type") != "text":
            return {"handled": False, "reason": "non-text message"}

        settings = self.storage.get_settings()
        if client is None:
            client = FeishuAppClient(
                str(settings.get("notify_feishu_app_id") or ""),
                str(settings.get("notify_feishu_app_secret") or ""),
            )

        try:
            content_obj = json.loads(msg.get("content") or "{}")
        except json.JSONDecodeError:
            content_obj = {}
        text = AT_MENTION_RE.sub("", str(content_obj.get("text") or "")).strip()

        def reply_card(title: str, lines: list[str], tpl: str = "blue", image_key: str = "") -> None:
            card = FeishuAppClient.build_card(title, lines, header_template=tpl, image_key=image_key)
            if message_id:
                client.reply_message(message_id, "interactive", card)
            elif chat_id:
                client.send_message(chat_id, "interactive", card, receive_id_type="chat_id")

        if text.lower().startswith(("/绑定", "/bind")):
            m_bind = BIND_CMD_RE.match(text)
            if not m_bind or not m_bind.group(1):
                reply_card(
                    "配对口令格式不正确",
                    [
                        "- 请完整发送设置页生成的 6 位口令，例如：`/绑定 123456`",
                        "- 请先在飞牛「USB 摄像头 → 设置 → 报警与飞书」点击「自动配对绑定」",
                    ],
                    tpl="orange",
                )
                self._record_cmd(text, open_id or chat_id, False, "配对口令格式不完整")
                return {"handled": True, "command": "/绑定", "ok": False}

            ok_bind, sid, bind_err = self._consume_bind_code(m_bind.group(1))
            if not ok_bind:
                reply_card("配对绑定未生效", [f"- {bind_err}"], tpl="orange")
                self._record_cmd(text, open_id or chat_id, False, bind_err)
                return {"handled": True, "command": "/绑定", "ok": False}

            if chat_type == "p2p" and open_id:
                target_type, target_id, target_desc = "open_id", open_id, "个人私聊"
            else:
                target_type, target_id, target_desc = "chat_id", chat_id, "飞书群聊"

            existing_allow = [
                tok.strip()
                for tok in re.split(r"[\s,;]+", str(settings.get("notify_feishu_bot_allowed_ids") or ""))
                if tok.strip()
            ]
            for cand_id in (target_id, open_id):
                if cand_id and cand_id not in existing_allow:
                    existing_allow.append(cand_id)
            merged_allow = ",".join(existing_allow)

            self.storage.update_settings(
                {
                    "notify_feishu_app_enabled": True,
                    "notify_feishu_app_receive_type": target_type,
                    "notify_feishu_app_chat_id": target_id,
                    "notify_feishu_bot_allowed_ids": merged_allow,
                }
            )
            with self._lock:
                self._last_bind_result = {
                    "session_id": sid,
                    "ts": int(time.time()),
                    "receive_type": target_type,
                    "receive_id": target_id,
                    "chat_type": chat_type,
                    "target_desc": target_desc,
                }
            menu_card = FeishuAppClient.build_menu_card(
                "绑定成功 · USB 摄像头快捷菜单",
                [
                    f"- **接收目标类型**：{target_desc} (`{target_type}`)",
                    f"- **目标 ID**：`{target_id}`",
                    "- **指令白名单**：已自动放行当前会话与操作者",
                    "- **快捷操作**：直接点击下方功能按钮，或随时发送 `/help` / `/菜单` 唤出本菜单",
                ],
                header_template="green",
            )
            if message_id:
                client.reply_message(message_id, "interactive", menu_card)
            elif chat_id:
                client.send_message(chat_id, "interactive", menu_card, receive_id_type="chat_id")
            self._record_cmd("/绑定 ******", open_id or chat_id, True, f"已自动绑定 {target_desc} {target_id}")
            return {"handled": True, "command": "/绑定", "ok": True, "receive_type": target_type, "receive_id": target_id}

        if not self._is_sender_allowed(settings, chat_id, open_id, chat_type):
            return {"handled": False, "reason": "sender not in whitelist"}

        if not text.startswith("/"):
            return {"handled": False, "reason": "not a slash command"}

        return self._execute_slash_command(
            text=text,
            open_id=open_id,
            chat_id=chat_id,
            message_id=message_id,
            settings=settings,
            client=client,
        )

    def handle_card_callback(
        self,
        payload: bytes | str,
        client: FeishuAppClient | None = None,
        async_exec: bool = True,
    ) -> dict[str, Any]:
        """Handle Feishu card.action.trigger long-connection callback within 3s and execute action."""
        raw_text = payload.decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else str(payload)
        try:
            evt = json.loads(raw_text)
        except json.JSONDecodeError:
            return {"toast": {"type": "error", "content": "卡片回调报文解析失败"}}
        header = evt.get("header") or {}
        event_id = str(header.get("event_id") or "")
        event_type = str(header.get("event_type") or "")
        if event_type and event_type != "card.action.trigger":
            return {"toast": {"type": "info", "content": "已忽略非卡片回调事件"}}
        if self._is_duplicate_event(event_id):
            return {"toast": {"type": "info", "content": "请求已受理，请勿重复点击"}}

        body = evt.get("event") or {}
        operator = body.get("operator") or {}
        open_id = str(operator.get("open_id") or "").strip()
        ctx = body.get("context") or {}
        chat_id = str(ctx.get("open_chat_id") or "").strip()
        action = body.get("action") or {}
        raw_val = action.get("value")
        if isinstance(raw_val, str):
            try:
                raw_val = json.loads(raw_val)
            except json.JSONDecodeError:
                raw_val = {"cmd": raw_val}
        val_obj = raw_val if isinstance(raw_val, dict) else {}
        cmd_text = str(val_obj.get("cmd") or "").strip()
        if not cmd_text:
            return {"toast": {"type": "warning", "content": "未识别的菜单动作"}}

        settings = self.storage.get_settings()
        if client is None:
            client = FeishuAppClient(
                str(settings.get("notify_feishu_app_id") or ""),
                str(settings.get("notify_feishu_app_secret") or ""),
            )

        chat_type = "group" if chat_id else "p2p"
        if not (
            self._is_sender_allowed(settings, chat_id, open_id, chat_type)
            or self._is_sender_allowed(settings, chat_id, open_id, "p2p")
        ):
            return {"toast": {"type": "warning", "content": "无操作权限，请先在设置页完成配对或加入白名单"}}

        target_chat = chat_id or str(settings.get("notify_feishu_app_chat_id") or "").strip()
        base_cmd = cmd_text.split()[0].lower()

        def run_action() -> None:
            self._execute_slash_command(
                text=cmd_text,
                open_id=open_id,
                chat_id=target_chat,
                message_id="",
                settings=settings,
                client=client,
            )

        if async_exec:
            threading.Thread(target=run_action, daemon=True).start()
        else:
            run_action()

        toast_map = {
            "/抓拍": "正在抓拍实时画面，请稍候...",
            "/status": "正在查询系统状态...",
            "/今日": "正在汇总今日事件...",
            "/布防": "正在开启监控布防...",
            "/撤防": "正在关闭监控布防...",
            "/录像": "正在启动手动录像...",
            "/停录": "正在停止录像并保存...",
        }
        return {"toast": {"type": "info", "content": toast_map.get(base_cmd, f"正在执行 {base_cmd} ...")}}

    def _execute_slash_command(
        self,
        text: str,
        open_id: str,
        chat_id: str,
        message_id: str,
        settings: dict[str, Any],
        client: FeishuAppClient,
    ) -> dict[str, Any]:
        tokens = text.split()
        cmd = tokens[0].lower()
        args = tokens[1:]

        def reply_card(title: str, lines: list[str], tpl: str = "blue", image_key: str = "") -> None:
            card = FeishuAppClient.build_card(title, lines, header_template=tpl, image_key=image_key)
            self._dispatch_reply_card(client, card, message_id=message_id, chat_id=chat_id, open_id=open_id)

        try:
            if cmd in ("/帮助", "/help", "/菜单", "/menu"):
                lines = [
                    "点击下方快捷按钮直接操作，或发送文字指令：",
                    "- `/抓拍` · `/status` · `/今日` · `/布防 ai` · `/撤防` · `/录像` · `/停录` · `/绑定 <6位码>`",
                ]
                menu_card = FeishuAppClient.build_menu_card("USB 摄像头快捷功能菜单", lines, header_template="blue")
                self._dispatch_reply_card(client, menu_card, message_id=message_id, chat_id=chat_id, open_id=open_id)
                self._record_cmd(text, open_id or chat_id, True, "已发送功能菜单卡片")
                return {"handled": True, "command": cmd}

            cams = self.streams.get_cameras(force=False).get("cameras", [])
            if cmd in ("/抓拍", "/snapshot", "/snap"):
                if not cams:
                    reply_card("实时抓拍失败", ["- 当前未检测到可用的 USB 摄像头设备"], tpl="orange")
                    self._record_cmd(text, open_id or chat_id, False, "无可用摄像头")
                    return {"handled": True, "command": cmd, "ok": False}
                target_cam = self._pick_camera(cams, settings, args[0] if args else "")
                snap = self.streams.capture_snapshot(device=target_cam["device"], save_to_nas=False)
                ok_up, img_key, up_err = client.upload_image(snap["bytes"])
                if ok_up and img_key:
                    now_str = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    reply_card(
                        f"实时抓拍 · {target_cam['name']}",
                        [f"- 设备：`{target_cam['device']}`", f"- 时间：{now_str}"],
                        tpl="green",
                        image_key=img_key,
                    )
                    self._record_cmd(text, open_id or chat_id, True, f"抓拍并回复 {target_cam['device']}")
                else:
                    reply_card("抓拍上传失败", [f"- 设备：`{target_cam['device']}`", f"- 原因：{up_err}"], tpl="red")
                    self._record_cmd(text, open_id or chat_id, False, up_err)
                return {"handled": True, "command": cmd}

            if cmd in ("/info", "/status", "/状态"):
                summary = self.streams.status_summary()
                quota = self.storage.get_quota_stats()
                tl = self.storage.list_timeline(date_str=_dt.datetime.now().strftime("%Y-%m-%d"), limit=1, offset=0)
                cnts = tl.get("counts") or {}
                cam_lines = [
                    f"• {c['name']} (`{c['device']}`)" for c in cams
                ] or ["• 未接入可用摄像头"]
                lines = [
                    f"- **在线摄像头 ({len(cams)})**：",
                    *cam_lines,
                    f"- **采集状态**：活跃进程 {summary['active_ffmpeg_count']} 个（{'空闲 0 占用' if summary['idle_zero_cpu'] else '运行中'}）",
                    f"- **移动侦测 / 后台布防**：{'开启' if settings.get('motion_enabled') else '关闭'} / {'开启' if settings.get('motion_background_armed') else '关闭'}",
                    f"- **AI 识别**：{'开启' if settings.get('ai_enabled') else '关闭'} · 定时录像：{'开启' if settings.get('record_schedule_enabled') else '关闭'}",
                    f"- **今日记录**：共 {cnts.get('all', 0)} 条（人形 {cnts.get('ai_person', 0)} / 宠物 {cnts.get('ai_pet', 0)} / 移动 {cnts.get('motion', 0)} / 抓拍 {cnts.get('snapshot', 0)}）",
                    f"- **存储空间**：录像已用 {quota.get('total_gb', 0)} GB（{quota.get('clip_count', 0)} 段），分区剩余 {quota.get('free_gb', '-')} GB",
                ]
                reply_card("USB 摄像头系统状态", lines, tpl="blue")
                self._record_cmd(text, open_id or chat_id, True, "查询系统状态")
                return {"handled": True, "command": cmd}

            if cmd in ("/布防", "/arm"):
                patch: dict[str, Any] = {"motion_enabled": True, "motion_background_armed": True}
                want_ai = any(a.lower() == "ai" for a in args)
                ai_note = ""
                if want_ai:
                    if self.streams.ai_manager.is_ready():
                        patch["ai_enabled"] = True
                        ai_note = "（已同步开启 AI 识别）"
                    else:
                        ai_note = "（AI 引擎尚未就绪，仅开启移动侦测）"
                self.streams.apply_settings(patch)
                reply_card(
                    "已开启监控布防",
                    [f"- 状态：移动侦测 + 后台持续布防已生效{ai_note}", f"- 指令来源：`{open_id or chat_id}`"],
                    tpl="green",
                )
                self._record_cmd(text, open_id or chat_id, True, f"开启布防{ai_note}")
                return {"handled": True, "command": cmd}

            if cmd in ("/撤防", "/disarm"):
                self.streams.apply_settings({"motion_enabled": False, "motion_background_armed": False})
                reply_card(
                    "已撤销监控布防",
                    ["- 状态：移动侦测与后台持续布防已关闭（无观看者时将自动回归 0 占用）"],
                    tpl="grey",
                )
                self._record_cmd(text, open_id or chat_id, True, "已撤防")
                return {"handled": True, "command": cmd}

            if cmd in ("/录像", "/rec", "/record", "/停录"):
                if not cams:
                    reply_card("录像操作失败", ["- 当前未检测到可用的 USB 摄像头设备"], tpl="orange")
                    return {"handled": True, "command": cmd, "ok": False}
                target_cam = self._pick_camera(cams, settings, args[0] if args and args[0].lower() not in ("stop", "停", "start") else "")
                is_stop = (cmd == "/停录") or any(a.lower() in ("stop", "停", "off") for a in args)
                if is_stop:
                    sess = self.streams.get_session(target_cam["device"])
                    if sess:
                        res = sess.stop_manual_recording(stop_any=True)
                        reply_card("已停止录像", [f"- 设备：{target_cam['name']} (`{target_cam['device']}`)", f"- 文件：`{res.get('filename') or '-'}`"], tpl="grey")
                    else:
                        reply_card("当前未在录像", [f"- 设备：{target_cam['name']} (`{target_cam['device']}`) 未开启活动录像"], tpl="blue")
                    self._record_cmd(text, open_id or chat_id, True, "停止录像")
                else:
                    sess = self.streams.get_or_create_session(target_cam["device"])
                    sess.start_manual_recording()
                    reply_card("已开始手动录像", [f"- 设备：{target_cam['name']} (`{target_cam['device']}`)", "- 提示：发送 `/停录` 或 `/录像 stop` 可结束并保存到时间轴"], tpl="red")
                    self._record_cmd(text, open_id or chat_id, True, "开始录像")
                return {"handled": True, "command": cmd}

            if cmd in ("/今日", "/events", "/timeline"):
                today = _dt.datetime.now().strftime("%Y-%m-%d")
                tl = self.storage.list_timeline(date_str=today, limit=5, offset=0)
                cnts = tl.get("counts") or {}
                items = tl.get("items") or []
                lines = [
                    f"- 今日统计（{today}）：共 {cnts.get('all', 0)} 条（人形 {cnts.get('ai_person', 0)} / 宠物 {cnts.get('ai_pet', 0)} / 移动 {cnts.get('motion', 0)} / 抓拍 {cnts.get('snapshot', 0)}）",
                ]
                for it in items:
                    ts_txt = _dt.datetime.fromtimestamp(float(it.get("start_ts", 0) or 0)).strftime("%H:%M:%S")
                    lines.append(f"• `{ts_txt}` [{it.get('trigger', it.get('kind'))}] {it.get('filename')}")
                if not items:
                    lines.append("• 今日暂无录像或抓拍记录")
                reply_card("今日事件动态", lines, tpl="blue")
                self._record_cmd(text, open_id or chat_id, True, "查询今日事件")
                return {"handled": True, "command": cmd}

            reply_card("未识别的指令", [f"- 收到：`{text}`", "- 发送 `/帮助` 查看全部可用控制指令"], tpl="orange")
            self._record_cmd(text, open_id or chat_id, False, "未识别指令")
            return {"handled": True, "command": cmd, "unknown": True}
        except Exception as exc:
            self._record_cmd(text, open_id or chat_id, False, str(exc))
            reply_card("指令执行异常", [f"- 错误信息：{exc}"], tpl="red")
            return {"handled": True, "command": cmd, "error": str(exc)}

    @staticmethod
    def _dispatch_reply_card(
        client: FeishuAppClient,
        card: dict[str, Any],
        message_id: str = "",
        chat_id: str = "",
        open_id: str = "",
    ) -> None:
        if message_id:
            client.reply_message(message_id, "interactive", card)
        elif chat_id:
            rtype = "open_id" if chat_id.startswith("ou_") else "chat_id"
            client.send_message(chat_id, "interactive", card, receive_id_type=rtype)
        elif open_id:
            client.send_message(open_id, "interactive", card, receive_id_type="open_id")

    @staticmethod
    def _pick_camera(cams: list[dict[str, Any]], settings: dict[str, Any], hint: str = "") -> dict[str, Any]:
        h = (hint or "").strip()
        if h:
            if h.isdigit():
                idx = int(h) - 1
                if 0 <= idx < len(cams):
                    return cams[idx]
            for c in cams:
                if h in (c.get("device") or "") or h.lower() in str(c.get("name") or "").lower():
                    return c
        pref = str(settings.get("preferred_device") or "")
        return next((c for c in cams if c["device"] == pref), cams[0])
