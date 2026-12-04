"""Collect messages that carry a trigger keyword, with what they point at.

The workflow: write a keyword such as ``@bot`` in any chat, either on its own
line with an instruction or as a reply quoting another message. An agent then
asks for the triggers; each comes back with the instruction, the quoted
message, the surrounding messages and their attachments (images, voice,
videos, documents), optionally written to a folder as a Markdown note plus
files. Everything is read from the local snapshot; nothing is sent to WeChat.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from .media import MediaTextExtractor
from .store import ChatStore, split_type

TRIGGER_KINDS = {"text", "reply"}
MEDIA_BASE_TYPES = {3, 34, 43, 49}
_MAX_SEEN = 20_000


def default_keyword() -> str:
    return os.environ.get("WECHAT_COLLECT_KEYWORD", "").strip() or "@bot"


def instruction_of(content: str, keyword: str) -> str:
    """The trigger text without the keyword itself."""
    stripped = re.sub(re.escape(keyword), " ", content, flags=re.IGNORECASE)
    return " ".join(stripped.split()).strip(" ：:，,")


def _key(message: dict[str, Any], username: str) -> str:
    return f"{username}:{message.get('local_id')}:{message.get('timestamp')}"


def _load_state(path: Path) -> dict[str, list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): [str(x) for x in v] for k, v in data.items() if isinstance(v, list)}


def _save_state(path: Path, state: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
        os.chmod(name, 0o600)
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


def mark_collected(state_file: Path, keyword: str, triggers: list[dict[str, Any]]) -> None:
    """Remember these trigger messages so ``only_new`` skips them next time."""
    if not triggers:
        return
    state = _load_state(state_file)
    merged = state.get(keyword, []) + [
        _key(entry["trigger"], str(entry["chat"]["username"])) for entry in triggers
    ]
    state[keyword] = list(dict.fromkeys(merged))[-_MAX_SEEN:]
    _save_state(state_file, state)


def _folder_name(trigger: dict[str, Any], chat: dict[str, Any]) -> str:
    stamp = datetime.fromtimestamp(int(trigger["timestamp"])).strftime("%Y-%m-%d %H%M%S")
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", str(chat.get("display_name") or chat["username"])).strip()[:40]
    return f"{stamp} {name} {trigger.get('local_id')}".strip()


def _note_line(message: dict[str, Any], exported: dict[str, Any] | None) -> list[str]:
    text = str(message.get("content") or "").strip()
    lines = [f"- `{message.get('time', '')}` **{message.get('sender', '')}**：{text}"]
    media = message.get("media") if isinstance(message.get("media"), dict) else None
    if exported and exported.get("exported_to"):
        name = Path(exported["exported_to"]).name
        link = f"<{name}>" if " " in name else name
        image = exported.get("media_kind") == "image"
        lines.append(f"  - {'!' if image else ''}[{name}]({link})")
        if exported.get("note"):
            lines.append(f"  - {exported['note']}")
    elif media and media.get("status") not in (None, "ok"):
        lines.append(f"  - 附件未取到：{media.get('error') or media.get('status')}")
    return lines


def _write_note(
    directory: Path, keyword: str, chat: dict[str, Any], trigger: dict[str, Any],
    instruction: str, quoted: dict[str, Any] | None, context: list[dict[str, Any]],
    exports: dict[str, dict[str, Any]],
) -> Path:
    def exported(message: dict[str, Any]) -> dict[str, Any] | None:
        return exports.get(_key(message, str(chat["username"])))

    title = instruction or str(trigger.get("content") or "")[:40] or "微信记录"
    lines = [
        "---",
        "source: wechat",
        f"chat: {json.dumps(str(chat.get('display_name') or ''), ensure_ascii=False)}",
        f"chat_id: {json.dumps(str(chat['username']), ensure_ascii=False)}",
        f"time: {trigger.get('time', '')}",
        f"sender: {json.dumps(str(trigger.get('sender') or ''), ensure_ascii=False)}",
        f"keyword: {json.dumps(keyword, ensure_ascii=False)}",
        "---",
        "",
        f"# {title.splitlines()[0][:80]}",
        "",
        f"指令：{instruction or '（只有关键词，没有附加说明）'}",
        "",
    ]
    if quoted is not None:
        lines += ["## 被引用的消息", ""] + _note_line(quoted, exported(quoted)) + [""]
    if context:
        lines += ["## 上下文", ""]
        for message in context:
            lines += _note_line(message, exported(message))
        lines.append("")
    path = directory / "note.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def collect(
    store: ChatStore,
    media: MediaTextExtractor,
    *,
    keyword: str,
    chats: list[str] | None = None,
    start_ts: int | None = None,
    end_ts: int | None = None,
    mine_only: bool = False,
    limit: int = 20,
    offset: int = 0,
    context_before: int = 5,
    context_after: int = 0,
    output_dir: Path | None = None,
    only_new: bool = False,
    state_file: Path | None = None,
    language: str = "zh",
    model: str = "",
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    keyword = keyword.strip()
    if not keyword:
        raise ValueError("keyword must not be empty")
    found = store.search(keyword, chats, start_ts, end_ts, limit=2_147_483_647)
    candidates = [
        item for item in found["items"]
        if item.get("message_kind") in TRIGGER_KINDS
        and (not mine_only or item.get("from_me"))
    ]
    state = _load_state(state_file) if state_file else {}
    seen = set(state.get(keyword, []))
    already = 0
    if only_new:
        fresh = [item for item in candidates if _key(item, item["chat"]["username"]) not in seen]
        already = len(candidates) - len(fresh)
        candidates = fresh
    total = len(candidates)
    page = candidates[offset:offset + limit]
    triggers: list[dict[str, Any]] = []
    for trigger in page:
        chat = trigger["chat"]
        username = str(chat["username"])
        reply = trigger.get("reply_to") or {}
        quoted = store.find_by_server_id(username, reply.get("server_id")) if reply.get("server_id") else None
        around = store.context(
            username, int(trigger["timestamp"]), int(trigger["local_id"]),
            before=context_before, after=context_after,
        )
        quoted_key = _key(quoted, username) if quoted else None
        context = [
            message for message in around["before"] + around["after"]
            if _key(message, username) != quoted_key
        ]
        related = media.enrich_messages(
            ([quoted] if quoted else []) + context,
            default_chat=chat, language=language, model=model,
            budget_seconds=budget_seconds,
        )
        quoted_full = related[0] if quoted else None
        context_full = related[1:] if quoted else related
        entry: dict[str, Any] = {
            "chat": chat,
            "trigger": trigger,
            "instruction": instruction_of(str(trigger.get("content") or ""), keyword),
            "quoted": quoted_full,
            "quoted_missing": bool(reply.get("server_id")) and quoted is None,
            "context": context_full,
        }
        if output_dir is not None:
            directory = output_dir / _folder_name(trigger, chat)
            directory.mkdir(parents=True, exist_ok=True)
            exports: dict[str, dict[str, Any]] = {}
            for message in related:
                base_type, _ = split_type(message.get("local_type"))
                if base_type not in MEDIA_BASE_TYPES or (base_type == 49 and "file" not in message):
                    continue
                exports[_key(message, username)] = media.export_message(chat, message, directory)
            note = _write_note(
                directory, keyword, chat, trigger, entry["instruction"],
                quoted_full, context_full, exports,
            )
            entry["note"] = str(note)
            entry["folder"] = str(directory)
            entry["exports"] = list(exports.values())
        triggers.append(entry)
    end = offset + len(triggers)
    result: dict[str, Any] = {
        "keyword": keyword,
        "total": total,
        "count": len(triggers),
        "offset": offset,
        "has_more": end < total,
        "next_offset": end if end < total else None,
        "triggers": triggers,
    }
    if only_new:
        result["already_collected"] = already
    if output_dir is not None:
        result["output_dir"] = str(output_dir)
    return result
