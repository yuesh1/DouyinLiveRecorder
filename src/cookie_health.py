# -*- coding: utf-8 -*-
"""Active + passive Cookie health monitoring with state-transition alerting.

- Active probe: periodically checks authoritative login endpoints (e.g. Bilibili
  ``/x/web-interface/nav``) for configured cookies.
- Passive detection: tracks consecutive room-scrape failures per platform across
  all platforms that have a non-empty cookie configured.
- State-transition-only notifications: alerts once when transitioning into
  ``invalid`` / ``suspect`` and once on recovery to ``ok``. Transient network
  errors (``unknown``) never overwrite a previously known conclusion.
- Snapshots never expose raw cookie values.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

__all__ = ["CookieHealth", "CookieHealthMonitor"]

STATE_OK = "ok"
STATE_SUSPECT = "suspect"
STATE_INVALID = "invalid"
STATE_UNKNOWN = "unknown"

BAD_STATES = (STATE_INVALID, STATE_SUSPECT)

DEFAULT_CONSECUTIVE_ERROR_THRESHOLD = 12
DEFAULT_PROBE_INTERVAL_SECONDS = 1800.0  # 30 minutes
DEFAULT_INITIAL_DELAY_SECONDS = 60.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0

_BILIBILI_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@dataclass
class CookieHealth:
    platform: str
    state: str
    reason: str
    checked_at: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _cookie_digest(cookie: str) -> str:
    return hashlib.sha256(cookie.encode("utf-8", "ignore")).hexdigest()


def _default_http_get_json(url: str, cookie: str, timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _DEFAULT_USER_AGENT,
            "Cookie": cookie,
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read().decode("utf-8", errors="replace")
        return json.loads(payload)


def _state_label(state: str) -> str:
    return {
        STATE_INVALID: "已失效",
        STATE_SUSPECT: "疑似失效",
        STATE_OK: "正常",
    }.get(state, "未知")


class CookieHealthMonitor:
    """Tracks platform Cookie health via active probes and passive error streaks."""

    def __init__(
        self,
        *,
        alert_callback: Callable[[str, str], Any] | None = None,
        http_get_json: Callable[[str, str, float], dict[str, Any]] = _default_http_get_json,
        error_threshold: int = DEFAULT_CONSECUTIVE_ERROR_THRESHOLD,
        probe_interval: float = DEFAULT_PROBE_INTERVAL_SECONDS,
        initial_delay: float = DEFAULT_INITIAL_DELAY_SECONDS,
        logger: Any = None,
    ) -> None:
        self._alert_callback = alert_callback
        self._http_get_json = http_get_json
        self._error_threshold = max(1, int(error_threshold))
        self._probe_interval = max(10.0, float(probe_interval))
        self._initial_delay = max(0.0, float(initial_delay))
        self._logger = logger

        self._lock = threading.RLock()
        self._cookies: dict[str, str] = {}
        self._cookie_digests: dict[str, str] = {}
        self._health: dict[str, CookieHealth] = {}
        self._error_streaks: dict[str, int] = {}

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def set_alert_callback(self, callback: Callable[[str, str], Any] | None) -> None:
        with self._lock:
            self._alert_callback = callback

    def sync_cookies(self, cookies_by_platform: dict[str, str]) -> list[str]:
        """Refresh configured platform cookies; return platforms whose cookie changed."""
        changed: list[str] = []
        with self._lock:
            normalized = {
                platform: (value or "").strip()
                for platform, value in (cookies_by_platform or {}).items()
                if (value or "").strip()
            }
            # Remove platforms whose cookies were cleared.
            for removed in set(self._cookies) - set(normalized):
                self._cookies.pop(removed, None)
                self._cookie_digests.pop(removed, None)
                self._health.pop(removed, None)
                self._error_streaks.pop(removed, None)

            for platform, cookie in normalized.items():
                digest = _cookie_digest(cookie)
                prev_digest = self._cookie_digests.get(platform)
                self._cookies[platform] = cookie
                if prev_digest != digest:
                    self._cookie_digests[platform] = digest
                    self._error_streaks[platform] = 0
                    self._health[platform] = CookieHealth(
                        platform=platform,
                        state=STATE_UNKNOWN,
                        reason="Cookie 已更新，等待检测" if prev_digest else "尚未检测",
                        checked_at=_now_str(),
                    )
                    if prev_digest is not None:
                        changed.append(platform)
        if changed:
            threading.Thread(
                target=self._probe_platforms,
                args=(changed,),
                name="cookie-health-refresh",
                daemon=True,
            ).start()
        return changed

    def start(self) -> None:
        """Start periodic active health probing (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="cookie-health", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop periodic active health probing."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def _loop(self) -> None:
        if self._stop_event.wait(self._initial_delay):
            return
        while not self._stop_event.is_set():
            self.run_active_probes()
            if self._stop_event.wait(self._probe_interval):
                return

    def run_active_probes(self) -> None:
        """Probe all configured platforms that support authoritative checks."""
        with self._lock:
            platforms = list(self._cookies.keys())
        self._probe_platforms(platforms)

    def _probe_platforms(self, platforms: list[str]) -> None:
        for platform in platforms:
            if self._stop_event.is_set():
                return
            if platform == "B站直播":
                self.probe_bilibili()

    def probe_bilibili(self) -> CookieHealth | None:
        """Authoritatively verify Bilibili SESSDATA via ``/x/web-interface/nav``."""
        with self._lock:
            cookie = self._cookies.get("B站直播", "")
        if not cookie:
            return None
        try:
            payload = self._http_get_json(_BILIBILI_NAV_URL, cookie, DEFAULT_HTTP_TIMEOUT_SECONDS)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return self._set_health("B站直播", STATE_UNKNOWN, f"探活请求异常: {exc}")

        if not isinstance(payload, dict):
            return self._set_health("B站直播", STATE_UNKNOWN, "探活返回非 JSON 对象")

        data = payload.get("data")
        is_login = isinstance(data, dict) and bool(data.get("isLogin"))
        code = payload.get("code")
        if code == 0 and is_login:
            uname = str(data.get("uname") or "").strip()
            reason = f"登录态有效 ({uname})" if uname else "登录态有效"
            return self._set_health("B站直播", STATE_OK, reason)
        if code in (0, -101) and not is_login:
            return self._set_health("B站直播", STATE_INVALID, "B站接口返回未登录 (isLogin=false)，Cookie 已失效")
        return self._set_health("B站直播", STATE_UNKNOWN, f"B站接口返回状态码 {code}")

    def record_outcome(self, platform: str, *, failed: bool, error_hint: str = "") -> None:
        """Record a room-scrape outcome for passive consecutive-error detection."""
        with self._lock:
            if platform not in self._cookies:
                return
            if not failed:
                self._error_streaks[platform] = 0
                current = self._health.get(platform)
                if current is None or current.state in (STATE_SUSPECT, STATE_UNKNOWN):
                    self._set_health(platform, STATE_OK, "平台监控接口响应正常")
                return

            streak = self._error_streaks.get(platform, 0) + 1
            self._error_streaks[platform] = streak
            threshold = self._error_threshold

        if streak == threshold:
            suffix = f"（最近错误: {error_hint[:80]}）" if error_hint else ""
            self._set_health(
                platform,
                STATE_SUSPECT,
                f"监控接口连续 {threshold} 次报错，Cookie 可能已失效或触发风控{suffix}",
            )

    def _set_health(self, platform: str, state: str, reason: str) -> CookieHealth:
        alert_title = ""
        alert_message = ""
        callback = None

        with self._lock:
            prev = self._health.get(platform)
            prev_state = prev.state if prev is not None else STATE_UNKNOWN

            # Transient network errors ("unknown") never erase an existing conclusion.
            if state == STATE_UNKNOWN and prev is not None and prev_state != STATE_UNKNOWN:
                return prev

            health = CookieHealth(
                platform=platform,
                state=state,
                reason=reason,
                checked_at=_now_str(),
            )
            self._health[platform] = health

            prev_bad = prev_state in BAD_STATES
            now_bad = state in BAD_STATES
            if now_bad and not prev_bad:
                alert_title = f"Cookie 告警 - {platform}"
                alert_message = (
                    f"平台 [{platform}] 的 Cookie {_state_label(state)}：{reason}。"
                    "请尽快更新 config.ini 中对应平台的 Cookie，以免影响录制或画质。"
                )
                callback = self._alert_callback
            elif not now_bad and prev_bad:
                alert_title = f"Cookie 恢复 - {platform}"
                alert_message = f"平台 [{platform}] 的 Cookie 已恢复正常，录制监测不受影响。"
                callback = self._alert_callback

        if alert_title:
            if self._logger:
                log_fn = self._logger.warning if state in BAD_STATES else self._logger.info
                log_fn(f"[Cookie健康] {alert_title}: {alert_message}")
            if callback is not None:
                try:
                    callback(alert_title, alert_message)
                except Exception as exc:  # pragma: no cover - defensive
                    if self._logger:
                        self._logger.warning(f"Cookie 健康告警推送失败: {exc}")

        return health

    def snapshot(self) -> dict[str, dict[str, str]]:
        """Return safe health snapshots for all platforms with configured cookies."""
        with self._lock:
            result: dict[str, dict[str, str]] = {}
            for platform in sorted(self._cookies):
                health = self._health.get(platform)
                if health is None:
                    health = CookieHealth(platform=platform, state=STATE_UNKNOWN, reason="尚未检测", checked_at="")
                result[platform] = health.to_dict()
            return result

    def alert_count(self) -> int:
        """Count platforms currently in ``invalid`` or ``suspect`` state."""
        with self._lock:
            return sum(
                1
                for platform in self._cookies
                if (h := self._health.get(platform)) is not None and h.state in BAD_STATES
            )
