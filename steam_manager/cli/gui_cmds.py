"""``steam-manager gui``：启动本地可视化界面（Steam 风格网页版）。

启动后会把带时间戳的后台运行日志同时输出到当前 cmd 窗口和
``<数据目录>/logs/gui-YYYY-MM-DD.log``，便于排查任务与网络问题。
浏览器主动断开连接（WinError 10053 等）属于正常现象，只记一条简短日志，
不再向 cmd 打印冗长的异常堆栈。
"""

from __future__ import annotations

import errno
import logging
import sys
import threading
import time
import webbrowser
from datetime import date
from pathlib import Path

import typer

from steam_manager.cli import ui
from steam_manager.cli.context import AppContext
from steam_manager.config import Config
from steam_manager.gui import diagnostics as gui_diagnostics
from steam_manager.gui.server import GuiServer, create_gui_server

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


def _is_address_in_use(exc: OSError) -> bool:
    """判断 OSError 是否属于端口已被占用（Windows 10048 / POSIX EADDRINUSE）。"""
    winerror = getattr(exc, "winerror", None)
    error_no = getattr(exc, "errno", None)
    return winerror in (10048, 10013) or error_no in (errno.EADDRINUSE, errno.EACCES)


def create_gui_server_with_fallback(
    config_path: Path | None,
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    max_attempts: int = 10,
) -> tuple[GuiServer, bool]:
    """创建 GUI 服务；端口被占用时自动尝试后续端口（最多 max_attempts 个）。

    Args:
        config_path: 配置文件路径
        host: 监听地址
        port: 起始端口（0 表示由系统分配，不做回退）
        max_attempts: 最多尝试的端口数（含起始端口）

    Returns:
        ``(server, port_changed)``；``port_changed=True`` 表示起始端口被占用已自动换端口。

    Raises:
        OSError: 所有候选端口均无法监听时抛出最后一次错误。
    """
    if port <= 0:
        return create_gui_server(config_path, host=host, port=port), False
    last_exc: OSError | None = None
    for offset in range(max(1, int(max_attempts))):
        candidate = port + offset
        if candidate > 65535:
            break
        try:
            return create_gui_server(config_path, host=host, port=candidate), offset > 0
        except OSError as exc:
            last_exc = exc
            if not _is_address_in_use(exc):
                raise
    assert last_exc is not None
    raise last_exc


def gui_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（默认仅本机可访问，不建议改成 0.0.0.0）"),
    port: int = typer.Option(8765, "--port", help="监听端口；0 表示自动分配；被占用时自动顺延尝试后续端口"),
    browser: bool = typer.Option(True, "--browser/--no-browser", help="启动后自动用默认浏览器打开界面"),
) -> None:
    """打开可视化界面（愿望单汇总 / 游戏库 / 商店 / 账号 / 汇率 / 设置，浏览器中操作）。"""
    app_ctx = _ctx(ctx)
    log_path = setup_gui_logging(app_ctx.config.path)
    try:
        server, port_changed = create_gui_server_with_fallback(app_ctx.config.path, host=host, port=port)
    except OSError as exc:
        ui.error(f"无法监听 {host}:{port}（{exc}）；请换一个端口重试：steam-manager gui --port 8766")
        logger.error("监听 %s:%s 失败：%s", host, port, exc)
        raise typer.Exit(code=1)
    if port_changed:
        actual_port = server.server_address[1]
        logger.warning("端口 %s 已被占用，已自动改用 %s", port, actual_port)
        ui.warn(f"端口 {port} 已被占用，已自动改用 {actual_port}")
    url = server.url
    server.start_gateway()
    # 每天首次启动/访问：后台校验各账号登录态与信息可获取性（不阻塞启动）
    check_started = server.session_guard.start_async()
    ui.ok(f"可视化管理界面已启动：{url}")
    ui.info("请在浏览器中操作；保持本窗口开启，关闭本窗口或按 Ctrl+C 结束服务。")
    logger.info("GUI 服务已启动：%s（商店网关：%s）", url, server.store_gateway.origin)
    if log_path is not None:
        logger.info("后台详细日志（带时间戳）：%s", log_path)
    if check_started:
        logger.info("每日账号状态校验已在后台开始（当天只校验一次）")
    # 启动自检：在后台线程等待 serve_forever 开始监听后再直连 /api/health 并检查代理配置
    config_path = app_ctx.config.path

    def _self_check_worker() -> None:
        time.sleep(0.4)
        try:
            report = gui_diagnostics.collect_diagnostics(config_path, server=server)
        except Exception as exc:  # noqa: BLE001 - 自检失败不影响服务
            logger.warning("启动自检失败：%s", exc)
            return
        for warning in report.get("warnings", []):
            logger.warning("启动自检：%s", warning)
            ui.warn(f"启动自检：{warning}")
        for suggestion in report.get("suggestions", [])[:2]:
            ui.info(f"提示：{suggestion}")
        health = (report.get("service") or {}).get("health") or {}
        if health.get("ok"):
            logger.info(
                "启动自检：本地服务可达（%s，%.1f ms）",
                health.get("url") or url,
                float(health.get("latency_ms") or 0.0),
            )
        else:
            logger.warning(
                "启动自检：本地服务未能直连（%s：%s）；请确认下方显示的服务地址可访问",
                health.get("url") or url,
                health.get("error") or health.get("status"),
            )

    threading.Thread(target=_self_check_worker, name="gui-startup-selfcheck", daemon=True).start()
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
