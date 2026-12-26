"""CLI launch/search 流程测试：归属优先级提示、交互选择、家庭库警告与启动调用。"""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

import pytest
from typer.testing import CliRunner

from steam_manager.cli.context import AppContext
from steam_manager.cli.main import app
from steam_manager.switcher.launcher import LaunchResult, LaunchService

runner = CliRunner()
SID_MAIN = "76561198000000001"
SID_ALT1 = "76561198000000002"
SID_ALT2 = "76561198000000003"


@pytest.fixture()
def seeded(tmp_path: Path):
    """建立含直接拥有/家庭库记录的数据库，并替换 LaunchService.launch 为记录桩。"""
    config = tmp_path / "data" / "config.yaml"
    ctx = AppContext.create(config)
    repos = ctx.repos
    main = repos.accounts.add(label="main", steam_id64=SID_MAIN, account_name="main_login", wallet_country="cn")
    alt1 = repos.accounts.add(label="alt1", steam_id64=SID_ALT1, account_name="alt1_login", wallet_country="us")
    alt2 = repos.accounts.add(label="alt2", steam_id64=SID_ALT2, account_name="alt2_login", wallet_country="hk")

    from steam_manager.storage.models import OwnedGame

    repos.library.replace_direct_games(main.id, [(620, "Portal 2"), (730, "Counter-Strike 2")])
    repos.library.replace_direct_games(alt2.id, [(730, "Counter-Strike 2")])
    repos.library.replace_direct_games(alt1.id, [])  # alt1 只通过家庭库看到 620 与 999
    repos.library.replace_family_games(
        alt1.id,
        [
            OwnedGame(account_id=alt1.id, appid=620, name="Portal 2", is_family_shared=True, source_account_id=main.id),
            OwnedGame(account_id=alt1.id, appid=999, name="Family Only", is_family_shared=True, source_account_id=alt2.id),
        ],
        source="local_cache",
    )
    repos.launches.record(730, "Counter-Strike 2", alt2.id, "alt2")  # 730 最近由 alt2 启动
    ctx.close()

    calls: List[Tuple[str, int]] = []

    def fake_launch(self, account, appid, game_name=None):
        calls.append((account.label, appid))
        return LaunchResult(appid, game_name or f"App {appid}", account.id, account.label, True, False, False)

    return config, calls, fake_launch


def run(config: Path, *args: str, input_text: str = ""):
    return runner.invoke(app, ["--config", str(config), *args], input=input_text)


def flat(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture(autouse=True)
def _disable_real_elevation(monkeypatch):
    """默认不让 launch 触发真实的 UAC/提权重启（测试机的 Steam 可能正以管理员身份运行）。"""
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.requires_elevation_for_steam", lambda _exe: False
    )


def test_search_then_launch_family_only_game_shows_family_warning(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)

    found = run(config, "search", "Family")
    assert found.exit_code == 0
    assert "Family Only" in flat(found.output) and "alt1" in flat(found.output)

    result = run(config, "launch", "Family Only", "--yes")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "家庭库提示" in text or "家庭库共享" in text
    assert "实际拥有者：alt2" in text
    assert "通过家庭库游玩" in text
    assert calls == [("alt1", 999)]


def test_launch_direct_game_single_candidate(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)

    result = run(config, "launch", "Portal 2", "--yes")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "归属：直接拥有" in text and "可启动账号：main" in text
    assert "家庭库" not in text
    assert calls == [("main", 620)]


def test_launch_multiple_direct_candidates_uses_interactive_selection_with_recent_default(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)

    # 730 有 main、alt2 两个直接拥有者；alt2 是最近启动账号 → 默认 2；输入 2 直接回车、再确认 y
    result = run(config, "launch", "730", input_text="2\ny\n")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "选择启动账号" in text
    assert "最近使用的账号" in text
    assert calls == [("alt2", 730)]

    # 改选 1 → main
    result_main = run(config, "launch", "Counter-Strike", input_text="1\ny\n")
    assert result_main.exit_code == 0, result_main.output
    assert calls[-1] == ("main", 730)


