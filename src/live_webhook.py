# -*- coding: utf-8 -*-
"""开播 / 关播结构化 Webhook 推送客户端与会话关联状态管理。

通过环境变量配置（建议写入被 .gitignore 忽略的 .env 或 config/.env）：
- ``LIVE_WEBHOOK_URL``: 接收 POST JSON 的 Webhook 地址，留空则不启用
- ``LIVE_WEBHOOK_SECRET``: Bearer 鉴权密钥（以 ``Authorization: Bearer <secret>`` 发送）
- ``LIVE_WEBHOOK_TIMEOUT_SECONDS``: 单次 HTTP 请求超时秒数（默认 10）
- ``LIVE_WEBHOOK_MAX_RETRIES``: 网络/5xx/429 错误最大重试次数（默认 3）
- ``LIVE_WEBHOOK_RECORDING_BASE_URL``: 可选的录屏公网访问基址，配置后在关播事件中拼装 ``recordingUrl``
"""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

from .lifecycle import atomic_write_lines, normalize_url
from .webdav_client import expand_output_files, get_relative_record_path

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_PLATFORM_SLUG_MAP = {
    "抖音直播": "douyin",
    "抖音": "douyin",
    "douyin": "douyin",
    "快手直播": "kuaishou",
    "快手": "kuaishou",
    "kuaishou": "kuaishou",
    "小红书直播": "xiaohongshu",
    "小红书": "xiaohongshu",
    "xiaohongshu": "xiaohongshu",
    "xhs": "xiaohongshu",
    "视频号": "wechat",
    "微信视频号": "wechat",
    "wxchannels": "wechat",
    "wechat": "wechat",
    "b站直播": "bilibili",
    "b站": "bilibili",
    "bilibili": "bilibili",
    "虎牙直播": "huya",
    "虎牙": "huya",
    "huya": "huya",
    "斗鱼直播": "douyu",
    "斗鱼": "douyu",
    "douyu": "douyu",
    "yy直播": "yy",
    "yy": "yy",
    "tiktok直播": "tiktok",
    "tiktok": "tiktok",
    "youtube直播": "youtube",
    "youtube": "youtube",
    "twitch直播": "twitch",
    "twitchtv": "twitch",
    "twitch": "twitch",
    "微博直播": "weibo",
    "微博": "weibo",
    "weibo": "weibo",
    "淘宝直播": "taobao",
    "淘宝": "taobao",
    "京东直播": "jd",
    "京东": "jd",
    "soop": "soop",
}

_DOMAIN_SLUG_RULES = (
    ("douyin.com", "douyin"),
    ("kuaishou.com", "kuaishou"),
    ("xiaohongshu.com", "xiaohongshu"),
    ("xhslink.com", "xiaohongshu"),
    ("channels.weixin.qq.com", "wechat"),
    ("bilibili.com", "bilibili"),
    ("huya.com", "huya"),
    ("douyu.com", "douyu"),
    ("tiktok.com", "tiktok"),
    ("youtube.com", "youtube"),
    ("youtu.be", "youtube"),
    ("twitch.tv", "twitch"),
    ("yy.com", "yy"),
    ("weibo.com", "weibo"),
    ("sooplive.", "soop"),
    ("taobao.com", "taobao"),
    ("jd.com", "jd"),
)

_GENERIC_PATH_SEGMENTS = frozenset({
    "u",
    "user",
    "users",
    "profile",
    "live",
    "room",
    "rooms",
    "webcast",
    "reflow",
    "share",
    "channel",
    "watch",
})

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_RETRYABLE_HTTP_CODES = frozenset({408, 429})


