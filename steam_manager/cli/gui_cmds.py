"""``steam-manager gui``：启动本地可视化界面（Steam 风格网页版）。

启动后会把带时间戳的后台运行日志同时输出到当前 cmd 窗口和
``<数据目录>/logs/gui-YYYY-MM-DD.log``，便于排查任务与网络问题。
浏览器主动断开连接（WinError 10053 等）属于正常现象，只记一条简短日志，
不再向 cmd 打印冗长的异常堆栈。
"""

from __future__ import annotations

import logging
import sys
import webbrowser
from datetime import date
from pathlib import Path

import typer

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.config import Config
from steam_manager.gui.server import create_gui_server

logger = logging.getLogger(__name__)

LOG_FORMAT = "[%(asctime)s] [%(levelname)-7s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_gui_logging(config_path: Path | None, *, verbose: bool = False) -> Path | None:
    """为 GUI 进程配置带时间戳的控制台 + 每日文件日志。

    重复调用不会叠加 handler；返回的日志文件路径可用于向用户提示。
    """
    cfg = Config(config_path)
    cfg.ensure_dirs()
    target = logging.getLogger("steam_manager")
    level = logging.DEBUG if verbose else logging.INFO
    target.setLevel(level)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    # 控制台 handler：写 stdout，确保 cmd 窗口实时显示带时间戳的操作日志
    has_console = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        and getattr(h, "_steam_manager_gui_console", False)
        for h in target.handlers
    )
    if not has_console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        console_handler.setLevel(level)
        console_handler._steam_manager_gui_console = True  # type: ignore[attr-defined]
        target.addHandler(console_handler)
    else:
        for h in target.handlers:
            if getattr(h, "_steam_manager_gui_console", False):
                h.setLevel(level)

    log_path = cfg.log_dir / f"gui-{date.today().isoformat()}.log"
    existing = next(
        (
            h
            for h in target.handlers
            if isinstance(h, logging.FileHandler) and Path(h.baseFilename) == log_path.resolve()
        ),
        None,
    )
    if existing is None:
        try:
            file_handler = logging.FileHandler(log_path, encoding="utf-8")
        except OSError:
            return None
        file_handler.setFormatter(formatter)
        file_handler.setLevel(level)
        target.addHandler(file_handler)
    else:
        existing.setLevel(level)
    return log_path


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
    log_path = setup_gui_logging(app_ctx.config.path)
    try:
        server = create_gui_server(app_ctx.config.path, host=host, port=port)
    except OSError as exc:
        ui.error(f"无法监听 {host}:{port}（{exc}）；请换一个端口重试：steam-manager gui --port 8766")
        logger.error("监听 %s:%s 失败：%s", host, port, exc)
        raise typer.Exit(code=1)
    url = server.url
    server.start_gateway()
    ui.ok(f"可视化管理界面已启动：{url}")
    ui.info("请在浏览器中操作；保持本窗口开启，关闭本窗口或按 Ctrl+C 结束服务。")
    logger.info("GUI 服务已启动：%s（商店网关：%s）", url, server.store_gateway.origin)
    if log_path is not None:
        logger.info("后台详细日志（带时间戳）：%s", log_path)
    if browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 打不开浏览器不影响手动访问
            pass
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        ui.info("正在关闭可视化界面服务…")
        logger.info("收到 Ctrl+C，正在关闭 GUI 服务…")
    finally:
        try:
            server.close()
        except Exception:  # noqa: BLE001
            pass
        logger.info("GUI 服务已关闭。")
