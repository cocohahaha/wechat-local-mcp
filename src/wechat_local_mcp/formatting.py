from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Annotated, Any

from mcp.types import CallToolResult, TextContent


JsonToolResult = Annotated[CallToolResult, dict[str, Any]]
DEFAULT_MAX_CHARS = 20_000
MAX_CONTENT_CHARS = 4_000
DETAILS = ("compact", "full")
MEDIA_STATUS_NOTES = {
    "thumbnail_only": "本机只有缩略图，文字认不出来；在电脑微信里点开图片后再读。",
    "not_downloaded": "附件还没有下载到本机；在电脑微信里点开一次后再读。",
    "pending": "这次调用的识别时间已用完；再调用一次会继续，已识别的有缓存。",
    "unavailable": "本机无法读取这个附件，原因见该条消息 media.error（detail=full）。",
}


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def max_chars(requested: int | None = None) -> int:
    """Largest answer to build, in characters, so clients do not truncate it."""
    if requested:
        return max(int(requested), 200)
    try:
        configured = int(os.environ.get("WECHAT_MAX_RESPONSE_CHARS", ""))
    except ValueError:
        configured = 0
    return max(configured, 200) if configured else DEFAULT_MAX_CHARS


def output(data: Any, response_format: str = "json") -> JsonToolResult:
    """Return ``data`` as text and as structured content.

    Clients differ in which of the two they show the model, so both carry the
    same thing. For markdown the message list is replaced by the rendered
    text; sending both would double the size for no extra information.
    """
    if response_format not in {"markdown", "json"}:
        raise ValueError("response_format must be 'markdown' or 'json'")
    structured = data if isinstance(data, dict) else {"result": data}
    if response_format == "json":
        text = dumps(structured)
    else:
        text = markdown(structured)
        structured = {
            key: value for key, value in structured.items()
            if key not in ("messages", "items", "todo_candidates", "triggers")
        } | {"format": "markdown", "text": text}
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
    )


def _clip(text: Any, limit: int) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return f"{value[:limit]}…（已截断，全文 {len(value)} 字；用 detail=full 读全文）"


def compact_media(media: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"status": media.get("status")}
    path = media.get("path") or media.get("media_source") or media.get("exported_to")
    if path and not str(path).startswith(("decrypted_snapshot:", "local_sticker_metadata")):
        result["path"] = path
    variant = media.get("image_variant") or media.get("variant")
    if variant:
        result["variant"] = variant
    if media.get("thumbnail"):
        result["thumbnail"] = media["thumbnail"]
    return result


def compact_message(item: dict[str, Any], content_limit: int = MAX_CONTENT_CHARS) -> dict[str, Any]:
    """The fields a reader needs, under the same names as ``detail=full``."""
    result: dict[str, Any] = {
        "local_id": item.get("local_id"),
        "time": item.get("time"),
        "sender": item.get("sender"),
        "kind": item.get("message_kind"),
        "content": _clip(item.get("content"), content_limit),
    }
    chat = item.get("chat")
    if isinstance(chat, dict):
        result["chat"] = {"display_name": chat.get("display_name"), "username": chat.get("username")}
    if item.get("from_me"):
        result["from_me"] = True
    reply = item.get("reply_to")
    if reply:
        result["reply_to"] = {"to_name": reply.get("to_name"), "quoted": _clip(reply.get("quoted"), 200)}
    if item.get("mentions"):
        result["mentions"] = item["mentions"]
    if item.get("content_source"):
        result["content_source"] = item["content_source"]
    media = item.get("media")
    if isinstance(media, dict) and media.get("status") != "no_caption":
        result["media"] = compact_media(media)
    if "todo_score" in item:
        result["todo_score"] = item["todo_score"]
    return result


def shape(items: list[dict[str, Any]], detail: str) -> list[dict[str, Any]]:
    if detail not in DETAILS:
        raise ValueError("detail must be 'compact' or 'full'")
    return items if detail == "full" else [compact_message(item) for item in items]


def fit(items: list[dict[str, Any]], budget: int, keep: str = "head") -> tuple[list[dict[str, Any]], bool]:
    """Keep as many items as fit in ``budget`` characters; at least one.

    ``keep="tail"`` drops from the front (oldest of an oldest-first list).
    """
    sequence = items if keep == "head" else list(reversed(items))
    kept: list[dict[str, Any]] = []
    used = 0
    for item in sequence:
        size = len(dumps(item)) + 1
        if kept and used + size > budget:
            break
        kept.append(item)
        used += size
    if keep == "tail":
        kept.reverse()
    return kept, len(kept) < len(items)


def iso_local(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp)).astimezone().isoformat(timespec="seconds")


