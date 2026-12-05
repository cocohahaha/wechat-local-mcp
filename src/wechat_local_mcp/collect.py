"""Collect messages that carry a trigger keyword, with what they point at.

The workflow: write a keyword such as ``@bot`` in any chat, either on its own
line with an instruction or as a reply quoting another message. An agent then
asks for the triggers. A trigger is an instruction about the discussion that led
up to it, not about one message, so each comes back with the instruction, the
quoted message and the run of conversation before it (cut where the chat went
quiet; what was said afterwards only on request),
with attachments (images, voice, videos, documents). Optionally everything is
written to a folder as a Markdown note plus files; the note has a section the
agent fills with what the instruction asked for. Everything is read from the
local snapshot; nothing is sent to WeChat.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
import time
from pathlib import Path
import re
import tempfile
from typing import Any

from .media import MediaTextExtractor
from .store import ChatStore, split_type

TRIGGER_KINDS = {"text", "reply"}
MEDIA_BASE_TYPES = {3, 34, 43, 49}
_MAX_SEEN = 20_000
SUMMARY_HEADING = "## 整理"
SUMMARY_PLACEHOLDER = "（待整理：按上面的指令，结合下面的对话写在这里。）"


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


def _kept_summary(path: Path) -> str | None:
    """What an agent already wrote under the summary heading of an existing note."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    _, found, rest = text.partition(f"\n{SUMMARY_HEADING}\n")
    if not found:
        return None
    body = re.split(r"\n## ", rest, maxsplit=1)[0].strip()
    return body if body and body != SUMMARY_PLACEHOLDER else None


