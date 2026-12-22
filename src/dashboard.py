# -*- coding: utf-8 -*-
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, TCPServer
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .config_store import (
    COOKIE_PLATFORM_KEYS,
    LOG_FILE_MAP,
    QUALITY_CHOICES,
    VIDEO_FORMAT_CHOICES,
    list_cookie_platforms,
    read_basic_settings,
    read_sanitized_config,
    read_tail_logs,
    sanitize_log_line,
    update_basic_settings,
    update_platform_cookie,
)
from .lifecycle import RoomHealthTracker, atomic_write_lines, normalize_url
from .media_probe import MediaProbeCache
from .platform_guard import detect_platform
from .media_stream import (
    REMUX_MEDIA_EXTENSIONS,
    VIDEO_CONTENT_TYPES,
    resolve_safe_media_path,
    serve_remux_stream,
    serve_video_file,
    serve_video_thumbnail,
)
from .qr_login import QRLoginManager
from .retention import (
    RetentionPolicy,
    execute_retention_cleanup,
    plan_retention_cleanup,
    read_retention_policy,
    save_retention_policy,
)
from .storage_layout import (
    format_room_line,
    normalize_platform_folder,
    parse_recording_path,
    parse_room_line,
    resolve_effective_ip,
    validate_ip_name,
)

if TYPE_CHECKING:
    from .cookie_health import CookieHealthMonitor
    from .dashboard_auth import DashboardAuth
    from .nas_archive import NasArchive
    from .watchdog import DiskGuard
    from .wechat_recorder import WechatRecorder

