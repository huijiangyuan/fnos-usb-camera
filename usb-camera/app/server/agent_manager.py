"""Agent access control (scoped Bearer tokens + audit log) and MCP / OpenAPI tool executor."""

from __future__ import annotations

import base64
import collections
import datetime as _dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from diag_logger import log_debug_event
from v4l2_probe import control_ptz

SCOPE_LEVELS = {
    "readonly": 1,
    "arming": 2,
    "admin": 3,
}

SCOPE_LABELS = {
    "readonly": "只读查询 (readonly)",
    "arming": "布防与抓拍 (arming)",
    "admin": "管理员 (admin)",
}


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


_TAILSCALE_NET = ipaddress.IPv4Network("100.64.0.0/10")


def is_valid_ipv4_bind(addr: str) -> bool:
    """Return True if addr is a valid IPv4 bind address (including 0.0.0.0, LAN, Tailscale, Docker)."""
    val = str(addr or "").strip()
    if not val:
        return False
    try:
        ipaddress.IPv4Address(val)
        return True
    except (ValueError, ipaddress.AddressValueError):
        return False


_CONTAINER_IF_PREFIXES = (
    "docker",
    "br-",
    "veth",
    "cni",
    "flannel",
    "podman",
    "virbr",
    "kube-",
    "cali",
    "cilium",
)


def _is_container_interface(ifname: str) -> bool:
    return (ifname or "").strip().lower().startswith(_CONTAINER_IF_PREFIXES)


def _classify_ipv4_interface(ifname: str, ip: str) -> tuple[int, str, str]:
    ln = ifname.lower()
    ip_obj = ipaddress.IPv4Address(ip)
    if ln.startswith(("tailscale", "ts", "utun")) or (ip_obj in _TAILSCALE_NET):
        return (0, "tailscale", f"{ip} — {ifname}（Tailscale / 组网）")
    if ln.startswith(("wg", "zt", "tun", "tap", "ppp")):
        return (1, "vpn", f"{ip} — {ifname}（VPN / 虚拟组网）")
    if ln.startswith("wl"):
        return (2, "lan", f"{ip} — {ifname}（无线局域网）")
    if ln.startswith(("en", "eth", "em", "eno", "ens", "enp", "bond", "ovs")):
        return (2, "lan", f"{ip} — {ifname}（局域网）")
    return (3, "other", f"{ip} — {ifname}（其他网卡）")


