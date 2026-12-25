"""Unit tests for fnos-usb-camera V2 backend modules."""

from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import base64
import hmac
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "server"
sys.path.insert(0, str(SERVER_DIR))

import ai_detector  # noqa: E402
import agent_manager  # noqa: E402
import audio_manager  # noqa: E402
import auth_manager  # noqa: E402
import diag_logger  # noqa: E402
import feishu_app  # noqa: E402
import gpu_manager  # noqa: E402
import main as srv_main  # noqa: E402
import notifier  # noqa: E402
import recorder  # noqa: E402
import rtsp_bridge  # noqa: E402
import rtsp_manager  # noqa: E402
import storage  # noqa: E402
import stream_manager  # noqa: E402
import update_checker  # noqa: E402
import v4l2_probe  # noqa: E402


class TestV4L2Probe(unittest.TestCase):
    def test_ioctl_struct_sizes_match_linux_abi(self) -> None:
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2Capability), 104)
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2FmtDesc), 64)
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2FrmSizeEnum), 44)
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2FrmIvalEnum), 52)

    def test_parse_ffmpeg_formats(self) -> None:
        sample = """
        [video4linux2,v4l2 @ 0x55a] Compressed:       mjpeg :          Motion-JPEG : 1920x1080 1280x720 640x480
        [video4linux2,v4l2 @ 0x55a] Raw       :     yuyv422 :           YUYV 4:2:2 : 640x480 320x240
        """
        parsed = v4l2_probe.parse_ffmpeg_list_formats_output(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["ffmpeg_format"], "mjpeg")
        self.assertEqual(parsed[0]["resolutions"][0]["width"], 1920)
        rec = v4l2_probe.pick_recommended_profile(parsed)
        self.assertEqual(rec["format"], "mjpeg")
        self.assertEqual((rec["width"], rec["height"]), (1280, 720))


class TestGpuManager(unittest.TestCase):
    def test_resolve_encoder_modes_and_fallbacks(self) -> None:
        igpu = {
            "id": "renderD128",
            "device": "/dev/dri/renderD128",
            "name": "Intel UHD Graphics 630",
            "vendor": "Intel",
            "kind": "igpu",
            "kind_label": "核显",
            "accessible": True,
            "backends": ["vaapi", "qsv"],
        }
        dgpu = {
            "id": "nvenc:0",
            "device": "cuda:0",
            "name": "NVIDIA RTX 4060",
            "vendor": "NVIDIA",
            "kind": "dgpu",
            "kind_label": "独显",
            "accessible": True,
            "backends": ["nvenc"],
        }

        # Auto prefers dGPU when both exist
        cfg_auto = gpu_manager.resolve_encoder_config({"hw_accel_enabled": True, "hw_accel_mode": "auto"}, [igpu, dgpu])
        self.assertEqual(cfg_auto["encoder"], "h264_nvenc")

        # Auto falls back to iGPU when only iGPU present
        cfg_igpu_only = gpu_manager.resolve_encoder_config({"hw_accel_enabled": True, "hw_accel_mode": "auto"}, [igpu])
        self.assertEqual(cfg_igpu_only["encoder"], "h264_vaapi")

        # iGPU mode selects QSV when preferred
        cfg_qsv = gpu_manager.resolve_encoder_config(
            {"hw_accel_enabled": True, "hw_accel_mode": "igpu", "hw_accel_backend": "qsv"},
            [igpu, dgpu],
        )
        self.assertEqual(cfg_qsv["encoder"], "h264_qsv")

        # dGPU mode without dGPU falls back cleanly to CPU with fallback_reason
        cfg_no_dgpu = gpu_manager.resolve_encoder_config(
            {"hw_accel_enabled": True, "hw_accel_mode": "dgpu"},
            [igpu],
        )
        self.assertEqual(cfg_no_dgpu["encoder"], "libx264")
        self.assertIn("未检测到可用独立显卡", cfg_no_dgpu["fallback_reason"])

        # Disabled or CPU mode forces libx264
        cfg_cpu = gpu_manager.resolve_encoder_config({"hw_accel_enabled": True, "hw_accel_mode": "cpu"}, [igpu, dgpu])
        self.assertEqual(cfg_cpu["encoder"], "libx264")
        cfg_off = gpu_manager.resolve_encoder_config({"hw_accel_enabled": False, "hw_accel_mode": "auto"}, [igpu, dgpu])
        self.assertEqual(cfg_off["encoder"], "libx264")

        # Custom selects exact device
        cfg_custom = gpu_manager.resolve_encoder_config(
            {"hw_accel_enabled": True, "hw_accel_mode": "custom", "hw_accel_device": "/dev/dri/renderD128"},
            [igpu, dgpu],
        )
        self.assertEqual(cfg_custom["device"], "/dev/dri/renderD128")


