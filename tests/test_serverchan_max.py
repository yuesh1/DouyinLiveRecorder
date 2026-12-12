# -*- coding: utf-8 -*-
import configparser
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import msg_push
from src.config_store import read_basic_settings, sanitize_log_line, update_basic_settings


class _FakeHttpResp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestServerChanMaxPush(unittest.TestCase):
    def test_max_sendkey_routes_to_v1_bearer_json_api(self):
        captured = {}

        def fake_open(req, timeout=10):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHttpResp({"pushid": "401", "message_id": "401"})

        key = "scx-98765-AbCdEfGhIjKlMnOpQrStUvWx"
        with patch.object(msg_push.opener, "open", side_effect=fake_open):
            res = msg_push.server_chan(key, "开播通知", "**讲者陈州** 正在直播", short="主播开播", tags=["抖音", "开播"])

        self.assertEqual(len(res["success"]), 1)
        self.assertEqual(len(res["error"]), 0)
        self.assertNotIn(key, res["success"][0])
        self.assertEqual(captured["url"], "https://98765.max.ft07.com/v1/send")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["headers"]["authorization"], f"Bearer {key}")
        self.assertIn("application/json", captured["headers"]["content-type"])
        self.assertEqual(captured["body"]["title"], "开播通知")
        self.assertEqual(captured["body"]["desp"], "**讲者陈州** 正在直播")
        self.assertEqual(captured["body"]["short"], "主播开播")
        self.assertEqual(captured["body"]["tags"], ["抖音", "开播"])

    def test_max_full_url_also_routes_to_v1_api(self):
        captured = {}

        def fake_open(req, timeout=10):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _FakeHttpResp({"pushid": "402", "message_id": "402"})

        raw_key = "scx-12345-1234567890abcdef12345678"
        full_url = f"https://12345.max.ft07.com/send/{raw_key}.send"
        with patch.object(msg_push.opener, "open", side_effect=fake_open):
            res = msg_push.server_chan(full_url, "测试", "正文")

        self.assertEqual(len(res["success"]), 1)
        self.assertEqual(captured["url"], "https://12345.max.ft07.com/v1/send")
        self.assertEqual(captured["headers"]["authorization"], f"Bearer {raw_key}")

    def test_sc3_and_turbo_backward_compatible(self):
        urls = []

        def fake_open(req, timeout=10):
            urls.append(req.full_url)
            return _FakeHttpResp({"code": 0, "message": "ok"})

        with patch.object(msg_push.opener, "open", side_effect=fake_open):
            r_sc3 = msg_push.server_chan("sctp54321tTokenHere123", "标题", "内容")
            r_turbo = msg_push.server_chan("SCT99999LegacyToken", "标题", "内容")

        self.assertEqual(len(r_sc3["success"]), 1)
        self.assertEqual(len(r_turbo["success"]), 1)
        self.assertEqual(urls[0], "https://54321.push.ft07.com/send/sctp54321tTokenHere123.send")
        self.assertEqual(urls[1], "https://sctapi.ftqq.com/SCT99999LegacyToken.send")

    def test_max_http_error_masks_key_and_reports_reason(self):
        key = "scx-10001-SecretTokenShouldNeverLeak99"
        err = urllib.error.HTTPError(
            url="https://10001.max.ft07.com/v1/send",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(json.dumps({"error": "invalid_key", "message": "无效的 SendKey"}).encode("utf-8")),
        )
        with patch.object(msg_push.opener, "open", side_effect=err):
            res = msg_push.server_chan(key, "测试", "内容")

        self.assertEqual(len(res["success"]), 0)
        self.assertEqual(len(res["error"]), 1)
        self.assertIn("无效的 SendKey", res["error"][0])
        self.assertNotIn("SecretTokenShouldNeverLeak99", res["error"][0])

    def test_basic_settings_serverchan_key_hot_update_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.ini"
            cfg.write_text(
                "[录制设置]\n循环时间(秒) = 180\n[推送配置]\n直播状态推送渠道 =\nserver酱SendKey =\n",
                encoding="utf-8",
            )
            lock = threading.Lock()
            key = "scx-77889-MySuperSecretMaxKey123456"

            updated = update_basic_settings(
                str(cfg),
                "utf-8",
                lock,
                {"push_channels": "server酱", "server_chan_key": key},
                test_push_available=True,
            )
            self.assertTrue(updated["server_chan_configured"])
            self.assertEqual(updated["server_chan_mode"], "Max")
            self.assertNotIn(key, json.dumps(updated))

            # 修改其它参数且不传 server_chan_key，必须保留原密钥
            updated2 = update_basic_settings(
                str(cfg),
                "utf-8",
                lock,
                {"delay_seconds": 240},
                test_push_available=True,
            )
            self.assertTrue(updated2["server_chan_configured"])
            parser = configparser.RawConfigParser()
            parser.read(cfg, encoding="utf-8")
            self.assertEqual(parser.get("推送配置", "server酱SendKey"), key)

            # 日志脱敏必须遮蔽 scx- 密钥
            redacted = sanitize_log_line(f"push failed with key {key} done")
            self.assertNotIn("MySuperSecretMaxKey123456", redacted)
            self.assertIn("scx-***", redacted)

            # 明确清除密钥
            cleared = update_basic_settings(
                str(cfg),
                "utf-8",
                lock,
                {"clear_server_chan_key": True},
                test_push_available=True,
            )
            self.assertFalse(cleared["server_chan_configured"])
            self.assertEqual(read_basic_settings(str(cfg), "utf-8", lock)["server_chan_mode"], "")


if __name__ == "__main__":
    unittest.main()
