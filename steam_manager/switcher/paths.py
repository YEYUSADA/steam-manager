"""Steam 安装目录 / 可执行文件 / 配置文件路径解析。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from steam_manager.config import Config
from steam_manager.switcher.registry import RegistryUnavailableError, read_steam_path

logger = logging.getLogger(__name__)


class SteamNotFoundError(RuntimeError):
    """未找到 Steam 安装目录或 steam.exe。"""


def resolve_steam_dir(config: Config) -> Optional[Path]:
    """按优先级解析 Steam 安装目录：

    1. 配置 ``steam.install_path``（可以是目录，也可以直接指向 steam.exe）；
    2. 注册表 ``HKCU\\Software\\Valve\\Steam\\SteamPath``；
    3. 常见默认安装位置。

    Returns:
        存在的目录 Path；都找不到返回 None。
    """
    exe_name = str(config.get("steam.exe_name", "steam.exe"))
    configured = str(config.get("steam.install_path", "") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if path.is_file() and path.name.lower() == exe_name.lower():
            path = path.parent
        if path.is_dir():
            return path
        logger.warning("配置的 steam.install_path 不存在或不是目录：%s", configured)
    try:
        registry_path = read_steam_path()
    except RegistryUnavailableError:
        registry_path = None
    if registry_path:
        path = Path(registry_path)
        if path.is_dir():
            return path
    candidates = []
    for env_name in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "Steam")
    candidates.append(Path(r"C:\Program Files (x86)\Steam"))
    candidates.append(Path(r"C:\Program Files\Steam"))
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def require_steam_dir(config: Config) -> Path:
    """与 :func:`resolve_steam_dir` 相同，但找不到时抛异常。

    Raises:
        SteamNotFoundError: 未找到 Steam 安装目录。
    """
    steam_dir = resolve_steam_dir(config)
    if steam_dir is None:
        raise SteamNotFoundError(
            "未找到 Steam 安装目录：请在配置中设置 steam.install_path（如 D:/Steam）"
        )
    return steam_dir


def steam_exe_path(config: Config) -> Path:
    """返回 steam.exe 的绝对路径。

    Raises:
        SteamNotFoundError: 未找到安装目录或 steam.exe。
    """
    exe_name = str(config.get("steam.exe_name", "steam.exe"))
    exe = require_steam_dir(config) / exe_name
    if not exe.is_file():
        raise SteamNotFoundError(f"未找到 Steam 可执行文件：{exe}")
    return exe


def loginusers_path(config: Config) -> Path:
    """返回 ``<Steam>/config/loginusers.vdf`` 路径（不保证文件已存在）。

    Raises:
        SteamNotFoundError: 未找到 Steam 安装目录。
    """
    return require_steam_dir(config) / "config" / "loginusers.vdf"
