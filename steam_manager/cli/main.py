"""命令行入口：组装 Typer 应用与所有子命令。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import typer

from steam_manager.cli import play_cmds
from steam_manager.cli.account_cmds import account_app
from steam_manager.cli.config_cmds import config_app
from steam_manager.cli.context import AppContext
from steam_manager.cli.gui_cmds import gui_command
from steam_manager.cli.library_cmds import library_app
from steam_manager.cli.menu import menu_command
from steam_manager.cli.rates_cmds import rates_app
from steam_manager.cli.wishlist_cmds import wishlist_app

app = typer.Typer(
    name="steam-manager",
    help=(
        "Steam Multi-Account Manager：多地区愿望单比价调度（功能一）"
        " + 多账号游戏库管理与切换启动（功能二）。\n\n"
        "常用流程：account add → wishlist sync [--dry-run] → wishlist report；"
        "library scan → search <关键字> → launch <游戏名或AppID>。"
    ),
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    config: Optional[Path] = typer.Option(
        None,
        "--config",
        "-c",
        help="配置文件路径（默认 ~/.steam-manager/config.yaml，可用环境变量 STEAM_MANAGER_CONFIG 指定）",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="输出 DEBUG 级日志到 <配置目录>/logs/steam-manager.log",
    ),
) -> None:
    """Steam 多账号管理工具（愿望单比价 + 游戏库切换启动）。"""
    # 根回调：为所有子命令准备运行时上下文；子命令通过 ctx.obj 取用
    ctx.obj = AppContext.create(config, verbose=verbose)


app.add_typer(account_app, name="account")
app.add_typer(wishlist_app, name="wishlist")
app.add_typer(library_app, name="library")
app.add_typer(config_app, name="config")
app.add_typer(rates_app, name="rates")
app.command("search")(play_cmds.search_cmd)
app.command("launch")(play_cmds.launch_cmd)
app.command("menu")(menu_command)
app.command("gui")(gui_command)


def _ensure_utf8_stdio() -> None:
    """Windows 中文控制台（GBK/CP936）下强制 UTF-8 输出，避免 rich 符号编码崩溃。

    打包成 exe 或被管道重定向时，Python 默认按系统 ANSI 代码页（中文 Windows 为 gbk）
    编码 stdout，rich 输出 ``✓``/``•`` 等字符就会抛 UnicodeEncodeError；这里统一改为
    UTF-8 并把控制台代码页切到 65001。非 Windows 或流不可重配置时静默跳过。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
        except Exception:  # pragma: no cover - 非交互控制台/受限环境
            pass


def main() -> None:
    """控制台脚本入口（pyproject ``[project.scripts]`` → steam-manager）。"""
    _ensure_utf8_stdio()
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
