"""Steam config.vdf 中“始终显示账号选择器”开关的读写测试（switcher/steamconfig.py）。"""

from __future__ import annotations

from pathlib import Path

from steam_manager.switcher import steamconfig

TEMPLATE = (
    '"InstallConfigStore"\n'
    "{\n"
    '\t"WebStorage"\n'
    "\t{\n"
    '\t\t"Auth"\n'
    "\t\t{\n"
    '\t\t\t"AlwaysShowUserChooser"\t\t"__VALUE__"\n'
    "\t\t}\n"
    '\t\t"OtherKey"\t\t"keep-me"\n'
    "\t}\n"
    '\t"streaming"\n'
    "\t{\n"
    '\t\t"ClientID"\t\t"-1"\n'
    "\t}\n"
    "}\n"
)


def _write_config(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "Steam" / "config" / "config.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TEMPLATE.replace("__VALUE__", value).encode("utf-8"))
    return path


def test_config_vdf_path_uses_steam_dir_config_folder(tmp_path):
    steam_exe = tmp_path / "Steam" / "steam.exe"
    assert steamconfig.config_vdf_path(steam_exe) == tmp_path / "Steam" / "config" / "config.vdf"


def test_disable_user_chooser_sets_zero_backs_up_and_preserves_other_content(tmp_path):
    path = _write_config(tmp_path, "1")
    original = path.read_bytes()
    backup_dir = tmp_path / "backups"

    backup = steamconfig.disable_always_show_user_chooser(path, backup_dir)

    assert backup is not None and backup.is_file()
    assert backup.read_bytes() == original  # 备份的是修改前的原文件
    new_text = path.read_text(encoding="utf-8")
    assert '"AlwaysShowUserChooser"\t\t"0"' in new_text
    assert '"OtherKey"\t\t"keep-me"' in new_text and '"ClientID"\t\t"-1"' in new_text
    # 只改了目标值：长度不变，其余字节完全一致
    assert new_text.replace('"AlwaysShowUserChooser"\t\t"0"', '"AlwaysShowUserChooser"\t\t"1"') == original.decode("utf-8")
    assert not list(path.parent.glob("*.tmp"))
    assert steamconfig.read_always_show_user_chooser(path) == "0"


def test_disable_user_chooser_is_noop_when_already_zero(tmp_path):
    path = _write_config(tmp_path, "0")
    original = path.read_bytes()
    backup_dir = tmp_path / "backups"

    assert steamconfig.disable_always_show_user_chooser(path, backup_dir) is None
    assert path.read_bytes() == original
    assert not backup_dir.exists()


def test_disable_user_chooser_is_noop_when_key_missing(tmp_path):
    path = tmp_path / "Steam" / "config" / "config.vdf"
    path.parent.mkdir(parents=True)
    path.write_text('"InstallConfigStore"\n{\n\t"WebStorage"\n\t{\n\t}\n}\n', encoding="utf-8")
    original = path.read_bytes()

    assert steamconfig.disable_always_show_user_chooser(path, tmp_path / "backups") is None
    assert path.read_bytes() == original
    assert steamconfig.read_always_show_user_chooser(path) is None


def test_disable_user_chooser_is_noop_when_file_missing(tmp_path):
    assert steamconfig.disable_always_show_user_chooser(tmp_path / "nope.vdf", tmp_path / "backups") is None
    assert steamconfig.read_always_show_user_chooser(tmp_path / "nope.vdf") is None


def test_read_handles_any_whitespace_and_case(tmp_path):
    path = tmp_path / "config.vdf"
    path.write_text('"AlwaysShowUserChooser"   "1"\n', encoding="utf-8")
    assert steamconfig.read_always_show_user_chooser(path) == "1"
    assert steamconfig.disable_always_show_user_chooser(path, tmp_path / "b") is not None
    assert steamconfig.read_always_show_user_chooser(path) == "0"
