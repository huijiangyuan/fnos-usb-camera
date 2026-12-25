#!/usr/bin/env python3
"""HTTP + RFC6455 WebSocket server for fnOS USB Camera (Unix Socket & TCP)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import http.cookies
import json
import math
import mimetypes
import os
import queue
import select
import signal
import socket
import socketserver
import struct
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from agent_manager import AgentManager, AgentToolExecutor, is_valid_ipv4_bind
from auth_manager import AuthManager, hash_password, is_valid_pin, verify_password
from diag_logger import build_diagnostic_report, clear_debug_logs, log_debug_event
from feishu_app import FeishuAppClient
from storage import (
    StorageManager,
    get_effective_camera_settings,
    inspect_storage_path,
    is_in_motion_schedule,
    is_in_record_schedule,
    normalize_auth_session_minutes,
    resolve_safe_child,
    test_custom_path,
)
from stream_manager import StreamManager
from update_checker import UpdateChecker
from v4l2_probe import apply_image_controls, control_ptz, get_image_controls, get_ptz_status

WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
APP_VERSION = "2.6.0"

MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".mp4": "video/mp4",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}


def compute_ws_accept(client_key: str) -> str:
    raw = (client_key.strip() + WS_MAGIC_GUID).encode("utf-8")
    return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii")


def encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    return bytes(header) + payload


def read_ws_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    """Read one complete RFC6455 frame from socket. Returns None on EOF."""
    def recv_exact(n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    first2 = recv_exact(2)
    if not first2:
        return None
    b1, b2 = first2[0], first2[1]
    opcode = b1 & 0x0F
    masked = (b2 & 0x80) != 0
    length = b2 & 0x7F
    if length == 126:
        ext = recv_exact(2)
        if not ext:
            return None
        (length,) = struct.unpack("!H", ext)
    elif length == 127:
        ext = recv_exact(8)
        if not ext:
            return None
        (length,) = struct.unpack("!Q", ext)

    if length > 2 * 1024 * 1024:
        return (0x8, b"")

    mask_key = recv_exact(4) if masked else b""
    if masked and not mask_key:
        return None
    payload = recv_exact(length) if length > 0 else b""
    if payload is None:
        return None
    if masked and payload:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return (opcode, payload)


class AppContext:
    def __init__(
        self,
        www_dir: Path,
        gateway_prefix: str,
        storage: StorageManager,
        streams: StreamManager,
        auth: AuthManager | None = None,
        agent: AgentManager | None = None,
    ) -> None:
        self.www_dir = www_dir.resolve()
        self.gateway_prefix = gateway_prefix.rstrip("/")
        self.storage = storage
        self.streams = streams
        self.streams.mqtt_bridge._app_version = APP_VERSION
        self.auth = auth or AuthManager(data_var=storage.data_var)
        self.updater = UpdateChecker(current_version=APP_VERSION)
        self.agent = agent or AgentManager(data_var=storage.data_var)
        self.agent_executor = AgentToolExecutor(storage=storage, streams=streams, agent_mgr=self.agent)
        self.agent_server: Any = None


class CameraHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FnOS-USBCamera/2.0"

    @property
    def ctx(self) -> AppContext:
        return self.server.app_ctx  # type: ignore[attr-defined]

    def address_string(self) -> str:
        return "client"

    def log_message(self, format: str, *args: Any) -> None:
        msg = format % args
        if " 500 " in msg or " 400 " in msg or " 403 " in msg or " 404 " in msg:
            sys.stderr.write(f"[http] {msg}\n")

    def _strip_prefix(self, raw_path: str) -> tuple[str, dict[str, list[str]]]:
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path or "/"
        prefix = self.ctx.gateway_prefix
        if prefix and (path == prefix or path.startswith(prefix + "/")):
            path = path[len(prefix) :] or "/"
        if not path.startswith("/"):
            path = "/" + path
        return path, urllib.parse.parse_qs(parsed.query)

    def _gateway_user(self) -> dict[str, Any]:
        return {
            "uid": self.headers.get("X-Trim-Userid", "local"),
            "username": self.headers.get("X-Trim-Username", "admin"),
            "is_admin": self.headers.get("X-Trim-Isadmin", "true").lower() == "true",
        }

    def _send_json(self, data: Any, status: int = 200, extra_headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _cookie_header(self, token: str, max_age: int) -> tuple[str, str]:
        return ("Set-Cookie", f"usbcam_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}")

    MEDIA_TICKET_PATHS = {
        "/api/stream",
        "/api/audio/stream",
        "/api/rtsp/mse",
        "/ws/stream",
        "/api/captures/file",
        "/api/records/stream",
        "/api/records/thumb",
        "/api/snapshot/download",
        "/api/debug/logs",
    }

    @staticmethod
    def _safe_download_filename(name: str) -> str:
        clean = os.path.basename(str(name or "download")).strip()
        clean = "".join(ch if (ch not in '"\\\r\n;') else "_" for ch in clean)
        return clean or "download"

    def _extract_auth_token(self, qs: dict[str, list[str]], allow_cookie: bool = True) -> str:
        hdr_tok = (self.headers.get("X-Auth-Token") or "").strip()
        if hdr_tok:
            return hdr_tok
        if allow_cookie:
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(raw_cookie)
                    if "usbcam_session" in jar:
                        return jar["usbcam_session"].value.strip()
                except http.cookies.CookieError:
                    pass
        return (qs.get("token", [""])[0] or "").strip()

    def _is_internal_bridge(self) -> bool:
        tok = (self.headers.get("X-Internal-Bridge-Token") or "").strip()
        return bool(tok and hmac.compare_digest(tok, self.ctx.auth.bridge_token))

    def _is_authorized(self, qs: dict[str, list[str]], path: str = "") -> bool:
        st = self.ctx.storage.get_settings()
        if not bool(st.get("auth_enabled", False)):
            return True
        if self._is_internal_bridge():
            return True
        mins = int(st.get("auth_session_minutes", 0) or 0)
        ver = int(st.get("auth_version", 1) or 1)
        tok = self._extract_auth_token(qs, allow_cookie=(mins > 0))
        if self.ctx.auth.verify_token(tok, ver):
            return True
        if path in self.MEDIA_TICKET_PATHS:
            ticket = (qs.get("ticket", [""])[0] or tok).strip()
            if ticket and self.ctx.auth.verify_media_ticket(ticket, ver):
                return True
        return False

    def _require_auth(self, qs: dict[str, list[str]], path: str = "") -> bool:
        if self._is_authorized(qs, path=path):
            return True
        try:
            clen = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            clen = 0
        if clen > 0 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        self._send_json({"ok": False, "locked": True, "error": "应用已启用访问密码保护，请先解锁"}, status=401)
        return False

    def _client_rate_key(self) -> str:
        user = self._gateway_user()
        real_ip = (self.headers.get("X-Real-IP") or "").strip()
        if not real_ip:
            raw_xff = self.headers.get("X-Forwarded-For") or ""
            parts = [p.strip() for p in raw_xff.split(",") if p.strip()]
            real_ip = parts[-1] if parts else (
                self.client_address[0] if isinstance(self.client_address, tuple) and self.client_address else "local"
            )
        return f"{user.get('uid', 'local')}:{real_ip or 'local'}"[:64]

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def _extract_bearer_token(self) -> str:
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            return auth_hdr[7:].strip()
        return ""

    def _require_agent_auth(self, required_scope: str = "readonly") -> dict[str, Any] | None:
        token = self._extract_bearer_token()
        meta, err = self.ctx.agent.authenticate(token, required_scope=required_scope)
        if meta is not None:
            return meta
        try:
            clen = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            clen = 0
        if clen > 0 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        status = 403 if (token and ("权限" in err or "禁用" in err)) else 401
        hdrs = [("WWW-Authenticate", 'Bearer realm="fnos-usb-camera-agent"')] if status == 401 else None
        self._send_json({"ok": False, "error": err or "未授权的 Agent Token"}, status=status, extra_headers=hdrs)
        return None

    def _read_json_body(self, strict: bool = False) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            if strict:
                self._send_error_json(400, "无效的 Content-Length")
                return None
            return {}
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            self.close_connection = True
            self._send_error_json(413, "请求体过大（超过 1MB 上限）")
            return None
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict):
                return obj
            if strict:
                self._send_error_json(400, "请求体必须为 JSON 对象")
                return None
            return {}
        except Exception:
            if strict:
                self._send_error_json(400, "无效的 JSON 请求体")
                return None
            return {}

    def _serve_static(self, rel_path: str, head_only: bool = False) -> None:
        if rel_path in ("/", ""):
            rel_path = "/index.html"
        cleaned = rel_path.lstrip("/")
        if ".." in cleaned or "\\" in cleaned:
            self.send_error(403, "Forbidden")
            return
        target = (self.ctx.www_dir / cleaned).resolve()
        try:
            target.relative_to(self.ctx.www_dir)
        except ValueError:
            self.send_error(403, "Forbidden")
            return
        if not target.exists() or not target.is_file():
            self.send_error(404, "Not Found")
            return
        data = target.read_bytes()
        mime = MIME_OVERRIDES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if target.suffix in (".html", ".js", ".css", ".webmanifest"):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        else:
            self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_HEAD(self) -> None:
        path, qs = self._strip_prefix(self.path)
        if path.startswith("/api/"):
            if path != "/api/auth/status" and not self._is_authorized(qs, path=path):
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        self._serve_static(path, head_only=True)

    def _serve_file_with_range(self, filepath: Path, content_type: str, download_name: str | None = None) -> None:
        if not filepath.exists() or not filepath.is_file():
            self.send_error(404, "File not found")
            return
        total_size = filepath.stat().st_size
        range_header = self.headers.get("Range")
        start = 0
        end = total_size - 1
        status = 200

        if range_header and range_header.startswith("bytes="):
            spec = range_header[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                    end = int(parts[1]) if parts[1] else total_size - 1
                elif parts[1]:
                    suffix = int(parts[1])
                    start = max(0, total_size - suffix)
                    end = total_size - 1
                if start < 0 or start >= total_size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, total_size - 1)
                status = 206
            except ValueError:
                pass

        chunk_len = (end - start + 1) if total_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(chunk_len))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        if download_name:
            safe_dl = self._safe_download_filename(download_name)
            self.send_header("Content-Disposition", f'attachment; filename="{safe_dl}"')
        self.end_headers()

        if chunk_len == 0:
            return
        try:
            with open(filepath, "rb") as fh:
                fh.seek(start)
                remaining = chunk_len
                while remaining > 0:
                    data = fh.read(min(65536, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _build_status_payload(self) -> dict[str, Any]:
        locs = self.ctx.storage.list_storage_locations()
        settings = self.ctx.storage.get_public_settings()
        cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
        active_enc = self.ctx.streams.active_encoder()
        return {
            "ok": True,
            "version": APP_VERSION,
            "user": self._gateway_user(),
            "auth": {
                "enabled": bool(settings.get("auth_enabled", False)),
                "session_minutes": int(settings.get("auth_session_minutes", 0) or 0),
                "session_hours": int(settings.get("auth_session_hours", 0) or 0),
            },
            "motion_schedule_active": is_in_motion_schedule(settings),
            "record_schedule_active": is_in_record_schedule(settings),
            "ffmpeg_bin": self.ctx.streams.ffmpeg_bin,
            "ffmpeg_exists": os.path.exists(self.ctx.streams.ffmpeg_bin),
            "hw_encoder": active_enc.get("encoder", "libx264"),
            "active_encoder": active_enc,
            "gpus": self.ctx.streams.gpu_manager.get_gpus(refresh=False),
            "audio": self.ctx.streams.audio_manager.get_status(settings),
            "ai": self.ctx.streams.ai_manager.get_status(),
            "rtsp": self.ctx.streams.rtsp_manager.get_status(settings, cams),
            "notify": self.ctx.streams.notifier.get_status(settings),
            "feishu_bot": self.ctx.streams.feishu_bot.get_status(),
            "mqtt": self.ctx.streams.mqtt_bridge.get_status(settings),
            "agent": self.ctx.agent.get_admin_status(
                settings,
                self.ctx.agent_server.status() if self.ctx.agent_server else None,
            ),
            "quota_stats": self.ctx.storage.get_quota_stats(),
            "runtime": self.ctx.streams.status_summary(),
            "settings": settings,
            "storage": {
                "captures": [l.to_dict() for l in locs["captures"]],
                "records": [l.to_dict() for l in locs["records"]],
                "active_capture_dir": self.ctx.storage.get_active_capture_dir().to_dict(),
                "active_record_dir": self.ctx.storage.get_active_record_dir().to_dict(),
            },
        }

    def do_GET(self) -> None:
        raw_parsed = urllib.parse.urlsplit(self.path)
        prefix = self.ctx.gateway_prefix
        if prefix and raw_parsed.path == prefix:
            location = f"{prefix}/" + (f"?{raw_parsed.query}" if raw_parsed.query else "")
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        path, qs = self._strip_prefix(self.path)

        if path == "/api/auth/status":
            st = self.ctx.storage.get_settings()
            enabled = bool(st.get("auth_enabled", False))
            mins = int(st.get("auth_session_minutes", 0) or 0)
            unlocked = self._is_authorized(qs)
            hdrs = [self._cookie_header("", 0)] if (enabled and (mins == 0 or not unlocked)) else None
            self._send_json(
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "auth_enabled": enabled,
                    "unlocked": unlocked,
                    "session_minutes": mins,
                    "session_hours": int(st.get("auth_session_hours", 0) or 0),
                },
                extra_headers=hdrs,
            )
            return

        if path == "/ws/stream" or self.headers.get("Upgrade", "").lower() == "websocket":
            if not self._require_auth(qs, path=path):
                return
            self._handle_ws_stream(qs)
            return

        if path in ("/api/agent/openapi.json", "/api/agent/cameras", "/api/agent/status", "/api/agent/timeline"):
            tok_meta = self._require_agent_auth("readonly")
            if tok_meta is None:
                return
            if path == "/api/agent/openapi.json":
                host_hdr = (self.headers.get("Host") or "").strip()
                base_url = ""
                if host_hdr:
                    scheme = "https" if (self.headers.get("X-Forwarded-Proto") == "https") else "http"
                    prefix_for_doc = self.ctx.gateway_prefix if self.path.startswith(self.ctx.gateway_prefix) else ""
                    base_url = f"{scheme}://{host_hdr}{prefix_for_doc}"
                self._send_json(self.ctx.agent_executor.build_openapi_schema(base_url=base_url))
                return
            if path == "/api/agent/cameras":
                _ok, st_code, data = self.ctx.agent_executor.call_tool("list_cameras", {}, tok_meta, protocol="rest")
                self._send_json(data, status=st_code)
                return
            if path == "/api/agent/status":
                args_map = {"device": qs.get("device", [""])[0]}
                _ok, st_code, data = self.ctx.agent_executor.call_tool("get_camera_status", args_map, tok_meta, protocol="rest")
                self._send_json(data, status=st_code)
                return
            if path == "/api/agent/timeline":
                raw_tags = qs.get("tags", [""])[0]
                tags = [t.strip() for t in raw_tags.split(",") if t.strip()] if raw_tags else []
                args_map: dict[str, Any] = {
                    "date": qs.get("date", [""])[0],
                    "device": qs.get("device", [""])[0],
                    "tags": tags,
                }
                if qs.get("limit"):
                    args_map["limit"] = qs["limit"][0]
                if qs.get("offset"):
                    args_map["offset"] = qs["offset"][0]
                _ok, st_code, data = self.ctx.agent_executor.call_tool("query_timeline", args_map, tok_meta, protocol="rest")
                self._send_json(data, status=st_code)
                return

        if path.startswith("/api/") and not self._require_auth(qs, path=path):
            return

        if path == "/api/status":
            self._send_json(self._build_status_payload())
            return

        if path == "/api/cameras":
            force = qs.get("force", ["0"])[0] in ("1", "true", "yes")
            data = self.ctx.streams.get_cameras(force=force)
            sessions = {s["device"]: s for s in self.ctx.streams.status_summary()["sessions"]}
            for cam in data["cameras"]:
                cam["session"] = sessions.get(cam["device"])
            self._send_json({"ok": True, **data})
            return

        if path == "/api/stream":
            self._handle_http_mjpeg_stream(qs)
            return

        if path == "/api/audio/stream":
            self._handle_http_audio_stream(qs)
            return

        if path == "/api/snapshot/download":
            device = qs.get("device", [""])[0]
            fmt = qs.get("format", [None])[0]
            width = qs.get("width", [None])[0]
            height = qs.get("height", [None])[0]
            try:
                res = self.ctx.streams.capture_snapshot(
                    device=device,
                    save_to_nas=False,
                    fmt=fmt,
                    width=int(width) if width else None,
                    height=int(height) if height else None,
                )
                img = res["bytes"]
                fname = self._safe_download_filename(res["meta"]["filename"])
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(img)))
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(img)
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/captures":
            items = self.ctx.storage.list_captures()
            self._send_json({"ok": True, "items": items})
            return

        if path == "/api/captures/file":
            dir_id = qs.get("dir", [""])[0]
            name = qs.get("name", [""])[0]
            download = qs.get("download", ["0"])[0] == "1"
            want_thumb = qs.get("thumb", ["0"])[0] in ("1", "true", "yes")
            loc = self.ctx.storage.resolve_location_by_id("captures", dir_id)
            target = resolve_safe_child(loc.path, name)
            if not target:
                self.send_error(403, "Invalid filename")
                return
            if want_thumb and not download:
                thumb_target = self.ctx.storage.resolve_capture_thumb(dir_id, name, self.ctx.streams.ffmpeg_bin)
                if thumb_target:
                    target = thumb_target
            self._serve_file_with_range(target, "image/jpeg", download_name=name if download else None)
            return

        if path == "/api/records":
            date_str = qs.get("date", [None])[0]
            device = qs.get("device", [None])[0]
            data = self.ctx.storage.reconcile_and_list_recordings(date_str=date_str, device=device)
            self._send_json({"ok": True, **data})
            return

        if path == "/api/timeline":
            date_str = qs.get("date", [None])[0]
            device = qs.get("device", [None])[0]
            raw_tags = qs.get("tags", [""])[0]
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()] if raw_tags else None
            try:
                limit = max(0, min(500, int(qs.get("limit", ["0"])[0] or 0)))
            except ValueError:
                limit = 0
            try:
                offset = max(0, int(qs.get("offset", ["0"])[0] or 0))
            except ValueError:
                offset = 0
            data = self.ctx.storage.list_timeline(
                date_str=date_str,
                device=device,
                tags=tags,
                limit=limit,
                offset=offset,
            )
            self._send_json({"ok": True, **data})
            return

        if path == "/api/records/stream":
            dir_id = qs.get("dir", [""])[0]
            name = qs.get("name", [""])[0]
            download = qs.get("download", ["0"])[0] == "1"
            loc = self.ctx.storage.resolve_location_by_id("records", dir_id)
            target = resolve_safe_child(loc.path, name)
            if not target:
                self.send_error(403, "Invalid filename")
                return
            self._serve_file_with_range(target, "video/mp4", download_name=name if download else None)
            return

        if path == "/api/records/thumb":
            dir_id = qs.get("dir", [""])[0]
            name = qs.get("name", [""])[0]
            target = self.ctx.storage.resolve_record_thumb(dir_id, name)
            if not target:
                self.send_error(404, "Thumbnail not found")
                return
            self._serve_file_with_range(target, "image/jpeg")
            return

        if path == "/api/gpu/list":
            gpus = self.ctx.streams.gpu_manager.get_gpus(refresh=False)
            self._send_json({"ok": True, "gpus": gpus, "active_encoder": self.ctx.streams.active_encoder()})
            return

        if path == "/api/ai/status":
            self._send_json({"ok": True, **self.ctx.streams.ai_manager.get_status()})
            return

        if path == "/api/rtsp/status":
            settings = self.ctx.storage.get_settings()
            cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
            self._send_json({"ok": True, **self.ctx.streams.rtsp_manager.get_status(settings, cams)})
            return

        if path == "/api/mqtt/status":
            self._send_json({"ok": True, **self.ctx.streams.mqtt_bridge.get_status()})
            return

        if path == "/api/rtsp/mse":
            self._handle_rtsp_mse_proxy(qs)
            return

        if path == "/api/settings":
            self._send_json({"ok": True, "settings": self.ctx.storage.get_public_settings()})
            return

        if path == "/api/ptz/status":
            device = qs.get("device", [""])[0]
            try:
                cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
                if not any(c["device"] == device for c in cams):
                    raise ValueError(f"未找到可用摄像头设备: {device}")
                self._send_json({"ok": True, "device": device, "ptz": get_ptz_status(device)})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/camera/controls":
            device = qs.get("device", [""])[0]
            try:
                cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
                cam = next((c for c in cams if c["device"] == device), None)
                if not cam:
                    raise ValueError(f"未找到可用摄像头设备: {device}")
                ctrls = get_image_controls(device)
                eff = get_effective_camera_settings(self.ctx.storage.get_settings(), str(cam.get("id") or ""), device)
                self._send_json(
                    {
                        "ok": True,
                        "device": device,
                        **ctrls,
                        "image_presets": eff.get("image_presets") or {},
                        "image_auto_enabled": bool(eff.get("image_auto_enabled", False)),
                        "image_day_start": eff.get("image_day_start") or "07:00",
                        "image_night_start": eff.get("image_night_start") or "19:00",
                    }
                )
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/update/check":
            force = qs.get("force", ["0"])[0] in ("1", "true", "yes")
            self._send_json(self.ctx.updater.check(force=force))
            return

        if path == "/api/agent/admin/status":
            settings = self.ctx.storage.get_public_settings()
            self._send_json(
                {
                    "ok": True,
                    **self.ctx.agent.get_admin_status(
                        settings,
                        self.ctx.agent_server.status() if self.ctx.agent_server else None,
                    ),
                }
            )
            return

        if path == "/api/feishu/app/bind-status":
            st = self.ctx.storage.get_public_settings()
            self._send_json(
                {
                    "ok": True,
                    "feishu_bot": self.ctx.streams.feishu_bot.get_status(),
                    "binding": self.ctx.streams.feishu_bot.get_bind_status(),
                    "target": {
                        "notify_feishu_app_enabled": bool(st.get("notify_feishu_app_enabled", False)),
                        "notify_feishu_app_receive_type": str(st.get("notify_feishu_app_receive_type") or "chat_id"),
                        "notify_feishu_app_chat_id": str(st.get("notify_feishu_app_chat_id") or ""),
                        "notify_feishu_bot_enabled": bool(st.get("notify_feishu_bot_enabled", False)),
                        "notify_feishu_bot_allowed_ids": str(st.get("notify_feishu_bot_allowed_ids") or ""),
                    },
                }
            )
            return

        if path == "/api/notify/history":
            st = self.ctx.storage.get_settings()
            try:
                offset = max(0, int(qs.get("offset", ["0"])[0] or 0))
            except ValueError:
                offset = 0
            try:
                limit = max(1, min(100, int(qs.get("limit", ["10"])[0] or 10)))
            except ValueError:
                limit = 10
            data = self.ctx.streams.notifier.query_history(
                offset=offset,
                limit=limit,
                retention_days=int(st.get("notify_history_retention_days", 7) or 7),
            )
            self._send_json({"ok": True, **data})
            return

        if path == "/api/debug/logs":
            try:
                lines = max(20, min(800, int(qs.get("lines", ["250"])[0] or 250)))
            except ValueError:
                lines = 250
            download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
            diag = build_diagnostic_report(self.ctx, tail_lines=lines, app_version=APP_VERSION)
            if download:
                raw_bytes = diag["report"].encode("utf-8")
                safe_dl = self._safe_download_filename(diag["filename"])
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_dl}"')
                self.end_headers()
                self.wfile.write(raw_bytes)
                return
            self._send_json(diag)
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        path, qs = self._strip_prefix(self.path)

        if path == "/api/auth/unlock":
            body = self._read_json_body()
            if body is None:
                return
            st = self.ctx.storage.get_settings()
            mins = int(st.get("auth_session_minutes", 0) or 0)
            hrs = int(st.get("auth_session_hours", 0) or 0)
            if not bool(st.get("auth_enabled", False)):
                self._send_json({"ok": True, "token": "", "expires_in": 0, "persist": False, "session_minutes": mins, "session_hours": hrs})
                return
            rkey = self._client_rate_key()
            allowed, retry_sec = self.ctx.auth.check_rate_limit(rkey)
            if not allowed:
                self._send_error_json(429, f"密码错误次数过多，请 {retry_sec} 秒后再试")
                return
            pw = str(body.get("password") or "")
            if not verify_password(pw, str(st.get("auth_password_hash") or "")):
                lock_sec = self.ctx.auth.record_failure(rkey)
                if lock_sec > 0:
                    self._send_error_json(401, f"密码错误次数过多，已锁定 {lock_sec} 秒")
                else:
                    self._send_error_json(401, "访问密码错误")
                return
            self.ctx.auth.clear_failures(rkey)
            ver = int(st.get("auth_version", 1) or 1)
            tok, max_age = self.ctx.auth.issue_token(ver, session_minutes=mins)
            persist = mins > 0
            cookie_hdr = self._cookie_header(tok, max_age) if persist else self._cookie_header("", 0)
            self._send_json(
                {"ok": True, "token": tok, "expires_in": max_age, "persist": persist, "session_minutes": mins, "session_hours": hrs},
                extra_headers=[cookie_hdr],
            )
            return

        if path == "/api/auth/logout":
            if self._read_json_body() is None:
                return
            self._send_json({"ok": True}, extra_headers=[self._cookie_header("", 0)])
            return

        agent_post_routes = {
            "/mcp": None,
            "/api/agent/snapshot": ("readonly", "capture_snapshot"),
            "/api/agent/arming": ("arming", "set_arming"),
            "/api/agent/record/start": ("arming", "start_recording"),
            "/api/agent/record/stop": ("arming", "stop_recording"),
            "/api/agent/ptz": ("arming", "control_ptz"),
        }
        if path in agent_post_routes:
            if path == "/mcp":
                tok_meta = self._require_agent_auth("readonly")
                if tok_meta is None:
                    return
                body = self._read_json_body()
                if body is None:
                    return
                st_code, resp = self.ctx.agent_executor.handle_mcp_rpc(body, tok_meta)
                if resp is None:
                    self.send_response(st_code)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                self._send_json(resp, status=st_code)
                return
            req_scope, tool_name = agent_post_routes[path]  # type: ignore[misc]
            tok_meta = self._require_agent_auth(req_scope)
            if tok_meta is None:
                return
            body = self._read_json_body()
            if body is None:
                return
            _ok, st_code, data = self.ctx.agent_executor.call_tool(tool_name, body, tok_meta, protocol="rest")
            self._send_json(data, status=st_code)
            return

        if not self._require_auth(qs, path=path):
            return

        if path == "/api/auth/ticket":
            if self._read_json_body() is None:
                return
            st = self.ctx.storage.get_settings()
            if not bool(st.get("auth_enabled", False)):
                self._send_json({"ok": True, "ticket": "", "expires_in": 0})
                return
            ver = int(st.get("auth_version", 1) or 1)
            ticket, ttl = self.ctx.auth.issue_media_ticket(ver, ttl_sec=30)
            self._send_json({"ok": True, "ticket": ticket, "expires_in": ttl})
            return

        if path == "/api/ai/upload-model":
            raw_name = urllib.parse.unquote(self.headers.get("X-Model-Filename", "yolov8n.onnx"))
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_len = 0
            try:
                status = self.ctx.streams.ai_manager.save_uploaded_model(raw_name, self.rfile, content_len)
                self._send_json({"ok": True, **status})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/rtsp/webrtc":
            self._handle_rtsp_webrtc_proxy(qs)
            return

        body = self._read_json_body(strict=(path == "/api/storage/prune"))
        if body is None:
            return

        if path == "/api/camera/switch-profile":
            device = str(body.get("device") or "")
            try:
                fmt = str(body.get("format") or "mjpeg")
                width = int(body.get("width") or 1280)
                height = int(body.get("height") or 720)
                fps = int(body.get("fps") or 30)
            except (TypeError, ValueError):
                self._send_error_json(400, "分辨率或帧率参数格式错误")
                return
            if width <= 0 or height <= 0 or fps <= 0:
                self._send_error_json(400, "分辨率与帧率必须为正整数")
                return
            sess = self.ctx.streams.get_session(device)
            if sess is None:
                try:
                    sess = self.ctx.streams.get_or_create_session(device, fmt, width, height, fps)
                except Exception as exc:
                    self._send_error_json(400, str(exc))
                    return
            try:
                state = sess.switch_profile(fmt, width, height, fps)
            except ValueError as exc:
                self._send_error_json(400, str(exc))
                return
            except RuntimeError as exc:
                self._send_error_json(409, str(exc))
                return
            self._send_json({"ok": True, "session": state})
            return

        if path == "/api/snapshot":
            device = str(body.get("device") or "")
            save_to_nas = bool(body.get("save_to_nas", True))
            try:
                res = self.ctx.streams.capture_snapshot(
                    device=device,
                    save_to_nas=save_to_nas,
                    fmt=body.get("format"),
                    width=body.get("width"),
                    height=body.get("height"),
                )
                self.ctx.streams.mqtt_bridge.request_state_sync()
                self._send_json({"ok": True, **res["meta"]})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/record/start":
            device = str(body.get("device") or "")
            try:
                sess = self.ctx.streams.get_or_create_session(
                    device=device,
                    fmt=body.get("format"),
                    width=body.get("width"),
                    height=body.get("height"),
                    fps=body.get("fps"),
                )
                state = sess.start_manual_recording()
                self.ctx.streams.mqtt_bridge.request_state_sync()
                self._send_json({"ok": True, "session": state})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/record/stop":
            device = str(body.get("device") or "")
            sess = self.ctx.streams.get_session(device)
            if not sess:
                self._send_json({"ok": True, "stopped": False, "finalizing": False, "saved": None, "session": None})
                return
            res = sess.stop_manual_recording(stop_any=bool(body.get("stop_any", True)))
            self.ctx.streams.mqtt_bridge.request_state_sync()
            self._send_json({"ok": True, "saved": None, **res})
            return

        if path == "/api/settings" or path == "/api/motion/config":
            updated = self.ctx.streams.apply_settings(body)
            self._send_json(
                {
                    "ok": True,
                    "settings": updated,
                    "active_encoder": self.ctx.streams.active_encoder(),
                    "storage": {
                        "captures": [l.to_dict() for l in self.ctx.storage.list_storage_locations()["captures"]],
                        "records": [l.to_dict() for l in self.ctx.storage.list_storage_locations()["records"]],
                        "active_capture_dir": self.ctx.storage.get_active_capture_dir().to_dict(),
                        "active_record_dir": self.ctx.storage.get_active_record_dir().to_dict(),
                    },
                }
            )
            return

        if path == "/api/storage/test-path":
            res = test_custom_path(str(body.get("path") or ""))
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/storage/inspect-path":
            res = inspect_storage_path(str(body.get("path") or ""))
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/storage/prune":
            dry_run = bool(body.get("dry_run", False))
            ov_days: int | None = None
            ov_gb: float | None = None
            if body.get("max_days") is not None:
                raw_days = body.get("max_days")
                if isinstance(raw_days, bool) or (isinstance(raw_days, float) and (not math.isfinite(raw_days) or not raw_days.is_integer())):
                    self._send_error_json(400, "保留天数必须为整数")
                    return
                try:
                    ov_days = int(raw_days)
                except (TypeError, ValueError, OverflowError):
                    self._send_error_json(400, "保留天数必须为整数")
                    return
                if isinstance(raw_days, str) and raw_days.strip() != str(ov_days) and not raw_days.strip().isdigit():
                    self._send_error_json(400, "保留天数必须为整数")
                    return
                if ov_days < 0 or ov_days > 3650:
                    self._send_error_json(400, "保留天数需在 0–3650 之间")
                    return
            if body.get("max_gb") is not None:
                raw_gb = body.get("max_gb")
                if isinstance(raw_gb, bool):
                    self._send_error_json(400, "容量上限必须为数字")
                    return
                try:
                    ov_gb = float(raw_gb)
                except (TypeError, ValueError, OverflowError):
                    self._send_error_json(400, "容量上限必须为数字")
                    return
                if not math.isfinite(ov_gb) or ov_gb < 0 or ov_gb > 100000:
                    self._send_error_json(400, "容量上限需在 0–100000 GB 之间")
                    return
            if ov_days is not None and ov_gb is None:
                ov_gb = 0.0
            active: set[str] = set()
            with self.ctx.streams._lock:
                sessions = list(self.ctx.streams._sessions.values())
            for s in sessions:
                active.update(s.active_recording_filenames())
            res = self.ctx.storage.enforce_quota(
                active_filenames=active,
                force=True,
                override_max_days=ov_days,
                override_max_gb=ov_gb,
                dry_run=dry_run,
            )
            self._send_json({"ok": True, **res, "quota_stats": self.ctx.storage.get_quota_stats()})
            return

        if path == "/api/gpu/refresh":
            gpus = self.ctx.streams.gpu_manager.get_gpus(refresh=True)
            self._send_json({"ok": True, "gpus": gpus, "active_encoder": self.ctx.streams.active_encoder()})
            return

        if path == "/api/ai/install":
            download_model = bool(body.get("download_model", False))
            model_url = str(body.get("model_url") or "")
            res = self.ctx.streams.ai_manager.install_runtime_async(
                download_model=download_model,
                model_url=model_url,
            )
            self._send_json({"ok": True, **res, **self.ctx.streams.ai_manager.get_status()})
            return

        if path == "/api/ai/download-model":
            model_url = str(body.get("model_url") or "")
            try:
                res = self.ctx.streams.ai_manager.download_model_async(model_url)
                self._send_json({"ok": True, **res, **self.ctx.streams.ai_manager.get_status()})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/ai/import-model":
            local_path = str(body.get("path") or "")
            try:
                status = self.ctx.streams.ai_manager.import_local_model(local_path)
                self._send_json({"ok": True, **status})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/ai/uninstall":
            self.ctx.streams.apply_settings({"ai_enabled": False})
            res = self.ctx.streams.ai_manager.uninstall()
            self._send_json({"ok": True, **res, **self.ctx.streams.ai_manager.get_status()})
            return

        if path == "/api/ai/test":
            device = str(body.get("device") or "")
            try:
                res = self.ctx.streams.test_ai_on_device(device)
                self._send_json({"ok": True, **res})
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/rtsp/install":
            dl_url = str(body.get("download_url") or "")
            res = self.ctx.streams.rtsp_manager.install_async(download_url=dl_url)
            settings = self.ctx.storage.get_settings()
            cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
            self._send_json({"ok": True, **res, **self.ctx.streams.rtsp_manager.get_status(settings, cams)})
            return

        if path == "/api/rtsp/uninstall":
            self.ctx.streams.apply_settings({"rtsp_enabled": False})
            res = self.ctx.streams.rtsp_manager.uninstall()
            settings = self.ctx.storage.get_settings()
            cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
            self._send_json({"ok": True, **res, **self.ctx.streams.rtsp_manager.get_status(settings, cams)})
            return

        if path == "/api/rtsp/restart":
            settings = self.ctx.storage.get_settings()
            cams = self.ctx.streams.get_cameras(force=True).get("cameras", [])
            self.ctx.streams.rtsp_manager.sync(settings, cams, force_restart=True)
            self._send_json({"ok": True, **self.ctx.streams.rtsp_manager.get_status(settings, cams)})
            return

        if path == "/api/mqtt/test":
            res = self.ctx.streams.mqtt_bridge.test_connection(body)
            payload = {
                "ok": res["ok"],
                "message": res["message"],
                "mqtt": self.ctx.streams.mqtt_bridge.get_status(),
            }
            if not res["ok"]:
                payload["error"] = res["message"]
            self._send_json(payload, status=200 if res["ok"] else 400)
            return

        if path == "/api/notify/test":
            settings = self.ctx.storage.get_settings()
            channel = str(body.get("channel") or "all")
            attach_image = bool(body.get("attach_image", True))
            cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
            dev = str(body.get("device") or (cams[0]["device"] if cams else ""))
            cam_obj = next((c for c in cams if c["device"] == dev), cams[0] if cams else None)
            cam_name = cam_obj["name"] if cam_obj else "USB 摄像头"

            jpeg_bytes: bytes | None = None
            if attach_image and dev:
                sess = self.ctx.streams.get_session(dev)
                if sess and sess._running and sess.latest_frame:
                    jpeg_bytes = sess.latest_frame
                else:
                    try:
                        snap = self.ctx.streams.capture_snapshot(dev, save_to_nas=False)
                        jpeg_bytes = snap.get("bytes")
                    except Exception:
                        jpeg_bytes = None

            res = self.ctx.streams.notifier.send_test(
                settings,
                channel=channel,
                wecom_webhook=str(body.get("wecom_webhook") or ""),
                feishu_webhook=str(body.get("feishu_webhook") or ""),
                feishu_secret=str(body.get("feishu_secret") or ""),
                feishu_app_id=str(body.get("feishu_app_id") or ""),
                feishu_app_secret=str(body.get("feishu_app_secret") or ""),
                feishu_app_chat_id=str(body.get("feishu_app_chat_id") or ""),
                feishu_app_receive_type=str(body.get("feishu_app_receive_type") or ""),
                webhook_url=str(body.get("webhook_url") or ""),
                webhook_token=str(body.get("webhook_token") or ""),
                webhook_template=body.get("webhook_template") if "webhook_template" in body else None,
                bark_url=str(body.get("bark_url") or ""),
                bark_level=str(body.get("bark_level") or ""),
                ntfy_url=str(body.get("ntfy_url") or ""),
                ntfy_token=str(body.get("ntfy_token") or ""),
                attach_image=attach_image,
                jpeg_bytes=jpeg_bytes,
                camera_name=cam_name,
                device=dev,
            )
            payload = {
                "ok": res["ok"],
                "results": res["results"],
                "notify": self.ctx.streams.notifier.get_status(settings),
            }
            if not res["ok"]:
                payload["error"] = "；".join(r["message"] for r in res["results"] if not r["ok"]) or "推送测试失败"
            self._send_json(payload, status=200 if res["ok"] else 400)
            return

        if path == "/api/notify/briefing":
            allowed_overrides = {
                "notify_channel_mode",
                "notify_wecom_enabled",
                "notify_wecom_webhook",
                "notify_feishu_enabled",
                "notify_feishu_webhook",
                "notify_feishu_secret",
                "notify_feishu_app_enabled",
                "notify_feishu_app_id",
                "notify_feishu_app_secret",
                "notify_feishu_app_chat_id",
                "notify_feishu_app_receive_type",
                "notify_webhook_enabled",
                "notify_webhook_url",
                "notify_webhook_token",
                "notify_webhook_template",
                "notify_bark_enabled",
                "notify_bark_url",
                "notify_bark_level",
                "notify_ntfy_enabled",
                "notify_ntfy_url",
                "notify_ntfy_token",
                "briefing_attach_snapshot",
                "briefing_llm_enabled",
                "briefing_llm_url",
                "briefing_llm_api_key",
                "briefing_llm_model",
            }
            overrides = {k: body[k] for k in allowed_overrides if k in body}
            res = self.ctx.streams.run_briefing(override_settings=overrides, manual=True)
            settings = self.ctx.storage.get_settings()
            payload = {
                **res,
                "notify": self.ctx.streams.notifier.get_status(settings),
            }
            self._send_json(payload, status=200 if res["ok"] else 400)
            return

        if path == "/api/ptz/control":
            device = str(body.get("device") or "")
            action = str(body.get("action") or "")
            step_scale = int(body.get("step_scale", 1) or 1)
            pan = body.get("pan")
            tilt = body.get("tilt")
            zoom = body.get("zoom")
            try:
                cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
                if not any(c["device"] == device for c in cams):
                    raise ValueError(f"未找到可用摄像头设备: {device}")
                ptz = control_ptz(
                    device,
                    action=action,
                    step_scale=step_scale,
                    pan=int(pan) if pan is not None else None,
                    tilt=int(tilt) if tilt is not None else None,
                    zoom=int(zoom) if zoom is not None else None,
                )
                log_debug_event(
                    "ptz",
                    f"web control dev={device} action={action} scale={step_scale} ok=True "
                    f"pan={(ptz.get('pan') or {}).get('value')} tilt={(ptz.get('tilt') or {}).get('value')} zoom={(ptz.get('zoom') or {}).get('value')}",
                )
                self._send_json({"ok": True, "device": device, "ptz": ptz})
            except Exception as exc:
                log_debug_event("ptz", f"web control dev={device} action={action} scale={step_scale} ok=False err={exc}")
                self._send_error_json(400, str(exc))
            return

        if path == "/api/camera/controls":
            device = str(body.get("device") or "")
            action = str(body.get("action") or "set").strip().lower()
            try:
                cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
                cam = next((c for c in cams if c["device"] == device), None)
                if not cam:
                    raise ValueError(f"未找到可用摄像头设备: {device}")
                cam_key = str(cam.get("id") or device)
                eff = get_effective_camera_settings(self.ctx.storage.get_settings(), cam_key, device)
                presets = dict(eff.get("image_presets") or {})

                if action == "reset":
                    res = apply_image_controls(device, reset_defaults=True)
                elif action == "apply_preset":
                    pname = str(body.get("preset") or "").strip().lower()
                    pvals = presets.get(pname)
                    if not pvals:
                        raise ValueError(f"尚未保存「{pname}」预设")
                    res = apply_image_controls(device, pvals)
                elif action == "save_preset":
                    pname = str(body.get("preset") or "").strip().lower()
                    if pname not in ("day", "night", "backlight"):
                        raise ValueError(f"不支持的预设名称: {pname}")
                    raw_vals = body.get("values")
                    if not isinstance(raw_vals, dict) or not raw_vals:
                        live = get_image_controls(device)
                        raw_vals = {c["key"]: c["value"] for c in live["controls"] if c.get("value") is not None}
                    presets[pname] = raw_vals
                    self.ctx.streams.apply_settings({"camera_profile_patch": {"key": cam_key, "patch": {"image_presets": presets}}})
                    res = apply_image_controls(device, raw_vals)
                    eff = get_effective_camera_settings(self.ctx.storage.get_settings(), cam_key, device)
                elif action == "schedule":
                    patch: dict[str, Any] = {
                        "image_auto_enabled": bool(body.get("image_auto_enabled", False)),
                        "image_day_start": str(body.get("image_day_start") or "07:00"),
                        "image_night_start": str(body.get("image_night_start") or "19:00"),
                    }
                    self.ctx.streams.apply_settings({"camera_profile_patch": {"key": cam_key, "patch": patch}})
                    sess = self.ctx.streams.get_session(device)
                    if sess and patch["image_auto_enabled"]:
                        sess.sync_image_preset(force=True)
                    res = get_image_controls(device)
                    eff = get_effective_camera_settings(self.ctx.storage.get_settings(), cam_key, device)
                else:
                    res = apply_image_controls(device, body.get("values") if isinstance(body.get("values"), dict) else {})

                self._send_json(
                    {
                        "ok": True,
                        "device": device,
                        **res,
                        "image_presets": eff.get("image_presets") or {},
                        "image_auto_enabled": bool(eff.get("image_auto_enabled", False)),
                        "image_day_start": eff.get("image_day_start") or "07:00",
                        "image_night_start": eff.get("image_night_start") or "19:00",
                    }
                )
            except Exception as exc:
                self._send_error_json(400, str(exc))
            return

        if path == "/api/auth/config":
            action = str(body.get("action") or "").strip().lower()
            st = self.ctx.storage.get_settings()
            cur_enabled = bool(st.get("auth_enabled", False))
            cur_ver = int(st.get("auth_version", 1) or 1)
            cur_mins = int(st.get("auth_session_minutes", 0) or 0)
            if "session_minutes" in body:
                req_mins = normalize_auth_session_minutes(body.get("session_minutes"))
            elif "session_hours" in body:
                req_mins = normalize_auth_session_minutes(None, fallback_hours=body.get("session_hours"))
            else:
                req_mins = cur_mins

            if action == "enable":
                new_pw = str(body.get("new_password") or "")
                if not is_valid_pin(new_pw):
                    self._send_error_json(400, "访问密码须为 6 位数字")
                    return
                new_ver = cur_ver + 1
                self.ctx.storage.update_settings(
                    {
                        "auth_enabled": True,
                        "auth_password_hash": hash_password(new_pw),
                        "auth_session_minutes": req_mins,
                        "auth_version": new_ver,
                    },
                    allow_auth_keys=True,
                )
                tok, max_age = self.ctx.auth.issue_token(new_ver, session_minutes=req_mins)
                persist = req_mins > 0
                cookie_hdr = self._cookie_header(tok, max_age) if persist else self._cookie_header("", 0)
                self._send_json(
                    {
                        "ok": True,
                        "auth": {"enabled": True, "session_minutes": req_mins},
                        "token": tok,
                        "persist": persist,
                        "settings": self.ctx.storage.get_public_settings(),
                    },
                    extra_headers=[cookie_hdr],
                )
                return

            if action == "change":
                if not cur_enabled:
                    self._send_error_json(400, "尚未开启访问密码")
                    return
                cur_pw = str(body.get("current_password") or "")
                if not verify_password(cur_pw, str(st.get("auth_password_hash") or "")):
                    self._send_error_json(403, "当前密码不正确")
                    return
                new_pw = str(body.get("new_password") or "")
                if not is_valid_pin(new_pw):
                    self._send_error_json(400, "新密码须为 6 位数字")
                    return
                new_ver = cur_ver + 1
                self.ctx.storage.update_settings(
                    {
                        "auth_password_hash": hash_password(new_pw),
                        "auth_session_minutes": req_mins,
                        "auth_version": new_ver,
                    },
                    allow_auth_keys=True,
                )
                tok, max_age = self.ctx.auth.issue_token(new_ver, session_minutes=req_mins)
                persist = req_mins > 0
                cookie_hdr = self._cookie_header(tok, max_age) if persist else self._cookie_header("", 0)
                self._send_json(
                    {
                        "ok": True,
                        "auth": {"enabled": True, "session_minutes": req_mins},
                        "token": tok,
                        "persist": persist,
                        "settings": self.ctx.storage.get_public_settings(),
                    },
                    extra_headers=[cookie_hdr],
                )
                return

            if action == "disable":
                if cur_enabled:
                    cur_pw = str(body.get("current_password") or "")
                    if not verify_password(cur_pw, str(st.get("auth_password_hash") or "")):
                        self._send_error_json(403, "当前密码不正确")
                        return
                new_ver = cur_ver + 1
                self.ctx.storage.update_settings(
                    {
                        "auth_enabled": False,
                        "auth_password_hash": "",
                        "auth_version": new_ver,
                    },
                    allow_auth_keys=True,
                )
                self._send_json(
                    {
                        "ok": True,
                        "auth": {"enabled": False, "session_minutes": cur_mins},
                        "token": "",
                        "persist": False,
                        "settings": self.ctx.storage.get_public_settings(),
                    },
                    extra_headers=[self._cookie_header("", 0)],
                )
                return

            if action == "update_session":
                if cur_enabled and (req_mins == 0 or (cur_mins > 0 and req_mins < cur_mins)):
                    new_ver = cur_ver + 1
                else:
                    new_ver = cur_ver
                self.ctx.storage.update_settings(
                    {"auth_session_minutes": req_mins, "auth_version": new_ver},
                    allow_auth_keys=True,
                )
                if cur_enabled:
                    tok, max_age = self.ctx.auth.issue_token(new_ver, session_minutes=req_mins)
                    persist = req_mins > 0
                    hdrs = [self._cookie_header(tok, max_age) if persist else self._cookie_header("", 0)]
                else:
                    tok, persist, hdrs = "", False, None
                self._send_json(
                    {
                        "ok": True,
                        "auth": {"enabled": cur_enabled, "session_minutes": req_mins},
                        "token": tok,
                        "persist": persist,
                        "settings": self.ctx.storage.get_public_settings(),
                    },
                    extra_headers=hdrs,
                )
                return

            self._send_error_json(400, f"不支持的安全操作: {action}")
            return

        if path == "/api/auth/lock-all":
            st = self.ctx.storage.get_settings()
            new_ver = int(st.get("auth_version", 1) or 1) + 1
            self.ctx.storage.update_settings({"auth_version": new_ver}, allow_auth_keys=True)
            self._send_json({"ok": True, "auth_version": new_ver}, extra_headers=[self._cookie_header("", 0)])
            return

        if path == "/api/feishu/app/chats":
            st = self.ctx.storage.get_settings()
            app_id = str(body.get("app_id") or st.get("notify_feishu_app_id") or "").strip()
            app_secret = str(body.get("app_secret") or st.get("notify_feishu_app_secret") or "").strip()
            if not app_id or not app_secret:
                self._send_error_json(400, "请先填写飞书自建应用 App ID 与 App Secret")
                return
            ok, chats, err = FeishuAppClient(app_id, app_secret).list_chats(page_size=50)
            self._send_json({"ok": ok, "chats": chats, "error": err}, status=200 if ok else 400)
            return

        if path == "/api/feishu/app/bind-code":
            st = self.ctx.storage.get_settings()
            app_id = str(body.get("app_id") or st.get("notify_feishu_app_id") or "").strip()
            app_secret = str(body.get("app_secret") or st.get("notify_feishu_app_secret") or "").strip()
            if not app_id or not app_secret:
                self._send_error_json(400, "请先填写飞书自建应用 App ID 与 App Secret")
                return
            self.ctx.streams.apply_settings(
                {
                    "notify_feishu_app_id": app_id,
                    "notify_feishu_app_secret": app_secret,
                    "notify_feishu_bot_enabled": True,
                }
            )
            bind_info = self.ctx.streams.feishu_bot.create_bind_code(ttl_sec=300)
            self._send_json(
                {
                    "ok": True,
                    **bind_info,
                    "feishu_bot": self.ctx.streams.feishu_bot.get_status(),
                }
            )
            return

        if path == "/api/agent/admin/tokens":
            name = str(body.get("name") or "").strip()
            scope = str(body.get("scope") or "readonly").strip()
            try:
                item, secret = self.ctx.agent.create_token(name=name, scope=scope)
            except Exception as exc:
                self._send_error_json(400, str(exc))
                return
            settings = self.ctx.storage.get_public_settings()
            self._send_json(
                {
                    "ok": True,
                    "token": item,
                    "secret": secret,
                    "agent": self.ctx.agent.get_admin_status(
                        settings,
                        self.ctx.agent_server.status() if self.ctx.agent_server else None,
                    ),
                }
            )
            return

        self._send_error_json(404, f"Unknown API endpoint: {path}")

    def do_DELETE(self) -> None:
        path, qs = self._strip_prefix(self.path)
        if not self._require_auth(qs):
            return
        if path == "/api/captures":
            dir_id = qs.get("dir", [""])[0]
            name = qs.get("name", [""])[0]
            ok = self.ctx.storage.delete_capture_file(dir_id, name)
            self._send_json({"ok": ok}, status=200 if ok else 404)
            return

        if path == "/api/records":
            dir_id = qs.get("dir", [""])[0]
            name = qs.get("name", [""])[0]
            ok = self.ctx.storage.delete_recording_entry(dir_id, name)
            self._send_json({"ok": ok}, status=200 if ok else 404)
            return

        if path == "/api/agent/admin/tokens":
            token_id = qs.get("id", [""])[0].strip()
            ok = self.ctx.agent.revoke_token(token_id)
            settings = self.ctx.storage.get_public_settings()
            self._send_json(
                {
                    "ok": ok,
                    "agent": self.ctx.agent.get_admin_status(
                        settings,
                        self.ctx.agent_server.status() if self.ctx.agent_server else None,
                    ),
                },
                status=200 if ok else 404,
            )
            return

        if path == "/api/notify/history":
            cleared = self.ctx.streams.notifier.clear_history(reset_stats=True)
            st = self.ctx.storage.get_settings()
            self._send_json(
                {
                    "ok": True,
                    "cleared": cleared["cleared"],
                    "notify": self.ctx.streams.notifier.get_status(st),
                }
            )
            return

        if path == "/api/debug/logs":
            log_file = Path(self.ctx.storage.data_var) / "app.log"
            res = clear_debug_logs(log_file)
            self._send_json(res)
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    def _handle_http_mjpeg_stream(self, qs: dict[str, list[str]]) -> None:
        device = qs.get("device", [""])[0]
        fmt = qs.get("format", [None])[0]
        width = qs.get("width", [None])[0]
        height = qs.get("height", [None])[0]
        fps = qs.get("fps", [None])[0]
        try:
            sess = self.ctx.streams.get_or_create_session(
                device,
                fmt=fmt,
                width=int(width) if width else None,
                height=int(height) if height else None,
                fps=int(fps) if fps else None,
            )
        except Exception as exc:
            self._send_error_json(400, str(exc))
            return

        viewer_id = f"mjpeg-{threading.get_ident()}-{time.monotonic_ns()}"
        ch = sess.add_viewer(
            viewer_id,
            fmt=fmt,
            width=int(width) if width else None,
            height=int(height) if height else None,
            fps=int(fps) if fps else None,
        )
        boundary = "frameboundary"
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store, no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        try:
            while not ch.closed.is_set():
                try:
                    frame = ch.frames.get(timeout=1.0)
                except queue.Empty:
                    continue
                part = (
                    f"--{boundary}\r\n"
                    f"Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(frame)}\r\n\r\n"
                ).encode("ascii") + frame + b"\r\n"
                self.wfile.write(part)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            sess.remove_viewer(viewer_id)

    def _handle_http_audio_stream(self, qs: dict[str, list[str]]) -> None:
        pref = (qs.get("device", ["auto"])[0] or "auto").strip()
        ch = self.ctx.streams.audio_manager.get_or_create_channel(pref=pref)
        if ch is None:
            self._send_error_json(404, "未找到可用的 ALSA 麦克风音频设备")
            return
        sub_id = f"http-audio-{threading.get_ident()}-{time.monotonic_ns()}"
        sub = ch.subscribe(sub_id, queue_maxsize=60)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Audio-Format", "s16le")
        self.send_header("X-Audio-Rate", "16000")
        self.send_header("X-Audio-Channels", "1")
        self.send_header("X-Audio-Device", ch.device_id)
        self.send_header("Cache-Control", "no-store, no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        try:
            assert sub.queue is not None
            while True:
                try:
                    item = sub.queue.get(timeout=1.0)
                except queue.Empty:
                    if sub.closed.is_set():
                        break
                    # Detect peer disconnect even when ALSA produces 0 PCM chunks
                    try:
                        rlist, _, _ = select.select([self.connection], [], [], 0)
                        if rlist and self.connection.recv(1, socket.MSG_PEEK) == b"":
                            break
                    except OSError:
                        break
                    continue
                if item is None:
                    break
                _ts_mono, pcm = item
                if pcm:
                    self.wfile.write(pcm)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            ch.unsubscribe(sub_id)

    def _handle_ws_stream(self, qs: dict[str, list[str]]) -> None:
        ws_key = self.headers.get("Sec-WebSocket-Key")
        if not ws_key:
            self._send_error_json(400, "Missing Sec-WebSocket-Key")
            return

        device = qs.get("device", [""])[0]
        fmt = qs.get("format", [None])[0]
        width = qs.get("width", [None])[0]
        height = qs.get("height", [None])[0]
        fps = qs.get("fps", [None])[0]
        dbg_motion = qs.get("debug_motion", ["0"])[0] in ("1", "true", "yes")
        dbg_ai = qs.get("debug_ai", ["0"])[0] in ("1", "true", "yes")
        eco_mode = qs.get("eco", ["0"])[0] in ("1", "true", "yes")
        mute_frames = qs.get("mute_frames", ["0"])[0] in ("1", "true", "yes")

        accept_val = compute_ws_accept(ws_key)
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_val)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        send_lock = threading.Lock()
        sock: socket.socket = self.connection

        def ws_send(opcode: int, payload: bytes) -> bool:
            pkt = encode_ws_frame(opcode, payload)
            with send_lock:
                try:
                    sock.sendall(pkt)
                    return True
                except OSError:
                    return False

        try:
            sess = self.ctx.streams.get_or_create_session(
                device,
                fmt=fmt,
                width=int(width) if width else None,
                height=int(height) if height else None,
                fps=int(fps) if fps else None,
            )
        except Exception as exc:
            ws_send(0x1, json.dumps({"type": "error", "message": str(exc)}, ensure_ascii=False).encode("utf-8"))
            ws_send(0x8, b"")
            return

        viewer_id = f"ws-{threading.get_ident()}-{time.monotonic_ns()}"
        ch = sess.add_viewer(
            viewer_id,
            fmt=fmt,
            width=int(width) if width else None,
            height=int(height) if height else None,
            fps=int(fps) if fps else None,
            eco=eco_mode,
            mute_frames=mute_frames,
        )
        if dbg_motion or dbg_ai:
            sess.set_viewer_debug(viewer_id, dbg_motion, dbg_ai)

        def client_reader() -> None:
            try:
                while not ch.closed.is_set():
                    res = read_ws_frame(sock)
                    if res is None:
                        break
                    opcode, payload = res
                    if opcode == 0x8:
                        ws_send(0x8, b"")
                        break
                    if opcode == 0x9:
                        ws_send(0xA, payload)
                    elif opcode == 0x1:
                        try:
                            msg = json.loads(payload.decode("utf-8"))
                            if isinstance(msg, dict):
                                if msg.get("type") == "ping":
                                    ws_send(0x1, b'{"type":"pong"}')
                                elif msg.get("type") == "debug_opts":
                                    sess.set_viewer_debug(
                                        viewer_id,
                                        debug_motion=bool(msg.get("motion")),
                                        debug_ai=bool(msg.get("ai")),
                                    )
                                elif msg.get("type") == "visibility":
                                    sess.set_viewer_visibility(viewer_id, bool(msg.get("hidden")))
                                elif msg.get("type") == "preview_opts":
                                    eco_opt = msg.get("eco")
                                    mute_opt = msg.get("mute_frames")
                                    sess.set_viewer_preview_opts(
                                        viewer_id,
                                        eco=bool(eco_opt) if eco_opt is not None else None,
                                        mute_frames=bool(mute_opt) if mute_opt is not None else None,
                                    )
                        except Exception:
                            pass
            except OSError:
                pass
            finally:
                ch.close()

        reader = threading.Thread(target=client_reader, daemon=True)
        reader.start()

        try:
            last_keepalive = time.time()
            last_seq = 0
            avg_send_sec = 0.0
            next_frame_ts = 0.0
            while not ch.closed.is_set():
                frame, events, last_seq = ch.wait_next(timeout=15.0, last_frame_seq=last_seq)
                for ev in events:
                    if not ws_send(0x1, json.dumps(ev, ensure_ascii=False).encode("utf-8")):
                        ch.close()
                        break
                if ch.closed.is_set():
                    break
                if frame is not None:
                    now_m = time.monotonic()
                    if now_m >= next_frame_ts:
                        t0 = time.monotonic()
                        if not ws_send(0x2, frame):
                            break
                        elapsed = time.monotonic() - t0
                        avg_send_sec = elapsed if avg_send_sec == 0.0 else (avg_send_sec * 0.6 + elapsed * 0.4)
                        # Throttle slow WAN viewers dynamically while keeping fast LAN links unthrottled
                        if avg_send_sec > 0.08:
                            next_frame_ts = now_m + min(1.0, avg_send_sec * 1.4)
                        elif ch.eco:
                            next_frame_ts = now_m + 0.125
                        else:
                            next_frame_ts = 0.0
                        last_keepalive = time.time()
                elif not events:
                    now = time.time()
                    if now - last_keepalive >= 15.0:
                        if not ws_send(0x9, b"hb"):
                            break
                        last_keepalive = now
        finally:
            ch.close()
            sess.remove_viewer(viewer_id)

    def _resolve_go2rtc_proxy_target(self, device: str) -> tuple[int, str, dict[str, str]]:
        settings = self.ctx.storage.get_settings()
        rtsp_mgr = self.ctx.streams.rtsp_manager
        enabled, api_port = rtsp_mgr.get_local_proxy_info(settings)
        if not enabled:
            raise RuntimeError("go2rtc 推流服务未运行或已关闭 API 端口")
        cams = self.ctx.streams.get_cameras(force=False).get("cameras", [])
        src_name = rtsp_mgr.resolve_stream_name(device, settings, cams)
        if not src_name:
            raise LookupError("未找到指定摄像头对应的 go2rtc 流")
        return api_port, src_name, rtsp_mgr.build_local_api_auth_headers(settings)

    def _handle_rtsp_mse_proxy(self, qs: dict[str, list[str]]) -> None:
        device = qs.get("device", [""])[0]
        try:
            api_port, src_name, auth_hdrs = self._resolve_go2rtc_proxy_target(device)
        except LookupError as exc:
            self._send_error_json(404, str(exc))
            return
        except RuntimeError as exc:
            self._send_error_json(503, str(exc))
            return

        conn = http.client.HTTPConnection("127.0.0.1", api_port, timeout=15)
        try:
            target = f"/api/stream.mp4?{urllib.parse.urlencode({'src': src_name})}"
            conn.request("GET", target, headers=auth_hdrs)
            resp = conn.getresponse()
            if resp.status != 200:
                err_txt = resp.read(512).decode("utf-8", errors="ignore").strip()
                self._send_error_json(resp.status if 400 <= resp.status < 600 else 502, err_txt or f"go2rtc HTTP {resp.status}")
                return
            ctype = resp.getheader("Content-Type") or "video/mp4"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                chunk = resp.read(32768)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, http.client.HTTPException) as exc:
            if not getattr(self, "_headers_buffer", None) and not self.close_connection:
                try:
                    self._send_error_json(502, f"连接 go2rtc 失败: {exc}")
                except OSError:
                    pass
            self.close_connection = True
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_rtsp_webrtc_proxy(self, qs: dict[str, list[str]]) -> None:
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self.close_connection = True
            self._send_error_json(400, "不支持 chunked 请求体")
            return
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            self.close_connection = True
            self._send_error_json(400, "无效的 Content-Length")
            return
        if length <= 0:
            self._send_error_json(400, "缺少 WebRTC SDP Offer")
            return
        if length > 262144:
            self.close_connection = True
            self._send_error_json(413, "SDP 请求体过大")
            return
        raw_body = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                offer_sdp = str((payload or {}).get("sdp") or "")
            except Exception:
                self._send_error_json(400, "无效的 JSON 请求体")
                return
        else:
            offer_sdp = raw_body.decode("utf-8", errors="ignore")
        if not offer_sdp.strip():
            self._send_error_json(400, "空的 WebRTC SDP Offer")
            return

        device = qs.get("device", [""])[0]
        try:
            api_port, src_name, auth_hdrs = self._resolve_go2rtc_proxy_target(device)
        except LookupError as exc:
            self._send_error_json(404, str(exc))
            return
        except RuntimeError as exc:
            self._send_error_json(503, str(exc))
            return

        conn = http.client.HTTPConnection("127.0.0.1", api_port, timeout=10)
        try:
            target = f"/api/webrtc?{urllib.parse.urlencode({'src': src_name})}"
            headers = {**auth_hdrs, "Content-Type": "application/sdp"}
            conn.request("POST", target, body=offer_sdp.encode("utf-8"), headers=headers)
            resp = conn.getresponse()
            answer = resp.read(262144).decode("utf-8", errors="ignore")
            if resp.status < 200 or resp.status >= 300:
                self._send_error_json(resp.status if 400 <= resp.status < 600 else 502, answer.strip() or f"go2rtc HTTP {resp.status}")
                return
            self._send_json({"ok": True, "type": "answer", "sdp": answer})
        except (OSError, http.client.HTTPException) as exc:
            self._send_error_json(502, f"连接 go2rtc 失败: {exc}")
        finally:
            try:
                conn.close()
            except OSError:
                pass


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_class: type, app_ctx: AppContext) -> None:
        self.app_ctx = app_ctx
        super().__init__(server_address, handler_class)


class AgentOnlyHTTPHandler(CameraHTTPHandler):
    """Restricted handler for standalone Agent port: exposes ONLY /mcp and non-admin /api/agent/*."""

    @staticmethod
    def _is_agent_public_path(path: str) -> bool:
        return path == "/mcp" or (path.startswith("/api/agent/") and not path.startswith("/api/agent/admin/"))

    def do_GET(self) -> None:
        path, _qs = self._strip_prefix(self.path)
        if not self._is_agent_public_path(path):
            self._send_error_json(404, "Agent listener only serves /mcp and /api/agent/*")
            return
        super().do_GET()

    def do_POST(self) -> None:
        path, _qs = self._strip_prefix(self.path)
        if not self._is_agent_public_path(path):
            try:
                clen = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                clen = 0
            if clen > 0 or self.headers.get("Transfer-Encoding"):
                self.close_connection = True
            self._send_error_json(404, "Agent listener only serves /mcp and /api/agent/*")
            return
        super().do_POST()

    def do_DELETE(self) -> None:
        self._send_error_json(404, "Agent listener does not expose DELETE endpoints")


class AgentTcpServerController:
    """Lifecycle controller for the optional standalone Agent HTTP listener."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bind: str = ""
        self._port: int = 0
        self._last_error: str = ""

    def sync(self, settings: dict[str, Any]) -> None:
        enabled = bool(settings.get("agent_api_enabled", False))
        bind = str(settings.get("agent_api_bind") or "0.0.0.0").strip()
        if not is_valid_ipv4_bind(bind):
            bind = "0.0.0.0"
        try:
            port = max(1024, min(65535, int(settings.get("agent_api_port", 8556) or 8556)))
        except (TypeError, ValueError):
            port = 8556

        with self._lock:
            if not enabled:
                self._stop_locked()
                self._last_error = ""
                return
            if self._server is not None and self._bind == bind and self._port == port:
                return
            self._stop_locked()
            try:
                srv = ThreadingHTTPServer((bind, port), AgentOnlyHTTPHandler, self.ctx)
            except Exception as exc:
                self._last_error = f"独立监听启动失败 ({bind}:{port}): {exc}"
                print(f"[usb-camera] agent listener failed on {bind}:{port}: {exc}", flush=True)
                return
            self._server = srv
            self._bind = bind
            self._port = port
            self._last_error = ""
            th = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.5},
                daemon=True,
                name=f"agent-http-{port}",
            )
            self._thread = th
            th.start()
            print(f"[usb-camera] agent API listening on http://{bind}:{port}", flush=True)

    def _stop_locked(self) -> None:
        srv = self._server
        th = self._thread
        self._server = None
        self._thread = None
        self._bind = ""
        self._port = 0
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if th is not None and th.is_alive():
            th.join(timeout=2.0)

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "listening": self._server is not None,
                "running": self._server is not None,
                "bind": self._bind,
                "port": self._port,
                "error": self._last_error,
                "last_error": self._last_error,
            }


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, socket_path: str, handler_class: type, app_ctx: AppContext) -> None:
        self.app_ctx = app_ctx
        self.server_name = "unix-socket"
        self.server_port = 0
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        super().__init__(socket_path, handler_class)
        os.chmod(socket_path, 0o666)


def main() -> None:
    parser = argparse.ArgumentParser(description="fnOS USB Camera backend service")
    parser.add_argument("--socket", default=os.environ.get("SOCKET_PATH", ""), help="Unix socket path")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8090")), help="HTTP port when no --socket")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host when using --port")
    args = parser.parse_args()

    www_dir = Path(os.environ.get("WWW_DIR") or (SERVER_DIR.parent / "www"))
    gateway_prefix = os.environ.get("GATEWAY_PREFIX", "/app/usb-camera")
    ffmpeg_bin = os.environ.get("FFMPEG_BIN", "/usr/bin/ffmpeg")

    storage = StorageManager()
    streams = StreamManager(storage=storage, ffmpeg_bin=ffmpeg_bin, socket_path=args.socket)
    ctx = AppContext(www_dir=www_dir, gateway_prefix=gateway_prefix, storage=storage, streams=streams)
    agent_srv = AgentTcpServerController(ctx)
    ctx.agent_server = agent_srv
    streams._on_settings_updated = agent_srv.sync
    agent_srv.sync(storage.get_settings())
    log_debug_event("boot", f"usb-camera v{APP_VERSION} started (ffmpeg={ffmpeg_bin})", echo_stdout=False)

    if args.socket:
        server: Any = ThreadingUnixHTTPServer(args.socket, CameraHTTPHandler, ctx)
        print(f"[usb-camera] listening on unix://{args.socket}", flush=True)
    else:
        server = ThreadingHTTPServer((args.host, args.port), CameraHTTPHandler, ctx)
        print(f"[usb-camera] listening on http://{args.host}:{args.port}{gateway_prefix}", flush=True)

    shutting_down = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        print(f"[usb-camera] received signal {signum}, shutting down...", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        agent_srv.stop()
        streams.shutdown()
        server.server_close()
        if args.socket and os.path.exists(args.socket):
            try:
                os.unlink(args.socket)
            except OSError:
                pass
        print("[usb-camera] exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