class TestStorageV2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.share_cap = self.root / "share" / "captures"
        self.share_rec = self.root / "share" / "records"
        self.share_cap.mkdir(parents=True, exist_ok=True)
        self.share_rec.mkdir(parents=True, exist_ok=True)
        self.mgr = storage.StorageManager(
            etc_dir=str(self.root / "etc"),
            data_var=str(self.root / "var"),
            share_paths=f"{self.root / 'share'}:{self.share_cap}:{self.share_rec}",
            accessible_paths="",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_path_traversal_and_custom_path_validation(self) -> None:
        self.assertIsNone(storage.resolve_safe_child(self.share_rec, "../etc/passwd"))
        self.assertIsNone(storage.resolve_safe_child(self.share_rec, "a/b.mp4"))
        self.assertIsNone(storage.resolve_safe_child(self.share_rec, ".."))
        valid = storage.resolve_safe_child(self.share_rec, "REC_20261208_120000_video0.mp4")
        self.assertIsNotNone(valid)
        self.assertEqual(valid.name, "REC_20261208_120000_video0.mp4")

        self.assertFalse(storage.validate_custom_path("relative/path")[0])
        self.assertFalse(storage.validate_custom_path("/")[0])
        self.assertFalse(storage.validate_custom_path("/etc/passwd")[0])
        self.assertFalse(storage.validate_custom_path("/vol2/../etc")[0])
        ok, _, parsed = storage.validate_custom_path("/vol2/cam/records/")
        self.assertTrue(ok)
        self.assertEqual(str(parsed), "/vol2/cam/records")

    def test_same_directory_separation_and_unified_timeline(self) -> None:
        self.mgr.update_settings({"same_storage_dir": True})
        self.assertEqual(self.mgr.get_active_capture_dir().path, self.mgr.get_active_record_dir().path)

        # Put snapshot, manual mp4, motion mp4, .thumbs/ thumb, and legacy sibling thumb in same folder
        (self.share_rec / "CAP_20261209_090000_video0.jpg").write_bytes(b"\xff\xd8snap\xff\xd9")
        (self.share_rec / "REC_20261209_091000_video0.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        (self.share_rec / "REC_20261209_091000_video0.jpg").write_bytes(b"\xff\xd8legacy\xff\xd9")
        (self.share_rec / ".thumbs").mkdir(exist_ok=True)
        (self.share_rec / ".thumbs" / "REC_20261209_091000_video0.jpg").write_bytes(b"\xff\xd8v2thumb\xff\xd9")
        (self.share_rec / "MD_20261209_092000_video0.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

        # Add an AI-tagged recording via index
        ai_mp4 = self.share_rec / "AI_20261209_093000_video0.mp4"
        ai_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        loc = self.mgr.get_active_record_dir()
        self.mgr.add_recording_entry(
            {
                "id": f"{loc.id}:{ai_mp4.name}",
                "kind": "video",
                "dir_id": loc.id,
                "dir_label": loc.label,
                "filename": ai_mp4.name,
                "device": "/dev/video0",
                "camera_name": "Cam",
                "trigger": "ai",
                "ai_tags": ["person"],
                "ai_confidence": 0.91,
                "date": "2026-12-09",
                "start_ts": 1796780000.0,
                "end_ts": 1796780015.0,
                "duration": 15.0,
                "size_bytes": ai_mp4.stat().st_size,
                "has_thumb": False,
            }
        )

        # Captures list must ONLY include CAP_*, never REC_* thumbs or .thumbs/
        caps = self.mgr.list_captures()
        self.assertEqual([c["filename"] for c in caps], ["CAP_20261209_090000_video0.jpg"])

        # Unified timeline merges videos and snapshots with accurate counts
        tl = self.mgr.list_timeline(date_str="2026-12-09")
        self.assertEqual(tl["counts"]["all"], 4)
        self.assertEqual(tl["counts"]["snapshot"], 1)
        self.assertEqual(tl["counts"]["manual"], 1)
        self.assertEqual(tl["counts"]["motion"], 2)  # MD_* + AI trigger maps to motion+ai_person
        self.assertEqual(tl["counts"]["ai_person"], 1)
        self.assertEqual(tl["counts"]["ai_pet"], 0)

        # Tag filter
        tl_snap = self.mgr.list_timeline(date_str="2026-12-09", tags=["snapshot"])
        self.assertEqual(tl_snap["total"], 1)
        self.assertEqual(tl_snap["items"][0]["kind"], "snapshot")

        tl_ai = self.mgr.list_timeline(date_str="2026-12-09", tags=["ai_person"])
        self.assertEqual(tl_ai["total"], 1)
        self.assertEqual(tl_ai["items"][0]["filename"], ai_mp4.name)

    def test_enforce_quota_prunes_oldest_and_respects_active(self) -> None:
        loc = self.mgr.get_active_record_dir()
        now = time.time()
        f_old = self.share_rec / "REC_20261201_010000_video0.mp4"
        f_mid = self.share_rec / "REC_20261208_010000_video0.mp4"
        f_act = self.share_rec / "REC_20261209_010000_video0.mp4"
        for idx, (fp, ts) in enumerate([(f_old, now - 40 * 86400), (f_mid, now - 100), (f_act, now - 10)]):
            fp.write_bytes(b"x" * 2048)
            self.mgr.add_recording_entry(
                {
                    "id": f"{loc.id}:{fp.name}",
                    "kind": "video",
                    "dir_id": loc.id,
                    "filename": fp.name,
                    "device": "/dev/video0",
                    "trigger": "manual",
                    "date": "2026-12-09",
                    "start_ts": ts + idx,
                    "end_ts": ts + idx + 5,
                    "duration": 5.0,
                    "size_bytes": 2048,
                }
            )

        self.mgr.update_settings({"quota_enabled": True, "quota_max_days": 7, "quota_max_gb": 10.0})
        res = self.mgr.enforce_quota(active_filenames={f_old.name})
        self.assertEqual(res["deleted_count"], 0)

        res2 = self.mgr.enforce_quota(active_filenames={f_act.name})
        self.assertEqual(res2["deleted_count"], 1)
        self.assertFalse(f_old.exists())
        self.assertTrue(f_mid.exists())
        self.assertTrue(f_act.exists())


class TestMotionDetectorV2(unittest.TestCase):
    def test_roi_mask_blocks_ignored_region_and_allows_active_region(self) -> None:
        # Disable top-left cell (row 0, col 0 => x 0..7, y 0..7), enable bottom-right cell
        mask = [1] * 48
        mask[0] = 0
        det = recorder.MotionDetector(sensitivity=60, roi_mask=mask, light_suppression=False)
        static = bytearray([80] * recorder.MotionDetector.FRAME_BYTES)
        det.process_frame(bytes(static), now=100.0)

        # Motion strictly inside masked-out top-left 8x8 cell should NOT trigger
        in_ignored = bytearray(static)
        for y in range(8):
            for x in range(8):
                in_ignored[y * 64 + x] = 240
        r_ignored = det.process_frame(bytes(in_ignored), now=100.5)
        self.assertFalse(r_ignored["triggered"])
        self.assertEqual(r_ignored["changed_ratio"], 0.0)

        # Motion inside enabled region (~12% of active pixels) SHOULD trigger
        det.process_frame(bytes(static), now=101.0)
        in_active = bytearray(static)
        for y in range(16, 32):
            for x in range(16, 40):
                in_active[y * 64 + x] = 240
        r_active = det.process_frame(bytes(in_active), now=101.5)
        self.assertTrue(r_active["triggered"])
        self.assertGreater(r_active["changed_ratio"], 5.0)

    def test_light_suppression_filters_uniform_lamp_toggle(self) -> None:
        base = bytes([40] * recorder.MotionDetector.FRAME_BYTES)
        bright = bytes([210] * recorder.MotionDetector.FRAME_BYTES)

        det_suppressed = recorder.MotionDetector(sensitivity=60, light_suppression=True)
        det_suppressed.process_frame(base, now=1.0)
        r1 = det_suppressed.process_frame(bright, now=1.5)
        self.assertTrue(r1["light_jump"])
        self.assertFalse(r1["triggered"])

        det_unsuppressed = recorder.MotionDetector(sensitivity=60, light_suppression=False)
        det_unsuppressed.process_frame(base, now=1.0)
        r2 = det_unsuppressed.process_frame(bright, now=1.5)
        self.assertFalse(r2["light_jump"])
        self.assertTrue(r2["triggered"])

    def test_custom_roi_polygons_and_invert_mode(self) -> None:
        # Alert zone polygon in top-left quadrant: x [0..0.5], y [0..0.5]
        poly = [[0.0, 0.0], [0.5, 0.0], [0.5, 0.5], [0.0, 0.5]]
        static = bytearray([60] * recorder.MotionDetector.FRAME_BYTES)

        det_alert = recorder.MotionDetector(
            sensitivity=60,
            light_suppression=False,
            roi_polygons=[poly],
            roi_invert=False,
        )
        det_alert.process_frame(bytes(static), now=1.0)

        # Motion in bottom-right (outside alert polygon) should NOT trigger
        outside_move = bytearray(static)
        for y in range(28, 44):
            for x in range(36, 60):
                outside_move[y * 64 + x] = 220
        r_out = det_alert.process_frame(bytes(outside_move), now=1.5)
        self.assertFalse(r_out["triggered"])

        # Motion inside alert polygon SHOULD trigger
        det_alert.process_frame(bytes(static), now=2.0)
        inside_move = bytearray(static)
        for y in range(4, 20):
            for x in range(4, 24):
                inside_move[y * 64 + x] = 220
        r_in = det_alert.process_frame(bytes(inside_move), now=2.5)
        self.assertTrue(r_in["triggered"])

        # Invert mode (shield zone): ignore motion inside poly, detect outside poly
        det_shield = recorder.MotionDetector(
            sensitivity=60,
            light_suppression=False,
            roi_polygons=[poly],
            roi_invert=True,
        )
        det_shield.process_frame(bytes(static), now=3.0)
        self.assertFalse(det_shield.process_frame(bytes(inside_move), now=3.5)["triggered"])
        det_shield.process_frame(bytes(static), now=4.0)
        self.assertTrue(det_shield.process_frame(bytes(outside_move), now=4.5)["triggered"])


class TestGo2RtcManager(unittest.TestCase):
    def test_go2rtc_config_status_and_uninstall(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data_var = Path(tmp.name)
        mgr = rtsp_manager.RtspManager(
            data_var=data_var,
            socket_path="/tmp/mock.sock",
            ffmpeg_bin="/usr/bin/ffmpeg",
        )
        mgr.bin_dir.mkdir(parents=True, exist_ok=True)
        mgr.bin_path.write_bytes(b"#!/bin/sh\n")
        mgr.bin_path.chmod(0o755)
        legacy_mtx = mgr.bin_dir / "mediamtx"
        legacy_mtx.write_bytes(b"legacy")

        cams = [{"device": "/dev/video0", "name": "UVC Cam"}]
        settings = {
            "rtsp_enabled": True,
            "rtsp_port": 8554,
            "rtsp_api_port": 1984,
            "rtsp_path_prefix": "usbcam",
            "rtsp_auth_enabled": True,
            "rtsp_username": "admin",
            "rtsp_password": "secret",
        }
        mgr._write_config(settings, cams)
        yaml_txt = mgr.cfg_path.read_text(encoding="utf-8")
        self.assertIn('listen: ":8554"', yaml_txt)
        self.assertIn('listen: ":1984"', yaml_txt)
        self.assertIn('username: "admin"', yaml_txt)
        self.assertIn('password: "secret"', yaml_txt)
        self.assertIn("exec:/usr/bin/python3", yaml_txt)
        self.assertIn("{output}", yaml_txt)

        st = mgr.get_status(settings, cams)
        self.assertEqual(st["engine"], "go2rtc")
        self.assertEqual(st["streams"][0]["path"], "usbcam0")
        self.assertIn(":1984/stream.html?src=usbcam0", st["streams"][0]["web_url"])

        # api_port == 0 disables API & WebRTC
        st_no_api = mgr.get_status({**settings, "rtsp_api_port": 0}, cams)
        self.assertEqual(st_no_api["streams"][0]["web_url"], "")

        res = mgr.uninstall()
        self.assertTrue(res["uninstalled"])
        self.assertFalse(mgr.bin_path.exists())
        self.assertFalse(mgr.cfg_path.exists())
        self.assertFalse(legacy_mtx.exists())


class TestAiModelManagement(unittest.TestCase):
    def test_upload_import_and_uninstall_model(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        mgr = ai_detector.AiManager(data_var=root / "var")

        # Reject invalid extension
        with self.assertRaises(ValueError):
            mgr.save_uploaded_model("bad.txt", io.BytesIO(b"x" * 150000), 150000)

        # Accept valid .onnx upload
        payload = b"ONNX" + b"0" * 120000
        st = mgr.save_uploaded_model("yolov8n.onnx", io.BytesIO(payload), len(payload))
        self.assertTrue(st["model_exists"])
        self.assertTrue(mgr.model_path.exists())

        # Local path import rejects /etc and accepts valid .onnx
        with self.assertRaises(ValueError):
            mgr.import_local_model("/etc/passwd")

        ext_onnx = root / "custom_yolo.onnx"
        ext_onnx.write_bytes(b"ONNX" + b"1" * 130000)
        st2 = mgr.import_local_model(str(ext_onnx))
        self.assertTrue(st2["model_exists"])
        self.assertEqual(mgr.model_path.stat().st_size, ext_onnx.stat().st_size)

        # Uninstall wipes venv + models
        mgr.venv_dir.mkdir(parents=True, exist_ok=True)
        (mgr.venv_dir / "dummy").write_bytes(b"venv")
        un = mgr.uninstall()
        self.assertTrue(un["uninstalled"])
        self.assertFalse(mgr.venv_dir.exists())
        self.assertFalse(mgr.model_path.exists())


class TestWebSocketProtocol(unittest.TestCase):
    def test_ws_accept_rfc6455_vector(self) -> None:
        self.assertEqual(
            srv_main.compute_ws_accept("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_ws_frame_encode_sizes(self) -> None:
        small = srv_main.encode_ws_frame(0x2, b"abc")
        self.assertEqual(small[:2], b"\x82\x03")
        medium = srv_main.encode_ws_frame(0x2, b"x" * 300)
        self.assertEqual(medium[0], 0x82)
        self.assertEqual(medium[1], 126)


class TestOnDemandStreamLifecycle(unittest.TestCase):
    def test_idle_zero_cpu_when_last_viewer_leaves(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=Path(tmp.name)),
        )
        with (
            mock.patch.object(sess, "_start_pipeline_locked", side_effect=lambda: setattr(sess, "_running", True)),
            mock.patch.object(
                sess,
                "_stop_pipeline_locked",
                side_effect=lambda stop_manual_rec=True: setattr(sess, "_running", False),
            ) as stop_mock,
        ):
            sess.add_viewer("v1")
            self.assertTrue(sess.should_run())
            self.assertTrue(sess._running)

            sess.remove_viewer("v1")
            self.assertFalse(sess.should_run())
            sess._check_idle_stop()
            stop_mock.assert_called()
            self.assertFalse(sess._running)


class TestOptimizationLogic(unittest.TestCase):
    def test_recorder_selects_vaapi_qsv_nvenc_and_libx264(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.poll.return_value = 0

        with mock.patch("recorder.subprocess.Popen", return_value=fake_proc) as popen_mock:
            rec_vaapi = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="manual",
                loc=loc,
                storage=st,
                encoder_cfg={"encoder": "h264_vaapi", "device": "/dev/dri/renderD128"},
                fps=30,
            )
            cmd_vaapi = popen_mock.call_args[0][0]
            self.assertEqual(rec_vaapi.encoder, "h264_vaapi")
            self.assertIn("-vaapi_device", cmd_vaapi)
            self.assertIn("-bf", cmd_vaapi)
            self.assertIn("-level", cmd_vaapi)
            self.assertEqual(cmd_vaapi[cmd_vaapi.index("-level") + 1], "51")
            self.assertIn("-fps_mode", cmd_vaapi)
            self.assertEqual(cmd_vaapi[cmd_vaapi.index("-fps_mode") + 1], "cfr")
            self.assertEqual(cmd_vaapi[cmd_vaapi.index("-r") + 1], "30")
            self.assertNotIn("passthrough", cmd_vaapi)
            rec_vaapi.stop()

            rec_qsv = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="manual",
                loc=loc,
                storage=st,
                encoder_cfg={"encoder": "h264_qsv", "device": "/dev/dri/renderD128"},
            )
            cmd_qsv = popen_mock.call_args[0][0]
            self.assertEqual(rec_qsv.encoder, "h264_qsv")
            self.assertIn("qsv=hw:/dev/dri/renderD128", cmd_qsv)
            rec_qsv.stop()

            rec_nvenc = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="manual",
                loc=loc,
                storage=st,
                encoder_cfg={"encoder": "h264_nvenc", "device": "cuda:0"},
            )
            cmd_nvenc = popen_mock.call_args[0][0]
            self.assertEqual(rec_nvenc.encoder, "h264_nvenc")
            self.assertIn("h264_nvenc", cmd_nvenc)
            rec_nvenc.stop()

            rec_sw = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="manual",
                loc=loc,
                storage=st,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            cmd_sw = popen_mock.call_args[0][0]
            self.assertEqual(rec_sw.encoder, "libx264")
            self.assertNotIn("-vaapi_device", cmd_sw)
            rec_sw.stop()

    def test_motion_sampler_throttling_and_lowres_command(self) -> None:
        sampler = recorder.MotionSampler(
            ffmpeg_bin="/usr/bin/ffmpeg",
            on_gray_frame=lambda _b: None,
            sample_interval=0.5,
        )
        cmd = sampler.build_command()
        self.assertIn("-lowres", cmd)
        idx = cmd.index("-lowres")
        self.assertEqual(cmd[idx + 1], "3")

        self.assertTrue(sampler.submit_frame(b"\xff\xd8a\xff\xd9", now=10.0))
        self.assertFalse(sampler.submit_frame(b"\xff\xd8b\xff\xd9", now=10.2))
        self.assertFalse(sampler.submit_frame(b"\xff\xd8c\xff\xd9", now=10.49))
        self.assertTrue(sampler.submit_frame(b"\xff\xd8d\xff\xd9", now=10.5))

    def test_incremental_eoi_handles_split_and_multi_frames(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=Path(tmp.name)),
        )
        f1 = b"\xff\xd8" + b"AAAA" * 10 + b"\xff\xd9"
        f2 = b"\xff\xd8" + b"BBBB" * 10 + b"\xff\xd9"
        f3 = b"\xff\xd8" + b"CCCC" * 10 + b"\xff\xd9"
        chunks = [f1[:-1], f1[-1:] + f2 + f3[:12], f3[12:], b""]

        class FakeStdout:
            def __init__(self, data: list[bytes]) -> None:
                self._iter = iter(data)

            def read1(self, _n: int) -> bytes:
                return next(self._iter, b"")

        fake_proc = mock.MagicMock()
        fake_proc.stdout = FakeStdout(chunks)
        fake_proc.poll.return_value = 0

        captured: list[bytes] = []
        sess._running = True
        with mock.patch.object(sess, "_on_frame", side_effect=lambda fr, _g: captured.append(fr)):
            sess._read_mjpeg_loop(fake_proc, sess._gen)

        self.assertEqual(captured, [f1, f2, f3])


class TestAiContinuousRecording(unittest.TestCase):
    def _make_session(self, tmp_dir: Path, **setting_overrides):
        st = storage.StorageManager(
            etc_dir=str(tmp_dir),
            data_var=str(tmp_dir),
            share_paths="",
            accessible_paths="",
        )
        st.update_settings(setting_overrides)
        ai_mgr = ai_detector.AiManager(data_var=tmp_dir)
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_mgr,
        )
        sess._running = True
        sess._gen = 1
        return sess, ai_mgr

    def _fake_popen(self):
        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.poll.return_value = 0
        return fake_proc

    def test_filter_record_keeps_recording_while_person_stays_stationary_headless(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, ai_mgr = self._make_session(
            Path(tmp.name),
            motion_enabled=True,
            ai_enabled=True,
            ai_filter_mode="filter_record",
            motion_cooldown_sec=10,
            motion_max_clip_sec=120,
        )
        det_res = {"detections": [{"tag": "person", "label": "人形", "score": 0.9, "bbox": [0.1, 0.1, 0.5, 0.9]}], "tags": ["person"], "ms": 20}
        empty_res = {"detections": [], "tags": [], "ms": 18}

        with (
            mock.patch.object(ai_mgr, "is_ready", return_value=True),
            mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()),
            mock.patch("stream_manager.time.time", return_value=100.0),
        ):
            # Initial AI detection starts trigger="ai" recorder
            sess._on_ai_result(det_res, 1)
            self.assertIsNotNone(sess._recorder)
            self.assertEqual(sess._recorder.trigger, "ai")
            sess._recorder.start_ts = 100.0

        # Headless keep-alive polling as person sits still (no motion, 0 viewers)
        for t in (106.0, 112.0, 118.0):
            with (
                mock.patch.object(ai_mgr, "is_ready", return_value=True),
                mock.patch("stream_manager.time.time", return_value=t),
                mock.patch.object(sess, "_maybe_dispatch_ai") as disp_mock,
            ):
                sess._on_frame(b"\xff\xd8f\xff\xd9", 1)
                disp_mock.assert_called_once()
                self.assertEqual(disp_mock.call_args.kwargs.get("min_interval"), 1.2)
                sess._on_ai_result(det_res, 1)
            self.assertIsNotNone(sess._recorder, f"Recorder unexpectedly stopped at t={t}")

        # Person leaves at t=120 -> empty detections should NOT refresh _last_ai_hit_ts
        with (
            mock.patch.object(ai_mgr, "is_ready", return_value=True),
            mock.patch("stream_manager.time.time", return_value=120.0),
        ):
            sess._on_ai_result(empty_res, 1)
            self.assertEqual(sess._last_ai_hit_ts, 118.0)

        # At t=129 (11s after last hit t=118 > 10s cooldown), recorder stops cleanly
        with sess._lock:
            sess._check_motion_clip_timers_locked(129.0)
        self.assertIsNone(sess._recorder)

    def test_tag_only_motion_clip_extended_by_ai_presence(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, ai_mgr = self._make_session(
            Path(tmp.name),
            motion_enabled=True,
            ai_enabled=True,
            ai_filter_mode="tag_only",
            motion_cooldown_sec=10,
            motion_max_clip_sec=120,
        )
        det_res = {"detections": [{"tag": "person", "label": "人形", "score": 0.88, "bbox": [0.2, 0.2, 0.6, 0.8]}], "tags": ["person"], "ms": 20}

        with (
            mock.patch.object(ai_mgr, "is_ready", return_value=True),
            mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()),
        ):
            loc = sess.storage.get_active_record_dir()
            sess._recorder = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="MockCam",
                trigger="motion",
                loc=loc,
                storage=sess.storage,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            sess._recorder.start_ts = 100.0
            sess._last_motion_ts = 100.0

            with mock.patch("stream_manager.time.time", return_value=101.0):
                sess._on_ai_result(det_res, 1)
            with mock.patch("stream_manager.time.time", return_value=108.0):
                sess._on_ai_result(det_res, 1)

            # At t=112 (12s after last motion, 4s after last AI hit) clip must STILL run
            with sess._lock:
                sess._check_motion_clip_timers_locked(112.0)
            self.assertIsNotNone(sess._recorder)

            # At t=119 (11s after last AI hit t=108) clip stops
            with sess._lock:
                sess._check_motion_clip_timers_locked(119.0)
            self.assertIsNone(sess._recorder)

    def test_no_idle_ai_dispatch_when_empty_and_not_recording(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, ai_mgr = self._make_session(
            Path(tmp.name),
            motion_enabled=True,
            ai_enabled=True,
        )
        with (
            mock.patch.object(ai_mgr, "is_ready", return_value=True),
            mock.patch.object(sess, "_maybe_dispatch_ai") as disp_mock,
        ):
            sess._on_frame(b"\xff\xd8f\xff\xd9", 1)
            disp_mock.assert_not_called()

    def test_rollover_preserves_active_ai_tags(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, _ai_mgr = self._make_session(
            Path(tmp.name),
            motion_enabled=True,
            ai_enabled=True,
            motion_cooldown_sec=10,
            motion_max_clip_sec=30,
        )
        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            loc = sess.storage.get_active_record_dir()
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="MockCam",
                trigger="ai",
                loc=loc,
                storage=sess.storage,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            rec.start_ts = 100.0
            rec.add_ai_detections(["person"], [{"tag": "person", "label": "人形", "score": 0.92}])
            sess._recorder = rec
            sess._last_ai_hit_ts = 128.0
            sess._last_ai_result = {"tags": ["person"], "detections": [{"tag": "person", "score": 0.92}], "ms": 20}

            with sess._lock:
                sess._check_motion_clip_timers_locked(131.0)

            self.assertIsNotNone(sess._recorder)
            self.assertIsNot(sess._recorder, rec)
            self.assertIn("person", sess._recorder._ai_tags)
            sess._recorder.stop()


class TestRecordingAndMultiClient(unittest.TestCase):
    def _make_session(self, tmp_dir: Path, **setting_overrides):
        st = storage.StorageManager(
            etc_dir=str(tmp_dir),
            data_var=str(tmp_dir),
            share_paths="",
            accessible_paths="",
        )
        st.update_settings(setting_overrides)
        ai_mgr = ai_detector.AiManager(data_var=tmp_dir)
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_mgr,
            fmt="mjpeg",
            width=1280,
            height=720,
            fps=30,
        )
        sess._running = True
        sess._gen = 1
        return sess, ai_mgr

    def _fake_popen(self):
        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.poll.return_value = 0
        return fake_proc

    def test_stop_any_detaches_ai_clip_and_suppresses_retrigger(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, ai_mgr = self._make_session(
            Path(tmp.name),
            motion_enabled=True,
            ai_enabled=True,
            ai_filter_mode="filter_record",
            motion_cooldown_sec=10,
        )
        ch = stream_manager.ViewerChannel("v1")
        sess._viewers["v1"] = ch

        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="MockCam",
                trigger="ai",
                loc=sess.storage.get_active_record_dir(),
                storage=sess.storage,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            sess._recorder = rec
            fake_meta = {"filename": rec.filename, "trigger": "ai", "duration": 4.2}
            saved_done = threading.Event()

            def fake_stop(**_kwargs):
                saved_done.set()
                return fake_meta

            with mock.patch.object(rec, "stop", side_effect=fake_stop):
                res = sess.stop_manual_recording(stop_any=True)
                self.assertTrue(res["stopped"])
                self.assertTrue(res["finalizing"])
                self.assertEqual(res["trigger"], "ai")
                self.assertIsNone(sess._recorder)
                self.assertIsNone(res["session"]["recording"])
                self.assertTrue(saved_done.wait(timeout=1.5))

            # Give daemon thread a tiny moment to discard & broadcast
            deadline = time.time() + 1.0
            events = []
            while time.time() < deadline:
                events.extend(ch.pop_events())
                if any(ev.get("type") == "record_saved" for ev in events):
                    break
                time.sleep(0.02)

            self.assertTrue(any(ev.get("type") == "record_saved" and ev.get("data", {}).get("filename") == rec.filename for ev in events))
            self.assertNotIn(rec.filename, sess.active_recording_filenames())

            # Auto AI trigger within suppression window must NOT start a new recorder
            det_res = {"detections": [{"tag": "person", "label": "人形", "score": 0.9, "bbox": [0.1, 0.1, 0.5, 0.9]}], "tags": ["person"], "ms": 15}
            with (
                mock.patch.object(ai_mgr, "is_ready", return_value=True),
                mock.patch("stream_manager.time.time", return_value=sess._auto_record_suppress_until - 1.0),
            ):
                sess._on_ai_result(det_res, 1)
                self.assertIsNone(sess._recorder)

    def test_stop_recording_does_not_hold_session_lock(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, _ai_mgr = self._make_session(Path(tmp.name))

        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="MockCam",
                trigger="manual",
                loc=sess.storage.get_active_record_dir(),
                storage=sess.storage,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            sess._recorder = rec
            sess.manual_recording = True
            entered_stop = threading.Event()
            allow_finish = threading.Event()

            def blocking_stop(**_kwargs):
                entered_stop.set()
                allow_finish.wait(timeout=2.0)
                return None

            with mock.patch.object(rec, "stop", side_effect=blocking_stop):
                res = sess.stop_manual_recording(stop_any=True)
                self.assertTrue(res["stopped"])
                self.assertIn(rec.filename, sess.active_recording_filenames())
                self.assertTrue(entered_stop.wait(timeout=1.5))

                # Session lock must NOT be held while rec.stop() blocks
                acquired = sess._lock.acquire(blocking=False)
                self.assertTrue(acquired, "sess._lock remained held during Mp4Recorder.stop()")
                if acquired:
                    sess._lock.release()
                allow_finish.set()

    def test_second_viewer_adopts_running_profile_without_restart(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, _ai_mgr = self._make_session(Path(tmp.name))
        ch1 = stream_manager.ViewerChannel("v1")
        sess._viewers["v1"] = ch1

        with mock.patch.object(sess, "_restart_pipeline_locked") as restart_mock:
            ch2 = sess.add_viewer("v2", fmt="yuyv", width=640, height=480, fps=15)

        restart_mock.assert_not_called()
        self.assertEqual(sess.fmt, "mjpeg")
        self.assertEqual(sess.width, 1280)
        self.assertEqual(sess.height, 720)
        self.assertEqual(sess.fps, 30)
        ev = ch2.pop_events()[0]
        self.assertEqual(ev["type"], "state")
        self.assertEqual(ev["data"]["width"], 1280)
        self.assertEqual(ev["data"]["fps"], 30)

    def test_switch_profile_blocked_while_recording(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, _ai_mgr = self._make_session(Path(tmp.name))
        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="MockCam",
                trigger="manual",
                loc=sess.storage.get_active_record_dir(),
                storage=sess.storage,
                encoder_cfg={"encoder": "libx264", "device": ""},
            )
            sess._recorder = rec
            with self.assertRaises(RuntimeError):
                sess.switch_profile("mjpeg", 640, 480, 15)
            rec.stop()

    def test_viewer_channel_coalesces_stale_state_events(self) -> None:
        ch = stream_manager.ViewerChannel("v1")
        ch.push_event({"type": "state", "data": {"state_seq": 1}})
        ch.push_event({"type": "state", "data": {"state_seq": 2}})
        ch.push_event({"type": "record_saved", "data": {"filename": "a.mp4"}})
        ch.push_event({"type": "state", "data": {"state_seq": 3}})
        events = ch.pop_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "record_saved")
        self.assertEqual(events[1]["type"], "state")
        self.assertEqual(events[1]["data"]["state_seq"], 3)
        self.assertEqual(ch.pop_events(), [])

    def test_status_dict_emits_monotonic_state_seq_and_stable_session_id(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sess, _ai_mgr = self._make_session(Path(tmp.name))
        s1 = sess.status_dict()
        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            s2 = sess.start_manual_recording()
            res = sess.stop_manual_recording(stop_any=True)
            s3 = res["session"]
        self.assertTrue(s1["session_id"])
        self.assertEqual(s1["session_id"], s2["session_id"])
        self.assertEqual(s2["session_id"], s3["session_id"])
        self.assertLess(s1["state_seq"], s2["state_seq"])
        self.assertLess(s2["state_seq"], s3["state_seq"])


class TestAlertNotifier(unittest.TestCase):
    def test_validate_webhook_urls(self) -> None:
        self.assertTrue(notifier.validate_wecom_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_KEY_ONLY")[0])
        self.assertFalse(notifier.validate_wecom_url("http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_KEY_ONLY")[0])
        self.assertFalse(notifier.validate_wecom_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send")[0])
        self.assertFalse(notifier.validate_wecom_url("https://example.com/cgi-bin/webhook/send?key=TEST_KEY_ONLY")[0])

        self.assertTrue(notifier.validate_feishu_url("https://open.feishu.cn/open-apis/bot/v2/hook/TEST_HOOK_ONLY")[0])
        self.assertTrue(notifier.validate_feishu_url("https://open.larksuite.com/open-apis/bot/v2/hook/TEST_HOOK_ONLY")[0])
        self.assertFalse(notifier.validate_feishu_url("https://open.feishu.cn/open-apis/bot/v2/hook/")[0])
        self.assertFalse(notifier.validate_feishu_url("https://evil.example/open-apis/bot/v2/hook/TEST_HOOK_ONLY")[0])

    def test_quiet_hours_same_day_and_cross_midnight(self) -> None:
        st_off = {"notify_quiet_enabled": False, "notify_quiet_start": "23:00", "notify_quiet_end": "07:00"}
        self.assertFalse(notifier.is_in_quiet_hours(st_off, now_dt=dt.datetime(2026, 12, 9, 23, 30)))

        st_night = {"notify_quiet_enabled": True, "notify_quiet_start": "23:00", "notify_quiet_end": "07:00"}
        self.assertTrue(notifier.is_in_quiet_hours(st_night, now_dt=dt.datetime(2026, 12, 9, 23, 0)))
        self.assertTrue(notifier.is_in_quiet_hours(st_night, now_dt=dt.datetime(2026, 12, 10, 2, 15)))
        self.assertFalse(notifier.is_in_quiet_hours(st_night, now_dt=dt.datetime(2026, 12, 10, 7, 0)))
        self.assertFalse(notifier.is_in_quiet_hours(st_night, now_dt=dt.datetime(2026, 12, 9, 14, 0)))

        st_day = {"notify_quiet_enabled": True, "notify_quiet_start": "12:00", "notify_quiet_end": "14:00"}
        self.assertTrue(notifier.is_in_quiet_hours(st_day, now_dt=dt.datetime(2026, 12, 9, 12, 30)))
        self.assertFalse(notifier.is_in_quiet_hours(st_day, now_dt=dt.datetime(2026, 12, 9, 14, 0)))

    def test_sign_feishu_matches_official_hmac_sha256(self) -> None:
        ts = "1700000000"
        sec = "my_test_secret"
        expected = base64.b64encode(
            hmac.new(f"{ts}\n{sec}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(notifier.sign_feishu(ts, sec), expected)

    def test_send_wecom_markdown_and_image_and_size_limit(self) -> None:
        calls = []

        def fake_post(url, payload, timeout=10.0):
            calls.append((url, payload))
            return True, {"errcode": 0, "errmsg": "ok"}, ""

        jpeg = b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9"
        url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_KEY_ONLY"
        with mock.patch.object(notifier, "_post_json", side_effect=fake_post):
            res = notifier.send_wecom(url, "告警标题", ["- 测试行"], jpeg_bytes=jpeg)
        self.assertTrue(res["ok"])
        self.assertTrue(res["image_sent"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["msgtype"], "markdown")
        self.assertEqual(calls[1][1]["msgtype"], "image")
        self.assertEqual(calls[1][1]["image"]["md5"], hashlib.md5(jpeg).hexdigest())

        # Skip image > 2MB
        calls.clear()
        oversized = b"\xff\xd8" + (b"x" * (notifier.MAX_WECOM_IMAGE_BYTES + 10))
        with mock.patch.object(notifier, "_post_json", side_effect=fake_post):
            res2 = notifier.send_wecom(url, "告警标题", ["- 测试行"], jpeg_bytes=oversized)
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["image_sent"])
        self.assertEqual(len(calls), 1)

        # Error message must NOT leak webhook key
        with mock.patch.object(notifier, "_post_json", return_value=(False, None, "连接 qyapi.weixin.qq.com 失败")):
            res_err = notifier.send_wecom(url, "告警", ["- x"])
        self.assertFalse(res_err["ok"])
        self.assertNotIn("TEST_KEY_ONLY", res_err["message"])

    def test_send_feishu_interactive_card_with_signature(self) -> None:
        captured = {}

        def fake_post(url, payload, timeout=10.0):
            captured["url"] = url
            captured["payload"] = payload
            return True, {"code": 0, "msg": "success"}, ""

        url = "https://open.feishu.cn/open-apis/bot/v2/hook/TEST_HOOK_ONLY"
        with (
            mock.patch.object(notifier, "_post_json", side_effect=fake_post),
            mock.patch("notifier.time.time", return_value=1700000123.0),
        ):
            res = notifier.send_feishu(url, "sec123", "监控告警", ["- 目标: 人形"])
        self.assertTrue(res["ok"])
        self.assertEqual(captured["payload"]["msg_type"], "interactive")
        self.assertEqual(captured["payload"]["timestamp"], "1700000123")
        self.assertEqual(captured["payload"]["sign"], notifier.sign_feishu("1700000123", "sec123"))

    def test_cooldown_and_motion_to_ai_upgrade(self) -> None:
        n = notifier.AlertNotifier()
        st = {
            "notify_enabled": True,
            "notify_events": ["ai_person", "ai_pet", "motion"],
            "notify_cooldown_sec": 60,
            "notify_quiet_enabled": False,
            "notify_wecom_enabled": True,
            "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_KEY_ONLY",
        }
        self.assertTrue(n.should_dispatch(st, "/dev/video0", "motion", now=100.0))
        # Repeat motion within 60s blocked
        self.assertFalse(n.should_dispatch(st, "/dev/video0", "motion", now=105.0))
        # Upgrade motion -> ai_person within 60s allowed ONCE
        self.assertTrue(n.should_dispatch(st, "/dev/video0", "ai_person", now=106.0))
        # Subsequent ai_person within cooldown blocked
        self.assertFalse(n.should_dispatch(st, "/dev/video0", "ai_person", now=120.0))
        # After cooldown passes, allowed again
        self.assertTrue(n.should_dispatch(st, "/dev/video0", "ai_person", now=170.0))

    def test_session_on_ai_result_dispatches_notifier(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        st.update_settings({"ai_enabled": True, "motion_enabled": False, "notify_enabled": True})
        n = notifier.AlertNotifier()
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=Path(tmp.name)),
            notifier=n,
        )
        sess._running = True
        sess._gen = 1
        sess.latest_frame = b"\xff\xd8MOCK\xff\xd9"

        det_res = {"detections": [{"tag": "person", "label": "人形", "score": 0.91, "bbox": [0.1, 0.1, 0.5, 0.8]}], "tags": ["person"], "ms": 12}
        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.poll.return_value = 0
        with (
            mock.patch("recorder.subprocess.Popen", return_value=fake_proc),
            mock.patch.object(n, "dispatch_event", return_value=True) as disp_mock,
        ):
            sess._on_ai_result(det_res, 1)
        if sess._recorder:
            sess._recorder.stop()
        disp_mock.assert_called_once()
        self.assertEqual(disp_mock.call_args.kwargs["event_kind"], "ai_person")
        self.assertEqual(disp_mock.call_args.kwargs["jpeg_bytes"], b"\xff\xd8MOCK\xff\xd9")


class TestMotionScheduleAndAuth(unittest.TestCase):
    def test_is_in_motion_schedule_same_day_cross_midnight_and_weekdays(self) -> None:
        # Disabled -> always active
        self.assertTrue(storage.is_in_motion_schedule({"motion_schedule_enabled": False}, now_dt=dt.datetime(2026, 12, 10, 3, 0)))

        # Same-day window on Thursday (weekday=3)
        st_day = {
            "motion_schedule_enabled": True,
            "motion_schedule_start": "09:00",
            "motion_schedule_end": "18:00",
            "motion_schedule_days": [0, 1, 2, 3, 4],  # Mon..Fri
        }
        self.assertTrue(storage.is_in_motion_schedule(st_day, now_dt=dt.datetime(2026, 12, 10, 10, 0)))  # Thu inside
        self.assertFalse(storage.is_in_motion_schedule(st_day, now_dt=dt.datetime(2026, 12, 10, 18, 0)))  # Thu boundary end
        self.assertFalse(storage.is_in_motion_schedule(st_day, now_dt=dt.datetime(2026, 12, 12, 10, 0)))  # Sat outside days

        # Cross-midnight window on Friday only (22:00 Fri -> 07:00 Sat morning)
        st_night = {
            "motion_schedule_enabled": True,
            "motion_schedule_start": "22:00",
            "motion_schedule_end": "07:00",
            "motion_schedule_days": [4],  # Friday
        }
        self.assertTrue(storage.is_in_motion_schedule(st_night, now_dt=dt.datetime(2026, 12, 11, 23, 30)))  # Fri night
        self.assertTrue(storage.is_in_motion_schedule(st_night, now_dt=dt.datetime(2026, 12, 12, 5, 0)))   # Sat 05:00 spillover from Fri
        self.assertFalse(storage.is_in_motion_schedule(st_night, now_dt=dt.datetime(2026, 12, 12, 7, 0)))  # Sat 07:00 ended
        self.assertFalse(storage.is_in_motion_schedule(st_night, now_dt=dt.datetime(2026, 12, 12, 23, 0))) # Sat night not armed

        # Empty days -> always False
        self.assertFalse(
            storage.is_in_motion_schedule(
                {"motion_schedule_enabled": True, "motion_schedule_start": "00:00", "motion_schedule_end": "23:59", "motion_schedule_days": []},
                now_dt=dt.datetime(2026, 12, 10, 12, 0),
            )
        )

    def test_session_skips_motion_outside_schedule_and_idle_should_run(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        st.update_settings(
            {
                "motion_enabled": True,
                "motion_background_armed": True,
                "motion_schedule_enabled": True,
                "motion_schedule_start": "08:00",
                "motion_schedule_end": "20:00",
                "motion_schedule_days": [0, 1, 2, 3, 4],
            }
        )
        n = notifier.AlertNotifier()
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=Path(tmp.name)),
            notifier=n,
        )
        sess._running = True
        sess._gen = 1

        with mock.patch.object(sess, "is_motion_schedule_active", return_value=False):
            self.assertFalse(sess.should_run())
            with mock.patch.object(n, "dispatch_event") as disp_mock:
                sess._handle_motion_frame(b"\x80" * (16 * 12), 1)
            disp_mock.assert_not_called()
            self.assertIsNone(sess._recorder)
            self.assertTrue(sess._last_motion_event.get("outside_schedule"))

    def test_auth_manager_password_tokens_versioning_and_rate_limit(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        am = auth_manager.AuthManager(data_var=Path(tmp.name))

        pw_hash = auth_manager.hash_password("nas-secret-123")
        self.assertTrue(pw_hash.startswith("pbkdf2_sha256$"))
        self.assertTrue(auth_manager.verify_password("nas-secret-123", pw_hash))
        self.assertFalse(auth_manager.verify_password("wrong-pass", pw_hash))

        tok, max_age = am.issue_token(auth_version=2, session_hours=24, now=1000.0)
        self.assertEqual(max_age, 24 * 3600)
        self.assertTrue(am.verify_token(tok, expected_version=2, now=1500.0))
        self.assertFalse(am.verify_token(tok, expected_version=3, now=1500.0))  # lock-all version bump invalidates
        self.assertFalse(am.verify_token(tok, expected_version=2, now=1000.0 + max_age + 5))  # expired
        self.assertFalse(am.verify_token(tok + "tamper", expected_version=2, now=1500.0))

        # Rate limit after 5 failures within window
        for i in range(4):
            self.assertEqual(am.record_failure("u:1", now=2000.0 + i), 0)
            self.assertTrue(am.check_rate_limit("u:1", now=2000.0 + i)[0])
        lock_sec = am.record_failure("u:1", now=2005.0)
        self.assertEqual(lock_sec, 60)
        allowed, retry = am.check_rate_limit("u:1", now=2010.0)
        self.assertFalse(allowed)
        self.assertGreater(retry, 0)
        self.assertTrue(am.check_rate_limit("u:1", now=2070.0)[0])

    def test_storage_protects_auth_keys_and_strips_password_hash(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")

        # Unprivileged update_settings MUST ignore auth_enabled/auth_password_hash
        st.update_settings({"auth_enabled": True, "auth_password_hash": "hacked"})
        self.assertFalse(st.get_settings()["auth_enabled"])
        self.assertEqual(st.get_settings()["auth_password_hash"], "")

        # Authorized internal call sets auth keys, but get_public_settings strips hash
        st.update_settings({"auth_enabled": True, "auth_password_hash": "pbkdf2_sha256$200000$aa$bb"}, allow_auth_keys=True)
        pub = st.get_public_settings()
        self.assertTrue(pub["auth_enabled"])
        self.assertNotIn("auth_password_hash", pub)

    def test_pin_validation_and_session_minutes_tokens(self) -> None:
        self.assertTrue(auth_manager.is_valid_pin("012345"))
        self.assertFalse(auth_manager.is_valid_pin("12345"))
        self.assertFalse(auth_manager.is_valid_pin("1234567"))
        self.assertFalse(auth_manager.is_valid_pin("12345a"))
        self.assertFalse(auth_manager.is_valid_pin("abc123"))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        am = auth_manager.AuthManager(data_var=Path(tmp.name))

        tok10, age10 = am.issue_token(auth_version=1, session_minutes=10, now=1000.0)
        self.assertEqual(age10, 600)
        self.assertTrue(am.verify_token(tok10, expected_version=1, now=1599.0))
        self.assertFalse(am.verify_token(tok10, expected_version=1, now=1601.0))

        tok30, age30 = am.issue_token(auth_version=1, session_minutes=30, now=1000.0)
        self.assertEqual(age30, 1800)
        self.assertTrue(am.verify_token(tok30, expected_version=1, now=2799.0))
        self.assertFalse(am.verify_token(tok30, expected_version=1, now=2801.0))

        tok0, age0 = am.issue_token(auth_version=1, session_minutes=0, now=1000.0)
        self.assertEqual(age0, 12 * 3600)
        self.assertTrue(am.verify_token(tok0, expected_version=1, now=1500.0))

    def test_storage_session_minutes_default_migration_and_protection(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)

        # Fresh config defaults to 0 (prompt every open)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        self.assertEqual(st.get_settings()["auth_session_minutes"], 0)
        self.assertEqual(st.get_settings()["auth_session_hours"], 0)

        # Unprivileged update_settings MUST ignore auth_session_minutes
        st.update_settings({"auth_session_minutes": 30})
        self.assertEqual(st.get_settings()["auth_session_minutes"], 0)

        # Legacy settings.json with only auth_session_hours=24 migrates to 1440 minutes
        legacy_dir = p / "legacy"
        legacy_dir.mkdir()
        (legacy_dir / "settings.json").write_text(json.dumps({"auth_enabled": True, "auth_session_hours": 24}), encoding="utf-8")
        st_legacy = storage.StorageManager(etc_dir=str(legacy_dir), data_var=str(legacy_dir), share_paths="", accessible_paths="")
        self.assertEqual(st_legacy.get_settings()["auth_session_minutes"], 1440)
        self.assertEqual(st_legacy.get_settings()["auth_session_hours"], 24)

        # Authorized update supports 10 / 30 / 0 minutes
        st_legacy.update_settings({"auth_session_minutes": 10}, allow_auth_keys=True)
        self.assertEqual(st_legacy.get_settings()["auth_session_minutes"], 10)
        st_legacy.update_settings({"auth_session_minutes": 0}, allow_auth_keys=True)
        self.assertEqual(st_legacy.get_settings()["auth_session_minutes"], 0)

    def test_auth_http_pin_and_per_open_cookie_isolation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        am = auth_manager.AuthManager(data_var=p)
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=mock.MagicMock(), auth=am)
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        def req(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            hdrs = {"Content-Type": "application/json", **(headers or {})}
            raw = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, f"/app/usb-camera{path}", body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            conn.close()
            return resp.status, data, resp_hdrs

        # 1. Enable rejects non-6-digit password and accepts 6-digit PIN with session_minutes=0
        code, d, _ = req("POST", "/api/auth/config", {"action": "enable", "new_password": "1234", "session_minutes": 0})
        self.assertEqual(code, 400)

        code, d, h = req("POST", "/api/auth/config", {"action": "enable", "new_password": "246810", "session_minutes": 0})
        self.assertEqual(code, 200)
        self.assertFalse(d["persist"])
        self.assertIn("Max-Age=0", h.get("set-cookie", ""))
        tok = d["token"]

        # 2. When session_minutes=0, Cookie alone MUST NOT unlock; X-Auth-Token unlocks active page
        code, d, h = req("GET", "/api/auth/status", headers={"Cookie": f"usbcam_session={tok}"})
        self.assertEqual(code, 200)
        self.assertFalse(d["unlocked"])
        self.assertEqual(d["session_minutes"], 0)
        self.assertIn("Max-Age=0", h.get("set-cookie", ""))

        code, d, _ = req("GET", "/api/auth/status", headers={"X-Auth-Token": tok})
        self.assertTrue(d["unlocked"])

        # 3. Switch to 10 minutes -> persist=True, Max-Age=600, Cookie unlocks status
        code, d, h = req("POST", "/api/auth/config", {"action": "update_session", "session_minutes": 10}, headers={"X-Auth-Token": tok})
        self.assertEqual(code, 200)
        self.assertTrue(d["persist"])
        self.assertIn("Max-Age=600", h.get("set-cookie", ""))
        tok10 = d["token"]

        code, d, _ = req("GET", "/api/auth/status", headers={"Cookie": f"usbcam_session={tok10}"})
        self.assertTrue(d["unlocked"])
        self.assertEqual(d["session_minutes"], 10)

        # 4. Switch back from 10 to 0 bumps auth_version -> old tok10 is invalidated even in X-Auth-Token
        code, d, h = req("POST", "/api/auth/config", {"action": "update_session", "session_minutes": 0}, headers={"X-Auth-Token": tok10})
        self.assertEqual(code, 200)
        self.assertFalse(d["persist"])
        code, d, _ = req("GET", "/api/auth/status", headers={"X-Auth-Token": tok10})
        self.assertFalse(d["unlocked"])

        # 5. Legacy non-6-digit password can still unlock and change to 6-digit PIN
        st.update_settings({"auth_password_hash": auth_manager.hash_password("legacyPass!"), "auth_session_minutes": 30}, allow_auth_keys=True)
        code, d, _ = req("POST", "/api/auth/unlock", {"password": "legacyPass!"})
        self.assertEqual(code, 200)
        self.assertTrue(d["persist"])
        self.assertEqual(d["session_minutes"], 30)
        leg_tok = d["token"]
        code, d, _ = req("POST", "/api/auth/config", {"action": "change", "current_password": "legacyPass!", "new_password": "654321"}, headers={"X-Auth-Token": leg_tok})
        self.assertEqual(code, 200)
        code, d, _ = req("POST", "/api/auth/unlock", {"password": "654321"})
        self.assertEqual(code, 200)


class TestV23Upgrades(unittest.TestCase):
    @staticmethod
    def _gray_rect_frame(bg: int = 30, rect: tuple[int, int, int, int] | None = None, val: int = 220) -> bytes:
        w, h = recorder.MotionDetector.FRAME_WIDTH, recorder.MotionDetector.FRAME_HEIGHT
        buf = bytearray([bg] * (w * h))
        if rect:
            x0, y0, x1, y1 = rect
            for y in range(max(0, y0), min(h, y1)):
                for x in range(max(0, x0), min(w, x1)):
                    buf[y * w + x] = val
        return bytes(buf)

    @staticmethod
    def _fake_popen():
        p = mock.MagicMock()
        p.stdin = mock.MagicMock()
        p.stdout = None
        p.poll.return_value = 0
        p.wait.return_value = 0
        return p

    def test_motion_detector_roi_boxes_and_light_jump(self) -> None:
        det = recorder.MotionDetector(sensitivity=60, light_suppression=True)
        # Left half alert zone (x <= 0.5)
        det.set_roi_polygons([[[0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0]]], invert=False)
        base = self._gray_rect_frame(bg=20)
        det.process_frame(base, now=1.0)

        # Motion inside left half (x: 4..20 -> [0.06..0.31]) must trigger and yield boxes within left half
        left_move = self._gray_rect_frame(bg=20, rect=(4, 12, 20, 32), val=220)
        res_in = det.process_frame(left_move, now=2.0)
        self.assertTrue(res_in["triggered"])
        self.assertGreater(len(res_in["boxes"]), 0)
        for bx in res_in["boxes"]:
            self.assertLessEqual(bx["bbox"][2], 0.5625)

        # Reset and move ONLY on right half (x: 40..60) -> ignored by ROI
        det.reset()
        det.process_frame(base, now=3.0)
        right_move = self._gray_rect_frame(bg=20, rect=(40, 12, 60, 36), val=220)
        res_out = det.process_frame(right_move, now=4.0)
        self.assertFalse(res_out["triggered"])
        self.assertEqual(res_out["changed_ratio"], 0.0)
        self.assertEqual(res_out["boxes"], [])

        # Uniform light jump across ROI -> suppressed with empty boxes
        det.reset()
        det.process_frame(base, now=5.0)
        bright = self._gray_rect_frame(bg=190)
        res_light = det.process_frame(bright, now=6.0)
        self.assertTrue(res_light["light_jump"])
        self.assertFalse(res_light["triggered"])
        self.assertEqual(res_light["boxes"], [])

    def test_scheduled_recording_modes_and_timeline_tag(self) -> None:
        # Time window helper checks
        self.assertFalse(storage.is_in_record_schedule({"record_schedule_enabled": False}, now_dt=dt.datetime(2026, 12, 12, 10, 0)))
        st_cfg = {
            "record_schedule_enabled": True,
            "record_schedule_start": "09:00",
            "record_schedule_end": "18:00",
            "record_schedule_days": [5],  # Saturday
        }
        self.assertTrue(storage.is_in_record_schedule(st_cfg, now_dt=dt.datetime(2026, 12, 12, 10, 0)))
        self.assertFalse(storage.is_in_record_schedule(st_cfg, now_dt=dt.datetime(2026, 12, 13, 10, 0)))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings({"record_schedule_enabled": True, "record_schedule_mode": "continuous", "record_segment_sec": 60})

        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="门口走廊",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=p),
        )
        sess._running = True
        sess._gen = 1

        # Continuous mode auto-starts trigger="schedule" when window is active
        with (
            mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()),
            mock.patch.object(sess, "is_record_schedule_active", return_value=True),
        ):
            self.assertTrue(sess.should_run())
            with sess._lock:
                sess._ensure_scheduled_recorder_locked(time.time())
            self.assertIsNotNone(sess._recorder)
            self.assertEqual(sess._recorder.trigger, "schedule")
            self.assertTrue(sess._recorder.filename.startswith("SCH_"))

        # Outside window stops active schedule recorder asynchronously
        stop_done = threading.Event()

        def _fake_stop(**_kwargs):
            stop_done.set()
            return None

        with (
            mock.patch.object(sess, "is_record_schedule_active", return_value=False),
            mock.patch.object(sess._recorder, "stop", side_effect=_fake_stop) as stop_mock,
        ):
            with sess._lock:
                sess._check_motion_clip_timers_locked(time.time())
            self.assertIsNone(sess._recorder)
            self.assertTrue(stop_done.wait(timeout=2.0))
            stop_mock.assert_called_once()

        # Motion-only scheduled mode: static frame keeps recorder None; motion starts trigger="schedule"
        st.update_settings({"record_schedule_mode": "motion_only"})
        with (
            mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()),
            mock.patch.object(sess, "is_record_schedule_active", return_value=True),
        ):
            sess.apply_settings(st.get_settings())
            base = self._gray_rect_frame(bg=20)
            sess._handle_motion_frame(base, 1, source_frame=b"\xff\xd8A\xff\xd9")
            self.assertIsNone(sess._recorder)
            moved = self._gray_rect_frame(bg=20, rect=(5, 5, 35, 35), val=230)
            sess._handle_motion_frame(moved, 1, source_frame=b"\xff\xd8B\xff\xd9")
            self.assertIsNotNone(sess._recorder)
            self.assertEqual(sess._recorder.trigger, "schedule")
            sess._recorder.stop()
            sess._recorder = None
        with sess._lock:
            sess._stop_motion_sampler_locked()

        # Timeline reconciliation recognizes SCH_* file under "schedule" tag
        rec_dir = Path(st.get_active_record_dir().path)
        (rec_dir / "SCH_20261212_100000_video0.mp4").write_bytes(b"\x00\x00\x00\x20ftypmp42")
        tl = st.list_timeline(tags=["schedule"])
        self.assertEqual(tl["counts"]["schedule"], 1)
        self.assertEqual(len(tl["items"]), 1)
        self.assertEqual(tl["items"][0]["trigger"], "schedule")
        self.assertIn("schedule", tl["items"][0]["tags"])

    def test_custom_camera_aliases_resolution(self) -> None:
        aliases = storage.normalize_camera_aliases({" usb-cam-1 ": "  客厅正门  ", "": "ignored", "dev2": ""})
        self.assertEqual(aliases, {"usb-cam-1": "客厅正门"})

        cam = {"id": "usb-cam-1", "device": "/dev/video0", "raw_name": "HD USB Camera", "name": "HD USB Camera"}
        self.assertEqual(storage.resolve_camera_name(cam, {"camera_aliases": aliases}), "客厅正门")
        cam_fallback = {"id": "other", "device": "/dev/video0", "raw_name": "HD USB Camera", "name": "HD USB Camera"}
        self.assertEqual(storage.resolve_camera_name(cam_fallback, {"camera_aliases": {"/dev/video0": "走廊机位"}}), "走廊机位")
        self.assertEqual(storage.resolve_camera_name(cam_fallback, {"camera_aliases": {}}), "HD USB Camera")

    def test_target_frame_binding_annotate_clip_and_wecom_video(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings({"ai_enabled": True, "motion_enabled": False, "notify_enabled": True})
        n = notifier.AlertNotifier()
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="前门",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=p),
            notifier=n,
        )
        sess._running = True
        sess._gen = 1

        target_frame = b"\xff\xd8EXACT_TARGET_FRAME\xff\xd9"
        sess.latest_frame = b"\xff\xd8NEWER_EMPTY_FRAME\xff\xd9"
        det_res = {"detections": [{"tag": "person", "label": "人形", "score": 0.93, "bbox": [0.1, 0.2, 0.4, 0.8]}], "tags": ["person"], "ms": 11}

        with (
            mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()),
            mock.patch.object(n, "dispatch_event", return_value=True) as disp_mock,
        ):
            sess._on_ai_result(det_res, 1, source_frame=target_frame)
        if sess._recorder:
            sess._recorder.stop()

        disp_mock.assert_called_once()
        self.assertEqual(disp_mock.call_args.kwargs["jpeg_bytes"], target_frame)
        self.assertEqual(disp_mock.call_args.kwargs["boxes"], [[0.1, 0.2, 0.4, 0.8]])
        self.assertEqual(disp_mock.call_args.kwargs["video_collector"], sess.collect_alert_clip_frames)

        # Verify WeCom file upload + file message sequence
        seen_urls: list[str] = []

        class FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self) -> bytes:
                return self._body

        def fake_urlopen(req, timeout=10.0):
            seen_urls.append(req.full_url)
            if "upload_media" in req.full_url:
                self.assertIn(b"filename=\"alert.mp4\"", req.data)
                return FakeResp(b'{"errcode": 0, "errmsg": "ok", "type": "file", "media_id": "MEDIA_123"}')
            payload = json.loads(req.data.decode("utf-8"))
            self.assertEqual(payload, {"msgtype": "file", "file": {"media_id": "MEDIA_123"}})
            return FakeResp(b'{"errcode": 0, "errmsg": "ok"}')

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ok, msg = notifier.send_wecom_file(
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_SECRET_KEY",
                filename="alert.mp4",
                file_bytes=b"\x00\x00\x00\x20ftypisomMOCKVIDEO",
            )
        self.assertTrue(ok, msg)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("type=file", seen_urls[0])

    def test_v4l2_ptz_abi_probe_and_control(self) -> None:
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2QueryCtrl), 68)
        self.assertEqual(ctypes.sizeof(v4l2_probe.V4L2Control), 8)

        # Simulated UVC device with Pan/Tilt/Zoom absolute controls + one broken control (min==max)
        state_ctrls = {
            v4l2_probe.V4L2_CID_PAN_ABSOLUTE: (-36000, 36000, 3600, 0, 0, 0),
            v4l2_probe.V4L2_CID_TILT_ABSOLUTE: (-18000, 18000, 3600, 0, 0, 0),
            v4l2_probe.V4L2_CID_ZOOM_ABSOLUTE: (100, 400, 10, 100, 0, 100),
            v4l2_probe.V4L2_CID_PAN_SPEED: (0, 0, 1, 0, v4l2_probe.V4L2_CTRL_FLAG_DISABLED, 0),
        }
        cur_vals = {cid: v[5] for cid, v in state_ctrls.items()}

        def fake_ioctl(_fd, req, arg):
            if req == v4l2_probe.VIDIOC_QUERYCTRL:
                cid = int(arg.id)
                if cid not in state_ctrls:
                    raise OSError("not supported")
                mn, mx, step, df, flg, _ = state_ctrls[cid]
                arg.minimum = mn
                arg.maximum = mx
                arg.step = step
                arg.default_value = df
                arg.flags = flg
                return 0
            if req == v4l2_probe.VIDIOC_G_CTRL:
                cid = int(arg.id)
                if cid not in cur_vals:
                    raise OSError("not readable")
                arg.value = cur_vals[cid]
                return 0
            if req == v4l2_probe.VIDIOC_S_CTRL:
                cid = int(arg.id)
                if cid not in cur_vals:
                    raise OSError("not writable")
                mn, mx, *_ = state_ctrls[cid]
                cur_vals[cid] = max(mn, min(mx, int(arg.value)))
                return 0
            raise OSError("unsupported ioctl")

        with (
            mock.patch("v4l2_probe.os.path.exists", return_value=True),
            mock.patch("v4l2_probe.os.open", return_value=99),
            mock.patch("v4l2_probe.os.close"),
            mock.patch("v4l2_probe.fcntl.ioctl", side_effect=fake_ioctl),
        ):
            caps = v4l2_probe.get_ptz_status("/dev/video0")
            self.assertTrue(caps["supported"])
            self.assertEqual(caps["pan"]["mode"], "absolute")
            self.assertEqual(caps["zoom"]["value"], 100)

            after_right = v4l2_probe.control_ptz("/dev/video0", "right", step_scale=2)
            self.assertGreater(after_right["pan"]["value"], 0)
            after_zoom = v4l2_probe.control_ptz("/dev/video0", "zoom_in", step_scale=1)
            self.assertGreater(after_zoom["zoom"]["value"], 100)
            after_reset = v4l2_probe.control_ptz("/dev/video0", "reset")
            self.assertEqual(after_reset["pan"]["value"], 0)
            self.assertEqual(after_reset["zoom"]["value"], 100)

        # Non-PTZ camera returns supported=False and rejects control_ptz
        with (
            mock.patch("v4l2_probe.os.path.exists", return_value=True),
            mock.patch("v4l2_probe.os.open", return_value=99),
            mock.patch("v4l2_probe.os.close"),
            mock.patch("v4l2_probe.fcntl.ioctl", side_effect=OSError("no ptz")),
        ):
            no_caps = v4l2_probe.get_ptz_status("/dev/video0")
            self.assertFalse(no_caps["supported"])
            with self.assertRaises(ValueError):
                v4l2_probe.control_ptz("/dev/video0", "left")

    def test_preview_debug_mode_isolation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings({"motion_enabled": False, "ai_enabled": False, "notify_enabled": True})
        n = notifier.AlertNotifier()
        ai_mgr = ai_detector.AiManager(data_var=p)
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="客厅",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_mgr,
            notifier=n,
        )
        sess._running = True
        sess._gen = 1
        ch = stream_manager.ViewerChannel("v-dbg")
        sess._viewers["v-dbg"] = ch

        with mock.patch("recorder.subprocess.Popen", return_value=self._fake_popen()):
            sess.set_viewer_debug("v-dbg", debug_motion=True, debug_ai=True)
            self.assertTrue(sess._needs_motion_sampler_locked())
            if sess._motion_sampler:
                sess._motion_sampler.stop()
                sess._motion_sampler = None

        base = self._gray_rect_frame(bg=20)
        moved = self._gray_rect_frame(bg=20, rect=(5, 5, 30, 30), val=220)
        with mock.patch.object(n, "dispatch_event") as disp_mock:
            sess._handle_motion_frame(base, 1)
            sess._handle_motion_frame(moved, 1)
            sess._on_ai_result(
                {"detections": [{"tag": "person", "label": "人形", "score": 0.88, "bbox": [0.2, 0.2, 0.5, 0.9]}], "tags": ["person"], "ms": 20},
                1,
                source_frame=b"\xff\xd8DBG\xff\xd9",
            )
            disp_mock.assert_not_called()

        self.assertIsNone(sess._recorder)
        events = ch.pop_events()
        motion_evs = [e for e in events if e.get("type") == "motion"]
        ai_evs = [e for e in events if e.get("type") == "ai_detections"]
        self.assertTrue(any(e["data"].get("debug_only") and len(e["data"].get("boxes", [])) > 0 for e in motion_evs))
        self.assertTrue(any(e["data"].get("debug_only") and len(e["data"].get("detections", [])) == 1 for e in ai_evs))

        sess.set_viewer_debug("v-dbg", debug_motion=False, debug_ai=False)
        self.assertFalse(sess._needs_motion_sampler_locked())


