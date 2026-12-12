# -*- coding: utf-8 -*-
import asyncio
import configparser
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src import stream
from src.cookie_health import CookieHealthMonitor
from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth
from src.qr_login import QRLoginManager


class _FakeResponse:
    def __init__(self, payload: dict, cookies: dict | None = None, status_code: int = 200):
        self._payload = payload
        self._cookies = cookies or {}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeRequestsSession:
    def __init__(self, responder):
        self.headers = {}
        self.cookies = _SimpleCookieJar()
        self._responder = responder

    def get(self, url, **kwargs):
        resp = self._responder("GET", url, kwargs, self.cookies)
        for k, v in resp._cookies.items():
            self.cookies.set(k, v)
        return resp

    def post(self, url, **kwargs):
        resp = self._responder("POST", url, kwargs, self.cookies)
        for k, v in resp._cookies.items():
            self.cookies.set(k, v)
        return resp


class _SimpleCookie:
    def __init__(self, name: str, value: str):
        self.name = name
        self.value = value


class _SimpleCookieJar:
    def __init__(self):
        self._items: dict[str, str] = {}

    def set(self, name: str, value: str, **kwargs):
        self._items[name] = value

    def __iter__(self):
        return iter(_SimpleCookie(k, v) for k, v in self._items.items())


