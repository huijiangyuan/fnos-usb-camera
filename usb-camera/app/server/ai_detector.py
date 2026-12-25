"""Zero-dependency controller for optional on-demand YOLOv8n AI person/pet detection.

Neither the runtime (`onnxruntime`) nor the `.onnx` model is bundled inside the app package;
users explicitly install the runtime and download, upload, or import their `.onnx` model.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

from storage import safe_open_remote_url, validate_custom_path, validate_remote_http_url

DEFAULT_MODEL_URL = "https://hf-mirror.com/Kalray/yolov8/resolve/main/yolov8n.onnx"
PIP_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
MIN_MODEL_BYTES = 100 * 1024
MAX_MODEL_BYTES = 150 * 1024 * 1024
VALID_AI_TARGETS = ("person", "pet", "vehicle", "package", "custom")
_TAG_SAFE_RE = re.compile(r"^[a-z0-9_]{1,24}$")


def normalize_ai_targets(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return ["person", "pet"]
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip().lower()
        if s in VALID_AI_TARGETS and s not in out:
            out.append(s)
    return out or ["person"]


VALID_AI_PROVIDERS = ("auto", "cpu", "openvino", "cuda")


def normalize_ai_provider(raw: Any) -> str:
    val = str(raw or "auto").strip().lower()
    return val if val in VALID_AI_PROVIDERS else "auto"


def normalize_ai_input_size(raw: Any, fallback: int = 640) -> int:
    try:
        if isinstance(raw, bool):
            raise ValueError("bool not allowed")
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return fallback
    if val <= 0:
        return fallback
    return max(160, min(1280, int(round(val / 32.0)) * 32))


def parse_custom_classes(raw: str) -> dict[str, list[str]]:
    """Parse user-entered custom ONNX class mapping lines (``id:tag:label`` or ``id:label``)."""
    text = str(raw or "").strip()
    if not text:
        return {}
    mapping: dict[str, list[str]] = {}
    for token in re.split(r"[,;\n\r]+", text):
        entry = token.strip()
        if not entry or ":" not in entry:
            continue
        parts = [p.strip() for p in entry.split(":", 2)]
        try:
            cid = int(parts[0])
        except ValueError:
            continue
        if cid < 0 or cid >= 1000:
            continue
        if len(parts) >= 3:
            tag = parts[1].lower()
            if not _TAG_SAFE_RE.match(tag):
                tag = "custom"
            label = (parts[2] or f"目标{cid}")[:20]
        else:
            tag = "custom"
            label = (parts[1] or f"目标{cid}")[:20]
        mapping[str(cid)] = [tag, label]
        if len(mapping) >= 64:
            break
    return mapping


def normalize_tripwire_line(raw: Any) -> list[list[float]]:
    """Normalize a 2-point tripwire segment into ``[[x1, y1], [x2, y2]]`` within [0, 1]."""
    if not isinstance(raw, list) or len(raw) != 2:
        return []
    pts: list[list[float]] = []
    for pt in raw:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            return []
        try:
            fx = float(pt[0])
            fy = float(pt[1])
        except (TypeError, ValueError):
            return []
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return []
        x = max(0.0, min(1.0, fx))
        y = max(0.0, min(1.0, fy))
        pts.append([round(x, 4), round(y, 4)])
    if abs(pts[0][0] - pts[1][0]) < 1e-3 and abs(pts[0][1] - pts[1][1]) < 1e-3:
        return []
    return pts


def _bbox_iou(a: list[float], b: list[float]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    xx1 = max(ax1, bx1)
    yy1 = max(ay1, by1)
    xx2 = min(ax2, bx2)
    yy2 = min(ay2, by2)
    inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> bool:
    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def _on_seg(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> bool:
        return min(a[0], c[0]) - 1e-9 <= b[0] <= max(a[0], c[0]) + 1e-9 and min(a[1], c[1]) - 1e-9 <= b[1] <= max(a[1], c[1]) + 1e-9

    o1 = _orient(p1, p2, q1)
    o2 = _orient(p1, p2, q2)
    o3 = _orient(q1, q2, p1)
    o4 = _orient(q1, q2, p2)
    if (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0):
        return True
    if abs(o1) < 1e-9 and _on_seg(p1, q1, p2):
        return True
    if abs(o2) < 1e-9 and _on_seg(p1, q2, p2):
        return True
    if abs(o3) < 1e-9 and _on_seg(q1, p1, q2):
        return True
    if abs(o4) < 1e-9 and _on_seg(q1, p2, q2):
        return True
    return False


class ObjectTracker:
    """Lightweight IoU tracker for dwell-time (loitering) and virtual tripwire crossing rules."""

    def __init__(self, iou_thresh: float = 0.30, expire_sec: float = 3.0) -> None:
        self.iou_thresh = float(iou_thresh)
        self.expire_sec = float(expire_sec)
        self._next_id = 1
        self._tracks: dict[int, dict[str, Any]] = {}

    def reset(self) -> None:
        self._tracks.clear()
        self._next_id = 1

    def update(
        self,
        detections: list[dict[str, Any]],
        now: float | None = None,
        dwell_sec: float = 0.0,
        tripwire_line: list[list[float]] | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        # Drop stale tracks
        for tid in [k for k, tr in self._tracks.items() if (ts - tr["last_ts"]) > self.expire_sec]:
            self._tracks.pop(tid, None)

        line = normalize_tripwire_line(tripwire_line) if tripwire_line else []
        dwell_min = max(0.0, float(dwell_sec or 0.0))
        rules_active = dwell_min > 0.0 or bool(line)

        matched_tracks: set[int] = set()
        tracked: list[dict[str, Any]] = []
        alert_dets: list[dict[str, Any]] = []
        alert_tags: list[str] = []
        tripwire_hits = 0

        for det in detections:
            bbox = det.get("bbox")
            if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            bx = [float(v) for v in bbox]
            tag = str(det.get("tag") or "custom")
            cx = (bx[0] + bx[2]) * 0.5
            cy = (bx[1] + bx[3]) * 0.5

            best_tid = -1
            best_iou = self.iou_thresh
            for tid, tr in self._tracks.items():
                if tid in matched_tracks or tr["tag"] != tag:
                    continue
                iou = _bbox_iou(tr["bbox"], bx)
                if iou >= best_iou:
                    best_iou = iou
                    best_tid = tid

            crossed_now = False
            if best_tid >= 0:
                tr = self._tracks[best_tid]
                prev_c = tr["center"]
                tr["bbox"] = bx
                tr["center"] = (cx, cy)
                tr["last_ts"] = ts
                matched_tracks.add(best_tid)
                if line and not tr["crossed"]:
                    q1 = (line[0][0], line[0][1])
                    q2 = (line[1][0], line[1][1])
                    if _segments_intersect(prev_c, (cx, cy), q1, q2):
                        tr["crossed"] = True
                        crossed_now = True
            else:
                best_tid = self._next_id
                self._next_id += 1
                self._tracks[best_tid] = {
                    "tag": tag,
                    "bbox": bx,
                    "center": (cx, cy),
                    "first_ts": ts,
                    "last_ts": ts,
                    "crossed": False,
                }
                matched_tracks.add(best_tid)

            elapsed = max(0.0, ts - float(self._tracks[best_tid]["first_ts"]))
            dwell_ok = dwell_min > 0.0 and elapsed >= dwell_min
            qualified = True if not rules_active else (dwell_ok or crossed_now)
            if crossed_now:
                tripwire_hits += 1

            det_out = dict(det)
            det_out["track_id"] = best_tid
            det_out["dwell_sec"] = round(elapsed, 1)
            det_out["crossed_line"] = crossed_now
            det_out["alert_qualified"] = qualified
            tracked.append(det_out)
            if qualified:
                alert_dets.append(det_out)
                if tag not in alert_tags:
                    alert_tags.append(tag)

        return {
            "detections": tracked,
            "alert_detections": alert_dets,
            "alert_tags": alert_tags,
            "tripwire_hits": tripwire_hits,
            "rules_active": rules_active,
        }


def _is_valid_http_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("https://") or u.startswith("http://")


def _validate_onnx_header(head_bytes: bytes) -> None:
    stripped = (head_bytes or b"").lstrip()[:64].lower()
    if stripped.startswith((b"<!doctype", b"<html", b"<?xml", b"{")):
        raise ValueError("文件内容疑似网页或 JSON 错误响应，不是有效的 .onnx 模型")
    if len(head_bytes) < 16:
        raise ValueError("模型文件头部过短，不是有效的 .onnx 模型")


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


class AiManager:
    """Manages separated AI runtime venv, user-acquired ONNX model, and lazy on-demand worker."""

    def __init__(self, data_var: Path, server_dir: Path | None = None) -> None:
        self.data_var = Path(data_var)
        self.server_dir = Path(server_dir or Path(__file__).resolve().parent)
        self.venv_dir = self.data_var / "ai-venv"
        self.model_dir = self.data_var / "models"
        self.model_path = self.model_dir / "yolov8n.onnx"
        self.ai_python = self.venv_dir / "bin" / "python3"
        self.worker_script = self.server_dir / "ai_worker.py"

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._preferred_provider = "auto"
        self._preferred_input_size = 640
        self._worker_meta: dict[str, Any] = {}
        self._installing = False
        self._install_log: list[str] = []
        self._install_error = ""

    def configure(self, provider: str = "auto", input_size: int = 640) -> None:
        p = normalize_ai_provider(provider)
        sz = normalize_ai_input_size(input_size, 640)
        with self._lock:
            if (p, sz) != (self._preferred_provider, self._preferred_input_size):
                self._preferred_provider = p
                self._preferred_input_size = sz
                self._worker_meta = {}
                self._stop_worker_locked()

    def is_ready(self) -> bool:
        return (
            self.ai_python.exists()
            and self.model_path.exists()
            and self.model_path.stat().st_size >= MIN_MODEL_BYTES
        )

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            pid = self._proc.pid if (self._proc and self._proc.poll() is None) else None
            venv_ok = self.ai_python.exists()
            model_ok = self.model_path.exists() and self.model_path.stat().st_size >= MIN_MODEL_BYTES
            runtime_mb = round(_dir_size_bytes(self.venv_dir) / (1024 * 1024), 1) if venv_ok else 0.0
            model_mb = round(self.model_path.stat().st_size / (1024 * 1024), 2) if self.model_path.exists() else 0.0
            return {
                "ready": bool(venv_ok and model_ok),
                "venv_exists": venv_ok,
                "model_exists": model_ok,
                "runtime_size_mb": runtime_mb,
                "model_size_mb": model_mb,
                "default_model_url": DEFAULT_MODEL_URL,
                "installing": self._installing,
                "install_error": self._install_error,
                "install_log": list(self._install_log[-25:]),
                "running_pid": pid,
                "preferred_provider": self._preferred_provider,
                "preferred_input_size": self._preferred_input_size,
                "active_provider": str(self._worker_meta.get("active_provider") or ""),
                "available_providers": list(self._worker_meta.get("available_providers") or []),
                "input_size": list(self._worker_meta.get("input_size") or []),
                "dynamic_input": self._worker_meta.get("dynamic_input"),
            }

    def _log(self, msg: str) -> None:
        with self._lock:
            self._install_log.append(msg)
            self._install_log = self._install_log[-100:]

    def install_async(self, download_model: bool = False, model_url: str = "") -> dict[str, Any]:
        return self.install_runtime_async(download_model=download_model, model_url=model_url)

    def install_runtime_async(self, download_model: bool = False, model_url: str = "") -> dict[str, Any]:
        clean_url = (model_url or "").strip()
        if download_model and clean_url:
            try:
                validate_remote_http_url(clean_url)
            except ValueError as exc:
                return {"started": False, "message": str(exc)}
        with self._lock:
            if self._installing:
                return {"started": False, "message": "AI 组件正在安装中，请稍候"}
            self._installing = True
            self._install_error = ""
            self._install_log = ["开始安装 AI 推理运行时 (onnxruntime + numpy + pillow)..."]
        t = threading.Thread(
            target=self._run_install_runtime,
            args=(bool(download_model), clean_url),
            daemon=True,
        )
        t.start()
        return {"started": True, "message": "已启动后台安装"}

    def download_model_async(self, model_url: str) -> dict[str, Any]:
        url = validate_remote_http_url(model_url)
        with self._lock:
            if self._installing:
                return {"started": False, "message": "当前已有下载/安装任务正在执行"}
            self._installing = True
            self._install_error = ""
            self._install_log = [f"开始下载 ONNX 模型: {url}"]
        threading.Thread(target=self._run_download_model, args=(url,), daemon=True).start()
        return {"started": True, "message": "已开始后台下载模型"}

    def _download_model_to_disk(self, url: str) -> None:
        self.model_dir.mkdir(parents=True, exist_ok=True)
        tmp_model = self.model_path.with_suffix(".tmp")
        total = 0
        head_sample = bytearray()
        try:
            with safe_open_remote_url(url, timeout=180) as resp, open(tmp_model, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(head_sample) < 128:
                        head_sample.extend(chunk[: 128 - len(head_sample)])
                    total += len(chunk)
                    if total > MAX_MODEL_BYTES:
                        raise RuntimeError("模型文件超过 150 MB 限制")
                    out.write(chunk)
            if total < MIN_MODEL_BYTES:
                raise RuntimeError("下载的文件过小，不是有效的 ONNX 模型")
            _validate_onnx_header(bytes(head_sample))
            with self._lock:
                self._stop_worker_locked()
                self._worker_meta = {}
                os.replace(tmp_model, self.model_path)
        finally:
            if tmp_model.exists():
                tmp_model.unlink(missing_ok=True)

    def _run_download_model(self, url: str) -> None:
        try:
            self._download_model_to_disk(url)
            mb = round(self.model_path.stat().st_size / (1024 * 1024), 2)
            self._log(f"ONNX 模型下载完成 ({mb} MB)！")
        except Exception as exc:
            with self._lock:
                self._install_error = str(exc)
            self._log(f"模型下载失败: {exc}")
        finally:
            with self._lock:
                self._installing = False

    def _run_install_runtime(self, download_model: bool, custom_url: str) -> None:
        try:
            self.model_dir.mkdir(parents=True, exist_ok=True)
            py_bin = sys.executable or "/usr/bin/python3"

            if not self.ai_python.exists():
                self._log("1/2 正在创建隔离 Python 虚拟环境...")
                proc = subprocess.run([py_bin, "-m", "venv", str(self.venv_dir)], capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr or proc.stdout or "创建 venv 失败")

            self._log("2/2 正在从清华镜像安装 onnxruntime / numpy / pillow...")
            pip_cmd = [
                str(self.ai_python),
                "-m",
                "pip",
                "install",
                "--no-cache-dir",
                "-i",
                PIP_MIRROR,
                "onnxruntime",
                "numpy",
                "pillow",
            ]
            proc = subprocess.run(pip_cmd, capture_output=True, text=True, timeout=600)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or "pip 安装失败")[-800:])

            if download_model:
                target_url = custom_url or DEFAULT_MODEL_URL
                self._log(f"正在从指定地址下载 ONNX 模型: {target_url}")
                self._download_model_to_disk(target_url)

            self._log("AI 推理运行时安装完成！")
        except Exception as exc:
            with self._lock:
                self._install_error = str(exc)
            self._log(f"安装失败: {exc}")
        finally:
            with self._lock:
                self._installing = False

    def save_uploaded_model(self, filename: str, stream: BinaryIO, content_length: int) -> dict[str, Any]:
        """Stream an uploaded `.onnx` model file atomically into model storage."""
        clean_name = Path(filename or "").name
        if not clean_name.lower().endswith(".onnx"):
            raise ValueError("仅支持上传 .onnx 格式模型文件")
        if content_length < MIN_MODEL_BYTES or content_length > MAX_MODEL_BYTES:
            raise ValueError("模型文件大小需在 100 KB ~ 150 MB 之间")

        self.model_dir.mkdir(parents=True, exist_ok=True)
        tmp_model = self.model_path.with_suffix(".upload.tmp")
        remaining = content_length
        received = 0
        head_sample = bytearray()
        try:
            with open(tmp_model, "wb") as out:
                while remaining > 0:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        break
                    if len(head_sample) < 128:
                        head_sample.extend(chunk[: 128 - len(head_sample)])
                    out.write(chunk)
                    received += len(chunk)
                    remaining -= len(chunk)
            if received != content_length:
                raise ValueError("模型文件上传不完整，请重试")
            _validate_onnx_header(bytes(head_sample))
            with self._lock:
                self._stop_worker_locked()
                self._worker_meta = {}
                os.replace(tmp_model, self.model_path)
        finally:
            if tmp_model.exists():
                tmp_model.unlink(missing_ok=True)
        return self.get_status()

    def import_local_model(self, path_str: str) -> dict[str, Any]:
        """Import an `.onnx` model file from an authorized local NAS path."""
        ok, err, src = validate_custom_path(path_str)
        if not ok or src is None:
            raise ValueError(err or "路径不合法")
        if not src.exists() or not src.is_file():
            raise ValueError(f"找不到模型文件: {src}")
        if src.suffix.lower() != ".onnx":
            raise ValueError("仅支持导入 .onnx 格式模型文件")
        sz = src.stat().st_size
        if sz < MIN_MODEL_BYTES or sz > MAX_MODEL_BYTES:
            raise ValueError("模型文件大小需在 100 KB ~ 150 MB 之间")
        with open(src, "rb") as fh:
            _validate_onnx_header(fh.read(128))

        self.model_dir.mkdir(parents=True, exist_ok=True)
        tmp_model = self.model_path.with_suffix(".import.tmp")
        try:
            shutil.copyfile(src, tmp_model)
            with self._lock:
                self._stop_worker_locked()
                self._worker_meta = {}
                os.replace(tmp_model, self.model_path)
        finally:
            if tmp_model.exists():
                tmp_model.unlink(missing_ok=True)
        return self.get_status()

    def uninstall(self) -> dict[str, Any]:
        """Stop any active AI worker and remove ai-venv and downloaded/uploaded models."""
        with self._lock:
            self._stop_worker_locked()
            self._worker_meta = {}
            freed = _dir_size_bytes(self.venv_dir) + _dir_size_bytes(self.model_dir)
            shutil.rmtree(self.venv_dir, ignore_errors=True)
            shutil.rmtree(self.model_dir, ignore_errors=True)
            self._install_log = []
            self._install_error = ""
        return {"uninstalled": True, "freed_bytes": freed}

    def _ensure_worker_locked(self) -> subprocess.Popen[bytes]:
        if not self.is_ready():
            raise RuntimeError("AI 运行时或 ONNX 模型尚未就绪")
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        proc = subprocess.Popen(
            [
                str(self.ai_python),
                str(self.worker_script),
                "--model",
                str(self.model_path),
                "--provider",
                self._preferred_provider,
                "--imgsz",
                str(self._preferred_input_size),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if not proc.stdout:
            raise RuntimeError("无法读取 AI worker 输出")
        ready_line = proc.stdout.readline().decode("utf-8", errors="replace").strip()
        if not ready_line:
            err = (proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else "")[:400]
            proc.kill()
            raise RuntimeError(f"AI worker 启动失败: {err}")
        try:
            ready_obj = json.loads(ready_line)
        except Exception:
            ready_obj = {}
        if isinstance(ready_obj, dict) and ready_obj.get("ready"):
            self._worker_meta = {
                "active_provider": str(ready_obj.get("provider") or ""),
                "available_providers": list(ready_obj.get("available_providers") or []),
                "input_size": list(ready_obj.get("input_size") or []),
                "dynamic_input": ready_obj.get("dynamic_input"),
            }
        self._proc = proc
        return proc

    def detect(
        self,
        jpeg_bytes: bytes,
        conf: float = 0.45,
        targets: list[str] | None = None,
        custom_classes: str = "",
    ) -> dict[str, Any]:
        """Run object inference on one JPEG frame via zero-overhead binary pipe."""
        if not jpeg_bytes:
            return {"ok": False, "detections": [], "tags": [], "error": "empty frame"}
        tgt_csv = ",".join(str(t).strip() for t in (targets or ["person", "pet"]) if str(t).strip()) or "person,pet"
        custom_map = parse_custom_classes(custom_classes)
        if custom_map:
            map_b64 = base64.b64encode(json.dumps(custom_map, ensure_ascii=False).encode("utf-8")).decode("ascii")
            hdr = f"BIN {len(jpeg_bytes)} {float(conf):.4f} {tgt_csv} {map_b64}\n".encode("ascii")
        else:
            hdr = f"BIN {len(jpeg_bytes)} {float(conf):.4f} {tgt_csv}\n".encode("ascii")
        with self._lock:
            proc = self._ensure_worker_locked()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(hdr)
                proc.stdin.write(jpeg_bytes)
                proc.stdin.flush()
                line = proc.stdout.readline().decode("utf-8", errors="replace")
                if not line:
                    raise BrokenPipeError("AI worker closed stdout")
                return json.loads(line)
            except Exception as exc:
                self._stop_worker_locked()
                return {"ok": False, "detections": [], "tags": [], "error": str(exc)}

    def _stop_worker_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b'{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def stop(self) -> None:
        with self._lock:
            self._stop_worker_locked()
