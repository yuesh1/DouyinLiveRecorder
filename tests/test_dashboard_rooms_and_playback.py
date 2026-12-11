# -*- coding: utf-8 -*-
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth


class DashboardRoomsAndPlaybackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_config_path = self.root / "URL_config.ini"
        self.download_dir = self.root / "downloads"
        self.sibling_dir = self.root / "downloads_leak"
        self.static_dir = self.root / "static"
        self.download_dir.mkdir()
        self.sibling_dir.mkdir()
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        self.config_path.write_text(
            "[录制设置]\n"
            "循环时间(秒) = 60\n\n"
            "[推送配置]\n"
            "钉钉推送接口链接 = https://oapi.dingtalk.com/robot/send?access_token=abc\n"
            "server酱SendKey = SCT123456\n"
            "webhook地址 = https://example.com/hook\n",
            encoding="utf-8-sig",
        )
        self.url_config_path.write_text(
            "原画,https://live.douyin.com/111,主播: 主播A\n"
            "超清,https://live.douyin.com/222,主播: 主播B\n",
            encoding="utf-8-sig",
        )

        # 目录穿越测试素材
        (self.download_dir / "note.txt").write_text("plain", encoding="utf-8")
        (self.sibling_dir / "secret.mp4").write_bytes(b"SECRET")
        self.outside_file = self.root / "outside.mp4"
        self.outside_file.write_bytes(b"OUTSIDE")
        os.symlink(self.outside_file, self.download_dir / "symlink.mp4")

        self.stopped_events: list[list[str]] = []
        self.resumed_events: list[list[str]] = []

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
            monitoring_getter=lambda: 2,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(self.download_dir),
            on_urls_stopped=lambda urls: self.stopped_events.append(list(urls)),
            on_urls_resumed=lambda urls: self.resumed_events.append(list(urls)),
        )
        self.server = DashboardServer(self.state, "127.0.0.1", 0, self.static_dir)
        self.server.start()
        self.port = self.server._httpd.server_address[1]

    def tearDown(self) -> None:
        self.server.stop()
        self.tmpdir.cleanup()

    def test_config_filters_webhook_and_push_urls(self) -> None:
        cfg = self.state.read_config()
        self.assertEqual(cfg["录制设置"]["循环时间(秒)"], "60")
        push_cfg = cfg["推送配置"]
        self.assertNotIn("钉钉推送接口链接", push_cfg)
        self.assertNotIn("server酱SendKey", push_cfg)
        self.assertNotIn("webhook地址", push_cfg)

    def test_room_crud_and_callbacks(self) -> None:
        added = self.state.add_room({
            "url": "live.douyin.com/333",
            "anchor": "主播C",
            "quality": "蓝光",
        })
        self.assertEqual(added["url"], "https://live.douyin.com/333")
        self.assertEqual(self.resumed_events[-1], ["https://live.douyin.com/333"])

        with self.assertRaises(ValueError):
            self.state.add_room({"url": "https://live.douyin.com/333"})

        res = self.state.toggle_room_status({"url": "https://live.douyin.com/111"})
        self.assertEqual(res["status"], "paused")
        self.assertEqual(self.stopped_events[-1], ["https://live.douyin.com/111"])

        res = self.state.toggle_room_status({"url": "https://live.douyin.com/111"})
        self.assertEqual(res["status"], "active")
        self.assertEqual(self.resumed_events[-1], ["https://live.douyin.com/111"])

        upd = self.state.update_room({
            "url": "https://live.douyin.com/222",
            "anchor": "新主播B",
            "quality": "高清",
        })
        self.assertEqual(upd["anchor"], "新主播B")
        self.assertEqual(upd["quality"], "高清")

        self.state.delete_room({"url": "https://live.douyin.com/111"})
        self.assertEqual(self.stopped_events[-1], ["https://live.douyin.com/111"])

        batch = self.state.batch_delete_rooms({
            "urls": ["https://live.douyin.com/222", "https://live.douyin.com/333"]
        })
        self.assertEqual(batch["deleted_count"], 2)
        self.assertEqual(
            set(self.stopped_events[-1]),
            {"https://live.douyin.com/222", "https://live.douyin.com/333"},
        )
        self.assertEqual(self.state.list_rooms(), [])

    def test_concurrent_room_mutations_safe(self) -> None:
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                url = f"https://live.douyin.com/concurrent_{idx}"
                self.state.add_room({"url": url, "anchor": f"主播{idx}", "quality": "原画"})
                self.state.toggle_room_status({"url": url})
                self.state.update_room({"url": url, "anchor": f"改名{idx}", "quality": "超清"})
                if idx % 2 == 0:
                    self.state.delete_room({"url": url})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        rooms = self.state.list_rooms()
        urls = {r["url"] for r in rooms}
        self.assertEqual(len(rooms), 8)
        for i in range(12):
            url = f"https://live.douyin.com/concurrent_{i}"
            if i % 2 == 0:
                self.assertNotIn(url, urls)
            else:
                self.assertIn(url, urls)

    def test_path_traversal_and_extension_blocked(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            for path in (
                "/api/video/../config.ini",
                "/api/video/%2e%2e/outside.mp4",
                "/api/video/../downloads_leak/secret.mp4",
                "/api/video/symlink.mp4",
                "/api/video/note.txt",
                "/api/video/stream/../outside.mp4",
            ):
                conn.request("GET", path)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403, f"Expected 403 for {path}, got {resp.status}")
        finally:
            conn.close()

    def test_video_range_head_and_download(self) -> None:
        sub = self.download_dir / "抖音直播" / "测试主播"
        sub.mkdir(parents=True)
        mp4 = sub / "测试视频.mp4"
        mp4.write_bytes(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            encoded_path = "/api/video/%E6%8A%96%E9%9F%B3%E7%9B%B4%E6%92%AD/%E6%B5%8B%E8%AF%95%E4%B8%BB%E6%92%AD/%E6%B5%8B%E8%AF%95%E8%A7%86%E9%A2%91.mp4"

            conn.request("GET", encoded_path, headers={"Range": "bytes=4-9"})
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 206)
            self.assertEqual(body, b"456789")
            self.assertEqual(resp.getheader("Content-Range"), "bytes 4-9/36")

            conn.request("GET", encoded_path, headers={"Range": "bytes=100-200"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 416)
            self.assertEqual(resp.getheader("Content-Range"), "bytes */36")

            conn.request("HEAD", encoded_path)
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body, b"")
            self.assertEqual(resp.getheader("Content-Length"), "36")

            conn.request("GET", encoded_path + "?download=1")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(len(body), 36)
            cd = resp.getheader("Content-Disposition") or ""
            self.assertIn("attachment;", cd)
            self.assertIn("UTF-8''", cd)
        finally:
            conn.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_ts_remux_stream_outputs_fmp4_and_respects_auth(self) -> None:
        ts_file = self.download_dir / "sample.ts"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-f", "mpegts", str(ts_file),
            ],
            check=True,
        )

        # 未开启鉴权时直接返回 fMP4 流
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", "/api/video/stream/sample.ts")
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Type"), "video/mp4")
            self.assertGreater(len(data), 1000)
            self.assertIn(b"ftyp", data[:64])
            self.assertIn(b"moov", data[:4096])
        finally:
            conn.close()

        # 开启 DashboardAuth 后需 Cookie 或 Bearer 才可访问流接口
        auth = DashboardAuth(
            username="admin",
            password="StrongPassword#2026",
            session_file=self.root / "sessions.json",
        )
        self.state.auth = auth
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", "/api/video/stream/sample.ts")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)

            conn.request(
                "POST",
                "/api/auth/login",
                body=json.dumps({"username": "admin", "password": "StrongPassword#2026"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            login_resp = conn.getresponse()
            login_resp.read()
            self.assertEqual(login_resp.status, 200)
            cookie_pair = (login_resp.getheader("Set-Cookie") or "").split(";", 1)[0]
            self.assertTrue(cookie_pair)

            conn.request("HEAD", "/api/video/stream/sample.ts", headers={"Cookie": cookie_pair})
            head_resp = conn.getresponse()
            head_resp.read()
            self.assertEqual(head_resp.status, 200)
            self.assertEqual(head_resp.getheader("Content-Type"), "video/mp4")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