class TestV24Optimizations(unittest.TestCase):
    def test_sqlite_migration_and_dir_mtime_cache(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        rec_dir = p / "rec"
        rec_dir.mkdir(parents=True, exist_ok=True)

        # Pre-populate legacy recordings.json with 3,050 entries (> old 3000 JSON cap)
        legacy_items = []
        for idx in range(3050):
            fname = f"REC_20261213_000000_{idx:04d}.mp4"
            legacy_items.append(
                {
                    "id": f"default:records:{fname}",
                    "kind": "video",
                    "dir_id": "default:records",
                    "filename": fname,
                    "start_ts": 1797177600.0 + idx,
                    "duration": 12.0,
                    "size_bytes": 1024,
                    "date": "2026-12-13",
                    "device": "/dev/video0",
                    "trigger": "motion",
                    "tags": ["motion"],
                }
            )
        (p / "recordings.json").write_text(json.dumps(legacy_items), encoding="utf-8")

        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings({"record_dir_id": "custom:records", "custom_record_path": str(rec_dir)})
        self.assertTrue((p / "recordings.db").exists())
        rows = st._query_sqlite_all_locked()
        self.assertEqual(len(rows), 3050)

        # Create real file & ensure dir mtime cache skips redundant iterdir scans
        sample_mp4 = rec_dir / "REC_20261213_120000_video0.mp4"
        sample_mp4.write_bytes(b"\x00\x00\x00\x20ftypmp42")
        first = st.reconcile_and_list_recordings(date_str="2026-12-13")
        self.assertEqual(first["total"], 1)
        with mock.patch.object(Path, "iterdir", side_effect=AssertionError("should skip iterdir when dir unchanged")):
            cached = st.reconcile_and_list_recordings(date_str="2026-12-13")
            self.assertEqual(cached["total"], 1)
        st.close()

    def test_timeline_pagination_and_orphan_thumb_cleanup(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        rec_dir = Path(st.get_active_record_dir().path)
        cap_dir = Path(st.get_active_capture_dir().path)
        today = dt.datetime.now().strftime("%Y-%m-%d")
        tag_date = dt.datetime.now().strftime("%Y%m%d")

        for i in range(4):
            (rec_dir / f"MAN_{tag_date}_100{i}00_video0.mp4").write_bytes(b"\x00\x00\x00\x20ftypmp42")
        snap = cap_dir / f"CAP_{tag_date}_100500_video0.jpg"
        snap.write_bytes(b"\xff\xd8JPEG_BODY\xff\xd9")

        thumbs_dir = rec_dir / ".thumbs"
        thumbs_dir.mkdir(exist_ok=True)
        valid_thumb = thumbs_dir / f"MAN_{tag_date}_100000_video0.jpg"
        orphan_thumb = thumbs_dir / "DELETED_CLIP.jpg"
        valid_thumb.write_bytes(b"\xff\xd8T1\xff\xd9")
        orphan_thumb.write_bytes(b"\xff\xd8ORPHAN\xff\xd9")
        old_ts = time.time() - 60.0
        os.utime(orphan_thumb, (old_ts, old_ts))

        page1 = st.list_timeline(date_str=today, limit=2, offset=0)
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(len(page1["ruler_items"]), 5)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["total"], 5)

        page2 = st.list_timeline(date_str=today, limit=2, offset=2)
        self.assertEqual(len(page2["items"]), 2)
        self.assertTrue(page2["has_more"])

        page3 = st.list_timeline(date_str=today, limit=2, offset=4)
        self.assertEqual(len(page3["items"]), 1)
        self.assertFalse(page3["has_more"])

        # Reconcile cleans orphan thumbnails while preserving active ones
        self.assertTrue(valid_thumb.exists())
        self.assertFalse(orphan_thumb.exists())
        st.close()

    def test_per_camera_profiles_and_session_effective_settings(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings({"motion_sensitivity": 40, "motion_enabled": False})
        st.update_settings(
            {
                "camera_profile_patch": {
                    "key": "usb-cam-A",
                    "patch": {"motion_sensitivity": 88, "motion_enabled": True, "motion_background_armed": True},
                }
            }
        )
        eff_a = storage.get_effective_camera_settings(st.get_settings(), "usb-cam-A", "/dev/video0")
        eff_b = storage.get_effective_camera_settings(st.get_settings(), "usb-cam-B", "/dev/video2")
        self.assertEqual(eff_a["motion_sensitivity"], 88)
        self.assertTrue(eff_a["motion_enabled"])
        self.assertEqual(eff_b["motion_sensitivity"], 40)
        self.assertFalse(eff_b["motion_enabled"])

        sess_a = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Front",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=p),
            camera_id="usb-cam-A",
        )
        self.assertTrue(sess_a.motion_enabled)
        self.assertEqual(sess_a._detector.sensitivity, 88)

        # Reset profile back to global defaults
        updated = st.update_settings({"camera_profile_patch": {"key": "usb-cam-A", "reset": True}})
        sess_a.apply_settings(updated)
        self.assertFalse(sess_a.motion_enabled)
        self.assertEqual(sess_a._detector.sensitivity, 40)
        st.close()

    def test_viewer_channel_condition_and_paused_bg(self):
        ch = stream_manager.ViewerChannel("v-cond")
        ch.push_frame(b"\xff\xd8F1\xff\xd9")
        f1, evs1, seq1 = ch.wait_next(timeout=0.5, last_frame_seq=0)
        self.assertEqual(f1, b"\xff\xd8F1\xff\xd9")
        self.assertEqual(evs1, [])
        self.assertEqual(seq1, 1)

        ch.set_paused_bg(True)
        ch.push_frame(b"\xff\xd8F2\xff\xd9")
        f2, _evs2, seq2 = ch.wait_next(timeout=0.08, last_frame_seq=seq1)
        self.assertIsNone(f2)
        self.assertEqual(seq2, seq1)

        # Events still wake up immediately even while backgrounded
        ch.push_event({"type": "state", "data": {"running": True}})
        f3, evs3, _seq3 = ch.wait_next(timeout=0.2, last_frame_seq=seq1)
        self.assertIsNone(f3)
        self.assertEqual(len(evs3), 1)
        ch.set_paused_bg(False)
        ch.push_frame(b"\xff\xd8F3\xff\xd9")
        f4, _evs4, seq4 = ch.wait_next(timeout=0.2, last_frame_seq=seq1)
        self.assertEqual(f4, b"\xff\xd8F3\xff\xd9")
        self.assertGreater(seq4, seq1)

    def test_ssrf_url_validation(self):
        with self.assertRaises(ValueError):
            storage.validate_remote_http_url("http://192.168.1.10/model.onnx")
        with self.assertRaises(ValueError):
            storage.validate_remote_http_url("http://127.0.0.1:8080/go2rtc")
        with self.assertRaises(ValueError):
            storage.validate_remote_http_url("http://169.254.169.254/latest/meta-data/")
        with self.assertRaises(ValueError):
            storage.validate_remote_http_url("file:///etc/passwd")
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            res = storage.validate_remote_http_url("https://example.com/yolov8n.onnx")
            self.assertEqual(res, "https://example.com/yolov8n.onnx")

    def test_auth_media_ticket_isolation_and_rate_prune(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        am = auth_manager.AuthManager(data_var=Path(tmp.name))
        ticket, ttl = am.issue_media_ticket(auth_version=2, ttl_sec=30, now=1000.0)
        self.assertEqual(ttl, 30)
        self.assertTrue(am.verify_media_ticket(ticket, expected_version=2, now=1010.0))
        self.assertFalse(am.verify_media_ticket(ticket, expected_version=2, now=1031.0))
        self.assertFalse(am.verify_media_ticket(ticket, expected_version=1, now=1010.0))
        # Media ticket must NEVER pass normal session token verification
        self.assertFalse(am.verify_token(ticket, expected_version=2, now=1010.0))

        # Rate limiter map caps memory size at <= 512
        for i in range(600):
            am.record_failure(f"10.0.{i // 256}.{i % 256}", now=2000.0 + i * 0.01)
        self.assertLessEqual(len(am._failures), 512)

    def test_http_handler_head_413_and_media_ticket_routing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "auth_enabled": True,
                "auth_password_hash": auth_manager.hash_password("123456"),
                "auth_session_minutes": 0,
                "auth_version": 3,
            },
            allow_auth_keys=True,
        )
        cap_dir = Path(st.get_active_capture_dir().path)
        (cap_dir / "CAP_20261213_120000_video0.jpg").write_bytes(b"\xff\xd8HELLO\xff\xd9")

        with mock.patch.object(v4l2_probe, "scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        httpd = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        self.addCleanup(streams.shutdown)

        # 1. HEAD /api/settings unauthorized -> 401
        c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c1.request("HEAD", "/app/usb-camera/api/settings")
        r1 = c1.getresponse()
        r1.read()
        c1.close()
        self.assertEqual(r1.status, 401)

        # 2. Issue short-lived media ticket; rejected on /api/settings, accepted on /api/captures/file
        ticket, _ttl = ctx.auth.issue_media_ticket(auth_version=3, ttl_sec=30)
        c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c2.request("GET", f"/app/usb-camera/api/settings?ticket={ticket}")
        r2 = c2.getresponse()
        r2.read()
        c2.close()
        self.assertEqual(r2.status, 401)

        c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c3.request(
            "GET",
            f"/app/usb-camera/api/captures/file?dir=default%3Acaptures&name=CAP_20261213_120000_video0.jpg&ticket={ticket}",
        )
        r3 = c3.getresponse()
        body3 = r3.read()
        c3.close()
        self.assertEqual(r3.status, 200)
        self.assertEqual(body3, b"\xff\xd8HELLO\xff\xd9")

        # 3. Authenticated POST /api/auth/ticket with JSON body followed by GET /api/status on SAME keep-alive socket must not 501
        sess_tok, _ = ctx.auth.issue_token(auth_version=3, session_minutes=10)
        ka = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        ka.request(
            "POST",
            "/app/usb-camera/api/auth/ticket",
            body="{}",
            headers={"Content-Type": "application/json", "X-Auth-Token": sess_tok},
        )
        rt = ka.getresponse()
        bt = json.loads(rt.read().decode("utf-8"))
        self.assertEqual(rt.status, 200)
        self.assertTrue(bt.get("ok"))
        ka.request("GET", "/app/usb-camera/api/status", headers={"X-Auth-Token": sess_tok})
        rs = ka.getresponse()
        bs = json.loads(rs.read().decode("utf-8"))
        self.assertEqual(rs.status, 200)
        self.assertTrue(bs.get("ok"))
        ka.close()

        # 4. Authenticated POST with >1MB payload returns HTTP 413 cleanly
        c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c4.putrequest("POST", "/app/usb-camera/api/settings")
        c4.putheader("Content-Type", "application/json")
        c4.putheader("Content-Length", str(1024 * 1024 + 32))
        c4.putheader("X-Auth-Token", sess_tok)
        c4.endheaders()
        r4 = c4.getresponse()
        r4.read()
        c4.close()
        self.assertEqual(r4.status, 413)

        # 4. Content-Disposition sanitization
        self.assertEqual(srv_main.CameraHTTPHandler._safe_download_filename('a"\r\nX-Evil: 1.jpg'), "a___X-Evil: 1.jpg")

    def test_alert_notifier_persistence_retry_and_compression(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)

        n1 = notifier.AlertNotifier(data_var=p)
        n1._record_history("wecom", "motion", "FrontCam", True, True, "企业微信图文发送成功")
        n1.shutdown(wait=False)
        self.assertTrue((p / "notify_history.json").exists())

        n2 = notifier.AlertNotifier(data_var=p)
        st = n2.get_status({"notify_enabled": True, "notify_wecom_enabled": True, "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"})
        self.assertEqual(st["sent_count"], 1)
        self.assertEqual(len(st["history"]), 1)
        self.assertEqual(st["history"][0]["camera_name"], "FrontCam")
        n2.shutdown(wait=False)

        # Transient retry on 503 followed by 200 success
        ok_resp = mock.MagicMock()
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.status = 200
        ok_resp.read.return_value = b'{"errcode":0,"errmsg":"ok"}'
        err_503 = notifier.urllib.error.HTTPError("https://qyapi.weixin.qq.com/x", 503, "Service Unavailable", {}, None)
        with (
            mock.patch("notifier.urllib.request.urlopen", side_effect=[err_503, ok_resp]) as url_mock,
            mock.patch("notifier.time.sleep"),
        ):
            ok_post, parsed, _err = notifier._post_json("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", {"msgtype": "text"})
            self.assertTrue(ok_post)
            self.assertEqual(parsed.get("errcode"), 0)
            self.assertEqual(url_mock.call_count, 2)

        # Progressive compression scales >2MB JPEG down cleanly
        big_jpg = b"\xff\xd8" + b"\x00" * (2 * 1024 * 1024 + 512) + b"\xff\xd9"
        fake_proc = mock.Mock(returncode=0, stdout=b"\xff\xd8" + b"\x11" * 150000 + b"\xff\xd9")
        with mock.patch("notifier.subprocess.run", return_value=fake_proc) as run_mock:
            out = notifier.compress_jpeg_for_wecom("/usr/bin/ffmpeg", big_jpg)
            self.assertLessEqual(len(out), notifier.MAX_WECOM_IMAGE_BYTES)
            run_mock.assert_called_once()

    def test_notify_history_retention_pagination_and_clear(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)

        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        self.assertEqual(st.get_settings()["notify_history_retention_days"], 7)
        st.update_settings({"notify_history_retention_days": 30})
        self.assertEqual(st.get_settings()["notify_history_retention_days"], 30)
        st.update_settings({"notify_history_retention_days": "invalid"})
        self.assertEqual(st.get_settings()["notify_history_retention_days"], 7)

        # Pre-seed 12 recent items and 2 expired items (10 days old)
        now = time.time()
        seeded = [
            {
                "ts": now - idx * 60,
                "time_str": "12-14 12:00:00",
                "channel": "feishu_app",
                "channel_label": "飞书自建应用",
                "event": "ai_person",
                "event_label": "检测到人形",
                "camera_name": f"Cam{idx}",
                "ok": True,
                "image_sent": True,
                "video_sent": False,
                "message": f"msg-{idx}",
            }
            for idx in range(12)
        ]
        seeded.append(
            {
                "ts": now - 10 * 86400,
                "time_str": "12-04 10:00:00",
                "channel": "wecom",
                "channel_label": "企业微信",
                "event": "motion",
                "event_label": "移动侦测",
                "camera_name": "OldCam1",
                "ok": True,
                "image_sent": False,
                "video_sent": False,
                "message": "expired-1",
            }
        )
        seeded.append(
            {
                "ts": now - 12 * 86400,
                "time_str": "12-02 10:00:00",
                "channel": "wecom",
                "channel_label": "企业微信",
                "event": "motion",
                "event_label": "移动侦测",
                "camera_name": "OldCam2",
                "ok": False,
                "image_sent": False,
                "video_sent": False,
                "message": "expired-2",
            }
        )
        (p / "notify_history.json").write_text(
            json.dumps({"history": seeded, "stats": {"sent": 13, "failed": 1}}),
            encoding="utf-8",
        )

        with mock.patch.object(stream_manager, "scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        self.addCleanup(streams.shutdown)

        # Retention=7 days prunes the 2 expired records, status returns only latest 5
        cur_status = streams.notifier.get_status(st.get_settings())
        self.assertEqual(cur_status["retention_days"], 7)
        self.assertEqual(cur_status["history_total"], 12)
        self.assertTrue(cur_status["history_has_more"])
        self.assertEqual(len(cur_status["history"]), 5)

        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        httpd = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        def call_api(method, path):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(method, f"/app/usb-camera{path}")
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            conn.close()
            return resp.status, json.loads(raw)

        st1, p1 = call_api("GET", "/api/notify/history?offset=5&limit=5")
        self.assertEqual(st1, 200)
        self.assertEqual(len(p1["items"]), 5)
        self.assertEqual(p1["items"][0]["message"], "msg-5")
        self.assertTrue(p1["has_more"])

        st2, p2 = call_api("GET", "/api/notify/history?offset=10&limit=5")
        self.assertEqual(st2, 200)
        self.assertEqual(len(p2["items"]), 2)
        self.assertEqual(p2["items"][1]["message"], "msg-11")
        self.assertFalse(p2["has_more"])

        st_del, del_body = call_api("DELETE", "/api/notify/history")
        self.assertEqual(st_del, 200)
        self.assertEqual(del_body["cleared"], 12)
        self.assertEqual(del_body["notify"]["history_total"], 0)
        self.assertEqual(del_body["notify"]["sent_count"], 0)
        self.assertEqual(del_body["notify"]["failed_count"], 0)

        # Reload from disk to confirm clean persistence
        n_reloaded = notifier.AlertNotifier(data_var=p, retention_days=7)
        self.assertEqual(n_reloaded.query_history(offset=0, limit=10)["total"], 0)
        n_reloaded.shutdown(wait=False)

    def test_ai_result_respects_roi_polygons_and_invert(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "ai_enabled": True,
                "ai_filter_mode": "filter_record",
                "motion_roi_polygons": [[[0.4, 0.4], [0.9, 0.4], [0.9, 0.9], [0.4, 0.9]]],
                "motion_roi_invert": False,
                "notify_enabled": True,
                "notify_wecom_enabled": True,
                "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            }
        )
        n = notifier.AlertNotifier(data_var=p)
        self.addCleanup(lambda: n.shutdown(wait=False))
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Front",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_detector.AiManager(data_var=p),
            notifier=n,
        )
        sess._running = True
        sess._gen = 1

        with mock.patch.object(n, "dispatch_event") as disp_mock:
            # 1. Person outside ROI -> ignored for tags, recording & alerts; marked outside_roi
            sess._on_ai_result(
                {"detections": [{"tag": "person", "label": "人形", "score": 0.91, "bbox": [0.05, 0.05, 0.2, 0.3]}], "tags": ["person"], "ms": 12},
                1,
                source_frame=b"\xff\xd8OUT\xff\xd9",
            )
            disp_mock.assert_not_called()
            self.assertIsNone(sess._recorder)
            self.assertEqual(sess._last_ai_result["tags"], [])
            self.assertTrue(sess._last_ai_result["detections"][0].get("outside_roi"))

            # 2. Person inside ROI -> triggers tag, recording & alert dispatch
            with mock.patch("recorder.subprocess.Popen", return_value=mock.Mock(stdin=mock.Mock(), poll=mock.Mock(return_value=None))):
                sess._on_ai_result(
                    {"detections": [{"tag": "person", "label": "人形", "score": 0.89, "bbox": [0.5, 0.5, 0.7, 0.85]}], "tags": ["person"], "ms": 15},
                    1,
                    source_frame=b"\xff\xd8IN\xff\xd9",
                )
            disp_mock.assert_called_once()
            self.assertEqual(sess._last_ai_result["tags"], ["person"])
            self.assertFalse(sess._last_ai_result["detections"][0].get("outside_roi"))
            with sess._lock:
                if sess._recorder:
                    sess._recorder.stop()
                    sess._recorder = None

            # 3. Inverted ROI (ignore zone): inside polygon suppressed, outside polygon dispatches
            disp_mock.reset_mock()
            sess.apply_settings(st.update_settings({"motion_roi_invert": True}))
            sess._on_ai_result(
                {"detections": [{"tag": "person", "label": "人形", "score": 0.9, "bbox": [0.5, 0.5, 0.7, 0.85]}], "tags": ["person"], "ms": 11},
                1,
                source_frame=b"\xff\xd8IGN\xff\xd9",
            )
            disp_mock.assert_not_called()
            self.assertTrue(sess._last_ai_result["detections"][0].get("outside_roi"))

            with mock.patch("recorder.subprocess.Popen", return_value=mock.Mock(stdin=mock.Mock(), poll=mock.Mock(return_value=None))):
                sess._on_ai_result(
                    {"detections": [{"tag": "person", "label": "人形", "score": 0.88, "bbox": [0.05, 0.05, 0.2, 0.3]}], "tags": ["person"], "ms": 14},
                    1,
                    source_frame=b"\xff\xd8ALLOW\xff\xd9",
                )
            disp_mock.assert_called_once()
            with sess._lock:
                if sess._recorder:
                    sess._recorder.stop()
                    sess._recorder = None
        st.close()

    def test_motion_detector_median_exposure_drift_compensation(self):
        # Sensitivity 75 -> pixel_thresh = 20, ratio_thresh = 0.03225
        # Half pixels +22 (crosses 20) and half +16 (stays < 20) gives raw changed_ratio=0.50 (< 0.65 light_jump)
        # Median drift compensation absorbs AE drift while preserving genuine local motion in ROI
        det = recorder.MotionDetector(
            sensitivity=75,
            light_suppression=True,
            roi_polygons=[[[0.4, 0.4], [0.95, 0.4], [0.95, 0.95], [0.4, 0.95]]],
            roi_invert=False,
        )
        base = bytes([40] * recorder.MotionDetector.FRAME_BYTES)
        det.process_frame(base, now=10.0)

        drift = bytearray(base)
        for y in range(recorder.MotionDetector.FRAME_HEIGHT):
            for x in range(recorder.MotionDetector.FRAME_WIDTH):
                drift[y * 64 + x] = 62 if (x % 2 == 0) else 56
        r_drift = det.process_frame(bytes(drift), now=10.5)
        self.assertFalse(r_drift["triggered"])
        self.assertGreaterEqual(r_drift["global_shift"], 16.0)

        # Reset baseline to base, add AE drift + genuine local motion INSIDE ROI -> must trigger
        det.reset()
        det.process_frame(base, now=20.0)
        in_roi_move = bytearray(drift)
        for y in range(26, 36):
            for x in range(36, 48):
                in_roi_move[y * 64 + x] = 180
        r_move = det.process_frame(bytes(in_roi_move), now=20.5)
        self.assertTrue(r_move["triggered"])

        # Same magnitude local motion OUTSIDE ROI -> must NOT trigger
        det.reset()
        det.process_frame(base, now=30.0)
        out_roi_move = bytearray(drift)
        for y in range(2, 16):
            for x in range(2, 20):
                out_roi_move[y * 64 + x] = 200
        r_out = det.process_frame(bytes(out_roi_move), now=30.5)
        self.assertFalse(r_out["triggered"])


class TestUpdateChecker(unittest.TestCase):
    def test_semver_comparison(self):
        self.assertEqual(update_checker.parse_semver("v2.4.1"), (2, 4, 1))
        self.assertEqual(update_checker.parse_semver("invalid"), (0, 0, 0))
        self.assertTrue(update_checker.is_newer_version("v2.4.1", "2.4.0"))
        self.assertTrue(update_checker.is_newer_version("2.10.0", "2.4.0"))
        self.assertFalse(update_checker.is_newer_version("v2.4.0", "2.4.0"))
        self.assertFalse(update_checker.is_newer_version("2.3.5", "2.4.0"))

    def test_github_release_check_and_ttl_cache(self):
        checker = update_checker.UpdateChecker(current_version="2.4.0", cache_ttl_sec=21600.0)
        gh_payload = {
            "tag_name": "v2.5.0",
            "html_url": "https://github.com/huijiangyuan/fnos-usb-camera/releases/tag/v2.5.0",
            "body": "## What's New\n- Performance improvements",
            "published_at": "2026-12-20T10:00:00Z",
            "assets": [
                {"name": "usb-camera-v2.5.0.fpk", "browser_download_url": "https://example.com/usb-camera-v2.5.0.fpk"},
                {"name": "usb-camera-v2.5.0.fpk.sha256", "browser_download_url": "https://example.com/sha256"},
            ],
        }
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.read.return_value = json.dumps(gh_payload).encode("utf-8")

        with mock.patch("update_checker.urllib.request.urlopen", return_value=fake_resp) as url_mock:
            first = checker.check(force=False)
            self.assertTrue(first["ok"])
            self.assertTrue(first["has_update"])
            self.assertEqual(first["latest_version"], "2.5.0")
            self.assertEqual(first["download_url"], "https://example.com/usb-camera-v2.5.0.fpk")
            self.assertEqual(first["source"], "github_release")
            self.assertFalse(first["cached"])

            second = checker.check(force=False)
            self.assertTrue(second["cached"])
            self.assertEqual(url_mock.call_count, 1)

            forced = checker.check(force=True)
            self.assertFalse(forced["cached"])
            self.assertEqual(url_mock.call_count, 2)

    def test_fallback_to_fnpack_json_and_offline_graceful(self):
        checker = update_checker.UpdateChecker(current_version="2.4.0")
        fnpack_payload = {
            "apps": {
                "usb-camera": {
                    "releases": {
                        "2.2.1": {"changelog": "old", "updated_at": "2026-12-10", "packages": {"all": {"download_url": "https://example.com/2.2.1.fpk"}}},
                        "2.4.2": {"changelog": "v2.4.2 bugfixes", "updated_at": "2026-12-15T12:00:00+08:00", "packages": {"all": {"download_url": "https://example.com/2.4.2.fpk"}}},
                    }
                }
            }
        }
        fnpack_resp = mock.MagicMock()
        fnpack_resp.__enter__.return_value = fnpack_resp
        fnpack_resp.read.return_value = json.dumps(fnpack_payload).encode("utf-8")
        err_403 = update_checker.urllib.error.HTTPError("https://api.github.com", 403, "rate limit", {}, None)

        with mock.patch("update_checker.urllib.request.urlopen", side_effect=[err_403, fnpack_resp]):
            res = checker.check(force=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["has_update"])
            self.assertEqual(res["latest_version"], "2.4.2")
            self.assertEqual(res["source"], "fnpack_json")
            self.assertEqual(res["download_url"], "https://example.com/2.4.2.fpk")
            self.assertEqual(res["error"], "")

        with mock.patch("update_checker.urllib.request.urlopen", side_effect=OSError("network unreachable")):
            offline = checker.check(force=True)
            self.assertTrue(offline["ok"])
            self.assertFalse(offline["has_update"])
            self.assertEqual(offline["latest_version"], "")
            self.assertIn("检查更新失败", offline["error"])

    def test_http_update_check_route_auth_and_response(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "auth_enabled": True,
                "auth_password_hash": auth_manager.hash_password("123456"),
                "auth_session_minutes": 10,
                "auth_version": 1,
            },
            allow_auth_keys=True,
        )
        with mock.patch.object(v4l2_probe, "scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        httpd = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        self.addCleanup(streams.shutdown)

        c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c1.request("GET", "/app/usb-camera/api/update/check")
        r1 = c1.getresponse()
        r1.read()
        c1.close()
        self.assertEqual(r1.status, 401)

        tok, _ = ctx.auth.issue_token(auth_version=1, session_minutes=10)
        sample_resp = {
            "ok": True,
            "current_version": srv_main.APP_VERSION,
            "latest_version": "2.4.1",
            "has_update": True,
            "release_url": "https://github.com/huijiangyuan/fnos-usb-camera/releases/tag/v2.4.1",
            "download_url": "https://example.com/v2.4.1.fpk",
            "changelog": "Fix",
            "published_at": "2026-12-20T00:00:00Z",
            "source": "github_release",
            "checked_at": 1797200000,
            "cached": False,
            "error": "",
        }
        with mock.patch.object(ctx.updater, "check", return_value=sample_resp) as chk_mock:
            c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c2.request("GET", "/app/usb-camera/api/update/check?force=1", headers={"X-Auth-Token": tok})
            r2 = c2.getresponse()
            body2 = json.loads(r2.read().decode("utf-8"))
            c2.close()
            self.assertEqual(r2.status, 200)
            self.assertTrue(body2["has_update"])
            self.assertEqual(body2["latest_version"], "2.4.1")
            chk_mock.assert_called_once_with(force=True)


class TestFeishuAppAndBot(unittest.TestCase):
    def test_pbbp2_frame_roundtrip(self):
        raw = feishu_app.encode_pbbp2_frame(
            seq_id=42,
            log_id=1001,
            service=334,
            method=1,
            headers=[("type", "event"), ("message_id", "msg_99"), ("sum", "1"), ("seq", "0")],
            payload_type="json",
            payload=b'{"hello":"world"}',
        )
        decoded = feishu_app.decode_pbbp2_frame(raw)
        self.assertEqual(decoded["seq_id"], 42)
        self.assertEqual(decoded["log_id"], 1001)
        self.assertEqual(decoded["service"], 334)
        self.assertEqual(decoded["method"], 1)
        self.assertEqual(decoded["headers"]["type"], "event")
        self.assertEqual(decoded["headers"]["message_id"], "msg_99")
        self.assertEqual(decoded["payload"], b'{"hello":"world"}')

    def test_feishu_app_upload_card_and_video(self):
        calls = []

        class _FakeResp:
            def __init__(self, body_dict):
                self._raw = json.dumps(body_dict).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=10, context=None):
            url = req.full_url
            calls.append(url)
            if "tenant_access_token" in url:
                return _FakeResp({"code": 0, "tenant_access_token": "tat_mock_123", "expire": 7200})
            if "/im/v1/images" in url:
                return _FakeResp({"code": 0, "data": {"image_key": "img_mock_key"}})
            if "/im/v1/files" in url:
                return _FakeResp({"code": 0, "data": {"file_key": "file_mock_key"}})
            if "/im/v1/messages" in url:
                return _FakeResp({"code": 0, "data": {"message_id": "om_mock_1"}})
            raise AssertionError(f"unexpected url: {url}")

        client = feishu_app.FeishuAppClient("cli_test_app", "sec_test_123")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client.send_alert_card(
                receive_id="oc_group_1",
                receive_id_type="chat_id",
                title="检测到人形活动",
                lines=["设备：门口摄像头"],
                jpeg_bytes=b"\xff\xd8FAKEJPEG\xff\xd9",
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["image_sent"])

            v_ok, v_msg = client.send_alert_video(
                receive_id="oc_group_1",
                receive_id_type="chat_id",
                filename="alert.mp4",
                mp4_bytes=b"\x00\x00\x00\x20ftypmp42",
                cover_jpeg=b"\xff\xd8COVER\xff\xd9",
            )
            self.assertTrue(v_ok, v_msg)

        self.assertTrue(any("/im/v1/images" in u for u in calls))
        self.assertTrue(any("/im/v1/files" in u for u in calls))
        self.assertTrue(any("/im/v1/messages" in u for u in calls))

    def test_feishu_bot_commands_and_whitelist(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "notify_feishu_app_id": "cli_test",
                "notify_feishu_app_secret": "sec_test",
                "notify_feishu_app_chat_id": "oc_home",
                "notify_feishu_bot_enabled": True,
                "notify_feishu_bot_allowed_ids": "ou_owner,oc_home",
            }
        )
        fake_streams = mock.MagicMock()
        fake_streams.get_cameras.return_value = {
            "cameras": [{"device": "/dev/video0", "name": "前门 USB"}],
            "count": 1,
        }
        fake_streams.capture_snapshot.return_value = {
            "bytes": b"\xff\xd8SNAP_TEST\xff\xd9",
            "meta": {"filename": "snap.jpg"},
        }
        fake_streams.status_summary.return_value = {"active_ffmpeg_count": 0, "sessions": []}
        fake_streams.apply_settings.side_effect = lambda patch: st.update_settings(patch)

        bot = feishu_app.FeishuBotRunner(storage=st, streams=fake_streams)
        fake_client = mock.MagicMock()
        fake_client.upload_image.return_value = (True, "img_snap_99", "")
        fake_client.reply_message.return_value = (True, "")

        def make_evt(event_id, open_id, chat_id, text):
            return json.dumps(
                {
                    "header": {"event_id": event_id, "event_type": "im.message.receive_v1"},
                    "event": {
                        "sender": {"sender_type": "user", "sender_id": {"open_id": open_id}},
                        "message": {
                            "message_id": f"om_{event_id}",
                            "chat_id": chat_id,
                            "chat_type": "group",
                            "message_type": "text",
                            "content": json.dumps({"text": f"@_user_1 {text}"}),
                        },
                    },
                }
            )

        # Unlisted sender blocked
        blocked = bot.handle_event_payload(make_evt("ev1", "ou_stranger", "oc_other", "/抓拍"), client=fake_client)
        self.assertFalse(blocked["handled"])
        self.assertEqual(blocked["reason"], "sender not in whitelist")

        # Allowed sender executes /抓拍
        snap_res = bot.handle_event_payload(make_evt("ev2", "ou_owner", "oc_home", "/抓拍"), client=fake_client)
        self.assertTrue(snap_res["handled"])
        fake_streams.capture_snapshot.assert_called_once()
        fake_client.upload_image.assert_called_once()
        fake_client.reply_message.assert_called_once()

        # Duplicate event_id ignored
        dup = bot.handle_event_payload(make_evt("ev2", "ou_owner", "oc_home", "/抓拍"), client=fake_client)
        self.assertFalse(dup["handled"])
        self.assertEqual(dup["reason"], "duplicate event")

        # /布防 ai updates settings
        arm_res = bot.handle_event_payload(make_evt("ev3", "ou_owner", "oc_home", "/布防 ai"), client=fake_client)
        self.assertTrue(arm_res["handled"])
        cur = st.get_settings()
        self.assertTrue(cur["motion_enabled"])
        self.assertTrue(cur["motion_background_armed"])
        self.assertTrue(cur["ai_enabled"])
        st.close()

    def test_feishu_bind_code_p2p_group_and_expiry(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch.object(stream_manager, "scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        self.addCleanup(streams.shutdown)

        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        gw_srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        gw_port = gw_srv.server_address[1]
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
        self.addCleanup(gw_srv.shutdown)
        self.addCleanup(gw_srv.server_close)

        def req_json(method, path, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
            hdrs = {}
            raw_body = None
            if body is not None:
                raw_body = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, f"/app/usb-camera{path}", body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)

        def make_evt(event_id, open_id, chat_id, chat_type, text):
            return json.dumps(
                {
                    "header": {"event_id": event_id, "event_type": "im.message.receive_v1"},
                    "event": {
                        "sender": {"sender_type": "user", "sender_id": {"open_id": open_id}},
                        "message": {
                            "message_id": f"om_{event_id}",
                            "chat_id": chat_id,
                            "chat_type": chat_type,
                            "message_type": "text",
                            "content": json.dumps({"text": text}),
                        },
                    },
                }
            )

        fake_client = mock.MagicMock()
        fake_client.reply_message.return_value = (True, "")
        bot = streams.feishu_bot

        # Mock WS thread start so HTTP /bind-code doesn't open real internet sockets in unit tests
        with mock.patch.object(bot, "sync", return_value=None):
            st_code, bind_resp = req_json(
                "POST",
                "/api/feishu/app/bind-code",
                {"app_id": "cli_test_bind", "app_secret": "sec_test_bind"},
            )
        self.assertEqual(st_code, 200)
        self.assertTrue(bind_resp["ok"])
        code1 = bind_resp["code"]
        sid1 = bind_resp["session_id"]

        # 1. Wrong code fails without writing target
        wrong = bot.handle_event_payload(make_evt("be1", "ou_alice", "oc_p2p_1", "p2p", "/绑定 000000"), client=fake_client)
        self.assertTrue(wrong["handled"])
        self.assertFalse(wrong["ok"])
        self.assertEqual(st.get_settings()["notify_feishu_app_chat_id"], "")

        # 2. Correct code in P2P auto-binds open_id + adds to whitelist
        ok_p2p = bot.handle_event_payload(make_evt("be2", "ou_alice", "oc_p2p_1", "p2p", f"/绑定 {code1}"), client=fake_client)
        self.assertTrue(ok_p2p["ok"])
        self.assertEqual(ok_p2p["receive_type"], "open_id")
        self.assertEqual(ok_p2p["receive_id"], "ou_alice")
        cur = st.get_settings()
        self.assertTrue(cur["notify_feishu_app_enabled"])
        self.assertEqual(cur["notify_feishu_app_receive_type"], "open_id")
        self.assertEqual(cur["notify_feishu_app_chat_id"], "ou_alice")
        self.assertIn("ou_alice", cur["notify_feishu_bot_allowed_ids"])

        # Polling bind-status reports bound result & single-use code cannot be reused
        st_poll, poll_resp = req_json("GET", "/api/feishu/app/bind-status")
        self.assertEqual(st_poll, 200)
        self.assertTrue(poll_resp["binding"]["bound"])
        self.assertEqual(poll_resp["binding"]["result"]["session_id"], sid1)
        reuse = bot.handle_event_payload(make_evt("be3", "ou_bob", "oc_p2p_2", "p2p", f"/绑定 {code1}"), client=fake_client)
        self.assertFalse(reuse["ok"])

        # Bound user can immediately run /帮助
        help_res = bot.handle_event_payload(make_evt("be4", "ou_alice", "oc_p2p_1", "p2p", "/帮助"), client=fake_client)
        self.assertTrue(help_res["handled"])

        # 3. Group @bot /bind switches target to chat_id and keeps existing whitelist
        info2 = bot.create_bind_code(ttl_sec=120)
        ok_grp = bot.handle_event_payload(
            make_evt("be5", "ou_bob", "oc_family_grp", "group", f"@_user_1 /bind {info2['code']}"),
            client=fake_client,
        )
        self.assertTrue(ok_grp["ok"])
        self.assertEqual(ok_grp["receive_type"], "chat_id")
        cur2 = st.get_settings()
        self.assertEqual(cur2["notify_feishu_app_receive_type"], "chat_id")
        self.assertEqual(cur2["notify_feishu_app_chat_id"], "oc_family_grp")
        self.assertIn("oc_family_grp", cur2["notify_feishu_bot_allowed_ids"])
        self.assertIn("ou_bob", cur2["notify_feishu_bot_allowed_ids"])
        self.assertIn("ou_alice", cur2["notify_feishu_bot_allowed_ids"])

    def test_feishu_interactive_menu_card_and_callback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "notify_feishu_app_id": "cli_menu",
                "notify_feishu_app_secret": "sec_menu",
                "notify_feishu_app_chat_id": "oc_home",
                "notify_feishu_bot_enabled": True,
                "notify_feishu_bot_allowed_ids": "ou_owner,oc_home",
            }
        )
        fake_streams = mock.MagicMock()
        fake_streams.get_cameras.return_value = {
            "cameras": [{"device": "/dev/video0", "name": "客厅 USB"}],
            "count": 1,
        }
        fake_streams.capture_snapshot.return_value = {
            "bytes": b"\xff\xd8MENU_SNAP\xff\xd9",
            "meta": {"filename": "menu_snap.jpg"},
        }
        fake_streams.status_summary.return_value = {"active_ffmpeg_count": 0, "idle_zero_cpu": True, "sessions": []}
        fake_streams.ai_manager.is_ready.return_value = True
        fake_streams.apply_settings.side_effect = lambda patch: st.update_settings(patch)

        bot = feishu_app.FeishuBotRunner(storage=st, streams=fake_streams)
        fake_client = mock.MagicMock()
        fake_client.upload_image.return_value = (True, "img_menu_snap", "")
        fake_client.reply_message.return_value = (True, "")
        fake_client.send_message.return_value = (True, "")

        # 1. /help returns Schema 2.0 interactive menu card with clickable callback buttons
        help_evt = json.dumps(
            {
                "header": {"event_id": "m1", "event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                    "message": {
                        "message_id": "om_m1",
                        "chat_id": "oc_home",
                        "chat_type": "group",
                        "message_type": "text",
                        "content": json.dumps({"text": "/help"}),
                    },
                },
            }
        )
        res_help = bot.handle_event_payload(help_evt, client=fake_client)
        self.assertTrue(res_help["handled"])
        menu_card = fake_client.reply_message.call_args[0][2]
        self.assertEqual(menu_card["schema"], "2.0")
        btn_cmds = []
        for el in menu_card["body"]["elements"]:
            if el.get("tag") == "column_set":
                for col in el["columns"]:
                    for item in col["elements"]:
                        if item.get("tag") == "button":
                            btn_cmds.append(item["behaviors"][0]["value"]["cmd"])
        self.assertIn("/抓拍", btn_cmds)
        self.assertIn("/status", btn_cmds)
        self.assertIn("/布防 ai", btn_cmds)
        self.assertIn("/撤防", btn_cmds)
        self.assertIn("/停录", btn_cmds)

        # 2. Unauthorized card callback blocked with warning toast
        def make_cb(event_id, open_id, chat_id, cmd_val):
            return json.dumps(
                {
                    "schema": "2.0",
                    "header": {"event_id": event_id, "event_type": "card.action.trigger"},
                    "event": {
                        "operator": {"open_id": open_id},
                        "action": {"value": {"cmd": cmd_val}, "tag": "button"},
                        "context": {"open_chat_id": chat_id, "open_message_id": "om_m1"},
                    },
                }
            )

        unauth_resp = bot.handle_card_callback(
            make_cb("cb1", "ou_stranger", "oc_other", "/抓拍"),
            client=fake_client,
            async_exec=False,
        )
        self.assertEqual(unauth_resp["toast"]["type"], "warning")
        fake_streams.capture_snapshot.assert_not_called()

        # 3. Authorized card callback executes /抓拍 and sends snapshot card
        ok_snap = bot.handle_card_callback(
            make_cb("cb2", "ou_owner", "oc_home", "/抓拍"),
            client=fake_client,
            async_exec=False,
        )
        self.assertEqual(ok_snap["toast"]["type"], "info")
        self.assertIn("抓拍", ok_snap["toast"]["content"])
        fake_streams.capture_snapshot.assert_called_once()
        fake_client.send_message.assert_called()

        # Duplicate callback event_id ignored
        dup_cb = bot.handle_card_callback(
            make_cb("cb2", "ou_owner", "oc_home", "/抓拍"),
            client=fake_client,
            async_exec=False,
        )
        self.assertIn("重复", dup_cb["toast"]["content"])
        self.assertEqual(fake_streams.capture_snapshot.call_count, 1)

        # 4. Card callback /布防 ai enables motion + AI
        ok_arm = bot.handle_card_callback(
            make_cb("cb3", "ou_owner", "oc_home", "/布防 ai"),
            client=fake_client,
            async_exec=False,
        )
        self.assertEqual(ok_arm["toast"]["type"], "info")
        cur = st.get_settings()
        self.assertTrue(cur["motion_enabled"])
        self.assertTrue(cur["motion_background_armed"])
        self.assertTrue(cur["ai_enabled"])
        st.close()


