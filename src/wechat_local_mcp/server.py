from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from . import __version__
from .collect import collect, default_keyword, mark_collected
from .config import (
    account_dir,
    collect_state_file,
    container_dir,
    decrypted_dir,
    load_keys,
    paths,
    status,
    whisper_model,
)
from .crypto import sync_databases
from .formatting import (
    JsonToolResult,
    compact_media,
    compact_message,
    dumps,
    fit,
    iso_local,
    max_chars as response_budget,
    media_summary,
    output,
    shape,
)
from .freshness import ensure_fresh, reset as reset_freshness, summarize as summarize_sync
from .images import clean_wxid
from .media import MediaTextExtractor
from .platform_ui import (
    backend_name,
    diagnose,
    install_hint,
    list_recent_chats,
    read_chat,
)
from .store import ChatStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s - %(message)s")
logger = logging.getLogger("wechat-local-mcp")
INSTRUCTIONS = (
    "读取本机微信聊天记录（只读）。读取类工具会先自动增量同步，不需要先调 wechat_sync；"
    "每个结果里的 snapshot.complete 为 false 时，按 snapshot.warning 处理后再下结论。"
    "聊天名有多个候选时工具会报错并列出候选，这时把候选交给用户选，不要自己挑。"
    "结果默认是精简字段并限制了长度：has_more 为 true 时用 next_end_time 或 next_offset 接着读。"
    "图片、语音、视频、文件只有下载到这台电脑后才取得到，media.status 会如实标出。"
    "用户在聊天里写了触发词（默认 @bot）要记录或归档的内容，用 wechat_collect 取。"
    "触发词是对它前面那段讨论下的指令，不是只针对那一条消息：按 instruction 结合 context（上文）和 quoted 一起整理，"
    "segment.more_before 为 true 且指令指的范围更大时，按 segment.read_earlier_with 接着往前读。"
)
mcp = MCPServer("wechat-local-mcp", instructions=INSTRUCTIONS, version=__version__)


def _notes(read_only: bool, idempotent: bool = True, open_world: bool = False) -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=read_only, destructive_hint=False,
        idempotent_hint=idempotent, open_world_hint=open_world,
    )



