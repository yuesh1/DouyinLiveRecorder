# -*- coding: utf-8 -*-
"""
NAS archive: durable hand-off of finished recordings into ``<root>/ready`` and
idempotent delivery to cloud directories with rclone.

Layout under ``root``::

    recording/   work directory; recorders write here (sources must live inside it)
    ready/       published originals at ``<platform>/<anchor>/<YYYY-MM-DD>/<name>``
    state/       nas_archive.sqlite3 (+ -wal/-shm) and nas_archive.lock

Guarantees
    * ``publish`` validates the file with ffprobe BEFORE persisting intent and
      raises on invalid media; on any raise the source is untouched and still
      owned by the caller.  On return the intent is durable (WAL, synchronous).
    * The local move into ``ready/`` is link + unlink on the same filesystem;
      a crash inside that window is replayed on the next ``start()``.
    * Every (artifact, target) pair has its own row with attempts and backoff;
      a restart re-delivers only what is missing.  ``rclone copyto`` is
      idempotent for an unchanged destination.
    * Nothing under ``ready/`` is ever deleted here.  Sources that fail
      validation stay where they are.
    * ``status()`` never exposes rclone configuration or credentials.  Targets
      are reported under the names used in ``routes``; one remote may back
      several named targets.

Routes map a rule to a list of target names.  Each target is looked up in the
target map (``targets`` argument) to obtain an rclone destination directory
such as ``primary:/live/douyin``; the ready-relative file path is appended to
it, so the cloud mirrors ``ready/``.  A target name may also be used directly
as ``remote:directory`` when no target map is given.  One process per ``root``
is enforced with ``flock``; importing the module has no side effects.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .storage_layout import (
    LAYOUT_IP_FIRST,
    LAYOUT_PLATFORM_FIRST,
    normalize_folder_layout,
    normalize_platform_folder,
)

__all__ = ["NasArchive", "ArchiveError", "ArchiveLocked", "canonical_platform", "safe_segment"]

PLATFORM_ALIASES = {
    "抖音直播": "douyin", "抖音": "douyin",
    "快手直播": "kuaishou", "快手": "kuaishou",
    "小红书直播": "xiaohongshu", "小红书": "xiaohongshu", "xhs": "xiaohongshu",
    "视频号": "wxchannels", "微信视频号": "wxchannels", "weixin": "wxchannels", "wechat": "wxchannels",
}
VALID_PLATFORMS = ("douyin", "kuaishou", "xiaohongshu", "wxchannels")

STATE_QUEUED = "queued"          # intent persisted, file not yet in ready/
STATE_ARCHIVED = "archived"      # file is in ready/; deliveries may be pending
STATE_INVALID = "invalid"        # ffprobe rejected the source; original kept
STATE_ERROR = "error"            # local publish failure; original kept
FILE_STATES = (STATE_QUEUED, STATE_ARCHIVED, STATE_INVALID, STATE_ERROR)

TARGET_PENDING = "pending"
TARGET_DONE = "done"
TARGET_FAILED = "failed"
TARGET_STATES = (TARGET_PENDING, TARGET_DONE, TARGET_FAILED)

BACKOFF_BASE_SECONDS = 30.0
BACKOFF_CAP_SECONDS = 6 * 3600.0
FFPROBE_TIMEOUT_SECONDS = 120
RCLONE_TIMEOUT_SECONDS = 6 * 3600
POLL_SECONDS = 2.0
NAME_MAX_LENGTH = 120
MAX_STATUS_ITEMS = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    id           TEXT PRIMARY KEY,
    platform     TEXT NOT NULL,
    anchor       TEXT NOT NULL,
    recorded_at  TEXT NOT NULL DEFAULT '',
    name         TEXT NOT NULL,
    rel_path     TEXT NOT NULL,
    source_path  TEXT NOT NULL,
    size         INTEGER NOT NULL,
    state        TEXT NOT NULL,
    route_rule   TEXT NOT NULL DEFAULT '',
    error        TEXT NOT NULL DEFAULT '',
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    artifact_id TEXT NOT NULL REFERENCES artifacts(id),
    target      TEXT NOT NULL,
    destination TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    error       TEXT NOT NULL DEFAULT '',
    next_attempt REAL NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (artifact_id, target)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries (state, next_attempt);
CREATE INDEX IF NOT EXISTS idx_artifacts_state ON artifacts (state);
"""


