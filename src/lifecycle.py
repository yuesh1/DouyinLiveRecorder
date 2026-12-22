# -*- coding: utf-8 -*-
from __future__ import annotations

import datetime
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set


def normalize_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    return cleaned


def atomic_write_lines(file_path: str, lines: List[str], encoding: str) -> None:
    """原子写入文本行；若单文件挂载环境不支持同目录替换则安全回退到覆写。"""
    target = Path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(lines)
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        with os.fdopen(fd, "w", encoding=encoding) as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError:
        with open(file_path, "w", encoding=encoding) as file:
            file.write(content)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class RoomLifecycleController:
    """线程安全地管理每个直播间 URL 的暂停/删除/活跃状态与立即重检唤醒。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped_urls: Set[str] = set()
        self._active_urls: Set[str] = set()
        self._check_now_urls: Set[str] = set()
        self._active_urls_initialized: bool = False
        self._revision: int = 0
        self._shutdown_event = threading.Event()

    def get_revision(self) -> int:
        with self._lock:
            return self._revision

    def mark_stopped(self, urls: Iterable[str]) -> None:
        with self._lock:
            self._revision += 1
            for url in urls:
                norm = normalize_url(url)
                if not norm:
                    continue
                self._stopped_urls.add(norm)
                self._active_urls.discard(norm)
                self._check_now_urls.discard(norm)

    def mark_resumed(self, urls: Iterable[str]) -> None:
        with self._lock:
            self._revision += 1
            for url in urls:
                norm = normalize_url(url)
                if not norm:
                    continue
                self._stopped_urls.discard(norm)
                if self._active_urls_initialized:
                    self._active_urls.add(norm)

    def request_check_now(self, url: str) -> bool:
        """请求立即唤醒指定直播间的休眠轮询线程进行一次重新检测。"""
        norm = normalize_url(url)
        if not norm:
            return False
        with self._lock:
            if norm in self._stopped_urls:
                return False
            self._check_now_urls.add(norm)
            return True

    def consume_check_now(self, url: str) -> bool:
        """消费一次立即检测请求；若命中返回 True。"""
        norm = normalize_url(url)
        if not norm:
            return False
        with self._lock:
            if norm in self._check_now_urls:
                self._check_now_urls.discard(norm)
                return True
            return False

    def sync_config_urls(
        self,
        active_urls: Iterable[str],
        commented_urls: Iterable[str],
        expected_revision: Optional[int] = None,
    ) -> bool:
        normalized_active = {normalize_url(u) for u in active_urls if normalize_url(u)}
        normalized_commented = {normalize_url(u) for u in commented_urls if normalize_url(u)}
        with self._lock:
            if expected_revision is not None and self._revision != expected_revision:
                return False
            self._active_urls = normalized_active
            self._active_urls_initialized = True
            self._stopped_urls.difference_update(normalized_active)
            self._stopped_urls.update(normalized_commented)
            return True

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    def is_shutting_down(self) -> bool:
        return self._shutdown_event.is_set()

    def should_stop_url(self, url: str) -> bool:
        if self._shutdown_event.is_set():
            return True
        norm = normalize_url(url)
        if not norm:
            return True
        with self._lock:
            if norm in self._stopped_urls:
                return True
            if self._active_urls_initialized and norm not in self._active_urls:
                return True
            return False

    def sleep_or_stop(self, url: str, total_seconds: float, tick: float = 1.0) -> bool:
        """可中断等待；期间直播间被删除/暂停或收到停机信号立即返回 True。"""
        deadline = time.monotonic() + max(0.0, total_seconds)
        while True:
            if self.should_stop_url(url):
                return True
            if self.consume_check_now(url):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._shutdown_event.wait(timeout=min(tick, remaining)):
                return True


class RoomHealthTracker:
    """线程安全地追踪每个直播间的最近检测时间、在线/离线/异常状态与连续失败次数，支持异常告警。"""

    def __init__(
        self,
        max_error_len: int = 160,
        *,
        error_alert_threshold: int = 3,
        alert_cooldown: float = 1800.0,
        alert_callback: Optional[Callable[[str, str], Any]] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._records: Dict[str, Dict[str, Any]] = {}
        self._max_error_len = max_error_len
        self._error_alert_threshold = max(1, int(error_alert_threshold))
        self._alert_cooldown = max(0.0, float(alert_cooldown))
        self._alert_callback = alert_callback
        self._monotonic_fn = monotonic_fn
        self._alerted_at: Dict[str, float] = {}

    def set_alert_callback(self, callback: Optional[Callable[[str, str], Any]]) -> None:
        with self._lock:
            self._alert_callback = callback

    def record_check(
        self,
        url: str,
        *,
        state: str,
        platform: str = "",
        title: str = "",
        error: str = "",
        anchor: str = "",
    ) -> None:
        norm = normalize_url(url)
        if not norm:
            return
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        clean_err = (error or "").replace("\r", " ").replace("\n", " ").strip()[: self._max_error_len]
        clean_anchor = (anchor or "").strip()
        alert_to_send: Optional[tuple[str, str]] = None
        cb: Optional[Callable[[str, str], Any]] = None
        with self._lock:
            prev = self._records.get(norm, {})
            resolved_platform = platform or prev.get("platform", "")
            resolved_anchor = clean_anchor or prev.get("anchor", "")
            label = resolved_anchor or norm
            if state == "error":
                consecutive_errors = int(prev.get("consecutive_errors", 0)) + 1
                last_error = clean_err or prev.get("last_error", "检测失败")
            else:
                consecutive_errors = 0
                last_error = ""

            self._records[norm] = {
                "state": state,
                "platform": resolved_platform,
                "anchor": resolved_anchor,
                "title": title or (prev.get("title", "") if state == "live" else ""),
                "last_checked_at": now_iso,
                "consecutive_errors": consecutive_errors,
                "last_error": last_error,
            }

            cb = self._alert_callback
            if cb is not None:
                now_mono = self._monotonic_fn()
                if state == "error" and consecutive_errors >= self._error_alert_threshold:
                    last_sent = self._alerted_at.get(norm)
                    if last_sent is None or (now_mono - last_sent) >= self._alert_cooldown:
                        self._alerted_at[norm] = now_mono
                        plat_prefix = f"[{resolved_platform}] " if resolved_platform else ""
                        alert_to_send = (
                            f"网络/探测异常: {label}",
                            (
                                f"{plat_prefix}{label} 连续 {consecutive_errors} 次检测失败。\n"
                                f"地址：{norm}\n"
                                f"最近错误：{last_error}\n"
                                f"时间：{now_iso}"
                            ),
                        )
                elif state != "error" and norm in self._alerted_at:
                    self._alerted_at.pop(norm, None)
                    plat_prefix = f"[{resolved_platform}] " if resolved_platform else ""
                    alert_to_send = (
                        f"网络/探测已恢复: {label}",
                        f"{plat_prefix}{label} 已恢复正常检测（当前状态：{state}）。\n时间：{now_iso}",
                    )

        if alert_to_send is not None and cb is not None:
            try:
                cb(alert_to_send[0], alert_to_send[1])
            except Exception:
                pass

    def clear(self, urls: Iterable[str]) -> None:
        with self._lock:
            for url in urls:
                norm = normalize_url(url)
                if norm:
                    self._records.pop(norm, None)
                    self._alerted_at.pop(norm, None)

    def get(self, url: str) -> Optional[Dict[str, Any]]:
        norm = normalize_url(url)
        if not norm:
            return None
        with self._lock:
            item = self._records.get(norm)
            return dict(item) if item else None

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._records.items()}
