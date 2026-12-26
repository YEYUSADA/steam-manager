"""账号切换与启动（Windows 本地客户端操作）。"""

from __future__ import annotations

from steam_manager.switcher.launcher import LaunchError, LaunchResult, LaunchService
from steam_manager.switcher.loginusers import LoginUsersError, LoginUsersManager
from steam_manager.switcher.paths import (
    SteamNotFoundError,
    loginusers_path,
    resolve_steam_dir,
    steam_exe_path,
)

__all__ = [
    "LaunchError",
    "LaunchResult",
    "LaunchService",
    "LoginUsersError",
    "LoginUsersManager",
    "SteamNotFoundError",
    "loginusers_path",
    "resolve_steam_dir",
    "steam_exe_path",
]
