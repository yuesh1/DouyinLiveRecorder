# -*- coding: utf-8 -*-
"""通用按量短效动态代理 API 插件（开箱支持巨量HTTP / 青果 / 快代理 / 站大爷等）。

设计特性：
1. 短效缓存复用：同一短效 IP 在缓存 TTL 内（默认 240s，适配 5 分钟 IP 留 60s 余量）
   自动复用给同平台错峰轮询的多个房间，最大化省钱。
2. 探测/录流分流：仅用于状态探测（``get_proxy``），开播后的 FFmpeg 录流
   （``get_record_proxy``）自动回退到本机直连或静态代理，避免短效 IP 过期断流。
3. Cookie 防飘 IP：``should_strip_cookies`` 默认返回 True，动态代理探测时自动剥离登录态 Cookie。
4. 额度与异常保护：
   - 线程安全单飞提取（避免多线程并发同时拉多个重复 IP）；
   - 最小提取间隔（默认 10s），避免异常循环刷爆额度；
   - 每日提取上限保护（默认 300 个/天，``PROXY_API_MAX_DAILY_IPS=0`` 不限制）；
   - API 报错/欠费自动进入冷却（默认 60s）并平滑降级回退直连，绝不卡死主循环。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.proxy_provider import ProxyProvider, _mask_proxy_url

_SENSITIVE_QUERY_KEYS = {
    "sign",
    "apikey",
    "api_key",
    "key",
    "secret",
    "token",
    "password",
    "pwd",
    "pass",
    "trade_no",
    "auth",
}

_HOST_PORT_RE = re.compile(r"^(?:[a-zA-Z0-9.-]+|\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})$")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off", "否")


def _redact_api_url(url: str) -> str:
    """脱敏代理提取 API URL 中的敏感查询参数，防止日志/快照泄露密钥。"""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.query:
            return url
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        masked = []
        for k, v in pairs:
            if k.lower() in _SENSITIVE_QUERY_KEYS and v:
                masked.append((k, "***"))
            else:
                masked.append((k, v))
        return urllib.parse.urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(masked),
            "",
        ))
    except Exception:
        return "<redacted-api-url>"


def _format_proxy_entry(
    raw_entry: str,
    *,
    default_scheme: str = "http",
    username: str = "",
    password: str = "",
) -> Tuple[Optional[str], Optional[float]]:
    """把常见代理文本项规范化为标准代理 URL，并提取可选的剩余 TTL（秒）。

    支持格式：
    - ``14.152.70.40:50103``
    - ``14.152.70.40:50103,295``（巨量 ``ip_remain=1`` 带剩余秒数）
    - ``14.152.70.40:50103:user:pass``
    - ``http://user:pass@14.152.70.40:50103`` / ``socks5://...``
    """
    token = (raw_entry or "").strip()
    if not token:
        return None, None

    ttl_hint: Optional[float] = None
    if "," in token and "://" not in token:
        head, tail = token.split(",", 1)
        token = head.strip()
        tail_s = tail.strip()
        if tail_s.isdigit():
            ttl_hint = float(tail_s)

    if "://" in token:
        return token, ttl_hint

    # 支持 ip:port:user:pass 四段格式
    parts = token.split(":")
    if len(parts) == 4 and parts[1].isdigit():
        host, port, u, p = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if host and 1 <= int(port) <= 65535:
            return f"{default_scheme}://{urllib.parse.quote(u)}:{urllib.parse.quote(p)}@{host}:{port}", ttl_hint

    m = _HOST_PORT_RE.match(token)
    if not m:
        return None, None
    port_num = int(m.group(1))
    if not (1 <= port_num <= 65535):
        return None, None

    if username and password:
        return (
            f"{default_scheme}://{urllib.parse.quote(username)}:{urllib.parse.quote(password)}@{token}",
            ttl_hint,
        )
    return f"{default_scheme}://{token}", ttl_hint


def parse_proxy_api_response(
    body: str,
    *,
    default_scheme: str = "http",
    username: str = "",
    password: str = "",
) -> Tuple[str, Optional[float]]:
    """解析国内短效代理 API 的文本或 JSON 返回，返回 ``(proxy_url, ttl_hint_seconds)``。"""
    text = (body or "").strip()
    if not text:
        raise RuntimeError("代理 API 返回空响应")

    if text.startswith("{") or text.startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"代理 API 返回非法 JSON: {text[:120]}") from exc

        if isinstance(payload, dict):
            code = payload.get("code")
            # 常见失败码检测：巨量成功为 200，快代理/部分厂商成功为 0 或 "SUCCESS"
            if code is not None and str(code).upper() not in ("0", "200", "SUCCESS", "OK"):
                msg = payload.get("msg") or payload.get("message") or str(payload)[:120]
                raise RuntimeError(f"代理 API 返回错误 (code={code}): {msg}")

            data = payload.get("data")
            candidates: list[Any] = []
            if isinstance(data, dict):
                for key in ("proxy_list", "list", "ips", "proxies", "items"):
                    val = data.get(key)
                    if isinstance(val, list) and val:
                        candidates = val
                        break
                if not candidates and ("ip" in data or "server" in data):
                    candidates = [data]
            elif isinstance(data, list):
                candidates = data
            elif isinstance(payload.get("proxy_list"), list):
                candidates = payload["proxy_list"]

            for item in candidates:
                if isinstance(item, str):
                    proxy_url, ttl_hint = _format_proxy_entry(
                        item, default_scheme=default_scheme, username=username, password=password
                    )
                    if proxy_url:
                        return proxy_url, ttl_hint
                elif isinstance(item, dict):
                    server = item.get("server") or item.get("proxy")
                    if not server and item.get("ip") and item.get("port"):
                        server = f"{item['ip']}:{item['port']}"
                    if server:
                        u = str(item.get("username") or item.get("user") or username or "")
                        p = str(item.get("password") or item.get("pwd") or password or "")
                        proxy_url, ttl_hint = _format_proxy_entry(
                            str(server), default_scheme=default_scheme, username=u, password=p
                        )
                        if proxy_url:
                            for ttl_key in ("ttl", "ip_remain", "remain", "expire_seconds"):
                                if item.get(ttl_key) is not None:
                                    try:
                                        ttl_hint = float(item[ttl_key])
                                    except (TypeError, ValueError):
                                        pass
                                    break
                            return proxy_url, ttl_hint

            msg = payload.get("msg") or payload.get("message") or text[:120]
            raise RuntimeError(f"代理 API JSON 中未解析到可用代理: {msg}")

        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, str):
                    proxy_url, ttl_hint = _format_proxy_entry(
                        item, default_scheme=default_scheme, username=username, password=password
                    )
                    if proxy_url:
                        return proxy_url, ttl_hint
            raise RuntimeError(f"代理 API 列表响应中无可用代理: {text[:120]}")

    for line in text.splitlines():
        proxy_url, ttl_hint = _format_proxy_entry(
            line, default_scheme=default_scheme, username=username, password=password
        )
        if proxy_url:
            return proxy_url, ttl_hint

    raise RuntimeError(f"代理 API 文本响应无法解析为 ip:port: {text[:120]}")


def _default_http_fetch(url: str, timeout: float) -> str:
    """使用直连（绕过系统代理）调用提取 API，避免 auto_white 把代理 IP 加进白名单。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DouyinLiveRecorder-ProxyPool/1.0"},
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


