"""CLI 冒烟测试（Typer CliRunner + 临时配置目录）。"""

from __future__ import annotations

from pathlib import Path

import yaml
from typer.testing import CliRunner

from steam_manager.cli.main import app

runner = CliRunner()


def invoke(config: Path, *args: str):
    """以指定配置路径调用 CLI。"""
    return runner.invoke(app, ["--config", str(config), *args])


def flat(text: str) -> str:
    """折叠富文本输出中的换行与多余空白，便于断言被折行的提示语。"""
    return " ".join(text.split())


def test_account_add_list_remove_flow(tmp_path: Path):
    config = tmp_path / "data" / "config.yaml"

    result = invoke(
        config,
        "account", "add",
        "--label", "main",
        "--steam-id", "76561198000000001",
        "--account-name", "main_login",
        "--country", "cn",
        "--currency", "CNY",
        "--cookies", "sessionid=abc; steamLoginSecure=xyz",
    )
    assert result.exit_code == 0, result.output
    assert "已添加账号 [main]" in result.output

    # 重复添加 → 友好报错、退出码 1
    dup = invoke(
        config, "account", "add", "--label", "main", "--steam-id", "76561198000000001"
    )
    assert dup.exit_code == 1

    # 非法 SteamID → 退出码 1
    bad = invoke(config, "account", "add", "--label", "x", "--steam-id", "12345")
    assert bad.exit_code == 1 and "SteamID64" in bad.output

    listed = invoke(config, "account", "list")
    assert listed.exit_code == 0, listed.output
    assert "main" in listed.output and "已配置" in listed.output

    removed = invoke(config, "account", "remove", "main", "--yes")
    assert removed.exit_code == 0 and "已移除账号 [main]" in removed.output
    assert "查无" not in invoke(config, "account", "list").output


def test_config_set_persists_to_yaml_and_validates(tmp_path: Path):
    config = tmp_path / "data" / "config.yaml"

    ok = invoke(config, "config", "set", "http.max_retries", "2")
    assert ok.exit_code == 0, ok.output
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved["http"]["max_retries"] == 2

    structured = invoke(config, "config", "set", "family.manual_shared", "{alt1: [620, 440]}")
    assert structured.exit_code == 0, structured.output
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved["family"]["manual_shared"] == {"alt1": [620, 440]}

    # min_delay(5) > max_delay(2) → 策略校验失败，退出码 1 且不得落盘
    invalid = invoke(config, "config", "set", "http.min_delay_seconds", "5")
    assert invalid.exit_code == 1
    assert "配置未保存" in invalid.output
    saved_after = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved_after["http"]["max_retries"] == 2
    assert saved_after["http"]["min_delay_seconds"] == 1.0

    shown = invoke(config, "config", "show")
    assert shown.exit_code == 0 and "max_retries" in shown.output


def test_search_and_launch_without_data_exit_nonzero_with_hint(tmp_path: Path):
    config = tmp_path / "data" / "config.yaml"
    found = invoke(config, "search", "Portal")
    assert found.exit_code == 1
    assert "library scan" in flat(found.output)

    launched = invoke(config, "launch", "Portal")
    assert launched.exit_code == 1
    assert "library scan" in flat(launched.output)


def test_wishlist_report_empty_and_library_list_empty(tmp_path: Path):
    config = tmp_path / "data" / "config.yaml"
    report = invoke(config, "wishlist", "report")
    assert report.exit_code == 0 and "wishlist sync" in report.output

    listing = invoke(config, "library", "list")
    assert listing.exit_code == 0 and "library scan" in listing.output

    sync = invoke(config, "wishlist", "sync", "--dry-run")
    assert sync.exit_code == 0  # 没有账号 → 跳过，不报错
    assert "跳过" in sync.output or "没有需要处理" in sync.output


def test_ensure_utf8_stdio_reconfigures_streams(monkeypatch):
    """打包成 exe 后 Windows 中文控制台默认 GBK，入口应把输出流切到 UTF-8。"""
    from steam_manager.cli import main as cli_main

    class FakeStream:
        def __init__(self) -> None:
            self.kwargs = None

        def reconfigure(self, **kwargs):
            self.kwargs = kwargs

    stream = FakeStream()
    monkeypatch.setattr(cli_main.sys, "stdout", stream)
    monkeypatch.setattr(cli_main.sys, "stderr", stream)
    cli_main._ensure_utf8_stdio()
    assert stream.kwargs == {"encoding": "utf-8", "errors": "replace"}
