from __future__ import annotations

import inspect
import json

import pytest
from mcp.types import CallToolResult

from wechat_local_mcp.formatting import output
from wechat_local_mcp.server import (
    wechat_chat_summary,
    wechat_find_todos,
    wechat_find_todos_ui,
    wechat_list_chats,
    wechat_list_recent_chats,
    wechat_read_chat,
    wechat_read_chat_ui,
    wechat_recent_messages,
    wechat_search_messages,
)


def test_default_output_is_json_with_structured_content() -> None:
    data = {"count": 1, "items": [{"content": "请确认排期"}]}

    result = output(data)

    assert isinstance(result, CallToolResult)
    assert result.structured_content == data
    assert json.loads(result.content[0].text) == data


def test_markdown_carries_the_text_once_not_the_message_list_twice() -> None:
    data = {
        "chat": {"display_name": "示例聊天"},
        "count": 1,
        "messages": [{"time": "2026-01-01 09:00", "sender": "示例用户", "content": "请确认排期"}],
    }

    result = output(data, "markdown")

    assert result.content[0].text.startswith("# 示例聊天")
    assert "请确认排期" in result.content[0].text
    assert result.structured_content == {
        "chat": {"display_name": "示例聊天"}, "count": 1,
        "format": "markdown", "text": result.content[0].text,
    }


def test_json_text_is_compact() -> None:
    result = output({"count": 1, "items": [{"content": "请确认排期"}]})
    assert "\n" not in result.content[0].text and ": " not in result.content[0].text


def test_fit_keeps_the_newest_end_and_reports_the_cut() -> None:
    from wechat_local_mcp.formatting import fit

    items = [{"n": index, "text": "字" * 100} for index in range(10)]
    head, head_cut = fit(items, 400)
    tail, tail_cut = fit(items, 400, keep="tail")
    assert head_cut and tail_cut
    assert [item["n"] for item in head] == [0, 1, 2]
    assert [item["n"] for item in tail] == [7, 8, 9]
    assert fit(items, 10)[0] == [items[0]]  # never empty: one oversized item still comes back
    assert fit(items, 10_000) == (items, False)


def test_invalid_response_format_is_rejected() -> None:
    with pytest.raises(ValueError, match="response_format"):
        output({}, "xml")


def test_all_query_tools_default_to_json() -> None:
    tools = (
        wechat_list_recent_chats,
        wechat_read_chat_ui,
        wechat_find_todos_ui,
        wechat_list_chats,
        wechat_read_chat,
        wechat_search_messages,
        wechat_recent_messages,
        wechat_find_todos,
        wechat_chat_summary,
    )

    for tool in tools:
        assert inspect.signature(tool).parameters["response_format"].default == "json"