class ShortTTLApiProxyProvider(ProxyProvider):
    """按量短效动态代理 API 提供器（支持巨量HTTP / 青果 / 快代理 / 站大爷等）。"""

    name = "short-ttl-api"

    def __init__(
        self,
        *,
        api_url: Optional[str] = None,
        target_platforms: Optional[Iterable[str]] = None,
        ttl_seconds: Optional[float] = None,
        min_fetch_interval_seconds: Optional[float] = None,
        api_error_cooldown_seconds: Optional[float] = None,
        max_daily_ips: Optional[int] = None,
        default_scheme: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        strip_cookies: Optional[bool] = None,
        use_for_recording: Optional[bool] = None,
        request_timeout: float = 8.0,
        fallback: Optional[ProxyProvider] = None,
        fetcher: Optional[Callable[[str, float], str]] = None,
        clock: Callable[[], float] = time.monotonic,
        date_provider: Callable[[], str] = lambda: datetime.date.today().isoformat(),
        logger: Any = None,
    ):
        self._api_url = (api_url if api_url is not None else os.environ.get("PROXY_API_URL", "")).strip()
        if not self._api_url:
            raise ValueError("未配置短效代理提取地址（请设置环境变量 PROXY_API_URL）")

        if target_platforms is None:
            raw_plats = os.environ.get("PROXY_POOL_PLATFORMS", "").strip()
            target_platforms = [p.strip() for p in raw_plats.replace("，", ",").split(",") if p.strip()]
        self._target_platforms = {p.strip().lower() for p in target_platforms if p and p.strip()}

        # 5 分钟短效 IP 默认缓存 240s（留 60s 安全余量，防止请求途中过期）
        self._ttl_seconds = max(
            15.0,
            float(ttl_seconds if ttl_seconds is not None else _env_float("PROXY_API_TTL_SECONDS", 240.0)),
        )
        self._min_fetch_interval = max(
            1.0,
            float(
                min_fetch_interval_seconds
                if min_fetch_interval_seconds is not None
                else _env_float("PROXY_API_MIN_FETCH_INTERVAL", 10.0)
            ),
        )
        self._api_error_cooldown = max(
            5.0,
            float(
                api_error_cooldown_seconds
                if api_error_cooldown_seconds is not None
                else _env_float("PROXY_API_ERROR_COOLDOWN", 60.0)
            ),
        )
        self._max_daily_ips = max(
            0,
            int(max_daily_ips if max_daily_ips is not None else _env_int("PROXY_API_MAX_DAILY_IPS", 300)),
        )
        self._default_scheme = (
            default_scheme if default_scheme is not None else os.environ.get("PROXY_API_SCHEME", "http")
        ).strip().lower() or "http"
        self._username = (
            username if username is not None else os.environ.get("PROXY_API_USER", "")
        ).strip()
        self._password = (
            password if password is not None else os.environ.get("PROXY_API_PASS", "")
        ).strip()
        self._strip_cookies = (
            strip_cookies if strip_cookies is not None else _env_bool("PROXY_POOL_STRIP_COOKIES", True)
        )
        self._use_for_recording = (
            use_for_recording
            if use_for_recording is not None
            else _env_bool("PROXY_POOL_USE_FOR_RECORDING", False)
        )
        self._request_timeout = max(2.0, float(request_timeout))
        self._fallback = fallback
        self._fetcher = fetcher or _default_http_fetch
        self._clock = clock
        self._date_provider = date_provider
        self._logger = logger

        self._lock = threading.Lock()
        self._cached_proxy: Optional[str] = None
        self._cached_expires_at: float = 0.0
        self._last_fetch_at: float = -1e9
        self._api_blocked_until: float = 0.0
        self._daily_date: str = self._date_provider()
        self._daily_fetches: int = 0
        self._total_fetches: int = 0
        self._last_error: str = ""
        self._active_proxies: set[str] = set()

    def _matches_target(self, platform: str, url: str) -> bool:
        if not self._target_platforms:
            return True
        plat_l = (platform or "").lower()
        url_l = (url or "").lower()
        return any(tok in plat_l or tok in url_l for tok in self._target_platforms)

    def _roll_daily_counter_locked(self) -> None:
        today = self._date_provider()
        if today != self._daily_date:
            self._daily_date = today
            self._daily_fetches = 0

    def _fallback_probe(self, platform: str, url: str) -> Optional[str]:
        return self._fallback.get_proxy(platform, url) if self._fallback else None

    def get_proxy(self, platform: str, url: str) -> Optional[str]:
        if not self._matches_target(platform, url):
            return self._fallback_probe(platform, url)

        with self._lock:
            now = self._clock()
            self._roll_daily_counter_locked()

            if self._cached_proxy and now < self._cached_expires_at:
                return self._cached_proxy

            if now < self._api_blocked_until:
                return self._fallback_probe(platform, url)

            if self._max_daily_ips > 0 and self._daily_fetches >= self._max_daily_ips:
                msg = f"已触发短效代理每日安全上限 ({self._daily_fetches}/{self._max_daily_ips})，本次回退直连"
                if self._last_error != msg and self._logger:
                    self._logger.warning(msg)
                self._last_error = msg
                return self._fallback_probe(platform, url)

            if (now - self._last_fetch_at) < self._min_fetch_interval:
                return self._fallback_probe(platform, url)

            self._last_fetch_at = now
            try:
                body = self._fetcher(self._api_url, self._request_timeout)
                proxy_url, ttl_hint = parse_proxy_api_response(
                    body,
                    default_scheme=self._default_scheme,
                    username=self._username,
                    password=self._password,
                )
            except Exception as exc:
                self._last_error = str(exc)
                self._api_blocked_until = now + self._api_error_cooldown
                if self._logger:
                    self._logger.warning(
                        f"短效代理提取失败，冷却 {int(self._api_error_cooldown)}s 并回退直连: {exc}"
                    )
                return self._fallback_probe(platform, url)

            effective_ttl = self._ttl_seconds
            if ttl_hint is not None and ttl_hint > 0:
                effective_ttl = min(effective_ttl, max(15.0, ttl_hint - 15.0))

            self._cached_proxy = proxy_url
            self._cached_expires_at = self._clock() + effective_ttl
            self._daily_fetches += 1
            self._total_fetches += 1
            self._last_error = ""
            self._active_proxies.add(proxy_url)
            if len(self._active_proxies) > 64:
                self._active_proxies = {proxy_url}
            if self._logger:
                self._logger.info(
                    f"已提取短效代理 [{platform}]: {_mask_proxy_url(proxy_url)} "
                    f"(缓存 {int(effective_ttl)}s, 今日第 {self._daily_fetches} 次)"
                )
            return proxy_url

    def get_record_proxy(self, platform: str, url: str) -> Optional[str]:
        if self._use_for_recording and self._matches_target(platform, url):
            return self.get_proxy(platform, url)
        return self._fallback.get_record_proxy(platform, url) if self._fallback else None

    def should_strip_cookies(self, platform: str, url: str, proxy_addr: Optional[str]) -> bool:
        if not self._strip_cookies or not proxy_addr:
            return False
        if not self._matches_target(platform, url):
            return False
        with self._lock:
            return proxy_addr == self._cached_proxy or proxy_addr in self._active_proxies

    def report_success(self, platform: str, proxy_addr: Optional[str]) -> None:
        if not proxy_addr:
            return
        with self._lock:
            if proxy_addr == self._cached_proxy:
                self._last_error = ""

    def report_failure(self, platform: str, proxy_addr: Optional[str], reason: str = "") -> None:
        if not proxy_addr:
            return
        with self._lock:
            if proxy_addr == self._cached_proxy:
                self._cached_proxy = None
                self._cached_expires_at = 0.0
                if self._logger:
                    self._logger.info(
                        f"短效代理节点 [{platform}] 已淘汰 ({_mask_proxy_url(proxy_addr)}): {reason[:80]}"
                    )

    def health_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._roll_daily_counter_locked()
            ttl_remaining = round(max(0.0, self._cached_expires_at - now), 1) if self._cached_proxy else 0.0
            return {
                "provider": self.name,
                "api_url": _redact_api_url(self._api_url),
                "target_platforms": sorted(self._target_platforms),
                "cached_proxy": _mask_proxy_url(self._cached_proxy) if self._cached_proxy else None,
                "ttl_remaining_seconds": ttl_remaining,
                "daily_fetches": self._daily_fetches,
                "max_daily_ips": self._max_daily_ips,
                "total_fetches": self._total_fetches,
                "strip_cookies": self._strip_cookies,
                "use_for_recording": self._use_for_recording,
                "api_cooldown_remaining_seconds": round(max(0.0, self._api_blocked_until - now), 1),
                "last_error": self._last_error,
            }
