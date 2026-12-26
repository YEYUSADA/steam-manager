"""Steam 客户端 ``config/config.vdf`` 中与自动登录相关的设置。

新版 Steam 客户端把“始终显示账号选择器”保存在 ``config.vdf`` 的
``InstallConfigStore/WebStorage/Auth/AlwaysShowUserChooser``：值为 ``"1"`` 时，
即使 ``loginusers.vdf`` 的 ``AutoLogin`` 与注册表 ``AutoLoginUser`` 都指向目标账号，
启动客户端后仍会停在“谁在玩？”的头像选择页，必须手动点一下才会登录。

自动切换账号时本模块把该项改为 ``"0"``（修改前把 config.vdf 备份到数据目录 backups/），
让 Steam 启动后直接按 AutoLoginUser 自动登录。只对该键的值做字节级替换，
保留 config.vdf 其余内容原样。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

USER_CHOOSER_KEY = "AlwaysShowUserChooser"
_PATTERN = re.compile(rb'("AlwaysShowUserChooser"\s+)"([^"]*)"', re.IGNORECASE)


def config_vdf_path(steam_exe: Path) -> Path:
    """返回 ``<Steam>/config/config.vdf`` 路径。"""
    return Path(steam_exe).parent / "config" / "config.vdf"


def read_always_show_user_chooser(path: Path) -> Optional[str]:
    """读取当前的 ``AlwaysShowUserChooser`` 值；文件或键不存在返回 None。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    match = _PATTERN.search(data)
    return match.group(2).decode("ascii", errors="replace") if match else None


def disable_always_show_user_chooser(path: Path, backup_dir: Path) -> Optional[Path]:
    """把 ``AlwaysShowUserChooser`` 设为 ``"0"``（需要时先备份原文件）。

    Args:
        path: Steam 的 config.vdf 路径
        backup_dir: 备份目录（数据目录下的 ``backups/``）

    Returns:
        发生修改时返回备份文件路径；文件/键不存在或已经是 ``"0"`` 时返回 None。

    Raises:
        OSError: 读取或写回失败。
    """
    path = Path(path)
    if not path.is_file():
        return None
    data = path.read_bytes()
    match = _PATTERN.search(data)
    if match is None or match.group(2) == b"0":
        return None
    logger.info(
        "config.vdf 中 %s=%r，改为 0 以启用自动登录：%s",
        USER_CHOOSER_KEY,
        match.group(2).decode("ascii", errors="replace"),
        path,
    )
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"steam_config.{time.strftime('%Y%m%d-%H%M%S')}.vdf.bak"
    shutil.copy2(path, backup)
    new_data = _PATTERN.sub(rb'\1"0"', data)
    tmp = path.with_name(path.name + ".sm.tmp")
    tmp.write_bytes(new_data)
    os.replace(tmp, path)
    return backup