def _parse_int_env(name: str, default: int, *, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def _resolve_platform_slug(live_url: str, platform: str = "") -> str:
    cleaned_platform = (platform or "").strip()
    if cleaned_platform:
        mapped = _PLATFORM_SLUG_MAP.get(cleaned_platform) or _PLATFORM_SLUG_MAP.get(cleaned_platform.lower())
        if mapped:
            return mapped

    parsed = urllib.parse.urlparse((live_url or "").strip())
    host = (parsed.hostname or "").lower()
    for needle, slug in _DOMAIN_SLUG_RULES:
        if needle in host:
            return slug

    if host:
        parts = [p for p in host.split(".") if p and p not in ("www", "live", "m", "v")]
        if parts:
            slug = _SAFE_SLUG_RE.sub("", parts[0]).strip("._-")
            if slug:
                return slug.lower()[:24]
    return "live"


def _extract_room_slug(live_url: str) -> str:
    cleaned = (live_url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    segments = [urllib.parse.unquote(seg).strip() for seg in parsed.path.split("/") if seg.strip()]

    candidate = ""
    for seg in reversed(segments):
        if seg.lower() not in _GENERIC_PATH_SEGMENTS:
            candidate = seg
            break
    if not candidate and segments:
        candidate = segments[-1]
    if not candidate and parsed.query:
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("room_id", "roomId", "id", "rid", "sec_user_id", "v"):
            vals = qs.get(key)
            if vals and vals[0].strip():
                candidate = vals[0].strip()
                break

    sanitized = _SAFE_SLUG_RE.sub("-", candidate).strip("._-")
    if sanitized:
        return sanitized[:48]

    digest = hashlib.sha1((normalize_url(cleaned) or cleaned).encode("utf-8")).hexdigest()[:10]
    return digest


def build_external_session_id(
    live_url: str,
    platform: str = "",
    started_at: Optional[datetime.datetime] = None,
) -> str:
    """生成可读且全局唯一的外部场次 ID，例如 ``douyin-011011CZ-20261216200005``。"""
    ts = (started_at or datetime.datetime.now()).strftime("%Y%m%d%H%M%S")
    platform_slug = _resolve_platform_slug(live_url, platform)
    room_slug = _extract_room_slug(live_url)
    return f"{platform_slug}-{room_slug}-{ts}"


def build_recording_url(relative_path: str, base_url: str) -> str:
    """按可选公网基址拼接录屏访问链接；未配置或非法基址时返回空字符串。"""
    base = (base_url or "").strip()
    rel = (relative_path or "").replace("\\", "/").strip("/")
    if not base or not rel:
        return ""
    if not (base.startswith("http://") or base.startswith("https://")):
        return ""

    parts = [seg for seg in rel.split("/") if seg and seg not in (".", "..")]
    if not parts:
        return ""
    normalized_rel = "/".join(parts)

    if "{path}" in base:
        return base.replace("{path}", urllib.parse.quote(normalized_rel, safe="/"))
    if "?" in base and base.endswith("="):
        return f"{base}{urllib.parse.quote(normalized_rel, safe='')}"
    encoded_path = "/".join(urllib.parse.quote(seg, safe="") for seg in parts)
    return f"{base.rstrip('/')}/{encoded_path}"


def _is_valid_http_url(value: str) -> bool:
    cleaned = (value or "").strip()
    if not cleaned:
        return False
    parsed = urllib.parse.urlparse(cleaned)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _canonical_room_key(url: str) -> str:
    norm = normalize_url(url)
    if not norm:
        return ""
    parsed = urllib.parse.urlparse(norm)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{netloc}{path}{query}"


@dataclass
class ActiveWebhookSession:
    live_url: str
    external_session_id: str
    platform: str = ""
    anchor_name: str = ""
    title: str = ""
    started_at: str = ""
    recording_paths: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "live_url": self.live_url,
            "external_session_id": self.external_session_id,
            "platform": self.platform,
            "anchor_name": self.anchor_name,
            "title": self.title,
            "started_at": self.started_at,
            "recording_paths": list(self.recording_paths),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["ActiveWebhookSession"]:
        if not isinstance(data, dict):
            return None
        live_url = str(data.get("live_url") or "").strip()
        session_id = str(data.get("external_session_id") or "").strip()
        if not live_url or not session_id:
            return None
        raw_paths = data.get("recording_paths")
        paths = [str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip()] if isinstance(raw_paths, list) else []
        return cls(
            live_url=live_url,
            external_session_id=session_id,
            platform=str(data.get("platform") or "").strip(),
            anchor_name=str(data.get("anchor_name") or "").strip(),
            title=str(data.get("title") or "").strip(),
            started_at=str(data.get("started_at") or "").strip(),
            recording_paths=paths[-20:],
        )


class LiveSessionWebhookManager:
    """线程安全的开播/关播 Webhook 推送管理器（FIFO 保序、支持重试与重启续接）。"""

    _STOP_SENTINEL = object()

    def __init__(
        self,
        *,
        url: str = "",
        secret: str = "",
        timeout_seconds: int = 10,
        max_retries: int = 3,
        recording_base_url: str = "",
        state_file: Optional[Path | str] = None,
        logger: Any = None,
        opener: Any = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime.datetime] = datetime.datetime.now,
        alert_callback: Optional[Callable[[str, str], Any]] = None,
        alert_cooldown: float = 900.0,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = (url or "").strip()
        self.secret = (secret or "").strip()
        self.timeout_seconds = max(3, min(60, int(timeout_seconds or 10)))
        self.max_retries = max(1, min(5, int(max_retries or 3)))
        self.recording_base_url = (recording_base_url or "").strip()
        self.state_file = Path(state_file) if state_file else None
        self._logger = logger
        self._opener = opener if opener is not None else _NO_PROXY_OPENER
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn
        self._alert_callback = alert_callback
        self._alert_cooldown = max(0.0, float(alert_cooldown))
        self._monotonic_fn = monotonic_fn
        self._alert_active = False
        self._last_alert_at: Optional[float] = None

        self._lock = threading.Lock()
        self._sessions: Dict[str, ActiveWebhookSession] = {}
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._stopped = False

        self._delivered_count = 0
        self._failed_count = 0
        self._last_event: Optional[Dict[str, Any]] = None
        self._last_error: str = ""

        if self.enabled and not self.secret and self._logger is not None:
            self._logger.warning("LIVE_WEBHOOK_URL 已配置但 LIVE_WEBHOOK_SECRET 为空，将不携带 Authorization 请求头")

        self._load_state()
        if self.enabled:
            self._ensure_worker_started()

    @classmethod
    def from_env(
        cls,
        *,
        state_file: Optional[Path | str] = None,
        logger: Any = None,
        opener: Any = None,
    ) -> "LiveSessionWebhookManager":
        return cls(
            url=os.environ.get("LIVE_WEBHOOK_URL", ""),
            secret=os.environ.get("LIVE_WEBHOOK_SECRET", ""),
            timeout_seconds=_parse_int_env("LIVE_WEBHOOK_TIMEOUT_SECONDS", 10, low=3, high=60),
            max_retries=_parse_int_env("LIVE_WEBHOOK_MAX_RETRIES", 3, low=1, high=5),
            recording_base_url=os.environ.get("LIVE_WEBHOOK_RECORDING_BASE_URL", ""),
            state_file=state_file,
            logger=logger,
            opener=opener,
        )

    @property
    def enabled(self) -> bool:
        return _is_valid_http_url(self.url)

    def configure_state_file(self, state_file: Optional[Path | str]) -> None:
        """切换或延迟绑定会话状态持久化文件路径并加载已有活跃会话。"""
        with self._lock:
            self.state_file = Path(state_file) if state_file else None
        self._load_state()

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
            if self._logger is not None:
                self._logger.warning(f"LiveWebhook 告警回调执行失败: {exc}")

    def _target_host(self) -> str:
        if not self.url:
            return ""
        parsed = urllib.parse.urlparse(self.url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    def _load_state(self) -> None:
        if not self.state_file or not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if self._logger is not None:
                self._logger.warning(f"读取 Webhook 会话状态文件失败，将忽略旧状态: {exc}")
            return
        if not isinstance(raw, dict):
            return
        loaded: Dict[str, ActiveWebhookSession] = {}
        for key, item in raw.items():
            session = ActiveWebhookSession.from_dict(item)
            if session is not None:
                norm_key = _canonical_room_key(key) or _canonical_room_key(session.live_url)
                if norm_key:
                    loaded[norm_key] = session
        with self._lock:
            for k, v in loaded.items():
                self._sessions.setdefault(k, v)

    def _persist_state_locked(self) -> None:
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(
                {k: v.to_dict() for k, v in self._sessions.items()},
                ensure_ascii=False,
                indent=2,
            )
            atomic_write_lines(str(self.state_file), [serialized + "\n"], "utf-8")
        except OSError as exc:
            if self._logger is not None:
                self._logger.warning(f"持久化 Webhook 会话状态失败: {exc}")

    def _ensure_worker_started(self) -> None:
        with self._lock:
            if self._stopped or (self._worker is not None and self._worker.is_alive()):
                return
            worker = threading.Thread(
                target=self._worker_loop,
                name="live_session_webhook",
                daemon=True,
            )
            worker.start()
            self._worker = worker

    def on_live_started(
        self,
        live_url: str,
        *,
        platform: str = "",
        anchor_name: str = "",
        title: str = "",
    ) -> Optional[str]:
        """主播开播时触发；同一场直播（含断流重连/重启恢复）仅发送一次 started。"""
        if not self.enabled:
            return None

        clean_url = (live_url or "").strip()
        room_key = _canonical_room_key(clean_url)
        if not room_key:
            return None

        clean_title = (title or "").strip()
        clean_anchor = (anchor_name or "").strip()
        effective_title = clean_title or clean_anchor

        with self._lock:
            existing = self._sessions.get(room_key)
            if existing is not None:
                changed = False
                if clean_title and not existing.title:
                    existing.title = clean_title
                    changed = True
                if clean_anchor and not existing.anchor_name:
                    existing.anchor_name = clean_anchor
                    changed = True
                if changed:
                    self._persist_state_locked()
                return existing.external_session_id

            now_dt = self._now_fn()
            session_id = build_external_session_id(clean_url, platform=platform, started_at=now_dt)
            session = ActiveWebhookSession(
                live_url=clean_url,
                external_session_id=session_id,
                platform=(platform or "").strip(),
                anchor_name=clean_anchor,
                title=effective_title,
                started_at=now_dt.isoformat(timespec="seconds"),
            )
            self._sessions[room_key] = session
            self._persist_state_locked()

        payload: Dict[str, Any] = {
            "event": "started",
            "liveUrl": clean_url,
            "externalSessionId": session_id,
        }
        if effective_title:
            payload["title"] = effective_title

        self._ensure_worker_started()
        self._queue.put(payload)
        return session_id

    def record_output_file(
        self,
        live_url: str,
        file_path: str,
        *,
        base_dir: str = "",
    ) -> None:
        """登记当前活跃场次产出的录屏相对路径，供关播时拼装可选 recordingUrl。"""
        if not live_url or not file_path:
            return
        room_key = _canonical_room_key(live_url)
        if not room_key:
            return

        candidates = expand_output_files(file_path)
        if not candidates:
            candidates = [os.path.normpath(os.path.expanduser(file_path))]

        rel_paths: List[str] = []
        for candidate in candidates:
            if "%" in candidate:
                continue
            rel = (
                get_relative_record_path(candidate, base_dir)
                if base_dir
                else os.path.basename(candidate)
            )
            rel = rel.replace("\\", "/").strip("/")
            if rel:
                rel_paths.append(rel)

        if not rel_paths:
            return

        with self._lock:
            session = self._sessions.get(room_key)
            if session is None:
                return
            changed = False
            for rel in rel_paths:
                if rel not in session.recording_paths:
                    session.recording_paths.append(rel)
                    changed = True
            if len(session.recording_paths) > 20:
                session.recording_paths = session.recording_paths[-20:]
                changed = True
            if changed:
                self._persist_state_locked()

    def on_live_ended(
        self,
        live_url: str,
        *,
        recording_url: str = "",
    ) -> Optional[str]:
        """主播关播（或被显式停止监控）时触发，复用同场 externalSessionId 发送 ended。"""
        if not self.enabled:
            return None

        clean_url = (live_url or "").strip()
        room_key = _canonical_room_key(clean_url)
        if not room_key:
            return None

        with self._lock:
            session = self._sessions.pop(room_key, None)
            if session is None:
                return None
            self._persist_state_locked()

        resolved_recording_url = ""
        explicit_url = (recording_url or "").strip()
        if _is_valid_http_url(explicit_url):
            resolved_recording_url = explicit_url
        elif self.recording_base_url and session.recording_paths:
            resolved_recording_url = build_recording_url(
                session.recording_paths[-1],
                self.recording_base_url,
            )

        payload: Dict[str, Any] = {
            "event": "ended",
            "liveUrl": session.live_url,
            "externalSessionId": session.external_session_id,
        }
        if resolved_recording_url:
            payload["recordingUrl"] = resolved_recording_url

        self._ensure_worker_started()
        self._queue.put(payload)
        return session.external_session_id

    def get_active_session_id(self, live_url: str) -> Optional[str]:
        room_key = _canonical_room_key(live_url)
        if not room_key:
            return None
        with self._lock:
            session = self._sessions.get(room_key)
            return session.external_session_id if session is not None else None

    def flush(self, timeout: float = 5.0) -> bool:
        """等待当前队列中的 Webhook 事件投递完成（主要用于测试与优雅关停）。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        return self._queue.unfinished_tasks == 0

    def stop(self, timeout: float = 5.0) -> None:
        """优雅关闭后台投递线程，尽量投递完队列中已有事件；不清空持久化中的活跃场次。"""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            worker = self._worker
        if worker is not None and worker.is_alive():
            self._queue.put(self._STOP_SENTINEL)
            worker.join(timeout=max(0.1, timeout))

    def status(self) -> Dict[str, Any]:
        """返回不含任何密钥的脱敏运行状态。"""
        with self._lock:
            return {
                "enabled": self.enabled,
                "target": self._target_host() if self.enabled else "",
                "secret_configured": bool(self.secret),
                "recording_base_configured": _is_valid_http_url(self.recording_base_url),
                "active_sessions": len(self._sessions),
                "delivered_count": self._delivered_count,
                "failed_count": self._failed_count,
                "last_event": dict(self._last_event) if self._last_event else None,
                "last_error": self._last_error,
            }

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is self._STOP_SENTINEL:
                    return
                if isinstance(item, dict):
                    self._deliver(item)
            except Exception as exc:  # pragma: no cover - defensive guard
                if self._logger is not None:
                    self._logger.error(f"LiveWebhook 后台线程异常: {exc}")
            finally:
                self._queue.task_done()

    def _deliver(self, payload: Dict[str, Any]) -> bool:
        event_name = str(payload.get("event") or "")
        live_url = str(payload.get("liveUrl") or "")
        session_id = str(payload.get("externalSessionId") or "")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        req_headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "DouyinLiveRecorder-Webhook/1.0",
        }
        if self.secret:
            req_headers["Authorization"] = f"Bearer {self.secret}"

        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                req = urllib.request.Request(
                    self.url,
                    data=body,
                    headers=req_headers,
                    method="POST",
                )
                with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                    status_code = getattr(resp, "status", None) or resp.getcode() or 200
                    resp_text = resp.read().decode("utf-8", errors="replace").strip()

                if 200 <= int(status_code) < 300:
                    recovered = False
                    with self._lock:
                        self._delivered_count += 1
                        self._last_error = ""
                        self._last_event = {
                            "event": event_name,
                            "liveUrl": live_url,
                            "externalSessionId": session_id,
                            "status": int(status_code),
                            "at": self._now_fn().isoformat(timespec="seconds"),
                        }
                        if self._alert_active:
                            self._alert_active = False
                            self._last_alert_at = None
                            recovered = True
                    if self._logger is not None:
                        self._logger.info(
                            f"LiveWebhook 推送成功: event={event_name} session={session_id} "
                            f"liveUrl={live_url} status={status_code}"
                        )
                    if recovered:
                        self._emit_alert(
                            "Webhook 推送已恢复",
                            (
                                f"远端接口已恢复正常投递：{self._target_host()}\n"
                                f"事件：{event_name} / {live_url}\n"
                                f"HTTP 状态：{status_code}"
                            ),
                        )
                    return True

                last_err = f"HTTP {status_code}: {resp_text[:160]}"
                retryable = int(status_code) >= 500 or int(status_code) in _RETRYABLE_HTTP_CODES
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace").strip()
                except Exception:
                    err_body = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                status_code = int(getattr(exc, "code", 0) or 0)
                last_err = f"HTTP {status_code}: {err_body[:160]}" if err_body else f"HTTP {status_code}"
                retryable = status_code >= 500 or status_code in _RETRYABLE_HTTP_CODES
            except Exception as exc:
                last_err = str(exc)[:180]
                retryable = True

            if retryable and attempt < self.max_retries:
                backoff = min(10.0, float(2 ** (attempt - 1)))
                if self._logger is not None:
                    self._logger.warning(
                        f"LiveWebhook 推送失败将重试 ({attempt}/{self.max_retries}): "
                        f"event={event_name} session={session_id} err={last_err}"
                    )
                self._sleep_fn(backoff)
                continue
            break

        if self.secret and self.secret in last_err:
            last_err = last_err.replace(self.secret, "***")

        should_alert = False
        with self._lock:
            self._failed_count += 1
            self._last_error = last_err
            self._alert_active = True
            now_mono = self._monotonic_fn()
            if self._last_alert_at is None or (now_mono - self._last_alert_at) >= self._alert_cooldown:
                self._last_alert_at = now_mono
                should_alert = True
        if self._logger is not None:
            self._logger.error(
                f"LiveWebhook 推送最终失败: event={event_name} session={session_id} "
                f"liveUrl={live_url} target={self._target_host()} err={last_err}"
            )
        if should_alert:
            self._emit_alert(
                "Webhook 推送异常",
                (
                    f"远端接口重试 {self.max_retries} 次后仍推送失败。\n"
                    f"目标：{self._target_host()}\n"
                    f"事件：{event_name} / {live_url}\n"
                    f"错误：{last_err}"
                ),
            )
        return False
