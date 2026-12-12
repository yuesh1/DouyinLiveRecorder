# -*- coding: utf-8 -*-
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from src.cookie_health import CookieHealthMonitor
from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth


class DashboardP1FeaturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_config_path = self.root / "URL_config.ini"
        self.download_dir = self.root / "downloads"
        self.log_dir = self.root / "logs"
        self.static_dir = self.root / "static"
        self.download_dir.mkdir()
        self.log_dir.mkdir()
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        self.config_path.write_text(
            "[录制设置]\n"
            "# 重要注释应保留\n"
            "循环时间(秒) = 60\n\n"
            "[Cookie]\n"
            "# 录制抖音必填\n"
            "抖音cookie = old_dy_cookie_value\n"
            "快手cookie =\n",
            encoding="utf-8-sig",
        )
        self.url_config_path.write_text(
            "原画,https://live.douyin.com/1001,主播: 主播一\n"
            "#原画,https://live.douyin.com/1002,主播: 主播二\n",
            encoding="utf-8-sig",
        )

        (self.log_dir / "streamget.log").write_text(
            "2026-12-12 10:00:00.000 | DEBUG    | m:f:1 - normal debug line\n"
            "2026-12-12 10:01:00.000 | WARNING  | m:f:2 - slow stream access_token=SUPERSECRET123\n"
            "2026-12-12 10:02:00.000 | ERROR    | m:f:3 - fail https://user:mypass@nas.local/dav cookie=ttwid=SECRETCOOKIE\n",
            encoding="utf-8",
        )
        (self.log_dir / "PlayURL.log").write_text(
            "2026-12-12 10:03:00.000 | 主播一 开播了 https://stream.example.com/live.flv\n",
            encoding="utf-8",
        )

        self.stopped_events: list[list[str]] = []
        self.resumed_events: list[list[str]] = []
        self.cookie_monitor = CookieHealthMonitor(
            http_get_json=lambda _u, _c, _t: {"code": 0, "data": {"isLogin": True}},
            probe_interval=3600,
            initial_delay=3600,
        )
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
            log_dir=str(self.log_dir),
            cookie_monitor=self.cookie_monitor,
            on_urls_stopped=lambda urls: self.stopped_events.append(list(urls)),
            on_urls_resumed=lambda urls: self.resumed_events.append(list(urls)),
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

    def test_logs_endpoint_filters_and_redacts_secrets(self) -> None:
        status, data = self._req("GET", "/api/logs?file=streamget&level=ALL&lines=100")
        self.assertEqual(status, 200)
        self.assertEqual(data["total_matched"], 3)
        joined = "\n".join(data["lines"])
        self.assertNotIn("SUPERSECRET123", joined)
        self.assertNotIn("mypass", joined)
        self.assertNotIn("SECRETCOOKIE", joined)
        self.assertIn("access_token=***", joined)

        # 级别过滤 ERROR
        status, err_data = self._req("GET", "/api/logs?file=streamget&level=ERROR")
        self.assertEqual(status, 200)
        self.assertEqual(err_data["total_matched"], 1)
        self.assertIn("ERROR", err_data["lines"][0])

        # 切换 PlayURL.log 与关键词过滤
        status, play_data = self._req("GET", "/api/logs?file=playurl&q=live.flv")
        self.assertEqual(status, 200)
        self.assertEqual(play_data["total_matched"], 1)

    def test_batch_import_and_batch_toggle_rooms(self) -> None:
        status, data = self._req("POST", "/api/rooms/batch/import", {
            "quality": "超清",
            "text": (
                "# 注释行跳过\n"
                "https://live.douyin.com/1001\n"  # 重复
                "https://live.douyin.com/2001\n"
                "蓝光,https://live.bilibili.com/320,主播: B站主播\n"
                "not_a_valid_url\n"
            ),
        })
        self.assertEqual(status, 200)
        res = data["result"]
        self.assertEqual(res["added_count"], 2)
        self.assertEqual(res["skipped_count"], 1)
        self.assertEqual(res["error_count"], 1)
        self.assertIn("https://live.douyin.com/2001", self.resumed_events[-1])

        # 批量暂停
        status, pause_data = self._req("POST", "/api/rooms/batch/toggle", {
            "urls": ["https://live.douyin.com/1001", "https://live.douyin.com/2001"],
            "action": "pause",
        })
        self.assertEqual(status, 200)
        self.assertEqual(pause_data["result"]["updated_count"], 2)
        self.assertEqual(
            set(self.stopped_events[-1]),
            {"https://live.douyin.com/1001", "https://live.douyin.com/2001"},
        )

        # 批量恢复
        status, resume_data = self._req("POST", "/api/rooms/batch/toggle", {
            "urls": ["https://live.douyin.com/1002", "https://live.douyin.com/2001"],
            "action": "resume",
        })
        self.assertEqual(status, 200)
        self.assertEqual(resume_data["result"]["updated_count"], 2)

    def test_delete_recordings_safe_and_cleans_empty_parent(self) -> None:
        sub = self.download_dir / "douyin" / "anchorA"
        sub.mkdir(parents=True)
        clip = sub / "clip.mp4"
        clip.write_bytes(b"FAKE_MP4_DATA")

        # 路径穿越被拒绝
        status, _ = self._req("DELETE", "/api/recordings", {"path": "../config.ini"})
        self.assertEqual(status, 400)
        self.assertTrue(self.config_path.exists())

        # 正常删除并清理空子目录，但保留 downloads 根目录
        status, data = self._req("DELETE", "/api/recordings", {"path": "douyin/anchorA/clip.mp4"})
        self.assertEqual(status, 200)
        self.assertEqual(data["result"]["deleted_count"], 1)
        self.assertFalse(clip.exists())
        self.assertFalse(sub.exists())
        self.assertTrue(self.download_dir.exists())

    def test_cookie_hot_update_preserves_comments_and_never_leaks(self) -> None:
        status, data = self._req("POST", "/api/cookies/update", {
            "platform": "抖音直播",
            "cookie": "ttwid=new_hot_updated_cookie_999",
        })
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["configured"])
        self.assertNotIn("new_hot_updated_cookie_999", json.dumps(data))

        raw_cfg = self.config_path.read_text(encoding="utf-8-sig")
        self.assertIn("# 重要注释应保留", raw_cfg)
        self.assertIn("# 录制抖音必填", raw_cfg)
        self.assertIn("抖音cookie = ttwid=new_hot_updated_cookie_999", raw_cfg)

        # /api/cookies/health 返回 platforms 列表但不泄漏明文 Cookie
        status, health = self._req("GET", "/api/cookies/health")
        self.assertEqual(status, 200)
        self.assertNotIn("new_hot_updated_cookie_999", json.dumps(health))
        dy_item = next(p for p in health["platforms"] if p["platform"] == "抖音直播")
        self.assertTrue(dy_item["configured"])

        # 清空 Cookie
        status, cleared = self._req("POST", "/api/cookies/update", {
            "platform": "抖音直播",
            "cookie": "",
        })
        self.assertEqual(status, 200)
        self.assertFalse(cleared["configured"])

    def test_status_reports_disk_usage_and_auth_guards_new_endpoints(self) -> None:
        status, data = self._req("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertIsInstance(data["disk_total_gb"], float)
        self.assertGreater(data["disk_total_gb"], 0)
        self.assertIsInstance(data["disk_used_percent"], float)

        # 开启鉴权后新增接口全部拦截 401
        self.state.auth = DashboardAuth(
            username="admin",
            password="StrongPassword#2026",
            session_file=self.root / "sessions.json",
        )
        self.assertEqual(self._req("GET", "/api/logs")[0], 401)
        self.assertEqual(self._req("DELETE", "/api/recordings", {"path": "a.mp4"})[0], 401)
        self.assertEqual(self._req("POST", "/api/cookies/update", {"platform": "抖音直播", "cookie": "x"})[0], 401)
        self.assertEqual(self._req("POST", "/api/rooms/batch/import", {"text": "https://live.douyin.com/1"})[0], 401)


if __name__ == "__main__":
    unittest.main()
