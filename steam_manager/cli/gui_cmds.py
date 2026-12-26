"""``steam-manager gui``：启动本地可视化界面（Steam 风格网页版）。"""

from __future__ import annotations

import logging
import webbrowser

import typer

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.gui.server import create_gui_server

logger = logging.getLogger(__name__)


def _ctx(ctx: typer.Context) -> AppContext:
    obj = ctx.obj
    assert isinstance(obj, AppContext)
    return obj


def gui_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（默认仅本机可访问，不建议改成 0.0.0.0）"),
    port: int = typer.Option(8765, "--port", help="监听端口；0 表示自动分配"),
    browser: bool = typer.Option(True, "--browser/--no-browser", help="启动后自动用默认浏览器打开界面"),
) -> None:
    """打开可视化界面（愿望单汇总 / 游戏库 / 商店 / 账号 / 汇率 / 设置，浏览器中操作）。"""
    app_ctx = _ctx(ctx)
    try:
        server = create_gui_server(app_ctx.config.path, host=host, port=port)
    except OSError as exc:
        ui.error(f"无法监听 {host}:{port}（{exc}）；请换一个端口重试：steam-manager gui --port 8766")
        raise typer.Exit(code=1)
    url = server.url
    server.start_gateway()
    ui.ok(f"可视化管理界面已启动：{url}")
    ui.info("请在浏览器中操作；保持本窗口开启，关闭本窗口或按 Ctrl+C 结束服务。")
    logger.info("可视化界面服务已启动：%s（商店网关：%s）", url, server.store_gateway.origin)
    if browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 打不开浏览器不影响手动访问
            pass
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        ui.info("正在关闭可视化界面服务…")
    finally:
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass
