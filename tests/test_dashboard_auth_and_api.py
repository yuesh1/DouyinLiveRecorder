import datetime
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from src.cookie_health import CookieHealthMonitor
from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth, is_weak_password
from src.watchdog import DiskGuard


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    pass


def _http_request(url: str, *, method: str = "GET", headers: dict | None = None, body: bytes | None = None):
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, dict(err.headers), err.read()
        finally:
            err.close()


class TestDashboardAuthUnit(unittest.TestCase):
    def test_weak_password_detection(self):
        self.assertTrue(is_weak_password("admin"))
        self.assertTrue(is_weak_password("1234567"))
        self.assertFalse(is_weak_password("S3cure!Pass2026"))

    def test_persistence_fingerprint_and_lockout(self):
        now = [10_000.0]
        with tempfile.TemporaryDirectory() as tmp:
            sess_path = Path(tmp) / "sessions.json"
            auth = DashboardAuth(
                username="admin",
                password="StrongPassword!1",
                session_file=sess_path,
                max_attempts=3,
                lockout_seconds=300.0,
                clock=lambda: now[0],
            )
            self.assertTrue(auth.enabled)

            # Wrong password x3 triggers lockout (429)
            _, _, st1 = auth.login("admin", "wrong")
            _, _, st2 = auth.login("admin", "wrong")
            _, _, st3 = auth.login("admin", "wrong")
            self.assertEqual((st1, st2, st3), (401, 401, 429))

            # Even right password blocked during lockout
            tok, _, st4 = auth.login("admin", "StrongPassword!1")
            self.assertIsNone(tok)
            self.assertEqual(st4, 429)

            # Advance past lockout -> login succeeds and persists with 0600 perms
            now[0] += 301.0
            tok, _, st5 = auth.login("admin", "StrongPassword!1")
            self.assertEqual(st5, 200)
            self.assertEqual(len(tok), 64)
            mode = stat.S_IMODE(os.stat(sess_path).st_mode)
            self.assertEqual(mode, 0o600)

            # Reload with SAME credentials restores session
            auth_reloaded = DashboardAuth(
                username="admin",
                password="StrongPassword!1",
                session_file=sess_path,
                clock=lambda: now[0],
            )
            self.assertTrue(auth_reloaded.verify_token(tok))

            # Reload with CHANGED password invalidates all prior sessions
            auth_changed = DashboardAuth(
                username="admin",
                password="NewStrongPassword!2",
                session_file=sess_path,
                clock=lambda: now[0],
            )
            self.assertFalse(auth_changed.verify_token(tok))


