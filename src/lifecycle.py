# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterable, List, Optional, Set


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
    """线程安全地管理每个直播间 URL 的暂停/删除/活跃状态，支持乐观版本号防止旧快照覆盖。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped_urls: Set[str] = set()
        self._active_urls: Set[str] = set()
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
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._shutdown_event.wait(timeout=min(tick, remaining)):
                return True
