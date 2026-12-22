# -*- encoding: utf-8 -*-

"""
Author: Hmily
GitHub: https://github.com/ihmily
Date: 2023-07-17 23:52:05
Update: 2025-10-23 19:48:05
Copyright (c) 2023-2025 by Hmily, All Rights Reserved.
Function: Record live stream video.
"""
import asyncio
import os
import sys
import builtins
import subprocess
import signal
import threading
import time
import datetime
import re
import shutil
import random
import uuid
import glob
import queue
from pathlib import Path
import urllib.request
from urllib.error import URLError, HTTPError
from urllib.parse import quote
from typing import Any
import configparser
import requests
import httpx
from src import spider, stream
from src.cookie_health import CookieHealthMonitor
from src.dashboard import DashboardServer, DashboardState
from src.dashboard_auth import DashboardAuth
from src.lifecycle import RoomHealthTracker, RoomLifecycleController, atomic_write_lines, normalize_url
from src.live_webhook import LiveSessionWebhookManager
from src.nas_recording import finalize_native_recording
from src.poll_schedule import PollSchedule
from src.proxy import ProxyDetector
from src.retention import execute_retention_cleanup, read_retention_policy
from src.shutdown import ShutdownCoordinator, stop_process_gracefully
from src.storage_layout import (
    LAYOUT_IP_FIRST,
    build_recording_dir,
    normalize_folder_layout,
    parse_room_line,
)
from src.webdav_client import WebDavUploader
from src.utils import logger
from src import utils
from src.platform_guard import PlatformRateLimiter, detect_platform
from src.proxy_provider import StaticProxyProvider, load_proxy_provider
from src.watchdog import (
    DEFAULT_DISK_CHECK_INTERVAL,
    DEFAULT_STALL_CHECK_INTERVAL,
    DEFAULT_STALL_MAX_RESTARTS,
    DEFAULT_STALL_MAX_ZERO_TICKS,
    DiskGuard,
    StallWatchdog,
    measure_output_bytes,
)
from msg_push import (
    dingtalk, xizhi, tg_bot, send_email, bark, ntfy, server_chan, pushplus
)
from ffmpeg_install import (
    check_ffmpeg, ffmpeg_path, current_env_path
)

version = "v4.0.7"
platforms = ("\n国内站点：抖音|快手|虎牙|斗鱼|YY|B站|小红书|bigo|blued|网易CC|千度热播|猫耳FM|Look|TwitCasting|百度|微博|"
             "酷狗|花椒|流星|Acfun|畅聊|映客|音播|知乎|嗨秀|VV星球|17Live|浪Live|漂漂|六间房|乐嗨|花猫|淘宝|京东|咪咕|连接|来秀"
             "\n海外站点：TikTok|SOOP|PandaTV|WinkTV|FlexTV|PopkonTV|TwitchTV|LiveMe|ShowRoom|CHZZK|Shopee|"
             "Youtube|Faceit|Picarto")

recording = set()
recording_lock = threading.Lock()
recording_sessions_lock = threading.Lock()
recording_sessions: dict[str, dict[str, Any]] = {}
room_metadata_lock = threading.Lock()
room_metadata_by_url: dict[str, dict[str, str]] = {}
folder_layout = LAYOUT_IP_FIRST


def get_room_metadata(url: str) -> dict[str, str] | None:
    norm = normalize_url(url)
    if not norm:
        return None
    with room_metadata_lock:
        meta = room_metadata_by_url.get(norm)
        return dict(meta) if meta is not None else None
dashboard_server: DashboardServer | None = None
dashboard_auth: DashboardAuth | None = None
nas_archive = None
wx_recorder = None
nas_settings = None
nas_restart_at: float | None = None
shutdown_coordinator = ShutdownCoordinator()
lifecycle = RoomLifecycleController()
room_health = RoomHealthTracker()
poll_schedule_lock = threading.Lock()
poll_schedule = PollSchedule(default_interval=120, peak_interval=120)


def get_poll_schedule() -> PollSchedule:
    with poll_schedule_lock:
        return poll_schedule


def update_poll_schedule_from_config(cfg: configparser.RawConfigParser) -> PollSchedule:
    global poll_schedule
    raw_default = read_config_value(cfg, '录制设置', '循环时间(秒)', 120)
    try:
        base_delay = int(raw_default)
    except (TypeError, ValueError):
        base_delay = 120
    raw_peak = read_config_value(cfg, '录制设置', '高峰轮询间隔(秒)', base_delay)
    try:
        peak_delay = int(raw_peak) if str(raw_peak).strip() else base_delay
    except (TypeError, ValueError):
        peak_delay = base_delay
    quiet_str = str(read_config_value(cfg, '录制设置', '休眠时段(不探测)', '') or '')
    peak_str = str(read_config_value(cfg, '录制设置', '高峰时段', '') or '')
    new_sched = PollSchedule.from_raw(
        default_interval=base_delay,
        peak_interval=peak_delay,
        quiet_hours=quiet_str,
        peak_hours=peak_str,
        strict=False,
    )
    with poll_schedule_lock:
        poll_schedule = new_sched
    return new_sched
def _load_local_dotenv() -> None:
    """轻量加载项目根目录或 config/ 下的 .env（仅在环境变量未设置或为空字符串时填充）。"""
    base_dir = Path(__file__).resolve().parent
    for env_path in (base_dir / ".env", base_dir / "config" / ".env"):
        if not env_path.is_file():
            continue
        try:
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key and not os.environ.get(key, "").strip():
                    os.environ[key] = val
        except OSError:
            continue


_load_local_dotenv()

platform_limiter = PlatformRateLimiter()
proxy_provider = load_proxy_provider(
    fallback=StaticProxyProvider(
        proxy_addr_getter=lambda: globals().get('proxy_addr'),
        proxy_addr_bak_getter=lambda: globals().get('proxy_addr_bak'),
        enable_platforms_getter=lambda: globals().get('enable_proxy_platform_list') or (),
        extra_platforms_getter=lambda: globals().get('extra_enable_proxy_platform_list') or (),
    ),
    logger=logger,
)
running_list_lock = threading.Lock()
empty_url_prompt_logged = False
last_retention_check_at = 0.0
retention_running_lock = threading.Lock()
disk_guard = DiskGuard(logger=logger)
cookie_monitor = CookieHealthMonitor(logger=logger)
cookie_monitor_started = False
stall_restarts_lock = threading.Lock()
stall_restarts_by_url: dict[str, int] = {}
stall_reconnect_urls: set[str] = set()
error_count = 0
pre_max_request = 10
max_request_lock = threading.Lock()
error_window = []
error_window_size = 10
error_threshold = 5
monitoring = 0
running_list = []
url_tuples_list = []
url_comments = []
text_no_repeat_url = []
create_var = locals()
first_start = True
exit_recording = False
need_update_line_list = []
first_run = True
not_record_list = []
start_display_time = datetime.datetime.now()
global_proxy = False
recording_time_list = {}
script_path = os.path.split(os.path.realpath(sys.argv[0]))[0]
config_file = f'{script_path}/config/config.ini'
url_config_file = f'{script_path}/config/URL_config.ini'
backup_dir = f'{script_path}/backup_config'
text_encoding = 'utf-8-sig'
rstr = r"[\/\\\:\*\？?\"\<\>\|&#.。,， ~！· ]"
default_path = f'{script_path}/downloads'
os.makedirs(default_path, exist_ok=True)
record_root_dir = os.path.abspath(default_path)
file_update_lock = threading.Lock()
os_type = os.name
clear_command = "cls" if os_type == 'nt' else "clear"
color_obj = utils.Color()
os.environ['PATH'] = ffmpeg_path + os.pathsep + current_env_path

webdav_uploader = WebDavUploader(
    base_dir_getter=lambda: record_root_dir or os.path.abspath(default_path),
    logger=logger,
)
live_webhook = LiveSessionWebhookManager.from_env(
    state_file=Path(backup_dir) / "live_webhook_sessions.json",
    logger=logger,
)
if live_webhook.enabled:
    logger.info(
        f"LiveWebhook 已启用: target={live_webhook.status()['target']} "
        f"secret_configured={live_webhook.status()['secret_configured']}"
    )


def schedule_webdav_upload(target_path: str) -> None:
    webdav_uploader.schedule(target_path)


def mark_recording_start(record_name: str, session_info: dict[str, Any] | None = None) -> bool:
    with recording_lock:
        if nas_restart_at is not None or shutdown_coordinator.is_shutting_down or disk_guard.is_paused:
            return False
        recording.add(record_name)
    if session_info:
        with recording_sessions_lock:
            recording_sessions[record_name] = session_info
    return True


def mark_recording_stop(record_name: str) -> None:
    with recording_lock:
        recording.discard(record_name)
    with recording_sessions_lock:
        recording_sessions.pop(record_name, None)


def is_recording_active(record_name: str) -> bool:
    with recording_lock:
        return record_name in recording


def snapshot_recordings() -> list[str]:
    with recording_lock:
        return list(recording)


def has_recording_tasks() -> bool:
    with recording_lock:
        return bool(recording)


def send_system_alert(title: str, content: str) -> None:
    """Route system guardrail/network alerts (disk/cookie/room/webhook/wechat) through configured push channels."""
    if not globals().get('live_status_push'):
        return
    threading.Thread(
        target=push_message,
        args=(title, "", content),
        kwargs={"is_alert": True},
        daemon=True,
    ).start()


def apply_nas_settings() -> None:
    def schedule_restart(settings: dict) -> None:
        global nas_restart_at
        directory = nas_archive.ready_dir / settings['output_folder']
        if not directory.resolve().is_relative_to(nas_archive.ready_dir.resolve()) or (
            directory.exists() and not directory.is_dir()
        ):
            raise ValueError('成品目录必须是 ready 下的有效目录。')
        with recording_lock:
            if recording:
                raise RuntimeError('正在录制，请等当前录制结束后再应用设置。')
            if nas_archive.upload_enabled and nas_archive.status()['pending_count']:
                raise RuntimeError('仍有上传任务，请等任务结束后再应用设置。')
            if wx_recorder:
                wx_recorder.prepare_restart()
            nas_restart_at = time.monotonic() + 1

    nas_settings.prepare_apply(schedule_restart)


def perform_graceful_shutdown() -> None:
    callbacks = []
    if cookie_monitor_started:
        callbacks.append(cookie_monitor.stop)
    if wx_recorder is not None:
        callbacks.append(wx_recorder.stop)
    if nas_archive is not None:
        callbacks.append(nas_archive.stop)
    if dashboard_server is not None:
        callbacks.append(dashboard_server.stop)
    callbacks.append(live_webhook.stop)
    shutdown_coordinator.wait_and_cleanup(
        stop_callbacks=tuple(callbacks),
        logger=logger,
    )


def on_dashboard_urls_stopped(urls: list[str]) -> None:
    lifecycle.mark_stopped(urls)
    room_health.clear(urls)
    for url in urls:
        norm = normalize_url(url)
        if norm and norm not in url_comments:
            url_comments.append(norm)
        if not shutdown_coordinator.is_shutting_down:
            live_webhook.on_live_ended(url)


def on_dashboard_urls_resumed(urls: list[str]) -> None:
    lifecycle.mark_resumed(urls)
    normalized = {normalize_url(u) for u in urls if normalize_url(u)}
    url_comments[:] = [u for u in url_comments if normalize_url(u) not in normalized]


def signal_handler(sig_num, _frame):
    global exit_recording
    sig_name = signal.Signals(sig_num).name if sig_num in signal.Signals._value2member_map_ else str(sig_num)
    exit_recording = True
    lifecycle.request_shutdown()
    shutdown_coordinator.request_shutdown(f"signal:{sig_name}")


signal.signal(signal.SIGTERM, signal_handler)
signal.signal(signal.SIGINT, signal_handler)