def test_launch_interactive_cancel_does_not_launch(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    result = run(config, "launch", "730", input_text="0\n")
    assert result.exit_code == 0
    assert "已取消" in flat(result.output)
    assert calls == []


def test_launch_declining_confirmation_does_not_launch(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    result = run(config, "launch", "Portal 2", input_text="n\n")
    assert result.exit_code == 0
    assert "已取消" in flat(result.output)
    assert calls == []


def test_launch_account_option_rejects_family_candidate_when_direct_owner_exists(seeded):
    config, calls, fake_launch = seeded
    result = run(config, "launch", "Portal 2", "--account", "alt1", "--yes")
    assert result.exit_code == 1
    text = flat(result.output)
    assert "家庭库可见账号" in text and "直接拥有" in text
    assert calls == []


def test_launch_account_option_not_in_candidates_lists_available(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    # alt1 只有家庭库记录，不是 730 的候选；提示可选账号 main、alt2
    result = run(config, "launch", "730", "--account", "alt1", "--yes")
    assert result.exit_code == 1
    text = flat(result.output)
    assert "不在可启动候选内" in text and "main、alt2" in text


def test_launch_ambiguous_game_name_prompts_game_selection(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    # 关键字 "2" 命中 Counter-Strike 2（两个直接拥有者，排序靠前）与 Portal 2（仅 main）
    # 输入 2 选 Portal 2 → 单一候选自动选中 → y 确认启动
    result = run(config, "launch", "2", input_text="2\ny\n")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "匹配到 2 个游戏" in text
    assert "Portal 2" in text
    assert calls == [("main", 620)]


def test_launch_unknown_account_option_reports_available(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)
    result = run(config, "launch", "Portal 2", "--account", "ghost", "--yes")
    assert result.exit_code == 1
    assert "不在可启动候选内" in flat(result.output)
    assert calls == []


def test_launch_relaunches_as_admin_when_steam_requires_elevation(seeded, monkeypatch):
    """Steam 以管理员身份运行时：父进程不直接操作 Steam，而是带 --account/--yes/--elevated-child 重入。"""
    config, calls, fake_launch = seeded
    monkeypatch.setattr("steam_manager.cli.play_cmds.steam_exe_path", lambda _cfg: Path("C:/fake/steam.exe"))
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.requires_elevation_for_steam", lambda _exe: True
    )
    relaunches: List[list] = []

    def fake_relaunch(args):
        relaunches.append(list(args))
        return _elevation_result(True, 0)

    monkeypatch.setattr("steam_manager.cli.play_cmds.elevation.relaunch_elevated", fake_relaunch)

    result = run(config, "launch", "Portal 2", "--yes")
    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "管理员权限" in text and "管理员窗口已完成启动流程" in text
    assert calls == []  # 普通权限进程不直接调用 LaunchService
    assert len(relaunches) == 1
    args = relaunches[0]
    assert args[0] == "--config" and Path(args[1]) == config
    assert args[2:] == ["launch", "620", "--account", "main", "--yes", "--elevated-child"]


def test_launch_elevation_cancelled_shows_manual_solutions(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr("steam_manager.cli.play_cmds.steam_exe_path", lambda _cfg: Path("C:/fake/steam.exe"))
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.requires_elevation_for_steam", lambda _exe: True
    )
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.relaunch_elevated",
        lambda args: _elevation_result(False, 1, "已取消管理员授权（UAC 弹窗被关闭）"),
    )

    result = run(config, "launch", "Portal 2", "--yes")
    assert result.exit_code == 1
    text = flat(result.output)
    assert "已取消管理员授权" in text
    assert "以管理员身份运行" in text and "兼容性" in text
    assert calls == []


def test_launch_elevated_child_reports_child_failure_exit_code(seeded, monkeypatch):
    config, calls, fake_launch = seeded
    monkeypatch.setattr("steam_manager.cli.play_cmds.steam_exe_path", lambda _cfg: Path("C:/fake/steam.exe"))
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.requires_elevation_for_steam", lambda _exe: True
    )
    monkeypatch.setattr(
        "steam_manager.cli.play_cmds.elevation.relaunch_elevated",
        lambda args: _elevation_result(True, 2),
    )

    result = run(config, "launch", "Portal 2", "--yes")
    assert result.exit_code == 2
    assert "管理员窗口中的启动流程未成功" in flat(result.output)
    assert calls == []


def test_launch_elevated_child_pauses_window_after_completion(seeded, monkeypatch):
    """提权子进程正常执行启动流程，并在结束时提示按回车关闭窗口（EOF 也不报错）。"""
    config, calls, fake_launch = seeded
    monkeypatch.setattr(LaunchService, "launch", fake_launch)

    result = run(config, "launch", "Portal 2", "--yes", "--elevated-child")

    assert result.exit_code == 0, result.output
    assert calls == [("main", 620)]
    assert "按回车关闭此窗口" in result.output


def _elevation_result(started: bool, exit_code: int, message: str = ""):
    from steam_manager.switcher.elevation import ElevationResult

    return ElevationResult(started, exit_code, message)