__all__ = [
    "COOKIE_PLATFORM_KEYS",
    "LOG_FILE_MAP",
    "QUALITY_CHOICES",
    "REMUX_MEDIA_EXTENSIONS",
    "VIDEO_CONTENT_TYPES",
    "VIDEO_FORMAT_CHOICES",
    "DashboardRequestHandler",
    "DashboardServer",
    "DashboardState",
    "ThreadedHTTPServer",
    "sanitize_log_line",
]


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
    thumb_cache_dir: Optional[str] = None
    room_health: RoomHealthTracker | None = None
    on_check_now: Callable[[str], bool] | None = None
    test_push_fn: Callable[[], Dict[str, Any]] | None = None
    media_probe: MediaProbeCache = field(default_factory=MediaProbeCache)
    qr_login: QRLoginManager | None = None
    on_urls_stopped: Callable[[List[str]], None] | None = None
    on_urls_resumed: Callable[[List[str]], None] | None = None
    live_webhook: Any | None = None
    poll_schedule_getter: Callable[[], Dict[str, Any]] | None = None
    config_file_lock: threading.Lock = field(default_factory=threading.Lock)

    def get_qr_login(self) -> QRLoginManager:
        if self.qr_login is None:
            self.qr_login = QRLoginManager(
                on_cookie_obtained=lambda platform, cookie: self.update_platform_cookie(
                    {"platform": platform, "cookie": cookie}
                ),
                logger=self.logger,
            )
        return self.qr_login

    def list_qr_platforms(self) -> List[Dict[str, Any]]:
        return self.get_qr_login().list_platforms()

    def start_qr_login(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        platform = str(payload.get("platform") or "").strip()
        return self.get_qr_login().start_session(platform)

    def get_qr_status(self, session_id: str) -> Dict[str, Any]:
        return self.get_qr_login().get_status(session_id)

    def cancel_qr_login(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        session_id = str(payload.get("session_id") or "").strip()
        return self.get_qr_login().cancel_session(session_id)

    def close_qr_sessions(self) -> None:
        if self.qr_login is not None:
            self.qr_login.close_all()

    def read_config(self) -> Dict[str, Dict[str, str]]:
        return read_sanitized_config(self.config_path, self.encoding, self.config_file_lock)

    def _read_lines_locked(self) -> List[str]:
        try:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                return file.readlines()
        except FileNotFoundError:
            return []

    def _parse_rooms_from_lines(self, lines: List[str]) -> List[Dict[str, Any]]:
        rooms: List[Dict[str, Any]] = []
        default_quality = self.default_quality_getter() or "原画"
        for idx, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            commented = stripped.startswith('#')
            clean_line = stripped.lstrip('#').strip()
            if not clean_line:
                continue
            quality, url, anchor, ip = parse_room_line(
                clean_line,
                default_quality=default_quality,
                quality_choices=QUALITY_CHOICES,
            )
            if not url:
                continue
            platform = detect_platform(url)
            effective_ip = resolve_effective_ip(ip, anchor, fallback="") if (ip or anchor) else ""
            rooms.append({
                "line": idx,
                "quality": quality,
                "url": url,
                "anchor": anchor,
                "ip": ip,
                "effective_ip": effective_ip,
                "platform": platform,
                "platform_folder": normalize_platform_folder(platform),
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
        ip = validate_ip_name(payload.get("ip"))
        quality = (payload.get("quality") or "").strip() or self.default_quality_getter() or "原画"

        if not url:
            raise ValueError("直播间地址不能为空")

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("直播间地址格式不正确，请使用 http:// 或 https:// 链接")

        quality = quality if quality in QUALITY_CHOICES else "原画"
        anchor = anchor or "未命名主播"
        line = format_room_line(quality, url, anchor, ip)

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
            "ip": ip,
            "effective_ip": resolve_effective_ip(ip, anchor),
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
        has_ip_field = "ip" in payload
        validated_ip = validate_ip_name(payload.get("ip")) if has_ip_field else ""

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
            final_ip = validated_ip if has_ip_field else str(target_room.get("ip") or "")

            line_index = target_room["line"] - 1
            lines[line_index] = format_room_line(
                final_quality,
                url,
                final_anchor,
                final_ip,
                commented=bool(target_room["commented"]),
            )
            atomic_write_lines(self.url_config_path, lines, self.encoding)

        return {
            "url": url,
            "anchor": final_anchor,
            "ip": final_ip,
            "effective_ip": resolve_effective_ip(final_ip, final_anchor),
            "quality": final_quality,
            "updated": True,
        }

    def batch_import_rooms(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量导入多行直播间链接，单次持锁原子写盘并去重。"""
        raw_text = payload.get("text")
        raw_items = payload.get("items")
        default_ip = validate_ip_name(payload.get("ip"))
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
                    item_ip = validate_ip_name(item.get("ip"))
                    q = (item.get("quality") or default_quality).strip()
                    if u:
                        ip_part = f",IP: {item_ip}" if item_ip else ""
                        candidate_lines.append(f"{q},{u},主播: {a}{ip_part}" if a else f"{q},{u}{ip_part}")
        else:
            raise ValueError("请提供多行直播间链接文本")

        parsed_entries: List[Tuple[str, str, str, str]] = []
        errors: List[Dict[str, str]] = []
        for idx, raw_line in enumerate(candidate_lines, start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            quality, url, anchor, line_ip = parse_room_line(
                stripped,
                default_quality=default_quality,
                quality_choices=QUALITY_CHOICES,
            )
            if not any(q in stripped for q in QUALITY_CHOICES):
                quality = default_quality
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
                errors.append({"line": str(idx), "input": stripped[:120], "error": "直播间地址格式无效"})
                continue
            try:
                final_ip = validate_ip_name(line_ip) if line_ip else default_ip
            except ValueError as exc:
                errors.append({"line": str(idx), "input": stripped[:120], "error": str(exc)})
                continue
            clean_anchor = (anchor or "未命名主播").replace("\r", "").replace("\n", "").strip() or "未命名主播"
            parsed_entries.append((quality, url, clean_anchor, final_ip))

        if not parsed_entries and not errors:
            raise ValueError("未检测到可导入的直播间地址")

        added: List[Dict[str, str]] = []
        skipped: List[str] = []
        with self.url_file_lock:
            lines = self._read_lines_locked()
            existing = {room["url"] for room in self._parse_rooms_from_lines(lines)}
            if lines and not lines[-1].endswith("\n"):
                lines[-1] = lines[-1] + "\n"
            for quality, url, anchor, ip in parsed_entries:
                if url in existing:
                    skipped.append(url)
                    continue
                existing.add(url)
                lines.append(format_room_line(quality, url, anchor, ip))
                added.append({
                    "quality": quality,
                    "url": url,
                    "anchor": anchor,
                    "ip": ip,
                    "effective_ip": resolve_effective_ip(ip, anchor),
                })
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
        return list_cookie_platforms(self.config_path, self.encoding, self.config_file_lock)

    def read_basic_settings(self) -> Dict[str, Any]:
        return read_basic_settings(
            self.config_path,
            self.encoding,
            self.config_file_lock,
            test_push_available=self.test_push_fn is not None,
        )

    def update_basic_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return update_basic_settings(
            self.config_path,
            self.encoding,
            self.config_file_lock,
            payload,
            test_push_available=self.test_push_fn is not None,
        )

    def update_platform_cookie(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return update_platform_cookie(
            self.config_path,
            self.encoding,
            self.config_file_lock,
            payload,
            cookie_monitor=self.cookie_monitor,
        )

    def read_logs(
        self,
        *,
        log_key: str = "streamget",
        level: str = "ALL",
        keyword: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        return read_tail_logs(
            self.log_dir,
            log_key=log_key,
            level=level,
            keyword=keyword,
            limit=limit,
            logger=self.logger,
        )

    def resolve_video_path(self, video_path: str) -> Path:
        return resolve_safe_media_path(self.download_dir, video_path)

    def get_thumb_cache_dir(self) -> Optional[str]:
        if self.thumb_cache_dir:
            return self.thumb_cache_dir
        if self.config_path:
            return str(Path(self.config_path).resolve().parent / ".thumbs")
        return None

    def compute_recording_stats(self) -> Dict[str, Any]:
        """统计录播媒体库总文件数、总体积、已探测总时长、近 7 天及平台/主播 Top 分布。"""
        recordings = self.list_recordings()
        now = datetime.datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        seven_days_ago = now - datetime.timedelta(days=7)

        total_bytes = 0
        total_duration_sec = 0.0
        probed_count = 0
        today_count = 0
        recent_7d_count = 0
        recent_7d_bytes = 0
        by_platform: Dict[str, Dict[str, Any]] = {}
        by_anchor: Dict[str, Dict[str, Any]] = {}

        for rec in recordings:
            size = int(rec.get("size") or 0)
            total_bytes += size
            dur = rec.get("duration_sec")
            if isinstance(dur, (int, float)) and dur > 0:
                total_duration_sec += float(dur)
                probed_count += 1

            mod_str = str(rec.get("modified") or "")
            if mod_str.startswith(today_str):
                today_count += 1
            try:
                mod_dt = datetime.datetime.fromisoformat(mod_str.replace(" ", "T"))
                if mod_dt >= seven_days_ago:
                    recent_7d_count += 1
                    recent_7d_bytes += size
            except ValueError:
                pass

            plat = str(rec.get("platform") or "未知")
            anchor = str(rec.get("ip") or rec.get("anchor") or "未知")
            p_item = by_platform.setdefault(plat, {"platform": plat, "count": 0, "size": 0})
            p_item["count"] += 1
            p_item["size"] += size

            a_item = by_anchor.setdefault(
                anchor,
                {"anchor": anchor, "ip": anchor, "platforms": set(), "count": 0, "size": 0},
            )
            a_item["platforms"].add(plat)
            a_item["count"] += 1
            a_item["size"] += size

        gb = 1024 ** 3
        platforms_sorted = sorted(by_platform.values(), key=lambda x: x["size"], reverse=True)
        anchors_sorted = sorted(by_anchor.values(), key=lambda x: x["size"], reverse=True)[:6]

        return {
            "total_files": len(recordings),
            "total_size_gb": round(total_bytes / gb, 2),
            "total_duration_hours": round(total_duration_sec / 3600.0, 2),
            "probed_count": probed_count,
            "today_count": today_count,
            "recent_7d_count": recent_7d_count,
            "recent_7d_gb": round(recent_7d_bytes / gb, 2),
            "by_platform": [
                {"platform": p["platform"], "count": p["count"], "size_gb": round(p["size"] / gb, 2)}
                for p in platforms_sorted
            ],
            "top_anchors": [
                {
                    "platform": "/".join(sorted(a["platforms"])),
                    "platforms": sorted(a["platforms"]),
                    "anchor": a["anchor"],
                    "ip": a["ip"],
                    "count": a["count"],
                    "size_gb": round(a["size"] / gb, 2),
                }
                for a in anchors_sorted
            ],
        }

    def get_retention_policy(self) -> Dict[str, Any]:
        policy = read_retention_policy(self.config_path, self.encoding, self.config_file_lock)
        return policy.to_dict()

    def update_retention_policy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        policy = save_retention_policy(self.config_path, self.encoding, self.config_file_lock, payload)
        return policy.to_dict()

    def _policy_from_payload_or_saved(self, payload: Dict[str, Any]) -> RetentionPolicy:
        saved = read_retention_policy(self.config_path, self.encoding, self.config_file_lock)
        if not payload:
            return saved
        max_days = saved.max_days
        max_gb = saved.max_gb
        enabled = saved.enabled
        if "max_days" in payload:
            try:
                max_days = int(payload["max_days"])
            except (TypeError, ValueError):
                raise ValueError("保留天数必须是整数") from None
            if not 0 <= max_days <= 3650:
                raise ValueError("保留天数必须在 0 到 3650 之间")
        if "max_gb" in payload:
            try:
                max_gb = round(float(payload["max_gb"]), 2)
            except (TypeError, ValueError):
                raise ValueError("最大占用空间(GB)必须是数字") from None
            if not 0.0 <= max_gb <= 100000.0:
                raise ValueError("最大占用空间(GB)必须在 0 到 100000 之间")
        if "enabled" in payload:
            enabled = bool(payload["enabled"])
        return RetentionPolicy(
            enabled=enabled,
            max_days=max_days,
            max_gb=max_gb,
            interval_minutes=saved.interval_minutes,
        )

    def preview_retention(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        policy = self._policy_from_payload_or_saved(payload)
        return plan_retention_cleanup(self.download_dir, policy)

    def run_retention(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        policy = self._policy_from_payload_or_saved(payload)
        return execute_retention_cleanup(self.download_dir, policy, logger=self.logger)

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

                            # 提取 IP/主播名和平台（同时兼容 <IP>/<平台>/ 与旧版 <平台>/<主播>/）
                            platform, anchor = parse_recording_path(
                                rel_path,
                                has_nas_archive=self.nas_archive is not None,
                            )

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
                                "ip": anchor,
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
        quality, url, anchor, _ip = parse_room_line(
            line,
            default_quality=default_quality,
            quality_choices=QUALITY_CHOICES,
        )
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
        if parsed.path.startswith("/api/video/thumb/"):
            video_path = unquote(parsed.path[17:])
            return self._serve_thumbnail(video_path, head_only=True)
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
                "qr_platforms": self.state.list_qr_platforms(),
            })
        if parsed.path == "/api/cookies/qr/platforms":
            return self._json_response({"platforms": self.state.list_qr_platforms()})
        if parsed.path == "/api/cookies/qr/status":
            session_id = (query_params.get("session_id", [""])[0] or "").strip()
            if not session_id:
                return self._json_response({"error": "缺少 session_id"}, status=400)
            try:
                status_data = self.state.get_qr_status(session_id)
            except KeyError as exc:
                return self._json_response({"error": str(exc)}, status=404)
            return self._json_response({"session": status_data})
        if parsed.path == "/api/settings/basic":
            return self._json_response({"settings": self.state.read_basic_settings()})
        if parsed.path == "/api/stats":
            return self._json_response({"stats": self.state.compute_recording_stats()})
        if parsed.path == "/api/retention":
            return self._json_response({"policy": self.state.get_retention_policy()})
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
            status_payload = {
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
            }
            if self.state.live_webhook is not None:
                status_payload["live_webhook"] = self.state.live_webhook.status()
            if self.state.poll_schedule_getter is not None:
                status_payload["poll_schedule"] = self.state.poll_schedule_getter()
            return self._json_response(status_payload)
        if parsed.path == "/api/recordings":
            return self._json_response({"recordings": self.state.list_recordings()})

        # 视频文件服务（缩略图与转封装流路由需优先于 /api/video/）
        if parsed.path.startswith("/api/video/thumb/"):
            video_path = unquote(parsed.path[17:])
            return self._serve_thumbnail(video_path, head_only=False)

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

        if parsed.path == "/api/cookies/qr/start":
            try:
                session_data = self.state.start_qr_login(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return self._json_response({"error": str(exc)}, status=503)
            return self._json_response({"session": session_data})

        if parsed.path == "/api/cookies/qr/cancel":
            result = self.state.cancel_qr_login(payload)
            return self._json_response({"result": result})

        if parsed.path == "/api/retention":
            try:
                policy = self.state.update_retention_policy(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"policy": policy})

        if parsed.path == "/api/retention/preview":
            try:
                plan = self.state.preview_retention(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"plan": plan})

        if parsed.path == "/api/retention/run":
            try:
                result = self.state.run_retention(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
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

        if parsed.path == "/api/retention":
            try:
                policy = self.state.update_retention_policy(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"policy": policy})

        if parsed.path == "/api/retention/preview":
            try:
                plan = self.state.preview_retention(payload)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, status=400)
            return self._json_response({"plan": plan})

        if parsed.path == "/api/retention/run":
            try:
                result = self.state.run_retention(payload)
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

    def _serve_thumbnail(self, video_path: str, *, head_only: bool = False):
        serve_video_thumbnail(
            self,
            self.state.download_dir,
            self.state.get_thumb_cache_dir(),
            video_path,
            head_only=head_only,
            logger=self.state.logger,
        )

    def _serve_remux_stream(self, video_path: str, *, head_only: bool = False):
        serve_remux_stream(
            self,
            self.state.download_dir,
            video_path,
            head_only=head_only,
            logger=self.state.logger,
        )

    def _serve_video(
        self,
        video_path: str,
        *,
        query_params: Optional[Dict[str, List[str]]] = None,
        head_only: bool = False,
    ):
        serve_video_file(
            self,
            self.state.download_dir,
            video_path,
            query_params=query_params,
            head_only=head_only,
            logger=self.state.logger,
        )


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
        self.state.close_qr_sessions()
        if not self._httpd:
            return
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        self._thread = None
