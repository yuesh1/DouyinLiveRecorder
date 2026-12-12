# -*- coding: utf-8 -*-
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth
from src.lifecycle import RoomHealthTracker, RoomLifecycleController
from src.media_probe import MediaProbeCache, format_media_duration


class DashboardUxPolishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_config_path = self.root / "URL_config.ini"
        self.download_dir = self.root / "downloads"
        self.static_dir = self.root / "static"
        self.download_dir.mkdir()
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        self.config_path.write_text(
            "[录制设置]\n"
            "# 保留录制注释\n"
            "循环时间(秒) = 600\n"
            "原画|超清|高清|标清|流畅 = 原画\n"
            "视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频 = ts\n"
            "分段录制是否开启 = 是\n"
            "视频分段时间(秒) = 1800\n"
            "录制完成后自动转为mp4格式 = 是\n"
            "录制空间剩余阈值(gb) = 1.0\n"
            "同一时间访问网络的线程数 = 3\n\n"
            "[推送配置]\n"
            "# 保留推送注释\n"
            "直播状态推送渠道 = server酱\n"
            "server酱SendKey = SECRET_SEND_KEY_DO_NOT_LEAK\n"
            "开播推送开启(是/否) = 是\n"
            "关播推送开启(是/否) = 否\n"
            "只推送通知不录制(是/否) = 否\n",
            encoding="utf-8-sig",
        )
        self.url_config_path.write_text(
            "原画,https://live.douyin.com/555,主播: 测试主播\n"
            "#原画,https://live.douyin.com/666,主播: 暂停主播\n",
            encoding="utf-8-sig",
        )

        self.lifecycle = RoomLifecycleController()
        self.lifecycle.sync_config_urls(
            active_urls=["https://live.douyin.com/555"],
            commented_urls=["https://live.douyin.com/666"],
        )
        self.room_health = RoomHealthTracker()
        self.push_called = 0

        def fake_test_push():
            self.push_called += 1
            return {
                "channels": [{"channel": "SERVER酱", "ok": True, "success": 1, "error": 0, "detail": ""}],
                "success_count": 1,
                "error_count": 0,
            }

        self.state = DashboardState(
            config_path=str(self.config_path),
            url_config_path=str(self.url_config_path),
            encoding="utf-8-sig",
            url_file_lock=threading.Lock(),
            recording_lock=threading.Lock(),
            recording_sessions_lock=threading.Lock(),
            recording_state=set(),
            recording_time={},
            recording_sessions={},
            monitoring_getter=lambda: 1,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(self.download_dir),
            room_health=self.room_health,
            on_check_now=self.lifecycle.request_check_now,
            test_push_fn=fake_test_push,
        )
        self.server = DashboardServer(self.state, "127.0.0.1", 0, self.static_dir)
        self.server.start()
        self.port = self.server._httpd.server_address[1]

    def tearDown(self) -> None:
        self.server.stop()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data.decode("utf-8"))

    def test_basic_settings_read_update_preserves_comments_and_secrets(self) -> None:
        status, data = self._req("GET", "/api/settings/basic")
        self.assertEqual(status, 200)
        s = data["settings"]
        self.assertEqual(s["delay_seconds"], 600)
        self.assertEqual(s["default_quality"], "原画")
        self.assertEqual(s["push_channels"], "server酱")
        self.assertNotIn("SECRET_SEND_KEY_DO_NOT_LEAK", json.dumps(data))

        # 合法更新
        status, updated = self._req("POST", "/api/settings/basic", {
            "delay_seconds": 300,
            "default_quality": "超清",
            "video_format": "mp4",
            "split_enabled": False,
            "split_seconds": 900,
            "convert_to_mp4": False,
            "disk_limit_gb": 5.5,
            "max_threads": 5,
            "push_channels": "server酱,bark",
            "push_on_start": True,
            "push_on_end": True,
            "notify_only": False,
        })
        self.assertEqual(status, 200)
        us = updated["settings"]
        self.assertEqual(us["delay_seconds"], 300)
        self.assertEqual(us["default_quality"], "超清")
        self.assertEqual(us["video_format"], "mp4")
        self.assertFalse(us["split_enabled"])
        self.assertEqual(us["disk_limit_gb"], 5.5)
        self.assertTrue(us["push_on_end"])

        raw_cfg = self.config_path.read_text(encoding="utf-8-sig")
        self.assertIn("# 保留录制注释", raw_cfg)
        self.assertIn("# 保留推送注释", raw_cfg)
        self.assertIn("SECRET_SEND_KEY_DO_NOT_LEAK", raw_cfg)

        # 非法范围被拒绝
        self.assertEqual(self._req("POST", "/api/settings/basic", {"delay_seconds": 3})[0], 400)
        self.assertEqual(self._req("POST", "/api/settings/basic", {"video_format": "exe"})[0], 400)

    def test_push_test_endpoint_and_auth(self) -> None:
        status, data = self._req("POST", "/api/push/test", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["result"]["success_count"], 1)
        self.assertEqual(self.push_called, 1)

        # 开启鉴权后需登录
        self.state.auth = DashboardAuth(
            username="admin",
            password="StrongPassword#2026",
            session_file=self.root / "sessions.json",
        )
        self.assertEqual(self._req("GET", "/api/settings/basic")[0], 401)
        self.assertEqual(self._req("POST", "/api/push/test", {})[0], 401)
        self.assertEqual(self._req("POST", "/api/rooms/check_now", {"url": "https://live.douyin.com/555"})[0], 401)

    def test_room_health_attached_and_check_now_wakes_sleep(self) -> None:
        url = "https://live.douyin.com/555"
        self.room_health.record_check(url, state="error", platform="抖音直播", error="风控拦截")
        self.room_health.record_check(url, state="error", platform="抖音直播", error="风控拦截2")

        status, rooms_data = self._req("GET", "/api/rooms")
        self.assertEqual(status, 200)
        target = next(r for r in rooms_data["rooms"] if r["url"] == url)
        self.assertEqual(target["health"]["consecutive_errors"], 2)
        self.assertEqual(target["health"]["last_error"], "风控拦截2")

        # 恢复正常后连续错误归零
        self.room_health.record_check(url, state="offline", platform="抖音直播")
        self.assertEqual(self.room_health.get(url)["consecutive_errors"], 0)

        # 暂停的直播间不允许立即检测
        self.assertEqual(
            self._req("POST", "/api/rooms/check_now", {"url": "https://live.douyin.com/666"})[0],
            400,
        )

        # 活跃直播间触发立即检测应立刻唤醒 sleep_or_stop
        def wake_soon():
            time.sleep(0.15)
            status_code, _ = self._req("POST", "/api/rooms/check_now", {"url": url})
            self.assertEqual(status_code, 200)

        t = threading.Thread(target=wake_soon)
        t0 = time.monotonic()
        t.start()
        stopped = self.lifecycle.sleep_or_stop(url, total_seconds=30, tick=0.1)
        elapsed = time.monotonic() - t0
        t.join()

        self.assertFalse(stopped)
        self.assertLess(elapsed, 1.5)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_recordings_async_ffprobe_metadata_and_invalid_flag(self) -> None:
        sub = self.download_dir / "douyin" / "anchor1"
        sub.mkdir(parents=True)
        valid_mp4 = sub / "good.mp4"
        bad_mp4 = sub / "broken.mp4"
        bad_mp4.write_bytes(b"not a real mp4")

        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(valid_mp4),
            ],
            check=True,
        )

        # 首次调用立即返回（非阻塞）并后台触发探查
        status, first = self._req("GET", "/api/recordings")
        self.assertEqual(status, 200)
        self.assertEqual(len(first["recordings"]), 2)

        # 等待后台 ffprobe 完成
        probed_items = {}
        for _ in range(30):
            _, resp = self._req("GET", "/api/recordings")
            probed_items = {r["filename"]: r for r in resp["recordings"]}
            if all(item.get("probed") for item in probed_items.values()):
                break
            time.sleep(0.15)

        self.assertTrue(probed_items["good.mp4"]["probed"])
        self.assertTrue(probed_items["good.mp4"]["media_valid"])
        self.assertEqual(probed_items["good.mp4"]["resolution"], "320x240")
        self.assertEqual(probed_items["good.mp4"]["duration_text"], "00:02")

        self.assertTrue(probed_items["broken.mp4"]["probed"])
        self.assertFalse(probed_items["broken.mp4"]["media_valid"])
        self.assertEqual(format_media_duration(3661), "01:01:01")


if __name__ == "__main__":
    unittest.main()
