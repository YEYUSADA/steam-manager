"""VDF 解析/序列化与 loginusers.vdf 管理（备份/回滚）测试。"""

from __future__ import annotations

import pytest

from steam_manager.switcher.loginusers import LoginUsersError, LoginUsersManager
from steam_manager.utils.vdf import VdfParseError, dump_vdf, load_vdf, parse_vdf, save_vdf

SID_MAIN = "76561198000000001"
SID_ALT = "76561198000000002"


def test_parse_vdf_nested_structure(sample_loginusers):
    data = parse_vdf(sample_loginusers)
    users = data["users"]
    assert set(users) == {SID_MAIN, SID_ALT}
    assert users[SID_ALT]["AccountName"] == "alt_login"
    assert users[SID_ALT]["MostRecent"] == "1"
    assert users[SID_MAIN]["Timestamp"] == "1700000000"


def test_dump_and_parse_roundtrip_preserves_values_and_escapes(tmp_path):
    original = {
        "users": {
            SID_MAIN: {
                "AccountName": "a b",
                "PersonaName": 'He said "hi"',
                "Path": r"C:\Program Files\Steam",
                "Multi": "line1\nline2",
            }
        },
        "empty": {},
    }
    text = dump_vdf(original)
    assert parse_vdf(text) == original
    path = tmp_path / "loginusers.vdf"
    save_vdf(path, original)
    assert load_vdf(path) == original


def test_parse_vdf_supports_comments_and_duplicate_keys_last_wins():
    text = """
    // comment
    "users"
    {
        "1" { "a" "1" "a" "2" } // overwrite
    }
    """
    assert parse_vdf(text) == {"users": {"1": {"a": "2"}}}


@pytest.mark.parametrize(
    "bad_text",
    [
        '"users" { "1" { "a" "b" }',  # 未闭合的块
        '"users" { "unterminated }',
        '"users" }',
        '"key_without_value"',
    ],
)
def test_parse_vdf_rejects_malformed_input(bad_text):
    with pytest.raises(VdfParseError):
        parse_vdf(bad_text)


def test_loginusers_manager_reads_fields(tmp_path, sample_loginusers):
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(sample_loginusers, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    assert manager.exists()
    assert manager.get_most_recent() == SID_ALT
    assert manager.get_account_name(SID_ALT) == "alt_login"
    assert manager.get_timestamp(SID_MAIN) == 1700000000
    assert manager.has_user(SID_MAIN)
    assert not manager.has_user("76561198000000009")


def test_set_most_recent_creates_backup_and_switches_flags(tmp_path, sample_loginusers):
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(sample_loginusers, encoding="utf-8")
    backup_dir = tmp_path / "backups"
    manager = LoginUsersManager(vdf, backup_dir)

    backup = manager.set_most_recent(SID_MAIN)
    assert backup is not None and backup.is_file()
    assert backup.parent == backup_dir
    assert backup.read_text(encoding="utf-8") == sample_loginusers  # 备份是修改前内容

    users = manager.list_users()
    assert users[SID_MAIN]["MostRecent"] == "1"
    assert users[SID_ALT]["MostRecent"] == "0"
    assert manager.get_most_recent() == SID_MAIN
    # 其他字段必须保持不变
    assert users[SID_ALT]["AccountName"] == "alt_login"
    assert users[SID_MAIN]["Timestamp"] == "1700000000"


def test_restore_rolls_back_to_backup(tmp_path, sample_loginusers):
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(sample_loginusers, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    backup = manager.set_most_recent(SID_MAIN)
    assert manager.get_most_recent() == SID_MAIN

    manager.restore(backup)
    assert manager.get_most_recent() == SID_ALT
    assert vdf.read_text(encoding="utf-8") == sample_loginusers

    with pytest.raises(LoginUsersError):
        manager.restore(tmp_path / "missing.bak")


def test_set_most_recent_unknown_account_raises_and_keeps_file(tmp_path, sample_loginusers):
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(sample_loginusers, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    with pytest.raises(LoginUsersError, match="不存在账号"):
        manager.set_most_recent("76561198000000009")
    assert vdf.read_text(encoding="utf-8") == sample_loginusers
    assert manager.get_most_recent() == SID_ALT


def test_multiple_most_recent_tie_breaks_by_timestamp(tmp_path):
    content = '''"users"
{
    "111" { "MostRecent" "1" "Timestamp" "100" }
    "222" { "MostRecent" "1" "Timestamp" "200" }
}
'''
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(content, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    assert manager.get_most_recent() == "222"


def test_new_steam_format_autologin_and_lowercase_timestamp(tmp_path):
    """新版 Steam（2024+）：只有 AutoLogin 与小写 timestamp，没有 MostRecent/Timestamp。"""
    content = '''"users"
{
    "76561198000000001"
    {
        "AccountName" "main_login"
        "RememberPassword" "1"
        "AutoLogin" "1"
        "timestamp" "1700000000"
    }
    "76561198000000002"
    {
        "AccountName" "alt_login"
        "RememberPassword" "1"
        "AutoLogin" "0"
        "timestamp" "1700000100"
    }
}
'''
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(content, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    assert manager.get_most_recent() == "76561198000000001"
    assert manager.get_timestamp("76561198000000001") == 1700000000

    manager.set_most_recent("76561198000000002")
    users = manager.list_users()
    assert users["76561198000000002"]["AutoLogin"] == "1"
    assert users["76561198000000002"]["MostRecent"] == "1"
    assert users["76561198000000001"]["AutoLogin"] == "0"
    assert users["76561198000000001"]["MostRecent"] == "0"
    # 账号名等其它字段与原有小写 timestamp 键保持不变
    assert users["76561198000000002"]["AccountName"] == "alt_login"
    assert users["76561198000000002"]["timestamp"] == "1700000100"
    assert manager.get_most_recent() == "76561198000000002"


def test_autologin_multiple_flags_tie_break_by_timestamp(tmp_path):
    content = '''"users"
{
    "111" { "AutoLogin" "1" "timestamp" "100" }
    "222" { "AutoLogin" "1" "timestamp" "200" }
}
'''
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(content, encoding="utf-8")
    manager = LoginUsersManager(vdf, tmp_path / "backups")
    assert manager.get_most_recent() == "222"


def test_no_current_flag_returns_none(tmp_path):
    content = '''"users"
{
    "111" { "AccountName" "a" "AutoLogin" "0" }
    "222" { "AccountName" "b" "MostRecent" "0" }
}
'''
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(content, encoding="utf-8")
    assert LoginUsersManager(vdf, tmp_path / "backups").get_most_recent() is None


def test_backup_rotation_keeps_only_n_recent(tmp_path, sample_loginusers):
    vdf = tmp_path / "loginusers.vdf"
    vdf.write_text(sample_loginusers, encoding="utf-8")
    backup_dir = tmp_path / "backups"
    manager = LoginUsersManager(vdf, backup_dir, keep_backups=3)
    for _ in range(5):
        manager.backup()
    backups = list(backup_dir.glob("loginusers.*.vdf.bak"))
    assert len(backups) == 3


def test_manager_raises_when_file_missing_or_malformed(tmp_path):
    missing = LoginUsersManager(tmp_path / "nope.vdf", tmp_path / "backups")
    with pytest.raises(LoginUsersError):
        missing.list_users()
    assert missing.exists() is False

    bad = tmp_path / "bad.vdf"
    bad.write_text('"not_users" { }', encoding="utf-8")
    with pytest.raises(LoginUsersError, match="users"):
        LoginUsersManager(bad, tmp_path / "backups").list_users()