def _request_json(port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        return resp.status, json.loads(data) if data else {}
    finally:
        conn.close()


class TestQRLoginAndParserResilience(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_path = self.root / "URL_config.ini"
        self.static_dir = self.root / "dashboard"
        self.static_dir.mkdir(parents=True, exist_ok=True)
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        self.config_path.write_text(
            "[录制设置]\n视频保存格式 = ts\n[Cookie]\n抖音cookie = \n快手cookie = \nb站cookie = \n",
            encoding="utf-8",
        )
        self.url_path.write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _start_server(self, *, auth: DashboardAuth | None = None, playwright_ok: bool = True):
        monitor = CookieHealthMonitor()
        state = DashboardState(
            config_path=str(self.config_path),
            url_config_path=str(self.url_path),
            encoding="utf-8",
            url_file_lock=threading.Lock(),
            recording_lock=threading.Lock(),
            recording_sessions_lock=threading.Lock(),
            recording_state=set(),
            recording_time={},
            recording_sessions={},
            monitoring_getter=lambda: 0,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(self.root / "downloads"),
            cookie_monitor=monitor,
            auth=auth,
        )
        state.qr_login = QRLoginManager(
            on_cookie_obtained=lambda platform, cookie: state.update_platform_cookie({"platform": platform, "cookie": cookie}),
            playwright_available_checker=lambda: playwright_ok,
        )
        server = DashboardServer(state, "127.0.0.1", 0, self.static_dir)
        server.start()
        port = server._httpd.server_address[1]
        self.addCleanup(server.stop)
        return server, state, port

    def test_qr_platforms_and_validation(self):
        _, _, port = self._start_server(playwright_ok=False)
        status, data = _request_json(port, "GET", "/api/cookies/qr/platforms")
        self.assertEqual(status, 200)
        by_name = {item["platform"]: item for item in data["platforms"]}
        self.assertFalse(by_name["抖音直播"]["available"])
        self.assertTrue(by_name["快手直播"]["available"])
        self.assertTrue(by_name["B站直播"]["available"])

        # 不支持的平台 -> 400
        status, err = _request_json(port, "POST", "/api/cookies/qr/start", {"platform": "未知平台"})
        self.assertEqual(status, 400)
        self.assertIn("暂不支持", err["error"])

        # Playwright 不可用时抖音扫码 -> 503
        status, err = _request_json(port, "POST", "/api/cookies/qr/start", {"platform": "抖音直播"})
        self.assertEqual(status, 503)
        self.assertIn("Playwright", err["error"])

        # 不存在的会话 -> 404
        status, _ = _request_json(port, "GET", "/api/cookies/qr/status?session_id=nonexistent")
        self.assertEqual(status, 404)

    def test_bilibili_http_qr_flow_saves_cookie_without_leaking(self):
        _, _, port = self._start_server(playwright_ok=True)
        poll_count = {"n": 0}

        def responder(method, url, kwargs, jar):
            if "qrcode/generate" in url:
                return _FakeResponse({
                    "code": 0,
                    "data": {"url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1", "qrcode_key": "k_test"},
                })
            if "qrcode/poll" in url:
                poll_count["n"] += 1
                if poll_count["n"] == 1:
                    return _FakeResponse({"code": 0, "data": {"code": 86090}})
                return _FakeResponse(
                    {"code": 0, "data": {"code": 0}},
                    cookies={"SESSDATA": "secret_bili_sess", "bili_jct": "csrf_xyz"},
                )
            return _FakeResponse({}, cookies={"buvid3": "buvid_123"})

        with patch("src.qr_login.requests.Session", side_effect=lambda: _FakeRequestsSession(responder)):
            status, started = _request_json(port, "POST", "/api/cookies/qr/start", {"platform": "B站直播"})
            self.assertEqual(status, 200)
            sess = started["session"]
            sid = sess["session_id"]
            self.assertTrue(sess["qr_image"].startswith("data:image/svg+xml;base64,"))

            # 轮询直至成功
            final = None
            deadline = time.time() + 10
            while time.time() < deadline:
                s_code, body = _request_json(port, "GET", f"/api/cookies/qr/status?session_id={sid}")
                self.assertEqual(s_code, 200)
                # 绝不能向前端回传明文 Cookie
                self.assertNotIn("secret_bili_sess", json.dumps(body))
                if body["session"]["status"] == "success":
                    final = body["session"]
                    break
                time.sleep(0.2)

            self.assertIsNotNone(final)
            self.assertTrue(final["saved"])

        parser = configparser.ConfigParser()
        parser.read(self.config_path, encoding="utf-8")
        saved_cookie = parser.get("Cookie", "b站cookie")
        self.assertIn("SESSDATA=secret_bili_sess", saved_cookie)
        self.assertIn("buvid3=buvid_123", saved_cookie)

    def test_kuaishou_http_qr_flow_saves_cookie_and_cancel_works(self):
        _, _, port = self._start_server(playwright_ok=True)

        def responder(method, url, kwargs, jar):
            if url == "https://live.kuaishou.com/":
                return _FakeResponse({}, cookies={"did": "web_did_001"})
            if "qr/start" in url:
                return _FakeResponse({
                    "result": 1,
                    "qrLoginToken": "ks_tok",
                    "qrLoginSignature": "ks_sig",
                    "imageData": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
                })
            if "qr/scanResult" in url:
                return _FakeResponse({"result": 1})
            if "qr/acceptResult" in url:
                return _FakeResponse({"result": 1, "qrToken": "ks_accept_tok"})
            if "login/qr/callback" in url:
                return _FakeResponse(
                    {"result": 1, "kuaishou.live.web.st": "st_token_999"},
                    cookies={"passToken": "secret_ks_pass", "userId": "12345"},
                )
            if "rest/infra/sts" in url:
                return _FakeResponse({}, cookies={"kuaishou.live.web_st": "st_token_999", "kuaishou.live.web_ph": "ph_999"})
            return _FakeResponse({})

        with patch("src.qr_login.requests.Session", side_effect=lambda: _FakeRequestsSession(responder)):
            status, started = _request_json(port, "POST", "/api/cookies/qr/start", {"platform": "快手直播"})
            self.assertEqual(status, 200)
            sid = started["session"]["session_id"]
            self.assertTrue(started["session"]["qr_image"].startswith("data:image/png;base64,"))

            final = None
            deadline = time.time() + 10
            while time.time() < deadline:
                s_code, body = _request_json(port, "GET", f"/api/cookies/qr/status?session_id={sid}")
                self.assertEqual(s_code, 200)
                self.assertNotIn("secret_ks_pass", json.dumps(body))
                if body["session"]["status"] == "success":
                    final = body["session"]
                    break
                time.sleep(0.15)

            self.assertIsNotNone(final)
            self.assertTrue(final["saved"])

        parser = configparser.ConfigParser()
        parser.read(self.config_path, encoding="utf-8")
        saved_cookie = parser.get("Cookie", "快手cookie")
        self.assertIn("kuaishou.live.web_st=st_token_999", saved_cookie)
        self.assertIn("did=web_did_001", saved_cookie)

        # 测试取消接口幂等返回
        c_status, c_body = _request_json(port, "POST", "/api/cookies/qr/cancel", {"session_id": sid})
        self.assertEqual(c_status, 200)
        self.assertTrue(c_body["result"]["cancelled"])

    def test_qr_endpoints_require_auth_when_enabled(self):
        auth = DashboardAuth(
            username="admin",
            password="secret-password",
            session_file=self.root / "sessions.json",
        )
        _, _, port = self._start_server(auth=auth, playwright_ok=True)
        for method, path, body in [
            ("GET", "/api/cookies/qr/platforms", None),
            ("GET", "/api/cookies/qr/status?session_id=abc", None),
            ("POST", "/api/cookies/qr/start", {"platform": "快手直播"}),
            ("POST", "/api/cookies/qr/cancel", {"session_id": "abc"}),
        ]:
            status, _ = _request_json(port, method, path, body)
            self.assertEqual(status, 401, f"{method} {path} should require auth")

    def test_kuaishou_stream_url_missing_anchor_name_does_not_crash(self):
        res = asyncio.run(stream.get_kuaishou_stream_url({"type": 2, "is_live": False}, "OD"))
        self.assertEqual(res["anchor_name"], "")
        self.assertFalse(res["is_live"])


if __name__ == "__main__":
    unittest.main()
