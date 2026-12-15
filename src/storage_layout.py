# -*- coding: utf-8 -*-
"""录播目录层级、平台子目录映射与 URL_config.ini 所属 IP 解析工具。

统一维护以下单一事实来源：
1. 平台名 -> IP 下的规范子目录名（核心四平台固定映射为：抖音 / 快手 / 小红书 / 视频号）。
2. 目录结构模式：
   - ``ip_first``（默认）：``<root>/<IP>/<平台>/[YYYY-MM-DD]/[标题目录]/``
   - ``platform_first``（旧版兼容）：``<root>/<平台>/<IP或主播>/[YYYY-MM-DD]/[标题目录]/``
3. ``URL_config.ini`` 行解析与格式化（向后兼容旧格式，新增可选 ``,IP: <名称>`` 字段）。
4. 录播文件相对路径解析，同时准确识别新结构 ``<IP>/<平台>/...`` 与旧结构 ``<平台>/<主播>/...``。
"""
from __future__ import annotations

import re
from typing import Sequence, Tuple

__all__ = [
    "CORE_PLATFORM_FOLDERS",
    "FOLDER_LAYOUT_CHOICES",
    "LAYOUT_IP_FIRST",
    "LAYOUT_PLATFORM_FIRST",
    "build_recording_dir",
    "folder_layout_to_ini",
    "format_room_line",
    "is_platform_segment",
    "normalize_folder_layout",
    "normalize_platform_folder",
    "parse_recording_path",
    "parse_room_line",
    "resolve_effective_ip",
    "sanitize_folder_segment",
    "validate_ip_name",
]

LAYOUT_IP_FIRST = "ip_first"
LAYOUT_PLATFORM_FIRST = "platform_first"
FOLDER_LAYOUT_CHOICES = (LAYOUT_IP_FIRST, LAYOUT_PLATFORM_FIRST)

CORE_PLATFORM_FOLDERS = ("抖音", "快手", "小红书", "视频号")

_DEFAULT_QUALITY_CHOICES = ("原画", "蓝光", "超清", "高清", "标清", "流畅")

_PLATFORM_FOLDER_MAP = {
    # 核心四平台
    "抖音直播": "抖音",
    "抖音": "抖音",
    "douyin": "抖音",
    "快手直播": "快手",
    "快手": "快手",
    "kuaishou": "快手",
    "小红书直播": "小红书",
    "小红书": "小红书",
    "xiaohongshu": "小红书",
    "xhs": "小红书",
    "视频号": "视频号",
    "微信视频号": "视频号",
    "wxchannels": "视频号",
    "weixin": "视频号",
    "wechat": "视频号",
    # 其他常见平台
    "b站直播": "B站",
    "b站": "B站",
    "bilibili": "B站",
    "虎牙直播": "虎牙",
    "虎牙": "虎牙",
    "huya": "虎牙",
    "斗鱼直播": "斗鱼",
    "斗鱼": "斗鱼",
    "douyu": "斗鱼",
    "yy直播": "YY",
    "yy": "YY",
    "tiktok直播": "TikTok",
    "tiktok": "TikTok",
    "youtube直播": "YouTube",
    "youtube": "YouTube",
    "twitch直播": "Twitch",
    "twitchtv": "Twitch",
    "twitch": "Twitch",
    "微博直播": "微博",
    "微博": "微博",
    "weibo": "微博",
    "淘宝直播": "淘宝",
    "淘宝": "淘宝",
    "taobao": "淘宝",
    "京东直播": "京东",
    "京东": "京东",
    "jd": "京东",
    "网易cc直播": "网易CC",
    "网易cc": "网易CC",
    "netease": "网易CC",
    "acfun直播": "AcFun",
    "acfun": "AcFun",
    "bigo直播": "Bigo",
    "bigo": "Bigo",
    "blued直播": "Blued",
    "blued": "Blued",
    "自定义录制直播": "自定义直链",
    "自定义直链": "自定义直链",
}

_EXTRA_KNOWN_PLATFORM_SEGMENTS = frozenset({
    "soop",
    "chzzk",
    "pandatv",
    "winktv",
    "flextv",
    "popkontv",
    "liveme",
    "showroom",
    "twitcasting",
    "faceit",
    "picarto",
    "17live",
    "浪live",
    "花椒",
    "映客",
    "知乎",
    "百度",
    "酷狗",
    "咪咕",
    "千度热播",
    "猫耳fm",
    "look",
    "shopee",
    "其他平台",
})

_KNOWN_PLATFORM_LOWER = frozenset(
    {k.lower() for k in _PLATFORM_FOLDER_MAP}
    | {v.lower() for v in _PLATFORM_FOLDER_MAP.values()}
    | _EXTRA_KNOWN_PLATFORM_SEGMENTS
)

