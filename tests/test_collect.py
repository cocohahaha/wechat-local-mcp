"""Chat directory, fast search, paging, attachments and the @bot collect flow.

Everything here runs on synthetic databases and files built in tmp_path.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import md5
import json
from pathlib import Path
import sqlite3

import pytest
import zstandard as zstd

from wechat_local_mcp import collect, server
from wechat_local_mcp.attachments import locate_file, locate_video
from wechat_local_mcp.media import MediaTextExtractor
from wechat_local_mcp.store import ChatStore, packed_strings, search_prefilter

ME = "wxid_me"
GROUP = "team@chatroom"
LEFT_GROUP = "gone@chatroom"
T0 = 1_794_800_000
MONTH = datetime.fromtimestamp(T0).strftime("%Y-%m")
VIDEO_ID = "ab" * 16
COLUMNS = (
    "(local_id INTEGER, server_id INTEGER, local_type INTEGER, real_sender_id INTEGER, "
    "create_time INTEGER, message_content, WCDB_CT_message_content INTEGER, source TEXT, "
    "packed_info_data BLOB)"
)


def table(username: str) -> str:
    return "Msg_" + md5(username.encode()).hexdigest()


def packed(text: str) -> bytes:
    """A protobuf-shaped blob carrying one string in a nested field, as WeChat stores it."""
    inner = b"\x08\x00\x12" + bytes([len(text.encode())]) + text.encode()
    return b"\x08\x02\x10\x33\x3a" + bytes([len(inner) + 2]) + b"\x0a" + bytes([len(inner)]) + inner


def quote_xml(text: str, server_id: int, quoted_type: int = 1, quoted: str = "原话") -> str:
    return (
        f"<msg><appmsg><title>{text}</title><type>57</type>"
        f"<refermsg><type>{quoted_type}</type><svrid>{server_id}</svrid><fromusr>wxid_alice</fromusr>"
        f"<displayname>Alice</displayname><content>{quoted}</content></refermsg></appmsg></msg>"
    )


def file_xml(name: str, size: int) -> str:
    return (
        f"<msg><appmsg><title>{name}</title><type>6</type><appattach><totallen>{size}</totallen>"
        f"<fileext>pdf</fileext></appattach><md5>{'c' * 32}</md5></appmsg></msg>"
    )


@pytest.fixture
def world(tmp_path: Path):
    snapshot, account = tmp_path / "snapshot", tmp_path / "account"
    (snapshot / "contact").mkdir(parents=True)
    (snapshot / "message").mkdir(parents=True)
    with sqlite3.connect(snapshot / "contact/contact.db") as con:
        con.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
        con.executemany("INSERT INTO contact VALUES (?, ?, ?, ?)", [
            (ME, "", "我自己", "me_alias"), ("wxid_alice", "Alice", "", "alice_wx"),
            (GROUP, "项目群", "", ""), ("wxid_bob", "Bob", "", ""),
        ])
    document = b"%PDF-1.7 fake report"
    rows = [
        # (local_id, server_id, type, sender name-id, time, content, flag, packed)
        (1, 9001, 1, 2, T0, "周五前把报价发给客户", 0, None),
        (2, 9002, 3, 2, T0 + 10, "", 0, None),
        (3, 9003, 43, 2, T0 + 20, f'<msg><videomsg length="2048" playlength="12" md5="{"d" * 32}" /></msg>', 0, VIDEO_ID.encode()),
        (4, 9004, 49 | (6 << 32), 2, T0 + 30, file_xml("报价单.pdf", len(document)), 0, packed("报价单(1).pdf")),
        (5, 9005, 34, 2, T0 + 40, '<msg><voicemsg voicelength="2000" /></msg>', 0, None),
        (6, 9006, 49 | (57 << 32), 1, T0 + 50, zstd.ZstdCompressor().compress(quote_xml("@bot 记一下这个报价", 9001).encode()), 4, None),
        (7, 9007, 1, 3, T0 + 60, "@Bot 这条不是我发的", 0, None),
        (8, 9008, 49 | (57 << 32), 1, T0 + 70, quote_xml("@bot 存图", 9002, 3, "&lt;msg&gt;&lt;img /&gt;&lt;/msg&gt;"), 0, None),
        (9, 9009, 49 | (57 << 32), 1, T0 + 80, quote_xml("@bot 这条引用找不到", 4242), 0, None),
    ]
    with sqlite3.connect(snapshot / "message/message_0.db") as con:
        con.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
        con.executemany("INSERT INTO Name2Id VALUES (?)", [(ME,), ("wxid_alice",), ("wxid_bob",), (GROUP,), (LEFT_GROUP,)])
        con.execute(f"CREATE TABLE [{table(GROUP)}] {COLUMNS}")
        con.executemany(f"INSERT INTO [{table(GROUP)}] VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)", rows)
        con.execute(f"CREATE TABLE [{table(LEFT_GROUP)}] {COLUMNS}")
        con.execute(f"INSERT INTO [{table(LEFT_GROUP)}] VALUES (1, 1, 1, 2, ?, '退群前的最后一条', 0, '', NULL)", (T0 - 500,))
    with sqlite3.connect(snapshot / "message/media_0.db") as con:
        con.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE VoiceInfo(chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, svr_id INTEGER, voice_data BLOB)")
        con.execute("INSERT INTO Name2Id VALUES (?)", (GROUP,))
        con.execute("INSERT INTO VoiceInfo VALUES (1, ?, 5, 9005, ?)", (T0 + 40, b"\x02#!SILK_V3\x00\x00"))
    image = account / "cache" / MONTH / "Message" / md5(GROUP.encode()).hexdigest() / "Image" / f"2_{T0 + 10}.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"\xff\xd8\xff" + b"picture" * 20)
    (account / "msg/video" / MONTH).mkdir(parents=True)
    (account / "msg/video" / MONTH / f"{VIDEO_ID}.mp4").write_bytes(b"video-bytes")
    (account / "msg/file" / MONTH).mkdir(parents=True)
    (account / "msg/file" / MONTH / "报价单.pdf").write_bytes(b"an older file with the same name")
    (account / "msg/file" / MONTH / "报价单(1).pdf").write_bytes(document)
    return snapshot, account, tmp_path


@pytest.fixture
def tools(world, monkeypatch):
    snapshot, account, tmp_path = world
    monkeypatch.setattr(
        "wechat_local_mcp.media._ocr_image",
        lambda path: {"text": "报价 12 万", "engine": "t", "confidence": 0.9, "blocks": [{"box": [0] * 400}]},
    )
    monkeypatch.setattr(
        "wechat_local_mcp.media._transcribe_voice",
        lambda data, language, model: {"text": "语音里说周五", "engine": "t", "model": model, "language": language, "segments": []},
    )

    def write_wav(voice_data):
        from contextlib import contextmanager

        @contextmanager
        def manager():
            path = tmp_path / "decoded.wav"
            path.write_bytes(b"RIFFfake")
            yield path
        return manager()

    monkeypatch.setattr("wechat_local_mcp.media._voice_wav", write_wav)
    extractor = MediaTextExtractor(snapshot=snapshot, account=account, cache=tmp_path / "text", image_cache=tmp_path / "images")
    extractor.store.self_username = ME
    monkeypatch.setattr(server, "_store", lambda: ChatStore(snapshot, ME))
    monkeypatch.setattr(server, "_media", lambda: extractor)
    return server


def test_chats_missing_from_contacts_are_still_readable(world) -> None:
    store = ChatStore(world[0], ME)
    listed = store.list_chats("gone")["items"]
    assert listed == [{"username": LEFT_GROUP, "display_name": LEFT_GROUP, "kind": "group", "in_contacts": False}]
    assert store.read_chat(LEFT_GROUP)["messages"][0]["content"] == "退群前的最后一条"
    assert store.search("退群前")["total"] == 1
    assert LEFT_GROUP in [item["username"] for item in store.recent_chats()["items"]]


def test_chat_can_be_resolved_by_wechat_id_and_ambiguity_lists_usernames(world) -> None:
    store = ChatStore(world[0], ME)
    assert store.resolve("alice_wx")["username"] == "wxid_alice"
    with sqlite3.connect(world[0] / "contact/contact.db") as con:
        con.execute("INSERT INTO contact VALUES ('wxid_alice2', 'Alice', '', '')")
    with pytest.raises(ValueError, match=r"Alice \[wxid_alice\]; Alice \[wxid_alice2\]"):
        ChatStore(world[0], ME).resolve("Alice")
    assert ChatStore(world[0], ME).resolve("wxid_alice2")["display_name"] == "Alice"


def test_own_messages_are_marked_in_groups(world) -> None:
    messages = ChatStore(world[0], ME).read_chat("项目群")["messages"]
    assert [(m["local_id"], m["sender"], m["from_me"]) for m in messages[5:7]] == [(6, "我", True), (7, "Bob", False)]


@pytest.mark.parametrize("query", ["@bot", "报价", "周五", "文件", "视频", "12", "Alice", "a&b", "[图片]", "不存在的词"])
def test_prefiltered_search_matches_the_full_scan(world, query, monkeypatch) -> None:
    store = ChatStore(world[0], ME)
    fast = [(m["chat"]["username"], m["local_id"]) for m in store.search(query, limit=100)["items"]]
    monkeypatch.setattr("wechat_local_mcp.store.search_prefilter", lambda _: None)
    full = [(m["chat"]["username"], m["local_id"]) for m in ChatStore(world[0], ME).search(query, limit=100)["items"]]
    assert fast == full


def test_search_finds_compressed_rows_and_ignores_case(world) -> None:
    found = ChatStore(world[0], ME).search("@BOT")
    assert [m["local_id"] for m in found["items"]] == [9, 8, 7, 6]
    assert search_prefilter("报价") is not None and search_prefilter("a<b") is None
    assert search_prefilter("Straße") is None  # LIKE cannot fold non-ASCII case


def test_quote_points_at_the_quoted_message(world) -> None:
    store = ChatStore(world[0], ME)
    trigger = store.search("记一下")["items"][0]
    assert trigger["reply_to"]["server_id"] == "9001" and trigger["compressed"] is True
    assert store.find_by_server_id(GROUP, "9001")["content"] == "周五前把报价发给客户"
    assert store.search("存图")["items"][0]["reply_to"]["quoted"] == "[图片]"
    around = store.context(GROUP, T0 + 50, 6, before=2, after=1)
    assert [m["local_id"] for m in around["before"]] == [4, 5]
    assert [m["local_id"] for m in around["after"]] == [7]


def test_packed_strings_and_attachment_lookup(world) -> None:
    assert packed_strings(packed("报价单(1).pdf")) == ["报价单(1).pdf"]
    assert packed_strings(b"\xff\xff\xff") == [] and packed_strings(None) == []
    account = world[1]
    video = locate_video(account, T0, {"file_id": VIDEO_ID, "md5": None})
    assert video["status"] == "ok" and video["path"].endswith(f"{VIDEO_ID}.mp4")
    assert locate_video(account, T0, {"file_id": "ef" * 16})["status"] == "not_downloaded"
    # The saved name from packed_info_data wins, and the size confirms it.
    document = locate_file(account, T0, {"name": "报价单.pdf", "saved_names": ["报价单(1).pdf"], "size_bytes": 20})
    assert document["path"].endswith("报价单(1).pdf") and document["matched"] == "name_and_size"
    by_name = locate_file(account, T0, {"name": "报价单.pdf", "saved_names": [], "size_bytes": 999})
    assert by_name["matched"] == "name" and by_name["expected_size_bytes"] == 999
    assert locate_file(account, T0, {"name": "../../etc/passwd", "saved_names": []})["status"] == "unavailable"
    assert locate_file(account, T0, {"name": "没下载.pdf", "saved_names": []})["status"] == "not_downloaded"


def test_read_chat_is_compact_and_pages_without_gaps(tools) -> None:
    whole = tools.wechat_read_chat("项目群").structured_content
    assert whole["count"] == 9 and whole["total_in_range"] == 9 and whole["has_more"] is False
    image, video, document, voice = whole["messages"][1:5]
    assert image["content"] == "报价 12 万" and image["media"]["status"] == "ok"
    assert "blocks" not in json.dumps(whole)  # OCR geometry stays out of the compact form
    assert video["media"]["path"].endswith(".mp4") and video["content"] == "[视频，约 12 秒]"
    assert document["media"]["path"].endswith("报价单(1).pdf")
    assert voice["content"] == "语音里说周五"
    assert whole["snapshot"] == {"auto_sync": False, "reason": "disabled"}

    seen: list[int] = []
    end_time = None
    for _ in range(20):
        page = tools.wechat_read_chat("项目群", end_time=end_time, max_chars=700).structured_content
        assert len(page["messages"]) < 9 and page["truncated_by_size"] == page["has_more"]
        seen = [m["local_id"] for m in page["messages"]] + seen
        if not page["has_more"]:
            break
        end_time = page["next_end_time"]
    assert seen == list(range(1, 10))

    by_limit = tools.wechat_read_chat("项目群", limit=3).structured_content
    assert [m["local_id"] for m in by_limit["messages"]] == [7, 8, 9] and by_limit["has_more"] is True
    older = tools.wechat_read_chat("项目群", limit=3, end_time=by_limit["next_end_time"]).structured_content
    assert [m["local_id"] for m in older["messages"]] == [4, 5, 6]


def test_search_pages_by_size_and_full_detail_keeps_metadata(tools) -> None:
    first = tools.wechat_search_messages("@bot", max_chars=400, include_media=False).structured_content
    assert first["total"] == 4 and first["has_more"] and first["next_offset"] == first["count"]
    rest = tools.wechat_search_messages("@bot", offset=first["next_offset"], include_media=False).structured_content
    assert [m["local_id"] for m in first["items"] + rest["items"]] == [9, 8, 7, 6]
    assert first["items"][0]["chat"] == {"display_name": "项目群", "username": GROUP}
    full = tools.wechat_search_messages("记一下", detail="full").structured_content["items"][0]
    assert full["server_id"] == "9006" and full["reply_to"]["server_id"] == "9001"
    assert tools.wechat_search_messages("@bot", sender="Bob").structured_content["total"] == 1


def test_collect_returns_instruction_quote_context_and_attachments(tools, tmp_path) -> None:
    data = tools.wechat_collect().structured_content
    assert data["keyword"] == "@bot" and data["total"] == 4
    by_id = {item["local_id"]: item for item in data["triggers"]}
    assert by_id[6]["instruction"] == "记一下这个报价" and by_id[6]["from_me"] is True
    assert by_id[6]["quoted"]["content"] == "周五前把报价发给客户"
    # The whole run of conversation comes back in order, the quoted message in its place.
    assert [m["local_id"] for m in by_id[6]["context"]] == [1, 2, 3, 4, 5]
    # What matters is what was said before the trigger; later messages come only on request.
    assert by_id[6]["after"] == [] and by_id[6]["segment"]["more_after"] is False
    assert by_id[6]["context"][1]["content"] == "报价 12 万"
    assert by_id[6]["segment"]["participants"] == ["Alice", "我"]
    assert by_id[6]["segment"]["messages"] == 6 and by_id[6]["segment"]["more_before"] is False
    later = tools.wechat_collect(keyword="记一下", context_after=20).structured_content["triggers"][0]
    assert [m["local_id"] for m in later["after"]] == [7, 8, 9]
    assert later["segment"]["participants"] == ["Alice", "我", "Bob"] and later["segment"]["messages"] == 9
    assert "quoted_context" not in by_id[6]
    assert by_id[8]["quoted"]["local_id"] == 2 and by_id[8]["quoted"]["media"]["path"].endswith(".jpg")
    assert by_id[9]["quoted"] is None and by_id[9]["quoted_missing"] is True
    assert "from_me" not in by_id[7]

    mine = tools.wechat_collect(mine_only=True, context_before=0).structured_content
    assert [item["local_id"] for item in mine["triggers"]] == [9, 8, 6]
    assert tools.wechat_collect(keyword="存图").structured_content["total"] == 1
    assert tools.wechat_collect(start_time=datetime.fromtimestamp(T0 + 75).isoformat()).structured_content["total"] == 1


def test_collect_archives_a_note_with_the_original_files(tools, tmp_path) -> None:
    out = tmp_path / "vault" / "微信收集"
    data = tools.wechat_collect(keyword="记一下", output_dir=str(out)).structured_content
    entry = data["triggers"][0]
    folder = Path(entry["folder"])
    assert folder.parent == out and Path(entry["note"]) == folder / "note.md"
    names = sorted(path.name for path in folder.iterdir())
    assert len(names) == 5 and "note.md" in names
    assert {Path(name).suffix for name in names} == {".md", ".jpg", ".mp4", ".pdf", ".wav"}
    assert next(folder.glob("*.pdf")).read_bytes() == b"%PDF-1.7 fake report"
    note = (folder / "note.md").read_text(encoding="utf-8")
    assert "指令：@bot 这个报价" in note and "周五前把报价发给客户" in note
    assert "## 整理" in note and "← 记一下" in note and note.index("## 整理") < note.index("## 对话")
    assert "![" in note and ".mp4" in note and 'chat: "项目群"' in note
    assert {item["status"] for item in entry["exports"]} == {"exported"}

    # What the agent wrote under 整理 survives collecting the same trigger again.
    (folder / "note.md").write_text(note.replace(collect.SUMMARY_PLACEHOLDER, "结论：周五前报价，12 万。"), encoding="utf-8")
    again = tools.wechat_collect(keyword="记一下", output_dir=str(out)).structured_content
    assert {item["status"] for item in again["triggers"][0]["exports"]} == {"skipped_existing"}
    rewritten = (folder / "note.md").read_text(encoding="utf-8")
    assert "结论：周五前报价，12 万。" in rewritten and collect.SUMMARY_PLACEHOLDER not in rewritten


TALK = "talk@chatroom"


def add_talk(snapshot: Path, rows: list[tuple]) -> None:
    """A second group whose messages are spread over time: (local_id, server_id, sender, minute, text)."""
    with sqlite3.connect(snapshot / "contact/contact.db") as con:
        con.execute("INSERT INTO contact VALUES (?, '讨论群', '', '')", (TALK,))
    with sqlite3.connect(snapshot / "message/message_0.db") as con:
        con.execute("INSERT INTO Name2Id VALUES (?)", (TALK,))
        con.execute(f"CREATE TABLE [{table(TALK)}] {COLUMNS}")
        con.executemany(
            f"INSERT INTO [{table(TALK)}] VALUES (?, ?, ?, ?, ?, ?, 0, '', NULL)",
            [(lid, sid, kind, who, T0 + minute * 60, text) for lid, sid, who, minute, text, kind in rows],
        )


def test_collect_brings_the_discussion_and_stops_where_the_chat_went_quiet(tools, world) -> None:
    add_talk(world[0], [
        (1, 7001, 2, 0, "上周的旧话题", 1),
        (2, 7002, 2, 1, "旧话题的回应", 1),
        # 40 quiet minutes, then the discussion the instruction is about
        (3, 7003, 2, 41, "预算要不要加到 30 万", 1),
        (4, 7004, 3, 43, "我觉得 25 万够了", 1),
        (5, 7005, 2, 50, "那先按 25 万报", 1),
        (6, 7006, 1, 52, "@bot 整理一下这段预算讨论", 1),
        (7, 7007, 3, 55, "另外交付日期是 20 号", 1),
        # another quiet stretch
        (8, 7008, 2, 120, "明天聚餐吗", 1),
    ])
    entry = tools.wechat_collect(chats=["讨论群"]).structured_content["triggers"][0]
    assert entry["after"] == [] and entry["segment"]["messages"] == 4
    entry = tools.wechat_collect(chats=["讨论群"], context_after=20).structured_content["triggers"][0]
    assert entry["instruction"] == "整理一下这段预算讨论" and entry["quoted"] is None
    assert [m["content"] for m in entry["context"]] == ["预算要不要加到 30 万", "我觉得 25 万够了", "那先按 25 万报"]
    assert [m["content"] for m in entry["after"]] == ["另外交付日期是 20 号"]
    segment = entry["segment"]
    assert segment["messages"] == 5 and segment["participants"] == ["Alice", "Bob", "我"]
    assert segment["more_before"] is False and segment["more_after"] is False
    assert "read_earlier_with" not in segment

    # A wider gap joins the earlier topic; gap_minutes=0 falls back to plain counts.
    wide = tools.wechat_collect(chats=["讨论群"], gap_minutes=45, context_after=20).structured_content["triggers"][0]
    assert len(wide["context"]) == 5 and len(wide["after"]) == 1
    fixed = tools.wechat_collect(chats=["讨论群"], gap_minutes=0, context_before=1, context_after=2).structured_content["triggers"][0]
    assert [m["local_id"] for m in fixed["context"]] == [5] and [m["local_id"] for m in fixed["after"]] == [7, 8]


def test_busy_discussion_is_capped_and_says_how_to_read_on(tools, world) -> None:
    rows = [(i, 7000 + i, 2 + i % 2, i, f"第 {i} 句", 1) for i in range(1, 31)]
    rows.append((31, 7031, 1, 31, "@bot 把今天的讨论整理成纪要", 1))
    add_talk(world[0], rows)
    entry = tools.wechat_collect(chats=["讨论群"], context_before=10).structured_content["triggers"][0]
    assert [m["local_id"] for m in entry["context"]] == list(range(21, 31))
    segment = entry["segment"]
    assert segment["more_before"] is True and segment["read_earlier_with"]["tool"] == "wechat_read_chat"
    earlier = tools.wechat_read_chat("讨论群", end_time=segment["read_earlier_with"]["end_time"], limit=5).structured_content
    assert earlier["messages"][-1]["local_id"] == 21  # the boundary message repeats once, nothing is skipped

    # One trigger that is too long for the answer loses its far end, not the answer its size limit.
    small = tools.wechat_collect(chats=["讨论群"], max_chars=900).structured_content["triggers"][0]
    assert 0 < len(small["context"]) < 30 and small["context"][-1]["local_id"] == 30
    assert small["segment"]["trimmed_to_fit"] is True and small["segment"]["more_before"] is True
    assert small["segment"]["read_earlier_with"]["end_time"] == small["context"][0]["time"]
    assert len(json.dumps(small, ensure_ascii=False, separators=(",", ":"))) <= 900


def test_quoted_message_from_an_earlier_discussion_brings_its_own_surroundings(tools, world, tmp_path) -> None:
    add_talk(world[0], [
        (1, 7001, 2, 0, "合同第三条要改", 1),
        (2, 7002, 3, 2, "改成 30 天账期", 1),
        (3, 7003, 2, 4, "同意", 1),
        (4, 7004, 3, 300, "今天开会吗", 1),
        (5, 7005, 1, 301, quote_xml("@bot 把这件事归档", 7001), 49 | (57 << 32)),
    ])
    out = tmp_path / "归档"
    entry = tools.wechat_collect(chats=["讨论群"], output_dir=str(out)).structured_content["triggers"][0]
    assert entry["quoted"]["content"] == "合同第三条要改"
    assert [m["content"] for m in entry["context"]] == ["今天开会吗"]
    assert [m["content"] for m in entry["quoted_context"]] == ["改成 30 天账期", "同意"]
    note = Path(entry["note"]).read_text(encoding="utf-8")
    assert "## 被引用消息前后的对话" in note and "改成 30 天账期" in note
    assert 'participants: ["Bob", "我"]' in note


def test_media_time_budget_is_shared_by_all_triggers_of_one_call(world, tools, monkeypatch) -> None:
    budgets: list[float] = []
    extractor = server._media()
    original = extractor.enrich_messages

    def spy(messages, **kwargs):
        budgets.append(kwargs["budget_seconds"])
        return original(messages, **kwargs)

    monkeypatch.setattr(extractor, "enrich_messages", spy)
    clock = iter(range(0, 1000, 15))
    monkeypatch.setattr(collect.time, "monotonic", lambda: next(clock))
    collect.collect(ChatStore(world[0], ME), extractor, keyword="@bot", budget_seconds=20)
    assert budgets == [5, 0.0, 0.0, 0.0]


def test_collect_only_new_remembers_what_it_handed_out(tools) -> None:
    first = tools.wechat_collect(only_new=True, limit=3).structured_content
    assert first["count"] == 3 and first["marked_collected"] is True
    second = tools.wechat_collect(only_new=True).structured_content
    assert [item["local_id"] for item in second["triggers"]] == [6] and second["already_collected"] == 3
    assert tools.wechat_collect(only_new=True).structured_content["total"] == 0
    assert tools.wechat_collect().structured_content["total"] == 4  # nothing is hidden without only_new
    peek = tools.wechat_collect(keyword="存图", only_new=True, mark=False).structured_content
    assert peek["total"] == 1 and peek["marked_collected"] is False
    assert tools.wechat_collect(keyword="存图", only_new=True).structured_content["total"] == 1


def test_only_new_marks_just_what_fit_in_the_answer(tools) -> None:
    first = tools.wechat_collect(only_new=True, context_before=0, max_chars=300).structured_content
    assert first["count"] < 4 and first["has_more"] is True and first["next_offset"] is None
    seen = [item["local_id"] for item in first["triggers"]]
    for _ in range(6):
        page = tools.wechat_collect(only_new=True, context_before=0, max_chars=300).structured_content
        seen += [item["local_id"] for item in page["triggers"]]
        if not page["has_more"]:
            break
    assert sorted(seen) == [6, 7, 8, 9]


def test_scripts_written_for_earlier_versions_still_iterate_rows(world) -> None:
    from wechat_local_mcp.store import _row_message

    store = ChatStore(world[0])
    resolved = store.resolve("项目群")
    rows = list(store._iter_rows(resolved["username"], T0, T0 + 30))
    messages = [_row_message(row, resolved, store.contacts, names) for row, _, names in rows]
    assert [m["local_id"] for m in messages] == [1, 2, 3, 4]
    assert "from_me" not in messages[0] and messages[0]["sender"] == "Alice"
    assert len(list(store._iter_many_rows([GROUP, LEFT_GROUP], None, None, per_chat_limit=1, newest_first=True))) == 2


def test_export_media_writes_every_kind_and_reports_what_is_missing(tools, world, tmp_path) -> None:
    (world[1] / "msg/video" / MONTH / f"{VIDEO_ID}.mp4").unlink()
    out = tmp_path / "export"
    data = tools.wechat_export_media("项目群", str(out)).structured_content
    assert data["total"] == 4 and data["result"] == {"exported": 3, "not_downloaded": 1}
    assert sorted(path.suffix for path in out.iterdir()) == [".jpg", ".pdf", ".wav"]
    only_files = tools.wechat_export_media("项目群", str(out), kinds=["file"]).structured_content
    assert only_files["result"] == {"skipped_existing": 1}
    with pytest.raises(ValueError, match="kinds"):
        tools.wechat_export_media("项目群", str(out), kinds=["sticker"])


def test_markdown_format_is_a_dense_transcript(tools) -> None:
    result = tools.wechat_read_chat("项目群", response_format="markdown")
    text = result.content[0].text
    assert "**我**：@bot 记一下这个报价（回复 Alice：原话）" in text
    assert "messages" not in result.structured_content and result.structured_content["text"] == text
    collected = tools.wechat_collect(mine_only=True, limit=1, offset=2, context_after=5, response_format="markdown").content[0].text
    assert "指令：记一下这个报价" in collected and "被引用的消息：" in collected
    assert "触发之前：" in collected and "触发之后：" in collected and "参与者 Alice、我、Bob" in collected