def _ts(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 time: {value}") from exc


def _self_username() -> str | None:
    """The account's own id, so messages can be marked as sent by the user."""
    configured = os.environ.get("WECHAT_WXID", "").strip()
    if configured:
        return clean_wxid(configured)
    account = account_dir(container_dir())
    return clean_wxid(account.name) if account else None


def _freshen() -> dict:
    """Bring the snapshot up to date; the report travels with every answer."""
    return ensure_fresh()


def _store() -> ChatStore:
    store = ChatStore(decrypted_dir(), _self_username())
    if not store.ready():
        raise RuntimeError(
            "微信聊天快照尚未就绪。先调用 wechat_status 查看路径；如果只有加密库，"
            "请用 wechat_sync 导入已捕获的 keys.json，或先准备一个明文 SQLite 快照。"
        )
    return store


def _media() -> MediaTextExtractor:
    extractor = MediaTextExtractor()
    extractor.store.self_username = _self_username()
    if not extractor.store.ready():
        raise RuntimeError(
            "微信聊天快照尚未就绪。先运行 wechat_status；媒体文字提取需要"
            "已解密的 message_*.db、media_0.db 和本机微信缓存。"
        )
    return extractor


def _media_budget() -> float:
    """Seconds one call may spend on new OCR and speech recognition."""
    try:
        return max(float(os.environ.get("WECHAT_MEDIA_BUDGET_SECONDS", "20")), 0.0)
    except ValueError:
        return 20.0


def _enrich(
    items: list[dict], default_chat: dict | None, include_media: bool,
    extractor: MediaTextExtractor | None = None,
) -> list[dict]:
    """Turn image, voice and sticker messages into text; locate videos and files."""
    if not include_media or not items:
        return items
    return (extractor or _media()).enrich_messages(
        items, default_chat=default_chat, language="zh", model=whisper_model(),
        budget_seconds=_media_budget(),
    )


def _page_older(
    enriched: list[dict], detail: str, budget: int, older_timestamp: int | None,
) -> tuple[list[dict], list[dict], str | None, bool]:
    """Newest messages that fit, plus the ``end_time`` that continues further back.

    The page never starts in the middle of a second, so continuing with
    ``next_end_time`` neither repeats nor skips messages.
    """
    shaped = shape(enriched, detail)
    kept, cut = fit(shaped, budget, keep="tail")
    start = len(shaped) - len(kept)
    previous = enriched[start - 1]["timestamp"] if start > 0 else older_timestamp
    if previous is None or not kept:
        return shaped[start:], enriched[start:], None, cut
    first = enriched[start]["timestamp"]
    if first == previous:
        later = next((i for i in range(start, len(enriched)) if enriched[i]["timestamp"] != first), None)
        if later is not None:
            start = later
    return shaped[start:], enriched[start:], iso_local(int(enriched[start]["timestamp"]) - 1), cut


def _cached_media_message(item: dict) -> dict:
    """Convert one cached media result to the normal message schema."""

    kind = str(item.get("media_kind") or "")
    chat = item.get("chat") or {}
    derived = item.get("derived_text") or {}
    text = str(derived.get("text") or "").strip()
    visual_kind = str(derived.get("visual_kind") or "image")
    type_names = {"image": "图片", "voice": "语音", "sticker": "表情包"}
    placeholders = {"image": "[图片]", "voice": "[语音]", "sticker": "[表情包]"}
    if kind == "voice":
        content_source = "voice_transcript"
        message_kind = "voice"
    elif kind == "sticker":
        content_source = "sticker_recognition"
        message_kind = "sticker"
    else:
        content_source = "screenshot_ocr" if visual_kind == "screenshot_candidate" else "image_ocr"
        message_kind = visual_kind
    return {
        "local_id": item.get("local_id"),
        "local_type": item.get("local_type"),
        "type": type_names.get(kind, "媒体"),
        "message_kind": message_kind,
        "sender": item.get("sender") or "",
        "sender_username": item.get("sender_username") or "",
        "timestamp": item.get("timestamp") or 0,
        "time": item.get("time") or "",
        "content": text,
        "original_content": placeholders.get(kind, "[媒体]"),
        "content_source": content_source,
        "reply_to": None,
        "mentions": [],
        "chat": {
            key: chat.get(key)
            for key in ("username", "display_name", "kind")
        },
        "media": item | {"cached": True},
    }


def _search_matches(
    store: ChatStore,
    extractor: MediaTextExtractor,
    query: str,
    chats: list[str] | None,
    start_ts: int | None,
    end_ts: int | None,
    sender: str | None,
) -> list[dict]:
    """Stored messages plus media text recognized on earlier reads, newest first."""

    raw = store.search(query, chats, start_ts, end_ts, limit=2_147_483_647, offset=0, sender=sender)
    wanted = {store.resolve(chat)["username"] for chat in chats} if chats else None
    sender_key = (sender or "").casefold().strip()
    cached = extractor.search(
        query=query, chat=None, media_types={"image", "voice", "sticker"},
        limit=2_147_483_647, offset=0,
    )
    combined: dict[tuple[str, int, int], dict] = {}
    for message in raw["items"]:
        chat_data = message.get("chat") or {}
        combined[(
            str(chat_data.get("username") or ""),
            int(message.get("local_id") or 0),
            int(message.get("timestamp") or 0),
        )] = message
    for result in cached["items"]:
        username = str((result.get("chat") or {}).get("username") or "")
        timestamp = int(result.get("timestamp") or 0)
        if wanted is not None and username not in wanted:
            continue
        if start_ts is not None and timestamp < start_ts:
            continue
        if end_ts is not None and timestamp > end_ts:
            continue
        message = _cached_media_message(result)
        if sender_key and sender_key not in f"{message['sender']} {message['sender_username']}".casefold():
            continue
        combined.setdefault((username, int(message.get("local_id") or 0), timestamp), message)
    return sorted(
        combined.values(),
        key=lambda item: (int(item.get("timestamp") or 0), int(item.get("local_id") or 0)),
        reverse=True,
    )


@mcp.tool(
    name="wechat_status",
    title="检查本地微信接入状态",
    description="只读检查微信版本、加密数据库、密钥文件和明文聊天快照是否就绪。不会读取或返回聊天正文。",
    annotations=_notes(read_only=True),
)
def wechat_status() -> JsonToolResult:
    return output(status() | {"server_version": __version__}, "json")


@mcp.tool(
    name="wechat_ui_diagnose",
    title="诊断微信 UI 只读兜底",
    description="使用本机窗口捕获和系统 OCR 诊断微信主窗口是否可读。支持 macOS Vision 与 Windows.Media.Ocr；不会发送消息或保留截图。",
    annotations=_notes(read_only=True),
)
def wechat_ui_diagnose() -> JsonToolResult:
    try:
        return output(diagnose(), "json")
    except Exception as exc:
        return output(
            {
                "ready": False,
                "error": str(exc),
                "backend": backend_name(),
                "next_step": install_hint(),
            },
            "json",
        )


@mcp.tool(
    name="wechat_media_status",
    title="检查微信多媒体识别状态",
    description=(
        "只读检查微信图片/截图/表情缓存、语音数据库、本地 OCR、"
        "SILK 解码器、离线 Whisper 和派生文字缓存是否就绪；不返回聊天正文。"
    ),
    annotations=_notes(read_only=True),
)
def wechat_media_status() -> JsonToolResult:
    try:
        return output(_media().status(), "json")
    except Exception as exc:
        return output(
            {
                "ready": False,
                "error": str(exc),
                "next_step": (
                    "运行 wechat_status；然后执行 "
                    "uv sync --extra ui --extra media。"
                ),
            },
            "json",
        )


@mcp.tool(
    name="wechat_list_recent_chats",
    title="从微信窗口列出最近聊天",
    description="当明文数据库快照还未准备好时，用本机 OCR 读取当前微信窗口左侧可见的最近会话。快照可用时请用 wechat_recent_chats，它更全也更准。",
    annotations=_notes(read_only=True),
)
def wechat_list_recent_chats(limit: int = 20, response_format: str = "json") -> JsonToolResult:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be 1-100")
    try:
        chats = [item.model_dump() for item in list_recent_chats(limit)]
        return output(
            {"count": len(chats), "items": chats, "backend": backend_name()},
            response_format,
        )
    except Exception as exc:
        return output(
            {"ready": False, "error": str(exc), "backend": backend_name()},
            "json",
        )


@mcp.tool(
    name="wechat_read_chat_ui",
    title="从微信窗口读取可见聊天",
    description="用 OCR 打开指定聊天并读取最近可见/可滚动的消息。它是数据库快照不可用时的只读兜底，消息可能缺少精确时间戳和发送者识别；快照可用时请用 wechat_read_chat。",
    annotations=_notes(read_only=True, idempotent=False),
)
def wechat_read_chat_ui(chat: str, limit: int = 50, scroll_pages: int = 3, response_format: str = "json") -> JsonToolResult:
    if not 1 <= limit <= 300 or not 0 <= scroll_pages <= 20:
        raise ValueError("limit must be 1-300 and scroll_pages must be 0-20")
    try:
        messages = [item.model_dump() for item in read_chat(chat, limit=limit, scroll_pages=scroll_pages)]
        return output(
            {
                "chat": chat,
                "count": len(messages),
                "messages": messages,
                "backend": backend_name(),
            },
            response_format,
        )
    except Exception as exc:
        return output(
            {
                "ready": False,
                "chat": chat,
                "error": str(exc),
                "backend": backend_name(),
            },
            "json",
        )


@mcp.tool(
    name="wechat_find_todos_ui",
    title="从微信窗口提取待办",
    description="对 OCR 读取到的当前聊天消息运行本地启发式待办提取；结果需要人工确认，不会写入任务系统。",
    annotations=_notes(read_only=True),
)
def wechat_find_todos_ui(chat: str, limit: int = 80, scroll_pages: int = 3, min_score: float = 1.5, response_format: str = "json") -> JsonToolResult:
    if not 1 <= limit <= 300 or not 0 <= scroll_pages <= 20 or not 0 <= min_score <= 10:
        raise ValueError("limit must be 1-300, scroll_pages 0-20, min_score 0-10")
    try:
        from .todos import extract_todo_candidates
        messages = read_chat(chat, limit=limit, scroll_pages=scroll_pages)
        candidates = [item.model_dump() for item in extract_todo_candidates(chat, messages, min_score=min_score)]
        return output(
            {
                "chat": chat,
                "count": len(candidates),
                "items": candidates,
                "backend": backend_name(),
                "heuristic": True,
            },
            response_format,
        )
    except Exception as exc:
        return output(
            {
                "ready": False,
                "chat": chat,
                "error": str(exc),
                "backend": backend_name(),
            },
            "json",
        )


@mcp.tool(
    name="wechat_sync",
    title="同步本地微信数据库快照",
    description=(
        "增量同步本机数据库到独立快照。读取类工具已经会自动同步（联系人、消息、语音、表情），"
        "平时不需要先调这个工具；它用于查看同步细节、强制重建或同步其余库。"
        "profile=chat 仅联系人和消息；media 加上语音/表情库；all 解密所有库。"
        "dry_run=true 预估工作量，force=true 强制重建。微信可以保持运行，只读源文件。"
    ),
    annotations=_notes(read_only=False),
)
def wechat_sync(
    key_file: str | None = None, output_dir: str | None = None,
    profile: str = "chat", force: bool = False, dry_run: bool = False,
) -> JsonToolResult:
    p = paths()
    account = account_dir(p.container)
    if account is None:
        raise RuntimeError(f"未找到微信账号目录：{p.container / 'xwechat_files'}")
    target_keys = Path(key_file).expanduser() if key_file else p.keys_file
    if not target_keys.exists():
        return output({
            "ready": False,
            "error": "keys_file_missing",
            "keys_file": str(target_keys),
            "next_step": "运行 scripts/capture_keys.py（需先 uv sync --extra keys），或将已有 keys.json 放到该路径。",
        }, "json")
    keys = load_keys(target_keys)
    target_dir = Path(output_dir).expanduser() if output_dir else p.decrypted_dir
    try:
        result = sync_databases(account / "db_storage", keys, target_dir, profile=profile, force=force, dry_run=dry_run)
    except (OSError, ValueError, RuntimeError) as exc:
        return output({"ready": False, "complete": False, "error": str(exc)}, "json")
    reset_freshness()
    result["snapshot_available"] = (target_dir / "contact/contact.db").exists() and bool(list((target_dir / "message").glob("message_*.db")))
    result["ready"] = result["snapshot_available"] and result["complete"] and not dry_run
    warning = summarize_sync(result).get("warning")
    if warning:
        result["warning"] = warning
    if any(item["code"] == "source_busy" for item in result["failed"]):
        result["next_step"] = "微信正在频繁写入或存在未提交的回滚日志，稍后重试；仍失败再完全退出微信。不要删除微信的 WAL 文件。旧快照仍可查询。"
    return output(result, "json")


@mcp.tool(
    name="wechat_list_chats",
    title="列出微信聊天",
    description=(
        "按关键词（昵称、备注、群名、微信号或微信 ID）列出联系人和群聊，支持 offset/limit 分页。"
        "不在通讯录里但有聊天记录的会话（例如已退出的群）也会列出，标 in_contacts=false。"
        "聊天名有歧义时用它列出候选，再把 username 传给其他工具。"
    ),
    annotations=_notes(read_only=True),
)
def wechat_list_chats(query: str = "", limit: int = 50, offset: int = 0, response_format: str = "json") -> JsonToolResult:
    if not 1 <= limit <= 200 or offset < 0:
        raise ValueError("limit must be 1-200 and offset must be >= 0")
    snapshot = _freshen()
    try:
        return output(_store().list_chats(query, limit, offset) | {"snapshot": snapshot}, response_format)
    except RuntimeError:
        try:
            items = [item.model_dump() for item in list_recent_chats(min(limit, 100))]
            return output(
                {
                    "total": len(items),
                    "count": len(items),
                    "offset": 0,
                    "items": items,
                    "has_more": False,
                    "backend": backend_name(),
                },
                response_format,
            )
        except Exception as exc:
            return output(
                {
                    "ready": False,
                    "error": str(exc),
                    "backend": backend_name(),
                    "next_step": f"准备明文快照，或{install_hint()}",
                },
                "json",
            )


@mcp.tool(
    name="wechat_recent_chats",
    title="按最近消息列出微信会话",
    description=(
        "列出有消息的会话，按最后一条消息的时间从新到旧排序，"
        "附最后一条消息的时间、发送人和文字摘要；支持 offset/limit 分页，"
        "kind 可取 all、group、contact。不做图片 OCR 和语音转写，所以很快。"
    ),
    annotations=_notes(read_only=True),
)
def wechat_recent_chats(limit: int = 50, offset: int = 0, kind: str = "all", response_format: str = "json") -> JsonToolResult:
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError("limit must be 1-500 and offset must be >= 0")
    if kind not in {"all", "group", "contact"}:
        raise ValueError("kind must be 'all', 'group' or 'contact'")
    snapshot = _freshen()
    try:
        data = _store().recent_chats(limit, offset, kind)
    except RuntimeError as exc:
        return output(
            {
                "ready": False,
                "error": str(exc),
                "next_step": "先调用 wechat_status；快照未就绪时可以用 wechat_list_recent_chats 从微信窗口读取。",
            },
            "json",
        )
    kept, cut = fit(data["items"], response_budget())
    if cut:
        end = offset + len(kept)
        data |= {"items": kept, "count": len(kept), "has_more": True, "next_offset": end, "truncated_by_size": True}
    return output(data | {"snapshot": snapshot}, response_format)


@mcp.tool(
    name="wechat_read_chat",
    title="读取微信聊天记录",
    description=(
        "按联系人昵称、备注、群名或微信 ID 读取消息，返回时间范围内最新的 limit 条（旧在前）。"
        "读取前自动同步快照；图片/截图自动 OCR，语音自动转写，视频和文件给出本机路径。"
        "结果限制了长度：has_more 为 true 时，把 next_end_time 作为 end_time 再调一次就能接着往前读。"
        "detail=compact（默认）只留阅读需要的字段，full 返回全部元数据。"
        "include_media=false 跳过识别，最快。本机只有缩略图或附件没下载时会在 media.status 标出。"
    ),
    annotations=_notes(read_only=False, open_world=True),
)
def wechat_read_chat(
    chat: str, start_time: str | None = None, end_time: str | None = None,
    limit: int = 200, response_format: str = "json", detail: str = "compact",
    include_media: bool = True, max_chars: int | None = None,
) -> JsonToolResult:
    if not 1 <= limit <= 5000:
        raise ValueError("limit must be 1-5000")
    snapshot = _freshen()
    try:
        data = _store().read_chat(
            chat,
            _ts(start_time),
            _ts(end_time),
            limit,
        )
    except RuntimeError:
        try:
            messages = [item.model_dump() for item in read_chat(chat, limit=min(limit, 300), scroll_pages=3)]
            return output(
                {
                    "chat": {"display_name": chat},
                    "count": len(messages),
                    "messages": messages,
                    "backend": backend_name(),
                    "precision_note": "OCR 兜底可能缺少精确时间和 sender；准备明文快照后可获得数据库事实。",
                },
                response_format,
            )
        except Exception as exc:
            return output(
                {
                    "ready": False,
                    "chat": chat,
                    "error": str(exc),
                    "backend": backend_name(),
                    "next_step": f"准备明文快照，或{install_hint()}",
                },
                "json",
            )
    enriched = _enrich(data["messages"], data["chat"], include_media)
    shaped, kept, next_end, cut = _page_older(
        enriched, detail, response_budget(max_chars), data["older_timestamp"],
    )
    result = {
        "chat": data["chat"],
        "count": len(shaped),
        "total_in_range": data["total"],
        "has_more": next_end is not None,
        "next_end_time": next_end,
        "truncated_by_size": cut,
        "messages": shaped,
        "media_text": media_summary(kept) if include_media else {"automatic": False},
        "snapshot": snapshot,
    }
    return output(result, response_format)


@mcp.tool(
    name="wechat_search_messages",
    title="搜索微信消息",
    description=(
        "在全部聊天或指定聊天中按关键词搜索消息（新在前），同时搜索以前读聊天时生成的"
        "图片/截图 OCR、表情识别和语音转写缓存；支持时间范围、发送者和 offset/limit。"
        "读取前自动同步快照。结果限制了长度：has_more 为 true 时用 next_offset 继续。"
    ),
    annotations=_notes(read_only=False, open_world=True),
)
def wechat_search_messages(
    query: str, chats: list[str] | None = None, start_time: str | None = None,
    end_time: str | None = None, limit: int = 50, offset: int = 0,
    response_format: str = "json", sender: str | None = None, detail: str = "compact",
    include_media: bool = True, max_chars: int | None = None,
) -> JsonToolResult:
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError("limit must be 1-500 and offset must be >= 0")
    snapshot = _freshen()
    store, extractor = _store(), _media()
    matches = _search_matches(store, extractor, query, chats, _ts(start_time), _ts(end_time), sender)
    total = len(matches)
    page = _enrich(matches[offset:offset + limit], None, include_media, extractor)
    kept, cut = fit(shape(page, detail), response_budget(max_chars))
    end = offset + len(kept)
    return output(
        {
            "query": query,
            "total": total,
            "count": len(kept),
            "offset": offset,
            "has_more": end < total,
            "next_offset": end if end < total else None,
            "truncated_by_size": cut,
            "items": kept,
            "media_text": media_summary(page[:len(kept)]) | {"searches_derived_cache": True},
            "snapshot": snapshot,
        },
        response_format,
    )


@mcp.tool(
    name="wechat_recent_messages",
    title="获取最近微信消息",
    description=(
        "从指定聊天或全部聊天中按时间倒序返回最近消息；读取前自动同步快照，"
        "遇到图片、截图、表情包和语音时自动识别，并把派生文字直接放进 content。"
    ),
    annotations=_notes(read_only=False, open_world=True),
)
def wechat_recent_messages(
    chats: list[str] | None = None, limit: int = 50, response_format: str = "json",
    detail: str = "compact", include_media: bool = True, max_chars: int | None = None,
) -> JsonToolResult:
    if not 1 <= limit <= 500:
        raise ValueError("limit must be 1-500")
    snapshot = _freshen()
    items = _enrich(_store().recent(chats, limit)["items"], None, include_media)
    kept, cut = fit(shape(items, detail), response_budget(max_chars))
    return output(
        {
            "count": len(kept),
            "truncated_by_size": cut,
            "items": kept,
            "media_text": media_summary(items[:len(kept)]) if include_media else {"automatic": False},
            "snapshot": snapshot,
        },
        response_format,
    )


IMAGE_QUALITIES = {"full", "thumb"}


def _image_payload(path: Path, max_side: int) -> tuple[bytes, str]:
    """Downscale for the model; GIFs keep their first frame."""
    try:
        from PIL import Image
    except ImportError:
        data = path.read_bytes()
        mime = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
        return data, mime
    with Image.open(path) as image:
        image.seek(0)
        frame = image.convert("RGB")
        frame.thumbnail((max_side, max_side))
        buffer = io.BytesIO()
        frame.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue(), "image/jpeg"


@mcp.tool(
    name="wechat_view_images",
    title="查看微信聊天里的图片",
    description=(
        "解出指定聊天里的图片附件，直接以图片内容返回给模型查看，并附发送者、时间和本地路径。"
        "默认最新优先，可按时间段和发送者（昵称/备注/微信ID 片段）筛选。"
        "quality=full 优先高清/原图，thumb 只取缩略图。本机只有缩略图的图片会标 variant=thumb："
        "那是微信还没把原图下载到这台电脑，在电脑微信里点开后再取。"
        "图片密钥由本机文件名派生并用真实缩略图校验，不读进程内存、不联网。"
    ),
    annotations=_notes(read_only=True),
)
def wechat_view_images(
    chat: str,
    start_time: str | None = None,
    end_time: str | None = None,
    sender: str | None = None,
    limit: int = 6,
    offset: int = 0,
    quality: str = "full",
    max_side: int = 1280,
) -> CallToolResult:
    if not 1 <= limit <= 20 or offset < 0:
        raise ValueError("limit must be 1-20 and offset must be >= 0")
    if quality not in IMAGE_QUALITIES:
        raise ValueError("quality must be 'full' or 'thumb'")
    if not 256 <= max_side <= 2048:
        raise ValueError("max_side must be 256-2048")
    snapshot = _freshen()
    data = _media().decode_images(
        chat=chat, start_ts=_ts(start_time), end_ts=_ts(end_time),
        limit=limit, offset=offset, sender=sender, quality=quality,
    ) | {"snapshot": snapshot}
    images: list[TextContent | ImageContent] = []
    for index, item in enumerate(data["items"], 1):
        if item.get("status") != "ok":
            continue
        try:
            payload, mime = _image_payload(Path(item["path"]), max_side)
        except OSError as exc:
            item["status"], item["error"] = "unavailable", f"图片已解码但无法读取：{exc}"
            continue
        caption = f"[{index}] {item.get('time', '')} {item.get('sender', '')} ({item.get('variant')})"
        images.append(TextContent(type="text", text=caption))
        images.append(ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mime_type=mime))
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str))
    ]
    return CallToolResult(content=content + images, structured_content=data)


