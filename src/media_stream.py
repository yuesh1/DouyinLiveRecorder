# -*- coding: utf-8 -*-
"""媒体文件安全路径解析、HTTP Range/下载传输与 FFmpeg 无损转封装流服务。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote


VIDEO_CONTENT_TYPES = {
    ".ts": "video/mp2t",
    ".mp4": "video/mp4",
    ".flv": "video/x-flv",
    ".mkv": "video/x-matroska",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
}
REMUX_MEDIA_EXTENSIONS = frozenset({".ts", ".flv", ".mkv"})
THUMB_VIDEO_EXTENSIONS = frozenset({".ts", ".mp4", ".flv", ".mkv"})
_THUMB_LOCK = threading.Lock()
MAX_THUMB_CACHE_FILES = 600


def resolve_safe_media_path(download_dir: Optional[str], video_path: str) -> Path:
    """严格校验并解析录制文件路径，防御目录穿越、符号链接逃逸和非媒体文件访问。"""
    if not download_dir:
        raise FileNotFoundError("Download directory not configured")
    if not video_path or "\x00" in video_path:
        raise PermissionError("Invalid video path")

    base_dir = Path(download_dir).resolve()
    cleaned_rel = video_path.replace("\\", "/").lstrip("/")
    if not cleaned_rel:
        raise PermissionError("Invalid video path")

    candidate = (base_dir / cleaned_rel).resolve()
    if candidate == base_dir or not candidate.is_relative_to(base_dir):
        raise PermissionError("Access denied")

    if candidate.suffix.lower() not in VIDEO_CONTENT_TYPES:
        raise PermissionError("Unsupported media file type")

    if not candidate.is_file():
        raise FileNotFoundError("File not found")

    return candidate


def build_content_disposition(filename: str) -> str:
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "recording"
    utf8_encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


def cleanup_subprocess(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
    except OSError:
        pass
    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _start_remux_process(resolved_path: Path, *, transcode_audio: bool = False) -> Tuple[subprocess.Popen, bytes]:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(resolved_path),
        "-map", "0:v?",
        "-map", "0:a?",
        "-c:v", "copy",
        "-c:a", "aac" if transcode_audio else "copy",
    ]
    if transcode_audio:
        cmd.extend(["-b:a", "128k"])
    cmd.extend([
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4",
        "pipe:1",
    ])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    first_chunk = proc.stdout.read(65536) if proc.stdout else b""
    return proc, first_chunk


def serve_remux_stream(
    handler: Any,
    download_dir: Optional[str],
    video_path: str,
    *,
    head_only: bool = False,
    logger: Any = None,
) -> None:
    """将 TS/FLV/MKV 通过 FFmpeg 无损转封装为浏览器原生可播的 fragmented MP4 流。"""
    try:
        resolved_path = resolve_safe_media_path(download_dir, video_path)
    except PermissionError:
        handler.send_error(403, "Access denied")
        return
    except FileNotFoundError:
        handler.send_error(404, "File not found")
        return

    if resolved_path.suffix.lower() not in REMUX_MEDIA_EXTENSIONS:
        serve_video_file(handler, download_dir, video_path, query_params={}, head_only=head_only, logger=logger)
        return

    if head_only:
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Connection", "close")
        handler.end_headers()
        return

    if not shutil.which("ffmpeg"):
        handler._json_response({"error": "服务器未安装 FFmpeg，无法转封装播放该格式，请点击下载观看"}, status=503)
        return

    proc: Optional[subprocess.Popen] = None
    try:
        proc, first_chunk = _start_remux_process(resolved_path, transcode_audio=False)
        if not first_chunk:
            cleanup_subprocess(proc)
            proc, first_chunk = _start_remux_process(resolved_path, transcode_audio=True)

        if not first_chunk:
            err_msg = ""
            if proc.stderr:
                err_msg = proc.stderr.read().decode("utf-8", errors="ignore").strip()
            if logger:
                logger.error(f"FFmpeg 转封装播放失败: {resolved_path}, {err_msg}")
            handler._json_response({"error": "视频转封装失败，请尝试下载原文件播放"}, status=500)
            return

        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Connection", "close")
        handler.end_headers()

        handler.wfile.write(first_chunk)
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass
    except (IOError, OSError) as e:
        if logger:
            logger.error(f"转封装流传输异常: {resolved_path}, 错误: {e}")
    finally:
        cleanup_subprocess(proc)


def serve_video_file(
    handler: Any,
    download_dir: Optional[str],
    video_path: str,
    *,
    query_params: Optional[Dict[str, List[str]]] = None,
    head_only: bool = False,
    logger: Any = None,
) -> None:
    """提供视频文件流服务，支持严格路径校验、Range 拖动、HEAD 与原文件下载。"""
    try:
        full_path = resolve_safe_media_path(download_dir, video_path)
    except PermissionError:
        handler.send_error(403, "Access denied")
        return
    except FileNotFoundError:
        handler.send_error(404, "File not found")
        return

    is_download = bool(query_params and query_params.get("download", [""])[0] in ("1", "true", "yes"))
    disposition = build_content_disposition(full_path.name) if is_download else None

    try:
        content_type = VIDEO_CONTENT_TYPES.get(full_path.suffix.lower(), "application/octet-stream")
        file_size = full_path.stat().st_size
        range_header = handler.headers.get("Range")
        if range_header and not is_download:
            range_match = re.match(r"bytes=(\d+)-(\d*)", range_header)
            if range_match:
                start = int(range_match.group(1))
                end = int(range_match.group(2)) if range_match.group(2) else file_size - 1

                if start >= file_size:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{file_size}")
                    handler.end_headers()
                    return

                end = min(end, file_size - 1)
                length = end - start + 1

                handler.send_response(206)
                handler.send_header("Content-Type", content_type)
                handler.send_header("Content-Length", str(length))
                handler.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                handler.send_header("Accept-Ranges", "bytes")
                handler.end_headers()

                if not head_only:
                    with open(full_path, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            handler.wfile.write(chunk)
                            remaining -= len(chunk)
            else:
                handler.send_error(400, "Invalid Range header")
        else:
            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Content-Length", str(file_size))
            handler.send_header("Accept-Ranges", "bytes")
            if disposition:
                handler.send_header("Content-Disposition", disposition)
            handler.end_headers()

            if not head_only:
                with open(full_path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass
    except (IOError, OSError) as e:
        if logger:
            logger.error(f"提供视频文件时出错: {full_path}, 错误: {e}")
        handler.send_error(500, "Internal server error")


def _prune_thumb_cache(cache_dir: Path, max_files: int = MAX_THUMB_CACHE_FILES) -> None:
    try:
        files = sorted(
            (p for p in cache_dir.glob("*.jpg") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        excess = len(files) - max_files
        for old in files[: max(0, excess)]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def get_or_create_thumbnail(
    resolved_path: Path,
    cache_dir: Path,
    *,
    timeout: float = 12.0,
) -> Optional[Path]:
    """为视频文件生成并缓存 320px 宽 JPEG 封面图；纯音频或失败返回 None。"""
    if resolved_path.suffix.lower() not in THUMB_VIDEO_EXTENSIONS:
        return None
    if not shutil.which("ffmpeg"):
        return None

    try:
        st = resolved_path.stat()
    except OSError:
        return None

    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        f"{resolved_path}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8", "ignore")
    ).hexdigest()[:24]
    thumb_path = cache_dir / f"{digest}.jpg"
    if thumb_path.is_file() and thumb_path.stat().st_size > 0:
        return thumb_path

    tmp_path = cache_dir / f".{digest}.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
    with _THUMB_LOCK:
        if thumb_path.is_file() and thumb_path.stat().st_size > 0:
            return thumb_path
        # 先尝试第 2 秒抽帧避开黑屏，若视频过短回退到第 0 秒
        for seek in ("00:00:02", "00:00:00"):
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-ss", seek,
                "-i", str(resolved_path),
                "-frames:v", "1",
                "-vf", "scale=320:-2",
                "-q:v", "6",
                str(tmp_path),
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
                if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, thumb_path)
                    _prune_thumb_cache(cache_dir)
                    return thumb_path
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
    return None


def serve_video_thumbnail(
    handler: Any,
    download_dir: Optional[str],
    cache_dir: Optional[str],
    video_path: str,
    *,
    head_only: bool = False,
    logger: Any = None,
) -> None:
    """提供视频封面缩略图服务（受路径穿越校验与 DashboardAuth Cookie 保护）。"""
    try:
        resolved_path = resolve_safe_media_path(download_dir, video_path)
    except PermissionError:
        handler.send_error(403, "Access denied")
        return
    except FileNotFoundError:
        handler.send_error(404, "File not found")
        return

    if not cache_dir:
        handler.send_error(404, "Thumbnail cache unavailable")
        return

    thumb_path = get_or_create_thumbnail(resolved_path, Path(cache_dir))
    if thumb_path is None or not thumb_path.is_file():
        handler.send_error(404, "Thumbnail unavailable")
        return

    try:
        data = thumb_path.read_bytes()
        handler.send_response(200)
        handler.send_header("Content-Type", "image/jpeg")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        if not head_only:
            handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass
    except OSError as exc:
        if logger:
            logger.debug(f"发送封面缩略图失败: {exc}")
