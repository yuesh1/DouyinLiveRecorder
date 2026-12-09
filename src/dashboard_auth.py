# -*- coding: utf-8 -*-
"""Optional Web Dashboard authentication with credential-fingerprinted sessions.

Design highlights:
- Opt-in: disabled when no password is configured (100% backward compatible).
- 256-bit cryptographically random tokens persisted atomically with 0600 perms
  and bound to a SHA-256 credential fingerprint: sessions survive container
  restarts, while changing username/password invalidates all previous sessions.
- Constant-time credential verification + login brute-force lockout.
- CSRF-safe dual-mode auth: mutating APIs strictly require ``Authorization: Bearer``;
  read-only ``GET``/``HEAD`` media streaming (``/api/video/``) may fall back to an
  ``HttpOnly; SameSite=Lax`` session cookie so native ``<video>`` playback works
  without leaking tokens in query strings.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

__all__ = [
    "DashboardAuth",
    "SESSION_COOKIE_NAME",
    "DEFAULT_SESSION_TTL_SECONDS",
    "DEFAULT_MAX_LOGIN_ATTEMPTS",
    "DEFAULT_LOCKOUT_SECONDS",
    "is_weak_password",
]

SESSION_COOKIE_NAME = "dlr_session"
DEFAULT_SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days
DEFAULT_MAX_LOGIN_ATTEMPTS = 10
DEFAULT_LOCKOUT_SECONDS = 300.0               # 5 minutes

_WEAK_PASSWORDS = frozenset({
    "admin", "password", "123456", "12345678", "123456789", "qwerty", "root", "test", "douyin",
})


def is_weak_password(password: str) -> bool:
    cleaned = (password or "").strip()
    return len(cleaned) < 8 or cleaned.lower() in _WEAK_PASSWORDS


def _credential_fingerprint(username: str, password: str) -> str:
    material = f"{username}\x00{password}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


class DashboardAuth:
    """Manages optional login authentication and persisted Bearer/Cookie sessions."""

    def __init__(
        self,
        *,
        username: str = "admin",
        password: str = "",
        session_file: Path | str | None = None,
        session_ttl: int = DEFAULT_SESSION_TTL_SECONDS,
        max_attempts: int = DEFAULT_MAX_LOGIN_ATTEMPTS,
        lockout_seconds: float = DEFAULT_LOCKOUT_SECONDS,
        clock: Callable[[], float] = time.time,
        logger: Any = None,
    ) -> None:
        self._username = (username or "admin").strip() or "admin"
        self._password = (password or "").strip()
        self._enabled = bool(self._password)
        self._fingerprint = _credential_fingerprint(self._username, self._password) if self._enabled else ""
        self._session_file = Path(session_file) if session_file else None
        self._session_ttl = max(60, int(session_ttl))
        self._max_attempts = max(1, int(max_attempts))
        self._lockout_seconds = max(1.0, float(lockout_seconds))
        self._clock = clock
        self._logger = logger

        self._lock = threading.RLock()
        self._sessions: dict[str, float] = {}
        self._failed_attempts: int = 0
        self._locked_until: float = 0.0

        if self._enabled:
            if is_weak_password(self._password) and self._logger:
                self._logger.warning(
                    "Web 控制台当前使用弱口令（少于 8 位或常见密码），生产环境请尽快更换为强密码！"
                )
            self._load_sessions()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def username(self) -> str:
        return self._username

    def check_locked(self) -> tuple[bool, int]:
        """Return ``(is_locked, remaining_seconds)``."""
        with self._lock:
            now = self._clock()
            if self._locked_until > now:
                return True, max(1, int(self._locked_until - now))
            return False, 0

    def login(self, username: str, password: str) -> tuple[str | None, str, int]:
        """Authenticate credentials and issue a 256-bit token.

        Returns ``(token_or_None, error_message, http_status)``.
        """
        if not self._enabled:
            return "", "", 200

        with self._lock:
            locked, remaining = self.check_locked()
            if locked:
                return None, f"登录失败次数过多，请在 {remaining} 秒后重试", 429

            user_ok = hmac.compare_digest((username or "").strip().encode("utf-8"), self._username.encode("utf-8"))
            pass_ok = hmac.compare_digest((password or "").encode("utf-8"), self._password.encode("utf-8"))
            if not (user_ok and pass_ok):
                self._failed_attempts += 1
                if self._failed_attempts % self._max_attempts == 0:
                    self._locked_until = self._clock() + self._lockout_seconds
                    if self._logger:
                        self._logger.warning(
                            f"Web 控制台连续登录失败 {self._failed_attempts} 次，已锁定 {int(self._lockout_seconds)} 秒"
                        )
                    return None, f"登录失败次数过多，已锁定 {int(self._lockout_seconds)} 秒", 429
                return None, "用户名或密码错误", 401

            self._failed_attempts = 0
            self._locked_until = 0.0
            token = secrets.token_hex(32)
            exp = self._clock() + self._session_ttl
            self._sessions[token] = exp
            self._prune_expired_locked()
            self._save_sessions_locked()
            return token, "", 200

    def verify_token(self, token: str) -> bool:
        if not self._enabled:
            return True
        if not token:
            return False
        with self._lock:
            exp = self._sessions.get(token)
            if exp is None:
                return False
            if exp <= self._clock():
                self._sessions.pop(token, None)
                self._save_sessions_locked()
                return False
            return True

    def remaining_ttl(self, token: str) -> int:
        if not token:
            return 0
        with self._lock:
            exp = self._sessions.get(token)
            if exp is None:
                return 0
            rem = int(exp - self._clock())
            return max(0, rem)

    def revoke(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            if self._sessions.pop(token, None) is not None:
                self._save_sessions_locked()

    def session_count(self) -> int:
        with self._lock:
            self._prune_expired_locked()
            return len(self._sessions)

    # ------------------------------------------------------------------ HTTP helpers
    @staticmethod
    def extract_bearer_token(headers: Any) -> str:
        auth_header = (headers.get("Authorization") or "").strip() if headers is not None else ""
        if auth_header.startswith("Bearer "):
            return auth_header[7:].strip()
        return ""

    @staticmethod
    def extract_cookie_token(headers: Any) -> str:
        raw_cookie = (headers.get("Cookie") or "") if headers is not None else ""
        if not raw_cookie:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return ""
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value.strip() if morsel is not None else ""

    @staticmethod
    def is_cookie_auth_allowed(method: str, path: str) -> bool:
        """Allow session Cookie fallback ONLY on read-only media playback endpoints."""
        return method.upper() in ("GET", "HEAD") and path.startswith("/api/video/")

    def authenticate_request(self, method: str, path: str, headers: Any) -> tuple[bool, str, bool]:
        """Verify request auth.

        Returns ``(ok, bearer_token, needs_cookie_sync)``.
        Mutating APIs require ``Authorization: Bearer`` (never Cookie) to keep
        CSRF surface at zero.
        """
        if not self._enabled:
            return True, "", False

        bearer = self.extract_bearer_token(headers)
        cookie_token = self.extract_cookie_token(headers)

        if bearer and self.verify_token(bearer):
            needs_sync = cookie_token != bearer
            return True, bearer, needs_sync

        if self.is_cookie_auth_allowed(method, path) and cookie_token and self.verify_token(cookie_token):
            return True, "", False

        return False, "", False

    @staticmethod
    def build_set_cookie_header(token: str, max_age: int, *, secure: bool = False) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            "Path=/",
            f"Max-Age={max(0, int(max_age))}",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    @staticmethod
    def build_clear_cookie_header(*, secure: bool = False) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}=",
            "Path=/",
            "Max-Age=0",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    # ------------------------------------------------------------------ persistence
    def _prune_expired_locked(self) -> None:
        now = self._clock()
        expired = [tok for tok, exp in self._sessions.items() if exp <= now]
        for tok in expired:
            self._sessions.pop(tok, None)

    def _load_sessions(self) -> None:
        if self._session_file is None or not self._session_file.is_file():
            return
        try:
            data = json.loads(self._session_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if self._logger:
                self._logger.warning(f"读取控制台会话文件失败，将忽略历史会话: {exc}")
            return
        if not isinstance(data, dict):
            return
        stored_fp = data.get("fingerprint")
        stored_sessions = data.get("sessions")
        if stored_fp != self._fingerprint:
            if isinstance(stored_sessions, dict) and stored_sessions and self._logger:
                self._logger.info(
                    f"Web 控制台凭据已变更，已自动作废 {len(stored_sessions)} 个历史登录会话"
                )
            self._save_sessions_locked()
            return
        if not isinstance(stored_sessions, dict):
            return
        now = self._clock()
        restored = 0
        for token, exp in stored_sessions.items():
            if isinstance(token, str) and token and isinstance(exp, (int, float)) and exp > now:
                self._sessions[token] = float(exp)
                restored += 1
        if restored and self._logger:
            self._logger.info(f"已恢复 {restored} 个 Web 控制台登录会话")

    def _save_sessions_locked(self) -> None:
        if self._session_file is None:
            return
        self._prune_expired_locked()
        payload = json.dumps(
            {"fingerprint": self._fingerprint, "sessions": self._sessions},
            ensure_ascii=False,
        ).encode("utf-8")
        temp_path = None
        try:
            self._session_file.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(
                dir=self._session_file.parent,
                prefix=f".{self._session_file.name}.",
                suffix=".tmp",
            )
            os.chmod(temp_path, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._session_file)
            temp_path = None
        except OSError as exc:
            if self._logger:
                self._logger.warning(f"保存控制台会话文件失败: {exc}")
        finally:
            if temp_path is not None:
                Path(temp_path).unlink(missing_ok=True)
