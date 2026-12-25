"""Zero-dependency MQTT 3.1.1 client and Home Assistant MQTT Discovery bridge (stdlib socket + ssl)."""

from __future__ import annotations

import concurrent.futures
import datetime as _dt
import json
import queue
import re
import select
import socket
import ssl
import struct
import threading
import time
import uuid
from typing import Any, Callable

from diag_logger import log_debug_event
from notifier import compress_jpeg_for_wecom

MAX_MQTT_PACKET_BYTES = 4 * 1024 * 1024
MAX_MQTT_IMAGE_BYTES = 512 * 1024
CONNACK_ERRORS = {
    1: "MQTT 协议版本不受 Broker 支持",
    2: "客户端标识符 (Client ID) 被拒绝",
    3: "MQTT Broker 服务当前不可用",
    4: "MQTT 用户名或密码错误",
    5: "MQTT 账号未获授权",
}
DETECTION_BINARY_SENSORS: tuple[tuple[str, str, str | None, str | None], ...] = (
    ("motion", "移动侦测", "motion", None),
    ("ai_person", "有人活动", "occupancy", None),
    ("ai_pet", "宠物活动", None, "mdi:paw"),
    ("ai_vehicle", "车辆识别", None, "mdi:car"),
    ("ai_package", "包裹识别", None, "mdi:package-variant-closed"),
)


def normalize_mqtt_host(raw: Any) -> str:
    s = str(raw or "").strip()
    for scheme in ("mqtts://", "mqtt://", " ssl://", "tcp://", "ssl://"):
        if s.lower().startswith(scheme.strip()):
            s = s[len(scheme.strip()) :]
            break
    s = s.split("/", 1)[0].strip()
    if s.startswith("["):
        end_b = s.find("]")
        if end_b > 1:
            s = s[1:end_b].strip()
    elif s.count(":") == 1:
        host_part, port_part = s.rsplit(":", 1)
        if port_part.isdigit():
            s = host_part.strip()
    return s[:253]


def validate_mqtt_broker(host: str, port: int) -> tuple[bool, str]:
    clean_host = normalize_mqtt_host(host)
    if not clean_host:
        return False, "请填写 MQTT Broker 地址（如 192.168.1.10 或 127.0.0.1）"
    if any(ch.isspace() or ord(ch) < 32 for ch in clean_host):
        return False, "MQTT Broker 地址包含非法空白或控制字符"
    if not (1 <= int(port) <= 65535):
        return False, "MQTT 端口须在 1 - 65535 之间"
    return True, ""


def sanitize_mqtt_prefix(raw: Any, fallback: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_/-]", "_", str(raw or "").strip())
    s = re.sub(r"/+", "/", s).strip("/")
    return (s[:80] if s else fallback)


def sanitize_object_id(raw: Any, fallback: str = "cam") -> str:
    s = re.sub(r"[^a-z0-9_]", "_", str(raw or "").strip().lower())
    s = re.sub(r"_+", "_", s).strip("_")
    return (s[:48] if s else fallback)


def default_node_id() -> str:
    try:
        host_slug = sanitize_object_id(socket.gethostname(), "fnos")
    except Exception:
        host_slug = "fnos"
    return f"fnos_usbcam_{host_slug}"[:36]


def encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > 268435455:
        raise ValueError(f"MQTT packet length out of range: {length}")
    out = bytearray()
    val = length
    while True:
        encoded = val % 128
        val //= 128
        if val > 0:
            encoded |= 0x80
        out.append(encoded)
        if val == 0:
            break
    return bytes(out)


def read_remaining_length(recv_exact: Callable[[int], bytes | None]) -> int | None:
    multiplier = 1
    value = 0
    for _ in range(4):
        b = recv_exact(1)
        if not b:
            return None
        encoded = b[0]
        value += (encoded & 0x7F) * multiplier
        if value > MAX_MQTT_PACKET_BYTES:
            raise ValueError("MQTT packet exceeds 4MB safety cap")
        if (encoded & 0x80) == 0:
            return value
        multiplier *= 128
    raise ValueError("Malformed MQTT remaining length")


def encode_utf8(text: str) -> bytes:
    raw = str(text or "").encode("utf-8")
    if len(raw) > 65535:
        raw = raw[:65535]
    return struct.pack("!H", len(raw)) + raw


