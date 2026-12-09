import unittest

from src.cookie_health import (
    CookieHealthMonitor,
    STATE_INVALID,
    STATE_OK,
    STATE_SUSPECT,
)


class TestCookieHealthMonitor(unittest.TestCase):
    def test_active_bilibili_probe_and_transition_alerts(self):
        alerts = []
        responses = [
            {"code": 0, "data": {"isLogin": True, "uname": "alice"}},
            {"code": -101, "data": {"isLogin": False}},
            OSError("network down"),
            {"code": -101, "data": {"isLogin": False}},
            {"code": 0, "data": {"isLogin": True, "uname": "alice"}},
        ]

        def fake_get(_url, _cookie, _timeout):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        monitor = CookieHealthMonitor(
            alert_callback=lambda title, msg: alerts.append((title, msg)),
            http_get_json=fake_get,
        )
        monitor.sync_cookies({"B站直播": "SESSDATA=secret_value_123"})

        # 1. Healthy login -> ok, no alert
        h1 = monitor.probe_bilibili()
        self.assertEqual(h1.state, STATE_OK)
        self.assertEqual(len(alerts), 0)
        self.assertEqual(monitor.alert_count(), 0)

        # 2. Expired login -> invalid, 1 alert
        h2 = monitor.probe_bilibili()
        self.assertEqual(h2.state, STATE_INVALID)
        self.assertEqual(len(alerts), 1)
        self.assertIn("告警", alerts[0][0])
        self.assertEqual(monitor.alert_count(), 1)

        # 3. Transient network error -> must NOT overwrite invalid state
        h3 = monitor.probe_bilibili()
        self.assertEqual(h3.state, STATE_INVALID)
        self.assertEqual(len(alerts), 1)

        # 4. Still invalid -> no duplicate alert
        h4 = monitor.probe_bilibili()
        self.assertEqual(h4.state, STATE_INVALID)
        self.assertEqual(len(alerts), 1)

        # 5. Recovered -> ok + recovery alert
        h5 = monitor.probe_bilibili()
        self.assertEqual(h5.state, STATE_OK)
        self.assertEqual(len(alerts), 2)
        self.assertIn("恢复", alerts[1][0])

        # Snapshot must never leak raw cookie values
        snap = monitor.snapshot()
        self.assertNotIn("secret_value_123", str(snap))

    def test_passive_error_streak_and_recovery(self):
        alerts = []
        monitor = CookieHealthMonitor(
            alert_callback=lambda title, msg: alerts.append((title, msg)),
            error_threshold=3,
        )
        monitor.sync_cookies({"抖音直播": "ttwid=abc"})

        # Failures below threshold do not alert
        monitor.record_outcome("抖音直播", failed=True, error_hint="timeout")
        monitor.record_outcome("抖音直播", failed=True, error_hint="timeout")
        self.assertEqual(len(alerts), 0)

        # 3rd consecutive failure triggers suspect + 1 alert
        monitor.record_outcome("抖音直播", failed=True, error_hint="blocked")
        self.assertEqual(monitor.snapshot()["抖音直播"]["state"], STATE_SUSPECT)
        self.assertEqual(len(alerts), 1)

        # Further failures do not spam
        monitor.record_outcome("抖音直播", failed=True, error_hint="blocked")
        self.assertEqual(len(alerts), 1)

        # Success resets streak and alerts recovery
        monitor.record_outcome("抖音直播", failed=False)
        self.assertEqual(monitor.snapshot()["抖音直播"]["state"], STATE_OK)
        self.assertEqual(len(alerts), 2)

    def test_unconfigured_platform_ignored_and_cleared_removed(self):
        monitor = CookieHealthMonitor(error_threshold=1)
        monitor.record_outcome("快手直播", failed=True)
        self.assertEqual(monitor.snapshot(), {})

        monitor.sync_cookies({"快手直播": "k=v"})
        self.assertIn("快手直播", monitor.snapshot())

        monitor.sync_cookies({})
        self.assertEqual(monitor.snapshot(), {})


if __name__ == "__main__":
    unittest.main()
