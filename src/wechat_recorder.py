# -*- coding: utf-8 -*-
"""微信视频号直播监控（NAS 聚合模式）。

轮询上游 ``wx_channels_download`` 服务（v261106）的
``GET /api/channels/contact/feed/list``，按 ``@finder`` 用户名发现直播；
每场直播通过上游 Streamable HTTP MCP 端点 ``POST /mcp`` 调用
``download_wxchannels_live``（existing_action=skip）创建一个下载任务并回收
真实直播 ID 与任务 ID；任务完成后按 ``GET /api/v1/download_task/detail``
轮询，把已完成的可播放文件经同源 ``file_url`` 下载到归档工作目录，校验
大小后交给 :class:`~src.nas_archive.NasArchive` 发布。

房间与任务状态保存在归档根目录下独立的 SQLite 数据库，重启后先核对已
登记场次与上游任务再决定是否补发；单房间或单任务的失败不会阻塞其他房间。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

import requests

if TYPE_CHECKING:
    from src.nas_archive import NasArchive

__all__ = ["WechatRecorder", "build_wechat_live_url"]

PLATFORM = "wxchannels"
WECHAT_LIVE_URL_PREFIX = "https://channels.weixin.qq.com/"

# 上游下载任务状态（v261106 internal/database/model/download_task.go）。
TASK_STATUS_FINISHED = 5
TASK_STATUS_FAILED = 6
TASK_STATUS_CANCELLED = 7

# 房间状态，与面板 WX_ROOM_STATES 一一对应。
ROOM_PENDING = "pending"
ROOM_OFFLINE = "offline"
ROOM_ONLINE = "online"
ROOM_RECORDING = "recording"
ROOM_DOWNLOADING = "downloading"
ROOM_ARCHIVED = "archived"
ROOM_DISABLED = "disabled"
ROOM_DISCONNECTED = "disconnected"
ROOM_ERROR = "error"

# 场次（每场直播一个任务）状态。
JOB_PENDING = "pending"      # 已发现直播，尚未取得上游任务 ID
JOB_SUBMITTED = "submitted"  # 已取得上游任务 ID，等待完成
JOB_IMPORTING = "importing"  # 任务已完成，正在导入成品
JOB_PUBLISHED = "published"  # 成品已全部交给归档
JOB_FAILED = "failed"
JOB_ABANDONED = "abandoned"  # 直播已结束且从未取得任务 ID

ACTIVE_JOB_STATUSES = (JOB_PENDING, JOB_SUBMITTED, JOB_IMPORTING)

MIN_POLL_SECONDS = 5
MAX_POLL_SECONDS = 3600
ACTIVE_JOB_POLL_SECONDS = 10

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_NOT_INITIALIZED_CODE = -32002

DB_FILE_NAME = "wechat.db"

_JSON_TIMEOUT = 20
_MCP_TIMEOUT = 60
_DOWNLOAD_TIMEOUT = (10, 60)
_MAX_ERROR_TEXT = 500

_ROOM_DDL = """
CREATE TABLE IF NOT EXISTS wx_rooms (
    account    TEXT PRIMARY KEY,
    anchor     TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    status     TEXT NOT NULL DEFAULT 'pending',
    error      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wx_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account         TEXT NOT NULL,
    anchor          TEXT NOT NULL DEFAULT '',
    live_id         TEXT NOT NULL,
    task_id         INTEGER,
    status          TEXT NOT NULL,
    error           TEXT NOT NULL DEFAULT '',
    retries         INTEGER NOT NULL DEFAULT 0,
    retry_at        REAL NOT NULL DEFAULT 0,
    live_started_at INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (account, live_id)
);
CREATE TABLE IF NOT EXISTS wx_job_files (
    job_id     INTEGER NOT NULL,
    file_id    TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    published  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, file_id)
);
"""


class WechatApiError(RuntimeError):
    """上游 JSON API 或 MCP 调用失败（可重试的运行时错误）。"""

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean_error(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text[:_MAX_ERROR_TEXT]


def _safe_suffix(name: Any, file_type: str) -> str:
    suffix = Path(str(name or "")).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
        return suffix
    return ".mp4" if file_type == "video" else ".m4a"


def build_wechat_live_url(account: str) -> str:
    """将视频号账号规范化为结构化 Webhook 使用的稳定 liveUrl。"""
    normalized = WechatRecorder._normalize_account(account)
    return f"{WECHAT_LIVE_URL_PREFIX}{normalized}"


class WechatRecorder:
    """管理视频号房间并把完成的直播成品交给 NAS 归档。"""

    def __init__(
        self,
        archive: NasArchive,
        base_url: str,
        poll_seconds: int = 60,
        *,
        logger=None,
        live_webhook=None,
        alert_callback: Optional[Callable[[str, str], Any]] = None,
        alert_cooldown: float = 1800.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
        poll_schedule_getter: Optional[Callable[[], Any]] = None,
    ):
        if archive is None:
            raise ValueError("NAS 归档实例不能为空")
        raw_base = str(base_url or "").strip()
        parsed = urlsplit(raw_base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"微信下载器地址无效: {base_url!r}")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username is not None:
            raise ValueError("微信下载器地址必须是无凭据的 HTTP(S) 源站地址")

        self._archive = archive
        # base_url 是源站（origin），不带 /mcp 后缀。
        self._base_url = raw_base.rstrip("/")
        self._origin = f"{parsed.scheme}://{parsed.netloc}"
        self._base_netloc = parsed.netloc.lower()
        self._mcp_url = f"{self._base_url}/mcp"
        try:
            self._poll_seconds = int(poll_seconds)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"poll_seconds 必须是整数: {poll_seconds!r}") from exc
        self._poll_seconds = min(max(self._poll_seconds, MIN_POLL_SECONDS), MAX_POLL_SECONDS)
        self._logger = logger
        self._live_webhook = live_webhook
        self._alert_callback = alert_callback
        self._alert_cooldown = max(0.0, float(alert_cooldown))
        self._monotonic_fn = monotonic_fn
        self._poll_schedule_getter = poll_schedule_getter
        self._disconnect_alert_active = False
        self._disconnect_alert_at: Optional[float] = None
        self._error_alert_at: Dict[str, float] = {}

        self._root = Path(archive.root)
        self._work_dir = Path(archive.work_dir)
        self._db_path = self._root / DB_FILE_NAME

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._import_thread: Optional[threading.Thread] = None
        self._mcp_request_id = 0
        self._mcp_ready = False

        self._sessions = threading.local()

        self._root.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        with self._lock:
            self._db.executescript(_ROOM_DDL)
            self._db.commit()

    @property
    def _session(self) -> requests.Session:
        session = getattr(self._sessions, "http", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update({
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            })
            self._sessions.http = session
        return session

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        """启动后台监控线程（幂等）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="wechat-recorder", daemon=True)
            self._thread.start()
            self._import_thread = threading.Thread(target=self._run_imports, name="wechat-imports", daemon=True)
            self._import_thread.start()
            self._log_info("视频号监控已启动", account=None)

    def prepare_restart(self) -> None:
        with self._lock:
            if self._db.execute(
                "SELECT 1 FROM wx_jobs WHERE status IN (?, ?, ?) LIMIT 1", ACTIVE_JOB_STATUSES,
            ).fetchone():
                raise RuntimeError("视频号仍有录制或归档任务，请等任务结束后再应用设置。")
            self._stop_event.set()

    def stop(self) -> None:
        """停止后台监控线程（幂等，供测试与关停使用）。"""
        self._stop_event.set()
        for thread in (self._thread, self._import_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=10)

    def _current_schedule(self) -> Any:
        getter = self._poll_schedule_getter
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    def _has_active_jobs(self) -> bool:
        placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        with self._lock:
            row = self._db.execute(
                f"SELECT 1 FROM wx_jobs WHERE status IN ({placeholders}) LIMIT 1",
                ACTIVE_JOB_STATUSES,
            ).fetchone()
        return row is not None

    def _compute_next_wait_seconds(self) -> float:
        sched = self._current_schedule()
        if sched is None:
            return float(self._poll_seconds)
        has_active = self._has_active_jobs()
        if has_active:
            return float(min(self._poll_seconds, max(MIN_POLL_SECONDS, sched.peak_interval)))
        wait_sec, tier = sched.next_sleep_seconds(active=False)
        if tier == "quiet":
            # 每 30 秒检查一次配置热更新（若用户在面板关闭休眠可快速唤醒）
            return float(min(max(1.0, wait_sec), 30.0))
        return float(min(max(wait_sec, MIN_POLL_SECONDS), MAX_POLL_SECONDS))

    def _run(self) -> None:
        try:
            self._mcp_initialize(retry_on_failure=True)
        except Exception as exc:  # 初始化失败不致命，具体调用时再重试。
            self._log_warning(f"MCP 初始化失败: {exc}")
        while not self._stop_event.is_set():
            try:
                self._cycle()
            except Exception as exc:
                self._log_error(f"视频号监控循环异常: {exc}")
            self._stop_event.wait(self._compute_next_wait_seconds())

    def _run_imports(self) -> None:
        while not self._stop_event.is_set():
            row = None
            try:
                with self._lock:
                    row = self._db.execute(
                        "SELECT * FROM wx_jobs WHERE status = ? AND retry_at <= ? ORDER BY retry_at, id LIMIT 1",
                        (JOB_IMPORTING, time.time()),
                    ).fetchone()
                if row is not None:
                    self._import_job(dict(row))
                    continue
            except Exception as exc:
                self._log_error(f"视频号成品导入异常: {exc}")
                if row is not None:
                    self._retry_job(dict(row), _clean_error(exc))
            self._stop_event.wait(ACTIVE_JOB_POLL_SECONDS)


    # ------------------------------------------------------------------
    # 房间管理
    # ------------------------------------------------------------------

    def list_rooms(self) -> List[Dict[str, Any]]:
        """返回全部房间，键为 account/anchor/enabled/status/error。"""
        with self._lock:
            rows = self._db.execute("SELECT * FROM wx_rooms ORDER BY rowid").fetchall()
        return [
            {
                "account": str(row["account"]),
                "anchor": str(row["anchor"]),
                "enabled": bool(row["enabled"]),
                "status": str(row["status"]),
                "error": str(row["error"] or ""),
            }
            for row in rows
        ]

    def add_room(self, account: str, anchor: str) -> None:
        """登记一个视频号房间；账号为空或重复时抛出 ValueError。"""
        normalized = self._normalize_account(account)
        display_anchor = str(anchor or "").strip() or str(account or "").strip() or normalized
        now = _now()
        with self._lock:
            existing = self._db.execute(
                "SELECT 1 FROM wx_rooms WHERE account = ?", (normalized,)
            ).fetchone()
            if existing:
                raise ValueError(f"该视频号已在监控列表中: {normalized}")
            self._db.execute(
                "INSERT INTO wx_rooms (account, anchor, enabled, status, error, created_at, updated_at)"
                " VALUES (?, ?, 1, ?, '', ?, ?)",
                (normalized, display_anchor, ROOM_PENDING, now, now),
            )
            self._db.commit()

    def remove_room(self, account: str) -> None:
        """移除监控房间，已登记的录制任务仍可归档。"""
        normalized = self._normalize_account(account)
        with self._lock:
            existing = self._db.execute(
                "SELECT 1 FROM wx_rooms WHERE account = ?", (normalized,)
            ).fetchone()
            if not existing:
                raise KeyError(f"该视频号未在监控列表中: {normalized}")
            self._db.execute("DELETE FROM wx_rooms WHERE account = ?", (normalized,))
            self._db.commit()
        self._notify_live_ended(normalized)

    def set_enabled(self, account: str, enabled: bool) -> None:
        """启停房间监控；房间不存在时抛出 KeyError。"""
        normalized = self._normalize_account(account)
        now = _now()
        with self._lock:
            existing = self._db.execute(
                "SELECT 1 FROM wx_rooms WHERE account = ?", (normalized,)
            ).fetchone()
            if not existing:
                raise KeyError(f"该视频号未在监控列表中: {normalized}")
            status = ROOM_DISABLED if not enabled else ROOM_PENDING
            self._db.execute(
                "UPDATE wx_rooms SET enabled = ?, status = ?, error = '', updated_at = ?"
                " WHERE account = ?",
                (1 if enabled else 0, status, now, normalized),
            )
            self._db.commit()
        if not enabled:
            self._notify_live_ended(normalized)

    @staticmethod
    def _normalize_account(account: Any) -> str:
        if not isinstance(account, str):
            raise ValueError("视频号账号必须是字符串")
        cleaned = account.strip()
        if not cleaned:
            raise ValueError("视频号账号不能为空")
        if len(cleaned) > 200 or re.search(r"[\s/\\]", cleaned):
            raise ValueError(f"视频号账号包含非法字符: {cleaned!r}")
        # 与上游一致：用户名缺 @finder 后缀时自动补齐。
        if not cleaned.endswith("@finder"):
            cleaned = f"{cleaned}@finder"
        return cleaned

    # ------------------------------------------------------------------
    # 监控循环
    # ------------------------------------------------------------------

    def _cycle(self) -> None:
        with self._lock:
            rooms = [dict(row) for row in self._db.execute("SELECT * FROM wx_rooms ORDER BY rowid")]
            jobs = [
                dict(row)
                for row in self._db.execute(
                    "SELECT * FROM wx_jobs WHERE status = ? AND retry_at <= ? ORDER BY id",
                    (JOB_SUBMITTED, time.time()),
                )
            ]

        # 1. 先推进已登记任务（含重启恢复），失败只影响本任务。
        for job in jobs:
            if self._stop_event.is_set():
                return
            try:
                self._advance_submitted_job(job)
            except Exception as exc:
                self._log_error(f"推进视频号任务失败 {job.get('live_id')}: {exc}")
                self._retry_job(job, _clean_error(exc))

        # 2. 再轮询各房间直播状态（跳过已暂停房间；休眠时段跳过无活跃任务的房间）。
        sched = self._current_schedule()
        in_quiet = bool(sched is not None and sched.is_quiet())
        for room in rooms:
            if self._stop_event.is_set():
                return
            if not room["enabled"]:
                continue
            account = room["account"]
            if in_quiet and self._latest_active_job(account) is None:
                continue
            try:
                self._poll_room(account)
                self._notify_service_recovered()
            except WechatApiError as exc:
                err_text = _clean_error(exc)
                self._set_room(account, ROOM_DISCONNECTED, err_text)
                self._notify_service_disconnected(err_text)
            except Exception as exc:
                err_text = _clean_error(exc)
                self._log_error(f"轮询视频号房间失败 {account}: {exc}")
                self._set_room(account, ROOM_ERROR, err_text)
                anchor = self._room_anchor(account) or account
                self._notify_scoped_error(
                    f"poll:{account}",
                    f"视频号轮询异常: {anchor}",
                    f"视频号房间 {anchor}（{account}）轮询出现异常：{err_text}",
                )

    def _poll_room(self, account: str) -> None:
        live = self._fetch_live(account)
        if live is None:
            # 未开播：从未提交的任务作废；其余状态由在场任务推导。
            self._abandon_pending_jobs(account)
            self._notify_live_ended(account)
            status, error = self._status_without_live(account)
            self._set_room(account, status, error)
            return

        live_id = live["live_id"]
        anchor = self._room_anchor(account)
        self._notify_live_started(
            account,
            anchor=anchor,
            title=str(live.get("title") or "").strip(),
        )
        job = self._job(account, live_id)
        if job is None:
            with self._lock:
                if self._stop_event.is_set():
                    return
                self._db.execute(
                    "INSERT OR IGNORE INTO wx_jobs"
                    " (account, anchor, live_id, status, error, retries, live_started_at, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, '', 0, ?, ?, ?)",
                    (account, anchor, live_id, JOB_PENDING, live.get("started_at"), _now(), _now()),
                )
                self._db.commit()
            job = self._job(account, live_id)

        if job is None:  # 理论不可达（唯一约束冲突时上面 SELECT 会命中）。
            self._set_room(account, ROOM_ERROR, "无法登记直播任务")
            return

        if job["status"] == JOB_PENDING and job["retry_at"] <= time.time():
            self._submit_job(job, account)

        status, error = self._room_status_from_job(self._job(account, live_id))
        self._set_room(account, status, error)

    def _fetch_live(self, account: str) -> Optional[Dict[str, Any]]:
        """查询账号当前直播；返回 None 表示未开播，异常表示会话不可用。"""
        data = self._get_json("/api/channels/contact/feed/list", params={"username": account})
        if not isinstance(data, dict):
            raise WechatApiError("视频号响应缺少 data")
        err_code = data.get("errCode")
        if err_code not in (0, None):
            message = data.get("errMsg") or f"微信视频号返回错误码 {err_code}"
            raise WechatApiError(str(message))
        inner = data.get("data")
        if not isinstance(inner, dict):
            inner = {}
        objects = inner.get("liveObjects") or []
        for raw in objects:
            if not isinstance(raw, dict):
                continue
            contact = raw.get("contact") or {}
            object_user = str(raw.get("username") or contact.get("username") or "").strip()
            if object_user and object_user != account:
                continue
            live_info = raw.get("liveInfo") or {}
            live_id = str(live_info.get("liveId") or "").strip()
            if not live_id:
                continue
            started_at = live_info.get("startTime")
            try:
                started_at = int(started_at) if started_at is not None else None
            except (TypeError, ValueError):
                started_at = None
            object_desc = raw.get("objectDesc") if isinstance(raw.get("objectDesc"), dict) else {}
            title = str(
                live_info.get("title")
                or live_info.get("description")
                or raw.get("description")
                or object_desc.get("description")
                or ""
            ).strip()
            return {"live_id": live_id, "started_at": started_at, "title": title}
        return None


    def _advance_submitted_job(self, job: Dict[str, Any]) -> None:
        task_id = job["task_id"]
        if not task_id:
            # 有状态无任务 ID 的脏数据：交回待提交处理或作废。
            self._abandon_job(job["id"], "任务缺少上游 ID")
            return
        try:
            detail = self._task_detail(int(task_id))
        except WechatApiError as exc:
            self._handle_task_poll_failure(job, exc)
            return
        task_status = detail.get("status")
        if task_status == TASK_STATUS_FINISHED:
            self._update_job(job["id"], status=JOB_IMPORTING, error="", retries=0, retry_at=0)
        elif task_status in (TASK_STATUS_FAILED, TASK_STATUS_CANCELLED):
            message = detail.get("error") or f"下载任务以状态 {task_status} 结束"
            self._fail_job(job["id"], str(message))
        else:
            if job["retries"]:
                self._update_job(job["id"], retries=0, error="", retry_at=0)

    def _handle_task_poll_failure(self, job: Dict[str, Any], exc: WechatApiError) -> None:
        if exc.code == 404:
            self._fail_job(job["id"], _clean_error(exc))
        else:
            self._retry_job(job, _clean_error(exc))

    # ------------------------------------------------------------------
    # 任务提交（MCP）
    # ------------------------------------------------------------------

    def _submit_job(self, job: Dict[str, Any], account: str) -> None:
        if job["retries"]:
            try:
                task_id = self._find_existing_task(job["live_id"])
            except WechatApiError as exc:
                self._retry_job(job, _clean_error(exc))
                return
            if task_id is not None:
                self._update_job(job["id"], task_id=task_id, status=JOB_SUBMITTED, error="", retries=0, retry_at=0)
                return
        # Persist the attempt before calling upstream, including the crash window before its reply.
        self._update_job(job["id"], retries=int(job["retries"]) + 1)
        try:
            result = self._mcp_call_tool("download_wxchannels_live", {
                "account": account,
                "existing_action": "skip",
            })
        except WechatApiError as exc:
            self._handle_submit_failure(job, exc)
            return
        except Exception as exc:
            self._handle_submit_failure(job, WechatApiError(_clean_error(exc)))
            return

        task = result.get("task") or result.get("existing_task") or {}
        if not isinstance(task, dict):
            task = {}
        task_id = task.get("id")
        ids = result.get("ids")
        if not task_id and isinstance(ids, list) and ids:
            task_id = ids[0]
        try:
            task_id = int(task_id) if task_id is not None else None
        except (TypeError, ValueError):
            task_id = None
        if task_id is None or task_id <= 0:
            self._handle_submit_failure(job, WechatApiError("下载任务响应缺少任务 ID"))
            return

        # 以 MCP 返回的 live_id 为准（真实直播 ID）。
        source = result.get("source") or {}
        real_live_id = str(source.get("live_id") or "").strip()
        if real_live_id and real_live_id != job["live_id"]:
            self._reconcile_live_id(job, real_live_id, task_id)
            return

        self._update_job(job["id"], task_id=task_id, status=JOB_SUBMITTED, error="", retries=0, retry_at=0)

    def _reconcile_live_id(self, job: Dict[str, Any], real_live_id: str, task_id: int) -> None:
        account = job["account"]
        anchor = job["anchor"]
        with self._lock:
            existing = self._db.execute(
                "SELECT * FROM wx_jobs WHERE account = ? AND live_id = ?",
                (account, real_live_id),
            ).fetchone()
            now = _now()
            if existing is not None and existing["id"] != job["id"]:
                self._db.execute(
                    "UPDATE wx_jobs SET task_id = ?, status = ?, error = '', retries = 0, updated_at = ?"
                    " WHERE id = ?",
                    (task_id, JOB_SUBMITTED, now, existing["id"]),
                )
                self._db.execute(
                    "DELETE FROM wx_job_files WHERE job_id IN"
                    " (SELECT id FROM wx_jobs WHERE account = ? AND live_id = ? AND id != ?)",
                    (account, job["live_id"], existing["id"]),
                )
                self._db.execute(
                    "DELETE FROM wx_jobs WHERE account = ? AND live_id = ? AND id != ?",
                    (account, job["live_id"], existing["id"]),
                )
            else:
                self._db.execute(
                    "UPDATE wx_jobs SET live_id = ?, task_id = ?, status = ?, error = '',"
                    " retries = 0, updated_at = ? WHERE id = ?",
                    (real_live_id, task_id, JOB_SUBMITTED, now, job["id"]),
                )
            self._db.commit()
        self._log_info(
            f"视频号直播 ID 已按上游返回校正: {job['live_id']} -> {real_live_id}",
            extra={"account": account, "anchor": anchor},
        )

    def _handle_submit_failure(self, job: Dict[str, Any], exc: WechatApiError) -> None:
        self._retry_job(job, _clean_error(exc))

    # ------------------------------------------------------------------
    # 成品导入
    # ------------------------------------------------------------------

    def _import_job(self, job: Dict[str, Any]) -> None:
        task_id = job["task_id"]
        if not task_id:
            self._fail_job(job["id"], "任务缺少上游 ID")
            return
        try:
            detail = self._task_detail(int(task_id))
        except WechatApiError as exc:
            self._handle_task_poll_failure(job, exc)
            return

        files = detail.get("files") or []
        playable = [
            item for item in files
            if isinstance(item, dict)
            and item.get("status") == "finished"
            and item.get("file_type") in ("video", "audio")
            and item.get("file_url")
        ]
        if not playable:
            self._fail_job(job["id"], "任务完成但没有可导入的成品文件")
            return

        anchor = job["anchor"] or self._room_anchor(job["account"]) or job["account"]
        live_id = job["live_id"]
        task_created_at = detail.get("created_at")
        failures: List[str] = []
        for item in playable:
            if self._stop_event.is_set():
                return
            file_id = str(item.get("id") or "")
            if not re.fullmatch(r"[0-9]+", file_id):
                failures.append("文件 ID 无效")
                continue
            try:
                self._import_file(job, item, file_id, live_id, anchor, task_created_at=task_created_at)
            except WechatApiError as exc:
                failures.append(_clean_error(exc))
            except Exception as exc:
                failures.append(_clean_error(exc))

        if failures:
            self._retry_job(job, "; ".join(failures))
            return
        self._update_job(job["id"], status=JOB_PUBLISHED, error="", retries=0, retry_at=0)

    def _import_file(self, job: Dict[str, Any], item: Dict[str, Any], file_id: str,
                     live_id: str, anchor: str, *, task_created_at: Any) -> None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM wx_job_files WHERE job_id = ? AND file_id = ?",
                (job["id"], file_id),
            ).fetchone()
            if row is not None and row["published"]:
                return
            artifact_id = f"wx/live/{live_id}/{file_id}"
            if row is None:
                self._db.execute(
                    "INSERT OR IGNORE INTO wx_job_files (job_id, file_id, artifact_id, published)"
                    " VALUES (?, ?, ?, 0)",
                    (job["id"], file_id, artifact_id),
                )
                self._db.commit()
            else:
                artifact_id = str(row["artifact_id"])


        file_type = str(item.get("file_type") or "video")
        expected_size = int(item.get("size") or 0)
        url = self._resolve_origin_url(item.get("file_url"))
        if url is None:
            raise WechatApiError(f"文件 {file_id} 的下载地址不是同源 URL")

        temp_path = self._work_dir / "wxchannels" / (
            f"task-{job['task_id']}-file-{file_id}{_safe_suffix(item.get('name'), file_type)}"
        )
        temp_path.parent.mkdir(parents=True, exist_ok=True)
        needs_download = True
        if temp_path.exists():
            existing_size = temp_path.stat().st_size
            if not expected_size or existing_size == expected_size:
                needs_download = False
            else:
                temp_path.unlink()
        if needs_download:
            self._download_file(url, temp_path, expected_size)

        recorded_at = self._recorded_at(job.get("live_started_at"), task_created_at)
        self._archive.publish(
            temp_path, PLATFORM, anchor,
            artifact_id=artifact_id, recorded_at=recorded_at,
        )
        temp_path.unlink(missing_ok=True)  # Clean up a duplicate after crash recovery.
        with self._lock:
            self._db.execute(
                "UPDATE wx_job_files SET published = 1 WHERE job_id = ? AND file_id = ?",
                (job["id"], file_id),
            )
            self._db.commit()
        self._log_info(
            f"视频号成品已归档: {artifact_id}",
            extra={"account": job["account"], "anchor": anchor},
        )

    def _download_file(self, url: str, destination: Path, expected_size: int) -> None:
        temporary = destination.with_suffix(destination.suffix + ".part")
        try:
            with self._session.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT,
                                   allow_redirects=False) as response:
                if response.status_code != 200:
                    raise WechatApiError(
                        f"成品文件下载 HTTP {response.status_code}（不跟随重定向）")
                content_length = response.headers.get("Content-Length")
                written = 0
                with open(temporary, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            handle.write(chunk)
                            written += len(chunk)
        except WechatApiError:
            self._unlink_quietly(temporary)
            raise
        except requests.RequestException as exc:
            self._unlink_quietly(temporary)
            raise WechatApiError(f"成品文件下载失败: {exc}") from exc
        except OSError as exc:
            self._unlink_quietly(temporary)
            raise WechatApiError(f"成品文件写入失败: {exc}") from exc

        # 校验预期大小（文件记录或 Content-Length，可用即校验）。
        if expected_size and written != expected_size:
            self._unlink_quietly(temporary)
            raise WechatApiError(
                f"成品文件大小不符: 预期 {expected_size}，实际 {written}")
        if content_length:
            try:
                declared = int(content_length)
            except ValueError:
                declared = 0
            if declared and written != declared:
                self._unlink_quietly(temporary)
                raise WechatApiError(
                    f"成品文件大小与 Content-Length 不符: {declared} vs {written}")
        temporary.replace(destination)

    @staticmethod
    def _recorded_at(live_started_at: Any, task_created_at: Any) -> Optional[str]:
        timestamp = None
        for candidate in (live_started_at, task_created_at):
            if candidate is None:
                continue
            try:
                value = int(candidate)
            except (TypeError, ValueError):
                continue
            if value <= 0:
                continue
            # 上游 created_at 为毫秒，直播 startTime 为秒。
            timestamp = value / 1000 if value > 10**11 else float(value)
            break
        if timestamp is None:
            return None
        try:
            return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None

    # ------------------------------------------------------------------
    # 上游 HTTP 客户端
    # ------------------------------------------------------------------

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        url = urljoin(self._base_url + "/", path.lstrip("/"))
        try:
            response = self._session.get(
                url, params=params, timeout=_JSON_TIMEOUT, allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise WechatApiError(f"调用下载器服务失败: {exc}") from exc
        if response.status_code != 200:
            raise WechatApiError(
                f"下载器服务返回状态码 {response.status_code}", code=response.status_code)
        try:
            body = response.json()
        except ValueError as exc:
            raise WechatApiError("解析下载器响应失败") from exc
        if not isinstance(body, dict):
            raise WechatApiError("下载器响应格式异常")
        code = body.get("code")
        if code not in (0, None):
            message = body.get("msg") or f"下载器返回错误码 {code}"
            raise WechatApiError(str(message), code=code if isinstance(code, int) else None)
        data = body.get("data")
        return data if data is not None else {}

    def _task_detail(self, task_id: int) -> Dict[str, Any]:
        data = self._get_json("/api/v1/download_task/detail", params={"id": str(task_id)})
        if not isinstance(data, dict):
            raise WechatApiError("下载任务详情响应格式异常")
        return data

    def _resolve_origin_url(self, file_url: Any) -> Optional[str]:
        parsed = urlsplit(urljoin(self._origin + "/", str(file_url or "")))
        if (f"{parsed.scheme}://{parsed.netloc.lower()}" == self._origin.lower()
                and parsed.path == "/api/file" and not parsed.fragment):
            return parsed.geturl()
        return None

    # ------------------------------------------------------------------
    # MCP Streamable HTTP 客户端
    # ------------------------------------------------------------------

    def _next_request_id(self) -> int:
        with self._lock:
            self._mcp_request_id += 1
            return self._mcp_request_id

    def _mcp_initialize(self, *, retry_on_failure: bool = False) -> None:
        try:
            self._post_mcp({
                "jsonrpc": "2.0",
                "id": self._next_request_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "douyin-live-recorder", "version": "1"},
                },
            })
            self._mcp_ready = True
        except WechatApiError:
            if not retry_on_failure:
                raise
            self._mcp_ready = False

    def _mcp_call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if not self._mcp_ready:
            self._mcp_initialize()
        message = self._post_mcp({
            "jsonrpc": "2.0",
            "id": self._next_request_id(),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        rpc_error = message.get("error")
        if isinstance(rpc_error, dict):
            code = rpc_error.get("code")
            text = str(rpc_error.get("message") or "MCP 调用失败")
            if code == MCP_NOT_INITIALIZED_CODE:
                # 上游为无状态服务，重新握手后重试一次。
                self._mcp_ready = False
                self._mcp_initialize()
                message = self._post_mcp({
                    "jsonrpc": "2.0",
                    "id": self._next_request_id(),
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })
                rpc_error = message.get("error")
                if isinstance(rpc_error, dict):
                    raise WechatApiError(str(rpc_error.get("message") or text))
            else:
                raise WechatApiError(text)

        result = message.get("result")
        if not isinstance(result, dict):
            raise WechatApiError("MCP 响应缺少 result")
        if result.get("isError"):
            structured = result.get("structuredContent")
            text = ""
            if isinstance(structured, dict):
                text = str(structured.get("error") or "")
            if not text:
                content = result.get("content")
                if isinstance(content, list) and content and isinstance(content[0], dict):
                    text = str(content[0].get("text") or "")
            raise WechatApiError(text or "MCP 工具调用失败")

        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            raw_text = content[0].get("text")
            if isinstance(raw_text, str) and raw_text.strip():
                try:
                    parsed = json.loads(raw_text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    return parsed
        raise WechatApiError("MCP 响应缺少结构化内容")

    def _post_mcp(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            response = self._session.post(
                self._mcp_url, json=payload, timeout=_MCP_TIMEOUT, allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise WechatApiError(f"调用 MCP 服务失败: {exc}") from exc
        if response.status_code != 200:
            raise WechatApiError(f"MCP 服务返回状态码 {response.status_code}",
                                 code=response.status_code)
        return self._decode_mcp_response(response, payload.get("id"))

    def _decode_mcp_response(self, response: requests.Response,
                             request_id: Any) -> Dict[str, Any]:
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type == "text/event-stream":
            for line in response.iter_lines(decode_unicode=True):
                if not isinstance(line, str) or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    event = json.loads(data)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("id") == request_id:
                    return event
            raise WechatApiError("MCP 事件流中缺少对应响应")
        try:
            body = response.json()
        except ValueError as exc:
            raise WechatApiError("解析 MCP 响应失败") from exc
        if not isinstance(body, dict):
            raise WechatApiError("MCP 响应格式异常")
        return body

    # ------------------------------------------------------------------
    # 数据库辅助
    # ------------------------------------------------------------------

    def _job(self, account: str, live_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM wx_jobs WHERE account = ? AND live_id = ?",
                (account, live_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def _job_by_id(self, job_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM wx_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def _update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        columns = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [job_id]
        with self._lock:
            self._db.execute(f"UPDATE wx_jobs SET {columns} WHERE id = ?", values)
            self._db.commit()

    def _retry_job(self, job: Dict[str, Any], message: str) -> None:
        retries = int(job["retries"] or 0) + 1
        delay = min(10 * 2 ** min(retries - 1, 8), 1800)
        self._update_job(job["id"], retries=retries, error=message[:_MAX_ERROR_TEXT], retry_at=time.time() + delay)

    def _find_existing_task(self, live_id: str) -> Optional[int]:
        page = 1
        while True:
            data = self._get_json("/api/v1/download_task/list", {"page": page, "page_size": 100})
            tasks = data.get("list") if isinstance(data, dict) else None
            if not isinstance(tasks, list):
                raise WechatApiError("下载任务清单响应格式异常")
            for task in tasks:
                if (isinstance(task, dict) and task.get("content_id") == f"{PLATFORM}:{live_id}"
                        and isinstance(task.get("id"), int) and task["id"] > 0):
                    return task["id"]
            if not tasks or page * int(data.get("page_size") or 100) >= int(data.get("total") or 0):
                return None
            page += 1

    def _fail_job(self, job_id: int, message: str) -> None:
        clean_msg = message[:_MAX_ERROR_TEXT]
        self._update_job(job_id, status=JOB_FAILED, error=clean_msg)
        job = self._job_by_id(job_id)
        if job is not None:
            anchor = str(job.get("anchor") or job.get("account") or job_id)
            live_id = str(job.get("live_id") or "")
            self._notify_scoped_error(
                f"job:{job_id}",
                f"视频号录播任务失败: {anchor}",
                f"视频号 {anchor}（live_id={live_id}）录播/导入任务失败：{clean_msg}",
            )

    def _abandon_job(self, job_id: int, message: str) -> None:
        self._update_job(job_id, status=JOB_ABANDONED, error=message[:_MAX_ERROR_TEXT])

    def _abandon_pending_jobs(self, account: str) -> None:
        """直播已结束：从未取得任务 ID 的登记作废，等待下一场直播。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM wx_jobs WHERE account = ? AND status = ? AND retry_at <= ?",
                (account, JOB_PENDING, time.time()),
            ).fetchall()
        for row in rows:
            if row["retries"]:
                try:
                    task_id = self._find_existing_task(row["live_id"])
                except WechatApiError as exc:
                    self._retry_job(dict(row), _clean_error(exc))
                    continue
                if task_id is not None:
                    self._update_job(row["id"], task_id=task_id, status=JOB_SUBMITTED, error="", retries=0, retry_at=0)
                    continue
            self._abandon_job(row["id"], "直播已结束，任务未提交")
            self._log_info(
                f"视频号直播已结束，作废未提交任务: {row['live_id']}",
                extra={"account": account},
            )

    def _latest_active_job(self, account: str) -> Optional[Dict[str, Any]]:
        placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        with self._lock:
            row = self._db.execute(
                f"SELECT * FROM wx_jobs WHERE account = ? AND status IN ({placeholders})"
                " ORDER BY id DESC LIMIT 1",
                (account, *ACTIVE_JOB_STATUSES),
            ).fetchone()
        return dict(row) if row is not None else None

    def _room_anchor(self, account: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT anchor FROM wx_rooms WHERE account = ?", (account,)
            ).fetchone()
        return str(row["anchor"]) if row is not None else ""

    def _set_room(self, account: str, status: str, error: str = "") -> None:
        with self._lock:
            self._db.execute(
                "UPDATE wx_rooms SET status = ?, error = ?, updated_at = ? WHERE account = ?",
                (status, error[:_MAX_ERROR_TEXT], _now(), account),
            )
            self._db.commit()

    def _room_status_from_job(self, job: Optional[Dict[str, Any]]) -> tuple:
        if job is None:
            return ROOM_OFFLINE, ""
        status = job["status"]
        error = str(job["error"] or "")
        if status == JOB_PUBLISHED:
            return ROOM_ARCHIVED, ""
        if status == JOB_IMPORTING:
            return ROOM_DOWNLOADING, error
        if status == JOB_SUBMITTED:
            return ROOM_RECORDING, error
        if status == JOB_PENDING:
            return ROOM_ONLINE, error
        if status == JOB_FAILED:
            return ROOM_ERROR, error
        return ROOM_OFFLINE, error

    def _status_without_live(self, account: str) -> tuple:
        job = self._latest_active_job(account)
        if job is None:
            return ROOM_OFFLINE, ""
        status, error = self._room_status_from_job(job)
        if status == ROOM_ONLINE:
            # 没有在播直播却仍有待提交登记：下一轮作废逻辑会清理。
            return ROOM_OFFLINE, error
        return status, error

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def set_alert_callback(self, callback: Optional[Callable[[str, str], Any]]) -> None:
        with self._lock:
            self._alert_callback = callback

    def _emit_alert(self, title: str, content: str) -> None:
        with self._lock:
            cb = self._alert_callback
        if cb is None:
            return
        try:
            cb(title, content)
        except Exception as exc:
            self._log_warning(f"视频号告警回调执行失败: {exc}")

    def _notify_service_disconnected(self, reason: str) -> None:
        should_alert = False
        with self._lock:
            now_mono = self._monotonic_fn()
            self._disconnect_alert_active = True
            if self._disconnect_alert_at is None or (now_mono - self._disconnect_alert_at) >= self._alert_cooldown:
                self._disconnect_alert_at = now_mono
                should_alert = True
        if should_alert:
            self._emit_alert(
                "微信视频号连接异常",
                (
                    f"视频号监控检测到微信会话断开或下载器网络异常：{reason}\n"
                    f"请检查远程桌面中的微信登录状态与视频号页面是否保持打开。"
                ),
            )

    def _notify_service_recovered(self) -> None:
        recovered = False
        with self._lock:
            if self._disconnect_alert_active:
                self._disconnect_alert_active = False
                self._disconnect_alert_at = None
                recovered = True
        if recovered:
            self._emit_alert(
                "微信视频号连接已恢复",
                "视频号下载器与微信会话已恢复正常轮询。",
            )

    def _notify_scoped_error(self, key: str, title: str, content: str) -> None:
        should_alert = False
        with self._lock:
            now_mono = self._monotonic_fn()
            last_sent = self._error_alert_at.get(key)
            if last_sent is None or (now_mono - last_sent) >= self._alert_cooldown:
                self._error_alert_at[key] = now_mono
                should_alert = True
        if should_alert:
            self._emit_alert(title, content)

    def _notify_live_started(self, account: str, *, anchor: str = "", title: str = "") -> None:
        if self._live_webhook is None:
            return
        try:
            self._live_webhook.on_live_started(
                build_wechat_live_url(account),
                platform=PLATFORM,
                anchor_name=anchor,
                title=title,
            )
        except Exception as exc:
            self._log_warning(f"视频号开播 Webhook 触发失败 ({account}): {exc}")

    def _notify_live_ended(self, account: str) -> None:
        if self._live_webhook is None:
            return
        try:
            self._live_webhook.on_live_ended(build_wechat_live_url(account))
        except Exception as exc:
            self._log_warning(f"视频号关播 Webhook 触发失败 ({account}): {exc}")

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------

    def _log_info(self, message: str, *, account: Any = None, extra: Any = None) -> None:
        if self._logger is not None:
            self._logger.info(message)
        _ = (account, extra)

    def _log_warning(self, message: str) -> None:
        if self._logger is not None:
            self._logger.warning(message)

    def _log_error(self, message: str) -> None:
        if self._logger is not None:
            self._logger.error(message)