@mcp.tool(
    name="wechat_export_images",
    title="导出微信聊天里的图片",
    description=(
        "把指定聊天的图片附件解码后复制到 output_dir（例如 Obsidian 附件文件夹），"
        "文件名为 时间_发送者_local_id.扩展名；已存在的同名文件会跳过。只写入 output_dir，"
        "不修改微信文件。筛选参数与 wechat_view_images 相同。要连语音、视频、文件一起导出用 wechat_export_media。"
    ),
    annotations=_notes(read_only=False),
)
def wechat_export_images(
    chat: str,
    output_dir: str,
    start_time: str | None = None,
    end_time: str | None = None,
    sender: str | None = None,
    limit: int = 100,
    quality: str = "full",
) -> JsonToolResult:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1-1000")
    if quality not in IMAGE_QUALITIES:
        raise ValueError("quality must be 'full' or 'thumb'")
    snapshot = _freshen()
    target = Path(output_dir).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    data = _media().decode_images(
        chat=chat, start_ts=_ts(start_time), end_ts=_ts(end_time),
        limit=limit, offset=0, sender=sender, quality=quality,
    )
    exported, skipped = [], []
    for item in data["items"]:
        if item.get("status") != "ok":
            continue
        stamp = datetime.fromtimestamp(int(item["timestamp"])).strftime("%Y%m%d_%H%M%S")
        who = re.sub(r"[\\/:*?\"<>|\s]+", "_", str(item.get("sender") or "unknown"))[:40]
        destination = target / f"{stamp}_{who}_{item['local_id']}{Path(item['path']).suffix}"
        if destination.exists():
            skipped.append(str(destination))
            continue
        shutil.copyfile(item["path"], destination)
        exported.append(str(destination))
        item["exported_to"] = str(destination)
    kept, cut = fit(data["items"], response_budget())
    return output(
        data | {
            "items": kept, "items_truncated_by_size": cut, "output_dir": str(target),
            "exported": exported, "skipped_existing": skipped, "snapshot": snapshot,
        },
        "json",
    )


