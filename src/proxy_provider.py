# -*- coding: utf-8 -*-
"""代理池插件扩展接口（ProxyProvider）。

设计目标：
- 默认实现 ``StaticProxyProvider`` 100% 兼容现有 ``config.ini`` 中的静态代理设置，零额外开销。
- 内置 ``RotatingListProxyProvider`` 支持多代理轮询与单节点失败冷却（通过环境变量
  ``PROXY_POOL_URLS`` + 可选 ``PROXY_POOL_PLATFORMS`` 即可开箱即用）。
- 预留标准化插件加载机制：通过环境变量 ``PROXY_PROVIDER_PLUGIN`` 指定任意自定义插件类
  （例如 ``plugins.proxy.my_pool:MyProxyPool``），主循环无需任何改动即可无缝接入外部代理池 API。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

__all__ = [
    "ProxyProvider",
    "StaticProxyProvider",
    "RotatingListProxyProvider",
    "load_proxy_provider",
]


class ProxyProvider(ABC):
    """代理提供器插件基类。所有自定义代理池插件只需继承本类并实现 ``get_proxy``。"""

    name: str = "base"

    @abstractmethod
    def get_proxy(self, platform: str, url: str) -> Optional[str]:
        """为本次平台检测/录制返回一个代理地址（如 ``http://127.0.0.1:7890``），返回 ``None`` 表示直连。"""

    def report_success(self, platform: str, proxy_addr: Optional[str]) -> None:
        """请求成功回调（代理池插件可用于恢复节点健康度）。"""

    def report_failure(self, platform: str, proxy_addr: Optional[str], reason: str = "") -> None:
        """请求失败/风控回调（代理池插件可用于拉黑、降权或切换出口 IP）。"""

    def health_snapshot(self) -> Dict[str, Any]:
        """返回插件运行态摘要（不得包含明文账密）。"""
        return {"provider": self.name}


def _mask_proxy_url(proxy_addr: str) -> str:
    """脱敏代理 URL 中的用户名与密码。"""
    if "@" not in proxy_addr:
        return proxy_addr
    scheme_sep = proxy_addr.find("://")
    at_idx = proxy_addr.rfind("@")
    if scheme_sep >= 0 and at_idx > scheme_sep:
        return f"{proxy_addr[:scheme_sep + 3]}***@{proxy_addr[at_idx + 1:]}"
    return f"***@{proxy_addr[at_idx + 1:]}"


class StaticProxyProvider(ProxyProvider):
    """默认提供器：动态读取现有 config.ini 静态代理与按平台代理开关。"""

    name = "static-config"

    def __init__(
        self,
        *,
        proxy_addr_getter: Callable[[], Optional[str]],
        proxy_addr_bak_getter: Callable[[], Optional[str]],
        enable_platforms_getter: Callable[[], Sequence[str]],
        extra_platforms_getter: Callable[[], Sequence[str]],
    ):
        self._proxy_addr_getter = proxy_addr_getter
        self._proxy_addr_bak_getter = proxy_addr_bak_getter
        self._enable_platforms_getter = enable_platforms_getter
        self._extra_platforms_getter = extra_platforms_getter

    def get_proxy(self, platform: str, url: str) -> Optional[str]:
        primary = (self._proxy_addr_getter() or "").strip() or None
        if primary:
            for item in self._enable_platforms_getter() or ():
                token = (item or "").strip()
                if token and (token in url or token in platform):
                    return primary

        backup = (self._proxy_addr_bak_getter() or "").strip() or None
        if backup:
            for item in self._extra_platforms_getter() or ():
                token = (item or "").strip()
                if token and (token in url or token in platform):
                    return backup
        return None

    def health_snapshot(self) -> Dict[str, Any]:
        primary = (self._proxy_addr_getter() or "").strip()
        backup = (self._proxy_addr_bak_getter() or "").strip()
        return {
            "provider": self.name,
            "primary_configured": bool(primary),
            "backup_configured": bool(backup),
        }


