# -*- coding: utf-8 -*-
from __future__ import annotations

import configparser
import datetime
import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, TCPServer
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse

from .lifecycle import RoomHealthTracker, atomic_write_lines, normalize_url
from .media_probe import MediaProbeCache

if TYPE_CHECKING:
    from .cookie_health import CookieHealthMonitor
    from .dashboard_auth import DashboardAuth
    from .nas_archive import NasArchive
    from .watchdog import DiskGuard
    from .wechat_recorder import WechatRecorder


QUALITY_CHOICES = ("原画", "蓝光", "超清", "高清", "标清", "流畅")
VIDEO_FORMAT_CHOICES = ("ts", "mkv", "flv", "mp4", "mp3音频", "m4a音频")
VIDEO_CONTENT_TYPES = {
    '.ts': 'video/mp2t',
    '.mp4': 'video/mp4',
    '.flv': 'video/x-flv',
    '.mkv': 'video/x-matroska',
    '.m4a': 'audio/mp4',
    '.mp3': 'audio/mpeg',
}
REMUX_MEDIA_EXTENSIONS = frozenset({'.ts', '.flv', '.mkv'})
LOG_FILE_MAP = {
    "streamget": "streamget.log",
    "playurl": "PlayURL.log",
}
COOKIE_PLATFORM_KEYS = {
    "抖音直播": "抖音cookie",
    "快手直播": "快手cookie",
    "TikTok直播": "tiktok_cookie",
    "虎牙直播": "虎牙cookie",
    "斗鱼直播": "斗鱼cookie",
    "YY直播": "yy_cookie",
    "B站直播": "B站cookie",
    "小红书直播": "小红书cookie",
    "SOOP": "sooplive_cookie",
    "Twitch直播": "twitch_cookie",
    "YouTube直播": "youtube_cookie",
    "淘宝直播": "taobao_cookie",
    "京东直播": "jd_cookie",
}
_LOG_SECRET_PATTERNS = (
    (re.compile(r'(?i)(access_token|token|password|passwd|secret|sendkey|key)=([^&\s]+)'), r'\1=***'),
    (re.compile(r'(?i)(cookie\s*[:=]\s*)([^\r\n]+)'), r'\1***'),
    (re.compile(r'(https?://)([^/\s:@]+):([^/\s@]+)@'), r'\1\2:***@'),
)


def sanitize_log_line(line: str) -> str:
    cleaned = line.rstrip("\r\n")
    for pattern, repl in _LOG_SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