_URL_PATTERN = re.compile(r"(https?://)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?")
_DATE_SEGMENT_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IP_TAG_PATTERN = re.compile(r"^ip\s*[:：]\s*(.*)$", re.IGNORECASE)
_ANCHOR_TAG_PATTERN = re.compile(r"^主播\s*[:：]\s*(.*)$")
_FORBIDDEN_SEGMENT_CHARS = re.compile(r'[\x00-\x1f\\/:*?"<>|]')
_IP_FORBIDDEN_CHARS = re.compile(r'[\x00-\x1f,，\\/:*?"<>|]')
_IP_MAX_LEN = 80


def normalize_folder_layout(value: str | None) -> str:
    """将配置值规范为 ``ip_first`` 或 ``platform_first``（默认 ``ip_first``）。"""
    raw = (value or "").strip().lower()
    if raw in ("平台优先", "platform_first", "platform-first", "platform"):
        return LAYOUT_PLATFORM_FIRST
    return LAYOUT_IP_FIRST


def folder_layout_to_ini(layout: str | None) -> str:
    """将目录结构枚举值转换为 ``config.ini`` 中文配置值。"""
    return "平台优先" if normalize_folder_layout(layout) == LAYOUT_PLATFORM_FIRST else "ip优先"


def normalize_platform_folder(platform: str | None) -> str:
    """将录播平台名映射为 IP 下的标准子目录名（如 ``抖音直播`` -> ``抖音``）。"""
    raw = (platform or "").strip()
    if not raw:
        return "其他平台"
    mapped = _PLATFORM_FOLDER_MAP.get(raw.lower())
    if mapped:
        return mapped
    if len(raw) > 2 and raw.endswith("直播"):
        stripped = raw[:-2].strip()
        if stripped:
            return sanitize_folder_segment(stripped, "其他平台")
    return sanitize_folder_segment(raw, "其他平台")


