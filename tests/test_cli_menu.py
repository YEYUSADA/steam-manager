"""交互式中文菜单（便携版双击使用）的单元测试。"""

from __future__ import annotations

from typing import List, Sequence


def _scripted_inputs(lines: Sequence[str]):
    """按顺序返回输入的假 input；耗尽后抛 EOFError 模拟关闭输入。"""
    items = list(lines)

    def fake_input(_prompt: str) -> str:
        if not items:
            raise EOFError
        return items.pop(0)

    return fake_input


def _run_menu(lines: Sequence[str]):
    from steam_manager.cli.menu import interactive_menu

    calls: List[List[str]] = []
    outs: List[str] = []

    def fake_run(args: Sequence[str]) -> int:
        calls.append(list(args))
        return 0

    code = interactive_menu(input_fn=_scripted_inputs(lines), run_fn=fake_run, out=outs.append)
    return code, calls, outs


def test_menu_add_builds_full_account_command():
    code, calls, _outs = _run_menu(
        ["2", "main", "76561198000000001", "main_login", "ua", "UAH", "0123456789ABCDEF0123456789ABCDEF", "", "0"]
    )
    assert code == 0
    assert calls == [
        [
            "account", "add",
            "-l", "main",
            "--steam-id", "76561198000000001",
            "--account-name", "main_login",
            "--country", "ua",
            "--currency", "UAH",
            "--web-api-key", "0123456789ABCDEF0123456789ABCDEF",
        ]
    ]


def test_menu_add_skips_empty_optional_fields_and_requires_label():
    _code, calls, outs = _run_menu(["2", "main", "76561198000000001", "", "", "", "", "", "0"])
    assert calls == [["account", "add", "-l", "main", "--steam-id", "76561198000000001"]]

    # 必填别名留空：取消、不调用子命令
    _code, calls, outs = _run_menu(["2", "", "", "0"])
    assert calls == []
    assert any("必填" in line for line in outs)


def test_menu_sync_requires_explicit_yes_confirmation():
    code, calls, outs = _run_menu(["8", "no", "", "8", "yes", "", "8", "", "", "0"])
    # 只有输入 YES（不区分大小写）那次才真正执行
    assert calls == [["wishlist", "sync"]]
    assert code == 0
    assert sum("已取消" in line for line in outs) == 2


def test_menu_preview_refresh_rates_report_search_and_login():
    code, calls, _outs = _run_menu(
        ["5", "", "6", "", "7", "", "10", "Portal", "", "4", "main alt", "", "3", "", "1", "", "0"]
    )
    assert code == 0
    assert calls == [
        ["wishlist", "sync", "--dry-run"],
        ["rates", "refresh"],
        ["wishlist", "report", "--limit", "50", "--history", "8"],
        ["search", "Portal"],
        ["account", "login", "main", "alt"],
        ["account", "list"],
        ["--help"],
    ]


def test_menu_login_default_all_and_invalid_choice():
    code, calls, outs = _run_menu(["4", "", "", "99", "", "0"])
    assert code == 0
    assert calls == [["account", "login"]]
    assert any("输入无效" in line for line in outs)


def test_menu_exits_on_eof_without_traceback():
    from steam_manager.cli.menu import interactive_menu

    calls: List[Sequence[str]] = []

    def fake_run(args: Sequence[str]) -> int:
        calls.append(args)
        return 0

    assert interactive_menu(input_fn=_scripted_inputs([]), run_fn=fake_run, out=lambda _s: None) == 0
    assert calls == []


def test_menu_guest_choice_help_mentions_menu(monkeypatch):
    """根命令 --help 中应能看到 menu 子命令。"""
    from typer.testing import CliRunner

    from steam_manager.cli.main import app

    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "menu" in result.output


def test_menu_gui_choice_runs_gui_command():
    code, calls, outs = _run_menu(["13", "", "0"])
    assert code == 0
    assert calls == [["gui"]]
    assert any("可视化界面" in line for line in outs)


def test_menu_password_login_choice_builds_command():
    code, calls, outs = _run_menu(["14", "main", "alice", "23456", "y", "n", "", "0"])
    assert code == 0
    assert calls == [
        [
            "account", "login-password", "--auto-bind",
            "--label", "main", "--account-name", "alice", "--guard-code", "23456",
            "--create-api-key",
        ]
    ]
    assert any("账号密码" in line for line in outs)
