# -*- coding: utf-8 -*-
"""平台识别、同平台串行错峰节流与失败指数退避冷却。

目的：
1. 为监控列表与风控统计提供统一的 URL -> 平台名识别（即使房间处于暂停或未检测状态）。
2. 确保同一平台的多个房间串行错峰发起检测请求（例如快手直播间之间自动间隔 10~14 秒），
   避免多房间并发撞击平台风控/滑块。
3. 当某平台连续检测失败时自动施加指数退避冷却（30s -> 60s -> 120s -> 上限 300s），
   一旦检测恢复成功立即清零冷却。
"""

from __future__ import annotations

import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, Optional, Tuple
from urllib.parse import urlparse

__all__ = [
    "PlatformPolicy",
    "PlatformRateLimiter",
    "DEFAULT_PLATFORM_POLICIES",
    "detect_platform",
]


_DOMAIN_PLATFORM_RULES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("douyin.com", "iesdouyin.com"), "抖音直播"),
    (("kuaishou.com", "gifshow.com", "chenzhongtech.com"), "快手直播"),
    (("bilibili.com", "b23.tv"), "B站直播"),
    (("xiaohongshu.com", "xhslink.com"), "小红书直播"),
    (("huya.com",), "虎牙直播"),
    (("douyu.com",), "斗鱼直播"),
    (("yy.com",), "YY直播"),
    (("tiktok.com",), "TikTok直播"),
    (("youtube.com", "youtu.be"), "YouTube直播"),
    (("twitch.tv",), "Twitch直播"),
    (("sooplive.co.kr", "afreecatv.com"), "SOOP"),
    (("chzzk.naver.com",), "CHZZK"),
    (("weibo.com",), "微博直播"),
    (("taobao.com", "m.tb.cn"), "淘宝直播"),
    (("jd.com",), "京东直播"),
    (("acfun.cn",), "AcFun直播"),
    (("cc.163.com",), "网易CC"),
    (("bigo.tv",), "Bigo直播"),
    (("twitcasting.tv",), "TwitCasting"),
)


def detect_platform(url: str) -> str:
    """根据直播间 URL 识别所属平台名称。"""
    raw = (url or "").strip()
    if not raw:
        return "其他平台"
    lower = raw.lower()
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower()
    for domains, name in _DOMAIN_PLATFORM_RULES:
        for dom in domains:
            if host == dom or host.endswith("." + dom) or dom in lower:
                return name
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith(".m3u8") or path_lower.endswith(".flv") or ".m3u8" in lower or ".flv" in lower:
        return "自定义直链"
    return "其他平台"


@dataclass(frozen=True)
class PlatformPolicy:
    min_interval_seconds: float = 1.5
    jitter_seconds: float = 1.0
    backoff_base_seconds: float = 30.0
    backoff_max_seconds: float = 300.0


DEFAULT_PLATFORM_POLICIES: Dict[str, PlatformPolicy] = {
    "快手直播": PlatformPolicy(
        min_interval_seconds=10.0,
        jitter_seconds=4.0,
        backoff_base_seconds=30.0,
        backoff_max_seconds=300.0,
    ),
    "抖音直播": PlatformPolicy(
        min_interval_seconds=3.0,
        jitter_seconds=2.0,
        backoff_base_seconds=20.0,
        backoff_max_seconds=180.0,
    ),
    "小红书直播": PlatformPolicy(
        min_interval_seconds=6.0,
        jitter_seconds=3.0,
        backoff_base_seconds=30.0,
        backoff_max_seconds=240.0,
    ),
}


@dataclass
class _PlatformState:
    lock: threading.Lock
    next_allowed_at: float = 0.0
    failure_streak: int = 0
    last_request_at: float = 0.0