def list_network_interfaces() -> list[dict[str, str]]:
    """Scan all non-container host IPv4 interfaces (Tailscale/VPN/LAN/other) for Agent bind selection."""
    fixed: list[dict[str, str]] = [
        {
            "ip": "0.0.0.0",
            "ifname": "all",
            "kind": "all",
            "label": "0.0.0.0 — 所有网卡（局域网 / Tailscale / 本机均可连）",
        },
        {
            "ip": "127.0.0.1",
            "ifname": "lo",
            "kind": "loopback",
            "label": "127.0.0.1 — lo（仅 NAS 本机回环）",
        },
    ]
    discovered: list[tuple[int, str, str, str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    def add_pair(ifname: str, ip: str) -> None:
        clean_if = (ifname or "").strip() or "eth"
        clean_ip = (ip or "").strip()
        if (
            not clean_ip
            or clean_ip == "127.0.0.1"
            or _is_container_interface(clean_if)
            or not is_valid_ipv4_bind(clean_ip)
        ):
            return
        key = (clean_if, clean_ip)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        order, kind, label = _classify_ipv4_interface(clean_if, clean_ip)
        discovered.append((order, clean_if.lower(), clean_ip, kind, label))

    parsed_any = False
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, timeout=2)
        for line in out.splitlines():
            m = re.match(r"^\s*\d+:\s+(\S+?)(?:@\S+)?\s+inet\s+(\d+\.\d+\.\d+\.\d+)/\d+", line)
            if m:
                parsed_any = True
                add_pair(m.group(1), m.group(2))
    except Exception:
        pass

    if not parsed_any:
        try:
            out = subprocess.check_output(["ifconfig"], text=True, timeout=2)
            cur_if = ""
            for line in out.splitlines():
                hdr = re.match(r"^([A-Za-z0-9_.:-]+):\s", line)
                if hdr:
                    cur_if = hdr.group(1)
                    continue
                m_ip = re.search(r"^\s+inet\s+(?:addr:)?(\d+\.\d+\.\d+\.\d+)\b", line)
                if m_ip and cur_if:
                    parsed_any = True
                    add_pair(cur_if, m_ip.group(1))
        except Exception:
            pass

    if not parsed_any:
        try:
            host_ip = socket.gethostbyname(socket.gethostname())
            add_pair("host", host_ip)
        except Exception:
            pass

    discovered.sort(key=lambda item: (item[0], item[1], item[2]))
    items = list(fixed)
    for _order, if_key, ip, kind, label in discovered:
        # Preserve original case/ifname extracted before lower()? Re-extract clean ifname from label:
        orig_if = label.split(" — ", 1)[1].split("（", 1)[0]
        items.append({"ip": ip, "ifname": orig_if or if_key, "kind": kind, "label": label})
    return items


class AgentManager:
    """Manages scoped Bearer tokens (SHA-256 at rest) and audit logs for AI Agents."""

    def __init__(self, data_var: Path) -> None:
        self.data_var = Path(data_var)
        self.data_var.mkdir(parents=True, exist_ok=True)
        self.tokens_file = self.data_var / "agent_tokens.json"
        self.audit_file = self.data_var / "agent_audit.json"
        self._lock = threading.RLock()
        self._tokens: list[dict[str, Any]] = self._load_tokens()
        self._audit: collections.deque[dict[str, Any]] = collections.deque(self._load_audit(), maxlen=50)

    def _load_tokens(self) -> list[dict[str, Any]]:
        if not self.tokens_file.exists():
            return []
        try:
            raw = json.loads(self.tokens_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict) and item.get("id") and item.get("token_hash")]
        except Exception:
            pass
        return []

    def _save_tokens_locked(self) -> None:
        tmp = self.tokens_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._tokens, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.tokens_file)

    def _load_audit(self) -> list[dict[str, Any]]:
        if not self.audit_file.exists():
            return []
        try:
            raw = json.loads(self.audit_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw[:50] if isinstance(item, dict)]
        except Exception:
            pass
        return []

    def _save_audit_locked(self) -> None:
        try:
            tmp = self.audit_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self._audit), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.audit_file)
        except OSError:
            pass

    @staticmethod
    def _public_token(rec: dict[str, Any]) -> dict[str, Any]:
        scope = str(rec.get("scope") or "readonly")
        return {
            "id": str(rec["id"]),
            "name": str(rec.get("name") or "未命名 Agent"),
            "prefix": str(rec.get("prefix") or "usbc_****"),
            "scope": scope,
            "scope_label": SCOPE_LABELS.get(scope, scope),
            "created_at": int(rec.get("created_at", 0) or 0),
            "last_used_at": int(rec.get("last_used_at", 0) or 0),
            "call_count": int(rec.get("call_count", 0) or 0),
        }

    def create_token(self, name: str, scope: str = "readonly") -> tuple[dict[str, Any], str]:
        clean_name = (name or "").strip()[:48] or "AI Agent"
        clean_scope = scope if scope in SCOPE_LEVELS else "readonly"
        raw_token = f"usbc_{secrets.token_hex(16)}"
        rec = {
            "id": uuid.uuid4().hex[:12],
            "name": clean_name,
            "prefix": f"{raw_token[:11]}...{raw_token[-4:]}",
            "scope": clean_scope,
            "token_hash": _hash_token(raw_token),
            "created_at": int(time.time()),
            "last_used_at": 0,
            "call_count": 0,
        }
        with self._lock:
            if len(self._tokens) >= 32:
                raise ValueError("最多创建 32 个 Agent Token，请先吊销闲置凭证")
            self._tokens.insert(0, rec)
            self._save_tokens_locked()
            return self._public_token(rec), raw_token

    def revoke_token(self, token_id: str) -> bool:
        tid = (token_id or "").strip()
        if not tid:
            return False
        with self._lock:
            before = len(self._tokens)
            self._tokens = [t for t in self._tokens if t.get("id") != tid]
            if len(self._tokens) == before:
                return False
            self._save_tokens_locked()
            return True

    def authenticate(
        self,
        bearer_token: str,
        required_scope: str = "readonly",
    ) -> tuple[dict[str, Any] | None, str]:
        raw = (bearer_token or "").strip()
        if not raw:
            return None, "缺少 Agent Bearer Token"
        digest = _hash_token(raw)
        req_level = SCOPE_LEVELS.get(required_scope, 1)
        now = int(time.time())
        with self._lock:
            for rec in self._tokens:
                if hmac.compare_digest(str(rec.get("token_hash") or ""), digest):
                    tok_scope = str(rec.get("scope") or "readonly")
                    if SCOPE_LEVELS.get(tok_scope, 0) < req_level:
                        return None, f"权限不足：当前 Token 权限为 {tok_scope}，需要 {required_scope}"
                    rec["last_used_at"] = now
                    rec["call_count"] = int(rec.get("call_count", 0) or 0) + 1
                    self._save_tokens_locked()
                    return self._public_token(rec), ""
        return None, "Agent Bearer Token 无效或已被吊销"

    def record_audit(
        self,
        token_meta: dict[str, Any] | None,
        protocol: str,
        action: str,
        ok: bool,
        summary: str,
    ) -> None:
        entry = {
            "ts": int(time.time()),
            "time_str": _dt.datetime.now().strftime("%H:%M:%S"),
            "token_id": (token_meta or {}).get("id", ""),
            "token_name": (token_meta or {}).get("name", "unknown"),
            "scope": (token_meta or {}).get("scope", ""),
            "protocol": protocol[:16],
            "action": action[:48],
            "ok": bool(ok),
            "summary": str(summary or "")[:160],
        }
        with self._lock:
            self._audit.appendleft(entry)
            self._save_audit_locked()

    def get_admin_status(
        self,
        settings: dict[str, Any],
        server_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            tokens = [self._public_token(t) for t in self._tokens]
            audit = list(self._audit)
        return {
            "enabled": bool(settings.get("agent_api_enabled", False)),
            "port": int(settings.get("agent_api_port", 8556) or 8556),
            "bind": str(settings.get("agent_api_bind") or "0.0.0.0"),
            "server": server_status or {"running": False, "last_error": ""},
            "interfaces": list_network_interfaces(),
            "tokens": tokens,
            "audit": audit,
        }


class AgentToolExecutor:
    """Shared MCP + REST OpenAPI execution layer enforcing scopes and audit logging."""

    TOOLS: list[dict[str, Any]] = [
        {
            "name": "list_cameras",
            "scope": "readonly",
            "description": "列出当前接入 NAS 的全部 USB 摄像头设备、分辨率支持及实时运行状态。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "force": {"type": "boolean", "description": "是否强制重新扫描 V4L2 硬件节点"},
                },
            },
        },
        {
            "name": "get_camera_status",
            "scope": "readonly",
            "description": "获取监控系统总体状态、当前移动侦测/AI/定时录像布防开关、硬件编码器及存储配额。",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "capture_snapshot",
            "scope": "readonly",
            "description": "抓取指定（或默认）USB 摄像头的当前画面，返回 JPEG 图像及抓拍元信息（save_to_nas=true 时需 arming 权限）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "摄像头节点，如 /dev/video0；留空自动选择默认设备"},
                    "save_to_nas": {"type": "boolean", "description": "是否保存到 NAS 抓拍目录（默认 false）"},
                },
            },
        },
        {
            "name": "query_timeline",
            "scope": "readonly",
            "description": "查询指定日期、设备及标签（snapshot/manual/motion/schedule/ai_person/ai_pet）的事件记录与统计计数。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD，默认当天"},
                    "device": {"type": "string", "description": "可选摄像头过滤，如 /dev/video0"},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "可选标签列表"},
                    "limit": {"type": "integer", "description": "返回条数上限（1..100，默认 20）"},
                },
            },
        },
        {
            "name": "set_arming",
            "scope": "arming",
            "description": "切换移动侦测、后台持续布防、AI 识别或定时录像开关（支持可选 camera_id 定向配置）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "motion_enabled": {"type": "boolean"},
                    "motion_background_armed": {"type": "boolean"},
                    "ai_enabled": {"type": "boolean"},
                    "record_schedule_enabled": {"type": "boolean"},
                    "camera_key": {"type": "string", "description": "可选单个摄像头 ID/节点，留空修改全局配置"},
                },
            },
        },
        {
            "name": "start_recording",
            "scope": "arming",
            "description": "在指定或默认摄像头启动手动 MP4 录像并同步至时间轴。",
            "inputSchema": {
                "type": "object",
                "properties": {"device": {"type": "string", "description": "可选设备节点，如 /dev/video0"}},
            },
        },
        {
            "name": "stop_recording",
            "scope": "arming",
            "description": "停止指定或默认摄像头当前正在进行的录像。",
            "inputSchema": {
                "type": "object",
                "properties": {"device": {"type": "string", "description": "可选设备节点，如 /dev/video0"}},
            },
        },
        {
            "name": "control_ptz",
            "scope": "arming",
            "description": "控制支持 V4L2 PTZ 的 USB 摄像头云台方向或变焦。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device": {"type": "string", "description": "可选设备节点"},
                    "action": {"type": "string", "enum": ["pan_left", "pan_right", "tilt_up", "tilt_down", "zoom_in", "zoom_out", "home"]},
                    "steps": {"type": "integer", "description": "步进幅度（默认 1）"},
                },
                "required": ["action"],
            },
        },
    ]

    def __init__(self, storage: Any, streams: Any, agent_mgr: AgentManager) -> None:
        self.storage = storage
        self.streams = streams
        self.agent_mgr = agent_mgr
        self._tool_map = {t["name"]: t for t in self.TOOLS}

    def _resolve_device(self, device: str | None) -> str:
        dev = str(device or "").strip()
        scan = self.streams.get_cameras(force=False)
        cams = scan.get("cameras", [])
        if dev:
            if not any(c["device"] == dev for c in cams):
                raise ValueError(f"未找到可用摄像头设备: {dev}")
            return dev
        if not cams:
            raise ValueError("当前未检测到可用的 USB 摄像头设备")
        pref = str(self.storage.get_settings().get("preferred_device") or "")
        return next((c["device"] for c in cams if c["device"] == pref), cams[0]["device"])

    def required_scope_for_tool(self, name: str, args: dict[str, Any]) -> str:
        spec = self._tool_map.get(name)
        if not spec:
            return "admin"
        if name == "capture_snapshot" and bool(args.get("save_to_nas", False)):
            return "arming"
        return str(spec["scope"])

    def call_tool(
        self,
        name: str,
        args: dict[str, Any] | None,
        token_meta: dict[str, Any],
        protocol: str = "rest",
    ) -> tuple[bool, int, dict[str, Any]]:
        params = args if isinstance(args, dict) else {}
        spec = self._tool_map.get(name)
        if not spec:
            self.agent_mgr.record_audit(token_meta, protocol, name, False, "未知工具")
            return False, 404, {"ok": False, "error": f"未知工具或接口: {name}"}

        req_scope = self.required_scope_for_tool(name, params)
        tok_scope = str(token_meta.get("scope") or "readonly")
        if SCOPE_LEVELS.get(tok_scope, 0) < SCOPE_LEVELS.get(req_scope, 1):
            msg = f"权限不足：当前 Token 为 {tok_scope}，调用 {name} 需要 {req_scope}"
            self.agent_mgr.record_audit(token_meta, protocol, name, False, msg)
            return False, 403, {"ok": False, "error": msg}

        try:
            if name == "list_cameras":
                data = self.streams.get_cameras(force=bool(params.get("force", False)))
                sessions = {s["device"]: s for s in self.streams.status_summary().get("sessions", [])}
                cams = []
                for c in data.get("cameras", []):
                    c_out = dict(c)
                    c_out["session"] = sessions.get(c["device"])
                    cams.append(c_out)
                res = {"ok": True, "count": len(cams), "cameras": cams}
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"返回 {len(cams)} 台设备")
                return True, 200, res

            if name == "get_camera_status":
                st = self.storage.get_public_settings()
                res = {
                    "ok": True,
                    "arming": {
                        "motion_enabled": bool(st.get("motion_enabled", False)),
                        "motion_background_armed": bool(st.get("motion_background_armed", False)),
                        "ai_enabled": bool(st.get("ai_enabled", False)),
                        "ai_ready": self.streams.ai_manager.is_ready(),
                        "record_schedule_enabled": bool(st.get("record_schedule_enabled", False)),
                    },
                    "active_encoder": self.streams.active_encoder(),
                    "quota_stats": self.storage.get_quota_stats(),
                    "runtime": self.streams.status_summary(),
                }
                self.agent_mgr.record_audit(token_meta, protocol, name, True, "查询系统状态")
                return True, 200, res

            if name == "capture_snapshot":
                dev = self._resolve_device(params.get("device"))
                save_to_nas = bool(params.get("save_to_nas", False))
                snap = self.streams.capture_snapshot(device=dev, save_to_nas=save_to_nas)
                b64 = base64.b64encode(snap["bytes"]).decode("ascii")
                res = {
                    "ok": True,
                    "device": dev,
                    "meta": snap["meta"],
                    "mime_type": "image/jpeg",
                    "image_base64": b64,
                }
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"抓拍 {dev} ({len(snap['bytes'])}B)")
                return True, 200, res

            if name == "query_timeline":
                date_str = str(params.get("date") or _dt.datetime.now().strftime("%Y-%m-%d")).strip()
                dev_filter = str(params.get("device") or "").strip() or None
                tags = params.get("tags")
                if isinstance(tags, str):
                    tags = [t.strip() for t in tags.split(",") if t.strip()]
                elif not isinstance(tags, list):
                    tags = None
                limit = max(1, min(100, int(params.get("limit", 20) or 20)))
                data = self.storage.list_timeline(date_str=date_str, device=dev_filter, tags=tags, limit=limit, offset=0)
                res = {"ok": True, **data}
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"查询 {date_str} 返回 {len(data.get('items', []))} 条")
                return True, 200, res

            if name == "set_arming":
                patch: dict[str, Any] = {}
                for k in ("motion_enabled", "motion_background_armed", "ai_enabled", "record_schedule_enabled"):
                    if k in params and params[k] is not None:
                        patch[k] = bool(params[k])
                if not patch:
                    raise ValueError("请至少传入一个布防开关字段（motion_enabled / motion_background_armed / ai_enabled / record_schedule_enabled）")
                cam_key = str(params.get("camera_key") or "").strip()
                updated = self.streams.apply_settings({"camera_profile_patch": {"key": cam_key, "patch": patch}} if cam_key else patch)
                res = {
                    "ok": True,
                    "scope": cam_key or "global",
                    "applied": patch,
                    "motion_enabled": updated.get("motion_enabled"),
                    "motion_background_armed": updated.get("motion_background_armed"),
                    "ai_enabled": updated.get("ai_enabled"),
                    "record_schedule_enabled": updated.get("record_schedule_enabled"),
                }
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"更新布防 {json.dumps(patch, ensure_ascii=False)}")
                return True, 200, res

            if name == "start_recording":
                dev = self._resolve_device(params.get("device"))
                sess = self.streams.get_or_create_session(dev)
                state = sess.start_manual_recording()
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"启动录像 {dev}")
                return True, 200, {"ok": True, "device": dev, "session": state}

            if name == "stop_recording":
                dev = self._resolve_device(params.get("device"))
                sess = self.streams.get_session(dev)
                if not sess:
                    self.agent_mgr.record_audit(token_meta, protocol, name, True, f"{dev} 无活动录像")
                    return True, 200, {"ok": True, "device": dev, "stopped": False}
                out = sess.stop_manual_recording(stop_any=True)
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"停止录像 {dev}")
                return True, 200, {"ok": True, "device": dev, **out}

            if name == "control_ptz":
                dev = self._resolve_device(params.get("device"))
                action = str(params.get("action") or "").strip()
                steps = max(1, min(5, int(params.get("steps", params.get("step_scale", 1)) or 1)))
                ptz_res = control_ptz(dev, action, step_scale=steps)
                log_debug_event("ptz", f"agent control dev={dev} action={action} scale={steps} ok=True")
                self.agent_mgr.record_audit(token_meta, protocol, name, True, f"PTZ {dev}: {action}")
                return True, 200, {"ok": True, "device": dev, "ptz": ptz_res, **ptz_res}

            return False, 400, {"ok": False, "error": f"未实现工具: {name}"}
        except Exception as exc:
            self.agent_mgr.record_audit(token_meta, protocol, name, False, str(exc))
            return False, 400, {"ok": False, "error": str(exc)}

    def handle_mcp_rpc(
        self,
        payload: dict[str, Any],
        token_meta: dict[str, Any],
    ) -> tuple[int, dict[str, Any] | None]:
        """Handle MCP Streamable HTTP JSON-RPC 2.0 request."""
        req_id = payload.get("id")
        method = str(payload.get("method") or "").strip()
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        if method == "notifications/initialized":
            return 202, None

        def ok_resp(result: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": result}

        def err_resp(code: int, message: str, http_status: int = 200) -> tuple[int, dict[str, Any]]:
            return http_status, {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

        if method == "initialize":
            return ok_resp(
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fnos-usb-camera", "version": "2.6.0"},
                }
            )
        if method == "ping":
            return ok_resp({})
        if method == "tools/list":
            tools = [
                {
                    "name": t["name"],
                    "description": f"[{t['scope']}] {t['description']}",
                    "inputSchema": t["inputSchema"],
                }
                for t in self.TOOLS
            ]
            return ok_resp({"tools": tools})
        if method == "tools/call":
            tname = str(params.get("name") or "").strip()
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            ok, status, res = self.call_tool(tname, targs, token_meta=token_meta, protocol="mcp")
            if not ok:
                return ok_resp(
                    {
                        "isError": True,
                        "content": [{"type": "text", "text": f"HTTP {status}: {res.get('error', '执行失败')}"}],
                    }
                )
            if tname == "capture_snapshot" and res.get("image_base64"):
                summary = json.dumps({"device": res.get("device"), "meta": res.get("meta")}, ensure_ascii=False)
                return ok_resp(
                    {
                        "content": [
                            {"type": "image", "data": res["image_base64"], "mimeType": "image/jpeg"},
                            {"type": "text", "text": summary},
                        ],
                    }
                )
            return ok_resp(
                {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                }
            )
        return err_resp(-32601, f"Unsupported MCP method: {method}")

    def build_openapi_schema(self, base_url: str = "") -> dict[str, Any]:
        servers = [{"url": base_url.rstrip("/")}] if base_url else [{"url": "/"}]
        return {
            "openapi": "3.0.3",
            "info": {
                "title": "fnOS USB Camera Agent API",
                "version": "2.6.0",
                "description": "面向个人 AI 助手与自动化系统的监控查询、抓拍及布防控制 OpenAPI。",
            },
            "servers": servers,
            "components": {
                "securitySchemes": {
                    "bearerAuth": {"type": "http", "scheme": "bearer"},
                }
            },
            "security": [{"bearerAuth": []}],
            "paths": {
                "/api/agent/cameras": {"get": {"operationId": "listCameras", "summary": "列出 USB 摄像头与会话状态", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/status": {"get": {"operationId": "getCameraStatus", "summary": "获取布防开关与存储配额状态", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/timeline": {"get": {"operationId": "queryTimeline", "summary": "查询时间轴事件记录", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/snapshot": {"post": {"operationId": "captureSnapshot", "summary": "即时抓拍返回 Base64 JPEG", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/arming": {"post": {"operationId": "setArming", "summary": "切换移动侦测/后台布防/AI/定时录像", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/record/start": {"post": {"operationId": "startRecording", "summary": "启动手动录像", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/record/stop": {"post": {"operationId": "stopRecording", "summary": "停止当前录像", "responses": {"200": {"description": "OK"}}}},
                "/api/agent/ptz": {"post": {"operationId": "controlPtz", "summary": "控制摄像头 PTZ 云台", "responses": {"200": {"description": "OK"}}}},
                "/mcp": {"post": {"operationId": "mcpJsonRpc", "summary": "MCP Streamable HTTP JSON-RPC 2.0 入口", "responses": {"200": {"description": "OK"}}}},
            },
        }
