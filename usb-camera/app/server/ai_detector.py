"""Zero-dependency controller for optional on-demand YOLOv8n AI person/pet detection."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

YOLOV8N_MIRROR_URL = "https://hf-mirror.com/Kalray/yolov8/resolve/main/yolov8n.onnx"
PIP_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"


class AiManager:
    """Manages AI venv/model installation and lazy on-demand worker subprocess."""

    def __init__(self, data_var: Path, server_dir: Path | None = None) -> None:
        self.data_var = Path(data_var)
        self.server_dir = Path(server_dir or Path(__file__).resolve().parent)
        self.venv_dir = self.data_var / "ai-venv"
        self.model_dir = self.data_var / "models"
        self.model_path = self.model_dir / "yolov8n.onnx"
        self.ai_python = self.venv_dir / "bin" / "python3"
        self.worker_script = self.server_dir / "ai_worker.py"

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._installing = False
        self._install_log: list[str] = []
        self._install_error = ""

    def is_ready(self) -> bool:
        return self.ai_python.exists() and self.model_path.exists() and self.model_path.stat().st_size > 1_000_000

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            pid = self._proc.pid if (self._proc and self._proc.poll() is None) else None
            return {
                "ready": self.is_ready(),
                "venv_exists": self.ai_python.exists(),
                "model_exists": self.model_path.exists(),
                "model_size_mb": round(self.model_path.stat().st_size / (1024 * 1024), 2)
                if self.model_path.exists()
                else 0.0,
                "installing": self._installing,
                "install_error": self._install_error,
                "install_log": list(self._install_log[-25:]),
                "running_pid": pid,
            }

    def _log(self, msg: str) -> None:
        with self._lock:
            self._install_log.append(msg)
            self._install_log = self._install_log[-100:]

    def install_async(self) -> dict[str, Any]:
        with self._lock:
            if self._installing:
                return {"started": False, "message": "AI 引擎正在安装中，请稍候"}
            self._installing = True
            self._install_error = ""
            self._install_log = ["开始安装 AI 引擎 (onnxruntime + numpy + pillow + yolov8n.onnx)..."]
        t = threading.Thread(target=self._run_install, daemon=True)
        t.start()
        return {"started": True, "message": "已启动后台安装"}

    def _run_install(self) -> None:
        try:
            self.model_dir.mkdir(parents=True, exist_ok=True)
            py_bin = sys.executable or "/usr/bin/python3"

            if not self.ai_python.exists():
                self._log("1/3 正在创建隔离 Python 虚拟环境...")
                proc = subprocess.run([py_bin, "-m", "venv", str(self.venv_dir)], capture_output=True, text=True, timeout=120)
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr or proc.stdout or "创建 venv 失败")

            self._log("2/3 正在从清华镜像安装 onnxruntime / numpy / pillow...")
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

            if not self.model_path.exists() or self.model_path.stat().st_size < 1_000_000:
                self._log("3/3 正在下载 YOLOv8n ONNX 轻量化目标识别模型 (~12MB)...")
                tmp_model = self.model_path.with_suffix(".tmp")
                req = urllib.request.Request(YOLOV8N_MIRROR_URL, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_model, "wb") as out:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
                os.replace(tmp_model, self.model_path)

            self._log("AI 人形/宠物识别引擎安装完成，按需推理已就绪！")
        except Exception as exc:
            with self._lock:
                self._install_error = str(exc)
            self._log(f"安装失败: {exc}")
        finally:
            with self._lock:
                self._installing = False

    def _ensure_worker_locked(self) -> subprocess.Popen[str]:
        if not self.is_ready():
            raise RuntimeError("AI 引擎尚未安装完成")
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        proc = subprocess.Popen(
            [str(self.ai_python), str(self.worker_script), "--model", str(self.model_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        if not proc.stdout:
            raise RuntimeError("无法读取 AI worker 输出")
        ready_line = proc.stdout.readline().strip()
        if not ready_line:
            err = (proc.stderr.read() if proc.stderr else "")[:400]
            proc.kill()
            raise RuntimeError(f"AI worker 启动失败: {err}")
        self._proc = proc
        return proc

    def detect(self, jpeg_bytes: bytes, conf: float = 0.45, targets: list[str] | None = None) -> dict[str, Any]:
        """Run person/pet inference on one JPEG frame (lazy-starts worker if needed)."""
        if not jpeg_bytes:
            return {"ok": False, "detections": [], "tags": [], "error": "empty frame"}
        payload = json.dumps(
            {
                "jpeg_b64": base64.b64encode(jpeg_bytes).decode("ascii"),
                "conf": float(conf),
                "targets": targets or ["person", "pet"],
            }
        )
        with self._lock:
            proc = self._ensure_worker_locked()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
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
                    proc.stdin.write('{"cmd":"quit"}\n')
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