MEDIA_KINDS = ("image", "voice", "video", "file")


@mcp.tool(
    name="wechat_export_media",
    title="导出微信聊天里的图片、语音、视频和文件",
    description=(
        "把指定聊天的附件取出来存成普通文件放进 output_dir：图片解码为 jpg/png，语音转成 wav，"
        "视频和文件原样复制。kinds 可选 image、voice、video、file（默认全部）。"
        "可按时间段和发送者筛选，最新优先；已存在的同名文件会跳过。"
        "只有已经下载到这台电脑的附件取得到，没下载的在结果里标 not_downloaded。只写入 output_dir。"
    ),
    annotations=_notes(read_only=False),
)
def wechat_export_media(
    chat: str,
    output_dir: str,
    kinds: list[str] | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    sender: str | None = None,
    limit: int = 100,
    quality: str = "full",
) -> JsonToolResult:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1-1000")
    if quality not in IMAGE_QUALITIES:
        raise ValueError("quality must be 'full' or 'thumb'")
    selected = set(kinds or MEDIA_KINDS)
    if not selected or not selected.issubset(MEDIA_KINDS):
        raise ValueError("kinds must be chosen from image, voice, video, file")
    snapshot = _freshen()
    data = _media().export_media(
        chat=chat, media_types=selected, output_dir=Path(output_dir).expanduser(),
        start_ts=_ts(start_time), end_ts=_ts(end_time), limit=limit, sender=sender, quality=quality,
    )
    kept, cut = fit(data["items"], response_budget())
    return output(data | {"items": kept, "items_truncated_by_size": cut, "snapshot": snapshot}, "json")


