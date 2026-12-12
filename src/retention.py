# -*- coding: utf-8 -*-
"""录播文件自动保留与清理策略引擎（支持试运行预览与安全执行）。

安全保证：
- 默认关闭（enabled=False），必须显式启用才会自动执行；
- 严格限定在 ``download_dir`` 内部且仅处理白名单音视频扩展名；
- 始终跳过最近 ``min_age_seconds``（默认 600 秒）内修改过的文件，防止误删仍在写入或转码中的视频；
- 删除后仅清理空的子目录，绝不删除 ``download_dir`` 根目录。
"""
from __future__ import annotations

import configparser
import datetime
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config_store import update_ini_options_locked
from .media_stream import VIDEO_CONTENT_TYPES

RETENTION_SECTION = "自动清理"
MIN_PROTECTED_AGE_SECONDS = 600.0  # 10 分钟保护窗口


@dataclass(frozen=True)
class RetentionPolicy:
    enabled: bool = False
    max_days: int = 0          # 0 表示不按天数限制
    max_gb: float = 0.0        # 0 表示不按目录体积限制
    interval_minutes: int = 30

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "max_days": self.max_days,
            "max_gb": self.max_gb,
            "interval_minutes": self.interval_minutes,
        }


def read_retention_policy(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
) -> RetentionPolicy:
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with lock:
        parser.read(config_path, encoding=encoding)

    def get_opt(key: str, default: str) -> str:
        if not parser.has_section(RETENTION_SECTION):
            return default
        key_lower = key.lower()
        for k, v in parser.items(RETENTION_SECTION):
            if k.lower() == key_lower:
                return (v or "").strip()
        return default

    enabled = get_opt("启用自动清理(是/否)", "否") == "是"
    try:
        max_days = max(0, int(get_opt("保留天数(0不限)", "0") or 0))
    except ValueError:
        max_days = 0
    try:
        max_gb = max(0.0, float(get_opt("最大占用空间GB(0不限)", "0") or 0))
    except ValueError:
        max_gb = 0.0
    try:
        interval_minutes = max(5, min(1440, int(get_opt("检查间隔(分钟)", "30") or 30)))
    except ValueError:
        interval_minutes = 30

    return RetentionPolicy(
        enabled=enabled,
        max_days=max_days,
        max_gb=round(max_gb, 2),
        interval_minutes=interval_minutes,
    )


def save_retention_policy(
    config_path: str,
    encoding: str,
    lock: threading.Lock,
    payload: Dict[str, Any],
) -> RetentionPolicy:
    current = read_retention_policy(config_path, encoding, lock)

    enabled = current.enabled
    if "enabled" in payload:
        val = payload["enabled"]
        enabled = val if isinstance(val, bool) else str(val).strip().lower() in ("true", "1", "是", "yes")

    max_days = current.max_days
    if "max_days" in payload:
        try:
            max_days = int(payload["max_days"])
        except (TypeError, ValueError):
            raise ValueError("保留天数必须是整数（0 表示不限）") from None
        if not 0 <= max_days <= 3650:
            raise ValueError("保留天数必须在 0 到 3650 之间")

    max_gb = current.max_gb
    if "max_gb" in payload:
        try:
            max_gb = round(float(payload["max_gb"]), 2)
        except (TypeError, ValueError):
            raise ValueError("最大占用空间(GB)必须是数字（0 表示不限）") from None
        if not 0.0 <= max_gb <= 100000.0:
            raise ValueError("最大占用空间(GB)必须在 0 到 100000 之间")

    interval_minutes = current.interval_minutes
    if "interval_minutes" in payload:
        try:
            interval_minutes = int(payload["interval_minutes"])
        except (TypeError, ValueError):
            raise ValueError("检查间隔(分钟)必须是整数") from None
        if not 5 <= interval_minutes <= 1440:
            raise ValueError("检查间隔(分钟)必须在 5 到 1440 之间")

    updates = {
        RETENTION_SECTION: {
            "启用自动清理(是/否)": "是" if enabled else "否",
            "保留天数(0不限)": str(max_days),
            "最大占用空间GB(0不限)": str(max_gb),
            "检查间隔(分钟)": str(interval_minutes),
        }
    }
    with lock:
        update_ini_options_locked(config_path, encoding, updates)

    return RetentionPolicy(
        enabled=enabled,
        max_days=max_days,
        max_gb=max_gb,
        interval_minutes=interval_minutes,
    )


