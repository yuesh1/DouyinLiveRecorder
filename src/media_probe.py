# -*- coding: utf-8 -*-
"""非阻塞 ffprobe 媒体元数据缓存（时长、分辨率、编码）。

按 ``(abs_path, mtime_ns, size)`` 缓存探测结果，首次命中未缓存文件时仅投递到
有界后台线程池（默认 2 个守护线程），绝不阻塞 ``GET /api/recordings`` 响应。
"""
from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple


def format_media_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def probe_media_file(file_path: Path, timeout: float = 10.0) -> Dict[str, Any]:
    """调用 ffprobe 解析单个媒体文件的时长、分辨率与视频编码。"""
    if not shutil.which("ffprobe"):
        return {"probed": False, "valid": True}

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
        "-of", "json",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"probed": True, "valid": False, "duration_sec": 0.0, "duration_text": "00:00", "resolution": "", "codec": ""}
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"probed": True, "valid": False, "duration_sec": 0.0, "duration_text": "00:00", "resolution": "", "codec": ""}

    fmt = data.get("format") or {}
    streams = data.get("streams") or []

    duration_sec = 0.0
    try:
        raw_dur = fmt.get("duration")
        if raw_dur is not None and str(raw_dur).upper() != "N/A":
            duration_sec = max(0.0, float(raw_dur))
    except (TypeError, ValueError):
        duration_sec = 0.0

    resolution = ""
    codec = ""
    for st in streams:
        if st.get("codec_type") == "video":
            w = st.get("width")
            h = st.get("height")
            if w and h:
                resolution = f"{w}x{h}"
            codec = str(st.get("codec_name") or "")
            break
    if not codec:
        for st in streams:
            if st.get("codec_type") == "audio":
                codec = str(st.get("codec_name") or "")
                break

    valid = bool(streams) and duration_sec > 0.0
    return {
        "probed": True,
        "valid": valid,
        "duration_sec": round(duration_sec, 1),
        "duration_text": format_media_duration(duration_sec),
        "resolution": resolution,
        "codec": codec,
    }


class MediaProbeCache:
    """带后台异步探测队列的有界 ffprobe 元数据缓存。"""

    def __init__(
        self,
        *,
        max_entries: int = 2000,
        workers: int = 2,
        probe_fn: Callable[[Path], Dict[str, Any]] = probe_media_file,
    ) -> None:
        self._max_entries = max(64, int(max_entries))
        self._workers = max(1, int(workers))
        self._probe_fn = probe_fn
        self._lock = threading.Lock()
        self._cache: "OrderedDict[Tuple[str, int, int], Dict[str, Any]]" = OrderedDict()
        self._inflight: set[Tuple[str, int, int]] = set()
        self._queue: "queue.Queue[Tuple[Tuple[str, int, int], Path]]" = queue.Queue(maxsize=512)
        self._started = False

    def _ensure_workers(self) -> None:
        if self._started:
            return
        with self._lock:
            if self._started:
                return
            for i in range(self._workers):
                t = threading.Thread(
                    target=self._worker_loop,
                    name=f"media-probe-{i}",
                    daemon=True,
                )
                t.start()
            self._started = True

    def _worker_loop(self) -> None:
        while True:
            key, path = self._queue.get()
            try:
                if path.is_file():
                    meta = self._probe_fn(path)
                    with self._lock:
                        self._cache[key] = meta
                        self._cache.move_to_end(key)
                        while len(self._cache) > self._max_entries:
                            self._cache.popitem(last=False)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._inflight.discard(key)
                self._queue.task_done()

    def get_or_schedule(self, file_path: Path, mtime_ns: int, size: int) -> Optional[Dict[str, Any]]:
        key = (str(file_path), int(mtime_ns), int(size))
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return dict(cached)
            if key in self._inflight:
                return None
            self._inflight.add(key)

        self._ensure_workers()
        try:
            self._queue.put_nowait((key, file_path))
        except queue.Full:
            with self._lock:
                self._inflight.discard(key)
        return None
