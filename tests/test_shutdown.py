import os
import subprocess
import sys
import threading
import time
import unittest

from src.shutdown import ShutdownCoordinator, stop_process_gracefully


class TestGracefulShutdown(unittest.TestCase):
    def test_stop_process_gracefully_via_stdin_q(self):
        # Child script mimics FFmpeg: exits 0 cleanly once it receives 'q' on stdin.
        script = "import sys; data = sys.stdin.readline(); sys.exit(0 if 'q' in data else 2)"
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        rc = stop_process_gracefully(proc, grace_seconds=3.0)
        self.assertEqual(rc, 0)
        self.assertEqual(proc.poll(), 0)

    def test_stop_process_escalates_on_stubborn_process(self):
        # Child ignores stdin and SIGINT/SIGTERM so stop_process_gracefully must kill it.
        script = (
            "import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.15)
        stop_process_gracefully(proc, grace_seconds=0.3, terminate_seconds=0.3)
        self.assertIsNotNone(proc.poll())

    def test_coordinator_drains_workers_and_runs_callbacks_once(self):
        coord = ShutdownCoordinator()
        finished = threading.Event()
        callbacks_called = []

        def worker():
            with coord.track_worker():
                self.assertTrue(coord.wait_stop(2.0))
                time.sleep(0.1)
                finished.set()

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.05)
        self.assertEqual(coord.active_worker_count(), 1)

        self.assertTrue(coord.request_shutdown("signal:SIGTERM"))
        self.assertFalse(coord.request_shutdown("duplicate"))

        res = coord.wait_and_cleanup(
            drain_timeout=3.0,
            stop_callbacks=(lambda: callbacks_called.append("cb1"),),
        )
        t.join(timeout=2.0)

        self.assertTrue(finished.is_set())
        self.assertTrue(res["drained"])
        self.assertEqual(res["remaining_processes"], 0)
        self.assertEqual(callbacks_called, ["cb1"])

        # Idempotent second cleanup
        res2 = coord.wait_and_cleanup(stop_callbacks=(lambda: callbacks_called.append("cb2"),))
        self.assertTrue(res2["already_cleaned"])
        self.assertEqual(callbacks_called, ["cb1"])

    def test_coordinator_cleans_straggler_process_on_timeout(self):
        coord = ShutdownCoordinator()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.PIPE,
        )
        coord.register_process(proc)
        try:
            self.assertEqual(coord.active_process_count(), 1)
            res = coord.wait_and_cleanup(drain_timeout=0.05, ffmpeg_grace=0.3)
            self.assertEqual(res["remaining_processes"], 0)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