class TestAgentAccess(unittest.TestCase):
    def test_agent_token_lifecycle_and_scopes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mgr = agent_manager.AgentManager(data_var=tmp.name)

        ro_item, ro_secret = mgr.create_token("ReadOnly Bot", "readonly")
        arm_item, arm_secret = mgr.create_token("HomeAssistant", "arming")
        self.assertTrue(ro_secret.startswith("usbc_"))
        self.assertNotIn("token_hash", ro_item)

        # Only SHA-256 stored on disk
        disk_raw = (Path(tmp.name) / "agent_tokens.json").read_text(encoding="utf-8")
        self.assertNotIn(ro_secret, disk_raw)

        meta_ok, err = mgr.authenticate(ro_secret, required_scope="readonly")
        self.assertIsNotNone(meta_ok)
        self.assertEqual(err, "")
        self.assertEqual(meta_ok["call_count"], 1)

        meta_denied, err2 = mgr.authenticate(ro_secret, required_scope="arming")
        self.assertIsNone(meta_denied)
        self.assertIn("权限不足", err2)

        meta_arm, _ = mgr.authenticate(arm_secret, required_scope="arming")
        self.assertIsNotNone(meta_arm)

        self.assertTrue(mgr.revoke_token(ro_item["id"]))
        rev_meta, _ = mgr.authenticate(ro_secret, required_scope="readonly")
        self.assertIsNone(rev_meta)

    def test_http_agent_gateway_and_standalone_isolation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "auth_enabled": True,
                "auth_password_hash": auth_manager.hash_password("123456"),
                "auth_session_minutes": 10,
                "auth_version": 1,
            },
            allow_auth_keys=True,
        )
        fake_cams = {
            "cameras": [{"device": "/dev/video0", "name": "客厅摄像头"}],
            "count": 1,
            "errors": [],
            "fingerprint": "v0",
            "raw_nodes": ["/dev/video0"],
        }
        with mock.patch.object(stream_manager, "scan_cameras", return_value=fake_cams):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        gw_srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        gw_port = gw_srv.server_address[1]
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()

        agent_srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.AgentOnlyHTTPHandler, ctx)
        agent_port = agent_srv.server_address[1]
        threading.Thread(target=agent_srv.serve_forever, daemon=True).start()

        self.addCleanup(agent_srv.shutdown)
        self.addCleanup(agent_srv.server_close)
        self.addCleanup(gw_srv.shutdown)
        self.addCleanup(gw_srv.server_close)
        self.addCleanup(streams.shutdown)

        _, ro_tok = ctx.agent.create_token("Claude", "readonly")
        _, arm_tok = ctx.agent.create_token("HA", "arming")

        def req_json(port, method, path, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            hdrs = dict(headers or {})
            raw_body = None
            if body is not None:
                raw_body = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)

        # 1. Standalone port rejects Web/admin routes even with token
        st_404, _ = req_json(agent_port, "GET", "/api/status", headers={"Authorization": f"Bearer {arm_tok}"})
        self.assertEqual(st_404, 404)
        st_adm_404, _ = req_json(agent_port, "GET", "/api/agent/admin/status", headers={"Authorization": f"Bearer {arm_tok}"})
        self.assertEqual(st_adm_404, 404)

        # 2. Gateway /api/status still enforces Web PIN & rejects Agent Bearer token
        st_gw_401, _ = req_json(gw_port, "GET", "/app/usb-camera/api/status", headers={"Authorization": f"Bearer {arm_tok}"})
        self.assertEqual(st_gw_401, 401)

        # 3. Missing Bearer rejected with 401
        st_unauth, _ = req_json(agent_port, "GET", "/api/agent/cameras")
        self.assertEqual(st_unauth, 401)

        # 4. Readonly OpenAPI & cameras succeed on both standalone and gateway
        st_oa, oa = req_json(agent_port, "GET", "/api/agent/openapi.json", headers={"Authorization": f"Bearer {ro_tok}"})
        self.assertEqual(st_oa, 200)
        self.assertEqual(oa["openapi"], "3.0.3")

        st_cams, cams_body = req_json(
            gw_port, "GET", "/app/usb-camera/api/agent/cameras", headers={"Authorization": f"Bearer {ro_tok}"}
        )
        self.assertEqual(st_cams, 200)
        self.assertEqual(cams_body["count"], 1)

        # 5. Readonly cannot arm (403); arming can arm (200)
        st_forb, _ = req_json(
            agent_port,
            "POST",
            "/api/agent/arming",
            body={"motion_enabled": True},
            headers={"Authorization": f"Bearer {ro_tok}"},
        )
        self.assertEqual(st_forb, 403)

        st_arm, arm_body = req_json(
            agent_port,
            "POST",
            "/api/agent/arming",
            body={"motion_enabled": True, "motion_background_armed": True},
            headers={"Authorization": f"Bearer {arm_tok}"},
        )
        self.assertEqual(st_arm, 200)
        self.assertTrue(arm_body["ok"])
        self.assertTrue(st.get_settings()["motion_enabled"])

        # 6. MCP Streamable HTTP tools/list and capture_snapshot return image block
        with mock.patch.object(
            streams,
            "capture_snapshot",
            return_value={"bytes": b"\xff\xd8MCP_IMG\xff\xd9", "device": "/dev/video0", "meta": {"filename": "a.jpg"}},
        ):
            st_mcp, mcp_res = req_json(
                gw_port,
                "POST",
                "/app/usb-camera/mcp",
                body={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "capture_snapshot", "arguments": {}}},
                headers={"Authorization": f"Bearer {ro_tok}"},
            )
            self.assertEqual(st_mcp, 200)
            contents = mcp_res["result"]["content"]
            self.assertEqual(contents[0]["type"], "image")
            self.assertEqual(contents[0]["mimeType"], "image/jpeg")

    def test_list_network_interfaces_includes_tailscale_lan_and_filters_docker(self):
        fake_ip_out = "\n".join(
            [
                "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever",
                "3: wlp2s0    inet 192.168.31.123/24 brd 192.168.31.255 scope global wlp2s0",
                "5: enp1s0-ovs    inet 192.168.31.200/24 brd 192.168.31.255 scope global enp1s0-ovs",
                "12: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0",
                "14: br-dd965471c892    inet 172.22.0.1/16 brd 172.22.255.255 scope global br-dd965471c892",
                "15: veth9c871de@if43    inet 169.254.1.2/16 scope link veth9c871de",
                "16: tailscale0    inet 100.100.1.200/32 scope global tailscale0",
            ]
        )
        with mock.patch("subprocess.check_output", return_value=fake_ip_out):
            ifaces = agent_manager.list_network_interfaces()
        self.assertEqual(ifaces[0]["ip"], "0.0.0.0")
        self.assertEqual(ifaces[1]["ip"], "127.0.0.1")
        # Tailscale sorted ahead of LAN; Docker/container bridges excluded
        self.assertEqual(ifaces[2]["ifname"], "tailscale0")
        self.assertEqual(ifaces[2]["ip"], "100.100.1.200")
        self.assertEqual(ifaces[2]["kind"], "tailscale")
        kinds_by_if = {it["ifname"]: it["kind"] for it in ifaces}
        self.assertEqual(kinds_by_if["enp1s0-ovs"], "lan")
        self.assertEqual(kinds_by_if["wlp2s0"], "lan")
        self.assertNotIn("docker0", kinds_by_if)
        self.assertNotIn("br-dd965471c892", kinds_by_if)
        self.assertNotIn("veth9c871de", kinds_by_if)

    def test_agent_bind_allows_custom_ipv4_and_rejects_invalid(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        st.update_settings({"agent_api_enabled": True, "agent_api_bind": "100.100.1.200", "agent_api_port": 8556})
        self.assertEqual(st.get_settings()["agent_api_bind"], "100.100.1.200")
        st.update_settings({"agent_api_bind": "not-an-ip"})
        self.assertEqual(st.get_settings()["agent_api_bind"], "0.0.0.0")

        mgr = agent_manager.AgentManager(data_var=tmp.name)
        status = mgr.get_admin_status(st.get_settings())
        self.assertIsInstance(status.get("interfaces"), list)
        self.assertGreaterEqual(len(status["interfaces"]), 2)
        st.close()

    def test_preferred_profile_fallback_and_hardware_validation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        fake_scan_4k = {
            "cameras": [
                {
                    "id": "usb-4k-cam-0",
                    "device": "/dev/video0",
                    "name": "4K UVC Camera",
                    "raw_name": "4K UVC Camera",
                    "formats": [
                        {
                            "fourcc": "MJPG",
                            "ffmpeg_format": "mjpeg",
                            "resolutions": [
                                {"width": 3840, "height": 2160, "fps": [30]},
                                {"width": 1280, "height": 720, "fps": [30]},
                            ],
                        }
                    ],
                    "recommended": {"format": "mjpeg", "width": 1280, "height": 720, "fps": 30},
                }
            ],
            "count": 1,
            "errors": [],
            "fingerprint": "fp-4k",
            "raw_nodes": ["/dev/video0"],
        }
        st.update_settings(
            {
                "preferred_device": "/dev/video0",
                "preferred_format": "mjpeg",
                "preferred_width": 3840,
                "preferred_height": 2160,
                "preferred_fps": 30,
                "camera_profile_patch": {
                    "key": "usb-4k-cam-0",
                    "patch": {
                        "preferred_format": "mjpeg",
                        "preferred_width": 3840,
                        "preferred_height": 2160,
                        "preferred_fps": 30,
                    },
                },
            }
        )
        with mock.patch("stream_manager.scan_cameras", return_value=fake_scan_4k), mock.patch.object(
            stream_manager.FeishuBotRunner, "sync"
        ):
            mgr = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
            self.addCleanup(mgr.shutdown)
            sess = mgr.get_or_create_session("/dev/video0")
            self.assertEqual((sess.fmt, sess.width, sess.height, sess.fps), ("mjpeg", 3840, 2160, 30))

            # Cold capture_snapshot without explicit width/height also honors preferred 4K profile
            with mock.patch("stream_manager.subprocess.run") as m_run:
                m_run.return_value = mock.Mock(returncode=0, stdout=b"\xff\xd8\xff\xd9", stderr=b"")
                mgr.capture_snapshot("/dev/video0", save_to_nas=False)
                called_cmd = m_run.call_args[0][0]
                size_idx = called_cmd.index("-video_size")
                self.assertEqual(called_cmd[size_idx + 1], "3840x2160")

        # When hardware is replaced with a 720p-only camera on the same /dev/video0, fallback safely to 1280x720
        fake_scan_720p = {
            "cameras": [
                {
                    "id": "usb-720p-cam-0",
                    "device": "/dev/video0",
                    "name": "720p Camera",
                    "raw_name": "720p Camera",
                    "formats": [
                        {
                            "fourcc": "MJPG",
                            "ffmpeg_format": "mjpeg",
                            "resolutions": [{"width": 1280, "height": 720, "fps": [25]}],
                        }
                    ],
                    "recommended": {"format": "mjpeg", "width": 1280, "height": 720, "fps": 25},
                }
            ],
            "count": 1,
            "errors": [],
            "fingerprint": "fp-720p",
            "raw_nodes": ["/dev/video0"],
        }
        with mock.patch("stream_manager.scan_cameras", return_value=fake_scan_720p), mock.patch.object(
            stream_manager.FeishuBotRunner, "sync"
        ):
            mgr2 = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
            self.addCleanup(mgr2.shutdown)
            sess2 = mgr2.get_or_create_session("/dev/video0")
            self.assertEqual((sess2.fmt, sess2.width, sess2.height, sess2.fps), ("mjpeg", 1280, 720, 25))

    def test_switch_profile_validates_dimensions_and_restarts_pipeline(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        ai_mgr = mock.MagicMock()
        ai_mgr.is_ready.return_value = False
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="MockCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_mgr,
            fmt="mjpeg",
            width=1280,
            height=720,
            fps=30,
        )
        self.addCleanup(st.close)
        with self.assertRaises(ValueError):
            sess.switch_profile("mjpeg", 0, 720, 30)

        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.read1.return_value = b""
        fake_proc.stderr.readline.return_value = b""
        with mock.patch("stream_manager.os.path.exists", return_value=True), mock.patch(
            "stream_manager.subprocess.Popen", return_value=fake_proc
        ) as m_popen:
            ch = sess.add_viewer("v-test")
            self.addCleanup(lambda: sess.remove_viewer(ch.viewer_id))
            state = sess.switch_profile("mjpeg", 3840, 2160, 30)
            self.assertEqual((state["width"], state["height"], state["fps"]), (3840, 2160, 30))
            last_cmd = m_popen.call_args[0][0]
            size_idx = last_cmd.index("-video_size")
            self.assertEqual(last_cmd[size_idx + 1], "3840x2160")

    def test_merge_motion_and_ai_priority_both_orders_and_config(self):
        n = notifier.AlertNotifier()
        self.addCleanup(lambda: n.shutdown(wait=True))
        st = {
            "notify_enabled": True,
            "motion_enabled": True,
            "ai_enabled": True,
            "notify_events": ["ai_person", "ai_pet", "motion"],
            "notify_merge_window_sec": 5,
            "notify_cooldown_sec": 60,
            "notify_attach_image": False,
            "notify_attach_video": False,
            "notify_wecom_enabled": True,
            "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_MERGE_KEY",
        }
        sent_calls: list[tuple[str, list[str]]] = []

        def fake_wecom(url, title, lines, jpeg_bytes=None, timeout=10.0):
            sent_calls.append((title, lines))
            return {"channel": "wecom", "ok": True, "image_sent": False, "message": "ok"}

        with mock.patch.object(notifier, "send_wecom", side_effect=fake_wecom):
            # 1. Motion first (t=100.0), AI person 2.5s later (within default 5s window)
            # -> pending motion is cancelled, ONLY final AI alert is pushed immediately
            self.assertTrue(n.dispatch_event(st, "/dev/video0", "正门", "motion", "画面变化占比 4.2%", now=100.0))
            self.assertEqual(len(sent_calls), 0)
            # Repeated motion while pending is ignored
            self.assertFalse(n.dispatch_event(st, "/dev/video0", "正门", "motion", "画面变化占比 5.1%", now=101.0))
            self.assertTrue(
                n.dispatch_event(st, "/dev/video0", "正门", "ai_person", "识别目标: 人形（最高置信度 92%）", now=102.5)
            )
            # Subsequent motion within cooldown is suppressed
            self.assertFalse(n.dispatch_event(st, "/dev/video0", "正门", "motion", "画面变化占比 6.0%", now=103.0))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0], "监控告警 · AI 检测到人形")
            joined_1 = "\n".join(sent_calls[0][1])
            self.assertIn("人形（最高置信度 92%）", joined_1)
            self.assertNotIn("触发移动侦测", joined_1)

            # 2. AI pet first (t=200.0) -> dispatched IMMEDIATELY (no waiting for motion),
            # and motion 0.25s later is suppressed by cooldown
            sent_calls.clear()
            self.assertTrue(n.dispatch_event(st, "/dev/video0", "正门", "ai_pet", "识别目标: 宠物", now=200.0))
            self.assertFalse(n.dispatch_event(st, "/dev/video0", "正门", "motion", "画面变化占比 2.8%", now=200.25))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0], "监控告警 · AI 检测到宠物")

            # 3. Motion alone without AI follow-up flushes as fallback after merge window expires
            sent_calls.clear()
            self.assertTrue(n.dispatch_event(st, "/dev/video0", "正门", "motion", "仅窗帘摆动 1.5%", now=300.0, merge_window_sec=0.06))
            self.assertEqual(len(sent_calls), 0)
            time.sleep(0.15)
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0], "监控告警 · 触发移动侦测")

            # 4. Merge window = 0 disables waiting: motion dispatches immediately
            sent_calls.clear()
            st_nowait = {**st, "notify_merge_window_sec": 0}
            self.assertTrue(n.dispatch_event(st_nowait, "/dev/video0", "正门", "motion", "即时移动 3.1%", now=400.0))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0], "监控告警 · 触发移动侦测")

        # 5. Storage normalization for notify_merge_window_sec (default 5, clamp 0..15)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sm = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        self.assertEqual(sm.get_settings()["notify_merge_window_sec"], 5)
        self.assertEqual(sm.update_settings({"notify_merge_window_sec": 8})["notify_merge_window_sec"], 8)
        self.assertEqual(sm.update_settings({"notify_merge_window_sec": -3})["notify_merge_window_sec"], 0)
        self.assertEqual(sm.update_settings({"notify_merge_window_sec": 99})["notify_merge_window_sec"], 15)

    def test_multi_channel_first_success_stops_and_falls_back_on_error(self):
        n = notifier.AlertNotifier()
        self.addCleanup(lambda: n.shutdown(wait=True))
        base_st = {
            "notify_enabled": True,
            "motion_enabled": True,
            "ai_enabled": False,
            "notify_events": ["motion"],
            "notify_channel_mode": "first_success",
            "notify_cooldown_sec": 60,
            "notify_attach_image": False,
            "notify_attach_video": False,
            "notify_wecom_enabled": True,
            "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=TEST_WECOM",
            "notify_feishu_enabled": True,
            "notify_feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/TEST_FEISHU",
        }
        called: list[str] = []

        def wecom_ok(*_a, **_kw):
            called.append("wecom")
            return {"channel": "wecom", "ok": True, "image_sent": False, "message": "ok"}

        def wecom_fail(*_a, **_kw):
            called.append("wecom")
            return {"channel": "wecom", "ok": False, "image_sent": False, "message": "network error"}

        def feishu_ok(*_a, **_kw):
            called.append("feishu")
            return {"channel": "feishu", "ok": True, "image_sent": False, "message": "ok"}

        # 1. first_success: WeCom succeeds -> Feishu webhook skipped
        with mock.patch.object(notifier, "send_wecom", side_effect=wecom_ok), mock.patch.object(
            notifier, "send_feishu", side_effect=feishu_ok
        ):
            self.assertTrue(n.dispatch_event(base_st, "/dev/video0", "客厅", "motion", "变化 3%", now=100.0))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.assertEqual(called, ["wecom"])

        # 2. first_success: WeCom fails -> automatically falls back to Feishu webhook
        called.clear()
        with mock.patch.object(notifier, "send_wecom", side_effect=wecom_fail), mock.patch.object(
            notifier, "send_feishu", side_effect=feishu_ok
        ):
            self.assertTrue(n.dispatch_event(base_st, "/dev/video0", "客厅", "motion", "变化 3%", now=200.0))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.assertEqual(called, ["wecom", "feishu"])

        # 3. all mode: both channels receive the alert
        called.clear()
        all_st = {**base_st, "notify_channel_mode": "all"}
        with mock.patch.object(notifier, "send_wecom", side_effect=wecom_ok), mock.patch.object(
            notifier, "send_feishu", side_effect=feishu_ok
        ):
            self.assertTrue(n.dispatch_event(all_st, "/dev/video0", "客厅", "motion", "变化 3%", now=300.0))
            n._executor.shutdown(wait=True)
            n._executor = notifier.concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.assertEqual(called, ["wecom", "feishu"])

    def test_debug_logs_endpoint_auth_download_and_strict_redaction(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        diag_logger.clear_debug_events_for_test()

        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "auth_enabled": True,
                "auth_password_hash": auth_manager.hash_password("654321"),
                "auth_session_minutes": 60,
                "auth_version": 2,
                "notify_channel_mode": "first_success",
                "notify_wecom_enabled": True,
                "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=LEAK_WECOM_KEY_999",
                "notify_feishu_enabled": True,
                "notify_feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/LEAK_FEISHU_HOOK_888",
                "notify_feishu_secret": "LEAK_FEISHU_SIGN_777",
                "notify_feishu_app_id": "cli_leakappid123456",
                "notify_feishu_app_secret": "LEAK_APP_SECRET_666",
                "notify_feishu_app_chat_id": "oc_leakchatid987654",
                "notify_feishu_bot_allowed_ids": "ou_leakuserid555555",
                "rtsp_password": "LEAK_RTSP_PASS_444",
            },
            allow_auth_keys=True,
        )
        (p / "app.log").write_text(
            "\n".join(
                [
                    "2026-12-15 16:00:00 - Starting service",
                    "webhook https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=LEAK_WECOM_KEY_999 failed",
                    "Authorization: Bearer fnuc_leakagenttoken333",
                    "agent token usbc_leakagenttoken999 failed",
                    "rtsp://admin:LEAK_RTSP_PASS_444@192.168.31.200:8554/usbcam0",
                ]
            ),
            encoding="utf-8",
        )
        # Debug logging disabled by default -> regular events ignored until enabled
        diag_logger.set_debug_logging_enabled(False)
        self.assertEqual(diag_logger.log_debug_event("test", "ignored_when_off", echo_stdout=False), "")
        diag_logger.set_debug_logging_enabled(True)
        self.addCleanup(lambda: diag_logger.set_debug_logging_enabled(False))
        self.assertTrue(diag_logger.log_debug_event("test", "token=LEAK_QUERY_TOK_222 cli_leakappid123456", echo_stdout=False))

        ten_resolutions = [
            {"width": 3840, "height": 2160, "fps": [30]},
            {"width": 2560, "height": 1440, "fps": [30]},
            {"width": 1920, "height": 1080, "fps": [60, 30]},
            {"width": 1600, "height": 1200, "fps": [30]},
            {"width": 1280, "height": 960, "fps": [30]},
            {"width": 1280, "height": 720, "fps": [60, 30]},
            {"width": 1024, "height": 768, "fps": [30]},
            {"width": 800, "height": 600, "fps": [30]},
            {"width": 640, "height": 480, "fps": [30, 15]},
            {"width": 320, "height": 240, "fps": [15]},
        ]
        fake_ptz = {
            "supported": True,
            "can_reset": True,
            "pan_reset_cid": None,
            "tilt_reset_cid": None,
            "pan": {"cid": 10094856, "mode": "absolute", "min": -36000, "max": 36000, "step": 3600, "default": 0, "value": 7200},
            "tilt": {"cid": 10094857, "mode": "absolute", "min": -36000, "max": 36000, "step": 3600, "default": 0, "value": -3600},
            "zoom": {"cid": 10094861, "mode": "absolute", "min": 100, "max": 500, "step": 10, "default": 100, "value": 200},
        }
        fake_cams = {
            "cameras": [
                {
                    "id": "usb-0",
                    "device": "/dev/video0",
                    "name": "客厅摄像头",
                    "raw_name": "PTZ 4K UVC Camera",
                    "driver": "uvcvideo",
                    "bus_info": "usb-0000:00:14.0-4",
                    "is_usb": True,
                    "formats": [
                        {
                            "fourcc": "MJPG",
                            "ffmpeg_format": "mjpeg",
                            "description": "Motion-JPEG",
                            "resolutions": ten_resolutions,
                        }
                    ],
                    "recommended": {"format": "mjpeg", "width": 1280, "height": 720, "fps": 30},
                    "ptz": fake_ptz,
                }
            ],
            "count": 1,
            "errors": [],
            "fingerprint": "v0",
            "raw_nodes": ["/dev/video0", "/dev/video1"],
        }
        fake_node_diags = [
            {"device": "/dev/video0", "readable": True, "writable": True, "usb_vid_pid": "0bda:5830", "usb_speed_mbps": "480", "is_video_capture": True, "device_caps_hex": "0x04200001"},
            {"device": "/dev/video1", "readable": True, "writable": True, "usb_vid_pid": "0bda:5830", "usb_speed_mbps": "480", "is_video_capture": False, "device_caps_hex": "0x04a00000"},
        ]
        fake_alsa = [{"id": "hw:1,0", "card": 1, "device": 0, "label": "UVC Camera · USB Audio (hw:1,0)", "accessible": True}]
        with mock.patch.object(stream_manager, "scan_cameras", return_value=fake_cams), mock.patch.object(
            stream_manager.FeishuBotRunner, "sync"
        ):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg")
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        gw_srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        gw_port = gw_srv.server_address[1]
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
        self.addCleanup(gw_srv.shutdown)
        self.addCleanup(gw_srv.server_close)
        self.addCleanup(streams.shutdown)

        # 1. Locked without auth -> 401
        conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
        conn.request("GET", "/app/usb-camera/api/debug/logs?lines=100")
        resp_401 = conn.getresponse()
        resp_401.read()
        conn.close()
        self.assertEqual(resp_401.status, 401)

        # 2. Authorized JSON response -> 200, full hardware/PTZ/ALSA capabilities & strictly redacted
        auth_tok, _ = ctx.auth.issue_token(2, session_minutes=60)
        with (
            mock.patch("v4l2_probe.probe_v4l2_node_diagnostics", return_value=fake_node_diags),
            mock.patch("v4l2_probe.discover_alsa_capture_devices", return_value=fake_alsa),
            mock.patch("v4l2_probe.get_ptz_status", return_value=fake_ptz),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/debug/logs?lines=100", headers={"X-Auth-Token": auth_tok})
            resp_200 = conn.getresponse()
            data = json.loads(resp_200.read().decode("utf-8"))
            conn.close()
        self.assertEqual(resp_200.status, 200)
        self.assertTrue(data["ok"])
        report = data["report"]
        self.assertIn("fnOS USB Camera 诊断报告", report)
        self.assertIn("first_success", report)
        # Verify full 10th resolution (no [:8] truncation), FourCC, PTZ axes, USB speed, and ALSA mic
        self.assertIn("[MJPG -> mjpeg | Motion-JPEG] (共 10 档)", report)
        self.assertIn("320x240@[15]", report)
        self.assertIn("-36000", report)
        self.assertIn('"value": 7200', report)
        self.assertIn('"usb_speed_mbps": "480"', report)
        self.assertIn("hw:1,0", report)

        with mock.patch("agent_manager.control_ptz", return_value=fake_ptz) as m_ptz:
            ok_ptz, st_ptz, res_ptz = ctx.agent_executor.call_tool(
                "control_ptz",
                {"device": "/dev/video0", "action": "right", "steps": 2},
                {"id": "t1", "name": "HA", "scope": "arming"},
                protocol="rest",
            )
            self.assertTrue(ok_ptz)
            self.assertEqual(st_ptz, 200)
            m_ptz.assert_called_once_with("/dev/video0", "right", step_scale=2)
            self.assertTrue(res_ptz["supported"])
        for forbidden in (
            "LEAK_WECOM_KEY_999",
            "LEAK_FEISHU_HOOK_888",
            "LEAK_FEISHU_SIGN_777",
            "leakappid123456",
            "LEAK_APP_SECRET_666",
            "leakchatid987654",
            "leakuserid555555",
            "LEAK_RTSP_PASS_444",
            "fnuc_leakagenttoken333",
            "usbc_leakagenttoken999",
            "LEAK_QUERY_TOK_222",
            st.get_settings()["auth_password_hash"],
        ):
            self.assertNotIn(forbidden, report)

        # 3. Media ticket download=1 attachment response -> 200 text/plain
        ticket, _ = ctx.auth.issue_media_ticket(2, ttl_sec=30)
        conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
        conn.request("GET", f"/app/usb-camera/api/debug/logs?lines=100&download=1&ticket={ticket}")
        resp_dl = conn.getresponse()
        dl_text = resp_dl.read().decode("utf-8")
        cd_hdr = resp_dl.getheader("Content-Disposition") or ""
        conn.close()
        self.assertEqual(resp_dl.status, 200)
        self.assertIn("attachment; filename=", cd_hdr)
        self.assertNotIn("LEAK_WECOM_KEY_999", dl_text)

        # 4. Toggle debug_log_enabled via settings & DELETE /api/debug/logs clears ring and truncates app.log in place
        streams.apply_settings({"debug_log_enabled": True})
        self.assertTrue(diag_logger.is_debug_logging_enabled())
        diag_logger.log_debug_event("test", "before_clear_marker", echo_stdout=False)
        self.assertGreaterEqual(len(diag_logger.get_recent_debug_events()), 1)

        conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
        conn.request("DELETE", "/app/usb-camera/api/debug/logs", headers={"X-Auth-Token": auth_tok})
        resp_clr = conn.getresponse()
        clr_body = json.loads(resp_clr.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp_clr.status, 200)
        self.assertTrue(clr_body["ok"])
        self.assertGreaterEqual(clr_body["cleared_events"], 1)
        self.assertGreater(clr_body["cleared_bytes"], 0)
        self.assertEqual(diag_logger.get_recent_debug_events(), [])
        self.assertTrue((p / "app.log").exists())
        self.assertEqual((p / "app.log").stat().st_size, 0)

        streams.apply_settings({"debug_log_enabled": False})
        self.assertFalse(diag_logger.is_debug_logging_enabled())


class TestPrebufferAndUnifiedAudio(unittest.TestCase):
    def test_audio_device_pref_normalization_and_resolution(self) -> None:
        self.assertEqual(audio_manager.normalize_alsa_device_pref("auto"), "auto")
        self.assertEqual(audio_manager.normalize_alsa_device_pref("NONE"), "none")
        self.assertEqual(audio_manager.normalize_alsa_device_pref("hw:2,0"), "hw:2,0")
        self.assertEqual(audio_manager.normalize_alsa_device_pref("plughw:1,0"), "plughw:1,0")
        # Reject unsafe shell/argument injection strings
        self.assertEqual(audio_manager.normalize_alsa_device_pref("hw:1,0; rm -rf /"), "auto")
        self.assertEqual(audio_manager.normalize_alsa_device_pref("-i /etc/passwd"), "auto")

        fake_devs = [
            {"id": "hw:0,0", "accessible": False},
            {"id": "hw:1,0", "accessible": True},
        ]
        self.assertEqual(audio_manager.resolve_alsa_capture_device("auto", discovered=fake_devs), "hw:1,0")
        self.assertEqual(audio_manager.resolve_alsa_capture_device("none", discovered=fake_devs), "")
        self.assertEqual(audio_manager.resolve_alsa_capture_device("plughw:1,0", discovered=fake_devs), "plughw:1,0")
        # Nonexistent or inaccessible devices must be rejected (M3)
        self.assertEqual(audio_manager.resolve_alsa_capture_device("hw:2,1", discovered=fake_devs), "")
        self.assertEqual(audio_manager.resolve_alsa_capture_device("hw:0,0", discovered=fake_devs), "")
        # USB capture devices must take priority over onboard analog ports in auto mode
        mixed_devs = [
            {"id": "hw:0,0", "accessible": True, "is_usb": False},
            {"id": "hw:2,0", "accessible": True, "is_usb": True},
        ]
        self.assertEqual(audio_manager.resolve_alsa_capture_device("auto", discovered=mixed_devs), "hw:2,0")
        mgr = audio_manager.AudioManager(ffmpeg_bin="/usr/bin/ffmpeg")
        with mock.patch("audio_manager.discover_alsa_capture_devices", return_value=mixed_devs):
            st_mixed = mgr.get_status({})
            self.assertTrue(st_mixed["has_capture_device"])
            self.assertTrue(st_mixed["has_usb_capture_device"])
        with mock.patch("audio_manager.discover_alsa_capture_devices", return_value=[{"id": "hw:0,0", "accessible": True, "is_usb": False}]):
            st_onboard = mgr.get_status({})
            self.assertTrue(st_onboard["has_capture_device"])
            self.assertFalse(st_onboard["has_usb_capture_device"])
        with mock.patch("audio_manager.discover_alsa_capture_devices", return_value=[]):
            st_empty = mgr.get_status({})
            self.assertFalse(st_empty["has_capture_device"])
            self.assertFalse(st_empty["has_usb_capture_device"])

    def test_record_audio_settings_global_and_per_camera_profile(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")

        self.assertFalse(st.get_settings()["record_audio_enabled"])
        self.assertEqual(st.get_settings()["record_audio_device"], "auto")

        st.update_settings({"record_audio_enabled": True, "record_audio_device": "hw:1,0"})
        self.assertTrue(st.get_settings()["record_audio_enabled"])
        self.assertEqual(st.get_settings()["record_audio_device"], "hw:1,0")

        st.update_settings(
            {
                "camera_profile_patch": {
                    "key": "cam-living",
                    "patch": {"record_audio_enabled": False, "record_audio_device": "plughw:2,0"},
                }
            }
        )
        eff = storage.get_effective_camera_settings(st.get_settings(), camera_id="cam-living", device="/dev/video0")
        self.assertFalse(eff["record_audio_enabled"])
        self.assertEqual(eff["record_audio_device"], "plughw:2,0")

    def test_audio_manager_single_channel_fanout_plughw_fallback_and_idle_stop(self) -> None:
        chunk_bytes = audio_manager.AUDIO_CHUNK_BYTES
        sample_pcm = b"\x11\x22" * (chunk_bytes // 2)

        spawned_cmds: list[list[str]] = []
        stop_ev = threading.Event()

        class FakeProc:
            def __init__(self, emit_pcm: bool) -> None:
                self.pid = 4321
                self.returncode: int | None = None
                self.stderr = io.BytesIO(b"ALSA open error\n" if not emit_pcm else b"")
                r_fd, w_fd = os.pipe()
                self.stdout = os.fdopen(r_fd, "rb", buffering=0)
                self._w_fd = w_fd
                if emit_pcm:
                    def feed() -> None:
                        try:
                            for _ in range(4):
                                os.write(w_fd, sample_pcm)
                                time.sleep(0.01)
                            stop_ev.wait(timeout=2.0)
                        except OSError:
                            pass
                        finally:
                            try:
                                os.close(w_fd)
                            except OSError:
                                pass
                    threading.Thread(target=feed, daemon=True).start()
                else:
                    os.close(w_fd)
                    self.returncode = 1

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0 if self.returncode is None else self.returncode
                return self.returncode

            def terminate(self) -> None:
                stop_ev.set()
                self.returncode = 0

            def kill(self) -> None:
                stop_ev.set()
                self.returncode = -9

        def fake_popen(cmd, **_kwargs):
            spawned_cmds.append(list(cmd))
            # First attempt on raw hw:1,0 fails early -> must auto-fallback to plughw:1,0
            return FakeProc(emit_pcm=(len(spawned_cmds) >= 2))

        mgr = audio_manager.AudioManager(ffmpeg_bin="/usr/bin/ffmpeg")
        self.addCleanup(mgr.shutdown)
        fake_devs = [{"id": "hw:1,0", "accessible": True, "label": "USB Mic (hw:1,0)"}]

        with (
            mock.patch("audio_manager.discover_alsa_capture_devices", return_value=fake_devs),
            mock.patch("audio_manager.subprocess.Popen", side_effect=fake_popen),
        ):
            ch1 = mgr.get_or_create_channel("auto")
            ch2 = mgr.get_or_create_channel("hw:1,0")
            ch3 = mgr.get_or_create_channel("plughw:1,0")
            self.assertIsNotNone(ch1)
            self.assertIs(ch1, ch2, "Recorder and RTSP targeting same mic must share ONE AudioCaptureChannel")
            self.assertIs(ch1, ch3, "hw:1,0 and plughw:1,0 must map to the same physical AudioCaptureChannel (M3)")

            got_a: list[tuple[float, bytes]] = []
            got_b: list[bytes] = []
            assert ch1 is not None
            ch1.subscribe("rec1", callback=lambda ts, b: got_a.append((ts, b)))
            ch1.subscribe("rtsp1", callback=lambda _ts, b: got_b.append(b))

            deadline = time.time() + 2.5
            while time.time() < deadline and (len(got_a) < 4 or len(got_b) < 4):
                time.sleep(0.02)

            self.assertGreaterEqual(len(spawned_cmds), 2)
            self.assertIn("hw:1,0", spawned_cmds[0])
            self.assertIn("plughw:1,0", spawned_cmds[1])
            self.assertGreaterEqual(len(got_a), 4)
            self.assertGreaterEqual(len(got_b), 4)
            # Timestamps must be strictly monotonic even under pipe bursts (M2)
            ts_list = [ts for ts, _ in got_a]
            self.assertEqual(ts_list, sorted(ts_list))
            self.assertTrue(all(ts_list[i] < ts_list[i + 1] for i in range(len(ts_list) - 1)))
            self.assertGreaterEqual(len(ch1.get_prebuffer()), 4)

            ch1.unsubscribe("rec1")
            ch1.unsubscribe("rtsp1")
            stop_ev.set()
            mgr.shutdown()
            self.assertFalse(ch1.status_dict()["running"])

    def test_mp4_recorder_hw_encoder_early_crash_falls_back_to_libx264(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        spawned_cmds: list[list[str]] = []
        sw_written = bytearray()

        class BrokenStdin:
            def write(self, _data: bytes) -> int:
                raise BrokenPipeError("vaapi init failed")

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        class GoodStdin:
            def write(self, data: bytes) -> int:
                sw_written.extend(data)
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        hw_proc = mock.MagicMock()
        hw_proc.stdin = BrokenStdin()
        hw_proc.stderr = io.BytesIO(b"vaapi device failed\n")
        hw_proc.returncode = 1
        hw_proc.poll.return_value = 1

        sw_proc = mock.MagicMock()
        sw_proc.stdin = GoodStdin()
        sw_proc.stderr = io.BytesIO(b"")
        sw_proc.returncode = 0
        sw_proc.poll.return_value = 0

        def fake_popen(cmd, **_kwargs):
            spawned_cmds.append(list(cmd))
            return hw_proc if len(spawned_cmds) == 1 else sw_proc

        # Minimal valid JPEG SOF0 header for 320x240
        fake_jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\xf0\x01\x40\x01\x01\x11\x00\xff\xd9"
        self.assertEqual(recorder.parse_jpeg_size(fake_jpeg), (320, 240))

        with mock.patch("recorder.subprocess.Popen", side_effect=fake_popen):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="manual",
                loc=loc,
                storage=st,
                encoder_cfg={"encoder": "h264_vaapi", "device": "/dev/dri/renderD128"},
                width=320,
                height=240,
            )
            rec.push_frame(fake_jpeg, ts_mono=100.0)
            rec.push_frame(fake_jpeg, ts_mono=100.1)
            deadline = time.time() + 2.0
            while time.time() < deadline and rec.encoder != "libx264":
                time.sleep(0.02)
            rec.stop()

        self.assertEqual(len(spawned_cmds), 2)
        self.assertIn("h264_vaapi", spawned_cmds[0])
        self.assertIn("libx264", spawned_cmds[1])
        self.assertEqual(rec.encoder, "libx264")
        self.assertIn(b"matroska", bytes(sw_written))
        self.assertIn(fake_jpeg, bytes(sw_written))

    def test_mp4_recorder_real_ffmpeg_preserves_prebuffer_frames_and_audio_track(self) -> None:
        import math
        import shutil
        import struct
        import subprocess

        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not available in PATH")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        # Generate 45 real 320x180 JPEG frames (3s @ 15fps) via lavfi testsrc
        raw_mjpeg = subprocess.check_output(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x180:rate=15",
                "-t",
                "3",
                "-q:v",
                "5",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ]
        )
        frames: list[bytes] = []
        pos = 0
        while True:
            s = raw_mjpeg.find(b"\xff\xd8", pos)
            if s < 0:
                break
            e = raw_mjpeg.find(b"\xff\xd9", s + 2)
            if e < 0:
                break
            frames.append(raw_mjpeg[s : e + 2])
            pos = e + 2
        self.assertEqual(len(frames), 45)
        self.assertEqual(recorder.parse_jpeg_size(frames[0]), (320, 180))

        # 30 frames (2.0s) prebuffer burst + 15 frames (1.0s) live + aligned 3.0s sine PCM audio
        t_start = time.monotonic() - 2.0
        pre_video = [(t_start + i / 15.0, frames[i]) for i in range(30)]
        sr = audio_manager.AUDIO_SAMPLE_RATE
        pcm_chunks: list[tuple[float, bytes]] = []
        for ci in range(60):  # 60 * 50ms = 3.0s
            samples = [int(10000 * math.sin(2 * math.pi * 440 * (ci * 800 + k) / sr)) for k in range(800)]
            pcm_chunks.append((t_start + ci * 0.05, struct.pack("<800h", *samples)))

        rec = recorder.Mp4Recorder(
            ffmpeg_bin=ffmpeg_bin,
            device="/dev/video0",
            camera_name="TestCam",
            trigger="motion",
            loc=loc,
            storage=st,
            prebuffer_frames=pre_video,
            prebuffer_audio=pcm_chunks[:40],
            encoder_cfg={"encoder": "libx264", "device": ""},
            width=320,
            height=180,
            fps=15,
        )
        for i in range(30, 45):
            rec.push_frame(frames[i], ts_mono=t_start + i / 15.0)
        for ts_a, pcm in pcm_chunks[40:]:
            rec.push_audio(ts_a, pcm)
        entry = rec.stop()
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertGreaterEqual(entry["duration"], 2.0)

        probe = json.loads(
            subprocess.check_output(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_type,codec_name,nb_read_frames,duration:format=duration",
                    "-of",
                    "json",
                    str(rec.filepath),
                ]
            ).decode("utf-8")
        )
        streams_by_type = {s["codec_type"]: s for s in probe.get("streams", [])}
        self.assertIn("video", streams_by_type)
        self.assertIn("audio", streams_by_type)
        self.assertEqual(streams_by_type["video"]["codec_name"], "h264")
        self.assertEqual(int(streams_by_type["video"]["nb_read_frames"]), 45)
        self.assertGreaterEqual(float(streams_by_type["video"]["duration"]), 2.8)
        self.assertEqual(streams_by_type["audio"]["codec_name"], "aac")
        self.assertGreaterEqual(float(streams_by_type["audio"]["duration"]), 2.5)

    def test_rtsp_bridge_uses_internal_mkv_pipe_and_http_audio_stream_endpoint(self) -> None:
        cmd_av = rtsp_bridge.build_rtsp_ffmpeg_cmd(
            "/usr/bin/ffmpeg",
            {"encoder": "libx264", "device": ""},
            "rtsp://127.0.0.1:8554/usbcam0",
            has_audio=True,
        )
        self.assertIn("matroska", cmd_av)
        self.assertIn("-probesize", cmd_av)
        self.assertIn("-analyzeduration", cmd_av)
        self.assertIn("aac", cmd_av)
        self.assertNotIn("alsa", cmd_av)

        cmd_v = rtsp_bridge.build_rtsp_ffmpeg_cmd(
            "/usr/bin/ffmpeg",
            {"encoder": "libx264", "device": ""},
            "rtsp://127.0.0.1:8554/usbcam0",
            has_audio=False,
        )
        self.assertIn("image2pipe", cmd_v)
        self.assertNotIn("aac", cmd_v)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        auth = auth_manager.AuthManager(data_var=p)
        agent = agent_manager.AgentManager(data_var=p)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth,
            agent=agent,
            www_dir=p,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        # 1. No ALSA mic available -> 404
        with mock.patch("audio_manager.discover_alsa_capture_devices", return_value=[]):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "GET",
                "/app/usb-camera/api/audio/stream?device=auto",
                headers={"X-Internal-Bridge-Token": auth.bridge_token},
            )
            resp = conn.getresponse()
            _ = resp.read()
            conn.close()
            self.assertEqual(resp.status, 404)

        # 2. Active channel pushes PCM -> 200 raw s16le stream with expected headers
        fake_pcm = b"\x01\x02" * 800

        class FakeAudioChannel:
            device_id = "hw:1,0"

            def subscribe(self, sub_id: str, callback=None, queue_maxsize: int = 60):
                sub = audio_manager.AudioSubscriber(sub_id=sub_id, callback=callback, queue_maxsize=queue_maxsize)
                sub.push(time.monotonic(), fake_pcm)
                sub.close()
                return sub

            def unsubscribe(self, _sub_id: str) -> None:
                pass

        with mock.patch.object(streams.audio_manager, "get_or_create_channel", return_value=FakeAudioChannel()):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "GET",
                "/app/usb-camera/api/audio/stream?device=hw:1,0",
                headers={"X-Internal-Bridge-Token": auth.bridge_token},
            )
            resp = conn.getresponse()
            body = resp.read()
            fmt_hdr = resp.getheader("X-Audio-Format")
            rate_hdr = resp.getheader("X-Audio-Rate")
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(fmt_hdr, "s16le")
            self.assertEqual(rate_hdr, "16000")
            self.assertEqual(body, fake_pcm)

    def test_camera_session_prebuffer_tuples_and_audio_lease_lifecycle(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        st.update_settings({"motion_enabled": True, "record_audio_enabled": True, "record_audio_device": "hw:1,0"})
        ai_mgr = ai_detector.AiManager(data_var=Path(tmp.name))
        aud_mgr = mock.MagicMock(spec=audio_manager.AudioManager)
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Cam0",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=ai_mgr,
            audio_manager=aud_mgr,
        )

        # Prebuffer stores (ts_mono, jpeg) tuples and collect_alert_clip_frames unpacks bytes cleanly
        with sess._lock:
            sess._append_prebuffer_locked(b"\xff\xd8AAA\xff\xd9", 10.0)
            sess._append_prebuffer_locked(b"\xff\xd8BBB\xff\xd9", 10.1)
            sess._running = True
            sess._sync_audio_lease_locked()
        aud_mgr.acquire_lease.assert_called_once_with(sess._audio_lease_id, pref="hw:1,0")

        with mock.patch("stream_manager.time.sleep", return_value=None):
            with sess._lock:
                sess._running = False
            frames, est_fps = sess.collect_alert_clip_frames(total_sec=3)
        self.assertEqual(frames, [b"\xff\xd8AAA\xff\xd9", b"\xff\xd8BBB\xff\xd9"])
        self.assertGreaterEqual(est_fps, 5.0)

        # Disabling record_audio_enabled releases the audio lease
        sess.apply_settings({**st.get_settings(), "record_audio_enabled": False})
        aud_mgr.release_lease.assert_called_with(sess._audio_lease_id)

    def test_http_audio_stream_detects_disconnect_with_zero_pcm(self) -> None:
        """B2 regression: client disconnect must trigger unsubscribe even when ALSA yields 0 PCM."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        auth = auth_manager.AuthManager(data_var=p)
        agent = agent_manager.AgentManager(data_var=p)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth,
            agent=agent,
            www_dir=p,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        unsub_ev = threading.Event()

        class SilentAudioChannel:
            device_id = "hw:1,0"

            def subscribe(self, sub_id: str, callback=None, queue_maxsize: int = 60):
                return audio_manager.AudioSubscriber(sub_id=sub_id, callback=callback, queue_maxsize=queue_maxsize)

            def unsubscribe(self, _sub_id: str) -> None:
                unsub_ev.set()

        with mock.patch.object(streams.audio_manager, "get_or_create_channel", return_value=SilentAudioChannel()):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "GET",
                "/app/usb-camera/api/audio/stream?device=hw:1,0",
                headers={"X-Internal-Bridge-Token": auth.bridge_token},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            # Close both response fp and connection so TCP FIN is actually sent
            resp.close()
            conn.close()
            self.assertTrue(unsub_ev.wait(timeout=3.0), "Silent /api/audio/stream leaked subscriber after client disconnect")

    def test_mp4_recorder_silent_mic_keeps_streaming_without_blocking(self) -> None:
        """B1 regression: has_audio=True with 0 real PCM chunks must still produce a valid MP4 via silence keepalive."""
        import shutil
        import subprocess

        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not available in PATH")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        raw_mjpeg = subprocess.check_output(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x180:rate=15",
                "-t",
                "2",
                "-q:v",
                "6",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ]
        )
        frames: list[bytes] = []
        pos = 0
        while True:
            s = raw_mjpeg.find(b"\xff\xd8", pos)
            if s < 0:
                break
            e = raw_mjpeg.find(b"\xff\xd9", s + 2)
            if e < 0:
                break
            frames.append(raw_mjpeg[s : e + 2])
            pos = e + 2
        self.assertEqual(len(frames), 30)

        class SilentChannel:
            def subscribe(self, _sub_id: str, callback=None, queue_maxsize: int = 60):
                return audio_manager.AudioSubscriber(sub_id=_sub_id, callback=callback, queue_maxsize=queue_maxsize)

            def unsubscribe(self, _sub_id: str) -> None:
                pass

        t0 = time.monotonic()
        rec = recorder.Mp4Recorder(
            ffmpeg_bin=ffmpeg_bin,
            device="/dev/video0",
            camera_name="SilentMicCam",
            trigger="manual",
            loc=loc,
            storage=st,
            audio_channel=SilentChannel(),
            encoder_cfg={"encoder": "libx264", "device": ""},
            width=320,
            height=180,
            fps=15,
        )
        for i, f in enumerate(frames):
            rec.push_frame(f, ts_mono=t0 + i / 15.0)
        entry = rec.stop()
        self.assertIsNotNone(entry)
        probe = json.loads(
            subprocess.check_output(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_type,codec_name,nb_read_frames",
                    "-of",
                    "json",
                    str(rec.filepath),
                ]
            ).decode("utf-8")
        )
        by_type = {s["codec_type"]: s for s in probe.get("streams", [])}
        self.assertEqual(int(by_type["video"]["nb_read_frames"]), 30)
        self.assertEqual(by_type["audio"]["codec_name"], "aac")

    def test_mp4_recorder_hw_poll_exit_fallback_preserves_audio_prebuffer(self) -> None:
        """M1 regression: hw encoder exit detected via poll() even without BrokenPipe, keeping >80 mixed prebuffer packets."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        spawned_cmds: list[list[str]] = []
        sw_written = bytearray()

        class BufferedOkStdin:
            def __init__(self, sink: bytearray | None = None) -> None:
                self.sink = sink

            def write(self, data: bytes) -> int:
                if self.sink is not None:
                    self.sink.extend(data)
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        # Simulate VAAPI process exiting after 10 frames while pipe buffer still accepts writes
        hw_proc = mock.MagicMock()
        hw_proc.stdin = BufferedOkStdin()
        hw_proc.stderr = io.BytesIO(b"vaapi encode error\n")
        hw_proc.returncode = 1
        poll_calls = {"n": 0}

        def hw_poll():
            poll_calls["n"] += 1
            return None if poll_calls["n"] <= 10 else 1

        hw_proc.poll.side_effect = hw_poll

        sw_proc = mock.MagicMock()
        sw_proc.stdin = BufferedOkStdin(sw_written)
        sw_proc.stderr = io.BytesIO(b"")
        sw_proc.returncode = 0
        sw_proc.poll.return_value = 0

        def fake_popen(cmd, **_kwargs):
            spawned_cmds.append(list(cmd))
            return hw_proc if len(spawned_cmds) == 1 else sw_proc

        fake_jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\xf0\x01\x40\x01\x01\x11\x00\xff\xd9"
        # 15 video frames + 75 audio chunks = 90 packets (> old 80-packet cap)
        pre_v = [(100.0 + i * 0.1, fake_jpeg) for i in range(15)]
        pre_a = [(100.0 + i * 0.02, b"\x01\x02" * 800) for i in range(75)]

        with mock.patch("recorder.subprocess.Popen", side_effect=fake_popen):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="motion",
                loc=loc,
                storage=st,
                prebuffer_frames=pre_v,
                prebuffer_audio=pre_a,
                encoder_cfg={"encoder": "h264_vaapi", "device": "/dev/dri/renderD128"},
                width=320,
                height=240,
            )
            deadline = time.time() + 2.0
            while time.time() < deadline and rec.encoder != "libx264":
                time.sleep(0.02)
            rec.stop()

        self.assertEqual(len(spawned_cmds), 2)
        self.assertEqual(rec.encoder, "libx264")
        # All 15 prebuffer video frames must have been replayed to libx264 (not wiped at packet 80)
        self.assertGreaterEqual(bytes(sw_written).count(fake_jpeg), 15)

    def test_static_es_module_subdirectory_serving_and_traversal_block(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        www_dir = Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "www"
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=www_dir,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        for req_path in ("/app/usb-camera/app.js", "/app/usb-camera/js/core.js", "/app/usb-camera/js/settings.js"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", req_path)
            resp = conn.getresponse()
            body = resp.read()
            ctype = resp.getheader("Content-Type") or ""
            cc = resp.getheader("Cache-Control") or ""
            conn.close()
            self.assertEqual(resp.status, 200, f"Expected 200 for {req_path}")
            self.assertIn("application/javascript", ctype)
            self.assertIn("no-store", cc)
            self.assertGreater(len(body), 50)

        # Traversal outside www_dir must be rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/app/usb-camera/js/../../manifest")
        resp_bad = conn.getresponse()
        _ = resp_bad.read()
        conn.close()
        self.assertEqual(resp_bad.status, 403)


class TestP0Optimizations(unittest.TestCase):
    def test_h264_prebuffer_gop_alignment_and_sps_pps_prepend(self) -> None:
        buf = recorder.H264Prebuffer(max_bytes=512 * 1024, max_sec=4.0)
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1e"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84\x00" + b"\xaa" * 32
        p_frame = b"\x00\x00\x00\x01\x41\x9a\x00\x01" + b"\xbb" * 32
        end_marker = b"\x00\x00\x00\x01\x09\xf0"

        # Leading P-frame before first SPS/IDR must be ignored from GOP prebuffer
        buf.feed(p_frame + sps + pps + idr + p_frame, ts_mono=1.0)
        self.assertTrue(buf.has_keyframe())
        snap1 = buf.snapshot()
        self.assertTrue(snap1[0][1].startswith(sps))

        # Second GOP starting with bare IDR (no SPS/PPS) must have cached SPS+PPS prepended
        buf.feed(idr + p_frame + end_marker, ts_mono=6.0)
        snap2 = buf.snapshot()
        # First GOP (ts=1.0) exceeds max_sec=4.0 relative to ts=6.0 so must be evicted at GOP boundary
        self.assertTrue(all(ts >= 6.0 for ts, _ in snap2))
        self.assertTrue(snap2[0][1].startswith(sps + pps + idr))

    def test_mp4_recorder_h264_copy_and_segment_commands(self) -> None:
        seg_csv = Path("/tmp/test_seg.csv")
        seg_pat = "/tmp/SCH_20261221_143920_video0_%05d.mp4"
        cmd_copy, env_copy = recorder.Mp4Recorder.build_command(
            "/usr/bin/ffmpeg",
            "h264_copy",
            "",
            Path("/tmp/out.mp4"),
            has_audio=False,
            fps=25,
            video_mode="h264_copy",
            segment_sec=600,
            segment_list_path=seg_csv,
            segment_pattern=seg_pat,
        )
        self.assertIsNone(env_copy)
        self.assertIn("h264", cmd_copy)
        self.assertIn("copy", cmd_copy)
        self.assertIn("-an", cmd_copy)
        self.assertIn("segment", cmd_copy)
        self.assertIn("600", cmd_copy)
        self.assertIn("movflags=+frag_keyframe+empty_moov+default_base_moof", cmd_copy)
        self.assertIn(str(seg_csv), cmd_copy)
        self.assertIn(seg_pat, cmd_copy)

        cmd_copy_aud, _ = recorder.Mp4Recorder.build_command(
            "/usr/bin/ffmpeg",
            "h264_copy",
            "",
            Path("/tmp/out.mp4"),
            has_audio=True,
            fps=30,
            video_mode="h264_copy",
            audio_fd=7,
        )
        self.assertIn("pipe:7", cmd_copy_aud)
        self.assertIn("1:a:0", cmd_copy_aud)
        self.assertIn("aac", cmd_copy_aud)

    def test_mp4_recorder_segment_poll_registers_completed_and_skips_preexisting(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        old_file = Path(loc.path) / "SCH_20260101_000000_video0.mp4"
        old_file.write_bytes(b"old")

        reported: list[dict] = []

        class FakeProc:
            def __init__(self) -> None:
                self.pid = 999
                self.returncode = 0
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO()

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

        with mock.patch("recorder.subprocess.Popen", return_value=FakeProc()):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video0",
                camera_name="Cam",
                trigger="schedule",
                loc=loc,
                storage=st,
                segment_sec=300,
                on_segment_saved=lambda e: reported.append(e),
            )
            seg1 = Path(loc.path) / "SCH_20261221_120000_video0.mp4"
            seg2 = Path(loc.path) / "SCH_20261221_120500_video0.mp4"
            seg1.write_bytes(b"mp4-seg1-data")
            seg2.write_bytes(b"mp4-seg2-data")
            assert rec._segment_list_path is not None
            rec._segment_list_path.write_text(
                f"{seg1.name},0.0,300.0\n{seg2.name},300.0,450.5\n",
                encoding="utf-8",
            )
            last_entry = rec.stop()
            csv_path = rec._segment_list_path

        self.assertIsNotNone(last_entry)
        self.assertEqual(last_entry["filename"], seg2.name)
        self.assertEqual([e["filename"] for e in reported], [seg1.name])
        self.assertFalse(csv_path.exists())
        listed = st.reconcile_and_list_recordings()["items"]
        names = {it["filename"] for it in listed}
        self.assertIn(seg1.name, names)
        self.assertIn(seg2.name, names)

    def test_eco_frame_scaler_command_and_throttling(self) -> None:
        scaler = recorder.EcoFrameScaler("/usr/bin/ffmpeg", on_eco_frame=lambda _b: None, max_width=640, quality=10, sample_interval=0.125)
        cmd = scaler.build_command()
        self.assertIn("scale='min(640,iw)':-2", cmd)
        self.assertIn("10", cmd)
        self.assertTrue(scaler.submit_frame(b"\xff\xd8a\xff\xd9", now=10.0))
        self.assertFalse(scaler.submit_frame(b"\xff\xd8b\xff\xd9", now=10.05))
        self.assertTrue(scaler.submit_frame(b"\xff\xd8c\xff\xd9", now=10.15))

    def test_viewer_channel_mute_frames_and_idle_armed_prebuffer_5fps(self) -> None:
        ch = stream_manager.ViewerChannel("v1")
        ch.set_preview_opts(mute_frames=True)
        ch.push_frame(b"\xff\xd8x\xff\xd9")
        ch.push_event({"type": "motion", "data": {"triggered": True}})
        frame, evs, _seq = ch.wait_next(timeout=0.2, last_frame_seq=0)
        self.assertIsNone(frame)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["type"], "motion")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Cam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess._running = True
        sess._gen = 1
        fake_t = 100.0
        with mock.patch("stream_manager.time.time", side_effect=lambda: fake_t):
            # Armed with no active viewer -> sampled at 5fps (0.2s interval)
            for i in range(10):
                fake_t = 100.0 + i * 0.05  # 20fps input
                sess._on_frame(b"\xff\xd8frame\xff\xd9", gen=1)
            self.assertLessEqual(len(sess._prebuffer), 3)

            # With active MJPEG viewer -> full frame rate appended
            sess._viewers["active"] = stream_manager.ViewerChannel("active")
            before = len(sess._prebuffer)
            for i in range(10, 15):
                fake_t = 100.0 + i * 0.05
                sess._on_frame(b"\xff\xd8frame\xff\xd9", gen=1)
            self.assertEqual(len(sess._prebuffer) - before, 5)

    def test_camera_session_continuous_schedule_uses_native_segment_without_restart(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Cam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess.record_schedule_enabled = True
        sess.record_schedule_mode = "continuous"
        sess.record_segment_sec = 300
        fake_rec = mock.MagicMock()
        fake_rec.trigger = "schedule"
        fake_rec.is_segmented = True
        fake_rec.start_ts = 100.0
        sess._recorder = fake_rec
        with (
            mock.patch.object(sess, "is_record_schedule_active", return_value=True),
            mock.patch.object(sess, "_stop_recorder_async_locked") as stop_mock,
        ):
            sess._check_motion_clip_timers_locked(now=900.0)
        stop_mock.assert_not_called()

    def test_rtsp_local_proxy_endpoints_security_and_forwarding(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: dict[str, Any] = {}

        class FakeGo2RtcHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args) -> None:
                pass

            def do_GET(self) -> None:
                received["get_path"] = self.path
                received["get_auth"] = self.headers.get("Authorization")
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(b"fake-fmp4-stream")

            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length") or "0")
                received["post_path"] = self.path
                received["post_auth"] = self.headers.get("Authorization")
                received["offer"] = self.rfile.read(ln).decode("utf-8")
                ans = b"v=0\r\na=answer-ok\r\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/sdp")
                self.send_header("Content-Length", str(len(ans)))
                self.end_headers()
                self.wfile.write(ans)

        go2rtc_srv = HTTPServer(("127.0.0.1", 0), FakeGo2RtcHandler)
        go2rtc_port = go2rtc_srv.server_address[1]
        threading.Thread(target=go2rtc_srv.serve_forever, daemon=True).start()
        self.addCleanup(go2rtc_srv.server_close)
        self.addCleanup(go2rtc_srv.shutdown)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        st.update_settings(
            {
                "rtsp_enabled": True,
                "rtsp_api_port": go2rtc_port,
                "rtsp_auth_enabled": True,
                "rtsp_username": "camuser",
                "rtsp_password": "secret",
            }
        )
        cams = [{"device": "/dev/video0", "name": "TestCam", "id": "cam0", "formats": []}]
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": cams, "count": 1, "errors": [], "fingerprint": "x"}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "www",
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.object(streams.rtsp_manager, "get_local_proxy_info", return_value=(False, go2rtc_port)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/rtsp/mse?device=/dev/video0")
            resp = conn.getresponse()
            _ = resp.read()
            conn.close()
            self.assertEqual(resp.status, 503)

        with mock.patch.object(streams.rtsp_manager, "get_local_proxy_info", return_value=(True, go2rtc_port)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/rtsp/mse?device=/dev/video0")
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body, b"fake-fmp4-stream")
            self.assertEqual(received["get_path"], "/api/stream.mp4?src=usbcam0")
            self.assertTrue((received["get_auth"] or "").startswith("Basic "))

            # Unknown device must be rejected (prevents arbitrary src SSRF)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/rtsp/mse?device=other_stream")
            resp_404 = conn.getresponse()
            _ = resp_404.read()
            conn.close()
            self.assertEqual(resp_404.status, 404)

            offer_json = json.dumps({"sdp": "v=0\r\na=offer\r\n"}).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/app/usb-camera/api/rtsp/webrtc?device=/dev/video0",
                body=offer_json,
                headers={"Content-Type": "application/json"},
            )
            resp_rtc = conn.getresponse()
            rtc_data = json.loads(resp_rtc.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp_rtc.status, 200)
            self.assertTrue(rtc_data["ok"])
            self.assertIn("a=answer-ok", rtc_data["sdp"])
            self.assertEqual(received["post_path"], "/api/webrtc?src=usbcam0")

    def test_h264_copy_and_segment_end_to_end_with_ffmpeg(self) -> None:
        import shutil

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.skipTest("ffmpeg not available in local environment")
        raw_h264 = subprocess.check_output(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x120:rate=10",
                "-t",
                "2",
                "-c:v",
                "libx264",
                "-g",
                "10",
                "-bf",
                "0",
                "-pix_fmt",
                "yuv420p",
                "-f",
                "h264",
                "pipe:1",
            ],
            timeout=15,
        )
        self.assertGreater(len(raw_h264), 100)
        prebuf = recorder.H264Prebuffer()
        prebuf.feed(raw_h264, ts_mono=time.monotonic())
        self.assertTrue(prebuf.has_keyframe())

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        rec = recorder.Mp4Recorder(
            ffmpeg_bin=ffmpeg_bin,
            device="/dev/video0",
            camera_name="TestH264",
            trigger="schedule",
            loc=loc,
            storage=st,
            h264_prebuffer=prebuf.snapshot(),
            width=160,
            height=120,
            fps=10,
            video_mode="h264_copy",
            segment_sec=60,
        )
        rec.push_h264(raw_h264)
        entry = rec.stop()
        self.assertIsNotNone(entry)
        self.assertEqual(entry["encoder"], "h264_copy")
        self.assertGreater(entry["size_bytes"], 500)
        self.assertTrue((Path(loc.path) / entry["filename"]).exists())