def decode_utf8(buf: bytes, offset: int = 0) -> tuple[str, int]:
    if offset + 2 > len(buf):
        raise ValueError("Truncated MQTT UTF-8 length")
    (slen,) = struct.unpack("!H", buf[offset : offset + 2])
    end = offset + 2 + slen
    if end > len(buf):
        raise ValueError("Truncated MQTT UTF-8 string")
    return buf[offset + 2 : end].decode("utf-8", errors="replace"), end


def build_connect_packet(
    client_id: str,
    *,
    keepalive: int = 30,
    username: str = "",
    password: str = "",
    will_topic: str = "",
    will_payload: bytes = b"",
    will_retain: bool = True,
) -> bytes:
    flags = 0x02  # Clean Session
    payload = bytearray(encode_utf8(client_id))
    if will_topic:
        flags |= 0x04 | (1 << 3)  # Will Flag + Will QoS 1
        if will_retain:
            flags |= 0x20
        payload.extend(encode_utf8(will_topic))
        payload.extend(struct.pack("!H", len(will_payload)) + will_payload)
    if username:
        flags |= 0x80
        payload.extend(encode_utf8(username))
        if password:
            flags |= 0x40
            pw_bytes = password.encode("utf-8")[:65535]
            payload.extend(struct.pack("!H", len(pw_bytes)) + pw_bytes)

    var_header = encode_utf8("MQTT") + bytes([0x04, flags]) + struct.pack("!H", max(5, min(65535, int(keepalive))))
    body = var_header + bytes(payload)
    return bytes([0x10]) + encode_remaining_length(len(body)) + body


def build_publish_packet(
    topic: str,
    payload: bytes,
    *,
    qos: int = 0,
    retain: bool = False,
    packet_id: int = 1,
) -> bytes:
    clean_qos = 1 if qos >= 1 else 0
    first = 0x30 | (clean_qos << 1) | (0x01 if retain else 0x00)
    var_hdr = bytearray(encode_utf8(topic))
    if clean_qos == 1:
        var_hdr.extend(struct.pack("!H", packet_id & 0xFFFF or 1))
    body = bytes(var_hdr) + payload
    return bytes([first]) + encode_remaining_length(len(body)) + body


def build_puback_packet(packet_id: int) -> bytes:
    return b"\x40\x02" + struct.pack("!H", packet_id & 0xFFFF)


def build_subscribe_packet(packet_id: int, topics: list[tuple[str, int]]) -> bytes:
    body = bytearray(struct.pack("!H", packet_id & 0xFFFF or 1))
    for topic_filter, qos in topics:
        body.extend(encode_utf8(topic_filter))
        body.append(max(0, min(1, int(qos))))
    return bytes([0x82]) + encode_remaining_length(len(body)) + bytes(body)


