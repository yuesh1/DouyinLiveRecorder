# -*- coding: utf-8 -*-
"""Web 面板扫码登录自动获取 Cookie 管理模块。

支持平台：
- 快手直播：官方纯 HTTP 扫码登录接口（id.kuaishou.com）
- B站直播：官方纯 HTTP 扫码登录接口（passport.bilibili.com + segno 离线生成二维码）
- 抖音直播：按需拉起 Playwright Chromium 打开 live.douyin.com 登录弹窗截图，
  用户手机扫码确认后读取完整 Cookie（含 HttpOnly）自动落盘并立即关闭浏览器。

安全与合规约束：
- 绝不尝试自动绕过滑块或人机验证码；若检测到安全验证提示，明确告知用户改用手动粘贴。
- 状态查询接口永不向前端回传明文 Cookie，Cookie 仅在服务端直接写入配置回调。
- 严格限制并发会话与超时自动回收，避免浏览器进程残留。
"""

from __future__ import annotations

import base64
import importlib.util
import io
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import requests

__all__ = [
    "QRLoginManager",
    "QR_SUPPORTED_PLATFORMS",
    "is_playwright_available",
]

QR_SUPPORTED_PLATFORMS: Dict[str, Dict[str, Any]] = {
    "抖音直播": {
        "platform": "抖音直播",
        "mode": "playwright",
        "label": "抖音 App 扫码",
        "requires_playwright": True,
    },
    "快手直播": {
        "platform": "快手直播",
        "mode": "http",
        "label": "快手 App 扫码",
        "requires_playwright": False,
    },
    "B站直播": {
        "platform": "B站直播",
        "mode": "http",
        "label": "哔哩哔哩 App 扫码",
        "requires_playwright": False,
    },
}

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_DOUYIN_AUTH_COOKIE_KEYS = frozenset({
    "sessionid",
    "sessionid_ss",
    "sid_tt",
    "uid_tt",
    "sid_guard",
})

_DOUYIN_CAPTCHA_HINTS = (
    "请完成下列验证",
    "拖动滑块",
    "向右拖动滑块",
    "旋转图片",
    "安全验证",
)

_SESSION_TTL_SECONDS = 180
_FINISHED_RETENTION_SECONDS = 300


def is_playwright_available() -> bool:
    """检查当前 Python 环境是否安装了 playwright。"""
    return importlib.util.find_spec("playwright") is not None


def _encode_qr_svg_data_uri(content: str) -> str:
    """将 URL 编码为离线 SVG Data URI（使用纯 Python segno 库）。"""
    try:
        import segno  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("缺少二维码生成库 segno，请安装 requirements.txt") from exc

    qr = segno.make(content, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=6, border=2, xmldecl=False)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def _format_cookies_dict(cookies: Dict[str, str]) -> str:
    """将 cookie 键值对序列化为 HTTP Cookie 请求头字符串。"""
    parts = [f"{k}={v}" for k, v in cookies.items() if k and v is not None and str(v) != ""]
    return "; ".join(parts)


def _merge_requests_cookies(session: requests.Session) -> str:
    """从 requests.Session 合并导出 Cookie 字符串。"""
    merged: Dict[str, str] = {}
    for cookie in session.cookies:
        if cookie.name and cookie.value is not None:
            merged[cookie.name] = cookie.value
    return _format_cookies_dict(merged)


@dataclass
class _QRSession:
    session_id: str
    platform: str
    status: str = "initializing"  # initializing | waiting | scanned | success | expired | error | cancelled
    qr_image: str = ""
    message: str = "正在准备登录二维码..."
    saved: bool = False
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + _SESSION_TTL_SECONDS)
    finished_at: Optional[float] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_public_dict(self) -> Dict[str, Any]:
        now = time.time()
        remaining = max(0, int(self.expires_at - now)) if self.finished_at is None else 0
        return {
            "session_id": self.session_id,
            "platform": self.platform,
            "status": self.status,
            "qr_image": self.qr_image,
            "message": self.message,
            "saved": self.saved,
            "expires_in": remaining,
        }