class PlatformRateLimiter:
    """按平台串行化并错峰调度直播间检测，支持失败指数退避与可中断等待。"""

    def __init__(
        self,
        policies: Optional[Dict[str, PlatformPolicy]] = None,
        default_policy: Optional[PlatformPolicy] = None,
        clock: Callable[[], float] = time.monotonic,
        rand_fn: Callable[[float, float], float] = random.uniform,
    ):
        self._policies = dict(DEFAULT_PLATFORM_POLICIES)
        if policies:
            self._policies.update(policies)
        self._default_policy = default_policy or PlatformPolicy()
        self._clock = clock
        self._rand = rand_fn
        self._meta_lock = threading.Lock()
        self._states: Dict[str, _PlatformState] = {}

    def _get_policy(self, platform: str) -> PlatformPolicy:
        return self._policies.get(platform, self._default_policy)

    def _get_state(self, platform: str) -> _PlatformState:
        with self._meta_lock:
            state = self._states.get(platform)
            if state is None:
                state = _PlatformState(lock=threading.Lock())
                self._states[platform] = state
            return state

    @staticmethod
    def _sleep_interruptible(
        duration: float,
        *,
        wait_fn: Optional[Callable[[float], bool]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """等待 duration 秒；若中途被取消/停止则返回 False，正常结束返回 True。"""
        if duration <= 0:
            return not (should_stop and should_stop())
        if wait_fn is not None:
            interrupted = bool(wait_fn(duration))
            if interrupted or (should_stop and should_stop()):
                return False
            return True
        deadline = time.monotonic() + duration
        while True:
            if should_stop and should_stop():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.5, remaining))

    def acquire(
        self,
        platform: str,
        *,
        wait_fn: Optional[Callable[[float], bool]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Optional[str]:
        """获取指定平台的串行错峰锁；返回平台名令牌，若中途被停止/取消则返回 ``None``。"""
        plat = (platform or "其他平台").strip() or "其他平台"
        state = self._get_state(plat)

        acquired = False
        while not acquired:
            if should_stop and should_stop():
                return None
            acquired = state.lock.acquire(timeout=0.5)

        if should_stop and should_stop():
            state.lock.release()
            return None

        now = self._clock()
        wait_seconds = state.next_allowed_at - now
        if wait_seconds > 0:
            ok = self._sleep_interruptible(wait_seconds, wait_fn=wait_fn, should_stop=should_stop)
            if not ok:
                state.lock.release()
                return None

        state.last_request_at = self._clock()
        return plat

    def release(self, token: Optional[str]) -> None:
        """释放 ``acquire`` 返回的平台串行令牌并推进下一次错峰窗口。"""
        if not token:
            return
        state = self._get_state(token)
        policy = self._get_policy(token)
        try:
            jitter = self._rand(0.0, policy.jitter_seconds) if policy.jitter_seconds > 0 else 0.0
            base_next = self._clock() + policy.min_interval_seconds + jitter
            if base_next > state.next_allowed_at:
                state.next_allowed_at = base_next
        finally:
            if state.lock.locked():
                state.lock.release()

    @contextmanager
    def slot(
        self,
        platform: str,
        *,
        wait_fn: Optional[Callable[[float], bool]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Iterator[bool]:
        """获取指定平台的串行错峰执行槽位。

        Yields ``True`` 表示成功拿到执行权；若等待期间收到停止/暂停信号则 yield ``False``。
        """
        token = self.acquire(platform, wait_fn=wait_fn, should_stop=should_stop)
        if token is None:
            yield False
            return
        try:
            yield True
        finally:
            self.release(token)

    def record_success(self, platform: str) -> None:
        """平台检测成功：清零连续失败计数。"""
        plat = (platform or "其他平台").strip() or "其他平台"
        state = self._get_state(plat)
        with self._meta_lock:
            state.failure_streak = 0

    def record_failure(self, platform: str) -> float:
        """平台检测失败：累加连续失败并施加指数退避冷却，返回本次冷却秒数。"""
        plat = (platform or "其他平台").strip() or "其他平台"
        state = self._get_state(plat)
        policy = self._get_policy(plat)
        with self._meta_lock:
            state.failure_streak += 1
            exponent = min(state.failure_streak - 1, 6)
            cooldown = min(policy.backoff_max_seconds, policy.backoff_base_seconds * (2 ** exponent))
            target = self._clock() + cooldown
            if target > state.next_allowed_at:
                state.next_allowed_at = target
            return float(cooldown)

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """返回各平台当前的错峰与冷却状态快照（用于观测/调试）。"""
        now = self._clock()
        out: Dict[str, Dict[str, Any]] = {}
        with self._meta_lock:
            for plat, st in self._states.items():
                policy = self._get_policy(plat)
                out[plat] = {
                    "min_interval_seconds": policy.min_interval_seconds,
                    "failure_streak": st.failure_streak,
                    "cooldown_remaining_seconds": round(max(0.0, st.next_allowed_at - now), 1),
                }
        return out