def _write_note(
    directory: Path, keyword: str, chat: dict[str, Any], trigger: dict[str, Any],
    instruction: str, quoted: dict[str, Any] | None, before: list[dict[str, Any]],
    after: list[dict[str, Any]], quoted_context: list[dict[str, Any]],
    segment: dict[str, Any], exports: dict[str, dict[str, Any]],
) -> Path:
    def exported(message: dict[str, Any]) -> dict[str, Any] | None:
        return exports.get(_key(message, str(chat["username"])))

    path = directory / "note.md"
    title = instruction or str(trigger.get("content") or "")[:40] or "微信记录"
    lines = [
        "---",
        "source: wechat",
        f"chat: {json.dumps(str(chat.get('display_name') or ''), ensure_ascii=False)}",
        f"chat_id: {json.dumps(str(chat['username']), ensure_ascii=False)}",
        f"time: {trigger.get('time', '')}",
        f"sender: {json.dumps(str(trigger.get('sender') or ''), ensure_ascii=False)}",
        f"keyword: {json.dumps(keyword, ensure_ascii=False)}",
        f"discussion_from: {segment.get('start', '')}",
        f"discussion_to: {segment.get('end', '')}",
        f"participants: {json.dumps(segment.get('participants', []), ensure_ascii=False)}",
        "---",
        "",
        f"# {title.splitlines()[0][:80]}",
        "",
        f"指令：{instruction or '（只有关键词，没有附加说明）'}",
        "",
        SUMMARY_HEADING,
        "",
        _kept_summary(path) or SUMMARY_PLACEHOLDER,
        "",
    ]
    if quoted is not None:
        lines += ["## 被引用的消息", ""] + _note_line(quoted, exported(quoted)) + [""]
    lines += ["## 对话", ""]
    if segment.get("more_before"):
        lines += [f"（这段讨论在 {segment.get('start', '')} 之前还有更早的消息，这里没有收入。）", ""]
    for message in before:
        lines += _note_line(message, exported(message))
    marked = _note_line(trigger, None)
    lines += [marked[0] + f"　← {keyword}"] + marked[1:]
    for message in after:
        lines += _note_line(message, exported(message))
    lines.append("")
    if quoted_context:
        lines += ["## 被引用消息前后的对话", ""]
        for message in quoted_context:
            lines += _note_line(message, exported(message))
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _segment(
    trigger: dict[str, Any], before: list[dict[str, Any]], after: list[dict[str, Any]],
    more_before: bool, more_after: bool, gap_minutes: int,
) -> dict[str, Any]:
    """Where the discussion starts and ends, and how to read past its edges."""
    messages = before + [trigger] + after
    participants = list(dict.fromkeys(str(m.get("sender") or "") for m in messages if m.get("sender")))
    segment: dict[str, Any] = {
        "start": messages[0].get("time"),
        "end": messages[-1].get("time"),
        "messages": len(messages),
        "participants": participants,
        "split_by": f"{gap_minutes} 分钟没有新消息" if gap_minutes else "固定条数",
        "more_before": more_before,
        "more_after": more_after,
    }
    if more_before:
        segment["read_earlier_with"] = {"tool": "wechat_read_chat", "end_time": messages[0].get("time")}
    if more_after:
        segment["read_later_with"] = {"tool": "wechat_read_chat", "start_time": messages[-1].get("time")}
    return segment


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
    context_before: int = 60,
    context_after: int = 0,
    gap_minutes: int = 20,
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
    started = time.monotonic()
    for trigger in page:
        chat = trigger["chat"]
        username = str(chat["username"])
        reply = trigger.get("reply_to") or {}
        quoted = store.find_by_server_id(username, reply.get("server_id")) if reply.get("server_id") else None
        anchor = (username, int(trigger["timestamp"]), int(trigger["local_id"]))
        if gap_minutes > 0:
            around = store.discussion(
                *anchor, gap_seconds=gap_minutes * 60, max_before=context_before, max_after=context_after,
            )
        else:
            around = store.context(*anchor, before=context_before, after=context_after) | {
                "more_before": False, "more_after": False,
            }
        quoted_key = _key(quoted, username) if quoted else None
        in_segment = {_key(message, username) for message in around["before"] + around["after"]}
        near_quoted: list[dict[str, Any]] = []
        if quoted is not None and quoted_key not in in_segment:
            # The quoted message belongs to an earlier run of the chat: bring a little of that run too.
            near = store.discussion(
                username, int(quoted["timestamp"]), int(quoted["local_id"]),
                gap_seconds=max(gap_minutes, 5) * 60, max_before=3, max_after=10,
            )
            near_quoted = [
                message for message in near["before"] + near["after"]
                if _key(message, username) not in in_segment
                and _key(message, username) != _key(trigger, username)
            ]
        groups = [[quoted] if quoted else [], around["before"], around["after"], near_quoted]
        # One time budget for the whole call, not one per trigger.
        remaining = None if budget_seconds is None else max(0.0, budget_seconds - (time.monotonic() - started))
        related = media.enrich_messages(
            [message for group in groups for message in group],
            default_chat=chat, language=language, model=model,
            budget_seconds=remaining,
        )
        cuts = [0]
        for group in groups:
            cuts.append(cuts[-1] + len(group))
        quoted_full = related[0] if quoted else None
        before_full, after_full, near_full = (related[cuts[i]:cuts[i + 1]] for i in (1, 2, 3))
        entry: dict[str, Any] = {
            "chat": chat,
            "trigger": trigger,
            "instruction": instruction_of(str(trigger.get("content") or ""), keyword),
            "quoted": quoted_full,
            "quoted_missing": bool(reply.get("server_id")) and quoted is None,
            "context": before_full,
            "after": after_full,
            "segment": _segment(
                trigger, before_full, after_full, around["more_before"], around["more_after"], gap_minutes,
            ),
        }
        if near_full:
            entry["quoted_context"] = near_full
        if output_dir is not None:
            directory = output_dir / _folder_name(trigger, chat)
            directory.mkdir(parents=True, exist_ok=True)
            exports: dict[str, dict[str, Any]] = {}
            for message in related:
                base_type, _ = split_type(message.get("local_type"))
                if base_type not in MEDIA_BASE_TYPES or (base_type == 49 and "file" not in message):
                    continue
                key = _key(message, username)
                if key not in exports:
                    exports[key] = media.export_message(chat, message, directory)
            note = _write_note(
                directory, keyword, chat, trigger, entry["instruction"],
                quoted_full, before_full, after_full, near_full, entry["segment"], exports,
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
