"""Steam 客户端进程控制（Windows）。

- ``is_steam_running``：通过 psutil 枚举进程名（不依赖 tasklist 输出本地化）；
- ``shutdown_steam``：先 ``steam.exe -shutdown`` 优雅退出，超时后 ``taskkill /F /T``；
- ``start_steam`` / ``launch_game``：``Popen`` 启动客户端 / ``-applaunch <appid>``。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import psutil

logger = logging.getLogger(__name__)

STEAM_PROCESS_NAME = "steam.exe"
# Windows: 不为子进程弹出控制台窗口（GUI 程序本身不受影响）
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SteamProcessError(RuntimeError):
    """进程控制失败（仅支持 Windows）。"""


def _require_windows() -> None:
    """进程控制仅支持 Windows。

    Raises:
        SteamProcessError: 非 Windows 平台。
    """
    if sys.platform != "win32":
        raise SteamProcessError("账号切换与启动仅支持 Windows")


def is_steam_running() -> bool:
    """当前是否有 ``steam.exe`` 进程在运行。"""
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        if name == STEAM_PROCESS_NAME:
            return True
    return False


def wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.5) -> bool:
    """轮询等待条件成立。

    Args:
        predicate: 条件函数
        timeout: 最长等待秒数
        interval: 轮询间隔秒数

    Returns:
        条件在超时前成立返回 True，否则 False。
    """
    interval = max(0.05, float(interval))
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if predicate():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def shutdown_steam(
    steam_exe: Path,
    timeout: float = 30.0,
    poll_interval: float = 0.5,
    kill_timeout: float = 10.0,
) -> bool:
    """关闭 Steam 客户端：先优雅退出，超时则强制结束进程树。

    Args:
        steam_exe: steam.exe 路径
        timeout: 等待优雅退出的秒数
        poll_interval: 进程状态轮询间隔
        kill_timeout: taskkill 后等待进程消失的秒数

    Returns:
        最终 Steam 进程已退出返回 True。

    Raises:
        SteamProcessError: 非 Windows 平台。
    """
    _require_windows()
    if not is_steam_running():
        return True
    try:
        subprocess.Popen(
            [str(steam_exe), "-shutdown"],
            cwd=str(steam_exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == 740:
            # 普通权限进程无法启动被设为“以管理员身份运行”的 steam.exe，继续等待没有意义
            logger.warning(
                "发送 -shutdown 失败：需要管理员权限（Steam 以管理员身份运行或 steam.exe 被设为"
                "“以管理员身份运行”）；请以管理员身份运行本程序后重试"
            )
            return False
        logger.warning("发送 -shutdown 失败（%s），将直接尝试 taskkill", exc)
    if wait_until(lambda: not is_steam_running(), timeout, poll_interval):
        return True
    # 优雅退出超时：Steam 偶发卡在“正在关闭”或弹窗阻塞，强制结束
    logger.warning("Steam 在 %.0f 秒内未退出，执行 taskkill /F /T", timeout)
    try:
        completed = subprocess.run(
            ["taskkill", "/IM", STEAM_PROCESS_NAME, "/F", "/T"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            timeout=max(10.0, kill_timeout),
            check=False,
        )
        if completed.returncode != 0:
            logger.warning("taskkill 未能结束 Steam（返回码 %s，可能权限不足）", completed.returncode)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("taskkill 执行失败：%s", exc)
    return wait_until(lambda: not is_steam_running(), kill_timeout, poll_interval)


def start_steam(steam_exe: Path) -> None:
    """启动 Steam 客户端（使用已有登录态/AutoLoginUser 自动登录）。

    Raises:
        SteamProcessError: 非 Windows 或启动失败。
    """
    _require_windows()
    try:
        subprocess.Popen(
            [str(steam_exe)],
            cwd=str(steam_exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == 740:
            raise SteamProcessError(
                "启动 Steam 失败：需要管理员权限（Steam 以管理员身份运行或 steam.exe 被设为"
                "“以管理员身份运行”），请以管理员身份运行本程序"
            ) from exc
        raise SteamProcessError(f"启动 Steam 失败：{exc}") from exc


def launch_game(steam_exe: Path, appid: int) -> None:
    """向 Steam 客户端发送启动游戏指令。

    优先用 ``steam.exe -applaunch <appid>``；若进程启动失败（极少数安装/权限场景），
    回退到 Steam 协议链接 ``steam://rungameid/<appid>`` 交给系统已注册的 Steam 处理。

    Raises:
        SteamProcessError: 非 Windows 或两种方式都失败。
    """
    _require_windows()
    try:
        subprocess.Popen(
            [str(steam_exe), "-applaunch", str(int(appid))],
            cwd=str(steam_exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    except OSError as exc:
        logger.warning("steam.exe -applaunch 启动失败（%s），改用 steam:// 协议链接重试", exc)
    try:
        os.startfile(f"steam://rungameid/{int(appid)}")  # type: ignore[attr-defined]
    except OSError as exc:
        raise SteamProcessError(f"发送启动游戏指令失败：{exc}") from exc


def find_processes(name: str = STEAM_PROCESS_NAME) -> list:
    """返回匹配进程名的 psutil.Process 列表（调试/诊断用）。"""
    matched = []
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() == name.lower():
                matched.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return matched


def current_steam_pid() -> Optional[int]:
    """返回任一 steam.exe 进程 PID；未运行时返回 None。"""
    procs = find_processes()
    return procs[0].pid if procs else None