class QRLoginManager:
    """管理 Web 面板扫码获取 Cookie 的异步会话生命周期。"""

    def __init__(
        self,
        on_cookie_obtained: Callable[[str, str], Any],
        logger=None,
        session_ttl_seconds: int = _SESSION_TTL_SECONDS,
        playwright_available_checker: Optional[Callable[[], bool]] = None,
    ):
        self._on_cookie_obtained = on_cookie_obtained
        self._logger = logger
        self._session_ttl = max(30, int(session_ttl_seconds))
        self._playwright_checker = playwright_available_checker or is_playwright_available
        self._lock = threading.Lock()
        self._sessions: Dict[str, _QRSession] = {}

    def list_platforms(self) -> List[Dict[str, Any]]:
        pw_ok = bool(self._playwright_checker())
        items: List[Dict[str, Any]] = []
        for meta in QR_SUPPORTED_PLATFORMS.values():
            available = pw_ok if meta["requires_playwright"] else True
            item = dict(meta)
            item["available"] = available
            if not available:
                item["unavailable_reason"] = "当前运行环境未安装 Playwright Chromium，请使用带浏览器的镜像或手动粘贴 Cookie"
            items.append(item)
        return items

    def start_session(self, platform: str) -> Dict[str, Any]:
        platform = (platform or "").strip()
        if platform not in QR_SUPPORTED_PLATFORMS:
            supported = "、".join(QR_SUPPORTED_PLATFORMS.keys())
            raise ValueError(f"暂不支持该平台扫码登录：{platform or '(空)'}（当前支持：{supported}）")

        meta = QR_SUPPORTED_PLATFORMS[platform]
        if meta["requires_playwright"] and not self._playwright_checker():
            raise RuntimeError("当前运行环境未安装 Playwright Chromium，无法启动抖音网页扫码登录，请改用手动粘贴 Cookie")

        with self._lock:
            self._prune_expired_locked()
            # 启动同平台新会话时，自动取消该平台尚未结束的旧会话，防止多浏览器叠加
            for existing in self._sessions.values():
                if existing.platform == platform and existing.finished_at is None:
                    existing.cancel_event.set()
                    existing.status = "cancelled"
                    existing.message = "已开启新的扫码会话"
                    existing.finished_at = time.time()

            session_id = uuid.uuid4().hex[:16]
            now = time.time()
            session = _QRSession(
                session_id=session_id,
                platform=platform,
                status="initializing",
                message="正在启动浏览器获取二维码..." if meta["mode"] == "playwright" else "正在获取登录二维码...",
                created_at=now,
                expires_at=now + self._session_ttl,
            )
            self._sessions[session_id] = session

        worker = threading.Thread(
            target=self._run_worker,
            args=(session,),
            daemon=True,
            name=f"QRLogin-{session_id}",
        )
        worker.start()

        # 对于纯 HTTP 平台，稍等片刻让首张二维码尽量直接随 start 响应返回，减少前端首次闪烁
        if meta["mode"] == "http":
            deadline = time.time() + 4.0
            while time.time() < deadline:
                with self._lock:
                    if session.qr_image or session.finished_at is not None:
                        break
                time.sleep(0.1)

        with self._lock:
            return session.to_public_dict()

    def get_status(self, session_id: str) -> Dict[str, Any]:
        session_id = (session_id or "").strip()
        with self._lock:
            self._prune_expired_locked()
            session = self._sessions.get(session_id)
            if session is None:
                raise KeyError("扫码会话不存在或已过期")
            return session.to_public_dict()

    def cancel_session(self, session_id: str) -> Dict[str, Any]:
        session_id = (session_id or "").strip()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return {"cancelled": True, "session_id": session_id}
            if session.finished_at is None:
                session.cancel_event.set()
                session.status = "cancelled"
                session.message = "已取消扫码登录"
                session.finished_at = time.time()
            return {"cancelled": True, "session_id": session_id, "status": session.status}

    def close_all(self) -> None:
        """优雅关闭时取消所有活跃扫码会话，释放浏览器进程。"""
        with self._lock:
            now = time.time()
            for session in self._sessions.values():
                if session.finished_at is None:
                    session.cancel_event.set()
                    session.status = "cancelled"
                    session.message = "服务正在关闭，扫码已取消"
                    session.finished_at = now

    def _prune_expired_locked(self) -> None:
        now = time.time()
        to_delete = [
            sid
            for sid, sess in self._sessions.items()
            if sess.finished_at is not None and (now - sess.finished_at) > _FINISHED_RETENTION_SECONDS
        ]
        for sid in to_delete:
            self._sessions.pop(sid, None)

    def _update(
        self,
        session: _QRSession,
        *,
        status: Optional[str] = None,
        qr_image: Optional[str] = None,
        message: Optional[str] = None,
        saved: Optional[bool] = None,
        finished: bool = False,
    ) -> None:
        with self._lock:
            if session.cancel_event.is_set() and status not in ("cancelled", None):
                return
            if status is not None:
                session.status = status
            if qr_image is not None:
                session.qr_image = qr_image
            if message is not None:
                session.message = message
            if saved is not None:
                session.saved = saved
            if finished and session.finished_at is None:
                session.finished_at = time.time()

    def _finish_with_cookie(self, session: _QRSession, cookie_str: str) -> None:
        cookie_str = (cookie_str or "").strip()
        if not cookie_str:
            self._update(
                session,
                status="error",
                message="登录已完成，但未能提取到有效 Cookie，请重试或手动粘贴",
                finished=True,
            )
            return
        self._on_cookie_obtained(session.platform, cookie_str)
        self._update(
            session,
            status="success",
            saved=True,
            message=f"{session.platform} 扫码登录成功，Cookie 已自动保存并热生效",
            finished=True,
        )

    def _run_worker(self, session: _QRSession) -> None:
        try:
            if session.platform == "B站直播":
                self._run_bilibili_http(session)
            elif session.platform == "快手直播":
                self._run_kuaishou_http(session)
            elif session.platform == "抖音直播":
                self._run_douyin_playwright(session)
            else:
                self._update(session, status="error", message="不支持的平台", finished=True)
        except Exception as exc:
            if self._logger:
                self._logger.warning(f"QRLogin[{session.platform}] 异常: {exc}")
            if not session.cancel_event.is_set():
                self._update(
                    session,
                    status="error",
                    message=f"扫码登录失败：{exc}",
                    finished=True,
                )

    # ------------------------------------------------------------------
    # B站：纯 HTTP 官方扫码登录
    # ------------------------------------------------------------------
    def _run_bilibili_http(self, session: _QRSession) -> None:
        http = requests.Session()
        http.headers.update({
            "User-Agent": _DEFAULT_UA,
            "Referer": "https://www.bilibili.com/",
        })
        resp = http.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
            timeout=10,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(payload.get("message") or "获取 B站二维码失败")
        data = payload.get("data") or {}
        qr_url = str(data.get("url") or "").strip()
        qrcode_key = str(data.get("qrcode_key") or "").strip()
        if not qr_url or not qrcode_key:
            raise RuntimeError("B站二维码返回数据不完整")

        qr_image = _encode_qr_svg_data_uri(qr_url)
        self._update(
            session,
            status="waiting",
            qr_image=qr_image,
            message="请使用哔哩哔哩 App 扫描二维码登录",
        )

        while not session.cancel_event.is_set():
            if time.time() >= session.expires_at:
                self._update(session, status="expired", message="二维码已过期，请点击刷新", finished=True)
                return
            if session.cancel_event.wait(2.0):
                return
            poll = http.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                params={"qrcode_key": qrcode_key},
                timeout=10,
            )
            poll.raise_for_status()
            poll_json = poll.json()
            poll_data = poll_json.get("data") or {}
            code = poll_data.get("code")
            if code == 86101:
                continue
            if code == 86090:
                self._update(session, status="scanned", message="已扫码，请在哔哩哔哩 App 点击确认登录")
                continue
            if code == 86038:
                self._update(session, status="expired", message="二维码已失效，请点击刷新重试", finished=True)
                return
            if code == 0:
                # 补访问主站以补全 buvid3 等基础字段
                try:
                    http.get("https://www.bilibili.com/", timeout=8)
                except Exception:
                    pass
                cookie_str = _merge_requests_cookies(http)
                self._finish_with_cookie(session, cookie_str)
                return
            raise RuntimeError(poll_data.get("message") or f"B站扫码状态异常 (code={code})")

    # ------------------------------------------------------------------
    # 快手：纯 HTTP 官方扫码登录
    # ------------------------------------------------------------------
    def _run_kuaishou_http(self, session: _QRSession) -> None:
        http = requests.Session()
        http.headers.update({
            "User-Agent": _DEFAULT_UA,
            "Origin": "https://live.kuaishou.com",
            "Referer": "https://live.kuaishou.com/",
        })
        # 先访问 live.kuaishou.com 预热 did / didv 等基础 Cookie
        try:
            http.get("https://live.kuaishou.com/", timeout=10)
        except Exception:
            pass

        start_resp = http.post(
            "https://id.kuaishou.com/rest/c/infra/ks/qr/start",
            data={"sid": "kuaishou.live.web"},
            timeout=10,
        )
        start_resp.raise_for_status()
        start_data = start_resp.json()
        if start_data.get("result") != 1:
            raise RuntimeError(start_data.get("error_msg") or f"获取快手二维码失败 (result={start_data.get('result')})")

        qr_token = str(start_data.get("qrLoginToken") or "").strip()
        qr_sig = str(start_data.get("qrLoginSignature") or "").strip()
        image_data = str(start_data.get("imageData") or "").strip()
        if not qr_token or not qr_sig or not image_data:
            raise RuntimeError("快手二维码响应缺少必要字段")

        qr_image = image_data if image_data.startswith("data:") else f"data:image/png;base64,{image_data}"
        self._update(
            session,
            status="waiting",
            qr_image=qr_image,
            message="请使用快手 App 扫描二维码登录",
        )

        # 阶段 1：等待扫码（scanResult 为长轮询接口）
        scanned = False
        while not session.cancel_event.is_set():
            if time.time() >= session.expires_at:
                self._update(session, status="expired", message="二维码已过期，请点击刷新", finished=True)
                return
            try:
                scan_resp = http.post(
                    "https://id.kuaishou.com/rest/c/infra/ks/qr/scanResult",
                    data={"qrLoginToken": qr_token, "qrLoginSignature": qr_sig},
                    timeout=20,
                )
                scan_resp.raise_for_status()
                scan_data = scan_resp.json()
            except requests.Timeout:
                continue

            res = scan_data.get("result")
            if res == 1:
                scanned = True
                self._update(session, status="scanned", message="已扫码，请在快手 App 点击确认登录")
                break
            if res == 707:
                self._update(session, status="expired", message="二维码已过期，请点击刷新", finished=True)
                return
            if session.cancel_event.wait(1.0):
                return

        if not scanned or session.cancel_event.is_set():
            return

        # 阶段 2：等待手机确认登录（acceptResult 为长轮询接口）
        accept_token = ""
        while not session.cancel_event.is_set():
            if time.time() >= session.expires_at:
                self._update(session, status="expired", message="确认登录超时，请刷新二维码重试", finished=True)
                return
            try:
                acc_resp = http.post(
                    "https://id.kuaishou.com/rest/c/infra/ks/qr/acceptResult",
                    data={
                        "qrLoginToken": qr_token,
                        "qrLoginSignature": qr_sig,
                        "sid": "kuaishou.live.web",
                    },
                    timeout=25,
                )
                acc_resp.raise_for_status()
                acc_data = acc_resp.json()
            except requests.Timeout:
                continue

            res = acc_data.get("result")
            if res == 1:
                accept_token = str(acc_data.get("qrToken") or "").strip()
                if accept_token:
                    break
                raise RuntimeError("快手确认登录响应缺少 qrToken")
            if res == 707:
                self._update(session, status="expired", message="二维码已过期，请点击刷新", finished=True)
                return
            if session.cancel_event.wait(1.0):
                return

        if not accept_token or session.cancel_event.is_set():
            return

        # 阶段 3：换取 serviceToken 并在 live.kuaishou.com 种下会话 Cookie
        cb_resp = http.post(
            "https://id.kuaishou.com/pass/kuaishou/login/qr/callback",
            data={"qrToken": accept_token, "sid": "kuaishou.live.web"},
            timeout=15,
        )
        cb_resp.raise_for_status()
        cb_data = cb_resp.json()
        if cb_data.get("result") != 1:
            raise RuntimeError(cb_data.get("error_msg") or f"快手登录回调失败 (result={cb_data.get('result')})")

        st_token = str(
            cb_data.get("kuaishou.live.web.st")
            or cb_data.get("serviceToken")
            or ""
        ).strip()
        if st_token:
            try:
                http.get(
                    "https://live.kuaishou.com/rest/infra/sts",
                    params={
                        "followUrl": "https://live.kuaishou.com/",
                        "setRootDomain": "true",
                        "authToken": st_token,
                    },
                    timeout=15,
                    allow_redirects=True,
                )
            except Exception:
                pass
        try:
            http.get("https://live.kuaishou.com/", timeout=10)
        except Exception:
            pass

        cookie_str = _merge_requests_cookies(http)
        self._finish_with_cookie(session, cookie_str)

    # ------------------------------------------------------------------
    # 抖音：按需启动 Playwright Chromium 截取真实登录二维码
    # ------------------------------------------------------------------
    def _run_douyin_playwright(self, session: _QRSession) -> None:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("未安装 Playwright，无法启动抖音网页扫码") from exc

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            try:
                context = browser.new_context(
                    viewport={"width": 1280, "height": 860},
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    user_agent=_DEFAULT_UA,
                )
                page = context.new_page()
                page.set_default_timeout(15000)

                self._update(session, message="正在打开抖音直播登录页...")
                page.goto("https://live.douyin.com/", wait_until="domcontentloaded", timeout=30000)
                if session.cancel_event.wait(2.5):
                    return

                # 尝试打开登录弹窗（若页面未自动弹出）
                self._ensure_douyin_login_modal(page)
                if session.cancel_event.wait(2.0):
                    return

                last_shot_at = 0.0
                while not session.cancel_event.is_set():
                    if time.time() >= session.expires_at:
                        self._update(
                            session,
                            status="expired",
                            message="抖音登录二维码已超时，请点击刷新重新获取",
                            finished=True,
                        )
                        return

                    # 1. 检测是否已登录成功（读取含 HttpOnly 的完整 Cookie）
                    dy_cookies = self._extract_douyin_cookies(context)
                    if any(dy_cookies.get(k) for k in _DOUYIN_AUTH_COOKIE_KEYS):
                        # 等待片刻确保 ttwid / odin_tt 等会话 Cookie 完整落位
                        time.sleep(1.5)
                        try:
                            page.goto("https://live.douyin.com/", wait_until="domcontentloaded", timeout=15000)
                            time.sleep(1.0)
                        except Exception:
                            pass
                        dy_cookies = self._extract_douyin_cookies(context)
                        self._finish_with_cookie(session, _format_cookies_dict(dy_cookies))
                        return

                    # 2. 检测是否弹出滑块/安全验证（不尝试绕过，如实提示）
                    page_text = self._safe_page_text(page)
                    if any(hint in page_text for hint in _DOUYIN_CAPTCHA_HINTS):
                        shot = self._capture_douyin_qr_image(page)
                        self._update(
                            session,
                            status="error",
                            qr_image=shot or session.qr_image,
                            message="检测到抖音安全验证/滑块提示，暂无法在扫码弹窗内完成验证，请在本地浏览器登录 live.douyin.com 后复制 Cookie 粘贴到此处",
                            finished=True,
                        )
                        return

                    # 3. 定期刷新登录弹窗截图，实时反馈「已扫码待确认」等状态
                    now = time.time()
                    if now - last_shot_at >= 2.5 or not session.qr_image:
                        shot = self._capture_douyin_qr_image(page)
                        last_shot_at = now
                        scanned = ("已扫码" in page_text) or ("请在手机上确认" in page_text) or ("扫描成功" in page_text)
                        if shot:
                            self._update(
                                session,
                                status="scanned" if scanned else "waiting",
                                qr_image=shot,
                                message="已扫码，请在抖音 App 上点击确认登录" if scanned else "请使用抖音 App 扫描下方二维码登录",
                            )
                        elif not session.qr_image:
                            self._ensure_douyin_login_modal(page)

                    if session.cancel_event.wait(1.5):
                        return
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    @staticmethod
    def _ensure_douyin_login_modal(page: Any) -> None:
        """若抖音登录弹窗尚未可见，尝试点击页面上的登录入口。"""
        modal_selectors = [
            "img[alt*='二维码']",
            "[class*='qrcode'] img",
            "[id*='login-full-panel']",
            "[class*='web-login']",
        ]
        for sel in modal_selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=400):
                    return
            except Exception:
                continue

        login_btn_selectors = [
            "[data-e2e='login-button']",
            "button:has-text('登录')",
            "div[role='button']:has-text('登录')",
            "text='登录'",
        ]
        for sel in login_btn_selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=800):
                    loc.click(timeout=2000)
                    return
            except Exception:
                continue

    @staticmethod
    def _capture_douyin_qr_image(page: Any) -> str:
        """优先截取抖音登录二维码卡片，失败时回退为页面中央登录区域截图。"""
        selectors = [
            "[class*='web-login-scan-code']",
            "[class*='qrcode-container']",
            "[class*='scan-code']",
            "[id*='login-full-panel']",
            "[class*='web-login']",
            "[role='dialog']",
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=400):
                    box = loc.bounding_box()
                    if box and box.get("width", 0) >= 140 and box.get("height", 0) >= 140:
                        raw = loc.screenshot(type="png", timeout=4000)
                        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
            except Exception:
                continue

        # 次优：直接查找页面中的二维码 <img>
        try:
            imgs = page.locator("img[src^='data:image']")
            count = min(imgs.count(), 12)
            for idx in range(count):
                loc = imgs.nth(idx)
                if not loc.is_visible(timeout=300):
                    continue
                box = loc.bounding_box()
                if box and 120 <= box.get("width", 0) <= 420 and 120 <= box.get("height", 0) <= 420:
                    raw = loc.screenshot(type="png", timeout=4000)
                    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        except Exception:
            pass

        # 最后兜底：截取视口居中区域（通常覆盖居中登录弹窗）
        try:
            raw = page.screenshot(
                type="png",
                clip={"x": 320, "y": 110, "width": 640, "height": 620},
                timeout=4000,
            )
            return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        except Exception:
            return ""

    @staticmethod
    def _safe_page_text(page: Any) -> str:
        try:
            text = page.locator("body").inner_text(timeout=1500)
            return text[:4000] if isinstance(text, str) else ""
        except Exception:
            return ""

    @staticmethod
    def _extract_douyin_cookies(context: Any) -> Dict[str, str]:
        cookies = context.cookies([
            "https://live.douyin.com",
            "https://www.douyin.com",
            "https://douyin.com",
        ])
        merged: Dict[str, str] = {}
        # 先写入通用 .douyin.com，再允许 live.douyin.com 覆盖
        ordered = sorted(
            cookies,
            key=lambda c: (0 if str(c.get("domain", "")).lstrip(".") == "douyin.com" else 1),
        )
        for item in ordered:
            name = str(item.get("name") or "").strip()
            value = item.get("value")
            domain = str(item.get("domain") or "").lstrip(".")
            if not name or value is None:
                continue
            host = urlparse(f"https://{domain}").hostname or domain
            if host == "douyin.com" or host.endswith(".douyin.com"):
                merged[name] = str(value)
        return merged