class RotatingListProxyProvider(ProxyProvider):
    """内置轻量轮询代理池：支持按平台生效、轮询切节点与失败节点自动冷却。"""

    name = "rotating-pool"

    def __init__(
        self,
        proxies: Iterable[str],
        *,
        target_platforms: Optional[Iterable[str]] = None,
        cooldown_seconds: float = 120.0,
        fallback: Optional[ProxyProvider] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._proxies: List[str] = [p.strip() for p in proxies if p and p.strip()]
        self._target_platforms = {
            p.strip().lower() for p in (target_platforms or ()) if p and p.strip()
        }
        self._cooldown_seconds = max(5.0, float(cooldown_seconds))
        self._fallback = fallback
        self._clock = clock
        self._lock = threading.Lock()
        self._cursor = 0
        self._cooldown_until: Dict[str, float] = {}
        self._failures: Dict[str, int] = {}

    def _matches_target(self, platform: str, url: str) -> bool:
        if not self._target_platforms:
            return True
        plat_l = (platform or "").lower()
        url_l = (url or "").lower()
        return any(tok in plat_l or tok in url_l for tok in self._target_platforms)

    def get_proxy(self, platform: str, url: str) -> Optional[str]:
        if not self._proxies or not self._matches_target(platform, url):
            return self._fallback.get_proxy(platform, url) if self._fallback else None

        now = self._clock()
        with self._lock:
            total = len(self._proxies)
            for offset in range(total):
                idx = (self._cursor + offset) % total
                candidate = self._proxies[idx]
                if self._cooldown_until.get(candidate, 0.0) <= now:
                    self._cursor = (idx + 1) % total
                    return candidate
            # 所有节点都在冷却时，回退选冷却最快结束的节点，避免彻底不可用
            best = min(self._proxies, key=lambda p: self._cooldown_until.get(p, 0.0))
            return best

    def report_success(self, platform: str, proxy_addr: Optional[str]) -> None:
        if not proxy_addr:
            return
        with self._lock:
            self._failures.pop(proxy_addr, None)
            self._cooldown_until.pop(proxy_addr, None)

    def report_failure(self, platform: str, proxy_addr: Optional[str], reason: str = "") -> None:
        if not proxy_addr:
            return
        with self._lock:
            if proxy_addr not in self._proxies:
                return
            streak = self._failures.get(proxy_addr, 0) + 1
            self._failures[proxy_addr] = streak
            multiplier = min(streak, 4)
            self._cooldown_until[proxy_addr] = self._clock() + self._cooldown_seconds * multiplier

    def health_snapshot(self) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            healthy = sum(1 for p in self._proxies if self._cooldown_until.get(p, 0.0) <= now)
            return {
                "provider": self.name,
                "total_nodes": len(self._proxies),
                "healthy_nodes": healthy,
                "target_platforms": sorted(self._target_platforms),
                "nodes": [
                    {
                        "proxy": _mask_proxy_url(p),
                        "healthy": self._cooldown_until.get(p, 0.0) <= now,
                        "failures": self._failures.get(p, 0),
                    }
                    for p in self._proxies
                ],
            }


def _import_plugin_class(spec: str) -> Any:
    """加载 ``module.path:ClassName`` 或 ``/path/to/plugin.py:ClassName`` 形式的插件类。"""
    if ":" not in spec:
        raise ValueError(f"插件格式错误（应为 module:ClassName 或 file.py:ClassName）: {spec!r}")
    target, attr_name = spec.rsplit(":", 1)
    target = target.strip()
    attr_name = attr_name.strip()
    if not target or not attr_name:
        raise ValueError(f"插件格式不完整: {spec!r}")

    if target.endswith(".py") or os.path.sep in target:
        file_path = Path(target).expanduser().resolve()
        if not file_path.is_file():
            raise FileNotFoundError(f"代理插件文件不存在: {file_path}")
        mod_spec = importlib.util.spec_from_file_location(f"dlr_proxy_plugin_{file_path.stem}", str(file_path))
        if mod_spec is None or mod_spec.loader is None:
            raise ImportError(f"无法加载代理插件模块: {file_path}")
        module = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)

    cls = getattr(module, attr_name, None)
    if cls is None:
        raise AttributeError(f"插件模块 {target!r} 中未找到类 {attr_name!r}")
    return cls


def load_proxy_provider(
    *,
    fallback: ProxyProvider,
    plugin_spec: Optional[str] = None,
    pool_urls_env: Optional[str] = None,
    pool_platforms_env: Optional[str] = None,
    logger: Any = None,
) -> ProxyProvider:
    """按优先级装配代理提供器：外部插件 > 环境变量代理池 > 默认静态配置。"""
    spec = (plugin_spec if plugin_spec is not None else os.environ.get("PROXY_PROVIDER_PLUGIN", "")).strip()
    if spec:
        try:
            cls = _import_plugin_class(spec)
            try:
                instance = cls(fallback=fallback)
            except TypeError:
                instance = cls()
            if not isinstance(instance, ProxyProvider):
                raise TypeError(f"插件 {spec!r} 必须继承 src.proxy_provider.ProxyProvider")
            if logger:
                logger.info(f"已加载外部代理池插件: {spec} (name={instance.name})")
            return instance
        except Exception as exc:
            if logger:
                logger.error(f"加载代理池插件失败 ({spec})，已回退至默认代理配置: {exc}")

    raw_pool = (pool_urls_env if pool_urls_env is not None else os.environ.get("PROXY_POOL_URLS", "")).strip()
    if raw_pool:
        urls = [item.strip() for item in raw_pool.replace("\n", ",").replace("，", ",").split(",") if item.strip()]
        raw_plats = (
            pool_platforms_env if pool_platforms_env is not None else os.environ.get("PROXY_POOL_PLATFORMS", "")
        ).strip()
        plats = [p.strip() for p in raw_plats.replace("，", ",").split(",") if p.strip()]
        if urls:
            provider = RotatingListProxyProvider(urls, target_platforms=plats or None, fallback=fallback)
            if logger:
                logger.info(
                    f"已启用内置轮询代理池: 节点数={len(urls)}, 目标平台={plats or ['全部']}"
                )
            return provider

    return fallback
