# -*- coding: utf-8 -*-
import datetime
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config_store import read_basic_settings, update_basic_settings
from src.nas_archive import NasArchive
from src.poll_schedule import PollSchedule, normalize_time_windows, parse_time_windows
from src.wechat_recorder import WechatRecorder


class TestPollSchedule(unittest.TestCase):
    def test_parse_and_normalize_windows(self):
        self.assertEqual(normalize_time_windows(""), "")
        self.assertEqual(
            normalize_time_windows("0:30-9:00，23:45-00:30"),
            "00:30-09:00,23:45-00:30",
        )
        self.assertEqual(normalize_time_windows("12:45-15:45;19:45-23:45"), "12:45-15:45,19:45-23:45")
        self.assertEqual(normalize_time_windows("22:00-24:00"), "22:00-24:00")
        with self.assertRaises(ValueError):
            parse_time_windows("bad-window")
        with self.assertRaises(ValueError):
            parse_time_windows("09:00-09:00")
        with self.assertRaises(ValueError):
            parse_time_windows("25:00-09:00")

    def test_three_tier_classification_and_boundaries(self):
        sched = PollSchedule.from_raw(
            default_interval=300,
            peak_interval=90,
            quiet_hours="00:30-09:00",
            peak_hours="12:45-15:45,19:45-23:45",
            strict=True,
        )

        # 00:15 -> normal (15 min before quiet)
        dt_0015 = datetime.datetime(2026, 12, 23, 0, 15, 0)
        self.assertEqual(sched.classify(dt_0015), "normal")
        self.assertEqual(sched.effective_interval(dt_0015), 300)

        # 01:00 -> quiet (8h = 28800s until 09:00)
        dt_0100 = datetime.datetime(2026, 12, 23, 1, 0, 0)
        self.assertEqual(sched.classify(dt_0100), "quiet")
        wait_q, tier_q = sched.next_sleep_seconds(dt_0100, active=False)
        self.assertEqual(tier_q, "quiet")
        self.assertAlmostEqual(wait_q, 8 * 3600, delta=1.0)

        # 正在录制/活跃场次绝不进入休眠等待
        wait_active, tier_active = sched.next_sleep_seconds(dt_0100, active=True)
        self.assertEqual(tier_active, "normal")
        self.assertEqual(wait_active, 300.0)

        # 12:43 -> normal，但距离 12:45 高峰只有 120s，自动截断休眠以准点切入高峰
        dt_1243 = datetime.datetime(2026, 12, 23, 12, 43, 0)
        wait_pre, tier_pre = sched.next_sleep_seconds(dt_1243, active=False)
        self.assertEqual(tier_pre, "normal")
        self.assertAlmostEqual(wait_pre, 120.0, delta=1.0)

        # 13:00 -> peak (90s)
        dt_1300 = datetime.datetime(2026, 12, 23, 13, 0, 0)
        self.assertEqual(sched.classify(dt_1300), "peak")
        wait_p, tier_p = sched.next_sleep_seconds(dt_1300, active=False)
        self.assertEqual(tier_p, "peak")
        self.assertEqual(wait_p, 90.0)

        # 20:00 -> peak (90s)
        dt_2000 = datetime.datetime(2026, 12, 23, 20, 0, 0)
        self.assertEqual(sched.classify(dt_2000), "peak")

    def test_midnight_crossing_quiet_window(self):
        sched = PollSchedule.from_raw(
            default_interval=300,
            peak_interval=90,
            quiet_hours="23:30-08:30",
            strict=True,
        )
        dt_2345 = datetime.datetime(2026, 12, 22, 23, 45, 0)
        self.assertTrue(sched.is_quiet(dt_2345))
        self.assertAlmostEqual(sched.seconds_until_quiet_end(dt_2345), 8 * 3600 + 45 * 60, delta=1.0)
        dt_0829 = datetime.datetime(2026, 12, 23, 8, 29, 0)
        self.assertTrue(sched.is_quiet(dt_0829))
        self.assertAlmostEqual(sched.seconds_until_quiet_end(dt_0829), 60.0, delta=1.0)
        dt_0830 = datetime.datetime(2026, 12, 23, 8, 30, 0)
        self.assertFalse(sched.is_quiet(dt_0830))

    def test_config_store_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.ini"
            cfg.write_text(
                "[录制设置]\n循环时间(秒) = 120\n\n[推送配置]\n直播状态推送渠道 = server酱\n",
                encoding="utf-8-sig",
            )
            lock = threading.Lock()
            updated = update_basic_settings(
                str(cfg),
                "utf-8-sig",
                lock,
                {
                    "delay_seconds": 300,
                    "peak_delay_seconds": 90,
                    "peak_hours": "12:45-15:45, 19:45-23:45",
                    "quiet_hours": "0:30-9:00",
                },
            )
            self.assertEqual(updated["delay_seconds"], 300)
            self.assertEqual(updated["peak_delay_seconds"], 90)
            self.assertEqual(updated["peak_hours"], "12:45-15:45,19:45-23:45")
            self.assertEqual(updated["quiet_hours"], "00:30-09:00")

            reread = read_basic_settings(str(cfg), "utf-8-sig", lock)
            self.assertEqual(reread["quiet_hours"], "00:30-09:00")
            self.assertEqual(reread["peak_hours"], "12:45-15:45,19:45-23:45")
            self.assertEqual(reread["peak_delay_seconds"], 90)

            with self.assertRaises(ValueError):
                update_basic_settings(str(cfg), "utf-8-sig", lock, {"quiet_hours": "not-a-range"})

    def test_wechat_recorder_skips_idle_rooms_during_quiet_hours(self):
        quiet_sched = PollSchedule.from_raw(
            default_interval=300,
            peak_interval=90,
            quiet_hours="00:00-23:59",
            strict=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            archive = NasArchive(Path(tmp) / "archive", {})
            recorder = WechatRecorder(
                archive,
                "http://wx-channels:2022",
                poll_seconds=60,
                poll_schedule_getter=lambda: quiet_sched,
            )
            try:
                recorder.add_room("acc_quiet", "静默主播")
                with patch.object(recorder, "_fetch_live", return_value=None) as mock_fetch:
                    recorder._cycle()
                    self.assertEqual(mock_fetch.call_count, 0)
            finally:
                recorder._db.close()


if __name__ == "__main__":
    unittest.main()
