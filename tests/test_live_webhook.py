# -*- coding: utf-8 -*-
import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from src.config_store import sanitize_log_line
from src.lifecycle import RoomHealthTracker
from src.live_webhook import (
    LiveSessionWebhookManager,
    build_external_session_id,
    build_recording_url,
)
from src.nas_archive import NasArchive
from src.wechat_recorder import WechatApiError, WechatRecorder, build_wechat_live_url


class _FakeHttpResp:
    def __init__(self, status: int = 200, body: dict | str | None = None):
        self.status = status
        if body is None:
            raw = "{}"
        elif isinstance(body, str):
            raw = body
        else:
            raw = json.dumps(body, ensure_ascii=False)
        self._raw = raw.encode("utf-8")

    def getcode(self):
        return self.status

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _RecordingOpener:
    def __init__(self, responses=None):
        self.requests = []
        self._responses = list(responses or [])

    def open(self, req, timeout=10):
        self.requests.append({
            "url": req.full_url,
            "method": req.get_method(),
            "headers": {k.lower(): v for k, v in req.header_items()},
            "body": json.loads(req.data.decode("utf-8")),
            "timeout": timeout,
        })
        if self._responses:
            nxt = self._responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return _FakeHttpResp(200, {"ok": True})


class TestLiveSessionWebhook(unittest.TestCase):
    def test_build_external_session_id_formats(self):
        ts = datetime.datetime(2026, 12, 16, 20, 0, 5)
        self.assertEqual(
            build_external_session_id("https://live.douyin.com/011011CZ", "抖音直播", started_at=ts),
            "douyin-011011CZ-20261216200005",
        )
        self.assertEqual(
            build_external_session_id("https://live.kuaishou.com/u/Anchor_88", "快手直播", started_at=ts),
            "kuaishou-Anchor_88-20261216200005",
        )
        self.assertEqual(
            build_external_session_id("https://www.xiaohongshu.com/user/profile/5f9988", "小红书直播", started_at=ts),
            "xiaohongshu-5f9988-20261216200005",
        )

    def test_build_recording_url_variants(self):
        self.assertEqual(build_recording_url("罗天行/抖音/clip.mp4", ""), "")
        self.assertEqual(build_recording_url("罗天行/抖音/clip.mp4", "/local/path"), "")
        self.assertEqual(
            build_recording_url("罗天行/抖音/clip 01.mp4", "https://files.example.test/live"),
            "https://files.example.test/live/%E7%BD%97%E5%A4%A9%E8%A1%8C/%E6%8A%96%E9%9F%B3/clip%2001.mp4",
        )
        self.assertEqual(
            build_recording_url("ip/douyin/a.mp4", "https://rec.example.test/download?path="),
            "https://rec.example.test/download?path=ip%2Fdouyin%2Fa.mp4",
        )
        self.assertEqual(
            build_recording_url("ip/douyin/a.mp4", "https://rec.example.test/play/{path}?raw=1"),
            "https://rec.example.test/play/ip/douyin/a.mp4?raw=1",
        )

    def test_started_and_ended_payloads_match_contract_and_deduplicate(self):
        opener = _RecordingOpener()
        secret = "test-webhook-secret-token-998877"
        webhook_url = "https://webhook.example.test/api/webhooks/live-sessions"
        fixed_now = [datetime.datetime(2026, 12, 16, 20, 0, 0)]

        with tempfile.TemporaryDirectory() as tmp:
            mgr = LiveSessionWebhookManager(
                url=webhook_url,
                secret=secret,
                state_file=Path(tmp) / "sessions.json",
                opener=opener,
                sleep_fn=lambda _: None,
                now_fn=lambda: fixed_now[0],
            )
            try:
                sid1 = mgr.on_live_started(
                    "https://live.douyin.com/011011CZ",
                    platform="抖音直播",
                    anchor_name="测试主播",
                    title="晚间精选好物专场",
                )
                # 推进时间后再次触发（含尾斜杠差异）：不得重复发 started，且必须复用旧 externalSessionId
                fixed_now[0] = datetime.datetime(2026, 12, 16, 20, 5, 30)
                sid_dup = mgr.on_live_started(
                    "https://live.douyin.com/011011CZ/",
                    platform="抖音直播",
                    anchor_name="测试主播",
                    title="晚间精选好物专场",
                )
                self.assertEqual(sid1, "douyin-011011CZ-20261216200000")
                self.assertEqual(sid_dup, sid1)

                # 未配置 LIVE_WEBHOOK_RECORDING_BASE_URL 时，ended 不携带无效 recordingUrl
                ended_sid = mgr.on_live_ended("https://live.douyin.com/011011CZ")
                self.assertEqual(ended_sid, sid1)
                # 重复关播回调是幂等无操作
                self.assertIsNone(mgr.on_live_ended("https://live.douyin.com/011011CZ"))

                self.assertTrue(mgr.flush(timeout=3.0))
            finally:
                mgr.stop()

        self.assertEqual(len(opener.requests), 2)

        req_start, req_end = opener.requests
        self.assertEqual(req_start["url"], webhook_url)
        self.assertEqual(req_start["method"], "POST")
        self.assertEqual(req_start["headers"]["authorization"], f"Bearer {secret}")
        self.assertIn("application/json", req_start["headers"]["content-type"])
        self.assertEqual(
            req_start["body"],
            {
                "event": "started",
                "liveUrl": "https://live.douyin.com/011011CZ",
                "title": "晚间精选好物专场",
                "externalSessionId": "douyin-011011CZ-20261216200000",
            },
        )

        self.assertEqual(req_end["url"], webhook_url)
        self.assertEqual(req_end["headers"]["authorization"], f"Bearer {secret}")
        self.assertEqual(
            req_end["body"],
            {
                "event": "ended",
                "liveUrl": "https://live.douyin.com/011011CZ",
                "externalSessionId": "douyin-011011CZ-20261216200000",
            },
        )
        self.assertNotIn("recordingUrl", req_end["body"])

    def test_ended_includes_recording_url_when_base_url_configured(self):
        opener = _RecordingOpener()
        with tempfile.TemporaryDirectory() as tmp:
            dl_root = Path(tmp) / "downloads"
            video_path = dl_root / "罗天行" / "抖音" / "罗天行_2026-12-16_20-00-00.mp4"
            video_path.parent.mkdir(parents=True, exist_ok=True)
            video_path.write_bytes(b"mp4")

            mgr = LiveSessionWebhookManager(
                url="https://webhook.example.test/api/webhooks/live-sessions",
                secret="secret-abc",
                recording_base_url="https://pan.example.test/live",
                opener=opener,
                sleep_fn=lambda _: None,
            )
            try:
                sid = mgr.on_live_started(
                    "https://live.douyin.com/WelcomeManzuo",
                    platform="抖音直播",
                    anchor_name="罗天行",
                    title="",
                )
                mgr.record_output_file(
                    "https://live.douyin.com/WelcomeManzuo",
                    str(video_path),
                    base_dir=str(dl_root),
                )
                mgr.on_live_ended("https://live.douyin.com/WelcomeManzuo")
                self.assertTrue(mgr.flush(timeout=3.0))
            finally:
                mgr.stop()

        self.assertEqual(len(opener.requests), 2)
        # 标题为空时回退为主播名
        self.assertEqual(opener.requests[0]["body"]["title"], "罗天行")
        self.assertEqual(opener.requests[1]["body"]["externalSessionId"], sid)
        self.assertEqual(
            opener.requests[1]["body"]["recordingUrl"],
            "https://pan.example.test/live/%E7%BD%97%E5%A4%A9%E8%A1%8C/%E6%8A%96%E9%9F%B3/"
            "%E7%BD%97%E5%A4%A9%E8%A1%8C_2026-12-16_20-00-00.mp4",
        )

    def test_state_persists_across_restart_without_duplicate_start(self):
        opener1 = _RecordingOpener()
        opener2 = _RecordingOpener()
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "live_webhook_sessions.json"
            mgr1 = LiveSessionWebhookManager(
                url="https://webhook.example.test/api/webhooks/live-sessions",
                secret="secret-restart",
                state_file=state_file,
                opener=opener1,
                sleep_fn=lambda _: None,
            )
            try:
                sid = mgr1.on_live_started(
                    "https://live.douyin.com/011011CZ",
                    platform="抖音直播",
                    title="重启前开播",
                )
                self.assertTrue(mgr1.flush(timeout=3.0))
            finally:
                mgr1.stop()

            self.assertTrue(state_file.is_file())
            self.assertEqual(len(opener1.requests), 1)

            # 模拟容器重启：加载同一状态文件
            mgr2 = LiveSessionWebhookManager(
                url="https://webhook.example.test/api/webhooks/live-sessions",
                secret="secret-restart",
                state_file=state_file,
                opener=opener2,
                sleep_fn=lambda _: None,
            )
            try:
                resumed_sid = mgr2.on_live_started(
                    "https://live.douyin.com/011011CZ",
                    platform="抖音直播",
                    title="重启后仍在直播",
                )
                self.assertEqual(resumed_sid, sid)
                self.assertTrue(mgr2.flush(timeout=3.0))
                # 仍在直播，不补发重复 started
                self.assertEqual(len(opener2.requests), 0)

                ended_sid = mgr2.on_live_ended("https://live.douyin.com/011011CZ")
                self.assertEqual(ended_sid, sid)
                self.assertTrue(mgr2.flush(timeout=3.0))
            finally:
                mgr2.stop()

        self.assertEqual(len(opener2.requests), 1)
        self.assertEqual(opener2.requests[0]["body"]["event"], "ended")
        self.assertEqual(opener2.requests[0]["body"]["externalSessionId"], sid)

    def test_retries_on_5xx_and_no_retry_on_4xx_and_redacts_secret(self):
        secret = "SuperSecretBearerTokenXYZ12345"
        err_502 = urllib.error.HTTPError(
            url="https://webhook.example.test/api/webhooks/live-sessions",
            code=502,
            msg="Bad Gateway",
            hdrs={},
            fp=io.BytesIO(b"upstream unavailable"),
        )
        err_401 = urllib.error.HTTPError(
            url="https://webhook.example.test/api/webhooks/live-sessions",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(f"bad token {secret}".encode("utf-8")),
        )
        opener = _RecordingOpener(responses=[err_502, _FakeHttpResp(200, {"ok": True}), err_401])
        sleeps = []

        mgr = LiveSessionWebhookManager(
            url="https://webhook.example.test/api/webhooks/live-sessions",
            secret=secret,
            max_retries=3,
            opener=opener,
            sleep_fn=sleeps.append,
        )
        try:
            mgr.on_live_started("https://live.douyin.com/011011CZ", platform="抖音直播", title="T1")
            mgr.on_live_ended("https://live.douyin.com/011011CZ")
            self.assertTrue(mgr.flush(timeout=3.0))
            st = mgr.status()
        finally:
            mgr.stop()

        # started: 502 -> 重试 1 次成功（共 2 次）；ended: 401 -> 不重试（共 1 次）
        self.assertEqual(len(opener.requests), 3)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(st["delivered_count"], 1)
        self.assertEqual(st["failed_count"], 1)
        self.assertTrue(st["secret_configured"])
        self.assertNotIn(secret, json.dumps(st, ensure_ascii=False))

        # 验证 config_store 日志脱敏也会遮蔽 Bearer token
        sanitized = sanitize_log_line(f"Authorization: Bearer {secret} status=401")
        self.assertNotIn(secret, sanitized)
        self.assertIn("Bearer ***", sanitized)

    def test_disabled_when_env_url_empty(self):
        opener = _RecordingOpener()
        with patch.dict(os.environ, {"LIVE_WEBHOOK_URL": "", "LIVE_WEBHOOK_SECRET": ""}, clear=False):
            mgr = LiveSessionWebhookManager.from_env(opener=opener)
        self.assertFalse(mgr.enabled)
        self.assertIsNone(mgr.on_live_started("https://live.douyin.com/011011CZ", platform="抖音直播"))
        self.assertIsNone(mgr.on_live_ended("https://live.douyin.com/011011CZ"))
        self.assertEqual(opener.requests, [])
        mgr.stop()

    def test_next_broadcast_after_end_gets_new_session_id(self):
        opener = _RecordingOpener()
        clock = [datetime.datetime(2026, 12, 16, 10, 0, 0)]
        mgr = LiveSessionWebhookManager(
            url="https://webhook.example.test/api/webhooks/live-sessions",
            secret="secret-next",
            opener=opener,
            sleep_fn=lambda _: None,
            now_fn=lambda: clock[0],
        )
        try:
            sid1 = mgr.on_live_started("https://live.douyin.com/011011CZ", platform="抖音直播", title="早场")
            mgr.on_live_ended("https://live.douyin.com/011011CZ")
            clock[0] = datetime.datetime(2026, 12, 16, 20, 0, 0)
            sid2 = mgr.on_live_started("https://live.douyin.com/011011CZ", platform="抖音直播", title="晚场")
            mgr.on_live_ended("https://live.douyin.com/011011CZ")
            self.assertTrue(mgr.flush(timeout=3.0))
        finally:
            mgr.stop()

        self.assertNotEqual(sid1, sid2)
        self.assertEqual(
            [r["body"]["event"] for r in opener.requests],
            ["started", "ended", "started", "ended"],
        )
        self.assertEqual(opener.requests[0]["body"]["externalSessionId"], sid1)
        self.assertEqual(opener.requests[1]["body"]["externalSessionId"], sid1)
        self.assertEqual(opener.requests[2]["body"]["externalSessionId"], sid2)
        self.assertEqual(opener.requests[3]["body"]["externalSessionId"], sid2)

    def test_wechat_recorder_emits_started_and_ended_webhooks(self):
        opener = _RecordingOpener()
        clock = [datetime.datetime(2026, 12, 22, 23, 15, 0)]
        with tempfile.TemporaryDirectory() as tmp:
            archive = NasArchive(Path(tmp) / "archive", {})
            mgr = LiveSessionWebhookManager(
                url="https://webhook.example.test/api/webhooks/live-sessions",
                secret="secret-wx",
                state_file=Path(tmp) / "live_webhook_sessions.json",
                opener=opener,
                sleep_fn=lambda _: None,
                now_fn=lambda: clock[0],
            )
            recorder = WechatRecorder(
                archive,
                "http://wx-channels:2022",
                poll_seconds=60,
                live_webhook=mgr,
            )
            try:
                recorder.add_room("CZ011011", "讲者陈州")
                expected_url = build_wechat_live_url("CZ011011")
                self.assertEqual(expected_url, "https://channels.weixin.qq.com/CZ011011@finder")

                # 首次发现开播 + 重复轮询仍在开播：只发送一次 started
                with patch.object(
                    recorder,
                    "_fetch_live",
                    return_value={"live_id": "live-1001", "started_at": 1766416500, "title": "视频号专场"},
                ), patch.object(recorder, "_submit_job", return_value=None):
                    recorder._poll_room("CZ011011@finder")
                    recorder._poll_room("CZ011011@finder")

                # 上游短暂断连抛错：不得误发 ended
                with patch.object(recorder, "_fetch_live", side_effect=WechatApiError("session disconnected")):
                    with self.assertRaises(WechatApiError):
                        recorder._poll_room("CZ011011@finder")

                # 确认关播：发送一次 ended，并复用同一 externalSessionId
                with patch.object(recorder, "_fetch_live", return_value=None):
                    recorder._poll_room("CZ011011@finder")
                    recorder._poll_room("CZ011011@finder")

                # 再次开播后手动停用房间：应主动补发 ended
                clock[0] = datetime.datetime(2026, 12, 22, 23, 30, 0)
                with patch.object(
                    recorder,
                    "_fetch_live",
                    return_value={"live_id": "live-1002", "started_at": 1766417400, "title": ""},
                ), patch.object(recorder, "_submit_job", return_value=None):
                    recorder._poll_room("CZ011011@finder")
                recorder.set_enabled("CZ011011@finder", False)

                self.assertTrue(mgr.flush(timeout=3.0))
            finally:
                mgr.stop()
                recorder._db.close()

        self.assertEqual(len(opener.requests), 4)
        self.assertEqual(
            [r["body"]["event"] for r in opener.requests],
            ["started", "ended", "started", "ended"],
        )
        self.assertEqual(
            opener.requests[0]["body"],
            {
                "event": "started",
                "liveUrl": "https://channels.weixin.qq.com/CZ011011@finder",
                "title": "视频号专场",
                "externalSessionId": "wechat-CZ011011-finder-20261222231500",
            },
        )
        self.assertEqual(
            opener.requests[1]["body"],
            {
                "event": "ended",
                "liveUrl": "https://channels.weixin.qq.com/CZ011011@finder",
                "externalSessionId": "wechat-CZ011011-finder-20261222231500",
            },
        )
        # 无标题时回退为主播名，且停用房间关闭第二场
        self.assertEqual(opener.requests[2]["body"]["title"], "讲者陈州")
        self.assertEqual(
            opener.requests[3]["body"]["externalSessionId"],
            opener.requests[2]["body"]["externalSessionId"],
        )

    def test_network_and_service_alerts_trigger_with_cooldown_and_recovery(self):
        # 1. RoomHealthTracker: 连续 3 次网络报错告警，冷却期内不重复，恢复后通知
        room_alerts = []
        mono = [100.0]
        tracker = RoomHealthTracker(
            error_alert_threshold=3,
            alert_cooldown=1800.0,
            alert_callback=lambda t, c: room_alerts.append((t, c)),
            monotonic_fn=lambda: mono[0],
        )
        url = "https://live.douyin.com/011011CZ"
        tracker.record_check(url, state="error", platform="抖音直播", error="timeout", anchor="讲者陈州")
        tracker.record_check(url, state="error", platform="抖音直播", error="timeout", anchor="讲者陈州")
        self.assertEqual(len(room_alerts), 0)
        tracker.record_check(url, state="error", platform="抖音直播", error="DNS failure", anchor="讲者陈州")
        self.assertEqual(len(room_alerts), 1)
        self.assertIn("讲者陈州", room_alerts[0][0])
        self.assertIn("DNS failure", room_alerts[0][1])
        # 冷却期内再次报错不刷屏
        mono[0] += 60.0
        tracker.record_check(url, state="error", platform="抖音直播", error="DNS failure", anchor="讲者陈州")
        self.assertEqual(len(room_alerts), 1)
        # 恢复正常后发送恢复通知
        tracker.record_check(url, state="offline", platform="抖音直播", anchor="讲者陈州")
        self.assertEqual(len(room_alerts), 2)
        self.assertIn("已恢复", room_alerts[1][0])

        # 2. LiveSessionWebhookManager: 推送最终失败告警（不泄密钥），后续成功发恢复通知
        wh_alerts = []
        wh_mono = [200.0]
        secret = "WebhookAlertSecret9988"
        opener = _RecordingOpener(
            responses=[
                OSError(f"network down {secret}"),
                OSError(f"network down {secret}"),
                _FakeHttpResp(200, {"ok": True}),
            ]
        )
        mgr = LiveSessionWebhookManager(
            url="https://webhook.example.test/api/webhooks/live-sessions",
            secret=secret,
            max_retries=2,
            opener=opener,
            sleep_fn=lambda _: None,
            alert_callback=lambda t, c: wh_alerts.append((t, c)),
            alert_cooldown=900.0,
            monotonic_fn=lambda: wh_mono[0],
        )
        try:
            mgr.on_live_started("https://live.douyin.com/011011CZ", platform="抖音直播", title="T")
            mgr.on_live_ended("https://live.douyin.com/011011CZ")
            self.assertTrue(mgr.flush(timeout=3.0))
        finally:
            mgr.stop()
        self.assertEqual(len(wh_alerts), 2)
        self.assertIn("Webhook 推送异常", wh_alerts[0][0])
        self.assertNotIn(secret, wh_alerts[0][1])
        self.assertIn("Webhook 推送已恢复", wh_alerts[1][0])

        # 3. WechatRecorder: 多房间同时断连只聚合发 1 条告警，恢复后发恢复通知
        wx_alerts = []
        wx_mono = [300.0]
        with tempfile.TemporaryDirectory() as tmp:
            archive = NasArchive(Path(tmp) / "archive", {})
            recorder = WechatRecorder(
                archive,
                "http://wx-channels:2022",
                poll_seconds=60,
                alert_callback=lambda t, c: wx_alerts.append((t, c)),
                alert_cooldown=1800.0,
                monotonic_fn=lambda: wx_mono[0],
            )
            try:
                recorder.add_room("acc1", "主播一")
                recorder.add_room("acc2", "主播二")
                with patch.object(recorder, "_fetch_live", side_effect=WechatApiError("socket disconnected")):
                    recorder._cycle()
                self.assertEqual(len(wx_alerts), 1)
                self.assertIn("微信视频号连接异常", wx_alerts[0][0])
                # 恢复轮询后触发恢复通知
                with patch.object(recorder, "_fetch_live", return_value=None):
                    recorder._cycle()
                self.assertEqual(len(wx_alerts), 2)
                self.assertIn("微信视频号连接已恢复", wx_alerts[1][0])
            finally:
                recorder._db.close()


if __name__ == "__main__":
    unittest.main()
