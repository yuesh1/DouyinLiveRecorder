# -*- coding: utf-8 -*-
"""配置文件读写、常用参数热更新、Cookie 热更新与日志脱敏读取。"""
from __future__ import annotations

import configparser
import datetime
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .lifecycle import atomic_write_lines
from .poll_schedule import normalize_time_windows
from .storage_layout import (
    FOLDER_LAYOUT_CHOICES,
    LAYOUT_IP_FIRST,
    LAYOUT_PLATFORM_FIRST,
    folder_layout_to_ini,
    normalize_folder_layout,
)


QUALITY_CHOICES = ("原画", "蓝光", "超清", "高清", "标清", "流畅")
VIDEO_FORMAT_CHOICES = ("ts", "mkv", "flv", "mp4", "mp3音频", "m4a音频")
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

_SECRET_KEY_PATTERN = re.compile(
    r"cookie|token|password|passwd|secret|key|sendkey|webhook|推送接口链接|密码|令牌|授权",
    re.I,
)
_CREDENTIAL_URL_PATTERN = re.compile(r"https?://[^\s/]*@", re.I)
_LOG_SECRET_PATTERNS = (
    (re.compile(r"(?i)(access_token|token|password|passwd|secret|sendkey|key)=([^&\s]+)"), r"\1=***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"(?i)(cookie\s*[:=]\s*)([^\r\n]+)"), r"\1***"),
    (re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@"), r"\1\2:***@"),
    (re.compile(r"(?i)\bscx-\d+-[A-Za-z0-9_-]+"), "scx-***"),
    (re.compile(r"(?i)\bsctp\d+t[A-Za-z0-9_-]+"), "sctp***"),
)


def sanitize_log_line(line: str) -> str:
    """对单行日志中的凭据、Token 与 Cookie 做脱敏。"""
    cleaned = line.rstrip("\r\n")
    for pattern, repl in _LOG_SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def read_sanitized_config(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
) -> Dict[str, Dict[str, str]]:
    """读取 config.ini 并自动过滤全部敏感键值与含账密 URL。"""
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with lock:
        parser.read(config_path, encoding=encoding)
    return {
        section: {
            key: value
            for key, value in parser.items(section)
            if not _SECRET_KEY_PATTERN.search(key) and not _CREDENTIAL_URL_PATTERN.search(value)
        }
        for section in parser.sections()
    }


def update_ini_options_locked(
    config_path: str,
    encoding: str,
    updates_by_section: Dict[str, Dict[str, str]],
) -> None:
    """在持有配置锁时保注释原子更新 config.ini 指定段与键值。"""
    try:
        with open(config_path, "r", encoding=encoding, errors="ignore") as f:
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

    atomic_write_lines(config_path, lines, encoding)


def read_basic_settings(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
    *,
    test_push_available: bool = False,
) -> Dict[str, Any]:
    """读取可在网页直接编辑的常用非敏感录制与推送参数。"""
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with lock:
        parser.read(config_path, encoding=encoding)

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

    raw_sc_key = get_opt("推送配置", "server酱SendKey", "")
    sc_mode = ""
    if raw_sc_key:
        first_sc = raw_sc_key.replace("，", ",").split(",")[0].strip()
        if re.match(r"^(?:https?://\d+\.max\.ft07\.com/|scx-\d+-)", first_sc, re.I):
            sc_mode = "Max"
        elif re.match(r"^sctp\d+t", first_sc, re.I):
            sc_mode = "SC3"
        else:
            sc_mode = "Turbo"

    return {
        "delay_seconds": as_int(get_opt("录制设置", "循环时间(秒)", "600"), 600),
        "quiet_hours": get_opt("录制设置", "休眠时段(不探测)", ""),
        "peak_hours": get_opt("录制设置", "高峰时段", ""),
        "peak_delay_seconds": as_int(
            get_opt("录制设置", "高峰轮询间隔(秒)", get_opt("录制设置", "循环时间(秒)", "120")),
            120,
        ),
        "default_quality": quality,
        "video_format": fmt,
        "folder_layout": normalize_folder_layout(get_opt("录制设置", "保存目录结构(ip优先/平台优先)", "ip优先")),
        "folder_by_time": as_bool(get_opt("录制设置", "保存文件夹是否以时间区分", "否"), False),
        "split_enabled": as_bool(get_opt("录制设置", "分段录制是否开启", "是"), True),
        "split_seconds": as_int(get_opt("录制设置", "视频分段时间(秒)", "1800"), 1800),
        "convert_to_mp4": as_bool(get_opt("录制设置", "录制完成后自动转为mp4格式", "是"), True),
        "disk_limit_gb": as_float(get_opt("录制设置", "录制空间剩余阈值(gb)", "1.0"), 1.0),
        "max_threads": as_int(get_opt("录制设置", "同一时间访问网络的线程数", "3"), 3),
        "push_channels": get_opt("推送配置", "直播状态推送渠道", ""),
        "push_on_start": as_bool(get_opt("推送配置", "开播推送开启(是/否)", "是"), True),
        "push_on_end": as_bool(get_opt("推送配置", "关播推送开启(是/否)", "否"), False),
        "notify_only": as_bool(get_opt("推送配置", "只推送通知不录制(是/否)", "否"), False),
        "server_chan_configured": bool(raw_sc_key),
        "server_chan_mode": sc_mode,
        "test_push_available": test_push_available,
    }


def update_basic_settings(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
    payload: Dict[str, Any],
    *,
    test_push_available: bool = False,
) -> Dict[str, Any]:
    """校验并保注释热保存常用录制与推送参数到 config.ini。"""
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
    if "quiet_hours" in payload:
        rec_updates["休眠时段(不探测)"] = normalize_time_windows(str(payload["quiet_hours"] or ""))
    if "peak_hours" in payload:
        rec_updates["高峰时段"] = normalize_time_windows(str(payload["peak_hours"] or ""))
    if "peak_delay_seconds" in payload:
        rec_updates["高峰轮询间隔(秒)"] = str(
            parse_int_range("高峰轮询间隔(秒)", payload["peak_delay_seconds"], 10, 86400)
        )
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
    if "folder_layout" in payload:
        raw_layout = str(payload["folder_layout"] or "").strip().lower()
        if raw_layout not in (LAYOUT_IP_FIRST, LAYOUT_PLATFORM_FIRST, "ip优先", "平台优先"):
            raise ValueError(f"不支持的目录结构模式: {payload['folder_layout']}")
        rec_updates["保存目录结构(ip优先/平台优先)"] = folder_layout_to_ini(raw_layout)
    if "folder_by_time" in payload:
        rec_updates["保存文件夹是否以时间区分"] = parse_bool_zh(payload["folder_by_time"])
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
    if payload.get("clear_server_chan_key") is True:
        push_updates["server酱SendKey"] = ""
    elif "server_chan_key" in payload:
        sc_key = str(payload["server_chan_key"] or "").strip()
        if "\r" in sc_key or "\n" in sc_key:
            raise ValueError("Server酱 SendKey 不能包含换行符")
        if len(sc_key) > 512:
            raise ValueError("Server酱 SendKey 过长")
        if sc_key:
            push_updates["server酱SendKey"] = sc_key

    updates: Dict[str, Dict[str, str]] = {}
    if rec_updates:
        updates["录制设置"] = rec_updates
    if push_updates:
        updates["推送配置"] = push_updates
    if not updates:
        raise ValueError("未提供需要更新的设置项")

    with lock:
        update_ini_options_locked(config_path, encoding, updates)

    return read_basic_settings(
        config_path,
        encoding,
        lock,
        test_push_available=test_push_available,
    )


def list_cookie_platforms(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
) -> List[Dict[str, Any]]:
    """返回支持网页热更新的平台列表及是否已配置（绝不返回明文 Cookie）。"""
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with lock:
        parser.read(config_path, encoding=encoding)
    cookie_section: Dict[str, str] = {}
    if parser.has_section("Cookie"):
        cookie_section = {k.lower(): v for k, v in parser.items("Cookie")}
    return [
        {
            "platform": platform,
            "configured": bool((cookie_section.get(option_name.lower()) or "").strip()),
        }
        for platform, option_name in COOKIE_PLATFORM_KEYS.items()
    ]


def update_platform_cookie(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
    payload: Dict[str, Any],
    *,
    cookie_monitor: Any = None,
) -> Dict[str, Any]:
    """热更新指定平台 Cookie 至 config.ini，并同步到 CookieHealthMonitor。"""
    platform = (payload.get("platform") or "").strip()
    cookie_value = str(payload.get("cookie") or "").replace("\r", "").replace("\n", "").strip()

    if platform not in COOKIE_PLATFORM_KEYS:
        raise ValueError("不支持的平台名称")

    option_name = COOKIE_PLATFORM_KEYS[platform]
    with lock:
        update_ini_options_locked(config_path, encoding, {"Cookie": {option_name: cookie_value}})

    if cookie_monitor is not None:
        parser = configparser.RawConfigParser()
        parser.optionxform = str
        with lock:
            parser.read(config_path, encoding=encoding)
        cookie_section = {k.lower(): v for k, v in parser.items("Cookie")} if parser.has_section("Cookie") else {}
        sync_payload = {
            p: (cookie_section.get(opt.lower()) or "").strip()
            for p, opt in COOKIE_PLATFORM_KEYS.items()
        }
        cookie_monitor.sync_cookies(sync_payload)

    return {
        "ok": True,
        "platform": platform,
        "configured": bool(cookie_value),
    }


def read_tail_logs(
    log_dir: Optional[str],
    *,
    log_key: str = "streamget",
    level: str = "ALL",
    keyword: str = "",
    limit: int = 200,
    logger: Any = None,
) -> Dict[str, Any]:
    """读取并脱敏最近日志行，支持按文件、级别与关键词过滤。"""
    selected_key = log_key if log_key in LOG_FILE_MAP else "streamget"
    clamped_limit = max(20, min(1000, int(limit or 200)))
    level_upper = (level or "ALL").strip().upper()
    kw_lower = (keyword or "").strip().lower()

    if not log_dir:
        return {
            "file": selected_key,
            "available_files": list(LOG_FILE_MAP.keys()),
            "total_matched": 0,
            "lines": [],
            "updated_at": datetime.datetime.now().isoformat(),
        }

    log_path = Path(log_dir) / LOG_FILE_MAP[selected_key]
    if not log_path.is_file():
        return {
            "file": selected_key,
            "available_files": list(LOG_FILE_MAP.keys()),
            "total_matched": 0,
            "lines": [],
            "updated_at": datetime.datetime.now().isoformat(),
        }

    try:
        file_size = log_path.stat().st_size
        read_bytes = min(file_size, 512 * 1024)
        with open(log_path, "rb") as f:
            if file_size > read_bytes:
                f.seek(file_size - read_bytes)
                f.readline()
            raw_text = f.read().decode("utf-8", errors="replace")
    except OSError as exc:
        if logger:
            logger.warning(f"读取日志文件失败 {log_path}: {exc}")
        raw_text = ""

    matched: List[str] = []
    for raw_line in raw_text.splitlines():
        line = sanitize_log_line(raw_line)
        if not line:
            continue
        if level_upper != "ALL" and f"| {level_upper}" not in line.upper():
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
