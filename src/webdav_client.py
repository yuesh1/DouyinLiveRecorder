# -*- coding: utf-8 -*-
"""WebDAV 后台上传队列与远程路径构建器。"""
from __future__ import annotations

import glob
import os
import queue
import re
import threading
import time
from typing import Any, Callable, Dict, List
from urllib.parse import quote

import requests


def build_remote_path(relative_path: str, remote_dir: str = "") -> str:
    cleaned_remote = (remote_dir or "").replace("\\", "/").strip("/")
    cleaned_relative = (relative_path or "").strip("/").replace("\\", "/")
    path_parts = [seg for seg in cleaned_relative.split("/") if seg and seg not in (".", "..")]
    if cleaned_remote:
        path_parts.insert(0, cleaned_remote)
    return "/".join(path_parts)


def build_remote_url(remote_path: str, server: str, *, is_dir: bool = False) -> str:
    base = (server or "").rstrip("/")
    cleaned = (remote_path or "").strip("/")
    if cleaned:
        encoded = "/".join(quote(part, safe="") for part in cleaned.split("/"))
        url = f"{base}/{encoded}"
    else:
        url = base
    if is_dir and not url.endswith("/"):
        url += "/"
    return url


def expand_output_files(path: str) -> List[str]:
    normalized = os.path.normpath(os.path.expanduser(path))
    if "%" in normalized:
        pattern = re.sub(r"%0?\d+d", "*", normalized)
        return sorted(glob.glob(pattern))
    return [normalized]


def get_relative_record_path(file_path: str, base_dir: str) -> str:
    try:
        rel_path = os.path.relpath(file_path, base_dir)
        if rel_path.startswith(".."):
            raise ValueError
    except ValueError:
        rel_path = os.path.basename(file_path)
    return rel_path.replace("\\", "/")


def ensure_remote_directories(
    session: requests.Session,
    remote_path: str,
    timeout: int,
    server: str,
    *,
    logger: Any = None,
) -> None:
    directories = remote_path.split("/")[:-1]
    current = ""
    for part in directories:
        if not part:
            continue
        current = f"{current}/{part}" if current else part
        url = build_remote_url(current, server, is_dir=True)
        try:
            response = session.request("MKCOL", url, timeout=timeout)
            if response.status_code in (200, 201, 204, 405):
                continue
        except Exception as exc:
            if logger:
                logger.debug(f"WebDAV MKCOL异常: {exc}")


class WebDavUploader:
    """线程安全的后台 WebDAV 文件上传服务。"""

    def __init__(
        self,
        *,
        base_dir_getter: Callable[[], str],
        logger: Any = None,
    ) -> None:
        self._base_dir_getter = base_dir_getter
        self._logger = logger
        self._queue: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._lock = threading.Lock()
        self._worker_started = False
        self.settings: Dict[str, Any] = {
            "enabled": False,
            "server": "",
            "remote_dir": "",
            "username": "",
            "password": "",
            "timeout": 60,
            "keep_local": True,
            "retry": 3,
            "verify_ssl": True,
        }

    def update_settings(self, new_settings: Dict[str, Any]) -> None:
        with self._lock:
            self.settings.update(new_settings)
            enabled = bool(self.settings.get("enabled"))
        if enabled:
            self.start()

    def start(self) -> None:
        with self._lock:
            if self._worker_started:
                return
            worker = threading.Thread(target=self._worker_loop, name="webdav_uploader", daemon=True)
            worker.start()
            self._worker_started = True

    def schedule(self, target_path: str) -> None:
        with self._lock:
            enabled = bool(self.settings.get("enabled"))
        if not enabled or not target_path:
            return
        base_dir = self._base_dir_getter()
        for file_path in expand_output_files(target_path):
            if os.path.isfile(file_path):
                relative_path = get_relative_record_path(file_path, base_dir)
                self._queue.put((file_path, relative_path))
                if self._logger:
                    self._logger.debug(f"WebDAV: 已加入上传队列 {file_path}")
            elif self._logger:
                self._logger.debug(f"WebDAV: 未找到可上传文件 {file_path}")

    def _worker_loop(self) -> None:
        while True:
            file_path, relative_path = self._queue.get()
            try:
                self.upload_file(file_path, relative_path)
            finally:
                self._queue.task_done()

    def upload_file(self, file_path: str, relative_path: str) -> bool:
        with self._lock:
            settings = dict(self.settings)

        if not settings.get("enabled"):
            return False

        server = str(settings.get("server", "")).strip()
        if not server:
            if self._logger:
                self._logger.warning("WebDAV服务器地址未配置, 已跳过上传")
            return False

        if not os.path.isfile(file_path):
            if self._logger:
                self._logger.warning(f"WebDAV: 待上传文件不存在，跳过 {file_path}")
            return False

        remote_path = build_remote_path(relative_path, settings.get("remote_dir", "")) or os.path.basename(file_path)
        retries = max(1, int(settings.get("retry", 3)))
        timeout = max(10, int(settings.get("timeout", 60)))
        keep_local = bool(settings.get("keep_local", True))
        verify_ssl = bool(settings.get("verify_ssl", True))
        username = settings.get("username")
        password = settings.get("password", "")

        for attempt in range(1, retries + 1):
            session = requests.Session()
            session.verify = verify_ssl
            if username:
                session.auth = (username, password)
            try:
                ensure_remote_directories(session, remote_path, timeout, server, logger=self._logger)
                url = build_remote_url(remote_path, server)
                with open(file_path, "rb") as file_obj:
                    response = session.put(
                        url,
                        data=file_obj,
                        headers={"Content-Type": "application/octet-stream"},
                        timeout=timeout,
                    )
                if response.status_code in (200, 201, 204):
                    if self._logger:
                        self._logger.info(f"WebDAV上传成功 -> {remote_path}")
                    if not keep_local:
                        try:
                            os.remove(file_path)
                            if self._logger:
                                self._logger.debug(f"WebDAV: 已删除本地文件 {file_path}")
                        except OSError as err:
                            if self._logger:
                                self._logger.error(f"WebDAV: 删除本地文件失败 {file_path}, 错误: {err}")
                    return True
                if self._logger:
                    self._logger.error(f"WebDAV上传失败，状态码: {response.status_code}, 响应: {response.text}")
            except Exception as exc:
                if self._logger:
                    self._logger.error(f"WebDAV上传异常(第{attempt}次): {exc}")
            finally:
                session.close()
            time.sleep(min(5, attempt * 2))

        if self._logger:
            self._logger.error(f"WebDAV: 多次上传失败，已放弃 {file_path}")
        return False