class TestP1OpsAlertsAndForecast(unittest.TestCase):
    def test_ops_alert_events_normalization_and_edge_dedup(self) -> None:
        ev_list = notifier.normalize_notify_events(
            ["ai_person", "ops_camera_offline", "ops_storage_low", "ops_storage_readonly", "unknown"]
        )
        self.assertEqual(
            ev_list,
            ["ai_person", "ops_camera_offline", "ops_storage_low", "ops_storage_readonly"],
        )

        n = notifier.AlertNotifier()
        self.addCleanup(n.shutdown)
        st = {
            "notify_enabled": True,
            "notify_events": ["ops_camera_offline", "ops_storage_low"],
            "notify_wecom_enabled": True,
            "notify_wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test",
            "notify_cooldown_sec": 60,
        }
        with mock.patch.object(n, "_submit_delivery") as submit_mock:
            self.assertTrue(
                n.dispatch_ops_event(st, "cam0", "客厅", "ops_camera_offline", "重试 3 次失败", now=1000.0)
            )
            self.assertEqual(submit_mock.call_count, 1)
            kw = submit_mock.call_args.kwargs
            self.assertIsNone(kw["jpeg_bytes"])
            self.assertIsNone(kw["video_collector"])

            self.assertFalse(
                n.dispatch_ops_event(st, "cam0", "客厅", "ops_camera_offline", "重试 4 次失败", now=1200.0)
            )
            self.assertTrue(
                n.dispatch_ops_event(st, "storage:/rec", "录像盘", "ops_storage_low", "剩余 2GB", now=1205.0)
            )
            self.assertEqual(submit_mock.call_count, 2)

            self.assertFalse(
                n.dispatch_ops_event(st, "storage:/rec", "录像盘", "ops_storage_readonly", "EROFS", now=1210.0)
            )

            n.clear_ops_state("cam0", "ops_camera_offline")
            self.assertTrue(
                n.dispatch_ops_event(st, "cam0", "客厅", "ops_camera_offline", "再次掉线", now=1220.0)
            )
            self.assertEqual(submit_mock.call_count, 3)

            self.assertTrue(
                n.dispatch_ops_event(st, "cam0", "客厅", "ops_camera_offline", "仍离线", now=3100.0)
            )
            self.assertEqual(submit_mock.call_count, 4)

    def test_quota_stats_forecast_and_storage_health(self) -> None:
        import errno

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()

        qs0 = st.get_quota_stats(now=1_700_000_000.0)
        self.assertEqual(qs0["avg_daily_gb"], 0.0)
        self.assertIsNone(qs0["estimated_days_left"])
        self.assertTrue(qs0["record_writable"])

        now_ts = 1_700_000_000.0
        one_gb = 1024**3
        old_entry = {
            "id": f"{loc.id}:SCH_old.mp4",
            "kind": "video",
            "dir_id": loc.id,
            "dir_label": loc.label,
            "filename": "SCH_old.mp4",
            "device": "/dev/video0",
            "camera_name": "Cam",
            "trigger": "schedule",
            "tags": ["schedule"],
            "date": "2023-11-01",
            "start_ts": now_ts - 10 * 86400,
            "end_ts": now_ts - 10 * 86400 + 60,
            "duration": 60,
            "size_bytes": 10 * one_gb,
            "has_thumb": False,
        }
        r1 = {**old_entry, "id": f"{loc.id}:SCH_r1.mp4", "filename": "SCH_r1.mp4", "date": "2023-11-12", "start_ts": now_ts - 2 * 86400, "end_ts": now_ts - 2 * 86400 + 60, "size_bytes": 2 * one_gb}
        r2 = {**old_entry, "id": f"{loc.id}:SCH_r2.mp4", "filename": "SCH_r2.mp4", "date": "2023-11-14", "start_ts": now_ts - 3600, "end_ts": now_ts - 3540, "size_bytes": 2 * one_gb}
        st.add_recording_entry(old_entry)
        st.add_recording_entry(r1)
        st.add_recording_entry(r2)
        with (
            mock.patch.object(st, "_reconcile_videos_locked", return_value=[old_entry, r1, r2]),
            mock.patch("storage.shutil.disk_usage", return_value=mock.Mock(free=20 * one_gb)),
        ):
            st._index_dirty = True
            qs = st.get_quota_stats(now=now_ts)
        self.assertEqual(qs["recent_7d_gb"], 4.0)
        self.assertEqual(qs["avg_daily_gb"], 2.0)
        self.assertEqual(qs["estimated_days_left"], 10.0)

        with mock.patch("storage.shutil.disk_usage", return_value=mock.Mock(free=3 * one_gb)):
            health_low = st.check_storage_health(min_free_gb=5.0, probe_write=True)
        self.assertTrue(health_low["writable"])
        self.assertTrue(health_low["low_space"])
        self.assertEqual(health_low["free_gb"], 3.0)

        custom_rec = Path(tmp.name) / "custom_rec"
        custom_rec.mkdir()
        st.update_settings({"record_dir_id": "custom:records", "custom_record_path": str(custom_rec)})
        real_open = open

        def fake_open(path, *args, **kwargs):
            if ".ops_probe_" in str(path):
                raise OSError(errno.EROFS, "Read-only file system")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=fake_open):
            health_ro = st.check_storage_health(min_free_gb=5.0, probe_write=True)
        self.assertFalse(health_ro["writable"])
        self.assertIn("EROFS", health_ro["write_error"])
        self.assertEqual(health_ro["path"], str(custom_rec))

    def test_camera_session_offline_alert_after_repeated_reconnect_failures(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video99_missing",
            camera_name="OfflineCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess.motion_enabled = True
        sess.motion_background_armed = True
        sess._unexpected_disconnect = True
        sess._reconnect_attempts = 0
        sess._next_reconnect_ts = 0.0

        with mock.patch("stream_manager.os.path.exists", return_value=False):
            sess.try_reconnect(now=100.0)
            self.assertFalse(sess.consume_offline_alert()[0])
            sess.try_reconnect(now=200.0)
            self.assertFalse(sess.consume_offline_alert()[0])
            sess.try_reconnect(now=300.0)
            pending, attempts, _err = sess.consume_offline_alert()
            self.assertTrue(pending)
            self.assertEqual(attempts, 3)
            self.assertFalse(sess.consume_offline_alert()[0])

        sess._running = True
        sess._gen = 1
        sess._on_frame(b"\xff\xd8ok\xff\xd9", gen=1)
        self.assertEqual(sess._reconnect_attempts, 0)
        self.assertFalse(sess._offline_alert_pending)


class TestP1AiClassesAndTracker(unittest.TestCase):
    def test_ai_targets_custom_classes_and_tripwire_normalization(self) -> None:
        self.assertEqual(
            ai_detector.normalize_ai_targets(["person", "vehicle", "package", "custom", "invalid", "vehicle"]),
            ["person", "vehicle", "package", "custom"],
        )
        self.assertEqual(ai_detector.normalize_ai_targets([]), ["person"])

        cmap = ai_detector.parse_custom_classes("0:fire:火焰, 1:烟雾\n2:BAD-TAG!:快递\n-1:bad:skip\n1000:bad:skip")
        self.assertEqual(cmap["0"], ["fire", "火焰"])
        self.assertEqual(cmap["1"], ["custom", "烟雾"])
        self.assertEqual(cmap["2"], ["custom", "快递"])
        self.assertNotIn("-1", cmap)
        self.assertNotIn("1000", cmap)

        self.assertEqual(ai_detector.normalize_tripwire_line([[-0.2, 0.5], [1.4, 0.5]]), [[0.0, 0.5], [1.0, 0.5]])
        self.assertEqual(ai_detector.normalize_tripwire_line([[0.5, 0.5], [0.5, 0.5]]), [])
        self.assertEqual(ai_detector.normalize_tripwire_line([[0.1, 0.2]]), [])

    def test_object_tracker_dwell_time_and_tripwire_crossing(self) -> None:
        tr = ai_detector.ObjectTracker(iou_thresh=0.25, expire_sec=3.0)
        det0 = {"tag": "person", "label": "人形", "score": 0.9, "bbox": [0.4, 0.1, 0.6, 0.5]}

        # No rules -> immediate alert
        r0 = tr.update([det0], now=10.0, dwell_sec=0.0, tripwire_line=None)
        self.assertEqual(r0["alert_tags"], ["person"])

        # Dwell time rule: requires >= 3s continuous presence
        tr.reset()
        r1 = tr.update([det0], now=10.0, dwell_sec=3.0)
        self.assertEqual(r1["alert_tags"], [])
        self.assertEqual(r1["detections"][0]["dwell_sec"], 0.0)
        r2 = tr.update([det0], now=12.0, dwell_sec=3.0)
        self.assertEqual(r2["alert_tags"], [])
        self.assertEqual(r2["detections"][0]["dwell_sec"], 2.0)
        r3 = tr.update([det0], now=13.2, dwell_sec=3.0)
        self.assertEqual(r3["alert_tags"], ["person"])
        self.assertTrue(r3["detections"][0]["alert_qualified"])
        self.assertEqual(r3["detections"][0]["track_id"], r1["detections"][0]["track_id"])

        # Tripwire crossing: overlapping bbox moving across horizontal line y=0.5 triggers once
        tr.reset()
        line = [[0.0, 0.5], [1.0, 0.5]]
        t1 = tr.update([{"tag": "vehicle", "label": "汽车", "score": 0.85, "bbox": [0.2, 0.2, 0.5, 0.7]}], now=20.0, tripwire_line=line)
        self.assertEqual(t1["alert_tags"], [])
        t2 = tr.update([{"tag": "vehicle", "label": "汽车", "score": 0.88, "bbox": [0.2, 0.35, 0.5, 0.85]}], now=21.0, tripwire_line=line)
        self.assertEqual(t2["alert_tags"], ["vehicle"])
        self.assertEqual(t2["tripwire_hits"], 1)
        self.assertTrue(t2["detections"][0]["crossed_line"])
        # Subsequent frame on same side must not re-trigger tripwire
        t3 = tr.update([{"tag": "vehicle", "label": "汽车", "score": 0.88, "bbox": [0.2, 0.4, 0.5, 0.9]}], now=22.0, tripwire_line=line)
        self.assertEqual(t3["alert_tags"], [])

        # Stale track expires after expire_sec
        tr.update([], now=30.0)
        self.assertEqual(len(tr._tracks), 0)

    def test_ai_manager_detect_sends_custom_map_in_bin_header(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mgr = ai_detector.AiManager(data_var=Path(tmp.name))
        captured = bytearray()

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"ok": true, "detections": [], "tags": [], "ms": 1.0}\n')

            def poll(self) -> None:
                return None

        fake_proc = FakeProc()
        with mock.patch.object(mgr, "_ensure_worker_locked", return_value=fake_proc):
            orig_write = fake_proc.stdin.write

            def cap_write(data: bytes) -> int:
                captured.extend(data)
                return orig_write(data)

            fake_proc.stdin.write = cap_write  # type: ignore[method-assign]
            mgr.detect(b"\xff\xd8abc\xff\xd9", conf=0.5, targets=["custom"], custom_classes="0:fire:火焰")

        header = bytes(captured).split(b"\n", 1)[0].decode("ascii")
        parts = header.split(" ")
        self.assertEqual(len(parts), 5)
        self.assertEqual(parts[0], "BIN")
        decoded = json.loads(base64.b64decode(parts[4]).decode("utf-8"))
        self.assertEqual(decoded["0"], ["fire", "火焰"])

    def test_notifier_and_stream_session_extended_ai_tags_and_rules(self) -> None:
        self.assertEqual(
            notifier.normalize_notify_events(["ai_vehicle", "ai_package", "ai_custom"]),
            ["ai_vehicle", "ai_package", "ai_custom"],
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        mock_notif = mock.MagicMock()
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="GateCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: True),
            notifier=mock_notif,
        )
        sess._running = True
        sess._gen = 1
        sess.ai_enabled = True
        sess.ai_dwell_sec = 0
        sess.ai_tripwire_enabled = True
        sess.ai_tripwire_line = [[0.0, 0.5], [1.0, 0.5]]

        fake_rec = mock.MagicMock()
        with mock.patch.object(sess, "_create_recorder_locked", return_value=fake_rec) as rec_mock:
            # First frame above line -> no alert dispatch or recording yet
            res1 = {"detections": [{"tag": "vehicle", "label": "汽车", "score": 0.91, "bbox": [0.2, 0.2, 0.5, 0.7]}], "tags": ["vehicle"], "ms": 10}
            sess._on_ai_result(res1, gen=1, source_frame=b"\xff\xd8a\xff\xd9")
            mock_notif.dispatch_event.assert_not_called()
            rec_mock.assert_not_called()

            # Second frame crosses line -> dispatches ai_vehicle with tripwire note and starts recorder
            res2 = {"detections": [{"tag": "vehicle", "label": "汽车", "score": 0.92, "bbox": [0.2, 0.35, 0.5, 0.85]}], "tags": ["vehicle"], "ms": 10}
            sess._on_ai_result(res2, gen=1, source_frame=b"\xff\xd8b\xff\xd9")
            rec_mock.assert_called_once()
            fake_rec.add_ai_detections.assert_called_once()
        mock_notif.dispatch_event.assert_called_once()
        kw = mock_notif.dispatch_event.call_args.kwargs
        self.assertEqual(kw["event_kind"], "ai_vehicle")
        self.assertIn("触发越线", kw["detail"])


class TestP1ImageControlsAndPresets(unittest.TestCase):
    def test_image_controls_dependency_order_clamp_and_partial_error(self) -> None:
        fake_caps = {
            "supported": True,
            "controls": [
                {"key": "focus_absolute", "cid": v4l2_probe.V4L2_CID_FOCUS_ABSOLUTE, "label": "手动焦距", "kind": "int", "min": 0, "max": 255, "step": 1, "default": 50, "value": 50},
                {"key": "focus_auto", "cid": v4l2_probe.V4L2_CID_FOCUS_AUTO, "label": "自动对焦", "kind": "bool", "min": 0, "max": 1, "step": 1, "default": 1, "value": 1},
                {"key": "brightness", "cid": v4l2_probe.V4L2_CID_BRIGHTNESS, "label": "亮度", "kind": "int", "min": 0, "max": 100, "step": 1, "default": 50, "value": 50},
                {"key": "gain", "cid": v4l2_probe.V4L2_CID_GAIN, "label": "增益", "kind": "int", "min": 0, "max": 10, "step": 1, "default": 2, "value": 2},
            ],
        }
        writes: list[tuple[int, int]] = []

        def fake_set(_fd: int, cid: int, val: int) -> None:
            if cid == v4l2_probe.V4L2_CID_GAIN:
                raise OSError(13, "Permission denied")
            writes.append((cid, val))

        with (
            mock.patch("v4l2_probe.os.path.exists", return_value=True),
            mock.patch("v4l2_probe.os.open", return_value=99),
            mock.patch("v4l2_probe.os.close"),
            mock.patch("v4l2_probe.probe_image_controls", return_value=fake_caps),
            mock.patch("v4l2_probe._set_ctrl", side_effect=fake_set),
        ):
            # Pass focus_absolute BEFORE focus_auto intentionally to assert auto switch writes first
            res = v4l2_probe.apply_image_controls(
                "/dev/video0",
                {"focus_absolute": 999, "focus_auto": 0, "brightness": -5, "gain": 8, "unknown_key": 1},
            )
        self.assertEqual([c for c, _v in writes], [v4l2_probe.V4L2_CID_BRIGHTNESS, v4l2_probe.V4L2_CID_FOCUS_AUTO, v4l2_probe.V4L2_CID_FOCUS_ABSOLUTE])
        self.assertEqual(res["applied"]["focus_auto"], 0)
        self.assertEqual(res["applied"]["focus_absolute"], 255)
        self.assertEqual(res["applied"]["brightness"], 0)
        self.assertIn("gain", res["errors"])
        self.assertNotIn("unknown_key", res["applied"])

    def test_image_presets_normalization_and_daytime_window(self) -> None:
        presets = storage.normalize_image_presets(
            {
                "day": {"brightness": 60, "focus_auto": 1, "bad_key": 9},
                "night": {"brightness": 35, "focus_auto": 0, "focus_absolute": 20},
                "unknown": {"brightness": 10},
            }
        )
        self.assertEqual(presets["day"], {"brightness": 60, "focus_auto": 1})
        self.assertEqual(presets["night"], {"brightness": 35, "focus_auto": 0, "focus_absolute": 20})
        self.assertNotIn("unknown", presets)

        self.assertTrue(storage.is_image_daytime("07:00", "19:00", now_dt=dt.datetime(2026, 12, 21, 12, 0)))
        self.assertFalse(storage.is_image_daytime("07:00", "19:00", now_dt=dt.datetime(2026, 12, 21, 22, 0)))
        # Wrap-around window (e.g. night-shift)
        self.assertTrue(storage.is_image_daytime("20:00", "06:00", now_dt=dt.datetime(2026, 12, 21, 23, 0)))
        self.assertFalse(storage.is_image_daytime("20:00", "06:00", now_dt=dt.datetime(2026, 12, 21, 12, 0)))

    def test_camera_session_auto_image_preset_switches_once_per_period(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="Cam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess.image_auto_enabled = True
        sess.image_day_start = "07:00"
        sess.image_night_start = "19:00"
        sess.image_presets = {"day": {"focus_auto": 1}, "night": {"focus_auto": 0, "focus_absolute": 30}}

        with (
            mock.patch("stream_manager.os.path.exists", return_value=True),
            mock.patch("stream_manager.apply_image_controls", return_value={"applied": {"focus_auto": 1}}) as apply_mock,
        ):
            self.assertEqual(sess.sync_image_preset(now_dt=dt.datetime(2026, 12, 21, 10, 0)), "day")
            self.assertIsNone(sess.sync_image_preset(now_dt=dt.datetime(2026, 12, 21, 11, 0)))
            self.assertEqual(apply_mock.call_count, 1)
            self.assertEqual(sess.sync_image_preset(now_dt=dt.datetime(2026, 12, 21, 21, 0)), "night")
            self.assertEqual(apply_mock.call_count, 2)
            self.assertEqual(apply_mock.call_args_list[1][0][1], {"focus_auto": 0, "focus_absolute": 30})

    def test_camera_controls_http_endpoints(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        cams = [{"device": "/dev/video0", "name": "TestCam", "id": "cam0", "formats": []}]
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": cams, "count": 1, "errors": [], "fingerprint": "x"}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "www",
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        fake_ctrls = {"supported": True, "controls": [{"key": "brightness", "label": "亮度", "kind": "int", "min": 0, "max": 100, "step": 1, "default": 50, "value": 55}]}
        with (
            mock.patch.object(srv_main, "get_image_controls", return_value=fake_ctrls),
            mock.patch.object(srv_main, "apply_image_controls", return_value={**fake_ctrls, "applied": {"brightness": 40}, "errors": {}}) as apply_mock,
            mock.patch.object(streams.feishu_bot, "sync"),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/camera/controls?device=/dev/video0")
            r_get = conn.getresponse()
            d_get = json.loads(r_get.read().decode("utf-8"))
            conn.close()
            self.assertEqual(r_get.status, 200)
            self.assertTrue(d_get["supported"])

            payload = json.dumps({"device": "/dev/video0", "action": "save_preset", "preset": "night", "values": {"brightness": 40}}).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/app/usb-camera/api/camera/controls", body=payload, headers={"Content-Type": "application/json"})
            r_post = conn.getresponse()
            d_post = json.loads(r_post.read().decode("utf-8"))
            conn.close()
            self.assertEqual(r_post.status, 200)
            self.assertEqual(d_post["image_presets"]["night"], {"brightness": 40})
            apply_mock.assert_called_once()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/app/usb-camera/api/camera/controls?device=/dev/video99")
            r_bad = conn.getresponse()
            _ = r_bad.read()
            conn.close()
            self.assertEqual(r_bad.status, 400)


class TestAuditRegressions(unittest.TestCase):
    def test_segmented_stop_deferred_callbacks_no_deadlock(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        mgr_lock = threading.RLock()
        saved_events: list[str] = []
        done_evt = threading.Event()

        def on_saved(entry: dict[str, Any]) -> None:
            with mgr_lock:
                saved_events.append(entry["filename"])
                if len(saved_events) >= 2:
                    done_evt.set()

        sess = stream_manager.CameraSession(
            device="/dev/video1",
            camera_name="SegCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
            on_recording_saved=on_saved,
        )
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.wait.return_value = 0
        fake_proc.returncode = 0
        fake_proc.stdin = io.BytesIO()
        fake_proc.stderr = io.BytesIO()
        with mock.patch.object(recorder.Mp4Recorder, "_spawn_ffmpeg", return_value=fake_proc):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video1",
                camera_name="SegCam",
                trigger="schedule",
                loc=loc,
                storage=st,
                video_mode="h264_copy",
                segment_sec=60,
                on_segment_saved=sess._on_segment_saved,
            )
        rec.start_ts = dt.datetime(2026, 12, 21, 10, 0, 0).timestamp()
        rec._segment_stem = ""
        seg1 = Path(loc.path) / "SCH_20261221_100000_video1.mp4"
        seg2 = Path(loc.path) / "SCH_20261221_100100_video1.mp4"
        seg1.write_bytes(b"mp4-seg-1")
        seg2.write_bytes(b"mp4-seg-2")
        os.utime(seg1, (rec.start_ts + 60, rec.start_ts + 60))
        os.utime(seg2, (rec.start_ts + 120, rec.start_ts + 120))
        sess._recorder = rec

        # Hold mgr_lock while stopping under sess._lock — must NOT deadlock
        with mgr_lock:
            with sess._lock:
                sess._stop_recorder_locked()
        self.assertTrue(done_evt.wait(timeout=3.0), f"callbacks missed: {saved_events}")
        self.assertEqual(sorted(saved_events), ["SCH_20261221_100000_video1.mp4", "SCH_20261221_100100_video1.mp4"])

    def test_segmented_active_filenames_and_regex_isolation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        base_ts = dt.datetime(2026, 12, 21, 10, 0, 0).timestamp()
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.wait.return_value = 0
        fake_proc.returncode = 0
        fake_proc.stdin = io.BytesIO()
        fake_proc.stderr = io.BytesIO()
        with mock.patch.object(recorder.Mp4Recorder, "_spawn_ffmpeg", return_value=fake_proc):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg",
                device="/dev/video1",
                camera_name="Cam1",
                trigger="schedule",
                loc=loc,
                storage=st,
                video_mode="h264_copy",
                segment_sec=60,
            )
        rec.start_ts = base_ts
        seg1 = Path(loc.path) / "SCH_20261221_100005_video1.mp4"
        seg2 = Path(loc.path) / "SCH_20261221_100105_video1.mp4"
        other = Path(loc.path) / "SCH_20261221_100050_video10.mp4"
        older = Path(loc.path) / "SCH_20261221_090000_video1.mp4"
        rec._segment_stem = ""
        for f, mtime in ((seg1, base_ts + 65), (seg2, base_ts + 125), (other, base_ts + 80), (older, base_ts - 1800)):
            f.write_bytes(b"x" * 2048)
            os.utime(f, (mtime, mtime))

        active = rec.active_filenames()
        self.assertIn(seg1.name, active)
        self.assertIn(seg2.name, active)
        self.assertNotIn(other.name, active)
        self.assertNotIn(older.name, active)

        entries = rec._poll_segments(include_all=True, emit_callbacks=False)
        by_name = {e["filename"]: e for e in entries}
        self.assertIn(seg1.name, by_name)
        self.assertIn(seg2.name, by_name)
        self.assertNotIn(other.name, by_name)
        self.assertNotIn(older.name, by_name)
        # Parsed start_ts from filename rather than session start_ts
        self.assertAlmostEqual(by_name[seg2.name]["start_ts"], base_ts + 65.0, delta=1.0)
        self.assertAlmostEqual(by_name[seg2.name]["duration"], 60.0, delta=1.0)

        # Quota cleanup must keep active segments untouched
        st.add_recording_entry(by_name[seg2.name])
        st.update_settings({"quota_enabled": True, "quota_max_days": 0, "quota_max_gb": 0})
        st.enforce_quota(active_filenames=active, force=True)
        self.assertTrue(seg2.exists())

    def test_eco_frame_scaler_crash_triggers_fallback_and_lock_free_stop(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="EcoCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        ch = sess.add_viewer("v1", eco=True)
        sess._running = True
        sess._gen = 1
        fake_scaler = mock.MagicMock()
        fake_scaler.is_alive = False
        fake_scaler.frames_out = 5
        fake_scaler.started_at = time.monotonic() - 10.0
        sess._eco_scaler = fake_scaler

        sess._on_frame(b"\xff\xd8FULL\xff\xd9", gen=1)
        self.assertIsNone(sess._eco_scaler)
        item = ch.frames.get(timeout=0.5)
        self.assertEqual(item, b"\xff\xd8FULL\xff\xd9")

        # Verify EcoFrameScaler.is_alive turns False after reader exits
        sc = recorder.EcoFrameScaler(ffmpeg_bin="/usr/bin/ffmpeg", on_eco_frame=lambda _f: None)
        sc._proc = mock.MagicMock()
        sc._proc.poll.return_value = 0
        sc._proc.stdout = io.BytesIO(b"")
        sc._reader_loop()
        self.assertFalse(sc.is_alive)

    def test_ops_camera_offline_not_cleared_by_popen_only_real_frame(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        sess = stream_manager.CameraSession(
            device="/dev/video0",
            camera_name="FlakyCam",
            ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st,
            encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess.motion_enabled = True
        sess.motion_background_armed = True
        sess._running = True
        sess._gen = 1
        sess._reconnect_attempts = 2
        fake_proc = mock.MagicMock()
        fake_proc.stdout = io.BytesIO(b"")
        fake_proc.poll.return_value = 1
        sess._read_mjpeg_loop(fake_proc, gen=1)
        alert, attempts, _err = sess.consume_offline_alert()
        self.assertTrue(alert)
        self.assertEqual(attempts, 3)

        # Simulated Popen restart without a frame does not set recovered flag
        sess._next_reconnect_ts = 0.0
        with (
            mock.patch("stream_manager.os.path.exists", return_value=True),
            mock.patch.object(sess, "_start_pipeline_locked", side_effect=lambda: setattr(sess, "_running", True)),
        ):
            self.assertTrue(sess.try_reconnect(now=time.time()))
        self.assertFalse(sess.consume_offline_recovered())

        # Real frame clears offline state and emits recovery once
        sess._on_frame(b"\xff\xd8OK\xff\xd9", gen=sess._gen)
        self.assertTrue(sess.consume_offline_recovered())
        self.assertFalse(sess.consume_offline_recovered())

    def test_h264_prebuffer_snapshot_with_tail_preserves_incomplete_nal(self) -> None:
        pb = recorder.H264Prebuffer()
        pb.feed(b"\x00\x00\x00\x01\x25tail_only", ts_mono=1.0)
        self.assertEqual(pb.snapshot_with_tail(), [])

        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        pps = b"\x00\x00\x00\x01\x68\xce\x38\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84"
        tail = b"\x00\x00\x00\x01\x41\x9a\x22"
        pb.clear()
        pb.feed(sps + pps + idr + tail, ts_mono=2.0)
        snap = pb.snapshot_with_tail()
        joined = b"".join(chunk for _ts, chunk in snap)
        self.assertTrue(joined.endswith(tail))
        self.assertIn(sps, joined)

    def test_ai_worker_bin_drains_bytes_on_malformed_custom_map(self) -> None:
        import importlib.util
        import types

        fake_ort = types.ModuleType("onnxruntime")
        fake_ort.SessionOptions = mock.MagicMock
        fake_inp = types.SimpleNamespace(name="input")
        fake_sess = mock.MagicMock()
        fake_sess.get_inputs.return_value = [fake_inp]
        fake_ort.InferenceSession = mock.MagicMock(return_value=fake_sess)
        fake_np = types.ModuleType("numpy")
        fake_pil = types.ModuleType("PIL")
        fake_pil_img = types.ModuleType("PIL.Image")
        fake_pil.Image = fake_pil_img
        seen_payloads: list[bytes] = []

        worker_path = Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "server" / "ai_worker.py"
        spec = importlib.util.spec_from_file_location("ai_worker_test_mod", worker_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort, "numpy": fake_np, "PIL": fake_pil, "PIL.Image": fake_pil_img}):
            spec.loader.exec_module(mod)

        bad_payload = b"BADJPG1234"
        good_payload = b"GOODJPG5678"
        raw_in = (
            f"BIN {len(bad_payload)} 0.45 person !!!not_base64!!!\n".encode("ascii")
            + bad_payload
            + f"BIN {len(good_payload)} 0.45 person\n".encode("ascii")
            + good_payload
            + b'{"cmd":"quit"}\n'
        )
        fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(raw_in))
        out_buf = io.BytesIO()
        fake_stdout = types.SimpleNamespace(buffer=out_buf)

        def fake_run(_sess, _inp, jpeg_bytes, _conf, _targets, custom_map=None, **_kwargs):
            seen_payloads.append(jpeg_bytes)
            return {"ok": True, "detections": [], "tags": [], "ms": 1}

        with (
            mock.patch.object(mod, "run_detect", side_effect=fake_run),
            mock.patch.object(mod.sys, "argv", ["ai_worker.py", "--model", "dummy.onnx"]),
            mock.patch.object(mod.sys, "stdin", fake_stdin),
            mock.patch.object(mod.sys, "stdout", fake_stdout),
        ):
            mod.main()

        lines = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertTrue(lines[0]["ready"])
        self.assertFalse(lines[1]["ok"])
        self.assertTrue(lines[2]["ok"])
        self.assertEqual(seen_payloads, [good_payload])

    def test_go2rtc_proxy_http_exception_returns_502_and_mse_nosniff(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=p,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        bad_conn = mock.MagicMock()
        bad_conn.getresponse.side_effect = http.client.BadStatusLine("broken")
        ok_resp = mock.MagicMock()
        ok_resp.status = 200
        ok_resp.getheader.return_value = "video/mp4"
        ok_resp.read.side_effect = [b"ftypmp42", b""]
        ok_conn = mock.MagicMock()
        ok_conn.getresponse.return_value = ok_resp

        real_http_conn = http.client.HTTPConnection

        def _fake_conn_factory(host, p_num=None, *args, **kwargs):
            if p_num == 1984:
                return current_mock[0]
            return real_http_conn(host, p_num, *args, **kwargs)

        current_mock = [bad_conn]
        with mock.patch.object(
            srv_main.CameraHTTPHandler,
            "_resolve_go2rtc_proxy_target",
            return_value=(1984, "cam0", {}),
        ):
            with mock.patch.object(srv_main.http.client, "HTTPConnection", side_effect=_fake_conn_factory):
                c1 = real_http_conn("127.0.0.1", port, timeout=5)
                c1.request("GET", "/app/usb-camera/api/rtsp/mse?device=/dev/video0")
                r1 = c1.getresponse()
                b1 = r1.read()
                c1.close()
                self.assertEqual(r1.status, 502)
                self.assertIn(b"go2rtc", b1)

                c2 = real_http_conn("127.0.0.1", port, timeout=5)
                c2.request("POST", "/app/usb-camera/api/rtsp/webrtc?device=/dev/video0", body=b"v=0\r\n", headers={"Content-Type": "application/sdp"})
                r2 = c2.getresponse()
                _ = r2.read()
                c2.close()
                self.assertEqual(r2.status, 502)

                current_mock[0] = ok_conn
                c3 = real_http_conn("127.0.0.1", port, timeout=5)
                c3.request("GET", "/app/usb-camera/api/rtsp/mse?device=/dev/video0")
                r3 = c3.getresponse()
                data3 = r3.read()
                nosniff = r3.getheader("X-Content-Type-Options")
                c3.close()
                self.assertEqual(r3.status, 200)
                self.assertEqual(data3, b"ftypmp42")
                self.assertEqual(nosniff, "nosniff")

    def test_ai_detector_storage_and_v4l2_edge_guards(self) -> None:
        self.assertEqual(ai_detector.parse_custom_classes("5:fire:A:B"), {"5": ["fire", "A:B"]})
        self.assertEqual(ai_detector.normalize_tripwire_line([[float("nan"), 0.1], [0.9, 0.1]]), [])
        self.assertEqual(ai_detector.normalize_tripwire_line([[float("inf"), 0.1], [0.9, 0.1]]), [])

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        st.update_settings({"ops_alert_min_free_gb": float("nan")})
        self.assertEqual(st.get_settings()["ops_alert_min_free_gb"], 5.0)
        st.update_settings({"ops_alert_min_free_gb": float("inf")})
        self.assertEqual(st.get_settings()["ops_alert_min_free_gb"], 5.0)

        fake_caps = {
            "supported": True,
            "controls": [
                {"key": "exposure_auto", "cid": v4l2_probe.V4L2_CID_EXPOSURE_AUTO, "label": "曝光", "kind": "menu", "min": 1, "max": 3, "step": 1, "default": 3, "value": 1},
                {"key": "exposure_absolute", "cid": v4l2_probe.V4L2_CID_EXPOSURE_ABSOLUTE, "label": "曝光值", "kind": "int", "min": 1, "max": 100, "step": 1, "default": 50, "value": 20},
                {"key": "auto_white_balance", "cid": v4l2_probe.V4L2_CID_AUTO_WHITE_BALANCE, "label": "白平衡", "kind": "bool", "min": 0, "max": 1, "step": 1, "default": 1, "value": 0},
                {"key": "white_balance_temperature", "cid": v4l2_probe.V4L2_CID_WHITE_BALANCE_TEMPERATURE, "label": "色温", "kind": "int", "min": 2800, "max": 6500, "step": 1, "default": 4600, "value": 3200},
                {"key": "focus_auto", "cid": v4l2_probe.V4L2_CID_FOCUS_AUTO, "label": "自动对焦", "kind": "bool", "min": 0, "max": 1, "step": 1, "default": 1, "value": 0},
                {"key": "focus_absolute", "cid": v4l2_probe.V4L2_CID_FOCUS_ABSOLUTE, "label": "焦距", "kind": "int", "min": 0, "max": 255, "step": 1, "default": 40, "value": 10},
            ],
        }
        writes: list[int] = []
        with (
            mock.patch("v4l2_probe.os.path.exists", return_value=True),
            mock.patch("v4l2_probe.os.open", return_value=99),
            mock.patch("v4l2_probe.os.close"),
            mock.patch("v4l2_probe.probe_image_controls", return_value=fake_caps),
            mock.patch("v4l2_probe._set_ctrl", side_effect=lambda _fd, cid, _val: writes.append(cid)),
        ):
            res = v4l2_probe.apply_image_controls("/dev/video0", reset_defaults=True)
        self.assertEqual(
            writes,
            [v4l2_probe.V4L2_CID_EXPOSURE_AUTO, v4l2_probe.V4L2_CID_AUTO_WHITE_BALANCE, v4l2_probe.V4L2_CID_FOCUS_AUTO],
        )
        self.assertEqual(res["errors"], {})

    def test_indexed_segment_prevents_overwrite_with_real_ffmpeg(self) -> None:
        import shutil
        ff = shutil.which("ffmpeg")
        if not ff:
            self.skipTest("ffmpeg not available")
        ffprobe = ff.replace("ffmpeg", "ffprobe")
        h264_raw = subprocess.run(
            [
                ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "testsrc=size=320x240:rate=15", "-t", "3.0",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
                "-bsf:v", "dump_extra=freq=keyframe", "-f", "h264", "pipe:1",
            ],
            capture_output=True, check=True,
        ).stdout
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        rec = recorder.Mp4Recorder(
            ffmpeg_bin=ff, device="/dev/video1", camera_name="TestSeg", trigger="schedule",
            loc=loc, storage=st, video_mode="h264_copy", segment_sec=1, fps=15,
        )
        for off in range(0, len(h264_raw), 16384):
            rec.push_h264(h264_raw[off : off + 16384], ts_mono=time.monotonic())
        last = rec.stop(emit_callbacks=False)
        deferred = rec.drain_deferred_segments()
        files = sorted(p.name for p in Path(loc.path).glob("*.mp4"))
        self.assertEqual(len(files), 3, f"expected 3 distinct segments, got {files}")
        self.assertIsNotNone(last)
        self.assertEqual(len(deferred) + 1, 3)
        for fn in files:
            self.assertIsNotNone(storage.VIDEO_META_RE.match(fn))
            fpath = Path(loc.path) / fn
            meta = st._infer_recording_meta(loc, fpath, fpath.stat())
            self.assertEqual(meta["device"], "/dev/video1")
            pr = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(fpath)],
                capture_output=True, text=True, check=True,
            )
            self.assertGreater(float(pr.stdout.strip()), 0.5)

    def test_video_meta_non_greedy_quota_tiebreak_and_reconnect_retry(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        base_ts = dt.datetime(2026, 12, 21, 10, 0, 0).timestamp()
        seg0 = Path(loc.path) / "SCH_20261221_100000_video1_00000.mp4"
        seg5 = Path(loc.path) / "SCH_20261221_100000_video1_00005.mp4"
        rec_dup = Path(loc.path) / "REC_20261221_100000_video1_1.mp4"
        cap_dup = Path(loc.path) / "CAP_20261221_100000_video1_1.jpg"
        for f, mtime in ((seg0, base_ts + 300), (seg5, base_ts + 3600), (rec_dup, base_ts + 20), (cap_dup, base_ts + 5)):
            f.write_bytes(b"data" * 256)
            os.utime(f, (mtime, mtime))

        m0 = st._infer_recording_meta(loc, seg0, seg0.stat())
        m5 = st._infer_recording_meta(loc, seg5, seg5.stat())
        mr = st._infer_recording_meta(loc, rec_dup, rec_dup.stat())
        mc = st._infer_capture_meta(loc, cap_dup, cap_dup.stat())
        self.assertEqual(m0["device"], "/dev/video1")
        self.assertEqual(m5["device"], "/dev/video1")
        self.assertEqual(mr["device"], "/dev/video1")
        self.assertEqual(mc["device"], "/dev/video1")
        # Continuation segment _00005 does not inflate duration to 3600s
        self.assertLessEqual(m5["duration"], 305.0)
        self.assertGreater(m5["start_ts"], m0["start_ts"])

        # Quota stats refreshes free_gb when record_dir changes even immediately after reconcile
        alt_dir = p / "alt_records"
        alt_dir.mkdir(parents=True, exist_ok=True)
        calls: list[str] = []
        real_du = storage.shutil.disk_usage
        def spy_du(path):
            calls.append(str(path))
            return real_du(path)
        with mock.patch.object(storage.shutil, "disk_usage", side_effect=spy_du):
            st.get_quota_stats()
            calls.clear()
            st.update_settings({"record_dir_id": "custom:records", "custom_record_path": str(alt_dir)})
            st.get_quota_stats()
        self.assertTrue(any(str(alt_dir) in c for c in calls), f"expected disk_usage refresh on alt_dir, got {calls}")

        # _segment_stem isolates same-session indexed segments
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.wait.return_value = 0
        fake_proc.returncode = 0
        fake_proc.stdin = io.BytesIO()
        fake_proc.stderr = io.BytesIO()
        with mock.patch.object(recorder.Mp4Recorder, "_spawn_ffmpeg", return_value=fake_proc):
            rec = recorder.Mp4Recorder(
                ffmpeg_bin="/usr/bin/ffmpeg", device="/dev/video1", camera_name="Cam1",
                trigger="schedule", loc=loc, storage=st, video_mode="h264_copy", segment_sec=60,
            )
        rec.start_ts = base_ts
        rec._segment_stem = "SCH_20261221_100000_video1"
        rec._preexisting_files = set()
        other_stem = Path(loc.path) / "SCH_20261221_100001_video1_00000.mp4"
        other_stem.write_bytes(b"z" * 1024)
        os.utime(other_stem, (base_ts + 30, base_ts + 30))
        polled = {e["filename"]: e for e in rec._poll_segments(include_all=True, emit_callbacks=False)}
        self.assertIn(seg0.name, polled)
        self.assertIn(seg5.name, polled)
        self.assertNotIn(other_stem.name, polled)
        # Fallback chained end_ts prevents seg5 from sharing session start_ts
        self.assertAlmostEqual(polled[seg5.name]["start_ts"], base_ts + 300.0, delta=1.0)

        # try_reconnect keeps retrying when _start_pipeline_locked fails even if device node exists
        sess = stream_manager.CameraSession(
            device="/dev/video0", camera_name="RetryCam", ffmpeg_bin="/usr/bin/ffmpeg",
            storage=st, encoder_resolver=lambda: {"encoder": "libx264", "device": ""},
            ai_manager=mock.MagicMock(is_ready=lambda: False),
        )
        sess.motion_enabled = True
        sess.motion_background_armed = True
        sess._unexpected_disconnect = True
        sess._next_reconnect_ts = 0.0
        with (
            mock.patch("stream_manager.os.path.exists", return_value=True),
            mock.patch.object(sess, "_start_pipeline_locked", return_value=None),
        ):
            self.assertFalse(sess.try_reconnect(now=100.0))
            self.assertTrue(sess._unexpected_disconnect)
            self.assertEqual(sess._reconnect_attempts, 1)
            self.assertFalse(sess.try_reconnect(now=200.0))
            self.assertFalse(sess.try_reconnect(now=300.0))
        alert, attempts, _ = sess.consume_offline_alert()
        self.assertTrue(alert)
        self.assertEqual(attempts, 3)

        # reset_defaults writes dependent absolute control when paired auto default is manual (exposure_auto=1)
        manual_caps = {
            "supported": True,
            "controls": [
                {"key": "exposure_auto", "cid": v4l2_probe.V4L2_CID_EXPOSURE_AUTO, "label": "曝光", "kind": "menu", "min": 1, "max": 3, "step": 1, "default": 1, "value": 3},
                {"key": "exposure_absolute", "cid": v4l2_probe.V4L2_CID_EXPOSURE_ABSOLUTE, "label": "曝光值", "kind": "int", "min": 1, "max": 100, "step": 1, "default": 50, "value": 10},
            ],
        }
        writes: list[tuple[int, int]] = []
        with (
            mock.patch("v4l2_probe.os.path.exists", return_value=True),
            mock.patch("v4l2_probe.os.open", return_value=99),
            mock.patch("v4l2_probe.os.close"),
            mock.patch("v4l2_probe.probe_image_controls", return_value=manual_caps),
            mock.patch("v4l2_probe._set_ctrl", side_effect=lambda _fd, cid, val: writes.append((cid, val))),
        ):
            v4l2_probe.apply_image_controls("/dev/video0", reset_defaults=True)
        self.assertEqual(
            writes,
            [(v4l2_probe.V4L2_CID_EXPOSURE_AUTO, 1), (v4l2_probe.V4L2_CID_EXPOSURE_ABSOLUTE, 50)],
        )

    def test_probe_image_controls_filters_degenerate_and_readonly(self) -> None:
        import types

        def fake_query(_fd: int, cid: int):
            if cid == v4l2_probe.V4L2_CID_BRIGHTNESS:
                return types.SimpleNamespace(minimum=0, maximum=0, step=6, default_value=2, flags=0x1000)
            if cid == v4l2_probe.V4L2_CID_SATURATION:
                return types.SimpleNamespace(minimum=0, maximum=0, step=0, default_value=0, flags=0x1000)
            if cid == v4l2_probe.V4L2_CID_CONTRAST:
                return types.SimpleNamespace(minimum=0, maximum=100, step=1, default_value=50, flags=v4l2_probe.V4L2_CTRL_FLAG_READ_ONLY)
            if cid == v4l2_probe.V4L2_CID_AUTO_WHITE_BALANCE:
                return types.SimpleNamespace(minimum=0, maximum=1, step=1, default_value=0, flags=0)
            return None

        with (
            mock.patch("v4l2_probe._query_ctrl", side_effect=fake_query),
            mock.patch("v4l2_probe._get_ctrl", return_value=0),
        ):
            res = v4l2_probe.probe_image_controls(99)
        self.assertTrue(res["supported"])
        self.assertEqual([c["key"] for c in res["controls"]], ["auto_white_balance"])

    def test_inspect_storage_path_and_http_route(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        target = p / "old_cam"
        target.mkdir()
        (target / "REC_20261221_100000_video0.mp4").write_bytes(b"v" * 1024)
        (target / "REC_20261221_100100_video0.mp4").write_bytes(b"")  # 0-byte ignored
        (target / "REC_20261221_100000_video0.jpg").write_bytes(b"t" * 100)  # video thumb ignored
        (target / ".hidden.jpg").write_bytes(b"h" * 50)  # dotfile ignored
        (target / "CAP_20261221_100200_video0.jpg").write_bytes(b"c" * 256)

        info = storage.inspect_storage_path(str(target))
        self.assertTrue(info["ok"])
        self.assertTrue(info["exists"])
        self.assertEqual(info["video_count"], 1)
        self.assertEqual(info["capture_count"], 1)
        self.assertEqual(info["total_bytes"], 1280)

        missing = storage.inspect_storage_path(str(p / "not_created_yet"))
        self.assertTrue(missing["ok"])
        self.assertFalse(missing["exists"])
        self.assertEqual(missing["video_count"], 0)
        self.assertEqual(missing["capture_count"], 0)
        self.assertFalse((p / "not_created_yet").exists())  # strictly read-only

        bad = storage.inspect_storage_path("/etc")
        self.assertFalse(bad["ok"])

        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=p,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c1.request("POST", "/app/usb-camera/api/storage/inspect-path", body=json.dumps({"path": str(target)}), headers={"Content-Type": "application/json"})
        r1 = c1.getresponse()
        d1 = json.loads(r1.read().decode("utf-8"))
        c1.close()
        self.assertEqual(r1.status, 200)
        self.assertEqual(d1["video_count"], 1)
        self.assertEqual(d1["capture_count"], 1)

        c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c2.request("POST", "/app/usb-camera/api/storage/inspect-path", body=json.dumps({"path": "/etc"}), headers={"Content-Type": "application/json"})
        r2 = c2.getresponse()
        _ = r2.read()
        c2.close()
        self.assertEqual(r2.status, 400)

    def test_storage_prune_dry_run_and_days_override(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        loc = st.get_active_record_dir()
        now = time.time()
        old_dt = dt.datetime.fromtimestamp(now - 10 * 86400)
        new_dt = dt.datetime.fromtimestamp(now - 1 * 86400)
        old_file = Path(loc.path) / f"REC_{old_dt.strftime('%Y%m%d_%H%M%S')}_video0.mp4"
        new_file = Path(loc.path) / f"REC_{new_dt.strftime('%Y%m%d_%H%M%S')}_video0.mp4"
        old_file.write_bytes(b"a" * 2048)
        new_file.write_bytes(b"b" * 1024)

        with mock.patch("stream_manager.scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": ""}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/usr/bin/ffmpeg", socket_path="")
        self.addCleanup(streams.shutdown)
        ctx = srv_main.AppContext(
            storage=st,
            streams=streams,
            auth=auth_manager.AuthManager(data_var=p),
            agent=agent_manager.AgentManager(data_var=p),
            www_dir=p,
            gateway_prefix="/app/usb-camera",
        )
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def post_prune(payload):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/app/usb-camera/api/storage/prune", body=json.dumps(payload), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()
            return resp.status, data

        # Dry run 7d reports 1 match without deleting
        st_code, dry = post_prune({"max_days": 7, "dry_run": True})
        self.assertEqual(st_code, 200)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["deleted_count"], 1)
        self.assertEqual(dry["freed_bytes"], 2048)
        self.assertEqual(dry["remaining_count"], 1)
        self.assertTrue(old_file.exists())

        # Invalid max_days rejected
        bad_code, _ = post_prune({"max_days": -1})
        self.assertEqual(bad_code, 400)
        for bad_payload in (
            {"max_days": True},
            {"max_days": 1.9},
            {"max_days": float("nan")},
            {"max_days": 1e400},
            {"max_gb": True},
            {"max_gb": 10**400},
        ):
            raw_b = json.dumps(bad_payload).encode("utf-8")
            c_bad = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c_bad.request("POST", "/app/usb-camera/api/storage/prune", body=raw_b, headers={"Content-Type": "application/json"})
            r_bad = c_bad.getresponse()
            _ = r_bad.read()
            c_bad.close()
            self.assertEqual(r_bad.status, 400, f"expected 400 for {bad_payload}")

        # Malformed JSON must return 400 rather than falling back to {} and pruning
        c_mal = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c_mal.request("POST", "/app/usb-camera/api/storage/prune", body=b"{broken", headers={"Content-Type": "application/json"})
        r_mal = c_mal.getresponse()
        _ = r_mal.read()
        c_mal.close()
        self.assertEqual(r_mal.status, 400)
        self.assertTrue(old_file.exists())

        # Concurrent delete race returns False instead of raising FileNotFoundError
        self.assertFalse(st.delete_recording_entry(loc.id, "missing_race_file.mp4"))

        # Auth-protected storage endpoints return 401 when PIN lock is enabled
        st.update_settings(
            {"auth_enabled": True, "auth_password_hash": auth_manager.hash_password("123456"), "auth_version": 1},
            allow_auth_keys=True,
        )
        for protected_path in ("/app/usb-camera/api/storage/inspect-path", "/app/usb-camera/api/storage/prune"):
            ca = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            ca.request("POST", protected_path, body=b"{}", headers={"Content-Type": "application/json"})
            ra = ca.getresponse()
            _ = ra.read()
            ca.close()
            self.assertEqual(ra.status, 401)
        st.update_settings({"auth_enabled": False}, allow_auth_keys=True)

        # Real 7d prune deletes only the 10-day-old file, keeps 1-day-old file
        st_code2, real = post_prune({"max_days": 7, "max_gb": 0, "dry_run": False})
        self.assertEqual(st_code2, 200)
        self.assertEqual(real["deleted_count"], 1)
        self.assertEqual(real["remaining_count"], 1)
        self.assertFalse(old_file.exists())
        self.assertTrue(new_file.exists())

        # dry_run=True does not prune orphan thumbnails
        orphan_th = Path(loc.path) / ".thumbs" / "orphan_test.jpg"
        orphan_th.parent.mkdir(parents=True, exist_ok=True)
        orphan_th.write_bytes(b"thumb")
        old_mtime = time.time() - 120.0
        os.utime(orphan_th, (old_mtime, old_mtime))
        st.enforce_quota(force=True, override_max_days=7, override_max_gb=0, dry_run=True)
        self.assertTrue(orphan_th.exists())


class TestV5BatchAAiAndNotifyExtensions(unittest.TestCase):
    def _load_ai_worker_with_mocks(self, fake_ort):
        import importlib.util
        import types

        fake_np = types.ModuleType("numpy")
        fake_pil = types.ModuleType("PIL")
        fake_pil_img = types.ModuleType("PIL.Image")
        fake_pil.Image = fake_pil_img
        worker_path = Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "server" / "ai_worker.py"
        spec = importlib.util.spec_from_file_location("ai_worker_v5_test_mod", worker_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(
            sys.modules,
            {"onnxruntime": fake_ort, "numpy": fake_np, "PIL": fake_pil, "PIL.Image": fake_pil_img},
        ):
            spec.loader.exec_module(mod)
        return mod

    def test_ai_worker_provider_selection_fallback_and_dynamic_input_hw(self) -> None:
        import types

        fake_ort = types.ModuleType("onnxruntime")
        fake_ort.SessionOptions = mock.MagicMock
        mod = self._load_ai_worker_with_mocks(fake_ort)

        avail = ["OpenVINOExecutionProvider", "CPUExecutionProvider"]
        self.assertEqual(mod.select_execution_providers(avail, "auto"), ["OpenVINOExecutionProvider", "CPUExecutionProvider"])
        self.assertEqual(mod.select_execution_providers(avail, "cpu"), ["CPUExecutionProvider"])
        self.assertEqual(mod.select_execution_providers(avail, "cuda"), ["CPUExecutionProvider"])
        self.assertEqual(
            mod.select_execution_providers(["CUDAExecutionProvider", "OpenVINOExecutionProvider"], "auto"),
            ["CUDAExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"],
        )

        self.assertEqual(mod.resolve_input_hw([1, 3, 320, 320], 640), (320, 320, False))
        self.assertEqual(mod.resolve_input_hw([1, 3, 384, 640], 320), (384, 640, False))
        self.assertEqual(mod.resolve_input_hw([1, 3, "height", "width"], 416), (416, 416, True))
        self.assertEqual(mod.resolve_input_hw(["batch", 3, None, None], 300), (288, 288, True))

        # Verify automatic fallback to CPUExecutionProvider when OpenVINO fails at Session init
        init_calls: list[list[str]] = []

        def fake_session_ctor(_model, sess_options=None, providers=None):
            init_calls.append(list(providers or []))
            if "OpenVINOExecutionProvider" in (providers or []):
                raise RuntimeError("OpenVINO plugin load error")
            sess = mock.MagicMock()
            sess.get_providers.return_value = ["CPUExecutionProvider"]
            sess.get_inputs.return_value = [types.SimpleNamespace(name="images", shape=[1, 3, "h", "w"])]
            return sess

        fake_ort.get_available_providers = lambda: ["OpenVINOExecutionProvider", "CPUExecutionProvider"]
        fake_ort.InferenceSession = fake_session_ctor
        fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(b'{"cmd":"quit"}\n'))
        out_buf = io.BytesIO()
        fake_stdout = types.SimpleNamespace(buffer=out_buf)
        with (
            mock.patch.object(mod.sys, "argv", ["ai_worker.py", "--model", "m.onnx", "--provider", "openvino", "--imgsz", "320"]),
            mock.patch.object(mod.sys, "stdin", fake_stdin),
            mock.patch.object(mod.sys, "stdout", fake_stdout),
        ):
            mod.main()

        self.assertEqual(len(init_calls), 2)
        self.assertEqual(init_calls[0], ["OpenVINOExecutionProvider", "CPUExecutionProvider"])
        self.assertEqual(init_calls[1], ["CPUExecutionProvider"])
        ready = json.loads(out_buf.getvalue().decode("utf-8").strip())
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["provider"], "CPUExecutionProvider")
        self.assertEqual(ready["input_size"], [320, 320])
        self.assertTrue(ready["dynamic_input"])

        # AiManager.configure restarts active worker when provider or input_size changes
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mgr = ai_detector.AiManager(data_var=Path(tmp.name))
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin = io.BytesIO()
        mgr._proc = fake_proc
        mgr.configure(provider="openvino", input_size=416)
        self.assertIsNone(mgr._proc)
        st_info = mgr.get_status()
        self.assertEqual(st_info["preferred_provider"], "openvino")
        self.assertEqual(st_info["preferred_input_size"], 416)

    def test_custom_webhook_template_escaping_and_ssrf_guards(self) -> None:
        # Block loopback, link-local metadata, and embedded credentials
        for bad_url in (
            "http://127.0.0.1:1984/api/webrtc",
            "http://localhost:8080/hook",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]:9000/hook",
            "https://user:secret@example.com/hook",
            "ftp://example.com/hook",
        ):
            ok, _err = notifier.validate_custom_notify_url(bad_url, "Webhook")
            self.assertFalse(ok, f"should block {bad_url}")

        # Allow LAN and public HTTPS webhooks
        self.assertTrue(notifier.validate_custom_notify_url("http://192.168.31.50:8123/api/webhook/cam", "Webhook")[0])
        self.assertTrue(notifier.validate_custom_notify_url("https://api.day.app/MyDeviceKey", "Bark", require_path=True)[0])
        self.assertFalse(notifier.validate_custom_notify_url("https://api.day.app/", "Bark", require_path=True)[0])

        # DNS resolving to loopback is blocked before opening socket
        with mock.patch("notifier.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 80))]):
            ok_dns, _st, _txt, err_dns = notifier._send_safe_http("http://evil.example.com/hook", "POST", b"{}", {})
            self.assertFalse(ok_dns)
            self.assertIn("回环", err_dns)

        # Template rendering safely escapes quotes, newlines, and backslashes without breaking JSON
        tpl = '{"msg": "{{title}}: {{detail}}", "cam": "{{camera_name}}", "ts": {{timestamp}}, "img": "{{image_base64}}"}'
        ok_tpl, rendered, err_tpl = notifier.render_webhook_payload(
            tpl,
            title='告警 "测试"',
            lines=["line1"],
            event_kind="ai_person",
            camera_name="门口\\A",
            device="/dev/video0",
            detail='发现 "人形"\n停留 5s',
            jpeg_bytes=b"\xff\xd8JPG\xff\xd9",
        )
        self.assertTrue(ok_tpl, err_tpl)
        assert rendered is not None
        self.assertIn('"人形"\n停留 5s', rendered["msg"])
        self.assertEqual(rendered["cam"], "门口\\A")
        self.assertEqual(rendered["img"], base64.b64encode(b"\xff\xd8JPG\xff\xd9").decode("ascii"))

        ok_bad, _, _ = notifier.render_webhook_payload("{broken json", title="t", lines=[], event_kind="test", camera_name="c", device="", detail="")
        self.assertFalse(ok_bad)

    def test_bark_ntfy_webhook_delivery_and_sanitization(self) -> None:
        captured_calls: list[tuple[str, str, bytes, dict[str, str]]] = []

        def fake_safe_http(url: str, method: str, body: bytes, headers: dict[str, str], timeout: float = 10.0):
            captured_calls.append((url, method, body, dict(headers)))
            # Verify all HTTP header keys/values are pure ASCII (prevents http.client Latin-1 UnicodeEncodeError)
            for hk, hv in headers.items():
                hk.encode("ascii")
                hv.encode("ascii")
            if "ntfy.example.com/no_attach" in url and method == "PUT":
                return False, 413, "attachment too large", "HTTP 413"
            if "bark.example.com" in url:
                return True, 200, '{"code": 200, "message": "success"}', ""
            return True, 200, '{"ok": true}', ""

        with mock.patch("notifier._send_safe_http", side_effect=fake_safe_http):
            r_wh = notifier.send_custom_webhook(
                "https://hook.example.com/ingest",
                "sec_tok_123",
                "",
                title="人形告警",
                lines=["- 摄像头：前门"],
                event_kind="ai_person",
                camera_name="前门",
                device="/dev/video0",
                detail="置信度 91%",
                jpeg_bytes=b"\xff\xd8SNAP\xff\xd9",
            )
            self.assertTrue(r_wh["ok"])
            self.assertTrue(r_wh["image_sent"])
            self.assertEqual(captured_calls[-1][3]["Authorization"], "Bearer sec_tok_123")

            r_bark = notifier.send_bark("https://bark.example.com/devKey999/", "timeSensitive", "门前移动", ["- 详情：测试"])
            self.assertTrue(r_bark["ok"])
            bark_body = json.loads(captured_calls[-1][2].decode("utf-8"))
            self.assertEqual(bark_body["level"], "timeSensitive")

            # Ntfy PUT image succeeds
            r_ntfy_img = notifier.send_ntfy(
                "https://ntfy.example.com/my_cam",
                "tk_abcdefghijkl1234",
                "AI 检测到车辆",
                ["- 摄像头：车库"],
                event_kind="ai_vehicle",
                jpeg_bytes=b"\xff\xd8CAR\xff\xd9",
            )
            self.assertTrue(r_ntfy_img["ok"])
            self.assertTrue(r_ntfy_img["image_sent"])
            self.assertEqual(captured_calls[-1][1], "PUT")

            # Ntfy PUT rejected (413) -> auto degrades to text POST
            r_ntfy_fb = notifier.send_ntfy(
                "https://ntfy.example.com/no_attach",
                "",
                "AI 检测到包裹",
                ["- 摄像头：门口"],
                event_kind="ai_package",
                jpeg_bytes=b"\xff\xd8PKG\xff\xd9",
            )
            self.assertTrue(r_ntfy_fb["ok"])
            self.assertFalse(r_ntfy_fb["image_sent"])
            self.assertEqual(captured_calls[-1][1], "POST")

        # Verify diag_logger redacts new secret keys and tokens
        for key in ("notify_webhook_url", "notify_webhook_token", "notify_bark_url", "notify_ntfy_url", "notify_ntfy_token"):
            self.assertIn(key, diag_logger._SENSITIVE_SETTING_KEYS)
        scrubbed = diag_logger.sanitize_debug_text(
            '{"notify_bark_url": "https://api.day.app/secretKey", "notify_ntfy_url": "https://ntfy.sh/privTopic"} tk_secretToken123456'
        )
        self.assertNotIn("secretKey", scrubbed)
        self.assertNotIn("privTopic", scrubbed)
        self.assertNotIn("tk_secretToken123456", scrubbed)

    def test_validate_custom_path_blocks_symlink_to_forbidden_dir(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        link_path = Path(tmp.name) / "etc_escape"
        os.symlink("/etc", link_path)
        ok, err, _ = storage.validate_custom_path(str(link_path))
        self.assertFalse(ok)
        self.assertIn("/etc", err)
        ok2, err2, _ = storage.validate_custom_path(str(link_path / "passwd"))
        self.assertFalse(ok2)
        self.assertIn("/etc", err2)


class TestV5BatchBDailyBriefing(unittest.TestCase):
    def test_briefing_contact_sheet_and_schedule_dedup(self) -> None:
        from datetime import datetime
        import shutil
        import briefing

        # Single frame returns verbatim; non-existent ffmpeg binary falls back gracefully to primary frame
        f1 = b"\xff\xd8FRAME1\xff\xd9"
        f2 = b"\xff\xd8FRAME2\xff\xd9"
        self.assertEqual(briefing.stitch_contact_sheet("/nonexistent/ffmpeg", []), b"")
        self.assertEqual(briefing.stitch_contact_sheet("/nonexistent/ffmpeg", [f1]), f1)
        self.assertEqual(briefing.stitch_contact_sheet("/nonexistent/ffmpeg", [f1, f2]), f1)

        ff_bin = shutil.which("ffmpeg")
        if ff_bin:
            # Generate two real 64x36 JPEGs and verify 2-up and 3-up stitched output
            def make_jpeg(color: str) -> bytes:
                p = subprocess.run(
                    [
                        ff_bin,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c={color}:s=64x36:d=1",
                        "-frames:v",
                        "1",
                        "-f",
                        "image2",
                        "-vcodec",
                        "mjpeg",
                        "pipe:1",
                    ],
                    capture_output=True,
                    timeout=6,
                )
                return p.stdout

            j1 = make_jpeg("red")
            j2 = make_jpeg("blue")
            j3 = make_jpeg("green")
            if j1 and j2 and j3:
                sheet2 = briefing.stitch_contact_sheet(ff_bin, [j1, j2])
                sheet3 = briefing.stitch_contact_sheet(ff_bin, [j1, j2, j3])
                self.assertTrue(sheet2.startswith(b"\xff\xd8"))
                self.assertTrue(sheet3.startswith(b"\xff\xd8"))
                self.assertNotEqual(sheet2, j1)

        # Scheduled dedup window & persistence across reload
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = briefing.BriefingStateStore(data_var=Path(tmp.name))
        cfg = {"briefing_enabled": True, "briefing_time": "21:00", "briefing_only_armed": True}
        dt_before = datetime(2026, 5, 1, 20, 59, 0)
        dt_due = datetime(2026, 5, 1, 21, 4, 0)
        dt_late = datetime(2026, 5, 1, 21, 30, 0)

        self.assertFalse(store.should_run_scheduled(cfg, any_armed=True, now_dt=dt_before))
        self.assertFalse(store.should_run_scheduled(cfg, any_armed=False, now_dt=dt_due))
        self.assertFalse(store.should_run_scheduled(cfg, any_armed=True, now_dt=dt_late))
        self.assertTrue(store.should_run_scheduled(cfg, any_armed=True, now_dt=dt_due))
        # Second poll on same day/time must not duplicate
        self.assertFalse(store.should_run_scheduled(cfg, any_armed=True, now_dt=dt_due))
        reloaded = briefing.BriefingStateStore(data_var=Path(tmp.name))
        self.assertFalse(reloaded.should_run_scheduled(cfg, any_armed=True, now_dt=dt_due))
        # Changing target time allows new slot on same day
        cfg_new = {**cfg, "briefing_time": "21:25"}
        self.assertTrue(reloaded.should_run_scheduled(cfg_new, any_armed=True, now_dt=datetime(2026, 5, 1, 21, 26, 0)))

    def test_briefing_multimodal_llm_summary_and_ssrf_redaction(self) -> None:
        import briefing

        self.assertEqual(
            briefing.resolve_chat_completions_url("https://llm.example.com"),
            "https://llm.example.com/v1/chat/completions",
        )
        self.assertEqual(
            briefing.resolve_chat_completions_url("https://llm.example.com/v1/"),
            "https://llm.example.com/v1/chat/completions",
        )
        self.assertEqual(
            briefing.resolve_chat_completions_url("https://llm.example.com/compatible-mode/v1/chat/completions"),
            "https://llm.example.com/compatible-mode/v1/chat/completions",
        )

        # Block loopback SSRF
        ok_lo, _, err_lo = briefing.query_multimodal_summary(
            "http://127.0.0.1:11434/v1",
            "",
            "llava",
            "stats",
        )
        self.assertFalse(ok_lo)
        self.assertIn("回环", err_lo)

        captured_req: dict[str, Any] = {}

        def fake_http(url: str, method: str, body: bytes, headers: dict[str, str], timeout: float = 18.0):
            captured_req["url"] = url
            captured_req["headers"] = dict(headers)
            captured_req["json"] = json.loads(body.decode("utf-8"))
            resp = {
                "choices": [
                    {
                        "message": {
                            "content": "今日门厅与客厅画面正常，共触发 2 次人形活动，磁盘余量充足。\n建议继续保持夜间布防。"
                        }
                    }
                ]
            }
            return True, 200, json.dumps(resp, ensure_ascii=False), ""

        with mock.patch("briefing._send_safe_http", side_effect=fake_http):
            ok_sum, digest, err_sum = briefing.query_multimodal_summary(
                "https://llm.example.com/v1",
                "sk-testSecretKey123456",
                "gpt-4o-mini",
                "今日动态统计：共 2 条",
                jpeg_bytes=b"\xff\xd8SHEET\xff\xd9",
            )
        self.assertTrue(ok_sum, err_sum)
        self.assertIn("画面正常", digest)
        self.assertNotIn("\n", digest)
        self.assertEqual(captured_req["url"], "https://llm.example.com/v1/chat/completions")
        self.assertEqual(captured_req["headers"]["Authorization"], "Bearer sk-testSecretKey123456")
        user_msg = captured_req["json"]["messages"][1]["content"]
        self.assertIsInstance(user_msg, list)
        self.assertTrue(user_msg[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        # Verify diag_logger redacts briefing LLM keys
        self.assertIn("briefing_llm_url", diag_logger._SENSITIVE_SETTING_KEYS)
        self.assertIn("briefing_llm_api_key", diag_logger._SENSITIVE_SETTING_KEYS)
        scrubbed = diag_logger.sanitize_debug_text(
            '{"briefing_llm_api_key": "sk-liveSecretKey99887766", "briefing_llm_url": "https://priv.llm/v1"} key=sk-abc1234567890xyz'
        )
        self.assertNotIn("liveSecretKey99887766", scrubbed)
        self.assertNotIn("priv.llm", scrubbed)
        self.assertNotIn("abc1234567890xyz", scrubbed)

    def test_run_briefing_and_http_endpoint_e2e(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        fake_cams = {
            "cameras": [
                {"id": "cam-a", "device": "/dev/video0", "name": "客厅"},
                {"id": "cam-b", "device": "/dev/video2", "name": "门厅"},
            ],
            "count": 2,
            "errors": [],
            "fingerprint": "v0v2",
            "raw_nodes": ["/dev/video0", "/dev/video2"],
        }
        with mock.patch.object(stream_manager, "scan_cameras", return_value=fake_cams):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/nonexistent/ffmpeg")
        ctx = srv_main.AppContext(www_dir=p, gateway_prefix="", storage=st, streams=streams)
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        self.addCleanup(streams.shutdown)

        delivered: list[tuple[str, bytes]] = []

        def fake_notify_http(url: str, method: str, body: bytes, headers: dict[str, str], timeout: float = 10.0):
            delivered.append((url, body))
            return True, 200, '{"ok": true}', ""

        with (
            mock.patch.object(
                streams,
                "capture_snapshot",
                side_effect=[
                    {"bytes": b"\xff\xd8CAM0\xff\xd9", "meta": {}},
                    {"bytes": b"\xff\xd8CAM1\xff\xd9", "meta": {}},
                ],
            ),
            mock.patch("notifier._send_safe_http", side_effect=fake_notify_http),
            mock.patch("briefing._send_safe_http", return_value=(False, 502, "", "upstream error")),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/api/notify/briefing",
                body=json.dumps(
                    {
                        "notify_webhook_enabled": True,
                        "notify_webhook_url": "https://hook.example.com/brief",
                        "briefing_attach_snapshot": True,
                        "briefing_llm_enabled": True,
                        "briefing_llm_url": "https://llm.example.com/v1",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            conn.close()

        self.assertEqual(resp.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["image_attached"])
        self.assertEqual(len(delivered), 1)
        pushed_json = json.loads(delivered[0][1].decode("utf-8"))
        self.assertEqual(pushed_json["event"], "briefing")
        self.assertIn("2 台在线", pushed_json["message"])
        self.assertIn("摘要暂不可用", pushed_json["message"])
        self.assertTrue(pushed_json.get("image_base64"))
        self.assertEqual(data["notify"]["history"][0]["event"], "briefing")


import socket as _test_socket
import struct as _test_struct


class _MockMqttBroker:
    """Minimal in-process TCP MQTT 3.1.1 broker for deterministic integration tests."""

    def __init__(self, expected_user: str = "", expected_pass: str = "") -> None:
        self.expected_user = expected_user
        self.expected_pass = expected_pass
        self._srv = _test_socket.socket(_test_socket.AF_INET, _test_socket.SOCK_STREAM)
        self._srv.setsockopt(_test_socket.SOL_SOCKET, _test_socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.published: list[tuple[str, bytes, bool]] = []
        self.subscriptions: list[str] = []
        self.pubacks: list[int] = []
        self._clients: list[_test_socket.socket] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        with self._lock:
            clients = list(self._clients)
        for c in clients:
            try:
                c.close()
            except OSError:
                pass

    def send_command(self, topic: str, payload: bytes, qos: int = 1, packet_id: int = 42) -> None:
        import mqtt_bridge

        pkt = mqtt_bridge.build_publish_packet(topic, payload, qos=qos, retain=False, packet_id=packet_id)
        with self._lock:
            clients = list(self._clients)
        for c in clients:
            try:
                c.sendall(pkt)
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()

    def _client_loop(self, conn: _test_socket.socket) -> None:
        import mqtt_bridge

        conn.settimeout(5.0)
        added = False
        try:
            pkt = mqtt_bridge.read_mqtt_packet(conn)
            if pkt is None or pkt[0] != 1:
                return
            body = pkt[2]
            proto, idx = mqtt_bridge.decode_utf8(body, 0)
            _level = body[idx]
            flags = body[idx + 1]
            idx += 4  # level(1) + flags(1) + keepalive(2)
            _cid, idx = mqtt_bridge.decode_utf8(body, idx)
            if flags & 0x04:  # will
                _wt, idx = mqtt_bridge.decode_utf8(body, 0 + idx)
                (wlen,) = _test_struct.unpack("!H", body[idx : idx + 2])
                idx += 2 + wlen
            user = ""
            pw = ""
            if flags & 0x80:
                user, idx = mqtt_bridge.decode_utf8(body, idx)
            if flags & 0x40:
                (plen,) = _test_struct.unpack("!H", body[idx : idx + 2])
                pw = body[idx + 2 : idx + 2 + plen].decode("utf-8", errors="replace")
            if self.expected_user and (user != self.expected_user or pw != self.expected_pass):
                conn.sendall(b"\x20\x02\x00\x04")  # bad username/password
                return
            conn.sendall(b"\x20\x02\x00\x00")
            with self._lock:
                self._clients.append(conn)
                added = True

            while not self._stop.is_set():
                incoming = mqtt_bridge.read_mqtt_packet(conn)
                if incoming is None:
                    break
                ptype, pflags, pbody = incoming
                if ptype == 8:  # SUBSCRIBE
                    (pid,) = _test_struct.unpack("!H", pbody[:2])
                    pos = 2
                    granted: list[int] = []
                    while pos < len(pbody):
                        tf, pos = mqtt_bridge.decode_utf8(pbody, pos)
                        qos = pbody[pos]
                        pos += 1
                        with self._lock:
                            self.subscriptions.append(tf)
                        granted.append(qos)
                    suback_body = _test_struct.pack("!H", pid) + bytes(granted)
                    conn.sendall(bytes([0x90]) + mqtt_bridge.encode_remaining_length(len(suback_body)) + suback_body)
                elif ptype == 3:  # PUBLISH
                    qos = (pflags >> 1) & 0x03
                    retain = bool(pflags & 0x01)
                    topic, pos = mqtt_bridge.decode_utf8(pbody, 0)
                    if qos >= 1:
                        (pid,) = _test_struct.unpack("!H", pbody[pos : pos + 2])
                        pos += 2
                        conn.sendall(mqtt_bridge.build_puback_packet(pid))
                    with self._lock:
                        self.published.append((topic, pbody[pos:], retain))
                elif ptype == 4:  # PUBACK
                    (pid,) = _test_struct.unpack("!H", pbody[:2])
                    with self._lock:
                        self.pubacks.append(pid)
                elif ptype == 12:  # PINGREQ
                    conn.sendall(b"\xd0\x00")
                elif ptype == 14:  # DISCONNECT
                    break
        except Exception:
            pass
        finally:
            if added:
                with self._lock:
                    if conn in self._clients:
                        self._clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass


class TestV5BatchCMqttAndPwa(unittest.TestCase):
    def test_mqtt_wire_packets_and_discovery_generation(self) -> None:
        import mqtt_bridge

        for length in (0, 1, 127, 128, 16383, 16384, 200000):
            enc = mqtt_bridge.encode_remaining_length(length)
            buf = io.BytesIO(enc)
            dec = mqtt_bridge.read_remaining_length(lambda n: buf.read(n))
            self.assertEqual(dec, length)

        self.assertEqual(mqtt_bridge.normalize_mqtt_host("mqtt://192.168.1.20:1883/"), "192.168.1.20")
        self.assertEqual(mqtt_bridge.sanitize_mqtt_prefix(" /usb_camera//main/ ", "usb_camera"), "usb_camera/main")
        self.assertIn("mqtt_username", diag_logger._SENSITIVE_SETTING_KEYS)
        self.assertIn("mqtt_password", diag_logger._SENSITIVE_SETTING_KEYS)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = storage.StorageManager(etc_dir=tmp.name, data_var=tmp.name, share_paths="", accessible_paths="")
        self.addCleanup(st.close)
        bridge = mqtt_bridge.MqttBridge(storage=st, streams=mock.MagicMock(), app_version="2.5.2")
        cfg = bridge._extract_cfg({"mqtt_topic_prefix": "usb_camera", "mqtt_discovery_prefix": "homeassistant"})
        entries, s2d, d2s = bridge.build_discovery_entries(
            cfg,
            [
                {"id": "cam-01", "device": "/dev/video0", "name": "门厅"},
                {"id": "cam-01", "device": "/dev/video2", "name": "客厅"},
            ],
        )
        self.assertEqual(len(s2d), 2)
        self.assertEqual(len(d2s), 2)
        topics = [t for t, _ in entries]
        # 5 global entities + 2 * (4 core + 5 binary_sensor) = 23 discovery configs
        self.assertEqual(len(entries), 23)
        self.assertTrue(any("/switch/" in t and t.endswith("/arming/config") for t in topics))
        self.assertTrue(any("/camera/" in t for t in topics))
        self.assertTrue(any("/binary_sensor/" in t and "_ai_person/config" in t for t in topics))

    def test_mqtt_bridge_live_mock_broker_and_commands(self) -> None:
        broker = _MockMqttBroker(expected_user="ha_user", expected_pass="ha_secret_pw")
        self.addCleanup(broker.close)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        fake_cams = {
            "cameras": [{"id": "usb_front", "device": "/dev/video0", "name": "前门"}],
            "count": 1,
            "errors": [],
            "fingerprint": "v0",
            "raw_nodes": ["/dev/video0"],
        }
        with mock.patch.object(stream_manager, "scan_cameras", return_value=fake_cams):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/nonexistent/ffmpeg")
        self.addCleanup(streams.shutdown)

        # 1. Connection test rejects wrong password and accepts valid credentials
        bad_res = streams.mqtt_bridge.test_connection(
            {"mqtt_host": "127.0.0.1", "mqtt_port": broker.port, "mqtt_username": "ha_user", "mqtt_password": "wrong"}
        )
        self.assertFalse(bad_res["ok"])
        self.assertIn("密码", bad_res["message"])

        ok_res = streams.mqtt_bridge.test_connection(
            {"mqtt_host": "127.0.0.1", "mqtt_port": broker.port, "mqtt_username": "ha_user", "mqtt_password": "ha_secret_pw"}
        )
        self.assertTrue(ok_res["ok"])

        # 2. Enable live MQTT bridge and wait for discovery & online availability
        streams.apply_settings(
            {
                "mqtt_enabled": True,
                "mqtt_host": "127.0.0.1",
                "mqtt_port": broker.port,
                "mqtt_username": "ha_user",
                "mqtt_password": "ha_secret_pw",
                "mqtt_topic_prefix": "usb_camera",
                "mqtt_discovery_prefix": "homeassistant",
            }
        )
        deadline = time.time() + 4.0
        while time.time() < deadline:
            st_mqtt = streams.mqtt_bridge.get_status()
            if st_mqtt["connected"] and st_mqtt["entities_registered"] >= 14:
                break
            time.sleep(0.05)
        self.assertTrue(streams.mqtt_bridge.get_status()["connected"])
        self.assertIn("usb_camera/cmd/#", broker.subscriptions)
        self.assertTrue(any(t == "usb_camera/availability" and b == b"online" for t, b, _ in broker.published))

        # 3. HA sends QoS 1 arming ON command -> PUBACK returned and background arming activated
        broker.send_command("usb_camera/cmd/arming", b"ON", qos=1, packet_id=77)
        deadline = time.time() + 3.0
        while time.time() < deadline and not st.get_settings()["motion_background_armed"]:
            time.sleep(0.05)
        self.assertTrue(st.get_settings()["motion_background_armed"])
        self.assertTrue(st.get_settings()["motion_enabled"])
        self.assertIn(77, broker.pubacks)

        # 4. Detection event publishes binary_sensor ON and latest JPEG image
        streams._on_detection_event("/dev/video0", ["ai_person"], b"\xff\xd8LIVE\xff\xd9")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if any(t == "usb_camera/cam/usb_front/event/ai_person" and b == b"ON" for t, b, _ in broker.published):
                break
            time.sleep(0.05)
        self.assertTrue(any(t == "usb_camera/cam/usb_front/event/ai_person" and b == b"ON" for t, b, _ in broker.published))
        self.assertTrue(any(t == "usb_camera/cam/usb_front/image" and b == b"\xff\xd8LIVE\xff\xd9" for t, b, _ in broker.published))

        # 5. Disabling MQTT cleanly publishes offline and stops worker thread
        streams.apply_settings({"mqtt_enabled": False})
        self.assertFalse(streams.mqtt_bridge.get_status()["connected"])
        self.assertIsNone(streams.mqtt_bridge._thread)

    def test_pwa_static_assets_and_mqtt_http_endpoints(self) -> None:
        broker = _MockMqttBroker()
        self.addCleanup(broker.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        real_www = Path(__file__).resolve().parent.parent / "usb-camera" / "app" / "www"
        st = storage.StorageManager(etc_dir=str(p), data_var=str(p), share_paths="", accessible_paths="")
        with mock.patch.object(stream_manager, "scan_cameras", return_value={"cameras": [], "count": 0, "errors": [], "fingerprint": "", "raw_nodes": []}):
            streams = stream_manager.StreamManager(storage=st, ffmpeg_bin="/nonexistent/ffmpeg")
        ctx = srv_main.AppContext(www_dir=real_www, gateway_prefix="/app/usb-camera", storage=st, streams=streams)
        srv = srv_main.ThreadingHTTPServer(("127.0.0.1", 0), srv_main.CameraHTTPHandler, ctx)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        self.addCleanup(streams.shutdown)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/app/usb-camera/manifest.webmanifest")
        r_man = conn.getresponse()
        man_body = json.loads(r_man.read().decode("utf-8"))
        self.assertEqual(r_man.status, 200)
        self.assertIn("application/manifest+json", r_man.getheader("Content-Type") or "")
        self.assertIn("no-store", r_man.getheader("Cache-Control") or "")
        self.assertEqual(man_body["display"], "standalone")

        conn.request("GET", "/app/usb-camera/sw.js")
        r_sw = conn.getresponse()
        sw_txt = r_sw.read().decode("utf-8")
        self.assertEqual(r_sw.status, 200)
        self.assertIn("notificationclick", sw_txt)

        conn.request("GET", "/app/usb-camera/icon.svg")
        r_ic = conn.getresponse()
        _ = r_ic.read()
        self.assertEqual(r_ic.status, 200)
        self.assertIn("image/svg+xml", r_ic.getheader("Content-Type") or "")

        conn.request(
            "POST",
            "/app/usb-camera/api/mqtt/test",
            body=json.dumps({"mqtt_host": "127.0.0.1", "mqtt_port": broker.port}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        r_test = conn.getresponse()
        test_body = json.loads(r_test.read().decode("utf-8"))
        conn.close()
        self.assertEqual(r_test.status, 200)
        self.assertTrue(test_body["ok"])

    def test_audit_regressions_ssrf_pinning_webhook_and_ipv6_mqtt(self) -> None:
        import mqtt_bridge

        # 1. Block 0.0.0.0/8 and IPv4-mapped IPv6 loopback/zero-net addresses
        for bad_ip in ("0.0.0.0", "0.0.0.1", "0.255.255.255", "::ffff:127.0.0.1", "::ffff:0.0.0.1"):
            self.assertTrue(notifier._is_forbidden_notify_ip(bad_ip), f"should forbid {bad_ip}")
        self.assertFalse(notifier.validate_custom_notify_url("http://0.0.0.1:1984/api", "Webhook")[0])

        # 2. _send_safe_http pins the validated IP in create_connection (only 1 DNS lookup, blocks 302 redirect)
        class _RedirectHandler(srv_main.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1984/")
                    self.end_headers()
                    return
                raw = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        mini_srv = srv_main.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        mini_port = mini_srv.server_address[1]
        threading.Thread(target=mini_srv.serve_forever, daemon=True).start()
        self.addCleanup(mini_srv.shutdown)
        self.addCleanup(mini_srv.server_close)

        dns_calls = 0
        connect_targets: list[tuple[str, int]] = []
        real_create_conn = _test_socket.create_connection
        real_getaddrinfo = _test_socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            nonlocal dns_calls
            if host == "hook.example.com":
                dns_calls += 1
                return [(2, 1, 6, "", ("93.184.216.34", port))]
            return real_getaddrinfo(host, port, *args, **kwargs)

        def fake_create_conn(addr, timeout=None, *args, **kwargs):
            connect_targets.append((addr[0], addr[1]))
            return real_create_conn(("127.0.0.1", mini_port), timeout=timeout)

        with (
            mock.patch("notifier.socket.getaddrinfo", side_effect=fake_getaddrinfo),
            mock.patch("notifier.socket.create_connection", side_effect=fake_create_conn),
        ):
            ok_http, st_http, txt_http, _ = notifier._send_safe_http(
                f"http://hook.example.com:{mini_port}/ok", "POST", b"{}", {}
            )
            self.assertTrue(ok_http)
            self.assertEqual(st_http, 200)
            self.assertIn("ok", txt_http)
            self.assertEqual(dns_calls, 1)
            self.assertEqual(connect_targets[-1][0], "93.184.216.34")

            ok_redir, st_redir, _, err_redir = notifier._send_safe_http(
                f"http://hook.example.com:{mini_port}/redir", "POST", b"{}", {}
            )
            self.assertFalse(ok_redir)
            self.assertEqual(st_redir, 302)
            self.assertIn("禁止重定向", err_redir)

        # 3. Single-pass webhook template replacement does not double-expand placeholders inside values
        ok_tpl, payload, _ = notifier.render_webhook_payload(
            '{"cam": "{{camera_name}}", "detail": "{{detail}}"}',
            title="t",
            lines=[],
            event_kind="motion",
            camera_name="cam-{{detail}}-{{image_base64}}",
            device="/dev/video0",
            detail="real_detail",
            jpeg_bytes=b"\xff\xd8SECRET\xff\xd9",
        )
        self.assertTrue(ok_tpl)
        assert payload is not None
        self.assertEqual(payload["cam"], "cam-{{detail}}-{{image_base64}}")
        self.assertEqual(payload["detail"], "real_detail")

        # 4. IPv6 MQTT host normalization & bare Bark/Ntfy URL scrubbing
        self.assertEqual(mqtt_bridge.normalize_mqtt_host("[fd00::1]:1883"), "fd00::1")
        self.assertEqual(mqtt_bridge.normalize_mqtt_host("mqtts://[::1]:8883/"), "::1")
        scrubbed = diag_logger.sanitize_debug_text(
            "failed https://api.day.app/MyPrivateBarkKey/alert and https://ntfy.sh/my_secret_topic?poll=1"
        )
        self.assertNotIn("MyPrivateBarkKey", scrubbed)
        self.assertNotIn("my_secret_topic", scrubbed)


if __name__ == "__main__":
    unittest.main()
