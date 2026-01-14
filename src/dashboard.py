# -*- coding: utf-8 -*-
from __future__ import annotations

import configparser
import datetime
import json
import re
import threading
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, TCPServer
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import urlparse


QUALITY_CHOICES = ("原画", "蓝光", "超清", "高清", "标清", "流畅")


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

    def read_config(self) -> Dict[str, Dict[str, str]]:
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        parser.read(self.config_path, encoding=self.encoding)
        return {section: dict(parser.items(section)) for section in parser.sections()}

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
            live_rooms.append({
                "record_name": record_name,
                "anchor_name": session.get("anchor_name") or record_name.split(" ", maxsplit=1)[-1],
                "platform": session.get("platform", "未知平台"),
                "title": session.get("title", ""),
                "quality": session.get("quality") or quality,
                "live_url": session.get("record_url", ""),
                "start_time": start_time.isoformat(),
                "duration": duration,
            })
        live_rooms.sort(key=lambda item: item["record_name"])
        return live_rooms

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

    def __init__(self, *args, state: DashboardState, static_dir: Path, **kwargs):
        self.state = state
        self.static_dir = static_dir
        super().__init__(*args, directory=str(static_dir), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/config":
            return self._json_response({"config": self.state.read_config()})
        if parsed.path == "/api/rooms":
            return self._json_response({"rooms": self.state.list_rooms()})
        if parsed.path == "/api/live":
            return self._json_response({"live": self.state.list_live_rooms()})
        if parsed.path == "/api/status":
            return self._json_response({
                "monitoring": self.state.monitoring_getter(),
                "timestamp": datetime.datetime.now().isoformat()
            })
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return self._json_response({"error": "JSON格式错误"}, status=400)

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
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return self._json_response({"error": "JSON格式错误"}, status=400)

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

    def log_message(self, format: str, *args):
        if self.state.logger:
            self.state.logger.debug("WebDashboard: " + format % args)
        else:
            super().log_message(format, *args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json_response(self, data: Dict[str, Any], status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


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
