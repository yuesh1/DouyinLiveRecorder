import tempfile
import unittest
from pathlib import Path

from src.watchdog import (
    DiskGuard,
    StallWatchdog,
    format_bitrate,
    measure_output_bytes,
)


class TestWatchdogAndDiskGuard(unittest.TestCase):
    def test_format_bitrate(self):
        self.assertEqual(format_bitrate(0, 10), "0 kbps")
        self.assertEqual(format_bitrate(125_000, 1.0), "1.00 Mbps")
        self.assertEqual(format_bitrate(62_500, 1.0), "500 kbps")

    def test_stall_watchdog_normal_and_stalled(self):
        wd = StallWatchdog(max_zero_ticks=3)

        rate, stalled = wd.sample(1_000_000, 10.0)
        self.assertEqual(rate, "800 kbps")
        self.assertFalse(stalled)

        # Growth resets zero ticks
        rate, stalled = wd.sample(2_000_000, 10.0)
        self.assertEqual(rate, "800 kbps")
        self.assertFalse(stalled)

        # Three consecutive zero ticks trigger stall
        for expected_stalled in (False, False, True):
            rate, stalled = wd.sample(2_000_000, 30.0)
            self.assertEqual(rate, "0 kbps")
            self.assertEqual(stalled, expected_stalled)

    def test_stall_watchdog_handles_segment_rotation_drop(self):
        wd = StallWatchdog(max_zero_ticks=3)
        wd.sample(5_000_000, 10.0)
        # Drop resets baseline cleanly (counts as 1 zero tick)
        _, stalled = wd.sample(500_000, 10.0)
        self.assertFalse(stalled)
        # Subsequent growth above new baseline resets zero ticks
        rate, stalled = wd.sample(1_500_000, 10.0)
        self.assertEqual(rate, "800 kbps")
        self.assertFalse(stalled)
        self.assertEqual(wd.zero_ticks, 0)

    def test_measure_output_bytes_single_and_segmented(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single = root / "live.ts"
            single.write_bytes(b"a" * 1234)
            self.assertEqual(measure_output_bytes(str(single)), 1234)

            (root / "seg_000.ts").write_bytes(b"b" * 1000)
            (root / "seg_001.ts").write_bytes(b"c" * 2500)
            (root / "other_000.ts").write_bytes(b"d" * 9999)
            self.assertEqual(measure_output_bytes(str(root / "seg_%03d.ts")), 3500)

    def test_disk_guard_throttling_and_recovery(self):
        now = [1000.0]
        free = [0.5]
        alerts = []

        guard = DiskGuard(
            free_space_fn=lambda _p: free[0],
            alert_callback=lambda title, msg: alerts.append((title, msg)),
            alert_cooldown=1800.0,
            clock=lambda: now[0],
        )

        res1 = guard.evaluate("/tmp", 1.0, mid_recording=True)
        self.assertEqual(res1.action, "hard_stop")
        self.assertTrue(guard.is_paused)
        self.assertEqual(len(alerts), 1)

        # Within cooldown: still hard_stop, no duplicate alert
        now[0] += 60.0
        res2 = guard.evaluate("/tmp", 1.0, mid_recording=True)
        self.assertEqual(res2.action, "hard_stop")
        self.assertEqual(len(alerts), 1)

        # After cooldown: emits again
        now[0] += 1800.0
        guard.evaluate("/tmp", 1.0, mid_recording=True)
        self.assertEqual(len(alerts), 2)

        # Space recovers -> unpauses and sends immediate recovery notice
        free[0] = 20.0
        res3 = guard.evaluate("/tmp", 1.0, mid_recording=False)
        self.assertEqual(res3.action, "ok")
        self.assertFalse(guard.is_paused)
        self.assertEqual(res3.free_gb, 20.0)
        self.assertEqual(len(alerts), 3)
        self.assertIn("恢复", alerts[-1][0])


if __name__ == "__main__":
    unittest.main()
