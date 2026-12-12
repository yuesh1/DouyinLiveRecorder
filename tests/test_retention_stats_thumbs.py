# -*- coding: utf-8 -*-
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth
from src.retention import RetentionPolicy, execute_retention_cleanup, plan_retention_cleanup


class RetentionStatsAndThumbnailsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_config_path = self.root / "URL_config.ini"
        self.download_dir = self.root / "downloads"
        self.thumb_dir = self.root / "thumbs"
        self.static_dir = self.root / "static"
        self.download_dir.mkdir()
        self.thumb_dir.mkdir()
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        self.config_path.write_text(
            "[录制设置]\n# 保留注释\n循环时间(秒) = 60\n",
            encoding="utf-8-sig",
        )
        self.url_config_path.write_text("", encoding="utf-8-sig")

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
            monitoring_getter=lambda: 0,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(self.download_dir),
            thumb_cache_dir=str(self.thumb_dir),
        )
        self.server = DashboardServer(self.state, "127.0.0.1", 0, self.static_dir)
        self.server.start()
        self.port = self.server._httpd.server_address[1]

    def tearDown(self) -> None:
        self.server.stop()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        req_headers = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, resp_headers, data

    def test_retention_policy_preview_protection_and_execute(self) -> None:
        now = time.time()
        sub = self.download_dir / "douyin" / "主播甲"
        sub.mkdir(parents=True)

        old_file = sub / "old_40d.mp4"
        mid_file = sub / "mid_5d.mp4"
        fresh_file = sub / "writing_now.mp4"
        old_file.write_bytes(b"A" * 1024 * 1024)
        mid_file.write_bytes(b"B" * 1024 * 1024)
        fresh_file.write_bytes(b"C" * 1024 * 1024)

        os.utime(old_file, (now - 40 * 86400, now - 40 * 86400))
        os.utime(mid_file, (now - 5 * 86400, now - 5 * 86400))
        os.utime(fresh_file, (now - 30, now - 30))  # 30 秒前写入，受 10 分钟保护窗口保护

        # 默认策略关闭
        status, _, raw = self._req("GET", "/api/retention")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["policy"]["enabled"])

        # 保存策略并保留注释
        status, _, raw = self._req("POST", "/api/retention", {
            "enabled": True,
            "max_days": 30,
            "max_gb": 0,
            "interval_minutes": 15,
        })
        self.assertEqual(status, 200)
        self.assertIn("# 保留注释", self.config_path.read_text(encoding="utf-8-sig"))

        # 试运行预览（不删文件）
        status, _, raw = self._req("POST", "/api/retention/preview", {"max_days": 30, "max_gb": 0})
        self.assertEqual(status, 200)
        plan = json.loads(raw)["plan"]
        self.assertEqual(plan["candidate_count"], 1)
        self.assertEqual(plan["candidates"][0]["filename"], "old_40d.mp4")
        self.assertTrue(old_file.exists())

        # 按极小体积上限测试保护窗口（fresh_file 绝不能被删）
        tight_plan = plan_retention_cleanup(
            str(self.download_dir),
            RetentionPolicy(enabled=True, max_days=0, max_gb=0.0001),
            now=now,
        )
        cand_names = {c["filename"] for c in tight_plan["candidates"]}
        self.assertIn("old_40d.mp4", cand_names)
        self.assertIn("mid_5d.mp4", cand_names)
        self.assertNotIn("writing_now.mp4", cand_names)

        # 执行 30 天清理：仅删除 old_40d.mp4
        result = execute_retention_cleanup(
            str(self.download_dir),
            RetentionPolicy(enabled=True, max_days=30, max_gb=0),
            now=now,
        )
        self.assertEqual(result["deleted_count"], 1)
        self.assertFalse(old_file.exists())
        self.assertTrue(mid_file.exists())
        self.assertTrue(fresh_file.exists())

    def test_recording_stats_endpoint(self) -> None:
        d1 = self.download_dir / "抖音直播" / "主播A"
        d2 = self.download_dir / "B站直播" / "主播B"
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        (d1 / "a1.mp4").write_bytes(b"0" * 2048)
        (d1 / "a2.ts").write_bytes(b"0" * 4096)
        (d2 / "b1.mp4").write_bytes(b"0" * 1024)

        status, _, raw = self._req("GET", "/api/stats")
        self.assertEqual(status, 200)
        stats = json.loads(raw)["stats"]
        self.assertEqual(stats["total_files"], 3)
        self.assertEqual(stats["today_count"], 3)
        self.assertEqual(stats["recent_7d_count"], 3)
        self.assertEqual(stats["top_anchors"][0]["anchor"], "主播A")
        self.assertEqual(stats["top_anchors"][0]["count"], 2)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_video_thumbnail_generation_caching_traversal_and_auth(self) -> None:
        mp4 = self.download_dir / "thumb_demo.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=1:size=320x180:rate=10",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
            ],
            check=True,
        )

        # 目录穿越被拒绝
        status, _, _ = self._req("GET", "/api/video/thumb/../config.ini")
        self.assertEqual(status, 403)

        # 生成 JPEG 缩略图并缓存
        status, headers, data = self._req("GET", "/api/video/thumb/thumb_demo.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertTrue(data.startswith(b"\xff\xd8\xff"))
        self.assertEqual(len(list(self.thumb_dir.glob("*.jpg"))), 1)

        # 开启鉴权后 Cookie 可访问缩略图，未登录拦截 401
        self.state.auth = DashboardAuth(
            username="admin",
            password="StrongPassword#2026",
            session_file=self.root / "sessions.json",
        )
        self.assertEqual(self._req("GET", "/api/video/thumb/thumb_demo.mp4")[0], 401)
        self.assertEqual(self._req("GET", "/api/stats")[0], 401)
        self.assertEqual(self._req("POST", "/api/retention/run", {})[0], 401)

        status, hdrs, _ = self._req(
            "POST", "/api/auth/login", {"username": "admin", "password": "StrongPassword#2026"}
        )
        self.assertEqual(status, 200)
        cookie_pair = (hdrs.get("Set-Cookie") or "").split(";", 1)[0]

        status, _, data2 = self._req(
            "GET", "/api/video/thumb/thumb_demo.mp4", headers={"Cookie": cookie_pair}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data2.startswith(b"\xff\xd8\xff"))


if __name__ == "__main__":
    unittest.main()
