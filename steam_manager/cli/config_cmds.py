"""``steam-manager config`` 子命令：修改与查看配置。"""

from __future__ import annotations

from typing import Any

import typer
import yaml
from rich.syntax import Syntax

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.config import parse_cli_value
from steam_manager.steam_api.ratelimit import policy_from_config

config_app = typer.Typer(help="查看/修改配置（写入 config.yaml）", no_args_is_help=True)


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


@config_app.command("set")
def config_set(
    ctx: typer.Context,
    key: str = typer.Argument(..., help="点路径键名，如 steam.install_path、wishlist.price_tolerance_cny、family.groups"),
    value: str = typer.Argument(..., help="值（按 YAML 字面量解析）：2.5 / true / [620, 440] / {main: [alt1]}"),
) -> None:
    """设置配置项并保存到 config.yaml。"""
    app_ctx = _ctx(ctx)
    parsed: Any = parse_cli_value(value)
    key = key.strip()
    if not key or key.startswith(".") or key.endswith("."):
        ui.error(f"非法的配置键：{key!r}")
        raise typer.Exit(code=1)

    app_ctx.config.set(key, parsed, save=False)
    # 对 http.* 策略做一次校验：非法数值回滚内存修改，避免写入损坏的配置
    try:
        policy_from_config(app_ctx.config)
    except ValueError as exc:
        app_ctx.config.reload()
        ui.error(f"配置未保存：{exc}")
        raise typer.Exit(code=1)
    try:
        app_ctx.config.save()
    except OSError as exc:
        app_ctx.config.reload()
        ui.error(f"写入配置文件失败：{exc}")
        raise typer.Exit(code=1)

    display = yaml.safe_dump(parsed, allow_unicode=True, default_flow_style=True).strip()
    if display.endswith("\n..."):
        display = display[: -len("\n...")]
    ui.ok(f"已设置 {key} = {display}")
    ui.info(f"配置文件：{app_ctx.config.path}（新的参数在下一次命令执行时生效）")


@config_app.command("show")
def config_show(ctx: typer.Context) -> None:
    """显示当前生效的完整配置（默认值 + 用户配置）。"""
    app_ctx = _ctx(ctx)
    ui.info(f"配置文件：{app_ctx.config.path}")
    ui.info(f"数据目录：{app_ctx.config.data_dir}")
    text = yaml.safe_dump(app_ctx.config.data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    ui.console.print(Syntax(text, "yaml", word_wrap=True, background_color="default"))