class TestDashboardAuthIntegration(unittest.TestCase):
    def _start_server(self, tmp: Path, *, password: str):
        cfg = tmp / "config.ini"
        cfg.write_text("[录制设置]\n循环时间(秒) = 600\n", encoding="utf-8")
        urls = tmp / "URL_config.ini"
        urls.write_text("原画,https://live.douyin.com/123456,主播: Demo\n", encoding="utf-8")
        dl = tmp / "downloads"
        dl.mkdir()
        (dl / "clip.mp4").write_bytes(b"0123456789abcdef")
        static = tmp / "static"
        static.mkdir()
        (static / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        disk_guard = DiskGuard(free_space_fn=lambda _p: 42.5)
        disk_guard.evaluate(str(dl), 1.0)
        cookie_monitor = CookieHealthMonitor()
        cookie_monitor.sync_cookies({"抖音直播": "ttwid=demo"})

        auth = DashboardAuth(
            username="admin",
            password=password,
            session_file=tmp / "dashboard_sessions.json",
        )
        now = datetime.datetime.now()
        state = DashboardState(
            config_path=str(cfg),
            url_config_path=str(urls),
            encoding="utf-8",
            url_file_lock=threading.Lock(),
            recording_lock=threading.Lock(),
            recording_sessions_lock=threading.Lock(),
            recording_state={"序号1 Demo"},
            recording_time={"序号1 Demo": [now, "原画"]},
            recording_sessions={
                "序号1 Demo": {
                    "anchor_name": "Demo",
                    "platform": "抖音直播",
                    "quality": "原画",
                    "record_url": "https://live.douyin.com/123456",
                    "bitrate": "3.20 Mbps",
                    "bytes_written": 10 * 1024 * 1024,
                    "stall_restarts": 1,
                }
            },
            monitoring_getter=lambda: 1,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(dl),
            disk_guard=disk_guard,
            cookie_monitor=cookie_monitor,
            auth=auth,
        )
        server = DashboardServer(state, "127.0.0.1", 0, static)
        server.start()
        port = server._httpd.server_address[1]
        return server, f"http://127.0.0.1:{port}"

    def test_auth_enabled_csrf_protection_and_video_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, base = self._start_server(Path(tmp), password="SuperSecretPassword!99")
            try:
                # Static root HTML stays accessible so login UI can load
                status, _, body = _http_request(f"{base}/")
                self.assertEqual(status, 200)
                self.assertIn(b"ok", body)

                # Unauthenticated API & video calls fail with 401
                for ep in ("/api/status", "/api/rooms", "/api/cookies/health", "/api/video/clip.mp4"):
                    st, _, _ = _http_request(f"{base}{ep}")
                    self.assertEqual(st, 401, f"Expected 401 for {ep}")

                # Auth status reports enabled=True, authenticated=False
                st, _, body = _http_request(f"{base}/api/auth/status")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body), {"enabled": True, "authenticated": False, "username": "admin"})

                # Login succeeds -> returns Bearer token + HttpOnly SameSite=Lax cookie
                st, hdrs, body = _http_request(
                    f"{base}/api/auth/login",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"username": "admin", "password": "SuperSecretPassword!99"}).encode(),
                )
                self.assertEqual(st, 200)
                login_data = json.loads(body)
                token = login_data["token"]
                self.assertTrue(token)
                set_cookie = hdrs.get("Set-Cookie", "")
                self.assertIn("dlr_session=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Lax", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

                # Bearer token grants access to status, live telemetry, and cookies health
                auth_hdr = {"Authorization": f"Bearer {token}"}
                st, _, body = _http_request(f"{base}/api/status", headers=auth_hdr)
                self.assertEqual(st, 200)
                status_data = json.loads(body)
                self.assertTrue(status_data["auth_enabled"])
                self.assertEqual(status_data["disk_free_gb"], 42.5)
                self.assertFalse(status_data["disk_paused"])

                st, _, body = _http_request(f"{base}/api/live", headers=auth_hdr)
                self.assertEqual(st, 200)
                live = json.loads(body)["live"][0]
                self.assertEqual(live["bitrate"], "3.20 Mbps")
                self.assertEqual(live["size_mb"], 10.0)
                self.assertEqual(live["stall_restarts"], 1)

                st, _, body = _http_request(f"{base}/api/cookies/health", headers=auth_hdr)
                self.assertEqual(st, 200)
                self.assertIn("抖音直播", json.loads(body)["cookies"])

                # CSRF protection: Cookie-only MUST NOT work on JSON/mutating APIs
                st, _, _ = _http_request(
                    f"{base}/api/rooms",
                    method="POST",
                    headers={"Cookie": cookie_pair, "Content-Type": "application/json"},
                    body=json.dumps({"url": "https://live.douyin.com/999"}).encode(),
                )
                self.assertEqual(st, 401)

                st, _, _ = _http_request(f"{base}/api/rooms", headers={"Cookie": cookie_pair})
                self.assertEqual(st, 401)

                # Native <video> playback: Cookie-only GET + Range + HEAD work on /api/video/*
                st, _, body = _http_request(
                    f"{base}/api/video/clip.mp4",
                    headers={"Cookie": cookie_pair, "Range": "bytes=0-3"},
                )
                self.assertEqual(st, 206)
                self.assertEqual(body, b"0123")

                st, _, body = _http_request(
                    f"{base}/api/video/clip.mp4",
                    method="HEAD",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(st, 200)
                self.assertEqual(body, b"")

                # Logout revokes token
                st, hdrs, _ = _http_request(
                    f"{base}/api/auth/logout",
                    method="POST",
                    headers={**auth_hdr, "Content-Type": "application/json"},
                    body=b"{}",
                )
                self.assertEqual(st, 200)
                self.assertIn("Max-Age=0", hdrs.get("Set-Cookie", ""))

                st, _, _ = _http_request(f"{base}/api/status", headers=auth_hdr)
                self.assertEqual(st, 401)
                st, _, _ = _http_request(f"{base}/api/video/clip.mp4", headers={"Cookie": cookie_pair})
                self.assertEqual(st, 401)
            finally:
                server.stop()

    def test_auth_disabled_is_backward_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            server, base = self._start_server(Path(tmp), password="")
            try:
                st, _, body = _http_request(f"{base}/api/status")
                self.assertEqual(st, 200)
                self.assertFalse(json.loads(body)["auth_enabled"])

                st, _, body = _http_request(f"{base}/api/video/clip.mp4")
                self.assertEqual(st, 200)
                self.assertEqual(body, b"0123456789abcdef")
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