@dataclass
class DashboardState:
    config_path: str
    url_config_path: str
    encoding: str
    url_file_lock: threading.Lock
    recording_lock: threading.Lock
    recording_sessions_lock: threading.Lock
    recording_state: set
    recording_time: Dict[str, List[Any]]
    recording_sessions: Dict[str, Dict[str, Any]]
    monitoring_getter: Callable[[], int]
    default_quality_getter: Callable[[], str]
    logger: Any
    download_dir: str = None  # 添加下载目录路径
    nas_archive: NasArchive | None = None
    wx_recorder: WechatRecorder | None = None
    nas_settings: Any | None = None
    nas_apply_settings: Callable[[], Any] | None = None
    disk_guard: DiskGuard | None = None
    cookie_monitor: CookieHealthMonitor | None = None
    auth: DashboardAuth | None = None
    log_dir: Optional[str] = None
    room_health: RoomHealthTracker | None = None
    on_check_now: Callable[[str], bool] | None = None
    test_push_fn: Callable[[], Dict[str, Any]] | None = None
    media_probe: MediaProbeCache = field(default_factory=MediaProbeCache)
    on_urls_stopped: Callable[[List[str]], None] | None = None
    on_urls_resumed: Callable[[List[str]], None] | None = None
    config_file_lock: threading.Lock = field(default_factory=threading.Lock)

    def read_config(self) -> Dict[str, Dict[str, str]]:
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        parser.read(self.config_path, encoding=self.encoding)
        secret_pattern = re.compile(
            r'cookie|token|password|passwd|secret|key|sendkey|webhook|推送接口链接|密码|令牌|授权',
            re.I,
        )
        return {
            section: {
                key: value for key, value in parser.items(section)
                if not secret_pattern.search(key) and not re.search(r'https?://[^\s/]*@', value, re.I)
            }
            for section in parser.sections()
        }

    def _read_lines_locked(self) -> List[str]:
        try:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                return file.readlines()
        except FileNotFoundError:
            return []

    def _parse_rooms_from_lines(self, lines: List[str]) -> List[Dict[str, Any]]:
        rooms: List[Dict[str, Any]] = []
        for idx, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            commented = stripped.startswith('#')
            clean_line = stripped.lstrip('#').strip()
            if not clean_line:
                continue
            quality, url, anchor = self._parse_room_line(clean_line)
            if not url:
                continue
            rooms.append({
                "line": idx,
                "quality": quality,
                "url": url,
                "anchor": anchor,
                "commented": commented,
                "raw": raw_line.rstrip("\r\n"),
            })
        return rooms

    def _notify_stopped(self, urls: List[str]) -> None:
        if self.on_urls_stopped and urls:
            try:
                self.on_urls_stopped(urls)
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"通知停止直播间失败: {exc}")

    def _notify_resumed(self, urls: List[str]) -> None:
        if self.on_urls_resumed and urls:
            try:
                self.on_urls_resumed(urls)
            except Exception as exc:
                if self.logger:
                    self.logger.warning(f"通知恢复直播间失败: {exc}")

    def list_rooms(self) -> List[Dict[str, Any]]:
        with self.url_file_lock:
            lines = self._read_lines_locked()
        rooms = self._parse_rooms_from_lines(lines)
        if self.room_health is not None:
            for room in rooms:
                room["health"] = self.room_health.get(room["url"])
        return rooms

    def trigger_room_check_now(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """触发指定直播间立即跳过休眠进行一次重新检测。"""
        url = normalize_url(payload.get("url") or "")
        if not url:
            raise ValueError("直播间地址不能为空")
        rooms = self.list_rooms()
        target = next((r for r in rooms if r["url"] == url), None)
        if not target:
            raise ValueError("未找到该直播间")
        if target["commented"]:
            raise ValueError("该直播间当前已暂停，请先恢复监控")
        if self.on_check_now is None:
            raise ValueError("当前环境不支持立即检测")
        scheduled = self.on_check_now(url)
        if not scheduled:
            raise ValueError("直播间已停止监控，无法立即检测")
        return {"ok": True, "url": url, "anchor": target.get("anchor", "")}

    def add_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = normalize_url(payload.get("url") or "")
        anchor = (payload.get("anchor") or "").strip().replace("\r", "").replace("\n", "")
        quality = (payload.get("quality") or "").strip() or self.default_quality_getter() or "原画"

        if not url:
            raise ValueError("直播间地址不能为空")

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("直播间地址格式不正确，请使用 http:// 或 https:// 链接")

        quality = quality if quality in QUALITY_CHOICES else "原画"
        anchor = anchor or "未命名主播"
        line = f"{quality},{url},主播: {anchor}\n"

        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            existing = {room["url"] for room in rooms}
            if url in existing:
                raise ValueError("该直播间已在监控列表中")
            if lines and not lines[-1].endswith("\n"):
                lines[-1] = lines[-1] + "\n"
            lines.append(line)
            atomic_write_lines(self.url_config_path, lines, self.encoding)

        self._notify_resumed([url])
        return {
            "quality": quality,
            "url": url,
            "anchor": anchor,
        }

    def delete_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """原子删除指定的直播间并立即通知停止监控/录制"""
        url = normalize_url(payload.get("url") or "")
        if not url:
            raise ValueError("直播间地址不能为空")

        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            matches = [room for room in rooms if room["url"] == url]
            if not matches:
                raise ValueError("未找到该直播间")

            indices_to_remove = {room["line"] - 1 for room in matches}
            new_lines = [line for idx, line in enumerate(lines) if idx not in indices_to_remove]
            atomic_write_lines(self.url_config_path, new_lines, self.encoding)
            anchor = matches[0].get("anchor", "")

        self._notify_stopped([url])
        return {
            "url": url,
            "anchor": anchor,
            "deleted": True,
        }

    def batch_delete_rooms(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """原子批量删除直播间并立即通知停止对应线程"""
        urls = payload.get("urls", [])
        if not urls or not isinstance(urls, list):
            raise ValueError("urls参数必须是非空数组")

        normalized_urls = {normalize_url(u) for u in urls if isinstance(u, str) and u.strip()}
        if not normalized_urls:
            raise ValueError("urls参数必须包含有效的直播间地址")

        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            rooms_to_delete = [room for room in rooms if room["url"] in normalized_urls]
            if not rooms_to_delete:
                raise ValueError("未找到任何匹配的直播间")

            indices_to_remove = {room["line"] - 1 for room in rooms_to_delete}
            new_lines = [line for idx, line in enumerate(lines) if idx not in indices_to_remove]
            atomic_write_lines(self.url_config_path, new_lines, self.encoding)

        deleted_urls = list({room["url"] for room in rooms_to_delete})
        self._notify_stopped(deleted_urls)
        return {
            "deleted_count": len(rooms_to_delete),
            "deleted_rooms": [{"url": r["url"], "anchor": r.get("anchor", "")} for r in rooms_to_delete],
        }

    def toggle_room_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """原子切换直播间监控状态（暂停/恢复）并通知后台线程"""
        url = normalize_url(payload.get("url") or "")
        if not url:
            raise ValueError("直播间地址不能为空")

        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            target_room = next((room for room in rooms if room["url"] == url), None)
            if not target_room:
                raise ValueError("未找到该直播间")

            line_index = target_room["line"] - 1
            line = lines[line_index]
            if target_room["commented"]:
                lines[line_index] = line.lstrip('#')
                new_status = "active"
            else:
                lines[line_index] = '#' + line
                new_status = "paused"
            atomic_write_lines(self.url_config_path, lines, self.encoding)
            anchor = target_room.get("anchor", "")

        if new_status == "paused":
            self._notify_stopped([url])
        else:
            self._notify_resumed([url])

        return {
            "url": url,
            "anchor": anchor,
            "status": new_status,
            "commented": new_status == "paused",
        }

    def update_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """原子更新直播间信息"""
        url = normalize_url(payload.get("url") or "")
        new_anchor = (payload.get("anchor") or "").strip().replace("\r", "").replace("\n", "")
        new_quality = (payload.get("quality") or "").strip()

        if not url:
            raise ValueError("直播间地址不能为空")

        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            target_room = next((room for room in rooms if room["url"] == url), None)
            if not target_room:
                raise ValueError("未找到该直播间")

            final_anchor = new_anchor or target_room.get("anchor", "未命名主播")
            final_quality = new_quality if new_quality in QUALITY_CHOICES else target_room.get("quality", "原画")

            line_index = target_room["line"] - 1
            prefix = '#' if target_room["commented"] else ''
            lines[line_index] = f"{prefix}{final_quality},{url},主播: {final_anchor}\n"
            atomic_write_lines(self.url_config_path, lines, self.encoding)

        return {
            "url": url,
            "anchor": final_anchor,
            "quality": final_quality,
            "updated": True,
        }

    def batch_import_rooms(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量导入多行直播间链接，单次持锁原子写盘并去重。"""
        raw_text = payload.get("text")
        raw_items = payload.get("items")
        default_quality = (payload.get("quality") or "").strip() or self.default_quality_getter() or "原画"
        if default_quality not in QUALITY_CHOICES:
            default_quality = "原画"

        candidate_lines: List[str] = []
        if isinstance(raw_text, str):
            candidate_lines.extend(raw_text.splitlines())
        elif isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, str):
                    candidate_lines.append(item)
                elif isinstance(item, dict):
                    u = (item.get("url") or "").strip()
                    a = (item.get("anchor") or "").strip()
                    q = (item.get("quality") or default_quality).strip()
                    if u:
                        candidate_lines.append(f"{q},{u},主播: {a}" if a else f"{q},{u}")
        else:
            raise ValueError("请提供多行直播间链接文本")

        parsed_entries: List[Tuple[str, str, str]] = []
        errors: List[Dict[str, str]] = []
        for idx, raw_line in enumerate(candidate_lines, start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            quality, url, anchor = self._parse_room_line(stripped)
            if not any(q in stripped for q in QUALITY_CHOICES):
                quality = default_quality
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
                errors.append({"line": str(idx), "input": stripped[:120], "error": "直播间地址格式无效"})
                continue
            clean_anchor = (anchor or "未命名主播").replace("\r", "").replace("\n", "").strip() or "未命名主播"
            parsed_entries.append((quality, url, clean_anchor))

        if not parsed_entries and not errors:
            raise ValueError("未检测到可导入的直播间地址")

        added: List[Dict[str, str]] = []
        skipped: List[str] = []
        with self.url_file_lock:
            lines = self._read_lines_locked()
            existing = {room["url"] for room in self._parse_rooms_from_lines(lines)}
            if lines and not lines[-1].endswith("\n"):
                lines[-1] = lines[-1] + "\n"
            for quality, url, anchor in parsed_entries:
                if url in existing:
                    skipped.append(url)
                    continue
                existing.add(url)
                lines.append(f"{quality},{url},主播: {anchor}\n")
                added.append({"quality": quality, "url": url, "anchor": anchor})
            if added:
                atomic_write_lines(self.url_config_path, lines, self.encoding)

        if added:
            self._notify_resumed([item["url"] for item in added])

        return {
            "added_count": len(added),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "added": added,
            "skipped": skipped,
            "errors": errors,
        }

    def batch_toggle_rooms(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量暂停或恢复指定直播间。"""
        urls = payload.get("urls", [])
        action = (payload.get("action") or "").strip().lower()
        if not urls or not isinstance(urls, list):
            raise ValueError("urls参数必须是非空数组")
        if action not in ("pause", "resume"):
            raise ValueError("action 参数必须是 pause 或 resume")

        normalized_urls = {normalize_url(u) for u in urls if isinstance(u, str) and u.strip()}
        if not normalized_urls:
            raise ValueError("urls参数必须包含有效的直播间地址")

        updated_urls: List[str] = []
        with self.url_file_lock:
            lines = self._read_lines_locked()
            rooms = self._parse_rooms_from_lines(lines)
            for room in rooms:
                if room["url"] not in normalized_urls:
                    continue
                line_index = room["line"] - 1
                line = lines[line_index]
                if action == "pause" and not room["commented"]:
                    lines[line_index] = "#" + line
                    updated_urls.append(room["url"])
                elif action == "resume" and room["commented"]:
                    lines[line_index] = line.lstrip("#")
                    updated_urls.append(room["url"])
            if updated_urls:
                atomic_write_lines(self.url_config_path, lines, self.encoding)

        if updated_urls:
            if action == "pause":
                self._notify_stopped(updated_urls)
            else:
                self._notify_resumed(updated_urls)

        return {
            "action": action,
            "updated_count": len(updated_urls),
            "urls": updated_urls,
        }

    def delete_recordings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """安全删除单个或多个录制文件（严格限制在 download_dir 且仅限白名单媒体文件）。"""
        paths: List[str] = []
        if isinstance(payload.get("path"), str) and payload["path"].strip():
            paths.append(payload["path"].strip())
        if isinstance(payload.get("paths"), list):
            for p in payload["paths"]:
                if isinstance(p, str) and p.strip():
                    paths.append(p.strip())

        if not paths:
            raise ValueError("请指定要删除的录制文件路径")

        base_dir = Path(self.download_dir).resolve() if self.download_dir else None
        deleted: List[str] = []
        errors: List[Dict[str, str]] = []

        for rel_path in dict.fromkeys(paths):
            try:
                target = self.resolve_video_path(rel_path)
            except PermissionError:
                errors.append({"path": rel_path, "error": "拒绝访问该路径"})
                continue
            except FileNotFoundError:
                errors.append({"path": rel_path, "error": "文件不存在"})
                continue

            try:
                target.unlink()
                deleted.append(rel_path)
                # 清理空父目录，但绝不删除 download_dir 根目录
                if base_dir is not None:
                    parent = target.parent
                    while parent != base_dir and parent.is_relative_to(base_dir):
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
            except OSError as exc:
                errors.append({"path": rel_path, "error": str(exc)})

        if not deleted and errors:
            raise ValueError(errors[0]["error"])

        return {
            "deleted_count": len(deleted),
            "deleted": deleted,
            "errors": errors,
        }

    def get_disk_usage(self) -> Dict[str, Any]:
        """返回下载目录所在磁盘的总容量、已用、可用与使用率。"""
        target = self.download_dir
        if not target or not os.path.exists(target):
            return {}
        try:
            usage = shutil.disk_usage(target)
        except OSError:
            return {}
        gb = 1024 ** 3
        total_gb = round(usage.total / gb, 2)
        used_gb = round(usage.used / gb, 2)
        free_gb = round(usage.free / gb, 2)
        used_percent = round((usage.used / usage.total) * 100, 1) if usage.total > 0 else 0.0
        return {
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "used_percent": used_percent,
        }

    def list_cookie_platforms(self) -> List[Dict[str, Any]]:
        """返回支持网页热更新的平台列表及是否已配置（绝不返回明文 Cookie）。"""
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        with self.config_file_lock:
            parser.read(self.config_path, encoding=self.encoding)
        cookie_section: Dict[str, str] = {}
        if parser.has_section("Cookie"):
            cookie_section = {k.lower(): v for k, v in parser.items("Cookie")}
        result: List[Dict[str, Any]] = []
        for platform, option_name in COOKIE_PLATFORM_KEYS.items():
            val = (cookie_section.get(option_name.lower()) or "").strip()
            result.append({
                "platform": platform,
                "configured": bool(val),
            })
        return result

    def _update_ini_options_locked(self, updates_by_section: Dict[str, Dict[str, str]]) -> None:
        """在持 config_file_lock 下保注释原子更新 config.ini 指定段与键值。"""
        try:
            with open(self.config_path, "r", encoding=self.encoding, errors="ignore") as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []

        for section_name, kv_map in updates_by_section.items():
            remaining = {k.lower(): (k, v) for k, v in kv_map.items()}
            in_section = False
            section_found = False
            section_end = len(lines)

            for idx, raw_line in enumerate(lines):
                stripped = raw_line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    if in_section:
                        section_end = idx
                        break
                    if stripped[1:-1].strip() == section_name:
                        in_section = True
                        section_found = True
                    continue
                if in_section and not stripped.startswith(("#", ";")) and "=" in raw_line:
                    key_part = raw_line.split("=", 1)[0].strip()
                    key_lower = key_part.lower()
                    if key_lower in remaining:
                        _, new_val = remaining.pop(key_lower)
                        lines[idx] = f"{key_part} = {new_val}\n" if new_val != "" else f"{key_part} =\n"

            if remaining:
                new_lines = [
                    f"{orig_k} = {val}\n" if val != "" else f"{orig_k} =\n"
                    for orig_k, val in remaining.values()
                ]
                if section_found:
                    insert_at = section_end
                    if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
                        lines[insert_at - 1] += "\n"
                    lines[insert_at:insert_at] = new_lines
                else:
                    if lines and not lines[-1].endswith("\n"):
                        lines[-1] += "\n"
                    if lines and lines[-1].strip():
                        lines.append("\n")
                    lines.append(f"[{section_name}]\n")
                    lines.extend(new_lines)

        atomic_write_lines(self.config_path, lines, self.encoding)

    def read_basic_settings(self) -> Dict[str, Any]:
        """读取可在网页直接编辑的常用非敏感录制与推送参数。"""
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        with self.config_file_lock:
            parser.read(self.config_path, encoding=self.encoding)

        def get_opt(section: str, key: str, default: str) -> str:
            if not parser.has_section(section):
                return default
            key_lower = key.lower()
            for opt_k, opt_v in parser.items(section):
                if opt_k.lower() == key_lower:
                    return (opt_v or "").strip()
            return default

        def as_int(raw: str, default: int) -> int:
            try:
                return int(str(raw).strip())
            except ValueError:
                return default

        def as_float(raw: str, default: float) -> float:
            try:
                return float(str(raw).strip())
            except ValueError:
                return default

        def as_bool(raw: str, default: bool) -> bool:
            s = (raw or "").strip()
            if s == "是":
                return True
            if s == "否":
                return False
            return default

        quality = get_opt("录制设置", "原画|超清|高清|标清|流畅", "原画")
        if quality not in QUALITY_CHOICES:
            quality = "原画"
        fmt = get_opt("录制设置", "视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频", "ts").lower()
        if fmt not in VIDEO_FORMAT_CHOICES:
            fmt = "ts"

        return {
            "delay_seconds": as_int(get_opt("录制设置", "循环时间(秒)", "600"), 600),
            "default_quality": quality,
            "video_format": fmt,
            "split_enabled": as_bool(get_opt("录制设置", "分段录制是否开启", "是"), True),
            "split_seconds": as_int(get_opt("录制设置", "视频分段时间(秒)", "1800"), 1800),
            "convert_to_mp4": as_bool(get_opt("录制设置", "录制完成后自动转为mp4格式", "是"), True),
            "disk_limit_gb": as_float(get_opt("录制设置", "录制空间剩余阈值(gb)", "1.0"), 1.0),
            "max_threads": as_int(get_opt("录制设置", "同一时间访问网络的线程数", "3"), 3),
            "push_channels": get_opt("推送配置", "直播状态推送渠道", ""),
            "push_on_start": as_bool(get_opt("推送配置", "开播推送开启(是/否)", "是"), True),
            "push_on_end": as_bool(get_opt("推送配置", "关播推送开启(是/否)", "否"), False),
            "notify_only": as_bool(get_opt("推送配置", "只推送通知不录制(是/否)", "否"), False),
            "test_push_available": self.test_push_fn is not None,
        }

    def update_basic_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """校验并热保存常用非敏感录制与推送参数到 config.ini（3 秒内自动生效）。"""
        def parse_int_range(name: str, val: Any, low: int, high: int) -> int:
            try:
                num = int(val)
            except (TypeError, ValueError):
                raise ValueError(f"{name} 必须是整数") from None
            if not low <= num <= high:
                raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
            return num

        def parse_float_range(name: str, val: Any, low: float, high: float) -> float:
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise ValueError(f"{name} 必须是数字") from None
            if not low <= num <= high:
                raise ValueError(f"{name} 必须在 {low} 到 {high} 之间")
            return round(num, 2)

        def parse_bool_zh(val: Any) -> str:
            if isinstance(val, bool):
                return "是" if val else "否"
            if str(val).strip().lower() in ("true", "1", "是", "yes"):
                return "是"
            return "否"

        rec_updates: Dict[str, str] = {}
        push_updates: Dict[str, str] = {}

        if "delay_seconds" in payload:
            rec_updates["循环时间(秒)"] = str(parse_int_range("循环时间(秒)", payload["delay_seconds"], 10, 86400))
        if "default_quality" in payload:
            q = str(payload["default_quality"] or "").strip()
            if q not in QUALITY_CHOICES:
                raise ValueError(f"不支持的默认画质: {q}")
            rec_updates["原画|超清|高清|标清|流畅"] = q
        if "video_format" in payload:
            fmt = str(payload["video_format"] or "").strip().lower()
            if fmt not in VIDEO_FORMAT_CHOICES:
                raise ValueError(f"不支持的视频保存格式: {fmt}")
            rec_updates["视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频"] = fmt
        if "split_enabled" in payload:
            rec_updates["分段录制是否开启"] = parse_bool_zh(payload["split_enabled"])
        if "split_seconds" in payload:
            rec_updates["视频分段时间(秒)"] = str(parse_int_range("视频分段时间(秒)", payload["split_seconds"], 60, 43200))
        if "convert_to_mp4" in payload:
            rec_updates["录制完成后自动转为mp4格式"] = parse_bool_zh(payload["convert_to_mp4"])
        if "disk_limit_gb" in payload:
            rec_updates["录制空间剩余阈值(gb)"] = str(parse_float_range("磁盘剩余阈值(GB)", payload["disk_limit_gb"], 0.5, 1000.0))
        if "max_threads" in payload:
            rec_updates["同一时间访问网络的线程数"] = str(parse_int_range("并发网络线程数", payload["max_threads"], 1, 20))

        if "push_channels" in payload:
            channels = str(payload["push_channels"] or "").replace("\r", "").replace("\n", "").strip()
            if len(channels) > 120:
                raise ValueError("推送渠道字符串过长")
            push_updates["直播状态推送渠道"] = channels
        if "push_on_start" in payload:
            push_updates["开播推送开启(是/否)"] = parse_bool_zh(payload["push_on_start"])
        if "push_on_end" in payload:
            push_updates["关播推送开启(是/否)"] = parse_bool_zh(payload["push_on_end"])
        if "notify_only" in payload:
            push_updates["只推送通知不录制(是/否)"] = parse_bool_zh(payload["notify_only"])

        updates: Dict[str, Dict[str, str]] = {}
        if rec_updates:
            updates["录制设置"] = rec_updates
        if push_updates:
            updates["推送配置"] = push_updates
        if not updates:
            raise ValueError("未提供需要更新的设置项")

        with self.config_file_lock:
            self._update_ini_options_locked(updates)

        return self.read_basic_settings()

    def update_platform_cookie(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """热更新指定平台的 Cookie 至 config.ini（保留原注释与其他段，且不回显明文）。"""
        platform = (payload.get("platform") or "").strip()
        cookie_value = str(payload.get("cookie") or "").replace("\r", "").replace("\n", "").strip()

        if platform not in COOKIE_PLATFORM_KEYS:
            raise ValueError("不支持的平台名称")

        option_name = COOKIE_PLATFORM_KEYS[platform]
        with self.config_file_lock:
            self._update_ini_options_locked({"Cookie": {option_name: cookie_value}})

        # 立即同步到 CookieHealthMonitor 触发状态刷新/复检
        if self.cookie_monitor is not None:
            parser = configparser.RawConfigParser()
            parser.optionxform = str
            with self.config_file_lock:
                parser.read(self.config_path, encoding=self.encoding)
            cookie_section = {k.lower(): v for k, v in parser.items("Cookie")} if parser.has_section("Cookie") else {}
            sync_payload = {
                p: (cookie_section.get(opt.lower()) or "").strip()
                for p, opt in COOKIE_PLATFORM_KEYS.items()
            }
            self.cookie_monitor.sync_cookies(sync_payload)

        return {
            "ok": True,
            "platform": platform,
            "configured": bool(cookie_value),
        }

    def read_logs(
        self,
        *,
        log_key: str = "streamget",
        level: str = "ALL",
        keyword: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        """读取并脱敏最近日志行，支持按文件、级别与关键词过滤。"""
        selected_key = log_key if log_key in LOG_FILE_MAP else "streamget"
        clamped_limit = max(20, min(1000, int(limit or 200)))
        level_upper = (level or "ALL").strip().upper()
        kw_lower = (keyword or "").strip().lower()

        if not self.log_dir:
            return {
                "file": selected_key,
                "available_files": list(LOG_FILE_MAP.keys()),
                "total_matched": 0,
                "lines": [],
                "updated_at": datetime.datetime.now().isoformat(),
            }

        log_path = Path(self.log_dir) / LOG_FILE_MAP[selected_key]
        if not log_path.is_file():
            return {
                "file": selected_key,
                "available_files": list(LOG_FILE_MAP.keys()),
                "total_matched": 0,
                "lines": [],
                "updated_at": datetime.datetime.now().isoformat(),
            }

        try:
            # 最多读取尾部 512KB，避免大文件阻塞内存
            file_size = log_path.stat().st_size
            read_bytes = min(file_size, 512 * 1024)
            with open(log_path, "rb") as f:
                if file_size > read_bytes:
                    f.seek(file_size - read_bytes)
                    f.readline()  # 丢弃可能截断的首行
                raw_text = f.read().decode("utf-8", errors="replace")
        except OSError as exc:
            if self.logger:
                self.logger.warning(f"读取日志文件失败 {log_path}: {exc}")
            raw_text = ""

        matched: List[str] = []
        for raw_line in raw_text.splitlines():
            line = sanitize_log_line(raw_line)
            if not line:
                continue
            if level_upper != "ALL":
                if f"| {level_upper}" not in line.upper():
                    continue
            if kw_lower and kw_lower not in line.lower():
                continue
            matched.append(line)

        return {
            "file": selected_key,
            "available_files": list(LOG_FILE_MAP.keys()),
            "total_matched": len(matched),
            "lines": matched[-clamped_limit:],
            "updated_at": datetime.datetime.now().isoformat(),
        }

    def resolve_video_path(self, video_path: str) -> Path:
        """严格校验并解析录制文件路径，防御目录穿越、符号链接逃逸和非媒体文件访问。"""
        if not self.download_dir:
            raise FileNotFoundError("Download directory not configured")
        if not video_path or "\x00" in video_path:
            raise PermissionError("Invalid video path")

        base_dir = Path(self.download_dir).resolve()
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

    def list_live_rooms(self) -> List[Dict[str, Any]]:
        now = datetime.datetime.now()
        with self.recording_lock:
            active_names = list(self.recording_state)
        with self.recording_sessions_lock:
            session_copy = {k: v.copy() for k, v in self.recording_sessions.items()}

        live_rooms: List[Dict[str, Any]] = []
        for record_name in active_names:
            start_time, quality = self.recording_time.get(record_name, [None, None])
            if not isinstance(start_time, datetime.datetime):
                continue
            session = session_copy.get(record_name, {})
            duration = max(0, int((now - start_time).total_seconds()))
            bytes_written = int(session.get("bytes_written") or 0)
            live_rooms.append({
                "record_name": record_name,
                "anchor_name": session.get("anchor_name") or record_name.split(" ", maxsplit=1)[-1],
                "platform": session.get("platform", "未知平台"),
                "title": session.get("title", ""),
                "quality": session.get("quality") or quality,
                "live_url": session.get("record_url", ""),
                "start_time": start_time.isoformat(),
                "duration": duration,
                "bitrate": session.get("bitrate", ""),
                "size_mb": round(bytes_written / (1024 * 1024), 2) if bytes_written > 0 else 0.0,
                "stall_restarts": int(session.get("stall_restarts") or 0),
            })
        live_rooms.sort(key=lambda item: item["record_name"])
        return live_rooms

    def list_wx_rooms(self) -> List[Dict[str, Any]]:
        # 只投影展示字段：不把原始 error 文本（可能含上游地址或路径）返回给页面。
        return [
            {
                "account": str(room.get("account") or ""),
                "anchor": str(room.get("anchor") or ""),
                "enabled": bool(room.get("enabled")),
                "status": str(room.get("status") or ""),
                "error": bool(room.get("error")),
            }
            for room in self.wx_recorder.list_rooms()
        ]

    def nas_status(self) -> Dict[str, Any]:
        # 只投影展示字段：不返回 root、items[].error、attempts 等可能含路径或上游细节的值。
        status = self.nas_archive.status()
        items = []
        for item in status.get("items") or []:
            targets = item.get("targets") or {}
            items.append({
                "name": str(item.get("name") or ""),
                "path": str(item.get("path") or ""),
                "anchor": str(item.get("anchor") or ""),
                "platform": str(item.get("platform") or ""),
                "recorded_at": str(item.get("recorded_at") or ""),
                "state": str(item.get("state") or ""),
                "targets": {
                    str(target): str(state if isinstance(state, str) else "")
                    for target, state in (targets.items() if isinstance(targets, dict) else ())
                },
            })
        return {
            "enabled": bool(status.get("enabled")),
            "ready_count": int(status.get("ready_count") or 0),
            "pending_count": int(status.get("pending_count") or 0),
            "failed_count": int(status.get("failed_count") or 0),
            "items": items,
        }

    def list_recordings(self) -> List[Dict[str, Any]]:
        """列出所有录制的视频文件"""
        if not self.download_dir or not os.path.exists(self.download_dir):
            return []

        recordings = []

        try:
            # 遍历下载目录
            for root, dirs, files in os.walk(self.download_dir):
                for filename in files:
                    extension = os.path.splitext(filename)[1]
                    if extension.lower() in VIDEO_CONTENT_TYPES:
                        filepath = os.path.join(root, filename)
                        rel_path = os.path.relpath(filepath, self.download_dir)

                        try:
                            stat = os.stat(filepath)
                            file_size = stat.st_size
                            modified_time = datetime.datetime.fromtimestamp(stat.st_mtime)

                            # 提取主播名和平台
                            path_parts = rel_path.split(os.sep)
                            if self.nas_archive is not None and len(path_parts) >= 4:
                                platform, anchor = path_parts[-4], path_parts[-3]
                            else:
                                platform = path_parts[0] if len(path_parts) > 0 else "未知"
                                anchor = path_parts[1] if len(path_parts) > 1 else "未知"

                            probe_meta = self.media_probe.get_or_schedule(
                                Path(filepath), stat.st_mtime_ns, file_size
                            )
                            item: Dict[str, Any] = {
                                "filename": filename,
                                "path": rel_path.replace(os.sep, '/'),  # 统一使用 / 分隔符
                                "size": file_size,
                                "size_mb": round(file_size / 1024 / 1024, 2),
                                "modified": modified_time.isoformat(),
                                "extension": extension,
                                "platform": platform,
                                "anchor": anchor,
                                "probed": bool(probe_meta and probe_meta.get("probed")),
                            }
                            if probe_meta:
                                item["duration_sec"] = probe_meta.get("duration_sec")
                                item["duration_text"] = probe_meta.get("duration_text", "")
                                item["resolution"] = probe_meta.get("resolution", "")
                                item["codec"] = probe_meta.get("codec", "")
                                item["media_valid"] = probe_meta.get("valid", True)
                            recordings.append(item)
                        except (OSError, IOError) as e:
                            if self.logger:
                                self.logger.warning(f"无法读取文件信息: {filepath}, 错误: {e}")
                            continue

            # 按修改时间降序排序（最新的在前）
            recordings.sort(key=lambda x: x["modified"], reverse=True)

        except Exception as e:
            if self.logger:
                self.logger.error(f"列出录制文件时出错: {e}")
            return []

        return recordings

    def _parse_room_line(self, line: str) -> Tuple[str, str, str]:
        default_quality = self.default_quality_getter() or "原画"
        anchor = ""

        if '主播:' in line:
            parts = line.split('主播:', maxsplit=1)
            line = parts[0].strip().rstrip(',')
            anchor = parts[1].strip()
        elif '主播：' in line:
            parts = line.split('主播：', maxsplit=1)
            line = parts[0].strip().rstrip(',')
            anchor = parts[1].strip()

        if re.search('[,，]', line):
            split_line = re.split('[,，]', line, maxsplit=2)
        else:
            split_line = [line, '']

        if len(split_line) == 1:
            url = split_line[0].strip()
            quality = default_quality
        elif len(split_line) == 2:
            first, second = split_line
            if self._contains_url(first.strip()):
                url = first.strip()
                quality = default_quality
                anchor = anchor or second.strip()
            else:
                quality = first.strip() or default_quality
                url = second.strip()
        else:
            quality = split_line[0].strip() or default_quality
            url = split_line[1].strip()
            anchor = anchor or split_line[2].strip()

        if "://" not in url:
            url = f"https://{url}"

        if quality not in QUALITY_CHOICES:
            quality = default_quality

        anchor = anchor.strip()
        if anchor.startswith("主播"):
            anchor = anchor.split(":", maxsplit=1)[-1].split("：", maxsplit=1)[-1].strip()
        return quality, url, anchor

    @staticmethod
    def _contains_url(value: str) -> bool:
        pattern = r"(https?://)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?"
        return re.search(pattern, value) is not None


class ThreadedHTTPServer(ThreadingMixIn, TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class DashboardRequestHandler(SimpleHTTPRequestHandler):
    server_version = "DouyinLiveRecorderDashboard/1.0"
    _PUBLIC_API_PATHS = frozenset({"/api/auth/status", "/api/auth/login", "/api/auth/logout"})

    def __init__(self, *args, state: DashboardState, static_dir: Path, **kwargs):
        self.state = state
        self.static_dir = static_dir
        self._pending_cookies: List[str] = []
        super().__init__(*args, directory=str(static_dir), **kwargs)

    def _is_secure_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _require_auth(self, method: str, path: str) -> bool:
        auth = self.state.auth
        if auth is None or not auth.enabled:
            return True
        if not path.startswith("/api/") or path in self._PUBLIC_API_PATHS:
            return True
        ok, bearer, needs_sync = auth.authenticate_request(method, path, self.headers)
        if not ok:
            self._json_response({"error": "未认证：请先登录", "auth_required": True}, status=401)
            return False
        if needs_sync and bearer:
            ttl = auth.remaining_ttl(bearer)
            if ttl > 0:
                self._pending_cookies.append(
                    auth.build_set_cookie_header(bearer, ttl, secure=self._is_secure_request())
                )
        return True

    def do_HEAD(self):
        parsed = urlparse(self.path)
        query_params = parse_qs(parsed.query)
        if not self._require_auth("HEAD", parsed.path):
            return
        if parsed.path.startswith("/api/video/stream/"):
            video_path = unquote(parsed.path[18:])
            return self._serve_remux_stream(video_path, head_only=True)
        if parsed.path.startswith("/api/video/"):
            video_path = unquote(parsed.path[11:])
            return self._serve_video(video_path, query_params=query_params, head_only=True)
        return super().do_HEAD()

    def do_GET(self):
        parsed = urlparse(self.path)
        query_params = parse_qs(parsed.query)
        if not self._require_auth("GET", parsed.path):
            return

        # 鉴权状态
        if parsed.path == "/api/auth/status":
            auth = self.state.auth
            enabled = bool(auth and auth.enabled)
            authenticated = True
            if enabled:
                authenticated, _, _ = auth.authenticate_request("GET", "/api/status", self.headers)
            return self._json_response({
                "enabled": enabled,
                "authenticated": authenticated,
                "username": auth.username if enabled else "",
            })

        # API 路由
        if parsed.path == "/api/config":
            if self.state.nas_settings is not None:
                return self._json_response({"config": {}})
            return self._json_response({"config": self.state.read_config()})
        if parsed.path == "/api/rooms":
            return self._json_response({"rooms": self.state.list_rooms()})
        if parsed.path == "/api/wx/rooms":
            if self.state.wx_recorder is None:
                return self._json_response({"error": "视频号监控未启用"}, status=404)
            return self._json_response({"rooms": self.state.list_wx_rooms()})
        if parsed.path == "/api/nas/status":
            if self.state.nas_archive is None:
                return self._json_response({"error": "NAS 归档未启用"}, status=404)
            return self._json_response(self.state.nas_status())
        if parsed.path == "/api/nas/settings":
            if self.state.nas_settings is None:
                return self._json_response({"error": "NAS 设置不可用"}, status=404)
            try:
                return self._json_response({"settings": self.state.nas_settings.snapshot()})
            except (ValueError, RuntimeError) as exc:
                return self._json_response({"error": str(exc)}, status=400)
        if parsed.path == "/api/live":
            return self._json_response({"live": self.state.list_live_rooms()})
        if parsed.path == "/api/cookies/health":
            health = self.state.cookie_monitor.snapshot() if self.state.cookie_monitor is not None else {}
            return self._json_response({
                "cookies": health,
                "platforms": self.state.list_cookie_platforms(),
            })
        if parsed.path == "/api/settings/basic":
            return self._json_response({"settings": self.state.read_basic_settings()})
        if parsed.path == "/api/logs":
            log_key = (query_params.get("file", ["streamget"])[0] or "streamget").strip().lower()
            level = (query_params.get("level", ["ALL"])[0] or "ALL").strip().upper()
            keyword = query_params.get("q", [""])[0] or ""
            try:
                limit = int(query_params.get("lines", ["200"])[0] or "200")
            except ValueError:
                limit = 200
            return self._json_response(
                self.state.read_logs(log_key=log_key, level=level, keyword=keyword, limit=limit)
            )
        if parsed.path == "/api/status":
            disk_guard = self.state.disk_guard
            cookie_monitor = self.state.cookie_monitor
            disk_usage = self.state.get_disk_usage()
            free_gb = disk_guard.last_free_gb if (disk_guard is not None and disk_guard.last_free_gb is not None) else disk_usage.get("free_gb")
            return self._json_response({
                "monitoring": self.state.monitoring_getter(),
                "nas_enabled": self.state.nas_archive is not None,
                "wx_enabled": self.state.wx_recorder is not None,
                "nas_settings_available": self.state.nas_settings is not None,
                "auth_enabled": bool(self.state.auth and self.state.auth.enabled),
                "disk_paused": bool(disk_guard and disk_guard.is_paused),
                "disk_free_gb": free_gb,
                "disk_total_gb": disk_usage.get("total_gb"),
                "disk_used_gb": disk_usage.get("used_gb"),
                "disk_used_percent": disk_usage.get("used_percent"),
                "cookie_alerts": cookie_monitor.alert_count() if cookie_monitor is not None else 0,
                "timestamp": datetime.datetime.now().isoformat(),
            })
        if parsed.path == "/api/recordings":
            return self._json_response({"recordings": self.state.list_recordings()})

        # 视频文件服务（转封装流路由需优先于 /api/video/）
        if parsed.path.startswith("/api/video/stream/"):
            video_path = unquote(parsed.path[18:])
            return self._serve_remux_stream(video_path, head_only=False)

        if parsed.path.startswith("/api/video/"):
            video_path = unquote(parsed.path[11:])  # 移除 /api/video/ 前缀
            return self._serve_video(video_path, query_params=query_params, head_only=False)

        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self._require_auth("POST", parsed.path):
            return
        try:
            payload = self._read_json_body()
        except ValueError:
            return self._json_response({"error": "JSON格式错误"}, status=400)

        if parsed.path == "/api/auth/login":
            auth = self.state.auth
            if auth is None or not auth.enabled:
                return self._json_response({"ok": True, "enabled": False, "token": ""})
            token, error, status = auth.login(
                str(payload.get("username") or ""),
                str(payload.get("password") or ""),
            )
            if token is None:
                return self._json_response({"error": error}, status=status)
            ttl = auth.remaining_ttl(token)
            self._pending_cookies.append(
                auth.build_set_cookie_header(token, ttl, secure=self._is_secure_request())
            )
            return self._json_response({"ok": True, "enabled": True, "token": token, "username": auth.username})

        if parsed.path == "/api/auth/logout":
            auth = self.state.auth
            if auth is not None and auth.enabled:
                bearer = auth.extract_bearer_token(self.headers)
                cookie_tok = auth.extract_cookie_token(self.headers)
                if bearer:
                    auth.revoke(bearer)
                if cookie_tok and cookie_tok != bearer:
                    auth.revoke(cookie_tok)
                self._pending_cookies.append(
                    auth.build_clear_cookie_header(secure=self._is_secure_request())
                )
            return self._json_response({"ok": True})

        if parsed.path == "/api/wx/rooms":
            return self._update_wx_room(payload, "add")
        if parsed.path == "/api/wx/rooms/toggle":
            return self._update_wx_room(payload, "toggle")
        if parsed.path == "/api/nas/settings":
            if self.state.nas_settings is None:
                return self._json_response({"error": "NAS 设置不可用"}, status=404)
            try:
                return self._json_response({"settings": self.state.nas_settings.save(payload)})
            except (ValueError, RuntimeError) as exc:
                return self._json_response({"error": str(exc)}, status=400)
        if parsed.path == "/api/nas/settings/apply":
            if self.state.nas_settings is None or self.state.nas_apply_settings is None:
                return self._json_response({"error": "NAS 设置应用不可用"}, status=404)
            try:
                if not self.state.nas_settings.snapshot().get("restart_pending"):
                    raise ValueError("设置已生效，无需重新应用")
                self.state.nas_apply_settings()
            except (ValueError, RuntimeError) as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"ok": True})

        if parsed.path == "/api/rooms":
            try:
                room = self.state.add_room(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"room": room})

        if parsed.path == "/api/rooms/toggle":
            try:
                result = self.state.toggle_room_status(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/rooms/update":
            try:
                result = self.state.update_room(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/rooms/batch/import":
            try:
                result = self.state.batch_import_rooms(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/rooms/batch/toggle":
            try:
                result = self.state.batch_toggle_rooms(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/cookies/update":
            try:
                result = self.state.update_platform_cookie(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response(result)

        if parsed.path == "/api/rooms/check_now":
            try:
                result = self.state.trigger_room_check_now(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response(result)

        if parsed.path == "/api/settings/basic":
            try:
                settings = self.state.update_basic_settings(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"settings": settings})

        if parsed.path == "/api/push/test":
            if self.state.test_push_fn is None:
                return self._json_response({"error": "当前环境不支持推送测试"}, status=404)
            try:
                result = self.state.test_push_fn()
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return self._json_response({"error": f"推送测试失败: {exc}"}, status=500)
            return self._json_response({"result": result})

        return self._json_response({"error": "未知接口"}, status=404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if not self._require_auth("DELETE", parsed.path):
            return
        try:
            payload = self._read_json_body()
        except ValueError:
            return self._json_response({"error": "JSON格式错误"}, status=400)

        if parsed.path == "/api/wx/rooms":
            return self._update_wx_room(payload, "delete")

        if parsed.path == "/api/rooms":
            try:
                result = self.state.delete_room(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/rooms/batch":
            try:
                result = self.state.batch_delete_rooms(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        if parsed.path == "/api/recordings":
            try:
                result = self.state.delete_recordings(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"result": result})

        return self._json_response({"error": "未知接口"}, status=404)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length < 0:
            raise ValueError("Invalid Content-Length")
        body = self.rfile.read(length) if length else b"{}"
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object")
        return payload

    def _update_wx_room(self, payload: Dict[str, Any], action: str):
        recorder = self.state.wx_recorder
        if recorder is None:
            return self._json_response({"error": "视频号监控未启用"}, status=404)

        account = payload.get("account")
        if not isinstance(account, str) or not account.strip():
            return self._json_response({"error": "请输入视频号账号"}, status=400)
        account = account.strip()

        try:
            if action == "add":
                # anchor 可省略：WechatRecorder 会回退为账号显示名，并自行规范化 @finder 后缀。
                anchor = payload.get("anchor")
                if anchor is not None and not isinstance(anchor, str):
                    return self._json_response({"error": "主播昵称格式不正确"}, status=400)
                recorder.add_room(account, (anchor or "").strip())
            elif action == "toggle":
                enabled = payload.get("enabled")
                if not isinstance(enabled, bool):
                    return self._json_response({"error": "请选择启用或暂停"}, status=400)
                recorder.set_enabled(account, enabled)
            else:
                recorder.remove_room(account)
        except KeyError:
            return self._json_response({"error": "该视频号未在监控列表中"}, status=404)
        except ValueError:
            return self._json_response({"error": "请检查视频号账号及现有监控列表"}, status=400)

        return self._json_response({"ok": True})

    def log_message(self, format: str, *args):
        if self.state.logger:
            self.state.logger.debug("WebDashboard: " + format % args)
        else:
            super().log_message(format, *args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        for cookie_value in self._pending_cookies:
            self.send_header("Set-Cookie", cookie_value)
        self._pending_cookies.clear()
        super().end_headers()

    def _json_response(self, data: Dict[str, Any], status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _build_content_disposition(filename: str) -> str:
        ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "recording"
        utf8_encoded = quote(filename, safe="")
        return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'

    @staticmethod
    def _cleanup_subprocess(proc: Optional[subprocess.Popen]) -> None:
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

    def _start_remux_process(self, resolved_path: Path, transcode_audio: bool = False) -> Tuple[subprocess.Popen, bytes]:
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
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        first_chunk = proc.stdout.read(65536) if proc.stdout else b""
        return proc, first_chunk

    def _serve_remux_stream(self, video_path: str, *, head_only: bool = False):
        """将 TS/FLV/MKV 通过 FFmpeg 无损转封装为浏览器原生可播的 fragmented MP4 流。"""
        try:
            resolved_path = self.state.resolve_video_path(video_path)
        except PermissionError:
            self.send_error(403, "Access denied")
            return
        except FileNotFoundError:
            self.send_error(404, "File not found")
            return

        if resolved_path.suffix.lower() not in REMUX_MEDIA_EXTENSIONS:
            return self._serve_video(video_path, query_params={}, head_only=head_only)

        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        if not shutil.which("ffmpeg"):
            self._json_response({"error": "服务器未安装 FFmpeg，无法转封装播放该格式，请点击下载观看"}, status=503)
            return

        proc: Optional[subprocess.Popen] = None
        try:
            proc, first_chunk = self._start_remux_process(resolved_path, transcode_audio=False)
            if not first_chunk:
                self._cleanup_subprocess(proc)
                proc, first_chunk = self._start_remux_process(resolved_path, transcode_audio=True)

            if not first_chunk:
                err_msg = ""
                if proc.stderr:
                    err_msg = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                if self.state.logger:
                    self.state.logger.error(f"FFmpeg 转封装播放失败: {resolved_path}, {err_msg}")
                self._json_response({"error": "视频转封装失败，请尝试下载原文件播放"}, status=500)
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Connection", "close")
            self.end_headers()

            self.wfile.write(first_chunk)
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (IOError, OSError) as e:
            if self.state.logger:
                self.state.logger.error(f"转封装流传输异常: {resolved_path}, 错误: {e}")
        finally:
            self._cleanup_subprocess(proc)

    def _serve_video(
        self,
        video_path: str,
        *,
        query_params: Optional[Dict[str, List[str]]] = None,
        head_only: bool = False,
    ):
        """提供视频文件流服务，支持严格路径校验、Range 拖动、HEAD 与原文件下载"""
        try:
            full_path = self.state.resolve_video_path(video_path)
        except PermissionError:
            self.send_error(403, "Access denied")
            return
        except FileNotFoundError:
            self.send_error(404, "File not found")
            return

        is_download = bool(query_params and query_params.get("download", [""])[0] in ("1", "true", "yes"))
        disposition = self._build_content_disposition(full_path.name) if is_download else None

        try:
            content_type = VIDEO_CONTENT_TYPES.get(full_path.suffix.lower(), "application/octet-stream")
            file_size = full_path.stat().st_size
            range_header = self.headers.get('Range')
            if range_header and not is_download:
                # 解析范围请求
                range_match = re.match(r'bytes=(\d+)-(\d*)', range_header)
                if range_match:
                    start = int(range_match.group(1))
                    end = int(range_match.group(2)) if range_match.group(2) else file_size - 1

                    if start >= file_size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.end_headers()
                        return

                    end = min(end, file_size - 1)
                    length = end - start + 1

                    self.send_response(206)  # Partial Content
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(length))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()

                    if not head_only:
                        with open(full_path, 'rb') as f:
                            f.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk_size = min(65536, remaining)
                                chunk = f.read(chunk_size)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                else:
                    self.send_error(400, "Invalid Range header")
            else:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("Accept-Ranges", "bytes")
                if disposition:
                    self.send_header("Content-Disposition", disposition)
                self.end_headers()

                if not head_only:
                    with open(full_path, 'rb') as f:
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)

        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (IOError, OSError) as e:
            if self.state.logger:
                self.state.logger.error(f"提供视频文件时出错: {full_path}, 错误: {e}")
            self.send_error(500, "Internal server error")


class DashboardServer:
    def __init__(self, state: DashboardState, host: str, port: int, static_dir: Path):
        self.state = state
        self.host = host
        self.port = port
        self.static_dir = static_dir
        self._httpd: ThreadedHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self):
        if self._httpd:
            return
        handler = partial(DashboardRequestHandler, state=self.state, static_dir=self.static_dir)
        self._httpd = ThreadedHTTPServer((self.host, self.port), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="dashboard_server", daemon=True)
        self._thread.start()
        if self.state.logger:
            self.state.logger.info(f"Web控制台已启动: http://{self.host}:{self.port}")

    def stop(self):
        if not self._httpd:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        self._thread = None