def _trim_discussion(entry: dict, budget: int) -> dict:
    """Make one trigger fit the answer on its own: drop the far ends of its discussion.

    The messages next to the trigger matter most, so later ones go first, then
    the oldest. What was dropped stays reachable through ``segment``.
    """
    if len(dumps(entry)) <= budget:
        return entry
    entry = dict(entry)
    entry.pop("quoted_context", None)
    context, after = list(entry.get("context") or []), list(entry.get("after") or [])
    own_time = entry.get("time") or (entry.get("trigger") or {}).get("time")
    cut_before = cut_after = False

    def built() -> dict:
        segment = dict(entry.get("segment") or {}) | {
            "messages": len(context) + len(after) + 1, "trimmed_to_fit": True,
        }
        if cut_before:
            oldest = context[0].get("time") if context else own_time
            segment |= {"more_before": True, "start": oldest,
                        "read_earlier_with": {"tool": "wechat_read_chat", "end_time": oldest}}
        if cut_after:
            newest = after[-1].get("time") if after else own_time
            segment |= {"more_after": True, "end": newest,
                        "read_later_with": {"tool": "wechat_read_chat", "start_time": newest}}
        return entry | {"context": context, "after": after, "segment": segment}

    while after and len(dumps(built())) > budget:
        after.pop()
        cut_after = True
    while context and len(dumps(built())) > budget:
        context.pop(0)
        cut_before = True
    return built()