def display_info() -> None:
    global start_display_time
    time.sleep(5)
    while True:
        try:
            sys.stdout.flush()
            time.sleep(5)
            if Path(sys.executable).name != 'pythonw.exe':
                os.system(clear_command)
            print(f"\r共监测{monitoring}个直播中", end=" | ")
            print(f"同一时间访问网络的线程数: {max_request}", end=" | ")
            print(f"是否开启代理录制: {'是' if use_proxy else '否'}", end=" | ")
            if split_video_by_time:
                print(f"录制分段开启: {split_time}秒", end=" | ")
            else:
                print("录制分段开启: 否", end=" | ")
            if create_time_file:
                print("是否生成时间文件: 是", end=" | ")
            print(f"录制视频质量为: {video_record_quality}", end=" | ")
            print(f"录制视频格式为: {video_save_type}", end=" | ")
            print(f"目前瞬时错误数为: {error_count}", end=" | ")
            now = time.strftime("%H:%M:%S", time.localtime())
            print(f"当前时间: {now}")

            active_recordings = snapshot_recordings()
            if not active_recordings:
                time.sleep(5)
                if monitoring == 0:
                    print("\r没有正在监测和录制的直播")
                else:
                    sched_st = get_poll_schedule().status()
                    if sched_st["mode"] == "quiet":
                        rem_min = max(1, (int(sched_st["quiet_remaining_seconds"]) + 59) // 60)
                        print(f"\r没有正在录制的直播 休眠时段暂停探测（剩余约 {rem_min} 分钟）")
                    elif sched_st["mode"] == "peak":
                        print(f"\r没有正在录制的直播 高峰快速监测间隔：{sched_st['effective_interval_seconds']}秒")
                    else:
                        print(f"\r没有正在录制的直播 循环监测间隔时间：{sched_st['effective_interval_seconds']}秒")
            else:
                now_time = datetime.datetime.now()
                print("x" * 60)
                print(f"正在录制{len(active_recordings)}个直播: ")
                for recording_live in active_recordings:
                    rt, qa = recording_time_list.get(recording_live, [None, None])
                    if not isinstance(rt, datetime.datetime):
                        continue
                    have_record_time = now_time - rt
                    print(f"{recording_live}[{qa}] 正在录制中 {str(have_record_time).split('.')[0]}")

                # print('\n本软件已运行：'+str(now_time - start_display_time).split('.')[0])
                print("x" * 60)
                start_display_time = now_time
        except Exception as e:
            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")


def update_file(file_path: str, old_str: str, new_str: str, start_str: str = None) -> str | None:
    if old_str == new_str and start_str is None:
        return old_str
    with file_update_lock:
        file_data = []
        with open(file_path, "r", encoding=text_encoding) as f:
            try:
                for text_line in f:
                    if old_str in text_line:
                        text_line = text_line.replace(old_str, new_str)
                        if start_str:
                            text_line = f'{start_str}{text_line}'
                    if text_line not in file_data:
                        file_data.append(text_line)
            except RuntimeError as e:
                logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                if ini_URL_content:
                    with open(file_path, "w", encoding=text_encoding) as f2:
                        f2.write(ini_URL_content)
                    return old_str
        if file_data:
            atomic_write_lines(file_path, file_data, text_encoding)
        return new_str


def delete_line(file_path: str, del_line: str, delete_all: bool = False) -> None:
    with file_update_lock:
        with open(file_path, 'r', encoding=text_encoding, errors='ignore') as f:
            lines = f.readlines()
        new_lines = []
        skip_line = False
        for txt_line in lines:
            if del_line in txt_line:
                if delete_all or not skip_line:
                    skip_line = True
                    continue
            else:
                skip_line = False
            new_lines.append(txt_line)
        atomic_write_lines(file_path, new_lines, text_encoding)


def get_startup_info(system_type: str):
    if system_type == 'nt':
        startup_info = subprocess.STARTUPINFO()
        startup_info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    else:
        startup_info = None
    return startup_info


def segment_video(converts_file_path: str, segment_save_file_path: str, segment_format: str, segment_time: str,
                  is_original_delete: bool = True, record_url: str = "") -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            ffmpeg_command = [
                "ffmpeg",
                "-i", converts_file_path,
                "-c:v", "copy",
                "-c:a", "copy",
                "-map", "0",
                "-f", "segment",
                "-segment_time", segment_time,
                "-segment_format", segment_format,
                "-reset_timestamps", "1",
                "-movflags", "+frag_keyframe+empty_moov",
                segment_save_file_path,
            ]
            _output = subprocess.check_output(
                ffmpeg_command, stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type)
            )
            if record_url:
                live_webhook.record_output_file(record_url, segment_save_file_path, base_dir=record_root_dir)
            schedule_webdav_upload(segment_save_file_path)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def converts_mp4(converts_file_path: str, is_original_delete: bool = True, record_url: str = "") -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            target_file = converts_file_path.rsplit('.', maxsplit=1)[0] + ".mp4"
            if converts_to_h264:
                color_obj.print_colored("正在转码为MP4格式并重新编码为h264\n", color_obj.YELLOW)
                ffmpeg_command = [
                    "ffmpeg", "-i", converts_file_path,
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-vf", "format=yuv420p",
                    "-c:a", "copy",
                    "-f", "mp4", target_file,
                ]
            else:
                color_obj.print_colored("正在转码为MP4格式\n", color_obj.YELLOW)
                ffmpeg_command = [
                    "ffmpeg", "-i", converts_file_path,
                    "-c:v", "copy",
                    "-c:a", "copy",
                    "-f", "mp4", target_file,
                ]
            _output = subprocess.check_output(
                ffmpeg_command, stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type)
            )
            if record_url:
                live_webhook.record_output_file(record_url, target_file, base_dir=record_root_dir)
            schedule_webdav_upload(target_file)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def converts_m4a(converts_file_path: str, is_original_delete: bool = True) -> None:
    try:
        if os.path.exists(converts_file_path) and os.path.getsize(converts_file_path) > 0:
            target_file = converts_file_path.rsplit('.', maxsplit=1)[0] + ".m4a"
            _output = subprocess.check_output([
                "ffmpeg", "-i", converts_file_path,
                "-n", "-vn",
                "-c:a", "aac", "-bsf:a", "aac_adtstoasc", "-ab", "320k",
                target_file,
            ], stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type))
            schedule_webdav_upload(target_file)
            if is_original_delete:
                time.sleep(1)
                if os.path.exists(converts_file_path):
                    os.remove(converts_file_path)
    except subprocess.CalledProcessError as e:
        logger.error(f'Error occurred during conversion: {e}')
    except Exception as e:
        logger.error(f'An unknown error occurred: {e}')


def generate_subtitles(record_name: str, ass_filename: str, sub_format: str = 'srt') -> None:
    index_time = 0
    today = datetime.datetime.now()
    re_datatime = today.strftime('%Y-%m-%d %H:%M:%S')

    def transform_int_to_time(seconds: int) -> str:
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    while True:
        index_time += 1
        txt = str(index_time) + "\n" + transform_int_to_time(index_time) + ',000 --> ' + transform_int_to_time(
            index_time + 1) + ',000' + "\n" + str(re_datatime) + "\n\n"

        with open(f"{ass_filename}.{sub_format.lower()}", 'a', encoding=text_encoding) as f:
            f.write(txt)

        if not is_recording_active(record_name):
            return
        time.sleep(1)
        today = datetime.datetime.now()
        re_datatime = today.strftime('%Y-%m-%d %H:%M:%S')


def adjust_max_request() -> None:
    global max_request, error_count, pre_max_request, error_window
    preset = max_request

    while True:
        time.sleep(5)
        with max_request_lock:
            if error_window:
                error_rate = sum(error_window) / len(error_window)
            else:
                error_rate = 0

            if error_rate > error_threshold:
                max_request = max(1, max_request - 1)
            elif error_rate < error_threshold / 2 and max_request < preset:
                max_request += 1
            else:
                pass

            if pre_max_request != max_request:
                pre_max_request = max_request
                print(f"\r同一时间访问网络的线程数动态改为 {max_request}")

        error_window.append(error_count)
        if len(error_window) > error_window_size:
            error_window.pop(0)
        error_count = 0


def build_server_chan_title(
    record_name: str, content: str, default_title: str, *, is_alert: bool = False
) -> str:
    if is_alert:
        title = (record_name or default_title or "系统告警").strip()
    else:
        status = ''
        text = content or ''
        if '结束' in text:
            status = '下播'
        elif '正在直播' in text or '开播' in text:
            status = '开播'
        title = f"{record_name} {status}".strip() or default_title
    max_len = 32
    return title if len(title) <= max_len else title[:max_len - 1] + '…'


def _channel_enabled(platform: str, configured_upper: str) -> bool:
    if platform == 'SERVER酱':
        return any(alias in configured_upper for alias in ('SERVER酱', 'SERVERCHAN', 'SCMAX'))
    return platform in configured_upper


def push_message(record_name: str, live_url: str, content: str, *, is_alert: bool = False) -> None:
    msg_title_template = push_message_title.strip() or "直播间状态更新通知"
    if is_alert:
        msg_title = record_name.strip() or "系统异常告警"
    elif '[直播间名称]' in msg_title_template:
        msg_title = msg_title_template.replace('[直播间名称]', record_name)
    else:
        msg_title = f"{msg_title_template} - {record_name}"
    server_title = build_server_chan_title(record_name, content, msg_title, is_alert=is_alert)
    push_functions = {
        '微信': lambda: xizhi(xizhi_api_url, msg_title, content),
        '钉钉': lambda: dingtalk(dingtalk_api_url, content, dingtalk_phone_num, dingtalk_is_atall),
        '邮箱': lambda: send_email(
            email_host, login_email, email_password, sender_email, sender_name,
            to_email, msg_title, content, smtp_port, open_smtp_ssl
        ),
        'TG': lambda: tg_bot(tg_chat_id, tg_token, content),
        'BARK': lambda: bark(
            bark_msg_api, title=msg_title, content=content, level=bark_msg_level, sound=bark_msg_ring
        ),
        'NTFY': lambda: ntfy(
            ntfy_api, title=msg_title, content=content, tags=ntfy_tags, action_url=live_url, email=ntfy_email
        ),
        'SERVER酱': lambda: server_chan(server_chan_key, server_title, content),
        'PUSHPLUS': lambda: pushplus(pushplus_token, msg_title, content),
    }

    upper_channels = (live_status_push or '').upper()
    for platform, func in push_functions.items():
        if _channel_enabled(platform, upper_channels):
            try:
                result = func()
                print(f'提示信息：已经将[{record_name}]直播状态消息推送至你的{platform},'
                      f' 成功{len(result["success"])}, 失败{len(result["error"])}')
            except Exception as e:
                color_obj.print_colored(f"直播消息推送到{platform}失败: {e}", color_obj.RED)


def test_push_channels() -> dict[str, Any]:
    """触发一次面向所有已启用推送渠道的测试消息，返回逐渠道结果。"""
    configured_channels = (globals().get('live_status_push') or '').strip()
    sc_key_effective = (globals().get('server_chan_key') or '').strip()
    # 立即回读一次磁盘配置，确保用户在网页保存后立刻点「测试推送」无需等待 3 秒热重载
    cfg_path = globals().get('config_file')
    if cfg_path and os.path.isfile(cfg_path):
        try:
            fresh_cfg = configparser.RawConfigParser()
            fresh_cfg.read(cfg_path, encoding=globals().get('text_encoding', 'utf-8-sig'))
            if fresh_cfg.has_section('推送配置'):
                configured_channels = read_config_value(fresh_cfg, '推送配置', '直播状态推送渠道', configured_channels).strip()
                sc_key_effective = read_config_value(fresh_cfg, '推送配置', 'server酱sendkey', sc_key_effective).strip()
        except Exception:
            pass
    if not configured_channels:
        raise ValueError("尚未配置任何推送渠道（请在「常用录制与推送设置」中填写推送渠道）")

    now_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    test_title = "DouyinLiveRecorder 推送连通性测试"
    test_content = f"这是一条来自 DouyinLiveRecorder Web 控制台的测试通知，说明当前推送通道正常。\n测试时间：{now_str}"

    push_functions = {
        '微信': lambda: xizhi(xizhi_api_url, test_title, test_content),
        '钉钉': lambda: dingtalk(dingtalk_api_url, test_content, dingtalk_phone_num, dingtalk_is_atall),
        '邮箱': lambda: send_email(
            email_host, login_email, email_password, sender_email, sender_name,
            to_email, test_title, test_content, smtp_port, open_smtp_ssl
        ),
        'TG': lambda: tg_bot(tg_chat_id, tg_token, test_content),
        'BARK': lambda: bark(
            bark_msg_api, title=test_title, content=test_content, level=bark_msg_level, sound=bark_msg_ring
        ),
        'NTFY': lambda: ntfy(
            ntfy_api, title=test_title, content=test_content, tags=ntfy_tags, action_url="", email=ntfy_email
        ),
        'SERVER酱': lambda: server_chan(sc_key_effective, test_title, test_content),
        'PUSHPLUS': lambda: pushplus(pushplus_token, test_title, test_content),
    }

    results: list[dict[str, Any]] = []
    upper_channels = configured_channels.upper()
    for platform, func in push_functions.items():
        if not _channel_enabled(platform, upper_channels):
            continue
        try:
            res = func() or {}
            ok_cnt = len(res.get("success") or [])
            err_list = res.get("error") or []
            results.append({
                "channel": platform,
                "ok": ok_cnt > 0 and len(err_list) == 0,
                "success": ok_cnt,
                "error": len(err_list),
                "detail": "" if ok_cnt > 0 and not err_list else str(err_list[:1] or "未配置该渠道密钥/链接"),
            })
        except Exception as exc:
            results.append({
                "channel": platform,
                "ok": False,
                "success": 0,
                "error": 1,
                "detail": str(exc)[:160],
            })

    if not results:
        raise ValueError(f"未识别到支持的推送渠道：{configured_channels}")

    return {
        "channels": results,
        "success_count": sum(1 for r in results if r["ok"]),
        "error_count": sum(1 for r in results if not r["ok"]),
    }


def run_script(command: str) -> None:
    try:
        process = subprocess.Popen(
            command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, startupinfo=get_startup_info(os_type)
        )
        stdout, stderr = process.communicate()
        stdout_decoded = stdout.decode('utf-8')
        stderr_decoded = stderr.decode('utf-8')
        if stdout_decoded.strip():
            print(stdout_decoded)
        if stderr_decoded.strip():
            print(stderr_decoded)
    except PermissionError as e:
        logger.error(e)
        logger.error('脚本无执行权限!, 若是Linux环境, 请先执行:chmod +x your_script.sh 授予脚本可执行权限')
    except OSError as e:
        logger.error(e)
        logger.error('Please add `#!/bin/bash` at the beginning of your bash script file.')


def clear_record_info(record_name: str, record_url: str) -> None:
    global monitoring
    mark_recording_stop(record_name)
    should_remove = (
        lifecycle.should_stop_url(record_url)
        or record_url in url_comments
        or shutdown_coordinator.is_shutting_down
    )
    if should_remove:
        removed = False
        with running_list_lock:
            if record_url in running_list:
                running_list.remove(record_url)
                removed = True
            monitoring = len(running_list)
        if removed:
            color_obj.print_colored(f"[{record_name}]已经从录制列表中移除\n", color_obj.YELLOW)