def media_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts of what happened to the media messages in ``items`` (full form)."""
    counts: dict[str, int] = {}
    for item in items:
        media = item.get("media")
        if isinstance(media, dict) and media.get("status"):
            counts[str(media["status"])] = counts.get(str(media["status"]), 0) + 1
    summary: dict[str, Any] = {"automatic": True, "local_only": True, "converted": sum(
        1 for item in items
        if item.get("content_source") in {
            "image_ocr", "screenshot_ocr", "voice_transcript", "sticker_recognition",
        }
    )}
    for status in ("thumbnail_only", "not_downloaded", "pending", "unavailable"):
        summary[status] = counts.get(status, 0)
    notes = {status: MEDIA_STATUS_NOTES[status] for status in MEDIA_STATUS_NOTES if counts.get(status)}
    if notes:
        summary["notes"] = notes
    return summary


def _line(item: dict[str, Any]) -> str:
    chat = item.get("chat")
    chat_name = chat.get("display_name", "") if isinstance(chat, dict) else (chat or "")
    who = f"{chat_name} / {item.get('sender', '')}" if chat_name else str(item.get("sender", ""))
    text = str(item.get("content", ""))
    reply = item.get("reply_to")
    if reply:
        quoted = str(reply.get("quoted") or "").replace("\n", " ")
        text += f"（回复 {reply.get('to_name') or ''}：{quoted[:80]}）"
    media = item.get("media")
    if isinstance(media, dict) and media.get("status") not in (None, "ok"):
        text += f"〔{media['status']}〕"
    return f"- `{item.get('time', '')}` **{who}**：{text}"


def markdown(data: Any) -> str:
    if isinstance(data, dict) and "participants" in data and "todo_candidates" in data:
        lines = [f"# {data.get('chat', {}).get('display_name', '聊天摘要')}", "", f"消息数：{data.get('message_count', 0)}", ""]
        if data.get("participants"):
            lines.append("## 参与者")
            lines.extend(f"- {name}: {count} 条" for name, count in data["participants"])
            lines.append("")
        lines.append(f"## 待办候选（{len(data.get('todo_candidates', []))}）")
        lines.extend(_line(item) for item in data.get("todo_candidates", []))
        if data.get("messages"):
            lines += ["", "## 消息"]
            lines.extend(_line(item) for item in data["messages"])
        return "\n".join(lines)
    if isinstance(data, dict) and "triggers" in data:
        lines = [f"共 {data.get('total', len(data['triggers']))} 条触发消息，当前 {len(data['triggers'])} 条。", ""]
        for trigger in data["triggers"]:
            chat = trigger.get("chat") or {}
            lines.append(f"## {trigger.get('time', '')} {chat.get('display_name', '')} / {trigger.get('sender', '')}")
            lines.append(f"指令：{trigger.get('instruction', '')}")
            if trigger.get("quoted"):
                lines += ["被引用的消息：", _line(trigger["quoted"])]
            segment = trigger.get("segment") or {}
            if segment:
                lines.append(
                    f"这段讨论：{segment.get('start', '')} 至 {segment.get('end', '')}，"
                    f"{segment.get('messages', 0)} 条，参与者 {'、'.join(segment.get('participants') or [])}"
                    + ("；更早还有消息" if segment.get("more_before") else "")
                    + ("；之后还有消息" if segment.get("more_after") else "")
                )
            if trigger.get("context"):
                lines.append("触发之前：")
                lines.extend(_line(item) for item in trigger["context"])
            if trigger.get("after"):
                lines.append("触发之后：")
                lines.extend(_line(item) for item in trigger["after"])
            if trigger.get("quoted_context"):
                lines.append("被引用消息前后：")
                lines.extend(_line(item) for item in trigger["quoted_context"])
            if trigger.get("note"):
                lines.append(f"归档：{trigger['note']}")
            lines.append("")
        return "\n".join(lines)
    if isinstance(data, dict) and "messages" in data:
        lines = [f"# {data.get('chat', {}).get('display_name', '聊天记录')}", ""]
        lines.extend(_line(item) for item in data.get("messages", []))
        return "\n".join(lines) if len(lines) > 2 else "没有匹配的消息。"
    if isinstance(data, dict) and "items" in data:
        lines = [f"共 {data.get('total', len(data['items']))} 条，当前显示 {len(data['items'])} 条。", ""]
        for item in data["items"]:
            if "content" in item:
                lines.append(_line(item))
            else:
                lines.append(f"- **{item.get('display_name', item.get('username', ''))}** ({item.get('kind', '')})")
        return "\n".join(lines)
    if isinstance(data, dict) and "messages" not in data:
        return "\n".join([f"- **{key}**: {value}" for key, value in data.items()])
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)