class ArchiveError(RuntimeError):
    """Base class for archive failures."""


class ArchiveLocked(RuntimeError):
    """Another process already owns this archive root."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def canonical_platform(platform: str) -> str:
    """Return the canonical identifier for a recorder platform label.

    The NAS-native platforms resolve to ``douyin`` / ``kuaishou`` /
    ``wxchannels`` through well-known aliases.  Any other non-empty label
    (``B站直播``, ``自定义录制直播`` ...) is kept as-is so every existing
    recorder can be archived; it becomes one safe directory component.
    """
    key = (platform or "").strip()
    if not key:
        raise ValueError("platform must not be empty")
    lowered = key.lower()
    if lowered in VALID_PLATFORMS:
        return lowered
    if lowered in PLATFORM_ALIASES:
        return PLATFORM_ALIASES[lowered]
    return key


def safe_segment(text: str, fallback: str = "_") -> str:
    """Collapse arbitrary text into one safe path segment (no separators, no traversal)."""
    cleaned = re.sub(r"[\x00-\x1f\\/:*?\"<>|]", "_", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    cleaned = cleaned.replace("..", "_")
    if len(cleaned) > NAME_MAX_LENGTH:
        digest = hashlib.sha1(cleaned.encode("utf-8", "surrogatepass")).hexdigest()[:8]
        cleaned = cleaned[: NAME_MAX_LENGTH - 9].rstrip() + "-" + digest
    return cleaned or fallback


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def probe_media(path: Path) -> dict:
    """Return the ffprobe summary for ``path`` or raise ``ValueError``.

    Valid media: ffprobe parses it and at least one audio or video stream exists.
    """
    if not path.is_file():
        raise ValueError("source is not a regular file")
    if path.stat().st_size == 0:
        raise ValueError("source is empty")
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=format_name:stream=codec_type,codec_name", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SECONDS, check=False,
        )
    except FileNotFoundError as exc:
        raise OSError("ffprobe is not installed; cannot validate media") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"ffprobe timed out after {FFPROBE_TIMEOUT_SECONDS}s") from exc
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        raise ValueError(f"ffprobe rejected file: {lines[-1][:160] if lines else 'no output'}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("ffprobe returned unreadable output") from exc
    streams = payload.get("streams") or []
    if not any(s.get("codec_type") in ("audio", "video") for s in streams):
        raise ValueError("file has no audio or video streams")
    return payload


class NasArchive:
    """Durable NAS archive with rclone delivery.  See the module docstring."""

    def __init__(self, root: Path, routes: dict[str, list[str]], rclone_config: Path | None = None,
                 *, categories: dict[str, str] | None = None, targets: dict[str, str] | None = None,
                 rclone_bin: str = "rclone", backoff_base: float = BACKOFF_BASE_SECONDS,
                 output_folder: str = "", upload_enabled: bool = True,
                 layout: str = LAYOUT_PLATFORM_FIRST):
        self.root = Path(root).expanduser().resolve()
        self.work_dir = self.root / "recording"
        self.ready_dir = self.root / "ready"
        self.output_folder = output_folder
        self.upload_enabled = upload_enabled
        self.layout = normalize_folder_layout(layout) if layout else LAYOUT_PLATFORM_FIRST
        self.state_dir = self.root / "state"
        self.db_path = self.state_dir / "nas_archive.sqlite3"
        self.rclone_config = Path(rclone_config).expanduser() if rclone_config else None
        self.rclone_bin = rclone_bin
        self.backoff_base = max(0.0, float(backoff_base))
        self._routes = self._normalise_routes(routes) if upload_enabled else {}
        self._categories = {NasArchive._normalise_rule(k): v for k, v in (categories or {}).items()}
        self._target_dirs = dict(targets or {})
        for target in self.enabled_targets():
            self._resolve_target_dir(target)
        self._lock_fd: int | None = None
        self._db: sqlite3.Connection | None = None          # caller-thread connection (publish/status)
        self._write_lock = threading.RLock()                 # serialises writes on the caller connection
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    # ------------------------------------------------------------------ config
    @staticmethod
    def _normalise_routes(routes: dict[str, list[str]] | None) -> dict[str, tuple[str, ...]]:
        normalised: dict[str, tuple[str, ...]] = {}
        for rule, targets in (routes or {}).items():
            if not isinstance(rule, str) or not rule.strip():
                raise ValueError("route rules must be non-empty strings")
            if isinstance(targets, str):
                targets = [targets]
            if targets is None:
                targets = []
            if not isinstance(targets, (list, tuple)):
                raise ValueError(f"route {rule!r} targets must be a list of names")
            names: list[str] = []
            for target in targets:
                if not isinstance(target, str) or not target.strip():
                    raise ValueError(f"route {rule!r} contains an empty target name")
                name = target.strip()
                if name not in names:
                    names.append(name)
            normalised[NasArchive._normalise_rule(rule.strip())] = tuple(names)
        return normalised

    @staticmethod
    def _normalise_rule(rule: str) -> str:
        """Canonicalise ``room:<platform>:<anchor>`` and ``platform:<id>`` keys
        so ``platform:抖音直播`` and ``platform:douyin`` are interchangeable."""
        kind, _, rest = rule.partition(":")
        if kind == "platform" and rest:
            return f"platform:{canonical_platform(rest)}"
        if kind == "room" and rest:
            platform, _, anchor = rest.partition(":")
            if anchor:
                return f"room:{canonical_platform(platform)}:{safe_segment(anchor)}"
        return rule

    def _resolve_target_dir(self, target: str) -> str:
        """Destination directory for a target name: target map first, else the name itself."""
        directory = self._target_dirs.get(target)
        if directory is None:
            directory = target
        if not isinstance(directory, str):
            raise ValueError(f"upload target {target!r} must be an rclone remote and directory")
        directory = directory.strip()
        remote, separator, _ = directory.partition(':')
        if not separator or not remote or remote.startswith('-'):
            raise ValueError(f"upload target {target!r} must be an rclone remote and directory")
        return directory

    def route_for(self, platform: str, anchor: str) -> tuple[str, tuple[str, ...]]:
        """Resolve ``(rule, targets)``: room > category > platform > default.

        A rule present with an empty list matches and routes nowhere (NAS only).
        """
        platform = canonical_platform(platform)
        room_key = f"room:{platform}:{safe_segment(anchor)}"
        category = self._categories.get(room_key)
        candidates = [f"room:{platform}:{safe_segment(anchor)}"]
        if category:
            candidates.insert(0, f"category:{category}")
        candidates.extend([f"platform:{platform}", "default"])
        for rule in candidates:
            if rule in self._routes:
                return rule, self._routes[rule]
        return "", ()

    def enabled_targets(self) -> list[str]:
        return sorted({name for names in self._routes.values() for name in names})

    # ------------------------------------------------------------- lifecycle
    def _acquire_process_lock(self) -> None:
        fd = os.open(self.state_dir / "nas_archive.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise ArchiveLocked(f"archive root is in use by another process: {self.root}") from exc
        self._lock_fd = fd

    def _release_process_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(self._lock_fd)
            self._lock_fd = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def start(self) -> None:
        """Create directories, take the root lock, open the journal and resume."""
        with self._write_lock:
            if self._started:
                return
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self.ready_dir.mkdir(parents=True, exist_ok=True)
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self._acquire_process_lock()
            try:
                self._db = self._connect()
                self._db.executescript(_SCHEMA)
                self._recover()
            except BaseException:
                if self._db is not None:
                    self._db.close()
                    self._db = None
                self._release_process_lock()
                raise
            self._started = True
            self._stop.clear()
            if self.upload_enabled:
                self._thread = threading.Thread(target=self._run, name="nas_archive", daemon=True)
                self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        """Stop the worker and release the root lock.  Never deletes data."""
        with self._write_lock:
            if not self._started:
                return
            self._stop.set()
            thread = self._thread
            self._thread = None
            self._started = False
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)
        with self._write_lock:
            if self._db is not None:
                self._db.close()
                self._db = None
            self._release_process_lock()

    @property
    def started(self) -> bool:
        return self._started

    def _require_db(self) -> sqlite3.Connection:
        if self._db is None:
            raise ArchiveError("archive is not started; call start() first")
        return self._db

    def __enter__(self) -> "NasArchive":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def _log(self, message: str, level: str = "info") -> None:
        try:
            from .logger import logger  # type: ignore
        except Exception:
            logger = None
        if logger is not None:
            getattr(logger, level)(f"NAS: {message}")
        else:
            print(f"NAS: {message}", flush=True)

    # ---------------------------------------------------------------- publish
    def _source_in_work_dir(self, source: Path) -> Path:
        resolved = Path(source).expanduser()
        resolved = resolved.resolve() if resolved.is_absolute() else (self.work_dir / resolved).resolve()
        if self.work_dir not in resolved.parents:
            raise ValueError(f"source must live inside the work directory: {source}")
        if resolved.is_symlink() or not resolved.is_file():
            raise ValueError(f"source is not a regular file: {source}")
        return resolved

    @staticmethod
    def _artifact_id(source: Path, size: int, mtime: float, recorded_at: str, platform: str, anchor: str) -> str:
        """Stable logical key identifying the recording, independent of its work path."""
        digest = hashlib.sha256()
        digest.update(f"{platform}|{anchor}|{recorded_at}|{size}|{int(mtime * 1000)}|".encode("utf-8", "surrogatepass"))
        digest.update(source.name.encode("utf-8", "surrogatepass"))
        return digest.hexdigest()[:24]

    def _relative_path(self, platform: str, anchor: str, day: str, name: str, artifact_id: str,
                       *, ip: str | None = None) -> str:
        stem = Path(name).stem
        suffix = Path(name).suffix
        file_name = f"{safe_segment(stem, 'video')}-{artifact_id}{suffix.lower()}"
        if self.layout == LAYOUT_IP_FIRST:
            ip_seg = safe_segment(ip or anchor, "_unknown")
            plat_seg = safe_segment(normalize_platform_folder(platform), "_platform")
            parts = (ip_seg, plat_seg, day, file_name)
        else:
            parts = (safe_segment(platform, "_platform"), safe_segment(anchor, "_unknown"), day, file_name)
        return "/".join((self.output_folder, *parts) if self.output_folder else parts)

    @staticmethod
    def _day_for(recorded_at: str) -> str:
        if re.match(r"^\d{4}-\d{2}-\d{2}", recorded_at or ""):
            return recorded_at[:10]
        return datetime.now().strftime("%Y-%m-%d")

    def publish(self, source: Path, platform: str, anchor: str, *, artifact_id: str | None = None,
                recorded_at: str | None = None, ip: str | None = None) -> None:
        """Validate ``source``, durably record the intent, and publish it to NAS.

        Raises ``ValueError`` when the source lies outside ``work_dir``, is not
        valid media, or the platform/anchor is unusable; ``OSError`` when
        ffprobe is unavailable.  On raise the source is untouched and stays
        with the caller.  On return the file is already in ``ready/`` (hard
        link on the same filesystem, no network involved) and the archive owns
        it; cloud delivery continues in the background.  Publishing the same
        artifact again is a no-op and leaves the second source in place.
        """
        platform = canonical_platform(platform)
        anchor = (anchor or "").strip()
        if not anchor:
            raise ValueError("anchor must not be empty")
        source = self._source_in_work_dir(Path(source))
        recorded_at = (recorded_at or "").strip()
        probe_media(source)  # synchronous validation before any durable intent
        stat = source.stat()
        if artifact_id is None:
            artifact_id = self._artifact_id(source, stat.st_size, stat.st_mtime, recorded_at, platform, anchor)
        artifact_id = safe_segment(str(artifact_id), "artifact")
        day = self._day_for(recorded_at)
        rel_path = self._relative_path(platform, anchor, day, source.name, artifact_id, ip=ip)
        rule, targets = self.route_for(platform, anchor)
        now = _utc_now()
        with self._write_lock:
            db = self._require_db()
            db.execute("BEGIN IMMEDIATE")
            try:
                inserted = db.execute("SELECT 1 FROM artifacts WHERE id=?", (artifact_id,)).fetchone() is None
                if inserted:
                    db.execute(
                        "INSERT INTO artifacts (id, platform, anchor, recorded_at, name, rel_path, source_path, size,"
                        " state, route_rule, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (artifact_id, platform, anchor, recorded_at, Path(rel_path).name, rel_path, str(source),
                         stat.st_size, STATE_QUEUED, rule, now, now),
                    )
                    for target in targets:
                        db.execute(
                            "INSERT INTO deliveries (artifact_id, target, destination, state, attempts, next_attempt,"
                            " updated_at) VALUES (?,?,?,?,?,?,?)",
                            (artifact_id, target, self._resolve_target_dir(target), TARGET_PENDING, 0, 0.0, now),
                        )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            artifact = db.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            if artifact["state"] != STATE_ARCHIVED and not self._publish_local(artifact, db):
                raise ArchiveError(f"local publication failed for {rel_path}; the source remains in the work directory")
        self._log(f"queued {rel_path} via {rule or 'nas-only'}")

    # --------------------------------------------------------------- recovery
    def _recover(self) -> None:
        """Replay interrupted local publishes before any delivery starts."""
        db = self._require_db()
        for row in db.execute("SELECT * FROM artifacts WHERE state IN (?, ?) ORDER BY created_at",
                              (STATE_QUEUED, STATE_ERROR)).fetchall():
            self._publish_local(row, db)
        # Deliveries are stateless across restarts: anything not done is due again.
        db.execute("UPDATE deliveries SET next_attempt=0 WHERE state IN (?,?)", (TARGET_PENDING, TARGET_FAILED))

    def _publish_local(self, row: sqlite3.Row, db: sqlite3.Connection) -> bool:
        source = Path(row["source_path"])
        destination = self.ready_dir / row["rel_path"]
        now = _utc_now()
        try:
            if not destination.resolve().is_relative_to(self.ready_dir.resolve()):
                raise ValueError("archive destination is outside ready/")
            if not destination.exists():
                if not source.exists():
                    raise FileNotFoundError("source missing")
                if source.stat().st_size != row["size"]:
                    raise ValueError("source size changed since publish")
                destination.parent.mkdir(parents=True, exist_ok=True)
                with open(source, "rb") as handle:
                    os.fsync(handle.fileno())
                # fnOS may sync a file as soon as its name appears under ready/.
                os.link(source, destination)
                _fsync_dir(destination.parent)
            self._unlink_quietly(source)
            self._prune_empty_dirs(source.parent)
        except (OSError, ValueError) as exc:
            db.execute("UPDATE artifacts SET state=?, error=?, attempts=attempts+1, updated_at=? WHERE id=?",
                       (STATE_ERROR, str(exc)[:200], now, row["id"]))
            self._log(f"local publish failed for {row['rel_path']}: {exc}", level="error")
            return False
        db.execute("UPDATE artifacts SET state=?, error='', updated_at=? WHERE id=?", (STATE_ARCHIVED, now, row["id"]))
        self._log(f"archived {row['rel_path']}")
        return True

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def _prune_empty_dirs(self, folder: Path | None) -> None:
        """Remove now-empty session folders inside work_dir; never touches ready/."""
        current = folder
        for _ in range(8):
            if current is None or self.work_dir not in current.parents:
                return
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    # -------------------------------------------------------------- delivery
    def _rclone_command(self, directory: str, local: Path, rel_path: str) -> list[str]:
        separator = '' if directory.endswith((':', '/')) else '/'
        destination = f"{directory}{separator}{rel_path}"
        config = self.rclone_config or Path.home() / ".config" / "rclone" / "rclone.conf"
        return [self.rclone_bin, "copyto", str(local), destination,
                "--config", str(config), "--retries", "3", "--low-level-retries", "2",
                "--transfers", "1", "--checkers", "1", "--contimeout", "30s", "--timeout", "300s"]

    def _upload(self, target: str, local: Path, rel_path: str) -> None:
        """Upload one file with ``rclone copyto`` (idempotent for unchanged destination)."""
        if not local.is_file():
            raise FileNotFoundError("archived file missing in ready/")
        command = self._rclone_command(target, local, rel_path)
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=RCLONE_TIMEOUT_SECONDS, check=False)
        except FileNotFoundError as exc:
            raise RuntimeError("rclone is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"rclone timed out after {RCLONE_TIMEOUT_SECONDS}s") from exc
        if result.returncode != 0:
            lines = (result.stderr or result.stdout or "").strip().splitlines()
            raise RuntimeError(f"rclone exit {result.returncode}: {lines[-1][:160] if lines else 'no output'}")

    def _run(self) -> None:
        """Worker loop on its own SQLite connection; never dies, never holds the caller lock."""
        conn = self._connect()
        try:
            while not self._stop.is_set():
                try:
                    worked = self._tick(conn)
                except Exception as exc:
                    self._log(f"worker error: {exc}", level="error")
                    worked = False
                if not worked:
                    self._stop.wait(POLL_SECONDS)
        finally:
            conn.close()

    def _tick(self, db: sqlite3.Connection) -> bool:
        now = _utc_now()
        delivery = db.execute(
            "SELECT d.artifact_id, d.target, d.destination, d.attempts FROM deliveries d"
            " JOIN artifacts a ON a.id = d.artifact_id"
            " WHERE d.state IN (?, ?) AND d.next_attempt <= ? AND a.state = ?"
            " ORDER BY d.next_attempt LIMIT 1",
            (TARGET_PENDING, TARGET_FAILED, time.time(), STATE_ARCHIVED),
        ).fetchone()
        if delivery is None:
            return False
        artifact = db.execute("SELECT rel_path, name FROM artifacts WHERE id=?", (delivery["artifact_id"],)).fetchone()
        local = self.ready_dir / artifact["rel_path"]
        try:
            self._upload(delivery["destination"], local, artifact["rel_path"])
        except Exception as exc:
            attempts = int(delivery["attempts"]) + 1
            delay = min(self.backoff_base * (2 ** min(attempts - 1, 16)), BACKOFF_CAP_SECONDS)
            db.execute(
                "UPDATE deliveries SET state=?, attempts=?, error=?, next_attempt=?, updated_at=?"
                " WHERE artifact_id=? AND target=?",
                (TARGET_FAILED, attempts, str(exc)[:200], time.time() + delay, now,
                 delivery["artifact_id"], delivery["target"]),
            )
            self._log(f"upload {delivery['target']} failed for {artifact['rel_path']} "
                      f"(attempt {attempts}, retry in {int(delay)}s): {exc}", level="error")
            return True
        db.execute("UPDATE deliveries SET state=?, attempts=attempts+1, error='', next_attempt=0, updated_at=?"
                   " WHERE artifact_id=? AND target=?", (TARGET_DONE, now, delivery["artifact_id"], delivery["target"]))
        self._log(f"uploaded {artifact['rel_path']} -> {delivery['target']}")
        return True

    # ---------------------------------------------------------------- status
    def status(self, limit: int = 50) -> dict:
        """JSON-safe snapshot: counts, enabled target names and recent items.

        The worker uses its own SQLite connection and never holds the caller
        lock, so status stays responsive while an upload runs.
        ``items[].targets`` maps target name -> ``pending`` | ``done`` | ``failed``.
        ``failed`` targets keep retrying with capped exponential backoff and
        become ``pending``-like again on their due time; ``failed_count`` is the
        number of artifacts with at least one such target.  Nothing is stranded.
        """
        limit = max(1, min(int(limit), MAX_STATUS_ITEMS))
        with self._write_lock:
            if self._db is None:
                return {"enabled": False, "root": str(self.root), "ready_count": 0, "pending_count": 0,
                        "failed_count": 0, "targets": self.enabled_targets(), "items": []}
            db = self._db
            rows = db.execute("SELECT * FROM artifacts ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
            counts = dict(db.execute("SELECT state, COUNT(*) FROM artifacts GROUP BY state").fetchall())
            pending = db.execute("SELECT COUNT(*) FROM deliveries WHERE state IN (?,?)",
                                 (TARGET_PENDING, TARGET_FAILED)).fetchone()[0]
            failed = db.execute("SELECT COUNT(DISTINCT artifact_id) FROM deliveries WHERE state=?",
                                (TARGET_FAILED,)).fetchone()[0]
            items = []
            for row in rows:
                targets = {d["target"]: d["state"] for d in
                           db.execute("SELECT target, state FROM deliveries WHERE artifact_id=?", (row["id"],))}
                items.append({
                    "id": row["id"],
                    "platform": row["platform"],
                    "anchor": row["anchor"],
                    "recorded_at": row["recorded_at"],
                    "name": row["name"],
                    "path": row["rel_path"],
                    "size": int(row["size"]),
                    "state": row["state"],
                    "route_rule": row["route_rule"],
                    "targets": targets,
                    "attempts": int(row["attempts"]),
                    "error": row["error"] or "",
                    "updated_at": row["updated_at"],
                })
            return {
                "enabled": self._started,
                "root": str(self.root),
                "ready_count": int(counts.get(STATE_ARCHIVED, 0)),
                "pending_count": int(pending),
                "failed_count": int(failed),
                "targets": self.enabled_targets(),
                "items": items,
            }

    def retry_failed(self) -> int:
        """Make every retrying delivery due immediately.  Returns how many."""
        with self._write_lock:
            cur = self._require_db().execute(
                "UPDATE deliveries SET next_attempt=0, updated_at=? WHERE state=?", (_utc_now(), TARGET_FAILED))
            return int(cur.rowcount or 0)
