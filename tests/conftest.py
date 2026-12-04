from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_from_real_wechat(monkeypatch, tmp_path):
    """Tests must never sync, read or write the developer's own WeChat data."""
    monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", "0")
    monkeypatch.setenv("WECHAT_CONTAINER_DIR", str(tmp_path / "no-wechat-here"))
    monkeypatch.setenv("WECHAT_DECRYPTED_DIR", str(tmp_path / "no-snapshot-here"))
    monkeypatch.setenv("WECHAT_KEYS_FILE", str(tmp_path / "no-keys.json"))
    monkeypatch.setenv("WECHAT_MEDIA_TEXT_DIR", str(tmp_path / "media-text"))
    monkeypatch.setenv("WECHAT_COLLECT_STATE_FILE", str(tmp_path / "collect-state.json"))
    monkeypatch.delenv("WECHAT_WXID", raising=False)
    monkeypatch.delenv("WECHAT_MAX_RESPONSE_CHARS", raising=False)
