"""检测 Steam 游戏是否已在本地下载，并发送安装/下载指令。

判定依据是 Steam 客户端的 ``steamapps/appmanifest_<appid>.acf`` 文件：
只要任一 Steam 库目录（含 ``libraryfolders.vdf`` 中登记的额外库）存在 manifest，
就说明该游戏已安装/下载；仅出现在游戏库中并不代表本地有文件。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional

from steam_manager.config import Config
from steam_manager.switcher.paths import steam_exe_path

logger = logging.getLogger(__name__)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# libraryfolders.vdf 中 "path" 键（兼容转义反斜杠）
_PATH_RE = re.compile(r'^\s*"path"\s+"([^"]+)"', re.IGNORECASE | re.MULTILINE)


def steam_library_folders(config: Config, *, steam_exe: Optional[Path] = None) -> List[Path]:
    """返回所有 Steam 库根目录（含主目录与 libraryfolders.vdf 中的附加库）。"""
    exe = steam_exe or steam_exe_path(config)
    main = exe.parent
    folders: List[Path] = [main]
    try:
        vdf = main / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            text = vdf.read_text(encoding="utf-8", errors="replace")
            for raw in _PATH_RE.findall(text):
                path = Path(raw.replace("\\\\", "\\"))
                if path.is_dir() and path not in folders:
                    folders.append(path)
    except OSError as exc:
        logger.debug("读取 libraryfolders.vdf 失败：%s", exc)
    return folders


def is_app_installed(appid: int, config: Config, *, steam_exe: Optional[Path] = None) -> bool:
    """判断某 AppID 是否已在本地下载（存在 appmanifest 文件）。"""
    appid = int(appid)
    for folder in steam_library_folders(config, steam_exe=steam_exe):
        manifest = folder / "steamapps" / f"appmanifest_{appid}.acf"
        if manifest.is_file():
            return True
    return False


def install_game(appid: int, config: Config, *, steam_exe: Optional[Path] = None) -> None:
    """向 Steam 发送下载/安装指令 ``steam://install/<appid>``。

    Raises:
        RuntimeError: 无法向 Steam 发送下载指令。
    """
    appid = int(appid)
    url = f"steam://install/{appid}"
    exe = steam_exe or steam_exe_path(config)
    if os.name == "nt":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            logger.info("已发送下载指令：%s", url)
            return
        except OSError as exc:
            logger.debug("os.startfile(%s) 失败，改用 steam.exe：%s", url, exc)
    try:
        subprocess.Popen(
            [str(exe), url],
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
        logger.info("已通过 steam.exe 发送下载指令：%s", url)
    except OSError as exc:
        raise RuntimeError(f"发送下载指令失败：{exc}；请确认 Steam 客户端已启动") from exc
