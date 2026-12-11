# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.lifecycle import RoomLifecycleController, atomic_write_lines


class RoomLifecycleControllerTest(unittest.TestCase):
    def test_delete_and_pause_stop_url_immediately(self) -> None:
        ctrl = RoomLifecycleController()
        url_a = "https://live.douyin.com/aaa"
        url_b = "https://live.douyin.com/bbb"

        ctrl.sync_config_urls(active_urls=[url_a, url_b], commented_urls=[])
        self.assertFalse(ctrl.should_stop_url(url_a))
        self.assertFalse(ctrl.should_stop_url(url_b))

        # 从配置移除 url_b（删除态）
        ctrl.sync_config_urls(active_urls=[url_a], commented_urls=[])
        self.assertFalse(ctrl.should_stop_url(url_a))
        self.assertTrue(ctrl.should_stop_url(url_b))

        # 主动暂停/删除 url_a
        ctrl.mark_stopped([url_a])
        self.assertTrue(ctrl.should_stop_url(url_a))

        # 恢复 url_a
        ctrl.mark_resumed([url_a])
        self.assertFalse(ctrl.should_stop_url(url_a))

    def test_stale_revision_sync_does_not_undo_delete(self) -> None:
        ctrl = RoomLifecycleController()
        url_a = "https://live.douyin.com/aaa"
        ctrl.sync_config_urls(active_urls=[url_a], commented_urls=[])

        snapshot_rev = ctrl.get_revision()
        ctrl.mark_stopped([url_a])
        self.assertTrue(ctrl.should_stop_url(url_a))

        applied = ctrl.sync_config_urls(
            active_urls=[url_a],
            commented_urls=[],
            expected_revision=snapshot_rev,
        )
        self.assertFalse(applied)
        self.assertTrue(ctrl.should_stop_url(url_a))

    def test_shutdown_interrupts_sleep_immediately(self) -> None:
        ctrl = RoomLifecycleController()
        url_a = "https://live.douyin.com/aaa"
        ctrl.sync_config_urls(active_urls=[url_a], commented_urls=[])

        def trigger_shutdown() -> None:
            time.sleep(0.15)
            ctrl.request_shutdown()

        t = threading.Thread(target=trigger_shutdown)
        start = time.monotonic()
        t.start()
        stopped = ctrl.sleep_or_stop(url_a, total_seconds=30, tick=1.0)
        elapsed = time.monotonic() - start
        t.join()

        self.assertTrue(stopped)
        self.assertLess(elapsed, 1.5)
        self.assertTrue(ctrl.should_stop_url(url_a))

    def test_atomic_write_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "URL_config.ini"
            atomic_write_lines(str(target), ["line1\n", "line2\n"], "utf-8-sig")
            self.assertEqual(target.read_text(encoding="utf-8-sig"), "line1\nline2\n")


if __name__ == "__main__":
    unittest.main()
