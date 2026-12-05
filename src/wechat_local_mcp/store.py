from __future__ import annotations

import hashlib
import html
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree as ET

from .images import file_id_from_packed

try:
    import zstandard as zstd
except Exception:  # optional for unusual compressed rows
    zstd = None


TYPE_LABELS = {
    1: "文本", 3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情",
    48: "位置", 49: "链接/文件", 50: "通话", 10000: "系统",
}
MESSAGE_KINDS = {
    1: "text", 3: "image", 34: "voice", 42: "contact_card",
    43: "video", 47: "sticker", 48: "location", 49: "app_message",
    50: "call", 10000: "system",
}
FORWARDED_TYPE_LABELS = {
    1: "text", 2: "image", 3: "contact_card", 4: "voice", 5: "video",
    6: "link", 7: "location", 8: "file", 17: "chat_history",
    19: "mini_program", 22: "channels", 23: "channels_live",
    29: "music", 36: "mini_program", 37: "sticker",
}
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
EMOJI = {"强": "👍", "弱": "👎", "玫瑰": "🌹", "呲牙": "😁", "捂脸": "🤦", "偷笑": "🤭", "旺柴": "🐶", "破涕为笑": "😂", "哇": "😮", "爱心": "❤️", "抱拳": "🙏", "庆祝": "🎉", "拥抱": "🤗", "OK": "👌", "拳头": "✊", "吃瓜": "🍉", "流泪": "😭", "鼓掌": "👏", "好的": "👌", "微笑": "😊", "加油": "💪", "奋斗": "💪", "再见": "👋", "蛋糕": "🎂", "火": "🔥", "疑问": "❓", "大哭": "😭", "笑哭R": "😂", "赞R": "👍"}
EMOJI_RE = re.compile(r"\[([^\[\]]{1,10})\]")


