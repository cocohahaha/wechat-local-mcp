"""Keep the decrypted snapshot current without the caller having to ask.

Reading tools call :func:`ensure_fresh` first. It runs the same incremental,
read-only sync as ``wechat_sync`` at most once per interval and returns a
small report that is attached to every answer, so a stale or incomplete
snapshot is visible instead of silently producing partial results.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from .config import account_dir, load_keys, paths
from .crypto import sync_databases

DEFAULT_INTERVAL_SECONDS = 60.0
AUTO_SYNC_PROFILE = "media"  # contacts, messages, voice and sticker captions

_lock = threading.Lock()
_state: dict[str, Any] = {"checked_at": 0.0, "report": None, "target": None}


def auto_sync_interval() -> float | None:
    """Seconds between automatic syncs; None when switched off."""
    raw = os.environ.get("WECHAT_AUTO_SYNC_SECONDS", "").strip().casefold()
    if raw in ("off", "false", "no", "0"):
        return None
    if not raw:
        return DEFAULT_INTERVAL_SECONDS
    try:
        return max(float(raw), 0.0) or None
    except ValueError:
        return DEFAULT_INTERVAL_SECONDS


def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """The parts of a sync result a reader needs to judge completeness."""
    skipped = list(result.get("skipped_no_key") or [])
    failed = [
        {"file": item.get("file"), "code": item.get("code")}
        for item in result.get("failed") or []
    ]
    report: dict[str, Any] = {
        "auto_sync": True,
        "complete": not skipped and not failed,
        "updated": list(result.get("decrypted") or []),
    }
    if skipped:
        report["skipped_no_key"] = skipped
    if failed:
        report["failed"] = failed
    missing_chats = [name for name in skipped if name.startswith("message/message_")]
    if missing_chats:
        report["warning"] = (
            "聊天记录不完整：" + "、".join(missing_chats) + " 没有密钥，这些分片里的消息读不到。"
            "运行 scripts/capture_keys.py 重新捕获密钥后再读。"
        )
    elif skipped:
        report["warning"] = "这些库没有密钥，对应内容读不到：" + "、".join(skipped)
    elif failed:
        report["warning"] = (
            "有数据库这次没能同步（微信正在写入时会这样），读到的是上一次的快照；稍后重试。"
        )
    return report


def ensure_fresh(force: bool = False) -> dict[str, Any]:
    """Sync when the last check is older than the interval. Never raises."""
    interval = auto_sync_interval()
    if interval is None:
        return {"auto_sync": False, "reason": "disabled"}
    located = paths()
    target = str(located.decrypted_dir)
    with _lock:
        now = time.monotonic()
        report = _state["report"]
        if (not force and report is not None and _state["target"] == target
                and now - _state["checked_at"] < interval):
            return report | {"checked_seconds_ago": round(now - _state["checked_at"], 1)}
        account = account_dir(located.container)
        if account is None:
            report = {"auto_sync": False, "reason": "account_not_found"}
        elif not located.keys_file.exists():
            report = {"auto_sync": False, "reason": "keys_file_missing"}
        else:
            try:
                result = sync_databases(
                    account / "db_storage", load_keys(located.keys_file),
                    located.decrypted_dir, profile=AUTO_SYNC_PROFILE,
                )
                report = summarize(result) | {"sync_seconds": result.get("elapsed_seconds")}
            except RuntimeError as exc:
                # Another process holds the sync lock: its result is as good as ours.
                report = {"auto_sync": True, "complete": None, "note": str(exc)}
            except (OSError, ValueError) as exc:
                report = {
                    "auto_sync": True, "complete": False, "error": str(exc),
                    "warning": "自动同步失败，读到的是上一次的快照。运行 wechat_sync 查看原因。",
                }
        _state.update(checked_at=time.monotonic(), report=report, target=target)
        return report | {"checked_seconds_ago": 0.0}


def reset() -> None:
    """Forget the last check (used by ``wechat_sync`` and by tests)."""
    with _lock:
        _state.update(checked_at=0.0, report=None, target=None)