def _compact_trigger(entry: dict) -> dict:
    trigger = entry["trigger"]
    result = {
        "chat": {"display_name": entry["chat"].get("display_name"), "username": entry["chat"].get("username")},
        "local_id": trigger.get("local_id"),
        "time": trigger.get("time"),
        "sender": trigger.get("sender"),
        "instruction": entry["instruction"],
        "text": trigger.get("content"),
        "quoted": compact_message(entry["quoted"]) if entry.get("quoted") else None,
        "context": [compact_message(item) for item in entry.get("context", [])],
        "after": [compact_message(item) for item in entry.get("after", [])],
        "segment": entry.get("segment"),
    }
    if entry.get("quoted_context"):
        result["quoted_context"] = [compact_message(item) for item in entry["quoted_context"]]
    if trigger.get("from_me"):
        result["from_me"] = True
    if entry.get("quoted_missing"):
        result["quoted_missing"] = True
    for key in ("note", "folder"):
        if entry.get(key):
            result[key] = entry[key]
    if entry.get("exports"):
        result["exports"] = [
            {"kind": item.get("media_kind"), **compact_media(item)} for item in entry["exports"]
        ]
    return result


@mcp.tool(
    name="wechat_collect",
    title="收集带触发词的微信消息并归档",
    description=(
        "找出聊天里带触发词（默认 @bot，可用 keyword 换成任何词）的消息：用户在任意聊天里写一句"
        "「@bot 记一下这个」，或引用某条消息回复「@bot 归档」，就是在要求记录。"
        "触发词是对它前面那段讨论下的指令，不是只针对那一条消息，所以每条触发消息连同它的上文一起返回："
        "instruction（指令文字）、quoted（被引用的那条消息）、context（触发消息之前的讨论，从旧到新，这是要整理的主体）、"
        "segment（这段讨论的起止时间、参与者、是否还有更早的消息）；"
        "被引用的消息不在这段讨论里时，另给 quoted_context（它前后的几条）。"
        "讨论按间隔切段：相邻两条消息相隔超过 gap_minutes（默认 20 分钟）就算上一段结束，"
        "往前最多 context_before 条（默认 60）；gap_minutes=0 时不切段，直接取固定条数。"
        "默认不带触发消息之后的内容，指令明确指向后文时再传 context_after（放在 after 里）。"
        "segment.more_before 为 true 表示讨论在上限之前还在继续（热闹的群里常见），"
        "指令指的范围更大时用 segment.read_earlier_with 里的 wechat_read_chat 参数接着往前读。"
        "其中图片带 OCR 文字和本机路径，语音带转写，视频和文件带本机路径。"
        "收到结果后要做的事：按 instruction 把这段讨论整理出来（结论、分歧、待办、相关的图片和文件），而不是复述触发消息本身。"
        "给了 output_dir 时，每条触发消息建一个文件夹，放入 note.md 和取出来的附件原件（图片、语音 wav、视频、文件），"
        "可以直接指向 Obsidian 库里的文件夹；note.md 里有「## 整理」一节，把整理结果写进这一节，"
        "下面的原始对话不要改。重复收集同一条触发消息时，已写的「整理」会保留。"
        "only_new=true 只返回还没收集过的，并把这次返回的记为已收集（mark=false 则不记）；"
        "mine_only=true 只要用户自己发的。读取前自动同步快照；不会向微信发送任何消息。"
    ),
    annotations=_notes(read_only=False, idempotent=False, open_world=True),
)
def wechat_collect(
    keyword: str | None = None,
    chats: list[str] | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    mine_only: bool = False,
    only_new: bool = False,
    mark: bool = True,
    context_before: int = 60,
    context_after: int = 0,
    gap_minutes: int = 20,
    output_dir: str | None = None,
    limit: int = 20,
    offset: int = 0,
    response_format: str = "json",
    detail: str = "compact",
    max_chars: int | None = None,
) -> JsonToolResult:
    if not 1 <= limit <= 200 or offset < 0:
        raise ValueError("limit must be 1-200 and offset must be >= 0")
    if not 0 <= context_before <= 200 or not 0 <= context_after <= 200:
        raise ValueError("context_before and context_after must be 0-200")
    if not 0 <= gap_minutes <= 1440:
        raise ValueError("gap_minutes must be 0-1440")
    if detail not in ("compact", "full"):
        raise ValueError("detail must be 'compact' or 'full'")
    snapshot = _freshen()
    store, extractor = _store(), _media()
    data = collect(
        store, extractor,
        keyword=keyword or default_keyword(),
        chats=chats, start_ts=_ts(start_time), end_ts=_ts(end_time),
        mine_only=mine_only, limit=limit, offset=offset,
        context_before=context_before, context_after=context_after, gap_minutes=gap_minutes,
        output_dir=Path(output_dir).expanduser() if output_dir else None,
        only_new=only_new, state_file=collect_state_file(),
        language="zh", model=whisper_model(), budget_seconds=_media_budget(),
    )
    related = [
        message for entry in data["triggers"]
        for message in ([entry["quoted"]] if entry.get("quoted") else [])
        + entry.get("context", []) + entry.get("after", []) + entry.get("quoted_context", [])
    ]
    entries = data["triggers"]
    budget = response_budget(max_chars)
    triggers = [
        _trim_discussion(entry if detail == "full" else _compact_trigger(entry), budget)
        for entry in entries
    ]
    kept, cut = fit(triggers, budget)
    data["count"] = len(kept)
    if only_new:
        # Collected items leave the "new" list, so the next call starts from the top again.
        marked = mark and bool(kept)
        if marked:
            mark_collected(collect_state_file(), data["keyword"], entries[:len(kept)])
        remaining = data["total"] - (offset + len(kept) if not marked else len(kept))
        data |= {"marked_collected": marked, "has_more": remaining > 0,
                 "next_offset": (offset + len(kept) if remaining > 0 and not marked else None)}
    elif cut:
        data |= {"has_more": True, "next_offset": offset + len(kept)}
    return output(
        data | {
            "triggers": kept,
            "truncated_by_size": cut,
            "media_text": media_summary(related),
            "snapshot": snapshot,
        },
        response_format,
    )


