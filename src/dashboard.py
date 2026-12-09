# -*- coding: utf-8 -*-
from __future__ import annotations

import configparser
import datetime
import json
import os
import re
import threading
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, TCPServer
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Tuple
from urllib.parse import urlparse, unquote

if TYPE_CHECKING:
    from .cookie_health import CookieHealthMonitor
    from .dashboard_auth import DashboardAuth
    from .nas_archive import NasArchive
    from .watchdog import DiskGuard
    from .wechat_recorder import WechatRecorder


QUALITY_CHOICES = ("原画", "蓝光", "超清", "高清", "标清", "流畅")
VIDEO_CONTENT_TYPES = {
    '.ts': 'video/mp2t',
    '.mp4': 'video/mp4',
    '.flv': 'video/x-flv',
    '.mkv': 'video/x-matroska',
    '.m4a': 'audio/mp4',
    '.mp3': 'audio/mpeg',
}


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

    def read_config(self) -> Dict[str, Dict[str, str]]:
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        parser.read(self.config_path, encoding=self.encoding)
        secret_pattern = re.compile(r'cookie|token|password|passwd|secret|key|密码|令牌|授权', re.I)
        return {
            section: {
                key: value for key, value in parser.items(section)
                if not secret_pattern.search(key) and not re.search(r'https?://[^\s/]*@', value, re.I)
            }
            for section in parser.sections()
        }

    def list_rooms(self) -> List[Dict[str, Any]]:
        rooms: List[Dict[str, Any]] = []
        try:
            with self.url_file_lock:
                with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                    for idx, raw_line in enumerate(file, start=1):
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        commented = stripped.startswith('#')
                        clean_line = stripped.lstrip('#').strip()
                        if not clean_line:
                            continue
                        quality, url, anchor = self._parse_room_line(clean_line)
                        rooms.append({
                            "line": idx,
                            "quality": quality,
                            "url": url,
                            "anchor": anchor,
                            "commented": commented,
                            "raw": raw_line.rstrip("\n"),
                        })
        except FileNotFoundError:
            pass
        return rooms

    def add_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = (payload.get("url") or "").strip()
        anchor = (payload.get("anchor") or "").strip()
        quality = (payload.get("quality") or "").strip() or self.default_quality_getter() or "原画"

        if not url:
            raise ValueError("直播间地址不能为空")

        if "://" not in url:
            url = f"https://{url}"

        quality = quality if quality in QUALITY_CHOICES else "原画"
        anchor = anchor or "未命名主播"
        line = f"{quality},{url},主播: {anchor}\n"

        existing = {room["url"] for room in self.list_rooms()}
        if url in existing:
            raise ValueError("该直播间已在监控列表中")

        with self.url_file_lock:
            with open(self.url_config_path, 'a', encoding=self.encoding) as file:
                if not line.endswith('\n'):
                    line += '\n'
                file.write(line)

        return {
            "quality": quality,
            "url": url,
            "anchor": anchor,
        }

    def delete_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """删除指定的直播间"""
        url = (payload.get("url") or "").strip()

        if not url:
            raise ValueError("直播间地址不能为空")

        rooms = self.list_rooms()
        room_to_delete = None

        for room in rooms:
            if room["url"] == url:
                room_to_delete = room
                break

        if not room_to_delete:
            raise ValueError("未找到该直播间")

        # 读取所有行，过滤掉要删除的行
        with self.url_file_lock:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                lines = file.readlines()

            # 删除指定行（行号从1开始，列表索引从0开始）
            line_index = room_to_delete["line"] - 1
            if 0 <= line_index < len(lines):
                deleted_line = lines.pop(line_index)

            # 写回文件
            with open(self.url_config_path, 'w', encoding=self.encoding) as file:
                file.writelines(lines)

        return {
            "url": url,
            "anchor": room_to_delete.get("anchor", ""),
            "deleted": True
        }

    def batch_delete_rooms(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """批量删除直播间"""
        urls = payload.get("urls", [])

        if not urls or not isinstance(urls, list):
            raise ValueError("urls参数必须是非空数组")

        rooms = self.list_rooms()
        url_set = set(urls)
        rooms_to_delete = [room for room in rooms if room["url"] in url_set]

        if not rooms_to_delete:
            raise ValueError("未找到任何匹配的直播间")

        # 获取要删除的行号（降序排列，从后往前删除）
        line_indices = sorted([room["line"] - 1 for room in rooms_to_delete], reverse=True)

        with self.url_file_lock:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                lines = file.readlines()

            # 从后往前删除，避免索引错乱
            for line_index in line_indices:
                if 0 <= line_index < len(lines):
                    lines.pop(line_index)

            # 写回文件
            with open(self.url_config_path, 'w', encoding=self.encoding) as file:
                file.writelines(lines)

        return {
            "deleted_count": len(rooms_to_delete),
            "deleted_rooms": [{"url": r["url"], "anchor": r.get("anchor", "")} for r in rooms_to_delete]
        }

    def toggle_room_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """切换直播间监控状态（暂停/恢复）"""
        url = (payload.get("url") or "").strip()

        if not url:
            raise ValueError("直播间地址不能为空")

        rooms = self.list_rooms()
        target_room = None

        for room in rooms:
            if room["url"] == url:
                target_room = room
                break

        if not target_room:
            raise ValueError("未找到该直播间")

        with self.url_file_lock:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                lines = file.readlines()

            line_index = target_room["line"] - 1
            if 0 <= line_index < len(lines):
                line = lines[line_index]
                # 切换注释状态
                if target_room["commented"]:
                    # 当前是暂停状态，恢复监控（移除#）
                    lines[line_index] = line.lstrip('#')
                    new_status = "active"
                else:
                    # 当前是监控状态，暂停监控（添加#）
                    lines[line_index] = '#' + line
                    new_status = "paused"

            # 写回文件
            with open(self.url_config_path, 'w', encoding=self.encoding) as file:
                file.writelines(lines)

        return {
            "url": url,
            "anchor": target_room.get("anchor", ""),
            "status": new_status,
            "commented": (new_status == "paused")
        }

    def update_room(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """更新直播间信息"""
        url = (payload.get("url") or "").strip()
        new_anchor = (payload.get("anchor") or "").strip()
        new_quality = (payload.get("quality") or "").strip()

        if not url:
            raise ValueError("直播间地址不能为空")

        rooms = self.list_rooms()
        target_room = None

        for room in rooms:
            if room["url"] == url:
                target_room = room
                break

        if not target_room:
            raise ValueError("未找到该直播间")

        # 使用原值或新值
        final_anchor = new_anchor or target_room.get("anchor", "未命名主播")
        final_quality = new_quality if new_quality in QUALITY_CHOICES else target_room.get("quality", "原画")

        with self.url_file_lock:
            with open(self.url_config_path, 'r', encoding=self.encoding, errors='ignore') as file:
                lines = file.readlines()

            line_index = target_room["line"] - 1
            if 0 <= line_index < len(lines):
                # 重新构造该行
                prefix = '#' if target_room["commented"] else ''
                new_line = f"{prefix}{final_quality},{url},主播: {final_anchor}\n"
                lines[line_index] = new_line

            # 写回文件
            with open(self.url_config_path, 'w', encoding=self.encoding) as file:
                file.writelines(lines)

        return {
            "url": url,
            "anchor": final_anchor,
            "quality": final_quality,
            "updated": True
        }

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

                            recordings.append({
                                "filename": filename,
                                "path": rel_path.replace(os.sep, '/'),  # 统一使用 / 分隔符
                                "size": file_size,
                                "size_mb": round(file_size / 1024 / 1024, 2),
                                "modified": modified_time.isoformat(),
                                "extension": extension,
                                "platform": platform,
                                "anchor": anchor,
                            })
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
        if not self._require_auth("HEAD", parsed.path):
            return
        if parsed.path.startswith("/api/video/"):
            video_path = unquote(parsed.path[11:])
            return self._serve_video(video_path, head_only=True)
        return super().do_HEAD()

    def do_GET(self):
        parsed = urlparse(self.path)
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
            return self._json_response({"cookies": health})
        if parsed.path == "/api/status":
            disk_guard = self.state.disk_guard
            cookie_monitor = self.state.cookie_monitor
            return self._json_response({
                "monitoring": self.state.monitoring_getter(),
                "nas_enabled": self.state.nas_archive is not None,
                "wx_enabled": self.state.wx_recorder is not None,
                "nas_settings_available": self.state.nas_settings is not None,
                "auth_enabled": bool(self.state.auth and self.state.auth.enabled),
                "disk_paused": bool(disk_guard and disk_guard.is_paused),
                "disk_free_gb": disk_guard.last_free_gb if disk_guard is not None else None,
                "cookie_alerts": cookie_monitor.alert_count() if cookie_monitor is not None else 0,
                "timestamp": datetime.datetime.now().isoformat(),
            })
        if parsed.path == "/api/recordings":
            return self._json_response({"recordings": self.state.list_recordings()})

        # 视频文件服务
        if parsed.path.startswith("/api/video/"):
            video_path = unquote(parsed.path[11:])  # 移除 /api/video/ 前缀
            return self._serve_video(video_path)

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

    def _serve_video(self, video_path: str, *, head_only: bool = False):
        """提供视频文件流服务，支持范围请求"""
        if not self.state.download_dir:
            self.send_error(404, "Download directory not configured")
            return

        try:
            download_dir = Path(self.state.download_dir).resolve()
            full_path = (download_dir / video_path).resolve()
            if not full_path.is_relative_to(download_dir):
                self.send_error(403, "Access denied")
                return

            content_type = VIDEO_CONTENT_TYPES.get(full_path.suffix.lower())
            if not content_type or not full_path.is_file():
                self.send_error(404, "File not found")
                return

            file_size = full_path.stat().st_size
            range_header = self.headers.get('Range')
            if range_header:
                # 解析范围请求
                range_match = re.match(r'bytes=(\d+)-(\d*)', range_header)
                if range_match:
                    start = int(range_match.group(1))
                    end = int(range_match.group(2)) if range_match.group(2) else file_size - 1

                    if start >= file_size:
                        self.send_error(416, "Requested Range Not Satisfiable")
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
                        # 发送部分文件内容
                        with open(full_path, 'rb') as f:
                            f.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk_size = min(8192, remaining)
                                chunk = f.read(chunk_size)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                else:
                    self.send_error(400, "Invalid Range header")
            else:
                # 完整文件响应
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

                if not head_only:
                    # 发送完整文件
                    with open(full_path, 'rb') as f:
                        while True:
                            chunk = f.read(8192)
                            if not chunk:
                                break
                            self.wfile.write(chunk)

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
