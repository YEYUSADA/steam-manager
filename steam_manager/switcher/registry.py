"""Windows 注册表读写（仅在需要时导入 winreg，便于非 Windows 环境运行测试/帮助）。"""

from __future__ import annotations

import sys
from typing import Optional

STEAM_REG_PATH = r"Software\Valve\Steam"
VALUE_STEAM_PATH = "SteamPath"
VALUE_AUTO_LOGIN = "AutoLoginUser"


class RegistryUnavailableError(RuntimeError):
    """当前平台不支持 Windows 注册表操作。"""


def _winreg_module():  # type: ignore[no-untyped-def]
    """延迟导入 winreg 并确认运行在 Windows。

    Raises:
        RegistryUnavailableError: 非 Windows 或缺少 winreg。
    """
    if sys.platform != "win32":
        raise RegistryUnavailableError("注册表操作仅支持 Windows")
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - Windows 标准库必然存在
        raise RegistryUnavailableError("当前 Python 缺少 winreg 模块") from exc
    return winreg


def _read_hkcu_value(name: str) -> Optional[str]:
    """读取 ``HKCU\\Software\\Valve\\Steam`` 下的字符串值；不存在返回 None。"""
    winreg = _winreg_module()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STEAM_REG_PATH) as key:
            value, _value_type = winreg.QueryValueEx(key, name)
            return None if value is None else str(value)
    except FileNotFoundError:
        return None
    except OSError:
        # 权限不足或键被占用时视为未配置，由上层决定是否告警
        return None


def read_steam_path() -> Optional[str]:
    """读取 Steam 安装目录（``SteamPath``，通常形如 ``c:/program files (x86)/steam``）。"""
    return _read_hkcu_value(VALUE_STEAM_PATH)


def read_auto_login_user() -> Optional[str]:
    """读取当前 ``AutoLoginUser``（自动登录的 Steam 登录名）。"""
    return _read_hkcu_value(VALUE_AUTO_LOGIN)


def write_auto_login_user(account_name: str) -> None:
    """写入 ``AutoLoginUser``，使 Steam 客户端下次启动自动登录指定账号。

    Args:
        account_name: Steam 登录名（不是别名/昵称）

    Raises:
        RegistryUnavailableError: 非 Windows 或写入失败（权限）。
    """
    winreg = _winreg_module()
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            STEAM_REG_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE,
        ) as key:
            winreg.SetValueEx(key, VALUE_AUTO_LOGIN, 0, winreg.REG_SZ, str(account_name))
    except OSError as exc:
        raise RegistryUnavailableError(f"写入注册表 AutoLoginUser 失败：{exc}") from exc


def delete_auto_login_user() -> None:
    """删除 ``AutoLoginUser``（回滚到“原先没有该值”的状态）。"""
    winreg = _winreg_module()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STEAM_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_AUTO_LOGIN)
    except FileNotFoundError:
        return
    except OSError:
        return
