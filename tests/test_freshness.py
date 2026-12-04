from __future__ import annotations

from wechat_local_mcp import freshness


def test_auto_sync_can_be_switched_off(monkeypatch) -> None:
    for value in ("0", "off", "false"):
        monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", value)
        assert freshness.ensure_fresh() == {"auto_sync": False, "reason": "disabled"}
    monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", "nonsense")
    assert freshness.auto_sync_interval() == freshness.DEFAULT_INTERVAL_SECONDS


def test_missing_account_or_keys_is_reported_not_raised(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", "60")
    freshness.reset()
    assert freshness.ensure_fresh()["reason"] == "account_not_found"
    (tmp_path / "wechat/xwechat_files/acct_1a2b/db_storage").mkdir(parents=True)
    monkeypatch.setenv("WECHAT_CONTAINER_DIR", str(tmp_path / "wechat"))
    freshness.reset()
    assert freshness.ensure_fresh()["reason"] == "keys_file_missing"


def test_syncs_once_per_interval_and_flags_missing_message_keys(monkeypatch, tmp_path) -> None:
    (tmp_path / "wechat/xwechat_files/acct_1a2b/db_storage").mkdir(parents=True)
    keys = tmp_path / "keys.json"
    keys.write_text('{"message/message_0.db": "' + "ab" * 32 + '"}', encoding="utf-8")
    monkeypatch.setenv("WECHAT_CONTAINER_DIR", str(tmp_path / "wechat"))
    monkeypatch.setenv("WECHAT_KEYS_FILE", str(keys))
    monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", "60")
    calls = []

    def fake_sync(source, loaded, target, *, profile):
        calls.append(profile)
        return {
            "decrypted": ["message/message_0.db"], "failed": [], "elapsed_seconds": 0.1,
            "skipped_no_key": ["message/message_6.db"] if len(calls) == 1 else [],
        }

    monkeypatch.setattr(freshness, "sync_databases", fake_sync)
    freshness.reset()
    first = freshness.ensure_fresh()
    assert first["complete"] is False and first["skipped_no_key"] == ["message/message_6.db"]
    assert "message/message_6.db" in first["warning"] and "capture_keys.py" in first["warning"]
    assert freshness.ensure_fresh()["complete"] is False and calls == ["media"]  # within the interval
    forced = freshness.ensure_fresh(force=True)
    assert forced["complete"] is True and "warning" not in forced and calls == ["media", "media"]


def test_a_sync_already_running_elsewhere_is_not_an_error(monkeypatch, tmp_path) -> None:
    (tmp_path / "wechat/xwechat_files/acct_1a2b/db_storage").mkdir(parents=True)
    keys = tmp_path / "keys.json"
    keys.write_text('{"contact/contact.db": "' + "ab" * 32 + '"}', encoding="utf-8")
    monkeypatch.setenv("WECHAT_CONTAINER_DIR", str(tmp_path / "wechat"))
    monkeypatch.setenv("WECHAT_KEYS_FILE", str(keys))
    monkeypatch.setenv("WECHAT_AUTO_SYNC_SECONDS", "60")

    def busy(*args, **kwargs):
        raise RuntimeError("another sync is already running for this output directory")

    monkeypatch.setattr(freshness, "sync_databases", busy)
    freshness.reset()
    report = freshness.ensure_fresh()
    assert report["complete"] is None and "another sync" in report["note"]
