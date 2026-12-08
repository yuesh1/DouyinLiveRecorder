"""NAS 模式下可在网页修改的设置。

只开放 ``output_folder``、``wechat_url``、``wechat_poll_seconds`` 三项；配置文件里的
其他条目（``routes`` 等）原样保留，且不会经由 :meth:`NasSettings.snapshot` 暴露。
保存后的值在进程重启后生效。导入本模块没有副作用。
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

__all__ = ["NasSettings"]

DEFAULT_ROOT = "/app/downloads"
EDITABLE_DEFAULTS = {"output_folder": "", "wechat_url": "", "wechat_poll_seconds": 60}
FOLDER_MAX_CHARS = 80
FOLDER_MAX_BYTES = 180
FOLDER_FORBIDDEN = frozenset('/\\:*?"<>|')
POLL_MIN_SECONDS = 5
POLL_MAX_SECONDS = 3600


def _output_folder(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("保存子文件夹必须是文本")
    name = value.strip()
    if not name:
        return ""
    if not name.isprintable() or FOLDER_FORBIDDEN.intersection(name):
        raise ValueError('保存子文件夹只能是单层名称，不能包含控制字符或 / \\ : * ? " < > |')
    if name.startswith(".") or name.endswith(".") or ".." in name:
        raise ValueError("保存子文件夹不能以点开头或结尾，也不能包含连续的点")
    if len(name) > FOLDER_MAX_CHARS or len(name.encode("utf-8")) > FOLDER_MAX_BYTES:
        raise ValueError(f"保存子文件夹过长（最多 {FOLDER_MAX_CHARS} 个字符且不超过 {FOLDER_MAX_BYTES} 字节）")
    return name


def _wechat_url(value: object) -> str:
    # 错误信息不回显输入，避免把误填的账号密码带进日志或页面。
    if not isinstance(value, str):
        raise ValueError("视频号服务地址必须是文本")
    url = value.strip()
    if not url:
        return ""
    message = "视频号服务地址必须是 http(s)://主机[:端口]，不能带账号、路径、参数或锚点"
    if not url.isprintable() or any(char in url for char in " \\?#@"):
        raise ValueError(message)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError(message) from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or port == 0
            or parts.netloc.endswith(":") or parts.path not in ("", "/")):
        raise ValueError(message)
    return f"{parts.scheme}://{parts.netloc}"


def _poll_seconds(value: object) -> int:
    if type(value) is not int or not POLL_MIN_SECONDS <= value <= POLL_MAX_SECONDS:
        raise ValueError(f"视频号检测间隔必须是 {POLL_MIN_SECONDS} 到 {POLL_MAX_SECONDS} 之间的整数（秒）")
    return value


_VALIDATORS = {
    "output_folder": _output_folder,
    "wechat_url": _wechat_url,
    "wechat_poll_seconds": _poll_seconds,
}


def _normalise(config: dict) -> dict:
    """返回补齐默认值并校验过三个可编辑项的新配置。"""
    merged = {**EDITABLE_DEFAULTS, **config}
    for key, validate in _VALIDATORS.items():
        merged[key] = validate(merged[key])
    return merged


class NasSettings:
    """持有启动时生效的配置与已持久化、待重启生效的配置。"""

    def __init__(self, path: Path, *, host_root: str = "", external_sync: bool = False):
        self._path = Path(path)
        self._host_root = host_root
        self._external_sync = bool(external_sync)
        self._lock = threading.RLock()
        self._sealed = False
        stored = self._read()
        self._config = _normalise({"root": DEFAULT_ROOT} if stored is None else stored)
        self._pending = copy.deepcopy(self._config)

    @property
    def config(self) -> dict:
        """启动时载入的配置副本，保存不会改变它。"""
        return copy.deepcopy(self._config)

    @property
    def pending_config(self) -> dict:
        """最近一次持久化的配置副本。"""
        with self._lock:
            return copy.deepcopy(self._pending)

    def snapshot(self) -> dict:
        with self._lock:
            # 同步源固定为 ready/ 本身，更换子文件夹后 fnOS 无需改同步任务。
            root = self._host_root or str(self._config.get("root", DEFAULT_ROOT))
            return {
                **{key: self._pending[key] for key in EDITABLE_DEFAULTS},
                "sync_path": f"{root.rstrip('/')}/ready",
                "restart_pending": self._restart_pending(),
                "external_sync": self._external_sync,
            }

    def save(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("设置内容必须是 JSON 对象")
        if not set(payload) <= set(EDITABLE_DEFAULTS):
            raise ValueError("只能修改保存子文件夹、视频号服务地址和检测间隔")
        with self._lock:
            self._check_not_sealed()
            updated = _normalise({**self._current(), **payload})
            self._write(updated)
            self._pending = updated
            return self.snapshot()

    def prepare_apply(self, callback: Callable[[dict], object]) -> dict:
        """在保存锁内把待生效配置交给 ``callback``；成功后禁止再保存，直到进程重启。

        ``callback`` 抛出异常时原样传出，设置仍可继续修改。
        """
        with self._lock:
            self._check_not_sealed()
            self._pending = _normalise(self._current())
            if not self._restart_pending():
                raise ValueError("没有需要应用的设置变更")
            callback(copy.deepcopy(self._pending))
            self._sealed = True
            return self.snapshot()

    def _check_not_sealed(self) -> None:
        if self._sealed:
            raise RuntimeError("设置正在应用中，请等待服务重启完成")

    def _restart_pending(self) -> bool:
        return any(self._pending[key] != self._config[key] for key in EDITABLE_DEFAULTS)

    def _current(self) -> dict:
        """以磁盘内容为准，保留启动后手工改过的其他条目。"""
        stored = self._read()
        return self._pending if stored is None else stored

    def _read(self) -> dict | None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RuntimeError("无法读取 NAS 配置文件") from exc
        except ValueError as exc:
            raise ValueError("NAS 配置文件不是有效的 UTF-8 JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("NAS 配置文件顶层必须是 JSON 对象")
        return data

    def _write(self, config: dict) -> None:
        content = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        temp_path = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # mkstemp 以 0600 创建；同目录保证 os.replace 原子替换。
            fd, temp_path = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".tmp")
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._path)
            temp_path = None
        except OSError as exc:
            raise RuntimeError("无法写入 NAS 配置文件") from exc
        finally:
            if temp_path is not None:
                Path(temp_path).unlink(missing_ok=True)
