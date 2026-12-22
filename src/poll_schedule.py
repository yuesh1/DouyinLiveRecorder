# -*- coding: utf-8 -*-
"""三档分时段智能轮询调度（静默休眠 / 高峰快检 / 常规低谷慢检）。

时段格式支持单个或多个逗号分隔的 ``HH:MM-HH:MM``（允许跨午夜，例如 ``23:30-08:30``）：
- ``休眠时段(不探测)``：如 ``00:30-09:00``，离线等待的直播间暂停探测，正在录制的场次不受影响；
- ``高峰时段``：如 ``12:45-15:45,19:45-23:45``，使用 ``高峰轮询间隔(秒)`` 快速探测；
- 其余清醒时段：使用常规 ``循环时间(秒)`` 慢速巡检，并在临近高峰起点时自动截断休眠以便准点切入高峰。
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
import re
from typing import Any, Dict, Optional, Tuple

_WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*[-~～]\s*(\d{1,2}):(\d{2})$")
_MINUTES_PER_DAY = 24 * 60


def _parse_hhmm(hour_str: str, minute_str: str, *, allow_24: bool) -> int:
    hour = int(hour_str)
    minute = int(minute_str)
    if minute < 0 or minute > 59:
        raise ValueError(f"分钟超出范围: {hour_str}:{minute_str}")
    if hour == 24 and minute == 0 and allow_24:
        return _MINUTES_PER_DAY
    if hour < 0 or hour > 23:
        raise ValueError(f"小时超出范围: {hour_str}:{minute_str}")
    return hour * 60 + minute


def _format_minute(minute: int) -> str:
    if minute == _MINUTES_PER_DAY:
        return "24:00"
    hour, rem = divmod(minute % _MINUTES_PER_DAY, 60)
    return f"{hour:02d}:{rem:02d}"


@dataclass(frozen=True)
class TimeWindow:
    start_minute: int
    end_minute: int

    def contains_minute(self, minute_of_day: int) -> bool:
        m = minute_of_day % _MINUTES_PER_DAY
        if self.start_minute < self.end_minute:
            return self.start_minute <= m < self.end_minute
        return m >= self.start_minute or m < self.end_minute

    def seconds_until_end(self, now: datetime.datetime) -> float:
        cur_sec = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1_000_000.0
        end_sec = self.end_minute * 60.0
        if self.start_minute < self.end_minute:
            diff = end_sec - cur_sec
            return max(0.0, diff)
        # 跨午夜时段（如 23:30-08:30）
        if cur_sec >= self.start_minute * 60.0:
            return max(0.0, (_MINUTES_PER_DAY * 60.0 - cur_sec) + end_sec)
        return max(0.0, end_sec - cur_sec)

    def seconds_until_start(self, now: datetime.datetime) -> float:
        if self.contains_minute(now.hour * 60 + now.minute):
            return 0.0
        cur_sec = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1_000_000.0
        start_sec = self.start_minute * 60.0
        diff = start_sec - cur_sec
        if diff <= 0:
            diff += _MINUTES_PER_DAY * 60.0
        return diff

    def format(self) -> str:
        return f"{_format_minute(self.start_minute)}-{_format_minute(self.end_minute)}"


def parse_time_windows(raw: str) -> Tuple[TimeWindow, ...]:
    """解析逗号/分号分隔的时段字符串，非法输入抛出 ValueError。"""
    text = (raw or "").strip()
    if not text:
        return ()
    if "\r" in text or "\n" in text:
        raise ValueError("时段配置不能包含换行符")
    normalized = text.replace("，", ",").replace("；", ",").replace(";", ",")
    windows = []
    for item in normalized.split(","):
        token = item.strip()
        if not token:
            continue
        match = _WINDOW_RE.match(token)
        if not match:
            raise ValueError(f"时段格式无效: '{token}'，请使用 HH:MM-HH:MM（例如 00:30-09:00）")
        start_m = _parse_hhmm(match.group(1), match.group(2), allow_24=False)
        end_m = _parse_hhmm(match.group(3), match.group(4), allow_24=True)
        if start_m == end_m or (start_m == 0 and end_m == _MINUTES_PER_DAY):
            raise ValueError(f"时段起止时间不能覆盖全天或相同: '{token}'")
        windows.append(TimeWindow(start_minute=start_m, end_minute=end_m))
    return tuple(windows)


def normalize_time_windows(raw: str) -> str:
    """校验并格式化时段配置字符串。"""
    return ",".join(w.format() for w in parse_time_windows(raw))


@dataclass(frozen=True)
class PollSchedule:
    default_interval: int = 120
    peak_interval: int = 120
    quiet_windows: Tuple[TimeWindow, ...] = ()
    peak_windows: Tuple[TimeWindow, ...] = ()

    @classmethod
    def from_raw(
        cls,
        *,
        default_interval: int,
        peak_interval: Optional[int] = None,
        quiet_hours: str = "",
        peak_hours: str = "",
        strict: bool = False,
    ) -> "PollSchedule":
        safe_default = max(10, min(86400, int(default_interval or 120)))
        safe_peak = max(10, min(86400, int(peak_interval if peak_interval is not None else safe_default)))
        try:
            q_wins = parse_time_windows(quiet_hours)
        except ValueError:
            if strict:
                raise
            q_wins = ()
        try:
            p_wins = parse_time_windows(peak_hours)
        except ValueError:
            if strict:
                raise
            p_wins = ()
        return cls(
            default_interval=safe_default,
            peak_interval=safe_peak,
            quiet_windows=q_wins,
            peak_windows=p_wins,
        )

    def _now(self, now: Optional[datetime.datetime]) -> datetime.datetime:
        return now if now is not None else datetime.datetime.now()

    def is_quiet(self, now: Optional[datetime.datetime] = None) -> bool:
        dt = self._now(now)
        minute = dt.hour * 60 + dt.minute
        return any(w.contains_minute(minute) for w in self.quiet_windows)

    def is_peak(self, now: Optional[datetime.datetime] = None) -> bool:
        dt = self._now(now)
        if self.is_quiet(dt):
            return False
        minute = dt.hour * 60 + dt.minute
        return any(w.contains_minute(minute) for w in self.peak_windows)

    def classify(self, now: Optional[datetime.datetime] = None) -> str:
        dt = self._now(now)
        if self.is_quiet(dt):
            return "quiet"
        if self.is_peak(dt):
            return "peak"
        return "normal"

    def effective_interval(self, now: Optional[datetime.datetime] = None) -> int:
        tier = self.classify(now)
        if tier == "peak":
            return self.peak_interval
        return self.default_interval

    def seconds_until_quiet_end(self, now: Optional[datetime.datetime] = None) -> float:
        """返回从当前时刻离开全部静默休眠时段还需多少秒；非休眠返回 0。"""
        dt = self._now(now)
        if not self.is_quiet(dt):
            return 0.0
        total = 0.0
        cursor = dt
        # 最多迭代 16 次防止极端重叠死循环
        for _ in range(16):
            minute = cursor.hour * 60 + cursor.minute
            active_wins = [w for w in self.quiet_windows if w.contains_minute(minute)]
            if not active_wins:
                break
            step = max(w.seconds_until_end(cursor) for w in active_wins)
            if step <= 0:
                step = 60.0
            total += step
            cursor = cursor + datetime.timedelta(seconds=step)
        return total

    def seconds_until_next_peak(self, now: Optional[datetime.datetime] = None) -> Optional[float]:
        if not self.peak_windows:
            return None
        dt = self._now(now)
        return min(w.seconds_until_start(dt) for w in self.peak_windows)

    def next_sleep_seconds(
        self,
        now: Optional[datetime.datetime] = None,
        *,
        active: bool = False,
    ) -> Tuple[float, str]:
        """计算下一次轮询等待秒数与当前档位 ('quiet'|'peak'|'normal')。

        - ``active=True``（正在录制或刚收尾复检）绝不进入休眠等待；
        - 常规时段下若距离下一个高峰起点短于常规间隔，自动截断休眠以准点进入高峰探测。
        """
        dt = self._now(now)
        tier = self.classify(dt)
        if tier == "quiet":
            if active:
                return float(self.default_interval), "normal"
            rem = self.seconds_until_quiet_end(dt)
            return max(1.0, rem), "quiet"
        if tier == "peak":
            return float(self.peak_interval), "peak"
        wait_sec = float(self.default_interval)
        next_peak = self.seconds_until_next_peak(dt)
        if next_peak is not None and 1.0 <= next_peak < wait_sec:
            wait_sec = next_peak
        return wait_sec, "normal"

    def status(self, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        dt = self._now(now)
        tier = self.classify(dt)
        return {
            "mode": tier,
            "effective_interval_seconds": 0 if tier == "quiet" else self.effective_interval(dt),
            "default_interval_seconds": self.default_interval,
            "peak_interval_seconds": self.peak_interval,
            "quiet_hours": ",".join(w.format() for w in self.quiet_windows),
            "peak_hours": ",".join(w.format() for w in self.peak_windows),
            "quiet_remaining_seconds": int(self.seconds_until_quiet_end(dt)) if tier == "quiet" else 0,
        }