@mcp.tool(
    name="wechat_find_todos",
    title="从微信聊天中提取待办",
    description="在最近 N 天的聊天文本中用可解释的中英文行动项启发式筛选待办候选；结果需要人工确认，不会自动创建任务或发送消息。",
    annotations=_notes(read_only=True),
)
def wechat_find_todos(
    chats: list[str] | None = None, days: int = 30, limit: int = 100,
    response_format: str = "json", detail: str = "compact",
) -> JsonToolResult:
    if not 1 <= days <= 3650 or not 1 <= limit <= 500:
        raise ValueError("days must be 1-3650 and limit must be 1-500")
    snapshot = _freshen()
    data = _store().todos(chats, days, limit)
    kept, cut = fit(shape(data["items"], detail), response_budget())
    return output(
        data | {"items": kept, "count": len(kept), "truncated_by_size": cut, "snapshot": snapshot},
        response_format,
    )


TODO_TERMS = ("待办", "todo", "截止", "请", "需要", "跟进", "deadline")


@mcp.tool(
    name="wechat_chat_summary",
    title="汇总单个微信聊天",
    description=(
        "返回指定聊天在时间范围内的消息量、参与者发言数、行动项候选和最新的一批消息；"
        "图片、截图、表情包和语音先自动转换为文字，因此会自然参与摘要和行动项判断。"
        "消息列表限制了长度，要读全用 wechat_read_chat 分页。"
    ),
    annotations=_notes(read_only=False, open_world=True),
)
def wechat_chat_summary(
    chat: str, start_time: str | None = None, end_time: str | None = None,
    max_messages: int = 1000, response_format: str = "json", detail: str = "compact",
    include_media: bool = True, max_chars: int | None = None,
) -> JsonToolResult:
    if not 1 <= max_messages <= 5000:
        raise ValueError("max_messages must be 1-5000")
    snapshot = _freshen()
    data = _store().read_chat(
        chat,
        _ts(start_time),
        _ts(end_time),
        max_messages,
    )
    enriched = _enrich(data["messages"], data["chat"], include_media)
    people: dict[str, int] = {}
    todos = []
    for item in enriched:
        people[item["sender"]] = people.get(item["sender"], 0) + 1
        if any(term in item["content"].casefold() for term in TODO_TERMS):
            todos.append(item)
    budget = response_budget(max_chars)
    todo_items, todos_cut = fit(shape(todos[-100:][::-1], detail), budget // 3)
    shaped, kept, next_end, cut = _page_older(enriched, detail, budget - budget // 3, data["older_timestamp"])
    summary = {
        "chat": data["chat"],
        "message_count": len(enriched),
        "total_in_range": data["total"],
        "participants": sorted(
            people.items(),
            key=lambda x: x[1],
            reverse=True,
        ),
        "todo_candidates": todo_items,
        "todo_candidates_total": len(todos),
        "messages": shaped,
        "messages_truncated_by_size": cut,
        "next_end_time": next_end,
        "media_text": media_summary(enriched) if include_media else {"automatic": False},
        "snapshot": snapshot,
    }
    return output(summary, response_format)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only MCP server for local WeChat chat data")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
