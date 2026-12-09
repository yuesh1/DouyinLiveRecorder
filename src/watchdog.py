# -*- coding: utf-8 -*-
"""Recording stall watchdog and mid-recording disk space guardrail.

Provides pure, unit-testable state machines for:
1. Detecting hung/stalled live streams (FFmpeg alive with zero bytes written)
   while computing live write bitrate for the Web Dashboard.
2. Checking remaining disk space during active recordings and pausing new
   recordings on a hard redline instead of crashing the whole process.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "StallWatchdog",
    "DiskGuard",
    "DiskCheckResult",
    "format_bitrate",
    "measure_output_bytes",
    "get_free_space_gb",
]

DEFAULT_STALL_CHECK_INTERVAL = 30.0
DEFAULT_STALL_MAX_ZERO_TICKS = 6      # 6 × 30s = 3 minutes zero growth -> stall
DEFAULT_STALL_MAX_RESTARTS = 5
DEFAULT_DISK_CHECK_INTERVAL = 60.0
DEFAULT_DISK_ALERT_COOLDOWN = 1800.0  # 30 minutes


def format_bitrate(delta_bytes: int, elapsed_seconds: float) -> str:
    """Format byte delta over elapsed seconds into human-readable bitrate."""
    if delta_bytes <= 0 or elapsed_seconds <= 0:
        return "0 kbps"
    bps = (delta_bytes * 8.0) / elapsed_seconds
    if bps < 1000:
        return "0 kbps"
    if bps < 1_000_000:
        return f"{bps / 1000:.0f} kbps"
    return f"{bps / 1_000_000:.2f} Mbps"


def measure_output_bytes(output_path: str) -> int:
    """Measure total bytes written for a single file or FFmpeg ``_%03d`` segments.

    Uses ``os.stat`` directly rather than cached directory metadata so actively
    written files report fresh sizes on all platforms.
    """
    if not output_path:
        return 0
    template = Path(output_path)
    parent = template.parent
    if not parent.exists():
        return 0

    if "%03d" in template.name:
        prefix, _, suffix = template.name.partition("%03d")
        pattern = re.compile(rf"{re.escape(prefix)}\d{{3,}}{re.escape(suffix)}")
        total = 0
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if not entry.is_file() or not pattern.fullmatch(entry.name):
                        continue
                    try:
                        total += os.stat(entry.path).st_size
                    except OSError:
                        continue
        except OSError:
            return 0
        return total

    try:
        return os.stat(template).st_size
    except OSError:
        return 0


def get_free_space_gb(path: str) -> float:
    """Return free disk space in GiB for ``path`` (walking up to an existing parent)."""
    target = Path(path).expanduser()
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(target)
    return usage.free / (1024 ** 3)


class StallWatchdog:
    """Pure state machine tracking write progress and detecting stalled streams."""

    def __init__(self, max_zero_ticks: int = DEFAULT_STALL_MAX_ZERO_TICKS) -> None:
        self.max_zero_ticks = max(1, int(max_zero_ticks))
        self._initialized = False
        self._last_bytes = 0
        self._zero_ticks = 0

    @property
    def zero_ticks(self) -> int:
        return self._zero_ticks

    @property
    def last_bytes(self) -> int:
        return self._last_bytes

    def sample(self, total_bytes: int, elapsed_seconds: float) -> tuple[str, bool]:
        """Feed total written bytes and elapsed window; return ``(bitrate, stalled)``."""
        total_bytes = max(0, int(total_bytes))
        if not self._initialized:
            self._initialized = True
            self._last_bytes = total_bytes
            if total_bytes > 0 and elapsed_seconds > 0:
                return format_bitrate(total_bytes, elapsed_seconds), False
            if total_bytes == 0:
                self._zero_ticks = 1
                return "0 kbps", self._zero_ticks >= self.max_zero_ticks
            return "", False

        delta = total_bytes - self._last_bytes
        if delta > 0:
            self._last_bytes = total_bytes
            self._zero_ticks = 0
            return format_bitrate(delta, elapsed_seconds), False

        # Segment rotation or external cleanup reduced total size: reset baseline cleanly.
        if total_bytes < self._last_bytes:
            self._last_bytes = total_bytes
        self._zero_ticks += 1
        return "0 kbps", self._zero_ticks >= self.max_zero_ticks


@dataclass(frozen=True)
class DiskCheckResult:
    action: str       # "ok" | "hard_stop"
    free_gb: float
    threshold_gb: float


class DiskGuard:
    """Monitors free space before and during recordings with throttled alerting."""

    def __init__(
        self,
        *,
        free_space_fn: Callable[[str], float] = get_free_space_gb,
        alert_callback: Callable[[str, str], Any] | None = None,
        alert_cooldown: float = DEFAULT_DISK_ALERT_COOLDOWN,
        clock: Callable[[], float] = time.monotonic,
        logger: Any = None,
    ) -> None:
        self._free_space_fn = free_space_fn
        self._alert_callback = alert_callback
        self._alert_cooldown = max(0.0, float(alert_cooldown))
        self._clock = clock
        self._logger = logger
        self._lock = threading.Lock()
        self._last_alert_at: dict[str, float] = {}
        self._paused = False
        self._last_free_gb: float | None = None

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def last_free_gb(self) -> float | None:
        with self._lock:
            return self._last_free_gb

    def set_alert_callback(self, callback: Callable[[str, str], Any] | None) -> None:
        with self._lock:
            self._alert_callback = callback

    def evaluate(self, path: str, threshold_gb: float, *, mid_recording: bool = False) -> DiskCheckResult:
        """Check remaining space at ``path`` against ``threshold_gb``."""
        limit = max(0.1, float(threshold_gb))
        try:
            free_gb = float(self._free_space_fn(path))
        except OSError as exc:
            if self._logger:
                self._logger.warning(f"磁盘空间检测失败 ({path}): {exc}")
            return DiskCheckResult(action="ok", free_gb=-1.0, threshold_gb=limit)

        with self._lock:
            self._last_free_gb = round(free_gb, 2)
            was_paused = self._paused
            if free_gb < limit:
                self._paused = True
                action = "hard_stop"
            else:
                self._paused = False
                action = "ok"

        if action == "hard_stop":
            reason = "mid_hard_stop" if mid_recording else "pre_hard_stop"
            title = "录制磁盘触及红线，已中止当前写入" if mid_recording else "磁盘空间不足，已暂停新开录制"
            message = (
                f"目录 {path} 剩余空间仅 {free_gb:.2f} GB（低于阈值 {limit:.2f} GB）。"
                f"{'已优雅收尾当前录制并' if mid_recording else '已'}暂停新录制以保护系统与数据库，空间恢复后将自动继续。"
            )
            self._emit_alert(reason, title, message)
        elif was_paused:
            title = "磁盘空间已恢复，自动恢复录制"
            message = f"目录 {path} 剩余空间恢复至 {free_gb:.2f} GB（阈值 {limit:.2f} GB），录制监控已恢复。"
            self._emit_alert("recovered", title, message, force=True)

        return DiskCheckResult(action=action, free_gb=round(free_gb, 2), threshold_gb=limit)

    def _emit_alert(self, reason: str, title: str, message: str, *, force: bool = False) -> None:
        now = self._clock()
        callback = None
        should_send = False
        with self._lock:
            last = self._last_alert_at.get(reason)
            if force or last is None or (now - last) >= self._alert_cooldown:
                self._last_alert_at[reason] = now
                callback = self._alert_callback
                should_send = True
        if not should_send:
            return
        if self._logger:
            log_fn = self._logger.info if reason == "recovered" else self._logger.warning
            log_fn(f"[磁盘护栏] {title}: {message}")
        if callback is not None:
            try:
                callback(title, message)
            except Exception as exc:  # pragma: no cover - defensive
                if self._logger:
                    self._logger.warning(f"磁盘告警推送失败: {exc}")