def _scan_media_files(download_dir: str) -> List[Dict[str, Any]]:
    base = Path(download_dir).resolve()
    if not base.is_dir():
        return []
    entries: List[Dict[str, Any]] = []
    for root, _dirs, files in os.walk(base):
        for filename in files:
            ext = os.path.splitext(filename)[1].lower()
            if ext not in VIDEO_CONTENT_TYPES:
                continue
            full_path = (Path(root) / filename).resolve()
            if not full_path.is_relative_to(base) or not full_path.is_file():
                continue
            try:
                st = full_path.stat()
            except OSError:
                continue
            rel_path = full_path.relative_to(base).as_posix()
            entries.append({
                "full_path": full_path,
                "path": rel_path,
                "filename": filename,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
    # 最旧的文件排在最前面
    entries.sort(key=lambda item: item["mtime"])
    return entries


def plan_retention_cleanup(
    download_dir: Optional[str],
    policy: RetentionPolicy,
    *,
    now: Optional[float] = None,
    min_age_seconds: float = MIN_PROTECTED_AGE_SECONDS,
) -> Dict[str, Any]:
    """计算在当前策略下将被清理的候选项（只读不删，供预览与执行共用）。"""
    if not download_dir or not os.path.isdir(download_dir):
        return {
            "policy": policy.to_dict(),
            "total_files": 0,
            "total_gb": 0.0,
            "candidate_count": 0,
            "reclaim_mb": 0.0,
            "reclaim_gb": 0.0,
            "candidates": [],
        }

    now_ts = time.time() if now is None else float(now)
    files = _scan_media_files(download_dir)
    total_bytes = sum(f["size"] for f in files)
    cutoff_ts = now_ts - policy.max_days * 86400.0 if policy.max_days > 0 else None
    max_bytes = int(policy.max_gb * (1024 ** 3)) if policy.max_gb > 0 else 0

    selected_paths: Dict[str, str] = {}
    remaining_bytes = total_bytes

    # 规则 1：按保留天数清理过期文件
    if cutoff_ts is not None:
        for item in files:
            if (now_ts - item["mtime"]) < min_age_seconds:
                continue
            if item["mtime"] < cutoff_ts:
                selected_paths[item["path"]] = f"超过保留天数({policy.max_days}天)"
                remaining_bytes -= item["size"]

    # 规则 2：按目录最大占用空间清理最旧文件
    if max_bytes > 0 and remaining_bytes > max_bytes:
        for item in files:
            if remaining_bytes <= max_bytes:
                break
            if item["path"] in selected_paths:
                continue
            if (now_ts - item["mtime"]) < min_age_seconds:
                continue
            selected_paths[item["path"]] = f"超出目录上限({policy.max_gb}GB)"
            remaining_bytes -= item["size"]

    candidates = []
    reclaim_bytes = 0
    for item in files:
        reason = selected_paths.get(item["path"])
        if not reason:
            continue
        reclaim_bytes += item["size"]
        candidates.append({
            "path": item["path"],
            "filename": item["filename"],
            "size": item["size"],
            "size_mb": round(item["size"] / 1024 / 1024, 2),
            "modified": datetime.datetime.fromtimestamp(item["mtime"]).isoformat(timespec="seconds"),
            "reason": reason,
        })

    return {
        "policy": policy.to_dict(),
        "total_files": len(files),
        "total_gb": round(total_bytes / (1024 ** 3), 2),
        "candidate_count": len(candidates),
        "reclaim_mb": round(reclaim_bytes / (1024 ** 2), 2),
        "reclaim_gb": round(reclaim_bytes / (1024 ** 3), 2),
        "candidates": candidates,
    }


def execute_retention_cleanup(
    download_dir: Optional[str],
    policy: RetentionPolicy,
    *,
    now: Optional[float] = None,
    min_age_seconds: float = MIN_PROTECTED_AGE_SECONDS,
    logger: Any = None,
) -> Dict[str, Any]:
    """按策略安全执行清理，并返回清理结果统计。"""
    plan = plan_retention_cleanup(
        download_dir,
        policy,
        now=now,
        min_age_seconds=min_age_seconds,
    )
    if not download_dir or not plan["candidates"]:
        return {
            **plan,
            "deleted_count": 0,
            "freed_mb": 0.0,
            "freed_gb": 0.0,
            "errors": [],
        }

    base = Path(download_dir).resolve()
    deleted_count = 0
    freed_bytes = 0
    errors: List[Dict[str, str]] = []

    for cand in plan["candidates"]:
        target = (base / cand["path"]).resolve()
        if target == base or not target.is_relative_to(base):
            continue
        if target.suffix.lower() not in VIDEO_CONTENT_TYPES:
            continue
        try:
            if target.is_file():
                target.unlink()
                deleted_count += 1
                freed_bytes += int(cand["size"])
                parent = target.parent
                while parent != base and parent.is_relative_to(base):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        except OSError as exc:
            errors.append({"path": cand["path"], "error": str(exc)})

    freed_mb = round(freed_bytes / (1024 ** 2), 2)
    freed_gb = round(freed_bytes / (1024 ** 3), 2)
    if logger and deleted_count > 0:
        logger.info(f"[自动清理] 已清理 {deleted_count} 个旧录播文件，释放空间 {freed_gb} GB ({freed_mb} MB)")

    return {
        **plan,
        "deleted_count": deleted_count,
        "freed_mb": freed_mb,
        "freed_gb": freed_gb,
        "errors": errors,
    }