def decode(value: Any, flag: Any = None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raw = bytes(value)
    if (raw.startswith(ZSTD_MAGIC) or flag == 4) and zstd:
        try:
            raw = _decompressor().decompress(raw, max_output_size=2_000_000)
        except Exception:
            return "[压缩消息解码失败]"
    return raw.decode("utf-8", "replace")


_thread_state = threading.local()


def _decompressor() -> Any:
    """One decompressor per thread: building one per message dominates bulk scans."""
    instance = getattr(_thread_state, "decompressor", None)
    if instance is None:
        instance = _thread_state.decompressor = zstd.ZstdDecompressor()
    return instance


def normalize(text: str) -> str:
    return EMOJI_RE.sub(lambda m: EMOJI.get(m.group(1), m.group(0)), text or "")


def split_type(local_type: Any) -> tuple[int, int]:
    try:
        value = int(local_type or 0)
    except (TypeError, ValueError):
        return 0, 0
    return (value & 0xFFFFFFFF, value >> 32) if value > 0xFFFFFFFF else (value, 0)


def type_label(local_type: Any) -> str:
    base, _ = split_type(local_type)
    return TYPE_LABELS.get(base, f"type={local_type}")


def table_for(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in con.execute(f"PRAGMA table_info([{table}])")}
    except sqlite3.Error:
        return set()


def _tables(root: Path) -> list[Path]:
    return sorted((root / "message").glob("message_[0-9]*.db")) if (root / "message").is_dir() else []


def load_contacts(root: Path) -> tuple[dict[str, str], dict[str, str]]:
    path = root / "contact/contact.db"
    if not path.exists():
        return {}, {}
    contacts: dict[str, str] = {}
    aliases: dict[str, str] = {}
    try:
        with _connect(path) as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contact'").fetchone():
                return contacts, aliases
            # ``stranger`` holds people met in groups; ``contact`` wins on conflicts.
            for table in ("stranger", "contact"):
                cols = _columns(con, table)
                selected = [c for c in ("username", "remark", "nick_name", "alias") if c in cols]
                if "username" not in selected:
                    continue
                for row in con.execute(f"SELECT {','.join(selected)} FROM [{table}]"):
                    username = str(row["username"] or "")
                    if not username:
                        continue
                    display = str(row["remark"] or "") if "remark" in selected else ""
                    display = display or (str(row["nick_name"] or "") if "nick_name" in selected else "") or username
                    contacts[username] = display
                    alias = str(row["alias"] or "") if "alias" in selected else ""
                    if alias:
                        aliases[username] = alias
    except sqlite3.Error:
        return {}, {}
    return contacts, aliases


def _varint(raw: bytes, index: int) -> tuple[int | None, int]:
    value = shift = 0
    while index < len(raw) and shift < 64:
        byte = raw[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
    return None, index


def packed_strings(packed: Any, depth: int = 0) -> list[str]:
    """Readable strings inside ``packed_info_data`` (a small protobuf message).

    WeChat keeps the on-disk name of an attachment there: the 32-hex id of an
    image or video, or the file name a document was saved under.
    """
    if not packed:
        return []
    raw = packed.encode("utf-8", "ignore") if isinstance(packed, str) else bytes(packed)
    found: list[str] = []
    index = 0
    while index < len(raw):
        tag, index = _varint(raw, index)
        if tag is None:
            break
        wire = tag & 7
        if wire == 0:
            value, index = _varint(raw, index)
            if value is None:
                break
        elif wire == 1:
            index += 8
        elif wire == 5:
            index += 4
        elif wire == 2:
            length, index = _varint(raw, index)
            if length is None or index + length > len(raw):
                break
            chunk = raw[index:index + length]
            index += length
            try:
                text = chunk.decode("utf-8")
            except UnicodeDecodeError:
                text = ""
            if text and text.isprintable():
                found.append(text)
            elif chunk and depth < 3:
                found.extend(packed_strings(chunk, depth + 1))
        else:
            break
    return found


def _video_details(content: str, packed: Any) -> dict[str, Any]:
    root = _xml_root(content[content.find("<?xml"):] if "<?xml" in content else content)
    node = root.find(".//videomsg") if root is not None else None
    attributes = node.attrib if node is not None else {}
    file_id = next(
        (text for text in packed_strings(packed) if re.fullmatch(r"[0-9a-f]{32}", text)),
        None,
    ) or file_id_from_packed(packed)
    return {
        "kind": "video",
        "file_id": file_id,
        "md5": str(attributes.get("md5") or "").lower() or None,
        "size_bytes": _safe_int(attributes.get("length")),
        "duration_seconds": _safe_int(attributes.get("playlength")),
    }


def _file_details(content: str, packed: Any) -> dict[str, Any] | None:
    root = _xml_root(content)
    appmsg = root.find(".//appmsg") if root is not None else None
    if appmsg is None:
        return None
    title = _node_text(appmsg, "title")
    names = [text for text in packed_strings(packed) if text != title and "." in text]
    return {
        "name": title or None,
        "saved_names": names,
        "size_bytes": _safe_int(_node_text(appmsg, "appattach/totallen")),
        "extension": _node_text(appmsg, "appattach/fileext") or None,
        "md5": _node_text(appmsg, "md5").lower() or None,
    }


def _name_map(con: sqlite3.Connection) -> dict[int, str]:
    out: dict[int, str] = {}
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'").fetchone():
        return out
    try:
        for row in con.execute("SELECT rowid, user_name FROM Name2Id"):
            out[int(row[0])] = decode(row[1])
    except sqlite3.Error:
        return {}
    return out


def _sanitize_wechat_xml(value: str) -> str:
    """Repair common legacy payload defects without changing valid XML first."""

    cleaned = re.sub(r"<\?xml[^>]*\?>", "", value)
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", cleaned)
    cleaned = re.sub(
        r"&(?!#\d+;|#x[0-9a-fA-F]+;|amp;|lt;|gt;|quot;|apos;)",
        "&amp;",
        cleaned,
    )
    return re.sub(r"<(?=https?://)", "&lt;", cleaned)


def _xml_root(content: str) -> ET.Element | None:
    xml_content = content[content.find("<msg>"):] if "<msg>" in content else content
    for candidate in (xml_content, _sanitize_wechat_xml(xml_content)):
        try:
            return ET.fromstring(candidate)
        except (ET.ParseError, ValueError):
            continue
    return None


def _node_text(node: ET.Element, *paths: str) -> str:
    for path in paths:
        value = node.findtext(path)
        if value and value.strip():
            return html.unescape(value).strip()
    return ""


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sticker_details(content: str) -> dict[str, Any]:
    root = _xml_root(content)
    emoji = root.find(".//emoji") if root is not None else None
    if emoji is None:
        return {"kind": "sticker", "recognition_status": "unrecognized"}
    attributes = emoji.attrib
    label = next(
        (
            html.unescape(str(attributes.get(name) or "")).strip()
            for name in ("desc", "attachedtext", "content", "meaning")
            if str(attributes.get(name) or "").strip()
        ),
        "",
    )
    md5 = str(attributes.get("md5") or "").lower()
    file_hint = " ".join(
        str(attributes.get(name) or "")
        for name in ("cdnurl", "encrypturl", "externurl")
    ).casefold()
    return {
        "kind": "sticker",
        "md5": md5 or None,
        "label": label or None,
        "sticker_type": _safe_int(attributes.get("type")),
        "width": _safe_int(attributes.get("width")),
        "height": _safe_int(attributes.get("height")),
        "animated": True if any(ext in file_hint for ext in (".gif", ".webp")) else None,
        "recognition_status": "metadata_label" if label else "unrecognized",
    }


def _forwarded_item(node: ET.Element, index: int, depth: int) -> dict[str, Any]:
    data_type = _safe_int(node.attrib.get("datatype")) or 0
    kind = FORWARDED_TYPE_LABELS.get(data_type, f"type_{data_type}")
    description = _node_text(node, "datadesc", "title", "desc")
    placeholders = {
        "image": "[图片]", "voice": "[语音]", "video": "[视频]",
        "file": "[文件]", "sticker": "[表情包]", "location": "[位置]",
        "contact_card": "[名片]", "chat_history": "[嵌套聊天记录]",
        "mini_program": "[小程序]", "channels": "[视频号]",
        "channels_live": "[视频号直播]", "music": "[音乐]", "link": "[链接]",
    }
    item: dict[str, Any] = {
        "index": index,
        "data_type": data_type,
        "kind": kind,
        "sender": _node_text(node, ".//sourcename"),
        "time": _node_text(node, ".//sourcetime"),
        "content": normalize(description) or placeholders.get(kind, f"[{kind}]"),
    }
    media = {
        "md5": _node_text(node, "fullmd5") or None,
        "thumbnail_md5": _node_text(node, "thumbfullmd5") or None,
        "format": _node_text(node, "datafmt") or None,
        "size_bytes": _safe_int(_node_text(node, "datasize")),
        "duration_ms": _safe_int(_node_text(node, "duration")),
    }
    if any(value is not None for value in media.values()):
        item["media"] = media
    if kind == "chat_history" and depth < 2:
        nested = _parse_forwarded_record(
            _node_text(node, "recorditem", "datadesc"), depth=depth + 1
        )
        if nested:
            item["forwarded"] = nested
    return item


def _parse_forwarded_record(
    value: str, *, depth: int = 0, limit: int = 200
) -> dict[str, Any] | None:
    nested = html.unescape(value or "").strip()
    start = nested.find("<recordinfo")
    if start >= 0:
        nested = nested[start:]
    root = None
    for candidate in (nested, _sanitize_wechat_xml(nested)):
        try:
            root = ET.fromstring(candidate)
            break
        except (ET.ParseError, ValueError):
            continue
    if root is None:
        fragments = re.findall(r"<dataitem\b.*?</dataitem>", nested, re.S)
        recovered: list[ET.Element] = []
        for fragment in fragments[:limit]:
            for candidate in (fragment, _sanitize_wechat_xml(fragment)):
                try:
                    recovered.append(ET.fromstring(candidate))
                    break
                except (ET.ParseError, ValueError):
                    continue
        if not recovered:
            return None
        items = [
            _forwarded_item(node, index + 1, depth)
            for index, node in enumerate(recovered)
        ]
        return {
            "kind": "forwarded_chat_history",
            "total": len(fragments),
            "count": len(items),
            "items": items,
            "truncated": len(fragments) > len(items),
            "partially_recovered": len(fragments) > len(items),
        }
    nodes = root.findall(".//datalist/dataitem")
    if not nodes and root.tag == "dataitem":
        nodes = [root]
    items = [
        _forwarded_item(node, index + 1, depth)
        for index, node in enumerate(nodes[:limit])
    ]
    return {
        "kind": "forwarded_chat_history",
        "total": len(nodes),
        "count": len(items),
        "items": items,
        "truncated": len(nodes) > len(items),
    }


def _app_message_details(content: str, local_type: Any) -> dict[str, Any] | None:
    if split_type(local_type)[0] != 49:
        return None
    root = _xml_root(content)
    if root is None:
        return None
    appmsg = root.find(".//appmsg")
    if appmsg is None:
        return None
    _, subtype = split_type(local_type)
    app_type = _safe_int(appmsg.findtext("type")) or subtype
    title = _node_text(appmsg, "title", "des")
    if app_type == 19 or subtype == 19:
        parsed = _parse_forwarded_record(_node_text(appmsg, "recorditem"))
        if parsed is None:
            parsed = {
                "kind": "forwarded_chat_history", "total": 0, "count": 0,
                "items": [], "truncated": False, "parse_error": True,
            }
        return parsed | {
            "title": title or None,
            "description": _node_text(appmsg, "des") or None,
            "compressed": True,
        }
    kinds = {
        5: "link", 6: "file", 33: "mini_program", 36: "mini_program",
        44: "mini_program", 57: "reply",
    }
    return {
        "kind": kinds.get(app_type, "app_message"),
        "app_type": app_type,
        "title": title or None,
        "description": _node_text(appmsg, "des") or None,
    }


def _message_kind(local_type: Any, details: dict[str, Any] | None) -> str:
    base, _ = split_type(local_type)
    if details and base == 49:
        return str(details.get("kind") or "app_message")
    return MESSAGE_KINDS.get(base, f"type_{base}")


def _format_content(local_type: Any, content: str) -> str:
    base, sub = split_type(local_type)
    if base == 1:
        return normalize(content.strip())
    if base == 3:
        return "[图片]"
    if base == 34:
        match = re.search(r'voicelength="(\d+)"', content)
        return f"[语音，约 {int(match.group(1)) / 1000:.1f} 秒]" if match else "[语音]"
    if base == 43:
        match = re.search(r'playlength="(\d+)"', content)
        return f"[视频，约 {int(match.group(1))} 秒]" if match and int(match.group(1)) else "[视频]"
    if base == 47:
        sticker = _sticker_details(content)
        label = str(sticker.get("label") or "").strip()
        return f"[表情包] {normalize(label)}".strip()
    if base == 48:
        return "[位置]"
    if base == 42:
        return "[名片]"
    if base == 50:
        return "[通话]"
    if base == 10000:
        return "[系统消息]" if re.search(r"<[a-zA-Z/!]", content) else normalize(content.strip())
    if base == 49:
        details = _app_message_details(content, local_type)
        if details and details.get("kind") == "forwarded_chat_history":
            lines = [f"[转发的聊天记录] {details.get('title') or ''}".strip()]
            for item in details.get("items", [])[:20]:
                sender = str(item.get("sender") or "").strip()
                item_content = str(item.get("content") or "").strip()
                lines.append(f"{sender}: {item_content}" if sender else item_content)
            if details.get("truncated"):
                lines.append(f"…共 {details.get('total')} 条")
            return normalize("\n".join(line for line in lines if line))
        xml_content = content[content.find("<msg>"):] if "<msg>" in content else content
        try:
            root = ET.fromstring(xml_content)
            app_type = int(root.findtext(".//type") or 0)
            title = (root.findtext(".//title") or root.findtext(".//des") or "").strip()
            if app_type == 57:
                return normalize(title) or "[引用回复]"
            if app_type == 5:
                return f"[链接] {normalize(title)}".strip()
            if app_type in (33, 36, 44):
                return f"[小程序] {normalize(title)}".strip()
            if sub == 6 or app_type == 6:
                return f"[文件] {normalize(title)}".strip()
            return f"[链接/文件] {normalize(title)}".strip()
        except Exception:
            title_match = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", content, re.S)
            title = html.unescape(title_match.group(1)).strip() if title_match else ""
            return f"[链接/文件] {normalize(title)}".strip()
    return f"[{type_label(local_type)}] {normalize(content)}".strip()


QUOTED_PLACEHOLDERS = {
    3: "[图片]", 34: "[语音]", 42: "[名片]", 43: "[视频]", 47: "[表情包]",
    48: "[位置]", 50: "[通话]",
}


def _quoted_text(quoted_type: int | None, quoted: str) -> str:
    """Readable text of a quoted message instead of its raw XML payload."""
    if quoted_type in QUOTED_PLACEHOLDERS:
        return QUOTED_PLACEHOLDERS[quoted_type]
    if "<appmsg" in quoted or "&lt;appmsg" in quoted:
        unescaped = html.unescape(quoted)
        root = _xml_root(unescaped)
        title = _node_text(root, ".//appmsg/title", ".//appmsg/des") if root is not None else ""
        if title:
            return normalize(title)
        return normalize(unescaped)
    return normalize(quoted)


def _reply(content: str, local_type: Any, contacts: dict[str, str]) -> dict[str, Any] | None:
    if split_type(local_type)[0] != 49 or "<refermsg>" not in content:
        return None
    try:
        node = ET.fromstring(content).find(".//refermsg")
        if node is None:
            return None
        display = (node.findtext("displayname") or "").strip()
        quoted = (node.findtext("content") or "").strip()
        from_user = (node.findtext("fromusr") or "").strip()
        server_id = (node.findtext("svrid") or "").strip()
        quoted_type = _safe_int((node.findtext("type") or "").strip())
    except Exception:
        display = (re.search(r"<displayname>(.*?)</displayname>", content, re.S) or ["", ""])[1].strip()
        quoted = (re.search(r"<content>(.*?)</content>", content, re.S) or ["", ""])[1].strip()
        from_user = (re.search(r"<fromusr>(.*?)</fromusr>", content, re.S) or ["", ""])[1].strip()
        server_id = (re.search(r"<svrid>(\d+)</svrid>", content) or ["", ""])[1]
        quoted_type = _safe_int((re.search(r"<refermsg>.*?<type>(\d+)</type>", content, re.S) or ["", ""])[1])
    display = display or contacts.get(from_user, from_user)
    if not display and not quoted:
        return None
    result: dict[str, Any] = {"to_name": display, "quoted": _quoted_text(quoted_type, quoted)[:500]}
    if server_id.isdigit() and int(server_id):
        # A string: 64-bit ids lose precision in JSON clients that parse numbers as doubles.
        result["server_id"] = server_id
    if quoted_type:
        result["quoted_type"] = quoted_type
    return result


def _row_message(row: sqlite3.Row, chat: dict[str, Any], contacts: dict[str, str], names: dict[int, str], self_username: str | None = None) -> dict[str, Any]:
    content = decode(row["message_content"], row["flag"]) or decode(row["compress_content"], row["flag"])
    sender_id = str(row["real_sender_id"] or "")
    sender_username = names.get(int(sender_id), "") if sender_id.isdigit() else ""
    prefix_match = re.match(r"^([^:\r\n]{1,200}):[ \t]*\r?\n", content)
    if prefix_match:
        prefix = prefix_match.group(1)
        if prefix.startswith("wxid_") or prefix == sender_username or prefix in contacts:
            sender_username = sender_username or prefix
            content = content[prefix_match.end():]
    if split_type(row["local_type"])[0] == 10000:
        sender = "系统"
    elif self_username and sender_username == self_username:
        sender = "我"
    elif chat.get("is_group", "@chatroom" in chat["username"]):
        sender = contacts.get(sender_username, sender_username) if sender_username else ""
        if sender.startswith("wxid_"):
            sender = f"群友-{sender[5:11]}"
    elif sender_username and sender_username != chat["username"]:
        sender = contacts.get(sender_username, sender_username)
    elif sender_id == "2":
        sender = "我"
    else:
        sender = chat["display_name"]
    timestamp = int(row["create_time"] or 0)
    when = datetime.fromtimestamp(timestamp, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S") if timestamp else ""
    source = decode(row["source"])
    mentions = []
    match = re.search(r"<atuserlist>(.*?)</atuserlist>", source, re.S)
    if match:
        raw = html.unescape(match.group(1))
        for token in re.split(r"[,、\s]+", re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw)):
            if token == "notify@all":
                mentions.append("所有人")
            elif token and token in contacts:
                mentions.append(contacts[token])
    base_type, _ = split_type(row["local_type"])
    details = (
        _sticker_details(content) if base_type == 47
        else _app_message_details(content, row["local_type"])
        if base_type == 49 else None
    )
    keys = row.keys()
    server_id = row["server_id"] if "server_id" in keys else None
    result = {
        "local_id": row["local_id"], "server_id": str(server_id) if server_id else None,
        "local_type": row["local_type"], "type": type_label(row["local_type"]),
        "message_kind": _message_kind(row["local_type"], details),
        "sender": sender, "sender_username": sender_username, "timestamp": timestamp, "time": when,
        "content": _format_content(row["local_type"], content), "reply_to": _reply(content, row["local_type"], contacts),
        "mentions": mentions, "compressed": bool(row["flag"] == 4),
    }
    if self_username and base_type != 10000:
        result["from_me"] = sender_username == self_username
    packed = row["packed_info_data"] if "packed_info_data" in keys else None
    if base_type == 3:
        result["image"] = {"file_id": file_id_from_packed(packed)}
    elif base_type == 43:
        result["video"] = _video_details(content, packed)
    elif base_type == 49 and details and details.get("kind") == "file":
        file_details = _file_details(content, packed)
        if file_details:
            result["file"] = file_details
    if base_type == 47 and details:
        result["sticker"] = details
    elif base_type == 49 and details:
        result["app_message"] = details
        if details.get("kind") == "forwarded_chat_history":
            result["forwarded"] = details
    return result


MEDIA_TYPE_NUMBERS = {"image": 3, "voice": 34, "sticker": 47, "video": 43, "file": 49}
MEDIA_KINDS = {number: name for name, number in MEDIA_TYPE_NUMBERS.items()}
_REQUIRED_COLUMNS = {"local_id", "local_type", "real_sender_id", "create_time", "message_content"}
_OPTIONAL_COLUMNS = (
    ("server_id", "server_id"), ("compress_content", "compress_content"),
    ("WCDB_CT_message_content", "flag"), ("source", "source"),
    ("packed_info_data", "packed_info_data"),
)
# Text this module writes around the stored payload when it formats a message.
_SYNTHETIC_TEXT = (
    "图片", "语音，约 ", " 秒", "视频，约 ", "表情包", "位置", "名片", "通话", "系统消息",
    "转发的聊天记录", "…共 ", " 条", "引用回复", "链接/文件", "小程序", "type=",
)
_EMOJI_CHARACTERS = frozenset("".join(EMOJI.values()))


def _select_list(columns: set[str]) -> list[str] | None:
    if not _REQUIRED_COLUMNS.issubset(columns):
        return None
    return ["local_id", "local_type", "real_sender_id", "create_time", "message_content"] + [
        (name if name == alias else f"{name} AS {alias}") if name in columns else f"NULL AS {alias}"
        for name, alias in _OPTIONAL_COLUMNS
    ]


def search_prefilter(query: str) -> tuple[str, list[Any], bool] | None:
    """A cheap test that can only over-match the formatted-content search.

    Formatting a stored row (XML parsing) costs far more than scanning it, so
    rows whose stored payload cannot contain the query are skipped: in SQL for
    plain-text rows, and after decompression for zstd rows. The test must
    never drop a row the full check would accept; when that cannot be
    guaranteed for a query the function returns None and every row is checked.
    Returns ``(sql_condition, parameters, applies_to_non_text_rows)``.
    """
    if not query or any(character in query for character in "&<>\"'[]\n"):
        return None  # XML escaping, emoji shortcodes and line joins change these
    for character in query:
        if character in _EMOJI_CHARACTERS:
            return None
        if ord(character) > 127 and character.lower() != character.upper():
            return None  # SQLite LIKE only folds ASCII case
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    condition = "typeof(message_content) != 'text' OR message_content LIKE ? ESCAPE '\\'"
    folded = query.casefold()
    synthetic = (
        ":" in query
        or re.fullmatch(r"[\d.\s]+", query) is not None
        or any(folded in token.casefold() for token in _SYNTHETIC_TEXT)
    )
    if synthetic:
        # Placeholders such as "[文件]" exist only after formatting: keep every non-text row.
        condition += " OR (local_type & 4294967295) != 1"
    return condition, [f"%{escaped}%"], not synthetic


class ChatStore:
    def __init__(self, root: Path, self_username: str | None = None):
        self.root = root.expanduser().resolve()
        self.self_username = self_username or None
        self.contacts, self.aliases = load_contacts(self.root)
        self._shard_index: list[tuple[Path, dict[str, str]]] | None = None
        self._directory: dict[str, str] | None = None
        self._column_cache: dict[tuple[Path, str], list[str] | None] = {}

    def ready(self) -> bool:
        return (self.root / "contact/contact.db").exists() and bool(_tables(self.root))

    def _shards(self) -> list[tuple[Path, dict[str, str]]]:
        """Message databases with the chat each ``Msg_<md5>`` table belongs to.

        Chats missing from the contact table (groups the account has left,
        some enterprise contacts) are recovered from each database's Name2Id.
        """
        if self._shard_index is None:
            known = {table_for(username): username for username in self.contacts}
            index: list[tuple[Path, dict[str, str]]] = []
            for path in _tables(self.root):
                mapping: dict[str, str] = {}
                try:
                    with closing(_connect(path)) as con:
                        tables = {
                            str(row[0]) for row in con.execute(
                                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                            )
                        }
                        mapping = {table: known[table] for table in tables if table in known}
                        unknown = tables - mapping.keys()
                        if unknown:
                            for username in _name_map(con).values():
                                table = table_for(username) if username else ""
                                if table in unknown:
                                    mapping[table] = username
                except sqlite3.Error:
                    mapping = {}
                index.append((path, mapping))
            self._shard_index = index
        return self._shard_index

    @property
    def directory(self) -> dict[str, str]:
        """Every readable chat: contacts plus chats that only exist as message tables."""
        if self._directory is None:
            directory = dict(self.contacts)
            for _, mapping in self._shards():
                for username in mapping.values():
                    directory.setdefault(username, username)
            self._directory = directory
        return self._directory

    def describe(self, username: str) -> dict[str, Any]:
        chat: dict[str, Any] = {
            "username": username,
            "display_name": self.directory.get(username, username),
            "kind": "group" if "@chatroom" in username else "contact",
        }
        if username not in self.contacts:
            chat["in_contacts"] = False
        return chat

    def list_chats(self, query: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        q = query.casefold().strip()
        rows = []
        for username, display in self.directory.items():
            if q and q not in " ".join((username, display, self.aliases.get(username, ""))).casefold():
                continue
            rows.append(self.describe(username))
        rows.sort(key=lambda x: (x["kind"] != "group", x["display_name"].casefold()))
        total = len(rows)
        page = rows[offset:offset + limit]
        return {"total": total, "count": len(page), "offset": offset, "items": page, "has_more": offset + len(page) < total, "next_offset": offset + len(page) if offset + len(page) < total else None}

    def resolve(self, chat: str) -> dict[str, Any]:
        target = chat.casefold().strip()
        if not target:
            raise ValueError("chat must not be empty")
        if chat.strip() in self.directory:
            return self.describe(chat.strip())
        exact = [
            username for username, display in self.directory.items()
            if username.casefold() == target or display.casefold() == target
            or self.aliases.get(username, "").casefold() == target
        ]
        if len(exact) == 1:
            return self.describe(exact[0])
        if len(exact) > 1:
            listed = "; ".join(f"{self.directory[u]} [{u}]" for u in exact[:10])
            raise ValueError(f"chat name is ambiguous; pass one of these usernames: {listed}")
        partial = self.list_chats(chat, limit=10)["items"]
        if not partial:
            raise ValueError(f"chat not found: {chat}")
        if len(partial) == 1:
            return partial[0]
        listed = "; ".join(f"{x['display_name']} [{x['username']}]" for x in partial)
        raise ValueError(f"chat name is ambiguous; candidates: {listed}")

    def _rows(
        self,
        usernames: Iterable[str] | None,
        start_ts: int | None,
        end_ts: int | None,
        *,
        order: str | None = None,
        per_chat_limit: int | None = None,
        where: str = "",
        params: Iterable[Any] = (),
    ) -> Iterable[tuple[sqlite3.Row, dict[str, Any], dict[int, str]]]:
        """Stored rows of the given chats (all chats when ``usernames`` is None)."""
        wanted = None if usernames is None else set(usernames)
        if wanted is not None and not wanted:
            return
        if per_chat_limit is not None and order is None:
            order = "desc"
        extra = list(params)
        for path, mapping in self._shards():
            targets = sorted(
                (table, username) for table, username in mapping.items()
                if wanted is None or username in wanted
            )
            if not targets:
                continue
            try:
                with closing(_connect(path)) as con:
                    names: dict[int, str] | None = None
                    for table, username in targets:
                        key = (path, table)
                        if key not in self._column_cache:
                            self._column_cache[key] = _select_list(_columns(con, table))
                        selected = self._column_cache[key]
                        if selected is None:
                            continue
                        clauses: list[str] = []
                        values: list[Any] = []
                        if start_ts is not None:
                            clauses.append("create_time >= ?")
                            values.append(start_ts)
                        if end_ts is not None:
                            clauses.append("create_time <= ?")
                            values.append(end_ts)
                        if where:
                            clauses.append(f"({where})")
                            values.extend(extra)
                        sql = f"SELECT {', '.join(selected)} FROM [{table}]"
                        if clauses:
                            sql += " WHERE " + " AND ".join(clauses)
                        if order == "desc":
                            sql += " ORDER BY create_time DESC, local_id DESC"
                        elif order == "asc":
                            sql += " ORDER BY create_time ASC, local_id ASC"
                        if per_chat_limit is not None:
                            sql += " LIMIT ?"
                            values.append(per_chat_limit)
                        try:
                            cursor = con.execute(sql, values)
                        except sqlite3.Error:
                            continue  # e.g. an older table layout without the filtered column
                        if names is None:
                            names = _name_map(con)
                        chat = self.describe(username) | {"is_group": "@chatroom" in username}
                        for row in cursor:
                            yield row, chat, names
            except sqlite3.Error:
                continue

    def _iter_rows(
        self, username: str, start_ts: int | None, end_ts: int | None, *, newest_first: bool = False,
    ) -> Iterable[tuple[sqlite3.Row, dict[str, Any], dict[int, str]]]:
        """Rows of one chat. Kept for scripts written against earlier versions."""
        return self._rows([username], start_ts, end_ts, order="desc" if newest_first else None)

    def _iter_many_rows(
        self, usernames: Iterable[str], start_ts: int | None, end_ts: int | None, *,
        per_chat_limit: int | None = None, newest_first: bool = False,
    ) -> Iterable[tuple[sqlite3.Row, dict[str, Any], dict[int, str]]]:
        """Rows of several chats. Kept for scripts written against earlier versions."""
        return self._rows(
            usernames, start_ts, end_ts,
            order="desc" if newest_first else None, per_chat_limit=per_chat_limit,
        )

    def _message(self, found: tuple[sqlite3.Row, dict[str, Any], dict[int, str]], with_chat: bool = False) -> dict[str, Any]:
        row, chat, names = found
        item = _row_message(row, chat, self.contacts, names, self.self_username)
        if with_chat:
            item["chat"] = {key: chat[key] for key in ("username", "display_name", "kind")}
        return item

    @staticmethod
    def _position(found: tuple[sqlite3.Row, dict[str, Any], dict[int, str]]) -> tuple[int, int]:
        return int(found[0]["create_time"] or 0), int(found[0]["local_id"] or 0)

    def count(self, username: str, start_ts: int | None = None, end_ts: int | None = None) -> int:
        clauses, values = [], []
        if start_ts is not None:
            clauses.append("create_time >= ?")
            values.append(start_ts)
        if end_ts is not None:
            clauses.append("create_time <= ?")
            values.append(end_ts)
        suffix = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        table, total = table_for(username), 0
        for path, mapping in self._shards():
            if table not in mapping:
                continue
            try:
                with closing(_connect(path)) as con:
                    total += int(con.execute(f"SELECT count(*) FROM [{table}]{suffix}", values).fetchone()[0])
            except sqlite3.Error:
                continue
        return total

    def read_chat(self, chat: str, start_ts: int | None = None, end_ts: int | None = None, limit: int = 200) -> dict[str, Any]:
        """The newest ``limit`` messages of the range, oldest first."""
        resolved = self.resolve(chat)
        rows = list(self._rows([resolved["username"]], start_ts, end_ts, per_chat_limit=limit + 1))
        rows.sort(key=self._position)
        page = rows[-limit:]
        messages = [self._message(found) for found in page]
        return {
            "chat": resolved, "count": len(messages),
            "total": self.count(resolved["username"], start_ts, end_ts),
            "has_more": len(rows) > limit,
            # Timestamp of the message just before this page, for paging further back.
            "older_timestamp": self._position(rows[-limit - 1])[0] if len(rows) > limit else None,
            "messages": messages,
        }

    def find_by_server_id(self, username: str, server_id: Any) -> dict[str, Any] | None:
        """The message a quote points at; ``refermsg.svrid`` is its server id."""
        try:
            value = int(server_id)
        except (TypeError, ValueError):
            return None
        if not value:
            return None
        for found in self._rows([username], None, None, where="server_id = ?", params=(value,), per_chat_limit=1):
            return self._message(found)
        return None

    def context(self, username: str, timestamp: int, local_id: int, before: int = 5, after: int = 0) -> dict[str, list[dict[str, Any]]]:
        """Messages just before and after one message of a chat."""
        anchor = (int(timestamp), int(local_id))
        earlier: list[Any] = []
        later: list[Any] = []
        if before > 0:
            # Messages sharing the anchor's second may sort either side of it.
            earlier = [
                found for found in self._rows([username], None, anchor[0], per_chat_limit=before + 20)
                if self._position(found) < anchor
            ]
            earlier.sort(key=self._position)
            earlier = earlier[-before:]
        if after > 0:
            later = [
                found for found in self._rows([username], anchor[0], None, order="asc", per_chat_limit=after + 20)
                if self._position(found) > anchor
            ]
            later.sort(key=self._position)
            later = later[:after]
        return {
            "before": [self._message(found) for found in earlier],
            "after": [self._message(found) for found in later],
        }

    def discussion(
        self, username: str, timestamp: int, local_id: int, *,
        gap_seconds: int = 1200, max_before: int = 60, max_after: int = 20,
    ) -> dict[str, Any]:
        """The run of conversation a message sits in.

        Walks outwards from the message while consecutive messages are at most
        ``gap_seconds`` apart, up to ``max_before`` and ``max_after`` messages.
        ``more_before`` / ``more_after`` say the run continued past the cap,
        which is the normal case in a busy group.
        """
        anchor = (int(timestamp), int(local_id))

        def walk(rows: list[Any], cap: int) -> tuple[list[Any], bool]:
            taken: list[Any] = []
            previous = anchor[0]
            for found in rows:
                at = self._position(found)[0]
                if abs(previous - at) > gap_seconds:
                    return taken, False
                if len(taken) >= cap:
                    return taken, True
                taken.append(found)
                previous = at
            return taken, False

        earlier: list[Any] = []
        later: list[Any] = []
        more_before = more_after = False
        if max_before > 0:
            rows = [
                found for found in self._rows([username], None, anchor[0], per_chat_limit=max_before + 21)
                if self._position(found) < anchor
            ]
            rows.sort(key=self._position, reverse=True)
            earlier, more_before = walk(rows, max_before)
            earlier.reverse()
        if max_after > 0:
            rows = [
                found for found in self._rows([username], anchor[0], None, order="asc", per_chat_limit=max_after + 21)
                if self._position(found) > anchor
            ]
            rows.sort(key=self._position)
            later, more_after = walk(rows, max_after)
        return {
            "before": [self._message(found) for found in earlier],
            "after": [self._message(found) for found in later],
            "more_before": more_before,
            "more_after": more_after,
        }

    def media_messages(
        self,
        chat: str,
        media_types: set[str],
        start_ts: int | None = None,
        end_ts: int | None = None,
        limit: int = 20,
        offset: int = 0,
        sender: str | None = None,
    ) -> dict[str, Any]:
        """List image, voice, sticker, video and file messages, newest first across all DB shards."""

        unknown = set(media_types) - MEDIA_TYPE_NUMBERS.keys()
        if unknown:
            raise ValueError(f"unknown media type: {', '.join(sorted(unknown))}")
        numbers = sorted(MEDIA_TYPE_NUMBERS[name] for name in media_types)
        resolved = self.resolve(chat)
        sender_key = (sender or "").casefold().strip()
        matches: list[dict[str, Any]] = []
        where = f"(local_type & 4294967295) IN ({', '.join(str(number) for number in numbers)})"
        for found in self._rows([resolved["username"]], start_ts, end_ts, where=where):
            base_type, _ = split_type(found[0]["local_type"])
            item = self._message(found)
            if base_type == 49 and "file" not in item:
                continue  # links, quotes and other app messages share type 49
            if sender_key and sender_key not in f"{item['sender']} {item['sender_username']}".casefold():
                continue
            item["media_kind"] = MEDIA_KINDS[base_type]
            matches.append(item)
        matches.sort(key=lambda item: (item["timestamp"], int(item["local_id"] or 0)), reverse=True)
        total = len(matches)
        items = matches[offset:offset + limit]
        return {
            "chat": resolved,
            "media_types": sorted(media_types),
            "total": total,
            "count": len(items),
            "offset": offset,
            "items": items,
            "has_more": offset + len(items) < total,
            "next_offset": (
                offset + len(items)
                if offset + len(items) < total
                else None
            ),
        }

    def search(
        self, query: str, chats: list[str] | None = None, start_ts: int | None = None,
        end_ts: int | None = None, limit: int = 50, offset: int = 0, sender: str | None = None,
    ) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("query must not be empty")
        usernames = [self.resolve(x)["username"] for x in chats] if chats else None
        q = query.casefold()
        sender_key = (sender or "").casefold().strip()
        prefilter = search_prefilter(query)
        where, params, every_row = prefilter if prefilter else ("", [], False)
        matches = []
        for found in self._rows(usernames, start_ts, end_ts, where=where, params=params):
            row = found[0]
            if prefilter and (every_row or split_type(row["local_type"])[0] == 1):
                stored = decode(row["message_content"], row["flag"]) or decode(row["compress_content"], row["flag"])
                if q not in stored.casefold():
                    continue
            item = self._message(found, with_chat=True)
            if q not in item["content"].casefold():
                continue
            if sender_key and sender_key not in f"{item['sender']} {item['sender_username']}".casefold():
                continue
            matches.append(item)
        matches.sort(key=lambda x: (x["timestamp"], int(x["local_id"] or 0)), reverse=True)
        total = len(matches)
        page = matches[offset:offset + limit]
        return {"query": query, "total": total, "count": len(page), "offset": offset, "items": page, "has_more": offset + len(page) < total, "next_offset": offset + len(page) if offset + len(page) < total else None}

    def todos(self, chats: list[str] | None = None, days: int = 30, limit: int = 100) -> dict[str, Any]:
        import time
        now = int(time.time())
        since = now - days * 86400
        terms = re.compile(r"待办|todo|行动项|请|需要|记得|跟进|截止|明天|下周|确认|发送|回复|安排|完成|提交|deadline|follow up|please|need to|action", re.I)
        candidates: list[dict[str, Any]] = []
        usernames = [self.resolve(x)["username"] for x in chats] if chats else None
        for found in self._rows(usernames, since, None):
            item = self._message(found, with_chat=True)
            if item["content"] and terms.search(item["content"]) and not item["content"].startswith("["):
                score = len(terms.findall(item["content"])) + (2 if re.search(r"待办|todo|截止|deadline|行动项", item["content"], re.I) else 0)
                candidates.append(item | {"todo_score": score})
        candidates.sort(key=lambda x: (x["todo_score"], x["timestamp"]), reverse=True)
        return {"days": days, "count": min(len(candidates), limit), "items": candidates[:limit], "heuristic": True}

    def latest_by_chat(self, kind: str = "all") -> dict[str, int]:
        """Timestamp of the newest message of every chat that has messages."""
        latest: dict[str, int] = {}
        for path, mapping in self._shards():
            try:
                with closing(_connect(path)) as con:
                    for table, username in mapping.items():
                        is_group = "@chatroom" in username
                        if (kind == "group" and not is_group) or (kind == "contact" and is_group):
                            continue
                        try:
                            newest = con.execute(f"SELECT MAX(create_time) FROM [{table}]").fetchone()[0]
                        except sqlite3.Error:
                            continue
                        if newest is not None and int(newest) > latest.get(username, -1):
                            latest[username] = int(newest)
            except sqlite3.Error:
                continue
        return latest

    def recent_chats(self, limit: int = 50, offset: int = 0, kind: str = "all") -> dict[str, Any]:
        """Chats ordered by their latest message, newest first.

        Only the newest timestamp of every chat is read to build the order; the
        last message itself is decoded for the returned page alone.
        """
        order = sorted(self.latest_by_chat(kind).items(), key=lambda pair: (-pair[1], pair[0]))
        total = len(order)
        items = []
        for username, newest in order[offset:offset + limit]:
            item: dict[str, Any] = self.describe(username) | {
                "last_timestamp": newest,
                "last_time": datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M:%S"),
                "last_sender": "",
                "last_message": "",
            }
            rows = list(self._rows([username], None, None, per_chat_limit=1))
            if rows:
                message = self._message(max(rows, key=self._position))
                text = " ".join(str(message["content"] or "").split())
                item["last_sender"] = message["sender"]
                item["last_message"] = text if len(text) <= 120 else text[:120] + "…"
            items.append(item)
        end = offset + len(items)
        return {"total": total, "count": len(items), "offset": offset, "items": items,
                "has_more": end < total, "next_offset": end if end < total else None}

    def recent(self, chats: list[str] | None = None, limit: int = 50) -> dict[str, Any]:
        if chats:
            usernames = [self.resolve(x)["username"] for x in chats]
        else:
            # The newest ``limit`` messages can only come from the ``limit`` most recently active chats.
            order = sorted(self.latest_by_chat().items(), key=lambda pair: (-pair[1], pair[0]))
            usernames = [username for username, _ in order[:limit]]
        items = [
            self._message(found, with_chat=True)
            for found in self._rows(usernames, None, None, per_chat_limit=limit)
        ]
        items.sort(key=lambda item: (item["timestamp"], int(item["local_id"] or 0)), reverse=True)
        return {"count": min(limit, len(items)), "items": items[:limit]}
