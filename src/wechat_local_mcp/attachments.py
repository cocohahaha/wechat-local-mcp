"""Locate the videos and documents WeChat has saved on this computer.

WeChat 4.x keeps them in plain form under the account directory:
``msg/video/<YYYY-MM>/<id>.mp4`` and ``msg/file/<YYYY-MM>/<name>``. A file is
only there after the desktop client has downloaded it, so "not downloaded" is
an ordinary answer, not an error. Nothing here writes to WeChat's directories.
"""

from __future__ import annotations

from datetime import datetime
import glob
import os
from pathlib import Path
import re
import shutil
from typing import Any, Iterable


_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
NOT_DOWNLOADED_VIDEO = "这个视频还没有下载到本机；在电脑微信里点开播放一次后再取。"
NOT_DOWNLOADED_FILE = "这个文件还没有下载到本机；在电脑微信里点开下载后再取。"


def month_dirs(root: Path, timestamp: int) -> list[Path]:
    """Month directories under ``root``, the message's own month first."""
    try:
        months = [entry.name for entry in os.scandir(root) if entry.is_dir() and _MONTH_RE.match(entry.name)]
    except OSError:
        return []
    moment = datetime.fromtimestamp(timestamp)
    target = moment.year * 12 + moment.month

    def distance(name: str) -> tuple[int, str]:
        year, month = name.split("-")
        return abs(int(year) * 12 + int(month) - target), name

    return [root / name for name in sorted(months, key=distance)]


def safe_name(name: Any) -> str | None:
    """A bare file name, or None for anything that could leave its directory."""
    text = str(name or "").strip()
    if not text or text in (".", "..") or "/" in text or "\\" in text or "\x00" in text:
        return None
    return text


def locate_video(account: Path, timestamp: int, details: dict[str, Any]) -> dict[str, Any]:
    identifiers = [
        value for value in (details.get("file_id"), details.get("md5"))
        if value and re.fullmatch(r"[0-9a-f]{32}", str(value))
    ]
    if not identifiers:
        return {"status": "unavailable", "error": "这条视频消息没有本地文件名。"}
    thumbnail: Path | None = None
    for directory in month_dirs(account / "msg" / "video", timestamp):
        for identifier in identifiers:
            for suffix in (".mp4", "_raw.mp4"):
                candidate = directory / f"{identifier}{suffix}"
                if candidate.is_file():
                    return {"status": "ok", "path": str(candidate), "size_bytes": candidate.stat().st_size}
            if thumbnail is None:
                for suffix in ("_thumb.jpg", ".jpg"):
                    candidate = directory / f"{identifier}{suffix}"
                    if candidate.is_file():
                        thumbnail = candidate
                        break
    result: dict[str, Any] = {"status": "not_downloaded", "error": NOT_DOWNLOADED_VIDEO}
    if thumbnail is not None:
        result["thumbnail"] = str(thumbnail)
    return result


def _numbered(directory: Path, name: str) -> Iterable[Path]:
    """``report.pdf`` is saved as ``report(1).pdf`` when the name is taken."""
    stem, extension = os.path.splitext(name)
    pattern = f"{glob.escape(stem)}([0-9]*){glob.escape(extension)}"
    return (path for path in directory.glob(pattern) if path.is_file())


def locate_file(account: Path, timestamp: int, details: dict[str, Any]) -> dict[str, Any]:
    names: list[str] = []
    for value in [*(details.get("saved_names") or []), details.get("name")]:
        name = safe_name(value)
        if name and name not in names:
            names.append(name)
    if not names:
        return {"status": "unavailable", "error": "这条文件消息没有文件名。"}
    expected = details.get("size_bytes")
    by_name: Path | None = None
    for directory in month_dirs(account / "msg" / "file", timestamp):
        for name in names:
            exact = directory / name
            candidates = ([exact] if exact.is_file() else []) + list(_numbered(directory, name))
            for candidate in candidates:
                size = candidate.stat().st_size
                if expected and size == expected:
                    return {"status": "ok", "path": str(candidate), "size_bytes": size, "matched": "name_and_size"}
                if by_name is None and candidate == exact:
                    by_name = candidate
    if by_name is not None:
        # Same name, different size: usually an edited or re-sent copy. Say so.
        result = {"status": "ok", "path": str(by_name), "size_bytes": by_name.stat().st_size, "matched": "name"}
        if expected:
            result["expected_size_bytes"] = expected
        return result
    return {"status": "not_downloaded", "error": NOT_DOWNLOADED_FILE}


def copy_into(source: Path, directory: Path, name: str) -> tuple[Path, bool]:
    """Copy ``source`` to ``directory/name``; returns (path, created)."""
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", name).strip() or "attachment"
    destination = directory / cleaned
    if destination.exists():
        return destination, False
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    return destination, True
