# -*- coding: utf-8 -*-
"""Graceful shutdown coordinator and orphan FFmpeg subprocess guard.

Decouples process shutdown state from room-deletion/comment lists so stopping
the recorder never mutates user configuration files, gives active FFmpeg
processes a bounded window to flush and close containers cleanly, and waits for
in-flight recording finalizers (e.g. NAS archive hand-off) before process exit.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

__all__ = ["ShutdownCoordinator", "stop_process_gracefully"]

DEFAULT_FFMPEG_GRACE_SECONDS = 10.0
DEFAULT_TERMINATE_GRACE_SECONDS = 3.0
DEFAULT_DRAIN_TIMEOUT_SECONDS = 20.0


def stop_process_gracefully(
    process: subprocess.Popen[Any],
    *,
    is_windows: bool | None = None,
    grace_seconds: float = DEFAULT_FFMPEG_GRACE_SECONDS,
    terminate_seconds: float = DEFAULT_TERMINATE_GRACE_SECONDS,
    logger: Any = None,
) -> int | None:
    """Ask an FFmpeg subprocess to finalize cleanly, escalating if it hangs.

    1. Send ``q`` on stdin (preferred across OSes so FFmpeg writes trailer/moov);
       fall back to ``SIGINT`` on POSIX if stdin is closed or unavailable.
    2. Wait up to ``grace_seconds`` for normal exit.
    3. Escalate to ``terminate()`` for ``terminate_seconds``.
    4. Escalate to ``kill()`` so no orphan FFmpeg process survives shutdown.
    """
    if process.poll() is not None:
        return process.returncode

    if is_windows is None:
        is_windows = os.name == "nt"

    signaled = False
    if process.stdin is not None:
        try:
            process.stdin.write(b"q\n")
            process.stdin.flush()
            process.stdin.close()
            signaled = True
        except (BrokenPipeError, OSError, ValueError):
            signaled = False

    if not signaled and not is_windows:
        try:
            process.send_signal(signal.SIGINT)
            signaled = True
        except (OSError, ProcessLookupError):
            if process.poll() is not None:
                return process.returncode

    if not signaled:
        try:
            process.terminate()
        except (OSError, ProcessLookupError):
            if process.poll() is not None:
                return process.returncode

    try:
        return process.wait(timeout=max(0.1, grace_seconds))
    except subprocess.TimeoutExpired:
        if logger:
            logger.warning(
                f"FFmpeg 进程 (pid={getattr(process, 'pid', '?')}) 在 {grace_seconds:.1f}s 内未完成封尾，尝试 terminate"
            )

    try:
        process.terminate()
    except (OSError, ProcessLookupError):
        if process.poll() is not None:
            return process.returncode

    try:
        return process.wait(timeout=max(0.1, terminate_seconds))
    except subprocess.TimeoutExpired:
        if logger:
            logger.warning(
                f"FFmpeg 进程 (pid={getattr(process, 'pid', '?')}) 未响应 terminate，强制 kill 防止孤儿进程"
            )

    try:
        process.kill()
        return process.wait(timeout=2.0)
    except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
        return process.poll()


class ShutdownCoordinator:
    """Tracks process shutdown state, active recording workers, and subprocesses."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._processes: dict[int, subprocess.Popen[Any]] = {}
        self._active_workers: int = 0
        self._reason: str = ""
        self._cleaned_up: bool = False

    @property
    def is_shutting_down(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def wait_stop(self, timeout: float) -> bool:
        """Sleep up to ``timeout`` seconds, returning True immediately on shutdown."""
        if timeout <= 0:
            return self._event.is_set()
        return self._event.wait(timeout)

    def request_shutdown(self, reason: str = "signal") -> bool:
        """Idempotently mark the process as shutting down.

        Returns True on the first call, False if shutdown was already requested.
        Safe to invoke from POSIX signal handlers (no heavy I/O).
        """
        already = self._event.is_set()
        if not already:
            self._reason = reason
            self._event.set()
        return not already

    def register_process(self, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._processes[id(process)] = process

    def unregister_process(self, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._processes.pop(id(process), None)

    def active_process_count(self) -> int:
        with self._lock:
            return sum(1 for proc in self._processes.values() if proc.poll() is None)

    def active_worker_count(self) -> int:
        with self._lock:
            return self._active_workers

    @contextmanager
    def track_worker(self):
        """Hold a worker slot while a recording + post-processing finalizer runs."""
        with self._lock:
            self._active_workers += 1
        try:
            yield
        finally:
            with self._condition:
                self._active_workers = max(0, self._active_workers - 1)
                if self._active_workers == 0:
                    self._condition.notify_all()

    def wait_workers(self, timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> bool:
        """Wait until all tracked recording workers finish or timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while self._active_workers > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True

    def wait_and_cleanup(
        self,
        *,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
        ffmpeg_grace: float = DEFAULT_FFMPEG_GRACE_SECONDS,
        stop_callbacks: tuple[Callable[[], Any], ...] = (),
        logger: Any = None,
    ) -> dict[str, Any]:
        """Coordinate graceful shutdown of FFmpeg workers and auxiliary services."""
        with self._lock:
            if self._cleaned_up:
                return {"already_cleaned": True, "drained": True, "remaining_processes": 0}
            self._cleaned_up = True

        self.request_shutdown(self._reason or "cleanup")
        if logger:
            logger.info(
                f"收到停机请求 ({self._reason})，等待活跃录制与归档收尾（最长 {drain_timeout:.0f}s）..."
            )

        drained = self.wait_workers(timeout=drain_timeout)
        if not drained and logger:
            logger.warning(
                f"等待录制线程收尾超时，仍有 {self.active_worker_count()} 个活跃任务，开始强制清理残留 FFmpeg 进程"
            )

        with self._lock:
            stragglers = [p for p in self._processes.values() if p.poll() is None]

        for proc in stragglers:
            stop_process_gracefully(proc, grace_seconds=min(ffmpeg_grace, 5.0), logger=logger)
            self.unregister_process(proc)

        for callback in stop_callbacks:
            try:
                callback()
            except Exception as exc:  # pragma: no cover - defensive cleanup
                if logger:
                    logger.warning(f"停机清理回调执行失败: {exc}")

        remaining = self.active_process_count()
        if logger:
            logger.info(f"优雅停机完成 (drained={drained}, remaining_processes={remaining})")
        return {
            "already_cleaned": False,
            "drained": drained,
            "remaining_processes": remaining,
        }