def read_mqtt_packet(sock: socket.socket) -> tuple[int, int, bytes] | None:
    def recv_exact(n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    first = recv_exact(1)
    if not first:
        return None
    pkt_type = (first[0] >> 4) & 0x0F
    flags = first[0] & 0x0F
    rem_len = read_remaining_length(recv_exact)
    if rem_len is None:
        return None
    body = recv_exact(rem_len) if rem_len > 0 else b""
    if body is None:
        return None
    return pkt_type, flags, body


class MqttBridge:
    """Bi-directional Home Assistant MQTT Discovery bridge with zero idle threads when disabled."""

    KEEPALIVE_SEC = 30
    SENSOR_HOLD_SEC = 12.0

    def __init__(self, storage: Any, streams: Any, app_version: str = "") -> None:
        self._storage = storage
        self._streams = streams
        self._app_version = app_version
        self._node_id = default_node_id()

        self._lock = threading.Lock()
        self._cfg_sig: tuple[Any, ...] | None = None
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._cmd_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._outbox: queue.Queue[tuple[str, bytes, int, bool]] = queue.Queue(maxsize=256)

        self._connected = False
        self._last_error = ""
        self._last_connected_str = ""
        self._published_count = 0
        self._received_cmd_count = 0
        self._entities_registered = 0
        self._need_discovery = True
        self._need_state = True
        self._cam_slug_to_dev: dict[str, str] = {}
        self._dev_to_cam_slug: dict[str, str] = {}
        self._sensor_reset_at: dict[tuple[str, str], float] = {}
        self._last_image_pub_ts: dict[str, float] = {}

    @staticmethod
    def _extract_cfg(settings: dict[str, Any]) -> dict[str, Any]:
        try:
            port = max(1, min(65535, int(settings.get("mqtt_port", 1883) or 1883)))
        except (TypeError, ValueError):
            port = 1883
        return {
            "enabled": bool(settings.get("mqtt_enabled", False)),
            "host": normalize_mqtt_host(settings.get("mqtt_host")),
            "port": port,
            "tls": bool(settings.get("mqtt_tls", False)),
            "username": str(settings.get("mqtt_username") or "").strip()[:128],
            "password": str(settings.get("mqtt_password") or "")[:256],
            "topic_prefix": sanitize_mqtt_prefix(settings.get("mqtt_topic_prefix"), "usb_camera"),
            "discovery_prefix": sanitize_mqtt_prefix(settings.get("mqtt_discovery_prefix"), "homeassistant"),
        }

    def get_status(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        st = settings if isinstance(settings, dict) else self._storage.get_settings()
        cfg = self._extract_cfg(st)
        with self._lock:
            return {
                "enabled": cfg["enabled"],
                "configured": bool(cfg["host"]),
                "connected": self._connected,
                "broker": f"{cfg['host']}:{cfg['port']}" if cfg["host"] else "",
                "tls": cfg["tls"],
                "topic_prefix": cfg["topic_prefix"],
                "discovery_prefix": cfg["discovery_prefix"],
                "node_id": self._node_id,
                "entities_registered": self._entities_registered,
                "published_count": self._published_count,
                "received_cmd_count": self._received_cmd_count,
                "last_connected_str": self._last_connected_str,
                "last_error": self._last_error,
            }

    @staticmethod
    def _open_socket(cfg: dict[str, Any], timeout: float = 8.0) -> socket.socket:
        raw_sock = socket.create_connection((cfg["host"], cfg["port"]), timeout=timeout)
        if cfg["tls"]:
            ctx = ssl.create_default_context()
            wrapped = ctx.wrap_socket(raw_sock, server_hostname=cfg["host"])
            wrapped.settimeout(timeout)
            return wrapped
        raw_sock.settimeout(timeout)
        return raw_sock

    def test_connection(self, draft_settings: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        """Perform a synchronous CONNECT -> CONNACK -> DISCONNECT probe without mutating settings."""
        cfg = self._extract_cfg({**self._storage.get_settings(), **(draft_settings or {})})
        ok, err = validate_mqtt_broker(cfg["host"], cfg["port"])
        if not ok:
            return {"ok": False, "message": err}
        sock: socket.socket | None = None
        try:
            sock = self._open_socket(cfg, timeout=timeout)
            cid = f"{self._node_id}_test_{uuid.uuid4().hex[:6]}"
            pkt = build_connect_packet(
                cid,
                keepalive=15,
                username=cfg["username"],
                password=cfg["password"],
            )
            sock.sendall(pkt)
            resp = read_mqtt_packet(sock)
            if resp is None or resp[0] != 2 or len(resp[2]) < 2:
                return {"ok": False, "message": "MQTT Broker 未返回有效的 CONNACK 握手响应"}
            rc = resp[2][1]
            if rc != 0:
                return {"ok": False, "message": CONNACK_ERRORS.get(rc, f"MQTT Broker 拒绝连接 (code={rc})")}
            try:
                sock.sendall(b"\xe0\x00")
            except OSError:
                pass
            proto = "MQTTS (TLS)" if cfg["tls"] else "MQTT"
            return {"ok": True, "message": f"{proto} 连接测试成功 ({cfg['host']}:{cfg['port']})"}
        except ssl.SSLError as exc:
            return {"ok": False, "message": f"TLS 握手失败: {exc}"}
        except OSError as exc:
            return {"ok": False, "message": f"连接 {cfg['host']}:{cfg['port']} 失败: {exc}"}
        except ValueError as exc:
            return {"ok": False, "message": f"MQTT 响应解析失败: {exc}"}
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def sync(self, settings: dict[str, Any] | None = None) -> None:
        st = settings if isinstance(settings, dict) else self._storage.get_settings()
        cfg = self._extract_cfg(st)
        sig = (
            cfg["enabled"],
            cfg["host"],
            cfg["port"],
            cfg["tls"],
            cfg["username"],
            cfg["password"],
            cfg["topic_prefix"],
            cfg["discovery_prefix"],
        )
        ok_broker, broker_err = validate_mqtt_broker(cfg["host"], cfg["port"])
        if not cfg["enabled"] or not ok_broker:
            self.stop()
            with self._lock:
                self._cfg_sig = None
                self._last_error = broker_err if (cfg["enabled"] and not ok_broker) else ""
            return

        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._cfg_sig == sig:
                self._need_discovery = True
                self._need_state = True
                self._wake_evt.set()
                return

        self.stop()
        with self._lock:
            self._cfg_sig = sig
            self._stop_evt = threading.Event()
            self._wake_evt = threading.Event()
            self._need_discovery = True
            self._need_state = True
            self._last_error = ""
            self._cmd_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="mqtt-cmd",
            )
            while not self._outbox.empty():
                try:
                    self._outbox.get_nowait()
                except queue.Empty:
                    break
            t = threading.Thread(
                target=self._worker_loop,
                args=(cfg, self._stop_evt, self._wake_evt),
                name="mqtt-bridge",
                daemon=True,
            )
            self._thread = t
            t.start()

    def stop(self) -> None:
        with self._lock:
            t = self._thread
            stop_evt = self._stop_evt
            wake_evt = self._wake_evt
            cmd_ex = self._cmd_executor
            self._thread = None
            self._cmd_executor = None
            self._connected = False
        stop_evt.set()
        wake_evt.set()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)
        if cmd_ex is not None:
            cmd_ex.shutdown(wait=False, cancel_futures=True)

    def request_state_sync(self, include_discovery: bool = False) -> None:
        with self._lock:
            if self._thread is None:
                return
            if include_discovery:
                self._need_discovery = True
            self._need_state = True
            self._wake_evt.set()

    def _enqueue_publish(self, topic: str, payload: bytes | str, qos: int = 0, retain: bool = False) -> None:
        raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        try:
            self._outbox.put_nowait((topic, raw, qos, retain))
        except queue.Full:
            try:
                self._outbox.get_nowait()
                self._outbox.put_nowait((topic, raw, qos, retain))
            except queue.Empty:
                pass
        self._wake_evt.set()

    def notify_detection(
        self,
        device: str,
        event_kinds: list[str],
        jpeg_bytes: bytes | None = None,
    ) -> None:
        """Publish immediate ON events (and optional latest camera frame) for HA automations."""
        with self._lock:
            if not self._connected or self._thread is None:
                return
            slug = self._dev_to_cam_slug.get(device)
            cfg = self._extract_cfg(self._storage.get_settings())
        if not slug:
            self.request_state_sync(include_discovery=True)
            return

        base = cfg["topic_prefix"]
        now_mono = time.monotonic()
        valid_kinds = {k for k, *_ in DETECTION_BINARY_SENSORS}
        matched = [k for k in event_kinds if k in valid_kinds]
        if not matched and not jpeg_bytes:
            return

        with self._lock:
            for kind in matched:
                self._sensor_reset_at[(slug, kind)] = now_mono + self.SENSOR_HOLD_SEC
            allow_img = bool(
                jpeg_bytes and (now_mono - self._last_image_pub_ts.get(slug, 0.0)) >= 3.0
            )
            if allow_img:
                self._last_image_pub_ts[slug] = now_mono

        for kind in matched:
            self._enqueue_publish(f"{base}/cam/{slug}/event/{kind}", b"ON", qos=0, retain=False)

        if allow_img and jpeg_bytes:
            snap = jpeg_bytes
            if len(snap) > MAX_MQTT_IMAGE_BYTES:
                snap = compress_jpeg_for_wecom(self._streams.ffmpeg_bin, snap, MAX_MQTT_IMAGE_BYTES)
            if 0 < len(snap) <= MAX_MQTT_IMAGE_BYTES:
                self._enqueue_publish(f"{base}/cam/{slug}/image", snap, qos=0, retain=True)

    def build_discovery_entries(
        self,
        cfg: dict[str, Any],
        cameras: list[dict[str, Any]],
    ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, str], dict[str, str]]:
        """Build Home Assistant MQTT Discovery (topic, config_dict) pairs and camera slug maps."""
        base = cfg["topic_prefix"]
        disc = cfg["discovery_prefix"]
        avail_topic = f"{base}/availability"
        dev_info = {
            "identifiers": [self._node_id],
            "name": "飞牛 USB 摄像头监控台",
            "manufacturer": "fnOS Community",
            "model": "USB Camera Console",
            "sw_version": self._app_version or "2.5",
        }
        common = {
            "availability_topic": avail_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": dev_info,
        }

        entries: list[tuple[str, dict[str, Any]]] = [
            (
                f"{disc}/switch/{self._node_id}/arming/config",
                {
                    **common,
                    "name": "后台离家布防",
                    "unique_id": f"{self._node_id}_arming",
                    "state_topic": f"{base}/state/arming",
                    "command_topic": f"{base}/cmd/arming",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:shield-home",
                },
            ),
            (
                f"{disc}/switch/{self._node_id}/notify/config",
                {
                    **common,
                    "name": "主动报警推送",
                    "unique_id": f"{self._node_id}_notify",
                    "state_topic": f"{base}/state/notify",
                    "command_topic": f"{base}/cmd/notify",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:bell-ring",
                },
            ),
            (
                f"{disc}/switch/{self._node_id}/ai/config",
                {
                    **common,
                    "name": "AI 目标识别",
                    "unique_id": f"{self._node_id}_ai",
                    "state_topic": f"{base}/state/ai",
                    "command_topic": f"{base}/cmd/ai",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "icon": "mdi:account-search",
                },
            ),
            (
                f"{disc}/sensor/{self._node_id}/today_events/config",
                {
                    **common,
                    "name": "今日事件总数",
                    "unique_id": f"{self._node_id}_today_events",
                    "state_topic": f"{base}/state/today_events",
                    "unit_of_measurement": "条",
                    "state_class": "total",
                    "icon": "mdi:history",
                },
            ),
            (
                f"{disc}/sensor/{self._node_id}/free_gb/config",
                {
                    **common,
                    "name": "录像分区剩余空间",
                    "unique_id": f"{self._node_id}_free_gb",
                    "state_topic": f"{base}/state/free_gb",
                    "unit_of_measurement": "GB",
                    "device_class": "data_size",
                    "state_class": "measurement",
                    "icon": "mdi:harddisk",
                },
            ),
        ]

        slug_to_dev: dict[str, str] = {}
        dev_to_slug: dict[str, str] = {}
        used_slugs: set[str] = set()
        for idx, cam in enumerate(cameras):
            dev = str(cam.get("device") or "")
            if not dev:
                continue
            raw_slug = sanitize_object_id(cam.get("id") or dev.replace("/dev/", ""), f"cam{idx}")
            slug = raw_slug
            suffix = 2
            while slug in used_slugs:
                slug = f"{raw_slug}_{suffix}"
                suffix += 1
            used_slugs.add(slug)
            slug_to_dev[slug] = dev
            dev_to_slug[dev] = slug
            cname = str(cam.get("name") or dev).strip()

            entries.extend(
                [
                    (
                        f"{disc}/switch/{self._node_id}/{slug}_record/config",
                        {
                            **common,
                            "name": f"{cname} 手动录像",
                            "unique_id": f"{self._node_id}_{slug}_record",
                            "state_topic": f"{base}/cam/{slug}/record",
                            "command_topic": f"{base}/cam/{slug}/cmd/record",
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "icon": "mdi:record-rec",
                        },
                    ),
                    (
                        f"{disc}/button/{self._node_id}/{slug}_snapshot/config",
                        {
                            **common,
                            "name": f"{cname} 立即抓拍",
                            "unique_id": f"{self._node_id}_{slug}_snapshot",
                            "command_topic": f"{base}/cam/{slug}/cmd/snapshot",
                            "payload_press": "PRESS",
                            "icon": "mdi:camera",
                        },
                    ),
                    (
                        f"{disc}/camera/{self._node_id}/{slug}_image/config",
                        {
                            **common,
                            "name": f"{cname} 最新画面",
                            "unique_id": f"{self._node_id}_{slug}_image",
                            "topic": f"{base}/cam/{slug}/image",
                        },
                    ),
                    (
                        f"{disc}/sensor/{self._node_id}/{slug}_fps/config",
                        {
                            **common,
                            "name": f"{cname} 实时帧率",
                            "unique_id": f"{self._node_id}_{slug}_fps",
                            "state_topic": f"{base}/cam/{slug}/fps",
                            "unit_of_measurement": "fps",
                            "state_class": "measurement",
                            "icon": "mdi:video-outline",
                        },
                    ),
                ]
            )
            for kind, label, dev_cls, icon in DETECTION_BINARY_SENSORS:
                bs_cfg: dict[str, Any] = {
                    **common,
                    "name": f"{cname} {label}",
                    "unique_id": f"{self._node_id}_{slug}_{kind}",
                    "state_topic": f"{base}/cam/{slug}/event/{kind}",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                }
                if dev_cls:
                    bs_cfg["device_class"] = dev_cls
                if icon:
                    bs_cfg["icon"] = icon
                entries.append((f"{disc}/binary_sensor/{self._node_id}/{slug}_{kind}/config", bs_cfg))

        return entries, slug_to_dev, dev_to_slug

    def _collect_state_messages(self, cfg: dict[str, Any]) -> list[tuple[str, bytes, bool]]:
        base = cfg["topic_prefix"]
        st = self._storage.get_settings()
        armed = bool(st.get("motion_background_armed") and (st.get("motion_enabled") or st.get("ai_enabled")))
        notify_on = bool(st.get("notify_enabled", False))
        ai_on = bool(st.get("ai_enabled", False))
        today_str = _dt.datetime.now().strftime("%Y-%m-%d")
        tl = self._storage.list_timeline(date_str=today_str, limit=1)
        today_cnt = int((tl.get("counts") or {}).get("all", 0) or 0)
        qs = self._storage.get_quota_stats()
        free_gb = qs.get("free_gb", 0)

        msgs: list[tuple[str, bytes, bool]] = [
            (f"{base}/state/arming", b"ON" if armed else b"OFF", True),
            (f"{base}/state/notify", b"ON" if notify_on else b"OFF", True),
            (f"{base}/state/ai", b"ON" if ai_on else b"OFF", True),
            (f"{base}/state/today_events", str(today_cnt).encode("ascii"), True),
            (f"{base}/state/free_gb", str(free_gb).encode("ascii"), True),
        ]
        with self._lock:
            slug_map = dict(self._slug_map_snapshot())
        for slug, dev in slug_map.items():
            sess = self._streams.get_session(dev)
            rec_on = bool(sess and (sess.manual_recording or (sess._recorder is not None)))
            fps_val = round(float(sess.current_fps), 1) if (sess and sess._running) else 0.0
            msgs.append((f"{base}/cam/{slug}/record", b"ON" if rec_on else b"OFF", True))
            msgs.append((f"{base}/cam/{slug}/fps", str(fps_val).encode("ascii"), True))
        return msgs

    def _slug_map_snapshot(self) -> dict[str, str]:
        return self._cam_slug_to_dev

    def _handle_command(self, cfg: dict[str, Any], topic: str, payload: bytes) -> None:
        base = cfg["topic_prefix"]
        val = payload.decode("utf-8", errors="ignore").strip().upper()
        is_on = val in ("ON", "1", "TRUE", "ARM", "ARMED", "START")
        is_off = val in ("OFF", "0", "FALSE", "DISARM", "DISARMED", "STOP")
        with self._lock:
            self._received_cmd_count += 1
            slug_map = dict(self._cam_slug_to_dev)

        log_debug_event("mqtt", f"cmd topic={topic} val={val[:24]}")
        try:
            if topic == f"{base}/cmd/arming":
                if is_on:
                    self._streams.apply_settings({"motion_enabled": True, "motion_background_armed": True})
                elif is_off:
                    self._streams.apply_settings({"motion_background_armed": False})
            elif topic == f"{base}/cmd/notify":
                if is_on or is_off:
                    self._streams.apply_settings({"notify_enabled": is_on})
            elif topic == f"{base}/cmd/ai":
                if is_on and not self._streams.ai_manager.is_ready():
                    log_debug_event("mqtt", "ignored AI ON command because AI runtime/model is not installed")
                elif is_on or is_off:
                    self._streams.apply_settings({"ai_enabled": is_on})
            elif topic.startswith(f"{base}/cam/"):
                rest = topic[len(f"{base}/cam/") :]
                parts = rest.split("/")
                if len(parts) == 3 and parts[1] == "cmd":
                    slug, _, action = parts
                    dev = slug_map.get(slug)
                    if not dev:
                        return
                    if action == "record":
                        if is_on:
                            sess = self._streams.get_or_create_session(dev)
                            sess.start_manual_recording()
                        elif is_off:
                            sess = self._streams.get_session(dev)
                            if sess is not None:
                                sess.stop_manual_recording()
                    elif action == "snapshot":
                        snap = self._streams.capture_snapshot(dev, save_to_nas=True)
                        img = snap.get("bytes") or b""
                        if len(img) > MAX_MQTT_IMAGE_BYTES:
                            img = compress_jpeg_for_wecom(self._streams.ffmpeg_bin, img, MAX_MQTT_IMAGE_BYTES)
                        if 0 < len(img) <= MAX_MQTT_IMAGE_BYTES:
                            self._enqueue_publish(f"{base}/cam/{slug}/image", img, qos=0, retain=True)
        except Exception as exc:
            log_debug_event("mqtt", f"command execution error topic={topic}: {exc}")
        finally:
            self.request_state_sync()

    def _worker_loop(
        self,
        cfg: dict[str, Any],
        stop_evt: threading.Event,
        wake_evt: threading.Event,
    ) -> None:
        backoff = 2.0
        pkt_seq = 1
        base = cfg["topic_prefix"]
        avail_topic = f"{base}/availability"

        def next_pkt_id() -> int:
            nonlocal pkt_seq
            pkt_seq = (pkt_seq % 65534) + 1
            return pkt_seq

        while not stop_evt.is_set():
            sock: socket.socket | None = None
            try:
                sock = self._open_socket(cfg, timeout=10.0)
                cid = f"{self._node_id}_{uuid.uuid4().hex[:6]}"
                conn_pkt = build_connect_packet(
                    cid,
                    keepalive=self.KEEPALIVE_SEC,
                    username=cfg["username"],
                    password=cfg["password"],
                    will_topic=avail_topic,
                    will_payload=b"offline",
                    will_retain=True,
                )
                sock.sendall(conn_pkt)
                resp = read_mqtt_packet(sock)
                if resp is None or resp[0] != 2 or len(resp[2]) < 2:
                    raise ConnectionError("Broker 未返回有效的 CONNACK 响应")
                rc = resp[2][1]
                if rc != 0:
                    raise ConnectionError(CONNACK_ERRORS.get(rc, f"Broker 拒绝连接 (code={rc})"))

                # Subscribe to global and per-camera command topics
                sub_pkt = build_subscribe_packet(
                    next_pkt_id(),
                    [(f"{base}/cmd/#", 1), (f"{base}/cam/+/cmd/#", 1)],
                )
                sock.sendall(sub_pkt)
                sock.sendall(build_publish_packet(avail_topic, b"online", qos=1, retain=True, packet_id=next_pkt_id()))

                with self._lock:
                    self._connected = True
                    self._last_error = ""
                    self._last_connected_str = _dt.datetime.now().strftime("%m-%d %H:%M:%S")
                    self._need_discovery = True
                    self._need_state = True
                backoff = 2.0
                log_debug_event("mqtt", f"connected broker={cfg['host']}:{cfg['port']} prefix={base}")

                last_tx_mono = time.monotonic()
                last_rx_mono = last_tx_mono
                last_ping_mono = 0.0
                last_state_mono = 0.0

                while not stop_evt.is_set():
                    now_mono = time.monotonic()
                    if (now_mono - last_rx_mono) >= (self.KEEPALIVE_SEC * 1.5):
                        raise ConnectionError("MQTT Broker 心跳响应超时")

                    with self._lock:
                        do_disc = self._need_discovery
                        do_state = self._need_state or (now_mono - last_state_mono >= 30.0)
                        self._need_discovery = False
                        self._need_state = False
                        expired = [
                            key for key, due in list(self._sensor_reset_at.items()) if now_mono >= due
                        ]
                        for key in expired:
                            self._sensor_reset_at.pop(key, None)

                    if do_disc:
                        cams = self._streams.get_cameras(force=False).get("cameras", [])
                        entries, s2d, d2s = self.build_discovery_entries(cfg, cams)
                        with self._lock:
                            self._cam_slug_to_dev = s2d
                            self._dev_to_cam_slug = d2s
                            self._entities_registered = len(entries)
                        for disc_topic, disc_payload in entries:
                            raw_json = json.dumps(disc_payload, ensure_ascii=False).encode("utf-8")
                            sock.sendall(
                                build_publish_packet(disc_topic, raw_json, qos=1, retain=True, packet_id=next_pkt_id())
                            )
                        # Initialize binary sensors to OFF so HA doesn't show Unknown
                        for slug in s2d:
                            for kind, *_ in DETECTION_BINARY_SENSORS:
                                sock.sendall(build_publish_packet(f"{base}/cam/{slug}/event/{kind}", b"OFF", qos=0, retain=False))
                        with self._lock:
                            self._published_count += len(entries)
                        last_tx_mono = time.monotonic()

                    if do_state:
                        state_msgs = self._collect_state_messages(cfg)
                        for st_topic, st_bytes, st_ret in state_msgs:
                            sock.sendall(build_publish_packet(st_topic, st_bytes, qos=0, retain=st_ret))
                        with self._lock:
                            self._published_count += len(state_msgs)
                        last_state_mono = time.monotonic()
                        last_tx_mono = last_state_mono

                    for slug, kind in expired:
                        sock.sendall(build_publish_packet(f"{base}/cam/{slug}/event/{kind}", b"OFF", qos=0, retain=False))
                        last_tx_mono = time.monotonic()

                    drained = 0
                    while drained < 32:
                        try:
                            o_topic, o_bytes, o_qos, o_ret = self._outbox.get_nowait()
                        except queue.Empty:
                            break
                        sock.sendall(
                            build_publish_packet(
                                o_topic,
                                o_bytes,
                                qos=o_qos,
                                retain=o_ret,
                                packet_id=next_pkt_id() if o_qos >= 1 else 1,
                            )
                        )
                        drained += 1
                    if drained:
                        with self._lock:
                            self._published_count += drained
                        last_tx_mono = time.monotonic()

                    now_check = time.monotonic()
                    if (
                        (now_check - last_tx_mono) >= (self.KEEPALIVE_SEC * 0.75)
                        or (now_check - last_rx_mono) >= (self.KEEPALIVE_SEC * 0.75)
                    ) and (now_check - last_ping_mono) >= 5.0:
                        sock.sendall(b"\xc0\x00")  # PINGREQ
                        last_tx_mono = now_check
                        last_ping_mono = now_check

                    wait_sec = 0.0 if (wake_evt.is_set() or not self._outbox.empty()) else 0.15
                    wake_evt.clear()
                    rlist, _, _ = select.select([sock], [], [], wait_sec)
                    if rlist:
                        while not stop_evt.is_set():
                            pkt = read_mqtt_packet(sock)
                            if pkt is None:
                                raise ConnectionError("MQTT Broker 已断开连接")
                            last_rx_mono = time.monotonic()
                            ptype, pflags, pbody = pkt
                            if ptype == 3:  # PUBLISH
                                qos = (pflags >> 1) & 0x03
                                in_topic, idx = decode_utf8(pbody, 0)
                                if qos >= 1:
                                    if idx + 2 <= len(pbody):
                                        (pid,) = struct.unpack("!H", pbody[idx : idx + 2])
                                        idx += 2
                                        if qos == 1:
                                            sock.sendall(build_puback_packet(pid))
                                            last_tx_mono = last_rx_mono
                                    else:
                                        idx = len(pbody)
                                msg_payload = pbody[idx:]
                                with self._lock:
                                    cmd_ex = self._cmd_executor
                                if cmd_ex is not None:
                                    try:
                                        cmd_ex.submit(self._handle_command, cfg, in_topic, msg_payload)
                                    except RuntimeError:
                                        pass
                            if not (hasattr(sock, "pending") and sock.pending() > 0):
                                break

                # Clean shutdown: publish offline + DISCONNECT
                try:
                    sock.sendall(build_publish_packet(avail_topic, b"offline", qos=0, retain=True))
                    sock.sendall(b"\xe0\x00")
                except OSError:
                    pass
                break
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = str(exc)[:180]
                if not stop_evt.is_set():
                    log_debug_event("mqtt", f"connection lost ({exc}), retry in {backoff:.0f}s")
                    stop_evt.wait(backoff)
                    backoff = min(30.0, backoff * 1.8)
            finally:
                with self._lock:
                    self._connected = False
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