def direct_download_stream(source_url: str, save_path: str, record_name: str, live_url: str, platform: str) -> bool:
    with shutdown_coordinator.track_worker():
        interrupted = False
        try:
            with open(save_path, 'wb') as f:
                client = httpx.Client(timeout=None)

                headers = {}
                header_params = get_record_headers(platform, live_url)
                if header_params:
                    key, value = header_params.split(":", 1)
                    headers[key] = value

                last_disk_check = time.monotonic()
                with client.stream('GET', source_url, headers=headers, follow_redirects=True) as response:
                    if response.status_code != 200:
                        logger.error(f"请求直播流失败，状态码: {response.status_code}")
                        return False

                    downloaded = 0
                    chunk_size = 1024 * 16

                    for chunk in response.iter_bytes(chunk_size):
                        if (
                            lifecycle.should_stop_url(live_url)
                            or live_url in url_comments
                            or exit_recording
                            or shutdown_coordinator.is_shutting_down
                        ):
                            color_obj.print_colored(f"[{record_name}]录制时已被暂停/删除或请求停止,下载中断", color_obj.YELLOW)
                            interrupted = True
                            break

                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)

                        now_mono = time.monotonic()
                        if now_mono - last_disk_check >= DEFAULT_DISK_CHECK_INTERVAL:
                            last_disk_check = now_mono
                            disk_dir = os.path.dirname(save_path) or record_root_dir
                            if disk_guard.evaluate(disk_dir, disk_space_limit, mid_recording=True).action == "hard_stop":
                                interrupted = True
                                break
                    print()
            with recording_sessions_lock:
                session = recording_sessions.get(record_name, {})
            if session.get('nas_platform'):
                finish_nas_recording(save_path, session)
            elif not interrupted:
                live_webhook.record_output_file(live_url, save_path, base_dir=record_root_dir)
                schedule_webdav_upload(save_path)
            if interrupted:
                clear_record_info(record_name, live_url)
                return False
            return True
        except Exception as e:
            logger.error(f"FLV下载错误: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
            return False


def finish_nas_recording(output: str, session: dict[str, Any], *, convert: bool = False) -> None:
    finalize_native_recording(
        nas_archive, output, session['nas_platform'], session['anchor_name'],
        ip=session.get('ip_name'),
        to_mp4=convert and converts_to_mp4, to_h264=converts_to_h264,
        delete_original=delete_origin_file, logger=logger,
    )


def check_subprocess(record_name: str, record_url: str, ffmpeg_command: list, save_type: str,
                     script_command: str | None = None) -> bool:
    save_file_path = ffmpeg_command[-1]
    with recording_sessions_lock:
        session = recording_sessions.get(record_name, {})
    nas_recording = bool(session.get('nas_platform'))
    disk_dir = os.path.dirname(save_file_path) or record_root_dir

    with shutdown_coordinator.track_worker():
        process = subprocess.Popen(
            ffmpeg_command, stdin=subprocess.PIPE, stderr=subprocess.STDOUT, startupinfo=get_startup_info(os_type)
        )
        shutdown_coordinator.register_process(process)
        try:
            subs_file_path = save_file_path.rsplit('.', maxsplit=1)[0]
            subs_thread_name = f'subs_{Path(subs_file_path).name}'
            if create_time_file and not split_video_by_time and '音频' not in save_type:
                create_var[subs_thread_name] = threading.Thread(
                    target=generate_subtitles, args=(record_name, subs_file_path)
                )
                create_var[subs_thread_name].daemon = True
                create_var[subs_thread_name].start()

            watchdog = StallWatchdog(max_zero_ticks=DEFAULT_STALL_MAX_ZERO_TICKS)
            last_stall_check = time.monotonic()
            last_disk_check = last_stall_check
            clean_exit_codes = (0, 255, -signal.SIGINT, -signal.SIGTERM) if os.name != 'nt' else (0, 255)

            while process.poll() is None:
                if (
                    lifecycle.should_stop_url(record_url)
                    or record_url in url_comments
                    or exit_recording
                    or shutdown_coordinator.is_shutting_down
                ):
                    reason_text = "收到停机信号" if shutdown_coordinator.is_shutting_down else "录制时已被暂停/删除或请求停止"
                    color_obj.print_colored(f"[{record_name}]{reason_text},正在优雅收尾 FFmpeg", color_obj.YELLOW)
                    if not nas_recording:
                        clear_record_info(record_name, record_url)
                    stop_process_gracefully(process, is_windows=(os.name == 'nt'), logger=logger)
                    if nas_recording and process.returncode in clean_exit_codes:
                        finish_nas_recording(save_file_path, session, convert=True)
                    if nas_recording:
                        clear_record_info(record_name, record_url)
                    return True

                now_mono = time.monotonic()
                if now_mono - last_stall_check >= DEFAULT_STALL_CHECK_INTERVAL:
                    elapsed = now_mono - last_stall_check
                    last_stall_check = now_mono
                    total_bytes = measure_output_bytes(save_file_path)
                    bitrate, stalled = watchdog.sample(total_bytes, elapsed)
                    with recording_sessions_lock:
                        if record_name in recording_sessions:
                            recording_sessions[record_name]["bitrate"] = bitrate
                            recording_sessions[record_name]["bytes_written"] = total_bytes
                            with stall_restarts_lock:
                                recording_sessions[record_name]["stall_restarts"] = stall_restarts_by_url.get(record_url, 0)
                    if stalled:
                        with stall_restarts_lock:
                            restarts = stall_restarts_by_url.get(record_url, 0) + 1
                            stall_restarts_by_url[record_url] = restarts
                            can_fast_reconnect = restarts <= DEFAULT_STALL_MAX_RESTARTS
                            if can_fast_reconnect:
                                stall_reconnect_urls.add(record_url)
                        logger.warning(
                            f"[{record_name}] 假死流看门狗触发（连续无数据写入），正在优雅停止并"
                            f"{f'快速重连 ({restarts}/{DEFAULT_STALL_MAX_RESTARTS})' if can_fast_reconnect else '达到单场重连上限，等待常规轮询'}"
                        )
                        stop_process_gracefully(process, is_windows=(os.name == 'nt'), logger=logger)
                        if nas_recording and total_bytes > 0 and process.returncode in clean_exit_codes:
                            finish_nas_recording(save_file_path, session, convert=True)
                        mark_recording_stop(record_name)
                        return False

                if now_mono - last_disk_check >= DEFAULT_DISK_CHECK_INTERVAL:
                    last_disk_check = now_mono
                    disk_res = disk_guard.evaluate(disk_dir, disk_space_limit, mid_recording=True)
                    if disk_res.action == "hard_stop":
                        stop_process_gracefully(process, is_windows=(os.name == 'nt'), logger=logger)
                        if nas_recording and process.returncode in clean_exit_codes:
                            finish_nas_recording(save_file_path, session, convert=True)
                        mark_recording_stop(record_name)
                        return False

                shutdown_coordinator.wait_stop(1.0)

            return_code = process.returncode
            stop_time = time.strftime('%Y-%m-%d %H:%M:%S')
            if return_code == 0:
                if not nas_recording and converts_to_mp4 and save_type == 'TS':
                    if split_video_by_time:
                        file_paths = utils.get_file_paths(os.path.dirname(save_file_path))
                        prefix = os.path.basename(save_file_path).rsplit('_', maxsplit=1)[0]
                        for path in file_paths:
                            if prefix in path:
                                threading.Thread(
                                    target=converts_mp4,
                                    args=(path, delete_origin_file),
                                    kwargs={"record_url": record_url},
                                ).start()
                    else:
                        threading.Thread(
                            target=converts_mp4,
                            args=(save_file_path, delete_origin_file),
                            kwargs={"record_url": record_url},
                        ).start()
                print(f"\n{record_name} {stop_time} 直播录制完成\n")

                if script_command:
                    logger.debug("开始执行脚本命令!")
                    if "python" in script_command:
                        params = [
                            f'--record_name "{record_name}"',
                            f'--save_file_path "{save_file_path}"',
                            f'--save_type {save_type}',
                            f'--split_video_by_time {split_video_by_time}',
                            f'--converts_to_mp4 {converts_to_mp4}',
                        ]
                    else:
                        params = [
                            f'"{record_name.split(" ", maxsplit=1)[-1]}"',
                            f'"{save_file_path}"',
                            save_type,
                            f'split_video_by_time:{split_video_by_time}',
                            f'converts_to_mp4:{converts_to_mp4}'
                        ]
                    script_command = script_command.strip() + ' ' + ' '.join(params)
                    run_script(script_command)
                    logger.debug("脚本命令执行结束!")

                save_type_upper = (save_type or '').upper()
                upload_original = not (converts_to_mp4 and save_type_upper in {'TS', 'FLV', 'MKV'})
                if nas_recording:
                    finish_nas_recording(save_file_path, session, convert=True)
                elif upload_original:
                    live_webhook.record_output_file(record_url, save_file_path, base_dir=record_root_dir)
                    schedule_webdav_upload(save_file_path)

            else:
                color_obj.print_colored(f"\n{record_name} {stop_time} 直播录制出错,返回码: {return_code}\n", color_obj.RED)

            mark_recording_stop(record_name)
            return False
        finally:
            shutdown_coordinator.unregister_process(process)


def clean_name(input_text):
    cleaned_name = re.sub(rstr, "_", input_text.strip()).strip('_')
    cleaned_name = cleaned_name.replace("（", "(").replace("）", ")")
    if clean_emoji:
        cleaned_name = utils.remove_emojis(cleaned_name, '_').strip('_')
    return cleaned_name or '空白昵称'


def get_quality_code(qn):
    QUALITY_MAPPING = {
        "原画": "OD",
        "蓝光": "BD",
        "超清": "UHD",
        "高清": "HD",
        "标清": "SD",
        "流畅": "LD"
    }
    return QUALITY_MAPPING.get(qn)


def get_record_headers(platform, live_url):
    live_domain = '/'.join(live_url.split('/')[0:3])
    record_headers = {
        'PandaTV': 'origin:https://www.pandalive.co.kr',
        'WinkTV': 'origin:https://www.winktv.co.kr',
        'PopkonTV': 'origin:https://www.popkontv.com',
        'FlexTV': 'origin:https://www.flextv.co.kr',
        '千度热播': 'referer:https://qiandurebo.com',
        '17Live': 'referer:https://17.live/en/live/6302408',
        '浪Live': 'referer:https://www.lang.live',
        'shopee': f'origin:{live_domain}',
        'Blued直播': 'referer:https://app.blued.cn'
    }
    return record_headers.get(platform)


def is_flv_preferred_platform(link):
    return any(i in link for i in ["douyin", "tiktok"])


def select_source_url(link, stream_info):
    if is_flv_preferred_platform(link):
        codec = utils.get_query_params(stream_info.get('flv_url'), "codec")
        if codec and codec[0] == 'h265':
            logger.warning("FLV is not supported for h265 codec, use HLS source instead")
        else:
            return stream_info.get('flv_url')

    return stream_info.get('record_url')


def start_record(url_data: tuple, count_variable: int = -1) -> None:
    global error_count

    while True:
        if len(url_data) >= 4:
            record_quality_zh, record_url, initial_anchor, initial_ip = url_data[:4]
        else:
            record_quality_zh, record_url, initial_anchor = url_data[:3]
            initial_ip = ''
        latest_meta = get_room_metadata(record_url)
        if latest_meta is not None:
            record_quality_zh = latest_meta.get('quality') or record_quality_zh
            anchor_name = latest_meta.get('anchor', initial_anchor)
            ip_name = latest_meta.get('ip', initial_ip)
        else:
            anchor_name = initial_anchor
            ip_name = initial_ip
        if (
            lifecycle.should_stop_url(record_url)
            or record_url in url_comments
            or exit_recording
            or shutdown_coordinator.is_shutting_down
        ):
            clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
            return
        try:
            record_finished = False
            run_once = False
            start_pushed = False
            new_record_url = ''
            count_time = time.time()
            retry = 0
            record_quality = get_quality_code(record_quality_zh)
            platform = detect_platform(record_url)
            live_domain = '/'.join(record_url.split('/')[0:3])
            proxy_address = None
            record_proxy = None
            strip_probe_cookie = False

            # print(f'\r代理地址:{proxy_address}')
            # print(f'\r全局代理:{global_proxy}')
            while True:
                # 休眠时段（例如 00:30-09:00）：离线等待的房间暂不发探测请求；活跃场次与手动「立即检测」不受限。
                if not start_pushed and live_webhook.get_active_session_id(record_url) is None:
                    while get_poll_schedule().is_quiet():
                        if (
                            lifecycle.should_stop_url(record_url)
                            or record_url in url_comments
                            or exit_recording
                        ):
                            clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                            return
                        if lifecycle.consume_check_now(record_url):
                            print(f"\n[{anchor_name or record_url}]休眠期间收到立即检测请求，执行单次探测")
                            break
                        if shutdown_coordinator.wait_stop(1):
                            clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                            return

                latest_meta = get_room_metadata(record_url)
                if latest_meta is not None:
                    record_quality_zh = latest_meta.get('quality') or record_quality_zh
                    record_quality = get_quality_code(record_quality_zh)
                    if latest_meta.get('anchor'):
                        anchor_name = latest_meta['anchor']
                    ip_name = latest_meta.get('ip', '')
                slot_token = None
                proxy_address = None
                record_proxy = None
                strip_probe_cookie = False
                try:
                    slot_token = platform_limiter.acquire(
                        platform,
                        wait_fn=lambda sec: lifecycle.sleep_or_stop(record_url, sec),
                        should_stop=lambda: (
                            lifecycle.should_stop_url(record_url)
                            or record_url in url_comments
                            or exit_recording
                            or shutdown_coordinator.is_shutting_down
                        ),
                    )
                    if slot_token is None:
                        clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                        return
                    proxy_address = proxy_provider.get_proxy(platform, record_url)
                    record_proxy = proxy_provider.get_record_proxy(platform, record_url)
                    strip_probe_cookie = proxy_provider.should_strip_cookies(platform, record_url, proxy_address)
                    port_info = []
                    if record_url.find("douyin.com/") > -1:
                        platform = '抖音直播'
                        effective_dy_cookie = None if strip_probe_cookie else dy_cookie
                        with semaphore:
                            if 'v.douyin.com' not in record_url and '/user/' not in record_url:
                                if strip_probe_cookie:
                                    # 走短效动态代理时剥离登录态 Cookie，直接走匿名页面/App 探测，防账号飘 IP
                                    json_data = asyncio.run(spider.get_douyin_stream_data(
                                        url=record_url,
                                        proxy_addr=proxy_address,
                                        cookies=None))
                                else:
                                    json_data = asyncio.run(spider.get_douyin_web_stream_data(
                                        url=record_url,
                                        proxy_addr=proxy_address,
                                        cookies=effective_dy_cookie))
                                    if not isinstance(json_data, dict) or not json_data.get('anchor_name'):
                                        fallback_data = asyncio.run(spider.get_douyin_stream_data(
                                            url=record_url,
                                            proxy_addr=proxy_address,
                                            cookies=effective_dy_cookie))
                                        if isinstance(fallback_data, dict) and fallback_data.get('anchor_name'):
                                            json_data = fallback_data
                            else:
                                json_data = asyncio.run(spider.get_douyin_app_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=effective_dy_cookie))
                            port_info = asyncio.run(
                                stream.get_douyin_stream_url(json_data, record_quality, record_proxy))
                            # 两阶段分离：短效代理探测到开播后，若用户配置了 Cookie，由录制侧固定 IP 补拉一次原画流
                            if strip_probe_cookie and port_info.get('is_live') and dy_cookie:
                                try:
                                    if 'v.douyin.com' not in record_url and '/user/' not in record_url:
                                        direct_json = asyncio.run(spider.get_douyin_web_stream_data(
                                            url=record_url,
                                            proxy_addr=record_proxy,
                                            cookies=dy_cookie))
                                    else:
                                        direct_json = asyncio.run(spider.get_douyin_app_stream_data(
                                            url=record_url,
                                            proxy_addr=record_proxy,
                                            cookies=dy_cookie))
                                    if isinstance(direct_json, dict) and direct_json.get('anchor_name'):
                                        direct_port = asyncio.run(
                                            stream.get_douyin_stream_url(direct_json, record_quality, record_proxy))
                                        if direct_port.get('is_live') and (
                                            direct_port.get('flv_url') or direct_port.get('m3u8_url')
                                        ):
                                            port_info = direct_port
                                except Exception as _dy_direct_exc:
                                    logger.debug(f"抖音开播固定 IP 补拉原画流回退至探测结果: {_dy_direct_exc}")

                    elif record_url.find("https://www.tiktok.com/") > -1:
                        platform = 'TikTok直播'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_tiktok_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=tiktok_cookie))
                                port_info = asyncio.run(
                                    stream.get_tiktok_stream_url(json_data, record_quality, record_proxy))
                            else:
                                logger.error("错误信息: 网络异常，请检查网络是否能正常访问TikTok平台")

                    elif record_url.find("https://live.kuaishou.com/") > -1:
                        platform = '快手直播'
                        effective_ks_cookie = None if strip_probe_cookie else ks_cookie
                        with semaphore:
                            json_data = asyncio.run(spider.get_kuaishou_stream_data(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=effective_ks_cookie))
                            port_info = asyncio.run(stream.get_kuaishou_stream_url(json_data, record_quality))

                    elif record_url.find("https://www.huya.com/") > -1:
                        platform = '虎牙直播'
                        effective_hy_cookie = None if strip_probe_cookie else hy_cookie
                        with semaphore:
                            if record_quality not in ['OD', 'BD', 'UHD']:
                                json_data = asyncio.run(spider.get_huya_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=effective_hy_cookie))
                                port_info = asyncio.run(stream.get_huya_stream_url(json_data, record_quality))
                            else:
                                port_info = asyncio.run(spider.get_huya_app_stream_url(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=effective_hy_cookie
                                ))

                    elif record_url.find("https://www.douyu.com/") > -1:
                        platform = '斗鱼直播'
                        effective_douyu_cookie = None if strip_probe_cookie else douyu_cookie
                        with semaphore:
                            json_data = asyncio.run(spider.get_douyu_info_data(
                                url=record_url, proxy_addr=proxy_address, cookies=effective_douyu_cookie))
                            port_info = asyncio.run(stream.get_douyu_stream_url(
                                json_data, video_quality=record_quality, cookies=effective_douyu_cookie, proxy_addr=proxy_address
                            ))

                    elif record_url.find("https://www.yy.com/") > -1:
                        platform = 'YY直播'
                        effective_yy_cookie = None if strip_probe_cookie else yy_cookie
                        with semaphore:
                            json_data = asyncio.run(spider.get_yy_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=effective_yy_cookie))
                            port_info = asyncio.run(stream.get_yy_stream_url(json_data))

                    elif record_url.find("https://live.bilibili.com/") > -1:
                        platform = 'B站直播'
                        effective_bili_cookie = None if strip_probe_cookie else bili_cookie
                        with semaphore:
                            json_data = asyncio.run(spider.get_bilibili_room_info(
                                url=record_url, proxy_addr=proxy_address, cookies=effective_bili_cookie))
                            port_info = asyncio.run(stream.get_bilibili_stream_url(
                                json_data,
                                video_quality=record_quality,
                                cookies=bili_cookie if (strip_probe_cookie and json_data.get('live_status')) else effective_bili_cookie,
                                proxy_addr=record_proxy if (strip_probe_cookie and json_data.get('live_status')) else proxy_address,
                            ))

                    elif record_url.find("http://xhslink.com/") > -1 or \
                            record_url.find("https://www.xiaohongshu.com/") > -1:
                        platform = '小红书直播'
                        effective_xhs_cookie = None if strip_probe_cookie else xhs_cookie
                        with semaphore:
                            port_info = asyncio.run(spider.get_xhs_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=effective_xhs_cookie))
                            retry += 1

                    elif record_url.find("www.bigo.tv/") > -1 or record_url.find("slink.bigovideo.tv/") > -1:
                        platform = 'Bigo直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_bigo_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=bigo_cookie))

                    elif record_url.find("https://app.blued.cn/") > -1:
                        platform = 'Blued直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_blued_stream_url(
                                record_url, proxy_addr=proxy_address, cookies=blued_cookie))

                    elif record_url.find("sooplive.co.kr/") > -1 or record_url.find("sooplive.com/") > -1:
                        platform = 'SOOP'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_sooplive_stream_data(
                                    url=record_url, proxy_addr=proxy_address,
                                    cookies=sooplive_cookie,
                                    username=sooplive_username,
                                    password=sooplive_password
                                ))
                                if json_data and json_data.get('new_cookies'):
                                    utils.update_config(
                                        config_file, 'Cookie', 'sooplive_cookie', json_data['new_cookies']
                                    )
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问SOOP平台")

                    elif record_url.find("cc.163.com/") > -1:
                        platform = '网易CC直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_netease_stream_data(
                                url=record_url, cookies=netease_cookie))
                            port_info = asyncio.run(stream.get_netease_stream_url(json_data, record_quality))

                    elif record_url.find("qiandurebo.com/") > -1:
                        platform = '千度热播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_qiandurebo_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=qiandurebo_cookie))

                    elif record_url.find("www.pandalive.co.kr/") > -1:
                        platform = 'PandaTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_pandatv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=pandatv_cookie
                                ))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问PandaTV直播平台")

                    elif record_url.find("fm.missevan.com/") > -1:
                        platform = '猫耳FM直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_maoerfm_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=maoerfm_cookie))

                    elif record_url.find("www.winktv.co.kr/") > -1:
                        platform = 'WinkTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_winktv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=winktv_cookie))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问WinkTV直播平台")

                    elif record_url.find("www.flextv.co.kr/") > -1 or record_url.find("www.ttinglive.com/") > -1:
                        platform = 'FlexTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_flextv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=flextv_cookie,
                                    username=flextv_username,
                                    password=flextv_password
                                ))
                                if json_data and json_data.get('new_cookies'):
                                    utils.update_config(
                                        config_file, 'Cookie', 'flextv_cookie', json_data['new_cookies']
                                    )
                                if 'play_url_list' in json_data:
                                    port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                                else:
                                    port_info = json_data
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问FlexTV直播平台")

                    elif record_url.find("look.163.com/") > -1:
                        platform = 'Look直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_looklive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=look_cookie
                            ))

                    elif record_url.find("www.popkontv.com/") > -1:
                        platform = 'PopkonTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                port_info = asyncio.run(spider.get_popkontv_stream_url(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    access_token=popkontv_access_token,
                                    username=popkontv_username,
                                    password=popkontv_password,
                                    partner_code=popkontv_partner_code
                                ))
                                if port_info and port_info.get('new_token'):
                                    utils.update_config(
                                        file_path=config_file, section='Authorization', key='popkontv_token',
                                        new_value=port_info['new_token']
                                    )

                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问PopkonTV直播平台")

                    elif record_url.find("twitcasting.tv/") > -1:
                        platform = 'TwitCasting'
                        with semaphore:
                            json_data = asyncio.run(spider.get_twitcasting_stream_url(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=twitcasting_cookie,
                                account_type=twitcasting_account_type,
                                username=twitcasting_username,
                                password=twitcasting_password
                            ))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=False))

                            if port_info and port_info.get('new_cookies'):
                                utils.update_config(
                                    file_path=config_file, section='Cookie', key='twitcasting_cookie',
                                    new_value=port_info['new_cookies']
                                )

                    elif record_url.find("live.baidu.com/") > -1:
                        platform = '百度直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_baidu_stream_data(
                                url=record_url,
                                proxy_addr=proxy_address,
                                cookies=baidu_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality))

                    elif record_url.find("weibo.com/") > -1:
                        platform = '微博直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_weibo_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=weibo_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality, hls_extra_key='m3u8_url'))

                    elif record_url.find("kugou.com/") > -1:
                        platform = '酷狗直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_kugou_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=kugou_cookie))

                    elif record_url.find("www.twitch.tv/") > -1:
                        platform = 'TwitchTV'
                        with semaphore:
                            if global_proxy or proxy_address:
                                json_data = asyncio.run(spider.get_twitchtv_stream_data(
                                    url=record_url,
                                    proxy_addr=proxy_address,
                                    cookies=twitch_cookie
                                ))
                                port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问TwitchTV直播平台")

                    elif record_url.find("www.liveme.com/") > -1:
                        if global_proxy or proxy_address:
                            platform = 'LiveMe'
                            with semaphore:
                                port_info = asyncio.run(spider.get_liveme_stream_url(
                                    url=record_url, proxy_addr=proxy_address, cookies=liveme_cookie))
                        else:
                            logger.error("错误信息: 网络异常，请检查本网络是否能正常访问LiveMe直播平台")

                    elif record_url.find("www.huajiao.com/") > -1:
                        platform = '花椒直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_huajiao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=huajiao_cookie))

                    elif record_url.find("7u66.com/") > -1:
                        platform = '流星直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_liuxing_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=liuxing_cookie))

                    elif record_url.find("showroom-live.com/") > -1:
                        platform = 'ShowRoom'
                        with semaphore:
                            json_data = asyncio.run(spider.get_showroom_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=showroom_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("live.acfun.cn/") > -1 or record_url.find("m.acfun.cn/") > -1:
                        platform = 'Acfun'
                        with semaphore:
                            json_data = asyncio.run(spider.get_acfun_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=acfun_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality, url_type='flv', flv_extra_key='url'))

                    elif record_url.find("live.tlclw.com/") > -1:
                        platform = '畅聊直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_changliao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=changliao_cookie))

                    elif record_url.find("ybw1666.com/") > -1:
                        platform = '音播直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_yinbo_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yinbo_cookie))

                    elif record_url.find("www.inke.cn/") > -1:
                        platform = '映客直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_yingke_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yingke_cookie))

                    elif record_url.find("www.zhihu.com/") > -1:
                        platform = '知乎直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_zhihu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=zhihu_cookie))

                    elif record_url.find("chzzk.naver.com/") > -1:
                        platform = 'CHZZK'
                        with semaphore:
                            json_data = asyncio.run(spider.get_chzzk_stream_data(
                                url=record_url, proxy_addr=proxy_address, cookies=chzzk_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("www.haixiutv.com/") > -1:
                        platform = '嗨秀直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_haixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=haixiu_cookie))

                    elif record_url.find("vvxqiu.com/") > -1:
                        platform = 'VV星球'
                        with semaphore:
                            port_info = asyncio.run(spider.get_vvxqiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=vvxqiu_cookie))

                    elif record_url.find("17.live/") > -1:
                        platform = '17Live'
                        with semaphore:
                            port_info = asyncio.run(spider.get_17live_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=yiqilive_cookie))

                    elif record_url.find("www.lang.live/") > -1:
                        platform = '浪Live'
                        with semaphore:
                            port_info = asyncio.run(spider.get_langlive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=langlive_cookie))

                    elif record_url.find("m.pp.weimipopo.com/") > -1:
                        platform = '漂漂直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_pplive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=pplive_cookie))

                    elif record_url.find(".6.cn/") > -1:
                        platform = '六间房直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_6room_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=six_room_cookie))

                    elif record_url.find("lehaitv.com/") > -1:
                        platform = '乐嗨直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_haixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=lehaitv_cookie))

                    elif record_url.find("h.catshow168.com/") > -1:
                        platform = '花猫直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_pplive_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=huamao_cookie))

                    elif record_url.find("live.shopee") > -1 or record_url.find("shp.ee/") > -1:
                        platform = 'shopee'
                        with semaphore:
                            port_info = asyncio.run(spider.get_shopee_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=shopee_cookie))
                            if port_info.get('uid'):
                                new_record_url = record_url.split('?')[0] + '?' + str(port_info['uid'])

                    elif record_url.find("www.youtube.com/") > -1 or record_url.find("youtu.be/") > -1:
                        platform = 'Youtube'
                        with semaphore:
                            json_data = asyncio.run(spider.get_youtube_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=youtube_cookie))
                            port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))

                    elif record_url.find("tb.cn") > -1:
                        platform = '淘宝直播'
                        with semaphore:
                            json_data = asyncio.run(spider.get_taobao_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=taobao_cookie))
                            port_info = asyncio.run(stream.get_stream_url(
                                json_data, record_quality,
                                url_type='all', hls_extra_key='hlsUrl', flv_extra_key='flvUrl'
                            ))

                    elif record_url.find("3.cn") > -1 or record_url.find("m.jd.com") > -1:
                        platform = '京东直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_jd_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=jd_cookie))

                    elif record_url.find("faceit.com/") > -1:
                        platform = 'faceit'
                        with semaphore:
                            if global_proxy or proxy_address:
                                with semaphore:
                                    json_data = asyncio.run(spider.get_faceit_stream_data(
                                        url=record_url, proxy_addr=proxy_address, cookies=faceit_cookie))
                                    port_info = asyncio.run(stream.get_stream_url(json_data, record_quality, spec=True))
                            else:
                                logger.error("错误信息: 网络异常，请检查本网络是否能正常访问faceit直播平台")

                    elif record_url.find("www.miguvideo.com") > -1 or record_url.find("m.miguvideo.com") > -1:
                        platform = '咪咕直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_migu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=migu_cookie))

                    elif record_url.find("show.lailianjie.com") > -1:
                        platform = '连接直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_lianjie_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=lianjie_cookie))

                    elif record_url.find("www.imkktv.com") > -1:
                        platform = '来秀直播'
                        with semaphore:
                            port_info = asyncio.run(spider.get_laixiu_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=laixiu_cookie))

                    elif record_url.find("www.picarto.tv") > -1:
                        platform = 'Picarto'
                        with semaphore:
                            port_info = asyncio.run(spider.get_picarto_stream_url(
                                url=record_url, proxy_addr=proxy_address, cookies=picarto_cookie))

                    elif record_url.find(".m3u8") > -1 or record_url.find(".flv") > -1:
                        platform = '自定义录制直播'
                        port_info = {
                            "anchor_name": platform + '_' + str(uuid.uuid4())[:8],
                            "is_live": True,
                            "record_url": record_url,
                        }
                        if '.flv' in record_url:
                            port_info['flv_url'] = record_url
                        else:
                            port_info['m3u8_url'] = record_url

                    else:
                        platform_limiter.release(slot_token)
                        slot_token = None
                        logger.error(f'{record_url} {platform}直播地址')
                        with running_list_lock:
                            if record_url in running_list:
                                running_list.remove(record_url)
                        return

                    # 检测请求已完成，在进入录制前立即释放同平台串行锁
                    platform_limiter.release(slot_token)
                    slot_token = None

                    if anchor_name:
                        if '主播:' in anchor_name:
                            anchor_split: list = anchor_name.split('主播:')
                            if len(anchor_split) > 1 and anchor_split[1].strip():
                                anchor_name = anchor_split[1].strip()
                            else:
                                anchor_name = port_info.get("anchor_name", '')
                    else:
                        anchor_name = port_info.get("anchor_name", '')

                    if not port_info.get("anchor_name", ''):
                        print(f'序号{count_variable} 网址内容获取失败,进行重试中...获取失败的地址是:{url_data}')
                        platform_limiter.record_failure(platform)
                        proxy_provider.report_failure(platform, proxy_address, reason="未获取到直播间信息")
                        if not strip_probe_cookie:
                            cookie_monitor.record_outcome(platform, failed=True, error_hint="未获取到直播间信息")
                        room_health.record_check(
                            record_url,
                            state="error",
                            platform=platform,
                            error="未获取到直播间信息",
                            anchor=anchor_name or initial_anchor,
                        )
                        with max_request_lock:
                            error_count += 1
                            error_window.append(1)
                    else:
                        platform_limiter.record_success(platform)
                        proxy_provider.report_success(platform, proxy_address)
                        if not strip_probe_cookie:
                            cookie_monitor.record_outcome(platform, failed=False)
                        room_health.record_check(
                            record_url,
                            state="live" if port_info.get("is_live") else "offline",
                            platform=platform,
                            title=str(port_info.get("title") or ""),
                            anchor=anchor_name or initial_anchor,
                        )
                        anchor_name = clean_name(anchor_name)
                        record_name = f'序号{count_variable} {anchor_name}'

                        if (
                            lifecycle.should_stop_url(record_url)
                            or record_url in url_comments
                            or exit_recording
                            or shutdown_coordinator.is_shutting_down
                        ):
                            print(f"[{anchor_name}]已被暂停/删除或收到停机信号,本条线程将会退出")
                            clear_record_info(record_name, record_url)
                            return

                        has_configured_anchor = bool(initial_anchor or (latest_meta and latest_meta.get('anchor')))
                        if not has_configured_anchor and run_once is False:
                            if new_record_url:
                                need_update_line_list.append(
                                    f'{record_url}|{new_record_url},主播: {anchor_name.strip()}')
                                not_record_list.append(new_record_url)
                            else:
                                need_update_line_list.append(f'{record_url}|{record_url},主播: {anchor_name.strip()}')
                            run_once = True

                        push_at = datetime.datetime.today().strftime('%Y-%m-%d %H:%M:%S')
                        if port_info['is_live'] is False:
                            with stall_restarts_lock:
                                stall_restarts_by_url.pop(record_url, None)
                                stall_reconnect_urls.discard(record_url)
                            print(f"\r{record_name} 等待直播... ")

                            live_webhook.on_live_ended(record_url)

                            if start_pushed:
                                if over_show_push:
                                    push_content = "直播间状态更新：[直播间名称] 直播已结束！时间：[时间]"
                                    if over_push_message_text:
                                        push_content = over_push_message_text

                                    push_content = (push_content.replace('[直播间名称]', record_name).
                                                    replace('[时间]', push_at))
                                    threading.Thread(
                                        target=push_message,
                                        args=(record_name, record_url, push_content.replace(r'\n', '\n')),
                                        daemon=True
                                    ).start()
                                start_pushed = False

                        else:
                            content = f"\r{record_name} 正在直播中..."
                            print(content)

                            live_webhook.on_live_started(
                                record_url,
                                platform=platform,
                                anchor_name=anchor_name,
                                title=str(port_info.get('title') or '').strip(),
                            )

                            if live_status_push and not start_pushed:
                                if begin_show_push:
                                    push_content = "直播间状态更新：[直播间名称] 正在直播中，时间：[时间]"
                                    if begin_push_message_text:
                                        push_content = begin_push_message_text

                                    push_content = (push_content.replace('[直播间名称]', record_name).
                                                    replace('[时间]', push_at))
                                    threading.Thread(
                                        target=push_message,
                                        args=(record_name, record_url, push_content.replace(r'\n', '\n')),
                                        daemon=True
                                    ).start()
                                start_pushed = True

                            if disable_record:
                                if shutdown_coordinator.wait_stop(push_check_seconds):
                                    return
                                continue

                            if disk_guard.is_paused:
                                if shutdown_coordinator.wait_stop(30):
                                    return
                                continue

                            real_url = select_source_url(record_url, port_info)
                            full_path = f'{default_path}/{platform}'
                            ip_folder_name = anchor_name
                            if real_url:
                                now = datetime.datetime.today().strftime("%Y-%m-%d_%H-%M-%S")
                                live_title = port_info.get('title')
                                title_in_name = ''
                                if live_title:
                                    live_title = clean_name(live_title)
                                    title_in_name = live_title + '_' if filename_by_title else ''

                                try:
                                    live_meta = get_room_metadata(record_url)
                                    active_ip_raw = (
                                        live_meta.get('ip', ip_name) if live_meta is not None else ip_name
                                    )
                                    ip_folder_name = clean_name(active_ip_raw) if active_ip_raw else anchor_name
                                    base_save_dir = video_save_path if len(video_save_path) > 0 else default_path
                                    full_path = build_recording_dir(
                                        base_save_dir,
                                        platform,
                                        anchor_name,
                                        ip_name=ip_folder_name,
                                        layout=folder_layout,
                                        folder_by_author=folder_by_author,
                                        folder_by_time=folder_by_time,
                                        folder_by_title=bool(folder_by_title and port_info.get('title')),
                                        date_str=now[:10],
                                        live_title=live_title or '',
                                    )
                                    if nas_archive:
                                        nas_platform = {
                                            '抖音直播': 'douyin',
                                            '快手直播': 'kuaishou',
                                            '小红书直播': 'xiaohongshu',
                                        }.get(platform, platform)
                                        full_path = str(nas_archive.work_dir / 'native' / uuid.uuid4().hex)
                                    if not os.path.exists(full_path):
                                        os.makedirs(full_path)
                                except Exception as e:
                                    logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")

                                if platform != '自定义录制直播':
                                    if enable_https_recording and real_url.startswith("http://"):
                                        real_url = real_url.replace("http://", "https://")

                                    http_record_list = ['shopee', "migu"]
                                    if platform in http_record_list:
                                        real_url = real_url.replace("https://", "http://")

                                user_agent = ("Mozilla/5.0 (Linux; Android 11; SAMSUNG SM-G973U) AppleWebKit/537.36 ("
                                              "KHTML, like Gecko) SamsungBrowser/14.2 Chrome/87.0.4280.141 Mobile "
                                              "Safari/537.36")

                                rw_timeout = "15000000"
                                analyzeduration = "20000000"
                                probesize = "10000000"
                                bufsize = "8000k"
                                max_muxing_queue_size = "1024"
                                for pt_host in overseas_platform_host:
                                    if pt_host in record_url:
                                        rw_timeout = "50000000"
                                        analyzeduration = "40000000"
                                        probesize = "20000000"
                                        bufsize = "15000k"
                                        max_muxing_queue_size = "2048"
                                        break

                                ffmpeg_command = [
                                    'ffmpeg', "-y",
                                    "-v", "verbose",
                                    "-rw_timeout", rw_timeout,
                                    "-loglevel", "error",
                                    "-hide_banner",
                                    "-user_agent", user_agent,
                                    "-protocol_whitelist", "rtmp,crypto,file,http,https,tcp,tls,udp,rtp,httpproxy",
                                    "-thread_queue_size", "1024",
                                    "-analyzeduration", analyzeduration,
                                    "-probesize", probesize,
                                    "-fflags", "+discardcorrupt",
                                    "-re", "-i", real_url,
                                    "-bufsize", bufsize,
                                    "-sn", "-dn",
                                    "-reconnect_delay_max", "60",
                                    "-reconnect_streamed", "-reconnect_at_eof",
                                    "-max_muxing_queue_size", max_muxing_queue_size,
                                    "-correct_ts_overflow", "1",
                                    "-avoid_negative_ts", "1"
                                ]

                                headers = get_record_headers(platform, record_url)
                                if headers:
                                    ffmpeg_command.insert(11, "-headers")
                                    ffmpeg_command.insert(12, headers)

                                if record_proxy:
                                    ffmpeg_command.insert(1, "-http_proxy")
                                    ffmpeg_command.insert(2, record_proxy)

                                session_details = {
                                    "record_url": record_url,
                                    "anchor_name": anchor_name,
                                    "ip_name": ip_folder_name,
                                    "platform": platform,
                                    "quality": record_quality_zh,
                                    "title": live_title or ""
                                }
                                if nas_archive:
                                    session_details['nas_platform'] = nas_platform
                                if not mark_recording_start(record_name, session_details):
                                    return
                                start_record_time = datetime.datetime.now()
                                recording_time_list[record_name] = [start_record_time, record_quality_zh]
                                rec_info = f"\r{anchor_name} 准备开始录制视频: {full_path}"
                                if show_url:
                                    re_plat = ('WinkTV', 'PandaTV', 'ShowRoom', 'CHZZK', 'Youtube')
                                    if platform in re_plat:
                                        logger.info(
                                            f"{platform} | {anchor_name} | 直播源地址: {port_info.get('m3u8_url')}")
                                    else:
                                        logger.info(
                                            f"{platform} | {anchor_name} | 直播源地址: {real_url}")

                                only_flv_record = False
                                only_flv_platform_list = ['shopee', '花椒直播']
                                if platform in only_flv_platform_list:
                                    logger.debug(f"提示: {platform} 将强制使用FLV格式录制")
                                    only_flv_record = True

                                only_audio_record = False
                                only_audio_platform_list = ['猫耳FM直播', 'Look直播']
                                if platform in only_audio_platform_list:
                                    only_audio_record = True

                                record_save_type = video_save_type

                                if is_flv_preferred_platform(record_url) and port_info.get('flv_url'):
                                    codec = utils.get_query_params(port_info['flv_url'], "codec")
                                    if codec and codec[0] == 'h265':
                                        logger.warning("FLV is not supported for h265 codec, use TS format instead")
                                        record_save_type = "TS"

                                if only_audio_record or any(i in record_save_type for i in ['MP3', 'M4A']):
                                    try:
                                        now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                        extension = "mp3" if "m4a" not in record_save_type.lower() else "m4a"
                                        name_format = "_%03d" if split_video_by_time else ""
                                        save_file_path = (f"{full_path}/{anchor_name}_{title_in_name}{now}"
                                                          f"{name_format}.{extension}")

                                        if split_video_by_time:
                                            print(f'\r{anchor_name} 准备开始录制音频: {save_file_path}')

                                            if "MP3" in record_save_type:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "libmp3lame",
                                                    "-ab", "320k",
                                                    "-f", "segment",
                                                    "-segment_time", split_time,
                                                    "-reset_timestamps", "1",
                                                    save_file_path,
                                                ]
                                            else:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "aac",
                                                    "-bsf:a", "aac_adtstoasc",
                                                    "-ab", "320k",
                                                    "-f", "segment",
                                                    "-segment_time", split_time,
                                                    "-segment_format", 'mpegts',
                                                    "-reset_timestamps", "1",
                                                    save_file_path,
                                                ]

                                        else:
                                            if "MP3" in record_save_type:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "libmp3lame",
                                                    "-ab", "320k",
                                                    save_file_path,
                                                ]

                                            else:
                                                command = [
                                                    "-map", "0:a",
                                                    "-c:a", "aac",
                                                    "-bsf:a", "aac_adtstoasc",
                                                    "-ab", "320k",
                                                    "-movflags", "+faststart",
                                                    save_file_path,
                                                ]

                                        ffmpeg_command.extend(command)
                                        comment_end = check_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                if only_flv_record:
                                    logger.info(f"Use Direct Downloader to Download FLV Stream: {record_url}")
                                    filename = anchor_name + f'_{title_in_name}' + now + '.flv'
                                    save_file_path = f'{full_path}/{filename}'
                                    print(f'{rec_info}/{filename}')

                                    subs_file_path = save_file_path.rsplit('.', maxsplit=1)[0]
                                    subs_thread_name = f'subs_{Path(subs_file_path).name}'
                                    if create_time_file:
                                        create_var[subs_thread_name] = threading.Thread(
                                            target=generate_subtitles, args=(record_name, subs_file_path)
                                        )
                                        create_var[subs_thread_name].daemon = True
                                        create_var[subs_thread_name].start()

                                    try:
                                        flv_url = port_info.get('flv_url')
                                        if flv_url:
                                            start_record_time = datetime.datetime.now()
                                            recording_time_list[record_name] = [start_record_time, record_quality_zh]

                                            download_success = direct_download_stream(
                                                flv_url, save_file_path, record_name, record_url, platform
                                            )

                                            if download_success:
                                                record_finished = True
                                                print(
                                                    f"\n{anchor_name} {time.strftime('%Y-%m-%d %H:%M:%S')} 直播录制完成\n")

                                            mark_recording_stop(record_name)
                                        else:
                                            logger.debug("未找到FLV直播流，跳过录制")
                                    except Exception as e:
                                        clear_record_info(record_name, record_url)
                                        color_obj.print_colored(
                                            f"\n{anchor_name} {time.strftime('%Y-%m-%d %H:%M:%S')} 直播录制出错,请检查网络\n",
                                            color_obj.RED)
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                elif record_save_type == "FLV":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".flv"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.flv"
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-bsf:a", "aac_adtstoasc",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "flv",
                                                "-reset_timestamps", "1",
                                                save_file_path
                                            ]

                                        else:
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-bsf:a", "aac_adtstoasc",
                                                "-f", "flv",
                                                "{path}".format(path=save_file_path),
                                            ]
                                        ffmpeg_command.extend(command)

                                        comment_end = check_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                    try:
                                        if not nas_archive and converts_to_mp4:
                                            seg_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.mp4"
                                            if split_video_by_time:
                                                segment_video(
                                                    save_file_path, seg_file_path,
                                                    segment_format='mp4', segment_time=split_time,
                                                    is_original_delete=delete_origin_file,
                                                    record_url=record_url,
                                                )
                                            else:
                                                threading.Thread(
                                                    target=converts_mp4,
                                                    args=(save_file_path, delete_origin_file),
                                                    kwargs={"record_url": record_url},
                                                ).start()

                                        elif not nas_archive and split_video_by_time:
                                            seg_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.flv"
                                            segment_video(
                                                save_file_path, seg_file_path,
                                                segment_format='flv', segment_time=split_time,
                                                is_original_delete=delete_origin_file,
                                                record_url=record_url,
                                            )
                                    except Exception as e:
                                        logger.error(f"转码失败: {e} ")

                                elif record_save_type == "MKV":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".mkv"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.mkv"
                                            command = [
                                                "-flags", "global_header",
                                                "-c:v", "copy",
                                                "-c:a", "aac",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "matroska",
                                                "-reset_timestamps", "1",
                                                save_file_path,
                                            ]

                                        else:
                                            command = [
                                                "-flags", "global_header",
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-f", "matroska",
                                                "{path}".format(path=save_file_path),
                                            ]
                                        ffmpeg_command.extend(command)

                                        comment_end = check_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                elif record_save_type == "MP4":
                                    filename = anchor_name + f'_{title_in_name}' + now + ".mp4"
                                    print(f'{rec_info}/{filename}')
                                    save_file_path = full_path + '/' + filename

                                    try:
                                        if split_video_by_time:
                                            now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.mp4"
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "aac",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", "mp4",
                                                "-reset_timestamps", "1",
                                                "-movflags", "+frag_keyframe+empty_moov",
                                                save_file_path,
                                            ]

                                        else:
                                            command = [
                                                "-map", "0",
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-f", "mp4",
                                                save_file_path,
                                            ]

                                        ffmpeg_command.extend(command)
                                        comment_end = check_subprocess(
                                            record_name,
                                            record_url,
                                            ffmpeg_command,
                                            record_save_type,
                                            custom_script
                                        )
                                        if comment_end:
                                            return

                                    except subprocess.CalledProcessError as e:
                                        logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                        with max_request_lock:
                                            error_count += 1
                                            error_window.append(1)

                                else:
                                    if split_video_by_time:
                                        now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                                        filename = anchor_name + f'_{title_in_name}' + now + ".ts"
                                        print(f'{rec_info}/{filename}')

                                        try:
                                            save_file_path = f"{full_path}/{anchor_name}_{title_in_name}{now}_%03d.ts"
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-map", "0",
                                                "-f", "segment",
                                                "-segment_time", split_time,
                                                "-segment_format", 'mpegts',
                                                "-reset_timestamps", "1",
                                                save_file_path,
                                            ]

                                            ffmpeg_command.extend(command)
                                            comment_end = check_subprocess(
                                                record_name,
                                                record_url,
                                                ffmpeg_command,
                                                record_save_type,
                                                custom_script
                                            )
                                            if comment_end:
                                                if not nas_archive and converts_to_mp4:
                                                    file_paths = utils.get_file_paths(os.path.dirname(save_file_path))
                                                    prefix = os.path.basename(save_file_path).rsplit('_', maxsplit=1)[0]
                                                    for path in file_paths:
                                                        if prefix in path:
                                                            try:
                                                                threading.Thread(
                                                                    target=converts_mp4,
                                                                    args=(path, delete_origin_file)
                                                                ).start()
                                                            except subprocess.CalledProcessError as e:
                                                                logger.error(f"转码失败: {e} ")
                                                return

                                        except subprocess.CalledProcessError as e:
                                            logger.error(
                                                f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                            with max_request_lock:
                                                error_count += 1
                                                error_window.append(1)

                                    else:
                                        filename = anchor_name + f'_{title_in_name}' + now + ".ts"
                                        print(f'{rec_info}/{filename}')
                                        save_file_path = full_path + '/' + filename

                                        try:
                                            command = [
                                                "-c:v", "copy",
                                                "-c:a", "copy",
                                                "-map", "0",
                                                "-f", "mpegts",
                                                save_file_path,
                                            ]

                                            ffmpeg_command.extend(command)
                                            comment_end = check_subprocess(
                                                record_name,
                                                record_url,
                                                ffmpeg_command,
                                                record_save_type,
                                                custom_script
                                            )
                                            if comment_end:
                                                if not nas_archive:
                                                    threading.Thread(
                                                        target=converts_mp4, args=(save_file_path, delete_origin_file)
                                                    ).start()
                                                return

                                        except subprocess.CalledProcessError as e:
                                            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                                            with max_request_lock:
                                                error_count += 1
                                                error_window.append(1)

                                count_time = time.time()

                except Exception as e:
                    if slot_token is not None:
                        platform_limiter.release(slot_token)
                        slot_token = None
                    platform_limiter.record_failure(platform)
                    proxy_provider.report_failure(platform, proxy_address, reason=str(e))
                    logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
                    if not strip_probe_cookie:
                        cookie_monitor.record_outcome(platform, failed=True, error_hint=str(e))
                    room_health.record_check(
                        record_url,
                        state="error",
                        platform=platform,
                        error=str(e),
                        anchor=anchor_name or initial_anchor,
                    )
                    with max_request_lock:
                        error_count += 1
                        error_window.append(1)

                if (
                    lifecycle.should_stop_url(record_url)
                    or record_url in url_comments
                    or exit_recording
                    or shutdown_coordinator.is_shutting_down
                ):
                    clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                    return

                with stall_restarts_lock:
                    fast_stall_reconnect = record_url in stall_reconnect_urls
                    stall_reconnect_urls.discard(record_url)

                sched_now = get_poll_schedule()
                is_active_session = bool(start_pushed or record_finished or live_webhook.get_active_session_id(record_url))
                base_sleep, sleep_tier = sched_now.next_sleep_seconds(active=is_active_session)
                num = max(0, int(round(base_sleep)) + (0 if sleep_tier == "quiet" else random.randint(-5, 5)))
                x = num

                if error_count > 20 and sleep_tier != "quiet":
                    x = x + 60
                    color_obj.print_colored("\r瞬时错误太多,延迟加60秒", color_obj.YELLOW)

                if fast_stall_reconnect:
                    x = 5
                    sleep_tier = "fast"
                # 这里是.如果录制结束后,循环时间会暂时变成30s后检测一遍. 这样一定程度上防止主播卡顿造成少录
                # 当30秒过后检测一遍后. 会回归正常设置的循环秒数
                elif record_finished:
                    count_time_end = time.time() - count_time
                    if count_time_end < 60:
                        x = 30
                        sleep_tier = "recheck"
                    record_finished = False

                else:
                    x = num

                # 这里是正常循环（每秒检查暂停/删除/停机/立即重检状态，避免长时间僵死等待）
                while x > 0:
                    if (
                        lifecycle.should_stop_url(record_url)
                        or record_url in url_comments
                        or exit_recording
                    ):
                        print(f"\n[{anchor_name or record_url}]已被暂停/删除或请求停止,监控线程退出")
                        clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                        return
                    if lifecycle.consume_check_now(record_url):
                        print(f"\n[{anchor_name or record_url}]收到立即检测请求，立即重新检测")
                        break
                    # 休眠等待中若配置热更新关闭了休眠时段，立即唤醒
                    if sleep_tier == "quiet" and not get_poll_schedule().is_quiet():
                        break
                    x = x - 1
                    if loop_time:
                        print(f'\r{anchor_name}循环等待{x}秒 ', end="")
                    if shutdown_coordinator.wait_stop(1):
                        clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                        return
                if loop_time:
                    print('\r检测直播间中...', end="")
        except Exception as e:
            logger.error(f"错误信息: {e} 发生错误的行数: {e.__traceback__.tb_lineno}")
            with max_request_lock:
                error_count += 1
                error_window.append(1)
            if lifecycle.should_stop_url(record_url) or exit_recording or shutdown_coordinator.is_shutting_down:
                clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                return
            if shutdown_coordinator.wait_stop(2):
                clear_record_info(f'序号{count_variable} {anchor_name or record_url}', record_url)
                return


def backup_file(file_path: str, backup_dir_path: str, limit_counts: int = 6) -> None:
    try:
        if not os.path.exists(backup_dir_path):
            os.makedirs(backup_dir_path)

        timestamp = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        backup_file_name = os.path.basename(file_path) + '_' + timestamp
        backup_file_path = os.path.join(backup_dir_path, backup_file_name).replace("\\", "/")
        shutil.copy2(file_path, backup_file_path)

        files = os.listdir(backup_dir_path)
        _files = [f for f in files if f.startswith(os.path.basename(file_path))]
        _files.sort(key=lambda x: os.path.getmtime(os.path.join(backup_dir_path, x)))

        while len(_files) > limit_counts:
            oldest_file = _files[0]
            os.remove(os.path.join(backup_dir_path, oldest_file))
            _files = _files[1:]

    except Exception as e:
        logger.error(f'\r备份配置文件 {file_path} 失败：{str(e)}')


def backup_file_start() -> None:
    config_md5 = ''
    url_config_md5 = ''

    while True:
        try:
            if os.path.exists(config_file):
                new_config_md5 = utils.check_md5(config_file)
                if new_config_md5 != config_md5:
                    backup_file(config_file, backup_dir)
                    config_md5 = new_config_md5

            if os.path.exists(url_config_file):
                new_url_config_md5 = utils.check_md5(url_config_file)
                if new_url_config_md5 != url_config_md5:
                    backup_file(url_config_file, backup_dir)
                    url_config_md5 = new_url_config_md5
            time.sleep(600)
        except Exception as e:
            logger.error(f"备份配置文件失败, 错误信息: {e}")


def check_ffmpeg_existence() -> bool:
    try:
        result = subprocess.run(['ffmpeg', '-version'], check=True, capture_output=True, text=True)
        if result.returncode == 0:
            lines = result.stdout.splitlines()
            if len(lines) >= 2:
                print(lines[0])
                print(lines[1])
    except subprocess.CalledProcessError as e:
        logger.error(e)
    except FileNotFoundError:
        pass
    if check_ffmpeg():
        time.sleep(1)
        return True
    return False


# --------------------------初始化程序-------------------------------------
print("-----------------------------------------------------")
print("|                DouyinLiveRecorder                 |")
print("-----------------------------------------------------")

print(f"版本号: {version}")
print("GitHub: https://github.com/ihmily/DouyinLiveRecorder")
print(f'支持平台: {platforms}')
print('.....................................................')
if not check_ffmpeg_existence():
    logger.error("缺少ffmpeg无法进行录制，程序退出")
    sys.exit(1)
os.makedirs(os.path.dirname(config_file), exist_ok=True)
t3 = threading.Thread(target=backup_file_start, args=(), daemon=True)
t3.start()
Path(url_config_file).touch(exist_ok=True)
utils.remove_duplicate_lines(url_config_file)


def read_config_value(config_parser: configparser.RawConfigParser, section: str, option: str, default_value: Any) \
        -> Any:
    try:

        config_parser.read(config_file, encoding=text_encoding)
        if '录制设置' not in config_parser.sections():
            config_parser.add_section('录制设置')
        if '推送配置' not in config_parser.sections():
            config_parser.add_section('推送配置')
        if 'Cookie' not in config_parser.sections():
            config_parser.add_section('Cookie')
        if 'Authorization' not in config_parser.sections():
            config_parser.add_section('Authorization')
        if '账号密码' not in config_parser.sections():
            config_parser.add_section('账号密码')
        if 'WebDAV' not in config_parser.sections():
            config_parser.add_section('WebDAV')
        if not config_parser.has_section(section):
            config_parser.add_section(section)
        return config_parser.get(section, option)
    except configparser.NoOptionError:
        config_parser.set(section, option, str(default_value))
        with open(config_file, 'w', encoding=text_encoding) as f:
            config_parser.write(f)
        return default_value


options = {"是": True, "否": False}
config = configparser.RawConfigParser()
language = read_config_value(config, '录制设置', 'language(zh_cn/en)', "zh_cn")
skip_proxy_check = options.get(read_config_value(config, '录制设置', '是否跳过代理检测(是/否)', "否"), False)
if language and 'en' not in language.lower():
    from i18n import translated_print

    builtins.print = translated_print

try:
    if skip_proxy_check:
        global_proxy = True
    else:
        print('系统代理检测中，请耐心等待...')
        response_g = urllib.request.urlopen("https://www.google.com/", timeout=15)
        global_proxy = True
        print('\r全局/规则网络代理已开启√')
        pd = ProxyDetector()
        if pd.is_proxy_enabled():
            proxy_info = pd.get_proxy_info()
            print("System Proxy: http://{}:{}".format(proxy_info.ip, proxy_info.port))
except HTTPError as err:
    print(f"HTTP error occurred: {err.code} - {err.reason}")
except URLError:
    color_obj.print_colored("INFO：未检测到全局/规则网络代理，请检查代理配置（若无需录制海外直播请忽略此条提示）",
                            color_obj.YELLOW)
except Exception as err:
    print("An unexpected error occurred:", err)

nas_config_path = os.environ.get('NAS_RECORDER_CONFIG')
if nas_config_path:
    from src.nas_archive import NasArchive
    from src.nas_settings import NasSettings

    try:
        external_sync = os.environ.get('NAS_EXTERNAL_SYNC') == '1'
        nas_settings = NasSettings(
            Path(nas_config_path), host_root=os.environ.get('NAS_HOST_RECORDINGS_DIR', ''), external_sync=external_sync,
        )
        settings = nas_settings.config
        rclone_config = settings.get('rclone_config')
        nas_archive = NasArchive(
            Path(settings['root']), settings.get('routes', {}),
            Path(rclone_config) if rclone_config else None,
            categories=settings.get('categories'),
            targets=settings.get('targets'),
            output_folder=settings['output_folder'],
            upload_enabled=not external_sync,
            layout=settings.get('layout', 'platform_first'),
        )
        if os.path.isfile(config_file):
            try:
                _init_cfg = configparser.RawConfigParser()
                _init_cfg.read(config_file, encoding=text_encoding)
                update_poll_schedule_from_config(_init_cfg)
            except Exception:
                pass
        if settings.get('wechat_url'):
            from src.wechat_recorder import WechatRecorder

            wx_recorder = WechatRecorder(
                nas_archive,
                settings['wechat_url'],
                settings.get('wechat_poll_seconds', 60),
                logger=logger,
                live_webhook=live_webhook,
                alert_callback=send_system_alert,
                poll_schedule_getter=get_poll_schedule,
            )
        nas_archive.start()
        live_webhook.configure_state_file(nas_archive.state_dir / "live_webhook_sessions.json")
        if wx_recorder:
            wx_recorder.start()
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.error(f'无法加载 NAS 配置 {nas_config_path}: {exc}')
        sys.exit(1)

disk_guard.set_alert_callback(send_system_alert)
cookie_monitor.set_alert_callback(send_system_alert)
room_health.set_alert_callback(send_system_alert)
live_webhook.set_alert_callback(send_system_alert)
if wx_recorder is not None:
    wx_recorder.set_alert_callback(send_system_alert)

while True:
    if shutdown_coordinator.is_shutting_down:
        perform_graceful_shutdown()
        sys.exit(0)

    if nas_restart_at is not None:
        if cookie_monitor_started:
            cookie_monitor.stop()
        time.sleep(max(0, nas_restart_at - time.monotonic()))
        os.execv(sys.executable, [sys.executable, *sys.argv])

    try:
        if not os.path.isfile(config_file):
            with open(config_file, 'w', encoding=text_encoding) as file:
                pass

        if not os.path.isfile(url_config_file):
            with file_update_lock:
                with open(url_config_file, 'w', encoding=text_encoding) as file:
                    pass

        ini_URL_content = ''
        with file_update_lock:
            with open(url_config_file, 'r', encoding=text_encoding, errors='ignore') as file:
                ini_URL_content = file.read().strip()

        web_console_precheck = options.get(
            read_config_value(config, 'Web控制台', '启用Web控制台(是/否)', "是"), True
        )
        if not ini_URL_content and not nas_archive:
            if sys.stdin.isatty() and not web_console_precheck:
                input_url = input('请输入要录制的主播直播间网址（尽量使用PC网页端的直播间地址）:\n')
                with file_update_lock:
                    atomic_write_lines(url_config_file, [input_url.strip() + '\n'], text_encoding)
            elif not empty_url_prompt_logged:
                logger.info("当前 URL_config.ini 为空，等待通过 Web 控制台或配置文件添加直播间地址...")
                empty_url_prompt_logged = True
        else:
            empty_url_prompt_logged = False
    except OSError as err:
        logger.error(f"发生 I/O 错误: {err}")

    video_save_path = read_config_value(config, '录制设置', '直播保存路径(不填则默认)', "")
    record_storage_root = video_save_path if video_save_path.strip() else default_path
    record_root_dir = os.path.abspath(record_storage_root)
    folder_layout = normalize_folder_layout(
        read_config_value(config, '录制设置', '保存目录结构(ip优先/平台优先)', "ip优先")
    )
    folder_by_author = options.get(read_config_value(config, '录制设置', '保存文件夹是否以作者区分', "是"), False)
    folder_by_time = options.get(read_config_value(config, '录制设置', '保存文件夹是否以时间区分', "否"), False)
    folder_by_title = options.get(read_config_value(config, '录制设置', '保存文件夹是否以标题区分', "否"), False)
    filename_by_title = options.get(read_config_value(config, '录制设置', '保存文件名是否包含标题', "否"), False)
    clean_emoji = options.get(read_config_value(config, '录制设置', '是否去除名称中的表情符号', "是"), True)
    video_save_type = read_config_value(config, '录制设置', '视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频', "ts")
    video_record_quality = read_config_value(config, '录制设置', '原画|超清|高清|标清|流畅', "原画")
    use_proxy = options.get(read_config_value(config, '录制设置', '是否使用代理ip(是/否)', "是"), False)
    proxy_addr_bak = read_config_value(config, '录制设置', '代理地址', "")
    proxy_addr = None if not use_proxy else proxy_addr_bak
    max_request = int(read_config_value(config, '录制设置', '同一时间访问网络的线程数', 3))
    semaphore = threading.Semaphore(max_request)
    delay_default = int(read_config_value(config, '录制设置', '循环时间(秒)', 120))
    update_poll_schedule_from_config(config)
    local_delay_default = int(read_config_value(config, '录制设置', '排队读取网址时间(秒)', 0))
    loop_time = options.get(read_config_value(config, '录制设置', '是否显示循环秒数', "否"), False)
    show_url = options.get(read_config_value(config, '录制设置', '是否显示直播源地址', "否"), False)
    split_video_by_time = options.get(read_config_value(config, '录制设置', '分段录制是否开启', "否"), False)
    enable_https_recording = options.get(read_config_value(config, '录制设置', '是否强制启用https录制', "否"), False)
    disk_space_limit = float(read_config_value(config, '录制设置', '录制空间剩余阈值(gb)', 1.0))
    split_time = str(read_config_value(config, '录制设置', '视频分段时间(秒)', 1800))
    converts_to_mp4 = options.get(read_config_value(config, '录制设置', '录制完成后自动转为mp4格式', "否"), False)
    converts_to_h264 = options.get(read_config_value(config, '录制设置', 'mp4格式重新编码为h264', "否"), False)
    delete_origin_file = options.get(read_config_value(config, '录制设置', '追加格式后删除原文件', "否"), False)
    create_time_file = options.get(read_config_value(config, '录制设置', '生成时间字幕文件', "否"), False)
    is_run_script = options.get(read_config_value(config, '录制设置', '是否录制完成后执行自定义脚本', "否"), False)
    custom_script = read_config_value(config, '录制设置', '自定义脚本执行命令', "") if is_run_script else None
    enable_proxy_platform = read_config_value(
        config, '录制设置', '使用代理录制的平台(逗号分隔)',
        'tiktok, soop, pandalive, winktv, flextv, popkontv, twitch, liveme, showroom, chzzk, shopee, shp, youtu, faceit'
    )
    enable_proxy_platform_list = enable_proxy_platform.replace('，', ',').split(',') if enable_proxy_platform else None
    extra_enable_proxy = read_config_value(config, '录制设置', '额外使用代理录制的平台(逗号分隔)', '')
    extra_enable_proxy_platform_list = extra_enable_proxy.replace('，', ',').split(',') if extra_enable_proxy else None
    live_status_push = read_config_value(config, '推送配置', '直播状态推送渠道', "")
    dingtalk_api_url = read_config_value(config, '推送配置', '钉钉推送接口链接', "")
    xizhi_api_url = read_config_value(config, '推送配置', '微信推送接口链接', "")
    bark_msg_api = read_config_value(config, '推送配置', 'bark推送接口链接', "")
    bark_msg_level = read_config_value(config, '推送配置', 'bark推送中断级别', "active")
    bark_msg_ring = read_config_value(config, '推送配置', 'bark推送铃声', "bell")
    dingtalk_phone_num = read_config_value(config, '推送配置', '钉钉通知@对象(填手机号)', "")
    dingtalk_is_atall = options.get(read_config_value(config, '推送配置', '钉钉通知@全体(是/否)', "否"), False)
    tg_token = read_config_value(config, '推送配置', 'tgapi令牌', "")
    tg_chat_id = read_config_value(config, '推送配置', 'tg聊天id(个人或者群组id)', "")
    email_host = read_config_value(config, '推送配置', 'SMTP邮件服务器', "")
    open_smtp_ssl = options.get(read_config_value(config, '推送配置', '是否使用SMTP服务SSL加密(是/否)', "是"), True)
    smtp_port = read_config_value(config, '推送配置', 'SMTP邮件服务器端口', "")
    login_email = read_config_value(config, '推送配置', '邮箱登录账号', "")
    email_password = read_config_value(config, '推送配置', '发件人密码(授权码)', "")
    sender_email = read_config_value(config, '推送配置', '发件人邮箱', "")
    sender_name = read_config_value(config, '推送配置', '发件人显示昵称', "")
    to_email = read_config_value(config, '推送配置', '收件人邮箱', "")
    ntfy_api = read_config_value(config, '推送配置', 'ntfy推送地址', "")
    ntfy_tags = read_config_value(config, '推送配置', 'ntfy推送标签', "tada")
    ntfy_email = read_config_value(config, '推送配置', 'ntfy推送邮箱', "")
    pushplus_token = read_config_value(config, '推送配置', 'pushplus推送token', "")
    server_chan_key = read_config_value(config, '推送配置', 'server酱sendkey', "")
    push_message_title = read_config_value(config, '推送配置', '自定义推送标题', "直播间状态更新通知")
    begin_push_message_text = read_config_value(config, '推送配置', '自定义开播推送内容', "")
    over_push_message_text = read_config_value(config, '推送配置', '自定义关播推送内容', "")
    disable_record = options.get(read_config_value(config, '推送配置', '只推送通知不录制(是/否)', "否"), False)
    push_check_seconds = int(read_config_value(config, '推送配置', '直播推送检测频率(秒)', 1800))
    begin_show_push = options.get(read_config_value(config, '推送配置', '开播推送开启(是/否)', "是"), True)
    over_show_push = options.get(read_config_value(config, '推送配置', '关播推送开启(是/否)', "否"), False)
    sooplive_username = read_config_value(config, '账号密码', 'sooplive账号', '')
    sooplive_password = read_config_value(config, '账号密码', 'sooplive密码', '')
    flextv_username = read_config_value(config, '账号密码', 'flextv账号', '')
    flextv_password = read_config_value(config, '账号密码', 'flextv密码', '')
    popkontv_username = read_config_value(config, '账号密码', 'popkontv账号', '')
    popkontv_partner_code = read_config_value(config, '账号密码', 'partner_code', 'P-00001')
    popkontv_password = read_config_value(config, '账号密码', 'popkontv密码', '')
    twitcasting_account_type = read_config_value(config, '账号密码', 'twitcasting账号类型', 'normal')
    twitcasting_username = read_config_value(config, '账号密码', 'twitcasting账号', '')
    twitcasting_password = read_config_value(config, '账号密码', 'twitcasting密码', '')
    popkontv_access_token = read_config_value(config, 'Authorization', 'popkontv_token', '')
    webdav_enabled = not nas_archive and options.get(
        read_config_value(config, 'WebDAV', '启用WebDAV上传(是/否)', '否'), False,
    )
    webdav_server = read_config_value(config, 'WebDAV', 'WebDAV服务器地址', "")
    webdav_remote_dir = read_config_value(config, 'WebDAV', 'WebDAV远程目录', "")
    webdav_username = read_config_value(config, 'WebDAV', 'WebDAV用户名', "")
    webdav_password = read_config_value(config, 'WebDAV', 'WebDAV密码', "")
    webdav_timeout_str = read_config_value(config, 'WebDAV', 'WebDAV超时时间(秒)', 60)
    webdav_timeout = int(str(webdav_timeout_str).strip() or 60)
    webdav_keep_local = options.get(
        read_config_value(config, 'WebDAV', 'WebDAV上传完成后保留本地文件(是/否)', "是"), True
    )
    webdav_retry_str = read_config_value(config, 'WebDAV', 'WebDAV最大重试次数', 3)
    webdav_retry = int(str(webdav_retry_str).strip() or 3)
    webdav_ignore_ssl = options.get(
        read_config_value(config, 'WebDAV', 'WebDAV忽略证书验证(是/否)', "否"), False
    )
    webdav_uploader.update_settings({
        "enabled": webdav_enabled,
        "server": webdav_server,
        "remote_dir": webdav_remote_dir,
        "username": webdav_username,
        "password": webdav_password,
        "timeout": max(10, webdav_timeout),
        "keep_local": webdav_keep_local,
        "retry": max(1, webdav_retry),
        "verify_ssl": not webdav_ignore_ssl,
    })
    web_console_enabled = options.get(
        read_config_value(config, 'Web控制台', '启用Web控制台(是/否)', "是"), True
    )
    web_console_host = read_config_value(config, 'Web控制台', 'Web控制台监听地址', "0.0.0.0").strip() or "0.0.0.0"
    web_console_port_str = read_config_value(config, 'Web控制台', 'Web控制台端口', 8721)
    web_console_user = (
        os.environ.get('DASHBOARD_USERNAME')
        or read_config_value(config, 'Web控制台', 'Web控制台用户名', "admin")
    ).strip() or "admin"
    web_console_password = (
        os.environ.get('DASHBOARD_PASSWORD')
        or read_config_value(config, 'Web控制台', 'Web控制台密码', "")
    ).strip()
    try:
        web_console_port = int(str(web_console_port_str).strip() or 8721)
    except ValueError:
        web_console_port = 8721
    if web_console_enabled:
        if not dashboard_server:
            static_dir = Path(script_path) / "dashboard"
            static_dir.mkdir(parents=True, exist_ok=True)
            session_store_dir = nas_archive.state_dir if nas_archive is not None else Path(backup_dir)
            dashboard_auth = DashboardAuth(
                username=web_console_user,
                password=web_console_password,
                session_file=session_store_dir / "dashboard_sessions.json",
                logger=logger,
            )
            dashboard_state = DashboardState(
                config_path=config_file,
                url_config_path=url_config_file,
                encoding=text_encoding,
                url_file_lock=file_update_lock,
                recording_lock=recording_lock,
                recording_sessions_lock=recording_sessions_lock,
                recording_state=recording,
                recording_time=recording_time_list,
                recording_sessions=recording_sessions,
                monitoring_getter=lambda: monitoring,
                default_quality_getter=lambda: video_record_quality,
                logger=logger,
                download_dir=str(nas_archive.ready_dir) if nas_archive else record_root_dir,
                nas_archive=nas_archive,
                wx_recorder=wx_recorder,
                nas_settings=nas_settings,
                nas_apply_settings=apply_nas_settings if nas_settings else None,
                disk_guard=disk_guard,
                cookie_monitor=cookie_monitor,
                auth=dashboard_auth,
                log_dir=f'{script_path}/logs',
                thumb_cache_dir=str(session_store_dir / "thumbs"),
                room_health=room_health,
                on_check_now=lifecycle.request_check_now,
                test_push_fn=test_push_channels,
                on_urls_stopped=on_dashboard_urls_stopped,
                on_urls_resumed=on_dashboard_urls_resumed,
                live_webhook=live_webhook,
                poll_schedule_getter=lambda: get_poll_schedule().status(),
            )
            dashboard_server = DashboardServer(dashboard_state, web_console_host, web_console_port, static_dir)
            dashboard_server.start()
        elif not nas_archive:
            dashboard_server.state.download_dir = record_root_dir
    elif dashboard_server:
        dashboard_server.stop()
        dashboard_server = None
    dy_cookie = read_config_value(config, 'Cookie', '抖音cookie', '')
    ks_cookie = read_config_value(config, 'Cookie', '快手cookie', '')
    tiktok_cookie = read_config_value(config, 'Cookie', 'tiktok_cookie', '')
    hy_cookie = read_config_value(config, 'Cookie', '虎牙cookie', '')
    douyu_cookie = read_config_value(config, 'Cookie', '斗鱼cookie', '')
    yy_cookie = read_config_value(config, 'Cookie', 'yy_cookie', '')
    bili_cookie = read_config_value(config, 'Cookie', 'B站cookie', '')
    xhs_cookie = read_config_value(config, 'Cookie', '小红书cookie', '')
    bigo_cookie = read_config_value(config, 'Cookie', 'bigo_cookie', '')
    blued_cookie = read_config_value(config, 'Cookie', 'blued_cookie', '')
    sooplive_cookie = read_config_value(config, 'Cookie', 'sooplive_cookie', '')
    netease_cookie = read_config_value(config, 'Cookie', 'netease_cookie', '')
    qiandurebo_cookie = read_config_value(config, 'Cookie', '千度热播_cookie', '')
    pandatv_cookie = read_config_value(config, 'Cookie', 'pandatv_cookie', '')
    maoerfm_cookie = read_config_value(config, 'Cookie', '猫耳fm_cookie', '')
    winktv_cookie = read_config_value(config, 'Cookie', 'winktv_cookie', '')
    flextv_cookie = read_config_value(config, 'Cookie', 'flextv_cookie', '')
    look_cookie = read_config_value(config, 'Cookie', 'look_cookie', '')
    twitcasting_cookie = read_config_value(config, 'Cookie', 'twitcasting_cookie', '')
    baidu_cookie = read_config_value(config, 'Cookie', 'baidu_cookie', '')
    weibo_cookie = read_config_value(config, 'Cookie', 'weibo_cookie', '')
    kugou_cookie = read_config_value(config, 'Cookie', 'kugou_cookie', '')
    twitch_cookie = read_config_value(config, 'Cookie', 'twitch_cookie', '')
    liveme_cookie = read_config_value(config, 'Cookie', 'liveme_cookie', '')
    huajiao_cookie = read_config_value(config, 'Cookie', 'huajiao_cookie', '')
    liuxing_cookie = read_config_value(config, 'Cookie', 'liuxing_cookie', '')
    showroom_cookie = read_config_value(config, 'Cookie', 'showroom_cookie', '')
    acfun_cookie = read_config_value(config, 'Cookie', 'acfun_cookie', '')
    changliao_cookie = read_config_value(config, 'Cookie', 'changliao_cookie', '')
    yinbo_cookie = read_config_value(config, 'Cookie', 'yinbo_cookie', '')
    yingke_cookie = read_config_value(config, 'Cookie', 'yingke_cookie', '')
    zhihu_cookie = read_config_value(config, 'Cookie', 'zhihu_cookie', '')
    chzzk_cookie = read_config_value(config, 'Cookie', 'chzzk_cookie', '')
    haixiu_cookie = read_config_value(config, 'Cookie', 'haixiu_cookie', '')
    vvxqiu_cookie = read_config_value(config, 'Cookie', 'vvxqiu_cookie', '')
    yiqilive_cookie = read_config_value(config, 'Cookie', '17live_cookie', '')
    langlive_cookie = read_config_value(config, 'Cookie', 'langlive_cookie', '')
    pplive_cookie = read_config_value(config, 'Cookie', 'pplive_cookie', '')
    six_room_cookie = read_config_value(config, 'Cookie', '6room_cookie', '')
    lehaitv_cookie = read_config_value(config, 'Cookie', 'lehaitv_cookie', '')
    huamao_cookie = read_config_value(config, 'Cookie', 'huamao_cookie', '')
    shopee_cookie = read_config_value(config, 'Cookie', 'shopee_cookie', '')
    youtube_cookie = read_config_value(config, 'Cookie', 'youtube_cookie', '')
    taobao_cookie = read_config_value(config, 'Cookie', 'taobao_cookie', '')
    jd_cookie = read_config_value(config, 'Cookie', 'jd_cookie', '')
    faceit_cookie = read_config_value(config, 'Cookie', 'faceit_cookie', '')
    migu_cookie = read_config_value(config, 'Cookie', 'migu_cookie', '')
    lianjie_cookie = read_config_value(config, 'Cookie', 'lianjie_cookie', '')
    laixiu_cookie = read_config_value(config, 'Cookie', 'laixiu_cookie', '')
    picarto_cookie = read_config_value(config, 'Cookie', 'picarto_cookie', '')

    cookie_monitor.sync_cookies({
        '抖音直播': dy_cookie,
        '快手直播': ks_cookie,
        'TikTok直播': tiktok_cookie,
        '虎牙直播': hy_cookie,
        '斗鱼直播': douyu_cookie,
        'YY直播': yy_cookie,
        'B站直播': bili_cookie,
        '小红书直播': xhs_cookie,
        'SOOP': sooplive_cookie,
        'Twitch直播': twitch_cookie,
        'YouTube直播': youtube_cookie,
        '淘宝直播': taobao_cookie,
        '京东直播': jd_cookie,
    })
    if not cookie_monitor_started:
        cookie_monitor.start()
        cookie_monitor_started = True

    video_save_type_list = ("FLV", "MKV", "TS", "MP4", "MP3音频", "M4A音频", "MP3", "M4A")
    if video_save_type and video_save_type.upper() in video_save_type_list:
        video_save_type = video_save_type.upper()
    else:
        video_save_type = "TS"

    check_path = str(nas_archive.work_dir / 'native') if nas_archive else video_save_path or default_path
    if first_run:
        utils.check_disk_capacity(check_path, show=True)
    disk_guard.evaluate(check_path, disk_space_limit, mid_recording=False)

    # 按配置周期在后台执行自动保留清理（默认关闭，仅在显式启用且到达检查间隔时触发）
    if dashboard_server is not None:
        try:
            retention_policy = read_retention_policy(
                config_file,
                text_encoding,
                dashboard_server.state.config_file_lock,
            )
            now_mono_ret = time.monotonic()
            if (
                retention_policy.enabled
                and (retention_policy.max_days > 0 or retention_policy.max_gb > 0)
                and (now_mono_ret - last_retention_check_at) >= retention_policy.interval_minutes * 60
                and retention_running_lock.acquire(blocking=False)
            ):
                last_retention_check_at = now_mono_ret
                target_ret_dir = dashboard_server.state.download_dir

                def _run_retention_bg(d=target_ret_dir, p=retention_policy) -> None:
                    try:
                        execute_retention_cleanup(d, p, logger=logger)
                    except Exception as exc:
                        logger.warning(f"后台自动清理异常: {exc}")
                    finally:
                        retention_running_lock.release()

                threading.Thread(target=_run_retention_bg, name="retention_cleaner", daemon=True).start()
        except Exception as exc:
            logger.debug(f"读取自动清理策略失败: {exc}")


    def contains_url(string: str) -> bool:
        pattern = r"(https?://)?(www\.)?[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+(:\d+)?(/.*)?"
        return re.search(pattern, string) is not None


    try:
        url_comments, line_list, url_line_list = [[] for _ in range(3)]
        with file_update_lock:
            config_sync_revision = lifecycle.get_revision()
            with open(url_config_file, "r", encoding=text_encoding, errors='ignore') as file:
                raw_url_lines = file.readlines()
        for origin_line in raw_url_lines:
                if origin_line in line_list:
                    delete_line(url_config_file, origin_line)
                line_list.append(origin_line)
                line = origin_line.strip()
                if len(line) < 18:
                    continue

                line_spilt = line.split('主播: ')
                if len(line_spilt) > 2:
                    line = update_file(url_config_file, line, f'{line_spilt[0]}主播: {line_spilt[-1]}')

                is_comment_line = line.startswith("#")
                if is_comment_line:
                    line = line.lstrip('#')

                quality, url, name, ip_name = parse_room_line(line, default_quality=video_record_quality)
                if not url or '://' not in url or len(url.split('/')) < 3:
                    if not origin_line.startswith('#'):
                        color_obj.print_colored(f"\r{origin_line.strip()} 本行包含未知链接.此条跳过", color_obj.YELLOW)
                        update_file(url_config_file, old_str=origin_line, new_str=origin_line, start_str='#')
                    continue

                if url not in url_line_list:
                    url_line_list.append(url)
                else:
                    delete_line(url_config_file, origin_line)
                    continue

                url_host = url.split('/')[2]

                platform_host = [
                    'live.douyin.com',
                    'v.douyin.com',
                    'www.douyin.com',
                    'live.kuaishou.com',
                    'www.huya.com',
                    'www.douyu.com',
                    'www.yy.com',
                    'live.bilibili.com',
                    'www.redelight.cn',
                    'www.xiaohongshu.com',
                    'xhslink.com',
                    'www.bigo.tv',
                    'slink.bigovideo.tv',
                    'app.blued.cn',
                    'cc.163.com',
                    'qiandurebo.com',
                    'fm.missevan.com',
                    'look.163.com',
                    'twitcasting.tv',
                    'live.baidu.com',
                    'weibo.com',
                    'fanxing.kugou.com',
                    'fanxing2.kugou.com',
                    'mfanxing.kugou.com',
                    'www.huajiao.com',
                    'www.7u66.com',
                    'wap.7u66.com',
                    'live.acfun.cn',
                    'm.acfun.cn',
                    'live.tlclw.com',
                    'wap.tlclw.com',
                    'live.ybw1666.com',
                    'wap.ybw1666.com',
                    'www.inke.cn',
                    'www.zhihu.com',
                    'www.haixiutv.com',
                    "h5webcdnp.vvxqiu.com",
                    "17.live",
                    'www.lang.live',
                    "m.pp.weimipopo.com",
                    "v.6.cn",
                    "m.6.cn",
                    'www.lehaitv.com',
                    'h.catshow168.com',
                    'e.tb.cn',
                    'huodong.m.taobao.com',
                    '3.cn',
                    'eco.m.jd.com',
                    'www.miguvideo.com',
                    'm.miguvideo.com',
                    'show.lailianjie.com',
                    'www.imkktv.com',
                    'www.picarto.tv'
                ]
                overseas_platform_host = [
                    'www.tiktok.com',
                    'play.sooplive.co.kr',
                    'm.sooplive.co.kr',
                    'www.sooplive.com',
                    'm.sooplive.com',
                    'www.pandalive.co.kr',
                    'www.winktv.co.kr',
                    'www.flextv.co.kr',
                    'www.ttinglive.com',
                    'www.popkontv.com',
                    'www.twitch.tv',
                    'www.liveme.com',
                    'www.showroom-live.com',
                    'chzzk.naver.com',
                    'm.chzzk.naver.com',
                    'live.shopee.',
                    '.shp.ee',
                    'www.youtube.com',
                    'youtu.be',
                    'www.faceit.com'
                ]

                platform_host.extend(overseas_platform_host)
                clean_url_host_list = (
                    "live.douyin.com",
                    "live.bilibili.com",
                    "www.huajiao.com",
                    "www.zhihu.com",
                    "www.huya.com",
                    "chzzk.naver.com",
                    "www.liveme.com",
                    "www.haixiutv.com",
                    "v.6.cn",
                    "m.6.cn",
                    'www.lehaitv.com'
                )

                if 'live.shopee.' in url_host or '.shp.ee' in url_host:
                    url_host = 'live.shopee.' if 'live.shopee.' in url_host else '.shp.ee'

                if url_host in platform_host or any(ext in url for ext in (".flv", ".m3u8")):
                    if url_host in clean_url_host_list:
                        url = update_file(url_config_file, old_str=url, new_str=url.split('?')[0])

                    if 'xiaohongshu' in url:
                        host_id = re.search('&host_id=(.*?)(?=&|$)', url)
                        if host_id:
                            new_url = url.split('?')[0] + f'?host_id={host_id.group(1)}'
                            url = update_file(url_config_file, old_str=url, new_str=new_url)

                    url_comments = [i for i in url_comments if url not in i]
                    if is_comment_line:
                        url_comments.append(url)
                    else:
                        new_line = (quality, url, name, ip_name)
                        url_tuples_list.append(new_line)
                else:
                    if not origin_line.startswith('#'):
                        color_obj.print_colored(f"\r{origin_line.strip()} 本行包含未知链接.此条跳过", color_obj.YELLOW)
                        update_file(url_config_file, old_str=origin_line, new_str=origin_line, start_str='#')

        while len(need_update_line_list):
            a = need_update_line_list.pop()
            replace_words = a.split('|')
            if replace_words[0] != replace_words[1]:
                if replace_words[1].startswith("#"):
                    start_with = '#'
                    new_word = replace_words[1][1:]
                else:
                    start_with = None
                    new_word = replace_words[1]
                update_file(url_config_file, old_str=replace_words[0], new_str=new_word, start_str=start_with)

        text_no_repeat_url = list(set(url_tuples_list))
        with room_metadata_lock:
            fresh_meta: dict[str, dict[str, str]] = {}
            for item_q, item_u, item_a, item_ip in text_no_repeat_url:
                norm_u = normalize_url(item_u)
                if norm_u:
                    fresh_meta[norm_u] = {
                        "quality": item_q,
                        "anchor": item_a,
                        "ip": item_ip,
                    }
            room_metadata_by_url.clear()
            room_metadata_by_url.update(fresh_meta)
        lifecycle.sync_config_urls(
            active_urls=[item[1] for item in text_no_repeat_url],
            commented_urls=url_comments,
            expected_revision=config_sync_revision,
        )

        if len(text_no_repeat_url) > 0:
            for url_tuple in text_no_repeat_url:
                with running_list_lock:
                    monitoring = len(running_list)
                    already_running = url_tuple[1] in running_list

                if url_tuple[1] in not_record_list:
                    continue

                if not already_running:
                    print(f"\r{'新增' if not first_start else '传入'}地址: {url_tuple[1]}")
                    with running_list_lock:
                        running_list.append(url_tuple[1])
                        monitoring = len(running_list)
                        thread_index = monitoring
                    args = [url_tuple, thread_index]
                    create_var[f'thread_{thread_index}'] = threading.Thread(target=start_record, args=args)
                    create_var[f'thread_{thread_index}'].daemon = True
                    create_var[f'thread_{thread_index}'].start()
                    if shutdown_coordinator.wait_stop(local_delay_default):
                        break
        else:
            with running_list_lock:
                monitoring = len(running_list)
        url_tuples_list = []
        first_start = False

    except Exception as err:
        logger.error(f"错误信息: {err} 发生错误的行数: {err.__traceback__.tb_lineno}")

    if first_run:
        t = threading.Thread(target=display_info, args=(), daemon=True)
        t.start()
        t2 = threading.Thread(target=adjust_max_request, args=(), daemon=True)
        t2.start()
        first_run = False

    if shutdown_coordinator.wait_stop(3):
        perform_graceful_shutdown()
        sys.exit(0)