def is_platform_segment(segment: str | None) -> bool:
    """判断单个目录段是否为已知平台目录名（含新版简名与旧版全称）。"""
    text = (segment or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered in _KNOWN_PLATFORM_LOWER:
        return True
    if len(text) > 2 and text.endswith("直播"):
        return True
    return False


def sanitize_folder_segment(name: str | None, fallback: str = "空白昵称") -> str:
    """将文本清洗为安全的单层目录名（防止路径穿越与非法文件名字符）。"""
    cleaned = _FORBIDDEN_SEGMENT_CHARS.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    cleaned = cleaned.replace("..", "_").strip("_").strip()
    return cleaned or fallback


def validate_ip_name(value: object) -> str:
    """校验 Web/API 传入的所属 IP 名称；允许留空（表示回落为主播名）。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("所属 IP 名称必须是文本")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if not cleaned.isprintable() or _IP_FORBIDDEN_CHARS.search(cleaned):
        raise ValueError('所属 IP 名称不能包含逗号、换行或 / \\ : * ? " < > | 等路径字符')
    if cleaned.startswith(".") or cleaned.endswith(".") or ".." in cleaned:
        raise ValueError("所属 IP 名称不能以点开头或结尾，也不能包含连续的点")
    if len(cleaned) > _IP_MAX_LEN:
        raise ValueError(f"所属 IP 名称过长（最多 {_IP_MAX_LEN} 个字符）")
    return cleaned


def resolve_effective_ip(ip_name: str | None, anchor_name: str | None, fallback: str = "空白昵称") -> str:
    """计算最终用于目录分层的 IP 名（优先使用显式 IP，留空时回落为主播名）。"""
    explicit = (ip_name or "").strip()
    if explicit:
        return sanitize_folder_segment(explicit, fallback)
    return sanitize_folder_segment(anchor_name, fallback)


def _contains_url(value: str) -> bool:
    return _URL_PATTERN.search(value) is not None


def parse_room_line(
    line: str,
    default_quality: str = "原画",
    quality_choices: Sequence[str] = _DEFAULT_QUALITY_CHOICES,
) -> Tuple[str, str, str, str]:
    """解析 ``URL_config.ini`` 中的单行（已去掉行首 ``#``），返回 ``(quality, url, anchor, ip)``。

    同时兼容以下格式：
    - ``https://live.douyin.com/123``
    - ``https://live.douyin.com/123,主播: 罗天行``
    - ``原画,https://live.douyin.com/123,主播: 罗天行-给个面子``
    - ``原画,https://live.douyin.com/123,主播: 罗天行-给个面子,IP: 罗天行``
    - ``https://live.douyin.com/123,IP: 罗天行``
    - ``原画,https://live.kuaishou.com/u/abc,IP：罗天行,主播：罗天行快手``
    """
    raw_parts = [part.strip() for part in re.split(r"[,，]", line.strip())]
    url_idx = -1
    for idx, part in enumerate(raw_parts):
        if not part:
            continue
        if _ANCHOR_TAG_PATTERN.match(part) or _IP_TAG_PATTERN.match(part):
            continue
        if _contains_url(part):
            url_idx = idx
            break

    anchor = ""
    ip = ""
    if url_idx >= 0:
        url = raw_parts[url_idx]
        quality = raw_parts[0] if (url_idx > 0 and raw_parts[0] in quality_choices) else default_quality
        in_anchor = False
        for part in raw_parts[url_idx + 1 :]:
            if not part:
                continue
            ip_match = _IP_TAG_PATTERN.match(part)
            if ip_match:
                ip = ip_match.group(1).strip()
                in_anchor = False
                continue
            anchor_match = _ANCHOR_TAG_PATTERN.match(part)
            if anchor_match:
                anchor = anchor_match.group(1).strip()
                in_anchor = True
                continue
            if in_anchor:
                anchor = f"{anchor},{part}" if anchor else part
            elif not anchor:
                anchor = part
                in_anchor = True
    else:
        if len(raw_parts) >= 2 and raw_parts[0] in quality_choices:
            quality = raw_parts[0]
            url = raw_parts[1]
        else:
            quality = default_quality
            url = raw_parts[0] if raw_parts else ""

    if url and "://" not in url:
        url = f"https://{url}"

    if quality not in quality_choices:
        quality = default_quality

    anchor = anchor.strip()
    if anchor.startswith("主播"):
        anchor_match = _ANCHOR_TAG_PATTERN.match(anchor)
        if anchor_match:
            anchor = anchor_match.group(1).strip()

    return quality, url, anchor, ip.strip()


def format_room_line(
    quality: str,
    url: str,
    anchor: str,
    ip: str = "",
    *,
    commented: bool = False,
) -> str:
    """将直播间配置格式化为 ``URL_config.ini`` 单行（含尾部换行）。"""
    prefix = "#" if commented else ""
    clean_ip = (ip or "").strip()
    ip_suffix = f",IP: {clean_ip}" if clean_ip else ""
    return f"{prefix}{quality},{url},主播: {anchor}{ip_suffix}\n"


def build_recording_dir(
    base_dir: str,
    platform: str,
    anchor_name: str,
    *,
    ip_name: str = "",
    layout: str = LAYOUT_IP_FIRST,
    folder_by_author: bool = True,
    folder_by_time: bool = False,
    folder_by_title: bool = False,
    date_str: str = "",
    live_title: str = "",
) -> str:
    """构建录制输出目录路径（统一使用 ``/`` 分隔符）。"""
    root = (base_dir or "").replace("\\", "/").rstrip("/")
    resolved_layout = normalize_folder_layout(layout)
    effective_ip = resolve_effective_ip(ip_name, anchor_name)

    if resolved_layout == LAYOUT_IP_FIRST:
        platform_folder = normalize_platform_folder(platform)
        if folder_by_author:
            full_path = f"{root}/{effective_ip}/{platform_folder}"
        else:
            full_path = f"{root}/{platform_folder}"
    else:
        full_path = f"{root}/{platform}"
        if folder_by_author:
            full_path = f"{full_path}/{effective_ip}"

    if folder_by_time and date_str:
        full_path = f"{full_path}/{date_str}"
    if folder_by_title and live_title:
        if folder_by_time:
            full_path = f"{full_path}/{live_title}_{anchor_name}"
        else:
            full_path = f"{full_path}/{date_str}_{live_title}"

    return full_path


def parse_recording_path(
    rel_path: str,
    *,
    has_nas_archive: bool = False,
    default_layout: str = LAYOUT_IP_FIRST,
) -> Tuple[str, str]:
    """从相对路径提取 ``(platform, ip_or_anchor)``，兼容新旧两种目录结构。"""
    normalized = (rel_path or "").replace("\\", "/").strip("/")
    parts = [seg for seg in normalized.split("/") if seg]
    dirs = parts[:-1]

    if not dirs:
        return "未知", "未知"
    if len(dirs) == 1:
        if is_platform_segment(dirs[0]):
            return dirs[0], "未知"
        return "未知", dirs[0]

    # 优先识别带日期子目录的结构（含 NAS output_folder 前缀场景）：
    # [prefix/]<IP>/<平台>/<YYYY-MM-DD>/<file> 或 [prefix/]<平台>/<主播>/<YYYY-MM-DD>/<file>
    if len(dirs) >= 3 and _DATE_SEGMENT_PATTERN.match(dirs[-1]):
        first, second = dirs[-3], dirs[-2]
        first_is_plat = is_platform_segment(first)
        second_is_plat = is_platform_segment(second)
        if second_is_plat and not first_is_plat:
            return second, first
        if first_is_plat and not second_is_plat:
            return first, second
        if has_nas_archive or normalize_folder_layout(default_layout) == LAYOUT_PLATFORM_FIRST:
            return first, second
        return second, first

    first, second = dirs[0], dirs[1]
    first_is_plat = is_platform_segment(first)
    second_is_plat = is_platform_segment(second)
    if first_is_plat and not second_is_plat:
        return first, second
    if second_is_plat and not first_is_plat:
        return second, first

    if normalize_folder_layout(default_layout) == LAYOUT_IP_FIRST and not has_nas_archive:
        return second, first
    return first, second
